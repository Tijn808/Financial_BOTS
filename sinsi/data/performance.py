"""
Flag tracking — what price was a ticker at when SINSI first called it, and what
has it done since.

Every alert is a claim. Without recording the price at the moment the claim was
made, there is no way to tell afterwards whether the scoring is working, which
signal types actually lead anywhere, or whether a score of 70 is meaningfully
better than a score of 40. The watchlist already stores an added_price for this
reason (see main.cmd_perf), but that only covers tickers added by hand — the
discovery scanner surfaces companies nobody ever added, and those were exactly
the ones with no record at all.

Two levels are kept per ticker:

  first_*   The original flag: the first time this ticker ever alerted. This is
            the honest entry reference, and it never moves. Later alerts on the
            same ticker do not reset it, because "we called this at $4.20" stops
            being a useful statement if $4.20 is quietly rewritten to $6.80.

  alerts[]  Every individual alert, so performance can be sliced by score band
            and signal kind rather than only by ticker.

peak/low are updated opportunistically — whenever any scanner happens to have
fresh market data for the ticker — so no extra API calls are made for them.
"""

from datetime import date, datetime, timezone

# Keep the per-ticker alert log bounded; a heavily-alerting ticker should not
# grow state.json without limit.
MAX_ALERTS_PER_TICKER = 50


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def record_flag(
    state: dict,
    ticker: str,
    price: float | None,
    score: int,
    kind: str,
    insider: str = "",
    company: str = "",
) -> bool:
    """
    Record that `ticker` was alerted on. Returns True if this was the FIRST flag.

    `kind` is the signal that carried the alert — "cluster", "accumulation",
    "discovery", "director", or "insider_buy" — so performance can later be
    attributed to the thing that actually fired.
    """
    flagged = state.setdefault("flagged", {})
    entry   = flagged.get(ticker)
    is_first = entry is None

    if is_first:
        entry = {
            "ticker":       ticker,
            "company":      company or ticker,
            "first_date":   _today(),
            "first_price":  price,
            "first_score":  score,
            "first_kind":   kind,
            "first_insider": insider,
            "peak_price":   price,
            "peak_date":    _today() if price else None,
            "low_price":    price,
            "last_price":   price,
            "last_date":    _today() if price else None,
            "alert_count":  0,
            "alerts":       [],
        }
        flagged[ticker] = entry

    entry["alert_count"] = entry.get("alert_count", 0) + 1
    entry["alerts"].append({
        "date":    _today(),
        "price":   price,
        "score":   score,
        "kind":    kind,
        "insider": insider,
    })
    # Trim oldest, but never the first — it anchors the entry reference.
    if len(entry["alerts"]) > MAX_ALERTS_PER_TICKER:
        entry["alerts"] = entry["alerts"][:1] + entry["alerts"][-(MAX_ALERTS_PER_TICKER - 1):]

    if company and entry.get("company") in (None, "", ticker):
        entry["company"] = company

    update_price(state, ticker, price)
    return is_first


def update_price(state: dict, ticker: str, price: float | None) -> None:
    """
    Refresh last/peak/low for an already-flagged ticker.

    Deliberately a no-op for unflagged tickers: this is called from wherever a
    scanner already holds market data, and it must never cause a ticker to be
    considered flagged as a side effect of merely being looked at.
    """
    if not price or price <= 0:
        return
    entry = state.get("flagged", {}).get(ticker)
    if entry is None:
        return

    entry["last_price"] = price
    entry["last_date"]  = _today()

    # Backfill the entry reference if the very first alert had no price
    # available (Finviz can fail); the next observation is the best we have.
    if not entry.get("first_price"):
        entry["first_price"] = price
        entry["peak_price"]  = price
        entry["low_price"]   = price
        entry["peak_date"]   = _today()
        return

    if not entry.get("peak_price") or price > entry["peak_price"]:
        entry["peak_price"] = price
        entry["peak_date"]  = _today()
    if not entry.get("low_price") or price < entry["low_price"]:
        entry["low_price"] = price


def is_flagged(state: dict, ticker: str) -> bool:
    return ticker in state.get("flagged", {})


def get_flag(state: dict, ticker: str) -> dict | None:
    return state.get("flagged", {}).get(ticker)


def days_since(iso_date: str | None) -> int | None:
    if not iso_date:
        return None
    try:
        return (date.today() - date.fromisoformat(iso_date)).days
    except (ValueError, TypeError):
        return None


def summarise_flag(entry: dict, current_price: float | None = None) -> dict:
    """
    Compute the change since the flag.

    Returns absolute and percentage move from the flag price, the best gain that
    was available at any observed point, and the drawdown from that peak — the
    last one matters because a flag that ran +40% and gave it all back is a very
    different outcome from one that quietly sits at breakeven.
    """
    first = entry.get("first_price")
    now   = current_price or entry.get("last_price")
    peak  = entry.get("peak_price")
    low   = entry.get("low_price")

    out = {
        "ticker":      entry.get("ticker"),
        "company":     entry.get("company"),
        "first_date":  entry.get("first_date"),
        "first_price": first,
        "first_score": entry.get("first_score"),
        "first_kind":  entry.get("first_kind"),
        "alert_count": entry.get("alert_count", 0),
        "days":        days_since(entry.get("first_date")),
        "price":       now,
        "change":      None,
        "change_pct":  None,
        "peak_pct":    None,
        "drawdown_pct": None,
        "low_pct":     None,
    }

    if first and first > 0 and now:
        out["change"]     = now - first
        out["change_pct"] = (now - first) / first
    if first and first > 0 and peak:
        out["peak_pct"] = (peak - first) / first
    if first and first > 0 and low:
        out["low_pct"] = (low - first) / first
    if peak and peak > 0 and now:
        out["drawdown_pct"] = (now - peak) / peak

    return out


def all_flags(state: dict) -> list[dict]:
    """Every flagged ticker, most recently flagged first."""
    return sorted(
        state.get("flagged", {}).values(),
        key=lambda e: e.get("first_date") or "",
        reverse=True,
    )


def aggregate_by(state: dict, field: str) -> dict[str, dict]:
    """
    Group flag outcomes by 'first_kind' or by score band.

    This is the question the whole module exists to answer: are cluster flags
    actually better than solo ones, and does a higher score really mean a better
    outcome? Only flags with both a first price and a later price can be scored.
    """
    buckets: dict[str, dict] = {}

    for entry in state.get("flagged", {}).values():
        s = summarise_flag(entry)
        if s["change_pct"] is None:
            continue

        if field == "score_band":
            sc = entry.get("first_score") or 0
            key = "70+" if sc >= 70 else "50-69" if sc >= 50 else "30-49" if sc >= 30 else "<30"
        else:
            key = entry.get(field) or "unknown"

        b = buckets.setdefault(key, {"n": 0, "sum": 0.0, "wins": 0, "best": None, "worst": None})
        b["n"]   += 1
        b["sum"] += s["change_pct"]
        if s["change_pct"] > 0:
            b["wins"] += 1
        if b["best"] is None or s["change_pct"] > b["best"]:
            b["best"] = s["change_pct"]
        if b["worst"] is None or s["change_pct"] < b["worst"]:
            b["worst"] = s["change_pct"]

    for b in buckets.values():
        b["avg"]      = b["sum"] / b["n"] if b["n"] else 0.0
        b["win_rate"] = b["wins"] / b["n"] if b["n"] else 0.0

    return buckets
