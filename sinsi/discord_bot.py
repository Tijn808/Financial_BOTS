"""
Discord webhook posting — all alert types post to a single channel.

Set DISCORD_WEBHOOK_URL in .env. Each alert type has a distinct color and
uses link buttons so readers can jump straight to the filing or Finviz page.
"""

import os
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

from alerts import _fmt_usd, _fmt_cap, _score_bar, _buttons  # shared formatting

load_dotenv()

_WEBHOOK          = os.environ.get("DISCORD_WEBHOOK_URL")
_WATCHLIST_WEBHOOK = os.environ.get("DISCORD_WATCHLIST_WEBHOOK_URL") or _WEBHOOK
_GRANTS_WEBHOOK   = os.environ.get("DISCORD_GRANTS_WEBHOOK_URL")
_MSG_ID_FILE      = Path("state/watchlist_msg_id.txt")

COLORS = {
    "insider_buy":   0x9B59B6,  # purple
    "insider_sell":  0xFF6348,  # orange-red
    "cluster_buy":   0xE74C3C,  # red
    "cluster_sell":  0xA93226,  # dark crimson
    "squeeze":       0xF39C12,  # amber
    "high_borrow":   0xF1C40F,  # yellow
    "activist":      0x3498DB,  # blue
    "discovery":     0x1DB954,  # green
    "dilution":      0xC0392B,  # dark red
    "lookup":        0x00B4D8,  # cyan
    "grant":         0xF4D03F,  # gold
}


# ── Internal helpers ───────────────────────────────────────────────────────────

def _post(channel: str, embed: dict, components: list | None = None) -> None:
    url = _WEBHOOK
    if not url:
        return
    embed["color"]     = COLORS[channel]
    embed["timestamp"] = datetime.now(timezone.utc).isoformat()
    payload: dict = {"embeds": [embed]}
    if components:
        payload["components"] = components
    resp = requests.post(url, json=payload, timeout=10)
    resp.raise_for_status()


def _pa_field(market: dict, notable_only: bool = False) -> dict | None:
    """Build a Price Action embed field, or None if no data."""
    from data.market import price_action_summary
    lines, notable = price_action_summary(market)
    if not lines:
        return None
    if notable_only and not notable:
        return None
    return {
        "name":   "Price Action" + (" ⚡" if notable else ""),
        "value":  "  ·  ".join(lines),
        "inline": False,
    }


# ── Alert types ────────────────────────────────────────────────────────────────

# ── Flag context (shared by every ticker-bearing alert) ───────────────────────

def _flag(ticker, market=None, score=None, kind="alert", company=""):
    """
    Record this alert and return the "Since First Flag" field, if any.

    Called by every alert that names a ticker. Centralised deliberately: the
    first version of flag tracking was wired into individual scanners and only
    three of fourteen alert paths ever recorded anything, so a heavily-alerted
    ticker like RCG accumulated no history at all.

    Order matters — the field is built from the record as it stood BEFORE this
    alert, so a card never cites itself as its own prior history.
    """
    from data import performance
    market = market or {}
    price  = market.get("price")
    field  = performance.flag_field(ticker, price)
    performance.note_alert(ticker, price, score, kind, company)
    return field


# Acronyms .title() would otherwise mangle — "IV SMALLPOX" became "Iv Smallpox".
_KEEP_UPPER = {"IV", "R&D", "US", "USA", "IT", "DOD", "NASA", "HHS", "SBIR", "STTR",
               "AI", "ML", "GPS", "UAV", "III", "II", "IDIQ", "BPA", "NAICS", "PSC"}


def _smart_title(text):
    """Title-case a government description without destroying its acronyms."""
    if not text:
        return ""
    out = []
    for w in str(text).split():
        core = w.strip("(),;:")
        out.append(w if core.upper() in _KEEP_UPPER and core.isupper() else w.title())
    return " ".join(out)


def _quiet_market(ticker):
    """
    Market data for an alert type that was not given any.

    Cluster and activist alerts carry no Finviz payload, but the flag record
    needs a price. get_market_data is TTL-cached, so in practice this reuses
    what another scanner already fetched this cycle rather than adding a call.
    """
    try:
        from data.market import get_market_data
        return get_market_data(ticker) or {}
    except Exception:
        return {}


def _gate(ticker, kind, score=None):
    """
    Channel volume guard. False means "do not post this".

    Checked at the top of every ticker-bearing alert so no scanner can flood the
    channel by re-detecting the same thing on consecutive scans. Alerts without
    a ticker are never gated.
    """
    from data import performance
    ok, why = performance.should_post(ticker, kind, score)
    if not ok:
        print(f"  [alert] suppressed {kind} for {ticker}: {why}")
    return ok


def _append_flag(fields, ticker, market=None, score=None, kind="alert", company=""):
    f = _flag(ticker, market, score, kind, company)
    if f:
        fields.append(f)
    return fields


def post_insider_buy(
    ticker: str,
    filing: dict,
    details: dict,
    txn: dict,
    market: dict | None = None,
    score: int | None = None,
    sig_factors: list[str] | None = None,
) -> None:
    is_big  = txn["value"] >= 500_000
    is_plan = details["is_10b5_plan"]

    plan_line = (
        "📋 Pre-scheduled 10b5-1 plan"
        if is_plan else
        "✅ Open market purchase — not a 10b5-1 plan"
    )

    description = (
        f"**{details['owner_name']}** ({details['role']}) bought "
        f"**{_fmt_usd(txn['value'])}** of **${ticker}**\n"
        f"> {plan_line}"
    )

    fields = [
        {"name": "Shares",  "value": f"{txn['shares']:,.0f}",   "inline": True},
        {"name": "Price",   "value": f"${txn['price']:.2f}",    "inline": True},
        {"name": "Value",   "value": f"**{_fmt_usd(txn['value'])}**{'  🔥' if is_big else ''}", "inline": True},
    ]

    if score is not None:
        fields.insert(0, {
            "name":   "Significance",
            "value":  _score_bar(score),
            "inline": False,
        })
    if sig_factors:
        fields.append({
            "name":   "Why",
            "value":  "\n".join(f"• {f}" for f in sig_factors),
            "inline": False,
        })

    if market:
        pa = _pa_field(market)
        if pa:
            fields.append(pa)

    embed = {
        "author":      {"name": details["company"]},
        "title":       f"{'🔥 Large ' if is_big else ''}Insider Buy — ${ticker}",
        "url":         filing["link"],
        "description": description,
        "fields":      fields,
        "footer":      {"text": f"Filed {filing['filed']} · {filing['accession']}"},
    }
    _post("insider_buy", embed, _buttons(
        ("📄 View Filing", filing["link"]),
        ("📊 Finviz", f"https://finviz.com/quote.ashx?t={ticker}"),
    ))


def post_insider_sell(
    ticker: str,
    filing: dict,
    details: dict,
    txn: dict,
    market: dict | None = None,
    score: int | None = None,
    sig_factors: list[str] | None = None,
) -> None:
    if not _gate(ticker, "insider_sell", score):
        return
    is_plan          = details["is_10b5_plan"]
    is_exercise_dump = txn.get("is_exercise_dump", False)
    pct_sold         = txn.get("pct_sold") or 0.0

    if is_exercise_dump:
        note_line = "🔄 Exercise-and-sell — likely vesting comp monetization"
    elif is_plan:
        note_line = "📋 Pre-scheduled 10b5-1 plan — routine, less actionable"
    else:
        note_line = "⚠️ Open market sale — not a 10b5-1 plan"

    pct_str = f" ({pct_sold:.0%} of position)" if pct_sold > 0 else ""

    description = (
        f"**{details['owner_name']}** ({details['role']}) sold "
        f"**{_fmt_usd(txn['value'])}** of **${ticker}**{pct_str}\n"
        f"> {note_line}"
    )

    fields = [
        {"name": "Shares", "value": f"{txn['shares']:,.0f}",         "inline": True},
        {"name": "Price",  "value": f"${txn['price']:.2f}",          "inline": True},
        {"name": "Value",  "value": f"**{_fmt_usd(txn['value'])}**", "inline": True},
    ]

    if score is not None:
        tier_label = "Exceptional" if score >= 70 else "Strong" if score >= 50 else "Notable"
        tier_emoji = "💎" if score >= 70 else "🔥" if score >= 50 else "⭐"
        fields.insert(0, {
            "name":   f"Significance  ·  {tier_label}  {tier_emoji}",
            "value":  _score_bar(score),
            "inline": False,
        })
    if sig_factors:
        fields.append({
            "name":   "Why this matters",
            "value":  "\n".join(f"• {f}" for f in sig_factors),
            "inline": False,
        })

    if market:
        pa = _pa_field(market)
        if pa:
            fields.append(pa)

    _append_flag(fields, ticker, market, score, "insider_sell")

    embed = {
        "author":      {"name": details["company"]},
        "title":       f"📉 Insider Sale — ${ticker}",
        "url":         filing["link"],
        "description": description,
        "fields":      fields,
        "footer":      {"text": f"Filed {filing['filed']} · {filing['accession']}"},
    }
    _post("insider_sell", embed, _buttons(
        ("📄 View Filing", filing["link"]),
        ("📊 Finviz",      f"https://finviz.com/quote.ashx?t={ticker}"),
    ))


def post_cluster_sell(ticker: str, company: str, sells: list[dict], edgar_url: str) -> None:
    if not _gate(ticker, "cluster_sell", None):
        return
    total = sum(s["value"] for s in sells)

    sell_lines = "\n".join(
        f"• **{s['role']}** {s['owner_name']} — {_fmt_usd(s['value'])} on {s['date']}"
        for s in sells
    )

    embed = {
        "author":      {"name": company},
        "title":       f"🔴 Cluster Sell — ${ticker}",
        "url":         edgar_url,
        "description": (
            f"**{len(sells)} insiders** sold a combined **{_fmt_usd(total)}** "
            f"in open-market transactions within the cluster window.\n\n{sell_lines}"
        ),
        "footer": {"text": f"Cluster detected — {ticker}"},
    }
    # Flag context. Cluster alerts previously recorded nothing, which is why
    # a repeatedly-clustered ticker never built up any history.
    _fld = _flag(ticker, _quiet_market(ticker), None, "cluster_sell", company)
    if _fld:
        embed.setdefault("fields", []).append(_fld)

    _post("cluster_sell", embed, _buttons(
        ("📄 SEC Filings", edgar_url),
        ("📊 Finviz",      f"https://finviz.com/quote.ashx?t={ticker}"),
    ))


def post_cluster_buy(ticker: str, company: str, buys: list[dict], edgar_url: str) -> None:
    if not _gate(ticker, "cluster", None):
        return
    total = sum(b["value"] for b in buys)

    buy_lines = "\n".join(
        f"• **{b['role']}** {b['owner_name']} — {_fmt_usd(b['value'])} on {b['date']}"
        for b in buys
    )

    embed = {
        "author":      {"name": company},
        "title":       f"🔴 Cluster Buy — ${ticker}",
        "url":         edgar_url,
        "description": (
            f"**{len(buys)} insiders** bought a combined **{_fmt_usd(total)}** "
            f"within the cluster window.\n\n{buy_lines}"
        ),
        "footer": {"text": f"Cluster detected — {ticker}"},
    }
    # Flag context. Cluster alerts previously recorded nothing, which is why
    # a repeatedly-clustered ticker never built up any history.
    _fld = _flag(ticker, _quiet_market(ticker), None, "cluster", company)
    if _fld:
        embed.setdefault("fields", []).append(_fld)

    _post("cluster_buy", embed, _buttons(
        ("📄 SEC Filings", edgar_url),
        ("📊 Finviz", f"https://finviz.com/quote.ashx?t={ticker}"),
    ))


def post_squeeze(
    ticker: str,
    score: int,
    market: dict,
    borrow_rate: float | None,
    factors: list[str],
) -> None:
    if not _gate(ticker, "squeeze", score):
        return
    factor_text = (
        "\n".join(f"• {f}" for f in factors)
        if factors else
        "No individual factors triggered"
    )

    short_pct  = market.get("short_pct_float")
    dtc        = market.get("short_ratio")
    float_sh   = market.get("float_shares")
    insiders   = market.get("held_pct_insiders")

    fields = [
        {"name": "Score",         "value": _score_bar(score),                                         "inline": False},
        {"name": "Short Float",   "value": f"{short_pct:.0%}"   if short_pct  else "N/A",             "inline": True},
        {"name": "Days to Cover", "value": f"{dtc:.1f}"         if dtc        else "N/A",             "inline": True},
        {"name": "Borrow Rate",   "value": f"{borrow_rate:.1%}" if borrow_rate else "N/A",            "inline": True},
        {"name": "Float",         "value": f"{float_sh/1e6:.1f}M" if float_sh else "N/A",             "inline": True},
        {"name": "Insider Own",   "value": f"{insiders:.0%}"    if insiders   else "N/A",             "inline": True},
        {"name": "Price",         "value": f"${market['price']:.2f}" if market.get("price") else "N/A", "inline": True},
        {"name": "Factors",       "value": factor_text,                                                "inline": False},
    ]

    pa = _pa_field(market)
    if pa:
        fields.append(pa)

    _append_flag(fields, ticker, market, score, "squeeze")

    embed = {
        "title":  f"🟠 Squeeze Setup — ${ticker}",
        "url":    f"https://finviz.com/quote.ashx?t={ticker}",
        "fields": fields,
        "footer": {"text": "Composite short squeeze signal"},
    }
    _post("squeeze", embed, _buttons(
        ("📊 Finviz",      f"https://finviz.com/quote.ashx?t={ticker}"),
        ("💸 iborrowdesk", f"https://iborrowdesk.com/report/{ticker}"),
    ))


def post_high_borrow(ticker: str, rate: float, market: dict) -> None:
    if not _gate(ticker, "high_borrow", None):
        return
    short_pct = market.get("short_pct_float")
    float_sh  = market.get("float_shares")

    _extra = _flag(ticker, market, None, "high_borrow")

    embed = {
        "title":       f"💸 High Borrow Rate — ${ticker}",
        "url":         f"https://iborrowdesk.com/report/{ticker}",
        "description": (
            f"Annualized borrow fee for **${ticker}** has spiked to **{rate:.1%}**.\n"
            "> High borrow cost makes short positions expensive to maintain."
        ),
        "fields": [
            {"name": "Borrow Rate", "value": f"**{rate:.1%}**",                                 "inline": True},
            {"name": "Short Float", "value": f"{short_pct:.0%}" if short_pct else "N/A",        "inline": True},
            {"name": "Float",       "value": f"{float_sh/1e6:.1f}M" if float_sh else "N/A",     "inline": True},
        ],
        "footer": {"text": "Source: iborrowdesk.com (Interactive Brokers data)"},
    }
    _post("high_borrow", embed, _buttons(
        ("💸 iborrowdesk", f"https://iborrowdesk.com/report/{ticker}"),
        ("📊 Finviz",      f"https://finviz.com/quote.ashx?t={ticker}"),
    ))


def post_discovery(
    ticker: str,
    entry: dict,
    details: dict,
    txn: dict,
    market: dict,
    filters: dict,
    is_director_special: bool = False,
    score: int | None = None,
    sig_factors: list[str] | None = None,
) -> None:
    cap     = market.get("market_cap")
    float_  = market.get("float_shares")
    price   = market.get("price")
    short   = market.get("short_pct_float")
    sector  = market.get("sector", "")

    is_plan = details["is_10b5_plan"]
    if _extra:
        embed["fields"].append(_extra)
    plan_line = (
        "📋 Pre-scheduled 10b5-1 plan"
        if is_plan else
        "✅ Open market — not a 10b5-1 plan"
    )

    if is_director_special:
        title       = f"🎯 Director Buy — ${ticker}"
        extra_line  = f"\n> 🎯 Micro-cap director buy" + (f" · {short:.0%} short interest" if short else "")
    else:
        title       = f"🔍 Discovery — ${ticker}"
        extra_line  = ""

    description = (
        f"**{details['owner_name']}** ({details['role']}) bought "
        f"**{_fmt_usd(txn['value'])}** of **${ticker}** at {details['company']}.\n"
        f"> {plan_line}{extra_line}"
    )

    fields = [
        {"name": "Market Cap", "value": _fmt_cap(cap),                           "inline": True},
        {"name": "Float",      "value": f"{float_/1e6:.1f}M" if float_ else "N/A", "inline": True},
        {"name": "Price",      "value": f"${price:.2f}"       if price  else "N/A", "inline": True},
    ]

    if short:
        fields.append({"name": "Short Float", "value": f"{short:.0%}", "inline": True})
    if sector:
        fields.append({"name": "Sector",      "value": sector,          "inline": True})

    if score is not None:
        fields.append({
            "name":   "Significance",
            "value":  _score_bar(score),
            "inline": False,
        })
    if sig_factors:
        fields.append({
            "name":   "Why",
            "value":  "\n".join(f"• {f}" for f in sig_factors),
            "inline": False,
        })

    pa = _pa_field(market)
    if pa:
        fields.append(pa)

    embed = {
        "author":      {"name": details["company"]},
        "title":       title,
        "url":         entry["link"],
        "description": description,
        "fields":      fields,
        "footer":      {"text": f"Filed {entry.get('filed', '?')} · {entry['accession']}"},
    }
    _post("discovery", embed, _buttons(
        ("📄 View Filing", entry["link"]),
        ("📊 Finviz",      f"https://finviz.com/quote.ashx?t={ticker}"),
    ))


def post_near_miss(
    ticker: str,
    entry: dict,
    details: dict,
    txn: dict,
    market: dict,
    score: int,
    min_score: int,
    sig_factors: list[str] | None = None,
) -> None:
    cap   = market.get("market_cap")
    price = market.get("price")
    short = market.get("short_pct_float")

    description = (
        f"**{details['owner_name']}** ({details['role']}) bought "
        f"**{_fmt_usd(txn['value'])}** of **${ticker}** at {details['company']}.\n"
        f"> Score **{score}/{min_score}** — just below your discovery threshold."
    )

    fields = [
        {"name": "Market Cap", "value": _fmt_cap(cap),               "inline": True},
        {"name": "Price",      "value": f"${price:.2f}" if price else "N/A", "inline": True},
        {"name": "Score",      "value": _score_bar(score),            "inline": False},
    ]
    if short:
        fields.append({"name": "Short Float", "value": f"{short:.0%}", "inline": True})
    if sig_factors:
        fields.append({
            "name":  "Factors",
            "value": "\n".join(f"• {f}" for f in sig_factors),
            "inline": False,
        })

    # Show prior history, but do NOT record a flag: a near miss is explicitly a
    # call we did not make, and counting it would corrupt the performance stats
    # with tickers SINSI never actually flagged.
    from data import performance as _perf
    _nm_flag = _perf.flag_field(ticker, market.get("price")) if _perf.prior_flag(ticker) else None

    embed = {
        "author":      {"name": details["company"]},
        "title":       f"🔎 Near Miss — ${ticker}",
        "url":         entry["link"],
        "description": description,
        "fields":      fields,
        "footer":      {"text": f"Filed {entry.get('filed', '?')} · raise /filter min score to see fewer of these"},
    }
    if _nm_flag:
        embed.setdefault("fields", []).append(_nm_flag)

    _post("discovery", embed, _buttons(
        ("📄 View Filing", entry["link"]),
        ("📊 Finviz",      f"https://finviz.com/quote.ashx?t={ticker}"),
    ))


def post_daily_summary(date: str, discoveries: list, near_misses: list) -> None:
    from alerts import _fmt_usd

    total = len(discoveries) + len(near_misses)
    if total == 0:
        description = "No insider buys passed the discovery filters today."
    else:
        description = (
            f"**{len(discoveries)}** discovery alert{'s' if len(discoveries) != 1 else ''} posted · "
            f"**{len(near_misses)}** near miss{'es' if len(near_misses) != 1 else ''}"
        )

    fields = []

    if discoveries:
        lines = []
        for d in discoveries:
            lines.append(f"**${d['ticker']}** — {d['role']} bought {_fmt_usd(d['buy'])} · score {d['score']}")
        fields.append({"name": "✅ Discoveries", "value": "\n".join(lines), "inline": False})

    if near_misses:
        lines = []
        for d in near_misses:
            lines.append(f"**${d['ticker']}** — {d['role']} bought {_fmt_usd(d['buy'])} · score {d['score']}")
        fields.append({"name": "🔎 Near Misses", "value": "\n".join(lines), "inline": False})

    embed = {
        "title":       f"📅 Daily Discovery Summary — {date}",
        "description": description,
        "fields":      fields,
        "footer":      {"text": "Market close summary · use /filter to adjust thresholds"},
    }
    _post("discovery", embed)


def post_dilution_warning(
    ticker: str,
    company: str,
    filing: dict,
    filing_url: str,
    market: dict | None = None,
    offering: dict | None = None,
) -> None:
    form     = filing["form"]
    market   = market   or {}
    offering = offering or {}

    if form in {"424B1", "424B2", "424B3", "424B4", "424B5", "424B7"}:
        title   = f"🚨 Active Offering — ${ticker}"
        why     = "A **424B prospectus** was filed — this means shares are being sold into the market **right now**."
    elif form in {"S-3", "S-3/A"}:
        title   = f"⚠️ Shelf Registration — ${ticker}"
        why     = "An **S-3 shelf registration** was filed — the company can sell shares at any point over the next 3 years. Watch for follow-on 424B filings."
    else:
        title   = f"⚠️ Offering Registration — ${ticker}"
        why     = f"An **{form}** registration statement was filed — a public share offering is likely coming."

    atm_note = " (at-the-market program — sold continuously into open market)" if offering.get("is_atm") else ""
    secondary_note = " (secondary — existing holders selling, **no new dilution**)" if offering.get("is_primary") is False else ""

    description = f"{why}{atm_note}{secondary_note}"

    fields = [
        {"name": "Form",  "value": form,            "inline": True},
        {"name": "Filed", "value": filing["filed"], "inline": True},
    ]

    # Offering size details
    proceeds  = offering.get("gross_proceeds")
    shares    = offering.get("shares_offered")
    price     = offering.get("price_per_share")
    mkt_price = market.get("price")
    cap       = market.get("market_cap")
    float_sh  = market.get("float_shares")
    shares_out = market.get("shares_outstanding") or (float_sh * 1.2 if float_sh else None)

    if proceeds:
        proceeds_str = _fmt_usd(proceeds)
        if cap and cap > 0:
            pct_cap = proceeds / cap
            proceeds_str += f"  ({pct_cap:.1%} of market cap)"
        fields.append({"name": "Gross Proceeds", "value": f"**{proceeds_str}**", "inline": False})

    if shares:
        shares_str = f"{shares:,.0f}"
        if shares_out and shares_out > 0:
            pct_dilution = shares / shares_out
            shares_str += f"  ({pct_dilution:.1%} of shares outstanding)"
        fields.append({"name": "Shares Offered", "value": shares_str, "inline": True})

    if price:
        price_str = f"${price:.2f}"
        if mkt_price and mkt_price > 0:
            discount = (mkt_price - price) / mkt_price
            if abs(discount) > 0.01:
                price_str += f"  ({abs(discount):.1%} {'discount' if discount > 0 else 'premium'} to market)"
        fields.append({"name": "Offering Price", "value": price_str, "inline": True})

    # Significance context
    sig_lines = []
    if proceeds and cap:
        pct = proceeds / cap
        if pct >= 0.30:
            sig_lines.append(f"⚠️ Offering is {pct:.0%} of market cap — **major dilution**")
        elif pct >= 0.10:
            sig_lines.append(f"Offering is {pct:.0%} of market cap — significant dilution")
        else:
            sig_lines.append(f"Offering is {pct:.0%} of market cap — moderate dilution")
    if price and mkt_price:
        discount = (mkt_price - price) / mkt_price
        if discount >= 0.10:
            sig_lines.append(f"⚠️ Offering priced at {discount:.0%} discount to market — aggressive terms")
        elif discount >= 0.05:
            sig_lines.append(f"Offering priced at {discount:.0%} discount to market")
    if offering.get("is_atm"):
        sig_lines.append("ATM program — dilution is gradual, not all-at-once")
    if not proceeds and not shares:
        sig_lines.append("Could not extract offering size — check the filing directly")

    if sig_lines:
        fields.append({
            "name":   "Significance",
            "value":  "\n".join(f"• {l}" for l in sig_lines),
            "inline": False,
        })

    embed = {
        "author":      {"name": company},
        "title":       title,
        "url":         filing_url,
        "description": description,
        "fields":      fields,
        "footer":      {"text": f"Accession: {filing['accession']}"},
    }
    _post("dilution", embed, _buttons(
        ("📄 View Filing", filing_url),
        ("📊 Finviz",      f"https://finviz.com/quote.ashx?t={ticker}"),
    ))


def update_watchlist_board(tickers: list[dict]) -> None:
    """
    Post or silently edit-in-place the watchlist status board.

    Uses a second webhook (DISCORD_WATCHLIST_WEBHOOK_URL) if set, otherwise
    falls back to the main alert webhook. Stores the Discord message ID in
    state/watchlist_msg_id.txt so subsequent calls edit instead of posting new.

    Ask the moderator to pin the message once after first post — after that
    the bot keeps it up to date automatically.
    """
    url = _WATCHLIST_WEBHOOK
    if not url:
        return

    embed = _build_watchlist_embed(tickers)

    # Try to edit the existing message first
    msg_id = _MSG_ID_FILE.read_text().strip() if _MSG_ID_FILE.exists() else ""
    if msg_id:
        try:
            resp = requests.patch(
                f"{url}/messages/{msg_id}",
                json={"embeds": [embed]},
                timeout=10,
            )
            if resp.status_code == 200:
                return
        except Exception:
            pass

    # No stored ID (or message was deleted) — post fresh and save the ID
    resp = requests.post(f"{url}?wait=true", json={"embeds": [embed]}, timeout=10)
    resp.raise_for_status()
    new_id = resp.json().get("id", "")
    if new_id:
        _MSG_ID_FILE.parent.mkdir(exist_ok=True)
        _MSG_ID_FILE.write_text(new_id)


def _build_watchlist_embed(tickers: list[dict]) -> dict:
    if not tickers:
        desc = "_No tickers on watchlist._\nAdd one with `python main.py --add TICKER`"
    else:
        lines = []
        for e in tickers:
            added   = e.get("added_date", "")
            ap      = e.get("added_price")
            detail  = f"added {added} at ${ap:.2f}" if (added and ap) else (f"added {added}" if added else "")
            suffix  = f"\n> {detail}" if detail else ""
            lines.append(f"**${e['ticker']}** — {e['name']}{suffix}")
        desc = "\n\n".join(lines)

    return {
        "title":       "📋 Watchlist",
        "description": desc,
        "color":       0x2C2F33,
        "footer":      {"text": f"{len(tickers)} ticker{'s' if len(tickers) != 1 else ''} · auto-updates on add/remove"},
        "timestamp":   datetime.now(timezone.utc).isoformat(),
    }


def post_lookup(
    ticker: str,
    company: str,
    market: dict,
    squeeze_score: int,
    squeeze_factors: list[str],
    borrow_rate: float | None,
    recent_txns: list[dict],
) -> None:
    price     = market.get("price")
    cap       = market.get("market_cap")
    float_sh  = market.get("float_shares")
    short_pct = market.get("short_pct_float")
    dtc       = market.get("short_ratio")
    insiders  = market.get("held_pct_insiders")
    sector    = market.get("sector", "")

    snapshot_parts = []
    if price:      snapshot_parts.append(f"${price:.2f}")
    if cap:        snapshot_parts.append(_fmt_cap(cap))
    if float_sh:   snapshot_parts.append(f"Float {float_sh/1e6:.1f}M")
    if short_pct:  snapshot_parts.append(f"Short {short_pct:.0%}")
    if dtc:        snapshot_parts.append(f"DTC {dtc:.1f}")
    if borrow_rate: snapshot_parts.append(f"Borrow {borrow_rate:.1%}")
    if insiders:   snapshot_parts.append(f"Insider own {insiders:.0%}")
    if sector:     snapshot_parts.append(sector)

    fields = [
        {
            "name":   "Squeeze Score",
            "value":  _score_bar(squeeze_score) + (
                "\n" + "\n".join(f"• {f}" for f in squeeze_factors)
                if squeeze_factors else "\nNo squeeze factors triggered"
            ),
            "inline": False,
        }
    ]

    if recent_txns:
        lines = []
        for t in recent_txns[:8]:
            direction = "BUY 🟢" if t["code"] == "P" else "SELL 🔴"
            lines.append(
                f"`{t['date']}`  **{t['role']}** {t['owner_name']}  "
                f"{direction}  {_fmt_usd(t['value'])}"
            )
        fields.append({
            "name":   "Recent Insider Activity (30 days)",
            "value":  "\n".join(lines),
            "inline": False,
        })
    else:
        fields.append({
            "name":   "Recent Insider Activity (30 days)",
            "value":  "No Form 4 filings in the last 30 days",
            "inline": False,
        })

    pa = _pa_field(market)
    if pa:
        fields.append(pa)

    embed = {
        "author":      {"name": company},
        "title":       f"🔍 Lookup — ${ticker}",
        "description": "  ·  ".join(snapshot_parts),
        "fields":      fields,
        "footer":      {"text": "On-demand lookup · not a watchlist ticker"},
    }
    _post("lookup", embed, _buttons(
        ("📊 Finviz",      f"https://finviz.com/quote.ashx?t={ticker}"),
        ("📄 SEC Filings",  f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&company={ticker}&type=4&dateb=&owner=include&count=10"),
    ))


def post_activist(ticker: str, company: str, filing: dict) -> None:
    if not _gate(ticker, "activist", None):
        return
    embed = {
        "author":      {"name": company},
        "title":       f"🔵 Activist Filing — ${ticker}",
        "url":         filing["link"],
        "description": (
            f"**{filing['filer']}** filed a **{filing['form_type']}** on {company}.\n"
            "> This signals a stake exceeding **5%** of outstanding shares.\n"
            "> Activist investors often push for strategic changes."
        ),
        "fields": [
            {"name": "Form",   "value": filing["form_type"], "inline": True},
            {"name": "Filer",  "value": filing["filer"],     "inline": True},
            {"name": "Filed",  "value": filing["filed"],     "inline": True},
        ],
        "footer": {"text": f"Accession: {filing['accession']}"},
    }
    _post("activist", embed, _buttons(
        ("📄 View Filing", filing["link"]),
        ("📊 Finviz",      f"https://finviz.com/quote.ashx?t={ticker}"),
    ))


# ── Smart Money Confluence (SINSI × TINA bridge) ──────────────────────────────

def post_confluence(
    ticker:       str,
    company:      str,
    filing:       dict,
    details:      dict,
    txn:          dict,
    score:        int,
    institutions: list[dict],
) -> None:
    """Fire when an insider buy on a SINSI watchlist ticker is ALSO held by TINA funds.

    institutions: list from tina_bridge.get_institutional_holdings()
    """
    total_inst = sum(h["value_usd"] for h in institutions)
    inst_lines = "\n".join(
        f"• **{h['fund']}** — {_fmt_usd(h['value_usd'])} ({h['weight_pct']:.2f}% of book) · {h['quarter']}"
        for h in sorted(institutions, key=lambda x: x["value_usd"], reverse=True)
    )
    n = len(institutions)

    _extra = _flag(ticker, _quiet_market(ticker), None, "activist", company)

    embed = {
        "author": {"name": company},
        "title":  f"🔥 Smart Money Confluence — ${ticker}",
        "description": (
            f"**Insider buy** (score {score}) **+** "
            f"**{n}** institutional holder{'s' if n > 1 else ''} align on **${ticker}**.\n\n"
            f"**Insider:** {details['owner_name']} ({details['role']}) "
            f"bought {_fmt_usd(txn['value'])} · {filing['filed']}\n\n"
            f"**Institutional exposure ({_fmt_usd(total_inst)} combined):**\n{inst_lines}"
        ),
        "fields": [
            {
                "name":   "Signal strength",
                "value":  f"Insider score **{score}/100** · **{n}** TINA fund{'s' if n != 1 else ''}",
                "inline": False,
            },
        ],
        "footer": {"text": f"SINSI × TINA · {filing['accession']}"},
    }
    COLORS["confluence"] = 0xFF9F00  # amber-gold
    _post("confluence", embed, _buttons(
        ("📄 Filing",   filing["link"]),
        ("📊 Finviz",   f"https://finviz.com/quote.ashx?t={ticker}"),
    ))


# ── Activist filing on a TINA-held ticker (13D/G fast lane) ───────────────────

def post_activist_tina(
    ticker:       str,
    company:      str,
    filing:       dict,
    institutions: list[dict],
) -> None:
    """Fire when an activist 13D/13G is filed on a stock that TINA's institutions hold.

    institutions: list from tina_bridge.get_all_tina_tickers()[ticker]
    if _extra:
        embed["fields"].append(_extra)
    """
    total_inst = sum(h["value_usd"] for h in institutions)
    inst_lines = "\n".join(
        f"• **{h['fund']}** — {_fmt_usd(h['value_usd'])} ({h['weight_pct']:.2f}% of book)"
        for h in sorted(institutions, key=lambda x: x["value_usd"], reverse=True)
    )
    n = len(institutions)

    embed = {
        "author": {"name": company},
        "title":  f"🔵 Activist + Institutional — ${ticker}",
        "url":    filing["link"],
        "description": (
            f"**{filing['filer']}** filed a **{filing['form_type']}** (5%+ stake), and "
            f"**{n}** followed institution{'s' if n > 1 else ''} "
            f"already hold **${ticker}**.\n\n"
            f"**Institutional holders ({_fmt_usd(total_inst)} combined):**\n{inst_lines}"
        ),
        "fields": [
            {"name": "Form",   "value": filing["form_type"], "inline": True},
            {"name": "Filer",  "value": filing["filer"],     "inline": True},
            {"name": "Filed",  "value": filing["filed"],     "inline": True},
        ],
        "footer": {"text": f"13D/G fast lane · SINSI × TINA · {filing['accession']}"},
    }
    COLORS["activist_tina"] = 0x1F8EF1  # brighter blue than standard activist
    _post("activist_tina", embed, _buttons(
        ("📄 View Filing", filing["link"]),
        ("📊 Finviz",      f"https://finviz.com/quote.ashx?t={ticker}"),
    ))


def post_grant_alert(
    award: dict,
    on_watchlist: bool = False,
    ticker: str | None = None,
    score: int | None = None,
    factors: list[str] | None = None,
    market: dict | None = None,
    confidence: str = "none",
    detail: dict | None = None,
) -> None:
    """Post a federal contract/grant award to the grants Discord channel.

    The card leads with the resolved ticker and the award's size relative to
    that company, because absolute award dollars say almost nothing on their
    own — a $700M award to Regeneron is 0.8% of the company while a $627M award
    to SIGA is three times its entire market cap.
    """
    if not _GRANTS_WEBHOOK:
        return

    award_id    = award.get("Award ID", "N/A")
    recipient   = award.get("Recipient Name") or "Unknown Recipient"
    amount      = award.get("Award Amount")
    agency      = award.get("Awarding Agency") or award.get("Awarding Sub Agency") or "Unknown Agency"
    sub_agency  = award.get("Awarding Sub Agency") or ""
    award_type  = award.get("Award Type") or "Award"
    description = award.get("Description") or ""
    start_date  = award.get("Start Date") or ""
    internal_id = award.get("generated_internal_id") or ""

    is_contract = award_type.upper() in ("A", "B", "C", "D") or "CONTRACT" in award_type.upper()
    type_label  = "Contract" if is_contract else "Grant/Agreement"

    amount_str  = _fmt_usd(amount) if amount else "N/A"
    market      = market or {}
    factors     = factors or []

    if score is not None:
        from data.grant_score import tier
        tier_label, tier_emoji = tier(score)
    else:
        tier_label, tier_emoji = "", ""

    title_flag = " ⭐ WATCHLIST" if on_watchlist else ""
    if ticker:
        title = f"{tier_emoji or '🏛️'} Federal {type_label} — ${ticker}{title_flag}"
    else:
        title = f"🏛️ New Federal {type_label}{title_flag}"

    fields = []
    if score is not None:
        fields.append({
            "name":   f"Significance  ·  {tier_label}  {tier_emoji}",
            "value":  _score_bar(score),
            "inline": False,
        })

    fields += [
        {"name": "Recipient",   "value": recipient,  "inline": True},
        {"name": "Amount",      "value": amount_str, "inline": True},
        {"name": "Agency",      "value": agency,     "inline": True},
    ]

    # Size relative to the company — the number that decides whether this moves
    # the stock at all. Revenue leads because it is the more concrete measure of
    # what the award means operationally.
    cap = market.get("market_cap")
    rev = market.get("revenue")
    if ticker and (cap or rev):
        from data.grant_score import annualised_value
        annual, yrs = annualised_value(award)
        bits = []
        if rev:
            bits.append(f"**{annual / rev:.0%}** of annual revenue")
        if cap:
            bits.append(f"**{annual / cap:.0%}** of market cap")
        line = f"Annualised **{_fmt_usd(annual)}/yr** = " + " · ".join(bits)
        if rev:
            line += f"\nRevenue **{_fmt_cap(rev)}** · Cap **{_fmt_cap(cap)}**" if cap else ""
        fields.append({"name": "Vs Company", "value": line, "inline": False})

    # Term. A headline figure spread over decades is a completely different
    # proposition from the same figure over three years, and the raw amount
    # gives no hint which it is.
    end_date = award.get("End Date")
    if start_date and end_date:
        from data.grant_score import annualised_value
        _, yrs = annualised_value(award)
        term = f"{start_date} → {end_date}"
        if yrs:
            term += f"  ·  **{yrs:.1f} years**"
        fields.append({"name": "Period of Performance", "value": term, "inline": False})

    # How much has actually been paid out. An award is a ceiling until spent.
    outlays = award.get("Total Outlays")
    if outlays is not None and amount:
        pct = outlays / amount if amount else 0
        note = (" — barely started" if pct < 0.05
                else " — nearly complete" if pct >= 0.9 else "")
        fields.append({
            "name":   "Spent So Far",
            "value":  f"{_fmt_usd(outlays)} of {_fmt_usd(amount)} (**{pct:.0%}**){note}",
            "inline": True,
        })

    ctype = award.get("Contract Award Type")
    if ctype:
        fields.append({"name": "Award Type", "value": str(ctype).title(), "inline": True})

    # ── Detail-endpoint fields ────────────────────────────────────────────────
    # Everything below comes from the per-award endpoint and is unavailable in
    # search results. Competition in particular changes how an award reads: a
    # contract nobody else bid on is far more likely to renew.
    detail = detail or award.get("_detail") or {}
    if detail:
        comp = []
        offers = detail.get("offers_received")
        if offers is not None:
            comp.append(f"**{offers}** bidder(s)")
        if detail.get("extent_competed_desc"):
            comp.append(detail["extent_competed_desc"].title())
        if detail.get("pricing"):
            comp.append(detail["pricing"].title())
        sa = (detail.get("set_aside") or "").strip().rstrip(".")
        if sa and "NO SET ASIDE" not in sa.upper():
            comp.append(f"Set-aside: {sa.title()}")
        if comp:
            fields.append({"name": "Competition", "value": " · ".join(comp), "inline": False})

        money = []
        if detail.get("base_and_options") and detail.get("base_exercised") is not None:
            tot, used = detail["base_and_options"], detail["base_exercised"]
            if tot and tot > 0 and abs(tot - used) > 1:
                money.append(f"Exercised {_fmt_usd(used)} of {_fmt_usd(tot)} ceiling "
                             f"(**{used/tot:.0%}**)")
        if detail.get("subaward_count"):
            money.append(f"{detail['subaward_count']} sub-award(s)")
        if money:
            fields.append({"name": "Options & Sub-awards", "value": " · ".join(money),
                           "inline": False})

        where = []
        if detail.get("pop_city") or detail.get("pop_state"):
            where.append("Work performed in **"
                         + ", ".join(x for x in (detail.get("pop_city"),
                                                 detail.get("pop_state")) if x) + "**")
        if detail.get("recipient_city") or detail.get("recipient_state"):
            where.append("HQ " + ", ".join(x for x in (detail.get("recipient_city"),
                                                       detail.get("recipient_state")) if x))
        if where:
            fields.append({"name": "Location", "value": " · ".join(where), "inline": False})

        if detail.get("major_program"):
            fields.append({"name": "Programme",
                           "value": _smart_title(detail["major_program"]),
                           "inline": True})
        if detail.get("date_signed"):
            fields.append({"name": "Signed", "value": detail["date_signed"], "inline": True})
        if detail.get("uei"):
            fields.append({"name": "Entity ID (UEI)", "value": detail["uei"], "inline": True})
        parent = detail.get("parent_name")
        if parent and parent != detail.get("recipient_name"):
            fields.append({"name": "Corporate Parent", "value": parent, "inline": False})
        office = detail.get("awarding_office")
        if office:
            fields.append({"name": "Awarding Office", "value": office, "inline": False})

    # What the government is actually buying. PSC and NAICS separate a research
    # contract from commodity staffing on rows that otherwise look identical.
    psc   = (award.get("PSC") or {}) or {}
    naics = (award.get("NAICS") or {}) or {}
    # The detail endpoint carries the full three-level PSC hierarchy; the search
    # result has only the leaf. Prefer the richer form and fall back cleanly,
    # rather than rendering both and repeating NAICS twice.
    work = []
    if detail.get("psc_base"):
        work.append(f"**{_smart_title(detail['psc_base'])}**")
        if detail.get("psc_top"):
            work.append(f"↳ {_smart_title(detail['psc_top'])}"
                        + (f" › {detail['psc_mid']}" if detail.get("psc_mid") else ""))
        naics_line = detail.get("naics_base") or naics.get("description")
        if naics_line:
            work.append(f"{_smart_title(naics_line)} (NAICS {naics.get('code','')})".strip())
    else:
        if psc.get("description"):
            work.append(f"**{_smart_title(psc['description'])}** (PSC {psc.get('code','')})")
        if naics.get("description"):
            work.append(f"{_smart_title(naics['description'])} (NAICS {naics.get('code','')})")
    if work:
        fields.append({"name": "What Was Bought", "value": "\n".join(work), "inline": False})

    funding = award.get("Funding Agency")
    if funding and funding != agency:
        fields.append({"name": "Funded By", "value": funding, "inline": True})
    if confidence == "prefix":
        fields.append({
            "name":   "⚠️ Attribution",
            "value":  (f"Matched to **${ticker}** from a subsidiary/unit name — "
                       f"the award may sit in a division rather than move the parent."),
            "inline": False,
        })
    if sub_agency and sub_agency != agency:
        fields.append({"name": "Sub-Agency", "value": sub_agency, "inline": True})
    # Only when there is no End Date; otherwise Period of Performance covers it.
    if start_date and not award.get("End Date"):
        fields.append({"name": "Start Date", "value": start_date, "inline": True})
    if description:
        desc_short = description[:200] + "…" if len(description) > 200 else description
        fields.append({"name": "Description", "value": desc_short, "inline": False})

    if factors:
        fields.append({
            "name":   "Score Breakdown",
            "value":  "\n".join(f"• {f}" for f in factors),
            "inline": False,
        })

    # Corroborating disclosure. A USASpending row is an accounting record; an
    # 8-K is the company telling the market. Its absence is informative too —
    # a supposedly material award the company never disclosed is worth a second
    # look at whether it is really material. But absence has to be established
    # rather than assumed, so a lookup that failed is now reported as a failure
    # instead of being printed as a confirmed "never announced".
    #
    # Matched against the signing date, since that is when the company's
    # disclosure obligation attaches. The period of performance often starts
    # weeks later, and matching on it hid filings made on the day of signing.
    _UNAVAILABLE = {"status": "unavailable", "reason": "lookup error"}
    disclosure = _UNAVAILABLE
    if ticker:
        try:
            from data.company_news import nearest_disclosure
            disclosure = nearest_disclosure(
                ticker, detail.get("date_signed") or start_date)
        except Exception:
            disclosure = _UNAVAILABLE
    if disclosure["status"] == "found":
        # Read what the 8-K actually contains rather than inferring from its
        # date. Proximity alone is not evidence: SIGA filed an 8-K the same day
        # one of its award periods began and it was a quarterly-results filing,
        # which the card previously announced as "likely announces this award".
        try:
            from data.company_news import describe_8k
            info = describe_8k(disclosure["url"])
        except Exception:
            info = {"items": [], "summary": "", "contract_related": False}

        when = ("the same day the award was signed" if disclosure["gap_days"] == 0
                else f"{disclosure['gap_days']} day(s) from signing")
        lines = [f"8-K filed **{disclosure['filed']}** — {when}"]
        if info.get("items"):
            lines.append("· " + " · ".join(f"**Item {c}** {lbl}"
                                           for c, lbl in info["items"][:3]))
        if info.get("contract_related"):
            lines.append("✅ Contract-related — this likely covers the award")
        elif info.get("items"):
            lines.append("⚠️ Not contract-related — filed near the award date "
                         "but about something else")
        if info.get("summary"):
            lines.append(f"> {info['summary'][:320]}")
        lines.append(f"[Read the filing]({disclosure['url']})")
        fields.append({"name": "📑 Company Disclosure (8-K)",
                       "value": "\n".join(lines)[:1024], "inline": False})
    elif ticker and disclosure["status"] == "none":
        fields.append({
            "name":   "📑 Company Disclosure (8-K)",
            "value":  "No 8-K filed near the signing date — not yet announced, "
                      "or not deemed material by the company",
            "inline": False,
        })
    elif ticker:
        fields.append({
            "name":   "📑 Company Disclosure (8-K)",
            "value":  f"Could not check EDGAR ({disclosure.get('reason', 'unknown')}) "
                      "— this is not evidence either way",
            "inline": False,
        })

    # Recent company news, so the alert carries something to read rather than a
    # link to go and find it.
    if ticker:
        try:
            from data.company_news import recent_headlines
            heads = recent_headlines(ticker, 4)
        except Exception:
            heads = []
        if heads:
            fields.append({
                "name":  "📰 Recent News",
                "value": "\n".join(f"`{h['date']}` [{h['title'][:88]}]({h['url']})"
                                   for h in heads if h.get("url"))[:1024],
                "inline": False,
            })

    embed = {
        "title":     title,
        "color":     COLORS["grant"],
        "fields":    fields,
        "footer":    {"text": f"USASpending · {award_id}"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    buttons = []
    if internal_id:
        buttons.append(("📄 View Award", f"https://www.usaspending.gov/award/{internal_id}"))
    if ticker:
        buttons.append(("📊 Finviz", f"https://finviz.com/quote.ashx?t={ticker}"))
        from data.company_news import news_url, usaspending_recipient_url
        buttons.append(("📰 News", news_url(ticker)))
        recip = usaspending_recipient_url(award)
        if recip:
            buttons.append(("🏛️ All Federal Awards", recip))
    if disclosure["status"] == "found":
        buttons.append(("📑 8-K", disclosure["url"]))

    payload: dict = {"embeds": [embed]}
    if buttons:
        payload["components"] = _buttons(*buttons)
    requests.post(_GRANTS_WEBHOOK, json=payload, timeout=10).raise_for_status()
