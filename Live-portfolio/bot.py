"""
Discord bot for the paper trading channel.

Members request trades; one person fills them from a queue and reports what she
actually got. The book keeps both prices, so the gap between the idea and the
execution is visible rather than assumed away.

The queue lives on a pinned board that is edited in place. Editing a Discord
message sends no notification, so the board is always current and always
silent; pings are rare and deliberate — see the background task at the bottom.

One process, one JSON file, no broker and no gateway.

    cd Live-portfolio && ../.venv/bin/python bot.py

Requires DISCORD_BOT_TOKEN and ALLOWED_CHANNEL_ID in .env. Point
ALLOWED_CHANNEL_ID at a channel of its own — the bot answers nowhere else.
"""

import asyncio
import os
import signal
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

if not Path("config.py").exists():
    print("ERROR: Run this from the Live-portfolio/ directory.", file=sys.stderr)
    print("  cd Live-portfolio && ../.venv/bin/python bot.py", file=sys.stderr)
    sys.exit(1)

import discord
from discord import app_commands
from dotenv import load_dotenv

import config
import feed
import lessons
import money
import paper
import risk
import textcmd

load_dotenv()
TOKEN = os.environ.get("DISCORD_BOT_TOKEN")

_raw_channel = os.environ.get("ALLOWED_CHANNEL_ID", "").strip()
ALLOWED_CHANNEL_ID: int | None = int(_raw_channel) if _raw_channel else None

_raw_guild = os.environ.get("DISCORD_GUILD_ID", "").strip()
GUILD_ID: int | None = int(_raw_guild) if _raw_guild else None

# --smoke connects, syncs, checks the channel, posts the board once and exits.
# Worth having because the first real run is otherwise the first time any of
# the Discord-facing code has ever executed.
SMOKE = "--smoke" in sys.argv

_ET = ZoneInfo("America/New_York")

COLORS = {
    "buy":     0x2ECC71,
    "sell":    0xE74C3C,
    "refused": 0xE67E22,
    "info":    0x95A5A6,
    "danger":  0xC0392B,
    "good":    0x27AE60,
    "bad":     0xC0392B,
    "queue":   0x5865F2,
}


# ── Permissions ───────────────────────────────────────────────────────────────

def _check_channel(interaction: discord.Interaction) -> bool:
    if ALLOWED_CHANNEL_ID is None:
        return True
    return interaction.channel_id == ALLOWED_CHANNEL_ID


# A message typed as an inline reply is type 19, not 0, and people reply
# constantly. Filtering to `default` alone silently dropped any request sent
# as a reply, live and on recovery both. Joins, pins and slash-command
# wrappers stay excluded, which is the point of filtering at all.
_HUMAN_MESSAGE = (discord.MessageType.default, discord.MessageType.reply)


def _has_role_name(user, role: str) -> bool:
    """
    Blank role means anyone, matching TRADER_ROLE's documented meaning.

    Note this is the opposite of how filling is gated: /fill fails closed on a
    blank role, because it moves a shared book. Reading and requesting do not.
    """
    if not role:
        return True
    if not isinstance(user, discord.Member):
        return False
    return any(r.name == role for r in user.roles)


def _has_role(interaction: discord.Interaction, role: str) -> bool:
    return _has_role_name(interaction.user, role)


def _is_trader(interaction: discord.Interaction) -> bool:
    return _has_role(interaction, config.TRADER_ROLE)


def _is_admin(interaction: discord.Interaction) -> bool:
    member = interaction.user
    return isinstance(member, discord.Member) and member.guild_permissions.administrator


def _is_filler(interaction: discord.Interaction) -> bool:
    """
    Whoever is putting the trades on. Admins count, so the book is never stuck.

    Note the asymmetry with _is_trader: a blank TRADER_ROLE opens trading to the
    channel, but a blank FILLER_ROLE grants nothing. Filling moves somebody
    else's book, so it fails closed — otherwise clearing the role would quietly
    let anyone in the channel book trades against other people's accounts.
    """
    if _is_admin(interaction):
        return True
    if config.FILLER_USER_ID and str(interaction.user.id) == str(config.FILLER_USER_ID):
        return True
    if not config.FILLER_ROLE:
        return False
    return _has_role(interaction, config.FILLER_ROLE)


async def _deny(interaction: discord.Interaction, message: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


async def _gate(interaction: discord.Interaction, *, need: str = "read") -> bool:
    if not _check_channel(interaction):
        await _deny(interaction, "This bot only works in its own trading channel.")
        return False
    if need == "trade" and not _is_trader(interaction):
        await _deny(
            interaction,
            f"You need the **{config.TRADER_ROLE}** role to request trades. "
            "Everything read-only is open to everyone.",
        )
        return False
    if need == "fill" and not _is_filler(interaction):
        await _deny(
            interaction,
            f"Only the **{config.FILLER_ROLE}** (or an admin) can fill or reject "
            "requests — she is the one actually putting them on.",
        )
        return False
    return True


# ── Formatting ────────────────────────────────────────────────────────────────

def _usd(v: float | None) -> str:
    """
    An amount in the currency the book is kept in.

    Named for what it used to be. Everything reaching here has already been
    converted by the feed, so this only has to pick the right sign.
    """
    return "—" if v is None else f"{money.symbol(config.BOOK_CURRENCY)}{v:,.2f}"


def _share(part: float, whole: float) -> str:
    """How big something is against the book. The whole point is not doing sums."""
    if not whole:
        return "—"
    return f"{part / whole * 100:,.1f}%"


def _cap_note(part: float, whole: float, cap_pct: float) -> str:
    """
    The limit, mentioned only when it is anywhere near being reached.

    Printing it on every request does not inform anybody. On a book this size
    an ordinary trade is a fraction of a percent, so a cap shown beside it is
    a number that is always there and never means anything — which is exactly
    how people learn to skip the one time it does.
    """
    if not whole:
        return ""
    share = part / whole * 100
    limit = cap_pct * 100
    if share > limit:
        return f" · **over the {limit:,.0f}% cap**"
    if share >= limit * config.CAP_NOTICE_FRACTION:
        return f" · {limit:,.0f}% cap"
    return ""


def _ticket(price: float | None, entry: dict | None = None) -> str:
    """
    A book price written the way the broker's ticket shows it.

    The inverse of _typed, for the handful of messages that ask somebody to
    go and read or enter a price. Elsewhere the book's own units are the
    right ones, since they are what the cash and the returns are in.
    """
    if price is None:
        return "—"
    if not config.SPREAD_BET:
        return f"{price:,.2f}"
    native = (entry or {}).get("currency") or money.minor_of(config.BOOK_CURRENCY)
    return _native(money.points(price, config.BOOK_CURRENCY), native)


def _typed(price: float | None, currency: str) -> float | None:
    """
    A price somebody typed, in book money.

    Everything a person enters is in the units the broker's ticket shows: 614
    for a London share, 1430 for SoFi. Everything the book compares it against
    is in pounds. /fill was converted and the rest were not, which left a stop
    typed as 600 sitting against a mark of 6.14, where it could never fire and
    nothing would ever say so.
    """
    if price is None:
        return None
    return money.quote_to_book(float(price), currency)


def _native(price: float | None, currency: str) -> str:
    """
    A price as the ticket actually shows it.

    Spread bets are quoted in points on every market, so they are labelled
    that way rather than borrowed from one currency's minor unit: calling a
    US quote "1,430p" would be worse than saying nothing.
    """
    if price is None:
        return "—"
    major, per = money.normalise(currency)
    if per == 1.0:
        return f"{money.symbol(major)}{price:,.2f}"
    if config.SPREAD_BET:
        return f"{price:,.0f} pts"
    return f"{price:,.2f}p"


def _signed(v: float) -> str:
    return f"{v:+,.2f}"


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v:+.2f}%"


_DESCRIPTION_BUDGET = 3800

# How a note's claim is backed, said plainly rather than left to be assumed.
_GRADE = {
    "measured":   "from your own book",
    "documented": "published finding on real brokerage data",
    "mechanical": "true by definition, not a claim about markets",
    "convention": "practitioner consensus, not well evidenced",
}


def _join_capped(lines: list[str], budget: int = _DESCRIPTION_BUDGET) -> str:
    kept: list[str] = []
    used = 0
    for i, line in enumerate(lines):
        if used + len(line) + 1 > budget:
            kept.append(f"_…{len(lines) - i} more not shown_")
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join(kept)


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _age(iso: str) -> str:
    seconds = (datetime.now(timezone.utc) - paper._ts(iso)).total_seconds()
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5_400:
        return f"{seconds / 60:.0f}m"
    if seconds < 172_800:
        return f"{seconds / 3_600:.0f}h"
    return f"{seconds / 86_400:.0f}d"


def _queue_place(entry_id: int) -> str:
    """Where this request sits in line, so the wait is a number not a mystery."""
    items = paper.pending()
    for i, e in enumerate(items):
        if e["id"] == entry_id:
            if i == 0:
                return "Next in line."
            return f"{i} request(s) ahead of it."
    return "On the board."


def _ping_user(user_id) -> str:
    """
    Mention the member a reply concerns.

    Worth the notification: being told your own trade filled, at what price, is
    the thing you actually wanted to know, and the alternative is watching the
    channel. It is one ping per outcome, aimed at one person.
    """
    return f"<@{user_id}>"


def _position_word(qty: float) -> str:
    if qty > 0:
        return f"{qty:,.0f} sh"
    if qty < 0:
        return f"short {abs(qty):,.0f}"
    return "flat"


def _order_words(e: dict) -> str:
    """
    The order type as a person would say it.

    Levels are written the way the ticket shows them, because this phrase is
    read beside a price somebody is about to go and look up or type in.
    """
    kind = e.get("order_type") or paper.MARKET
    if kind == paper.TRAILING:
        return f"trailing stop {e.get('trail_pct', 0):,.0f}% back"
    if kind == paper.STOP_LIMIT:
        return (f"stop-limit, fires {_ticket(e.get('trigger'), e)} "
                f"limit {_ticket(e.get('limit'), e)}")
    if kind == paper.STOP:
        return f"stop at {_ticket(e.get('trigger'), e)}"
    if kind == paper.LIMIT:
        return f"limit {_ticket(e.get('limit'), e)}"
    return "at market"


def _queued_by_ticker() -> dict[str, dict]:
    """
    What is on the queue, per ticker.

    Needed because "the book holds 100" and "the book will hold 150 once Jodie
    gets to it" are different facts, and the gap between them can be hours. A
    position view that shows only what is filled quietly invites somebody to
    request the same thing twice.
    """
    out: dict[str, dict] = {}
    for e in paper.pending():
        row = out.setdefault(e["ticker"], {"net": 0.0, "requests": []})
        row["net"] += e["quantity"] if e["side"] == "BUY" else -e["quantity"]
        row["requests"].append(e)
    return out


def _queued_tag(queued: dict, ticker: str) -> str:
    row = queued.get(ticker)
    if not row or not row["net"]:
        return ""
    return f"  _{row['net']:+,.0f} queued_"


async def _marks_for(tickers) -> tuple[dict[str, float], set[str]]:
    tickers = list(tickers)
    if not tickers:
        return {}, set()
    live = await asyncio.to_thread(feed.marks, tickers)
    return await asyncio.to_thread(paper.apply_manual_marks, live)


async def _benchmark() -> float | None:
    quote = await asyncio.to_thread(feed.quote_or_none, config.BENCHMARK_TICKER)
    # in_book, not price: the benchmark is stored on fills and compared with
    # later readings, so it has to be taken in the same units every time.
    return quote.in_book if quote else None


# ── Autocomplete ──────────────────────────────────────────────────────────────

async def _held_autocomplete(interaction: discord.Interaction, current: str):
    try:
        account = paper.Book()
        return [
            app_commands.Choice(name=f"{t} ({_position_word(p['qty'])})", value=t)
            for t, p in sorted(account.positions().items())
            if current.upper() in t
        ][:25]
    except Exception:
        return []


async def _traded_autocomplete(interaction: discord.Interaction, current: str):
    try:
        return [
            app_commands.Choice(name=t, value=t)
            for t in paper.traded_tickers(interaction.user.id)
            if current.upper() in t
        ][:25]
    except Exception:
        return []


def _entry_label(e: dict) -> str:
    kind = e.get("kind", "TRADE")
    if kind == "DIVIDEND":
        return f"#{e['id']} dividend {e['ticker']} {_usd(e['amount'])}"
    if kind == "BORROW":
        return f"#{e['id']} borrow {e['ticker']} {_usd(e['amount'])}"
    price = e.get("fill_price")
    tail  = f"@ {price:,.2f}" if price else e.get("status", "").lower()
    # The stake rides along in her picker too, so /fill can be chosen off the
    # same number that went on the ticket.
    stake = f" · {e['stake']:,.2f}/pt" if e.get("stake") else ""
    return (f"#{e['id']} {e['side']} {e['quantity']:,.0f} {e['ticker']}"
            f"{stake} {tail}")


async def _mine_autocomplete(interaction: discord.Interaction, current: str):
    try:
        out = []
        for e in paper.recent(25, interaction.user.id):
            label = _entry_label(e)
            if current and current not in label:
                continue
            out.append(app_commands.Choice(name=_clip(label, 100), value=e["id"]))
        return out[:25]
    except Exception:
        return []


async def _my_pending_autocomplete(interaction: discord.Interaction, current: str):
    try:
        return [
            app_commands.Choice(name=_clip(_entry_label(e), 100), value=e["id"])
            for e in paper.pending(interaction.user.id)
            if not current or current in _entry_label(e)
        ][:25]
    except Exception:
        return []


async def _queue_autocomplete(interaction: discord.Interaction, current: str):
    """Everything fillable: on the queue, or a stop that has just gone."""
    try:
        out = []
        for e in paper.pending() + [r for r in paper.resting()
                                    if r.get("status") == paper.TRIGGERED]:
            label = f"{_entry_label(e)} — {e['user_name']} ({_age(e['requested_at'])})"
            if current and current not in label:
                continue
            out.append(app_commands.Choice(name=_clip(label, 100), value=e["id"]))
        return out[:25]
    except Exception:
        return []


# ── The board ─────────────────────────────────────────────────────────────────

def _request_line(e: dict, place: int | None = None) -> str:
    bits = [f"`{place}.`" if place else "`#`",
            f"`#{e['id']}`", f"**{e['side']} {e['quantity']:,.0f} ${e['ticker']}**"]
    if e.get("stake"):
        bits.append(f"**{_usd(e['stake'])}/pt**")
    if e.get("limit"):
        bits.append(f"limit {e['limit']:,.2f}")
    else:
        bits.append("at market")
    if e.get("request_price"):
        bits.append(f"(was {e['request_price']:,.2f})")
    bits.append(f"— {e['user_name']}, {_age(e['requested_at'])} ago")
    line = " ".join(bits)

    plan = []
    if e.get("target"):
        plan.append(f"target {e['target']:,.2f}")
    if e.get("stop"):
        plan.append(f"stop {e['stop']:,.2f}")
    if plan:
        line += f"\n　　{' · '.join(plan)}"
    if e.get("note"):
        line += f"\n　　_{_clip(e['note'], 80)}_"
    return line


def _settled_line(e: dict) -> str:
    status = e.get("status")
    if status == paper.FILLED:
        bit = f"filled @ {e['fill_price']:,.2f}"
        req = e.get("request_price")
        if req:
            drift = (e["fill_price"] - req) / req * (1 if e["side"] == "BUY" else -1)
            bit += f" ({drift * 100:+.1f}%)"
        tick = "✅"
    elif status == paper.REJECTED:
        bit  = f"not filled — {_clip(e.get('reject_reason', ''), 40)}"
        tick = "⛔"
    else:
        bit, tick = "cancelled by them", "➖"
    when = paper._ts(e.get("filled_at") or e.get("closed_at") or "")
    return (f"{tick} `#{e['id']}` {e['side']} {e['quantity']:,.0f} "
            f"**${e['ticker']}** — {bit} · {e['user_name']} · {when:%H:%M}")


def board_embed(items: list[dict], settled: list[dict] | None = None) -> discord.Embed:
    settled = settled or []
    done    = sum(1 for e in settled if e.get("status") == paper.FILLED)

    if not items:
        embed = discord.Embed(
            title       = "Order queue — all clear",
            description = "Nothing waiting. Members request with `/buy` and `/sell`.",
            color       = COLORS["good"] if done else COLORS["info"],
        )
    else:
        embed = discord.Embed(
            title       = f"Order queue — {len(items)} to do",
            description = _join_capped(
                [_request_line(e, i + 1) for i, e in enumerate(items)], 2400
            ),
            color       = COLORS["queue"],
        )

    # Both halves on one board: what is left, and what has been cleared. A
    # backlog with no record of progress reads as though nothing is happening.
    guards = paper.resting()
    if guards:
        fired_now = [g for g in guards if g.get("status") == paper.TRIGGERED]
        embed.add_field(
            name  = f"At the broker ({len(guards)})",
            value = _clip(" · ".join(
                f"`#{g['id']}` ${g['ticker']} {_order_words(g)}"
                + (" **FIRED**" if g.get("status") == paper.TRIGGERED else "")
                for g in guards[:6]), 1000)
                + ("\n**Confirm the fill price on the fired ones.**"
                   if fired_now else ""),
            inline=False)

    if settled:
        embed.add_field(
            name  = f"Done today ({done} filled of {len(settled)})",
            value = _clip(_join_capped([_settled_line(e) for e in settled[-8:]], 900), 1000),
            inline=False,
        )

    bits = []
    if items:
        promised = paper.committed()
        if promised["cash"]:
            free = paper.Book().cash - promised["cash"]
            bits.append(f"{_usd(promised['cash'])} promised, {_usd(free)} free")
    if paper.reconcile_due():
        days, _ = paper.reconciliation_age()
        bits.append(f"⚠ not squared with the account for {days} days — /reconcile")
    if items:
        bits.append(f"oldest waiting {_age(min(i['requested_at'] for i in items))}")
    bits.append(f"{len(items)} to do · {len(settled)} settled today")
    bits.append("/fill <id> <price> · /reject <id>" if items
                else "this board updates itself and never pings")
    embed.set_footer(text=" · ".join(bits))
    return embed


# ── Confirmation ──────────────────────────────────────────────────────────────

class ExpiringView(discord.ui.View):
    """
    A view that says so when it expires.

    Without this a dialog left alone looks live but answers "This interaction
    failed" when clicked — which, on a confirmation for a trade, reads as
    though something went wrong rather than as though nothing happened.
    """

    message = None

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message is None:
            return
        try:
            await self.message.edit(
                content="Expired — nothing was done. Run the command again.",
                embed=None, view=self,
            )
        except Exception:
            pass


async def _send_view(interaction: discord.Interaction, *, embed, view):
    """Send a dialog and let it know its own message, so it can expire tidily."""
    try:
        view.message = await interaction.followup.send(
            embed=embed, view=view, wait=True
        )
    except TypeError:
        await interaction.followup.send(embed=embed, view=view)
    return view


class ConfirmRequest(ExpiringView):
    """Nothing reaches the queue until the member who typed it clicks."""

    def __init__(self, *, user_id, user_name, ticker, side, quantity,
                 limit, target, stop, note, request_price, currency="",
                 horizon="", portion=None, stake=None,
                 confirm_label=""):
        super().__init__(timeout=config.CONFIRM_TIMEOUT)
        # An unusually large trade is allowed, but it should not be possible to
        # wave through without reading the number. Putting the amount on the
        # button itself is the one place it cannot be skipped.
        if confirm_label:
            self.confirm.label = _clip(confirm_label, 80)
        self.kw = dict(
            user_id=user_id, user_name=user_name, ticker=ticker, side=side,
            quantity=quantity, limit=limit, target=target, stop=stop,
            note=note, request_price=request_price, currency=currency,
            horizon=horizon, portion=portion, stake=stake,
        )
        self.user_id = user_id
        self.done    = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "That confirmation is someone else's. Run the command yourself.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Request it", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.done:
            await interaction.response.send_message("Already queued.", ephemeral=True)
            return
        self.done = True
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)

        try:
            entry = await asyncio.to_thread(paper.request, **self.kw)
        except paper.TradeError as e:
            await interaction.followup.send(f"Not queued: {e}", ephemeral=True)
            return

        await interaction.followup.send(
            embed=discord.Embed(
                title       = f"Queued #{entry['id']} — {entry['side']} "
                              f"{entry['quantity']:,.0f} ${entry['ticker']}",
                description = f"{_queue_place(entry['id'])} It becomes a position "
                              "when it is filled, not now.\n\n**You will be "
                              "pinged here the moment it fills**, with the price "
                              "and where it leaves you. `/requests` shows it "
                              "meanwhile.",
                color       = COLORS["queue"],
            ).set_footer(text=f"{entry['user_name']} · pull it with /cancel")
        )
        await client.refresh_board()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.done = True
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content="Dropped.", embed=None, view=self)
        self.stop()


class ConfirmAction(ExpiringView):
    """
    A generic "are you sure", locked to whoever ran the command.

    The preview embed the caller sends does the real work. A bare "are you
    sure?" trains people to click yes without reading, so nothing here asks
    that question on its own — every caller shows the consequence first (the
    price, the resulting position, the cash afterwards) and this button only
    commits it.

    on_confirm is an async callable taking the button interaction and returning
    an embed to post, or None.
    """

    def __init__(self, *, user_id: int, on_confirm, label: str = "Confirm",
                 danger: bool = False):
        super().__init__(timeout=config.CONFIRM_TIMEOUT)
        self.user_id    = user_id
        self.on_confirm = on_confirm
        self.done       = False
        go = self.children[0]
        go.label = label
        go.style = discord.ButtonStyle.danger if danger else discord.ButtonStyle.success

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "That confirmation is someone else's. Run the command yourself.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success)
    async def go(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.done:
            await interaction.response.send_message("Already done.", ephemeral=True)
            return
        self.done = True
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)

        try:
            result = await self.on_confirm(interaction)
        except paper.TradeError as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        if result is not None:
            # A callback may return an embed, or (content, embed) when the
            # reply needs to mention somebody.
            content, embed = result if isinstance(result, tuple) else (None, result)
            await interaction.followup.send(content=content, embed=embed)
        self.stop()

    @discord.ui.button(label="No, leave it", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.done = True
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content="Left alone.", embed=None, view=self
        )
        self.stop()


def _check_price_units(market_points: float | None,
                       **typed: float | None) -> str:
    """
    Catch a price typed in pounds when the box wanted points.

    This is the mistake everyone makes once and some people make until they
    give up. FISN trades at 290 points and somebody types 2.90, which the
    book reads as under three cents. Nothing downstream can describe that
    usefully: the size check reported the stock itself as "around 3 pts,
    below the £0.10 floor", which mentions neither the limit nor the mistake.

    A real price is never a twentieth or twenty times the market, so anything
    out that far is this error rather than an opinion.
    """
    # Only when prices are typed in points at all. Without spread betting
    # they are typed in the instrument's own units and there is no trap.
    if not config.SPREAD_BET or not market_points or market_points <= 0:
        return ""
    for name, value in typed.items():
        if not value or value <= 0:
            continue
        if value * 20 < market_points or value > market_points * 20:
            likely = value * 100 if value * 20 < market_points else value / 100
            return (f"That `{name}` looks like pounds rather than points.\n\n"
                    f"It is trading at **{market_points:,.0f}** points. You "
                    f"typed **{value:,.2f}**, which the book reads as "
                    f"{value:,.2f} points.\n\nYou probably meant "
                    f"**{likely:,.0f}**. Prices go in whole points, the way "
                    "the ticket shows them: 280 is $2.80.")
    return ""


def _check_portion(portion: float | None) -> str:
    """
    Any share from a sliver to the lot, and nothing outside that.

    A single trade claiming more than a full position is a contradiction: if
    one trade is all you want, it is a full position, which is 100. Going
    past a full position across several trades is a different thing and is
    allowed, flagged on the confirmation as it happens.
    """
    if portion is None:
        return ""
    if portion <= 0:
        return ("A share has to be above zero. Use 100 if this trade is the "
                "whole position, 50 for half, 25 for a quarter.")
    if portion > 100:
        return (f"{portion:,.0f}% is more than a full position in one go. The "
                "most a single trade can be is 100, which means this is all "
                "of it. To end up over a full position, add to it afterwards "
                "and it will say so.")
    return ""


def _portion_pct(share: float) -> str:
    """A share of a position, with a decimal only when there is one to show."""
    return f"{share:,.0f}%" if abs(share - round(share)) < 0.05 else f"{share:,.1f}%"


async def _resolve_size(ticker: str, size: float | None, unit: str = "percent",
                        plan: dict | None = None) -> tuple[float | None, str]:
    """
    Work out how big the trade is, from a number and the unit it is in.

    "25,000 SoFi" is ambiguous and it has already cost us: it was read as
    25,000 units, which is £250 a point, against the £23 a point actually
    placed. Eleven times over, from a number that looked perfectly ordinary.

    A number beside a unit cannot be read two ways, and both can be asked for
    outright, which three alternative fields never could: exactly one was
    wanted and Discord has no way to say that, so all three had to sit in the
    optional list looking like extras.
    """
    quantity = size if unit == "quantity" else None
    stake    = size if unit == "stake"    else None
    pounds   = size if unit == "pounds"   else None

    if unit == "percent" and size is not None:
        if size > 100:
            return None, (f"{size:,.0f}% of the book in one trade is more than "
                          "the book. The most is 100.")
        account = await asyncio.to_thread(paper.Book)
        equity  = account.equity() or config.STARTING_CASH
        pounds  = equity * size / 100.0

    if size is not None and size <= 0:
        return None, "A size has to be above zero."

    if size is None:
        # Adding to a position needs no size. The share each trade was takes
        # the place of a clip count: another one of the same, or whatever is
        # left if that would take it past a full position.
        if plan and plan.get("portion") and plan.get("left", 0) > 0:
            share  = min(float(plan["portion"]), float(plan["left"]))
            opened = plan.get("opening_size") or 0.0
            if opened:
                return float(round(opened * share / float(plan["portion"]))), ""
        return None, ("Say how big, and in what: a `size` and a `unit`.")

    if quantity:
        return float(quantity), ""

    quote = await asyncio.to_thread(feed.quote_or_none, ticker)
    if quote is None:
        return None, (f"There is no price for **${ticker}** at the moment, so "
                      "a percent of the book cannot be turned into a size.\n\n"
                      "Check the ticker is right. London names end in `.L`, "
                      "like `BP.L`. If it is right and still unpriced, "
                      "`/mark` can set one by hand.")

    unit = quote.in_book
    if unit <= 0:
        return None, f"**${ticker}** priced at zero, which cannot be sized."

    if stake:
        pts  = money.points(quote.price, quote.currency)
        size = float(stake) * pts / unit
    else:
        size = float(pounds) / unit

    size = round(size)
    if size < 1:
        return None, (f"{size:,.2f}% of the book is less than one unit of "
                      f"**${ticker}**. Try a larger percent.")
    return float(size), ""


async def _assess(user_id: int, ticker: str, side: str, quantity: float,
                  limit: float | None, target: float | None,
                  stop: float | None, horizon: str = "",
                  portion: float | None = None
                  ) -> tuple[object, "discord.Embed", dict]:
    """
    Price it, check it against the book, and say what it would be.

    Returns (decision, embed, request_kwargs). A refused decision gets a
    refusal embed and empty kwargs. Pulled out of _propose because the same
    assessment has to happen for a request typed as a message, where there is
    no interaction to answer through.
    """
    ticker = ticker.upper().strip().lstrip("$")

    account  = await asyncio.to_thread(paper.Book)
    marks, _ = await _marks_for(set(account.positions()) | {ticker})
    market   = marks.get(ticker)

    # The price as the exchange quotes it, kept beside the converted one so a
    # London name reads the way it does on the broker's screen. Seeing 3,938p
    # where the book says £39.38 is how somebody catches a pence mistake.
    live   = await asyncio.to_thread(feed.quote_or_none, ticker)
    native = live.currency if live else config.BOOK_CURRENCY
    raw    = live.price if live else None
    if config.SPREAD_BET and raw is not None:
        # IG's ticket is in points whichever market it is, so SoFi reads as
        # 1430 rather than 14.30. The price and the currency have to move
        # together here: restating one without the other is how a stake comes
        # out a hundred times too big.
        raw    = money.points(raw, native)
        native = money.minor_of(native)
    native_differs = bool(live and money.normalise(native)[0] != config.BOOK_CURRENCY
                          or (live and money.normalise(native)[1] != 1.0))

    # Converted here, before anything compares them to a mark. The typed
    # values are kept so the dialog reads back what was actually entered.
    said_limit, said_target, said_stop = limit, target, stop
    limit  = _typed(limit,  native)
    target = _typed(target, native)
    stop   = _typed(stop,   native)

    decision = risk.check_request(
        account,
        user_id      = user_id,
        ticker       = ticker,
        currency     = native,
        side         = side,
        quantity     = quantity,
        market_price = market,
        limit        = limit,
        target       = target,
        stop         = stop,
        marks        = marks,
    )
    if not decision.ok:
        return decision, discord.Embed(
            title       = f"Refused — {side} {quantity:,.0f} ${ticker}",
            description = decision.reason,
            color       = COLORS["refused"],
        ), {}

    basis = limit or market
    value = (basis or 0) * decision.quantity

    # What this is as a share of the book, worked out here so nobody has to do
    # it in their head. The limits are percentages, so a number of pounds is
    # not something anyone can judge against them at a glance.
    equity  = account.equity(marks) or config.STARTING_CASH
    held    = account.position_size(ticker)
    signed  = decision.quantity if side == "BUY" else -decision.quantity
    after   = held + signed
    cash_after = account.cash - signed * (basis or 0)

    # How much of this closes something already held, and how much opens new
    # exposure. The two do very different things to the cash, and treating
    # every sell as money coming in made opening a short read as earning half
    # a million pounds.
    if held and (held > 0) != (signed > 0):
        closing_qty = min(decision.quantity, abs(held))
    else:
        closing_qty = 0.0
    opening_qty = decision.quantity - closing_qty

    embed = discord.Embed(
        title = f"Request — {side} {decision.quantity:,.0f} ${ticker}",
        color = COLORS["refused"] if decision.warning else
                (COLORS["buy"] if side == "BUY" else COLORS["sell"]),
    )
    embed.add_field(
        name  = "Price you get",
        value = (f"{_native(said_limit, native)} at best"
                 if said_limit else "whatever the market is"),
        inline=True)
    embed.add_field(
        name  = "It is trading at",
        value = (f"{_native(raw, native)}\n_= {_usd(market)} a unit_"
                 if native_differs else _usd(market)),
        inline=True)
    embed.add_field(
        name  = "You are risking",
        value = f"{_usd(value)} of exposure\n**{_share(value, equity)}** of the book"
                + _cap_note(value, equity, config.MAX_ORDER_PCT),
        inline=True)
    embed.add_field(
        name  = f"You would then hold",
        value = (f"{_position_word(after)}\n"
                 f"**{_share(abs(after) * (market or basis or 0), equity)}** of the book"
                 + _cap_note(abs(after) * (market or basis or 0), equity,
                             config.MAX_POSITION_PCT)),
        inline=True)
    # What the cash line actually means depends on what is already held,
    # which it never used to check. A sell that closes a long really does
    # return money. A sell that opens a short raises cash in the book's
    # accounting and that cash is nobody's: the obligation to buy the
    # position back offsets it exactly, which is why the equity does not
    # move. Printing "104.9% of the book" beside it invited precisely the
    # wrong conclusion.
    freed  = closing_qty * (basis or 0)
    raised = opening_qty * (basis or 0) if side == "SELL" else 0.0

    parts = []
    if freed and side == "SELL":
        parts.append(f"{_usd(freed)} freed by closing")
    if raised:
        parts.append(f"{_usd(raised)} raised against the short, owed back")
    cash_line = _usd(cash_after)
    if parts:
        cash_line += "\n_" + ", ".join(parts) + "_"
    else:
        cash_line += f"\n{_share(cash_after, equity)} of the book"
    embed.add_field(name="Cash after this", value=cash_line, inline=True)

    # Equity is the number that does not lie about a short, so it is said
    # beside the cash rather than left to be inferred from it.
    embed.add_field(
        name  = "The whole book",
        value = _usd(equity) + ("\n_a short does not change this_"
                                if raised else ""),
        inline=True)

    # What goes on the ticket. The filler asked to be told the stake rather
    # than work it out, so it is on every request, and on the person's own
    # confirmation too: it is the number that makes "five percent of the
    # book" mean something concrete before they commit to it.
    if config.SPREAD_BET and raw:
        stake = money.stake_per_point(decision.quantity, market or 0.0, raw, native)
        line  = f"**{_usd(stake)} per point**"
        if stake and stake < config.MIN_STAKE_WARN:
            line += "\n⚠️ may be under IG's minimum for this one"
        real = None
        if money.normalise(native)[0] != config.BOOK_CURRENCY:
            try:
                rate = money.rate(money.normalise(native)[0], config.BOOK_CURRENCY)
                real = value / (raw / 100.0 * rate) if raw and rate else None
            except money.RateError:
                real = None
        if real and abs(real - decision.quantity) > decision.quantity * 0.02:
            line += f"\n_same money as about {real:,.0f} shares outright_"
        embed.add_field(name="What Jodie puts on the ticket", value=line,
                        inline=True)

    # How far in this takes them. Said as a share of a full position, which
    # is how the size was given and how people talk about it, rather than as
    # a share count nobody decided on.
    plan = await asyncio.to_thread(paper.build_plan, user_id, ticker)
    if portion or plan:
        share = portion or (plan.get("portion") if plan else None)
        before = plan["built"] if plan else 0.0
        after  = before + (share or 0.0)
        line   = f"**{_portion_pct(after)} of a full position**"
        if share:
            line = f"this is **{_portion_pct(share)}**\n{line}"
        slack = config.PORTION_FULL_TOLERANCE
        if after < 100 - slack:
            line += f"\n{_portion_pct(100 - after)} still to add"
        elif after > 100 + slack:
            line += f"\n**{_portion_pct(after - 100)} past full**"
        else:
            line += "\n**this fills it**"
        embed.add_field(name="How far in this gets you", value=line, inline=True)

    if target or stop or horizon:
        plan = []
        if target:
            plan.append(f"target {_native(said_target, native)}")
        if stop:
            plan.append(f"stop {_native(said_stop, native)}")
        if horizon:
            plan.append(f"**{paper.horizon_label(horizon)}**")
        embed.add_field(name="The plan you stated", value=" · ".join(plan),
                        inline=True)
    if decision.note:
        embed.add_field(name="Adjusted", value=decision.note, inline=False)
    if decision.warning:
        embed.add_field(name="⚠️ Read this twice", value=decision.warning, inline=False)
    embed.set_footer(
        text="Nothing happens until you press the button. Then it waits on "
             "Jodie, and the price is whatever she actually gets."
    )

    return decision, embed, dict(
        ticker=ticker, side=side, quantity=decision.quantity, limit=limit,
        target=target, stop=stop, request_price=market, currency=native,
        portion=portion,
        stake=(money.stake_per_point(decision.quantity, market or 0.0, raw, native)
               if config.SPREAD_BET and raw else None),
        confirm_label=(f"Yes, {side.lower()} {_usd(value)} of {ticker}"
                       if decision.oversized else ""),
    )


async def _propose(interaction: discord.Interaction, ticker: str, side: str,
                   quantity: float, limit: float | None, target: float | None,
                   stop: float | None, note: str, horizon: str = "",
                   portion: float | None = None) -> None:
    decision, embed, kw = await _assess(
        interaction.user.id, ticker, side, quantity, limit, target, stop,
        horizon, portion)
    if not decision.ok:
        await interaction.followup.send(embed=embed, ephemeral=True)
        return
    await _send_view(interaction, embed=embed, view=ConfirmRequest(
        user_id=interaction.user.id, user_name=interaction.user.display_name,
        note=note, horizon=horizon, **kw,
    ))


# ── Client ────────────────────────────────────────────────────────────────────

class PaperBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        # Only ever asked for once we have seen it work. Requesting a
        # privileged intent that was not granted is refused at connect, which
        # would take the bot down rather than degrade it, so the first run
        # goes without and the probe in on_ready settles it for the next one.
        if config.TEXT_REQUESTS and paper.content_intent_ok():
            intents.message_content = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.reading_text = intents.message_content

    async def setup_hook(self) -> None:
        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            print(f"Slash commands synced to guild {GUILD_ID} (available now)")
        else:
            await self.tree.sync()
            print("Slash commands synced globally — can take up to an hour to appear")
        if not SMOKE:
            self.loop.create_task(self._tick())

    async def on_ready(self) -> None:
        print(f"Discord bot online: {self.user}")
        print(f"Marks: {feed.describe()}")
        if SMOKE:
            await self._smoke()
            await self.close()
            return
        await self.refresh_board()
        if config.TEXT_REQUESTS:
            await self._catch_up()
            await self._announce_text_requests()
        await asyncio.to_thread(paper.mark_online)

    async def _smoke(self) -> None:
        """Prove the Discord-facing parts work, then get out."""
        ok = True

        channel = self.channel()
        if channel is None:
            print("  FAIL  cannot see the channel — check ALLOWED_CHANNEL_ID and "
                  "that the bot has View Channel there")
            return
        print(f"  ok    channel     : #{channel.name}")

        me = channel.guild.me if channel.guild else None
        if me is not None:
            perms = channel.permissions_for(me)
            for need, label in (("send_messages", "send messages"),
                                ("embed_links", "embed links"),
                                ("read_message_history", "read history (to edit the board)")):
                if getattr(perms, need):
                    print(f"  ok    can {label}")
                else:
                    print(f"  FAIL  cannot {label}")
                    ok = False
            if perms.manage_messages:
                print("  ok    can pin the board")
            else:
                print("  note  cannot pin — the board still works, just unpinned")

        cmds = await self.tree.fetch_commands(
            guild=discord.Object(id=GUILD_ID) if GUILD_ID else None
        )
        print(f"  ok    commands    : {len(cmds)} registered"
              f"{' to this server' if GUILD_ID else ' globally'}")

        quote = await asyncio.to_thread(feed.quote_or_none, config.BENCHMARK_TICKER)
        if quote:
            print(f"  ok    prices      : {config.BENCHMARK_TICKER} "
                  f"{_usd(quote.in_book)} via {quote.source}")
        else:
            print(f"  note  prices      : no {config.BENCHMARK_TICKER} quote — the "
                  "benchmark will be blank and the fill typo guard cannot run")

        try:
            await self.refresh_board()
            data = await asyncio.to_thread(paper.load)
            print(f"  ok    board posted : message {data.get('board_message_id')}")
        except Exception as e:
            print(f"  FAIL  could not post the board: {e}")
            ok = False

        who = self._mention()
        print(f"  {'ok   ' if who else 'note '} ping target: "
              + (who if who else "nobody set — FILLER_USER_ID is blank, so she "
                 "is never pinged"))

        print("\n  " + ("Everything the bot needs is working."
                        if ok else "Something above needs fixing."))

    def channel(self):
        if ALLOWED_CHANNEL_ID is None:
            return None
        return self.get_channel(ALLOWED_CHANNEL_ID)

    # -- the board ---------------------------------------------------------

    async def on_message(self, message: discord.Message) -> None:
        """
        A request typed as an ordinary message, while the bot is running.

        Slash commands remain the better way in and nothing here replaces
        them. This exists because text survives downtime, and a path only
        used after a crash is a path nobody has tested. So it works all the
        time, and the same confirmation is asked for before anything queues.
        """
        if not config.TEXT_REQUESTS or message.author.bot:
            return
        if ALLOWED_CHANNEL_ID and message.channel.id != ALLOWED_CHANNEL_ID:
            return
        if message.type not in _HUMAN_MESSAGE:
            return

        await asyncio.to_thread(paper.mark_online, message.id)

        parsed = textcmd.parse(message.content)
        if parsed is None:
            return                      # conversation; say nothing
        if isinstance(parsed, textcmd.Problem):
            await message.reply(
                f"{parsed.message} Try `buy AAPL 10 stop 180`, or use `/buy` "
                "which checks as you type.", mention_author=False)
            return

        if not _has_role_name(message.author, config.TRADER_ROLE):
            await message.reply("You need the trader role to request trades.",
                                mention_author=False)
            return

        # /buy makes you give a reason, so typing it as a message must not be
        # the way around that. Recovery after downtime is exempt, and
        # deliberately: refusing a request that survived the bot being off,
        # because it lacked a note, would throw away the exact thing the
        # recovery exists to save.
        if config.REQUIRE_NOTE and parsed.side == "BUY" and not parsed.note:
            await message.reply(
                "Say why: `buy AAPL 10 note earnings runup`. A `/` will do if "
                "you really have nothing to add.", mention_author=False)
            return

        quantity = parsed.quantity
        if parsed.closing:
            held = await asyncio.to_thread(
                lambda: paper.Book().position_size(parsed.ticker))
            if not held:
                await message.reply(f"Nothing held in ${parsed.ticker} to close.",
                                    mention_author=False)
                return
            quantity = abs(held)

        decision, embed, kw = await self._assess_for(
            message.author.id, parsed, quantity)
        if not decision.ok:
            await message.reply(embed=embed, mention_author=False)
            return

        embed.set_footer(text="typed as a message, which is why it survives a "
                              "restart · confirm below")
        await message.reply(embed=embed, mention_author=False, view=ConfirmRequest(
            user_id=message.author.id, user_name=message.author.display_name,
            note=parsed.note, **kw,
        ))

    async def _expire_stale(self) -> None:
        """
        Clear out requests nobody got to in time, and say whose they were.

        Silently dropping somebody's request would be worse than leaving it:
        they would find out by noticing it had gone. So everyone who had one
        is named, and told they can send it again.
        """
        gone = await asyncio.to_thread(paper.expire_stale)
        if not gone:
            return

        lines = [f"`#{e['id']}` {e['side']} {e['quantity']:,.0f} ${e['ticker']} "
                 f"· {e['user_name']} · asked {_age(e['requested_at'])} ago"
                 for e in gone]
        owners = " ".join(sorted({_ping_user(e["user_id"]) for e in gone
                                  if _ping_user(e["user_id"])}))
        await self._post(discord.Embed(
            title       = f"Taken off the queue ({len(gone)})",
            description = (f"{_join_capped(lines, 1800)}\n\nThese sat unfilled "
                           f"for {config.REQUEST_EXPIRY_HOURS:g} hours, so they "
                           "have come off rather than being placed at a price "
                           "the idea never had. Send them again if you still "
                           "want them.\n\nNothing is wrong and nobody is in "
                           "trouble. Stops waiting to be placed are never "
                           "expired."),
            color       = COLORS["info"],
        ), content=owners or None)
        await self.refresh_board()

    # -- picking up after being off ---------------------------------------

    async def _announce_text_requests(self) -> None:
        """
        Say once, and only once, that requests can be typed as messages.

        Told when they actually work rather than when the bot is on its way
        to making them work, and recorded so it is never said twice however
        many times this starts.
        """
        if not self.reading_text:
            return
        data = await asyncio.to_thread(paper.load)
        if data.get("said_text_requests"):
            return
        with paper._lock:
            fresh = paper.load()
            if fresh.get("said_text_requests"):
                return
            fresh["said_text_requests"] = True
            paper.save(fresh)

        await self._post(discord.Embed(
            title       = "You can type trades as messages now",
            description = ("`buy AAPL 10 note earnings runup` works as an "
                           "ordinary message, same checks and same confirm "
                           "button as `/buy`.\n\nThe reason to bother: the "
                           "bot runs on a computer that is sometimes off, and "
                           "Discord throws away a slash command nobody "
                           "answered. A message is kept, so anything typed "
                           "while it is down gets read back and queued when "
                           "it returns."),
            color       = COLORS["info"],
        ))

    async def _catch_up(self) -> None:
        """
        Read back what was said while the bot was not running.

        A slash command typed during downtime is gone: Discord keeps no record
        of an interaction nobody answered, and no API will return it. Messages
        it does keep, which is the whole reason requests are accepted as text.
        So on startup the channel is read from wherever we left off, anything
        that parses as a request is replayed, and everything else is ignored.

        This also settles whether message text is readable at all, which can
        only be found out by looking.
        """
        channel = self.channel()
        if channel is None:
            return

        data    = await asyncio.to_thread(paper.load)
        last_id = data.get("last_seen_message_id")
        since, hours_away = await asyncio.to_thread(paper.absence)

        # Read forward in pages until the channel runs out. One page is the
        # normal case; the loop matters because reading only the first page of
        # a long backlog scans the wrong end of it, leaving the recent
        # requests unseen while the stale ones get reported.
        messages, truncated = [], False
        try:
            after = discord.Object(id=int(last_id)) if last_id else None
            for _ in range(config.RECOVER_MAX_PAGES):
                page = [m async for m in channel.history(
                    limit=config.RECOVER_SCAN_LIMIT, after=after, oldest_first=True)]
                messages += page
                if len(page) < config.RECOVER_SCAN_LIMIT:
                    break
                after = discord.Object(id=page[-1].id)
            else:
                truncated = True
        except Exception as e:
            print(f"  [catch-up] could not read history: {e}", file=sys.stderr)
            return

        # Everything below needs the newest id recorded even if nothing in the
        # batch was a request, or the same messages are re-read every restart.
        newest = max((m.id for m in messages), default=None)

        theirs = [m for m in messages
                  if not m.author.bot and m.type in _HUMAN_MESSAGE]

        # The probe needs something a person wrote, and in ordinary running
        # there is nothing new to read back: on_message keeps the mark current
        # whether or not it can see what was said, so by the next start the
        # catch-up has an empty list and learns nothing. Without this the flag
        # could never flip and the intent would stay unnoticed forever.
        if not theirs and not self.reading_text:
            try:
                recent = [m async for m in channel.history(limit=20)]
                theirs = [m for m in recent
                          if not m.author.bot and m.type in _HUMAN_MESSAGE]
                probe_only = True
            except Exception:
                probe_only = False
        else:
            probe_only = False

        readable = await self._settle_content(theirs)
        if probe_only:
            # Those were read to test the connection, not to act on. Anything
            # among them was already handled when it was first posted.
            if newest:
                await asyncio.to_thread(paper.mark_online, newest)
            return

        if not readable:
            if newest:
                await asyncio.to_thread(paper.mark_online, newest)
            await self._offline_notice(since, hours_away, blind=True)
            return

        queued, refused, stale = [], [], []
        for message in theirs:
            parsed = textcmd.parse(message.content)
            if not isinstance(parsed, textcmd.TextRequest):
                continue        # conversation, or a typo nobody is waiting on

            age = (datetime.now(timezone.utc) - message.created_at).total_seconds() / 3600
            if age > config.RECOVER_MAX_AGE_HOURS:
                stale.append((message, parsed, age))
                continue

            line, ok = await self._replay(message, parsed)
            (queued if ok else refused).append(line)
            # Walked forward one at a time, so a crash halfway through cannot
            # queue the same request twice on the next start.
            await asyncio.to_thread(paper.mark_online, message.id)

        if newest:
            await asyncio.to_thread(paper.mark_online, newest)

        if truncated:
            await self._post(discord.Embed(
                title       = "There was more than I could read back",
                description = ("The channel had more messages than the catch-up "
                               "reads in one go, so the oldest part of the "
                               "backlog was skipped. Anything you typed that is "
                               "not below needs sending again."),
                color       = COLORS["refused"],
            ))

        if queued or refused or stale:
            await self._catch_up_post(since, hours_away, queued, refused, stale)
            await self.refresh_board()
        else:
            await self._offline_notice(since, hours_away)

    async def _settle_content(self, theirs: list) -> bool:
        """
        Can we see what people type? Remembered, because it decides whether the
        next start may ask the gateway for the privileged intent.

        Content arriving over REST means the application has the intent
        enabled, which is the part a person has to turn on. Having it enabled
        is not the same as having asked for it on this connection, so the
        first start after it is switched on reads history fine but hears
        nothing live. Rather than leave it half-working until somebody
        notices, that start hands over to a fresh one.
        """
        if not theirs:
            return self.reading_text      # nothing to learn from; trust the flag

        # Discord hands over the content of a message that mentions the bot
        # whether or not the intent is granted, so those are no evidence at
        # all. Counting them said the intent was on when it was not, the
        # gateway refused it on the next start, the refusal cleared the flag,
        # and the probe turned it straight back on: a restart loop built out
        # of two mechanisms each doing its own job correctly.
        me = self.user
        plain = [m for m in theirs
                 if not (me and (me in getattr(m, "mentions", [])
                                 or f"<@{me.id}>" in (m.content or "")))]
        if not plain:
            return self.reading_text

        readable = any(m.content for m in plain)

        # A refusal from the gateway is the only direct evidence there is, and
        # it outranks a guess made from message text.
        if readable and await asyncio.to_thread(paper.content_intent_refused):
            return self.reading_text

        await asyncio.to_thread(paper.set_content_intent, readable)

        if readable and not self.reading_text:
            # Logged, not posted. This is the bot reorganising itself, which
            # is nobody else's business, and a restart that announces itself
            # will announce itself again every time it happens. Four of these
            # went into the channel during a restart loop, each one claiming
            # text requests were on while they were not.
            print("Message text is readable now; restarting to listen live.")
            self.loop.create_task(self.close())
            return False
        return readable

    async def _replay(self, message, parsed) -> tuple[str, bool]:
        """
        Put one recovered request on the queue, or say why not.

        Checked against the book as it is now, not as it was when typed. The
        cash and the exposure have moved since, and approving against a book
        that no longer exists is how the queue ends up promising more than the
        account holds.
        """
        # The same gate as a live request. Without this, being away would be
        # a way around the trader role rather than a delay.
        if not _has_role_name(message.author, config.TRADER_ROLE):
            return (f"`{textcmd.describe(parsed)}` — "
                    f"{message.author.display_name} has no trader role"), False

        quantity = parsed.quantity
        if parsed.closing:
            held = await asyncio.to_thread(
                lambda: paper.Book().position_size(parsed.ticker))
            if not held:
                return f"`{textcmd.describe(parsed)}` — nothing held to close", False
            quantity = abs(held)

        try:
            decision, _, kw = await self._assess_for(message.author.id, parsed, quantity)
        except Exception as e:
            return f"`{textcmd.describe(parsed)}` — could not price it: {e}", False

        if not decision.ok:
            return f"`{textcmd.describe(parsed)}` — {decision.reason}", False

        note = parsed.note
        stamp = message.created_at.astimezone(_ET).strftime("%a %H:%M")
        note = f"{note} (typed {stamp}, queued on restart)".strip()

        try:
            kw = {k: v for k, v in kw.items() if k != "confirm_label"}
            entry = await asyncio.to_thread(
                paper.request, user_id=message.author.id,
                user_name=message.author.display_name, note=note, **kw)
        except paper.TradeError as e:
            return f"`{textcmd.describe(parsed)}` — {e}", False

        return (f"**#{entry['id']}** {entry['side'].lower()} "
                f"{entry['quantity']:,.0f} ${entry['ticker']} · "
                f"{message.author.display_name} · typed {stamp}"), True

    async def _assess_for(self, user_id: int, parsed, quantity: float):
        return await _assess(user_id, parsed.ticker, parsed.side, quantity,
                             parsed.limit, parsed.target, parsed.stop)

    async def _offline_notice(self, since: str, hours: float, *,
                              blind: bool = False) -> None:
        """
        Say that it was away, when the absence was long enough to matter.

        Short gaps are not news. Saying so after every restart is how people
        learn to skip the message that actually means something was missed.
        """
        if hours * 60 < config.OFFLINE_NOTICE_AFTER_MINUTES:
            return

        back = (f"It was off for about **{hours:.0f} hours**" if hours >= 1.5
                else "It was off for a while")
        body = [f"{back}, since {_age(since)} ago."]
        if blind:
            body.append(
                "Anything typed in that time did not register, slash commands "
                "included. Please send it again.\n\nRequests typed as plain "
                "messages could survive this, but that needs the Message "
                "Content intent switched on for the bot.")
        else:
            body.append(
                "**Slash commands typed while it was away are gone.** Discord "
                "keeps no record of them, so if you ran one and got no answer, "
                "send it again.\n\nNothing typed as a plain message is lost: "
                f"`buy AAPL 10` and the like are read back on startup. Nothing "
                "needed replaying this time.")

        await self._post(discord.Embed(
            title       = "Back online",
            description = "\n\n".join(body),
            color       = COLORS["info"],
        ))

    async def _catch_up_post(self, since: str, hours: float, queued: list[str],
                             refused: list[str], stale: list) -> None:
        embed = discord.Embed(
            title       = "Back online — picking up what was missed",
            description = (f"Away about **{hours:.0f} hours**, since "
                           f"{_age(since)} ago. Slash commands typed in that "
                           "time are gone and need sending again. Requests "
                           "typed as messages are below."),
            color       = COLORS["queue"] if queued else COLORS["info"],
        )
        if queued:
            embed.add_field(name=f"Queued ({len(queued)})",
                            value=_join_capped(queued, 1000), inline=False)
        if refused:
            embed.add_field(name=f"Could not be queued ({len(refused)})",
                            value=_join_capped(refused, 1000), inline=False)
        if stale:
            lines = [f"`{textcmd.describe(r)}` · {m.author.display_name} · "
                     f"{h:.0f}h old" for m, r, h in stale]
            embed.add_field(
                name  = f"Too old to queue ({len(stale)})",
                value = _join_capped(lines, 900) +
                        f"\n\nOlder than {config.RECOVER_MAX_AGE_HOURS}h, so "
                        "not put in front of the filler at today's price. "
                        "Send them again if you still want them.",
                inline=False)
        if queued:
            embed.set_footer(text="these went on the queue unconfirmed, "
                                  "because nobody was here to click · /cancel pulls one")
        await self._post(embed)

    async def refresh_board(self) -> None:
        """
        Keep the pinned board current.

        Edits rather than reposts, because an edit sends no notification. This
        is what lets the queue be visible at all times without anyone being
        interrupted by it.
        """
        channel = self.channel()
        if channel is None:
            return
        items   = await asyncio.to_thread(paper.pending)
        settled = await asyncio.to_thread(paper.settled_today)
        embed   = board_embed(items, settled)

        data = await asyncio.to_thread(paper.load)
        msg_id = data.get("board_message_id")
        if msg_id:
            try:
                message = await channel.fetch_message(int(msg_id))
                await message.edit(embed=embed)
                return
            except Exception:
                pass    # deleted, or we lost track of it — make a new one

        try:
            message = await channel.send(embed=embed)
            try:
                await message.pin()
            except Exception:
                pass    # missing Manage Messages; the board still works unpinned
            with paper._lock:
                data = paper.load()
                data["board_message_id"] = message.id
                paper.save(data)
        except Exception as e:
            print(f"  [board] {e}", file=sys.stderr)

    # -- pinging -----------------------------------------------------------

    def _mention(self) -> str:
        if config.FILLER_USER_ID:
            return f"<@{config.FILLER_USER_ID}>"
        channel = self.channel()
        if channel is not None and config.FILLER_ROLE:
            role = discord.utils.get(getattr(channel.guild, "roles", []),
                                     name=config.FILLER_ROLE)
            if role:
                return role.mention
        return ""

    @staticmethod
    def _quiet_now(now: datetime | None = None) -> bool:
        hour = (now or datetime.now(_ET)).astimezone(_ET).hour
        return hour < config.QUIET_HOURS_END_ET or hour >= config.QUIET_HOURS_START_ET

    @staticmethod
    def ping_due(items: list[dict], last_ping_at: str,
                 now: datetime | None = None, quiet: bool = False) -> bool:
        """
        Should she be interrupted?

        Only for requests she has not already been told about, only once a
        burst has settled (or waited long enough), and never during quiet
        hours. Pure function so the rule is testable without a clock or a
        Discord connection.
        """
        if not items or quiet:
            return False
        cutoff   = paper._ts(last_ping_at) if last_ping_at else None
        unpinged = [e for e in items
                    if cutoff is None or paper._ts(e["requested_at"]) > cutoff]
        if not unpinged:
            return False

        now    = now or datetime.now(timezone.utc)
        ages   = [(now - paper._ts(e["requested_at"])).total_seconds() for e in unpinged]
        newest = min(ages)
        oldest = max(ages)
        return (newest >= config.PING_DEBOUNCE_SECONDS
                or oldest >= config.PING_MAX_WAIT_SECONDS)

    async def _ping(self, items: list[dict], *, digest: bool = False) -> None:
        channel = self.channel()
        if channel is None:
            return
        mention = self._mention()
        if not mention:
            return      # nobody configured to ping; the board is the interface

        head = ("Pre-open queue" if digest else
                f"{len(items)} to put on")
        try:
            await channel.send(
                content = f"{mention} — {head}.",
                embed   = board_embed(items),
            )   # outstanding only: a ping is a to-do list, not a status report
        except Exception as e:
            print(f"  [ping] {e}", file=sys.stderr)
            return
        with paper._lock:
            data = paper.load()
            data["last_ping_at"] = paper._now()
            if digest:
                data["last_digest_date"] = datetime.now(_ET).date().isoformat()
            paper.save(data)

    # -- the background task -----------------------------------------------

    async def _tick(self) -> None:
        """
        Everything that happens without being asked: the board, the ping, the
        daily snapshot and the borrow accrual. Nothing else posts on its own.
        """
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                await self._tick_once()
            except Exception as e:
                print(f"  [tick] {e}", file=sys.stderr)
            await asyncio.sleep(config.TICK_SECONDS)

    async def _post(self, embed, content=None) -> bool:
        channel = self.channel()
        if channel is None:
            return False
        try:
            await channel.send(content=content, embed=embed)
            return True
        except Exception as e:
            print(f"  [post] {e}", file=sys.stderr)
            return False

    async def _watch_orders(self, marks: dict) -> None:
        """
        Stops fire on their own, often overnight. Nobody should have to watch
        for that — so the bot does, and tells the person who owns it and the
        person who has to confirm the price.
        """
        went, near = await asyncio.to_thread(paper.watch_resting, marks)

        for order in went:
            level = paper.trigger_level(order)
            embed = discord.Embed(
                title = f"🛑 Stop went — {order['side']} {order['quantity']:,.0f} "
                        f"${order['ticker']}",
                # This one asks her for a price, so it speaks in the units
                # she will type it in. Everywhere else the book's own are
                # fine; here a mismatch invites the decimal that the typo
                # guard exists to catch.
                description = f"{_order_words(order)}. The price reached "
                              f"**{_ticket(order['trigger_price'], order)}**, "
                              f"through the {_ticket(level, order)} level."
                              "\n\nIt will have filled at the broker. Confirm "
                              "what it actually got with "
                              f"`/fill {order['id']} <price>`, in the same "
                              "units the ticket shows. Until then the book "
                              "still shows the position.",
                color = COLORS["danger"],
            )
            who = f"{_ping_user(order['user_id'])} {self._mention()}".strip()
            await self._post(embed, content=who or None)

        for order in near:
            await self._post(discord.Embed(
                title = f"⚠️ Close to the stop on ${order['ticker']}",
                description = f"{_ticket(order['price'], order)} against a stop "
                              f"at {_ticket(order['level'], order)} — "
                              f"{order['gap']:.1f}% away. "
                              "Said once, so nobody is surprised if it goes.",
                color = COLORS["refused"],
            ), content=_ping_user(order["user_id"]))

    async def _big_moves(self, marks: dict) -> None:
        """One line when something the book holds has had a day of it."""
        book  = await asyncio.to_thread(paper.Book)
        today = datetime.now(timezone.utc).date().isoformat()
        data  = await asyncio.to_thread(paper.load)
        said  = data.get("big_moves", {})

        for ticker, pos in book.positions().items():
            mark = marks.get(ticker)
            prior = pos.get("last_mark")
            if not mark or not prior or f"{ticker}:{today}" in said:
                continue
            move = (mark - prior) / prior * 100
            if abs(move) < config.BIG_MOVE_PCT:
                continue
            with paper._lock:
                d = paper.load()
                d.setdefault("big_moves", {})[f"{ticker}:{today}"] = True
                paper.save(d)
            await self._post(discord.Embed(
                title = f"{'📈' if move > 0 else '📉'} ${ticker} {move:+.1f}%",
                description = f"{_position_word(pos['qty'])} at "
                              f"{pos['avg_cost']:,.2f} · now {mark:,.2f} · "
                              f"**{_signed((mark - pos['avg_cost']) * pos['qty'])}** open",
                color = COLORS["good"] if move > 0 else COLORS["bad"],
            ))

    async def _daily_wrap(self, marks: dict, benchmark) -> None:
        """One post after the close: the day as it happened."""
        today = datetime.now(_ET).date().isoformat()
        data  = await asyncio.to_thread(paper.load)
        if data.get("last_wrap_date") == today:
            return

        summary  = await asyncio.to_thread(paper.book_summary, marks, benchmark)
        settled  = await asyncio.to_thread(paper.settled_today)
        queued   = await asyncio.to_thread(paper.pending)
        resting  = await asyncio.to_thread(paper.resting)
        if not (settled or queued or resting or summary["positions"]):
            return

        embed = discord.Embed(
            title = f"Close — {datetime.now(_ET):%a %d %b}",
            color = COLORS["good"] if summary["pnl"] >= 0 else COLORS["bad"],
        )
        embed.add_field(name="Book", value=f"{_usd(summary['equity'])} "
                        f"({summary['pnl_pct']:+.2f}%)", inline=True)
        if summary["benchmark"] is not None:
            embed.add_field(
                name  = f"vs {config.BENCHMARK_TICKER}",
                value = f"**{summary['pnl_pct'] - summary['benchmark']:+.2f}%**",
                inline=True)
        embed.add_field(name="Open", value=f"{summary['positions']} position(s)",
                        inline=True)
        if settled:
            embed.add_field(
                name  = f"Done today ({sum(1 for e in settled if e['status'] == paper.FILLED)} filled)",
                value = _clip(_join_capped([_settled_line(e) for e in settled[-6:]], 900), 1000),
                inline=False)
        tail = []
        if queued:
            tail.append(f"{len(queued)} still on the queue")
        if resting:
            tail.append(f"{len(resting)} resting at the broker")
        if tail:
            embed.add_field(name="Carried over", value=" · ".join(tail), inline=False)

        if await self._post(embed):
            with paper._lock:
                d = paper.load(); d["last_wrap_date"] = today; paper.save(d)

    async def _weekly_standings(self, marks: dict, benchmark) -> None:
        """Friday evening: where everybody stands, and who holds what."""
        now  = datetime.now(_ET)
        week = f"{now.isocalendar()[0]}-W{now.isocalendar()[1]:02d}"
        data = await asyncio.to_thread(paper.load)
        if data.get("last_standings") == week:
            return

        rows = await asyncio.to_thread(paper.scoreboard)
        if not rows:
            return
        prizes  = await asyncio.to_thread(paper.awards)
        summary = await asyncio.to_thread(paper.book_summary, marks, benchmark)

        medals = ["🥇", "🥈", "🥉"]
        embed = discord.Embed(
            title       = f"The week — {week}",
            description = _join_capped([
                f"{medals[i] if i < len(medals) else f'`{i+1}.`'} "
                f"**{r['name']}** {_signed(r['realized'])}"
                + (f" · {r['wins']}W/{r['losses']}L" if r["closed"] else "")
                for i, r in enumerate(rows)]),
            color = COLORS["info"],
        )
        embed.add_field(name="The book",
                        value=f"{_usd(summary['equity'])} ({summary['pnl_pct']:+.2f}%)",
                        inline=False)
        if prizes:
            embed.add_field(
                name  = "Holding something",
                value = _clip(" · ".join(f"{p['title'].split(' ',1)[-1]}: "
                                         f"**{p['holder']}**" for p in prizes[:6]), 1000),
                inline=False)
        embed.set_footer(text="/leaderboard, /awards and /records for the detail")

        if await self._post(embed):
            with paper._lock:
                d = paper.load(); d["last_standings"] = week; paper.save(d)

    async def _tick_once(self) -> None:
        # Stamped every pass, not just at startup, so the length of an
        # absence is known to the minute rather than to the last restart.
        await asyncio.to_thread(paper.mark_online)

        await self._expire_stale()

        items = await asyncio.to_thread(paper.pending)
        await self.refresh_board()

        data     = await asyncio.to_thread(paper.load)
        now_et   = datetime.now(_ET)
        quiet    = self._quiet_now(now_et)

        # Pre-open digest: one a weekday, carrying whatever queued overnight.
        due_today = now_et.date().isoformat()
        past_time = (now_et.hour, now_et.minute) >= (config.DIGEST_HOUR_ET,
                                                     config.DIGEST_MINUTE_ET)
        if (items and now_et.weekday() < 5 and past_time
                and data.get("last_digest_date") != due_today):
            await self._ping(items, digest=True)
        elif self.ping_due(items, data.get("last_ping_at", ""), quiet=quiet):
            await self._ping(items)

        # Prices once, shared by everything below that needs them.
        watched = (await asyncio.to_thread(paper.held_tickers)
                   | {e["ticker"] for e in await asyncio.to_thread(paper.resting)})
        if watched:
            live, _ = await _marks_for(watched)
            await self._watch_orders(live)
            await self._big_moves(live)

            now_et = datetime.now(_ET)
            after_close = now_et.hour >= config.WRAP_HOUR_ET
            if after_close and now_et.weekday() < 5:
                benchmark = await _benchmark()
                await self._daily_wrap(live, benchmark)
                if now_et.weekday() == 4:
                    await self._weekly_standings(live, benchmark)

        # Daily housekeeping. The due check is free and runs against the file;
        # the prices behind it are not, so nothing is fetched until there is
        # actually a charge or a snapshot owed.
        if await asyncio.to_thread(paper.housekeeping_due):
            tickers   = await asyncio.to_thread(paper.held_tickers)
            marks, _  = await _marks_for(tickers)
            benchmark = await _benchmark()
            charges   = await asyncio.to_thread(paper.accrue_borrow, marks)
            taken     = await asyncio.to_thread(paper.snapshot, marks, benchmark)
            if charges:
                channel = self.channel()
                if channel is not None:
                    total = sum(c["amount"] for c in charges)
                    names = ", ".join(sorted({c["ticker"] for c in charges}))
                    try:
                        await channel.send(embed=discord.Embed(
                            title       = f"Borrow charged — {_usd(total)}",
                            description = f"Daily cost of holding shorts in {names}. "
                                          "Set a real rate with `/borrow` if the "
                                          "default is flattering you.",
                            color       = COLORS["info"],
                        ))
                    except Exception:
                        pass
            if taken:
                print(f"  [snapshot] {taken} equity rows for {due_today}")


client = PaperBot()


@client.tree.error
async def on_command_error(interaction: discord.Interaction, error) -> None:
    """
    Anything a command did not expect.

    Without this an unhandled error leaves Discord showing "the application did
    not respond" and the member with no idea whether their trade went through —
    which, for a command that moves money, is the worst possible outcome.
    """
    original = getattr(error, "original", error)

    if isinstance(original, paper.BookError):
        title = "The book cannot be read"
        body  = (f"{original}\n\nNothing has been changed. Backups live beside "
                 "it in `state/` as `book.bak.json` and `book.bak-<date>.json`.")
    elif isinstance(original, feed.FeedError):
        title, body = "No price available", str(original)
    else:
        title = "That did not work"
        body  = (f"`{type(original).__name__}: {original}`\n\nNothing was "
                 "booked. Worth checking `/requests` to be sure.")
        print(f"  [command] {type(original).__name__}: {original}", file=sys.stderr)

    embed = discord.Embed(title=title, description=_clip(body, 4000),
                          color=COLORS["danger"])
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except Exception:
        pass


# ── Requesting ────────────────────────────────────────────────────────────────

_SIZE_UNITS = {
    # Percent first, because it is the one everybody actually thinks in: the
    # size marks are percentages, the confirmation reports a percentage, and
    # "five percent of the book" was being worked out by hand into pounds and
    # then into a stake before it could be typed.
    "percent":  ("percent of the book", "5 means five percent of the book"),
    "stake":    ("per point", "£ a point, as the IG ticket is written"),
    "pounds":   ("pounds",    "total £ exposure"),
    "quantity": ("units",     "units, which is the stake times a hundred"),
}

_UNIT_CHOICES = [
    app_commands.Choice(name=f"{label} — {blurb}", value=key)
    for key, (label, blurb) in _SIZE_UNITS.items()
]

_HORIZON_CHOICES = [
    app_commands.Choice(name=f"{label} — {blurb}", value=key)
    for key, (label, _days, blurb) in config.HORIZONS.items()
]



async def _size_autocomplete(interaction: discord.Interaction, current: str):
    """
    What a quantity is worth, while it is being typed.

    The limits are percentages of the book, so a number of shares tells
    somebody nothing about whether it is allowed until they have done two sums
    with a price they do not have in front of them. This does both, against
    the ticker already filled in on the same command.

    Autocomplete answers per keystroke, so it leans on the quote cache and
    never fetches for an empty box.
    """
    try:
        typed = "".join(c for c in (current or "") if c.isdigit())
        if not typed:
            return []
        quantity = int(typed)
        if quantity <= 0:
            return []

        ticker = (interaction.namespace.ticker or "").upper().strip().lstrip("$")
        if not ticker:
            return [app_commands.Choice(name=f"{quantity:,} shares", value=quantity)]

        got = await asyncio.to_thread(feed.quote_or_none, ticker)
        if got is None:
            return [app_commands.Choice(
                name=f"{quantity:,} shares · no price for {ticker}", value=quantity)]

        account = await asyncio.to_thread(paper.Book)
        equity  = account.equity() or config.STARTING_CASH
        value   = got.in_book * quantity
        share   = value / equity * 100 if equity else 0.0

        over = _cap_note(value, equity, config.MAX_ORDER_PCT).replace("**", "")

        shown = [app_commands.Choice(
            name  = _clip(f"{quantity:,} {ticker} ≈ {_usd(value)} · "
                          f"{share:.1f}% of the book{over}", 100),
            value = quantity)]

        # What the cap is worth in shares, so the right number is one click
        # away rather than a calculation.
        room = int((equity * config.MAX_ORDER_PCT) // got.in_book)
        if room > 0 and room != quantity:
            shown.append(app_commands.Choice(
                name  = _clip(f"{room:,} {ticker} ≈ {_usd(room * got.in_book)} · "
                              f"the {config.MAX_ORDER_PCT:.0%} cap exactly", 100),
                value = room))
        return shown[:25]
    except Exception:
        return []     # autocomplete must never be the thing that breaks a command



@client.tree.command(
    name="buy",
    description="Open a position. You give the size and the plan, she gets the price.")
@app_commands.describe(
    ticker="Which one. AAPL for New York, BP.L for London.",
    note="Why you are doing it. A / will do if you have nothing to add.",
    size="How big, as a percent of the book. 2 means two percent of the book.",
    target="Take profit, IN POINTS as the ticket shows: 350 means $3.50.",
    stop="Where you are wrong, IN POINTS: 280 means $2.80. The losing side.",
    horizon="How long you mean to hold. /review tells you whether you did.",
    portion="Optional. Only if buying in stages: 50 means half now, half later.",
    limit="Optional. Most you will pay, IN POINTS. Blank means at market.",
)
@app_commands.choices(horizon=_HORIZON_CHOICES)
async def slash_buy(interaction: discord.Interaction, ticker: str, note: str,
                    size: float, target: float, stop: float, horizon: str,
                    portion: float | None = None,
                    limit: float | None = None):
    # Required rather than optional, and deliberately not validated beyond
    # being present. The point is not the sentence, it is being made to stop
    # for a second before putting money on something; somebody determined to
    # say nothing can type a slash and move on, and the fact that they chose
    # to is itself worth having in the log.
    if not await _gate(interaction, need="trade"):
        return
    await interaction.response.defer()
    quote   = await asyncio.to_thread(feed.quote_or_none, ticker)
    pts     = money.points(quote.price, quote.currency) if quote else None
    problem = (_check_price_units(pts, limit=limit, target=target, stop=stop)
               or _check_portion(portion))
    if problem:
        await interaction.followup.send(problem, ephemeral=True)
        return

    # Anything already on record for this name carries over, so adding to a
    # position means naming it and saying why, not typing the plan out again.
    plan = await asyncio.to_thread(paper.open_plan, interaction.user.id, ticker)
    if plan:
        target    = target    if target    is not None else plan.get("target")
        stop      = stop      if stop      is not None else plan.get("stop")
        horizon   = horizon   or plan.get("horizon") or ""
        # portion is deliberately not inherited: it is what THIS trade is,
        # not what the position is, and copying it forward would make every
        # tranche claim the share the first one had.

    size, problem = await _resolve_size(ticker, size, "percent", plan)
    if problem:
        await interaction.followup.send(problem, ephemeral=True)
        return

    # On a new position the plan has to be stated. On a later clip it is
    # already known, which is the whole point of carrying it over.
    missing = [name for name, value in
               (("stop", stop), ("target", target), ("horizon", horizon))
               if not value]
    if config.REQUIRE_PLAN and missing and not plan:
        await interaction.followup.send(
            f"Opening a position needs a plan. Missing: **{', '.join(missing)}**."
            "\n\nWhere you will take profit, where you will admit you were "
            "wrong, and how long you mean to hold it. `/review` reads all "
            "three back to you later, and adding to this position afterwards "
            "will not ask again.",
            ephemeral=True)
        return

    await _propose(interaction, ticker, "BUY", size, limit, target,
                   stop, note, horizon, portion)


@client.tree.command(
    name="add",
    description="Add to something you already hold — the plan carries over")
@app_commands.describe(
    ticker="Which position to add to. It must already have a plan.",
    note="Why you are adding.",
    size="Optional. Percent of the book. Blank adds the same as last time.",
    portion="Optional. How much of the position this piece is. Blank repeats last time.",
)
@app_commands.autocomplete(ticker=_held_autocomplete)
async def slash_add(interaction: discord.Interaction, ticker: str, note: str,
                    size: float | None = None,
                    portion: float | None = None):
    """
    The short way in for a position that already has a plan.

    /buy asks for a plan because opening without one is the thing worth
    preventing. Asking again for every tranche of a build would be asking a
    question already answered, so this exists: the name, why, and nothing
    else. The target, the stop, the horizon and the clip size all come from
    what was stated when the position was opened.
    """
    if not await _gate(interaction, need="trade"):
        return
    await interaction.response.defer()

    problem = _check_portion(portion)
    if problem:
        await interaction.followup.send(problem, ephemeral=True)
        return

    plan = await asyncio.to_thread(paper.open_plan, interaction.user.id, ticker)
    if plan is None:
        await interaction.followup.send(
            f"You have no open plan in **${ticker.upper().lstrip('$')}**. "
            "`/buy` opens one, and asks for the target, the stop and the "
            "horizon while it does.", ephemeral=True)
        return

    if plan.get("complete") and size is None:
        await interaction.followup.send(
            f"You are already at **{plan['built']:,.0f}%** of a full position "
            f"in **${ticker.upper().lstrip('$')}**, so there is no next "
            "tranche to work out.\n\nGive a `size` if you mean to go past a "
            "full position deliberately.", ephemeral=True)
        return

    resolved, problem = await _resolve_size(ticker, size, "percent", plan)
    if problem:
        await interaction.followup.send(
            problem + "\n\nOr leave the size out and it adds the same share "
            "again, as long as there is room left in the position.",
            ephemeral=True)
        return

    side = plan.get("side") or "BUY"
    # An inferred share is capped at the room left, so repeating "another
    # third" cannot walk past a full position by itself. One given on purpose
    # is not capped: going over deliberately is allowed, and saying so is the
    # job of the confirmation rather than of this.
    if portion:
        share = float(portion)
    else:
        share = plan.get("portion")
        if share and plan.get("left") is not None:
            share = min(float(share), max(0.0, float(plan["left"]))) or None
    await _propose(interaction, ticker, side, resolved, None,
                   plan.get("target"), plan.get("stop"), note,
                   plan.get("horizon") or "", share)


@client.tree.command(
    name="sell",
    description="Sell, or open a short. You give the size, she gets the price.")
@app_commands.describe(
    ticker="Which one. Selling more than is held opens a short.",
    note="Why you are doing it. A / will do if you have nothing to add.",
    size="How big, as a percent of the book. 2 means two percent of the book.",
    limit="Optional. Least you will accept, IN POINTS. Blank means at market.",
    target="Optional. Take profit, IN POINTS: 350 means $3.50. For a short.",
    stop="Optional. Where you are wrong, IN POINTS. For a short.",
    horizon="Optional. How long you mean to hold it.",
    portion="Optional. Only if selling in stages: 50 means half now, half later.",
)
@app_commands.choices(horizon=_HORIZON_CHOICES)
@app_commands.autocomplete(ticker=_held_autocomplete)
async def slash_sell(interaction: discord.Interaction, ticker: str, note: str,
                     size: float,
                     limit: float | None = None, target: float | None = None,
                     stop: float | None = None, horizon: str = "",
                     portion: float | None = None):
    if not await _gate(interaction, need="trade"):
        return
    await interaction.response.defer()
    quote   = await asyncio.to_thread(feed.quote_or_none, ticker)
    pts     = money.points(quote.price, quote.currency) if quote else None
    problem = (_check_price_units(pts, limit=limit, target=target, stop=stop)
               or _check_portion(portion))
    if problem:
        await interaction.followup.send(problem, ephemeral=True)
        return

    # A sell inherits a plan the same way, which matters for a short being
    # built in tranches. Closing one needs no plan of its own: it is the
    # end of a plan rather than the start of one.
    plan = await asyncio.to_thread(paper.open_plan, interaction.user.id, ticker)
    if plan and plan.get("side") == "SELL":
        target    = target    if target    is not None else plan.get("target")
        stop      = stop      if stop      is not None else plan.get("stop")
        horizon   = horizon   or plan.get("horizon") or ""
        # See the note in /buy: the share is this trade's, not the position's.

    size, problem = await _resolve_size(
        ticker, size, "percent",
        plan if (plan and plan.get("side") == "SELL") else None)
    if problem:
        await interaction.followup.send(problem, ephemeral=True)
        return

    # Selling more than is held opens a short, and opening a short is opening
    # a position, so it wants the same plan /buy insists on. Selling into a
    # long does not: that is the end of a plan rather than the start of one,
    # and asking for a target on the way out makes no sense.
    held = await asyncio.to_thread(
        lambda: paper.Book().position_size(ticker))
    opening = size - min(size, max(0.0, held))
    missing = [name for name, value in
               (("stop", stop), ("target", target), ("horizon", horizon))
               if not value]
    if config.REQUIRE_PLAN and opening > 0 and missing and not plan:
        await interaction.followup.send(
            f"That opens a short of {opening:,.0f} **${ticker.upper().lstrip('$')}**, "
            f"which is opening a position. Missing: **{', '.join(missing)}**."
            "\n\nA short with no stop is the one that can keep going against "
            "you. `/close` takes a position off without any of this.",
            ephemeral=True)
        return

    await _propose(interaction, ticker, "SELL", size, limit, target,
                   stop, note, horizon, portion)


@client.tree.command(name="close", description="Request closing your whole position")
@app_commands.describe(
    ticker="Ticker to close",
    limit="Optional limit price",
    note="Why you are getting out. Required — / will do.",
)
@app_commands.autocomplete(ticker=_held_autocomplete)
async def slash_close(interaction: discord.Interaction, ticker: str, note: str,
                      limit: float | None = None):
    if not await _gate(interaction, need="trade"):
        return
    await interaction.response.defer()

    ticker  = ticker.upper().strip().lstrip("$")
    account = await asyncio.to_thread(paper.Book)
    held    = account.position_size(ticker)
    if not held:
        await interaction.followup.send(
            f"The book holds no **${ticker}**.", ephemeral=True)
        return
    await _propose(interaction, ticker, "SELL" if held > 0 else "BUY",
                   abs(held), limit, None, None, note)


@client.tree.command(name="stop", description="Protect a position with a stop at the broker")
@app_commands.describe(
    ticker="Which holding to protect",
    trigger="The price it fires at. For a trailing stop, leave out and give trail instead.",
    trail="Optional — a trailing stop this many percent below the high, e.g. 8",
    limit="Optional — makes it a stop-limit: fires at trigger, will not fill below this",
    quantity="Optional — defaults to the whole position",
)
@app_commands.autocomplete(ticker=_held_autocomplete)
async def slash_stop(interaction: discord.Interaction, ticker: str,
                     trigger: float | None = None, trail: float | None = None,
                     limit: float | None = None, quantity: int | None = None):
    """
    A protective order, placed at the broker rather than executed here.

    It leaves the queue as soon as somebody places it and then waits on the
    market instead of on a person — which is why it gets a state of its own,
    and why the bot watches the price so nobody has to.
    """
    if not await _gate(interaction, need="trade"):
        return
    await interaction.response.defer()

    ticker = ticker.upper().strip().lstrip("$")
    book   = await asyncio.to_thread(paper.Book)
    held   = book.position_size(ticker)
    if not held:
        await interaction.followup.send(
            f"The book holds no **${ticker}** to protect.", ephemeral=True)
        return
    if trigger is None and trail is None:
        await interaction.followup.send(
            "Give a `trigger` price, or a `trail` percentage for a trailing stop.",
            ephemeral=True)
        return

    qty   = float(quantity) if quantity else abs(held)
    if qty > abs(held):
        await interaction.followup.send(
            f"The book only holds {abs(held):,.0f} **${ticker}**.", ephemeral=True)
        return

    side  = "SELL" if held > 0 else "BUY"
    quote = await asyncio.to_thread(feed.quote_or_none, ticker)
    # The mark the stop will be watched against is in book money, and so is
    # everything stored here. The trigger she types is in ticket points, like
    # every other price a person enters, so it crosses once, here.
    native  = money.minor_of(quote.currency) if (quote and config.SPREAD_BET) \
        else (quote.currency if quote else config.BOOK_CURRENCY)
    price   = quote.in_book if quote else None
    said    = trigger
    trigger = _typed(trigger, native)
    limit   = _typed(limit, native)

    if trail:
        # A trail protects whichever way the position faces. On a long it sits
        # below the price and follows it up; on a short it sits above and
        # follows it down. Hardcoding the long case put a short's stop on the
        # wrong side, where it fired the moment it was placed, which read as
        # the bot refusing a perfectly sensible order.
        kind = paper.TRAILING
        if price is None:
            level = None
        elif side == "SELL":                 # protecting a long
            level = price * (1 - trail / 100.0)
        else:                                # protecting a short
            level = price * (1 + trail / 100.0)
    elif limit:
        kind, level = paper.STOP_LIMIT, trigger
    else:
        kind, level = paper.STOP, trigger

    # A stop above the price on a long would fire the moment it is placed.
    if level and price:
        wrong_side = (level >= price) if side == "SELL" else (level <= price)
        if wrong_side:
            await interaction.followup.send(
                f"That would fire immediately — **${ticker}** is {price:,.2f} and "
                f"the stop sits at {level:,.2f}. A stop goes on the other side.",
                ephemeral=True)
            return

    entry = await asyncio.to_thread(
        paper.request,
        user_id=interaction.user.id, user_name=interaction.user.display_name,
        ticker=ticker, side=side, quantity=qty, request_price=price,
        limit=limit, order_type=kind, trigger=level, trail_pct=trail,
        note=f"protect {abs(held):,.0f} {ticker}",
    )

    embed = discord.Embed(
        title = f"Stop queued — {side} {qty:,.0f} ${ticker}",
        color = COLORS["queue"],
    )
    embed.add_field(name="Type", value=_order_words(entry), inline=True)
    # Read back in the units it was typed in, beside the mark it will be
    # watched against, so the two can be compared at a glance.
    if said and config.SPREAD_BET:
        embed.add_field(name="Level", value=_native(said, native), inline=True)
    embed.add_field(name="Market now",
                    value=(f"{_native(money.points(price, config.BOOK_CURRENCY), native)}"
                           f"\n{_usd(price)}" if config.SPREAD_BET and price
                           else _usd(price)),
                    inline=True)
    embed.add_field(
        name  = "Next",
        value = "Jodie places it at the broker and runs `/placed`. After that it "
                "waits on the market, and the bot watches the price so nobody "
                "has to.",
        inline=False)
    await interaction.followup.send(embed=embed)
    await client.refresh_board()


@client.tree.command(name="placed", description="Mark an order as live at the broker")
@app_commands.describe(entry="Which order you have just placed")
async def slash_placed(interaction: discord.Interaction, entry: int):
    if not await _gate(interaction, need="fill"):
        return
    await interaction.response.defer()

    try:
        order = await asyncio.to_thread(
            paper.mark_resting, entry, interaction.user.display_name)
    except paper.TradeError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return

    level = paper.trigger_level(order)
    await interaction.followup.send(
        embed=discord.Embed(
            title       = f"Resting at the broker — #{order['id']}",
            description = f"{_order_words(order)} on {order['quantity']:,.0f} "
                          f"**${order['ticker']}**"
                          + (f", firing at {level:,.2f}" if level else "")
                          + ".\n\nIt is off the queue now and waits on the "
                            "market. You will be told if it goes.",
            color       = COLORS["info"],
        ).set_footer(text=f"placed by {interaction.user.display_name}")
    )
    await client.refresh_board()


async def _restable_autocomplete(interaction: discord.Interaction, current: str):
    try:
        return [
            app_commands.Choice(name=_clip(_entry_label(e), 100), value=e["id"])
            for e in paper.pending()
            if e.get("order_type") in paper.PROTECTIVE
            and (not current or current.lower() in _entry_label(e).lower())
        ][:25]
    except Exception:
        return []


slash_placed.autocomplete("entry")(_restable_autocomplete)


@client.tree.command(name="cancel",
                    description="Pull a request off the queue, or all of yours")
@app_commands.describe(
    entry="Which request. Leave it out to clear everything of yours.")
@app_commands.autocomplete(entry=_my_pending_autocomplete)
async def slash_cancel(interaction: discord.Interaction, entry: int | None = None):
    if not await _gate(interaction, need="trade"):
        return
    await interaction.response.defer()

    # No id means all of them. Somebody whose five requests have gone stale
    # while the filler was away should not have to run this five times.
    if entry is None:
        mine = [e for e in await asyncio.to_thread(paper.pending)
                if e["user_id"] == str(interaction.user.id)
                and e.get("order_type") not in paper.PROTECTIVE]
        if not mine:
            await interaction.followup.send(
                "You have nothing waiting on the queue.", ephemeral=True)
            return

        lines = [f"`#{e['id']}` {e['side']} {e['quantity']:,.0f} ${e['ticker']} "
                 f"· asked {_age(e['requested_at'])} ago" for e in mine]

        async def commit(inner: discord.Interaction):
            gone = await asyncio.to_thread(paper.cancel_all, interaction.user.id)
            await inner.followup.send(embed=discord.Embed(
                title       = f"Cleared {len(gone)}",
                description = "Your queue is empty. Any stop waiting to be "
                              "placed is untouched.",
                color       = COLORS["info"]))
            await client.refresh_board()

        await _send_view(
            interaction,
            embed = discord.Embed(
                title       = f"Clear all {len(mine)} of your requests?",
                description = _join_capped(lines, 1800),
                color       = COLORS["refused"]),
            view  = ConfirmAction(user_id=interaction.user.id, on_confirm=commit,
                                  label=f"Yes, clear all {len(mine)}"))
        return

    try:
        cancelled = await asyncio.to_thread(
            paper.cancel_request, entry, interaction.user.id,
            force=_is_filler(interaction),
        )
    except paper.TradeError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return

    await interaction.followup.send(
        embed=discord.Embed(
            title       = f"Cancelled #{cancelled['id']}",
            description = f"{cancelled['side']} {cancelled['quantity']:,.0f} "
                          f"**${cancelled['ticker']}** is off the queue.",
            color       = COLORS["info"],
        )
    )
    await client.refresh_board()


# ── Filling ───────────────────────────────────────────────────────────────────

@client.tree.command(name="queue", description="What is waiting to be put on")
async def slash_queue(interaction: discord.Interaction):
    if not await _gate(interaction):
        return
    await interaction.response.defer()
    items   = await asyncio.to_thread(paper.pending)
    settled = await asyncio.to_thread(paper.settled_today)
    await interaction.followup.send(embed=board_embed(items, settled))


@client.tree.command(name="requests", description="Your requests — what is waiting and what happened")
@app_commands.describe(member="Optional — look at someone else's")
async def slash_requests(interaction: discord.Interaction,
                         member: discord.Member | None = None):
    if not await _gate(interaction):
        return
    await interaction.response.defer()

    who     = member or interaction.user
    waiting = await asyncio.to_thread(paper.pending, who.id)
    recent  = await asyncio.to_thread(paper.recent, 30, who.id)
    queue   = await asyncio.to_thread(paper.pending)
    place   = {e["id"]: i for i, e in enumerate(queue)}

    embed = discord.Embed(
        title = f"{who.display_name}'s requests",
        color = COLORS["queue"] if waiting else COLORS["info"],
    )

    if waiting:
        lines = []
        for e in waiting:
            ahead = place.get(e["id"], 0)
            at    = f"limit {e['limit']:,.2f}" if e.get("limit") else "at market"
            line  = (f"`#{e['id']}` **{e['side']} {e['quantity']:,.0f} "
                     f"${e['ticker']}** {at} · waiting {_age(e['requested_at'])}"
                     f" · {'next' if ahead == 0 else f'{ahead} ahead'}")
            plan = []
            if e.get("target"):
                plan.append(f"target {e['target']:,.2f}")
            if e.get("stop"):
                plan.append(f"stop {e['stop']:,.2f}")
            if plan:
                line += f"\n　　{' · '.join(plan)}"
            lines.append(line)
        embed.add_field(name=f"Waiting ({len(waiting)})",
                        value=_clip(_join_capped(lines, 900), 1000), inline=False)
    else:
        embed.add_field(name="Waiting", value="Nothing on the queue.", inline=False)

    # What became of the recent ones, so "did mine go through?" is answerable
    # without scrolling the channel.
    done = [e for e in recent
            if e.get("kind", "TRADE") == "TRADE" and e.get("status") != paper.PENDING][:6]
    if done:
        lines = []
        for e in done:
            status = e.get("status")
            if status == paper.FILLED:
                bit = f"filled @ {e['fill_price']:,.2f}"
                req = e.get("request_price")
                if req:
                    drift = (e["fill_price"] - req) / req * (1 if e["side"] == "BUY" else -1)
                    bit += f" ({drift * 100:+.2f}% vs asked)"
            elif status == paper.REJECTED:
                bit = f"not filled — {_clip(e.get('reject_reason', ''), 40)}"
            else:
                bit = "cancelled"
            when = paper._ts(e.get("filled_at") or e["requested_at"])
            lines.append(f"`#{e['id']}` {e['side']} {e['quantity']:,.0f} "
                         f"${e['ticker']} — {bit} · {when:%d %b %H:%M}")
        embed.add_field(name="Recently", value=_clip("\n".join(lines), 1000),
                        inline=False)

    account  = await asyncio.to_thread(paper.Book)
    marks, _ = await _marks_for(set(account.positions()))
    equity   = account.equity(marks)
    embed.add_field(name="Cash", value=_usd(account.cash), inline=True)
    embed.add_field(
        name  = "Book",
        value = f"{_usd(equity)} "
                f"({(equity - config.STARTING_CASH) / config.STARTING_CASH * 100:+.2f}%)",
        inline=True,
    )
    embed.add_field(name="Open positions", value=str(len(account.positions())), inline=True)
    embed.set_footer(
        text="you are pinged automatically when one fills · /portfolio for positions"
    )
    await interaction.followup.send(embed=embed)


@client.tree.command(name="fill", description="Report what you actually got")
@app_commands.describe(
    entry="Pick from the list. It is the small #number, not the size.",
    price="What you got, IN POINTS as the ticket shows: 2735 means 27.35.",
    cost="Optional — what the broker actually charged. Left out, it is estimated.",
    note="Optional — anything worth recording about the fill",
)
@app_commands.autocomplete(entry=_queue_autocomplete)
async def slash_fill(interaction: discord.Interaction, entry: int,
                     price: float, cost: float | None = None, note: str = ""):
    if not await _gate(interaction, need="fill"):
        return
    await interaction.response.defer()

    data = await asyncio.to_thread(paper.load)
    try:
        req = paper._find(data, entry)
    except paper.TradeError as e:
        # She typed the size off the queue post, which is the biggest number
        # on it. Saying "no entry with id 25000" and stopping there leaves
        # her to work out what the right number even looks like, so the ones
        # actually waiting go in the message.
        waiting = await asyncio.to_thread(paper.pending)
        if waiting:
            lines = "\n".join(
                f"`/fill {w['id']}` — {w['side']} {w['quantity']:,.0f} "
                f"${w['ticker']}" + (f" at {_usd(w['stake'])}/pt"
                                     if w.get("stake") else "")
                for w in waiting[:5])
            await interaction.followup.send(
                f"{e}\n\nThe number is the small one beside the ticker, not "
                f"the size. Waiting right now:\n{lines}", ephemeral=True)
        else:
            await interaction.followup.send(
                f"{e}\n\nThere is nothing on the queue at the moment.",
                ephemeral=True)
        return
    if req.get("status") != paper.PENDING:
        await interaction.followup.send(
            f"#{entry} is already {req.get('status', '').lower()}.", ephemeral=True
        )
        return

    marks, _ = await _marks_for([req["ticker"]])
    market   = marks.get(req["ticker"])

    # She reads the price off IG, which shows a London share in pence. The
    # book is in pounds. Converting here, against the currency recorded when
    # the request was made, is the only thing standing between "3938" and a
    # position booked at a hundred times what it cost.
    native   = req.get("currency") or config.BOOK_CURRENCY
    typed    = float(price)

    # The price goes in points like every other, and she reads it off a
    # ticket that shows 2735 for 27.35. Typed as 27.35 it books at under
    # thirty pence, which the drift guard catches but cannot explain.
    quote = await asyncio.to_thread(feed.quote_or_none, req["ticker"])
    if quote is not None:
        units = _check_price_units(money.points(quote.price, quote.currency),
                                   price=typed)
        if units:
            await interaction.followup.send(units, ephemeral=True)
            return
    try:
        price = money.quote_to_book(typed, native)
    except money.RateError as e:
        await interaction.followup.send(
            embed=discord.Embed(
                title       = "No exchange rate",
                description = (f"{e}. The fill cannot be converted into "
                               f"{config.BOOK_CURRENCY}, and booking it at the "
                               "wrong rate is worse than booking it late. Try "
                               "again shortly."),
                color       = COLORS["danger"]),
            ephemeral=True)
        return

    decision = risk.check_fill(req, price, market)
    if not decision.ok:
        await interaction.followup.send(
            embed=discord.Embed(
                title       = f"Not booked — #{entry}",
                description = decision.reason,
                color       = COLORS["refused"],
            ),
            ephemeral=True,
        )
        return

    # Confirming a fill matters more than confirming a request: this is the one
    # place a typed price enters, it moves somebody else's book, and a wrong
    # price inside the sanity threshold is invisible afterwards.
    qty = float(req["quantity"])
    if cost is None:
        comm, reg = paper.total_cost(req["side"], qty, price, native)
        cost_label = (f"{_usd(comm)} commission"
                      + (f"\n+ {_usd(reg)} conversion" if reg else "")
                      + "\n_(estimated)_")
    else:
        comm, reg  = float(cost), 0.0
        cost_label = f"{_usd(comm)}  _(from the confirmation)_"
    converted = abs(price - typed) > 1e-9
    preview   = discord.Embed(
        title = f"Fill #{entry}? {req['side']} {qty:,.0f} ${req['ticker']} "
                f"@ {_native(typed, native)}",
        color = COLORS["refused"] if decision.warning else COLORS["queue"],
    )
    preview.add_field(name="For", value=req["user_name"], inline=True)
    if converted:
        # Shown explicitly, because a silent hundredfold conversion is exactly
        # as dangerous as a silent failure to make one.
        preview.add_field(
            name  = "Converted",
            value = f"{_native(typed, native)} → {_usd(price)} per share",
            inline=True)
    preview.add_field(name="Value", value=_usd(qty * price), inline=True)
    preview.add_field(name="Costs", value=cost_label, inline=True)
    preview.add_field(name="Market now", value=_usd(market), inline=True)
    if req.get("limit"):
        preview.add_field(name="They asked", value=f"limit {req['limit']:,.2f}", inline=True)
    if req.get("request_price"):
        drift = (price - req["request_price"]) / req["request_price"] \
            * (1 if req["side"] == "BUY" else -1)
        preview.add_field(
            name  = "Vs requested",
            value = f"{req['request_price']:,.2f} → {price:,.2f} ({drift * 100:+.2f}%)",
            inline=True,
        )
    if decision.warning:
        preview.add_field(name="⚠️ Read this twice", value=decision.warning, inline=False)
    preview.set_footer(text="the book changes when you confirm, not before")

    benchmark = await _benchmark()

    async def commit(inner: discord.Interaction):
        filled  = await asyncio.to_thread(
            paper.fill, entry, price, inner.user.display_name, benchmark, cost,
            typed if converted else None
        )
        account  = await asyncio.to_thread(paper.Book)
        marks, _ = await _marks_for(set(account.positions()))
        broken   = await asyncio.to_thread(paper.beats_record, filled["id"])
        high     = await asyncio.to_thread(paper.new_high, account.equity(marks))
        # A stop stated on the way in becomes a real order to place, rather
        # than staying an intention nobody acted on.
        protect  = await asyncio.to_thread(
            paper.protect_from, filled, marks.get(filled["ticker"]))
        await client.refresh_board()
        return (
            _ping_user(filled["user_id"]),
            _fill_embed(filled, account, marks, decision, note,
                        inner.user.display_name, inner.user.id, broken, high,
                        protect),
        )

    await _send_view(interaction, embed=preview,
                     view=ConfirmAction(user_id=interaction.user.id,
                                        on_confirm=commit, label="Yes, book it"))


def _fill_embed(filled: dict, account: "paper.Book", marks: dict,
                decision, note: str, by: str, by_id=None,
                broken: list[str] | None = None,
                high: dict | None = None,
                protect: dict | None = None) -> discord.Embed:
    price = float(filled["fill_price"])
    embed = discord.Embed(
        title = f"Filled #{filled['id']} — {filled['side']} "
                f"{filled['quantity']:,.0f} ${filled['ticker']} @ {price:,.2f}",
        color = COLORS["buy"] if filled["side"] == "BUY" else COLORS["sell"],
    )
    embed.add_field(name="For", value=filled["user_name"], inline=True)
    embed.add_field(name="Value", value=_usd(filled["quantity"] * price), inline=True)
    embed.add_field(
        name  = "Costs",
        value = f"{_usd(filled['commission'] + (filled['reg_fees'] or 0))}"
                + ("" if filled.get("costs_actual") else "  _(estimated)_"),
        inline=True,
    )
    req = filled.get("request_price")
    if req:
        drift = (price - req) / req * (1 if filled["side"] == "BUY" else -1)
        embed.add_field(
            name  = "Vs when requested",
            value = f"{req:,.2f} → {price:,.2f} ({drift * 100:+.2f}% "
                    f"{'worse' if drift > 0 else 'better'})",
            inline=True,
        )
    embed.add_field(name="Waited", value=_age(filled["requested_at"]), inline=True)

    # Everything the person who asked for it would otherwise have to go and
    # look up: what they now own, at what average, what is left, where they
    # stand overall.
    ticker = filled["ticker"]
    pos    = account.positions().get(ticker)
    if pos:
        value     = abs(pos["qty"]) * pos["avg_cost"]
        held_line = (f"{_position_word(pos['qty'])} @ {pos['avg_cost']:,.2f} avg"
                     f"\n{_usd(value)} at cost")
        mark = marks.get(ticker)
        if mark:
            held_line += f" · open {_signed((mark - pos['avg_cost']) * pos['qty'])}"
    else:
        held_line = "flat"
    still = _queued_by_ticker().get(ticker)
    if still and still["net"]:
        held_line += f"\n_{still['net']:+,.0f} more queued_"
    embed.add_field(name="Book now holds", value=held_line, inline=True)
    embed.add_field(name="Book cash", value=_usd(account.cash), inline=True)

    equity  = account.equity(marks)
    pnl_pct = (equity - config.STARTING_CASH) / config.STARTING_CASH * 100
    embed.add_field(
        name  = "Book value",
        value = f"{_usd(equity)} ({pnl_pct:+.2f}%)",
        inline=True,
    )

    pnl = account.pnl_by_trade.get(filled["id"])
    if pnl is not None and account.closing_by_trade.get(filled["id"], 0) > 0:
        held = account.hold_days.get(filled["id"], 0.0)
        embed.add_field(
            name  = "Realised on this",
            value = f"{_signed(pnl)} after {held:,.1f} day(s)",
            inline=True,
        )

    still = len(paper.pending(int(filled["user_id"])))
    if still:
        embed.add_field(
            name  = "Still queued",
            value = f"{still} more request(s) of theirs",
            inline=True,
        )
    if decision.warning:
        embed.add_field(name="Note", value=decision.warning, inline=False)
    # Worth marking as it is earned rather than leaving to be discovered weeks
    # later by somebody running /records.
    if protect:
        embed.add_field(
            name  = "🛡️ Stop raised automatically",
            value = f"They set a stop at {protect['trigger']:,.2f} when they "
                    f"asked. It is on the queue as `#{protect['id']}` — place it "
                    "at the broker and run `/placed`.",
            inline=False,
        )
    if high:
        embed.add_field(
            name  = "📈 New high for the book",
            value = f"**{_usd(high['now'])}** — past the {_usd(high['was'])} "
                    f"set on {high['when']}.",
            inline=False,
        )
    if broken:
        embed.add_field(
            name  = "🏆 New record",
            value = "That is the " + ", and the ".join(broken) + ". `/records`",
            inline=False,
        )
    if note:
        embed.add_field(name="Fill note", value=_clip(note, 1000), inline=False)
    if config.FILLER_USER_ID and str(by_id) != str(config.FILLER_USER_ID):
        embed.add_field(
            name  = "⚠️ Not filled by the usual filler",
            value = f"Booked by {by}, who is not <@{config.FILLER_USER_ID}>. "
                    "If they do not have the broker login, this records a trade "
                    "nobody actually placed.",
            inline=False,
        )
    embed.set_footer(text=f"filled by {by}")
    return embed


@client.tree.command(name="reject", description="Mark a request as unfillable")
@app_commands.describe(
    entry="Which request",
    reason="Why — halted, no borrow, no liquidity, price gone",
)
@app_commands.autocomplete(entry=_queue_autocomplete)
async def slash_reject(interaction: discord.Interaction, entry: int, reason: str = ""):
    if not await _gate(interaction, need="fill"):
        return
    await interaction.response.defer()

    try:
        req = await asyncio.to_thread(paper.get_entry, entry)
    except paper.TradeError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    if req.get("status") != paper.PENDING:
        await interaction.followup.send(
            f"#{entry} is not pending.", ephemeral=True
        )
        return

    preview = discord.Embed(
        title       = f"Reject #{entry}? {req['side']} {req['quantity']:,.0f} "
                      f"${req['ticker']}",
        description = f"It is {req['user_name']}'s request, waiting "
                      f"{_age(req['requested_at'])}. Rejecting takes it off the "
                      "board and books nothing — they can ask again straight away.",
        color       = COLORS["refused"],
    )
    preview.add_field(name="Reason", value=reason or "_none given_", inline=False)

    async def commit(inner: discord.Interaction):
        rejected = await asyncio.to_thread(
            paper.reject, entry, inner.user.display_name, reason
        )
        await client.refresh_board()
        return (
            _ping_user(rejected["user_id"]),
            discord.Embed(
                title       = f"Could not fill #{rejected['id']} — "
                              f"{rejected['side']} {rejected['quantity']:,.0f} "
                              f"${rejected['ticker']}",
                description = f"**{rejected['reject_reason']}**\n\nNothing was "
                              "booked and your cash is untouched. Ask again "
                              "whenever you like — a rejection does not count "
                              "as a duplicate.",
                color       = COLORS["refused"],
            ).set_footer(text=f"rejected by {inner.user.display_name}"),
        )

    await _send_view(interaction, embed=preview,
                     view=ConfirmAction(user_id=interaction.user.id,
                                        on_confirm=commit,
                                        label="Yes, reject it", danger=True))


@client.tree.command(name="reconcile", description="Match the book's cash to the real account")
@app_commands.describe(
    cash="What the broker shows as cash. Leave it out to just see what the book expects.",
    reason="Optional — what the difference was",
)
async def slash_reconcile(interaction: discord.Interaction,
                          cash: float | None = None, reason: str = ""):
    """
    The account is the source of truth; this is how the book defers to it.

    Catches everything a formula would otherwise guess at — commission the
    estimate got wrong, borrow actually charged, interest, a corporate action,
    a fee nobody predicted — without modelling any of them individually.
    """
    if not await _gate(interaction, need="fill"):
        return
    await interaction.response.defer()

    book     = await asyncio.to_thread(paper.Book)
    days, drift = await asyncio.to_thread(paper.reconciliation_age)

    # No figure given: report what the book expects so she can go and compare,
    # which is the half of this that needs no decision.
    if cash is None:
        embed = discord.Embed(
            title       = "What the book expects",
            description = f"Cash should be **{_usd(book.cash)}**.\n\nCompare it "
                          "with the account, then run `/reconcile <the real "
                          "figure>` if they differ.",
            color       = COLORS["info"],
        )
        if days is not None:
            embed.add_field(name="Last squared",
                            value=f"{days} day(s) ago", inline=True)
        if drift:
            embed.add_field(
                name  = "Estimated costs since",
                value = f"{_usd(drift)} the book had to guess at rather than read",
                inline=True)
        await interaction.followup.send(embed=embed)
        return

    gap = round(cash - book.cash, 2)

    if abs(gap) < 0.01:
        await interaction.followup.send(
            embed=discord.Embed(
                title       = "Already matching",
                description = f"The book shows {_usd(book.cash)} and so does the "
                              "account. Nothing to do.",
                color       = COLORS["good"],
            )
        )
        return

    preview = discord.Embed(
        title = f"Adjust the book by {_signed(gap)}?",
        color = COLORS["refused"],
    )
    preview.add_field(name="Book says", value=_usd(book.cash), inline=True)
    preview.add_field(name="Account says", value=_usd(cash), inline=True)
    preview.add_field(name="Difference", value=f"**{_signed(gap)}**", inline=True)
    if book.estimated_costs:
        preview.add_field(
            name  = "Worth knowing",
            value = f"{_usd(book.estimated_costs)} of costs so far were estimated "
                    "rather than read off a confirmation. That is the most likely "
                    "source of a gap this size.",
            inline=False,
        )
    preview.add_field(
        name  = "What this does",
        value = "Books the difference as a cash adjustment so the book matches "
                "the account. It does not change any position.",
        inline=False,
    )

    async def commit(inner: discord.Interaction):
        entry = await asyncio.to_thread(
            paper.record_adjustment,
            user_id=inner.user.id, user_name=inner.user.display_name,
            amount=gap, reason=reason,
        )
        after = await asyncio.to_thread(paper.Book)
        return discord.Embed(
            title       = f"Book reconciled — {_signed(gap)}",
            description = f"Cash is now {_usd(after.cash)}, matching the account."
                          + (f"\n_{entry['note']}_" if reason else ""),
            color       = COLORS["info"],
        ).set_footer(text=f"by {inner.user.display_name} · entry #{entry['id']}")

    await _send_view(interaction, embed=preview,
                     view=ConfirmAction(user_id=interaction.user.id,
                                        on_confirm=commit,
                                        label="Yes, adjust it"))


@client.tree.command(name="dividend", description="Record a dividend or other cash received")
@app_commands.describe(
    ticker="Which holding it came from",
    amount="Total cash received, not per share",
    note="Optional",
)
@app_commands.autocomplete(ticker=_traded_autocomplete)
async def slash_dividend(interaction: discord.Interaction, ticker: str,
                         amount: float, note: str = ""):
    if not await _gate(interaction, need="trade"):
        return
    await interaction.response.defer()

    try:
        entry = await asyncio.to_thread(
            paper.record_dividend,
            user_id=interaction.user.id, user_name=interaction.user.display_name,
            ticker=ticker, amount=amount, note=note,
        )
    except paper.TradeError as e:
        await interaction.followup.send(f"Not booked: {e}", ephemeral=True)
        return

    account = await asyncio.to_thread(paper.Book)
    await interaction.followup.send(
        embed=discord.Embed(
            title       = f"Dividend — {_usd(entry['amount'])} from ${entry['ticker']}",
            description = f"Cash is now {_usd(account.cash)}.",
            color       = COLORS["good"],
        ).set_footer(text=f"{entry['user_name']} · entry #{entry['id']}")
    )


@client.tree.command(name="mark", description="Set a price by hand for a position the feed cannot value")
@app_commands.describe(ticker="Ticker to mark", price="Price to value it at. 0 clears it.")
@app_commands.autocomplete(ticker=_held_autocomplete)
async def slash_mark(interaction: discord.Interaction, ticker: str, price: float):
    if not await _gate(interaction, need="trade"):
        return
    await interaction.response.defer()

    ticker = ticker.upper().strip().lstrip("$")
    # Typed off the same ticket as everything else, so converted the same way.
    quote  = await asyncio.to_thread(feed.quote_or_none, ticker)
    native = (money.minor_of(quote.currency) if (quote and config.SPREAD_BET)
              else (quote.currency if quote else
                    money.minor_of(config.BOOK_CURRENCY) if config.SPREAD_BET
                    else config.BOOK_CURRENCY))
    booked = _typed(price, native) if price else 0.0
    await asyncio.to_thread(paper.set_mark, ticker, booked,
                            interaction.user.display_name)
    if price <= 0:
        await interaction.followup.send(
            embed=discord.Embed(
                title       = f"Mark cleared — ${ticker}",
                description = "Back to the feed price, or cost if it has none.",
                color       = COLORS["info"],
            )
        )
        return
    await interaction.followup.send(
        embed=discord.Embed(
            title       = f"Mark set — ${ticker} at {price:,.2f}",
            description = "Overrides the feed for everyone until cleared with "
                          "`/mark` and a price of 0.",
            color       = COLORS["info"],
        ).set_footer(text=f"set by {interaction.user.display_name}")
    )


@client.tree.command(name="remove", description="Remove one of your entries — the last one by default")
@app_commands.describe(
    entry="Which entry. Leave it out and it takes your most recent.")
@app_commands.autocomplete(entry=_mine_autocomplete)
async def slash_remove(interaction: discord.Interaction, entry: int | None = None):
    """Undo and remove were the same idea: this is remove-the-last-one."""
    if not await _gate(interaction, need="trade"):
        return
    await interaction.response.defer()

    if entry is None:
        try:
            entry = (await asyncio.to_thread(
                paper.last_entry, interaction.user.id))["id"]
        except paper.TradeError as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
    await _confirm_removal(interaction, entry, "Remove")


async def _confirm_removal(interaction: discord.Interaction, entry_id: int,
                           verb: str) -> None:
    """
    Shared body of /undo and /remove.

    Both destroy an entry and recount the book, so both show the book as it
    will be *afterwards* before anything happens. That is only possible because
    positions are replayed: the post-removal state can be computed on a copy in
    memory and shown, rather than described.
    """
    try:
        entry, after = await asyncio.to_thread(paper.preview_without, entry_id)
    except paper.TradeError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return

    owner = entry["user_id"] == str(interaction.user.id)
    if not owner and not _is_admin(interaction):
        await interaction.followup.send(
            "That entry belongs to someone else.", ephemeral=True
        )
        return

    before = await asyncio.to_thread(paper.Book)
    marks, _ = await _marks_for(set(before.positions()) | set(after.positions()))

    kind = entry.get("kind", "TRADE")
    if kind == "DIVIDEND":
        what = f"dividend of {_usd(entry['amount'])} from ${entry['ticker']}"
    elif kind == "BORROW":
        what = f"borrow charge of {_usd(entry['amount'])} on ${entry['ticker']}"
    else:
        price = entry.get("fill_price")
        what  = (f"{entry['side']} {entry['quantity']:,.0f} ${entry['ticker']}"
                 + (f" @ {price:,.2f}" if price
                    else f" ({entry.get('status', '').lower()})"))

    embed = discord.Embed(
        title       = f"{verb} entry #{entry['id']}?",
        description = what + (f"\n_{_clip(entry['note'], 150)}_"
                              if entry.get("note") else ""),
        color       = COLORS["danger"],
    )
    if not owner:
        embed.add_field(name="Whose", value=f"{entry['user_name']}'s book", inline=False)

    ticker = entry.get("ticker")
    if ticker:
        embed.add_field(
            name  = f"${ticker} position",
            value = f"{_position_word(before.position_size(ticker))} → "
                    f"**{_position_word(after.position_size(ticker))}**",
            inline=True,
        )
    embed.add_field(
        name  = "Cash",
        value = f"{_usd(before.cash)} → **{_usd(after.cash)}**",
        inline=True,
    )
    embed.add_field(
        name  = "Equity",
        value = f"{_usd(before.equity(marks))} → "
                f"**{_usd(after.equity(marks))}**",
        inline=True,
    )
    embed.set_footer(text="the book is recounted from what is left — nothing is unwound")

    async def commit(inner: discord.Interaction):
        removed = await asyncio.to_thread(
            paper.remove, entry["id"], inner.user.id, force=_is_admin(inner)
        )
        account = await asyncio.to_thread(paper.Book)
        await client.refresh_board()
        return discord.Embed(
            title       = f"Removed entry #{removed['id']}",
            description = f"{what}\n\nRecounted from the remaining entries. "
                          f"Cash is now {_usd(account.cash)}.",
            color       = COLORS["info"],
        ).set_footer(text=f"removed by {inner.user.display_name}")

    await _send_view(interaction, embed=embed,
                     view=ConfirmAction(user_id=interaction.user.id,
                                        on_confirm=commit,
                                        label=f"Yes, {verb.lower()} it",
                                        danger=True))


# ── Reading the book ──────────────────────────────────────────────────────────

@client.tree.command(name="portfolio", description="The book — positions, cash and P&L")
async def slash_portfolio(interaction: discord.Interaction):
    if not await _gate(interaction):
        return
    await interaction.response.defer()

    # One book, so there is no "whose". Who did what lives in /leaderboard,
    # /log and /review.
    account       = await asyncio.to_thread(paper.Book)
    held          = account.positions()
    queued        = await asyncio.to_thread(_queued_by_ticker)
    marks, manual = await _marks_for(set(held) | set(queued))
    benchmark     = await _benchmark()

    embed = discord.Embed(title="The book", color=COLORS["info"])
    if not held:
        embed.description = "No open positions."
    else:
        lines = []
        for ticker, pos in sorted(held.items()):
            qty, avg = pos["qty"], pos["avg_cost"]
            mark     = marks.get(ticker)
            flag     = "ᴹ" if ticker in manual else ""
            side     = "short" if qty < 0 else "long "
            head     = f"`{ticker:<6}` {side} {abs(qty):>7,.0f} @ {avg:>8,.2f}"
            tail = _queued_tag(queued, ticker)
            if mark:
                lines.append(f"{head} → {mark:>8,.2f}{flag}  "
                             f"**{_signed((mark - avg) * qty)}**{tail}")
            else:
                lines.append(f"{head} → {'no mark':>8}  —{tail}")
        embed.description = _join_capped(lines)

    # Requests in names the book does not hold yet: bought and not-yet-bought
    # answered in one place.
    guards = await asyncio.to_thread(paper.resting)
    if guards:
        lines = []
        for g in guards:
            level = paper.trigger_level(g)
            state = ("**fired, awaiting the fill price**"
                     if g.get("status") == paper.TRIGGERED else "resting")
            lines.append(f"`#{g['id']}` {g['quantity']:,.0f} **${g['ticker']}** "
                         f"— {_order_words(g)}"
                         + (f", now {level:,.2f}" if level else "")
                         + f" · {state}")
        embed.add_field(name="Protection at the broker",
                        value=_clip(_join_capped(lines, 900), 1000), inline=False)

    incoming = [t for t in queued if t not in held]
    if incoming:
        lines = []
        for ticker in sorted(incoming):
            for e in queued[ticker]["requests"]:
                at = f"limit {e['limit']:,.2f}" if e.get("limit") else "at market"
                lines.append(f"`#{e['id']}` {e['side']} {e['quantity']:,.0f} "
                             f"**${ticker}** {at} — {e['user_name']}, "
                             f"{_age(e['requested_at'])}")
        embed.add_field(name="Requested, not filled yet",
                        value=_clip(_join_capped(lines, 900), 1000), inline=False)

    equity  = account.equity(marks)
    pnl_pct = (equity - config.STARTING_CASH) / config.STARTING_CASH * 100
    bench   = await asyncio.to_thread(paper.benchmark_return, benchmark)
    embed.add_field(name="Equity",   value=_usd(equity), inline=True)
    embed.add_field(name="Cash",     value=_usd(account.cash), inline=True)
    embed.add_field(name="Realised", value=_signed(account.realized), inline=True)
    embed.add_field(
        name  = "Total return",
        value = f"{_signed(equity - config.STARTING_CASH)} ({pnl_pct:+.2f}%)"
                + (f"\nvs {config.BENCHMARK_TICKER} {bench:+.2f}% → "
                   f"**{pnl_pct - bench:+.2f}%**" if bench is not None else ""),
        inline=True,
    )
    embed.add_field(
        name  = "Costs",
        value = f"{_usd(account.fees + account.reg_fees)} fees"
                + (f" · {_usd(account.borrow)} borrow" if account.borrow else ""),
        inline=True,
    )
    waiting = await asyncio.to_thread(paper.pending)
    if waiting:
        promised = await asyncio.to_thread(paper.committed, marks)
        free     = account.cash - promised["cash"]
        embed.add_field(
            name  = "On the queue",
            value = f"{len(waiting)} request(s)"
                    + (f"\n{_usd(promised['cash'])} promised, "
                       f"**{_usd(free)}** still free" if promised["cash"] else ""),
            inline=True)

    unmarked = [t for t in held if t not in marks]
    if unmarked:
        embed.add_field(
            name  = "Valued at cost",
            value = _clip(", ".join(sorted(unmarked)), 900)
                    + " — no price available, try `/mark`",
            inline=False,
        )
    footer = (f"started with {_usd(config.STARTING_CASH)} · "
              f"{account.trades} filled · shared by everyone")
    if manual:
        footer += " · ᴹ = manual mark"
    embed.set_footer(text=footer)
    await interaction.followup.send(embed=embed)


@client.tree.command(name="leaderboard", description="Who has made what for the book")
@app_commands.describe(period="Over what stretch — this week, this month, or since the start")
@app_commands.choices(period=[
    app_commands.Choice(name="this week",  value="week"),
    app_commands.Choice(name="this month", value="month"),
    app_commands.Choice(name="all time",   value="all"),
])
async def slash_leaderboard(interaction: discord.Interaction,
                            period: app_commands.Choice[str] | None = None):
    if not await _gate(interaction):
        return
    await interaction.response.defer()

    # Weekly by default, because a cumulative table is what makes people stop
    # playing: once somebody is far ahead, everyone else is racing for second
    # permanently.
    choice = (period.value if period else "week")
    today  = datetime.now(timezone.utc).date()
    if choice == "week":
        since, label = (today - timedelta(days=today.weekday())).isoformat(), "this week"
    elif choice == "month":
        since, label = today.replace(day=1).isoformat(), "this month"
    else:
        since, label = None, "since the start"

    tickers   = await asyncio.to_thread(paper.held_tickers)
    marks, _  = await _marks_for(tickers)
    benchmark = await _benchmark()
    rows      = await asyncio.to_thread(paper.scoreboard, since)
    summary   = await asyncio.to_thread(paper.book_summary, marks, benchmark)

    if not rows:
        await interaction.followup.send(
            "Nobody has had a trade filled in that stretch." if since
            else "Nobody has had a trade filled yet."
        )
        return

    medals = ["🥇", "🥈", "🥉"]
    lines  = []
    for i, r in enumerate(rows):
        rank = medals[i] if i < len(medals) else f"`{i + 1}.`"
        line = f"{rank} **{r['name']}** — {_signed(r['realized'])}"
        if r["closed"]:
            line += (f" over {r['closed']} closed "
                     f"({r['wins']}W/{r['losses']}L, {r['win_rate']:.0f}%)")
        else:
            line += f" · {r['trades']} trade(s), none closed yet"
        if r["pending"]:
            line += f" · {r['pending']} queued"
        lines.append(line)

    embed = discord.Embed(
        title       = f"Who has made what — {label}",
        description = _join_capped(lines),
        color       = COLORS["info"],
    )
    # The book first, because that is the thing that is actually up or down.
    # The table under it is credit for decisions, not ownership of a share.
    book_line = (f"{_usd(summary['equity'])} · "
                 f"{_signed(summary['pnl'])} ({summary['pnl_pct']:+.2f}%)")
    if summary["benchmark"] is not None:
        book_line += (f" · {config.BENCHMARK_TICKER} did "
                      f"{summary['benchmark']:+.2f}% → "
                      f"**{summary['pnl_pct'] - summary['benchmark']:+.2f}%**")
    embed.add_field(name="The book", value=book_line, inline=False)
    embed.set_footer(
        text="realised P&L from each member's own trades. Open positions belong "
             "to the book, so they are not counted to anyone."
    )
    await interaction.followup.send(embed=embed)


@client.tree.command(name="hall", description="All-time bests, and who is best at what")
async def slash_hall(interaction: discord.Interaction):
    """
    Records and awards on one page, because nobody ever wanted one without the
    other and two commands for one idea is one too many.
    """
    if not await _gate(interaction):
        return
    await interaction.response.defer()

    r      = await asyncio.to_thread(paper.records)
    prizes = await asyncio.to_thread(paper.awards)
    if not r["entries"]:
        await interaction.followup.send("Nothing has been traded yet.")
        return

    def when(row):
        ts = row.get("when") or ""
        return f" · {paper._ts(ts):%d %b %Y}" if ts else ""

    def trade_line(row, value):
        if row is None:
            return "—"
        line = (f"**{value}** — {row['who']}, {row['side']} "
                f"{row['quantity']:,.0f} ${row['ticker']}"
                + (f" @ {row['price']:,.2f}" if row.get("price") else "")
                + when(row))
        if row.get("note"):
            line += f"\n_{_clip(row['note'], 90)}_"
        return line

    embed = discord.Embed(
        title       = "Hall of fame",
        description = "Computed from the whole log, so these stand until "
                      "somebody beats them.",
        color       = COLORS["good"],
    )
    embed.add_field(name="🏆 Biggest win",
                    value=_clip(trade_line(r["biggest_win"],
                        _signed(r["biggest_win"]["value"]) if r["biggest_win"] else ""), 1000),
                    inline=False)
    embed.add_field(name="💀 Biggest loss",
                    value=_clip(trade_line(r["biggest_loss"],
                        _signed(r["biggest_loss"]["value"]) if r["biggest_loss"] else ""), 1000),
                    inline=False)
    if r["best_r"]:
        br = r["best_r"]
        embed.add_field(
            name  = "🎯 Best against their own stop",
            value = _clip(f"**{br['r']:+.2f}R** — {br['who']}, ${br['ticker']} "
                          f"in at {br['price']:,.2f}, stop {br['stop']:,.2f}, "
                          f"out at {br['exit']:,.2f}", 1000),
            inline=False)
    if r["worst_r"] and r["worst_r"]["r"] < -1.2:
        wr = r["worst_r"]
        embed.add_field(
            name  = "🩹 Worst stop-busting",
            value = _clip(f"**{wr['r']:+.2f}R** — {wr['who']}, ${wr['ticker']}: "
                          f"said {wr['stop']:,.2f}, got out at {wr['exit']:,.2f}", 1000),
            inline=False)

    bits = []
    if r["best_week"]:
        bits.append(f"📅 best week **{r['best_week']['value']:+.2f}%**")
    if r["peak_equity"]:
        bits.append(f"👑 high water **{_usd(r['peak_equity']['value'])}**")
    if r["longest_hold"]:
        bits.append(f"⏳ longest hold **{r['longest_hold']['value']:,.1f}d** "
                    f"({r['longest_hold']['who']})")
    if r["biggest_trade"]:
        bits.append(f"🐘 biggest trade **{_usd(r['biggest_trade']['value'])}**")
    if bits:
        embed.add_field(name="The book", value=_clip(" · ".join(bits), 1000),
                        inline=False)

    if prizes:
        # The leaderboard has one winner. These do not.
        embed.add_field(
            name  = "Who is best at what",
            value = _clip("\n".join(f"{p['title']} — **{p['holder']}**, "
                                    f"{p['detail']}" for p in prizes), 1000),
            inline=False)
    else:
        embed.add_field(
            name  = "Who is best at what",
            value = f"Nobody has {config.AWARD_MIN_TRADES} entries yet.",
            inline=False)

    embed.set_footer(text=f"{r['entries']} entries from {r['members']} member(s) · "
                          "remove a trade and these correct themselves")
    await interaction.followup.send(embed=embed)


@client.tree.command(name="copy", description="Request the same trade someone else just made")
@app_commands.describe(
    entry="Whose trade to copy — start typing a name or ticker",
    quantity="How many shares you want. Omitted means the same size they did.",
)
async def slash_copy(interaction: discord.Interaction, entry: int,
                     quantity: int | None = None):
    """
    Watching someone trade and being one click from doing it yourself is the
    difference between a channel people read and one they use. The copy is a
    normal request: same checks, their size unless you say otherwise, and it
    still has to be filled.
    """
    if not await _gate(interaction, need="trade"):
        return
    await interaction.response.defer()

    try:
        source = await asyncio.to_thread(paper.get_entry, entry)
    except paper.TradeError as e:
        await interaction.followup.send(str(e), ephemeral=True)
        return
    if source.get("kind", "TRADE") != "TRADE" or source.get("status") != paper.FILLED:
        await interaction.followup.send(
            "You can only copy a trade that actually filled.", ephemeral=True
        )
        return
    if source["user_id"] == str(interaction.user.id):
        await interaction.followup.send(
            "That one is already yours — `/buy` or `/sell` to add to it.",
            ephemeral=True,
        )
        return

    note = f"copying {source['user_name']}"
    if source.get("note"):
        note += f" — {_clip(source['note'], 120)}"
    await _propose(
        interaction, source["ticker"], source["side"],
        float(quantity if quantity else source["quantity"]),
        None, source.get("target"), source.get("stop"), note,
    )


async def _copyable_autocomplete(interaction: discord.Interaction, current: str):
    """Recently filled trades by anyone else, newest first."""
    try:
        out = []
        for e in reversed(paper.recent(40)):
            if (e.get("kind", "TRADE") != "TRADE"
                    or e.get("status") != paper.FILLED
                    or e["user_id"] == str(interaction.user.id)):
                continue
            label = (f"{e['user_name']}: {e['side']} {e['quantity']:,.0f} "
                     f"{e['ticker']} @ {e['fill_price']:,.2f}")
            if current and current.lower() not in label.lower():
                continue
            out.append(app_commands.Choice(name=_clip(label, 100), value=e["id"]))
        return out[:25]
    except Exception:
        return []


slash_copy.autocomplete("entry")(_copyable_autocomplete)


def _log_line(e: dict, pnls: dict) -> str:
    """One entry as it reads in the log. Pulled out of the loop that built it,
    which was four levels deep by the time it handled every kind of entry."""
    stamp = paper._ts(e.get("filled_at") or e.get("requested_at")
                      or e.get("ts", "")).strftime("%m-%d %H:%M")
    who   = e.get("user_name") or "the book"
    kind  = e.get("kind", "TRADE")

    if kind == "DIVIDEND":
        line = (f"`{stamp}` **{who}** — dividend {_usd(e['amount'])} "
                f"from ${e['ticker']}")
    elif kind == "BORROW":
        line = f"`{stamp}` **{who}** — borrow −{_usd(e['amount'])} on ${e['ticker']}"
    elif kind == "ADJUST":
        line = (f"`{stamp}` **{who}** — reconciled "
                f"{_signed(e['amount'])} against the account")
    elif e.get("status") == paper.FILLED:
        line = (f"`{stamp}` **{who}** — {e['side']} {e['quantity']:,.0f} "
                f"${e['ticker']} @ {e['fill_price']:,.2f}")
        pnl = pnls.get(e["id"])
        if pnl is not None and abs(pnl) > 0.001:
            line += f"  **{_signed(pnl)}**"
    else:
        status = (e.get("status") or "").lower()
        line = (f"`{stamp}` **{who}** — {e['side']} {e['quantity']:,.0f} "
                f"${e['ticker']} _{status}_")
        if e.get("status") == paper.REJECTED and e.get("reject_reason"):
            line += f" ({_clip(e['reject_reason'], 40)})"

    note = (e.get("note") or "").strip()
    return line + (f" · _{_clip(note, 60)}_" if note else "")


@client.tree.command(name="log", description="Recent entries, or everything in one ticker")
@app_commands.describe(
    member="Optional — only this member's entries",
    ticker="Optional — only this ticker, with the running position",
)
@app_commands.autocomplete(ticker=_traded_autocomplete)
async def slash_log(interaction: discord.Interaction,
                    member: discord.Member | None = None,
                    ticker: str | None = None):
    """Log and history differed only by a filter, so it is a filter."""
    if not await _gate(interaction):
        return
    await interaction.response.defer()

    pnls = await asyncio.to_thread(paper.pnl_by_trade)

    if ticker:
        ticker = ticker.upper().strip().lstrip("$")
        rows, position, realised = await asyncio.to_thread(
            paper.history, ticker, member.id if member else None)
        if not rows:
            await interaction.followup.send(
                f"The book has never traded **${ticker}**.", ephemeral=True)
            return

        lines = []
        for r in rows:
            stamp = paper._ts(r.get("filled_at") or r.get("ts", "")).strftime("%m-%d %H:%M")
            kind  = r.get("kind", "TRADE")
            if kind in ("DIVIDEND", "BORROW", "ADJUST"):
                lines.append(_log_line(r, pnls))
                continue
            tail = f"  **{_signed(r['pnl'])}**" if abs(r["pnl"]) > 0.001 else ""
            lines.append(
                f"`{stamp}` {r['user_name']} {r['side']:<4} {r['quantity']:>7,.0f} @ "
                f"{r['fill_price']:>8,.2f} → {r['running']:>7,.0f} held{tail}")
            note = (r.get("note") or "").strip()
            if note:
                lines.append(f"　　_{_clip(note, 70)}_")

        marks, _ = await _marks_for([ticker])
        embed = discord.Embed(
            title       = f"${ticker} — the book's history",
            description = _join_capped(lines),
            color       = COLORS["good"] if realised >= 0 else COLORS["bad"])
        embed.add_field(name="Position now", value=_position_word(position), inline=True)
        embed.add_field(name="Realised in this name",
                        value=_signed(realised), inline=True)
        if position and marks.get(ticker):
            book = await asyncio.to_thread(paper.Book)
            pos  = book.positions().get(ticker)
            if pos:
                embed.add_field(
                    name  = "Open P&L",
                    value = _signed((marks[ticker] - pos["avg_cost"]) * pos["qty"]),
                    inline=True)
        await interaction.followup.send(embed=embed)
        return

    entries = await asyncio.to_thread(paper.recent, 15, member.id if member else None)
    if not entries:
        await interaction.followup.send("Nothing in the book yet.")
        return

    who = f" — {member.display_name}" if member else ""
    await interaction.followup.send(
        embed=discord.Embed(
            title       = f"Entry log{who}",
            description = _join_capped([_log_line(e, pnls) for e in entries]),
            color       = COLORS["info"],
        ).set_footer(text="times UTC · the number is what that entry realised")
    )


def _review_headline(embed, *, member, account, stats, total, pnl_pct,
                     bench, drawdown) -> None:
    """
    The top row. A member's score is what their own decisions realised; the
    book's equity, drawdown and benchmark are the book's, so the two scopes
    show different things rather than the same numbers relabelled.
    """
    if member:
        embed.add_field(name="Realised by them",
                        value=_signed(stats["realized"]), inline=True)
        embed.add_field(name="Trades filled",
                        value=str(len(account.entries_of(member.id))), inline=True)
        embed.add_field(name="Their costs",
                        value=_usd(stats["fees"] + stats["reg_fees"]), inline=True)
        return

    embed.add_field(name="Total return",
                    value=f"{_signed(total)} ({pnl_pct:+.2f}%)", inline=True)
    embed.add_field(
        name  = f"vs {config.BENCHMARK_TICKER}",
        value = (f"{_pct(bench)} → **{pnl_pct - bench:+.2f}%**"
                 if bench is not None else "—"),
        inline=True)
    embed.add_field(
        name  = "Max drawdown",
        value = (f"−{drawdown['pct']:.1f}% ({_usd(drawdown['amount'])})"
                 if drawdown["days"] > 1 else "not enough history yet"),
        inline=True)


def _review_quality(embed, stats, plans) -> None:
    """Hit rate, expectancy, R, holding, streaks, sizing — how it was traded."""
    thin = 0 < stats["closed"] < config.MIN_SAMPLE_FOR_STATS
    embed.add_field(
        name  = "Closed trades",
        value = (f"{stats['wins']}W / {stats['losses']}L — "
                 f"{stats['win_rate']:.0f}% hit rate" if stats["closed"]
                 else "none closed yet")
                + (f"\n_{stats['closed']} trades is too few to read much into_"
                   if thin else ""),
        inline=True)

    if stats["closed"] >= 3:
        now  = stats["streak_now"]
        runs = (f"best {stats['streak_best']} in a row · "
                f"worst {abs(stats['streak_worst'])} in a row")
        if now <= -3:
            current = (f"**{abs(now)} losses in a row right now** — the next one "
                       "is where people size up to make it back")
        elif now >= 3:
            current = f"**{now} wins in a row right now**"
        else:
            current = f"currently {abs(now)} {'win' if now > 0 else 'loss'}"
        embed.add_field(name="Streak", value=f"{current}\n{runs}", inline=False)

    if stats["slippage"]:
        embed.add_field(
            name  = "Avg slippage on fills",
            value = f"{stats['slippage']:+.2f}% vs the price when requested",
            inline=True)

    if stats["closed"]:
        pf = stats["profit_factor"]
        embed.add_field(
            name  = "Expectancy per trade",
            value = f"{_signed(stats['expectancy'])} · profit factor "
                    + ("∞" if pf == float("inf") else f"{pf:.2f}"),
            inline=True)
        embed.add_field(
            name  = "Average win vs average loss",
            value = f"{_signed(stats['avg_win'])} against {_signed(stats['avg_loss'])}",
            inline=True)

        line = (f"winners {stats['hold_wins']:.1f} days, losers "
                f"{stats['hold_losses']:.1f} days")
        if stats["hold_losses"] > stats["hold_wins"] * 1.25:
            line += "  — you are holding losers longer than winners"
        for b in stats["by_hold"]:
            line += (f"\n`{b['label']:<13}` {b['count']:>2} trades, "
                     f"{b['wins']}W — **{_signed(b['pnl'])}**")
        embed.add_field(name="How long you hold", value=_clip(line, 1000), inline=False)

    rs = [p["r_multiple"] for p in plans if p.get("r_multiple") is not None]
    if rs:
        wins_r   = [r for r in rs if r > 0]
        losses_r = [r for r in rs if r <= 0]
        worst    = min(rs)
        line = (f"avg winner **{sum(wins_r) / len(wins_r):+.2f}R**"
                if wins_r else "no winners yet")
        if losses_r:
            line += f" · avg loser **{sum(losses_r) / len(losses_r):+.2f}R**"
        line += f" · worst **{worst:+.2f}R**"
        line += (f"\nExpectancy **{sum(rs) / len(rs):+.2f}R per trade** — "
                 + ("the method pays" if sum(rs) / len(rs) > 0
                    else "the method does not pay yet"))
        if worst < -1.5:
            line += ("\nA loss past −1R means the stop was not respected — "
                     "that is the number to fix first.")
        embed.add_field(name=f"Measured against your own stops ({len(rs)} trades)",
                        value=_clip(line, 1000), inline=False)

    if stats["sized_trades"] >= 3:
        spread = stats["size_max"] - stats["size_min"]
        line = (f"median **{stats['size_median']:.1f}%** of the book, "
                f"range {stats['size_min']:.1f}–{stats['size_max']:.1f}%")
        if spread > 10 and stats["size_max"] > 2 * max(stats["size_median"], 0.1):
            line += ("\nSizing is uneven. In retail data, outsized positions "
                     "track worse entry and exit timing more closely than "
                     "trading often does.")
        embed.add_field(name="Position size", value=_clip(line, 1000), inline=False)


def _review_names(embed, names) -> None:
    """What worked and what did not, by ticker."""
    winners = [n for n in names if n["total"] > 0.005][:5]
    losers  = [n for n in reversed(names) if n["total"] < -0.005][:5]

    def lines(rows):
        out = []
        for n in rows:
            bits = []
            if abs(n["realized"]) > 0.005:
                bits.append(f"{_signed(n['realized'])} closed")
            if abs(n["unrealized"]) > 0.005:
                bits.append(f"{_signed(n['unrealized'])} open")
            out.append(f"`{n['ticker']:<6}` **{_signed(n['total'])}**"
                       + (f"  ({', '.join(bits)})" if bits else ""))
        return "\n".join(out) or "—"

    embed.add_field(name="What went well",
                    value=_clip(lines(winners), 1000) if winners else "nothing up yet",
                    inline=False)
    embed.add_field(name="What went wrong",
                    value=_clip(lines(losers), 1000) if losers else "nothing down yet",
                    inline=False)


def _review_plan(embed, plans) -> None:
    """Of the trades that stated a target and a stop, what actually happened."""
    closed = [p for p in plans if not p["open"] and p["exit"]]
    if not closed:
        return
    kept    = [p for p in closed if p["verdict"] in ("target reached", "stopped out")]
    offplan = [p for p in closed if p["verdict"] == "closed off-plan"]
    value   = f"{len(kept)} of {len(closed)} closed where you said they would"
    if offplan:
        value += "\n" + "\n".join(
            f"`{p['ticker']:<6}` in {p['entry']:,.2f}, "
            + (f"stop {p['stop']:,.2f}, " if p["stop"] else "")
            + (f"target {p['target']:,.2f}, " if p["target"] else "")
            + f"out {p['exit']:,.2f}"
            for p in offplan[:4])
    embed.add_field(name="Stuck to the plan", value=_clip(value, 1000), inline=False)


def _review_horizon(embed, plans) -> None:
    """
    Whether trades lasted as long as they were meant to.

    Only overrunning is reported. Closing early is a judgment made with
    information nobody had at the start; treating it as a failure would push
    people to sit in trades they want out of, which is the opposite of the
    habit this is for.
    """
    said = [p for p in plans if p.get("horizon") and p.get("held_days") is not None]
    if len(said) < config.HORIZON_MIN_SAMPLE:
        return

    over = [p for p in said if p["horizon_verdict"] == "held longer than planned"]
    value = f"{len(said) - len(over)} of {len(said)} ran as long as you said"
    if over:
        value += "\n" + "\n".join(
            f"`{p['ticker']:<6}` called a **{paper.horizon_label(p['horizon']).lower()}**, "
            f"held {p['held_days']:,.0f} day(s)"
            + ("  _(still open)_" if p["open"] else "")
            for p in sorted(over, key=lambda r: -r["held_days"])[:4])
        if len(over) >= len(said) / 2:
            value += ("\n\nMore than half. A trade that outlives its plan is "
                      "usually one that went the wrong way and got reclassified "
                      "rather than closed.")
    embed.add_field(name="Held as long as you meant to",
                    value=_clip(value, 1000), inline=False)


def _review_building(embed, user_id) -> None:
    """Positions somebody started building and did not finish."""
    data  = paper.load()
    seen  = {e["ticker"] for e in data["entries"]
             if e.get("kind", "TRADE") == "TRADE"
             and str(e["user_id"]) == str(user_id) and e.get("portion")}
    rows  = []
    for ticker in sorted(seen):
        plan = paper.build_plan(user_id, ticker, data)
        if not plan or plan["complete"]:
            continue
        rows.append(f"`{ticker:<6}` got to **{plan['built']:,.0f}%** of a "
                    f"full position over {plan['trades']} trade(s) · the last "
                    f"{plan['left']:,.0f}% never went on")
    if rows:
        embed.add_field(
            name  = "Started building, not finished",
            value = _clip("\n".join(rows[:5]), 1000)
                    + "\n\n_Half a position is a different trade from the one "
                      "you planned, and usually a worse one._",
            inline=False)


def _review_trades(embed, stats) -> None:
    """The best and the worst, with whatever was written at the time."""
    for label, trade in (("Best trade", stats["best"]), ("Worst trade", stats["worst"])):
        if not trade:
            continue
        when = paper._ts(trade.get("filled_at") or "").strftime("%d %b")
        text = (f"{_signed(trade['pnl'])} — {trade['side']} "
                f"{trade['quantity']:,.0f} ${trade['ticker']} @ "
                f"{trade['fill_price']:,.2f} on {when}, held "
                f"{trade['held']:,.1f} day(s)")
        note = (trade.get("note") or "").strip()
        if note:
            text += f"\n_{_clip(note, 300)}_"
        embed.add_field(name=label, value=_clip(text, 1000), inline=False)


@client.tree.command(name="review", description="What went well and what went wrong")
@app_commands.describe(member="Optional — look at one person's own trades instead of the book")
async def slash_review(interaction: discord.Interaction,
                       member: discord.Member | None = None):
    if not await _gate(interaction):
        return
    await interaction.response.defer()

    account = await asyncio.to_thread(paper.Book)
    if account.trades == 0:
        await interaction.followup.send("Nothing has been filled yet.", ephemeral=True)
        return

    # With no member it reviews the book; with one it reviews that person's own
    # decisions. The book's equity and drawdown are the book's, and crediting
    # them to whoever is being looked at would invent an ownership that does
    # not exist.
    scope = member.id if member else None
    if member and not account.entries_of(member.id):
        await interaction.followup.send(
            f"{member.display_name} has not had a trade filled yet.", ephemeral=True)
        return

    marks, _  = await _marks_for(set(account.positions()))
    benchmark = await _benchmark()
    names     = await asyncio.to_thread(paper.by_ticker, marks, scope)
    stats     = await asyncio.to_thread(paper.closed_stats, scope)
    plans     = await asyncio.to_thread(paper.plan_adherence, scope, marks)

    equity   = account.equity(marks)
    total    = equity - config.STARTING_CASH
    pnl_pct  = total / config.STARTING_CASH * 100
    bench    = await asyncio.to_thread(paper.benchmark_return, benchmark)
    drawdown = await asyncio.to_thread(paper.max_drawdown, equity)

    headline = stats["realized"] if member else total
    embed = discord.Embed(
        title = f"{member.display_name} — their trades" if member
                else "The book — review",
        color = COLORS["good"] if headline >= 0 else COLORS["bad"])

    _review_headline(embed, member=member, account=account, stats=stats,
                     total=total, pnl_pct=pnl_pct, bench=bench, drawdown=drawdown)
    if not member:
        embed.add_field(
            name  = "Costs",
            value = f"{_usd(stats['fees'] + stats['reg_fees'])} fees"
                    + (f" · {_usd(stats['borrow'])} borrow" if stats["borrow"] else ""),
            inline=True)
    _review_quality(embed, stats, plans)
    _review_names(embed, names)
    _review_plan(embed, plans)
    _review_horizon(embed, plans)
    if scope is not None:
        await asyncio.to_thread(_review_building, embed, scope)

    for note in lessons.most_useful(lessons.review_notes(
            stats=stats, plans=plans, account=account,
            pnl_pct=pnl_pct, benchmark=bench)):
        embed.add_field(name=f"— {note.title}",
                        value=_clip(f"{note.body}\n_{_GRADE[note.grade]}_", 1024),
                        inline=False)

    _review_trades(embed, stats)
    embed.set_footer(
        text=("their own trades · the book itself is in /portfolio" if member
              else f"{account.trades} filled · {stats['open']} open · "
                   f"{drawdown['days']} day(s) of equity history"))
    await interaction.followup.send(embed=embed)


@client.tree.command(name="status", description="Marks, limits, costs and halt state")
async def slash_status(interaction: discord.Interaction):
    if not _check_channel(interaction):
        await _deny(interaction, "This bot only works in its own trading channel.")
        return
    await interaction.response.defer()

    halted, halted_by = await asyncio.to_thread(paper.is_halted)
    probe  = await asyncio.to_thread(feed.quote_or_none, config.BENCHMARK_TICKER)
    manual = await asyncio.to_thread(paper.manual_marks)
    items  = await asyncio.to_thread(paper.pending)

    embed = discord.Embed(
        title = "Status",
        color = COLORS["refused"] if halted else COLORS["info"],
    )
    days, drift = await asyncio.to_thread(paper.reconciliation_age)
    embed.add_field(name="Queue", value=f"{len(items)} waiting", inline=True)
    if days is not None:
        overdue = days >= config.RECONCILE_EVERY_DAYS
        embed.add_field(
            name  = "Squared with the account",
            value = (f"{days} day(s) ago" if not overdue
                     else f"**{days} day(s) ago** — worth a `/reconcile`")
                    + (f"\n{_usd(drift)} of costs estimated since" if drift else ""),
            inline=True)
    embed.add_field(
        name  = "Book",
        value = f"HALTED by {halted_by or 'an admin'}" if halted else "open",
        inline=True,
    )
    embed.add_field(name="Marks", value=feed.describe(), inline=False)
    embed.add_field(
        name  = "Surviving a restart",
        value = ("Requests typed as messages (`buy AAPL 10`) are read back if "
                 "the bot is off and get queued on startup. **Slash commands "
                 "are not** — Discord keeps no record of one nobody answered."
                 if config.TEXT_REQUESTS and client.reading_text else
                 "Off. Nothing typed while the bot is away can be recovered, "
                 "because it cannot read message text: the Message Content "
                 "intent is not enabled for it."),
        inline=False,
    )
    embed.add_field(
        name  = f"{config.BENCHMARK_TICKER} probe",
        value = (f"{_usd(probe.in_book)} via {probe.source}" if probe
                 else "unavailable — the benchmark column will be blank"),
        inline=False,
    )
    if manual:
        embed.add_field(
            name  = "Manual marks",
            value = _clip(", ".join(f"{t} {v['price']:,.2f}"
                                    for t, v in sorted(manual.items())), 1000),
            inline=False,
        )
    embed.add_field(
        # The book is shared, so these are the book's marks and not anybody's
        # own allowance. They warn rather than refuse, and the amounts carry
        # a currency sign like every other figure here.
        name  = "Size marks (the whole book)",
        value = (f"trade {config.MAX_ORDER_PCT:.0%} ({_usd(config.MAX_ORDER_USD)}) · "
                 f"one name {config.MAX_POSITION_PCT:.0%} "
                 f"({_usd(config.MAX_POSITION_USD)}) · "
                 f"invested {config.MAX_GROSS_EXPOSURE_PCT:.0%} "
                 f"({_usd(config.MAX_GROSS_EXPOSURE_USD)})\n"
                 "Past these you are warned and asked to confirm, not stopped. "
                 "Running out of cash still stops you.\n"
                 + (f"Shorts {'on' if config.ALLOW_SHORTS else 'off'}. "
                    "The book charges the full size against cash; IG only "
                    "holds margin, so the book fills up well before the "
                    "account does."
                    if config.SPREAD_BET else
                    f"Shorts {'on' if config.ALLOW_SHORTS else 'off'} · no margin")),
        inline=False,
    )
    embed.add_field(
        name  = "Costs",
        value = (("**Spread betting.** No commission: the cost is the spread, "
                  "and that is already inside whatever price was actually got, "
                  "so it is not charged again here. No conversion fee either, "
                  "because a bet in "
                  f"{config.BOOK_CURRENCY} per point never exchanges currency.\n"
                  if config.SPREAD_BET else
                  f"UK {config.COMMISSION_PCT_UK * 100:,.2f}% · "
                  f"US {config.COMMISSION_PER_SHARE_US:,.2f}/share · "
                  f"conversion {config.FX_FEE_PCT * 100:,.1f}% each way\n")
                 + f"Overnight funding about "
                   f"{paper.funding_rate('BUY') * 100:,.1f}%/yr on a long, "
                   f"{paper.funding_rate('SELL') * 100:,.1f}%/yr on a short\n"
                   "_estimates; the real figure comes off the confirmation_"),
        inline=False,
    )
    embed.add_field(
        name  = "Pinging",
        value = (f"debounced {config.PING_DEBOUNCE_SECONDS // 60}m "
                 f"(max {config.PING_MAX_WAIT_SECONDS // 60}m), quiet "
                 f"{config.QUIET_HOURS_START_ET}:00–"
                 f"{config.QUIET_HOURS_END_ET}:00 ET, digest "
                 f"{config.DIGEST_HOUR_ET:02d}:{config.DIGEST_MINUTE_ET:02d} ET"),
        inline=False,
    )
    await interaction.followup.send(embed=embed)


# ── Admin ─────────────────────────────────────────────────────────────────────

@client.tree.command(name="halt", description="Admin — stop new requests being made")
async def slash_halt(interaction: discord.Interaction):
    if not _check_channel(interaction):
        await _deny(interaction, "This bot only works in its own trading channel.")
        return
    if not _is_admin(interaction):
        await _deny(interaction, "Only server admins can halt the book.")
        return
    await asyncio.to_thread(paper.set_halted, True, interaction.user.display_name)
    await interaction.response.send_message(
        embed=discord.Embed(
            title       = "Book halted",
            description = f"No new requests. Halted by "
                          f"{interaction.user.display_name}. Anything already on "
                          "the queue can still be filled, and reading still "
                          "works. Lift it with `/resume`.",
            color       = COLORS["danger"],
        )
    )


@client.tree.command(name="resume", description="Admin — allow requests again")
async def slash_resume(interaction: discord.Interaction):
    if not _check_channel(interaction):
        await _deny(interaction, "This bot only works in its own trading channel.")
        return
    if not _is_admin(interaction):
        await _deny(interaction, "Only server admins can reopen the book.")
        return
    await asyncio.to_thread(paper.set_halted, False, interaction.user.display_name)
    await interaction.response.send_message(
        embed=discord.Embed(
            title       = "Book open",
            description = f"Reopened by {interaction.user.display_name}.",
            color       = COLORS["info"],
        )
    )


# ── Entry point ───────────────────────────────────────────────────────────────

def _sigterm_handler(signum, frame):
    """
    Shut down politely when systemd asks.

    Raising SystemExit here lands inside the running event loop, usually
    mid-websocket-close, and the interrupted shutdown prints a page of
    tracebacks on every single restart. They are harmless and that is exactly
    the problem: noise that looks like failure is how a real failure goes
    unnoticed. Asking the client to close lets discord.py hang up properly.
    """
    loop = getattr(client, "loop", None)
    if loop is not None and loop.is_running():
        loop.call_soon_threadsafe(lambda: loop.create_task(client.close()))
        return
    raise SystemExit(0)


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit(
            "DISCORD_BOT_TOKEN not set in .env\n"
            "Get one at: https://discord.com/developers/applications"
        )
    if ALLOWED_CHANNEL_ID is None:
        print(
            "WARNING: ALLOWED_CHANNEL_ID is not set, so the bot will answer in "
            "every channel it can see, and the queue board cannot be posted.",
            file=sys.stderr,
        )
    if not config.FILLER_USER_ID and not config.FILLER_ROLE:
        print(
            "NOTE: neither FILLER_USER_ID nor FILLER_ROLE is set, so nobody is "
            "ever pinged — the queue board is the only notice.",
            file=sys.stderr,
        )
    signal.signal(signal.SIGTERM, _sigterm_handler)
    if SMOKE:
        print("Smoke test — connecting, syncing, posting the board once, exiting.\n")
    try:
        client.run(TOKEN)
    except discord.errors.PrivilegedIntentsRequired:
        # The Message Content intent was on last time we looked and has since
        # been switched off. Forget it and exit; the next start comes up
        # without it and works, minus live text requests. Refusing to run at
        # all over an optional feature would be the wrong trade.
        paper.note_content_refused()
        raise SystemExit(
            "Discord refused the Message Content intent, so it is no longer "
            "enabled for this application.\n"
            "Cleared the flag — starting again will work without it, and text "
            "requests will be off until it is switched back on in the "
            "Developer Portal under Bot."
        )
