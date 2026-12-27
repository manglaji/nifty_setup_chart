"""python backtest.py --csv nifty15.csv      or      python backtest.py --symbol NIFTY

Enters at the next candle's open. If stop and target fall in one candle, counts the stop.
Squares off at the last candle of the day. Index points only: no option premium modelled.
"""
import argparse
import pandas as pd
from detector import scan, Rules
import feeds


def run(df, rules=None, cost=2.0, first="09:30", last="14:45"):
    r = rules or Rules()
    rows, busy = [], {}
    for s in scan(df, r):
        if s.stage != "ENTRY" or s.i + 1 >= len(df): continue
        t = df.index[s.i]
        if not first <= t.strftime("%H:%M") <= last: continue
        if df.index[s.i+1].date() != t.date() or busy.get(s.setup, -1) > s.i: continue
        d = -1 if s.side == "SHORT" else 1
        e = df.open.iloc[s.i+1]; risk = (e - s.stop) * d
        if risk <= 0: continue
        tgt = e + d * r.rr * risk
        for j in range(s.i+1, len(df)):
            b = df.iloc[j]
            if (b.low <= s.stop) if d > 0 else (b.high >= s.stop):
                x, res = (min(b.open, s.stop) if d > 0 else max(b.open, s.stop)), "stop"; break
            if (b.high >= tgt) if d > 0 else (b.low <= tgt):
                x, res = tgt, "target"; break
            if j + 1 == len(df) or df.index[j+1].date() != t.date():
                x, res = b.close, "day end"; break
        busy[s.setup] = j
        pts = (x - e) * d - cost
        rows.append(dict(signal=t, setup=s.setup, side=s.side, entry=round(e, 2), stop=s.stop,
                         target=round(tgt, 2), exit=round(x, 2), result=res,
                         points=round(pts, 1), R=round(pts / risk, 2)))
    return pd.DataFrame(rows)


def summary(t):
    if t.empty: return "No trades."
    g = lambda d: pd.Series({"trades": len(d), "win_%": round(100*(d.points > 0).mean(), 1),
        "avg_R": round(d.R.mean(), 2), "total_R": round(d.R.sum(), 1), "points": round(d.points.sum()),
        "max_drawdown_R": round((d.R.cumsum().cummax().clip(lower=0) - d.R.cumsum()).max(), 1)})
    out = {f"{a} {b}": g(d) for (a, b), d in t.groupby(["setup", "side"])}
    out["ALL"] = g(t)
    return pd.DataFrame(out).T.to_string()


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--csv"); a.add_argument("--symbol", default="NIFTY")
    a.add_argument("--days", type=int, default=59); a.add_argument("--cost", type=float, default=2.0)
    a.add_argument("--closing-bar", action="store_true"); a.add_argument("--out", default="trades.csv")
    a = a.parse_args()
    raw = feeds.read_csv(a.csv) if a.csv else feeds.get_feed().candles(a.symbol, a.days)
    df = feeds.closed_only(feeds.clean(raw, a.closing_bar))
    t = run(df, cost=a.cost)
    print(f"{len(df)} candles, {df.index[0]} to {df.index[-1]}\n{summary(t)}")
    t.to_csv(a.out, index=False)
    if len(t) < 100: print(f"\nOnly {len(t)} trades: too few to judge an edge.")
