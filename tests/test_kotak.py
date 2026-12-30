import datetime as dt, sys, urllib.parse
from pathlib import Path
ROOT = Path(__file__).parent.parent; sys.path[:0] = [str(ROOT), str(ROOT/"tests")]
import pytest
import test_agent as T, test_options as X
import feeds, kotak, options as O

NOW = dt.datetime(2026, 12, 24, 9, 45, 15); KEY = "SECRET-TOKEN"

class Fake:
    """Replies in the shapes shown in Kotak's published documentation."""
    def __init__(self, index=True, status=200, prev=True, by_name=True):
        self.index, self.status, self.prev, self.by_name = index, status, prev, by_name; self.calls = []; self.c = X.chain(coi=1.1)
        self.tok = {f"nse_fo|{7000+2*i+j}": (k, t) for i, k in enumerate(self.c.K) for j, t in enumerate(("CE", "PE"))}
    def get(self, url, params=None, headers=None, **kw):
        assert headers["Authorization"] == KEY and not kw["allow_redirects"]
        self.calls.append((url, params)); s, b = self.reply(url, params or {})
        class R:
            status_code = s
            def json(self): return b
        return R()
    def reply(self, url, p):
        if self.status != 200: return self.status, {"message": "x"}
        if "historical" in url:
            a, z = (dt.date.fromisoformat(p[x]) for x in ("fromdate", "todate")); assert (z-a).days <= 60 and p["interval"] == "15min"
            n = p["neosymbol"]
            if n.startswith("nse_cm") and not (self.index and (self.by_name or n.endswith("26000"))):
                return 400, {"status": "ERROR", "fault": {"code": 400, "message": "Invalid neosymbol"}}
            d = T.SHOT[(T.SHOT.index.date >= a) & (T.SHOT.index.date <= z)]
            return 200, {"status": "success", "data": {"candles": [[f"{t:%Y-%m-%dT%H:%M:%S}+0530", r.open, r.high, r.low, r.close, 0, None] for t, r in zip(d.index, d.itertuples())]}}
        if "expiries" in url: return 200, {"expiries": ["2026-12-24", "2026-12-29", "2027-01-05"]}
        if "option-chain" in url and p["instrument_type"] == "fut":
            return 200, {"data": {"call": [], "put": [], "fut": [{"inst": {"neoSymbol": "nse_fo|53002", "expiryDt": "26-JAN-2027"}}, {"inst": {"neoSymbol": "nse_fo|53001", "expiryDt": "29-DEC-2026"}}]}}
        if "option-chain" in url:
            assert p["expiry"] == "2026-12-29" and p["count"] % 10 == 0
            side = lambda t: [{"instrument": {"neoSymbol": n, "strikePrice": f"{k:.0f}", "optionType": t}, "quote": {"ltp": f"{self.c.rows[k][t]['ltp']:.4f}", "volume": 5},
                "openInterest": {"current": self.c.oi(k, t), "previous": self.c.oi(k, t)/(1.1 if t == "CE" else 1) if self.prev else None}} for n, (k, x) in self.tok.items() if x == t]
            return 200, {"data": {"common_data": {"expiryDt": "2026-12-29"}, "call": side("CE"), "put": side("PE")}}
        path = urllib.parse.unquote(url.split("neosymbol/")[1].rsplit("/", 1)[0]).split(","); assert len(path) <= 50; out = []
        for n in path:
            e, t = n.split("|")
            if t == "INDIA VIX": out.append({"exchange": e, "exchange_token": t, "ltp": "13.2000", "per_change": "2.1000"}); continue
            q = self.c.rows[self.tok[n][0]][self.tok[n][1]]
            out.append({"exchange": e, "exchange_token": t, "ltp": str(q["ltp"]), "depth": {"buy": [{"price": str(q["bid"])}], "sell": [{"price": str(q["ask"])}]}})
        return 200, out

@pytest.fixture
def mk(monkeypatch):
    monkeypatch.setenv("KOTAK_ACCESS_TOKEN", KEY); monkeypatch.setattr(feeds, "now", lambda: NOW); monkeypatch.setattr(kotak.time, "sleep", lambda s: None)
    def f(**k): a = kotak.Kotak(); a.http = Fake(**k); return a
    return f

def test_index_candles(mk):
    k = mk(); df = k.candles("NIFTY"); assert df.equals(T.SHOT) or (abs(df - T.SHOT) < 1e-9).all().all()
    assert k.source["NIFTY"] == "index"; n = len(k.http.calls); k.candles("NIFTY"); assert len(k.http.calls) == n + 1

def test_token_form_then_futures_fallback(mk):
    k = mk(by_name=False); k.candles("NIFTY"); assert k.use["NIFTY"] == "nse_cm|26000"
    k = mk(index=False); k.candles("NIFTY"); assert k.source["NIFTY"] == "futures" and k.use["NIFTY"] == "nse_fo|53001"

@pytest.mark.parametrize("code,word", [(500, "service"), (429, "rate limit"), (403, "rejected")])
def test_outage_is_not_mistaken_for_missing_index(mk, code, word):
    k = mk(status=code)
    with pytest.raises(kotak.KotakError, match=word) as e: k.candles("NIFTY")
    assert len(k.http.calls) == 1 and KEY not in str(e.value) and not k.use

def test_long_history_is_split(mk):
    k = mk(); k.http.reply = lambda u, p: (200, {'data': {'candles': [[p['todate'] + 'T10:00:00+0530', 1, 1, 1, 1, 0]]}})
    df = k.candles("NIFTY", 180); assert len(k.http.calls) == 4 and df.index.is_monotonic_increasing

def test_chain_matches_source(mk):
    k = mk(); ch = kotak.KotakOptions(k).chain("NIFTY", 25414, NOW)
    assert abs(ch.F - k.http.c.F) < .01 and ch.expiry == X.EXP and ch.vix == 13.2 and ch.vix_chg == 2.1 and len(ch.K) == 41
    f = O.flow(ch, ch.prev); assert f["calls"] > 0 and abs(f["puts"]) < 1
    assert kotak.KotakOptions(mk(prev=False)).chain("NIFTY", 25414, NOW).prev is None

def test_first_ever_check_is_fully_tested(mk, monkeypatch):
    import app
    sent = []; monkeypatch.setattr(app, "telegram", lambda t: sent.append(t) or True)
    monkeypatch.setattr(app, "CLOSING_BAR", True); monkeypatch.setattr(app, "GATE_ON", True); monkeypatch.setattr(app, "SEND_WATCH", False)
    for index in (True, False):
        k = mk(index=index); monkeypatch.setattr(feeds, "get_feed", lambda: k)
        a = app.Agent(); a.sent, a.alerts, a.oi = [], [], {}; sent.clear(); assert a.check(NOW), a.error
        r = next(x for x in a.alerts if x["stage"] == "ENTRY"); assert r["status"] == "PASSED" and len(sent) == 1, r["options"]
        assert ("Index 25,414" if index else "Futures 25,414") in sent[0] and "previous session" in sent[0]
        d = app.diagnose(a); assert not [x for x in d if x[0] == "bad"], d
    assert any("futures" in x[1] for x in d)
    k = mk(status=403); a.feed = k; a.opt.k = k; assert app.diagnose(a)[0][0] == "bad"


def reshape(k, fn):
    old = k.http.reply
    def reply(url, p):
        st, b = old(url, p) if not ("option-chain" in url and p.get("expiry")) else (200, None)
        return fn(url, p, old) if b is None else (st, b)
    k.http.reply = reply; return k

def full(p): return dict(p, count=40, instrument_type="option")

@pytest.mark.parametrize("kind", ["commas", "abbreviated", "no_strike", "no_count"])
def test_live_format_variations(mk, kind):
    def fn(url, p, old):
        if kind == "no_count" and "count" in p: return 200, {"data": {"call": [], "put": []}}
        b = old(url, full(p))[1]
        for side in ("call", "put"):
            for n, x in enumerate(b["data"][side]):
                i = x["instrument"]; k_ = i["strikePrice"]
                if kind == "commas": i["strikePrice"] = f"{int(k_):,}.00"
                if kind == "no_strike": i.pop("strikePrice"); i["symbol"] = f"NIFTY26D29{k_}{i['optionType']}"
                if kind == "abbreviated":
                    b["data"][side][n] = {"inst": {"neoSymbol": i["neoSymbol"], "strkPrc": k_}, "quote": {"ltp": x["quote"]["ltp"], "vol": "5"},
                                          "oi": {"cur": str(x["openInterest"]["current"]), "prev": str(x["openInterest"]["previous"])}}
        return 200, b
    k = reshape(mk(), fn); ch = kotak.KotakOptions(k).chain("NIFTY", 25414, NOW)
    assert len(ch.K) == 41 and ch.K[0] == 24400 and ch.pcr > 0 and ch.prev and abs(ch.F - k.http.c.F) < .01

def test_unreadable_chain_says_what_came_back(mk):
    k = reshape(mk(), lambda u, p, o: (200, {"data": {"call": [{"weird": {"a": 1}}], "put": []}}))
    with pytest.raises(kotak.KotakError, match="1 calls, 0 puts; weird: a") as e: kotak.KotakOptions(k).chain("NIFTY", 25414, NOW)
    assert KEY not in str(e.value) and len(str(e.value)) < 500

def test_missing_bid_ask_is_not_ignored(mk):
    k = mk(); k.quotes = lambda n: {}
    with pytest.raises(kotak.KotakError, match="bid/ask missing"): kotak.KotakOptions(k).chain("NIFTY", 25414, NOW)

@pytest.mark.parametrize("limit", [49, 25, 7])
def test_quote_batch_limit(mk, limit):
    k = mk(); old = k.http.reply; msg = {"stat": "Not_Ok", "emsg": "Please set the Neo symbol max value to 50."}
    def reply(url, p):
        if "neosymbol/" in url and len(urllib.parse.unquote(url).split(",")) > limit: return 400, msg
        return old(url, p)
    k.http.reply = reply; ch = kotak.KotakOptions(k).chain("NIFTY", 25414, NOW)
    assert len(ch.K) == 41 and all(ch.rows[s][t]["ask"] for s in ch.K for t in ("CE", "PE")) and ch.vix == 13.2

def test_history_stops_where_kotak_does(mk):
    k = mk(); old = k.http.reply
    k.http.reply = lambda u, p: (400, {"status": "ERROR", "fault": {"message": "range"}}) if p["todate"] < "2026-12-01" else old(u, p)
    assert len(k.candles("NIFTY", 365)) == len(T.SHOT)
