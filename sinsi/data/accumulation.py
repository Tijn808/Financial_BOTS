"""
Per-insider buy ledger — the memory the significance score was missing.

Cluster detection (state.cluster_data) answers "are several insiders buying at
once?".  It is keyed by issuer CIK, holds a 7-day window, and counts entries.
It cannot answer the different and equally important question: "has THIS ONE
insider been buying over and over?"

That blind spot is not cosmetic.  calc_insider_score() is a pure function of a
single transaction, and its largest term — position increase, worth up to 25 of
100 — is shares_bought / position_before.  Every successive buy makes
position_before larger, so a serial accumulator scores LOWER on each buy while
a one-off first-time buyer collects the full +22 "new position" bonus.  The
score is upside down with respect to repeated conviction.

Two real cases this module exists to catch, both generic patterns rather than
one-offs:

  Volume-blind    An insider with an already-large stake adds heavily.  COE's
                  CEO bought ~$226M across 118 line items in four months; each
                  buy was ~1% of his existing position, so the position term
                  contributed zero every single time.

  Frequency-blind An insider buys small amounts constantly.  RCG's CEO files
                  ~6 lots essentially every trading day; a full day totals
                  ~$2.1K against a $5K per-filing floor, so most were dropped
                  before scoring even ran, while the window total runs into
                  six figures.

The ledger records EVERY parsed open-market buy — including ones below the
dollar floor and below the score gate — because history that only remembers
what already alerted can never accumulate.

Identity note: Form 4 XML gives us rptOwnerName as a free-text string, and the
same person may appear as "Kesslen Jay H" under two different officer titles.
We key on the normalised name only, never the role, so a promotion does not
split someone's history in half.
"""

import re
import time
from datetime import date, datetime, timedelta, timezone

# Extra delay between backfill requests, on top of edgar's own rate limiter.
# Backfill has no deadline; the live scan does, and they share one IP budget.
SEED_REQUEST_INTERVAL = 0.25


# ── Insider identity ──────────────────────────────────────────────────────────

def owner_key(owner_name: str) -> str:
    """
    Normalise a Form 4 rptOwnerName into a stable ledger key.

    EDGAR is inconsistent about punctuation, case and middle initials, so we
    strip everything that varies between filings for the same person.
    """
    name = (owner_name or "").lower()
    name = re.sub(r"[.,'\"]", "", name)
    name = re.sub(r"\s+(jr|sr|ii|iii|iv|md|phd)\b", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name


# ── Ledger writes ─────────────────────────────────────────────────────────────

def record_buy(
    state: dict,
    cik: str,
    owner_name: str,
    role: str,
    filing_date: str,
    accession: str,
    txn: dict,
) -> None:
    """
    Append one open-market buy to the per-insider ledger.

    Called for every code-P acquisition regardless of size or score — the
    sub-threshold buys are precisely the ones that make a frequency-driven
    accumulation pattern visible later.
    """
    ledger = state.setdefault("insider_buys", {}).setdefault(str(int(cik)), {})
    key    = owner_key(owner_name)
    if not key:
        return

    entries = ledger.setdefault(key, [])

    # Form 4 line items within one filing are individually meaningful (different
    # prices), but re-processing the same accession must not double-count.
    fingerprint = f"{accession}:{txn.get('shares')}:{txn.get('price')}"
    if any(e.get("fp") == fingerprint for e in entries):
        return

    entries.append({
        "fp":          fingerprint,
        "date":        filing_date,
        "shares":      txn.get("shares") or 0.0,
        "price":       txn.get("price") or 0.0,
        "value":       txn.get("value") or 0.0,
        "owned_after": txn.get("owned_after") or 0.0,
        "is_plan":     bool(txn.get("is_plan")),
        "role":        role,
        "name":        owner_name,
    })


def record_filing(state: dict, cik: str, details: dict, filing: dict) -> None:
    """Record every code-P acquisition in a parsed Form 4."""
    for txn in details.get("transactions", []):
        if txn.get("code") == "P" and txn.get("acquired") and (txn.get("value") or 0) > 0:
            record_buy(
                state,
                cik,
                details.get("owner_name", ""),
                details.get("role", ""),
                filing.get("filed", ""),
                filing.get("accession", ""),
                txn,
            )


# ── Ledger reads ──────────────────────────────────────────────────────────────

def get_history(state: dict, cik: str, owner_name: str, window_days: int) -> list[dict]:
    """Return this insider's buys at this issuer within the window, oldest first."""
    cutoff  = (datetime.now(timezone.utc).date() - timedelta(days=window_days)).isoformat()
    ledger  = state.get("insider_buys", {}).get(str(int(cik)), {})
    entries = ledger.get(owner_key(owner_name), [])
    return sorted(
        (e for e in entries if e.get("date", "") >= cutoff),
        key=lambda e: e.get("date", ""),
    )


def summarise(history: list[dict], current_price: float | None = None) -> dict:
    """
    Collapse a buy history into the stats the accumulation score consumes.

    'buy_days' counts distinct calendar dates, not line items.  This matters a
    great deal: RCG's CEO splits each day across ~6 lots and COE's CEO across
    ~10, so counting raw transactions would overstate persistence by an order of
    magnitude and make a single busy filing look like a sustained campaign.
    """
    if not history:
        return {
            "txn_count": 0, "buy_days": 0, "months_active": 0,
            "total_value": 0.0, "total_shares": 0.0,
            "first_date": None, "last_date": None,
            "avg_price": None, "position_before_window": 0.0,
            "position_now": 0.0, "avg_buy_value": 0.0,
            "averaging_down": False, "underwater": False,
            "plan_share": 0.0,
        }

    days   = {e["date"] for e in history if e.get("date")}
    months = {e["date"][:7] for e in history if e.get("date")}

    total_shares = sum(e.get("shares") or 0.0 for e in history)
    total_value  = sum(e.get("value") or 0.0 for e in history)
    avg_price    = (total_value / total_shares) if total_shares > 0 else None

    # Position immediately before the window opened, derived from the earliest
    # entry: owned_after minus that entry's own shares.
    first = history[0]
    position_before = max(0.0, (first.get("owned_after") or 0.0) - (first.get("shares") or 0.0))
    position_now    = history[-1].get("owned_after") or 0.0

    # Averaging down: is the second half of the campaign being bought cheaper
    # than the first?  Rising size into falling price is the strongest form of
    # accumulation conviction.
    averaging_down = False
    if len(history) >= 4:
        mid = len(history) // 2
        early, late = history[:mid], history[mid:]
        ev = sum(e.get("value") or 0.0 for e in early)
        es = sum(e.get("shares") or 0.0 for e in early)
        lv = sum(e.get("value") or 0.0 for e in late)
        ls = sum(e.get("shares") or 0.0 for e in late)
        if es > 0 and ls > 0:
            averaging_down = (lv / ls) < (ev / es)

    # Still buying while underwater on the accumulated cost basis.
    underwater = bool(
        current_price and avg_price and current_price < avg_price
    )

    plan_count = sum(1 for e in history if e.get("is_plan"))

    return {
        "txn_count":              len(history),
        "buy_days":               len(days),
        "months_active":          len(months),
        "total_value":            total_value,
        "total_shares":           total_shares,
        "first_date":             history[0].get("date"),
        "last_date":              history[-1].get("date"),
        "avg_price":              avg_price,
        "position_before_window": position_before,
        "position_now":           position_now,
        "avg_buy_value":          total_value / len(history),
        "averaging_down":         averaging_down,
        "underwater":             underwater,
        "plan_share":             plan_count / len(history),
    }


# ── Cluster view (several DIFFERENT insiders, same issuer, short window) ──────

def get_issuer_cluster(
    state: dict, cik: str, window_days: int, current_price: float | None = None
) -> list[dict]:
    """
    Summarise every insider who bought at this issuer inside the window.

    Accumulation asks "has this one person been buying repeatedly?". Clustering
    asks the orthogonal question "are several different people buying at once?".
    Both read the same ledger, which matters for two reasons:

      * Distinct people, not filings. The old cluster check counted entries in a
        per-CIK list, so a single insider filing twice registered as a
        "2-insider cluster" — a false positive that got more likely once repeat
        buyers started alerting more often.

      * Every buy counts, not just the ones that already alerted. The old list
        was appended to after a successful post, so it could only ever see buys
        that had cleared the score gate on their own. That inverts the point of
        cluster detection: three insiders each buying a modest amount is exactly
        the case where no single buy is impressive but the group is.

    Returns one entry per insider, largest committed dollars first.
    """
    ledger = state.get("insider_buys", {}).get(str(int(cik)), {})
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=window_days)).isoformat()

    out = []
    for key, entries in ledger.items():
        window = sorted(
            (e for e in entries if e.get("date", "") >= cutoff),
            key=lambda e: e.get("date", ""),
        )
        if not window:
            continue
        stats = summarise(window, current_price)
        out.append({
            "owner_key": key,
            "name":      window[-1].get("name") or key,
            "role":      window[-1].get("role") or "Insider",
            "value":     stats["total_value"],
            "shares":    stats["total_shares"],
            "buy_days":  stats["buy_days"],
            "first":     stats["first_date"],
            "last":      stats["last_date"],
        })

    return sorted(out, key=lambda e: -e["value"])


def cluster_span_days(cluster: list[dict]) -> int:
    """Calendar days between the earliest and latest buy across the cluster."""
    dates = [e["first"] for e in cluster if e.get("first")]
    dates += [e["last"] for e in cluster if e.get("last")]
    if len(dates) < 2:
        return 0
    try:
        return (date.fromisoformat(max(dates)) - date.fromisoformat(min(dates))).days
    except (ValueError, TypeError):
        return 0


# ── Backfill ──────────────────────────────────────────────────────────────────

def is_seeded(state: dict, cik: str) -> bool:
    return str(int(cik)) in state.get("seeded_ciks", {})


def mark_seeded(state: dict, cik: str) -> None:
    state.setdefault("seeded_ciks", {})[str(int(cik))] = (
        datetime.now(timezone.utc).date().isoformat()
    )


def seed_company(state: dict, cik: str, days: int, max_filings: int = 400) -> int:
    """
    One-time deep backfill of a company's Form 4 history into the ledger.

    The live scanner only looks back LOOKBACK_DAYS (7), so without this a newly
    watched ticker has no accumulation history at all and every insider looks
    like a first-time buyer for the next six months.

    Returns the number of buys recorded.  Never posts alerts — this is history,
    not news.  Capped by max_filings because prolific daily filers (RCG had 482
    Form 4s in two years) would otherwise stall a scan cycle.
    """
    from data import edgar

    if edgar.in_cooldown():
        return 0

    try:
        filings = edgar.fetch_recent_form4s(cik, days)
    except Exception as e:
        # Do NOT mark as seeded — a transient EDGAR failure must not permanently
        # deny this company a history. It will be retried next cycle.
        print(f"  [accum] seed {cik}: filing list failed, will retry: {e}")
        return 0

    if not filings:
        # Genuinely no Form 4s in the window. Mark it so we don't refetch the
        # submissions index for a quiet company on every single scan.
        mark_seeded(state, cik)
        return 0

    batch = filings[:max_filings]
    recorded = failed = 0

    for filing in batch:
        # Backfill is background work with no deadline, so it runs slower than
        # edgar._MIN_INTERVAL. Hundreds of back-to-back requests at the normal
        # pace reliably earns an HTTP 429, which would then break the live scan
        # running alongside it.
        time.sleep(SEED_REQUEST_INTERVAL)
        try:
            details = edgar.fetch_form4_details(cik, filing["accession"], filing["primary_doc"])
        except edgar.RateLimited:
            # Abandon the rest of the backfill immediately. Continuing would
            # only extend the block and starve the live scan; the company stays
            # unseeded and is retried on a later cycle.
            print(f"  [accum] seed {cik}: rate-limited after {recorded} buys, will resume later")
            return recorded
        except Exception:
            failed += 1
            continue
        if not details:
            failed += 1
            continue
        before = _ledger_size(state, cik)
        record_filing(state, cik, details, filing)
        recorded += _ledger_size(state, cik) - before

    # A mostly-failed backfill produces a misleadingly sparse history, which is
    # worse than none: it would make a heavy accumulator look like an occasional
    # buyer. Leave the company unseeded so the next cycle tries again.
    if failed > len(batch) // 2:
        print(f"  [accum] seed {cik}: {failed}/{len(batch)} fetches failed, will retry")
        return recorded

    mark_seeded(state, cik)
    return recorded


def _ledger_size(state: dict, cik: str) -> int:
    ledger = state.get("insider_buys", {}).get(str(int(cik)), {})
    return sum(len(v) for v in ledger.values())


# ── Escalation gating ─────────────────────────────────────────────────────────

def should_alert_accumulation(
    state: dict,
    cik: str,
    owner_name: str,
    stats: dict,
    txn_value: float,
    cooldown_days: int,
    escalation_mult: float,
    spike_mult: float,
) -> tuple[bool, str]:
    """
    Decide whether an accumulation-DRIVEN alert may post.

    Only consulted for buys that clear the score gate *because of* their
    accumulation points.  A buy that stands on its own merits bypasses this
    entirely, so a genuinely large new purchase is never suppressed.

    Without gating, a daily filer like RCG's CEO would post ~250 alerts a year
    saying the same thing.  After the first alert we stay quiet until the
    pattern materially escalates: cumulative dollars multiply, or one buy comes
    in far above the insider's running average.

    Returns (allowed, reason).
    """
    key  = f"{int(cik)}:{owner_key(owner_name)}"
    prev = state.get("accum_alerts", {}).get(key)

    if not prev:
        return True, "first detection"

    last_date  = prev.get("date", "")
    last_total = prev.get("cumulative", 0.0)

    try:
        days_since = (date.today() - date.fromisoformat(last_date)).days
    except (ValueError, TypeError):
        days_since = cooldown_days + 1

    if days_since < cooldown_days:
        return False, f"cooldown ({days_since}d of {cooldown_days}d)"

    total = stats.get("total_value") or 0.0
    if last_total > 0 and total >= last_total * escalation_mult:
        return True, f"cumulative {total / last_total:.1f}× since last alert"

    avg = stats.get("avg_buy_value") or 0.0
    if avg > 0 and txn_value >= avg * spike_mult:
        return True, f"single buy {txn_value / avg:.1f}× running average"

    return False, "no escalation since last alert"


def mark_accumulation_alerted(state: dict, cik: str, owner_name: str, stats: dict) -> None:
    key = f"{int(cik)}:{owner_key(owner_name)}"
    state.setdefault("accum_alerts", {})[key] = {
        "date":       date.today().isoformat(),
        "cumulative": stats.get("total_value") or 0.0,
        "buy_days":   stats.get("buy_days") or 0,
    }


# ── Pruning ───────────────────────────────────────────────────────────────────

def prune(state: dict, window_days: int) -> None:
    """Drop ledger entries older than the window so state.json stays bounded."""
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=window_days)).isoformat()
    ledger = state.get("insider_buys", {})

    for cik in list(ledger.keys()):
        owners = ledger[cik]
        for key in list(owners.keys()):
            owners[key] = [e for e in owners[key] if e.get("date", "") >= cutoff]
            if not owners[key]:
                del owners[key]
        if not owners:
            del ledger[cik]
