"""
News sources.

Yahoo Finance RSS is the primary feed: no API key, dated entries, and on live
comparison it returned on-topic company headlines where Google News RSS mixed in
listicles that merely mentioned the company. Finviz supplements it and overlaps
heavily, which is fine — dedupe collapses the overlap and the union catches
stories one feed misses.

IBKR is deliberately absent. Its MCP connector exposes no news tool at all, its
Client Portal API needs a locally-running gateway re-authenticated roughly
daily, and its news feeds (Dow Jones, Reuters, Benzinga) are licensed for the
account holder's personal use — republishing them into a shared Discord channel
would likely breach those terms.
"""

import hashlib
import html
import re
import warnings
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

warnings.filterwarnings("ignore")

_UA = {"User-Agent": "Mozilla/5.0 (compatible; NORA/1.0)"}
_YAHOO = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={}&region=US&lang=en-US"


def headline_id(ticker: str, title: str) -> str:
    """
    Stable id for a headline.

    Normalised before hashing because the same story is syndicated with small
    punctuation and casing differences across outlets, and raw-text hashing
    would treat each rewrite as new.
    """
    # Unescape first. Yahoo emits "&amp;" where Finviz emits "&", and stripping
    # punctuation afterwards turns the entity into the letters "amp" — so the
    # same syndicated story hashed differently in each feed and posted twice.
    norm = re.sub(r"[^a-z0-9 ]", "", html.unescape(title or "").lower())
    norm = re.sub(r"\s+", " ", norm).strip()[:120]
    return hashlib.md5(f"{ticker}:{norm}".encode()).hexdigest()[:16]


def _age_days(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 86400


def from_yahoo(ticker: str) -> list[dict]:
    try:
        r = requests.get(_YAHOO.format(ticker), headers=_UA, timeout=20)
        if r.status_code != 200:
            return []
        body = r.text
    except Exception:
        return []

    out = []
    for block in re.findall(r"<item>(.*?)</item>", body, re.S):
        def grab(tag):
            m = re.search(rf"<{tag}>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{tag}>", block, re.S)
            return (m.group(1).strip() if m else "")
        title = grab("title")
        if not title:
            continue
        published = None
        raw = grab("pubDate")
        if raw:
            try:
                published = parsedate_to_datetime(raw)
            except Exception:
                published = None
        out.append({
            "ticker": ticker, "title": html.unescape(title), "url": grab("link"),
            "source": "Yahoo", "published": published, "age_days": _age_days(published),
        })
    return out


def from_finviz(ticker: str) -> list[dict]:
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
    for tr in rows[:25]:
        a, td = tr.find("a"), tr.find("td")
        if not a or not td:
            continue
        stamp = td.get_text(strip=True)
        if " " in stamp:
            last_date = stamp.split()[0]
        published = None
        try:
            # Finviz prints "Aug-07-26"; the date only appears on the day's first row.
            published = datetime.strptime(last_date, "%b-%d-%y").replace(tzinfo=timezone.utc)
        except Exception:
            pass
        href = a.get("href", "")
        if href.startswith("/"):
            href = "https://finviz.com" + href
        out.append({
            "ticker": ticker, "title": html.unescape(a.get_text(strip=True)), "url": href,
            "source": "Finviz", "published": published, "age_days": _age_days(published),
        })
    return out


def fetch(ticker: str) -> list[dict]:
    """Union of both feeds, newest first, deduped by normalised headline."""
    items, seen = [], set()
    for item in from_yahoo(ticker) + from_finviz(ticker):
        hid = headline_id(ticker, item["title"])
        if hid in seen:
            continue
        seen.add(hid)
        item["id"] = hid
        items.append(item)
    items.sort(key=lambda i: i.get("published") or datetime.min.replace(tzinfo=timezone.utc),
               reverse=True)
    return items
