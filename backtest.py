"""python backtest.py --symbol NIFTY --days 365      or      python backtest.py --csv nifty15.csv

Enters at the next candle's open. If stop and target fall in one candle, counts the stop. Squares off at
the day's last candle. Each trade is compared with random entries: same side, same time of day, same stop
distance, other days. Index points only: no option premium is modelled.
"""
import argparse, datetime as dt
import numpy as np
import pandas as pd
from detector import scan, Rules
import events, feeds
from market import Market

COST = {"NIFTY": 2.0, "BANKNIFTY": 5.0}


class Sim:
    def __init__(self, df, rr, cost):
        self.o, self.h, self.l, self.c = (df[x].to_numpy(float) for x in ("open", "high", "low", "close"))
        self.rr, self.cost = rr, cost; d = df.index.date
        self.end = np.zeros(len(df), int); e = len(df) - 1           # last candle of each candle's day
        for i in range(len(df) - 1, -1, -1):
            if i < len(df) - 1 and d[i] != d[i+1]: e = i
            self.end[i] = e
        self.closes = sorted(set(self.end.tolist())); self.rank = {e: k for k, e in enumerate(self.closes)}
        self.slot = df.index.hour*100 + df.index.minute

    def trade(self, i, d, stop):
        """Enter at candle i's open in direction d. Returns (exit, result, last candle, points, R)."""
        e, j1 = self.o[i], self.end[i] + 1; risk = (e - stop)*d; tgt = e + d*self.rr*risk
        bad = self.l[i:j1] <= stop if d > 0 else self.h[i:j1] >= stop
        good = self.h[i:j1] >= tgt if d > 0 else self.l[i:j1] <= tgt
        a = int(bad.argmax()) if bad.any() else 10**9; b = int(good.argmax()) if good.any() else 10**9
        if a <= b and a < 10**9:
            j = i + a; x, res = (min(self.o[j], stop) if d > 0 else max(self.o[j], stop)), "stop"
        elif b < 10**9: j, x, res = i + b, tgt, "target"
        else: j = j1 - 1; x, res = self.c[j], "day end"
        p = (x - e)*d - self.cost
        return x, res, j, p, p/risk

    def held(self, i, d, stop, sessions=3):
        """Did the index finish the 3rd later session on the right side of the stop? None if not known yet."""
        k = self.rank[self.end[i]] + sessions
        return None if k >= len(self.closes) else bool((self.c[self.closes[k]] - stop)*d > 0)


def run(df, rules=None, cost=2.0, first="09:30", last="14:45", allow=None):
    r = rules or Rules(); sim = Sim(df, r.rr, cost); rows, busy = [], {}
    for s in scan(df, r):
        if s.stage != "ENTRY" or s.i + 1 >= len(df): continue
        t = df.index[s.i]
        if not first <= t.strftime("%H:%M") <= last: continue
        if df.index[s.i+1].date() != t.date() or busy.get(s.setup, -1) > s.i: continue
        if allow and not allow(s): continue
        d = -1 if s.side == "SHORT" else 1
        if (sim.o[s.i+1] - s.stop)*d <= 0: continue
        x, res, j, p, R = sim.trade(s.i+1, d, s.stop); busy[s.setup] = j; e = sim.o[s.i+1]
        rows.append(dict(i=s.i+1, signal=t, setup=s.setup, side=s.side, entry=round(e, 2), stop=s.stop,
                         target=round(e + d*r.rr*(e - s.stop)*d, 2), exit=round(x, 2), result=res,
                         points=round(p, 1), R=round(R, 2), held=sim.held(s.i+1, d, s.stop)))
    return pd.DataFrame(rows)


def compare(df, trades, rr=2.0, cost=2.0, per=60, sets=2000, seed=7):
    """Random entries matched to each trade. Returns their average R, held rate and the luck probability."""
    if trades.empty: return None
    sim, g = Sim(df, rr, cost), np.random.default_rng(seed); pool, held = [], []
    for t in trades.itertuples():
        d = 1 if t.side == "LONG" else -1; f = abs(t.entry - t.stop)/t.entry
        c = np.flatnonzero(sim.slot == sim.slot[t.i]); c = c[c != t.i]
        if not len(c): continue
        c = g.choice(c, min(per, len(c)), replace=False); st = [sim.o[k]*(1 - d*f) for k in c]
        pool.append(np.array([sim.trade(k, d, s)[4] for k, s in zip(c, st)]))
        held += [x for x in (sim.held(k, d, s) for k, s in zip(c, st)) if x is not None]
    if not pool: return None
    draws = np.mean([g.choice(p, sets) for p in pool], axis=0)
    return dict(avg_R=float(np.mean([p.mean() for p in pool])), held=float(np.mean(held)) if held else None,
                luck=float((draws >= trades.R.mean()).mean()))


def stats(t):
    if t.empty: return dict(trades=0)
    q = t.R.cumsum(); h = t.held.dropna(); half = len(t)//2
    return dict(trades=len(t), win=round(100*float((t.points > 0).mean())), avg_R=round(float(t.R.mean()), 2),
                points=round(float(t.points.sum())), drawdown_R=round(float((q.cummax().clip(lower=0) - q).max()), 1),
                held=round(100*float(h.astype(bool).mean())) if len(h) else None,
                halves=[round(float(x.R.mean()), 2) for x in (t[:half], t[half:]) if len(x)])


def verdict(s, b):
    if s["trades"] < 100 or not b: return "TOO FEW", f"Only {s['trades']} trades. At least 100 are needed to judge."
    if s["avg_R"] <= 0: return "NO EDGE", "Loses money after costs." if s["avg_R"] < -.02 else "About break-even after costs."
    # 1%, not the usual 5%: four rows on two indices give luck eight chances to look like skill
    if b["luck"] > .01: return "NO CLEAR EDGE", f"Random entries did as well {100*b['luck']:.0f}% of the time."
    if min(s["halves"]) <= 0: return "UNSTABLE", "Beat random entries overall, but lost money in one half of the period."
    return "PROMISING", f"Random entries did as well only {100*b['luck']:.0f}% of the time, and both halves made money."


def report(df, symbol="NIFTY", cost=None):
    cost = COST.get(symbol, 2.0) if cost is None else cost; rr = Rules().rr; mk = Market(df)
    def allow(s):
        at = df.index[s.i].to_pydatetime() + dt.timedelta(minutes=15)
        return not mk.blocks(s.i, s.side) and not events.check(at, symbol)[0]
    base, filt = run(df, cost=cost), run(df, cost=cost, allow=allow); rows = []
    parts = [("All setups", base), ("After trend and event filters", filt)]
    if len(base): parts += [(n, base[base.setup == k]) for k, n in (("OB", "Order block only"), ("MODEL", "One Setup only"))]
    for name, t in parts:
        s, b = stats(t), compare(df, t, rr, cost); v, why = verdict(s, b)
        rows.append(dict(name=name, **s, random=b and {k: x if x is None else round(x, 3) for k, x in b.items()}, verdict=v, why=why))
    days = len(set(df.index.date))
    return dict(symbol=symbol, start=str(df.index[0].date()), end=str(df.index[-1].date()), sessions=days,
                missing=max(0, days*25 - len(df)), cost=cost, rows=rows), base


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--csv"); a.add_argument("--symbol", default="NIFTY"); a.add_argument("--days", type=int, default=365)
    a.add_argument("--cost", type=float); a.add_argument("--closing-bar", action="store_true"); a.add_argument("--out", default="trades.csv")
    a = a.parse_args()
    raw = feeds.read_csv(a.csv) if a.csv else feeds.get_feed().candles(a.symbol, a.days)
    rep, t = report(feeds.closed_only(feeds.clean(raw, a.closing_bar)), a.symbol, a.cost)
    print(f"{rep['symbol']} {rep['start']} to {rep['end']}, {rep['sessions']} sessions")
    for x in rep["rows"]: print("\n" + "\n  ".join([x["name"]] + [f"{k}: {v}" for k, v in x.items() if k != "name"]))
    t.to_csv(a.out, index=False)
