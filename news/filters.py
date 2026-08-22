"""Headline filtering and classification."""

import re

import config

_NOISE = [re.compile(p, re.IGNORECASE) for p in config.NOISE_PATTERNS]
_MATERIAL = {k: re.compile(p, re.IGNORECASE) for k, p in config.MATERIAL_PATTERNS.items()}


def is_noise(title: str) -> bool:
    """
    Filler that describes price action already visible on a chart.

    Deliberately narrow. A filter that guesses at importance will eventually
    drop the one headline that mattered, so this only removes patterns that are
    definitionally uninformative — "shares are up", "stocks to watch today",
    "3 promising penny stocks".
    """
    return any(p.search(title or "") for p in _NOISE)


_GENERIC_NAME_WORDS = {
    "inc", "corp", "corporation", "company", "co", "ltd", "llc", "lp", "plc",
    "holdings", "holding", "group", "technologies", "technology", "systems",
    "solutions", "international", "global", "industries", "enterprises",
    "the", "and", "of", "capital", "partners", "resources", "energy", "sciences",
}


def is_relevant(title: str, ticker: str, company: str = "") -> bool:
    """
    Is this headline actually about the company, or does it merely mention it?

    Yahoo's per-ticker feed includes articles where the ticker appears only in
    the body — AEHR's feed returned a piece headlined about Lam Research. A
    headline that names neither the ticker nor a distinctive word from the
    company name is almost always one of those.
    """
    if not config.REQUIRE_RELEVANCE:
        return True
    t = (title or "").lower()
    if re.search(rf"\b{re.escape(ticker.lower())}\b", t):
        return True
    for word in re.split(r"[^A-Za-z]+", (company or "")):
        w = word.lower()
        if len(w) >= 4 and w not in _GENERIC_NAME_WORDS and w in t:
            return True
    return False


def material_tags(title: str) -> list[str]:
    """Event categories this headline appears to describe. Never used to drop."""
    return [k for k, p in _MATERIAL.items() if p.search(title or "")]
