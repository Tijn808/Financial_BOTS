"""Reminders in each company's thread — is the thesis intact (monthly, or after a fall from entry), the target reached
early, the horizon up, a big price move — and a weekly digest in the main channel. They ask and record the answer; they never trade."""
import asyncio
import datetime as dt
import time

import discord

import config
from book import money, record
from bot import proposals, style
from bot.proposals import announce, can_act, check_price, parse_price, post, px
from broker import ibkr
from review import performance

DIGEST = record.FILE.parent / "digest"   # the date of the last weekly digest
_watched = 0.0   # when the prices were last watched (monotonic)


class Check(discord.ui.DynamicItem[discord.ui.Button], template=r"check:(?P<idea>\d+):(?P<answer>intact|weakening|broken)"):
    """A thesis check-in button. Its id carries the proposal and the answer, so it still works after a restart."""

    def __init__(self, idea: int, answer: str):
        look = {"intact": discord.ButtonStyle.success, "weakening": discord.ButtonStyle.secondary,
                "broken": discord.ButtonStyle.danger}[answer]
        super().__init__(discord.ui.Button(label=answer.capitalize(), style=look, custom_id=f"check:{idea}:{answer}"))
        self.idea, self.answer = idea, answer

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["idea"]), match["answer"])

    async def callback(self, i: discord.Interaction):
        x = record.note(self.idea, "check", self.answer, by=i.user.display_name)
        extra = {"broken": " If so, `/close` it with the reason 'thesis broken', or say here why it's still held.",
                 "weakening": " Worth a line here on what changed."}.get(self.answer, "")
        await i.response.send_message(view=style.card("check", f"THESIS {self.answer.upper()} · {x.ticker}",
                                                      f"{i.user.display_name} says the thesis is **{self.answer}**.{extra}",
                                                      foot=f"{proposals.label(x)} · {style.ago()}"))


class TargetChoice(discord.ui.DynamicItem[discord.ui.Button], template=r"target:(?P<idea>\d+):(?P<choice>hold|new|close)"):
    """The question when a target is hit. The only way a target changes: a new one is set here, when the old one is reached."""

    LABELS = {"hold": ("Hold", discord.ButtonStyle.success), "new": ("New target", discord.ButtonStyle.primary),
              "close": ("Trim or close", discord.ButtonStyle.secondary)}

    def __init__(self, idea: int, choice: str):
        label, style = self.LABELS[choice]
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"target:{idea}:{choice}"))
        self.idea, self.choice = idea, choice

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["idea"]), match["choice"])

    async def interaction_check(self, i: discord.Interaction) -> bool:
        x = record.get(self.idea)
        if x and x.status == "open" and can_act(i, x):
            return True
        await i.response.send_message("Only the proposer, or an admin, can decide this, and only while it's held.",
                                      ephemeral=True, delete_after=config.PRIVATE_SECONDS)
        return False

    async def callback(self, i: discord.Interaction):
        x = record.get(self.idea)
        if self.choice == "close":
            await i.response.send_message(f"`/close` #{x.id} with the reason 'target reached'. Closing part of it is a "
                                          "trim.", ephemeral=True, delete_after=config.PRIVATE_SECONDS)
        elif self.choice == "hold":
            record.note(x.id, "target", "hold past the target", by=i.user.display_name, target=x.price_target)
            await i.response.edit_message(view=decided(x, f"{i.user.display_name}: **holding** past the target"))
        else:
            await i.response.send_modal(NewTarget(x, i.message))


class NewTarget(discord.ui.Modal):
    def __init__(self, x: record.Idea, message: discord.Message):
        super().__init__(title=f"New target for #{x.id} {x.ticker}"[:45], timeout=900)
        self.x, self.message = x, message
        self.price = discord.ui.TextInput(max_length=20, placeholder=f"The way the market shows it ({x.price_currency})")
        self.why = discord.ui.TextInput(style=discord.TextStyle.paragraph, max_length=500,
                                        placeholder="A re-rating, new numbers, a changed thesis")
        self.add_item(discord.ui.Label(text="New target", component=self.price))
        self.add_item(discord.ui.Label(text="Why", component=self.why))

    async def on_submit(self, i: discord.Interaction):
        x = self.x
        try:
            new = parse_price(self.price.value)
            quote = (await ibkr.quote(await ibkr.resolve(str(x.con_id))))[0]
            if new is None or (new <= quote if x.side == "long" else new >= quote):
                raise ValueError(f"A {x.side} target has to be {'above' if x.side == 'long' else 'below'} today's price "
                                 f"({px(quote, x.price_currency)}).")
            check_price("The new target", new, quote)
        except ValueError as e:
            await i.response.send_message(str(e) or "Type the target as a number.", ephemeral=True, delete_after=config.PRIVATE_SECONDS)
            return
        old = x.price_target
        record.update(x.id, price_target=new)
        record.note(x.id, "target", self.why.value, by=i.user.display_name, old=old, new=new)
        await i.response.send_message(view=style.card(
            "target", f"NEW TARGET · {x.ticker}", f"{px(old, x.price_currency)} → **{px(new, x.price_currency)}**\n"
                                                   f"*\"{self.why.value}\"*",
            foot=f"{i.user.display_name} · {proposals.label(x)} · {style.ago()}", url=proposals.thread_url(x)))
        await self.message.edit(view=decided(x, f"{i.user.display_name}: **new target** of {px(new, x.price_currency)}"))


def target_buttons(idea_id: int) -> discord.ui.ActionRow:
    return discord.ui.ActionRow(*(TargetChoice(idea_id, choice) for choice in ("hold", "new", "close")))


def buttons(idea_id: int) -> discord.ui.ActionRow:
    return discord.ui.ActionRow(*(Check(idea_id, answer) for answer in ("intact", "weakening", "broken")))


def decided(x: record.Idea, what: str) -> discord.ui.LayoutView:
    """The target question once it's answered: the buttons go, the decision stays."""
    return style.card("target", f"TARGET REACHED · {x.ticker}", f"Reached {px(x.price_target, x.price_currency)}\n→ {what}",
                      foot=f"{proposals.label(x)} · {style.ago()}", url=proposals.thread_url(x))


def days_since(iso: str) -> float:
    return (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(iso)).total_seconds() / 86400 if iso else 1e9


def steps(move: float) -> int:
    """Whole steps a move has gone, towards zero: +1 at +10%, -2 at -20%, 0 in between."""
    return int(move / config.MOVE_STEP)


def further(step: int, posted: list[int]) -> bool:
    """A step worth posting: past anything already posted in that direction."""
    return step != 0 and abs(step) > max((abs(s) for s in posted if (s > 0) == (step > 0)), default=0)


async def watch() -> None:
    """Every quarter hour, each open proposal and position: a big day move, and a big drift since it was proposed, posted
    in its thread. A day is told apart by its previous close, so a move isn't posted again overnight or at the weekend."""
    global _watched
    if time.monotonic() - _watched < config.WATCH_MINUTES * 60:
        return
    _watched = time.monotonic()

    async def fetch(x):
        try:
            return await ibkr.day(await ibkr.resolve(str(x.con_id)))
        except ibkr.IBKRError:
            return 0.0, 0.0
    ideas = record.open_ideas()
    for x, (price, close) in zip(ideas, await asyncio.gather(*map(fetch, ideas))):   # all at once: each waits for ticks
        if not price:
            continue
        show, long = (lambda p: px(p, x.price_currency)), x.side == "long"
        today, since = (price / close - 1 if close else 0.0), price / x.price - 1
        new_day = close and further(steps(today), [n["step"] for n in x.notes
                                                   if n["kind"] == "moved-day" and n["text"] == str(close)])
        new_drift = further(steps(since), [n["step"] for n in x.notes if n["kind"] == "moved-drift"])
        if not (new_day or new_drift):
            continue
        if new_day:
            record.note(x.id, "moved-day", str(close), step=steps(today))
        if new_drift:
            record.note(x.id, "moved-drift", "", step=steps(since))
        days = round(days_since(x.created))
        rows = ([f"Today **{today:+.1%}** · from {show(close)} at yesterday's close"] if close else []) + [
            f"Since proposed **{since:+.1%}** · {show(x.price)}, "
            + (f"{days} day{'s' * (days != 1)} ago" if days else "earlier today")]
        if entry := record.entry_price(x):
            rows.append(f"Since {'buying' if long else 'shorting'} **{price / entry - 1:+.1%}** · "
                        f"{'bought' if long else 'shorted'} at {show(entry)}")
        move, when = (today, "TODAY") if new_day else (since, "SINCE PROPOSED")
        await post(x, "up" if move > 0 else "down", f"{'UP' if move > 0 else 'DOWN'} {abs(move):.1%} {when}",
                   f"**{show(price)}** · {x.name} · {x.exchange}", more=["\n".join(rows)],
                   aside="Prices 15 min delayed · worth a look at the news?")


async def run() -> None:
    """Every few minutes: ask whatever has come due, once each, then the digest on Monday morning."""
    positions = {p.con_id: p for p in await ibkr.positions()}
    for x in record.open_ideas():
        p = positions.get(x.con_id)
        if not x.shares or not p or not p.price:
            continue
        entry, held = record.entry_price(x), days_since(record.first_fill(x))
        move = (p.price / entry - 1) * (1 if x.side == "long" else -1) if entry else 0.0
        asked = record.last(x, "asked-check")
        monthly = days_since(asked["time"] if asked else record.first_fill(x)) >= config.CHECK_EVERY_DAYS
        falling = move <= -config.CHECK_DRAWDOWN_PCT and (not asked or days_since(asked["time"]) >= 7)
        if monthly or falling:
            why = f"it's {-move:.0%} against the entry price" if falling else "the monthly check"
            record.note(x.id, "asked-check", why)
            await post(x, "check", "THESIS CHECK", f"{why.capitalize()}. {await versus(x, p.industry)}\n<@{x.author_id}>, is the "
                                                    "thesis still intact? Anyone can answer.\n-# A falling price on its "
                                                    "own isn't a reason to sell.", rows=[buttons(x.id)])
        hit = x.price_target and (p.price >= x.price_target if x.side == "long" else p.price <= x.price_target)
        if hit and not any(n["kind"] == "asked-target" and n["text"] == str(x.price_target) for n in x.notes):
            record.note(x.id, "asked-target", str(x.price_target))
            await announce(x, "target", "TARGET REACHED", f"<@{x.author_id}> **{px(x.price_target, x.price_currency)}** "
                                                          f"reached after {held:.0f} days of a planned {x.horizon}. What now?",
                           rows=[target_buttons(x.id)], notify=True)
        if held >= config.HORIZON_MONTHS.get(x.horizon, 12) * 30.4 and not record.last(x, "asked-horizon"):
            record.note(x.id, "asked-horizon", x.horizon)
            await post(x, "check", "HORIZON REACHED", f"<@{x.author_id}> the planned {x.horizon} are up. Hold on (say "
                                                       "why here), or `/close` it.")
    for x in record.load():
        if x.status == "closed" and x.fills and days_since(x.ended) >= 90 and not record.last(x, "asked-review"):
            record.note(x.id, "asked-review", "")
            await post(x, "info", "90 DAYS AFTER THE SALE", await after_sale(x))
    now = dt.datetime.now()
    if (now.weekday() == config.DIGEST_WEEKDAY and now.hour >= config.DIGEST_HOUR
            and (DIGEST.read_text() if DIGEST.exists() else "") != now.date().isoformat()):
        DIGEST.parent.mkdir(exist_ok=True)
        DIGEST.write_text(now.date().isoformat())
        channel = proposals._client.get_channel(proposals._channel_id)
        body, blocks = await digest(positions)
        week = f"{now - dt.timedelta(days=7):%-d %b} to {now - dt.timedelta(days=1):%-d %b}"
        await channel.send(view=style.card("info", f"WEEKLY DIGEST · {week}", body, more=blocks,
                                           foot=f"Every Monday morning · {style.ago()}"), silent=True)
        if now.day <= 7:   # the first digest of the month
            await channel.send(view=style.card("info", "SCORECARD", await performance.scorecard()), silent=True)


async def versus(x: record.Idea, industry: str) -> str:
    """Since it was bought: the stock against its sector and the market. Steve's question — the stock, or the sector?"""
    start = record.first_fill(x)[:10]
    try:
        own = performance.move(await performance.closes_for(x.con_id), start)
        etf, sector = await performance.sector(industry, start)
        market = await performance.benchmark(start)
    except Exception:
        return ""
    parts = [f"{x.ticker} {own:+.1%}" if own is not None else ""]
    parts += [f"its sector ({etf}) {sector:+.1%}" if sector is not None else "",
              f"{config.BENCHMARK_TICKER} {market:+.1%}" if market is not None else ""]
    return "Since buying: " + " · ".join(s for s in parts if s) + "." if any(parts) else ""


async def after_sale(x: record.Idea) -> str:
    """Ninety days after a sale: what the stock has done since, so the reason for selling can be judged with hindsight."""
    exits = [f for f in x.fills if (f["side"] == "SLD") == (x.side == "long")]
    sold = sum(f["shares"] * f["price"] for f in exits) / sum(f["shares"] for f in exits)
    since = performance.move(await performance.closes_for(x.con_id), x.ended[:10])
    market = await performance.benchmark(x.ended[:10])
    reason = (record.last(x, "close") or {}).get("reason", "no reason given")
    if since is None:
        return f"Sold 90 days ago ({reason}); no price history to compare."
    helped = (since < 0) == (x.side == "long")
    return (f"{'Sold' if x.side == 'long' else 'Covered'} at **{px(sold, x.price_currency)}** ({reason}). Since then "
            f"it's **{since:+.1%}**"
            + (f", {config.BENCHMARK_TICKER} {market:+.1%}" if market is not None else "")
            + f": the decision {'helped' if helped else 'cost'} {abs(since):.1%}. Worth a line here on how the call looks now.")


async def digest(positions: dict) -> tuple[str, list[str]]:
    """The week on one card: the book against the market, each holding, what was traded per position (not per fill),
    and what's waiting on someone. Returns the headline and the blocks under it."""
    nav, ideas = (await ibkr.account()).net_liquidation, record.load()
    try:
        market = await performance.benchmark(config.START_DATE)
    except Exception:
        market = None
    body = (f"**{money.show(nav)}** · **{nav / config.STARTING_CASH - 1:+.1%}** since the start"
            + (f" · {config.BENCHMARK_TICKER} {market:+.1%}" if market is not None else "")
            + f"\n{len(positions)} holding{'s' * (len(positions) != 1)}" + (": " + " · ".join(
                f"{p.ticker} {p.pnl / abs(p.value - p.pnl):+.1%}" for p in positions.values() if p.value - p.pnl)
                + " since buying" if positions else ""))
    week = []
    for x in ideas:
        fills = [f for f in x.fills if days_since(f["time"]) <= 7]
        bought, sold = (sum(f["shares"] for f in fills if f["side"] == side) for side in ("BOT", "SLD"))
        ended = x.status != "open" and days_since(x.ended) <= 7
        did = [f"proposed by {x.author}" if days_since(x.created) <= 7 else "",
               f"bought {bought:,g}" if bought else "", f"sold {sold:,g}" if sold else "",
               f"closed: {(record.last(x, 'close') or {}).get('reason', 'no reason given')}" if ended and x.status == "closed" else "",
               "dropped" if ended and x.status == "dropped" else ""]
        if any(did):
            week.append(f"- **#{x.id} {x.ticker}** " + " · ".join(d for d in did if d))
    waiting = [f"- #{x.id} {x.ticker}, asked {days_since(a['time']):.0f} days ago" for x in ideas
               if x.status == "open" and (a := record.last(x, "asked-check"))
               and not any(n["kind"] == "check" and n["time"] >= a["time"] for n in x.notes)]
    unbought = [f"- #{x.id} {x.ticker} {x.side}, by {x.author}, {days_since(x.created):.0f} days ago" for x in ideas
                if x.status == "open" and not x.shares]
    near = [f"- #{x.id} {x.ticker} {abs(p.price / x.price_target - 1):.0%} from {px(x.price_target, x.price_currency)}"
            for x in ideas if x.status == "open" and x.price_target and (p := positions.get(x.con_id)) and p.price
            and 0 < (x.price_target / p.price - 1) * (1 if x.side == "long" else -1) <= 0.05]
    blocks = [f"**{title}**\n" + "\n".join(items) for title, items in (
        ("This week", week or ["- Nothing traded or proposed"]), ("Thesis checks waiting for an answer", waiting),
        ("Proposed, not bought yet", unbought), ("Close to target", near)) if items]
    return body[:2000], [b[:1500] for b in blocks]
