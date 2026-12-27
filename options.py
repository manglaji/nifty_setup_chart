"""Option-chain checks for a premium seller. Every setup must pass these before it is alerted.

A SHORT setup is tested as a bear call spread, a LONG setup as a bull put spread.
All premiums and P&L are in index points per unit; multiply by the lot size for rupees.
"""
from dataclasses import dataclass
import bisect, datetime as dt, math, time


@dataclass
class Gate:
    min_score: float = 0.60        # share of available checks that must pass
    min_direction: float = 0.50    # OI flow, PCR trend and 5-day trend must average this
    min_checks: int = 6            # fewer than this and the setup is UNTESTED
    min_dte: int = 2               # calendar days to expiry of the contract tested
    max_delta: float = 0.30        # short strike's delta
    width_pct: float = 0.8         # wing distance, % of spot
    min_credit: float = 0.12       # credit / width; below this is a veto
    shock_pct: float = 1.0         # adverse overnight move
    iv_jump: float = 0.20          # with implied volatility up by this fraction
    max_loss_x: float = 2.0        # stressed loss allowed, as a multiple of credit
    vix_veto: float = 10.0         # India VIX up this % on the day is a veto
    hold_days: float = 3.0         # longest expected hold
    strangle_pct: float = 1.5      # reference short strangle, about 375 points on NIFTY


SQ = math.sqrt
N = lambda x: 0.5 * (1 + math.erf(x / SQ(2)))
SIGN = {"SHORT": 1, "LONG": -1}


def price(F, K, T, v, kind):                       # Black-76, zero rate over these horizons
    if T <= 0 or v <= 0: return max(F-K, 0) if kind == "CE" else max(K-F, 0)
    d1 = math.log(F/K) / (v*SQ(T)) + v*SQ(T)/2
    call = F*N(d1) - K*N(d1 - v*SQ(T))
    return call if kind == "CE" else call - F + K


def delta(F, K, T, v, kind):
    d = N(math.log(F/K) / (v*SQ(T)) + v*SQ(T)/2)
    return d if kind == "CE" else d - 1


def implied(p, F, K, T, kind):
    if p <= price(F, K, T, 1e-6, kind) + 0.02: return None
    lo, hi = 0.01, 3.0
    if p >= price(F, K, T, hi, kind): return None
    for _ in range(60):
        m = (lo+hi)/2
        lo, hi = (m, hi) if price(F, K, T, m, kind) < p else (lo, m)
    return (lo+hi)/2


class Chain:
    """rows: {strike: {"CE": quote, "PE": quote}}, quote = dict(ltp, bid, ask, oi, vol)"""
    def __init__(self, symbol, at, expiry, rows, vix=None, vix_chg=None):
        self.prev = None               # previous-session OI, when the broker supplies it
        self.symbol, self.at, self.expiry, self.vix, self.vix_chg = symbol, at, expiry, vix, vix_chg
        self.rows = {k: v for k, v in sorted(rows.items()) if "CE" in v and "PE" in v}
        self.K = list(self.rows)
        if len(self.K) < 10: raise ValueError("option chain too thin")
        if sum(self.oi(k, "CE") + self.oi(k, "PE") for k in self.K) <= 0: raise ValueError("chain has no open interest")
        end = dt.datetime.combine(expiry, dt.time(15, 30))
        self.T = max((end - at).total_seconds(), 60) / (365*86400)
        both = [k for k in self.K if self.mid(k, "CE") and self.mid(k, "PE")]
        if not both: raise ValueError("no two-sided strikes")
        self.atm = min(both, key=lambda k: abs(self.mid(k, "CE") - self.mid(k, "PE")))
        self.F = self.atm + self.mid(self.atm, "CE") - self.mid(self.atm, "PE")   # put-call parity
        self.straddle = self.mid(self.atm, "CE") + self.mid(self.atm, "PE")
        ivs = [x for x in (self.iv(self.atm, "CE"), self.iv(self.atm, "PE")) if x]
        if not ivs: raise ValueError("cannot imply volatility")
        self.atm_iv = sum(ivs)/len(ivs)

    def oi(self, k, t): return self.rows[k][t].get("oi") or 0
    def mid(self, k, t):
        q = self.rows[k][t]; b, a = q.get("bid"), q.get("ask")
        return (b+a)/2 if b and a and a >= b else q.get("ltp") or 0
    def iv(self, k, t): return implied(self.mid(k, t), self.F, k, self.T, t)
    def vol(self, k, t): return self.iv(k, t) or self.atm_iv

    @property
    def pcr(self):
        c = sum(self.oi(k, "CE") for k in self.K)
        return sum(self.oi(k, "PE") for k in self.K) / c if c else None

    def wall(self, t):
        side = [k for k in self.K if (k >= self.F if t == "CE" else k <= self.F)]
        return max(side, key=lambda k: self.oi(k, t)) if side else None

    @property
    def max_pain(self):
        return min(self.K, key=lambda s: sum(self.oi(k, "CE")*max(s-k, 0) + self.oi(k, "PE")*max(k-s, 0) for k in self.K))

    def nearest(self, x): return min(self.K, key=lambda k: abs(k-x))

    def snapshot(self):
        return dict(at=str(self.at)[:19], expiry=str(self.expiry), pcr=self.pcr,
                    oi={str(k): [self.oi(k, "CE"), self.oi(k, "PE")] for k in self.K})


def flow(chain, base):
    """Net change in call and put OI since `base`, on strikes present in both snapshots."""
    if not base or base["expiry"] != str(chain.expiry): return None
    if (chain.at - dt.datetime.fromisoformat(base["at"])).total_seconds() < 1500: return None
    ks = [k for k in chain.K if str(k) in base["oi"]]
    if len(ks) < 10: return None
    b = base["oi"]; c0 = sum(b[str(k)][0] for k in ks); p0 = sum(b[str(k)][1] for k in ks)
    if not c0 or not p0: return None
    dc = sum(chain.oi(k, "CE") for k in ks) - c0; dp = sum(chain.oi(k, "PE") for k in ks) - p0
    return dict(calls=dc, puts=dp, net=(dc-dp)/(c0+p0), pcr0=p0/c0, pcr1=(p0+dp)/(c0+dc) if c0+dc else None)


def realised_vol(closes_by_day):
    """Close-to-close 15m variance including overnight gaps, annualised over 252 sessions."""
    flat = [c for day in closes_by_day for c in day]
    if len(closes_by_day) < 5: return None
    r = [math.log(b/a) for a, b in zip(flat, flat[1:])]
    return SQ(sum(x*x for x in r) / len(closes_by_day) * 252)


def build_spread(ch, sig, g):
    t = "CE" if sig.side == "SHORT" else "PE"; s = SIGN[sig.side]
    ks = [k for k in (ch.K if s > 0 else ch.K[::-1])
          if (k - sig.stop)*s >= 0 and (k - ch.F)*s > 0 and ch.mid(k, t) > 0
          and abs(delta(ch.F, k, ch.T, ch.vol(k, t), t)) <= g.max_delta]
    if not ks: return None
    short = ks[0]; long = ch.nearest(short + s*ch.F*g.width_pct/100)
    if (long-short)*s <= 0 or not ch.mid(long, t): return None
    a, b = ch.rows[short][t], ch.rows[long][t]
    sell, buy = a.get("bid") or a["ltp"], b.get("ask") or b["ltp"]       # cross the spread: worst fill
    return dict(type=t, short=short, long=long, width=abs(long-short), credit=sell-buy,
                slip=(ch.mid(short, t)-ch.mid(long, t)) - (sell-buy),
                delta=delta(ch.F, short, ch.T, ch.vol(short, t), t))


def value(ch, legs, move_pct, iv_jump, days):
    """Cost to close `legs` [(strike, type, qty sold)] after a move, an IV jump and `days` passing."""
    F = ch.F*(1 + move_pct/100); T = max(ch.T - days/365, 0)
    return sum(q*price(F, k, T, ch.vol(k, t)*(1+iv_jump), t) for k, t, q in legs)


def evaluate(sig, ch, base=None, closes_by_day=None, gate=None):
    g = gate or Gate(); s = SIGN[sig.side]; checks, veto = [], []
    def add(name, score, text): checks.append(dict(name=name, score=score, text=text))
    sp = build_spread(ch, sig, g)
    out = dict(expiry=str(ch.expiry), forward=round(ch.F, 1), pcr=ch.pcr and round(ch.pcr, 2), atm_iv=round(100*ch.atm_iv, 1),
               straddle=round(ch.straddle, 1), call_wall=ch.wall("CE"), put_wall=ch.wall("PE"),
               max_pain=ch.max_pain, vix=ch.vix, vix_chg=ch.vix_chg, checks=checks, veto=veto, spread=None)
    if abs(ch.F/sig.entry - 1) > 0.02: veto.append("option chain and chart price disagree")
    if (ch.expiry - ch.at.date()).days < g.min_dte: veto.append("too close to expiry")

    # --- market reads -------------------------------------------------------
    f = flow(ch, base)
    if f is None: add("OI flow", None, "no earlier snapshot yet")
    else:
        x = f["net"]*s
        add("OI flow", 1 if x > .01 else 0 if x < -.01 else .5,
            f"calls {f['calls']:+,.0f}, puts {f['puts']:+,.0f} since {base.get('label') or base['at'][5:16]}")
        ch_p = (f["pcr1"] or f["pcr0"]) - f["pcr0"]; y = -ch_p*s
        add("PCR trend", 1 if y > .03 else 0 if y < -.03 else .5, f"{f['pcr0']:.2f} to {f['pcr1'] or 0:.2f}")
    if ch.pcr:
        crowded = ch.pcr < .6 if s > 0 else ch.pcr > 1.5
        add("PCR level", 0 if crowded else 1, f"{ch.pcr:.2f}" + (", already one-sided: reversal risk" if crowded else ", not extreme"))
    if closes_by_day and len(closes_by_day) >= 5:
        last5 = [c for d in closes_by_day[-5:] for c in d]; m = sum(last5)/len(last5); gap = (last5[-1]/m - 1)*100
        add("5-day trend", 1 if gap*s < -.2 else 0 if gap*s > .2 else .5, f"price {gap:+.1f}% from its 5-day average")
    rv = realised_vol(closes_by_day[-10:]) if closes_by_day else None
    if rv: add("Premium vs movement", 1 if ch.atm_iv >= 1.1*rv else .5 if ch.atm_iv >= rv else 0,
               f"IV {100*ch.atm_iv:.1f}% vs actual {100*rv:.1f}%")
    if ch.vix_chg is not None:
        add("India VIX", 1 if ch.vix_chg < 3 else .5 if ch.vix_chg < 5 else 0, f"{ch.vix:.1f}, {ch.vix_chg:+.1f}% today")
        if ch.vix_chg >= g.vix_veto: veto.append(f"India VIX up {ch.vix_chg:.0f}% today")

    # --- the trade itself ---------------------------------------------------
    if sp is None: veto.append("no suitable strike beyond the stop")
    else:
        k, c, w = sp["short"], sp["credit"], sp["width"]
        wall = ch.wall(sp["type"]); wn = "call" if s > 0 else "put"
        add("OI wall", 1 if (k-wall)*s >= 0 else 0, f"sell {k:,.0f}, biggest {wn} OI at {wall:,.0f}")
        sd = ch.F*ch.atm_iv*SQ(min(g.hold_days/365, ch.T)); z = (k-ch.F)*s/sd
        add("Strike distance", 1 if z >= 1 else .5 if z >= .75 else 0, f"{abs(k-ch.F):,.0f} points, {z:.1f}x the expected {g.hold_days:.0f}-day move")
        if c <= 0 or c/w < g.min_credit: veto.append(f"credit too small ({c:.0f} for {w:.0f} wide)")
        else:
            legs = [(k, sp["type"], 1), (sp["long"], sp["type"], -1)]
            loss = value(ch, legs, s*g.shock_pct, g.iv_jump, 1) - c
            add("Stress loss", 1 if loss <= g.max_loss_x*c else 0,
                f"{loss:.0f} points lost if {s*g.shock_pct:+.1f}% overnight and IV +{100*g.iv_jump:.0f}% ({loss/c:.1f}x credit)")
            if sp["slip"] > .25*c: veto.append("bid-ask spread eats over a quarter of the credit")
            be = k + s*c; T, v = ch.T, ch.vol(k, sp["type"])
            pop = N((math.log(be/ch.F) + v*v*T/2)/(v*SQ(T))); pop = pop if s > 0 else 1-pop
            out["spread"] = dict(text=f"Sell {k:,.0f} {sp['type']}, buy {sp['long']:,.0f} {sp['type']}",
                short=k, long=sp["long"], type=sp["type"], credit=round(c, 1), max_loss=round(w-c, 1), breakeven=round(be, 1),
                delta=round(sp["delta"], 2), prob_profit=round(100*pop),
                stress={f"{m:+g}%": round(c - value(ch, legs, m, g.iv_jump if m*s > 0 else 0, 1), 1) for m in (-2, -1, 0, 1, 2)})
    a, b = ch.nearest(ch.F*(1-g.strangle_pct/100)), ch.nearest(ch.F*(1+g.strangle_pct/100))
    legs = [(a, "PE", 1), (b, "CE", 1)]; cr = ch.mid(a, "PE") + ch.mid(b, "CE")
    out["strangle"] = dict(put=a, call=b, credit=round(cr, 1), move=f"{-s*1.5:+g}%", pnl=round(cr - value(ch, legs, -s*1.5, g.iv_jump, 1), 1))

    way = [x["score"] for x in checks if x["name"] in ("OI flow", "PCR trend", "5-day trend") and x["score"] is not None]
    if way and sum(way)/len(way) < g.min_direction: veto.append("OI, PCR and trend mostly point the other way")
    known = [x["score"] for x in checks if x["score"] is not None]
    out["score"] = round(sum(known)/len(known), 2) if known else 0; out["known"] = len(known)
    out["status"] = ("BLOCKED" if veto else "UNTESTED" if len(known) < g.min_checks or f is None
                     else "PASSED" if out["score"] >= g.min_score else "BLOCKED")
    return out


class AngelOptions:
    """Reads the chain through an already logged-in feeds.Angel object."""
    MASTER = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"

    def __init__(self, angel, min_dte=2, band=4.0):
        self.a, self.min_dte, self.band = angel, min_dte, band
        self.day, self.contracts, self.last_call = None, {}, 0

    def load(self, today):
        if self.day == today: return
        import requests
        r = requests.get(self.MASTER, timeout=60); r.raise_for_status()
        c = {}
        for x in r.json():
            if x.get("exch_seg") == "NFO" and x.get("instrumenttype") == "OPTIDX" and x.get("name") in ("NIFTY", "BANKNIFTY"):
                e = dt.datetime.strptime(x["expiry"].title(), "%d%b%Y").date()
                c.setdefault(x["name"], {}).setdefault(e, []).append((float(x["strike"])/100, x["symbol"][-2:], str(x["token"])))
        if not c: raise RuntimeError("contract list has no index options")
        self.contracts, self.day = c, today

    def quote(self, tokens):
        time.sleep(max(0, 1.1 - (time.monotonic() - self.last_call)))      # 1 request a second
        r = self.a.api.getMarketData("FULL", tokens); self.last_call = time.monotonic()
        if not r or not r.get("status") or not r.get("data"): raise RuntimeError(f"option quotes failed: {(r or {}).get('message', 'no data')}")
        return r["data"].get("fetched") or []

    def chain(self, symbol, spot, at):
        self.load(at.date())
        exp = min(e for e in self.contracts[symbol] if (e - at.date()).days >= self.min_dte)
        want = {tok: (k, t) for k, t, tok in self.contracts[symbol][exp] if abs(k/spot - 1) <= self.band/100}
        toks, rows = list(want), {}
        for i in range(0, len(toks), 50):
            for q in self.quote({"NFO": toks[i:i+50]}):
                if str(q.get("symbolToken")) not in want: continue
                k, t = want[str(q["symbolToken"])]; d = q.get("depth") or {}
                top = lambda side: float(((d.get(side) or [{}])[0]).get("price") or 0)
                rows.setdefault(k, {})[t] = dict(ltp=float(q.get("ltp") or 0), bid=top("buy"), ask=top("sell"),
                                                 oi=float(q.get("opnInterest") or 0), vol=float(q.get("tradeVolume") or 0))
        vix = chg = None
        try:
            v = self.quote({"NSE": ["99926017"]})[0]; vix = float(v["ltp"]); pc = float(v.get("close") or 0)
            chg = round(100*(vix/pc - 1), 1) if pc else None
        except Exception: pass                                             # VIX is one check of many
        return Chain(symbol, at, exp, rows, vix, chg)
