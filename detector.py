"""Finds two setups on CLOSED candles only. No network code here.

OB   : liquidity sweep -> close through a swing (ChoCh/BOS) -> order block marked (WATCH)
       -> price returns to the block and is rejected (ENTRY)
MODEL: stop hunt -> close back through an inverted FVG or the CISD level (ENTRY)

Bullish versions are found by running the bearish logic on mirrored prices.
Every signal at candle i uses only candles 0..i.
"""
from dataclasses import dataclass, asdict
import pandas as pd


@dataclass
class Rules:
    sweep_lookback: int = 26      # candles back in which the swept swing may sit
    sweep_min_pct: float = 0.02   # swing must be exceeded by at least this % of price
    ob_context: int = 26          # sweep must be within this many candles of the break
    ob_life: int = 50             # candles an unretested order block stays valid
    model_window: int = 6         # candles allowed between stop hunt and confirmation
    buffer_pct: float = 0.01      # stop placed this % beyond the invalidation level
    max_risk_pct: float = 0.45    # skip if the stop is further than this % away
    rr: float = 2.0


@dataclass
class Signal:
    i: int
    time: str
    setup: str      # OB | MODEL
    stage: str      # WATCH | ENTRY
    side: str       # SHORT | LONG
    entry: float    # reference price: close of the signal candle (WATCH: near edge)
    stop: float
    target: float
    zone_low: float
    zone_high: float
    why: str
    swept: float = 0       # liquidity level taken
    broke: float = 0       # structure level broken (order blocks only)

    def dict(self): return asdict(self)

    @property
    def key(self): return f"{self.time}|{self.setup}|{self.stage}|{self.side}"


def _bearish(o, h, l, c, r):
    """Yield raw bearish signals: (i, setup, stage, entry, stop, zlo, zhi, facts)."""
    out, highs, lows = [], [], []      # confirmed swings as (index, price)
    broken, swept = set(), set()
    sweep = None                       # (index, swept level, extreme high)
    pending = None                     # stop hunt awaiting MODEL confirmation
    zone = None
    for i in range(len(c)):
        # 1. a swing at i-1 is confirmed only once candle i has closed
        if i >= 2:
            if h[i-1] > h[i-2] and h[i-1] >= h[i]: highs.append((i-1, h[i-1]))
            if l[i-1] < l[i-2] and l[i-1] <= l[i]: lows.append((i-1, l[i-1]))

        # 2. retest of an existing order block
        if zone:
            if c[i] > zone["hi"] or i - zone["born"] > r.ob_life:
                zone = None
            elif i > zone["born"] and h[i] >= zone["lo"]:
                if c[i] < o[i] and c[i] < zone["lo"]:
                    stop = max(zone["hi"], h[i]) + abs(c[i]) * r.buffer_pct / 100
                    out.append((i, "OB", "ENTRY", c[i], stop, zone["lo"], zone["hi"], zone["facts"]))
                    zone = None

        # 3. liquidity sweep: trades above an untouched swing high
        hit = [(j, p) for j, p in highs if j not in swept and i - j <= r.sweep_lookback
               and h[i] > p + abs(p) * r.sweep_min_pct / 100]
        for j, p in highs:
            if h[i] > p: swept.add(j)
        if hit:
            sweep = pending = (i, max(p for _, p in hit), h[i])
        elif sweep and h[i] > sweep[2]:
            sweep = (i, sweep[1], h[i])
            if pending: pending = sweep

        # 4. MODEL: close back through the inverted FVG / CISD level
        if pending:
            s, level, ext = pending
            if i - s > r.model_window:
                pending = None
            elif i > s or c[i] < o[i]:
                k = s if c[s] > o[s] else s - 1      # first candle of the up-run into the hunt
                while k > 0 and c[k-1] > o[k-1]: k -= 1
                cisd = o[k] if k >= 0 and c[k] > o[k] else None
                gaps = [(h[g-2], l[g]) for g in range(max(2, s-6), s+1) if l[g] > h[g-2]]
                gap = gaps[-1] if gaps else None
                need, name = [], []
                if gap: need.append(gap[0]); name.append("inverted FVG")
                if cisd is not None: need.append(cisd); name.append("CISD level")
                # either confirmation counts, as in the reference picture
                done = [(lv, n) for lv, n in zip(need, name) if c[i] < lv]
                if done and c[i] < o[i]:
                    top = max(h[i], gap[1] if gap else h[i])
                    zlo, zhi = gap if gap else (min(done)[0], top)
                    out.append((i, "MODEL", "ENTRY", c[i], top + abs(c[i])*r.buffer_pct/100, zlo, zhi,
                                dict(swept=level, ext=ext, confirm=" + ".join(n for _, n in done))))
                    pending = None

        # 5. structure break -> mark the order block
        prior = [(j, p) for j, p in lows if j not in broken]
        if prior and c[i] < prior[-1][1]:
            level = prior[-1][1]
            for j, p in lows:
                if c[i] < p: broken.add(j)
            if sweep and i - sweep[0] <= r.ob_context:
                k = i
                while k >= 0 and c[k] <= o[k]: k -= 1
                if k >= 0 and i - k <= 12 and h[k] > c[i]:
                    new = dict(lo=l[k], hi=h[k], born=i,
                               facts=dict(swept=sweep[1], ext=sweep[2], broke=level))
                    if c[i] < new["lo"] and (not zone or (zone["lo"], zone["hi"]) != (new["lo"], new["hi"])):
                        zone = new
                        out.append((i, "OB", "WATCH", l[k], h[k] + abs(h[k])*r.buffer_pct/100,
                                    l[k], h[k], new["facts"]))
    return out


def scan(df: pd.DataFrame, rules: Rules = None):
    """df: open/high/low/close indexed by candle START time. Returns signals in time order."""
    r = rules or Rules()
    o, h, l, c = (df[x].astype(float).tolist() for x in ("open", "high", "low", "close"))
    neg = lambda a: [-x for x in a]
    raw = [("SHORT", s) for s in _bearish(o, h, l, c, r)]
    raw += [("LONG", s) for s in _bearish(neg(o), neg(l), neg(h), neg(c), r)]
    out = []
    for side, (i, setup, stage, e, stop, zl, zh, f) in raw:
        risk = stop - e
        if risk <= 0 or risk > abs(e) * r.max_risk_pct / 100: continue
        tgt = e - r.rr * risk
        if side == "LONG":
            e, stop, tgt, zl, zh = -e, -stop, -tgt, -zh, -zl
            f = {k: (-v if isinstance(v, float) else v) for k, v in f.items()}
        hl = "high" if side == "SHORT" else "low"
        why = f"{f['swept']:,.0f} {hl} swept to {f['ext']:,.0f}; "
        why += (f"closed through {f['confirm']}" if setup == "MODEL"
                else f"structure broke at {f['broke']:,.0f}")
        if setup == "OB" and stage == "ENTRY": why += "; order block retested and rejected"
        R = lambda x: round(x, 2)
        out.append(Signal(i, str(df.index[i]), setup, stage, side, R(e), R(stop), R(tgt), R(zl), R(zh), why,
                          R(f["swept"]), R(f.get("broke", 0))))
    return sorted(out, key=lambda s: (s.i, s.setup, s.stage))
