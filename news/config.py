"""NORA — news scanner configuration."""

# How often to sweep the universe. News is not time-critical the way a Form 4
# is, and every ticker costs a Finviz request, so this is deliberately slower
# than the SEC scanners.
POLL_INTERVAL = 900          # 15 minutes

# Universe. Only names already being tracked — a ticker on the SINSI watchlist
# or one SINSI has flagged. Posting news for the whole market would be the noise
# problem in a new costume.
INCLUDE_WATCHLIST = True
INCLUDE_FLAGGED   = True

# Headlines older than this are ignored, so a newly-added ticker does not drag
# in months of history the first time it is seen.
MAX_HEADLINE_AGE_DAYS = 3

# Per-ticker cap per cycle. A company mid-news-cycle can produce a dozen
# near-identical rewrites of the same story; this keeps one loud name from
# taking over the channel.
MAX_ITEMS_PER_TICKER = 3

# Global cap per cycle, as a backstop against a market-wide event putting every
# tracked name in the news at once.
MAX_ITEMS_PER_CYCLE = 12

# Finviz needs spacing between requests; Yahoo RSS tolerates more.
FINVIZ_DELAY = 1.2
YAHOO_DELAY  = 0.3

# Seen-headline memory. Bounded so state.json cannot grow without limit.
SEEN_CAP = 4_000

# Headlines matching these are dropped as filler regardless of source — they
# describe price action already visible on a chart rather than telling you
# anything new about the business.
NOISE_PATTERNS = [
    # Price action already visible on a chart
    r"\b(shares?|stock)\s+(is|are|was|were)?\s*(up|down|rises?|falls?|gains?|drops?|slides?|jumps?)\b",
    r"\bmoving average\b", r"\bRSI\b", r"\btechnical (analysis|outlook)\b",
    r"\bhere\s?(?:'s|is)\s+(why|what)\b.*\b(mov(ed|ing)|jump|slid|surg|plung|tank)",

    # Listicles and roundups
    r"\bpenny stocks?\b", r"\bstocks? to (watch|buy|consider) (today|now|this week)\b",
    r"\b\d+\s+(best|top|promising|undervalued|hot|must[- ]own)\s+\w*\s*stocks?\b",

    # Head-to-head comparison filler — the ticker is a prop for a generic piece
    r"\bvs\.?\s+\w+\s*:", r"\bwhich\s+\w*\s*stock\b",
    r"\bbetter (buy|stock|pick|potential|option)\b",
    r"\bis\s+.{0,40}\b(a|an)\s+(better\s+)?(buy|bargain|sell)\b",
    r"\bworth a buy\b", r"\boutperforming\b",

    # Sell-side target chatter
    r"\bwall street analysts?\b", r"\bcould rally\b", r"\bprice target\b",
    r"\banalysts? (see|expect|predict|estimate)\b", r"\bupgrade[sd]? to\b",
    r"\brally\s+\d+(\.\d+)?%", r"\bhow much (further|higher)\b",

    # Generic market wraps that merely list tickers
    r"\b(futures|nasdaq|s&amp;p 500|dow)\b.*\b(rebound|slip|rise|fall|focus)\b",
    r"\bmarket (wrap|recap|close|open)\b",
]


# A headline must actually be about the company. Yahoo's per-ticker feed
# includes articles that merely mention a ticker in passing — AEHR's feed
# returned "Is Lam Research (LRCX) Outperforming Other Computer and Technology
# Stocks", which is not about Aehr at all. Requiring the ticker or a distinctive
# word from the company name to appear in the headline removes those.
REQUIRE_RELEVANCE = True

# Headlines matching these are marked as material events and highlighted. Not a
# filter — nothing is dropped for failing to match — just a flag on the card.
MATERIAL_PATTERNS = {
    "contract":  r"\b(contract|award(ed)?|procurement|task order|BARDA|DoD|Pentagon|federal)\b",
    "clinical":  r"\b(FDA|clinical|phase [123I]{1,3}\b|trial results|approval|breakthrough designation)\b",
    "m&a":       r"\b(acqui(re|res|red|sition)|merger|takeover|buyout|stake in)\b",
    "capital":   r"\b(offering|dilut|private placement|registered direct|convertible|shelf)\b",
    "guidance":  r"\b(guidance|outlook|raises|lowers|preliminary results|pre-announce)\b",
    "insider":   r"\b(insider|Form 4|stake|13[DG])\b",
    "legal":     r"\b(lawsuit|litigation|settlement|investigation|SEC charges|subpoena)\b",
}
