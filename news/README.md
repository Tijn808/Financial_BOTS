# NORA — news scanner

Fourth service alongside SINSI, TINA and MARGOT. Posts news for tickers the
other bots are already tracking, to its own `#news` channel.

## Universe

Read-only from SINSI: everything on `sinsi/watchlist.json` plus every ticker in
`sinsi/state/state.json` under `flagged`. It is never written to, so NORA cannot
clobber SINSI's state — both processes write their whole state file at once.

The universe therefore grows by itself. When SINSI's auto-watchlist adds a
ticker after two flags, NORA picks it up on the next cycle.

## Sources

Yahoo Finance RSS and Finviz, unioned and deduped. No API key needed.

IBKR is deliberately not used. Its MCP connector exposes no news tool; its
Client Portal API needs a locally-running gateway re-authenticated roughly
daily; and its news feeds (Dow Jones, Reuters, Benzinga) are licensed for the
account holder's personal use, so republishing them to a shared Discord channel
would likely breach those terms.

## Filtering

Two passes, both narrow on purpose — a filter that guesses at importance will
eventually drop the headline that mattered.

- **Relevance**: the headline must name the ticker or a distinctive word from
  the company name. Yahoo's per-ticker feed includes articles that only mention
  a ticker in passing — AEHR's feed returned a piece headlined about Lam
  Research.
- **Noise**: price-action filler, listicles, head-to-head comparisons and
  sell-side price-target chatter. On a 10-ticker sample this suppressed 27 of 51
  headlines.

Material events (contract, clinical, M&A, capital, guidance, insider, legal) are
tagged and shown on the card, but nothing is dropped for failing to match.

## Setup

```bash
cp .env.example .env      # add DISCORD_NEWS_WEBHOOK_URL
cd news && ../.venv/bin/python main.py --universe   # see what is tracked
cd news && ../.venv/bin/python main.py --once       # single pass
```

The first run records current headlines silently, so the channel does not open
with a backlog of everything already published.

```bash
cp ../news-scanner.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now news-scanner
```
