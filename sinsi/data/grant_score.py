"""
Federal award significance score — 0 to 100.

The grants scanner previously had no scoring at all: every award above a flat
$5M posted an identical card. That treats two very different facts the same way.
Measured against live data on 2026-08-21:

    SIGA   $627M award  =  309%  of market cap      company-transforming
    BAH  $1,176M award  =   12.8% of market cap     material
    LMT  $2,033M award  =    1.5% of market cap     routine
    REGN   $696M award  =    0.8% of market cap     noise

By absolute dollars Lockheed's award is the biggest of the four and SIGA's the
smallest. By the only measure that moves a share price it is the exact reverse.
So the score is built on the same principle as the insider engine: size relative
to the company, not size in isolation.

  Materiality (0–45): award value against market cap — the dominant term
  Scale       (0–10): absolute size, so a huge award still registers anywhere
  Program     (0–20): does the awarding office imply technical validation?
  Commitment  (0–10): committed contract dollars vs a ceiling or a grant
  Confluence  (0–15): are insiders or institutions already positioned here?

A prerequisite sits in front of all of it: the recipient must be a listed
company (data/recipient.py). Most federal money goes to national labs,
universities and nonprofits, which are untradeable and are dropped outright.
"""

import re

import config


# ── Program quality ───────────────────────────────────────────────────────────
# Awards from research and acquisition offices carry technical validation: the
# government evaluated the technology and chose to fund it. Block-grant and
# administrative programs move money for reasons unrelated to company quality.

_ELITE_AGENCY = re.compile(
    r"DEFENSE\s+ADVANCED\s+RESEARCH|DARPA|"
    r"BIOMEDICAL\s+ADVANCED\s+RESEARCH|BARDA|"
    r"MISSILE\s+DEFENSE|SPACE\s+FORCE|SPACE\s+DEVELOPMENT",
    re.IGNORECASE,
)
_STRONG_AGENCY = re.compile(
    r"DEPARTMENT\s+OF\s+DEFENSE|DEPT\s+OF\s+DEFENSE|"
    r"\bARMY\b|\bNAVY\b|AIR\s+FORCE|MARINE\s+CORPS|"
    r"NATIONAL\s+AERONAUTICS|NASA|"
    r"DEPARTMENT\s+OF\s+ENERGY|NUCLEAR\s+SECURITY|"
    r"NATIONAL\s+INSTITUTES\s+OF\s+HEALTH|HEALTH\s+AND\s+HUMAN",
    re.IGNORECASE,
)
_WEAK_AGENCY = re.compile(
    r"EDUCATION|HOUSING|AGRICULTURE|TRANSPORTATION\s+ADMIN|"
    r"SOCIAL\s+SECURITY|INTERNAL\s+REVENUE|GENERAL\s+SERVICES",
    re.IGNORECASE,
)

# SBIR/STTR Phase II means a Phase I prototype already cleared review — a real
# technical milestone for a small company, and usually a precursor to Phase III
# production dollars.
_SBIR_PHASE2 = re.compile(r"(SBIR|STTR).{0,40}(PHASE\s*(II|2|III|3))", re.IGNORECASE)
_SBIR_ANY    = re.compile(r"\b(SBIR|STTR)\b", re.IGNORECASE)

# An IDIQ/BPA ceiling is permission to spend, not money committed. Treating a
# $2B ceiling as $2B of revenue is the single easiest way to overstate an award.
_CEILING = re.compile(
    r"\b(IDIQ|INDEFINITE\s+DELIVERY|INDEFINITE\s+QUANTITY|"
    r"BLANKET\s+PURCHASE|CEILING|MULTIPLE\s+AWARD|MAC\b|GWAC\b|"
    r"NOT\s+TO\s+EXCEED)\b",
    re.IGNORECASE,
)

_CONTRACT_TYPE_CODES = {"A", "B", "C", "D"}


def calc_grant_score(
    award: dict,
    market: dict,
    ctx: dict | None = None,
) -> tuple[int, list[str]]:
    """
    Score one federal award for a publicly traded recipient.

    award:  USASpending result dict
    market: Finviz data for the resolved ticker (market_cap, price, …)
    ctx:    {on_watchlist, insider_flagged, institutions, confidence}

    Returns (score capped at 100, human-readable factor list).
    """
    ctx     = ctx or {}
    score   = 0
    factors: list[str] = []

    amount      = award.get("Award Amount") or 0.0
    agency      = " ".join(str(award.get(k) or "") for k in
                           ("Awarding Agency", "Awarding Sub Agency"))
    description = str(award.get("Description") or "")
    award_type  = str(award.get("Award Type") or "")
    cap         = market.get("market_cap")

    blob = f"{description} {award_type}"
    is_ceiling = bool(_CEILING.search(blob))

    # ── Materiality ───────────────────────────────────────────────────────────
    # An award only moves a stock in proportion to the company's size. A ceiling
    # is discounted first, because it is permission to spend rather than revenue.
    effective = amount * 0.35 if is_ceiling else amount

    if cap and cap > 0 and effective > 0:
        ratio = effective / cap
        if ratio >= 1.0:
            score += 45
            factors.append(f"Award = {ratio:.0%} of ENTIRE market cap 🚀")
        elif ratio >= 0.50:
            score += 40
            factors.append(f"Award = {ratio:.0%} of market cap 🚀")
        elif ratio >= 0.25:
            score += 34
            factors.append(f"Award = {ratio:.0%} of market cap")
        elif ratio >= 0.10:
            score += 26
            factors.append(f"Award = {ratio:.0%} of market cap")
        elif ratio >= 0.05:
            score += 18
            factors.append(f"Award = {ratio:.1%} of market cap")
        elif ratio >= 0.02:
            score += 11
            factors.append(f"Award = {ratio:.1%} of market cap")
        elif ratio >= 0.01:
            score += 6
            factors.append(f"Award = {ratio:.1%} of market cap")
        elif ratio >= 0.005:
            score += 3
            factors.append(f"Award = {ratio:.2%} of market cap")
        else:
            factors.append(f"Award = {ratio:.2%} of market cap (immaterial)")
    else:
        factors.append("Market cap unavailable — materiality not assessed ⚠️")

    # ── Scale ─────────────────────────────────────────────────────────────────
    if amount >= 500_000_000:
        score += 10
        factors.append(f"Very large award ({_usd(amount)})")
    elif amount >= 100_000_000:
        score += 7
        factors.append(f"Large award ({_usd(amount)})")
    elif amount >= 25_000_000:
        score += 4
    elif amount >= 5_000_000:
        score += 2

    # ── Program ───────────────────────────────────────────────────────────────
    if _SBIR_PHASE2.search(blob):
        score += 20
        factors.append("SBIR/STTR Phase II+ — prototype already validated 🔬")
    elif _ELITE_AGENCY.search(agency):
        score += 18
        factors.append("Advanced-research office (DARPA / BARDA / MDA)")
    elif _STRONG_AGENCY.search(agency):
        score += 12
        factors.append("Defense / space / energy / health agency")
    elif _SBIR_ANY.search(blob):
        score += 8
        factors.append("SBIR/STTR programme")
    elif _WEAK_AGENCY.search(agency):
        factors.append("Administrative programme — limited technical signal")
    else:
        score += 4

    # ── Commitment ────────────────────────────────────────────────────────────
    is_contract = (award_type.strip().upper() in _CONTRACT_TYPE_CODES
                   or "CONTRACT" in award_type.upper())
    if is_ceiling:
        factors.append("Ceiling/IDIQ value — not committed revenue, discounted 65%")
    elif is_contract:
        score += 10
        factors.append("Definitive contract — committed dollars")
    else:
        score += 4
        factors.append("Grant / assistance award")

    # ── Confluence ────────────────────────────────────────────────────────────
    # Federal money arriving where insiders were already buying is a stronger
    # combination than either fact alone.
    if ctx.get("insider_flagged"):
        score += 8
        factors.append("SINSI has already flagged insider buying here 🔁")
    if ctx.get("on_watchlist"):
        score += 4
        factors.append("On your watchlist ⭐")
    n_inst = ctx.get("institutions") or 0
    if n_inst:
        score += 3
        factors.append(f"Held by {n_inst} TINA-tracked fund(s)")

    # Prefix resolution is an inference from a subsidiary name, so the award may
    # belong to a unit rather than move the parent. Discount and say so.
    if ctx.get("confidence") == "prefix":
        score = int(score * 0.85)
        factors.append("Recipient matched via subsidiary name — verify attribution ⚠️")

    return min(score, 100), factors


def _usd(v: float) -> str:
    if v >= 1e9:
        return f"${v/1e9:.2f}B"
    if v >= 1e6:
        return f"${v/1e6:.1f}M"
    return f"${v:,.0f}"


def tier(score: int) -> tuple[str, str]:
    if score >= 70:
        return "Exceptional", "💎"
    if score >= 50:
        return "Strong", "🔥"
    return "Notable", "⭐"
