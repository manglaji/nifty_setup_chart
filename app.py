"""Alert agent + phone page. Sends alerts only; contains no order code."""
import os, json, time, hmac, threading, datetime as dt, logging
from contextlib import asynccontextmanager
from pathlib import Path
import requests
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from detector import scan
import feeds, options, events, backtest, seller
from market import Market

log = logging.getLogger("agent")
HERE = Path(__file__).parent
STATE = Path(os.getenv("STATE_FILE", HERE / "state.json"))
SYMBOLS = [s.strip().upper() for s in os.getenv("SYMBOLS", "NIFTY,BANKNIFTY").split(",") if s.strip()]
CLOSING_BAR = os.getenv("INCLUDE_CLOSING_BAR", "0") == "1"
FIRST, LAST = dt.time(9, 30), dt.time(14, 45)   # setup alerts: same window as backtest.py
GATE_ON = os.getenv("OPTIONS_GATE", "1") == "1"
FILTER_ON = os.getenv("MARKET_FILTER", "1") == "1"
SEND_WATCH = os.getenv("TELEGRAM_WATCH", "0") == "1"
SIGNAL_LOG = STATE.with_name("signals.jsonl")
NAMES = {"OB": "Order block", "MODEL": "One Setup"}


def telegram(text):
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (tok and chat): return False
    try:
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          json={"chat_id": chat, "text": text}, timeout=15)
        return r.ok
    except requests.RequestException as e:
        log.error("telegram: %s", type(e).__name__)   # never log the URL: it holds the token
        return False


def message(sym, s, v=None, source="index", notes=()):
    t = dt.datetime.fromisoformat(s.time) + dt.timedelta(minutes=15)
    head = f"{'WATCH' if s.stage == 'WATCH' else 'SETUP'} | {sym} {s.side} | {NAMES[s.setup]} | {t:%d %b %H:%M}"
    if s.stage == "WATCH":
        return f"{head}\nWait for a rejection in {s.zone_low:,.0f}-{s.zone_high:,.0f}\nWhy: {s.why}"
    L = [head, f"{source.capitalize()} {s.entry:,.0f} | stop {s.stop:,.0f} | 1:2 at {s.target:,.0f}", f"Why: {s.why}"]
    if v:
        p, g = v["spread"], v["strangle"]
        L += ["", f"Option checks: {v['score']:.0%} of {v['known']}"]
        L += [f"{ {1: '+', .5: '~', 0: '-', None: '?'}[c['score']] } {c['name']}: {c['text']}" for c in v["checks"]]
        L += ["", f"Tested: {p['text']} ({v['expiry']})",
              f"Credit {p['credit']:g} | max loss {p['max_loss']:g} | breakeven {p['breakeven']:,.0f} | est. chance of profit {p['prob_profit']}%",
              "Next-day P&L: " + ", ".join(f"{k} {x:+g}" for k, x in p["stress"].items()),
              f"Your usual strangle ({g['put']:,.0f}/{g['call']:,.0f}, unhedged): {g['pnl']:+g} if {g['move']}"]
    else: L += ["", "Option checks are switched off."]
    if notes: L += [""] + [f"Note: {x}" for x in notes]
    return "\n".join(L + ["Points per unit. Pattern alert, not advice."])


class Agent:
    def __init__(self):
        self.lock = threading.RLock()
        self.running, self.alerts, self.sent = False, [], []
        self.oi, self.market, self.frames = {}, {}, {}
        self.context, self.tests = {}, {}
        self.error, self.checked, self.last_bar = None, None, {}
        self.feed = feeds.get_feed(); self.warned = None; self.fails = 0
        self.opt, dte = None, options.Gate().min_dte
        if self.feed.name == "kotak":
            from kotak import KotakOptions
            self.opt = KotakOptions(self.feed, dte)
        elif self.feed.name == "angel": self.opt = options.AngelOptions(self.feed, dte)
        self.gate_warned = None
        if STATE.exists():
            try:
                d = json.loads(STATE.read_text())
                self.running, self.alerts, self.sent = d["running"], d["alerts"], d["sent"]
                self.oi = d.get("oi", {})
            except (ValueError, KeyError): log.warning("state file unreadable, starting fresh")

    def save(self):
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(running=self.running, alerts=self.alerts[:100], sent=self.sent[-500:], oi=self.oi)))
        tmp.replace(STATE)

    def chart(self, sym, days):
        """Closed candles plus every setup the detector finds in them, for the page."""
        with self.lock: got = self.frames.get(sym)
        if not got or time.monotonic() - got[0] > 60:
            df = feeds.closed_only(feeds.clean(self.feed.candles(sym), CLOSING_BAR))
            if df.empty: raise RuntimeError("no closed candles")
            got = (time.monotonic(), df)
            with self.lock: self.frames[sym] = got; self.context[sym] = Market(df).describe(len(df) - 1)
        df = got[1]; keep = sorted(set(df.index.date))[-days:]
        first = int((df.index.date < keep[0]).sum())
        with self.lock:
            seen = {(a["symbol"], a["time"], a["setup"], a["stage"], a["side"]): a["status"] for a in self.alerts if "status" in a}
            m = self.market.get(sym) or {}
        sig = []
        for s in scan(df):
            if s.i < first or (s.stage == "ENTRY" and not FIRST <= df.index[s.i].time() <= LAST): continue
            sig.append(dict(s.dict(), i=s.i - first, status=seen.get((sym, s.time, s.setup, s.stage, s.side))))
        v = df.iloc[first:]
        return dict(symbol=sym, source=self.source(sym), t=[str(x)[:16] for x in v.index],
                    c=[[round(float(y), 2) for y in r] for r in v[feeds.COLS].values], signals=sig,
                    call_wall=m.get("call_wall"), put_wall=m.get("put_wall"))

    def source(self, sym): return getattr(self.feed, "source", {}).get(sym, "index")

    def snapshot(self, sym, spot, bar, at):
        """Read the chain once per candle. Returns (chain, baseline snapshot) or (None, None)."""
        if not (GATE_ON and self.opt): return None, None
        ch = self.opt.chain(sym, spot, at)
        hist = [x for x in self.oi.get(sym, []) if x["expiry"] == str(ch.expiry) and x["bar"] != str(bar)]
        today = [x for x in hist if x["at"][:10] == str(at.date())]
        old = [x for x in hist if x["at"][:10] < str(at.date())]
        # broker's previous-session OI, else our own last reading, else the first one today
        base = ch.prev or (old[-1] if old else today[0] if today else None)
        with self.lock:
            self.oi[sym] = old[-1:] + today + [dict(ch.snapshot(), bar=str(bar))]
            self.market[sym] = dict(at=str(at)[:16], expiry=str(ch.expiry), pcr=round(ch.pcr or 0, 2), iv=round(100*ch.atm_iv, 1),
                call_wall=ch.wall("CE"), put_wall=ch.wall("PE"), max_pain=ch.max_pain, vix=ch.vix)
            self.save()
        return ch, base

    def handle(self, sym, s, df, ch, base, why_not):
        """Test one new signal, then alert, block or flag it. Everything is logged for later review."""
        v, status, filters, notes = None, "WATCH", [], []
        if s.stage == "ENTRY":
            status = "PASSED"
            if GATE_ON:
                status = "UNTESTED"
                if ch:
                    days = [list(x) for _, x in df.close.groupby(df.index.date)]
                    try: v = options.evaluate(s, ch, base, days); status = v["status"]
                    except Exception as e: log.exception("evaluate"); why_not = f"check failed: {e}"
            if FILTER_ON:
                at = dt.datetime.fromisoformat(s.time) + dt.timedelta(minutes=15)
                ev, notes = events.check(at, sym); filters = Market(df).blocks(s.i, s.side) + ev
                if filters: status = "BLOCKED"
        send = status == "PASSED" or (status == "WATCH" and SEND_WATCH)
        ok = telegram(message(sym, s, v, self.source(sym), notes)) if send else None
        if status == "UNTESTED" and self.gate_warned != s.time[:10]:
            self.gate_warned = s.time[:10]
            telegram(f"Agent warning: a {sym} setup could not be tested against option data, so it was not alerted. "
                     f"See the app page. {why_not or ''}")
        rec = dict(symbol=sym, source=self.source(sym), status=status, telegram=ok, note=why_not if status == "UNTESTED" else None, options=v, filters=filters, notes=notes, **s.dict())
        with self.lock:
            self.alerts.insert(0, rec); self.save()
            with SIGNAL_LOG.open("a") as f: f.write(json.dumps(rec) + "\n")

    def check(self, at=None):
        """Scan each symbol; alert on the newest closed candle only. True if all data was fresh."""
        at = at or feeds.now(); fresh = True; errs = []
        for sym in SYMBOLS:
            try:
                df = feeds.closed_only(feeds.clean(self.feed.candles(sym), CLOSING_BAR), at)
                if df.empty: raise RuntimeError("no closed candles")
            except Exception as e:
                errs.append(f"{sym}: {e}"); fresh = False; continue
            bar = df.index[-1]
            with self.lock: self.last_bar[sym] = str(bar); self.frames[sym] = (time.monotonic(), df); self.context[sym] = Market(df).describe(len(df) - 1)
            if at - (bar + dt.timedelta(minutes=15)) >= dt.timedelta(minutes=15):
                fresh = False; continue           # stale: never alert late
            ch = base = why_not = None
            try: ch, base = self.snapshot(sym, df.close.iloc[-1], bar, at)
            except Exception as e:
                why_not = f"option data: {e}"; errs.append(f"{sym} {why_not}")
            if GATE_ON and not self.opt: why_not = "Option checks need the Kotak Neo or Angel One feed."
            for s in scan(df):
                if s.stage == "ENTRY" and not FIRST <= bar.time() <= LAST: continue
                key = f"{sym}|{s.key}"
                with self.lock:
                    if s.i != len(df) - 1 or key in self.sent: continue
                    self.sent.append(key)
                self.handle(sym, s, df, ch, base, why_not)
        with self.lock:
            self.error, self.checked = "; ".join(errs) or None, str(at)[:19]
        return fresh

    def loop(self):
        done = None
        while True:
            time.sleep(5)
            n = feeds.now()
            open_ = events.trading(n.date()) and dt.time(9, 30) <= n.time() <= dt.time(15, 40)
            if not (self.running and open_): continue
            slot = n.replace(minute=n.minute // 15 * 15, second=0, microsecond=0)
            age = (n - slot).total_seconds()
            if slot == done or age < 10: continue
            try: ok = self.check(n)
            except Exception as e:
                log.exception("check failed"); ok = False
                with self.lock: self.error = str(e)
            if ok:
                done, self.fails = slot, 0
            elif age > 300:                       # give up on this candle after 5 minutes
                done = slot; self.fails += 1
                if self.fails >= 2 and self.warned != n.date():
                    self.warned = n.date()
                    telegram("Agent warning: no fresh candles for 2 checks. Alerts may be missed. "
                             "Ignore this on a market holiday.")
            else: time.sleep(20)


def run_test(a, sym, kind="chart"):
    """Backtest in the background: a year of candles takes a while, longer than a web request should."""
    try:
        days = 59 if a.feed.name == "yahoo" else 365
        df = feeds.closed_only(feeds.clean(a.feed.candles(sym, days), CLOSING_BAR)); short = getattr(a.feed, "short", False)
        if len(set(df.index.date)) < 15: raise RuntimeError("fewer than 15 sessions of history")
        if kind == "seller":
            vix = a.feed.vix_history(days) if hasattr(a.feed, "vix_history") else None
            short = short or getattr(a.feed, "short", False)
            if vix is not None: vix = feeds.closed_only(feeds.clean(vix, CLOSING_BAR))
            rep = seller.report(df, vix, sym); m = a.market.get(sym) or {}
            if m.get("iv") and m.get("vix"): rep["live_ratio"] = round(m["iv"]/m["vix"], 2)
        else: rep = dict(backtest.report(df, sym)[0], kind="chart")
        out = dict(state="done", source=a.source(sym), short=short, **rep)
    except Exception as e:
        log.exception("backtest"); out = dict(state="failed", symbol=sym, kind=kind, error=str(e)[:300])
    with a.lock: a.tests[f"{sym}:{kind}"] = out


def diagnose(a):
    """Plain-language data check for the page. Each line is [status, text]; status is ok, warn or bad."""
    out, n = [], feeds.now()
    add = lambda st, t: out.append([st, t])
    live = n.weekday() < 5 and dt.time(9, 32) <= n.time() <= dt.time(15, 30)
    for sym in SYMBOLS:
        try:
            df = feeds.closed_only(feeds.clean(a.feed.candles(sym), CLOSING_BAR), n)
            if df.empty: raise RuntimeError("no closed candles")
        except Exception as e: add("bad", f"{sym} candles: {e}"); continue
        late = live and n - df.index[-1].to_pydatetime() > dt.timedelta(minutes=32)
        add("bad" if late else "ok", f"{sym} candles: {len(df)}, last {df.index[-1]:%d %b %H:%M} at {df.close.iloc[-1]:,.0f}" + (" (late)" if late else ""))
        if a.source(sym) == "futures": add("warn", f"{sym}: index candles unavailable, using futures prices")
        if not a.opt: add("bad", f"{sym} options: this feed has no option chain"); continue
        try: ch = a.opt.chain(sym, df.close.iloc[-1], n)
        except Exception as e: add("bad", f"{sym} options: {e}"); continue
        add("ok", f"{sym} options: {len(ch.K)} strikes, expiry {ch.expiry:%d %b}, PCR {ch.pcr or 0:.2f}, IV {100*ch.atm_iv:.1f}%")
        add("ok" if ch.prev else "warn", f"{sym} previous OI: " + ("available" if ch.prev else "missing, will use the app's own readings"))
        two = sum(1 for k in ch.K for t in ("CE", "PE") if ch.rows[k][t]["bid"] and ch.rows[k][t]["ask"]) / (2*len(ch.K))
        add("ok" if two > .7 else "bad" if live else "warn", f"{sym} bid/ask: {two:.0%} of contracts" + ("" if two > .7 or live else " (normal when the market is closed)"))
        add("ok" if ch.vix else "warn", f"India VIX: {ch.vix:.1f}" if ch.vix else "India VIX: missing")
    if not live: add("warn", "Market is closed. Run this again after 9:35 on a trading day to confirm live data.")
    return out


agent = Agent()


@asynccontextmanager
async def lifespan(_):
    threading.Thread(target=agent.loop, daemon=True).start()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def auth(pin):
    want = os.getenv("APP_PIN", "")
    if len(want) < 6: raise HTTPException(503, "Set APP_PIN (6+ characters) on the server")
    if not hmac.compare_digest((pin or "").encode(), want.encode()):
        time.sleep(1); raise HTTPException(401, "Wrong PIN")


@app.get("/")
def page(): return FileResponse(HERE / "index.html")


@app.get("/api/status")
def status(x_pin: str = Header(None)):
    auth(x_pin)
    with agent.lock:
        return dict(running=agent.running, feed=agent.feed.name, checked=agent.checked, error=agent.error,
                    symbols=SYMBOLS, last_bar=agent.last_bar, market=agent.market, context=agent.context, filter=FILTER_ON, events=events.upcoming(feeds.now()), gate=GATE_ON, source={x: agent.source(x) for x in SYMBOLS}, alerts=agent.alerts[:50],
                    telegram=bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID")))


@app.get("/api/chart")
def chart(symbol: str, days: int = 2, x_pin: str = Header(None)):
    auth(x_pin)
    if symbol not in SYMBOLS: raise HTTPException(404, "Unknown symbol")
    try: return agent.chart(symbol, max(1, min(days, 5)))
    except Exception as e: raise HTTPException(502, f"Chart: {e}")


KINDS = ("chart", "seller")


@app.get("/api/backtest")
def get_test(symbol: str, kind: str = "chart", x_pin: str = Header(None)):
    auth(x_pin)
    with agent.lock: return agent.tests.get(f"{symbol}:{kind}") or {"state": "none"}


@app.post("/api/backtest")
def start_test(symbol: str, kind: str = "chart", x_pin: str = Header(None)):
    auth(x_pin)
    if symbol not in SYMBOLS or kind not in KINDS: raise HTTPException(404, "Unknown test")
    with agent.lock:
        if any(t["state"] == "running" for t in agent.tests.values()): raise HTTPException(409, "A test is already running")
        agent.tests[f"{symbol}:{kind}"] = {"state": "running", "symbol": symbol, "kind": kind}
    threading.Thread(target=run_test, args=(agent, symbol, kind), daemon=True).start()
    return {"state": "running"}


@app.post("/api/{action}")
def act(action: str, x_pin: str = Header(None)):
    auth(x_pin)
    if action in ("start", "stop"):
        with agent.lock: agent.running = action == "start"; agent.save()
        return {"running": agent.running}
    if action == "check": return {"lines": diagnose(agent)}
    if action == "test": return {"sent": telegram("Test: Nifty setup agent can reach you.")}
    raise HTTPException(404)
