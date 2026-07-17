# SINSI × TINA × MARGOT

Three bots running 24/7, watching different parts of the market and posting to Discord when something worth looking at shows up.

---

## SINSI — SEC EDGAR scanner

Watches a watchlist of small and mid cap stocks for anything filed with the SEC. Every Form 4 gets scored before an alert goes out — not just filtered by dollar value. A $50K buy by a CEO doubling their stake in a $30M company is a stronger signal than a $500K buy by a director in a large cap, and the scoring reflects that.

**What it watches:**

- **Insider buys and sells** — every Form 4 on a watchlist ticker, scored for conviction, materiality, and role
- **Cluster buys / sells** — two or more insiders filing in the same 7-day window
- **Squeeze setups** — composite score across short float, days to cover, borrow rate, float size, and insider ownership
- **Activist filings** — new 13D/13G filings (someone crossed 5% and may be pushing for change)
- **Dilution warnings** — S-1, S-3, 424B prospectuses (a 424B means shares are being sold right now)
- **Discovery** — broad scan across all of EDGAR every cycle, surfaces significant executive buys outside the watchlist

**Slash commands:**

| Command | What it does |
|---|---|
| `/lookup TICKER` | Full snapshot — price, float, short %, borrow rate, squeeze score, recent insider activity |
| `/add TICKER` | Adds a ticker to the watchlist |
| `/remove` | Dropdown to remove a ticker |
| `/list` | Shows the current watchlist |
| `/perf` | Price performance since each ticker was added |
| `/scores` | Current squeeze scores with contributing factors |
| `/filter` | View and edit discovery scanner filters |

Right-click any message containing `$TICKER` → Apps → **Lookup in SINSI** for a quick snapshot without typing.

---

## TINA — 13F institutional holdings tracker

TINA watches a set of followed funds and scans their 13F filings as soon as they hit EDGAR. When a new quarterly filing comes in it diffs the holdings against the previous quarter, scores new positions, and posts what changed.

The interesting alerts are the ones where multiple funds enter the same small-cap position in the same quarter without knowing about each other — that's the pile-in signal.

**What it watches:**

- **New positions** — funds entering a ticker they didn't hold last quarter
- **Adds and trims** — significant size changes to existing positions
- **Exits** — full position closes
- **Overlap enters** — a new entry that's already held by two or more other followed funds
- **Pile-in alerts** — a new entry where 2+ funds now hold the same small-cap (≤$2B market cap) this quarter
- **Emergent consensus** — when three or more funds all enter the same ticker in the same period

**Slash commands:**

| Command | What it does |
|---|---|
| `/holdings FUND` | Shows current holdings for a followed fund |
| `/overlap` | Tickers held by two or more followed funds simultaneously |
| `/lookup TICKER` | Check which followed funds hold a ticker |
| `/funds` | List all followed funds |

---

## MARGOT — Federal awards scanner

MARGOT pings when a new federal contract or grant above $5M is published to USASpending.gov. Runs every two hours, covers both contracts (DoD, NASA, DHS procurement) and grants (NIH, SBIR/STTR, R&D). Posts to a dedicated `#grants` channel.

---

## Setup

Python 3.11+, two Discord bots (one for SINSI, one for TINA), and a set of webhook URLs.

```bash
git clone <repo>
cd BOT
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
DISCORD_WEBHOOK_URL=         # TINA alert channel webhook
DISCORD_BOT_TOKEN=           # TINA slash command bot token
ALLOWED_CHANNEL_ID=
```

Run all four processes (or use the systemd services in `.config/systemd/user/`):

```bash
cd sinsi && python main.py   # SINSI scanner
cd sinsi && python bot.py    # SINSI slash commands

cd tina && python main.py    # TINA scanner
cd tina && python bot.py     # TINA slash commands
```

MARGOT runs inside the SINSI scanner — no separate process needed.

---

## Scoring

### Insider buy score (0–100)

A flat dollar threshold misses the point. The score normalises for company size and what the insider is actually risking.

**Conviction (up to 40 pts)** — what the insider is risking relative to themselves

| Factor | Points |
|---|---|
| Position increase > 10% | 4 |
| Position increase > 25% | 9 |
| Position increase > 50% | 14 |
| Position increase > 100% (doubled) | 20 |
| Position increase > 200% | 25 |
| First-ever open market purchase | 22 |
| Discretionary (not a 10b5-1 plan) | +10 |
| Buying within 20% of 52W low | +5 |
| Buying within 10% of 52W low | +10 |

**Materiality (up to 35 pts)** — how significant is this buy relative to the company

| Factor | Points |
|---|---|
| Buy = 0.1% of market cap | 4 |
| Buy = 0.5% of market cap | 8 |
| Buy = 1% of market cap | 12 |
| Buy = 2%+ of market cap | 15 |
| Buy = 0.1% of float value | 3 |
| Buy = 0.5% of float value | 7 |
| Buy = 1%+ of float value | 10 |
| Buy = 0.5x avg daily volume | 3 |
| Buy = 2x avg daily volume | 6 |
| Buy = 5x+ avg daily volume | 10 |

**Role (up to 15 pts)**

| Role | Points |
|---|---|
| CEO / CFO / Principal Executive / Principal Financial | 15 |
| COO / CTO / CRO / President | 11 |
| Director | 7 |
| Other officer | 5 |

Score tiers: below 30 = filtered, 30–49 = notable, 50–69 = strong, 70+ = exceptional.

### Insider sell classification

Insiders sell for all kinds of reasons but only buy for one. The pipeline only scores code S (open-market sale). Tax withholding (F), gifts (G), and tender offers (U) are dropped before scoring. Exercise-and-dump detection catches option exercises (M) paired with a same-filing sale — those get a 15-point penalty.

### Squeeze score (0–100)

| Factor | Max pts |
|---|---|
| Short float % | 25 |
| Days to cover | 20 |
| Borrow rate | 20 |
| Float size | 20 |
| Insider ownership | 15 |

50+ triggers a Squeeze Setup alert. The score is also shown on every insider buy alert and `/lookup`.

---

## Data sources

| Data | Source |
|---|---|
| Insider filings | SEC EDGAR submissions API |
| Activist filings | SEC EDGAR full-text search (EFTS) |
| Dilution filings | SEC EDGAR submissions API |
| 13F institutional holdings | SEC EDGAR |
| CUSIP → ticker | OpenFIGI (US-exchange listings only) |
| Short interest and float | Finviz (FINRA bi-monthly data) |
| Borrow rate | iborrowdesk.com (Interactive Brokers data) |
| Price, volume, market cap | Finviz screener |
| Federal awards | USASpending.gov public API |
