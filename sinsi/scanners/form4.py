"""
Form 4 scanner — insider buys, insider sells, and cluster detection.

For each watchlist company:
  Buy pipeline:
    1. Fetch recent Form 4 filings via EDGAR submissions API.
    2. Skip already-seen accession numbers.
    3. Fetch + parse the actual Form 4 XML for new filings.
    4. Score each buy (code P) via the significance engine.
    5. Enrich with squeeze score + borrow rate (no extra Finviz call).
    6. Post one unified InsiderBuyAlert card per qualifying buy.
    7. Record in cluster tracker; if 2+ insiders bought in window → cluster buy alert.

  Sell pipeline (same filings, separate pass):
    1. classify_dispositions() filters each Form 4 transaction list:
       - Drops F (tax withholding), G (gift), U (tender), D (return to issuer)
       - Keeps only S (open-market sale)
       - Detects exercise-and-dump pairs (M exercise + matching S in same filing)
       - Pre-computes pct_sold
    2. Score each sale via calc_insider_sell_score().
    3. Post sell alert if score passes threshold.
    4. Record in sell cluster tracker; if 2+ insiders sold in window → cluster sell alert.
"""

import copy
import time

import config
import discord_bot
import state as st
import tina_bridge
from alerts import InsiderBuyAlert
from data import accumulation, edgar, performance
from data.dispositions import classify_dispositions
from data.market import calc_squeeze_score, get_borrow_rate, get_market_data
from data.score import calc_insider_score, calc_insider_sell_score


def _min_buy_for_cap(market_cap: float | None) -> float:
    if market_cap is None:
        return config.MIN_BUY_VALUE_USD
    if market_cap >= config.MEGA_CAP_THRESHOLD:
        return config.MIN_BUY_MEGA_CAP
    if market_cap >= config.LARGE_CAP_THRESHOLD:
        return config.MIN_BUY_LARGE_CAP
    return config.MIN_BUY_VALUE_USD


def _should_show_squeeze(market_cap: float | None) -> bool:
    if market_cap is None:
        return True
    return market_cap < config.SQUEEZE_SUPPRESS_CAP


def _aggregate_buys(buys: list[dict]) -> dict:
    """
    Collapse one filing's buy line items into a single transaction.

    A Form 4 routinely splits one day's buying across several lots at slightly
    different prices — RCG's CEO files ~6 and COE's ~10. Those lots are one
    decision, and alerting per lot produces both duplicate cards and absurd
    headlines ("bought $6") for what was really a $2,100 day.

    Shares and value sum; price becomes the value-weighted average; owned_after
    is taken from the last lot, which reflects the end-of-day position.
    """
    shares = sum(b.get("shares") or 0.0 for b in buys)
    value  = sum(b.get("value")  or 0.0 for b in buys)
    return {
        "code":        "P",
        "acquired":    True,
        "shares":      shares,
        "value":       value,
        "price":       (value / shares) if shares > 0 else 0.0,
        "owned_after": buys[-1].get("owned_after") or 0.0,
        "is_plan":     all(b.get("is_plan") for b in buys),
        "lot_count":   len(buys),
    }


def run(watchlist: dict, state: dict) -> None:
    tickers = watchlist.get("tickers", [])
    if not tickers:
        return

    # Budget for history backfills this cycle — see config.ACCUM_SEED_PER_CYCLE.
    # Mutable so _scan_company can decrement it as it consumes the budget.
    seed_budget = [config.ACCUM_SEED_PER_CYCLE]

    for entry in tickers:
        ticker = entry["ticker"]
        cik    = entry["cik"]
        try:
            _scan_company(ticker, cik, state, seed_budget)
        except Exception as e:
            print(f"  [form4] Error scanning {ticker}: {e}")
        time.sleep(0.5)


def _scan_company(ticker: str, cik: str, state: dict, seed_budget: list[int] | None = None) -> None:
    filings = edgar.fetch_recent_form4s(cik, config.LOOKBACK_DAYS)
    new = [f for f in filings if not st.is_seen(state, f["accession"])]

    if not new:
        _seed_history(ticker, cik, state, seed_budget)
        _check_cluster(ticker, cik, state)
        _check_sell_cluster(ticker, cik, state)
        return

    print(f"  [form4] {ticker}: {len(new)} new Form 4(s)")

    # Fetch market data once per company (shared across all filings in batch)
    try:
        market = get_market_data(ticker)
    except Exception:
        market = {}

    # Refresh peak/low for an already-flagged ticker using the data we just
    # fetched anyway. No-op if this ticker has never been flagged.
    performance.update_price(state, ticker, market.get("price"))

    # Borrow rate fetched once per company, only if we might need it
    _borrow_fetched = False
    _borrow_rate    = None

    for filing in new:
        try:
            details = edgar.fetch_form4_details(cik, filing["accession"], filing["primary_doc"])
        except edgar.RateLimited:
            # Stop the whole company here rather than grinding through filings
            # that will all fail. Nothing has been marked seen, so the next
            # cycle picks up exactly where this one stopped.
            print(f"  [form4] {ticker}: EDGAR rate-limited; deferring to next cycle")
            return
        if not details:
            # Do NOT mark seen. Marking before a successful parse means one
            # transient EDGAR failure (a 429 during a busy cycle is the common
            # case) silently discards the filing forever, because the next scan
            # treats it as already handled. Leave it unseen and retry next cycle.
            print(f"  [form4] {ticker}: could not parse {filing['accession']}, will retry")
            continue

        st.mark_seen(state, filing["accession"])

        cik_int      = int(cik)
        acc_nodash   = filing["accession"].replace("-", "")
        filing["link"] = (
            f"https://www.sec.gov/cgi-bin/browse-edgar"
            f"?action=getcompany&CIK={cik}&type=4&dateb=&owner=include&count=5"
        )

        # ── Buy pipeline ───────────────────────────────────────────────────────
        min_buy = _min_buy_for_cap(market.get("market_cap"))
        show_squeeze = _should_show_squeeze(market.get("market_cap"))

        # Record every buy in this filing to the ledger BEFORE scoring, so the
        # current transaction counts toward its own history and so sub-threshold
        # buys still accumulate. A ledger that only remembers what already
        # alerted can never detect a pattern of small repeated buys.
        accumulation.record_filing(state, cik, details, filing)

        stats = accumulation.summarise(
            accumulation.get_history(
                state, cik, details["owner_name"], config.ACCUM_WINDOW_DAYS
            ),
            current_price=market.get("price"),
        )

        # Cluster view over the same ledger: who ELSE has been buying here. Read
        # per person, so this insider's own repeat filings count once.
        cluster = accumulation.get_issuer_cluster(
            state, cik, config.CLUSTER_WINDOW_DAYS, market.get("price")
        )
        cluster_span = accumulation.cluster_span_days(cluster)

        buys = [t for t in details["transactions"] if t["code"] == "P" and t["acquired"]]

        # Lots that individually clear the floor keep their own card, exactly as
        # before. If none do, the filing is judged as a whole — that is the unit
        # the insider actually acted in, and it is the only way a habitual
        # small-lot buyer is ever visible.
        scoreable = [t for t in buys if (t.get("value") or 0) >= min_buy]
        aggregated = False
        if buys and not scoreable:
            agg = _aggregate_buys(buys)
            if (agg["value"] >= min_buy
                    or (stats.get("total_value") or 0) >= config.ACCUM_BYPASS_MIN_USD):
                scoreable  = [agg]
                aggregated = True

        for txn in scoreable:
            bypassed_floor = False
            if txn["value"] < min_buy:
                # Reached only via the cumulative bypass: an insider buying
                # steadily in amounts under the floor is precisely the pattern
                # the floor was hiding.
                bypassed_floor = True
                print(
                    f"    → Under floor (${txn['value']:,.0f} < ${min_buy:,.0f}) but "
                    f"cumulative ${stats['total_value']:,.0f} over "
                    f"{stats['buy_days']} days — scoring anyway"
                )
            if aggregated and txn.get("lot_count", 1) > 1:
                print(f"    → Aggregated {txn['lot_count']} lots in this filing "
                      f"into one ${txn['value']:,.0f} buy")

            score, factors = calc_insider_score(
                txn, details, market, stats, cluster, cluster_span
            )
            if score < config.MIN_SIGNIFICANCE_SCORE:
                print(
                    f"    → Skip buy (score {score}): {details['owner_name']} "
                    f"({details['role']}) ${txn['value']:,.0f}"
                )
                continue

            # Is this alert carried by accumulation, or does the buy stand alone?
            # Only accumulation-driven alerts are rate-limited — a large one-off
            # purchase must never be suppressed by a quiet period.
            #
            # Standing alone requires BOTH clearing the dollar floor and scoring
            # above the gate unaided. Checking only the score is not enough: a
            # $6 buy can reach 35 on role and 52-week-low alone, so a daily filer
            # would look "standalone" 250 times a year despite only ever being
            # scored because accumulation waived the floor for it.
            base_score, _ = calc_insider_score(txn, details, market)  # no history, no cluster
            if bypassed_floor or base_score < config.MIN_SIGNIFICANCE_SCORE:
                allowed, reason = accumulation.should_alert_accumulation(
                    state, cik, details["owner_name"], stats, txn["value"],
                    config.ACCUM_COOLDOWN_DAYS,
                    config.ACCUM_ESCALATION_MULT,
                    config.ACCUM_ESCALATION_SPIKE,
                )
                if not allowed:
                    print(
                        f"    → Suppress accumulation alert ({reason}): "
                        f"{details['owner_name']} ${txn['value']:,.0f}"
                    )
                    continue
                print(f"    → Accumulation alert ({reason}): {details['owner_name']}")
                accumulation.mark_accumulation_alerted(
                    state, cik, details["owner_name"], stats
                )

            if not _borrow_fetched:
                try:
                    _borrow_rate = get_borrow_rate(ticker)
                except Exception:
                    pass
                _borrow_fetched = True

            squeeze_score, squeeze_factors = calc_squeeze_score(market, _borrow_rate)
            # Everyone in the cluster other than the insider this alert is about.
            others = [c for c in cluster
                      if c["owner_key"] != accumulation.owner_key(details["owner_name"])]

            alert = InsiderBuyAlert(
                ticker          = ticker,
                company         = details["company"],
                filing          = filing,
                details         = details,
                txn             = txn,
                score           = score,
                sig_factors     = factors,
                market          = market,
                squeeze_score   = squeeze_score if (squeeze_score >= 30 and show_squeeze) else None,
                squeeze_factors = squeeze_factors if show_squeeze else [],
                borrow_rate     = _borrow_rate,
                is_cluster      = len(cluster) >= config.CLUSTER_MIN_INSIDERS,
                cluster_buys    = others,
                accum_stats     = stats,
                cluster_span    = cluster_span,
                # Read BEFORE record_flag() below, otherwise this very alert
                # would appear as its own prior history.
                prior_flag      = copy.deepcopy(performance.get_flag(state, ticker) or {}),
            )

            print(
                f"    → Buy (score {score}): {details['owner_name']} "
                f"({details['role']}) ${txn['value']:,.0f}"
            )
            alert.post()

            # Record the price at the moment of the call. Done after post() so a
            # failed post does not leave a flag with no alert behind it.
            kind = ("cluster" if alert.is_cluster
                    else "accumulation" if alert.is_accumulating()
                    else "insider_buy")
            first = performance.record_flag(
                state, ticker, market.get("price"), score, kind,
                insider=details["owner_name"], company=details["company"],
            )
            if first:
                px = market.get("price")
                print(f"    → First flag for {ticker}"
                      + (f" at ${px:.2f}" if px else " (price unavailable)"))
            time.sleep(1)

            # SINSI × TINA bridge: check if this ticker is also held institutionally
            try:
                institutions = tina_bridge.get_institutional_holdings(ticker)
                if institutions:
                    key = f"confluence:{filing['accession']}"
                    if not st.is_seen(state, key):
                        st.mark_seen(state, key)
                        print(
                            f"    → Confluence: {ticker} held by "
                            f"{len(institutions)} TINA fund(s)"
                        )
                        discord_bot.post_confluence(
                            ticker=ticker,
                            company=details["company"],
                            filing=filing,
                            details=details,
                            txn=txn,
                            score=score,
                            institutions=institutions,
                        )
                        time.sleep(1)
            except Exception as e:
                print(f"    [bridge] Confluence check failed: {e}")

            st.add_cluster_buy(state, cik, {
                "owner_name": details["owner_name"],
                "role":       details["role"],
                "value":      txn["value"],
                "date":       filing["filed"],
                "accession":  filing["accession"],
            })

        # ── Sell pipeline ───────────────────────────────────────────────────────
        # classify_dispositions() handles: drop F/G/U/D, keep only S, detect
        # exercise-and-dump pairs, pre-compute pct_sold.
        for txn in classify_dispositions(details["transactions"]):
            if txn["value"] < min_buy:
                continue

            score, factors = calc_insider_sell_score(txn, details, market)
            if score < config.MIN_SELL_SCORE:
                print(
                    f"    → Skip sell (score {score}): {details['owner_name']} "
                    f"({details['role']}) ${txn['value']:,.0f}"
                )
                continue

            print(
                f"    → Sell (score {score}): {details['owner_name']} "
                f"({details['role']}) ${txn['value']:,.0f}"
            )
            discord_bot.post_insider_sell(
                ticker      = ticker,
                filing      = filing,
                details     = details,
                txn         = txn,
                market      = market,
                score       = score,
                sig_factors = factors,
            )
            time.sleep(1)

            st.add_cluster_sell(state, cik, {
                "owner_name": details["owner_name"],
                "role":       details["role"],
                "value":      txn["value"],
                "date":       filing["filed"],
                "accession":  filing["accession"],
            })

    _check_cluster(ticker, cik, state)
    _check_sell_cluster(ticker, cik, state)

    # Backfill last: live filings have already claimed the request budget they
    # need, so a slow bulk fetch can no longer rate-limit them out.
    _seed_history(ticker, cik, state, seed_budget)


def _seed_history(
    ticker: str, cik: str, state: dict, seed_budget: list[int] | None
) -> None:
    """
    One-time deep backfill of a company's insider buy history.

    The live scan only looks back LOOKBACK_DAYS (7), so without this every
    insider at a newly watched ticker looks like a first-time buyer for the next
    six months and the accumulation dimension can never fire.

    Always runs AFTER the cycle's new filings have been processed. An earlier
    version skipped seeding whenever new filings existed, which quietly starved
    the exact companies this feature targets: a daily filer like RCG always has
    new filings, so it would have stayed unseeded forever.
    """
    if accumulation.is_seeded(state, cik):
        return
    if seed_budget is not None and seed_budget[0] <= 0:
        return

    print(f"  [form4] {ticker}: seeding insider history ({config.ACCUM_SEED_DAYS}d)…")
    n = accumulation.seed_company(state, cik, config.ACCUM_SEED_DAYS)
    print(f"  [form4] {ticker}: seeded {n} historical buy(s)")
    if seed_budget is not None:
        seed_budget[0] -= 1


def _check_cluster(ticker: str, cik: str, state: dict) -> None:
    """
    Standalone cluster-buy alert.

    Now driven by the per-insider ledger rather than the old post-alert list,
    which fixes two defects at once:

      * It counted list entries, so one insider filing twice looked like two
        insiders. Members are now distinct people.
      * Entries were only appended after a buy had already alerted, so a cluster
        made of individually-unremarkable buys — the most interesting kind —
        could never form.
    """
    cluster = accumulation.get_issuer_cluster(state, cik, config.CLUSTER_WINDOW_DAYS)

    if len(cluster) < config.CLUSTER_MIN_INSIDERS:
        return

    total = sum(c["value"] for c in cluster)
    if total < config.CLUSTER_MIN_TOTAL_USD:
        return

    # Identity of the cluster is its membership, so the alert re-fires when a
    # new insider joins but not merely because an existing member bought again.
    cid = st.cluster_id(sorted(c["owner_key"] for c in cluster))
    if st.is_cluster_alerted(state, cid):
        return

    print(f"  [form4] Cluster buy detected: {ticker} "
          f"({len(cluster)} distinct insiders, ${total:,.0f})")
    edgar_url = (
        f"https://www.sec.gov/cgi-bin/browse-edgar"
        f"?action=getcompany&CIK={cik}&type=4&dateb=&owner=include&count=10"
    )
    window = [
        {"owner_name": c["name"], "role": c["role"], "value": c["value"],
         "date": c["last"], "accession": ""}
        for c in cluster
    ]
    discord_bot.post_cluster_buy(ticker, ticker, window, edgar_url)
    st.mark_cluster_alerted(state, cid)
    # Persist immediately: a restart before the end of the cycle would
    # otherwise lose this and re-post the same cluster next start.
    st.checkpoint(state)
    time.sleep(1)


def _check_sell_cluster(ticker: str, cik: str, state: dict) -> None:
    window = st.get_sell_cluster_window(state, cik, config.CLUSTER_WINDOW_DAYS)

    if len(window) < config.CLUSTER_MIN_INSIDERS:
        return

    total = sum(s["value"] for s in window)
    if total < config.CLUSTER_MIN_TOTAL_USD:
        return

    cid = st.cluster_id([s["accession"] for s in window])
    if st.is_sell_cluster_alerted(state, cid):
        return

    print(f"  [form4] Cluster sell detected: {ticker} ({len(window)} insiders)")
    edgar_url = (
        f"https://www.sec.gov/cgi-bin/browse-edgar"
        f"?action=getcompany&CIK={cik}&type=4&dateb=&owner=include&count=10"
    )
    discord_bot.post_cluster_sell(ticker, window[0].get("company", ticker), window, edgar_url)
    st.mark_sell_cluster_alerted(state, cid)
    # Persist immediately: a restart before the end of the cycle would
    # otherwise lose this and re-post the same cluster next start.
    st.checkpoint(state)
    time.sleep(1)
