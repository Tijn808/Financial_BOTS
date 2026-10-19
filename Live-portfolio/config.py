# ── The book ──────────────────────────────────────────────────────────────────
# One book, shared by everybody — one cash balance and one set of positions.
#
# Set this to what the real account actually holds, because every return figure
# is measured against it: the book's total return, the benchmark comparison and
# the records are all relative to this number. Get it wrong and nothing else is
# wrong exactly, but every percentage is.
STARTING_CASH = 10_002_650.64    # IG demo account Z67VDV, GBP

# What the standings are measured against. A return means little on its own —
# up 5% is a bad quarter if the index did 12% — so every book is reported
# beside this. Needs a feed that covers ETFs; Finnhub does, the Finviz stock
# screener does not.
BENCHMARK_TICKER = "SPY"

# ── Where it runs ─────────────────────────────────────────────────────────────
# Set DISCORD_GUILD_ID in .env and slash commands register to that one server,
# where they appear immediately. Registered globally instead, Discord can take
# up to an hour to propagate them — which looks exactly like a broken bot.
# Read from .env rather than hard-coded, since it belongs with the channel id.

# ── Who fills ─────────────────────────────────────────────────────────────────
# Requests are entered by members and filled by one person working from the
# queue. Only this role, the person named below, or a server admin may run
# /fill and /reject.
#
# Blank here means "no role grants this" — NOT "everyone", unlike TRADER_ROLE.
# Filling moves other people's books, so it fails closed: with no role set,
# only FILLER_USER_ID and admins can do it. Set a role name if you want a
# backup filler for when she is away.
FILLER_ROLE = ""

# Discord user id to mention when there is work. Right-click her name → Copy
# User ID, with Developer Mode on. Left blank, the role is mentioned instead;
# with neither set, nothing is ever pinged and she works from /queue.
FILLER_USER_ID = "968555155584843886"

# ── Pinging without spamming ──────────────────────────────────────────────────
# The pinned board is edited in place, and editing a Discord message sends no
# notification — so the board is always current and always silent. Pings are
# the exception, and these keep them rare:
#
#   * only on the empty → pending transition, never per request
#   * debounced, so a burst of requests becomes one message
#   * never during quiet hours; those wait for the pre-open digest
#
# Worst realistic case is about two pings a day.

# Wait this long after the latest request before pinging, so a flurry collapses
# into one notification.
PING_DEBOUNCE_SECONDS = 300      # 5 minutes

# ...but never sit on the oldest unpinged request longer than this.
PING_MAX_WAIT_SECONDS = 900      # 15 minutes

# No pings before or after these hours, US Eastern. Requests made in the quiet
# window are held for the digest below.
QUIET_HOURS_END_ET   = 8         # nothing pings before 08:00 ET
QUIET_HOURS_START_ET = 20        # nothing pings after 20:00 ET

# One digest each weekday at this time, Eastern, carrying everything that
# queued up overnight. 09:15 is fifteen minutes before the open.
DIGEST_HOUR_ET   = 9
DIGEST_MINUTE_ET = 15

# How often the background task wakes to check the board, pings and accruals.
TICK_SECONDS = 60

# ── Marks ─────────────────────────────────────────────────────────────────────
# The feed does not price a trade — the filler reports what she actually got.
# It marks open positions, benchmarks the standings, and sanity-checks a fill
# price against the market.
QUOTE_CACHE_SECONDS   = 30.0
FEED_CALLS_PER_MINUTE = 50

# A reported fill further than this from the market is refused as a typo. Wide
# on purpose: a real fill in a thin name can sit well away from the last print,
# and this is meant to catch 34.50 entered for 345.00. Set to 0 to disable.
PRICE_SANITY_PCT = 0.25

# ── Guardrails ────────────────────────────────────────────────────────────────
# Per member, since everyone has their own book. These catch mistakes rather
# than manage a portfolio.

# The size limits are percentages of the book rather than fixed dollars, and
# the dollar figures are derived below.
#
# This is not tidiness. Written as fixed amounts they were 10,000 / 25,000 /
# 150,000 against a book that turned out to hold 8,484 — every one of them
# between one and eighteen times the entire account, so not one could ever have
# refused anything. A limit that cannot bind is not a limit, and nothing would
# have told you: the book would simply have accepted every trade forever.
# Expressed as a share of the book they stay meaningful whatever it holds.

# Largest single trade. Exempt for trades that only reduce a position —
# otherwise a position built up in legal steps could never be closed in one go
# and /close would simply fail.
MAX_ORDER_PCT = 0.20

# Largest any one ticker may reach, measured on the position the trade would
# leave behind. Applies to shorts at the same size. Generous, because on a
# small book any worthwhile position is a real share of it; this is here to
# catch a fat finger, not to run the portfolio.
MAX_POSITION_PCT = 0.30

# Largest total gross exposure (sum of |value|). Only reachable because
# shorting is on — a short credits cash instead of spending it, so cash stops
# being the natural cap.
MAX_GROSS_EXPOSURE_PCT = 1.50

# How close to a limit a trade has to get before the limit is worth mentioning.
# A cap printed beside every request is a number that is always there and never
# means anything, which is how people learn to skip the one time it does.
CAP_NOTICE_FRACTION = 0.5

MAX_ORDER_USD          = round(STARTING_CASH * MAX_ORDER_PCT, 2)
MAX_POSITION_USD       = round(STARTING_CASH * MAX_POSITION_PCT, 2)
MAX_GROSS_EXPOSURE_USD = round(STARTING_CASH * MAX_GROSS_EXPOSURE_PCT, 2)

# Lowered from 25 because every one of these is a trade a person has to go and
# place by hand. Five members at 25 each is 125 fills in a day, which is not a
# limit on anybody — it is a limit on Jodie.
MAX_TRADES_PER_USER_PER_DAY = 10
MAX_TRADES_PER_MINUTE       = 6

# The identical request twice inside this window is refused as a double-tap.
DUPLICATE_WINDOW_SECONDS = 20

# Sub-penny names are where a misplaced decimal does the most damage.
MIN_PRICE_USD = 0.10

# Shorting. A sell past what you hold opens a short, as it would at a broker;
# the dialog warns, because that is also what a mistyped size looks like.
ALLOW_SHORTS = True

# How many pending requests one member may have waiting at once. A queue is a
# person's working list, not a dumping ground.
MAX_PENDING_PER_USER = 6

# ── Commission and fees — a FALLBACK ONLY ─────────────────────────────────────
# The account is an IG CFD account, so these are IG's share CFD charges rather
# than the per-share schedule a US broker would use. They are a fallback: /fill
# takes the real number off the confirmation, and when it is given none of this
# is used. Anything produced here is labelled an estimate wherever it appears,
# and /reconcile squares the book against the account afterwards.
#
# Figures from ig.com/uk/charges and IG's share CFD help pages, checked
# 19 October 2026. IG changes these, so they are worth re-reading occasionally.

# UK shares: a percentage of consideration, with a minimum per deal. IG quotes
# 0.10% for FTSE 350 names and 0.35% outside it. The book does not know index
# membership, so it uses the cheaper rate and under-estimates a small cap
# rather than over-estimating everything.
COMMISSION_PCT_UK = 0.0010
COMMISSION_MIN_UK = 10.00        # GBP, online

# US shares: two cents a share, with a minimum per deal.
COMMISSION_PER_SHARE_US = 0.02
COMMISSION_MIN_US       = 15.00  # USD, online

# The one that actually costs money here. IG converts at 0.8% whenever a trade
# is denominated in anything other than the account currency, charged on the
# way in and again on the way out. On a £25,000 US position that is £200 each
# way against roughly £12 of commission, so it dwarfs everything else on this
# page and is the main reason a US trade has to clear a wider bar than a UK one
# before it is worth doing.
FX_FEE_PCT = 0.008

# CFDs are not a transfer of title, so no stamp duty. This is the one place the
# account type changes the cost rather than just the rate: on a share dealing
# account a UK purchase would pay 0.5% here.
STAMP_DUTY_PCT = 0.0

# Overnight funding, charged on positions held past 22:00 UK. A CFD long is a
# borrowed position, so it pays to be held — not the same thing as the short
# borrow below, and it applies to ordinary longs that a cash account holds for
# free. IG charges the relevant interbank rate plus 3% admin on shares. The
# benchmark is not published per asset and moves, so it is a setting rather
# than a constant and is deliberately approximate.
OVERNIGHT_ADMIN_PCT = 0.03
BENCHMARK_RATE      = 0.04       # roughly SONIA/SOFR; re-check if rates move

# Kept so a non-IG account could be modelled without rewriting the maths.
COMMISSION_FLAT    = 0.0
COMMISSION_MAX_PCT = 0.0

# ── Short borrow — also a fallback ────────────────────────────────────────────
# A short is not free to hold, and hard-to-borrow small caps run from 20% to
# over 100% a year — enough to destroy a short that was directionally right.
#
# The real charge lands on the real account, so `/reconcile` is what makes the
# book match it. This daily accrual exists so the cost is visible as it builds
# rather than arriving as one unexplained gap, and `/borrow` sets a better rate
# per name when you know it. Treat the number as an indicator, not a bill.
DEFAULT_BORROW_RATE = 0.05       # 5% a year
BORROW_DAY_COUNT    = 365        # how the annual rate is divided into days

# ── Review ────────────────────────────────────────────────────────────────────
# One equity snapshot per member per day, which is what makes max drawdown, the
# equity curve and the weekly records possible. It cannot be computed
# retroactively, so the history starts the day this is switched on — and it is
# kept for years rather than months because a record nobody can look up is not
# a record. A row is about eighty bytes: five members for five years is under a
# megabyte.
KEEP_SNAPSHOT_DAYS = 1825

# ── Backups ───────────────────────────────────────────────────────────────────
# Every write keeps the previous good version of the book, plus the first good
# state of each day, beside it in state/. How many daily copies to keep.
KEEP_BACKUP_DAYS = 14

# ── Reading the numbers honestly ──────────────────────────────────────────────
# Below this many closed trades, a hit rate or an expectancy is noise dressed
# as a finding — six trades can show a 67% hit rate and mean nothing at all.
# /review says so rather than letting people draw conclusions from it.
MIN_SAMPLE_FOR_STATS = 20

# ── Resting orders ────────────────────────────────────────────────────────────
# A stop sitting at the broker fires on its own, possibly overnight. The bot
# watches the price so nobody has to: within this much of the level it says so
# once, and past it the order is marked triggered and the fill price asked for.
STOP_WARN_PCT = 2.0

# When the daily wrap goes out, US Eastern. After the close, so the numbers in
# it are the day's rather than the middle of it.
WRAP_HOUR_ET = 17

# A held position moving more than this in a day is worth saying out loud.
# Deliberately high — small caps move 10% on nothing, and an alert that fires
# every day is an alert nobody reads.
BIG_MOVE_PCT = 12.0

# ── Staying square with the account ───────────────────────────────────────────
# The book only knows what it was told. Costs it had to estimate, interest, a
# corporate action, a fill somebody mistyped — any of these put it quietly out
# of step with the real balance, and the longer that runs the harder it is to
# work out where it started.
#
# /reconcile squares it. This is how many days may pass before the board and
# /status start saying so. Nothing is forced and nothing extra is pinged: it
# shows up where people are already looking.
RECONCILE_EVERY_DAYS = 7

# ── Awards ────────────────────────────────────────────────────────────────────
# A leaderboard has one winner and everybody else, which is precisely how these
# channels go quiet. /awards hands out several different things to be good at,
# so being behind on P&L does not mean being out of it. Below this many trades
# somebody is not in the running for an award — a title won on two trades is
# a joke rather than a prize.
AWARD_MIN_TRADES = 3

# ── Discord ───────────────────────────────────────────────────────────────────
# Members need this role to request trades. Blank means anyone who can see the
# channel can trade — which is the right setting when the channel is private,
# because access to the channel already decides who is in the game and a second
# gate inside the bot is bookkeeping for no added safety.
TRADER_ROLE = ""

# How long a request may sit on the queue before it is taken off.
#
# A request is an opinion about a price. Two days later it is an opinion about
# a price that no longer exists, and filling it then is worse than not filling
# it at all: the person has moved on and the filler is placing yesterday's
# trade at today's price. Nobody has to tidy up, and nobody is quietly left
# holding a request they have forgotten about.
#
# Stops waiting to be placed never expire — they protect a position that still
# exists. Set to 0 to turn expiry off entirely.
REQUEST_EXPIRY_HOURS = 24

# Seconds a confirmation dialog stays clickable before it expires unused.
CONFIRM_TIMEOUT = 30

# ── Surviving downtime ────────────────────────────────────────────────────────
# The bot runs on a desk, not in a datacentre, so it will be off sometimes.
# Discord keeps no record of a slash command nobody answered, which means a
# /buy typed while the machine was asleep is gone and no API can get it back.
# Ordinary messages are kept forever, so the same requests are accepted as
# text and replayed on startup. textcmd.py has the syntax.
#
# This needs the Message Content intent enabled for the application, in the
# Developer Portal under Bot. Without it Discord hands over the fact that a
# message exists but not what it said, and the bot falls back to posting a
# notice that it was away. Nothing breaks either way.
TEXT_REQUESTS = True

# How old a recovered request may be and still go on the queue. A request is
# an idea about a price, and the idea goes stale: past this it is listed for
# the person to send again rather than put in front of the filler, who would
# otherwise be asked to place yesterday's trade at today's price.
RECOVER_MAX_AGE_HOURS = 12

# Don't mention an absence shorter than this. A restart after a deploy or a
# ten-minute reboot is not news, and saying so every time trains people to
# ignore the one that matters.
OFFLINE_NOTICE_AFTER_MINUTES = 60

# Most messages the bot reads back are conversation. This caps how far it
# looks on startup, so a fortnight away does not mean paging through
# everything that was said since.
RECOVER_SCAN_LIMIT = 400

# Pages of that size the catch-up will read before giving up. Reading only the
# first page of a long backlog scans the wrong end of it — the stale requests
# get reported while the recent ones go unseen — so it pages forward to the
# present. One page is the ordinary case; this is a bound against a channel
# that has run for months unattended, not an expected cost.
RECOVER_MAX_PAGES = 10

# ── Currency ──────────────────────────────────────────────────────────────────
# What the account is actually denominated in. Every cash figure, limit and
# return is in this, whatever currency the instrument itself trades in.
BOOK_CURRENCY = "GBP"

# An exchange rate is a price and goes stale. Cached this long, then refetched.
# Short enough that a day's move does not sit in the book unnoticed, long
# enough that the free rate sources are not hammered.
FX_MAX_AGE_SECONDS = 900
FX_TIMEOUT_SECONDS = 8

# ── Saying why ────────────────────────────────────────────────────────────────
# A buy has to come with a reason. Not validated beyond being present: the
# point is not the sentence, it is being made to stop for a second before
# putting money on something. Somebody determined to say nothing can type a
# slash and move on, and the fact that they chose to is itself worth having in
# the log — /review reads these back, and "/" six times in a row says
# something that six thoughtful notes would not.
REQUIRE_NOTE = True


# ── How long a trade was meant to last ────────────────────────────────────────
# A target and a stop say where you will get out. They say nothing about when,
# and "when" is where most plans quietly fail: the day trade that is still open
# three weeks later because it went the wrong way is the single most documented
# mistake in retail trading, and it never feels like a decision at the time.
#
# Stated at entry, it becomes checkable afterwards. "You called this a day
# trade and held it eleven days" is a fact about the person rather than about
# the stock, which is the only kind of feedback worth giving.
#
# Each horizon is (label, longest it should run in days, what it means). The
# bounds are deliberately generous: this is meant to catch a trade that has
# drifted into being a different trade, not to police a day either way.
HORIZONS = {
    "day":      ("Day trade",  1,   "in and out the same session"),
    "swing":    ("Swing",      15,  "a few days to a couple of weeks"),
    "position": ("Position",   None, "weeks or months, no upper bound"),
}

# Below this many closed trades, nothing is said about somebody's horizons.
# Overrunning once is an outcome; overrunning repeatedly is a habit, and only
# the second is worth raising.
HORIZON_MIN_SAMPLE = 4
