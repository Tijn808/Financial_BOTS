"""How the book and its proposals have done: against the benchmark, against their sector, after being sold, and how
closely holdings move together. All from IBKR's daily closes, split- and dividend-adjusted. Returns are in each stock's
own currency: currency moves are left out, so a UK stock and a US one compare on the business, not the pound."""
import datetime as dt
import statistics

from ib_async import Contract

import config
from book import record
from broker import ibkr

# IBKR's sector names, mapped to the US sector ETF that stands in for "its sector". For UK names it's a rough proxy.
SECTOR_ETFS = {"Technology": "XLK", "Financial": "XLF", "Energy": "XLE", "Communications": "XLC",
               "Consumer, Cyclical": "XLY", "Consumer, Non-cyclical": "XLP", "Industrial": "XLI",
               "Basic Materials": "XLB", "Utilities": "XLU"}
DAYS = 1100   # three years of closes: one request per stock per day, enough for any proposal the book will hold


def close_on(closes: dict[str, float], day: str) -> float | None:
    """The close that day, or the last one before it (weekends, holidays)."""
    earlier = [d for d in closes if d <= day]
    return closes[max(earlier)] if earlier else None


def move(closes: dict[str, float], start: str, end: str = "9999") -> float | None:
    a, b = close_on(closes, start), close_on(closes, end)
    return b / a - 1 if a and b else None


async def closes_for(con_id: int | None = None, ticker: str = "") -> dict[str, float]:
    c = (await (await ibkr.connect()).qualifyContractsAsync(Contract(conId=con_id)))[0] if con_id else await ibkr.stock(ticker)
    return await ibkr.history(c, DAYS)


async def benchmark(start: str, end: str = "9999") -> float | None:
    return move(await closes_for(ticker=config.BENCHMARK_TICKER), start, end)


async def sector(industry: str, start: str) -> tuple[str, float | None]:
    etf = SECTOR_ETFS.get(industry, "")
    return (etf, move(await closes_for(ticker=etf), start)) if etf else ("", None)


async def score(x: record.Idea) -> dict | None:
    """The call itself, from the day it was proposed to the day it ended (closed or dropped) or today — whether or not
    the group bought it, which is how an alpha capture desk rates an idea. Shorts count the other way."""
    start, end = x.created[:10], (x.ended[:10] if x.ended else "9999")
    stock, bench = move(await closes_for(x.con_id), start, end), await benchmark(start, end)
    if stock is None or bench is None:
        return None
    sign = 1 if x.side == "long" else -1
    return {"idea": x, "stock": sign * stock, "vs": sign * (stock - bench)}


async def scorecard() -> str:
    """Every proposal at least a day old, by member and by source: how many, how often they beat the benchmark, by how much."""
    today = dt.date.today().isoformat()
    scores = [s for x in record.load() if x.created[:10] < today and (s := await score(x))]
    if not scores:
        return "No proposal is old enough to score yet."

    def table(key) -> list[str]:
        groups: dict[str, list] = {}
        for s in scores:
            groups.setdefault(key(s["idea"]) or "not given", []).append(s["vs"])
        return [f"`{name[:14]:14} {len(v):>3}  {sum(r > 0 for r in v) / len(v):>4.0%}  {statistics.mean(v):+6.1%}`"
                for name, v in sorted(groups.items(), key=lambda kv: -statistics.mean(kv[1]))]

    head = f"`{'':14} ideas  beat  vs {config.BENCHMARK_TICKER}`"
    best = max(scores, key=lambda s: s["vs"])["idea"], max(scores, key=lambda s: s["vs"])["vs"]
    lines = [f"📊 **Scorecard**: every proposal from the day it was proposed, against {config.BENCHMARK_TICKER}, "
             "bought or not", "**By member**", head, *table(lambda x: x.author), "**By source**", head,
             *table(lambda x: x.source), f"Best call so far: #{best[0].id} {best[0].ticker} by {best[0].author}, {best[1]:+.1%}"]
    if len(scores) < config.MIN_SAMPLE_FOR_STATS:
        lines.append(f"_{len(scores)} proposals so far: under {config.MIN_SAMPLE_FOR_STATS}, read these as early signs, "
                     "not a verdict._")
    return "\n".join(lines)[:2000]


async def correlated(con_id: int, held: list[int], tickers: dict[int, str], days: int = 90) -> list[str]:
    """Holdings whose daily moves track this stock's closely over the last `days` trading days."""
    def returns(closes: dict[str, float]) -> dict[str, float]:
        d = sorted(closes)
        return {b: closes[b] / closes[a] - 1 for a, b in zip(d, d[1:]) if closes[a]}
    mine, out = returns(await closes_for(con_id)), []
    for other in held:
        if other == con_id:
            continue
        theirs = returns(await closes_for(other))
        common = sorted(set(mine) & set(theirs))[-days:]
        if len(common) >= 40:
            r = statistics.correlation([mine[d] for d in common], [theirs[d] for d in common])
            if r >= config.CORRELATION_WARN:
                out.append(f"{tickers.get(other, other)} {r:.2f}")
    return out
