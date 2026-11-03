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
STARTING_CASH = 1_018_903.58   # IBKR paper account DU*, 3 Nov 2026

# What the book is measured against. Up 5% is a bad quarter if the index did 12%.
BENCHMARK_TICKER = "SPY"

# ── IBKR ──────────────────────────────────────────────────────────────────────
# IB Gateway on this machine. 4002 is the paper port; 4001 would be live, and
# nothing here should ever point at it.
IBKR_HOST      = "127.0.0.1"
IBKR_PORT      = 4002
IBKR_CLIENT_ID = 11
IBKR_TIMEOUT   = 20

# ── Currency ──────────────────────────────────────────────────────────────────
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

# Largest any one name may reach, long or short.
MAX_POSITION_PCT = 0.30

# Largest total gross exposure, longs plus shorts.
MAX_GROSS_EXPOSURE_PCT = 1.50

# How close to a limit a trade has to get before the limit is mentioned. A cap
# printed beside every request is a number people learn to skip.
CAP_NOTICE_FRACTION = 0.5

ALLOW_SHORTS = True

# ── Saying why ────────────────────────────────────────────────────────────────
# The note is the point of the book. A position opened without a reason can't be
# judged later, and a reason written afterwards is just a description of what
# happened.
REQUIRE_NOTE = True

# ── Reading the numbers honestly ──────────────────────────────────────────────
# Below this many closed positions, a hit rate is noise dressed as a finding.
MIN_SAMPLE_FOR_STATS = 20

# ── Discord ───────────────────────────────────────────────────────────────────
# Role needed to propose trades. Blank means anyone who can see the channel,
# which is right when the channel is private.
TRADER_ROLE = ""

# Seconds a confirmation stays clickable. Thirty was far too short: people
# reading carefully ran out of time and were told it had expired.
CONFIRM_TIMEOUT = 180
