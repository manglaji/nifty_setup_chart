import datetime as dt, sys, time
from pathlib import Path
ROOT = Path(__file__).parent.parent; sys.path[:0] = [str(ROOT), str(ROOT/"tests")]
import numpy as np, pandas as pd
import test_agent as T, test_options as X
import backtest as B, events as E, feeds
from market import Market
D = dt.datetime

def test_event_windows():
    b = lambda *a: E.check(D(*a))[0]
    assert not b(2027, 2, 3, 14, 0) and b(2027, 2, 4, 9, 45) and b(2027, 2, 5, 11, 0) and not b(2027, 2, 5, 11, 30)
    assert b(2027, 1, 29, 10, 0) and b(2027, 2, 1, 14, 0)                      # Friday before a Monday Budget
    assert b(2027, 1, 27, 10, 0) and not b(2027, 1, 25, 10, 0)                 # 26 January is a holiday
    assert any("RBI" in x for x in E.check(D(2027, 2, 3, 14, 0))[1])
    for c, n in E.EVENTS:
        if c.year == 2027: assert E.trading(c.date()), (c, n)

def test_expiry_days():
    d = dt.date; assert E.expiry_day("NIFTY", d(2027, 1, 25)) and not E.expiry_day("NIFTY", d(2027, 1, 26))
    assert E.expiry_day("BANKNIFTY", d(2027, 1, 25)) and E.expiry_day("NIFTY", d(2027, 2, 2)) and not E.expiry_day("BANKNIFTY", d(2027, 2, 2))
    assert E.expiry_day("BANKNIFTY", d(2026, 12, 29)) and not E.expiry_day("NIFTY", d(2026, 12, 30))

def path(moves, gap=0, last=1.0):
    p, rows, idx = 25000., [], []
    for k, m in enumerate(moves):
        end = k == len(moves) - 1; p += gap if end else 0; f = last if end else 1
        for i in range(25):
            o = p; p += m/25; w = 90*f if i in (5, 15) else 5
            rows.append((o, max(o, p) + w, min(o, p) - w, p)); idx.append(pd.Timestamp("2026-06-01") + pd.offsets.BDay(k) + pd.Timedelta(minutes=555 + 15*i))
    return pd.DataFrame(rows, index=idx, columns=feeds.COLS)

def test_trend_gap_and_big_day():
    up = Market(path([80]*15)); n = 374
    assert up.at(n)["trend"] == 1 and "uptrend" in up.blocks(n, "SHORT")[0] and not up.blocks(n, "LONG")
    flat = [60, -60]*8; assert not Market(path(flat)).blocks(399, "SHORT") and not Market(path(flat)).blocks(399, "LONG")
    g = Market(path(flat, gap=200)); assert "gap" in g.blocks(380, "SHORT")[0] and not g.blocks(380, "LONG")
    b = Market(path(flat, last=2.5)); assert "large day" in b.blocks(399, "LONG")[0] and "large day" in b.blocks(399, "SHORT")[0]
    assert Market(path(flat[:5])).blocks(100, "LONG") == []

def test_filter_has_no_lookahead():
    df = T.walk(40); full = Market(df)
    for i in range(400, 1000, 37): assert Market(df[:i+1]).at(i) == full.at(i)

def test_random_data_is_not_called_an_edge():
    v = [r["verdict"] for k in range(6) for r in B.report(T.walk(200, 50+k))[0]["rows"][:2]]
    assert v.count("PROMISING") <= 1, v

def test_real_edge_is_found():
    df = T.walk(200, 9); g = np.random.default_rng(1); sim = B.Sim(df, 2, 2); rows = []
    for i in g.choice(np.flatnonzero(sim.slot < 1300), 300, replace=False):       # cheat: mostly pick the winning side
        d = 1 if sim.trade(i, 1, sim.o[i]*.998)[3] > 0 or g.random() < .3 else -1; st = sim.o[i]*(1 - d*.002); x = sim.trade(i, d, st)
        rows.append(dict(i=i, side="LONG" if d > 0 else "SHORT", entry=sim.o[i], stop=st, points=x[3], R=x[4], held=True))
    t = pd.DataFrame(rows); assert B.verdict(B.stats(t), B.compare(df, t))[0] == "PROMISING"

def test_agent_blocks_on_event_and_web_backtest(monkeypatch):
    import app
    from fastapi.testclient import TestClient
    sent = []; monkeypatch.setattr(app, "telegram", lambda t: sent.append(t) or True)
    monkeypatch.setattr(app, "CLOSING_BAR", True); monkeypatch.setattr(app, "GATE_ON", True); monkeypatch.setattr(app, "SEND_WATCH", False)
    class F:
        name = "fake"
        def candles(self, s, days=40): return T.SHOT if days < 100 else T.walk(60)
    class P:
        def chain(self, *a): return X.chain(coi=1.1)
    for ev, want in (([], "PASSED"), ([(D(2026, 12, 24, 15, 0), "Test event")], "BLOCKED")):
        monkeypatch.setattr(E, "EVENTS", ev); a = app.Agent(); a.feed = F(); a.opt = P(); a.sent, a.alerts = [], []; sent.clear()
        a.oi = {"NIFTY": [dict(X.BASE(), bar="x")]}; assert a.check(X.AT)
        r = next(x for x in a.alerts if x["stage"] == "ENTRY"); assert r["status"] == want and len(sent) == (want == "PASSED"), r
    assert "Test event" in r["filters"][0]
    monkeypatch.setattr(app.agent, "feed", F()); h = {"X-Pin": "secret99"}; app.agent.tests = {}
    with TestClient(app.app) as c:
        assert c.post("/api/backtest?symbol=NIFTY").status_code == 401 and c.get("/api/backtest?symbol=NIFTY", headers=h).json()["state"] == "none"
        assert c.post("/api/backtest?symbol=NIFTY", headers=h).json()["state"] == "running"
        for _ in range(200):
            r = c.get("/api/backtest?symbol=NIFTY", headers=h).json()
            if r["state"] != "running": break
            time.sleep(.1)
        assert r["state"] == "done" and r["rows"][0]["trades"] > 10, r
        assert c.get("/api/status", headers=h).json()["events"] is not None
