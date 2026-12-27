"""Candle sources. All return closed-or-open 15m candles indexed by IST start time."""
import os, datetime as dt
from zoneinfo import ZoneInfo
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")
ANGEL = {"NIFTY": "99926000", "BANKNIFTY": "99926009"}
YAHOO = {"NIFTY": "^NSEI", "BANKNIFTY": "^NSEBANK"}
COLS = ["open", "high", "low", "close"]


def now(): return dt.datetime.now(IST).replace(tzinfo=None)


def clean(df, closing_bar=False):
    """Keep session candles. The 15:30 bar is a closing-price print, dropped by default."""
    last = dt.time(15, 30) if closing_bar else dt.time(15, 15)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    t = df.index.time
    return df[(t >= dt.time(9, 15)) & (t <= last)][COLS].astype(float).dropna()


def closed_only(df, at=None):
    return df[df.index + pd.Timedelta(minutes=15) <= (at or now())]


class Angel:
    name = "angel"
    def __init__(self): self.api = None; self.day = None

    def login(self):
        import pyotp
        from SmartApi import SmartConnect
        api = SmartConnect(api_key=os.environ["ANGEL_API_KEY"], timeout=15)
        r = api.generateSession(os.environ["ANGEL_CLIENT_CODE"], os.environ["ANGEL_PIN"],
                                pyotp.TOTP(os.environ["ANGEL_TOTP_SECRET"]).now())
        if not r or not r.get("status"):
            raise RuntimeError(f"Angel login failed: {(r or {}).get('message', 'no response')}")
        self.api, self.day = api, now().date()

    def candles(self, symbol, days=20):
        if self.api is None or self.day != now().date(): self.login()
        end = now()
        r = self.api.getCandleData({"exchange": "NSE", "symboltoken": ANGEL[symbol],
            "interval": "FIFTEEN_MINUTE",
            "fromdate": (end - dt.timedelta(days=days)).strftime("%Y-%m-%d 09:15"),
            "todate": end.strftime("%Y-%m-%d %H:%M")})
        if not r or not r.get("status") or not r.get("data"):
            self.api = None                       # force a fresh login next time
            raise RuntimeError(f"Angel candles failed: {(r or {}).get('message', 'no data')}")
        df = pd.DataFrame(r["data"], columns=["t"] + COLS + ["v"])
        df.index = pd.to_datetime(df.pop("t")).dt.tz_localize(None)
        return df


class Yahoo:
    name = "yahoo"
    def candles(self, symbol, days=20):
        import yfinance as yf
        df = yf.Ticker(YAHOO[symbol]).history(period=f"{min(days, 59)}d", interval="15m")
        if df.empty: raise RuntimeError("Yahoo returned no candles")
        df.columns = [x.lower() for x in df.columns]
        df.index = df.index.tz_convert(IST).tz_localize(None)
        return df


def get_feed():
    want = os.getenv("FEED", "auto").lower()
    if want == "kotak" or (want == "auto" and os.getenv("KOTAK_ACCESS_TOKEN")):
        from kotak import Kotak
        return Kotak()
    if want == "angel" or (want == "auto" and os.getenv("ANGEL_API_KEY")): return Angel()
    return Yahoo()


def read_csv(path):
    df = pd.read_csv(path)
    df.columns = [c.strip().lower() for c in df.columns]
    tcol = next(c for c in df.columns if c in ("time", "date", "datetime", "timestamp"))
    s = df.pop(tcol)
    if pd.api.types.is_numeric_dtype(s):         # TradingView exports unix seconds
        t = pd.to_datetime(s, unit="s", utc=True).dt.tz_convert(IST).dt.tz_localize(None)
    else:
        t = pd.to_datetime(s)
        if t.dt.tz is not None: t = t.dt.tz_convert(IST).dt.tz_localize(None)
    df.index = pd.DatetimeIndex(t)
    return df
