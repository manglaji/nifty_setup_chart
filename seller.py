"""Directional premium-selling test. A chart setup gives the direction, then ONE option is sold at about 65 points:
a put for a LONG setup, a call for a SHORT one. It is booked when its premium falls 20 points, or closed at the stop,
or after 3 sessions. Each trade is compared with selling the same side at the same time of day on random other days,
so any difference comes from the setup's direction and timing, not from selling premium in general.

Real past option prices are not available here, so premiums are ESTIMATED from India VIX. VIX usually overstates
short-dated option prices, so the main case uses 85% of VIX and the lean case 75%. Strikes are picked to give the
wanted premium, so a lower estimate means strikes closer to the index, not a smaller credit. Skew is ignored.
Exits are checked on every 15-minute candle. Points per unit.
"""
import datetime as dt, math
import numpy as np
import pandas as pd
import events
from detector import scan
from market import Market

DIST = 0.015            # range table: 1.5%, about 375 points at 25,000
PREMIUM = 65.0          # sell each option at about this premium
BOOK = 20.0             # buy it back when its premium has fallen this much
HOLD = 3                # last exit: end of this many sessions after entry
STOPS = [("No stop", None), ("Stop at 20 up", 20.0), ("Stop at 40 up", 40.0), ("Stop when it doubles", "double")]
DAYTIME = 0.58          # share of a day's variance that happens in market hours; the rest comes overnight
CASES = {"main": 0.85, "lean": 0.75}
LEG_COST = {"NIFTY": 2.0, "BANKNIFTY": 5.0}      # points per leg, in and out, charges and slippage
_X = np.linspace(-9, 9, 18001); _Y = np.array([0.5*(1 + math.erf(x/math.sqrt(2))) for x in _X])
_cdf = lambda x: np.interp(x, _X, _Y)            # normal distribution by table: fast, and accurate to 0.001 points


def option(F, K, T, v, call):
    F, T, v = np.broadcast_arrays(*(np.asarray(x, float) for x in (F, T, v)))
    s = np.maximum(v*np.sqrt(np.maximum(T, 1e-9)), 1e-9); d = np.log(F/K)/s + s/2
    c = F*_cdf(d) - K*_cdf(d - s)
    return np.maximum(c if call else c - F + K, 0)


class Data:
    def __init__(self, df, vix, symbol):
        self.df, self.symbol, self.mk = df, symbol, Market(df); self.dates = [df.index[a].date() for a in self.mk.start]
        self.end = [b - 1 for b in self.mk.start[1:]] + [len(df) - 1]; self.have = set(self.dates)
        self.o, self.h, self.l, self.c = (df[x].to_numpy(float) for x in ("open", "high", "low", "close"))
        self.step, self.cost = 50 if symbol == "NIFTY" else 100, LEG_COST.get(symbol, 2.0); self.gap = np.arange(len(self.dates)); self._ahead = {}
        mins = df.index.hour*60 + df.index.minute - 555          # share of today's variance still to come, at each open and close
        self.lo, self.lc = (DAYTIME*np.clip(1 - np.asarray(mins + e, float)/375, 0, None) for e in (0, 15))
        self.slots = {t: np.array([i for i in np.flatnonzero(df.index.time == t)]) for t in set(df.index.time)}
        if vix is not None:             # the last VIX known when each candle closed, never older than a day or so
            v = vix.close.reindex(df.index.union(vix.index)).ffill(limit=40).reindex(df.index); self.v = v.to_numpy(float)/100
        else:                           # stand-in: the index's own movement over the previous 10 sessions
            c = np.log(df.close.to_numpy(float)); r2 = np.diff(c, prepend=c[0])**2; self.v = np.full(len(df), np.nan)
            for k in range(10, len(self.dates)):
                a, b = self.mk.start[k-10], self.mk.start[k]
                self.v[b:self.end[k]+1] = math.sqrt(r2[a:b].sum()/10*252)

    def ten(self, k):
        c = [i for i in range(self.mk.start[k], self.end[k]+1) if self.df.index[i].time() == dt.time(9, 45)]
        return c[0] if c else None

    def ahead(self, exp):
        """Session number of an expiry, counting on past the end of the data if needed."""
        if exp not in self._ahead:
            if exp <= self.dates[-1]: n = sum(x <= exp for x in self.dates) - 1
            else:
                n, x = len(self.dates) - 1, self.dates[-1]
                while x < exp: x += dt.timedelta(days=1); n += events.trading(x)
            self._ahead[exp] = n
        return self._ahead[exp]

    def is_session(self, d): return d in self.have if self.dates[0] <= d <= self.dates[-1] else events.trading(d)

    def expiry(self, d):
        """First expiry on or after d: weekly Tuesday for NIFTY, last Tuesday for BANKNIFTY, earlier if a holiday."""
        t = d - dt.timedelta(days=7)
        while True:
            t += dt.timedelta(days=(1 - t.weekday()) % 7 or 7); x = t
            if self.symbol != "NIFTY" and (t + dt.timedelta(days=7)).month == t.month: continue
            while not self.is_session(x): x -= dt.timedelta(days=1)
            if x >= d: return x

    def years(self, i, exp):
        """Trading time left at candle i's close: weekends are not free decay, and overnight moves count."""
        return (self.ahead(exp) - self.mk.day[i] + self.lc[i])/252


def pick_strike(S, T, v, call, step):
    """The listed strike whose estimated premium is nearest the wanted one."""
    k = np.arange(1, 121)*step; base = round(S/step)*step; K = base + k if call else base - k; K = K[K > 0]
    p = option(S, K, T, v, call); j = int(np.abs(p - PREMIUM).argmin()); return float(K[j]), float(p[j])


def sell(D, i, call, f):
    """Sell one option at candle i's close. Returns {stop name: (points, exit candle, kind, worst open)} and the strike distance."""
    k = D.mk.day[i]
    if k + HOLD >= len(D.dates) or not np.isfinite(D.v[i]): return None
    j = D.end[k+HOLD]; exp = D.expiry(D.dates[k+HOLD]); x = slice(i+1, j+1); S = D.c[i]
    iv = pd.Series(D.v[i:j+1]).ffill().to_numpy()*f; K, credit = pick_strike(S, D.years(i, exp), iv[0], call, D.step)
    n = np.array([D.gap[D.mk.day[q]] for q in range(i+1, j+1)]); e = D.ahead(exp); Ts, Tc = (e - n + D.lo[x])/252, (e - n + D.lc[x])/252
    val = lambda F, T: option(F, K, T, iv[1:], call); up, dn = (D.h[x], D.l[x]) if call else (D.l[x], D.h[x])
    first, bad, good, last = val(D.o[x], Ts), val(up, Ts), val(dn, Tc), val(D.c[x], Tc); out = {}
    goal = max(credit - BOOK, .05); hg = np.flatnonzero(np.minimum(good, first) <= goal); b = hg[0] if len(hg) else 10**9
    for name, stop in STOPS:
        limit = np.inf if stop is None else credit + (credit if stop == "double" else stop)
        hs = np.flatnonzero(np.maximum(bad, first) >= limit); a = hs[0] if len(hs) else 10**9
        if a == b == 10**9: end, px, kind = len(last) - 1, float(last[-1]), "time"
        elif b < a or (a == b and first[a] <= goal): end, px, kind = b, float(min(goal, first[b])), "booked"
        else: end, px, kind = a, float(max(limit, first[a])), "stopped"          # both in one candle counts as the stop
        out[name] = (credit - px - D.cost, i + 1 + int(end), kind, credit - max([px] + ([float(last[:end].max())] if end else [])))
    return out, abs(K - S), credit


class Book:
    """Outcome of selling at any candle, worked out once and remembered."""
    def __init__(self, D): self.D, self.mem = D, {}
    def get(self, i, call, case="main"):
        key = (i, call, case)
        if key not in self.mem: self.mem[key] = sell(self.D, i, call, CASES[case])
        return self.mem[key]


def day_table(D):
    """One row per session, for the range table: was it calm at 10:00, and did the index stay within DIST?"""
    rows, idx = [], D.df.index; c, h, l = D.c, D.h, D.l
    for k in range(len(D.dates)):
        i = D.ten(k)
        if i is None: continue
        m = D.mk.at(i)
        if m is None: continue
        when = idx[i].to_pydatetime() + dt.timedelta(minutes=15); g = D.mk.g; last = events.step(D.dates[k], HOLD); why = []
        if m["trend"]: why.append("trend")
        if abs(m["gap"]) >= g.gap_atr*m["atr"] or m["range"] >= g.range_atr*m["atr"]: why.append("big move")
        if events.check(when, D.symbol)[0] or any(when < e and e.date() <= last for e, _ in events.EVENTS): why.append("event")
        r = dict(i=i, date=D.dates[k], why=why, calm=not why, net=m["net"]); S = c[i]
        for n in (1, 2, 3):
            if k + n < len(D.dates):
                e = D.end[k+n]; r[f"in{n}"] = abs(c[e]/S - 1) <= DIST
                r[f"stay{n}"] = bool(h[i+1:e+1].max() <= S*(1+DIST) and l[i+1:e+1].min() >= S*(1-DIST))
        rows.append(r)
    return pd.DataFrame(rows)


def guides(D, days):
    """Ways of choosing the direction: name -> [(candle, sell a call?)]."""
    sig = [s for s in scan(D.df) if s.stage == "ENTRY" and dt.time(9, 30) <= D.df.index[s.i].time() <= dt.time(14, 45)]
    def ok(s): return not D.mk.blocks(s.i, s.side) and not events.check(D.df.index[s.i].to_pydatetime() + dt.timedelta(minutes=15), D.symbol)[0]
    pick = lambda f: [(s.i, s.side == "SHORT") for s in sig if f(s)]
    return {"All setups": pick(lambda s: True), "Setups after the filters": pick(ok), "Order block only": pick(lambda s: s.setup == "OB"),
            "One Setup only": pick(lambda s: s.setup == "MODEL"), "10-session trend, no setup": [(int(x.i), x.net < 0) for x in days.itertuples()]}


def test_guide(B, entries, seed=11, sets=4000, per=80):
    """Trade each entry with at most one open position per side, under every stop, against random days."""
    D, g = B.D, np.random.default_rng(seed); rows = []
    for name, _ in STOPS:
        busy, T, pools = {}, [], []
        for i, call in entries:
            if busy.get(call, -1) >= i: continue
            a, z = B.get(i, call), B.get(i, call, "lean")
            if not a or not z: continue
            x = a[0][name]; busy[call] = x[1]; T.append((x[0], z[0][name][0], x[2], x[3], D.dates[D.mk.day[i]], a[1], a[2]))
            c = D.slots[D.df.index[i].time()]; c = c[c != i]; c = g.choice(c, min(per, len(c)), replace=False)
            pools.append(np.array([o[0][name][0] for o in (B.get(int(q), call) for q in c) if o]))
        if not T: rows.append(dict(stop=name, trades=0)); continue
        p, z = np.array([t[0] for t in T]), np.array([t[1] for t in T]); w, q = p[p > 0], p[p <= 0]; f = lambda v: round(float(v), 1)
        good = [(v, u) for v, u in zip(p, pools) if len(u)]; draws = np.mean([g.choice(u, sets) for _, u in good], axis=0); eq = np.cumsum(p); k = int(p.argmin()); half = len(p)//2
        rows.append(dict(stop=name, trades=len(p), win=round(100*len(w)/len(p)), need=round(100*-q.mean()/(w.mean() - q.mean())) if len(w) and len(q) else None,
            avg=f(p.mean()), lean=f(z.mean()), random=f(draws.mean()), luck=round(float((draws >= np.mean([v for v, _ in good])).mean()), 4),
            booked=round(100*sum(t[2] == "booked" for t in T)/len(T)), worst=round(float(p.min())), worst_day=str(T[k][4]), worst_open=round(min(t[3] for t in T)),
            drawdown=round(float((np.maximum.accumulate(np.r_[0, eq])[1:] - eq).max())), total=round(float(p.sum())),
            halves=[f(v.mean()) for v in (p[:half], p[half:]) if len(v)], away=round(float(np.mean([t[5] for t in T]))), credit=f(np.mean([t[6] for t in T]))))
    return rows


def verdict(rows, proxy=False):
    """One verdict per guide. It must beat random days under most stops, not just the luckiest one."""
    n = min(r["trades"] for r in rows)
    if n < 60: return "TOO FEW", f"Only {n} trades. At least 60 are needed."
    beat = sum(r["luck"] <= .01 for r in rows); better = sum(r["avg"] > r["random"] for r in rows)
    pays = sum(r["lean"] > 0 and r["avg"] > 0 and min(r["halves"]) > 0 for r in rows)
    if beat >= 3 and pays >= 3 and not proxy: return "PROMISING", "Direction beat random days under most stops, and it still paid with lower premiums."
    if beat >= 3: return "HELPS", "Direction beat random days under most stops, but the profit is not solid" + (" (premiums guessed)." if proxy else ".")
    near = sum(r["luck"] <= .05 for r in rows)
    if better >= 3 and near >= 2: return "WEAK HINT", "Better than random days, but one year is not enough to be sure."
    if better >= 3: return "UNCLEAR", "Slightly better than random days, but well within luck."
    return "NO HELP", "Direction did no better than selling the same option on random days."


def report(df, vix, symbol="NIFTY"):
    D = Data(df, vix, symbol); days = day_table(D)
    if days.empty: raise RuntimeError("not enough history")
    B, proxy, rows = Book(D), vix is None, []
    for name, entries in guides(D, days).items():
        x = test_guide(B, entries); v = verdict(x, proxy); rows.append(dict(name=name, stops=x, verdict=v[0], why=v[1]))
    has = lambda w: days[days.why.map(lambda x: w in x)]
    pct = lambda s: None if not len(s.dropna()) else round(100*float(s.dropna().astype(bool).mean()))
    groups = [("All days", days), ("Calm days", days[days.calm]), ("Strong trend", has("trend")), ("Big gap or range", has("big move")), ("Event in the hold", has("event"))]
    ranges = [dict(name=n, days=len(x), inside=[pct(x[f"in{k}"]) if f"in{k}" in x else None for k in (1, 2, 3)],
                   stayed=[pct(x[f"stay{k}"]) if f"stay{k}" in x else None for k in (1, 2, 3)]) for n, x in groups]
    return dict(kind="seller", symbol=symbol, start=str(D.dates[0]), end=str(D.dates[-1]), sessions=len(D.dates), proxy=proxy,
                distance=round(float(df.close.iloc[-1])*DIST), premium=PREMIUM, book=BOOK, hold=HOLD, vix=round(float(np.nanmean(D.v))*100, 1),
                cost=D.cost, ranges=ranges, rows=rows)
