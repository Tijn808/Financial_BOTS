"""
Discord slash command bot.

Runs alongside the scanner (main.py) as a separate process.
Users can type /lookup, /list, /scores, /filter, /add, /remove, /perf, /flagperf, /flagcaps directly in Discord.
Right-click any message containing $TICKER to run a lookup.

Requires DISCORD_BOT_TOKEN in .env.
Get one at: https://discord.com/developers/applications
"""

import asyncio
import json
import os
import re
import signal
import sys
import time
from pathlib import Path

if not Path("config.py").exists():
    print("ERROR: Run this from the sinsi/ directory.", file=sys.stderr)
    print("  cd sinsi && ../.venv/bin/python bot.py", file=sys.stderr)
    sys.exit(1)

import config

import discord
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ.get("DISCORD_BOT_TOKEN")

_raw_channel = os.environ.get("ALLOWED_CHANNEL_ID", "").strip()
ALLOWED_CHANNEL_ID: int | None = int(_raw_channel) if _raw_channel else None


def _check_channel(interaction: discord.Interaction) -> bool:
    if ALLOWED_CHANNEL_ID is None:
        return True
    return interaction.channel_id == ALLOWED_CHANNEL_ID


def _load_watchlist() -> dict:
    wl_file = Path("watchlist.json")
    return json.loads(wl_file.read_text()) if wl_file.exists() else {"tickers": []}


# ── Autocomplete ───────────────────────────────────────────────────────────────

async def _watchlist_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    try:
        tickers = _load_watchlist().get("tickers", [])
        return [
            app_commands.Choice(name=f"{e['ticker']} — {e['name'][:40]}", value=e["ticker"])
            for e in tickers
            if current.upper() in e["ticker"]
        ][:25]
    except Exception:
        return []


# ── Persistent add-to-watchlist button ────────────────────────────────────────

class AddToWatchlistView(discord.ui.View):
    def __init__(self, ticker: str):
        super().__init__(timeout=None)
        self.ticker = ticker

    @discord.ui.button(label="Add to watchlist", style=discord.ButtonStyle.green)
    async def add_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        loop = asyncio.get_event_loop()
        added_by = interaction.user.display_name
        msg = await loop.run_in_executor(None, _do_add, self.ticker, added_by)
        button.disabled = True
        await interaction.edit_original_response(view=self)
        await interaction.channel.send(msg)


# ── Remove: select menu + confirmation ────────────────────────────────────────

class RemoveConfirmView(discord.ui.View):
    def __init__(self, ticker: str):
        super().__init__(timeout=60)
        self.ticker = ticker

    @discord.ui.button(label="Yes, remove", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        loop = asyncio.get_event_loop()
        msg = await loop.run_in_executor(None, _do_remove, self.ticker)
        await interaction.edit_original_response(content="Done.", view=None)
        await interaction.channel.send(msg)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Cancelled.", view=None)


class RemoveSelectView(discord.ui.View):
    def __init__(self, tickers: list[dict]):
        super().__init__(timeout=120)
        options = [
            discord.SelectOption(
                label=e["ticker"],
                description=e["name"][:100],
                value=e["ticker"],
            )
            for e in tickers[:25]
        ]
        self.select = discord.ui.Select(
            placeholder="Choose a ticker to remove...",
            options=options,
        )
        self.select.callback = self._on_select
        self.add_item(self.select)

    async def _on_select(self, interaction: discord.Interaction):
        ticker = self.select.values[0]
        await interaction.response.edit_message(
            content=f"Remove **${ticker}** from the watchlist?",
            view=RemoveConfirmView(ticker),
        )


# ── Pagination ─────────────────────────────────────────────────────────────────

def _paginate(lines: list[str], per_page: int = 10) -> list[str]:
    pages = []
    for i in range(0, max(len(lines), 1), per_page):
        pages.append("\n".join(lines[i:i + per_page]))
    return pages


class PaginatedView(discord.ui.View):
    def __init__(self, pages: list[str]):
        super().__init__(timeout=120)
        self.pages = pages
        self.current = 0
        self._sync_buttons()

    def _sync_buttons(self):
        self.prev_btn.disabled = self.current == 0
        self.next_btn.disabled = self.current >= len(self.pages) - 1

    def _content(self) -> str:
        suffix = f"\n\n*Page {self.current + 1} of {len(self.pages)}*" if len(self.pages) > 1 else ""
        return self.pages[self.current] + suffix

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.current -= 1
        self._sync_buttons()
        await interaction.response.edit_message(content=self._content(), view=self)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.current += 1
        self._sync_buttons()
        await interaction.response.edit_message(content=self._content(), view=self)


# ── Filter modals + view ───────────────────────────────────────────────────────

def _parse_filter_number(s: str) -> float:
    s = s.upper().strip()
    mults = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}
    if s and s[-1] in mults:
        return float(s[:-1]) * mults[s[-1]]
    return float(s)


def _load_filters() -> dict:
    from scanners.discovery import load_filters
    return load_filters()


def _save_filters(filters: dict) -> None:
    Path("filters.json").write_text(json.dumps(filters, indent=2))


def _format_filters(filters: dict) -> str:
    cap = filters.get("market_cap", {})
    flt = filters.get("float", {})
    prc = filters.get("price", {})
    enabled = filters.get("enabled", True)
    score = filters.get("min_score", 30)
    tier = "Notable" if score < 50 else "Strong" if score < 70 else "Exceptional"
    return (
        f"**Discovery** {'✅ on' if enabled else '⛔ off'}\n\n"
        f"**Scoring & Size**\n"
        f"Min score: `{score}` ({tier}+)\n"
        f"Market cap: `${cap.get('min', 0)/1e6:.0f}M – ${cap.get('max', 0)/1e6:.0f}M`\n"
        f"Max float: `{flt.get('max', 0)/1e6:.0f}M shares`\n\n"
        f"**Price & Buy**\n"
        f"Price: `${prc.get('min', 0)} – ${prc.get('max', 0)}`\n"
        f"Min buy: `${filters.get('min_buy_value', 0):,}`\n\n"
        f"**Roles**\n"
        f"`{filters.get('roles', 'exec')}` "
        f"({'CEO/CFO/COO/CTO/President only' if filters.get('roles', 'exec') == 'exec' else 'all insiders including directors'})"
    )


class ScoringSizeModal(discord.ui.Modal, title="Scoring & Size Filters"):
    def __init__(self, filters: dict):
        super().__init__()
        cap = filters.get("market_cap", {})
        flt = filters.get("float", {})
        self.min_score = discord.ui.TextInput(
            label="Min Score (0–100)",
            default=str(filters.get("min_score", 30)),
            placeholder="30 = Notable+   50 = Strong+   70 = Exceptional only",
        )
        self.min_cap = discord.ui.TextInput(
            label="Min Market Cap",
            default=f"{cap.get('min', 10_000_000)/1e6:.0f}M",
            placeholder="e.g. 10M",
        )
        self.max_cap = discord.ui.TextInput(
            label="Max Market Cap",
            default=f"{cap.get('max', 500_000_000)/1e6:.0f}M",
            placeholder="e.g. 500M",
        )
        self.max_float = discord.ui.TextInput(
            label="Max Float Shares",
            default=f"{flt.get('max', 50_000_000)/1e6:.0f}M",
            placeholder="e.g. 50M",
        )
        for item in (self.min_score, self.min_cap, self.max_cap, self.max_float):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            filters = _load_filters()
            score = int(float(self.min_score.value))
            if not (0 <= score <= 100):
                await interaction.response.send_message("Min score must be 0–100.", ephemeral=True)
                return
            filters["min_score"] = score
            filters.setdefault("market_cap", {})["min"] = int(_parse_filter_number(self.min_cap.value))
            filters.setdefault("market_cap", {})["max"] = int(_parse_filter_number(self.max_cap.value))
            filters.setdefault("float",      {})["max"] = int(_parse_filter_number(self.max_float.value))
            _save_filters(filters)
            tier = "Notable" if score < 50 else "Strong" if score < 70 else "Exceptional"
            await interaction.response.send_message(
                f"Scoring & Size updated. Min score: **{score}** ({tier}+)", ephemeral=True
            )
        except Exception as e:
            await interaction.response.send_message(f"Error: {e}", ephemeral=True)


class PriceBuyModal(discord.ui.Modal, title="Price & Buy Filters"):
    def __init__(self, filters: dict):
        super().__init__()
        prc = filters.get("price", {})
        self.min_price = discord.ui.TextInput(
            label="Min Price ($)", default=str(prc.get("min", 1.0)), placeholder="e.g. 1",
        )
        self.max_price = discord.ui.TextInput(
            label="Max Price ($)", default=str(prc.get("max", 50.0)), placeholder="e.g. 50",
        )
        self.min_buy = discord.ui.TextInput(
            label="Min Buy Value ($)", default=str(filters.get("min_buy_value", 25_000)),
            placeholder="e.g. 25000 or 25K",
        )
        for item in (self.min_price, self.max_price, self.min_buy):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            filters = _load_filters()
            filters.setdefault("price", {})["min"] = float(self.min_price.value)
            filters.setdefault("price", {})["max"] = float(self.max_price.value)
            filters["min_buy_value"] = int(_parse_filter_number(self.min_buy.value))
            _save_filters(filters)
            await interaction.response.send_message("Price & Buy filters updated.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"Error: {e}", ephemeral=True)


class RolesDiscoveryModal(discord.ui.Modal, title="Roles & Discovery"):
    def __init__(self, filters: dict):
        super().__init__()
        self.roles = discord.ui.TextInput(
            label="Roles (exec or all)", default=filters.get("roles", "exec"),
            placeholder="exec = CEO/CFO/COO/CTO/President   all = includes directors",
        )
        self.enabled = discord.ui.TextInput(
            label="Discovery enabled (yes or no)",
            default="yes" if filters.get("enabled", True) else "no",
            placeholder="yes or no",
        )
        for item in (self.roles, self.enabled):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        roles_val   = self.roles.value.strip().lower()
        enabled_val = self.enabled.value.strip().lower()
        if roles_val not in ("exec", "all"):
            await interaction.response.send_message("Roles must be `exec` or `all`.", ephemeral=True)
            return
        if enabled_val not in ("yes", "no"):
            await interaction.response.send_message("Enabled must be `yes` or `no`.", ephemeral=True)
            return
        filters = _load_filters()
        filters["roles"]   = roles_val
        filters["enabled"] = enabled_val == "yes"
        _save_filters(filters)
        status = "enabled" if filters["enabled"] else "disabled"
        await interaction.response.send_message(
            f"Roles set to **{roles_val}**, discovery **{status}**.", ephemeral=True
        )


def _is_admin(interaction: discord.Interaction) -> bool:
    member = interaction.user
    return isinstance(member, discord.Member) and member.guild_permissions.administrator


class FilterView(discord.ui.View):
    def __init__(self, filters: dict):
        super().__init__(timeout=300)
        self.filters = filters

    @discord.ui.button(label="Scoring & Size", style=discord.ButtonStyle.primary)
    async def scoring_size(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only server admins can change filter settings.", ephemeral=True)
            return
        await interaction.response.send_modal(ScoringSizeModal(self.filters))

    @discord.ui.button(label="Price & Buy", style=discord.ButtonStyle.primary)
    async def price_buy(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only server admins can change filter settings.", ephemeral=True)
            return
        await interaction.response.send_modal(PriceBuyModal(self.filters))

    @discord.ui.button(label="Roles & Discovery", style=discord.ButtonStyle.secondary)
    async def roles_discovery(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only server admins can change filter settings.", ephemeral=True)
            return
        await interaction.response.send_modal(RolesDiscoveryModal(self.filters))

    @discord.ui.button(label="Reset Defaults", style=discord.ButtonStyle.danger)
    async def reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only server admins can change filter settings.", ephemeral=True)
            return
        from scanners.discovery import _default_filters
        _save_filters(_default_filters())
        await interaction.response.send_message("Filters reset to defaults.", ephemeral=True)


# ── Bot client ─────────────────────────────────────────────────────────────────

class SECBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await self.tree.sync()
        print("Slash commands synced")

    async def on_ready(self):
        print(f"Discord bot online: {self.user}")
        _post_status("🟢 **SINSI is online.** Alerts are active.")


client = SECBot()


# ── Blocking helpers ───────────────────────────────────────────────────────────

def _do_lookup(ticker: str) -> str:
    from data import edgar
    from data.market import calc_squeeze_score, get_borrow_rate, get_market_data
    import discord_bot as db

    result = edgar.resolve_ticker(ticker)
    if result is None:
        return f"Could not find **${ticker}** on EDGAR."
    cik, title = result

    try:
        market = get_market_data(ticker)
    except Exception:
        market = {}
    try:
        borrow = get_borrow_rate(ticker)
    except Exception:
        borrow = None

    market_cap = market.get("market_cap")
    if market_cap and market_cap >= config.SQUEEZE_SUPPRESS_CAP:
        score, factors = 0, []
    else:
        score, factors = calc_squeeze_score(market, borrow)

    txns: list[dict] = []
    try:
        filings = edgar.fetch_recent_form4s(cik, lookback_days=30)
        for f in filings[:config.LOOKUP_FILING_LIMIT]:
            details = edgar.fetch_form4_details(cik, f["accession"], f["primary_doc"])
            if not details:
                continue
            for txn in details["transactions"]:
                if txn["code"] == "P" and txn["acquired"] and txn["value"] > 0:
                    txns.append({**txn, "date": f["filed"],
                                 "owner_name": details["owner_name"],
                                 "role": details["role"]})
                elif txn["code"] == "S" and not txn["acquired"] and txn["value"] > 0:
                    txns.append({**txn, "date": f["filed"],
                                 "owner_name": details["owner_name"],
                                 "role": details["role"]})
            time.sleep(0.15)
    except Exception:
        pass

    db.post_lookup(ticker, title, market, score, factors, borrow, txns)
    return f"Lookup for **${ticker}** posted to the alerts channel."


def _do_add(ticker: str, added_by: str = "") -> str:
    from datetime import date
    from data import edgar
    from data.market import get_market_data
    import discord_bot as db

    wl_file = Path("watchlist.json")
    wl = json.loads(wl_file.read_text()) if wl_file.exists() else {"tickers": []}

    if any(e["ticker"] == ticker for e in wl["tickers"]):
        return f"**${ticker}** is already on the watchlist."

    result = edgar.resolve_ticker(ticker)
    if result is None:
        return f"Could not find **${ticker}** on EDGAR."
    cik, title = result

    added_price = None
    try:
        added_price = get_market_data(ticker).get("price")
    except Exception:
        pass

    entry = {
        "ticker":      ticker,
        "cik":         cik,
        "name":        title,
        "added_date":  date.today().isoformat(),
        "added_price": added_price,
    }
    if added_by:
        entry["added_by"] = added_by

    wl["tickers"].append(entry)
    wl_file.write_text(json.dumps(wl, indent=2))
    db.update_watchlist_board(wl["tickers"])

    price_info = f" at ${added_price:.2f}" if added_price else ""
    by_info    = f" (added by {added_by})" if added_by else ""
    return f"Added **${ticker}** ({title}){price_info}{by_info}"


def _do_remove(ticker: str) -> str:
    import discord_bot as db

    wl_file = Path("watchlist.json")
    if not wl_file.exists():
        return f"**${ticker}** is not on the watchlist."

    wl = json.loads(wl_file.read_text())
    before = len(wl["tickers"])
    wl["tickers"] = [e for e in wl["tickers"] if e["ticker"] != ticker]

    if len(wl["tickers"]) == before:
        return f"**${ticker}** is not on the watchlist."

    wl_file.write_text(json.dumps(wl, indent=2))
    db.update_watchlist_board(wl["tickers"])
    return f"Removed **${ticker}** from the watchlist."


def _do_perf() -> list[str]:
    from data.market import get_market_data

    wl = _load_watchlist()
    tickers = wl.get("tickers", [])
    if not tickers:
        return ["Watchlist is empty."]

    lines = []
    for entry in tickers:
        ticker      = entry["ticker"]
        added_price = entry.get("added_price")
        added_date  = entry.get("added_date", "?")
        try:
            price = get_market_data(ticker).get("price")
        except Exception:
            price = None

        add_str   = f"${added_price:.2f}" if added_price else "N/A"
        price_str = f"${price:.2f}"       if price       else "N/A"
        perf_str  = f"{(price - added_price) / added_price:+.1%}" if (price and added_price) else "N/A"

        lines.append(f"**${ticker}** — added {added_date} at {add_str}, now {price_str} ({perf_str})")
        time.sleep(1.1)

    return lines


def _fmt_bucket_line(label: str, b: dict) -> str:
    return (f"  {label:<16} n={b['n']:<3} avg {b['avg']:+.1%}  win {b['win_rate']:.0%}  "
            f"best {b['best']:+.1%}  worst {b['worst']:+.1%}")


def _do_flagperf() -> list[str]:
    """
    Performance summary across every ticker SINSI has ever flagged, broken out
    by signal type — plus a plain-language read of what has actually
    differentiated winners from losers so far.

    Live-refreshes price and market profile (float, insider ownership) for
    every flag, same as `main.py --flagged`; read-only, never writes state.json
    back (this process runs alongside the scanner, which owns that file).
    """
    import state as st
    from data.performance import (
        all_flags, bucket_rows, days_bucket, enrich_with_market,
        float_bucket, ownership_bucket, repeat_bucket,
    )

    state = st.load()
    if not all_flags(state):
        return ["Nothing flagged yet."]

    rows = enrich_with_market(state, refresh=True)
    if not rows:
        return ["Flags exist but none have a measurable price yet."]

    # Every bucket below reads from this same freshly-refreshed `rows` list.
    # aggregate_by(state, ...) exists too, but it recomputes change_pct from
    # stored last_price rather than the live price just fetched — mixing that
    # in here produced two sections of the same report disagreeing on the same
    # tickers' win rate (discovery showed 15% one way, 55%+ the other).
    def _kind_key(r):
        return r.get("first_kind")

    def _score_key(r):
        sc = r.get("first_score")
        if sc is None:
            return None
        return "70+" if sc >= 70 else "50-69" if sc >= 50 else "30-49" if sc >= 30 else "<30"

    wins = sum(1 for r in rows if r["change_pct"] > 0)
    avg  = sum(r["change_pct"] for r in rows) / len(rows)

    lines = [
        f"**SINSI flag performance** — {len(rows)} measurable flag(s)",
        f"Overall: avg {avg:+.1%} · win rate {wins / len(rows):.0%}",
        "",
        "**By signal type:**",
    ]
    by_kind = bucket_rows(rows, _kind_key)
    for k, b in sorted(by_kind.items(), key=lambda kv: -kv[1]["avg"]):
        lines.append(_fmt_bucket_line(k, b))

    lines += ["", "**By score band:**"]
    by_score = bucket_rows(rows, _score_key)
    order = {"70+": 0, "50-69": 1, "30-49": 2, "<30": 3}
    for k, b in sorted(by_score.items(), key=lambda kv: order.get(kv[0], 9)):
        lines.append(_fmt_bucket_line(k, b))

    lines += [
        "", "─" * 40,
        "**What's actually differentiating winners:**", "",
        "*Re-alerting (single vs. repeat) — by signal type:*",
    ]
    by_repeat = bucket_rows(rows, repeat_bucket)
    for k, b in sorted(by_repeat.items()):
        lines.append(_fmt_bucket_line(k, b))
    if any(k.endswith("/repeat") for k in by_repeat):
        lines.append(
            "  → accumulation/cluster tend to do *worse* the more an insider "
            "re-buys — the scorer currently rewards persistence, but repeat "
            "buying often means someone dollar-cost-averaging into a decline, "
            "not confirming a catalyst. discovery doesn't show this drop."
        )

    lines += ["", "*Float:*"]
    by_float = bucket_rows(rows, float_bucket)
    float_order = {"under_5m": 0, "5m_to_20m": 1, "20m_to_50m": 2, "over_50m": 3}
    for k, b in sorted(by_float.items(), key=lambda kv: float_order.get(kv[0], 9)):
        lines.append(_fmt_bucket_line(k, b))

    lines += ["", "*Prior insider ownership:*"]
    by_own = bucket_rows(rows, ownership_bucket)
    own_order = {"under_5pct": 0, "5_to_15pct": 1, "15_to_30pct": 2, "over_30pct": 3}
    for k, b in sorted(by_own.items(), key=lambda kv: own_order.get(kv[0], 9)):
        lines.append(_fmt_bucket_line(k, b))

    # Time since flag: does the call improve/decay the longer it's had to play
    # out? Included explicitly rather than left out, because it's the axis
    # most likely to look wrong on a young dataset — see the caveat below.
    lines += ["", "*Days since flag (does the call need time to play out?):*"]
    by_days = bucket_rows(rows, days_bucket)
    day_order = {"0_to_7d": 0, "8_to_14d": 1, "15d_plus": 2}
    for k, b in sorted(by_days.items(), key=lambda kv: day_order.get(kv[0], 9)):
        lines.append(_fmt_bucket_line(k, b))
    lines.append(
        "  → no clean trend yet — but every flag is under a month old, so this "
        "can't yet distinguish \"needs more time\" from \"no effect.\" Re-check "
        "once flags start clearing 30-60 days."
    )

    lines += [
        "", "─" * 40,
        "*Caveats: most buckets above are 10-30 tickers, several under 10 — "
        "directional, not proven. All flags fall in one ~3-week window "
        "(one market regime), so nothing here has been tested across different "
        "conditions yet.*",
    ]
    return lines


def _fmt_cap(cap: float | None) -> str:
    if not cap:
        return "cap ?"
    if cap >= 1e9:
        return f"${cap/1e9:.1f}B"
    return f"${cap/1e6:.0f}M"


def _do_flagcaps() -> list[str]:
    """
    Every flagged ticker, grouped by signal type and ranked largest-to-smallest
    market cap within each group — the per-ticker complement to /flagperf's
    aggregates. Answers "within cluster flags, is it the small caps or the
    large caps carrying the group?" rather than only the group average.
    """
    import state as st
    from data.performance import all_flags, enrich_with_market, group_sorted

    state = st.load()
    if not all_flags(state):
        return ["Nothing flagged yet."]

    rows = enrich_with_market(state, refresh=True)
    if not rows:
        return ["Flags exist but none have a measurable price yet."]

    groups = group_sorted(rows, group_key="first_kind", sort_key="market_cap", reverse=True)

    lines = ["**SINSI flags by market cap** — grouped by signal type, largest cap first", ""]
    for kind, group in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        wins = sum(1 for r in group if r["change_pct"] > 0)
        avg  = sum(r["change_pct"] for r in group) / len(group)
        lines.append(f"**{kind}** — n={len(group)}  avg {avg:+.1%}  win {wins/len(group):.0%}")
        for r in group:
            lines.append(
                f"  {r['ticker']:<7} {_fmt_cap(r['market_cap']):>7}  "
                f"score={r['first_score'] or 0:<3} {r['change_pct']:+6.1%}  "
                f"{r['days'] or 0:>3}d  x{r['alert_count']}"
            )
        lines.append("")

    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _do_scores() -> list[dict]:
    from data.market import calc_squeeze_score, get_borrow_rate, get_market_data

    wl = _load_watchlist()
    results = []
    for entry in wl.get("tickers", []):
        ticker = entry["ticker"]
        try:
            market = get_market_data(ticker)
            borrow = get_borrow_rate(ticker)
            score, factors = calc_squeeze_score(market, borrow)
            results.append({"ticker": ticker, "score": score, "factors": factors})
        except Exception:
            results.append({"ticker": ticker, "score": 0, "factors": []})
        time.sleep(1.2)
    return results


# ── Slash commands ─────────────────────────────────────────────────────────────

@client.tree.command(name="lookup", description="Post a snapshot for any ticker to the alerts channel")
@app_commands.describe(ticker="Ticker symbol, e.g. ONDS or AMPG")
@app_commands.autocomplete(ticker=_watchlist_autocomplete)
async def slash_lookup(interaction: discord.Interaction, ticker: str):
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "This command only works in the designated alerts channel.", ephemeral=True
        )
        return
    ticker = ticker.upper()
    try:
        await interaction.response.defer()
    except discord.errors.NotFound:
        return  # interaction expired before we could respond
    loop = asyncio.get_event_loop()
    msg = await loop.run_in_executor(None, _do_lookup, ticker)
    await interaction.followup.send(msg, view=AddToWatchlistView(ticker))


@client.tree.command(name="add", description="Add a ticker to the watchlist")
@app_commands.describe(ticker="Ticker symbol, e.g. ONDS")
async def slash_add(interaction: discord.Interaction, ticker: str):
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "This command only works in the designated alerts channel.", ephemeral=True
        )
        return
    ticker = ticker.upper()
    added_by = interaction.user.display_name
    await interaction.response.defer(ephemeral=False)
    loop = asyncio.get_event_loop()
    msg = await loop.run_in_executor(None, _do_add, ticker, added_by)
    await interaction.followup.send(msg)


@client.tree.command(name="remove", description="Remove a ticker from the watchlist")
async def slash_remove(interaction: discord.Interaction):
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "This command only works in the designated alerts channel.", ephemeral=True
        )
        return
    tickers = _load_watchlist().get("tickers", [])
    if not tickers:
        await interaction.response.send_message("Watchlist is empty.", ephemeral=True)
        return
    await interaction.response.send_message(
        "Select a ticker to remove:",
        view=RemoveSelectView(tickers),
        ephemeral=True,
    )


@client.tree.command(name="list", description="Show the current watchlist")
async def slash_list(interaction: discord.Interaction):
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "This command only works in the designated alerts channel.", ephemeral=True
        )
        return
    tickers = _load_watchlist().get("tickers", [])
    if not tickers:
        await interaction.response.send_message("Watchlist is empty.", ephemeral=True)
        return
    lines = [
        f"**${e['ticker']}** — {e['name']}" +
        (f" · added by {e['added_by']}" if e.get("added_by") else "")
        for e in tickers
    ]
    pages = _paginate(lines, per_page=10)
    pv    = PaginatedView(pages)
    if len(pages) > 1:
        await interaction.response.send_message(pv._content(), view=pv)
    else:
        await interaction.response.send_message(pv._content())


@client.tree.command(name="perf", description="Show price performance since each ticker was added")
async def slash_perf(interaction: discord.Interaction):
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "This command only works in the designated alerts channel.", ephemeral=True
        )
        return
    try:
        await interaction.response.defer()
    except discord.errors.NotFound:
        return
    loop  = asyncio.get_event_loop()
    lines = await loop.run_in_executor(None, _do_perf)
    pages = _paginate(lines, per_page=8)
    pv    = PaginatedView(pages)
    if len(pages) > 1:
        await interaction.followup.send(pv._content(), view=pv)
    else:
        await interaction.followup.send(pv._content())


@client.tree.command(name="flagperf", description="Performance summary of every SINSI flag, broken out by signal type")
async def slash_flagperf(interaction: discord.Interaction):
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "This command only works in the designated alerts channel.", ephemeral=True
        )
        return
    try:
        await interaction.response.defer()
    except discord.errors.NotFound:
        return
    loop  = asyncio.get_event_loop()
    lines = await loop.run_in_executor(None, _do_flagperf)
    pages = _paginate(lines, per_page=14)
    pv    = PaginatedView(pages)
    if len(pages) > 1:
        await interaction.followup.send(pv._content(), view=pv)
    else:
        await interaction.followup.send(pv._content())


@client.tree.command(name="flagcaps", description="Every SINSI flag, grouped by signal type and ranked by market cap")
async def slash_flagcaps(interaction: discord.Interaction):
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "This command only works in the designated alerts channel.", ephemeral=True
        )
        return
    try:
        await interaction.response.defer()
    except discord.errors.NotFound:
        return
    loop  = asyncio.get_event_loop()
    lines = await loop.run_in_executor(None, _do_flagcaps)
    pages = _paginate(lines, per_page=14)
    pv    = PaginatedView(pages)
    if len(pages) > 1:
        await interaction.followup.send(pv._content(), view=pv)
    else:
        await interaction.followup.send(pv._content())


@client.tree.command(name="scores", description="Show squeeze scores for all watchlist tickers")
async def slash_scores(interaction: discord.Interaction):
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "This command only works in the designated alerts channel.", ephemeral=True
        )
        return
    try:
        await interaction.response.defer()
    except discord.errors.NotFound:
        return
    loop    = asyncio.get_event_loop()
    results = await loop.run_in_executor(None, _do_scores)
    if not results:
        await interaction.followup.send("Watchlist is empty.")
        return
    lines = []
    for r in results:
        bar = "█" * (r["score"] // 10) + "░" * (10 - r["score"] // 10)
        lines.append(f"**${r['ticker']}**  {bar}  {r['score']}/100")
        for f in r["factors"]:
            lines.append(f"  • {f}")
        lines.append("")
    pages = _paginate(lines, per_page=15)
    pv    = PaginatedView(pages)
    if len(pages) > 1:
        await interaction.followup.send(pv._content(), view=pv)
    else:
        await interaction.followup.send(pv._content())


@client.tree.command(name="filter", description="View and change discovery filter settings")
async def slash_filter(interaction: discord.Interaction):
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "This command only works in the designated alerts channel.", ephemeral=True
        )
        return
    filters = _load_filters()
    await interaction.response.send_message(
        _format_filters(filters), view=FilterView(filters), ephemeral=True,
    )


# ── /discover ─────────────────────────────────────────────────────────────────

@client.tree.command(name="discover", description="Scan recent Form 4 filings for qualifying insider buys right now")
@app_commands.describe(hours="How many hours back to search (default 24, max 72)")
async def slash_discover(interaction: discord.Interaction, hours: int = 24):
    if not _check_channel(interaction):
        await interaction.response.send_message(
            "This command only works in the designated alerts channel.", ephemeral=True
        )
        return

    hours = max(1, min(hours, 72))
    await interaction.response.defer()
    await interaction.followup.send(
        f"🔍 **Scanning the last {hours}h of Form 4 filings...** This can take up to 30 seconds."
    )

    loop = asyncio.get_event_loop()

    def _run_discover():
        from scanners.discovery import _fetch_feed, load_filters, _is_qualifying_role, _passes_market_filters
        from data import edgar
        from data.score import calc_insider_score
        from datetime import datetime, timezone, timedelta
        import time as _time

        filters   = load_filters()
        cutoff_dt = datetime.now(timezone.utc) - timedelta(hours=hours)

        try:
            feed = _fetch_feed()
        except Exception as e:
            return [], f"EDGAR feed error: {e}"

        results   = []
        near      = []
        processed = 0

        for entry in feed:
            cik = entry.get("cik")
            if not cik:
                continue
            try:
                filings = edgar.fetch_recent_form4s(cik, lookback_days=max(3, hours // 24 + 1))
            except Exception:
                continue

            filing = next((f for f in filings if f["accession"] == entry["accession"]), None)
            if not filing:
                continue

            # Date check
            try:
                filed_dt = datetime.fromisoformat(filing["filed"]).replace(tzinfo=timezone.utc)
                if filed_dt < cutoff_dt:
                    continue
            except Exception:
                pass

            try:
                details = edgar.fetch_form4_details(cik, filing["accession"], filing["primary_doc"])
            except Exception:
                continue
            if not details:
                continue

            ticker = details.get("ticker") or ""
            if not ticker:
                continue

            if not _is_qualifying_role(details, filters.get("roles", "exec")):
                continue

            buys = [
                t for t in details.get("transactions", [])
                if t["code"] == "P" and t.get("acquired")
                and t["value"] >= filters.get("min_buy_value", 5000)
            ]
            if not buys:
                continue

            processed += 1
            try:
                passes, market = _passes_market_filters(ticker, filters)
            except Exception:
                continue

            best = max(buys, key=lambda t: t["value"])
            score, factors = calc_insider_score(best, details, market)

            entry_data = {
                "ticker":  ticker,
                "company": details["company"],
                "role":    details.get("role", "?"),
                "buy":     best["value"],
                "score":   score,
                "factors": factors,
                "filed":   filing["filed"],
                "passes":  passes,
            }

            if passes and score >= filters.get("min_score", 30):
                results.append(entry_data)
            elif score >= filters.get("min_score", 30) - 10:
                near.append(entry_data)

            _time.sleep(0.15)

        return results, near, processed

    try:
        outcome = await asyncio.wait_for(loop.run_in_executor(None, _run_discover), timeout=55)
    except asyncio.TimeoutError:
        await interaction.followup.send("Search timed out — try a shorter window (e.g. `/discover hours:6`).")
        return
    except Exception as e:
        await interaction.followup.send(f"Error during search: {e}")
        return

    if isinstance(outcome[0], str):
        await interaction.followup.send(outcome[0])
        return

    results, near, processed = outcome

    if not results and not near:
        await interaction.followup.send(
            f"No qualifying insider buys found in the last {hours}h "
            f"({processed} Form 4s checked against current filters).\n"
            "Try `/filter` to loosen the criteria, or a longer window."
        )
        return

    lines = []
    for r in sorted(results, key=lambda x: x["score"], reverse=True)[:10]:
        lines.append(
            f"🎯 **${r['ticker']}** — {r['role']} bought **${r['buy']:,.0f}** "
            f"· score {r['score']} · filed {r['filed']}"
        )
    for r in sorted(near, key=lambda x: x["score"], reverse=True)[:5]:
        lines.append(
            f"🟡 **${r['ticker']}** — {r['role']} bought **${r['buy']:,.0f}** "
            f"· score {r['score']} (near miss) · filed {r['filed']}"
        )

    embed = discord.Embed(
        title=f"🔍 Discovery Search — Last {hours}h",
        description="\n".join(lines),
        color=0x57f287 if results else 0xfee75c,
    )
    embed.set_footer(text=f"{len(results)} qualifying · {len(near)} near misses · {processed} Form 4s checked")
    await interaction.followup.send(embed=embed)


# ── Context menu: right-click any message containing $TICKER ──────────────────

@client.tree.context_menu(name="Lookup in SINSI")
async def context_lookup(interaction: discord.Interaction, message: discord.Message):
    tickers = re.findall(r'\$([A-Za-z]{1,5})', message.content)
    if not tickers:
        await interaction.response.send_message(
            "No ticker found. Messages need a `$TICKER` mention, e.g. `$ONDS`.",
            ephemeral=True,
        )
        return
    ticker = tickers[0].upper()
    await interaction.response.defer()
    loop = asyncio.get_event_loop()
    msg  = await loop.run_in_executor(None, _do_lookup, ticker)
    await interaction.followup.send(msg, view=AddToWatchlistView(ticker))


# ── Status webhook ─────────────────────────────────────────────────────────────

def _post_status(message: str) -> None:
    import requests
    url = os.environ.get("DISCORD_WEBHOOK_URL")
    if not url:
        return
    try:
        requests.post(url, json={"content": message}, timeout=5)
    except Exception:
        pass


# ── Entry point ────────────────────────────────────────────────────────────────

_OFFLINE_MSG = (
    "🔴 **SINSI has gone offline.** Alerts are paused.\n"
    "Slash commands won't respond until it's back. Spam Tijn to turn his PC on."
)
_offline_posted = False


def _post_offline() -> None:
    global _offline_posted
    if not _offline_posted:
        _offline_posted = True
        _post_status(_OFFLINE_MSG)


def _sigterm_handler(signum, frame):
    _post_offline()
    raise SystemExit(0)


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit(
            "DISCORD_BOT_TOKEN not set in .env\n"
            "Get one at: https://discord.com/developers/applications"
        )
    signal.signal(signal.SIGTERM, _sigterm_handler)
    try:
        client.run(TOKEN)
    finally:
        _post_offline()
