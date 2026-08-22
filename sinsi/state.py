"""Persistent state — seen filings, cluster data, alert cooldowns."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

_STATE_FILE = Path("state/state.json")

_EMPTY: dict = {
    "seen_filings":         [],  # list of accession strings already posted
    "cluster_data":         {},  # CIK → list of buy events {owner_name, role, value, date, accession}
    "alerted_clusters":     [],  # buy cluster-id hashes already alerted
    "sell_cluster_data":    {},  # CIK → list of sell events (same shape as cluster_data)
    "alerted_sell_clusters": [], # sell cluster-id hashes already alerted
    "cooldowns":            {},  # "squeeze:TICKER" | "borrow:TICKER" → ISO timestamp

    # Per-insider buy ledger — CIK → normalised owner name → list of buy events.
    # Distinct from cluster_data, which is keyed only by CIK and answers the
    # different question "are several insiders buying at once?". See
    # data/accumulation.py.
    "insider_buys":         {},
    "seeded_ciks":          {},  # CIK → ISO date its history was backfilled
    "accum_alerts":         {},  # "CIK:owner" → {date, cumulative, buy_days}

    # Flag tracking — price at the moment each ticker was first alerted, plus
    # peak/low since, so alert quality can be measured after the fact.
    # See data/performance.py.
    "flagged":              {},

    # Federal award alerting: ticker → {date, score} of the last posted award,
    # so one prime winning several contracts in a week does not spam the channel.
    "grant_alerts":         {},
}


def load() -> dict:
    # deepcopy, not dict()/**: a shallow copy hands out the SAME nested list and
    # dict objects that live on _EMPTY, so any write goes into the module global
    # and leaks into every later load() in the process. The upgrade path hits
    # this hardest — an existing state.json missing a newly added key silently
    # aliases that key to the global.
    from copy import deepcopy

    if _STATE_FILE.exists():
        try:
            data = json.loads(_STATE_FILE.read_text())
            return {**deepcopy(_EMPTY), **data}
        except Exception:
            pass
    return deepcopy(_EMPTY)


def save(state: dict) -> None:
    """
    Persist state atomically.

    Written to a temporary file and renamed, because state is now saved several
    times per cycle rather than once at the end — a crash partway through a
    plain write would leave truncated JSON and lose everything.
    """
    import os
    import tempfile

    _STATE_FILE.parent.mkdir(exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(_STATE_FILE.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(state, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, _STATE_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def checkpoint(state: dict) -> None:
    """
    Save mid-cycle, after anything that must not be repeated if we die now.

    A full scan takes several minutes, and saving only at the end meant an
    interruption anywhere in that window discarded every dedupe mark made during
    it. Restarting the scanner four times during one afternoon re-posted the
    same GWRS cluster alert four times, because each restart reloaded a state
    file that had never recorded the first alert.
    """
    try:
        save(state)
    except Exception as e:
        print(f"  [state] checkpoint failed: {e}")


# seen_filings is stored as a list (JSON has no set), but membership is checked
# once per filing per scan, so the linear scan is the hot path. Keep a set beside
# it, rebuilt lazily on first use after load().
_SEEN_INDEX: dict[int, set] = {}


def _seen_set(state: dict) -> set:
    key = id(state)
    cached = _SEEN_INDEX.get(key)
    if cached is None or len(cached) != len(state["seen_filings"]):
        cached = set(state["seen_filings"])
        _SEEN_INDEX[key] = cached
    return cached


def mark_seen(state: dict, accession: str) -> None:
    seen = _seen_set(state)
    if accession not in seen:
        state["seen_filings"].append(accession)
        seen.add(accession)


def is_seen(state: dict, accession: str) -> bool:
    return accession in _seen_set(state)


# Accession numbers encode their filing year (CIK-YY-SEQUENCE), so old entries
# can be aged out safely: EDGAR's own lookback windows mean we will never be
# offered a filing that old again.
SEEN_RETAIN_YEARS = 2


def prune_seen_filings(state: dict) -> int:
    """Drop seen-filing entries older than SEEN_RETAIN_YEARS. Returns count removed."""
    from datetime import date

    cutoff_yy = (date.today().year - SEEN_RETAIN_YEARS) % 100
    this_yy   = date.today().year % 100

    def keep(acc: str) -> bool:
        parts = acc.split("-")
        if len(parts) < 2 or len(parts[1]) != 2 or not parts[1].isdigit():
            return True  # synthetic keys like "confluence:..." — never age out here
        yy = int(parts[1])
        # Handle the century rollover: treat years far ahead of now as past.
        age = (this_yy - yy) % 100
        return age <= SEEN_RETAIN_YEARS

    before = len(state["seen_filings"])
    state["seen_filings"] = [a for a in state["seen_filings"] if keep(a)]
    _SEEN_INDEX.pop(id(state), None)
    return before - len(state["seen_filings"])


# ── Cluster helpers ────────────────────────────────────────────────────────────

def add_cluster_buy(state: dict, cik: str, entry: dict) -> None:
    """Record a buy event for a company's CIK."""
    state["cluster_data"].setdefault(cik, [])
    state["cluster_data"][cik].append(entry)


def get_cluster_window(state: dict, cik: str, window_days: int) -> list[dict]:
    """Return recent buy entries for a CIK within the window."""
    from datetime import date, timedelta
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=window_days)).isoformat()
    entries = state["cluster_data"].get(cik, [])
    return [e for e in entries if e.get("date", "") >= cutoff]


def cluster_id(buy_accessions: list[str]) -> str:
    """Stable hash for a set of accessions so we don't re-alert the same cluster."""
    key = ",".join(sorted(buy_accessions))
    return hashlib.md5(key.encode()).hexdigest()


def mark_cluster_alerted(state: dict, cid: str) -> None:
    if cid not in state["alerted_clusters"]:
        state["alerted_clusters"].append(cid)


def is_cluster_alerted(state: dict, cid: str) -> bool:
    return cid in state["alerted_clusters"]


# ── Cooldown helpers ───────────────────────────────────────────────────────────

def is_on_cooldown(state: dict, key: str, hours: int) -> bool:
    """Return True if key was last alerted within the last `hours` hours."""
    ts = state["cooldowns"].get(key)
    if not ts:
        return False
    last = datetime.fromisoformat(ts)
    return datetime.now(timezone.utc) - last < timedelta(hours=hours)


def set_cooldown(state: dict, key: str) -> None:
    state["cooldowns"][key] = datetime.now(timezone.utc).isoformat()


# ── Sell cluster helpers ───────────────────────────────────────────────────────

def add_cluster_sell(state: dict, cik: str, entry: dict) -> None:
    state.setdefault("sell_cluster_data", {}).setdefault(cik, []).append(entry)


def get_sell_cluster_window(state: dict, cik: str, window_days: int) -> list[dict]:
    cutoff  = (datetime.now(timezone.utc).date() - timedelta(days=window_days)).isoformat()
    entries = state.get("sell_cluster_data", {}).get(cik, [])
    return [e for e in entries if e.get("date", "") >= cutoff]


def mark_sell_cluster_alerted(state: dict, cid: str) -> None:
    state.setdefault("alerted_sell_clusters", [])
    if cid not in state["alerted_sell_clusters"]:
        state["alerted_sell_clusters"].append(cid)


def is_sell_cluster_alerted(state: dict, cid: str) -> bool:
    return cid in state.get("alerted_sell_clusters", [])


def prune_old_cluster_data(state: dict, window_days: int) -> None:
    """Remove cluster entries older than the window to keep state file small."""
    from datetime import date, timedelta
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=window_days)).isoformat()

    for bucket in ("cluster_data", "sell_cluster_data"):
        data = state.get(bucket, {})
        for cik in list(data.keys()):
            data[cik] = [e for e in data[cik] if e.get("date", "") >= cutoff]
            if not data[cik]:
                del data[cik]
