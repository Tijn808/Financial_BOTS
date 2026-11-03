# IBKR API — what already exists

What IBKR gives us so we don't build it ourselves. Source: the TWS API docs (interactivebrokers.com/docs/tws-api —
IB Gateway serves the same API as TWS) and the ib_async 2.1.0 source. **✓ = tested on our DU paper account, 3 Nov 2026.**
Every call below exists in ib_async.

## Running Gateway
- Weekly re-login with 2FA, starting **Mondays**. Daily: Configure → Lock and Exit → **Auto restart**.
- **Don't log into Client Portal with the paper username while Gateway runs** — Gateway then can't reconnect after the
  nightly server reset. One username = one session.
- Pacing: 50 requests/second. In API settings, **"Reject messages above maximum allowed message rate" should be
  unticked** so Gateway slows us down instead of cutting the session after three violations.
- IBKR calls ib_async "still legacy" and has moved its own API to protobuf. Works with Gateway 10.45; a future Gateway
  update could break it.
- Paper accounts: can be **closed for inactivity**; equity can be reset up to 5× the live account (before 4pm ET); no
  VWAP/auction/RFQ/pegged-to-market; stops are always simulated; fills come off the top of the book; the rest of a
  partly-filled market order is rejected.

## Step 1 — reading the account
- ✓ `ib.portfolio()` — filled on connect, no requests: price, market value, avg cost, unrealised and realised P&L per
  position. Updates on a trade or every 3 minutes. **Replaces our per-position quote loop.**
- ✓ `ib.accountValues()` — 121 keys, incl. `Cushion`, `ExcessLiquidity`, `InitMarginReq`, `Leverage-S`.
- `ib.reqPnLSingle(account, "", conId)` — IBKR's own daily / unrealised / realised P&L and value per position, ~1/sec.
  `reqPnL` returns NaN while nothing is held.
- ✓ Contract details: `longName`, `stockType` (COMMON / ETF), `industry` / `category`, `timeZoneId` + `liquidHours`
  (is the market open), ISIN, and **`priceMagnifier`: 100 means the price is in pence**. The exchange can't tell you —
  VUSA on LSEETF quotes in pounds. broker/ibkr.py uses this.
- `ib.reqNewsBulletins(True)` — IBKR notices, e.g. an exchange going down.
- Errors worth handling: 1100 connection lost · 1101 back, re-request data · 1102 back, nothing lost ·
  2104 / 2106 / 2158 are status messages, ignore · 10090 part of the data not subscribed, harmless ·
  10197 paper and live competing for data.

## Step 2 — the record
- `order.orderRef` — our idea ID on every order, carried onto its fills. The docs contradict each other on whether
  non-institutional accounts can set it; test once orders are on.
- ✓ `ib.fills()` — **Gateway only returns today's fills, since midnight.** The bot must store each fill and its
  commission the moment it arrives; anything older is only in Flex reports.
- Each fill has a commission report: `commissionAndFees` and `realizedPNL`.
- Flex Web Service (`ib_async.FlexReport`) — full history over plain HTTP, no Gateway needed. Needs a token (valid 6 hours
  to 1 year, can be IP-restricted) and a query ID, both made in Client Portal. 1 request/second, 10/minute.
  Not confirmed for paper accounts.

## Step 3 — placing orders
- `ib.whatIfOrderAsync(contract, order)` — the preview without placing: margin before / after / change, commission
  range, `warningText`, `rejectReason`, `suggestedSize`.
- `ib.bracketOrder(action, qty, limit, takeProfit, stopLoss)` — target and stop live at IBKR and keep working while the
  bot is offline. Can't be combined with an algo.
- Native order types: `TRAIL` with `trailingPercent` (the old bot simulated trailing stops and got shorts wrong);
  adjustable stops (e.g. to breakeven at a trigger); OCA groups; Adaptive algo (better average fills than a plain limit).
- Conditions: price (can watch a *different* stock — pair trades), time, margin, % change, volume, execution.
- `tif="GTC"` stays until cancelled; `tif="GTD"` + `goodTillDate` expires by itself — replaces our own 24h expiry.
- `ib.reqGlobalCancel()` — cancels every open order. That is `/halt`.
- `Trade` events: `fillEvent`, `commissionReportEvent`, `filledEvent`, `cancelledEvent` — post to Discord as it happens.
- **Whole shares only** — no cash-amount or fractional orders for stocks.
- Valid price steps: `ib.reqMarketRuleAsync(id)` from `marketRuleIds`; error 110 if a price is off-step.
  (LSE rule 1919 came back as 0.000001 steps — check before relying on it.)
- Keep a fixed `clientId`: only the client that placed an order can change or cancel it. Order IDs persist.
- Connecting with `readonly=True` skips open and completed orders at startup; switch it off once ordering is on.
- **Read-Only API must be unticked in Gateway** for orders and what-ifs.
- IBKR's own checks: 201 rejected (e.g. too large) · 202 cancelled (price too far) · 404 short held while shares are
  located · 2137 order flips a position long↔short.

## Step 4 — reviewing ideas
- ✓ Extra fields on delayed data (`reqMktData(contract, "165,456,236,104")`): 13 / 26 / 52-week high and low, 90-day
  average volume · dividends (past and next 12 months, next date and amount) · shortable (>2.5 easy, ≤1.5 not
  shortable) and shares available · 30-day volatility.
- ✓ History beyond prices: `ADJUSTED_LAST` (split and dividend adjusted), `HISTORICAL_VOLATILITY`, `FEE_RATE` (the
  borrow fee — SOFI came back 0.0027, unit not yet confirmed).
- ✓ Free news, 8 providers: BRFG, **BRFUPDN (analyst up/downgrades)**, DJ-N, DJ-RTA, DJ-RTE, DJ-RTG, DJ-RTPRO, DJNL.
  `reqHistoricalNewsAsync(conId, codes, "", "", n)` and `reqNewsArticleAsync`. Headlines start with `{A:...}` — strip it.
- ✓ `reqMatchingSymbolsAsync(text)` — ticker or company name, up to 16 results, ≥1s apart. "SHEL" finds NYSE before
  London, so the bot has to ask which listing.
- Scanner — 50 results, 10 at once, basic scans need no subscription.
- **Not available:** fundamentals and ratios (paid), earnings dates via Wall Street Horizon (paid).

## Optional
- ib_async `IBC` + `Watchdog` — start and log in Gateway automatically and restart it if it hangs. Needs the
  third-party IBC program installed and the paper login stored in its config file. Weekly 2FA stays manual.
- Gateway settings can be read and changed over the API (TWS API 10.44+), but only through IBKR's protobuf API and with
  Read-Only off. Probably not in ib_async.
