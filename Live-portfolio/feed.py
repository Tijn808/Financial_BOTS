"""
Prices, used only for marks.

Trades are entered by hand, so nothing here prices a trade. The feed has two
smaller jobs: marking open positions so the standings reflect unrealised gains,
and sanity-checking a typed price against the market so a misplaced decimal
does not quietly corrupt the book.

Both degrade gracefully. With no feed at all the book still works — open
positions are valued at cost and the standings show realised P&L only.

Because nothing that matters is priced here, delayed data is fine. The
real-time question only mattered when an engine was filling orders against it.

Two sources, in order:

  Finnhub   /quote, free key, real-time. Needs FINNHUB_API_KEY in .env.
  Finviz    via core/market_client.py, free, no key, ~15 min delayed.

Nothing is written to disk; quotes are cached in memory for a few seconds.

    cd Live-portfolio && ../.venv/bin/python feed.py
"""

import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

# Allow 'from core.market_client import ...' when running from Live-portfolio/
_root = Path(__file__).resolve().parent.parent
if str(_root) not in sys.path:
    sys.path.insert(0, str(_root))

import config

load_dotenv()

_ET = ZoneInfo("America/New_York")

FINNHUB_KEY  = os.environ.get("FINNHUB_API_KEY", "").strip()
_FINNHUB_URL = "https://finnhub.io/api/v1/quote"


@dataclass(slots=True)
class Quote:
    ticker: str
    price:  float
    source: str
    ts:     float = 0.0    # when the price was struck, if the source says

    @property
    def age(self) -> float:
        """Seconds since the quote was struck. 0 when the source gave no stamp."""
        return max(0.0, time.time() - self.ts) if self.ts else 0.0


class FeedError(RuntimeError):
    """No source could price this ticker."""


# ── Rate limiting and cache ───────────────────────────────────────────────────

class _RateLimiter:
    def __init__(self, calls: int, per_seconds: float):
        self.calls       = calls
        self.per_seconds = per_seconds
        self._hits: list[float] = []
        self._lock = threading.Lock()

    def take(self) -> bool:
        now = time.time()
        with self._lock:
            self._hits = [t for t in self._hits if now - t < self.per_seconds]
            if len(self._hits) >= self.calls:
                return False
            self._hits.append(now)
            return True


_limiter = _RateLimiter(config.FEED_CALLS_PER_MINUTE, 60.0)

_cache: dict[str, tuple[Quote, float]] = {}
_cache_lock = threading.Lock()


def _cache_get(ticker: str, max_age: float) -> Quote | None:
    with _cache_lock:
        hit = _cache.get(ticker)
    if hit is None:
        return None
    quote, fetched = hit
    return quote if time.time() - fetched <= max_age else None


def _cache_put(quote: Quote) -> None:
    with _cache_lock:
        _cache[quote.ticker] = (quote, time.time())


# ── Sources ───────────────────────────────────────────────────────────────────

def _finnhub(ticker: str) -> Quote | None:
    """
    Finnhub /quote. The `c` field is the current price.

    A ticker Finnhub does not cover answers 200 with c == 0 rather than 404, so
    a zero is treated as no data and falls through rather than marking a
    position at nothing.
    """
    if not FINNHUB_KEY or not _limiter.take():
        return None
    try:
        r = requests.get(
            _FINNHUB_URL,
            params  = {"symbol": ticker, "token": FINNHUB_KEY},
            timeout = 6,
        )
    except requests.RequestException:
        return None

    if r.status_code in (401, 403):
        print(f"  [feed] Finnhub rejected the API key ({r.status_code}).",
              file=sys.stderr)
        return None
    if r.status_code != 200:
        return None
    try:
        data = r.json() or {}
    except ValueError:
        return None
    price = data.get("c")
    if not price or price <= 0:
        return None
    return Quote(ticker, float(price), "finnhub", float(data.get("t") or 0))


def _finviz(ticker: str) -> Quote | None:
    """
    The screener client SINSI and TINA share. Free, no key, delayed.

    Reused rather than reimplemented — it batches and caches. This is shared
    infrastructure in core/, not a dependency on the other bots: nothing here
    reads their alerts, state or watchlists.
    """
    try:
        from core.market_client import get_many
        price = (get_many([ticker], fields=["price"]).get(ticker) or {}).get("price")
    except Exception:
        return None
    if not price or price <= 0:
        return None
    return Quote(ticker, float(price), "finviz")


# ── Public API ────────────────────────────────────────────────────────────────

def quote(ticker: str, max_age: float | None = None) -> Quote:
    """Current price for one ticker. Raises FeedError if nothing can price it."""
    ticker = ticker.upper().strip().lstrip("$")
    ttl    = config.QUOTE_CACHE_SECONDS if max_age is None else max_age

    cached = _cache_get(ticker, ttl)
    if cached is not None:
        return cached

    for source in (_finnhub, _finviz):
        got = source(ticker)
        if got is not None:
            _cache_put(got)
            return got

    # A stale cached price beats no mark at all.
    stale = _cache_get(ticker, float("inf"))
    if stale is not None:
        return stale
    raise FeedError(f"no source could price **${ticker}**.")


def quote_or_none(ticker: str) -> Quote | None:
    try:
        return quote(ticker)
    except FeedError:
        return None


def marks(tickers) -> dict[str, float]:
    """
    Prices for a set of tickers, skipping any that cannot be priced.

    Fetched in parallel. One at a time, a ten-position book took 1.3 seconds of
    pure waiting — the requests are independent and the rate limiter is shared
    and thread-safe, so there is nothing to serialise them for.

    Callers treat a missing ticker as "value it at cost", so a partial result
    is a normal outcome rather than an error.
    """
    wanted = sorted({t.upper().strip().lstrip("$") for t in tickers if t})
    if not wanted:
        return {}
    if len(wanted) == 1:
        got = quote_or_none(wanted[0])
        return {wanted[0]: got.price} if got else {}

    out: dict[str, float] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(wanted))) as pool:
        for ticker, got in zip(wanted, pool.map(quote_or_none, wanted)):
            if got:
                out[ticker] = got.price
    return out


def describe() -> str:
    """One line for /status."""
    return ("Finnhub, falling back to Finviz" if FINNHUB_KEY
            else "Finviz only — no FINNHUB_API_KEY set")


# ── Check ─────────────────────────────────────────────────────────────────────

def _market_open(now: datetime | None = None) -> bool:
    """Regular US hours, 09:30-16:00 ET on a weekday. No holiday calendar."""
    now = (now or datetime.now(_ET)).astimezone(_ET)
    if now.weekday() >= 5:
        return False
    return dt_time(9, 30) <= now.time() <= dt_time(16, 0)


def _check() -> int:
    now_et = datetime.now(_ET)
    is_open = _market_open(now_et)
    print(f"feed: {describe()}")
    print(f"now:  {now_et:%a %d %b %H:%M} ET — market "
          f"{'OPEN' if is_open else 'closed'}\n")
    if not FINNHUB_KEY:
        print("  No FINNHUB_API_KEY in .env. A free key takes a minute and no")
        print("  card: https://finnhub.io/register — without one, marks depend")
        print("  on the Finviz scraper alone.\n")

    ok = 0
    fresh = []
    for ticker in ("AAPL", "MSFT", "SPY"):
        got = quote_or_none(ticker)
        if not got:
            print(f"  {ticker:<5} {'—':>10}  could not be priced")
            continue
        ok += 1
        line = f"  {ticker:<5} {got.price:>10,.2f}  via {got.source}"
        if got.ts:
            stamped = datetime.fromtimestamp(got.ts, _ET)
            age_min = got.age / 60
            line += f"  stamped {stamped:%a %H:%M} ET"
            if is_open:
                # Only meaningful while the tape is running: a stale stamp with
                # the market open is a delayed feed, the same stamp at the
                # weekend is just the last close.
                fresh.append(age_min < 2)
                line += f" ({age_min:.0f}m old)"
        print(line)

    print()
    if is_open and fresh:
        if all(fresh):
            print("  Quotes are real-time.")
        else:
            print("  Quotes are DELAYED. Fine for marking positions, but the")
            print("  fill typo guard is checking against a stale price.")
    elif ok:
        print("  Market is closed, so these are the last close — which is the")
        print("  right answer, and says nothing either way about whether the")
        print("  feed is real-time. Run this again on a weekday to find out.")
        print()
    if ok == 3:
        print("  Marks work. Open positions will show unrealised P&L.")
        return 0
    if ok:
        print("  Partial. Tickers that cannot be priced are valued at cost.")
        return 0
    print("  No marks available. The book still works — open positions are")
    print("  valued at cost and the standings show realised P&L only.")
    print("  Add a Finnhub key to fix it.")
    return 1


if __name__ == "__main__":
    raise SystemExit(_check())
