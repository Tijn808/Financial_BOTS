# Financial Information Bots

Bots that watch different corners of the public-filing record and post to Discord
when something worth looking at shows up. Everything is scored before it posts —
the goal is a channel you actually read, not a firehose.

| Bot | Watches | Roughly |
|---|---|---|
| **SINSI** | SEC filings for a watchlist + all of EDGAR | a few alerts/week |
| **TINA** | 13F institutional holdings | quarterly, in bursts |
| **MARGOT** | Federal contracts and grants | ~1 alert/week |

MARGOT runs inside the SINSI scanner process — there is no separate service.

---

## SINSI — SEC EDGAR scanner

Every Form 4 is scored before an alert goes out, not just filtered by dollar
value. A $50K buy by a CEO doubling their stake in a $30M company is a stronger
signal than a $500K buy by a director at a large cap, and the scoring reflects
that.

**What it watches**

- **Insider buys and sells** — scored for conviction, materiality, role,
  accumulation and cluster
- **Accumulation** — one insider buying repeatedly over months
- **Cluster buys / sells** — several *different* insiders inside a 10-day window
- **Squeeze setups** — short float, days to cover, borrow rate, float size,
  insider ownership
- **Activist filings** — new 13D/13G (someone crossed 5%)
- **Dilution warnings** — S-1, S-3, 424B (a 424B means shares are selling now)
- **Discovery** — broad scan across all of EDGAR, surfaces buys outside the
  watchlist

**Flag tracking.** Every alert records the price at the moment it fired, so
alert quality can be measured afterwards instead of guessed at. `--flagged`
shows the move since each flag, broken down by signal type and score band. A
ticker that alerts twice adds itself to the watchlist.

**Slash commands**

| Command | What it does |
|---|---|
| `/lookup TICKER` | Price, float, short %, borrow rate, squeeze score, recent insider activity |
| `/add TICKER` | Add a ticker to the watchlist |
| `/remove` | Dropdown to remove a ticker |
| `/list` | Show the watchlist |
| `/perf` | Price performance since each ticker was added |
| `/scores` | Squeeze scores with contributing factors |
| `/filter` | View and edit discovery filters |

CLI extras: `main.py --flagged` (what was flagged and what it did since),
`--flagged --no-refresh` (stored prices, no API calls).

Right-click any message containing `$TICKER` → Apps → **Lookup in SINSI**.

---

## TINA — 13F institutional holdings tracker

Scans followed funds' 13F filings as they hit EDGAR, diffs against the previous
quarter, and posts what changed. The interesting alerts are where several funds
enter the same small-cap in one quarter without knowing about each other.

- **New positions**, **adds/trims**, **exits**
- **Overlap enters** — a new entry already held by 2+ other followed funds
- **Pile-in** — 2+ funds now hold the same small-cap (≤$2B) this quarter
- **Emergent consensus** — 3+ funds enter the same ticker in one period

| Command | What it does |
|---|---|
| `/holdings FUND` | Current holdings for a followed fund |
| `/overlap` | Tickers held by two or more followed funds |
| `/lookup TICKER` | Which followed funds hold a ticker |
| `/funds` | List followed funds |

---

## MARGOT — Federal awards scanner

Posts to a dedicated `#grants` channel. The hard part is not finding awards,
it is discarding them: in a live 30-day sample, 1,561 awards produced 1 alert.

**The recipient must be a listed company.** Most federal money goes to national
laboratory operating LLCs, universities and nonprofits — untradeable, and the
overwhelming majority of the feed. Recipient resolution is therefore the primary
filter, not an enrichment step.

**Size alone is the wrong yardstick.** Measured on real awards:

| | Award | Annualised vs revenue | |
|---|---:|---:|---|
| SIGA | $627M | 106% | transformative |
| Booz Allen | $1,176M | ~1% | routine |
| Boeing | $22,442M | <1% | noise |

Boeing's is the largest by dollars and the least significant by impact — it runs
32.9 years and is 12% outlaid. Awards are annualised over their period of
performance and measured against **revenue** before anything else counts.

**Amendments to old contracts are dropped.** USASpending re-surfaces an award
every time it is modified, and only ~4% of returned rows have actually just
begun. Contracts signed more than two years ago are discarded unless the award
is worth over 25% of the recipient's annual revenue.

Cards carry the score and its reasoning, annualised value, period of
performance, how much has actually been paid out, competition (a contract with
one bidder tends to renew), what was bought via PSC/NAICS, and the company's
own 8-K if one was filed near the award — read to confirm it is genuinely
contract-related rather than assumed from its date.

---

## Setup

Python 3.11+, two Discord bots (one for SINSI, one for TINA), and webhook URLs.

```bash
git clone <repo>
cd financial-information-bots
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**sinsi/.env**
```
DISCORD_WEBHOOK_URL=         # alert channel webhook
DISCORD_BOT_TOKEN=           # slash command bot token
ALLOWED_CHANNEL_ID=          # restrict slash commands to one channel
DISCORD_GRANTS_WEBHOOK_URL=  # MARGOT — #grants channel webhook
```

**tina/.env**
```
DISCORD_WEBHOOK_URL=
DISCORD_BOT_TOKEN=
ALLOWED_CHANNEL_ID=
```

Four processes, or the systemd user services:

```bash
cd sinsi && python main.py   # SINSI scanner (MARGOT runs inside this)
cd sinsi && python bot.py    # SINSI slash commands
cd tina  && python main.py   # TINA scanner
cd tina  && python bot.py    # TINA slash commands
```

---

## Scoring

### Insider buy score (0–100)

Five dimensions. Conviction, Materiality and Role describe a single
transaction; Accumulation and Cluster describe patterns across time and people.

**Conviction (up to 40)** — what the insider is risking relative to themselves.
Position increase is measured across the accumulation window when there is
history, not just this one transaction, because a 1% add repeated forty times is
not the same as a single 1% add.

| Factor | Points |
|---|---|
| Position +10% / +25% / +50% / +100% / +200% | 4 / 9 / 14 / 20 / 25 |
| First-ever open-market purchase | 22 |
| Discretionary (not a 10b5-1 plan) | +10 |
| Buying within 20% / 10% of the 52-week low | +5 / +10 |

**Materiality (up to 35)** — buy value against market cap, float value and
average daily volume. Withheld entirely when the Form 4's share basis disagrees
with the market data, which happens for ADR issuers where the filing counts
ordinary shares and the quote is in ADS terms.

**Role (up to 15)**

| Role | Points |
|---|---|
| CEO / CFO / Principal Executive / Principal Financial | 15 |
| COO / CTO / CRO / President | 11 |
| Director | 7 |
| Other officer | 5 |

**Accumulation (up to 30)** — *one* insider buying repeatedly. Counted in
distinct buy **days**, not filings: a Form 4 split across ten line items is one
decision. Scores persistence, cumulative dollars against market cap, months
spanned, and whether they are averaging down or buying while underwater.
Discounted when the pattern is a 10b5-1 programme, since a scheduled plan is
metronomic by construction.

**Cluster (up to 25)** — several *different* insiders inside the window.
Counted per person, so one insider filing five times is one cluster member.
Scores distinct insiders, combined size, seniority mix (a CEO and an outside
director is stronger corroboration than two people from the same office), and
how tightly the buys are grouped.

Tiers: below 30 filtered, 30–49 notable, 50–69 strong, 70+ exceptional.

### Insider sell classification

Insiders sell for many reasons and buy for one. Only code S (open-market sale)
is scored. Tax withholding (F), gifts (G) and tender offers (U) are dropped
before scoring. Exercise-and-dump — an option exercise (M) paired with a
same-filing sale — takes a 15-point penalty.

### Federal award score (0–100)

Impact (0–40) **gates** the rest: the supporting dimensions are multiplied by
how material the award is, reaching full weight around 15% of annual revenue.
Without that, a prestigious contract at a giant company outranked a
transformative one at a small company.

| Dimension | Max | Measures |
|---|---:|---|
| Impact | 40 | annualised value vs revenue (market cap as fallback) |
| Novelty | 20 | a new award, or an amendment to an old one |
| Programme | 20 | PSC/NAICS work type and awarding office |
| Commitment | 10 | committed dollars vs an unexercised ceiling |
| Competition | 12 | sole-source work renews; commodity recompetes walk |
| Confluence | 10 | insiders or institutions already positioned here |

Tiers: 55+ exceptional, 35+ strong, 25+ notable. Gates are calibrated to the
observed distribution rather than round numbers.

### Squeeze score (0–100)

| Factor | Max |
|---|---:|
| Short float % | 25 |
| Days to cover | 20 |
| Borrow rate | 20 |
| Float size | 20 |
| Insider ownership | 15 |

50+ triggers a Squeeze Setup alert; the score also appears on insider buy
alerts and `/lookup`.

---

## Keeping the channel readable

- **Per-ticker volume guard** — same ticker, same signal inside 12 hours is
  suppressed, unless the new alert scores 15+ points higher
- **Accumulation cooldown** — 21 days, unless cumulative buying doubles
- **Federal awards** — 7 days per company, strongest award only
- **Squeeze / borrow** — 24h / 12h
- **State is checkpointed mid-cycle**, so a restart or crash cannot resurrect an
  alert that was already sent

---

## Data sources

| Data | Source |
|---|---|
| Insider filings, 13F, dilution | SEC EDGAR submissions API |
| Activist filings | SEC EDGAR full-text search (EFTS) |
| Company 8-K disclosure | SEC EDGAR submissions API |
| CUSIP → ticker | OpenFIGI (US-exchange listings only) |
| Company name → ticker | EDGAR `company_tickers_exchange.json` |
| Price, volume, market cap, revenue, short interest, float | Finviz |
| Borrow rate | iborrowdesk.com (Interactive Brokers data) |
| Federal awards | USASpending.gov public API (search + per-award detail) |
