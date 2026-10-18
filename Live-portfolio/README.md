# Live-portfolio — paper trading book in Discord

Members request trades in a Discord channel. One person — the filler — puts them
on for real and reports what she actually got.

**It is one shared book.** One cash balance, one set of positions, one result.
What stays per-person is the *credit*: every trade is recorded against whoever
made it, so anybody can be looked up and read. Nobody owns a slice of the book —
they own their own record of decisions.

One process, one JSON file, no broker, no gateway. Standalone: shares no state,
no channel and no `.env` with SINSI, TINA or MARGOT.

---

## Before you switch it on

The code is tested but has never connected to Discord. Six things to do:

1. **Create the Discord application** at
   [discord.com/developers/applications](https://discord.com/developers/applications)
   → Bot → copy the token. No privileged intents are needed — this is
   slash-commands only, so leave Server Members and Message Content off.
2. **Invite it** with `applications.commands` plus, in the trading channel:
   View Channel, Send Messages, Embed Links, and **Manage Messages** (to pin the
   board — it still works unpinned if you skip this).
3. **Make the channel** and copy its id (Developer Mode on → right-click → Copy
   Channel ID).
4. **`cp .env.example .env`** and fill in `DISCORD_BOT_TOKEN`,
   `ALLOWED_CHANNEL_ID` and `FINNHUB_API_KEY`.
5. **Set `FILLER_USER_ID` in [config.py](config.py)** to her Discord user id, and
   create the `Trader` and `Filler` roles.
6. **`../.venv/bin/python feed.py`** to confirm prices work, then
   **`../.venv/bin/python bot.py`**.

**The Finnhub key is not really optional.** Without a price the typo guard on
fills cannot run at all, the benchmark column is blank, and open positions value
at cost. The Finviz fallback is currently broken (see *Marks*), so Finnhub is
the only working source.

**Slash commands can take up to an hour to appear.** `tree.sync()` registers
them globally. If you want them instantly while setting up, sync to your server
instead — `await self.tree.sync(guild=discord.Object(id=YOUR_GUILD_ID))` in
`setup_hook`.

### What has not been exercised against real Discord

Everything below is tested against a stub, which catches logic and formatting
but not Discord itself:

- the gateway connection and `tree.sync()`
- posting and pinning the board in a real channel, and editing it thereafter
- an actual mention reaching her
- the background task running on a real clock — the pre-open digest in
  particular fires on a weekday at 09:15 ET and has never done so
- live marks and the SPY benchmark through Finnhub

Expect the first session to turn up something in that list rather than in the
book.

---

## Quick start

```bash
cd Live-portfolio
cp .env.example .env
../.venv/bin/python feed.py     # confirm prices, during market hours
../.venv/bin/python bot.py
```

---

## How a trade happens

```
  /buy AAPL 10 target:400 stop:320     →  queued, nothing in the book yet
  ...the board updates silently...
  /fill 42 346.20                      →  now it is a position
```

Nobody types a fill price except the filler. A request records the market price
**at the moment the idea was had**; the fill records what was **actually got**.
Keeping both is the whole point — the gap between them is real execution cost,
and it's the only thing that separates a bad idea from a fine idea put on late.
`/review` reports it as average slippage.

A pending request deliberately touches nothing: no cash, no exposure, no
standings. It is not a position until it is filled.

---

## Pinging her without spamming

**Editing a Discord message sends no notification.** So the queue lives on a
**pinned board that edits itself in place** — always current, never pings. She
can mute the channel entirely and just look at it, or run `/queue`.

Pings are the exception, and three rules keep them rare:

- **Only for requests she hasn't been told about.** Five requests become one ping.
- **Debounced** — fires 5 minutes after the last request settles, so a burst
  collapses into one message. A trickle can't starve the oldest forever: 15
  minutes is the hard ceiling.
- **Never in quiet hours** (20:00–08:00 ET). Anything overnight waits for the
  **pre-open digest** at 09:15 ET, fifteen minutes before the open.

Worst realistic case: about two pings a day. All of it is in `config.py` under
*Pinging without spamming*, and `/status` prints the live schedule.

If `FILLER_USER_ID` and `FILLER_ROLE` are both unset, nothing is ever pinged and
the board is the only notice.

---

## Commands

Requesting needs the **Trader** role; filling needs the **Filler** role (admins
always count, so the queue can't get stuck). Reading is open to the channel.

**Requesting**

| Command | |
|---|---|
| `/buy TICKER qty [limit] [target] [stop] [note]` | Request a buy. No price — she fills it. |
| `/sell TICKER qty [limit] [target] [stop] [note]` | Request a sell. Autocompletes from what you hold. |
| `/close TICKER [limit] [note]` | Request closing your whole position. |
| `/copy entry [quantity]` | Request the same trade somebody else just had filled. |
| `/cancel entry` | Pull one of your pending requests. |
| `/stop TICKER [trigger] [trail] [limit] [quantity]` | Protect a position — stop, trailing stop or stop-limit. |

Leave a `note`, and a `target` and `stop` — `/review` checks what you actually
did against what you said.

**Filling**

| Command | |
|---|---|
| `/queue` | What's waiting. Same content as the pinned board. |
| `/fill entry price [cost] [note]` | Report what you actually got, and what it actually cost. Shows the effect, then asks. |
| `/reject entry [reason]` | Mark it unfillable — halted, no borrow, price gone. Asks first. |
| `/placed entry` | Mark an order as live at the broker. One command per stop. |

**Reading**

| Command | |
|---|---|
| `/portfolio` | The book: positions held, **what is requested but not filled yet**, cash, costs, total return against the index. |
| `/review [member]` | The book's review. Name somebody and it becomes a summary of **their own trades**. |
| `/leaderboard [period]` | Who has made what for the book, **this week** by default. |
| `/log [member] [ticker]` | Recent entries. Name a ticker and it becomes that name's full history with the running position. |
| `/status` | Queue depth, marks, borrow rates, limits, costs, ping schedule. |

**Bookkeeping**

| Command | |
|---|---|
| `/dividend TICKER amount [note]` | Cash received, no shares. |
| `/reconcile [cash] [reason]` | With no figure, shows what the book expects so you can compare. With one, books the difference. |
| `/mark TICKER price` | Pin a price the feed can't give. `0` clears it. |
| `/remove [entry]` | Remove an entry — your most recent if you do not name one. Shows the book before and after. |
| `/halt` / `/resume` | Admin. Stops new requests; anything queued can still be filled. |

---

## What went well and what went wrong

`/review` is the reason to keep a book rather than a list of trades:

- **Total return next to SPY** over the stretch *that member* has been trading,
  measured from their first fill. Up 5% is a bad quarter if the index did 12%.
- **Max drawdown**, from the daily equity snapshots. Two people can finish at
  the same return having taken wildly different routes; this is what tells them
  apart. It can't be computed retroactively, so the history starts the day you
  turn the bot on.
- **Hit rate**, and **average win against average loss** — because hit rate
  alone says nothing. Losing small and winning big beats the reverse at any hit
  rate.
- **How long you hold** — winners against losers (it says so out loud when
  losers are held longer), then broken into buckets: under a day, 1–7 days,
  1–4 weeks, over a month, each with its own P&L. An average holding period
  hides a book that makes money on swings and loses it on flips, which is most
  books.
- **Streaks.** Not a trophy — a warning. The trade straight after a run of
  losses is where people size up to win it back, and this is the only notice
  you get that you are in one.
- **Expectancy in R.** Whether the way you pick and size trades makes money,
  independent of how big the trades were.
- **A sample-size caveat.** Under 20 closed trades, `/review` says the numbers
  are too few to read much into rather than letting anyone treat a 67% hit rate
  on six trades as a finding.
- **Average slippage on fills** — what waiting for the fill cost.
- **Every name ranked**, realised and open kept apart, because they answer
  different questions.
- **Stuck to the plan** — of the trades that stated a target and stop, how many
  closed where you said, and the ones that didn't with the numbers side by side.
- **Expectancy per trade and profit factor.** Expectancy is the number to
  watch: a 75% hit rate still loses money when the losers are bigger than the
  winners, and this is the figure that collapses both into one.
- **R-multiples — your result measured against your own stops.** A win on a
  tight stop and a win on a wide one become comparable. Only possible because
  the stop is recorded at entry; a journal that logs fills alone cannot produce
  this. Anything worse than −1R means the stop was not respected, which is a
  different problem from a bad idea, and it says so.
- **Position size as a share of the book**, median and range. The
  best-evidenced retail failure mode there is: in retail brokerage data,
  relatively larger positions track worse entry and exit timing more closely
  than trading frequently does. Invisible in dollar terms, obvious as a
  percentage.
- **Notes on what the book shows**, at the end. Each one fires only on a
  pattern in *your* book and quotes *your* numbers — "you held losers 31 days
  and winners 4", not "cut your losers". At most three, because a wall of
  criticism gets skimmed. Each is graded by how well backed it is: **measured**
  (from your own book), **documented** (a published finding on real brokerage
  data, cited), **mechanical** (true by definition), or **convention**
  (practitioner consensus, not well evidenced). Most trading advice is folklore
  and this keeps the few real findings separate from it.
- **Best and worst single trade, with the note you left on it.** The numbers say
  what happened; the note is the only thing that says why.

---

## Keeping it alive

**The leaderboard scores people, not books.** There is one book, so the table
ranks members by what their own trades realised, with the book's own standing
shown above it. Open positions are credited to nobody — they belong to the book,
and attributing them to whoever happened to open them would invent an ownership
that does not exist.

**It defaults to this week.** A cumulative table is what kills these channels:
once somebody is a long way ahead, everyone else is racing for second place
permanently and stops bothering. Weekly and monthly give everybody a race they
can still win.

`/leaderboard` also shows **what you are all in** — a group picking from the
same handful of names is the normal failure of a shared chat, and once everyone
is long the same thing the table stops measuring judgement and starts measuring
whether that one name went up.

**`/hall`** is the hall of fame: biggest win and biggest loss, best result
measured against someone's own stop, worst stop-busting, best week, highest book
ever, longest hold, fastest flip, biggest single trade. Each one carries the
note written when the position was *opened* — the thesis, not the blank note on
the sell — so the record says why as well as what.

Nothing is stored. Records are computed from the whole log every time, so
removing a mistyped trade corrects them automatically instead of leaving a high
score nobody actually set. Equity snapshots are kept for five years for the same
reason: a record you cannot look up is not a record.

A fill that takes a record **says so as it lands**, rather than leaving it to be
discovered weeks later by someone running `/hall`.

The second half of `/hall` is the awards, which exist because a leaderboard has one winner and everybody else,
which is how these channels go quiet. Most patient, quickest trigger, best hit
rate, best expectancy, best stop discipline, steadiest sizing, most active, best
notes — all from the same log, all rewarding different behaviour. Being behind on
P&L does not mean being out of it. Three entries to be in the running, because a
title won on two trades is a joke rather than a prize.

A fill that pushes the book to a **new high** says so. It is the one celebration
a shared book can genuinely have: nobody's personal number went up, the thing
everybody is in went up.

**`/copy`** turns watching into doing. Pick somebody's filled trade from
autocomplete and it queues the same one for you, at their size unless you say
otherwise, carrying their target, stop and reasoning into your note. It is an
ordinary request: same checks, and Jodie still has to fill it.

---

## Held versus requested

These are never shown as the same thing, because the gap between asking and
being filled can be hours and a view that only shows what filled quietly invites
somebody to request the same trade twice.

`/portfolio` marks a held position with anything still queued against it
(`+50 queued`) and lists requests in names the book does not hold yet under
**Requested, not filled yet**, with who asked and how long ago. Only filled
trades count towards cash, positions and every return figure — a pending
request touches nothing.

When Jodie fills one, the requester is pinged with the fill price, **what the
book now holds and what that position cost**, the book's cash and value, and
whether anything of theirs is still waiting. `/requests` shows the same from the
other side: your queue with your place in line, and what became of the last few.

---

## Why the entry log is the source of truth

Positions aren't stored. They're **replayed from the entry log** on every read.

That's the whole reason the design is shaped this way. A hand-kept log gets
mistyped, so `/remove` has to be safe — and with positions derived
rather than mutated, removing an entry is "drop the row and recount". There's no
fill to unwind and no way for the book to drift from its own history. The tests
assert the stronger property: removing an entry from the *middle* leaves a book
identical to one where it never happened, to the cent.

You can fix anything by hand — `state/book.json` is a list of entries. Which is
exactly why the file is treated carefully:

- **An unreadable book is never treated as an empty one.** That distinction is
  the whole point. Returning an empty book for a truncated or mis-edited file
  makes every position vanish silently, and the next write makes it permanent.
- **Every write keeps the previous good copy** as `book.bak.json`, plus the
  first good state of each day as `book.bak-<date>.json` (14 days). The backup
  is copied *after* the write, not before — backing up first would always leave
  it one version behind, so recovery would cost the most recent trade. It
  costs nothing.
- **A corrupt file is recovered from automatically and loudly**, and the bad
  bytes are kept as `book.corrupt-<timestamp>.json` rather than overwritten.
- **With nothing to fall back on, it refuses to run** rather than inventing an
  empty book. `preflight.py` reports all of this.

Four kinds live in it: `TRADE` (with a status — pending, filled, cancelled or
rejected; only filled ones touch the book), `DIVIDEND`, and `BORROW`.

---

## The account is the source of truth

These are real trades at a real broker, so most of what a paper simulator would
have to invent is simply knowable. The book takes the real number wherever one
exists:

- **The fill price** is whatever Jodie got. Nothing is simulated.
- **The cost** can be read off the confirmation and passed to `/fill`. Where it
  is, the formula is not used; where it is not, the estimate is labelled as an
  estimate everywhere it appears.
- **`/reconcile`** squares the book against the real cash balance and books the
  difference. That one command catches everything a model would otherwise have
  to guess at — commission the estimate got wrong, borrow actually charged,
  interest, corporate actions, a fee nobody predicted — without modelling any
  of them.

So the formulas below are a fallback for convenience, not a simulation
pretending to be real. The thing they approximate is a number somebody can look
up, and looking it up always wins.

## Realism it does model

- **The request-to-fill gap**, above. The biggest one.
- **Commission both sides** — $0.005/share, min $1.00, capped at 1% of value.
- **Regulatory fees on sells only** — SEC Section 31 at $20.60 per $1M of
  proceeds (the rate in force from 4 April 2026) plus FINRA's per-share activity
  fee. Modelled separately from commission precisely because they're one-sided:
  a round trip isn't symmetric. *The FINRA rate in config is a placeholder of
  the right magnitude — third-party sources disagree between 0.000166 and
  0.000195 per share and FINRA's own schedule wasn't confirmed. It moves a sale
  by cents.*
- **Shorting**, with the dialog warning you — that's also what a mistyped size
  looks like.
- **Short borrow, charged daily.** Hard-to-borrow small caps run 20–100%/yr,
  which quietly destroys a short that was directionally right. No free feed
  publishes rates, so one default is charged and `/reconcile` squares the book
  against what the broker actually took.
  Days missed while the bot was down are caught up rather than waived.
- **A typo guard on the reported fill** — more than 25% from the market is
  refused with the market price quoted back. A wrong fill price is the one
  mistake that corrupts the standings invisibly.
- **No margin.** A buy must be covered by cash, commission included, re-checked
  at fill time against the book as it then stands.

## Realism it deliberately doesn't

Partial fills, a liquidity check against average volume, T+1 settled cash, the
pattern-day-trader rule (it never binds at a $100k start), wash sales and taxes,
margin interest, tick sizes. **Corporate actions are not applied** — splits and
reverse splits will silently misstate a position, and the micro-cap end does
them constantly. Fix those by hand in `state/book.json`.

And the trust model is worth stating plainly: prices come from a person. **The
standings are only as honest as whoever is typing them.** The guards bound
accidents, not intent.

---

## Orders that live at the broker

Market and limit orders are filled by hand. **Stops are not** — they sit at the
broker and fire on their own, possibly at three in the morning with nobody
watching. So they get a state of their own: *resting*, waiting on the market
rather than on a person.

- **`/stop`** raises one — a plain stop, a **trailing stop** (`trail: 8` for 8%
  below the high), or a **stop-limit**. It refuses one placed on the wrong side
  of the price, which would fire the instant it was placed.
- **A stop stated on `/buy` is raised automatically** the moment the position
  exists. Somebody who wrote `stop:320` meant it; making them type it again is
  how a stated plan stays a stated plan.
- Jodie places it and runs **`/placed`**. That is her whole involvement.
- **The bot watches the price.** Within 2% of the level it says so once. Past
  it, the order is marked *fired* and both the owner and Jodie are pinged —
  because a trigger is not a fill, and only a human can read what the broker
  actually got.
- **Trailing stops only ratchet.** The level follows the price up and never
  comes back down, and `/portfolio` shows where it currently sits rather than
  where it started.

A resting stop reserves no cash and lays no claim to the shares it guards, and
it does not count against anybody's rate limits — you should never be throttled
out of protecting a position.

## What the bot posts on its own

- **A stop fires, or comes close.** Time-critical, so it pings.
- **A daily wrap after the close** on weekdays: the book, what filled, what is
  carried over.
- **Weekly standings on Friday evening**: the scoreboard, the book, who holds
  which award.
- **A big move on a held position** — more than 12% in a day, once per name per
  day. Set high on purpose: small caps move 10% on nothing, and an alert that
  fires daily is one nobody reads.

Nothing else posts by itself. The pinned board edits in place, which sends no
notification at all.

## The queue counts against the book

A request is checked against the book **as it will be once the queue clears**,
not as it is now.

Without that, several people each ask for something comfortably inside every
limit, all are approved, and whoever is filling discovers the shortfall several
fills in — having already placed the earlier ones for real. Six requests of
$1,600 against an $8,484 book is six approvals and a $1,116 hole.

So pending buys are held against cash and against the per-ticker limit, and a
refusal shows the arithmetic:

> That costs about 1,600.00 USD with commission. The book holds 8,484.06, but
> 8,000.00 of that is already promised to 5 request(s) waiting, leaving
> **484.06**. At about 100.00 that is room for 4 share(s).

Pending **sells are not credited back as cash**. They have not happened, and
being optimistic about money that has not arrived is how the gap opens.

`/portfolio` and the queue board both show what is promised and what is still
free, so people can see it before typing something that cannot fit.

## Staying square with the account

The book only knows what it was told. Costs it had to estimate, interest, a
corporate action, a mistyped fill — any of these put it quietly out of step with
the real balance, and the longer that runs the harder it is to find where it
started.

`/reconcile` on its own reports what the book expects, so Jodie can compare
against the broker without committing to anything. Given the real figure, it
books the difference as a cash adjustment — positions are never touched.

After a week without one, the queue board and `/status` start saying so. Nothing
is forced and nothing extra is pinged: it appears where people are already
looking. `/status` also shows how much of the costs so far the book had to guess
at rather than read, which is usually where a gap comes from.

## Limits

Against the shared book, except the rate limits, which stay per person so one
member cannot run away with it. These catch mistakes, not risk.

The size limits are **percentages of the book**, not fixed amounts. Written as
fixed dollars they were 10,000 / 25,000 / 150,000 against a book that holds
8,484 — every one between one and eighteen times the whole account, so not one
could ever have refused anything, and nothing would have told you.

| Limit | Default | |
|---|---:|---|
| `MAX_ORDER_PCT` | 20% of the book | Exempt for trades that only *reduce* a position, or a position built up in legal steps could never be closed and `/close` would just fail. |
| `MAX_POSITION_PCT` | 30% of the book | Measured on what the trade *would leave*. Applies to shorts at the same size. |
| `MAX_GROSS_EXPOSURE_PCT` | 150% of the book | Meaningful only because shorting is on — a short credits cash rather than spending it, so cash stops being the cap. Never blocks closing. |
| `MAX_PENDING_PER_USER` | 6 | The queue is her working list, not a dumping ground. |
| `MAX_TRADES_PER_USER_PER_DAY` | 10 | Resets 00:00 UTC. |
| `MAX_TRADES_PER_MINUTE` | 6 | Runaway guard. |
| `DUPLICATE_WINDOW_SECONDS` | 20 | The identical request twice over. Cancelled and rejected ones don't count — retrying after she couldn't fill it is the expected move. |
| `MIN_PRICE_USD` | 0.10 | |
| `PRICE_SANITY_PCT` | 0.25 | The typo guard on fills. |

A target or stop on the wrong side of the entry is refused outright — that's
never intentional.

---

## Tests

```bash
../.venv/bin/python test_book.py       # the arithmetic and the queue
../.venv/bin/python test_commands.py   # every command, the board, the ping rule
../.venv/bin/python test_lessons.py    # when notes fire, and when they stay quiet
```

| File | |
|---|---|
| [test_book.py](test_book.py) | 251 checks: queue states, fills, costs, shorts, borrow accrual, snapshots, drawdown, benchmark, holding periods, plan adherence, slippage, R-multiples, expectancy, sizing, both gates, plus randomised invariant runs. |
| [test_lessons.py](test_lessons.py) | 34 checks: that each note fires only on a real pattern, stays quiet on a thin or tidy book, and quotes the member's own numbers. |
| [test_commands.py](test_commands.py) | 368 checks: all 20 commands against a stubbed Discord, autocomplete, embed limits on a deliberately busy day, the ping rule as a pure function, that the board edits itself instead of reposting, and that every confirmation is a real no-op when declined. |

The ping rule is a pure function (`PaperBot.ping_due`) precisely so it can be
tested without a clock or a connection — "does it stay quiet" is the hardest
property here to verify by hand.

---

## Files

| File | |
|---|---|
| [bot.py](bot.py) | Discord: 20 commands, autocomplete, the silent board, the ping and the daily task |
| [paper.py](paper.py) | The book: entries, replay, queue, costs, borrow, snapshots, review |
| [risk.py](risk.py) | Two gates — one on the request, one on the reported fill |
| [feed.py](feed.py) | Prices for marks and the benchmark. Runnable to check them. |
| [lessons.py](lessons.py) | The notes in `/review` — what fires, on what evidence |
| [config.py](config.py) | Starting cash, limits, costs, borrow, the ping schedule |
