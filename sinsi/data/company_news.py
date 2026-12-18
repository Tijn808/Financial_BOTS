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

import re
import warnings
from datetime import date, timedelta

from bs4 import XMLParsedAsHTMLWarning

# EDGAR serves some filings as XHTML; the HTML parser reads them fine and the
# warning only clutters the scanner log.
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

# Only consulted for awards that already cleared the score gate, so a handful of
# lookups per cycle at most.
_LOOKBACK_DAYS = 45


def recent_disclosures(ticker: str, days: int = _LOOKBACK_DAYS) -> list[dict] | None:
    """
    Recent 8-K filings for `ticker`, newest first.

    Returns [{form, filed, url}], or None when the question could not be asked
    at all — EDGAR rate-limited the scanner, or the ticker would not resolve to
    a CIK. None and [] are different facts, and the caller must keep them apart:
    [] means EDGAR answered and the company filed nothing, None means we do not
    know. Collapsing the two is how the card came to print "not yet announced"
    about an award that had in fact been disclosed.

    Neither outcome is ever a reason for an alert to fail to post.
    """
    from data import edgar

    try:
        resolved = edgar.resolve_ticker(ticker)
    except Exception:
        return None
    if not resolved:
        return None
    cik, _ = resolved

    try:
        filings = edgar.fetch_recent_filings(cik, {"8-K"}, days)
    except Exception:
        return None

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


def nearest_disclosure(ticker: str, signing_date: str | None,
                       window_days: int = 21) -> dict:
    """
    The 8-K closest to the date the award was signed.

    Pass the SIGNING date, not the period-of-performance start. A company's
    disclosure obligation attaches when it signs, and performance often begins
    a month or a quarter later: Personalis signed a VA task order on 2026-08-20
    and filed its 8-K the same day, for performance starting 2026-09-30. Judged
    against the start date that filing sat 41 days out, fell outside the window,
    and the card announced that the company had never disclosed the award.

    Always returns a dict carrying a "status":

        "found"       — a filing landed within the window; the filing's fields
                        (form, filed, url, gap_days) are merged in
        "none"        — EDGAR answered, and nothing was near the signing date
        "unavailable" — the question could not be asked; "reason" says why

    "none" is a real finding the card is entitled to report: a company that
    never disclosed a supposedly material award is worth a second look at
    whether it really is material. "unavailable" is not a finding at all and
    must never be rendered as one.

    A window rather than an exact match: the government's recorded action date
    and the company's disclosure still need not coincide, and the 8-K may be
    filed a few days either side.
    """
    if not signing_date:
        return {"status": "unavailable", "reason": "no signing date on the record"}
    try:
        target = date.fromisoformat(signing_date)
    except (ValueError, TypeError):
        return {"status": "unavailable", "reason": "unreadable signing date"}

    # fetch_recent_filings counts back from today, so ask for enough history to
    # cover the whole window around the signing date. Without this an award
    # signed longer ago than the default lookback returns nothing and reads as
    # "never disclosed" when the filing was simply never fetched.
    span = (date.today() - target).days + window_days
    filings = recent_disclosures(ticker, days=max(_LOOKBACK_DAYS, span))
    if filings is None:
        return {"status": "unavailable", "reason": "EDGAR lookup failed"}

    best, best_gap = None, None
    for d in filings:
        try:
            gap = abs((date.fromisoformat(d["filed"]) - target).days)
        except (ValueError, TypeError):
            continue
        if gap <= window_days and (best_gap is None or gap < best_gap):
            best, best_gap = d, gap

    if best is None:
        return {"status": "none"}
    return {**best, "status": "found", "gap_days": best_gap}


# 8-K item numbers, by what they actually tell you. Proximity in time is not
# evidence: SIGA filed an 8-K the same day one of its award periods began, and
# it was a quarterly-earnings filing with nothing to do with the contract.
# Claiming otherwise put a confident and wrong sentence on the card.
_ITEM_MEANING = {
    "1.01": ("Material definitive agreement", True),
    "1.02": ("Termination of a material agreement", True),
    "2.02": ("Quarterly / annual results", False),
    "2.01": ("Completion of acquisition or disposition", False),
    "5.02": ("Officer or director change", False),
    "7.01": ("Regulation FD disclosure", None),
    "8.01": ("Other events", None),
    "9.01": ("Financial statements and exhibits", False),
}

# Words that mark an Item 7.01/8.01 as contract-related, since those items are
# generic containers used for anything a company chooses to announce.
_CONTRACT_WORDS = re.compile(
    r"\b(contract|award|procurement|BARDA|task\s+order|delivery\s+order|"
    r"option\s+exercise|government|federal|Department\s+of|agency)\b",
    re.IGNORECASE,
)


def describe_8k(url: str) -> dict:
    """
    Read an 8-K and report which Items it actually contains.

    Returns {items: [(code, label)], summary: str, contract_related: bool}.
    Everything empty on failure — this only ever adds context to a card.
    """
    from data import edgar
    try:
        import requests as _rq
        from bs4 import BeautifulSoup
        r = _rq.get(url, headers=edgar.HEADERS, timeout=25)
        r.raise_for_status()
        text = BeautifulSoup(r.text, "lxml").get_text(" ", strip=True)
    except Exception:
        return {"items": [], "summary": "", "contract_related": False}

    codes = []
    for m in re.finditer(r"Item\s+(\d\.\d{2})", text):
        c = m.group(1)
        if c not in codes:
            codes.append(c)

    items, contract = [], False
    for c in codes:
        label, is_contract = _ITEM_MEANING.get(c, ("", None))
        items.append((c, label or "Other"))
        if is_contract is True:
            contract = True
        elif is_contract is None and _CONTRACT_WORDS.search(text):
            contract = True

    # First substantive sentence after the first Item heading.
    summary = ""
    m = re.search(r"Item\s+\d\.\d{2}[^.]{0,80}\.\s*(.{80,600}?\.)\s", text, re.S)
    if m:
        summary = re.sub(r"\s+", " ", m.group(1)).strip()

    return {"items": items, "summary": summary, "contract_related": contract}


def recent_headlines(ticker: str, limit: int = 4) -> list[dict]:
    """
    Recent news headlines for a ticker, from the Finviz quote page.

    Finviz was chosen over Google News RSS after comparing both on the same
    ticker: Finviz returned dated, on-topic company headlines, while the RSS
    feed mixed in listicles that merely mentioned the company in passing.
    """
    try:
        from bs4 import BeautifulSoup
        import curl_cffi.requests as cr
        r = cr.get(f"https://finviz.com/quote.ashx?t={ticker}&ty=c&ta=1&p=d",
                   impersonate="chrome", timeout=20)
        soup = BeautifulSoup(r.text, "lxml")
    except Exception:
        return []

    rows = soup.select("table.news-table tr") or soup.select("#news-table tr")
    out, last_date = [], ""
    for tr in rows[: limit * 3]:
        a  = tr.find("a")
        td = tr.find("td")
        if not a or not td:
            continue
        stamp = td.get_text(strip=True)
        # Finviz prints the date only on the first item of each day.
        if " " in stamp:
            last_date = stamp.split()[0]
        href = a.get("href", "")
        # Finviz mixes absolute publisher links with site-relative ones; a bare
        # "/news/123" is not a valid Discord link target.
        if href.startswith("/"):
            href = "https://finviz.com" + href
        out.append({
            "date":  last_date or stamp,
            "title": a.get_text(strip=True),
            "url":   href,
        })
        if len(out) >= limit:
            break
    return out


def news_url(ticker: str) -> str:
    """Finviz quote page news section — no API key, no extra request."""
    return f"https://finviz.com/quote.ashx?t={ticker}&ty=c&p=d&b=1"


def usaspending_recipient_url(award: dict) -> str | None:
    """Link to the recipient's full federal award history."""
    rid = award.get("recipient_id")
    return f"https://www.usaspending.gov/recipient/{rid}" if rid else None
