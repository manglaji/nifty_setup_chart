"""Scheduled events and NSE holidays, read from events.json."""
import json, datetime as dt
from pathlib import Path

D = json.loads((Path(__file__).parent / "events.json").read_text())
HOLIDAYS = {dt.date.fromisoformat(x) for x in D["holidays"]}
EVENTS = sorted((dt.datetime.combine(dt.date.fromisoformat(e["session"]), dt.time.fromisoformat(e["clear"])), e["name"]) for e in D["events"])


def trading(d): return d.weekday() < 5 and d not in HOLIDAYS


def step(d, n):
    """The trading day n sessions after (or before) d."""
    s = 1 if n > 0 else -1
    while n:
        d += dt.timedelta(days=s)
        if trading(d): n -= s
    return d


def expiry_day(symbol, d):
    """NSE index options: NIFTY weekly on Tuesday, BANKNIFTY on the month's last Tuesday, earlier if a holiday."""
    if not trading(d): return False
    tue = d + dt.timedelta(days=(1 - d.weekday()) % 7)
    exp = tue if trading(tue) else step(tue, -1)
    return exp == d and (symbol == "NIFTY" or (tue + dt.timedelta(days=7)).month != tue.month)


def check(at, symbol="NIFTY", hold=3):
    """(reasons to block, notes) for a new position opened at `at`."""
    block, notes = [], []; last = step(at.date(), hold)
    for clear, name in EVENTS:
        day = clear.date()
        if step(day, -1) <= at.date() and at < clear: block.append(f"{name} on {day:%d %b}")
        elif at.date() < day <= last: notes.append(f"{name} on {day:%d %b}, within your usual hold")
    if expiry_day(symbol, at.date()): notes.append(f"{symbol} expiry day: expect sharper swings")
    return block, notes


def upcoming(at, n=3):
    out = [f"{clear:%d %b} {name}" for clear, name in EVENTS if clear >= at][:n]
    if at.date() >= dt.date.fromisoformat(D["review_by"]): out.append("Calendar needs updating: " + D["review_note"])
    return out
