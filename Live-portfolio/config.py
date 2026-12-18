# Live Book settings. Secrets live in .env, never here.
#
# Several of these are open decisions — see FOUNDATION.md. The values below are
# what the old bot ran with, kept as a starting point rather than as answers.

# ── The book ──────────────────────────────────────────────────────────────────
# One book, shared by everybody — one account, one set of positions.
#
# What the account held when the book started. Every return is measured against
# it, so it stays fixed even though the account's value moves; the live figure
# comes from IBKR. Get it wrong and nothing else is wrong exactly, but every
# percentage is.
STARTING_CASH = 1_016_551.67   # EUR, the account once the test positions were sold, 10 Nov 2026

# What the book is measured against. Up 5% is a bad quarter if the index did 12%.
BENCHMARK_TICKER = "SPY"
START_DATE = "2026-11-10"   # when the book started; the benchmark is measured from here

# Amounts are shown in this currency. The group thinks in dollars ("$1m book, $100k a position"); the IBKR account is
# kept in euros, so figures are converted for display. Percentages are the same either way.
DISPLAY_CURRENCY = "USD"

# ── IBKR ──────────────────────────────────────────────────────────────────────
# IB Gateway on this machine. 4002 is the paper port; 4001 would be live, and
# nothing here should ever point at it.
IBKR_HOST      = "127.0.0.1"
IBKR_PORT      = 4002
IBKR_CLIENT_ID = 11
IBKR_TIMEOUT   = 20

# Orders. Off until Read-Only API is unticked in Gateway; while off, the bot connects read-only and places nothing.
ORDERS_ENABLED = True

# How long a limit order stays working, chosen per order (days; 0 = until cancelled). The default is short, so an order
# doesn't fill days later at a price the idea no longer had. Market orders last the day; stops and targets don't expire.
GOOD_FOR = {"1 day": 1, "3 days": 3, "1 week": 7, "1 month": 30, "until cancelled": 0}

# A typed limit, stop or target further than this from the market gets a warning; about 100x off is refused, because
# that is pence typed as pounds or the other way round.
PRICE_WARN_PCT = 0.25

# ── Currency ──────────────────────────────────────────────────────────────────
# Listings the book trades. Searches only offer these, so AAPL means NASDAQ rather than Mexico or Toronto.
CURRENCIES = ("USD", "GBP", "EUR")

# What the account is denominated in. Every cash figure, limit and return is in
# this, whatever currency the instrument itself trades in.
BOOK_CURRENCY = "EUR"

# An exchange rate is a price and goes stale. Cached this long, then refetched.
FX_MAX_AGE_SECONDS = 900
FX_TIMEOUT_SECONDS = 8

# ── Guardrails ────────────────────────────────────────────────────────────────
# Shares of the whole book, not fixed amounts. Written as fixed amounts they
# once sat between one and eighteen times the entire account, so not one could
# ever have refused anything. A limit that cannot bind is not a limit.
#
# Open decisions — FOUNDATION.md, "What we need to decide".

# Largest single order. Trades that only reduce a position are exempt, or a
# position built up in legal steps could never be closed in one go.
MAX_ORDER_PCT = 0.20

# Largest any one name may reach, long or short. 10% is the group's "$100k a position on a $1m book".
MAX_POSITION_PCT = 0.10

# A soft maximum number of holdings, warned about in the /buy preview. 0 = no limit, which is the agreed setting.
MAX_HOLDINGS = 0

# Largest total gross exposure, longs plus shorts.
MAX_GROSS_EXPOSURE_PCT = 1.50

# How close to a limit a trade has to get before the limit is mentioned. A cap
# printed beside every request is a number people learn to skip.
CAP_NOTICE_FRACTION = 0.5

# One sector past this share of the book gets a warning. FOUNDATION.md: nothing else stops 80% in one sector
# spread across six tickers.
SECTOR_WARN_PCT = 0.40

# A /buy warns when the stock's daily moves have tracked a holding's this closely over the last 90 trading days.
CORRELATION_WARN = 0.7

ALLOW_SHORTS = True

# ── Saying why ────────────────────────────────────────────────────────────────
# The note is the point of the book. A position opened without a reason can't be
# judged later, and a reason written afterwards is just a description of what
# happened.
REQUIRE_NOTE = True

# ── Process reminders ─────────────────────────────────────────────────────────
# Reminders, never rules: they ask the question in the company's thread and record the answer.

# /buy warns when a proposal is younger than this and nobody else has replied in its thread.
DISCUSS_HOURS = 24

# How long the vote on a proposal stays open (Discord allows up to 32 days).
POLL_HOURS = 72

# Every holding is asked "is the thesis intact?" this often, and straight away if it falls this far from its entry:
# "make the decision and stick with it, if the thesis hasn't changed" — so the price is a prompt to look, not to sell.
CHECK_EVERY_DAYS = 30
CHECK_DRAWDOWN_PCT = 0.15

# Every open proposal and position is watched: a day move past ±10% is posted in its thread, then again at ±20% and so
# on, and the same steps for the drift since it was proposed. Information only; nobody is asked anything.
MOVE_STEP = 0.10
WATCH_MINUTES = 15

# How long each horizon is, for the "horizon is up" reminder.
HORIZON_MONTHS = {"6 months": 6, "12 months": 12, "several years": 36}

# The weekly digest in the main channel: Monday 09:00, this machine's local time.
DIGEST_WEEKDAY, DIGEST_HOUR = 0, 9

# ── Reading the numbers honestly ──────────────────────────────────────────────
# Below this many closed positions, a hit rate is noise dressed as a finding.
MIN_SAMPLE_FOR_STATS = 20

# ── Discord ───────────────────────────────────────────────────────────────────
# Role needed to propose trades. Blank means anyone who can see the channel,
# which is right when the channel is private.
TRADER_ROLE = ""

# Role that may halt and resume trading, and act on anyone's proposal, without Manage Server.
ADMIN_ROLE = "Live Book Admin"   # matched ignoring capitals

# Seconds a confirmation stays clickable. Thirty was far too short: people
# reading carefully ran out of time and were told it had expired.
CONFIRM_TIMEOUT = 180
PRIVATE_SECONDS = 300   # private replies delete themselves after this; Discord allows it up to 15 minutes after a command
