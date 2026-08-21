"""
Insider buy significance score — 0 to 100.

Replaces the flat dollar threshold. Five dimensions:

  Conviction   (0–40): how much skin is this insider putting in relative to themselves?
  Materiality  (0–35): how much does this buy matter to the company's size?
  Role         (0–25): how informed is this insider likely to be?
  Accumulation (0–30): has this insider been buying repeatedly, not just once?
  Cluster      (0–25): are several DIFFERENT insiders buying in the same window?

Accumulation and Cluster are easy to confuse and answer opposite questions.
Accumulation is depth — one person, many times. Cluster is breadth — many
people, independently. Both read the same per-insider ledger, and each counts a
given insider exactly once in its own dimension, so a serial buyer inflates
Accumulation without inflating Cluster.

The score gate lives in config.MIN_SIGNIFICANCE_SCORE. Anything below it is
silently skipped. Anything above posts an alert — the score and contributing
factors are included in the embed so readers can judge for themselves.

On the Accumulation dimension
─────────────────────────────
Scoring each transaction in isolation made the engine systematically blind to
repeat buyers, and worse, actively biased against them: the position-increase
term is shares_bought / position_before, so an insider who keeps adding sees it
shrink toward zero on every successive buy while a one-off first-time buyer
collects the full +22. Accumulation corrects that asymmetry using the per-insider
ledger in data/accumulation.py, and it is deliberately gated behind a minimum
number of distinct buy DAYS — a single Form 4 split across ten line items is one
decision, not ten.

It contributes nothing to an ordinary one-off buy, so adding it does not inflate
existing alerts or require rebalancing the other three dimensions.
"""

import re

import config


def share_basis_is_consistent(txn: dict, market: dict) -> bool:
    """
    Do the Form 4's share counts and the market data speak the same units?

    For ADR issuers they frequently do not. A Form 4 reports the issuer's
    ORDINARY shares, while Finviz reports market cap, float and price in ADS
    terms, and one ADS can represent many ordinary shares. Dividing one by the
    other then produces figures that are not merely imprecise but impossible.

    COE is the worked example: Finviz implies ~4.28M shares outstanding, while
    the CEO's Form 4 reports him holding 27.0M shares — six times the entire
    company. Taken at face value that made a routine purchase look like 13% of
    market cap and his campaign like 318%.

    Every cap-relative and float-relative term depends on this holding, so when
    it fails we withhold those points rather than score confidently on nonsense.
    Returns True when the units are consistent or when there is not enough data
    to tell (the individual terms already guard against missing fields).
    """
    price      = market.get("price")
    market_cap = market.get("market_cap")
    float_sh   = market.get("float_shares")

    if not price or price <= 0:
        return True

    owned_after = txn.get("owned_after") or 0.0
    shares_txn  = txn.get("shares") or 0.0

    # A single holder cannot own more than the whole company, nor can one buy
    # exceed the entire float.
    if market_cap and market_cap > 0:
        implied_shares_out = market_cap / price
        if owned_after > implied_shares_out:
            return False
    if float_sh and float_sh > 0 and shares_txn > float_sh:
        return False

    return True


def calc_accumulation_score(
    stats: dict,
    market: dict,
    is_plan: bool = False,
    basis_ok: bool = True,
) -> tuple[int, list[str]]:
    """
    Score an insider's repeat-buying history at one issuer. 0–30.

    stats: output of accumulation.summarise() over the ledger window.

    Four sub-signals, all measured across the window rather than per transaction:
      Persistence  — distinct calendar days bought
      Materiality  — cumulative dollars against market cap
      Duration     — distinct months the campaign spans
      Direction    — buying cheaper over time, or buying while underwater

    Returns (points, factors). Empty when the insider has not bought enough
    separate times to constitute a pattern.
    """
    factors: list[str] = []

    buy_days = stats.get("buy_days") or 0
    if buy_days < config.ACCUM_MIN_BUY_DAYS:
        return 0, factors

    score = 0
    total = stats.get("total_value") or 0.0
    months = stats.get("months_active") or 0

    # 1. Persistence — how many separate days did they choose to buy?
    #    Distinct days, not line items: RCG's CEO files ~6 lots per day and
    #    COE's ~10, so transaction counts would be meaningless here.
    if buy_days >= 20:
        score += 12
        factors.append(f"Accumulating: bought on {buy_days} separate days 🔁")
    elif buy_days >= 10:
        score += 10
        factors.append(f"Accumulating: bought on {buy_days} separate days")
    elif buy_days >= 6:
        score += 8
        factors.append(f"Repeat buyer: {buy_days} separate buy days")
    else:
        score += 5
        factors.append(f"Repeat buyer: {buy_days} separate buy days")

    # 2. Cumulative materiality — the whole campaign against company size.
    #    This is the term that rescues both failure modes: a huge holder adding
    #    heavily (each buy tiny relative to their stake) and a small holder
    #    buying constantly (each buy tiny in absolute terms).
    market_cap = market.get("market_cap") if basis_ok else None
    if market_cap and market_cap > 0 and total > 0:
        cap_ratio = total / market_cap
        # Backstop for cases share_basis_is_consistent() cannot see: insiders
        # cannot buy more than the whole company, so a ratio above 1 means the
        # market cap is wrong, not that the signal is extraordinary. Left in
        # place because the basis check needs owned_after to be populated, and
        # some filings omit it.
        if cap_ratio > 1.0:
            factors.append("Cumulative buys exceed reported market cap — cap data suspect ⚠️")
            cap_ratio = 0.0

        if cap_ratio >= 0.02:
            score += 10
            factors.append(f"Cumulative buys = {cap_ratio:.1%} of market cap 💰")
        elif cap_ratio >= 0.01:
            score += 8
            factors.append(f"Cumulative buys = {cap_ratio:.1%} of market cap")
        elif cap_ratio >= 0.005:
            score += 5
            factors.append(f"Cumulative buys = {cap_ratio:.2%} of market cap")
        elif cap_ratio >= 0.001:
            score += 3
            factors.append(f"Cumulative buys = {cap_ratio:.2%} of market cap")

    # 3. Duration — a campaign spanning months is a standing view, whereas a
    #    burst inside one week is usually a single decision split by liquidity.
    if months >= 6:
        score += 5
        factors.append(f"Sustained across {months} months")
    elif months >= 3:
        score += 3
        factors.append(f"Sustained across {months} months")
    elif months >= 2:
        score += 2
        factors.append(f"Spanning {months} months")

    # 4. Direction — averaging down, or still buying while underwater, means
    #    conviction is rising as the price falls rather than chasing strength.
    if stats.get("underwater"):
        score += 5
        avg = stats.get("avg_price")
        factors.append(
            f"Still buying while underwater (avg cost ${avg:.2f})" if avg
            else "Still buying while underwater"
        )
    elif stats.get("averaging_down"):
        score += 3
        factors.append("Averaging down — later buys cheaper than earlier ones")

    # Scheduled-plan discount: a 10b5-1 program produces a metronomic buy pattern
    # by construction, so persistence proves much less about present conviction.
    # Discount rather than zero it — the insider still chose to adopt the plan.
    plan_share = stats.get("plan_share") or 0.0
    if is_plan or plan_share >= 0.8:
        score = int(score * 0.6)
        factors.append("Discounted: accumulation is largely 10b5-1 scheduled")

    return min(score, 30), factors


# Role matching. Acronyms MUST be matched on word boundaries: plain substring
# tests are actively wrong here, because "director" contains "cto"
# (di-r-e-CTO-r). That single overlap silently promoted every director to
# "Senior executive" — +11 instead of +7, and a wrong label on every card.
_CSUITE_PHRASES = ("chief executive", "chief financial",
                   "principal executive", "principal financial")
_CSUITE_ACRONYMS = ("ceo", "cfo")

_SENIOR_PHRASES  = ("chief operating", "chief technology",
                    "chief revenue", "president")
_SENIOR_ACRONYMS = ("coo", "cto", "cro")


def _matches(role_raw: str, phrases: tuple, acronyms: tuple) -> bool:
    if any(p in role_raw for p in phrases):
        return True
    return any(re.search(rf"\b{a}\b", role_raw) for a in acronyms)


def classify_role(role_raw: str, is_officer: bool = False) -> tuple[int, str | None]:
    """
    Score an insider's seniority. Returns (points, factor label or None).

    Order matters: 'director' is checked before the senior-executive tier would
    otherwise be reachable, and the acronym matching above stops a director from
    being mistaken for a CTO.
    """
    role_raw = (role_raw or "").lower()

    if _matches(role_raw, _CSUITE_PHRASES, _CSUITE_ACRONYMS):
        return 15, "C-suite (CEO / CFO)"
    if "director" in role_raw:
        return 7, "Director"
    if _matches(role_raw, _SENIOR_PHRASES, _SENIOR_ACRONYMS):
        return 11, "Senior executive"
    if is_officer:
        return 5, "Officer"
    return 2, None


def calc_cluster_score(
    cluster: list[dict],
    market: dict,
    basis_ok: bool = True,
    span_days: int = 0,
) -> tuple[int, list[str]]:
    """
    Score several DIFFERENT insiders buying the same issuer in one window. 0–25.

    cluster: accumulation.get_issuer_cluster() output — one entry per insider.

    This is independent corroboration, which is what separates it from the other
    dimensions: Conviction and Accumulation both measure one person's behaviour,
    and one person can be wrong for idiosyncratic reasons. Several people acting
    separately on the same private view is a different and stronger claim.

    Deliberately counts distinct people. A single insider spread across many
    filings is an accumulation signal and is scored there; counting it here too
    would double-credit the same underlying fact.
    """
    factors: list[str] = []
    n = len(cluster)
    if n < config.CLUSTER_MIN_INSIDERS:
        return 0, factors

    score = 0
    total = sum(e.get("value") or 0.0 for e in cluster)

    # 1. How many separate people
    if n >= 5:
        score += 12
        factors.append(f"Cluster: {n} different insiders buying 👥")
    elif n == 4:
        score += 10
        factors.append(f"Cluster: {n} different insiders buying 👥")
    elif n == 3:
        score += 8
        factors.append(f"Cluster: {n} different insiders buying")
    else:
        score += 5
        factors.append(f"Cluster: {n} different insiders buying")

    # 2. Combined size against the company — same share-basis caveat as
    #    everywhere else, so it is withheld rather than guessed at.
    market_cap = market.get("market_cap") if basis_ok else None
    if market_cap and market_cap > 0 and total > 0:
        cap_ratio = total / market_cap
        if cap_ratio <= 1.0:
            if cap_ratio >= 0.02:
                score += 7
                factors.append(f"Cluster total = {cap_ratio:.1%} of market cap 💰")
            elif cap_ratio >= 0.01:
                score += 5
                factors.append(f"Cluster total = {cap_ratio:.1%} of market cap")
            elif cap_ratio >= 0.005:
                score += 3
                factors.append(f"Cluster total = {cap_ratio:.2%} of market cap")

    # 3. Seniority mix. A CEO and an outside director buying independently is
    #    stronger corroboration than two people from the same office, who may
    #    simply be reacting to the same internal conversation.
    roles   = [(e.get("role") or "").lower() for e in cluster]
    dirs    = sum(1 for r in roles if "director" in r)
    csuite  = sum(1 for r in roles if _matches(r, _CSUITE_PHRASES, _CSUITE_ACRONYMS))
    senior  = sum(1 for r in roles
                  if "director" not in r and _matches(r, _SENIOR_PHRASES, _SENIOR_ACRONYMS))

    if csuite >= 1 and dirs >= 1:
        score += 6
        factors.append("Spans C-suite and board — independent corroboration")
    elif csuite >= 2:
        score += 4
        factors.append(f"{csuite} C-suite officers buying")
    elif csuite + senior >= 1:
        score += 2
        factors.append("Includes a senior executive")

    # 4. Tightness. Buys landing within days of each other point at a shared
    #    trigger; the same names spread over the full window is weaker.
    if span_days and span_days <= 3 and n >= 2:
        score += 2
        factors.append(f"All within {span_days} day(s) — tightly clustered ⚡")

    return min(score, 25), factors


def calc_insider_score(
    txn: dict,
    details: dict,
    market: dict,
    history_stats: dict | None = None,
    cluster: list[dict] | None = None,
    cluster_span: int = 0,
) -> tuple[int, list[str]]:
    """
    Compute significance score for a single buy transaction.

    txn:     {shares, price, value, owned_after, acquired}
    details: {role, is_officer, is_director, is_10b5_plan}
    market:  Finviz dict — market_cap, float_shares, avg_volume, price,
             week_52_low, week_52_high (all may be None if Finviz failed)
    history_stats: optional accumulation.summarise() output for this insider at
             this issuer. When supplied, the position-increase term is measured
             across the whole window instead of this one transaction, and the
             Accumulation dimension is added. Omitted → identical behaviour to
             before, so callers without a ledger are unaffected.

    Returns (score capped at 100, human-readable factor list).
    """
    score   = 0
    factors: list[str] = []

    value        = txn.get("value")   or 0.0
    shares_txn   = txn.get("shares")  or 0.0
    owned_after  = txn.get("owned_after") or 0.0
    is_plan      = txn.get("is_plan", details.get("is_10b5_plan", False))
    role_raw     = (details.get("role") or "").lower()
    price        = market.get("price")

    # ── Conviction ─────────────────────────────────────────────────────────────

    # 1. Position increase — the core conviction signal.
    #    sharesOwnedFollowingTransaction is already in the XML we parse.
    #
    #    Measured cumulatively when we have history. A single buy of 1% against
    #    a large existing stake says almost nothing; the same insider adding 1%
    #    forty times says a great deal, and the per-transaction view could not
    #    tell those two apart. We take whichever framing is stronger so that one
    #    large purchase is never penalised by a quiet window around it.
    position_before = owned_after - shares_txn
    pct_txn = (shares_txn / position_before) if position_before > 0 and shares_txn > 0 else 0.0

    pct_window   = 0.0
    window_label = ""
    if history_stats:
        pos_start = history_stats.get("position_before_window") or 0.0
        shares_cum = history_stats.get("total_shares") or 0.0
        if pos_start > 0 and shares_cum > 0:
            pct_window = shares_cum / pos_start
            window_label = f" across {history_stats.get('buy_days', 0)} buy days"

    pct   = max(pct_txn, pct_window)
    is_cum = pct_window > pct_txn

    if position_before > 0 and shares_txn > 0:
        suffix = window_label if is_cum else ""
        if pct >= 2.0:
            score += 25
            factors.append(f"Position +{pct:.0%}{suffix} (more than tripled) 🚀")
        elif pct >= 1.0:
            score += 20
            factors.append(f"Position +{pct:.0%}{suffix} (doubled)")
        elif pct >= 0.50:
            score += 14
            factors.append(f"Position +{pct:.0%}{suffix}")
        elif pct >= 0.25:
            score += 9
            factors.append(f"Position +{pct:.0%}{suffix}")
        elif pct >= 0.10:
            score += 4
            factors.append(f"Position +{pct:.0%}{suffix}")
    elif position_before <= 0 and shares_txn > 0:
        # First-ever open market purchase — no prior position at all
        score += 22
        factors.append("First open-market purchase (new position)")

    # 2. Discretionary vs scheduled
    if not is_plan:
        score += 10
        factors.append("Discretionary (no 10b5-1 plan)")

    # 3. Price location — buying into weakness signals urgency
    low_52 = market.get("week_52_low")
    if price and low_52 and low_52 > 0:
        pct_from_low = (price - low_52) / low_52
        if pct_from_low <= 0.10:
            score += 10
            factors.append(f"Buying within 10% of 52W low (${low_52:.2f}) 🎯")
        elif pct_from_low <= 0.20:
            score += 5
            factors.append(f"Buying near 52W low (${low_52:.2f})")

    # ── Materiality ────────────────────────────────────────────────────────────

    # Every term below divides Form 4 quantities by Finviz quantities, so it is
    # only meaningful when the two use the same share basis. For ADR issuers
    # they often do not — see share_basis_is_consistent().
    basis_ok = share_basis_is_consistent(txn, market)
    if not basis_ok:
        factors.append(
            "Size vs company withheld — share basis disagrees with market data "
            "(likely ADR/ordinary shares) ⚠️"
        )

    # 4. Buy value as % of market cap — normalises across company sizes
    market_cap = market.get("market_cap") if basis_ok else None
    if market_cap and market_cap > 0 and value > 0:
        cap_ratio = value / market_cap
        if cap_ratio >= 0.02:
            score += 15
            factors.append(f"Buy = {cap_ratio:.1%} of market cap")
        elif cap_ratio >= 0.01:
            score += 12
            factors.append(f"Buy = {cap_ratio:.1%} of market cap")
        elif cap_ratio >= 0.005:
            score += 8
            factors.append(f"Buy = {cap_ratio:.2%} of market cap")
        elif cap_ratio >= 0.001:
            score += 4
            factors.append(f"Buy = {cap_ratio:.2%} of market cap")

    # 5. Buy value as % of float value — more relevant for squeeze setups
    float_sh = market.get("float_shares") if basis_ok else None
    if float_sh and float_sh > 0 and price and value > 0:
        float_value = float_sh * price
        float_ratio = value / float_value
        if float_ratio >= 0.01:
            score += 10
            factors.append(f"Buy = {float_ratio:.1%} of float value")
        elif float_ratio >= 0.005:
            score += 7
            factors.append(f"Buy = {float_ratio:.2%} of float value")
        elif float_ratio >= 0.001:
            score += 3
            factors.append(f"Buy = {float_ratio:.2%} of float value")

    # 6. Days of average daily volume
    avg_vol = market.get("avg_volume") if basis_ok else None
    if avg_vol and avg_vol > 0 and price and value > 0:
        daily_dollar_vol = avg_vol * price
        days = value / daily_dollar_vol
        if days >= 5:
            score += 10
            factors.append(f"Buy = {days:.1f}× avg daily volume")
        elif days >= 2:
            score += 6
            factors.append(f"Buy = {days:.1f}× avg daily volume")
        elif days >= 0.5:
            score += 3
            factors.append(f"Buy = {days:.1f}× avg daily volume")

    # ── Role ───────────────────────────────────────────────────────────────────

    # 7. Seniority — CFO/CEO most informative, directors next, VPs least
    role_pts, role_label = classify_role(role_raw, details.get("is_officer", False))
    score += role_pts
    if role_label:
        factors.append(role_label)

    # ── Accumulation ───────────────────────────────────────────────────────────

    # 8. Repeat buying by this same insider. Contributes nothing to a one-off
    #    buy, so it lifts serial accumulators over the gate without inflating
    #    ordinary alerts.
    if history_stats:
        accum_pts, accum_factors = calc_accumulation_score(
            history_stats, market, is_plan, basis_ok
        )
        score += accum_pts
        factors.extend(accum_factors)

    # ── Cluster ────────────────────────────────────────────────────────────────

    # 9. Several different insiders buying the same issuer in one window.
    #    Independent of everything above, which all describe a single person.
    if cluster:
        cluster_pts, cluster_factors = calc_cluster_score(
            cluster, market, basis_ok, cluster_span
        )
        score += cluster_pts
        factors.extend(cluster_factors)

    return min(score, 100), factors


def calc_insider_sell_score(
    txn: dict,
    details: dict,
    market: dict,
) -> tuple[int, list[str]]:
    """
    Compute significance score for a single open-market insider sale (code S).

    A high score means this is a meaningful bearish signal.
    Key factors: % of position sold, discretionary vs 10b5-1, price near 52W high,
    sale size relative to company size, role seniority.
    """
    score   = 0
    factors: list[str] = []

    value            = txn.get("value")           or 0.0
    is_plan          = txn.get("is_plan", details.get("is_10b5_plan", False))
    is_exercise_dump = txn.get("is_exercise_dump", False)
    role_raw         = (details.get("role") or "").lower()
    price            = market.get("price")

    # pct_sold is pre-computed by classify_dispositions(); fall back to
    # recomputing if the txn arrived from a path that didn't call it.
    pct_sold = txn.get("pct_sold")
    if pct_sold is None:
        shares      = txn.get("shares")      or 0.0
        owned_after = txn.get("owned_after") or 0.0
        pos_before  = owned_after + shares
        pct_sold    = shares / pos_before if pos_before > 0 else 0.0

    # ── Conviction ─────────────────────────────────────────────────────────────

    # 1. % of position sold — the core bearish signal
    if pct_sold >= 0.80:
        score += 25
        factors.append(f"Sold {pct_sold:.0%} of position (nearly all) 🚨")
    elif pct_sold >= 0.50:
        score += 20
        factors.append(f"Sold {pct_sold:.0%} of position (majority)")
    elif pct_sold >= 0.25:
        score += 14
        factors.append(f"Sold {pct_sold:.0%} of position")
    elif pct_sold >= 0.10:
        score += 9
        factors.append(f"Sold {pct_sold:.0%} of position")
    elif pct_sold > 0:
        score += 4
        factors.append(f"Sold {pct_sold:.0%} of position (partial)")

    # 2. Exercise-and-dump penalty: selling immediately after exercising options is
    #    vesting comp monetization, not a discretionary bearish decision.
    if is_exercise_dump:
        score = max(0, score - 15)
        factors.append("Exercise-and-sell (likely vesting comp monetization)")

    # 3. Discretionary vs scheduled — pre-planned 10b5-1 sales are much less meaningful
    if not is_plan:
        score += 10
        factors.append("Discretionary (no 10b5-1 plan)")
    else:
        factors.append("Pre-scheduled 10b5-1 plan sale")

    # 4. Price location — selling near 52W high is a stronger bearish tell
    high_52 = market.get("week_52_high")
    if price and high_52 and high_52 > 0:
        pct_from_high = (high_52 - price) / high_52
        if pct_from_high <= 0.10:
            score += 10
            factors.append(f"Selling within 10% of 52W high (${high_52:.2f}) 📈")
        elif pct_from_high <= 0.20:
            score += 5
            factors.append(f"Selling near 52W high (${high_52:.2f})")

    # ── Materiality ────────────────────────────────────────────────────────────

    # Same ADR share-basis exposure as the buy path — see
    # share_basis_is_consistent(). Withhold the size-relative terms rather than
    # score on units that do not match.
    basis_ok = share_basis_is_consistent(txn, market)
    if not basis_ok:
        factors.append(
            "Size vs company withheld — share basis disagrees with market data "
            "(likely ADR/ordinary shares) ⚠️"
        )

    # 4. Sale value as % of market cap
    market_cap = market.get("market_cap") if basis_ok else None
    if market_cap and market_cap > 0 and value > 0:
        cap_ratio = value / market_cap
        if cap_ratio >= 0.02:
            score += 15
            factors.append(f"Sale = {cap_ratio:.1%} of market cap")
        elif cap_ratio >= 0.01:
            score += 12
            factors.append(f"Sale = {cap_ratio:.1%} of market cap")
        elif cap_ratio >= 0.005:
            score += 8
            factors.append(f"Sale = {cap_ratio:.2%} of market cap")
        elif cap_ratio >= 0.001:
            score += 4
            factors.append(f"Sale = {cap_ratio:.2%} of market cap")

    # 5. Sale value as % of float value
    float_sh = market.get("float_shares") if basis_ok else None
    if float_sh and float_sh > 0 and price and value > 0:
        float_value = float_sh * price
        float_ratio = value / float_value
        if float_ratio >= 0.01:
            score += 10
            factors.append(f"Sale = {float_ratio:.1%} of float value")
        elif float_ratio >= 0.005:
            score += 7
            factors.append(f"Sale = {float_ratio:.2%} of float value")
        elif float_ratio >= 0.001:
            score += 3
            factors.append(f"Sale = {float_ratio:.2%} of float value")

    # 6. Days of average daily volume
    avg_vol = market.get("avg_volume") if basis_ok else None
    if avg_vol and avg_vol > 0 and price and value > 0:
        daily_dollar_vol = avg_vol * price
        days = value / daily_dollar_vol
        if days >= 5:
            score += 10
            factors.append(f"Sale = {days:.1f}× avg daily volume")
        elif days >= 2:
            score += 6
            factors.append(f"Sale = {days:.1f}× avg daily volume")
        elif days >= 0.5:
            score += 3
            factors.append(f"Sale = {days:.1f}× avg daily volume")

    # ── Role ───────────────────────────────────────────────────────────────────

    role_pts, role_label = classify_role(role_raw, details.get("is_officer", False))
    score += role_pts
    if role_label:
        factors.append(role_label)

    return min(score, 100), factors
