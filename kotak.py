"""Kotak Neo market data: candles, option chain, quotes. Read-only.

Uses only the Trade API access token. It never logs in with TOTP/MPIN, which Kotak requires
for orders, and this file contains no order code.
"""
import os, datetime as dt, threading, time, urllib.parse
import pandas as pd
import requests
import feeds
from options import Chain

INDEX = {"NIFTY": ["Nifty 50", "26000"], "BANKNIFTY": ["Nifty Bank", "26009"]}
VIX = "nse_cm|INDIA VIX"


class KotakError(RuntimeError): pass
class NoData(KotakError): """Kotak answered, but does not serve this instrument."""


def num(x):
    try: return float(x)
    except (TypeError, ValueError): return 0.0


class Kotak:
    name = "kotak"

    def __init__(self):
        self.key = os.getenv("KOTAK_ACCESS_TOKEN", "").strip()
        self.base = os.getenv("KOTAK_BASE_URL", "https://mis.kotaksecurities.com").rstrip("/")
        self.http = requests.Session(); self.last = 0.0; self.lock = threading.Lock()
        self.use, self.day = {}, None          # working candle instrument per symbol, for today
        self.source = {}                       # "index" or "futures", shown in alerts

    def get(self, path, **params):
        if not self.key: raise KotakError("KOTAK_ACCESS_TOKEN is not set")
        with self.lock:                        # stay well under the published request limit
            time.sleep(max(0, 0.2 - (time.monotonic() - self.last))); self.last = time.monotonic()
        try:
            r = self.http.get(f"{self.base}/{path}", params=params or None, timeout=15, allow_redirects=False,
                              headers={"Authorization": self.key, "Content-Type": "application/x-www-form-urlencoded"})
        except requests.RequestException as e: raise KotakError(f"cannot reach Kotak ({type(e).__name__})") from None
        if r.status_code in (401, 403): raise KotakError("Kotak rejected the access token. Create a new one in the Neo app")
        if r.status_code == 429: raise KotakError("Kotak rate limit reached")
        if r.status_code >= 500 or 300 <= r.status_code < 400: raise KotakError(f"Kotak service error {r.status_code}")
        try: body = r.json()
        except ValueError: raise KotakError("Kotak sent an unreadable reply") from None
        if r.status_code >= 400 or (isinstance(body, dict) and (body.get("fault") or body.get("stat") == "Not_Ok" or str(body.get("status")).upper() == "ERROR")):
            f = body.get("fault") if isinstance(body, dict) else None
            msg = (f.get("message") if isinstance(f, dict) else None) or (body.get("emsg") if isinstance(body, dict) else None) or r.status_code
            raise NoData(f"Kotak: {str(msg)[:120]}")
        return body

    # --- candles ------------------------------------------------------------
    def history(self, neo, days):
        end = feeds.now().date(); start = end - dt.timedelta(days=days); rows = []
        while start <= end:                    # 15-minute requests are capped at 60 days
            stop = min(end, start + dt.timedelta(days=58))
            b = self.get("market-data/1.0/historical/details", neosymbol=neo, interval="15min",
                         fromdate=str(start), todate=str(stop))
            rows += ((b.get("data") or {}).get("candles") if isinstance(b, dict) else None) or []
            start = stop + dt.timedelta(days=1)
        if not rows: raise NoData("no candles")
        df = pd.DataFrame([x[:5] for x in rows], columns=["t"] + feeds.COLS)
        df.index = pd.DatetimeIndex(pd.to_datetime(df.pop("t"), utc=True)).tz_convert(feeds.IST).tz_localize(None)
        df = df.apply(pd.to_numeric, errors="coerce").dropna()
        if df.empty or (df <= 0).any().any(): raise NoData("bad candles")
        return df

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

    def candles(self, symbol, days=20):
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
    def quotes(self, neos):
        out = {}
        for i in range(0, len(neos), 50):
            path = urllib.parse.quote(",".join(neos[i:i+50]), safe="|,")
            b = self.get(f"script-details/1.0/quotes/neosymbol/{path}/all")
            if not isinstance(b, list): raise KotakError("Kotak sent no quotes")
            for q in b: out[f"{q.get('exchange')}|{q.get('exchange_token')}"] = q
        return out


class KotakOptions:
    def __init__(self, feed, min_dte=2): self.k, self.min_dte = feed, min_dte

    def chain(self, symbol, spot, at):
        k = self.k
        b = k.get("market-data/1.0/watchlist/expiries", exchange="nse_fo", underlying=symbol)
        exps = sorted(dt.date.fromisoformat(str(e)[:10]) for e in b.get("expiries") or [])
        exp = next((e for e in exps if (e - at.date()).days >= self.min_dte), None)
        if not exp: raise KotakError("no option expiry found")
        d = k.get("market-data/1.0/watchlist/option-chain", exchange="nse_fo", underlying=symbol,
                  expiry=str(exp), instrument_type="option", count=40).get("data") or {}
        got = str((d.get("common_data") or {}).get("expiryDt") or "")
        if got and pd.to_datetime(got).date() != exp: raise KotakError("option chain is for another expiry")
        rows, prev, neos = {}, {}, {}
        for t, side in (("CE", "call"), ("PE", "put")):
            for x in d.get(side) or []:
                i, q, oi = (x.get(n) or {} for n in ("instrument", "quote", "openInterest"))
                strike = num(i.get("strikePrice"))
                if not strike: continue
                rows.setdefault(strike, {})[t] = dict(ltp=num(q.get("ltp")), bid=0, ask=0, oi=num(oi.get("current")), vol=num(q.get("volume")))
                prev.setdefault(strike, {})[t] = num(oi.get("previous"))
                if i.get("neoSymbol"): neos[i["neoSymbol"]] = (strike, t)
        for neo, q in k.quotes(list(neos)).items():
            if neo not in neos: continue
            strike, t = neos[neo]; r = rows[strike][t]; dep = q.get("depth") or {}
            top = lambda s: num(((dep.get(s) or [{}])[0] or {}).get("price"))
            r["bid"], r["ask"] = top("buy"), top("sell")
            if num(q.get("ltp")): r["ltp"] = num(q["ltp"])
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
