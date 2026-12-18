"""
Discovery scanner — finds small-cap insider buys across ALL companies on EDGAR.

Unlike the watchlist scanner, this monitors the entire EDGAR Form 4 feed and
filters by your screening criteria. Designed to surface companies you didn't
know to watch — where nobody else is looking.

Filter pipeline (cheapest checks first to minimise API calls):
  1. General EDGAR feed   (1 request)           → up to 40 recent Form 4s
  2. Skip seen accessions (0 requests)          → only process new filings
  3. Fetch + parse XML    (1 req per new filing) → filter by code, role, value
  4. Fetch Finviz         (1 req per survivor)   → apply cap/float/price filters
  5. Post to Discord      (only if all pass)

In practice step 3 kills most filings (grants, exercises, tiny buys), so
Finviz is called very rarely — roughly 1–3 times per hour on a busy filing day.
"""

import copy
import json
import time
from pathlib import Path

import config
import state as st
from alerts import InsiderBuyAlert
from data import accumulation, edgar, performance
from data.market import calc_squeeze_score, get_borrow_rate, get_market_data
from data.score import calc_insider_score, share_basis_is_consistent

FILTERS_FILE    = Path("filters.json")
DAILY_LOG_FILE  = Path("daily_log.json")

# Officer title keywords that count as "exec" role
_EXEC_KEYWORDS = {
    "chief executive", "ceo",
    "chief financial", "cfo",
    "chief operating", "coo",
    "chief technology", "cto",
    "chief revenue", "cro",
    "president",
    "principal executive",
    "principal financial",
}

EDGAR_GENERAL_FEED = (
    "https://www.sec.gov/cgi-bin/browse-edgar"
    "?action=getcurrent&type=4&dateb=&owner=include&count=100&output=atom"
)


# ── Daily log ──────────────────────────────────────────────────────────────────

def _today() -> str:
    from datetime import date
    return date.today().isoformat()


def _load_daily_log() -> dict:
    if DAILY_LOG_FILE.exists():
        data = json.loads(DAILY_LOG_FILE.read_text())
        if data.get("date") == _today():
            return data
    fresh = {"date": _today(), "discoveries": [], "near_misses": [], "summary_posted": False}
    DAILY_LOG_FILE.write_text(json.dumps(fresh, indent=2))
    return fresh


def _append_daily(kind: str, entry: dict) -> None:
    log = _load_daily_log()
    log[kind].append(entry)
    DAILY_LOG_FILE.write_text(json.dumps(log, indent=2))


def mark_summary_posted() -> None:
    log = _load_daily_log()
    log["summary_posted"] = True
    DAILY_LOG_FILE.write_text(json.dumps(log, indent=2))


def get_daily_log() -> dict:
    return _load_daily_log()


# ── Filter loading ─────────────────────────────────────────────────────────────

def load_filters() -> dict:
    if FILTERS_FILE.exists():
        return json.loads(FILTERS_FILE.read_text())
    return _default_filters()


def _default_filters() -> dict:
    return {
        "enabled":       True,
        "min_score":     30,
        "market_cap":    {"min": 10_000_000, "max": 500_000_000},
        "float":         {"max": 50_000_000},
        "price":         {"min": 1.0, "max": 50.0},
        "min_buy_value": 25_000,
        "roles":         "exec",
    }


# ── Role check ─────────────────────────────────────────────────────────────────

def _is_qualifying_role(details: dict, role_filter: str) -> bool:
    if role_filter == "all":
        return True
    title = (details.get("role") or "").lower()
    return any(kw in title for kw in _EXEC_KEYWORDS)


# ── Market data filter ─────────────────────────────────────────────────────────

def _passes_market_filters(ticker: str, filters: dict) -> tuple[bool, dict]:
    """
    Fetch Finviz data and apply cap/float/price filters.
    Returns (passes, market_data). Only called after EDGAR pre-filter passes.
    """
    market = get_market_data(ticker)
    if not market:
        return False, {}

    cap_cfg   = filters.get("market_cap", {})
    float_cfg = filters.get("float", {})
    price_cfg = filters.get("price", {})

    market_cap = market.get("market_cap")
    float_sh   = market.get("float_shares")
    price      = market.get("price")

    if market_cap is not None:
        if "min" in cap_cfg and market_cap < cap_cfg["min"]:
            return False, market
        if "max" in cap_cfg and market_cap > cap_cfg["max"]:
            return False, market
    if float_sh is not None:
        if "max" in float_cfg and float_sh > float_cfg["max"]:
            return False, market
    if price is not None:
        if "min" in price_cfg and price < price_cfg["min"]:
            return False, market
        if "max" in price_cfg and price > price_cfg["max"]:
            return False, market

    return True, market


# ── Price action check ────────────────────────────────────────────────────────

def _check_price_action(market: dict) -> tuple[list[str], bool]:
    """Thin wrapper around market.price_action_summary used as a gate."""
    from data.market import price_action_summary
    return price_action_summary(market)


# ── EDGAR feed fetch ───────────────────────────────────────────────────────────

def _fetch_feed() -> list[dict]:
    """Parse the general Form 4 Atom feed into a list of {accession, title} dicts."""
    import requests
    resp = requests.get(
        EDGAR_GENERAL_FEED,
        headers=edgar.HEADERS,
        timeout=15,
    )
    resp.raise_for_status()
    text = resp.text

    entries = []
    seen: set[str] = set()
    for block in text.split("<entry>")[1:]:
        end   = block.find("</entry>")
        block = block[:end]

        title = _between(block, "<title>", "</title>") or ""
        # Each filing appears twice: once as (Reporting) and once as (Issuer).
        # We only want the Issuer entry — the company whose stock was traded.
        # Check title BEFORE adding accession to seen, otherwise the Issuer
        # entry gets blocked by the Reporting entry which appears first.
        if "(Reporting)" in title:
            continue

        accession = _between(block, "accession-number=", "<")
        if not accession or accession in seen:
            continue
        seen.add(accession)

        company = title.removeprefix("4 - ").split("(")[0].strip()
        link    = _between(block, 'href="', '"') or ""

        # Extract CIK from the archive URL
        cik = ""
        if "/data/" in link:
            parts = link.split("/data/")
            if len(parts) > 1:
                cik = parts[1].split("/")[0]

        entries.append({
            "accession": accession,
            "company":   company,
            "cik":       cik,
            "link":      link,
        })

    return entries


def _between(text: str, start: str, end: str) -> str | None:
    i = text.find(start)
    if i == -1:
        return None
    i += len(start)
    j = text.find(end, i)
    if j == -1:
        return None
    return text[i:j].strip()


# ── Main scan ──────────────────────────────────────────────────────────────────

def run(state: dict) -> None:
    filters = load_filters()
    if not filters.get("enabled", True):
        return

    try:
        feed = _fetch_feed()
    except Exception as e:
        print(f"  [discovery] Feed fetch failed: {e}")
        return

    new = [f for f in feed if not st.is_seen(state, f["accession"])]
    print(f"  [discovery] Feed: {len(feed)} entries, {len(new)} new")

    # Backfill budget for this cycle, shared across all candidates — see
    # config.ACCUM_SEED_PER_CYCLE. Discovery sees the whole EDGAR feed, so an
    # unbudgeted backfill here is the fastest way to earn an HTTP 429.
    seed_budget = config.ACCUM_SEED_PER_CYCLE

    for entry in new:
        cik = entry["cik"]
        if not cik:
            st.mark_seen(state, entry["accession"])
            continue

        # ── Stage 1: fetch + parse XML ─────────────────────────────────────
        # Nothing is marked seen until the filing has actually been read. Marking
        # first means a single EDGAR 429 silently discards the filing forever,
        # because the next cycle treats it as already handled.
        try:
            filings = edgar.fetch_recent_form4s(cik, lookback_days=3)
        except edgar.RateLimited:
            print("  [discovery] EDGAR rate-limited; pausing feed until next cycle")
            return
        except Exception:
            continue

        filing = next((f for f in filings if f["accession"] == entry["accession"]), None)
        if not filing:
            # Filing too old or wrong type — genuinely nothing to come back for.
            st.mark_seen(state, entry["accession"])
            continue

        try:
            details = edgar.fetch_form4_details(cik, filing["accession"], filing["primary_doc"])
        except edgar.RateLimited:
            print("  [discovery] EDGAR rate-limited; pausing feed until next cycle")
            return
        except Exception:
            continue

        if not details:
            st.mark_seen(state, entry["accession"])
            continue

        st.mark_seen(state, entry["accession"])

        ticker = details.get("ticker") or ""
        if not ticker:
            continue

        # Filter: role
        if not _is_qualifying_role(details, filters.get("roles", "exec")):
            print(f"  [discovery] {ticker} — skipped (role: {details.get('role', '?')})")
            continue

        # Record to the ledger before filtering. Discovery is the only path that
        # sees stocks outside the watchlist, so if it drops small buys silently
        # they never accumulate and no repeat pattern can ever emerge for them.
        accumulation.record_filing(state, cik, details, filing)

        min_buy_value = filters.get("min_buy_value", config.MIN_BUY_VALUE_USD)

        # Filter: at least one qualifying transaction (absolute floor only)
        qualifying_txns = [
            t for t in details["transactions"]
            if t["code"] == "P"
            and t["acquired"]
            and t["value"] >= min_buy_value
        ]

        # Cumulative bypass — same reasoning as the watchlist scanner: an insider
        # buying steadily below the floor is the pattern the floor was hiding.
        # Checked against the ledger we already have, so it costs no extra call.
        bypassed_floor = False
        if not qualifying_txns:
            prior = accumulation.summarise(
                accumulation.get_history(
                    state, cik, details["owner_name"], config.ACCUM_WINDOW_DAYS
                )
            )
            if (
                prior.get("buy_days", 0) >= config.ACCUM_MIN_BUY_DAYS
                and prior.get("total_value", 0) >= config.ACCUM_BYPASS_MIN_USD
            ):
                qualifying_txns = [
                    t for t in details["transactions"]
                    if t["code"] == "P" and t["acquired"] and (t["value"] or 0) > 0
                ]
                if qualifying_txns:
                    bypassed_floor = True
                    print(
                        f"  [discovery] {ticker} — under floor but cumulative "
                        f"${prior['total_value']:,.0f} over {prior['buy_days']} "
                        f"buy days; continuing"
                    )

        if not qualifying_txns:
            codes = [t["code"] for t in details["transactions"]]
            print(f"  [discovery] {ticker} — skipped (no qualifying buy, codes: {codes})")
            continue

        # ── Stage 2: Finviz market filter ─────────────────────────────────
        try:
            passes, market = _passes_market_filters(ticker, filters)
        except Exception:
            continue

        best_txn = max(qualifying_txns, key=lambda t: t["value"])

        # Share-basis check: for ADR issuers the Form 4 counts ordinary shares
        # while Finviz reports ADS terms, so the cap/float screens above were
        # applied to figures that do not describe the same security. Rather than
        # silently include or exclude on bad numbers, drop the candidate — the
        # whole point of discovery is a size-filtered universe.
        if not share_basis_is_consistent(best_txn, market):
            print(f"  [discovery] {ticker} — skipped (share basis disagrees with "
                  f"market data, likely ADR/ordinary shares)")
            continue

        if not passes:
            cap   = market.get("market_cap")
            flt   = market.get("float_shares")
            price = market.get("price")
            cap_str   = f"${cap/1e6:.0f}M"   if cap   else "?"
            flt_str   = f"{flt/1e6:.0f}M sh" if flt   else "?"
            price_str = f"${price:.2f}"       if price else "?"
            print(f"  [discovery] {ticker} — skipped (market: cap={cap_str} float={flt_str} price={price_str})")

        # Director buy special case: flag even if exec filter would block it,
        # when the company is a micro-cap with meaningful short interest.
        is_director_special = False
        if not passes and details.get("is_director") and not details.get("is_officer"):
            cap   = market.get("market_cap")
            short = market.get("short_pct_float")
            if (
                cap is not None and cap <= config.DIRECTOR_BUY_MAX_CAP
                and short is not None and short >= config.DIRECTOR_BUY_MIN_SHORT
            ):
                passes = True
                is_director_special = True

        # ── Large-cap lane ─────────────────────────────────────────────────
        # The screen above is deliberately small-cap only, which left mega-cap
        # insider clusters with no path to an alert from either scanner. This
        # runs only on names that screen has just rejected, and gates them far
        # harder: at this size a lone six-figure buy is noise, so it takes a
        # real multi-insider cluster or a large buy from someone senior.
        is_largecap_lane = False
        if not passes and config.LARGECAP_LANE_ENABLED:
            lc_cap = market.get("market_cap")
            if lc_cap is not None and lc_cap >= config.LARGECAP_LANE_MIN_CAP:
                # Seed before asking about a cluster. The backfill below only
                # runs once the small-cap screen has passed, so a large cap has
                # no ledger history at all and no cluster could ever form for
                # it — which is why Pfizer's three buyers never registered as a
                # group even though one of the three filings was processed.
                if not accumulation.is_seeded(state, cik) and seed_budget > 0:
                    n = accumulation.seed_company(
                        state, cik, config.ACCUM_SEED_DAYS, max_filings=120
                    )
                    seed_budget -= 1
                    if n:
                        print(f"  [discovery] {ticker} — large-cap lane seeded {n} buy(s)")

                lc_cluster = accumulation.get_issuer_cluster(
                    state, cik, config.CLUSTER_WINDOW_DAYS, market.get("price")
                )
                lc_total = sum(c["value"] for c in lc_cluster)
                lc_is_cluster = (
                    len(lc_cluster) >= config.CLUSTER_MIN_INSIDERS
                    and lc_total >= config.LARGECAP_CLUSTER_MIN_USD
                )
                lc_is_exec = (
                    _is_qualifying_role(details, "exec")
                    and best_txn["value"] >= config.LARGECAP_EXEC_MIN_USD
                )
                if lc_is_cluster or lc_is_exec:
                    passes = is_largecap_lane = True
                    why = (f"{len(lc_cluster)} insiders, ${lc_total:,.0f}"
                           if lc_is_cluster
                           else f"{details.get('role', '?')} bought "
                                f"${best_txn['value']:,.0f}")
                    print(f"  [discovery] {ticker} — large-cap lane ({why})")

        if not passes:
            continue

        # ── Insider history ────────────────────────────────────────────────
        # Backfilled here rather than earlier in the pipeline: by this point the
        # filing has already survived the role and market-cap filters, so only a
        # handful of companies per cycle reach it. Seeding every entry in the
        # raw EDGAR feed would cost hundreds of requests an hour for nothing.
        if not accumulation.is_seeded(state, cik) and seed_budget > 0:
            n = accumulation.seed_company(
                state, cik, config.ACCUM_SEED_DAYS, max_filings=120
            )
            seed_budget -= 1
            if n:
                print(f"  [discovery] {ticker} — seeded {n} historical buy(s)")

        stats = accumulation.summarise(
            accumulation.get_history(
                state, cik, details["owner_name"], config.ACCUM_WINDOW_DAYS
            ),
            current_price=market.get("price"),
        )

        # Cluster view over the same ledger — distinct people, not filings.
        cluster = accumulation.get_issuer_cluster(
            state, cik, config.CLUSTER_WINDOW_DAYS, market.get("price")
        )
        cluster_span = accumulation.cluster_span_days(cluster)

        # ── Significance score ─────────────────────────────────────────────
        score, sig_factors = calc_insider_score(
            best_txn, details, market, stats, cluster, cluster_span
        )
        min_score = filters.get("min_score", config.MIN_SIGNIFICANCE_SCORE)

        # Rate-limit only alerts that exist *because of* accumulation. A buy
        # that clears the gate on its own merits is never suppressed. Standing
        # alone means clearing BOTH the dollar floor and the score gate unaided —
        # see the matching note in scanners/form4.py.
        base_score, _ = calc_insider_score(best_txn, details, market)
        if score >= min_score and (bypassed_floor or base_score < min_score):
            allowed, reason = accumulation.should_alert_accumulation(
                state, cik, details["owner_name"], stats, best_txn["value"],
                config.ACCUM_COOLDOWN_DAYS,
                config.ACCUM_ESCALATION_MULT,
                config.ACCUM_ESCALATION_SPIKE,
            )
            if not allowed:
                print(f"  [discovery] {ticker} — accumulation suppressed ({reason})")
                continue
            print(f"  [discovery] {ticker} — accumulation alert ({reason})")
            accumulation.mark_accumulation_alerted(
                state, cik, details["owner_name"], stats
            )

        if score < min_score and not is_director_special and not is_largecap_lane:
            print(f"  [discovery] {ticker} — near miss (score {score} < {min_score}, role: {details.get('role', '?')}, buy: ${best_txn['value']:,.0f})")
            _append_daily("near_misses", {
                "ticker":  ticker,
                "company": details["company"],
                "role":    details.get("role", "?"),
                "buy":     best_txn["value"],
                "score":   score,
                "link":    entry["link"],
            })
            import discord_bot as db
            try:
                db.post_near_miss(ticker, entry, details, best_txn, market, score, min_score, sig_factors)
            except Exception as e:
                print(f"  [discovery] near miss post failed: {e}")
            continue

        # Enrich with squeeze context (market data already fetched, no extra API call)
        borrow_rate = None
        try:
            borrow_rate = get_borrow_rate(ticker)
        except Exception:
            pass

        squeeze_score, squeeze_factors = calc_squeeze_score(market, borrow_rate)

        print(
            f"  [discovery] {'🏛️' if is_largecap_lane else '🎯' if is_director_special else '✓'} {ticker} — "
            f"score {score} · {details['role']} bought ${best_txn['value']:,.0f}"
        )
        _append_daily("discoveries", {
            "ticker":  ticker,
            "company": details["company"],
            "role":    details.get("role", "?"),
            "buy":     best_txn["value"],
            "score":   score,
            "link":    entry["link"],
        })

        alert = InsiderBuyAlert(
            ticker       = ticker,
            company      = details["company"],
            filing       = {
                "accession": entry["accession"],
                "filed":     entry.get("filed", "?"),
                "link":      entry["link"],
            },
            details      = details,
            txn          = best_txn,
            score        = score,
            sig_factors  = sig_factors,
            market       = market,
            # A short squeeze is not a live mechanism at mega-cap size, so the
            # lane that exists to surface those names does not carry the field.
            squeeze_score   = (squeeze_score if squeeze_score >= 30
                               and not is_largecap_lane else None),
            squeeze_factors = squeeze_factors,
            borrow_rate     = borrow_rate,
            accum_stats     = stats,
            is_cluster      = len(cluster) >= config.CLUSTER_MIN_INSIDERS,
            cluster_buys    = [c for c in cluster
                               if c["owner_key"] != accumulation.owner_key(details["owner_name"])],
            cluster_span    = cluster_span,
            is_director_special = is_director_special,
            is_discovery        = True,
            prior_flag          = copy.deepcopy(performance.get_flag(state, ticker) or {}),
        )
        # post() gates, sends and records the flag as one operation.
        if alert.post():
            if alert.was_first_flag:
                px = market.get("price")
                print(f"  [discovery] First flag for {ticker}"
                      + (f" at ${px:.2f}" if px else " (price unavailable)"))
            time.sleep(1)
