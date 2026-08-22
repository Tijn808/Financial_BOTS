"""
Corroborating public disclosure for a federal award.

A USASpending row is a government accounting record, not an announcement. When a
listed company wins a contract large enough to matter, it usually has to say so:
Item 1.01 of Form 8-K covers entry into a material definitive agreement, and
Item 7.01/8.01 cover the press release that normally accompanies it.

Finding that filing turns an alert from "the government recorded a payment" into
"the company told the market about this, here is the document" — and its absence
is informative too, since a company that has not disclosed an award you think is
material is worth a second look at whether it really is.

EDGAR full-text search is deliberately not used here: it is rate-limited
separately and often lags by days. The submissions index is the same endpoint the
Form 4 scanner already polls, so this is cheap and consistent.
"""

from datetime import date, timedelta

# Only consulted for awards that already cleared the score gate, so a handful of
# lookups per cycle at most.
_LOOKBACK_DAYS = 45


def recent_disclosures(ticker: str, days: int = _LOOKBACK_DAYS) -> list[dict]:
    """
    Recent 8-K filings for `ticker`, newest first.

    Returns [{form, filed, url}]. Empty on any failure — corroboration is a
    bonus on the card, never a reason for an alert to fail to post.
    """
    from data import edgar

    try:
        resolved = edgar.resolve_ticker(ticker)
    except Exception:
        return []
    if not resolved:
        return []
    cik, _ = resolved

    try:
        filings = edgar.fetch_recent_filings(cik, {"8-K"}, days)
    except Exception:
        return []

    out = []
    for f in filings:
        acc = (f.get("accession") or "").replace("-", "")
        out.append({
            "form":  f.get("form", "8-K"),
            "filed": f.get("filed", ""),
            "url": (f"https://www.sec.gov/Archives/edgar/data/"
                    f"{int(cik)}/{acc}/{f.get('primary_doc', '')}"),
        })
    out.sort(key=lambda x: x["filed"], reverse=True)
    return out


def nearest_disclosure(ticker: str, award_date: str | None,
                       window_days: int = 21) -> dict | None:
    """
    The 8-K closest to the award date, if one landed near it.

    A window rather than an exact match: the government's recorded action date
    and the company's disclosure rarely coincide, and the 8-K is often filed a
    few days either side. Returns None when nothing is close enough, which the
    card reports honestly rather than hiding.
    """
    if not award_date:
        return None
    try:
        target = date.fromisoformat(award_date)
    except (ValueError, TypeError):
        return None

    best, best_gap = None, None
    for d in recent_disclosures(ticker):
        try:
            gap = abs((date.fromisoformat(d["filed"]) - target).days)
        except (ValueError, TypeError):
            continue
        if gap <= window_days and (best_gap is None or gap < best_gap):
            best, best_gap = d, gap

    if best:
        best = {**best, "gap_days": best_gap}
    return best


def news_url(ticker: str) -> str:
    """Finviz quote page news section — no API key, no extra request."""
    return f"https://finviz.com/quote.ashx?t={ticker}&ty=c&p=d&b=1"


def usaspending_recipient_url(award: dict) -> str | None:
    """Link to the recipient's full federal award history."""
    rid = award.get("recipient_id")
    return f"https://www.usaspending.gov/recipient/{rid}" if rid else None
