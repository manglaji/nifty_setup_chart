# Nifty setup agent

Watches NIFTY and BANKNIFTY 15-minute candles and sends a Telegram alert when either setup forms.
It has a phone page with Start/Stop. It cannot place orders.

## Alerts

| Alert | Meaning |
|---|---|
| WATCH, Order block | High/low swept, structure broke, order block marked. Wait for price to return. |
| SETUP, Order block | Price came back to the block and closed away from it. |
| SETUP, One Setup | Stop hunt, then a close back through the inverted FVG or CISD level. |

WATCH shows on the page only, unless `TELEGRAM_WATCH=1`.

Long and short are both covered. Alerts come after the candle closes, normally within a minute.
SETUP alerts cover candles starting 9:30 to 14:45; WATCH alerts run all session.

## Chart

The page draws the last 1, 2 or 5 sessions of 15-minute closed candles with sweeps, structure breaks (BOS or
ChoCh), order blocks, inverted FVGs, entries, the latest stop and 1:2 level, and the largest call and put OI
strikes. Tap a candle for prices and reasons. It refreshes every minute or so. It shows every pattern found; the tag passed,
blocked or untested appears only on setups the agent checked live.

## Option checks

Each SETUP is tested against the live option chain before it is sent. SHORT is tested as a bear call
spread, LONG as a bull put spread, in the first expiry at least 2 days away.

| Check | Passes when |
|---|---|
| OI flow | Call OI is growing faster than put OI (SHORT), or the reverse (LONG) |
| PCR trend / level | PCR is moving with the trade and is not already extreme |
| 5-day trend | Price is on the trade's side of its 5-day average |
| Premium vs movement | Implied volatility is above the index's actual recent volatility |
| India VIX | Not rising sharply today |
| OI wall | The sold strike is at or beyond the biggest OI strike |
| Strike distance | The sold strike is outside the expected 3-day move |
| Stress loss | A 1% overnight move against you with IV +20% costs no more than 2x the credit |

PASSED needs 60% overall and at least half marks on OI flow, PCR trend and 5-day trend together.
Always blocked: VIX up 10%+, credit under 12% of width, wide bid-ask, no strike beyond the stop.
BLOCKED and UNTESTED setups appear on the page with reasons and are not alerted.

**The thresholds are starting points, not tested values.** They are in `Gate` at the top of `options.py`.
Past option chains are not available here, so backtest.py tests the chart pattern only. Every signal,
including blocked ones, is saved to `signals.jsonl` so you can check whether the filter helps.

These checks need the Kotak Neo or Angel One feed. On Yahoo every setup is UNTESTED; `OPTIONS_GATE=0`
turns them off. With Kotak, OI change is measured from the previous session's OI, which Kotak supplies.
With Angel it is measured from this app's own earlier readings.

## Trend, big-move and event filter

Applied to every SETUP before it is alerted (`MARKET_FILTER=0` turns it off). It blocks:

- setups against a strong 10-session trend
- setups against a large opening gap, and all setups on an unusually large day
- all setups from the session before a listed event until its clear time (RBI policy, Union Budget, US Fed)

Thresholds are in `Limits` in market.py. Dates and NSE holidays are in events.json, which you can edit in GitHub.
It cannot know about unscheduled news. The page also shows the current trend state and the next events.

## Set up

1. Telegram: message @BotFather, send `/newbot`, copy the token. Message your new bot once, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the `chat` `id`.
2. Kotak Neo app: More, Trade API, create an application and copy its access token. Data needs no TOTP,
   MPIN or fixed IP, so do not store those here.
3. Put the values from `.env.example` in your host's environment settings. `APP_PIN` needs 6+ characters.
4. `pip install -r requirements.txt`
5. `uvicorn app:app --host 0.0.0.0 --port 8000 --workers 1`
   Use exactly one worker, or alerts will be sent twice. The host must stay on during market hours.
   Serve it over HTTPS, since the PIN is sent with each request.
6. Open the page, enter the PIN, tap Test data feed and Test Telegram, then Start.
   Repeat Test data feed after 9:35 on a trading day.

Keep `STATE_FILE` on persistent storage: it holds the OI history.

`FEED=auto` uses Kotak Neo when its token is set, then Angel One, then Yahoo (unofficial, can lag). Late
candles are never alerted. If Kotak does not serve index candles, the agent uses the near-month futures
and says so on the page and in alerts.

### Emergent prompt

> Deploy this repo as is: a single FastAPI service (`app:app`, one worker) that also serves index.html.
> Do not rewrite detector.py or options.py or kotak.py, or add order placement. Keep it always on. Store STATE_FILE on persistent
> storage. Ask me for the variables in .env.example as secrets.

## Backtest

Tap **Run backtest** on the page, or run `python backtest.py --symbol NIFTY --days 365` (or `--csv file.csv` with
time, open, high, low, close). It uses as much history as the feed provides.

Entry is the next open, the stop counts first when a candle hits both, and trades close at day end. Each trade is
compared with random entries of the same side, time of day and stop distance. "Stop level held" is how often the
index finished the third later session on the right side of the stop, which matters more to a premium seller.
It tests the chart setups in index points. It does not model option prices or the option checks.

All rule settings are in `Rules` at the top of `detector.py`. Tests: `pytest tests`.
