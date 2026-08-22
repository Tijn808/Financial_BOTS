"""
Federal award significance score — 0 to 100.

The scanner originally had no scoring: every award above a flat $5M posted an
identical card. Adding a score exposed a deeper problem — the headline "Award
Amount" is close to meaningless on its own. Measured against live data:

    Boeing   $22,442M   but spread over 32.9 years and only 12% outlaid,
                        on a contract that started years ago
    SIGA        $627M   over a short term, at a company with $54M of revenue

Raw dollars rank Boeing first by a factor of thirty-five. Every correction below
moves the ranking toward SIGA, and each one is a fact the API already returned
and the old scanner threw away.

  Impact      (0–40)  annualised award value against revenue and market cap
  Novelty     (0–20)  is this a NEW award, or a modification to an old one?
  Programme   (0–20)  PSC/NAICS work type and awarding office
  Commitment  (0–10)  committed contract dollars vs an unexercised ceiling
  Competition (0–12)  could anyone else have won this? sole-source work renews
  Confluence  (0–10)  are insiders or institutions already positioned here?

Impact is not merely the largest dimension — it gates the rest. The four
supporting dimensions are scaled by how material the award is, because an award
the company will barely notice cannot be significant however prestigious the
programme. Without that, additive scoring ranked Boeing at 1% of revenue (23)
level with Perimeter Solutions at 20% of revenue (26).

A prerequisite sits in front of all of it: the recipient must be a listed
company (data/recipient.py). Most federal money goes to national labs,
universities and nonprofits, which are untradeable and are dropped outright.
"""

import re
from datetime import date

import config


# ── Product/Service Codes ─────────────────────────────────────────────────────
# The PSC says what the government is actually buying. It is far more reliable
# than parsing free-text descriptions, and it separates technology wins from
# commodity staffing on contracts that otherwise look identical.
#
#   A    Research & development — the government funded a capability
#   B/1  Special studies, weapons/space hardware
#   D    IT and telecom services — real but competitive and low-margin
#   R/S  Professional support, admin services — body-shop work
#   M    Operation of government-owned facilities — an M&O contract, where the
#        "award" is a site operating budget rather than company revenue
_PSC_RD          = ("A",)
_PSC_HARDWARE    = ("1", "2", "3", "4", "5", "6", "7", "B", "C")
_PSC_IT          = ("D",)
_PSC_SERVICES    = ("R", "S", "T", "U", "V", "W", "Y", "Z", "J", "H")
_PSC_FACILITY_OP = ("M",)

_ELITE_AGENCY = re.compile(
    r"DEFENSE\s+ADVANCED\s+RESEARCH|DARPA|"
    r"BIOMEDICAL\s+ADVANCED\s+RESEARCH|BARDA|"
    r"MISSILE\s+DEFENSE|SPACE\s+FORCE|SPACE\s+DEVELOPMENT|"
    r"INTELLIGENCE\s+ADVANCED|IARPA",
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

_SBIR_PHASE2 = re.compile(r"(SBIR|STTR).{0,40}(PHASE\s*(II|2|III|3))", re.IGNORECASE)
_SBIR_ANY    = re.compile(r"\b(SBIR|STTR)\b", re.IGNORECASE)

# Contract Award Type is a clean enum from USASpending — vastly better than the
# regex-on-description guessing this replaces.
_CEILING_TYPES = ("INDEFINITE", "BPA", "BLANKET", "DELIVERY ORDER", "PURCHASE ORDER")


def _years(award: dict) -> float | None:
    """Period of performance in years, or None if the dates are unusable."""
    s, e = award.get("Start Date"), award.get("End Date")
    if not s or not e:
        return None
    try:
        d = (date.fromisoformat(e) - date.fromisoformat(s)).days
    except (ValueError, TypeError):
        return None
    return d / 365.25 if d > 0 else None


def annualised_value(award: dict) -> tuple[float, float | None]:
    """
    Award value per year, and the term it is spread over.

    A contract running to 2050 does not pay out this quarter. Boeing's largest
    award in the live sample was $22.4B across 32.9 years — $683M a year, about
    0.7% of Boeing's revenue. Judging it on the headline figure overstated its
    significance by more than thirty times.
    """
    amount = award.get("Award Amount") or 0.0
    yrs    = _years(award)
    if not yrs or yrs <= 1.0:
        return amount, yrs
    return amount / yrs, yrs


def is_new_award(award: dict, window_days: int) -> bool | None:
    """
    Did this contract's period of performance begin recently?

    USASpending surfaces an award whenever it is *modified*, so most large rows
    are increments to contracts signed years ago. Those are not news: the
    revenue was already known to the market. Returns None when Start Date is
    missing rather than guessing.
    """
    s = award.get("Start Date")
    if not s:
        return None
    try:
        return (date.today() - date.fromisoformat(s)).days <= window_days
    except (ValueError, TypeError):
        return None


def _psc_prefix(award: dict) -> str:
    psc = award.get("PSC") or {}
    return str(psc.get("code") or "")[:1].upper()


def is_facility_operation(award: dict) -> bool:
    """PSC 'M' — operating a government-owned site, not selling to government."""
    return _psc_prefix(award) in _PSC_FACILITY_OP


def calc_grant_score(
    award: dict,
    market: dict,
    ctx: dict | None = None,
) -> tuple[int, list[str]]:
    """
    Score one federal award for a publicly traded recipient.

    award:  USASpending result dict
    market: Finviz data for the resolved ticker (market_cap, revenue, price, …)
    ctx:    {on_watchlist, insider_flagged, institutions, confidence}

    Returns (score capped at 100, human-readable factor list).
    """
    ctx     = ctx or {}
    score   = 0
    factors: list[str] = []

    amount  = award.get("Award Amount") or 0.0
    outlays = award.get("Total Outlays")
    agency  = " ".join(str(award.get(k) or "") for k in
                       ("Awarding Agency", "Awarding Sub Agency"))
    desc    = str(award.get("Description") or "")
    ctype   = str(award.get("Contract Award Type") or award.get("Award Type") or "").upper()
    cap     = market.get("market_cap")
    revenue = market.get("revenue")
    psc     = _psc_prefix(award)

    annual, yrs = annualised_value(award)
    is_ceiling  = any(k in ctype for k in _CEILING_TYPES)

    # A ceiling is permission to spend, not money committed. Where outlays are
    # reported we can see how much of it is genuinely being used instead of
    # applying a blanket haircut.
    effective = annual
    if is_ceiling:
        used = (outlays / amount) if (outlays and amount) else None
        if used is not None and used > 0.02:
            effective = annual * min(1.0, max(used, 0.25))
            factors.append(f"Ceiling contract, {used:.0%} outlaid to date — "
                           f"scaled to actual usage")
        else:
            effective = annual * 0.30
            factors.append("Ceiling / delivery-order value — largely unexercised, "
                           "discounted 70%")

    # ── Impact ────────────────────────────────────────────────────────────────
    # Revenue is the more concrete denominator: it says what share of what this
    # company actually sells the award represents. Market cap is the fallback
    # when revenue is unavailable (pre-revenue biotech, missing Finviz data).
    if yrs and yrs > 1.0:
        factors.append(f"{_usd(amount)} over {yrs:.1f} years = "
                       f"**{_usd(annual)}/yr**")

    impact_scored = False
    materiality = 0.0          # award's annual value as a share of the company
    if revenue and revenue > 0 and effective > 0:
        rr = effective / revenue
        # Weighting uses the UNDISCOUNTED share. "Is this award big relative to
        # the company?" and "how likely is the ceiling to be spent?" are
        # different questions; letting the ceiling haircut drive both shrinks
        # impact and then shrinks the supporting factors again on top of it.
        materiality = (annual / revenue) if annual else rr
        impact_scored = True
        if rr >= 1.0:
            score += 40
            factors.append(f"Annual value = {rr:.1f}× the company's TOTAL revenue 🚀")
        elif rr >= 0.50:
            score += 35
            factors.append(f"Annual value = {rr:.0%} of annual revenue 🚀")
        elif rr >= 0.25:
            score += 29
            factors.append(f"Annual value = {rr:.0%} of annual revenue")
        elif rr >= 0.10:
            score += 22
            factors.append(f"Annual value = {rr:.0%} of annual revenue")
        elif rr >= 0.05:
            score += 14
            factors.append(f"Annual value = {rr:.0%} of annual revenue")
        elif rr >= 0.02:
            score += 8
            factors.append(f"Annual value = {rr:.1%} of annual revenue")
        elif rr >= 0.01:
            score += 4
            factors.append(f"Annual value = {rr:.1%} of annual revenue")
        else:
            factors.append(f"Annual value = {rr:.1%} of revenue (immaterial)")

    if not impact_scored and cap and cap > 0 and effective > 0:
        cr = effective / cap
        # Market cap is a weaker denominator than revenue, so the same ratio
        # implies less about operational impact. Scaled down accordingly.
        materiality = ((annual / cap) if annual else cr) * 0.6
        if cr >= 0.50:
            score += 38
            factors.append(f"Annual value = {cr:.0%} of market cap 🚀")
        elif cr >= 0.25:
            score += 30
            factors.append(f"Annual value = {cr:.0%} of market cap")
        elif cr >= 0.10:
            score += 22
            factors.append(f"Annual value = {cr:.0%} of market cap")
        elif cr >= 0.05:
            score += 14
            factors.append(f"Annual value = {cr:.1%} of market cap")
        elif cr >= 0.02:
            score += 7
            factors.append(f"Annual value = {cr:.1%} of market cap")
        else:
            factors.append(f"Annual value = {cr:.1%} of market cap (immaterial)")
    elif not impact_scored:
        factors.append("No revenue or market cap available — impact not assessed ⚠️")

    impact_points = score
    quality = 0

    # ── Novelty ───────────────────────────────────────────────────────────────
    # The single largest source of noise. USASpending re-surfaces an award every
    # time it is modified, so a contract signed in 2017 reappears for years. The
    # market priced that in long ago.
    new = is_new_award(award, config.GRANT_NEW_AWARD_DAYS)
    if new is True:
        quality += 20
        factors.append("New award — period of performance just began ✨")
    elif new is False:
        # Say plainly why an old contract is on screen at all. Amendments to
        # contracts older than GRANT_MAX_CONTRACT_AGE_DAYS are normally dropped
        # by the scanner; the ones that appear did so because their size cleared
        # the override, and the card should not leave that looking like a bug.
        start = award.get("Start Date")
        from datetime import date as _d
        age_note = ""
        try:
            yrs_old = (_d.today() - _d.fromisoformat(start)).days / 365.25
            if yrs_old >= config.GRANT_MAX_CONTRACT_AGE_DAYS / 365.25:
                age_note = (f" — shown despite the {yrs_old:.0f}-year-old contract "
                            f"because of its size")
        except (ValueError, TypeError):
            pass
        factors.append(f"Modification to an existing contract (started {start}), "
                       f"not new revenue{age_note}")
    else:
        quality += 6  # unknown start date; do not punish outright

    # ── Programme ─────────────────────────────────────────────────────────────
    blob = f"{desc} {ctype}"
    if _SBIR_PHASE2.search(blob):
        quality += 20
        factors.append("SBIR/STTR Phase II+ — prototype already validated 🔬")
    elif psc in _PSC_RD:
        pts = 16 if _ELITE_AGENCY.search(agency) else 13
        quality += pts
        factors.append("Research & development contract 🔬"
                       + (" · advanced-research office" if pts == 16 else ""))
    elif psc in _PSC_HARDWARE:
        quality += 12
        factors.append("Hardware / systems production")
    elif _ELITE_AGENCY.search(agency):
        quality += 14
        factors.append("Advanced-research office (DARPA / BARDA / MDA / IARPA)")
    elif psc in _PSC_IT:
        quality += 5
        factors.append("IT services — competitive, low-margin work")
    elif psc in _PSC_SERVICES:
        quality += 3
        factors.append("Professional/support services — commodity staffing work")
    elif _STRONG_AGENCY.search(agency):
        quality += 9
        factors.append("Defense / space / energy / health agency")
    else:
        quality += 4

    if _SBIR_ANY.search(blob) and not _SBIR_PHASE2.search(blob):
        quality += 4
        factors.append("SBIR/STTR programme")

    # ── Commitment ────────────────────────────────────────────────────────────
    if not is_ceiling and "DEFINITIVE" in ctype:
        quality += 10
        factors.append("Definitive contract — committed dollars")
    elif not is_ceiling and ctype:
        quality += 6
        factors.append(f"{ctype.title()}")
    elif not ctype:
        quality += 4

    # A contract almost fully paid out is history, not news.
    if outlays and amount and amount > 0:
        used = outlays / amount
        if used >= 0.90:
            quality = max(0, quality - 8)
            factors.append(f"{used:.0%} already outlaid — contract nearly complete")

    # ── Competition ───────────────────────────────────────────────────────────
    # Only available from the award detail endpoint. How many companies could
    # actually do this work is a durability question the dollar figure cannot
    # answer: a contract with one bidder tends to renew, while a commodity
    # recompete with a dozen bidders is revenue that can walk next cycle.
    detail = ctx.get("detail") or {}
    if detail:
        from data.award_detail import is_sole_source, unexercised_ratio
        offers = detail.get("offers_received")
        if is_sole_source(detail):
            quality += 8
            if offers is not None and int(offers) <= 1:
                factors.append(f"Only {offers} bidder — effectively sole-source 🏰")
            else:
                factors.append(f"Limited competition ({detail.get('extent_competed_desc','')})")
        elif offers:
            try:
                n = int(offers)
                if n >= 5:
                    factors.append(f"{n} bidders — commodity work, recompete risk")
                else:
                    quality += 3
                    factors.append(f"{n} bidders")
            except (TypeError, ValueError):
                pass

        pricing = (detail.get("pricing") or "").upper()
        if "FIRM FIXED" in pricing:
            quality += 4
            factors.append("Firm fixed price — margin is the company's to keep")
        elif "COST" in pricing:
            factors.append(f"{pricing.title()} — margin capped by the cost structure")

        unex = unexercised_ratio(detail)
        if unex is not None and unex > 0.25:
            factors.append(f"{unex:.0%} of the ceiling is unexercised options — "
                           f"not committed")

    # ── Confluence ────────────────────────────────────────────────────────────
    if ctx.get("insider_flagged"):
        quality += 6
        factors.append("SINSI has already flagged insider buying here 🔁")
    if ctx.get("on_watchlist"):
        quality += 3
        factors.append("On your watchlist ⭐")
    if ctx.get("institutions"):
        quality += 2
        factors.append(f"Held by {ctx['institutions']} TINA-tracked fund(s)")

    # Prefix resolution is an inference from a subsidiary name, so the award may
    # sit in a unit rather than move the parent.
    # Quality counts only in proportion to how much the award actually matters.
    #
    # Additive scoring let a prestigious contract at a giant company outrank a
    # transformative one at a small company: Boeing at 1% of revenue scored 23
    # purely on "R&D contract" plus "definitive contract", while Perimeter
    # Solutions at 20% of revenue scored 26. Three points is not a defensible
    # gap. A contract the company will barely notice cannot be significant no
    # matter which agency issued it, so quality is scaled by materiality and
    # reaches full weight only once the award is worth ~15% of annual revenue.
    weight = min(1.0, materiality / 0.15) if materiality > 0 else 0.0
    score = impact_points + int(quality * weight)
    if 0 < weight < 1.0:
        factors.append(f"Supporting factors weighted {weight:.0%} — award is a "
                       f"small share of this company's business")

    conf = ctx.get("confidence")
    if conf == "unit":
        score = int(score * 0.9)
        factors.append("Recipient is a government operating unit of this company "
                       "— award may sit in a division ⚠️")
    elif conf == "lead":
        score = int(score * 0.75)
        factors.append("Recipient matched from its leading word only — "
                       "VERIFY this is the right company ⚠️")

    return max(0, min(score, 100)), factors


def _usd(v: float) -> str:
    if v >= 1e9:
        return f"${v/1e9:.2f}B"
    if v >= 1e6:
        return f"${v/1e6:.1f}M"
    return f"${v:,.0f}"


def tier(score: int) -> tuple[str, str]:
    """
    Tier bands, calibrated to how these scores actually distribute.

    Weighting the supporting factors by materiality compresses the range: an
    award has to be worth a real share of the company's revenue before anything
    else counts, so 60 here is a much stronger claim than 60 on the insider
    score. Reusing the insider engine's 70/50 bands would have labelled every
    federal award "Notable" regardless of how transformative it was.
    """
    if score >= 55:
        return "Exceptional", "💎"
    if score >= 35:
        return "Strong", "🔥"
    return "Notable", "⭐"
