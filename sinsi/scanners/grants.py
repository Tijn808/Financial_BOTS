"""USASpending.gov grant/contract scanner.

Polls the public USASpending API for new federal awards (contracts + grants)
above a dollar threshold. Posts alerts to a dedicated Discord channel.
No API key required — public data, generous rate limits.
"""

import time
from datetime import datetime, timedelta, timezone

import requests

import discord_bot
import state as st

_API_URL = "https://api.usaspending.gov/api/v2/search/spending_by_award/"

MIN_AWARD_USD  = 5_000_000  # minimum award to alert on ($5M)
LOOKBACK_DAYS  = 7          # query this many days back on each run
_SEEN_CAP      = 2_000      # max entries kept in state to avoid bloat

# USASpending requires each request to contain types from ONE group only
_CONTRACT_TYPES = ["A", "B", "C", "D"]
_GRANT_TYPES    = ["02", "03", "04", "05", "F001", "F002"]

_FIELDS = [
    "Award ID", "Recipient Name", "Award Amount",
    "Awarding Agency", "Awarding Sub Agency",
    "Award Type", "Description", "Start Date",
    "generated_internal_id",
]


def _query(start_date: str, end_date: str, type_codes: list[str]) -> list[dict]:
    payload = {
        "filters": {
            "time_period": [{"start_date": start_date, "end_date": end_date}],
            "award_type_codes": type_codes,
            "award_amounts": [{"lower_bound": MIN_AWARD_USD}],
        },
        "fields": _FIELDS,
        "sort": "Award Amount",
        "order": "desc",
        "limit": 50,
        "page": 1,
    }
    resp = requests.post(_API_URL, json=payload, timeout=30)
    resp.raise_for_status()
    return resp.json().get("results", [])


def _load_watchlist_names() -> set[str]:
    """Return lowercase company name fragments from sinsi's watchlist.

    We can't look up full names cheaply here, so we use the tickers themselves —
    enough to catch obvious hits like "AAPL" in an Apple contract.
    Full name matching can be added later via a cached name→ticker map.
    """
    try:
        import json
        from pathlib import Path
        data = json.loads(Path("watchlist.json").read_text())
        tickers = data if isinstance(data, list) else data.get("tickers", [])
        return {t.lower() for t in tickers}
    except Exception:
        return set()


def run(state: dict) -> None:
    seen: list[str] = state.setdefault("grants_seen", [])
    seen_set         = set(seen)

    end   = datetime.now(timezone.utc).date()
    start = end - timedelta(days=LOOKBACK_DAYS)

    results: list[dict] = []
    for label, types in (("contracts", _CONTRACT_TYPES), ("grants", _GRANT_TYPES)):
        try:
            batch = _query(start.isoformat(), end.isoformat(), types)
            results.extend(batch)
            time.sleep(0.5)
        except Exception as e:
            print(f"  [grants] USASpending {label} fetch failed: {e}")

    new_awards = [r for r in results if r.get("Award ID") and r["Award ID"] not in seen_set]
    if not new_awards:
        print(f"  [grants] {len(results)} awards scanned, none new")
        return

    # On first ever run (seen list was empty before this fetch), seed silently so we
    # don't flood Discord with the entire 7-day backlog on startup.
    if not seen_set:
        for r in results:
            aid = r.get("Award ID")
            if aid:
                seen.append(aid)
        print(f"  [grants] First run — seeded {len(seen)} existing awards, will alert on new ones next cycle")
        return

    wl_names = _load_watchlist_names()
    print(f"  [grants] {len(new_awards)} new awards to post")

    for award in new_awards:
        award_id   = award.get("Award ID", "")
        recipient  = (award.get("Recipient Name") or "").lower()
        on_watchlist = any(name in recipient for name in wl_names) if wl_names else False
        try:
            discord_bot.post_grant_alert(award, on_watchlist=on_watchlist)
            seen.append(award_id)
            seen_set.add(award_id)
            time.sleep(0.5)
        except Exception as e:
            print(f"  [grants] Failed to post {award_id}: {e}")

    # Trim to avoid unbounded growth
    if len(seen) > _SEEN_CAP:
        state["grants_seen"] = seen[-_SEEN_CAP:]
