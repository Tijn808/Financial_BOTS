# Live Book — Foundation

A working doc. Edit it. Nothing here is decided until we say it is.

**Decided:** IBKR margin paper account. Connected and verified 3 Nov 2026.

- Account prefix `DU` — paper, confirmed.
- **Net liquidation ~EUR 1,018,900. Base currency EUR.**
- Buying power ~EUR 6.79m (about 6.7x) — it is a margin account.
- Zero open positions. Clean slate on both sides.
- IB Gateway 10.45 on Tijn's PC, API socket on port 4002, read-only connection tested.

## What it is

- A shared book of **longer-term positions**. Weeks to months, not day trades.
- The point of it is the **reasoning**. Why someone took the trade, what they think happens, and what would tell them they were wrong.
- Every position is recorded with that reasoning at the time it is opened, before the outcome is known.
- One pot of money, several people putting ideas into it. A position is the group's, not the individual's.
- The bot is the record keeper. It does not pick anything.

## Why the note is the main thing

- Over months, a handful of positions will decide the year. There aren't enough trades for a hit rate to mean much.
- So the thing worth measuring is the **thesis**, not the trade. Did the reason hold up? Did we act on it or drift?
- A note written at the time can be checked against what actually happened. A note written after can't.
- When a position goes against us, the note is what says whether to add, hold, or admit it was wrong. Without it we're just reacting to the price.

## What a note needs to contain

Draft — argue with this.

- **The thesis.** What we think happens, in a sentence.
- **Why now.** What makes it a position today rather than a watchlist name.
- **What would prove it wrong.** The thing that, if it happened, means we're out.
- **Conviction.** How strongly — which should drive the size.
- **Timeframe.** Roughly when we expect it to play out.

## What connecting to IBKR changes

The bot currently does two separate jobs. The account connection replaces one of them completely and doesn't touch the other.

**The half it replaces — bookkeeping.**
Right now the bot keeps its own ledger, because it has no account to look at. Someone types in the price they got, and the bot works out cash, positions and P&L itself. Connected, IBKR is the answer to all of it.

- Goes away: typing in fill prices, marking orders as placed, rejecting, reconciling, the whole request queue. All of that exists only because there was no account.
- Becomes real: positions, cash, margin, P&L, borrow costs — read from the account instead of estimated.
- Becomes trustworthy: the numbers aren't ours any more, so nobody has to audit them.

**The half it doesn't touch — reasoning.**
IBKR knows what we own. It has no idea why. The thesis, the conviction, the what-would-prove-me-wrong, the review months later — none of that exists in a brokerage account. That's the bot's actual job, and the one we said matters.

**New things it makes possible.**

Tested against the live Gateway on 3 Nov 2026. What actually works:

- **Sector and industry for every position.** Works, free. AAPL = Technology/Computers,
  LLOY = Financial/Banks. Sector limits are buildable now.
- **Real borrow availability** before we commit to a short. Works — SOFI showed
  33.7m shortable shares.
- **Five years of price history.** Works. Gives us where a name sits in its own range.
- **Delayed prices, not live — and we are keeping it that way.** Sharing live data to
  the paper user takes it away from the live account unless both run on the same
  machine, which is not worth it. Delayed was tested on US and UK names and covers
  everything we need, borrow data included. A fifteen minute old mark means nothing
  on a position held for months, and fill prices come from the account, not a quote.
- **Careful: IBKR quotes LSE stocks in pence but labels them GBP.** SHEL came back as
  3863.50 "GBP", meaning GBP 38.63. This is the same trap that caused the 100x price
  error in October. Everything from IBKR goes through book/money.py, never straight to a
  price field.
- **Fundamentals do NOT work.** All report types come back empty — that data is a paid
  Refinitiv subscription we do not have. See below.
- Alerts when a position hits the level that breaks its thesis, rather than just a price.
- Risk view that's actually true: real margin, real exposure, real sector concentration.

## What it needs to run

- **IB Gateway on Tijn's PC, which stays on.** Settled. Gateway has an auto-restart
  option for the nightly bounce, so it can run Sunday to Sunday untouched.
- The bot talks to Gateway on the same machine. It never talks to IBKR directly.
- **There is no API key.** IBKR has no token or key to hand over. Gateway logs in with
  an IBKR username and password, and that is the only credential involved.

### Which account

**Tijn's own paper account.** Settled — no third party involved.

- Own credentials, own two-factor, own phone.
- It hangs off a funded live account, which means real-time market data can be shared
  across to it. No delayed-data compromise.
- The sharing rule is that live and paper sessions must be on the same machine to both
  get live data. Everything runs on the one PC, so that is satisfied.
- No credentials to anyone else's account, and nothing of ours pointed at real money.

Worth knowing: session conflicts are per username. TWS and Gateway logged in as the same
paper user at once will kick each other off. Not a problem, just don't run both.

### What is not involved

- Only `broker/ibkr.py` talks to IBKR, through IB Gateway on port 4002. SINSI and TINA do not
  touch it.
- The library is `ib_async`, the maintained fork. The old `ib_insync` in the venv was
  broken and is unused.
- The IBKR connector inside Claude chat is a separate thing and cannot be reached by the
  bot. It is also **not** pointed at a paper account — it reads a real leveraged one.
  Nothing here should ever use it.

## Order types

Delayed data is 15 minutes (IBKR says 15-20) on both US stocks and the LSE.

- **A market order takes no price.** You accept whatever is there. It is the paper
  simulator that decides, against a top of book a quarter of an hour old, so the
  recorded entry can be a price the market has not seen since.
- **A limit order names its price,** and still fills at that level. The delay makes
  the fill late, not wrong.
- Recommendation, not a rule: prefer limits. A thesis playing out over months never
  needs to pay for immediacy, and the recorded price is then trustworthy.
- Against that: a real broker has market orders, and we want this to behave like one.
  On a months-long hold, fifteen minutes of slop on the entry is small against the
  thesis. **Open — Tijn's call.**

Separately, worth knowing: the paper account does not route to an exchange, it
simulates the fill. IBKR's own guidance says a paper execution may or may not be
within the bounds of the live market at the time. Good enough for recording an entry
and testing the workflow; not evidence of real execution quality.

## Seeing what is in the book

Everyone needs a live view of current positions. Two ways.

**The pinned board in Discord — already built.** The bot keeps a pinned message and
edits it in place, so it is always current and never pings anyone. Today it shows the
order queue, which stops meaning anything once IBKR is connected. Repointing it at
live positions, P&L and sector is a content change, not a new system. No new accounts,
and everyone is already in the channel.

**A Google Sheet — possible, more moving parts.** Sortable, people can add their own
columns, readable outside Discord, better for history. But the bot cannot use the
Google connector in Claude chat — same lesson as the IBKR connector. It would need its
own Google service account credentials on Tijn's machine.

**What IBKR does NOT give us here.** Checked 3 Nov 2026:

- *Logins for the group to view the account — ruled out.* Paper logins inherit their
  permissions from the live account, and there is no paper-only view-only user. Adding
  users means adding them to Tijn's LIVE account access rights, up to two business days,
  and they would see real money. Not worth it for a convenience feature.
- *Flex Queries — real, but daily.* Enable the Flex Web Service in Client Portal, define
  an Open Positions query, pull CSV with a token. Built for feeding spreadsheets. But it
  generates once a day after the close, and the docs do not confirm paper support.

**What IBKR does give us:** the data under any view is now authoritative and maintains
itself. A hand-typed spreadsheet is wrong within a day. A board or sheet reading from
the account cannot drift.

Suggested: pinned board first — nearly free, no new credentials, everyone is already in
the channel. Add a Sheet when people actually want to sort and filter history, and feed
that one from Flex Queries rather than the live API, since daily snapshots are what a
history sheet wants anyway.

## The session conflict — needs resolving

A username may hold only ONE brokerage session across all IB platforms. The bot's
Gateway session uses the paper username continuously. So while the bot is running,
nobody can log into TWS on that same paper user to place a trade.

That collides head on with "bot reads, human places": the human needs a session to
place in, and the bot is holding it.

Three ways out.

- **Bot places, human approves in Discord.** One session, owned by the bot. Nobody
  logs in. The human approval step — the thing that actually caught every bug so far —
  is kept, it just moves from a TWS window to a Discord button. Gateway's Read-Only
  tick would have to come off, so the Discord gate becomes the only lock.
- **A second username for the bot.** Clean, but it means adding a user to the LIVE
  account's access rights, up to two business days, and that user can see real money.
- **Bot disconnects while someone trades.** Fragile and someone will forget.

Leaning towards the first, driven by the constraint rather than preference. Worth
noting it reverses the earlier recommendation below, and the reason is practical, not
a change of mind about the risk.

## Open decision: does the bot place orders?

Working assumption is **no — it reads, a human places.**

- Reading is safe. A bug shows a wrong number and someone notices.
- Placing is not. In the last week of testing alone, this bot read a price 100x wrong, read a size 11x wrong, and reported a profit as a loss. All three were caught because a person was looking at the confirmation screen.
- For a book held over months, the few seconds saved by auto-placing is worth nothing.
- Override this if you disagree, but it changes the amount of work and the amount of care needed.

## What we need to decide

- [x] **Starting capital.** ~EUR 1,018,900. Note this is 10x smaller than the
      GBP 10m notional the bot runs today — every absolute figure shrinks.
- [x] **Base currency.** EUR, set by the account.
- [ ] **Long only or long/short.**
- [ ] **Do we want day trades in here at all,** or is everything swing and longer?
- [ ] **Stops.** A months-long thesis and a tight stop don't go together. Wide stops, no stops, or a thesis-break rule instead of a price?
- [ ] **Max position size** in one name. Currently 30%.
- [ ] **Max gross exposure.** Currently 150%.
- [ ] **Max number of names** in the book. No limit at present.
- [ ] **Sector limit.** None at present — we could be 80% one sector across six tickers.
- [ ] **Benchmark.** Currently SPY.
- [ ] **Review cadence.** How often we revisit every open thesis. Monthly?
- [ ] **Who places the trades** in the account, and how fast after the call.

## What we need to build

Rough order, most useful first.

- **The Discord bot itself.** Rebuilt from scratch on top of `broker/ibkr.py`.
- **Structured notes.** Thesis, why now, what breaks it, conviction — as separate fields, so they can be read back later instead of being one free-text blob.
- **Thesis review.** The bot asks, on a schedule, whether each open position's reason still holds. The answer gets logged next to the original.
- **Conviction-driven sizing.** Size follows stated conviction, and the bot flags when they don't match.
- Sector exposure limit, using IBKR's own sector data.
- Net exposure shown alongside gross.

## Valuation — the one thing that does not work

The 1yr/5yr valuation idea needs rethinking. IBKR returns no fundamentals on this
account, so P/E or EV/EBITDA against a company's own history or its sector is simply
not available to us.

Three options:

- Pay for IBKR's fundamentals subscription.
- Find another source. Needs checking what is free and what covers the LSE.
- Drop it, and use price history instead — where a name sits in its own 5-year range.
  Cheaper, works today, and is a different and weaker thing. Worth being honest that
  it does not answer "is this cheap".

## Clean slate — 3 Nov 2026

The old bot was deleted rather than converted. It was built for a book with no account
behind it, so most of it was a simulated ledger: typed fills, a request queue, estimated
costs, reconciliation, spread betting. IBKR makes all of that unnecessary.

What was kept, because it is still right:

- `broker/ibkr.py` — reads the account, positions, sectors, prices and borrow. Tested.
- `book/money.py` — currency conversion, including the LSE pence trap.
- `review/lessons.py` — notes drawn from a member's own record, the reasoning half.
- `config.py` — cut down to the settings that still apply.

Everything else is in git on the `ibkr-rewrite` branch history, if any of it is wanted.

Worth not rebuilding as it was:

- Daily wrap and daily pings. Weekly or monthly suits a long book.
- Requests expiring after 24 hours. Arbitrary for a months-long position.
- The leaderboard. Over a long book it rewards luck this month, not reasoning.

## Open questions

- How do we score a thesis that was right but too early?
