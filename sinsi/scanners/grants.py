"""USASpending.gov federal award scanner — contracts and grants.

Polls the public USASpending API for new federal awards, resolves each recipient
to a listed company, and scores the award by how much it matters to that company.
No API key required — public data, generous rate limits.

Pipeline:
  1. Query USASpending for recent awards above the dollar floor.
  2. Resolve each recipient to a ticker (data/recipient.py). Unresolved means
     untradeable — national labs, universities, nonprofits — and is dropped.
  3. Fetch market data for surviving tickers only, so Finviz is called a handful
     of times per cycle rather than once per award.
  4. Score (data/grant_score.py) and post above the gate.

Step 2 is doing most of the work. Measured on a live 30-day pull of 500 awards:
301 distinct recipients, of which 20 were publicly traded. The scanner used to
post all 301.
"""

import time
from datetime import datetime, timedelta, timezone

import requests

import config
import discord_bot
import state as st
import tina_bridge
from data import performance, recipient
from data.grant_score import calc_grant_score, is_facility_operation
from data.market import get_market_data

_API_URL = "https://api.usaspending.gov/api/v2/search/spending_by_award/"

_SEEN_CAP = 2_000  # max entries kept in state to avoid bloat

# USASpending requires each request to contain types from ONE group only
_CONTRACT_TYPES = ["A", "B", "C", "D"]
_GRANT_TYPES    = ["02", "03", "04", "05", "F001", "F002"]

_FIELDS = [
    "Award ID", "Recipient Name", "Award Amount",
    "Awarding Agency", "Awarding Sub Agency",
    "Award Type", "Description", "Start Date",
    "generated_internal_id",
    # Added for scoring. Each one corrects a way the headline Award Amount
    # misleads: End Date lets it be annualised, Total Outlays shows how much is
    # genuinely being spent, Contract Award Type identifies unexercised
    # ceilings, and PSC/NAICS say what is actually being bought.
    "End Date", "Total Outlays", "Contract Award Type", "PSC", "NAICS",
    # Shown on the card rather than scored: who is paying (which can differ from
    # who awarded it) and a link to the recipient's full federal history.
    "Funding Agency", "recipient_id",
]


def _query(start_date: str, end_date: str, type_codes: list[str], page: int = 1,
           lower: float | None = None, upper: float | None = None) -> list[dict]:
    amounts: dict = {"lower_bound": lower if lower is not None else config.GRANT_MIN_AWARD_USD}
    if upper is not None:
        amounts["upper_bound"] = upper
    period: dict = {"start_date": start_date, "end_date": end_date}
    if config.GRANT_SIGNED_ONLY:
        period["date_type"] = "date_signed"
    payload = {
        "filters": {
            "time_period": [period],
            "award_type_codes": type_codes,
            "award_amounts": [amounts],
        },
        "fields": _FIELDS,
        "sort": "Award Amount",
        "order": "desc",
        "limit": 100,
        "page": page,
    }
    resp = requests.post(_API_URL, json=payload, timeout=30)
    resp.raise_for_status()
    return resp.json().get("results", [])


def _watchlist_tickers() -> set[str]:
    """
    Tickers on SINSI's watchlist.

    The previous version iterated watchlist.json's ticker list and called
    .lower() on each element — but those elements are dicts, so it raised
    AttributeError on every run, was swallowed by a bare except, and returned an
    empty set. The "⭐ WATCHLIST HIT" badge could therefore never appear.
    """
    try:
        import json
        from pathlib import Path
        data = json.loads(Path("watchlist.json").read_text())
        entries = data if isinstance(data, list) else data.get("tickers", [])
        out = set()
        for e in entries:
            t = e.get("ticker") if isinstance(e, dict) else e
            if t:
                out.add(str(t).upper())
        return out
    except Exception as e:
        print(f"  [grants] Could not read watchlist: {e}")
        return set()


def _fetch_awards() -> list[dict]:
    """
    Pull recent awards across every size band.

    Banding matters more than it looks. A single amount-sorted query returns the
    biggest awards first, which are overwhelmingly mega-cap primes and lab
    operators; the small awards that are transformative for small companies sit
    far below any reasonable page limit and were never fetched at all.
    """
    end   = datetime.now(timezone.utc).date()
    start = end - timedelta(days=config.GRANT_LOOKBACK_DAYS)

    results: list[dict] = []
    seen_ids: set[str] = set()

    for label, types in (("contracts", _CONTRACT_TYPES), ("grants", _GRANT_TYPES)):
        for lower, upper in config.GRANT_BANDS:
            for page in range(1, config.GRANT_PAGES + 1):
                try:
                    batch = _query(start.isoformat(), end.isoformat(), types,
                                   page, lower, upper)
                except Exception as e:
                    print(f"  [grants] {label} band {lower:,.0f}+ p{page} failed: {e}")
                    break
                for r in batch:
                    aid = r.get("Award ID")
                    if aid and aid not in seen_ids:
                        seen_ids.add(aid)
                        results.append(r)
                time.sleep(0.3)
                if len(batch) < 100:
                    break
    return results


def run(state: dict) -> None:
    seen: list[str] = state.setdefault("grants_seen", [])
    seen_set = set(seen)

    results = _fetch_awards()
    if not results:
        print("  [grants] No awards returned")
        return

    new_awards = [r for r in results if r.get("Award ID") and r["Award ID"] not in seen_set]
    if not new_awards:
        print(f"  [grants] {len(results)} awards scanned, none new")
        return

    # First run: seed silently so we don't flood Discord with the whole backlog.
    if not seen_set:
        for r in results:
            if r.get("Award ID"):
                seen.append(r["Award ID"])
        print(f"  [grants] First run — seeded {len(seen)} existing awards, "
              f"will alert on new ones next cycle")
        return

    # ── Resolve recipients to listed companies ────────────────────────────────
    # Done before any market-data call: this is the filter that decides what is
    # tradeable, and it costs nothing but a local index lookup.
    resolved = recipient.resolve_many([r.get("Recipient Name") or "" for r in new_awards])

    tradeable, dropped, mo_dropped, stale = [], 0, 0, 0
    for award in new_awards:
        name = award.get("Recipient Name") or ""
        hit  = resolved.get(name)
        # Drop amendments to long-running contracts. These dominate the feed —
        # only ~4% of awards USASpending returns have actually just begun — and
        # a 2018 contract resurfacing now is not news. Genuinely transformative
        # modifications survive via _survives_age_cut().
        if hit and _is_stale(award) and not _survives_age_cut(award, hit[0]):
            stale += 1
            continue
        # PSC "M" is operation of a government-owned site. The recipient may be
        # a real listed company, but the award is that site's operating budget,
        # not company revenue — scoring it against market cap is meaningless.
        # This catches M&O contracts by what was bought rather than by name.
        if hit and is_facility_operation(award):
            mo_dropped += 1
            continue
        if hit:
            award["_ticker"], award["_confidence"] = hit
            tradeable.append(award)
        elif config.GRANT_PUBLIC_ONLY:
            dropped += 1
        else:
            award["_ticker"], award["_confidence"] = None, "none"
            tradeable.append(award)

    print(f"  [grants] {len(new_awards)} new awards · {len(tradeable)} to listed "
          f"companies · {dropped} untradeable (labs/universities/private)"
          + (f" · {mo_dropped} facility-operation (M&O)" if mo_dropped else "")
          + (f" · {stale} stale (old contract amendments)" if stale else ""))

    if not tradeable:
        for r in new_awards:
            seen.append(r["Award ID"])
        _trim(state, seen)
        return

    wl_tickers    = _watchlist_tickers()
    market_cache: dict[str, dict] = {}

    # Keep only the strongest award per company this cycle. A big contractor can
    # win a dozen separate awards in one window, and posting each as its own card
    # buries the one small-cap award that actually matters.
    best_by_ticker: dict[str, dict] = {}
    passthrough: list[dict] = []
    for award in tradeable:
        tk = award.get("_ticker")
        if not tk:
            passthrough.append(award)
            continue
        prev = best_by_ticker.get(tk)
        # Ranked on annualised value, not headline dollars: a $2B award running
        # to 2050 is worth less per year than a $300M three-year contract, and
        # the headline figure would have picked the wrong one.
        if prev is None or _rank(award) > _rank(prev):
            best_by_ticker[tk] = award

    superseded = len(tradeable) - len(best_by_ticker) - len(passthrough)
    if superseded > 0:
        print(f"  [grants] {superseded} smaller award(s) superseded by a larger one "
              f"at the same company")
    # Mark the superseded ones seen so they do not resurface next cycle.
    kept_ids = {a.get("Award ID") for a in list(best_by_ticker.values()) + passthrough}
    for award in tradeable:
        aid = award.get("Award ID")
        if aid and aid not in kept_ids:
            seen.append(aid)
            seen_set.add(aid)

    # Best-first, so the market-data budget is spent on the awards most likely
    # to matter rather than on whatever the API happened to return first.
    ordered = sorted(list(best_by_ticker.values()) + passthrough, key=_rank, reverse=True)
    lookups_left = config.GRANT_MARKET_LOOKUPS

    for award in ordered:
        award_id = award.get("Award ID", "")
        ticker   = award.get("_ticker")

        market = {}
        if ticker:
            if ticker not in market_cache:
                if lookups_left <= 0:
                    print(f"    → Market-data budget spent; deferring {ticker} "
                          f"to next cycle")
                    continue  # leave unseen so it is retried
                try:
                    market_cache[ticker] = get_market_data(ticker)
                except Exception:
                    market_cache[ticker] = {}
                lookups_left -= 1
                time.sleep(1.1)  # Finviz courtesy delay
            market = market_cache[ticker]

        ctx = {
            "confidence":      award.get("_confidence"),
            "on_watchlist":    bool(ticker and ticker in wl_tickers),
            # SINSI already flagged insider buying here — federal money arriving
            # where insiders were accumulating is the combination worth catching.
            "insider_flagged": bool(ticker and performance.is_flagged(state, ticker)),
        }
        try:
            ctx["institutions"] = len(tina_bridge.get_institutional_holdings(ticker)) if ticker else 0
        except Exception:
            ctx["institutions"] = 0

        # Full detail is fetched only for awards worth scoring seriously — one
        # extra request each, and it carries competition data that materially
        # changes the read on an award.
        try:
            from data import award_detail
            ctx["detail"] = award_detail.fetch(award.get("generated_internal_id"))
        except Exception:
            ctx["detail"] = {}
        award["_detail"] = ctx["detail"]

        score, factors = calc_grant_score(award, market, ctx)

        gate = (config.GRANT_MIN_SCORE_LEAD
                if award.get("_confidence") == "lead"
                else config.GRANT_MIN_SCORE)
        if score < gate:
            print(f"    → Skip (score {score} < {gate}): {ticker or '?'} "
                  f"{award.get('Recipient Name')} ${award.get('Award Amount', 0):,.0f}")
            seen.append(award_id)
            seen_set.add(award_id)
            continue

        allowed, reason = _cooldown_ok(state, ticker, score)
        if not allowed:
            print(f"    → Suppress {ticker} ({reason})")
            seen.append(award_id)
            seen_set.add(award_id)
            continue

        print(f"    → Award (score {score}): {ticker} "
              f"${award.get('Award Amount', 0):,.0f} {award.get('Recipient Name')}")
        try:
            discord_bot.post_grant_alert(
                award,
                on_watchlist = ctx["on_watchlist"],
                ticker       = ticker,
                score        = score,
                factors      = factors,
                market       = market,
                confidence   = ctx["confidence"],
                detail       = ctx.get("detail") or {},
            )
            seen.append(award_id)
            seen_set.add(award_id)
            _mark_alerted(state, ticker, score)

            if ticker:
                performance.record_flag(
                    state, ticker, market.get("price"), score, "grant",
                    insider="", company=award.get("Recipient Name") or ticker,
                )
            time.sleep(0.5)
        except Exception as e:
            print(f"  [grants] Failed to post {award_id}: {e}")

    _trim(state, seen)


def _is_stale(award: dict) -> bool:
    """Was the underlying contract signed longer ago than we care about?"""
    from datetime import date
    s = award.get("Start Date")
    if not s:
        return False   # unknown age — judge it on its merits rather than drop it
    try:
        return (date.today() - date.fromisoformat(s)).days > config.GRANT_MAX_CONTRACT_AGE_DAYS
    except (ValueError, TypeError):
        return False


def _survives_age_cut(award: dict, ticker: str) -> bool:
    """
    Let a stale contract through only if it is transformative for the recipient.

    Uses the recipient's revenue, which means one extra market lookup for the
    handful of stale awards that are large enough to be worth checking. The
    cheap absolute test first avoids doing that for the vast majority.
    """
    from data.grant_score import annualised_value
    annual, _ = annualised_value(award)
    if annual < 5_000_000:
        return False
    try:
        rev = get_market_data(ticker).get("revenue")
    except Exception:
        return False
    if not rev or rev <= 0:
        return False
    return (annual / rev) >= config.GRANT_STALE_OVERRIDE_REV


def _rank(award: dict) -> float:
    """Annualised value, used to pick one award per company per cycle."""
    from data.grant_score import annualised_value
    return annualised_value(award)[0]


def _cooldown_ok(state: dict, ticker: str | None, score: int) -> tuple[bool, str]:
    """
    Rate-limit repeat awards at the same company.

    Federal contracting is lumpy: a prime wins several awards in the same week,
    and each one is genuinely new but tells you nothing the first did not. We
    stay quiet for a cooldown unless the new award scores materially higher,
    which is the case where something has actually changed.
    """
    if not ticker:
        return True, ""
    from datetime import date
    prev = state.setdefault("grant_alerts", {}).get(ticker)
    if not prev:
        return True, "first award"

    try:
        days = (date.today() - date.fromisoformat(prev.get("date", ""))).days
    except (ValueError, TypeError):
        return True, "no valid prior date"

    if days >= config.GRANT_TICKER_COOLDOWN_DAYS:
        return True, f"{days}d since last"
    if score >= prev.get("score", 0) + config.GRANT_ESCALATION_POINTS:
        return True, f"score {score} vs {prev.get('score')} previously"
    return False, f"cooldown {days}d of {config.GRANT_TICKER_COOLDOWN_DAYS}d"


def _mark_alerted(state: dict, ticker: str | None, score: int) -> None:
    if not ticker:
        return
    from datetime import date
    state.setdefault("grant_alerts", {})[ticker] = {
        "date": date.today().isoformat(), "score": score,
    }


def _trim(state: dict, seen: list[str]) -> None:
    if len(seen) > _SEEN_CAP:
        state["grants_seen"] = seen[-_SEEN_CAP:]
