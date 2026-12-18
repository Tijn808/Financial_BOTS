"""
Flag tracking — what price was a ticker at when SINSI first called it, and what
has it done since.

Every alert is a claim. Without recording the price at the moment the claim was
made, there is no way to tell afterwards whether the scoring is working, which
signal types actually lead anywhere, or whether a score of 70 is meaningfully
better than a score of 40. The watchlist already stores an added_price for this
reason (see main.cmd_perf), but that only covers tickers added by hand — the
discovery scanner surfaces companies nobody ever added, and those were exactly
the ones with no record at all.

Two levels are kept per ticker:

  first_*   The original flag: the first time this ticker ever alerted. This is
            the honest entry reference, and it never moves. Later alerts on the
            same ticker do not reset it, because "we called this at $4.20" stops
            being a useful statement if $4.20 is quietly rewritten to $6.80.

  alerts[]  Every individual alert, so performance can be sliced by score band
            and signal kind rather than only by ticker.

peak/low are updated opportunistically — whenever any scanner happens to have
fresh market data for the ticker — so no extra API calls are made for them.
"""

import time
from datetime import date, datetime, timezone

# Keep the per-ticker alert log bounded; a heavily-alerting ticker should not
# grow state.json without limit.
MAX_ALERTS_PER_TICKER = 50


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def record_flag(
    state: dict,
    ticker: str,
    price: float | None,
    score: int,
    kind: str,
    insider: str = "",
    company: str = "",
) -> bool:
    """
    Record that `ticker` was alerted on. Returns True if this was the FIRST flag.

    `kind` is the signal that carried the alert — "cluster", "accumulation",
    "discovery", "director", or "insider_buy" — so performance can later be
    attributed to the thing that actually fired.
    """
    flagged = state.setdefault("flagged", {})
    entry   = flagged.get(ticker)
    is_first = entry is None

    if is_first:
        entry = {
            "ticker":       ticker,
            "company":      company or ticker,
            "first_date":   _today(),
            "first_price":  price,
            "first_score":  score,
            "first_kind":   kind,
            "first_insider": insider,
            "peak_price":   price,
            "peak_date":    _today() if price else None,
            "low_price":    price,
            "last_price":   price,
            "last_date":    _today() if price else None,
            "alert_count":  0,
            "alerts":       [],
        }
        flagged[ticker] = entry

    entry["alert_count"] = entry.get("alert_count", 0) + 1
    entry["alerts"].append({
        "date":    _today(),
        # Full timestamp, so the volume guard can work in hours rather than
        # whole days. Older records have only "date" and fall back to it.
        "ts":      datetime.now(timezone.utc).isoformat(),
        "price":   price,
        "score":   score,
        "kind":    kind,
        "insider": insider,
    })
    # Trim oldest, but never the first — it anchors the entry reference.
    if len(entry["alerts"]) > MAX_ALERTS_PER_TICKER:
        entry["alerts"] = entry["alerts"][:1] + entry["alerts"][-(MAX_ALERTS_PER_TICKER - 1):]

    if company and entry.get("company") in (None, "", ticker):
        entry["company"] = company

    update_price(state, ticker, price)
    return is_first


def update_price(state: dict, ticker: str, price: float | None) -> None:
    """
    Refresh last/peak/low for an already-flagged ticker.

    Deliberately a no-op for unflagged tickers: this is called from wherever a
    scanner already holds market data, and it must never cause a ticker to be
    considered flagged as a side effect of merely being looked at.
    """
    if not price or price <= 0:
        return
    entry = state.get("flagged", {}).get(ticker)
    if entry is None:
        return

    entry["last_price"] = price
    entry["last_date"]  = _today()

    # Backfill the entry reference if the very first alert had no price
    # available (Finviz can fail); the next observation is the best we have.
    if not entry.get("first_price"):
        entry["first_price"] = price
        entry["peak_price"]  = price
        entry["low_price"]   = price
        entry["peak_date"]   = _today()
        return

    if not entry.get("peak_price") or price > entry["peak_price"]:
        entry["peak_price"] = price
        entry["peak_date"]  = _today()
    if not entry.get("low_price") or price < entry["low_price"]:
        entry["low_price"] = price


def is_flagged(state: dict, ticker: str) -> bool:
    return ticker in state.get("flagged", {})


def get_flag(state: dict, ticker: str) -> dict | None:
    return state.get("flagged", {}).get(ticker)


def days_since(iso_date: str | None) -> int | None:
    if not iso_date:
        return None
    try:
        return (date.today() - date.fromisoformat(iso_date)).days
    except (ValueError, TypeError):
        return None


def summarise_flag(entry: dict, current_price: float | None = None) -> dict:
    """
    Compute the change since the flag.

    Returns absolute and percentage move from the flag price, the best gain that
    was available at any observed point, and the drawdown from that peak — the
    last one matters because a flag that ran +40% and gave it all back is a very
    different outcome from one that quietly sits at breakeven.
    """
    first = entry.get("first_price")
    now   = current_price or entry.get("last_price")
    peak  = entry.get("peak_price")
    low   = entry.get("low_price")

    out = {
        "ticker":      entry.get("ticker"),
        "company":     entry.get("company"),
        "first_date":  entry.get("first_date"),
        "first_price": first,
        "first_score": entry.get("first_score"),
        "first_kind":  entry.get("first_kind"),
        "alert_count": entry.get("alert_count", 0),
        "days":        days_since(entry.get("first_date")),
        "price":       now,
        "change":      None,
        "change_pct":  None,
        "peak_pct":    None,
        "drawdown_pct": None,
        "low_pct":     None,
    }

    if first and first > 0 and now:
        out["change"]     = now - first
        out["change_pct"] = (now - first) / first
    if first and first > 0 and peak:
        out["peak_pct"] = (peak - first) / first
    if first and first > 0 and low:
        out["low_pct"] = (low - first) / first
    if peak and peak > 0 and now:
        out["drawdown_pct"] = (now - peak) / peak

    return out


def all_flags(state: dict) -> list[dict]:
    """Every flagged ticker, most recently flagged first."""
    return sorted(
        state.get("flagged", {}).values(),
        key=lambda e: e.get("first_date") or "",
        reverse=True,
    )


def aggregate_by(state: dict, field: str) -> dict[str, dict]:
    """
    Group flag outcomes by 'first_kind' or by score band.

    This is the question the whole module exists to answer: are cluster flags
    actually better than solo ones, and does a higher score really mean a better
    outcome? Only flags with both a first price and a later price can be scored.
    """
    buckets: dict[str, dict] = {}

    for entry in state.get("flagged", {}).values():
        s = summarise_flag(entry)
        if s["change_pct"] is None:
            continue

        if field == "score_band":
            sc = entry.get("first_score") or 0
            key = "70+" if sc >= 70 else "50-69" if sc >= 50 else "30-49" if sc >= 30 else "<30"
        else:
            key = entry.get(field) or "unknown"

        b = buckets.setdefault(key, {"n": 0, "sum": 0.0, "wins": 0, "best": None, "worst": None})
        b["n"]   += 1
        b["sum"] += s["change_pct"]
        if s["change_pct"] > 0:
            b["wins"] += 1
        if b["best"] is None or s["change_pct"] > b["best"]:
            b["best"] = s["change_pct"]
        if b["worst"] is None or s["change_pct"] < b["worst"]:
            b["worst"] = s["change_pct"]

    for b in buckets.values():
        b["avg"]      = b["sum"] / b["n"] if b["n"] else 0.0
        b["win_rate"] = b["wins"] / b["n"] if b["n"] else 0.0

    return buckets


# ── Market-enriched breakdown ───────────────────────────────────────────────────
#
# aggregate_by() only ever groups by fields already sitting in the flag record
# itself (kind, score). Answering "what actually differentiates the winners"
# needs a few more axes — float, prior insider ownership, whether the same
# ticker kept re-alerting — none of which are stored on the flag, because they
# describe the company, not the call. These are fetched fresh from Finviz
# (get_market_data), which the caller already has to do to refresh price
# anyway, so this rides along on that request rather than costing a second one.
#
# Two findings that came out of this the first time it was run and are worth
# re-checking as the sample grows:
#   - accumulation/cluster flags that alert AGAIN do markedly worse than ones
#     that only ever fired once — the opposite of what the scoring rewards.
#     Discovery flags don't show the same drop.
#   - float in the 20-50M share band outperforms both thinner and wider floats.

def enrich_with_market(
    state: dict, refresh: bool = True, sleep_between: float = 1.1
) -> list[dict]:
    """
    Every measurable flag's outcome, joined with the issuer's current market
    profile (cap, float, insider ownership, short interest).

    refresh=False skips the Finviz calls and uses only what summarise_flag can
    already tell from stored state (no market_cap/float/held_pct — those are
    never persisted on the flag). Callers that just want the fast path can use
    that; the differentiator breakdowns below need refresh=True.

    Throttled the same way every other per-ticker Finviz loop in this codebase
    is (see bot._do_perf, bot._do_scores, main.cmd_flagged) — one call per
    ticker with a pause between, since get_market_data's caching only covers
    repeat lookups within its TTL, not a fresh fetch across ~100 tickers back
    to back.
    """
    from data.market import get_market_data

    entries = all_flags(state)
    rows = []
    for i, entry in enumerate(entries):
        price, market = None, {}
        if refresh:
            try:
                market = get_market_data(entry["ticker"]) or {}
                price = market.get("price")
            except Exception:
                market = {}
            if i < len(entries) - 1:
                time.sleep(sleep_between)
        row = summarise_flag(entry, price)
        if row["change_pct"] is None:
            continue
        row["market_cap"]         = market.get("market_cap")
        row["float_shares"]       = market.get("float_shares")
        row["held_pct_insiders"]  = market.get("held_pct_insiders")
        row["short_pct_float"]    = market.get("short_pct_float")
        rows.append(row)
    return rows


def bucket_rows(rows: list[dict], keyfn) -> dict[str, dict]:
    """
    Generic bucketer over enrich_with_market() rows: group by keyfn(row),
    dropping rows where keyfn returns None (field unavailable).

    Same bucket shape as aggregate_by() — n/avg/win_rate/best/worst — so the
    two can share a formatter regardless of which axis produced them.
    """
    buckets: dict[str, dict] = {}
    for row in rows:
        key = keyfn(row)
        if key is None:
            continue
        b = buckets.setdefault(key, {"n": 0, "sum": 0.0, "wins": 0, "best": None, "worst": None})
        cp = row["change_pct"]
        b["n"]   += 1
        b["sum"] += cp
        if cp > 0:
            b["wins"] += 1
        if b["best"] is None or cp > b["best"]:
            b["best"] = cp
        if b["worst"] is None or cp < b["worst"]:
            b["worst"] = cp

    for b in buckets.values():
        b["avg"]      = b["sum"] / b["n"] if b["n"] else 0.0
        b["win_rate"] = b["wins"] / b["n"] if b["n"] else 0.0
    return buckets


def group_sorted(rows: list[dict], group_key: str, sort_key: str, reverse: bool = True) -> dict[str, list[dict]]:
    """
    Every row, grouped by `group_key` and sorted by `sort_key` within each
    group — the per-ticker complement to bucket_rows()'s aggregates.

    Rows missing `sort_key` (market cap is unavailable for some tickers, e.g.
    Finviz has no listing) sort to the end of their group rather than being
    dropped or landing at an arbitrary position among the ranked ones — a
    company we couldn't size is a fact worth showing, not hiding.
    """
    groups: dict[str, list[dict]] = {}
    for row in rows:
        key = row.get(group_key)
        if key is None:
            continue
        groups.setdefault(key, []).append(row)

    for group in groups.values():
        group.sort(
            key=lambda r: (r.get(sort_key) is None, -(r.get(sort_key) or 0) if reverse else (r.get(sort_key) or 0)),
        )
    return groups


def repeat_bucket(row: dict) -> str | None:
    """'kind/single' vs 'kind/repeat' — has this ticker alerted more than once?"""
    kind = row.get("first_kind")
    if not kind:
        return None
    return f"{kind}/{'repeat' if row.get('alert_count', 1) > 1 else 'single'}"


def float_bucket(row: dict) -> str | None:
    f = row.get("float_shares")
    if not f:
        return None
    if f < 5e6:   return "under_5m"
    if f < 20e6:  return "5m_to_20m"
    if f < 50e6:  return "20m_to_50m"
    return "over_50m"


def ownership_bucket(row: dict) -> str | None:
    h = row.get("held_pct_insiders")
    if h is None:
        return None
    if h < 0.05:  return "under_5pct"
    if h < 0.15:  return "5_to_15pct"
    if h < 0.30:  return "15_to_30pct"
    return "over_30pct"


def days_bucket(row: dict) -> str | None:
    d = row.get("days")
    if d is None:
        return None
    if d <= 7:    return "0_to_7d"
    if d <= 14:   return "8_to_14d"
    return "15d_plus"


# ── Ambient state binding ─────────────────────────────────────────────────────
#
# Flag recording was originally wired into individual scanners, which meant only
# the three paths that had been touched recorded anything: a ticker could be
# alerted repeatedly through cluster, sell, squeeze or activist alerts and never
# appear in the ledger at all. RCG was alerted many times and was never recorded.
#
# The alert renderers live in discord_bot.py and have no access to the state
# dict, and threading it through fourteen function signatures invites exactly
# the same partial-wiring bug again. Instead the scanner binds the state object
# once per cycle and the renderers use it ambiently. Single process, one state
# object, so there is no ambiguity about which state is current.

_STATE: dict | None = None


def bind_state(state: dict) -> None:
    """Make `state` the target for note_alert()/prior_flag() this cycle."""
    global _STATE
    _STATE = state


def note_alert(
    ticker: str | None,
    price: float | None,
    score: int | None = None,
    kind: str = "alert",
    company: str = "",
) -> bool:
    """
    Record that an alert fired for `ticker`. Safe to call from anywhere.

    Returns True if this was the first flag. A no-op when no state is bound or
    no ticker is given, so alert types without a ticker cost nothing.
    """
    if _STATE is None or not ticker:
        return False
    return record_flag(_STATE, ticker, price, int(score or 0), kind,
                       company=company)


def prior_flag(ticker: str | None) -> dict | None:
    """The flag record for `ticker` as it stands right now, or None."""
    if _STATE is None or not ticker:
        return None
    return get_flag(_STATE, ticker)


# Kinds whose "change since flag" reads in the opposite direction: a price fall
# after a sell alert means the call was right. Kept explicit so the performance
# summary never reports a bearish call that worked as a loss.
BEARISH_KINDS = {"insider_sell", "cluster_sell", "dilution"}


def is_bearish(kind: str | None) -> bool:
    return (kind or "") in BEARISH_KINDS


def should_post(ticker: str | None, kind: str, score: int | None = None) -> tuple[bool, str]:
    """
    Volume guard: has this exact ticker+signal already been posted recently?

    Applies to every alert type, including the ones that had no rate limit of
    their own — cluster, insider buy/sell, activist and dilution. Without it a
    single company can fill the channel by tripping the same detector on
    consecutive scans.

    An alert materially stronger than the one already posted always gets
    through: silencing genuinely new information is a worse failure than showing
    a duplicate.
    """
    import config

    if _STATE is None or not ticker:
        return True, ""

    entry = get_flag(_STATE, ticker)
    if not entry:
        return True, "first alert"

    prior = [a for a in entry.get("alerts", []) if a.get("kind") == kind]
    if not prior:
        return True, f"first {kind} alert"

    last = prior[-1]
    stamp = last.get("ts") or last.get("date")
    try:
        when = datetime.fromisoformat(stamp)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        hours = (datetime.now(timezone.utc) - when).total_seconds() / 3600
    except (ValueError, TypeError):
        return True, "no usable timestamp"

    if hours >= config.ALERT_COOLDOWN_HOURS:
        return True, f"{hours:.0f}h since last {kind}"

    prev_score = last.get("score") or 0
    if score and score >= prev_score + config.ALERT_ESCALATION_POINTS:
        return True, f"score {score} vs {prev_score} previously"

    return False, (f"{kind} posted {hours:.1f}h ago "
                   f"(cooldown {config.ALERT_COOLDOWN_HOURS}h)")


def flag_field(ticker: str | None, current_price: float | None) -> dict | None:
    """
    Build the "Since First Flag" embed field for any alert type.

    Shared so every alert renders it identically.

    On a first sighting there is no history to compare against, but the card
    still states the anchor price. Showing nothing meant the one number the
    whole feature exists to capture — what this cost when we called it — was
    invisible on exactly the alert that established it, and there was no way to
    tell a first flag apart from tracking silently failing.
    """
    entry = prior_flag(ticker)
    if not entry:
        if current_price:
            return {
                "name":   "📌 First Flag",
                "value":  (f"⚪ First time SINSI has flagged **${ticker}** — "
                           f"anchored at **${current_price:.2f}**\n"
                           f"Future alerts will show the move from here."),
                "inline": False,
            }
        return None
    if not entry.get("first_price"):
        return None

    s = summarise_flag(entry, current_price)
    if s["change_pct"] is None:
        return None

    days  = s["days"]
    when  = f"{days}d ago" if days else "today"
    good  = (s["change_pct"] < 0) if is_bearish(s["first_kind"]) else (s["change_pct"] > 0)
    arrow = "🟢" if good else ("🔴" if s["change_pct"] else "⚪")

    lines = [
        f"{arrow} First flagged **{when}** ({s['first_date']}) at "
        f"**${s['first_price']:.2f}**"
        # Several alert types (cluster, activist, borrow) carry no score, and
        # printing "score 0" for them reads as a real zero rather than absence.
        + (f" · score {s['first_score']}" if s['first_score'] else "")
        + f" ({s['first_kind']})",
        f"Now **${s['price']:.2f}** — **{s['change_pct']:+.1%}** since flag",
    ]
    extra = []
    # Only worth saying when the peak is meaningfully above the flag price;
    # "peak +0.0%" on a freshly-flagged ticker is noise.
    if s["peak_pct"] is not None and s["peak_pct"] > 0.005:
        extra.append(f"peak {s['peak_pct']:+.1%}")
    if s["drawdown_pct"] is not None and s["drawdown_pct"] < -0.01:
        extra.append(f"{s['drawdown_pct']:.1%} off peak")
    if s["alert_count"]:
        extra.append(f"**{s['alert_count']}** prior alert(s)")
    if extra:
        lines.append(" · ".join(extra))

    return {"name": "📌 Since First Flag", "value": "\n".join(lines), "inline": False}
