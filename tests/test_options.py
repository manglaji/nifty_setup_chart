import datetime as dt, json, os, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).parent.parent; sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT/"tests"))
import test_agent as T                       # sets the test environment first
import options as O
from detector import Signal

AT = dt.datetime(2026, 12, 24, 9, 45, 15); EXP = dt.date(2026, 12, 29)
SIG = Signal(1, "2026-12-24 09:30:00", "MODEL", "ENTRY", "SHORT", 25414, 25477, 25288, 25448, 25459, "test")
UP = Signal(1, "2026-12-24 09:30:00", "MODEL", "ENTRY", "LONG", 25414, 25351, 25540, 25370, 25380, "test")

def chain(at=AT, F=25414., iv=.13, exp=EXP, cwall=25600, pwall=25000, coi=1., poi=1., vix=2., half=.25):
    T_ = (dt.datetime.combine(exp, dt.time(15, 30)) - at).total_seconds()/(365*86400); rows = {}
    for k in range(24400, 26450, 50):
        q = {}
        for t in ("CE", "PE"):
            p = O.price(F, k, T_, iv, t); w = cwall if t == "CE" else pwall
            q[t] = dict(ltp=p, bid=max(p-half, .05), ask=p+half, oi=(5e6 if k == w else 1e6)*(coi if t == "CE" else poi), vol=1e5)
        rows[float(k)] = q
    return O.Chain("NIFTY", at, exp, rows, 13.0, vix)

def days(drift, step=.0004):
    out, p = [], 25900.
    for _ in range(10):
        d = []
        for i in range(25): p *= 1 + drift + (step if i % 2 else -step); d.append(p)
        out.append(d)
    return out

BASE = lambda **k: chain(at=AT - dt.timedelta(hours=18), **k).snapshot()

def test_pricing_known_values():
    assert abs(O.price(100, 100, 1, .2, "CE") - 7.9656) < 1e-3
    assert abs(O.price(100, 90, 1, .2, "CE") - O.price(100, 90, 1, .2, "PE") - 10) < 1e-9
    for v in (.08, .15, .4): assert abs(O.implied(O.price(25000, 25300, .02, v, "CE"), 25000, 25300, .02, "CE") - v) < 1e-4

def test_chain_reads():
    c = chain(poi=1.2)
    assert abs(c.F - 25414) < 1 and abs(c.atm_iv - .13) < .002
    assert c.wall("CE") == 25600 and c.wall("PE") == 25000 and abs(c.pcr - 1.2) < 1e-9

def test_max_pain_by_hand():
    rows = {float(k): {t: dict(ltp=O.price(105, k, .02, .2, t) + .01, oi=0) for t in ("CE", "PE")} for k in range(100, 111)}
    rows[103.]["CE"]["oi"] = 10; rows[107.]["PE"]["oi"] = 30       # writers of puts dominate: pinned at 107
    assert O.Chain("X", AT, EXP, rows).max_pain == 107

def test_good_short_passes():
    v = O.evaluate(SIG, chain(coi=1.1), BASE(), days(-.00003))
    assert v["status"] == "PASSED", v
    p = v["spread"]; assert p["type"] == "CE" and p["short"] >= SIG.stop and p["long"] > p["short"]
    assert p["credit"] > 0 and p["stress"]["-1%"] > p["stress"]["+1%"] >= -p["max_loss"]

def test_opposing_flow_and_trend_lower_score():
    a = O.evaluate(SIG, chain(coi=1.1), BASE(), days(-.00003)); b = O.evaluate(SIG, chain(poi=1.1), BASE(), days(.00003))
    assert b["score"] < a["score"] and b["status"] == "BLOCKED", b

def test_long_is_put_spread():
    v = O.evaluate(UP, chain(poi=1.1, pwall=25200), BASE(), days(.00003))
    p = v["spread"]; assert p["type"] == "PE" and p["long"] < p["short"] <= UP.stop and p["stress"]["+1%"] > p["stress"]["-1%"]
    assert {c["name"]: c["score"] for c in v["checks"]}["OI flow"] == 1

def test_vetoes():
    ok = dict(base=BASE(), closes_by_day=days(-.00003))
    assert "VIX" in " ".join(O.evaluate(SIG, chain(coi=1.1, vix=14), **ok)["veto"])
    assert O.evaluate(SIG, chain(coi=1.1, half=8), **ok)["status"] == "BLOCKED"
    assert "expiry" in " ".join(O.evaluate(SIG, chain(exp=dt.date(2026, 12, 25)), None, days(0))["veto"])
    assert "disagree" in " ".join(O.evaluate(SIG, chain(F=26200.), None, days(0))["veto"])

def test_missing_data_is_untested_not_passed():
    assert O.evaluate(SIG, chain(vix=None), None, None)["status"] == "UNTESTED"
    assert O.evaluate(SIG, chain(), None, days(-.00003))["status"] == "UNTESTED"      # no OI change yet

def test_angel_parsing():
    c = chain(); toks, master, q = {}, [], []
    for i, (k, r) in enumerate(c.rows.items()):
        for j, t in enumerate(("CE", "PE")):
            tok = str(1000 + 2*i + j); x = r[t]
            master.append(dict(token=tok, symbol=f"NIFTY29DEC26{k:.0f}{t}", name="NIFTY", expiry="29DEC2026", strike=f"{k*100:.6f}", instrumenttype="OPTIDX", exch_seg="NFO"))
            toks[tok] = dict(symbolToken=tok, ltp=x["ltp"], opnInterest=x["oi"], tradeVolume=1, depth=dict(buy=[dict(price=x["bid"])], sell=[dict(price=x["ask"])]))
    calls = []
    class Api:
        def getMarketData(self, mode, t):
            calls.append(t)
            if "NSE" in t: return dict(status=True, data=dict(fetched=[dict(symbolToken="99926017", ltp=13.0, close=12.5)]))
            assert len(t["NFO"]) <= 50; return dict(status=True, data=dict(fetched=[toks[x] for x in t["NFO"]]))
    class A: api = Api()
    import requests; real = requests.get
    class R:
        def raise_for_status(self): pass
        def json(self): return master
    requests.get = lambda *a, **k: R()
    try: got = O.AngelOptions(A()).chain("NIFTY", 25414, AT)
    finally: requests.get = real
    assert abs(got.F - c.F) < 1e-6 and got.vix_chg == 4.0 and got.expiry == EXP and len(calls) == 3

def test_agent_gates_alerts():
    import app
    sent = []; app.telegram = lambda t: sent.append(t) or True; app.CLOSING_BAR = True; app.GATE_ON = True; app.SEND_WATCH = False
    class F:
        name = "fake"
        def candles(self, s): return T.SHOT
    class P:
        def __init__(self, c): self.c = c
        def chain(self, *a):
            if self.c is None: raise RuntimeError("down")
            return self.c
    def go(c):
        a = app.Agent(); a.feed = F(); a.sent = []; a.alerts = []; a.opt = P(c); sent.clear()
        a.oi = {"NIFTY": [dict(BASE(), bar="x")]}; assert a.check(AT)
        return next(x for x in a.alerts if x["stage"] == "ENTRY")
    x = go(chain(coi=1.1)); assert x["status"] == "PASSED" and len(sent) == 1, x; print("\n" + sent[0])
    x = go(chain(poi=1.2, vix=15)); assert x["status"] == "BLOCKED" and not sent
    x = go(None); assert x["status"] == "UNTESTED" and len(sent) == 1 and "warning" in sent[0]
    assert len(app.SIGNAL_LOG.read_text().splitlines()) >= 3
