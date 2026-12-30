"""Trend and big-move filter. Uses only candles up to the moment being judged."""
from dataclasses import dataclass


@dataclass
class Limits:
    days: int = 10                 # completed sessions used to judge the trend
    efficiency: float = 0.50       # net move / total daily movement: 1 = straight line
    trend_atr: float = 2.0         # and the net move must be this many average daily ranges
    gap_atr: float = 0.50          # opening gap against the setup
    range_atr: float = 1.50        # today's range so far


class Market:
    """Daily bars built once; at(i) then describes the market as it stood when candle i closed."""
    def __init__(self, df, limits=None):
        self.g = limits or Limits(); self.o, self.h, self.l, self.c = (df[x].to_numpy(float) for x in ("open", "high", "low", "close"))
        dates = df.index.date; self.day, self.start = [], []
        for i, d in enumerate(dates):
            if not i or d != dates[i-1]: self.start.append(i)
            self.day.append(len(self.start) - 1)
        ends = self.start[1:] + [len(dates)]
        self.D = [(self.h[a:b].max(), self.l[a:b].min(), self.c[b-1]) for a, b in zip(self.start, ends)]

    def at(self, i):
        k, g = self.day[i], self.g; past = self.D[:k]
        if len(past) < g.days + 1: return None
        tr = [max(h, pc) - min(l, pc) for (h, l, _), (_, _, pc) in zip(past[1:], past)][-14:]
        atr = sum(tr) / len(tr); path = [x[2] for x in past[-g.days:]] + [self.c[i]]
        net = path[-1] - path[0]; total = sum(abs(b-a) for a, b in zip(path, path[1:])) or 1
        a = self.start[k]
        trend = (1 if net > 0 else -1) if abs(net)/total >= g.efficiency and abs(net) >= g.trend_atr*atr else 0
        return dict(trend=trend, net=net, atr=atr, gap=self.o[a] - past[-1][2], range=self.h[a:i+1].max() - self.l[a:i+1].min())

    def blocks(self, i, side):
        m = self.at(i); g = self.g
        if m is None: return []
        d, out = (1 if side == "LONG" else -1), []
        if m["trend"] == -d: out.append(f"against a strong {'up' if m['trend'] > 0 else 'down'}trend ({m['net']:+,.0f} points in {g.days} sessions)")
        if m["gap"]*d <= -g.gap_atr*m["atr"]: out.append(f"today's {m['gap']:+,.0f} point gap goes the other way")
        if m["range"] >= g.range_atr*m["atr"]: out.append(f"unusually large day: {m['range']:,.0f} points against an average of {m['atr']:,.0f}")
        return out

    def describe(self, i):
        m = self.at(i)
        if m is None: return dict(state="Not enough history yet", detail="")
        big = m["range"] >= self.g.range_atr*m["atr"]
        s = {1: "Strong uptrend", -1: "Strong downtrend", 0: "No strong trend"}[m["trend"]] + (", unusually large day" if big else "")
        return dict(state=s, risky=bool(m["trend"] or big),
                    detail=f"{m['net']:+,.0f} points in {self.g.days} sessions, today's range {m['range']:,.0f} (average {m['atr']:,.0f})")
