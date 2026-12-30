"""Kotak Neo market data: candles, option chain, quotes. Read-only.

Uses only the Trade API access token. It never logs in with TOTP/MPIN, which Kotak requires
for orders, and this file contains no order code.
"""
import os, re, datetime as dt, threading, time, urllib.parse
import pandas as pd
import requests
import feeds
from options import Chain

INDEX = {"NIFTY": ["Nifty 50", "26000"], "BANKNIFTY": ["Nifty Bank", "26009"]}
VIX = "nse_cm|INDIA VIX"


class KotakError(RuntimeError): pass
class RateLimited(KotakError): pass
class NoData(KotakError): """Kotak answered, but does not serve this instrument."""


def num(x):
    try: return float(str(x).replace(",", ""))
    except (TypeError, ValueError): return 0.0


class Kotak:
    name = "kotak"

    def __init__(self):
        self.key = os.getenv("KOTAK_ACCESS_TOKEN", "").strip()
        self.base = os.getenv("KOTAK_BASE_URL", "https://mis.kotaksecurities.com").rstrip("/")
        self.http = requests.Session(); self.last = 0.0; self.lock = threading.Lock()
        self.use, self.day = {}, None          # working candle instrument per symbol, for today
        self.old, self.short = {}, False       # finished history already fetched; True if history was cut short
        self.source = {}                       # "index" or "futures", shown in alerts

    def get(self, path, patient=False, **params):
        """One request, retried with growing waits if Kotak says to slow down. `patient` is for backtests."""
        waits = (5, 15, 30, 60, 60) if patient else (2, 4)
        for w in waits:
            try: return self.once(path, params)
            except RateLimited: time.sleep(w)
        return self.once(path, params)

    def once(self, path, params):
        if not self.key: raise KotakError("KOTAK_ACCESS_TOKEN is not set")
        with self.lock:                        # stay well under the published request limit
            time.sleep(max(0, 0.2 - (time.monotonic() - self.last))); self.last = time.monotonic()
        try:
            r = self.http.get(f"{self.base}/{path}", params=params or None, timeout=15, allow_redirects=False,
                              headers={"Authorization": self.key, "Content-Type": "application/x-www-form-urlencoded"})
        except requests.RequestException as e: raise KotakError(f"cannot reach Kotak ({type(e).__name__})") from None
        if r.status_code in (401, 403): raise KotakError("Kotak rejected the access token. Create a new one in the Neo app")
        if r.status_code == 429: raise RateLimited("Kotak rate limit reached. Wait a few minutes and try again")
        if r.status_code >= 500 or 300 <= r.status_code < 400: raise KotakError(f"Kotak service error {r.status_code}")
        try: body = r.json()
        except ValueError: raise KotakError("Kotak sent an unreadable reply") from None
        if r.status_code >= 400 or (isinstance(body, dict) and (body.get("fault") or body.get("stat") == "Not_Ok" or str(body.get("status")).upper() == "ERROR")):
            f = body.get("fault") if isinstance(body, dict) else None
            msg = (f.get("message") if isinstance(f, dict) else None) or (body.get("emsg") if isinstance(body, dict) else None) or r.status_code
            raise NoData(f"Kotak: {str(msg)[:120]}")
        return body

    # --- candles ------------------------------------------------------------
    def history(self, neo, days, wild=.15):
        stop = feeds.now().date(); first = stop - dt.timedelta(days=days); rows = []
        slow = days > 59; self.short = False   # a backtest: go gently and leave room for live checks
        while stop >= first:                   # newest first; 15-minute requests are capped at 60 days
            start = max(first, stop - dt.timedelta(days=58)); key = (neo, start, stop); got = self.old.get(key)
            if got is None:
                if slow and rows: time.sleep(3)
                try: b = self.get("market-data/1.0/historical/details", patient=slow, neosymbol=neo, interval="15min",
                                  fromdate=str(start), todate=str(stop))
                except NoData:
                    if not rows: raise
                    break                      # reached the end of what Kotak keeps
                except RateLimited:
                    if not rows: raise
                    self.short = True; break   # test what we have; the finished parts are kept for next time
                got = ((b.get("data") or {}).get("candles") if isinstance(b, dict) else None) or []
                if slow and got and stop < feeds.now().date(): self.old[key] = got
            if not got and rows: break
            rows += got; stop = start - dt.timedelta(days=1)
        if not rows: raise NoData("no candles")
        df = pd.DataFrame([x[:5] for x in rows], columns=["t"] + feeds.COLS)
        df.index = pd.DatetimeIndex(pd.to_datetime(df.pop("t"), utc=True)).tz_convert(feeds.IST).tz_localize(None)
        df = df.apply(pd.to_numeric, errors="coerce")
        df = df[~df.index.duplicated()].sort_index(); total = len(df)
        # drop only the faulty candles: blanks, zeros, impossible highs/lows, and wild one-off prices
        df = df.dropna(); df = df[(df > 0).all(axis=1)]
        df = df[(df.high >= df[["open", "close", "low"]].max(axis=1)) & (df.low <= df[["open", "close"]].min(axis=1))]
        if len(df):
            mid = df.close.rolling(25, center=True, min_periods=1).median()
            df = df[(df.high < mid*(1+wild)) & (df.low > mid*(1-wild))]
        if len(df) < total*.5: raise NoData(f"only {len(df)} of {total} candles were usable")
        return df

    def vix_history(self, days):
        """India VIX candles, or None if Kotak does not keep them. Real VIX spikes are large, so allow them."""
        for name in ("INDIA VIX", "India VIX", "26017"):
            try: return self.history(f"nse_cm|{name}", days, wild=.9)
            except NoData: continue
        return None

    def future(self, symbol):
        b = self.get("market-data/1.0/watchlist/option-chain", exchange="nse_fo", underlying=symbol, instrument_type="fut")
        today, out = feeds.now().date(), []
        for f in ((b.get("data") or {}).get("fut") or []):
            i = f.get("inst") or f.get("instrument") or {}
            try: e = pd.to_datetime(i.get("expiryDt")).date()
            except (ValueError, TypeError, AttributeError): continue
            if i.get("neoSymbol") and (e - today).days >= 2: out.append((e, i["neoSymbol"]))
        if not out: raise NoData("no futures contract found")
        return min(out)[1]

    def candles(self, symbol, days=40):
        if self.day != feeds.now().date(): self.use, self.day = {}, feeds.now().date()
        if symbol in self.use: return self.history(self.use[symbol], days)
        for name in INDEX[symbol]:
            try: df = self.history(f"nse_cm|{name}", days)
            except NoData: continue            # only a definite "not served" moves on; outages do not
            self.use[symbol], self.source[symbol] = f"nse_cm|{name}", "index"
            return df
        neo = self.future(symbol); df = self.history(neo, days)
        self.use[symbol], self.source[symbol] = neo, "futures"
        return df

    # --- quotes and option chain --------------------------------------------
    def quotes(self, neos, size=20):
        """Quotes in small batches. Kotak refuses large ones, so a refused batch is retried in halves."""
        out, queue = {}, [neos[i:i+size] for i in range(0, len(neos), size)]
        while queue:
            part = queue.pop(0)
            path = urllib.parse.quote(",".join(part), safe="|,")
            try: b = self.get(f"script-details/1.0/quotes/neosymbol/{path}/all")
            except NoData as e:
                if "max" not in str(e).lower() or len(part) == 1: raise
                queue[:0] = [part[:len(part)//2], part[len(part)//2:]]; continue
            if not isinstance(b, list): raise KotakError("Kotak sent no quotes")
            for q in b: out[f"{q.get('exchange')}|{q.get('exchange_token')}"] = q
        return out


def pick(d, *names):
    """First present field among several spellings, ignoring case. Kotak abbreviates some replies."""
    low = {str(k).lower(): v for k, v in d.items()} if isinstance(d, dict) else {}
    return next((low[n.lower()] for n in names if low.get(n.lower()) not in (None, "")), None)


def parse_chain(d):
    """Option-chain reply -> [(strike, 'CE'/'PE', neoSymbol, ltp, volume, oi, previous oi)]."""
    out = []
    for t, names in (("CE", ("call", "calls", "ce")), ("PE", ("put", "puts", "pe"))):
        for x in pick(d, *names) or []:
            i, q, o = pick(x, "instrument", "inst") or x, pick(x, "quote") or x, pick(x, "openInterest", "oi")
            if not isinstance(o, dict): o = {"current": o}
            strike = num(pick(i, "strikePrice", "strike", "strkPrc", "strkPrice", "stkPrc", "strk", "sp"))
            if not strike:                     # NIFTY26JUN22250CE and NIFTY2662322250CE both end in the strike
                m = re.search(r"(\d{5})(?:\.0+)?(?:CE|PE)$", str(pick(i, "symbol", "trdSym", "sym") or ""))
                strike = float(m[1]) if m else 0
            if strike: out.append((strike, t, pick(i, "neoSymbol"), num(pick(q, "ltp")), num(pick(q, "volume", "vol")),
                                   num(pick(o, "current", "cur")), num(pick(o, "previous", "prev"))))
    return out


def describe(d):
    """Field names and counts only, so a format problem can be diagnosed from the page."""
    if not isinstance(d, dict): return f"reply was {type(d).__name__}"
    c, p = pick(d, "call", "calls", "ce") or [], pick(d, "put", "puts", "pe") or []
    x = (c or p or [None])[0]
    if not isinstance(x, dict): return f"{len(c)} calls, {len(p)} puts; fields {list(d)[:6]}"
    shape = "; ".join(f"{k}: {','.join(list(v)[:7])}" if isinstance(v, dict) else str(k) for k, v in list(x.items())[:5])
    return f"{len(c)} calls, {len(p)} puts; {shape}"


class KotakOptions:
    def __init__(self, feed, min_dte=2): self.k, self.min_dte = feed, min_dte

    def chain(self, symbol, spot, at):
        k = self.k
        b = k.get("market-data/1.0/watchlist/expiries", exchange="nse_fo", underlying=symbol)
        exps = sorted(dt.date.fromisoformat(str(e)[:10]) for e in b.get("expiries") or [])
        usable = [e for e in exps if (e - at.date()).days >= self.min_dte][:2]
        if not usable: raise KotakError(f"no option expiry found ({len(exps)} listed)")
        rows, prev, neos, tried = {}, {}, {}, []
        # documented request first, then the minimal one, then the following expiry
        for exp, extra in [(usable[0], dict(instrument_type="option", count=40)), (usable[0], {})] + [(e, {}) for e in usable[1:]]:
            try: b = k.get("market-data/1.0/watchlist/option-chain", exchange="nse_fo", underlying=symbol, expiry=str(exp), **extra)
            except NoData as e: tried.append(f"{exp:%d %b}: {e}"); continue
            d = pick(b, "data") or b
            got = pd.to_datetime(pick(pick(d, "common_data"), "expiryDt"), errors="coerce")
            got = None if got is None or pd.isna(got) else got.date()
            if got and got != exp: tried.append(f"{exp:%d %b}: got {got:%d %b} instead"); continue
            rows, prev, neos = {}, {}, {}
            for strike, t, neo, ltp, vol, oi, old in parse_chain(d):
                rows.setdefault(strike, {})[t] = dict(ltp=ltp, bid=0, ask=0, oi=oi, vol=vol)
                prev.setdefault(strike, {})[t] = old
                if neo: neos[neo] = (strike, t)
            pairs = sum(len(v) == 2 for v in rows.values())
            if pairs >= 10: break
            tried.append(f"{exp:%d %b}: {pairs} usable strikes ({describe(d)})")
        else: raise KotakError("Kotak option chain unusable. " + " | ".join(tried))
        for neo, q in k.quotes(list(neos)).items():
            if neo not in neos: continue
            strike, t = neos[neo]; r = rows[strike][t]; dep = q.get("depth") or {}
            top = lambda s: num(((dep.get(s) or [{}])[0] or {}).get("price"))
            r["bid"], r["ask"] = top("buy"), top("sell")
            if num(q.get("ltp")): r["ltp"] = num(q["ltp"])
        two = sum(1 for v in rows.values() for q in v.values() if q["bid"] and q["ask"])
        if at.weekday() < 5 and dt.time(9, 16) <= at.time() <= dt.time(15, 29) and two < .3*sum(map(len, rows.values())):
            raise KotakError(f"bid/ask missing: only {two} of {sum(map(len, rows.values()))} contracts have both")
        vix = chg = None
        try:
            v = next(iter(k.quotes([VIX]).values())); vix = num(v.get("ltp")) or None
            chg = num(v["per_change"]) if vix and v.get("per_change") not in (None, "") else None
        except (KotakError, StopIteration, AttributeError): pass    # VIX is one check of many
        ch = Chain(symbol, at, exp, rows, vix, chg)
        # previous-session OI from Kotak: a baseline that does not depend on this app's own history
        oi = {str(s): [prev[s]["CE"], prev[s]["PE"]] for s in ch.K if prev[s]["CE"] > 0 and prev[s]["PE"] > 0}
        if len(oi) >= 10:
            ch.prev = dict(at=f"{at.date() - dt.timedelta(days=1)}T15:30:00", expiry=str(exp), oi=oi, label="previous session")
        return ch
