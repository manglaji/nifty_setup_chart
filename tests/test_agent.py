import os, sys, datetime as dt, tempfile
from pathlib import Path
import numpy as np, pandas as pd
ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
os.environ.update(APP_PIN="secret99", SYMBOLS="NIFTY", FEED="yahoo",
                  STATE_FILE=str(Path(tempfile.mkdtemp()) / "s.json"))
os.environ.pop("TELEGRAM_BOT_TOKEN", None)
import feeds, backtest
from detector import scan

SHOT = feeds.read_csv(ROOT / "tests/screenshot_23_24_dec.csv")

def walk(days=80, seed=1):
    g = np.random.default_rng(seed); idx, rows, p = [], [], 25000.0
    for d in pd.bdate_range("2026-01-01", periods=days):
        for k in range(25):
            q = p + np.cumsum(g.normal(0, 6, 15)); idx.append(d + pd.Timedelta(minutes=555 + 15*k))
            rows.append((p, max(p, q.max()), min(p, q.min()), q[-1])); p = q[-1]
    return pd.DataFrame(rows, index=idx, columns=feeds.COLS)

def test_fixture_is_sane():
    assert SHOT.high.max() < 25530 and SHOT.low.min() > 25250 and len(SHOT) == 52
    assert (SHOT.high >= SHOT[['open','close']].max(axis=1)).all() and (SHOT.low <= SHOT[['open','close']].min(axis=1)).all()

def test_finds_marked_setup():
    s = scan(feeds.clean(SHOT, True))
    m = [x for x in s if x.setup == "MODEL" and x.time == "2026-12-24 09:30:00"]
    assert len(m) == 1 and m[0].side == "SHORT" and abs(m[0].entry - 25414) < 2

def test_no_lookahead():
    df = walk(30); full = [s.dict() for s in scan(df)]
    assert len(full) > 20
    for n in range(50, len(df), 7):
        assert [s.dict() for s in scan(df[:n])] == [x for x in full if x["i"] < n]

def test_long_mirrors_short():
    df = walk(40); K = 50000
    m = pd.DataFrame({"open": K-df.open, "high": K-df.low, "low": K-df.high, "close": K-df.close})
    a = [(s.i, s.setup, s.stage) for s in scan(df) if s.side == "SHORT"]
    b = [(s.i, s.setup, s.stage) for s in scan(m) if s.side == "LONG"]
    assert a and abs(len(a) - len(b)) <= 0.05 * len(a)   # % buffers differ very slightly

def test_stop_and_target_sides():
    for s in scan(walk(60)):
        assert (s.stop > s.entry > s.target) if s.side == "SHORT" else (s.stop < s.entry < s.target)

def test_random_data_has_no_edge():
    r = pd.concat([backtest.run(walk(200, k), cost=0) for k in range(6)]).R
    assert len(r) > 300 and abs(r.mean()) < 3 * r.std() / len(r) ** .5 + 0.02, (len(r), r.mean())

def test_agent_alerts_once_and_never_late():
    import app
    sent = []; app.telegram = lambda t: sent.append(t) or True
    class F:
        name = "fake"
        def candles(self, s): return SHOT
    app.CLOSING_BAR = True; app.GATE_ON = False; app.SEND_WATCH = True
    a = app.Agent(); a.feed = F()
    at = dt.datetime(2026, 12, 24, 9, 45, 15)
    assert a.check(at); n = len(sent); assert n >= 1
    a.check(at); assert len(sent) == n                       # no duplicates
    b = app.Agent(); b.feed = F(); b.check(at); assert len(sent) == n   # nor after restart
    a.sent.clear(); assert not a.check(dt.datetime(2026, 12, 28, 9, 45)); assert len(sent) == n
    print("\n" + "\n---\n".join(sent))

def test_web():
    import app
    from fastapi.testclient import TestClient
    app.agent.feed.candles = lambda s: SHOT
    with TestClient(app.app) as c:
        h = {"X-Pin": "secret99"}
        assert c.get("/").status_code == 200
        assert c.get("/api/status").status_code == 401
        assert c.post("/api/start", headers={"X-Pin": "nope"}).status_code == 401
        assert c.post("/api/start", headers=h).json() == {"running": True}
        assert c.get("/api/status", headers=h).json()["running"]
        assert c.post("/api/stop", headers=h).json() == {"running": False}

def test_chart():
    import app
    from fastapi.testclient import TestClient
    app.agent.feed.candles = lambda s: SHOT; app.agent.frames = {}; app.CLOSING_BAR = True
    with TestClient(app.app) as c:
        h = {"X-Pin": "secret99"}
        assert c.get("/api/chart?symbol=NIFTY").status_code == 401
        assert c.get("/api/chart?symbol=EVIL", headers=h).status_code == 404
        r = c.get("/api/chart?symbol=NIFTY&days=1", headers=h).json()
        assert len(r["c"]) == 26 and r["t"][0] == "2026-12-24 09:15"
        for s in r["signals"]: assert s["time"][:16] == r["t"][s["i"]]
        m = next(s for s in r["signals"] if s["setup"] == "MODEL"); assert abs(m["swept"] - 25517) < 2
