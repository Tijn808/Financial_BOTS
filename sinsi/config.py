# ── Thresholds ─────────────────────────────────────────────────────────────────
# Edit these to tune signal sensitivity. All $ values in USD.

# Form 4 — Insider Buys
MIN_BUY_VALUE_USD      = 5_000   # absolute floor — anything below this is noise regardless of score
BIG_BUY_VALUE_USD      = 500_000 # flag as "large buy" above this
MIN_SIGNIFICANCE_SCORE = 30      # significance gate — buys scoring below this are not posted
                                  # 30–45: notable, 45–60: strong, 60+: exceptional
MIN_SELL_SCORE         = 45      # sells are noisier — require stronger signal to post
                                  # 45 = CEO selling 50%+ position, or near 52W high

# Transaction codes that are NOT genuine buying decisions — skip them
# M=option exercise, A=award/grant, G=gift, F=tax withholding, J=other, W=will
SKIP_CODES = {"M", "A", "G", "F", "J", "W"}

# Cluster Buying — several DIFFERENT insiders at one company in a short window.
# Distinct from accumulation below, which is ONE insider buying repeatedly.
# Counted per person, not per filing: an insider who files five times in the
# window is one member of the cluster, not five.
CLUSTER_WINDOW_DAYS   = 10
CLUSTER_MIN_INSIDERS  = 2
CLUSTER_MIN_TOTAL_USD = 100_000   # gate for the standalone cluster ALERT only;
                                  # the score dimension has its own size tiers so
                                  # a modest cluster still lifts the score.

# ── Accumulation (one insider buying repeatedly over time) ────────────────────
# Cluster detection answers "are several insiders buying at once?".  Accumulation
# answers the different question "has THIS insider been buying over and over?".
# Without it a serial accumulator scores worse on every successive buy, because
# the position-increase term shrinks as their position grows (COE's CEO added
# $226M across 118 filings and never scored above 15 on the position term).
ACCUM_WINDOW_DAYS     = 180   # how far back the per-insider buy ledger looks
ACCUM_SEED_DAYS       = 365   # deeper history pulled once per company on first scan

# Backfill is expensive: a prolific daily filer can have 400+ Form 4s in a year,
# and EDGAR returns HTTP 429 if you sustain too high a request rate. Seeding a
# whole watchlist in one cycle would trip that and leave companies unseeded, so
# we backfill only a couple of companies per scan and let the rest follow on
# later cycles. A 20-ticker watchlist is fully seeded within about an hour.
ACCUM_SEED_PER_CYCLE  = 2

# A "buy day" is one calendar date on which the insider bought, regardless of how
# many line items the Form 4 splits it into.  RCG's CEO files ~6 lots per day;
# counting raw transactions would massively overstate persistence.
ACCUM_MIN_BUY_DAYS    = 3     # fewer distinct buy days than this scores nothing

# Cumulative-value bypass: an insider whose buys individually fall under the
# per-filing dollar floor still qualifies once their window total clears this.
# Fixes RCG, where each day is ~$2.1K against a $5K floor but the window total
# runs into six figures.
ACCUM_BYPASS_MIN_USD  = 25_000

# Escalation gating — how often a known accumulator may re-alert.
# Without this RCG's CEO would post every trading day for years.
ACCUM_COOLDOWN_DAYS   = 21    # quiet period after an accumulation alert
ACCUM_ESCALATION_MULT = 2.0   # …unless cumulative $ has grown by this multiple
ACCUM_ESCALATION_SPIKE = 3.0  # …or a single buy is this many × the running average

# Short Squeeze Score (out of 100) — alert when score >= SQUEEZE_ALERT_SCORE
SQUEEZE_ALERT_SCORE     = 50

# Score contributions (stacking where noted)
SCORE_SHORT_PCT_HIGH    = 20   # short interest > SHORT_PCT_HIGH
SCORE_SHORT_PCT_EXTREME = 20   # short interest > SHORT_PCT_EXTREME  (stacks)
SCORE_DTC_HIGH          = 15   # days to cover  > DTC_HIGH
SCORE_DTC_EXTREME       = 15   # days to cover  > DTC_EXTREME        (stacks)
SCORE_SMALL_FLOAT       = 10   # float shares   < FLOAT_SMALL_SHARES
SCORE_INSIDER_FLOAT     = 10   # insider ownership % > INSIDER_FLOAT_PCT
SCORE_HIGH_BORROW       = 10   # borrow rate    > BORROW_HIGH_PCT

# Score thresholds
SHORT_PCT_HIGH        = 0.20   # 20% of float shorted
SHORT_PCT_EXTREME     = 0.40   # 40%
DTC_HIGH              = 5      # days to cover
DTC_EXTREME           = 10
FLOAT_SMALL_SHARES    = 50_000_000
INSIDER_FLOAT_PCT     = 0.10   # 10% of float held by insiders
BORROW_HIGH_PCT       = 0.05   # 5% annualized borrow rate

# High Borrow standalone alert (separate from squeeze score)
BORROW_ALERT_PCT = 0.10        # 10% annualized

# Alert cooldowns — minimum hours between repeat alerts for the same ticker
SQUEEZE_COOLDOWN_HOURS = 24
BORROW_COOLDOWN_HOURS  = 12

# ── Price Action ──────────────────────────────────────────────────────────────
REL_VOL_NOTABLE   = 2.0    # relative volume above this = flag as notable
PERF_WEEK_WEAK    = -0.10  # down 10%+ this week = buying into weakness
PERF_MONTH_WEAK   = -0.20  # down 20%+ this month = buying into weakness
PCT_FROM_52W_LOW  = 0.15   # within 15% of 52W low = near the bottom

# ── Director Buy (special case for micro-caps) ────────────────────────────────
# A director (not just exec) buying into a micro-cap with short interest
# is worth flagging even when the exec-only role filter is active.
DIRECTOR_BUY_MAX_CAP   = 100_000_000  # $100M — micro-cap threshold
DIRECTOR_BUY_MIN_SHORT = 0.15         # 15% short interest minimum

# ── Large cap thresholds ──────────────────────────────────────────────────────
# Tiered minimum buy value — small buys at large caps are noise
LARGE_CAP_THRESHOLD    = 500_000_000   # $500M — above this = large cap
MEGA_CAP_THRESHOLD     = 5_000_000_000 # $5B   — above this = mega cap
MIN_BUY_LARGE_CAP      = 50_000        # $50K minimum for $500M–$5B companies
MIN_BUY_MEGA_CAP       = 100_000       # $100K minimum for $5B+ companies

# Suppress squeeze score on large caps — it's not a relevant signal above this
SQUEEZE_SUPPRESS_CAP   = 2_000_000_000 # $2B

# ── Large-cap discovery lane ──────────────────────────────────────────────────
# Discovery's screen (filters.json) deliberately targets small caps — "where
# nobody else is looking". That left a size band with no lane at all: the
# watchlist scanner only sees tickers named in advance, and the discovery screen
# rejects anything above filters.json market_cap.max ($500M). A mega-cap insider
# cluster could therefore never alert from either path, however large.
#
# Measured against the case that exposed it: three Pfizer insiders — two
# directors and the Chairman/CEO — bought ~$2.96M between 2026-08-05 and
# 2026-08-12, none on a 10b5-1 plan, and the stock ran +10.7% over the three
# weeks that followed. Every one of those buys cleared MIN_BUY_MEGA_CAP tenfold
# and the group cleared CLUSTER_MIN_TOTAL_USD thirtyfold. Nothing fired.
#
# This lane only ever runs on names the small-cap screen has already rejected
# for being too big, and its gates are far stricter than the small-cap ones: at
# this size a lone six-figure buy is noise, so it takes either a real
# multi-insider cluster or a large buy from someone who runs the company.
LARGECAP_LANE_ENABLED    = True
LARGECAP_LANE_MIN_CAP    = 5_000_000_000  # $5B — mega cap only, not every large cap
LARGECAP_CLUSTER_MIN_USD = 500_000        # 2+ distinct insiders, this much between them
LARGECAP_EXEC_MIN_USD    = 250_000        # or one CEO/CFO-level buy of this size

# Fetch more filings for large caps (more insiders filing)
LOOKUP_FILING_LIMIT    = 40            # raised from 15

# ── Polling ───────────────────────────────────────────────────────────────────
POLL_INTERVAL = 300   # seconds between full scans (5 min)
LOOKBACK_DAYS = 7     # how far back to look for new filings on first run

# ── Federal awards (USASpending) ──────────────────────────────────────────────
# The old scanner posted every award above a flat $5M with no scoring, which
# pointed it at the least tradeable end of the data: in a live 30-day sample the
# 100 largest awards went almost entirely to national labs, universities and
# nonprofits — 1 of 79 recipients was publicly traded.
#
# The floor is lower now because materiality, not absolute size, decides whether
# an award matters. A $3M contract at a $40M-cap company is far more significant
# than a $700M contract at Regeneron.
GRANT_MIN_AWARD_USD   = 1_000_000
# Calibrated to the observed distribution rather than to a round number. Once
# supporting factors are weighted by materiality (see data/grant_score.py) the
# scores compress hard and honestly: across 30 days of federal spending the
# tradeable awards ran 63, 43, 26, then 10 and below. A gate of 25 takes the
# three that matter and stops just above the cliff. Raising it to 30 would have
# discarded a $150M/yr award worth 20% of the recipient's revenue.
GRANT_MIN_SCORE       = 25
GRANT_LOOKBACK_DAYS   = 7

# Awards are pulled in SIZE BANDS rather than as one list sorted by amount.
# Sorting purely by size and taking the first N pages means the scanner never
# sees anything below the cut: measured live, a 3-page pull bottomed out at
# $202M, so every award smaller than that was invisible. That is precisely the
# wrong blind spot — a $6M contract at a $40M-cap company is the signal this
# scanner exists to find, while a $202M award at a mega-cap is noise.
# Each band gets its own pagination budget so small awards are always covered.
GRANT_BANDS = [
    (2_000_000,    10_000_000),
    (10_000_000,   50_000_000),
    (50_000_000,   250_000_000),
    (250_000_000,  None),
]
GRANT_PAGES           = 2      # pages of 100 per band per award-type group

# Market data is fetched only for awards that survive resolution, best-first.
# Caps the Finviz calls one cycle can make.
GRANT_MARKET_LOOKUPS  = 40

# Only alert on awards to listed companies. Everything else is untradeable, and
# it is the overwhelming majority of federal spending. Turn off to see the raw
# firehose again (unresolved recipients then post unscored).
GRANT_PUBLIC_ONLY     = True

# One company often wins many separate awards in a single window — Booz Allen
# produced six qualifying awards in one 30-day sample. Post the strongest per
# company and stay quiet afterwards unless a materially better award lands.
GRANT_TICKER_COOLDOWN_DAYS = 7
GRANT_ESCALATION_POINTS    = 10   # re-alert early only if this much higher-scoring

# USASpending re-surfaces an award every time it is modified, so a contract
# signed years ago keeps reappearing. Only awards whose period of performance
# began within this window count as genuinely new revenue.
GRANT_NEW_AWARD_DAYS = 120

# How stale an underlying contract may be before its modifications are dropped.
# Without this the scanner posts amendments to contracts signed years ago —
# a 2018 contract resurfacing in 2026 reads as old news however large it is.
GRANT_MAX_CONTRACT_AGE_DAYS = 730     # 2 years

# ...unless the award is genuinely transformative. A modification worth more
# than this share of the recipient's annual revenue is real news regardless of
# when the underlying contract was signed, so it survives the age cut.
GRANT_STALE_OVERRIDE_REV = 0.25

# Ask USASpending for contracts SIGNED in the window rather than any contract
# TOUCHED in it. date_signed removes stale amendments at the source: with the
# default filter every one of the top 20 rows was a contract started over a year
# ago; with date_signed, none were.
# Note this is very restrictive on its own — measured over 30 days it yielded no
# award to a listed company worth more than 1% of that company's revenue — so it
# runs alongside the normal pass rather than replacing it.
GRANT_SIGNED_ONLY = False

# Recipients matched only from a leading word ("lead" confidence) are informed
# guesses, not facts — live sampling produced GAP SOLUTIONS -> Gap Inc and
# DIXIE MARINE -> Dixie Group. They must clear a higher bar before they are
# worth your time verifying.
GRANT_MIN_SCORE_LEAD = 35

# ── Auto-watchlist ────────────────────────────────────────────────────────────
# A ticker SINSI keeps flagging is one you are already effectively watching, so
# it adds itself rather than waiting to be added by hand. Two flags is the bar:
# one alert is a single event, two is a pattern worth following. Watchlist
# membership brings the deeper Form 4 history backfill and per-cycle price
# refresh, which is what makes flag tracking accurate for that ticker.
AUTO_WATCHLIST_ENABLED     = True
AUTO_WATCHLIST_AFTER_FLAGS = 2

# ── Channel volume guard ──────────────────────────────────────────────────────
# A last line of defence applied to EVERY ticker-bearing alert, on top of the
# per-scanner cooldowns above. Those cover accumulation, grants, squeeze and
# borrow, but cluster, insider buy/sell, activist and dilution alerts had none —
# GWRS posted three cluster cards and IDAI three in a single afternoon.
#
# Same ticker, same signal, inside this window: suppressed.
ALERT_COOLDOWN_HOURS = 12

# …unless the alert is materially stronger than the one that was posted. A
# cooldown that silences genuinely new information is a worse failure than a
# duplicate, so a big jump in score always gets through.
ALERT_ESCALATION_POINTS = 15
