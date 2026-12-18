"""Proposals: /propose writes one and opens a discussion thread on the company; /proposals lists them; /drop gives one up.
/buy and /short (bot/trading.py) place a proposal once it has been discussed."""
import asyncio
import datetime as dt

import discord
from discord import app_commands

import config
from book import money, record
from book.record import label
from bot import style
from bot.commands import here
from broker import ibkr, orders

_client: discord.Client | None = None
_channel_id = 0


def choices(*names: str) -> list[app_commands.Choice[str]]:
    return [app_commands.Choice(name=n, value=n) for n in names]


def px(price: float, unit: str) -> str:
    return f"{price:,.2f}p" if unit == "GBp" else f"{money.symbol(unit)}{price:,.2f}"


def admin(user) -> bool:
    """A server admin, or someone given the book's admin role."""
    return user.guild_permissions.manage_guild or any(r.name.lower() == config.ADMIN_ROLE.lower() for r in getattr(user, "roles", ()))


def can_act(i: discord.Interaction, idea: record.Idea) -> bool:
    """A proposal is acted on by its author, or by an admin when the author isn't around."""
    return i.user.id == idea.author_id or admin(i.user)


def parse_price(text: str) -> float | None:
    """None for 'market', else a positive price typed the way the market shows it (SHEL in pence: 3863.5)."""
    t = text.strip().lower().lstrip("£$€").rstrip("p").strip()
    if t in ("market", "mkt", "m"):
        return None
    value = float(t.replace(",", "") if "." in t else t.replace(",", "."))
    if value <= 0:
        raise ValueError
    return value


def check_price(label: str, typed: float | None, market: float) -> str:
    """'' if near the market, a warning if far. Refuses a ~100x gap: pence and pounds mixed up."""
    if not typed or not market:
        return ""
    ratio = typed / market
    if 50 < ratio < 200 or 1 / 200 < ratio < 1 / 50:
        raise ValueError(f"{label} {typed:,g} is about {'100×' if ratio > 1 else '1/100 of'} the market price "
                         f"{market:,g}: pence and pounds mixed up? Type it the way the market shows it.")
    return f"{label} {typed:,g} is {ratio - 1:+.0%} from the market ({market:,g})." \
        if abs(ratio - 1) > config.PRICE_WARN_PCT else ""


def state(idea: record.Idea) -> str:
    if idea.shares:
        return f"{abs(idea.shares):,g} shares" + (f", {abs(idea.shares) / idea.plan_shares:.0%} of plan"
                                                   if idea.plan_shares else "")
    return "order working" if orders.working(idea.id) else "proposed"


def context_text(ctx: dict, unit: str, industry: str, category: str) -> str:
    parts = [f"price {px(ctx['price'], unit)}"]
    if ctx["low52"] and ctx["high52"] and ctx["high52"] > ctx["low52"]:
        up = (ctx["price"] - ctx["low52"]) / (ctx["high52"] - ctx["low52"])
        parts.append(f"52-week range {px(ctx['low52'], unit)} to {px(ctx['high52'], unit)}, {up:.0%} of the way up")
    if ctx["yield"]:
        parts.append(f"dividend yield {ctx['yield']:.1%}")
    if ctx["vol"]:
        parts.append(f"30-day volatility {ctx['vol']:.0%}")
    return " · ".join(parts + [f"{industry} / {category}"] if industry else parts)


CHECKLIST = ("Thesis", "Valuation", "Risks", "Catalyst", "Peers", "Chart")
GUIDANCE = "Cover at least: thesis · valuation · risks · catalyst · peers. Bullets are fine."


def thread_url(idea: record.Idea) -> str:
    return f"https://discord.com/channels/{_client.get_channel(_channel_id).guild.id}/{idea.thread_id}" if idea.thread_id else ""


async def invite(thread: discord.Thread) -> None:
    """Add everyone who can see the channel, so the thread shows in their sidebar. Discord only lists threads you're in."""
    inside = {m.id for m in await thread.fetch_members()}
    for m in thread.parent.members:
        if not m.bot and m.id not in inside:
            await thread.add_user(m)


def card(idea: record.Idea, avatar: str = "", chart: str | None = None, url: str = "") -> discord.ui.Container:
    """The proposal as it appears in the channel, and in the preview before posting."""
    excerpt = idea.thesis if len(idea.thesis) <= 500 else idea.thesis[:500].rsplit("\n", 1)[0] + "\n…"
    who = (f"{idea.name} · {idea.exchange} · {idea.currency}\n**{idea.horizon}** · **{idea.conviction}** conviction · "
           f"by {idea.author}" + (f" · {idea.source}" if idea.source else ""))
    items = [discord.ui.TextDisplay(f"## 📋 Proposal{f' #{idea.id}' if idea.id else ''} · {idea.ticker} {idea.side}"),
             discord.ui.Section(discord.ui.TextDisplay(who), accessory=discord.ui.Thumbnail(avatar)) if avatar
             else discord.ui.TextDisplay(who),
             discord.ui.TextDisplay("  ".join(("✅ " if c in idea.covers else "⬜ ") + c for c in CHECKLIST)),
             discord.ui.Separator(), discord.ui.TextDisplay(excerpt + ("\n-# Full note in the thread" if len(excerpt) < len(idea.thesis) else ""))]
    if chart:
        items.append(discord.ui.MediaGallery(discord.MediaGalleryItem(chart)))
    items += [discord.ui.Separator(), discord.ui.TextDisplay(f"-# {idea.context} · vote and discuss in the thread")]
    if url:
        items.append(discord.ui.ActionRow(discord.ui.Button(label="Open thread", url=url)))
    return discord.ui.Container(*items, accent_colour=style.KINDS["proposal"][1])


def chunks(text: str, size: int = 1900) -> list[str]:
    """Split on line breaks into pieces Discord will take (2,000 characters a message)."""
    out = [""]
    for line in text.splitlines(keepends=True):
        while len(line) > size:
            out, line = out + [line[:size]], line[size:]
        out[-1:] = [out[-1] + line] if len(out[-1]) + len(line) <= size else [out[-1], line]
    return [c for c in out if c.strip()]


class Note(discord.ui.Modal):
    """The proposal form: the note, with guidance above it, and what it covers ticked underneath."""

    def __init__(self, title: str, chart: bool, on_done):
        super().__init__(title=title[:45], timeout=1800)
        self.idea = discord.ui.TextInput(style=discord.TextStyle.paragraph, max_length=4000,
                                         placeholder="Paste the whole note, bullets and all")
        self.covers = discord.ui.CheckboxGroup(required=False, min_values=0, max_values=len(CHECKLIST), options=[
            discord.CheckboxGroupOption(label=c, value=c, default=c == "Chart" and chart) for c in CHECKLIST])
        self.add_item(discord.ui.Label(text="Your idea", description=GUIDANCE, component=self.idea))
        self.add_item(discord.ui.Label(text="What does your note cover?", component=self.covers))
        self.on_done = on_done

    async def on_submit(self, i: discord.Interaction):
        await self.on_done(i, self.idea.value, [c for c in CHECKLIST if c in self.covers.values])


async def announce(idea: record.Idea, kind: str, title: str, body: str, by: str = "", rows=(), notify: bool = False,
                   more=()) -> None:
    """Trades go in the main channel as a card — orders, fills, stops, drops, targets reached — with an Open thread
    button. Silent unless it needs someone (a target reached asks its proposer)."""
    foot = " · ".join(s for s in (by, label(idea), style.ago()) if s)
    await _client.get_channel(_channel_id).send(
        view=style.card(kind, f"{title} · {idea.ticker}", body, foot=foot, url=thread_url(idea), rows=rows, more=more),
        silent=not notify)


async def post(idea: record.Idea, kind: str, title: str, body: str, rows=(), more=(), aside: str = "") -> None:
    """Discussion goes in the company's thread: check-ins, horizon reminders, the look back after a sale."""
    channel, thread = _client.get_channel(_channel_id), None
    if idea.thread_id:
        try:
            thread = _client.get_channel(idea.thread_id) or await _client.fetch_channel(idea.thread_id)
        except discord.HTTPException:
            pass
    await (thread or channel).send(view=style.card(kind, f"{title} · {idea.ticker}", body, rows=rows, more=more,
                                                   foot=" · ".join(s for s in (aside, label(idea)) if s)))


async def discussion(idea: record.Idea) -> tuple[str, bool]:
    """How much the group has weighed in: (a line for the preview, whether it's still undiscussed)."""
    hours = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(idea.created)).total_seconds() / 3600
    people, votes = set(), ""
    try:
        thread = _client.get_channel(idea.thread_id) or await _client.fetch_channel(idea.thread_id)
        people = {m.author.id for m in [m async for m in thread.history(limit=200)] if not m.author.bot}
        if idea.poll_id:
            votes = " · " + tally((await thread.fetch_message(idea.poll_id)).poll)
            if before := record.last(idea, "vote"):
                votes += f" (was {before['result']} before the update)"
    except (discord.HTTPException, AttributeError):
        pass
    others = len(people - {idea.author_id})
    age = f"{hours:.0f} hours" if hours < 48 else f"{hours / 24:.0f} days"
    return (f"Proposed {age} ago · {others} other member{'s' * (others != 1)} in the thread{votes}",
            hours < config.DISCUSS_HOURS and not others)


def tally(poll: discord.Poll) -> str:
    return " ".join(f"{a.emoji} {a.vote_count}" for a in poll.answers)


async def end_vote(x: record.Idea):
    """Close a proposal's vote early: (its thread, the final count). The result stays readable in the thread."""
    if not x.thread_id:
        return None, ""
    thread, result = _client.get_channel(x.thread_id) or await _client.fetch_channel(x.thread_id), ""
    if x.poll_id:
        try:
            old = await thread.fetch_message(x.poll_id)
            result = tally(old.poll)
            if not old.poll.is_finalised():
                await old.end_poll()
        except discord.HTTPException:
            pass
    return thread, result


async def new_poll(idea: record.Idea, thread) -> None:
    vote = discord.Poll(f"Back proposal #{idea.id} · {idea.ticker} {idea.side}?", dt.timedelta(hours=config.POLL_HOURS))
    for text, emoji in (("Yes", "👍"), ("No", "👎"), ("Needs more research", "🔍")):
        vote.add_answer(text=text, emoji=emoji)
    record.update(idea.id, poll_id=(await thread.send(poll=vote)).id)


async def stocks(i: discord.Interaction, current: str):
    try:
        found = await asyncio.wait_for(ibkr.search(current), 2.5)   # Discord drops answers after 3 seconds
    except Exception:
        return []
    return [app_commands.Choice(name=label[:100], value=str(cid)) for cid, label in found[:25]]


def own(side: str | None = None, bought: bool | None = None):
    """Autocomplete: the open proposals this person may act on, optionally only one side, bought or not yet bought."""
    async def complete(i: discord.Interaction, current: str):
        try:
            held = {p.con_id: p for p in await ibkr.positions()}
        except Exception:
            held = {}
        return [app_commands.Choice(name=pick(x, held.get(x.con_id))[:100], value=x.id)
                for x in record.open_ideas() if can_act(i, x) and side in (None, x.side)
                and bought in (None, bool(x.shares or orders.working(x.id)))][:25]
    return complete


def pick(x: record.Idea, p) -> str:
    """One line in a command's list: for a position how it's doing, for a proposal how far it has got."""
    if x.shares:
        entry, stop = record.entry_price(x), orders.stops(x.id)
        move = f" · {(p.price / entry - 1) * (1 if x.side == 'long' else -1):+.1%}" if p and p.price and entry else ""
        return (f"#{x.id} {x.ticker} {x.side} · {state(x)}{move} · "
                + (f"stop {px(stop[0].order.auxPrice, x.price_currency)}" if stop else "no stop") + f" · {x.author}")
    days = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(x.created)).days
    age = "today" if not days else f"{days} day{'s' * (days != 1)} ago"
    return (f"#{x.id} {x.ticker} {x.side} · {'order working' if orders.working(x.id) else 'proposed ' + age} · "
            f"{x.horizon}, {x.conviction} conviction · {x.author}")


def register(tree: app_commands.CommandTree, channel_id: int, client: discord.Client) -> None:
    global _client, _channel_id
    _client, _channel_id = client, channel_id

    @tree.command(name="propose", description="Propose a stock for the book. Send it, and a form opens for your note")
    @app_commands.describe(ticker="Type a ticker or company name, then pick the market from the list",
                           side="long if you expect it to rise, short if you expect it to fall",
                           horizon="How long you expect to hold it", conviction="How strongly you believe it",
                           chart="Optional. A screenshot of the chart", source="Optional. Where the idea came from")
    @app_commands.choices(side=choices("long", "short"), horizon=choices("6 months", "12 months", "several years"),
                          conviction=choices("low", "medium", "high"), source=choices("own research", "desk idea", "other"))
    @app_commands.autocomplete(ticker=stocks)
    async def propose(i: discord.Interaction, ticker: str, side: str, horizon: str, conviction: str,
                      chart: discord.Attachment | None = None, source: str = ""):
        if i.channel_id != channel_id:   # a form has to be the first reply, so no deferring here
            await i.response.send_message(f"I only answer in <#{channel_id}>.", ephemeral=True, delete_after=config.PRIVATE_SECONDS)
            return
        if side == "short" and not config.ALLOW_SHORTS:
            await i.response.send_message("Shorts are switched off for this book.", ephemeral=True, delete_after=config.PRIVATE_SECONDS)
            return
        if chart and not (chart.content_type or "").startswith("image/"):
            await i.response.send_message("The chart has to be an image, like a screenshot.", ephemeral=True, delete_after=config.PRIVATE_SECONDS)
            return
        avatar = i.user.display_avatar.url

        async def written(fi: discord.Interaction, note: str, covers: list[str]):
            await fi.response.defer(ephemeral=True)
            try:
                c = await ibkr.resolve(ticker)
                industry, category, magnifier, name = await ibkr.details(c)
                unit, ctx = ibkr.price_currency(c.currency, magnifier), await ibkr.context(c)
            except ibkr.IBKRError as e:
                await fi.followup.send(f"{e}\nYour note, so it isn't lost:\n```\n{note[:1800]}\n```", ephemeral=True)
                return
            fields = dict(author_id=i.user.id, author=i.user.display_name, con_id=c.conId, ticker=c.symbol, name=name,
                          exchange=c.primaryExchange, currency=c.currency, side=side, thesis=note, horizon=horizon,
                          conviction=conviction, price=ctx["price"], price_currency=unit,
                          context=context_text(ctx, unit, industry, category), source=source, covers=covers)

            async def post_it(pi: discord.Interaction):
                idea = record.add(**fields)
                channel = _client.get_channel(channel_id)
                file = await chart.to_file(filename="chart.png") if chart else None
                media = "attachment://chart.png" if chart else None
                message = await channel.send(view=_view(card(idea, avatar, media)), **({"file": file} if file else {}))
                record.update(idea.id, message_id=message.id)
                try:
                    thread = await message.create_thread(name=f"#{idea.id} {c.symbol} · {name}"[:100],
                                                         auto_archive_duration=10080)
                except discord.HTTPException as e:
                    await style.say(pi, f"Posted as #{idea.id}, but no thread ({e.text or e}): the bot needs Create "
                                           "Public Threads here.")
                    return
                idea = record.update(idea.id, thread_id=thread.id)
                await message.edit(view=_view(card(idea, avatar, media, thread_url(idea))))
                for part in chunks(f"**Proposal #{idea.id} · {name} ({c.symbol}) · {side} · by {i.user.display_name}**"
                                   f"\n\n{note}"):
                    await thread.send(part)
                try:
                    await invite(thread)
                except discord.HTTPException:
                    pass   # a missing member is no reason to fail the proposal
                try:
                    await new_poll(idea, thread)
                    missing = ""
                except discord.HTTPException as e:   # posting the proposal shouldn't fail on the vote alone
                    missing = f"\nNo vote added ({e.text or e}): the bot needs Create Polls in this channel."
                await style.say(pi, f"Proposal #{idea.id} posted: {thread.mention}{missing}")

            preview = card(record.Idea(id=0, created="", **fields), avatar, chart.url if chart else None)
            view = style.Confirm(i.user.id, preview, post_it, "Post proposal", timeout=1800)
            view.message = await fi.followup.send(view=view, ephemeral=True, wait=True)

        label = next((l for found in ibkr._searches.values() for cid, l in found if str(cid) == ticker), ticker)
        await i.response.send_modal(Note("Proposal: " + " · ".join(label.split(" · ")[:2]), bool(chart), written))

    @tree.command(name="proposals", description="Every open proposal, and where it stands")
    async def proposals(i: discord.Interaction):
        if not await here(i, channel_id):
            return
        lines = [f"**#{x.id} {x.ticker}** {x.side} · {x.author} · {x.conviction} conviction · {x.horizon} · {state(x)}"
                 + (f" · <#{x.thread_id}>" if x.thread_id else "") + "\n-# " + x.thesis.splitlines()[0][:150]
                 for x in record.open_ideas()]
        await style.say(i, view=style.card("proposal", "Open proposals", "\n".join(lines)[:3000] or
                                              "None yet. `/propose` makes one."))

    @tree.command(name="drop", description="Give up a proposal the book doesn't hold, and say why")
    @app_commands.describe(proposal="Which proposal", reason="Why it's being given up")
    @app_commands.autocomplete(proposal=own())
    async def drop(i: discord.Interaction, proposal: int, reason: app_commands.Range[str, 1, 500]):
        if not await here(i, channel_id):
            return
        x = record.get(proposal)
        if x is None or x.status != "open" or not can_act(i, x):
            await style.say(i, f"#{proposal} isn't an open proposal you can drop.")
            return
        if x.shares:
            await style.say(i, f"The book holds #{x.id}. `/close` it instead, which records how it turned out.")
            return
        cancelled = await orders.cancel(x.id) if config.ORDERS_ENABLED else 0
        record.drop(x.id, reason)
        thread, result = await end_vote(x)
        first = record.last(x, "vote")
        votes = (f"**Final vote** {result}" + (f" · before the update {first['result']}" if first else "")) if result else ""
        await announce(x, "dropped", "DROPPED", f"*\"{reason}\"*" + (f"\n{cancelled} unfilled order"
                                                                    f"{'s' * (cancelled > 1)} cancelled" if cancelled else ""),
                       by=i.user.display_name, more=[votes] if votes else ())
        if thread:
            await thread.send(view=style.card("dropped", f"DROPPED · {x.ticker}", f"*\"{reason}\"*\n{votes}".strip(),
                                              foot=f"{i.user.display_name} · {label(x)} · {style.ago()}"))
        await style.say(i, "Done. It stays in the record as written, marked dropped.")

    @tree.command(name="revote", description="After more research: post what's new and open a fresh vote")
    @app_commands.describe(proposal="Which proposal", whats_new="The new research or facts that should change minds")
    @app_commands.autocomplete(proposal=own())
    async def revote(i: discord.Interaction, proposal: int, whats_new: app_commands.Range[str, 1, 1500]):
        if not await here(i, channel_id):
            return
        x = record.get(proposal)
        if x is None or x.status != "open" or not can_act(i, x) or not x.thread_id:
            await style.say(i, f"#{proposal} isn't an open proposal of yours with a thread.")
            return
        thread, result = await end_vote(x)
        result = result or "no earlier vote"
        record.note(x.id, "vote", whats_new, by=i.user.display_name, result=result, old_poll=x.poll_id)
        await thread.send(view=style.card("proposal", f"UPDATE · {x.ticker}", whats_new,
                                          foot=f"{i.user.display_name} · the previous vote ended at {result} · {style.ago()}"))
        await new_poll(record.get(x.id), thread)
        await style.say(i, f"Update and a fresh vote posted in {thread.mention}. The previous vote ended at {result}.")


def _view(content: discord.ui.Container) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(content)
    return view
