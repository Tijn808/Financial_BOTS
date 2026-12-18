"""/buy and /short place an agreed proposal, /add adds to one, /close ends one, /halt stops everything.
Nothing reaches IBKR until the person who typed it has seen the preview and pressed Confirm."""
import asyncio
import datetime as dt

import discord
from discord import app_commands

import config
from book import money, record
from bot import style
from bot.commands import here
from bot.proposals import admin as is_admin
from bot.proposals import announce, can_act, check_price, choices, discussion, label, own, parse_price, px
from bot.reminders import versus
from broker import ibkr, orders
from review import performance

HALT = record.FILE.parent / "halted"
SETTLE = 3   # seconds: the last commission report can arrive just after an order is marked done


def number(x) -> float | None:
    """IBKR sends 'no value' as the largest possible double, sometimes as text."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if abs(x) < 1e100 else None


def check_sides(side: str, entry: float, stop: float | None, target: float | None) -> None:
    long = side == "long"
    if stop and (stop >= entry if long else stop <= entry):
        raise ValueError(f"A {side} stop goes {'below' if long else 'above'} the entry price ({entry:,g}).")
    if target and (target <= entry if long else target >= entry):
        raise ValueError(f"A {side} target goes {'above' if long else 'below'} the entry price ({entry:,g}).")


def limit_warnings(value: float, signed: float, con_id: int, industry: str, positions, nav: float) -> list[str]:
    held = sum(p.value_book for p in positions if p.con_id == con_id)
    gross = sum(abs(p.value_book) for p in positions)
    sector = sum(abs(p.value_book) for p in positions if p.industry == industry)
    checks = ((value, config.MAX_ORDER_PCT, "This order"), (abs(held + signed), config.MAX_POSITION_PCT, "This stock"),
              (gross + value, config.MAX_GROSS_EXPOSURE_PCT, "Gross exposure"),
              (sector + value if industry else 0, config.SECTOR_WARN_PCT, f"{industry} as a sector"))
    return [f"{what} would be {amount / nav:.0%} of the book (limit {cap:.0%})."
            for amount, cap, what in checks if amount / nav > cap]


def order_text(action: str, qty: float, limit: float | None, unit: str, good: str = "") -> str:
    """'Buy 404 at a limit of $71.00, good for 1 week, until Thu 12 Nov'. Without `good`, how long it lasts is left out."""
    verb, days = {"BUY": "Buy", "SELL": "Sell"}[action], config.GOOD_FOR.get(good)
    until = dt.date.today() + dt.timedelta(days=days or 0)
    lasts = ("" if days is None else ", good until cancelled" if not days else f", good for {good}"
             + (f", until {until:%a %-d %b}" if days > 1 else ""))
    return f"{verb} {qty:,g} at a limit of {px(limit, unit)}{lasts}" if limit else f"{verb} {qty:,g} at the market"


GOOD_FOR = "Optional. How long a limit order stays open if it doesn't fill. Default 1 day"
LASTS = "It stays working until it fills or you `/cancel` it"   # the preview note for an order good until cancelled


async def ready(i: discord.Interaction) -> bool:
    if not await here(i):
        return False
    problem = ("Orders are switched off: the bot is read-only until Read-Only API is unticked in Gateway."
               if not config.ORDERS_ENABLED else "Trading is halted. An admin can `/resume` it." if HALT.exists() else "")
    if problem:
        await style.say(i, problem)
    return not problem


def about(x: record.Idea, c, extra: str) -> list[str]:
    """A preview's first block: the company, its note as a quote, one grey line of context, then a break."""
    note = x.thesis if len(x.thesis) <= 300 else x.thesis[:300].rsplit(" ", 1)[0] + "…"
    return [f"**{x.name}** · {c.primaryExchange} · {x.horizon} · {x.conviction} conviction",
            "\n".join(f"> {line}" for line in note.splitlines()), f"-# {extra}", ""]


async def preview(i: discord.Interaction, c, plan, title: str, lines: list[str], warnings: list[str], place,
                  notes=(), opening: bool = True) -> None:
    """Show what will happen, with IBKR's own check, and place it only when the person who asked confirms."""
    state = await orders.preview(c, plan[0])
    one, low, high, margin = (number(x) for x in (state.commission, state.minCommission, state.maxCommission,
                                                    state.initMarginChange))
    cost = (f"{one:,.2f}" if one is not None else f"{low:,.2f} to {high:,.2f}" if low is not None else "not given")
    duty = " incl. 0.5% UK stamp duty" if c.currency == "GBP" and plan[0].action == "BUY" else ""
    lines.append(f"**IBKR check** commission {cost} {state.commissionCurrency}{duty}"
                 + (f" · margin used {money.show(margin)}" if margin is not None and opening else ""))
    warnings += [state.warningText] if state.warningText else []
    await confirm(i, "buy" if plan[0].action == "BUY" else "sell", title, lines, warnings, place, notes=notes)


async def confirm(i: discord.Interaction, kind: str, title: str, lines: list[str], warnings: list[str], place,
                  label: str = "Confirm: place it", notes=()) -> None:
    """The private preview card, with Confirm and Cancel inside it, for the person who asked. An empty line in `lines`
    starts a new block; `notes` go at the bottom in small grey text."""
    content = style.box(kind, title)
    for n, part in enumerate("\n".join(lines).split("\n\n")):
        content.add_item(discord.ui.Separator()) if n else None
        content.add_item(discord.ui.TextDisplay(part))
    if warnings:
        content.add_item(discord.ui.Separator())
        content.add_item(discord.ui.TextDisplay("**⚠ Check before confirming**\n" + "\n".join(f"- {w}" for w in warnings)))
    content.add_item(discord.ui.TextDisplay("\n".join(f"-# {n}" for n in (
        *notes, f"Only you can confirm · expires in {config.CONFIRM_TIMEOUT // 60} minutes"))))
    view = style.Confirm(i.user.id, content, place, label, config.CONFIRM_TIMEOUT)
    view.message = await i.followup.send(view=view, ephemeral=True, wait=True)


async def placed(bi: discord.Interaction, c, plan) -> bool:
    problem = await orders.accepted((await orders.place(c, plan))[0])
    if problem:
        await style.say(bi, f"IBKR refused it: {problem}\nNothing was placed.")
    return not problem


def on_fill(fill, live: bool) -> None:
    """Every fill with its commission: stored on its proposal, and its stop and target kept in step. Fills are announced
    per order once it's done (on_done), not one by one; only fills found on reconnect are announced here."""
    ref = fill.execution.orderRef or ""
    idea = record.get(int(ref[5:])) if ref.startswith("idea-") and ref[5:].isdigit() else None
    if idea is None:
        return
    x, report = fill.execution, fill.commissionReport
    if not record.add_fill(idea.id, {"exec_id": x.execId, "time": fill.time.isoformat(), "side": x.side,
                                     "shares": float(x.shares), "price": x.price, "commission": report.commission,
                                     "currency": report.currency, "realized": number(report.realizedPNL) or 0.0,
                                     "order_id": x.permId}):
        return
    asyncio.get_running_loop().create_task(_after_fill(record.get(idea.id), x, report, live))


async def _after_fill(idea: record.Idea, x, report, live: bool) -> None:
    if (x.side == "SLD") == (idea.side == "long"):   # a close or a stop filled: protection mustn't cover more than is left
        await (orders.cancel(idea.id) if idea.status == "closed" else orders.shrink_protection(idea.id, abs(idea.shares)))
    if not live:
        await announce(idea, "bought" if x.side == "BOT" else "sold", "BOUGHT" if x.side == "BOT" else "SOLD",
                       f"**{float(x.shares):,g}** at **{px(x.price, idea.price_currency)}** · recorded late, not as it filled · "
                       f"commission {report.commission:,.2f} {report.currency}"
                       + (" · **position closed**" if idea.status == "closed" else ""))


def on_done(trade) -> None:
    """An order is finished. One message for the whole order — not one per partial fill — and only once, even across
    restarts: each announced order is noted on its proposal."""
    ref = trade.order.orderRef or ""
    idea = record.get(int(ref[5:])) if ref.startswith("idea-") and ref[5:].isdigit() else None
    if idea is None or any(n["kind"] == "announced" and n["text"] == str(trade.order.permId) for n in idea.notes):
        return
    record.note(idea.id, "announced", str(trade.order.permId))
    asyncio.get_running_loop().create_task(_order_done(idea.id, trade))


async def _order_done(idea_id: int, trade) -> None:
    await asyncio.sleep(SETTLE)
    x, fills, order = record.get(idea_id), trade.fills, trade.order
    shares = sum(float(f.execution.shares) for f in fills)
    if not shares:   # unfilled: only worth saying for an entry that expired, not a stop or target cancelled by its sibling
        if not order.parentId and x.status == "open" and not x.shares and not HALT.exists():
            await announce(x, "cancelled", "ORDER EXPIRED", f"{order.action.capitalize()} {order.totalQuantity:,g} "
                                                            "ended unfilled · the proposal stays open")
        return
    price = sum(float(f.execution.shares) * f.execution.price for f in fills) / shares
    cost = sum(f.commissionReport.commission for f in fills)
    how = " · stop hit" if order.orderType == "STP" else " · target" if order.parentId else ""
    bought, currency = order.action == "BUY", fills[-1].commissionReport.currency
    closing = bought == (x.side == "short")
    await announce(x, "bought" if bought else "sold", "BOUGHT" if bought else "SOLD",
                   f"**{shares:,g}**" + ("" if shares >= order.totalQuantity else f" of {order.totalQuantity:,g} (the rest "
                                                                                   "didn't fill)")
                   + f" at **{px(price, x.price_currency)}**{how} · commission {money.symbol(currency)}{cost:,.2f}",
                   more=await result(x, fills, shares, price, order.orderType == "STP") if closing else ())


async def result(x: record.Idea, fills, shares: float, price: float, stopped: bool) -> list[str]:
    """What a sale made, how long it was held, against what, what's left, and why it was sold: the SOLD card's blocks."""
    entry, sign = record.entry_price(x), (1 if x.side == "long" else -1)
    made = money.to_book(sum(number(f.commissionReport.realizedPNL) or 0.0 for f in fills), fills[-1].commissionReport.currency)
    basis = money.to_book(entry, x.price_currency) * shares
    held = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(record.first_fill(x))).days
    lines = [f"**Result** {'+' if made >= 0 else ''}{money.show(made)} realized · {(price / entry - 1) * sign:+.2%} on the "
             f"price, {made / basis:+.2%} after costs",
             f"**Held** {held} days of a planned {x.horizon} · {'bought' if x.side == 'long' else 'shorted'} at "
             f"{px(entry, x.price_currency)}"]
    try:
        if vs := await versus(x, (await ibkr.details(await ibkr.resolve(str(x.con_id))))[0]):
            lines.append(vs.replace("Since buying: ", "**Since buying** ").rstrip("."))
    except Exception:
        pass   # history unavailable: the card goes out without the comparison
    if x.status == "closed":
        exits = [f for f in x.fills if (f["side"] == "SLD") == (x.side == "long")]
        total = sum(money.to_book(f.get("realized", 0.0), f["currency"]) for f in exits)
        whole = money.to_book(entry, x.price_currency) * sum(f["shares"] for f in exits)
        lines.append(f"**Whole trade** {'+' if total >= 0 else ''}{money.show(total)} realized, {total / whole:+.2%} · "
                     "position closed")
    else:
        stop = orders.stops(x.id)
        lines.append(f"**Left** {abs(x.shares):,g} shares" + (f" · stop {px(stop[0].order.auxPrice, x.price_currency)}"
                                                             if stop else " · no stop"))
    why = record.last(x, "close")
    reason = ("**Reason** stop hit" if stopped else
              f"**Reason** {why.get('reason', '')} · *\"{why['text']}\"*" if why else "**Reason** not given")
    return ["\n".join(lines), reason]


async def _proposal(i: discord.Interaction, idea_id: int, verb: str):
    """The proposal, its stock and current quote — after checking this person may act on it."""
    x = record.get(idea_id)
    if x is None or x.status != "open" or not can_act(i, x):
        await style.say(i, f"#{idea_id} isn't open, or isn't yours to {verb}.")
        return None
    c = await ibkr.resolve(str(x.con_id))
    quote, unit = await ibkr.quote(c)
    return x, c, quote, unit


def register(tree: app_commands.CommandTree) -> None:
    ibkr.on_fill.append(on_fill)
    ibkr.on_done.append(on_done)

    def opener(side: str):
        verb = "buy" if side == "long" else "short"

        @app_commands.describe(proposal="Which proposal, once it's been agreed",
                               size="The full position, as % of the book. 5 means 5% of the book",
                               price="Your limit price, the way the market shows it (pence for most London shares), or: market",
                               portion="Optional. How much of the full position to place now, in %. Default 100",
                               stop="Optional. Price where you're out; IBKR holds it as an order",
                               target="Optional. Where the thesis says it's worth; the bot asks you what to do when it's hit",
                               good_for=GOOD_FOR)
        @app_commands.choices(good_for=choices(*config.GOOD_FOR))
        @app_commands.autocomplete(proposal=own(side, bought=False))
        async def command(i: discord.Interaction, proposal: int, size: app_commands.Range[float, 0.1, 100.0], price: str,
                          portion: app_commands.Range[float, 1.0, 100.0] = 100.0, stop: float | None = None,
                          target: float | None = None, good_for: str = "1 day"):
            if not await ready(i) or not (found := await _proposal(i, proposal, verb)):
                return
            x, c, quote, unit = found
            if x.side != side:
                await style.say(i, f"#{x.id} is a {x.side} proposal: use `/{'buy' if x.side == 'long' else 'short'}`.")
                return
            if x.shares or orders.working(x.id):
                await style.say(i, f"#{x.id} is already bought or on order. `/add` builds it further.")
                return
            try:
                limit = parse_price(price)
                entry = limit or quote
                warnings = [w for w in (check_price("Your limit", limit, quote), check_price("Stop", stop, quote),
                                        check_price("Target", target, quote)) if w]
                check_sides(side, entry, stop, target)
                if target and (target <= quote if side == "long" else target >= quote):
                    warnings.append(f"Target {px(target, unit)} is already {'below' if side == 'long' else 'above'} "
                                    f"today's price ({px(quote, unit)}): it would count as reached straight away.")
            except ValueError as e:
                await style.say(i, str(e) or "Type the price as a number, or `market`.")
                return
            acct, positions = await ibkr.account(), await ibkr.positions()
            industry = (await ibkr.details(c))[0]
            nav, each = acct.net_liquidation, money.to_book(entry, unit)
            full = orders.shares_for(size, nav, each)
            qty = int(full * portion / 100)
            if qty < 1:
                await style.say(i, f"{portion:g}% of a {size:g}% position is less than one share.")
                return
            action, value = ("BUY" if side == "long" else "SELL"), qty * each
            warnings += limit_warnings(value, value if side == "long" else -value, c.conId, industry, positions, nav)
            if size / 100 > config.MAX_POSITION_PCT:
                warnings.append(f"A full position of {size:g}% is over the {config.MAX_POSITION_PCT:.0%} limit for one stock.")
            if side == "short" and (n := await ibkr.shortable(c)) < qty:
                warnings.append(f"IBKR shows {n:,.0f} shares available to borrow." if n else "IBKR gave no borrow figure.")
            tickers = {p.con_id: p.ticker for p in positions}
            try:
                if close := await performance.correlated(c.conId, list(tickers), tickers):
                    warnings.append(f"Moves closely with what's already held (90-day correlation): {', '.join(close)}.")
            except Exception:
                pass   # history unavailable: no correlation check rather than no preview
            holdings = set(tickers)
            if config.MAX_HOLDINGS and c.conId not in holdings and len(holdings) >= config.MAX_HOLDINGS:
                warnings.append(f"This would be holding number {len(holdings) + 1}; the agreed maximum is "
                                f"{config.MAX_HOLDINGS}.")
            talk, quiet = await discussion(x)
            if quiet:
                warnings.append(f"Nobody else has discussed #{x.id} yet, and it was proposed under "
                                f"{config.DISCUSS_HOURS} hours ago.")
            lines = about(x, c, talk) + [
                     f"**Order** {order_text(action, qty, limit, unit, good_for)} · now {px(quote, unit)}",
                     f"**Size** ≈ {money.show(value)} · {value / nav:.1%} of the book · "
                     + (f"the whole {size:g}% position" if qty == full else
                        f"{portion:g}% of a full {size:g}% position ({full:,} shares)")]
            if stop:
                risk = money.to_book(abs(entry - stop), unit) * qty
                lines.append(f"**Stop** {px(stop, unit)} · risking {money.show(risk)}, {risk / nav:.1%} of the book")
            if target:
                lines.append(f"**Target** {px(target, unit)}")
            notes = ([LASTS] if limit and not config.GOOD_FOR[good_for] else []) + (
                [f"`/add` builds the other {full - qty:,} shares later"] if qty != full else []) + (
                ["IBKR holds the stop once the order fills, even while the bot is offline"] if stop else []) + (
                ["The target sells nothing: when it's hit, the bot asks whether to hold, set a new one or close"] if target else [])

            async def place(bi):
                if not await placed(bi, c, orders.build(action, qty, limit, x.id, stop, good=good_for)):
                    return
                record.update(x.id, plan_shares=full, full_size=size, entry=limit, price_target=target)
                await announce(x, "buy" if side == "long" else "sell", "BUY ORDER" if side == "long" else "SHORT ORDER",
                               f"{order_text(action, qty, limit, unit, good_for)} · ≈ {money.show(value)}, {value / nav:.1%} of the book"
                               + ("" if qty == full else f"\n{portion:g}% of a full {size:g}% position")
                               + ("\n" if stop or target else "") + " · ".join(
                                   s for s in ((f"Stop {px(stop, unit)}" if stop else ""),
                                               (f"target {px(target, unit)}" if target else "")) if s),
                               by=bi.user.display_name)
                await style.say(bi, "Placed. The fill will be posted in the channel.")

            await preview(i, c, orders.build(action, qty, limit, 0, stop, good=good_for),
                          f"{'Buy' if side == 'long' else 'Short'} {qty:,} {x.ticker} · proposal #{x.id}", lines, warnings, place,
                          notes)
        return command

    tree.command(name="buy", description="Place an agreed long proposal")(opener("long"))
    tree.command(name="short", description="Place an agreed short proposal")(opener("short"))

    @tree.command(name="add", description="Add to a position, as a portion of its full planned size")
    @app_commands.describe(proposal="Which position", portion="How much of the full position to add, in %. 50 = another half",
                           price="Your limit price, the way the market shows it, or: market", why="Why add now",
                           good_for=GOOD_FOR)
    @app_commands.choices(good_for=choices(*config.GOOD_FOR))
    @app_commands.autocomplete(proposal=own(bought=True))
    @app_commands.rename(proposal="position")
    async def add(i: discord.Interaction, proposal: int, portion: app_commands.Range[float, 1.0, 100.0], price: str,
                  why: app_commands.Range[str, 1, 500], good_for: str = "1 day"):
        if not await ready(i) or not (found := await _proposal(i, proposal, "add to")):
            return
        x, c, quote, unit = found
        if not x.plan_shares:
            await style.say(i, f"#{x.id} hasn't been placed yet: `/buy` or `/short` it first.")
            return
        try:
            limit = parse_price(price)
            warnings = [w for w in (check_price("Your limit", limit, quote),) if w]
        except ValueError as e:
            await style.say(i, str(e) or "Type the price as a number, or `market`.")
            return
        acct, positions = await ibkr.account(), await ibkr.positions()
        nav, each = acct.net_liquidation, money.to_book(limit or quote, unit)
        qty = int(x.plan_shares * portion / 100)
        if qty < 1:
            await style.say(i, f"{portion:g}% of #{x.id}'s full position is less than one share.")
            return
        filled, ordered = orders.progress(x)
        after = (filled + ordered + qty) / x.plan_shares
        if after > 1.02:
            warnings.append(f"This takes #{x.id} to {after:.0%} of the full {x.full_size:g}% position that was planned.")
        action, value = ("BUY" if x.side == "long" else "SELL"), qty * each
        warnings += limit_warnings(value, value if x.side == "long" else -value, c.conId, (await ibkr.details(c))[0],
                                   positions, nav)
        if orders.stops(x.id):
            warnings.append("Its stop covers the earlier shares only. Once this fills, `/stop` again to cover them all.")
        lines = about(x, c, f"Built so far: {filled / x.plan_shares:.0%} of the full {x.full_size:g}% position "
                            f"({x.plan_shares:,g} shares)" + (f", {ordered / x.plan_shares:.0%} more on order" if ordered else "")) + [
            f"**Order** {order_text(action, qty, limit, unit, good_for)} · now {px(quote, unit)}",
            f"**Size** ≈ {money.show(value)} · {value / nav:.1%} of the book · adds {portion:g}%, to {after:.0%} of the full position",
            f"**Why** {why}"]

        async def place(bi):
            if await placed(bi, c, orders.build(action, qty, limit, x.id, good=good_for)):
                record.note(x.id, "add", why, by=bi.user.display_name)
                await announce(x, "buy" if x.side == "long" else "sell", "ADD ORDER",
                               f"{order_text(action, qty, limit, unit, good_for)} · ≈ {money.show(value)}\n*\"{why}\"*",
                               by=bi.user.display_name)
                await style.say(bi, "Placed.")

        await preview(i, c, orders.build(action, qty, limit, 0, good=good_for), f"Add {qty:,} {x.ticker} · position #{x.id}",
                      lines, warnings, place, [LASTS] if limit and not config.GOOD_FOR[good_for] else [])

    @tree.command(name="close", description="Close all or part of a position, and record how it turned out")
    @app_commands.describe(proposal="Which position", portion="How much of it to close, in %. 100 closes it",
                           price="Your limit price, the way the market shows it, or: market",
                           reason="The main reason for selling", outcome="What happened, and did the thesis play out?",
                           good_for=GOOD_FOR)
    @app_commands.choices(reason=choices("thesis broken", "valuation too high", "risks changed",
                                         "better opportunity elsewhere", "target reached", "other"),
                          good_for=choices(*config.GOOD_FOR))
    @app_commands.autocomplete(proposal=own(bought=True))
    @app_commands.rename(proposal="position")
    async def close(i: discord.Interaction, proposal: int, portion: app_commands.Range[float, 1.0, 100.0], price: str,
                    reason: str, outcome: app_commands.Range[str, 1, 1000], good_for: str = "1 day"):
        if not await ready(i) or not (found := await _proposal(i, proposal, "close")):
            return
        x, c, quote, unit = found
        if not x.shares:
            await style.say(i, f"#{x.id} has no filled shares to close. `/drop` gives up a proposal that was never "
                                  "bought.")
            return
        try:
            limit = parse_price(price)
            warnings = [w for w in (check_price("Your limit", limit, quote),) if w]
        except ValueError as e:
            await style.say(i, str(e) or "Type the price as a number, or `market`.")
            return
        qty = min(abs(x.shares), max(1, round(abs(x.shares) * portion / 100)))
        action = "SELL" if x.shares > 0 else "BUY"
        days = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(record.first_fill(x))).days
        lines = about(x, c, f"Held {days} days of a planned {x.horizon} · the note above is why it was bought") + [
            f"**Order** {order_text(action, qty, limit, unit, good_for)} · now {px(quote, unit)}",
            f"**Closing** {qty:,g} of {abs(x.shares):,g} shares" + (" · the whole position" if qty == abs(x.shares) else ""),
            f"**Reason** {reason} · *\"{outcome}\"*"]

        async def place(bi):
            if await placed(bi, c, orders.build(action, qty, limit, x.id, good=good_for)):
                record.note(x.id, "close", outcome, by=bi.user.display_name, reason=reason)
                await announce(x, "sell" if action == "SELL" else "buy", "SELL ORDER" if action == "SELL" else "BUY TO COVER",
                               f"{order_text(action, qty, limit, unit, good_for)} · {qty:,g} of {abs(x.shares):,g} after {days} days",
                               by=bi.user.display_name)
                await style.say(bi, "Placed.")

        await preview(i, c, orders.build(action, qty, limit, 0, good=good_for), f"Close {qty:,g} {x.ticker} · position #{x.id}",
                      lines, warnings, place, ([LASTS] if limit and not config.GOOD_FOR[good_for] else [])
                      + ["Its stop and target are adjusted once the close fills"], opening=False)

    @tree.command(name="stop", description="Set, move or remove a position's stop. It always covers the whole position")
    @app_commands.describe(proposal="Which position",
                           price="The new stop, the way the market shows prices, or: none to remove it",
                           why="Why: locking in a gain, new information, a changed thesis")
    @app_commands.autocomplete(proposal=own(bought=True))
    @app_commands.rename(proposal="position")
    async def stop(i: discord.Interaction, proposal: int, price: str, why: app_commands.Range[str, 1, 500]):
        if not await ready(i) or not (found := await _proposal(i, proposal, "change the stop on")):
            return
        x, c, quote, unit = found
        current = orders.stops(x.id)
        old, exit_side = (current[0].order.auxPrice if current else None), ("SELL" if x.side == "long" else "BUY")
        if price.strip().lower() in ("none", "remove", "no"):
            if not current:
                await style.say(i, f"#{x.id} has no stop to remove.")
                return
            lines, notes = [f"**{x.name}** · today {px(quote, unit)}", "", f"**Stop** remove the one at {px(old, unit)}",
                            f"**Why** {why}"], ["The position has no stop at IBKR after this"]

            async def place(bi):
                await orders.cancel_trades(current)
                record.note(x.id, "stop", why, by=bi.user.display_name, old=old, new=None)
                await announce(x, "stop", "STOP REMOVED", f"Was {px(old, unit)} · no stop at IBKR now\n*\"{why}\"*",
                               by=bi.user.display_name)
                await style.say(bi, "Done.")
        else:
            try:
                new = parse_price(price)
                if new is None:
                    raise ValueError("A stop needs a price, not market.")
                check_price("The stop", new, quote)
                if new >= quote if x.side == "long" else new <= quote:
                    raise ValueError(f"A {x.side} stop has to be {'below' if x.side == 'long' else 'above'} today's price "
                                     f"({px(quote, unit)}), or it would sell straight away.")
            except ValueError as e:
                await style.say(i, str(e) or "Type the stop as a number, or `none` to remove it.")
                return
            qty = abs(x.shares) or (current[0].order.totalQuantity if current else 0)
            if not qty:
                await style.say(i, f"#{x.id} isn't held yet. Set its stop with `/buy`, or once it fills.")
                return
            risk, nav = money.to_book(abs(quote - new), unit) * qty, (await ibkr.account()).net_liquidation
            lines = [f"**{x.name}** · today {px(quote, unit)}", "",
                     f"**Stop** {px(old, unit) + ' → ' if old else ''}**{px(new, unit)}** · covers all {qty:,g} shares",
                     f"**Risk** {money.show(risk)} down to the stop, {risk / nav:.1%} of the book", f"**Why** {why}"]
            notes = ["IBKR holds the stop as an order, even while the bot is offline"]

            async def place(bi):
                if problem := await orders.set_stop(c, x.id, exit_side, qty, new):
                    await style.say(bi, f"IBKR refused it: {problem}")
                    return
                record.note(x.id, "stop", why, by=bi.user.display_name, old=old, new=new)
                await announce(x, "stop", "STOP MOVED" if old else "STOP SET",
                               (f"{px(old, unit)} → **{px(new, unit)}**" if old else f"**{px(new, unit)}**")
                               + f" · covers all {qty:,g} shares\n*\"{why}\"*", by=bi.user.display_name)
                await style.say(bi, "Done.")

        await confirm(i, "stop", f"Stop {x.ticker} · position #{x.id}", lines, [], place, "Confirm", notes)

    @tree.command(name="target", description="Give a position a target if it has none. Once set, it changes when it's reached")
    @app_commands.describe(proposal="Which position", price="Where the thesis says it's worth, the way the market shows prices",
                           why="What the target is based on")
    @app_commands.autocomplete(proposal=own(bought=True))
    @app_commands.rename(proposal="position")
    async def target(i: discord.Interaction, proposal: int, price: str, why: app_commands.Range[str, 1, 500]):
        if not await here(i) or not (found := await _proposal(i, proposal, "set a target on")):
            return
        x, c, quote, unit = found
        if x.price_target:
            await style.say(i, f"#{x.id} already aims for {px(x.price_target, unit)}. When it gets there, the bot asks "
                               "whether to hold, set a new target or close.")
            return
        try:
            new = parse_price(price)
            if new is None or (new <= quote if x.side == "long" else new >= quote):
                raise ValueError(f"A {x.side} target has to be {'above' if x.side == 'long' else 'below'} today's price "
                                 f"({px(quote, unit)}).")
            check_price("The target", new, quote)
        except ValueError as e:
            await style.say(i, str(e) or "Type the target as a number.")
            return
        record.update(x.id, price_target=new)
        record.note(x.id, "target", why, by=i.user.display_name, old=None, new=new)
        await announce(x, "target", "TARGET SET", f"**{px(new, unit)}** · {(new / quote - 1) * (1 if x.side == 'long' else -1):+.0%} "
                                                  f"from today's {px(quote, unit)}\n*\"{why}\"*", by=i.user.display_name)
        await style.say(i, "Done. Nothing is sold at the target: the bot asks what to do when it's reached.")

    @tree.command(name="cancel", description="Cancel orders that haven't filled yet, without giving up the proposal")
    @app_commands.describe(proposal="The proposal or position with the unfilled order")
    @app_commands.autocomplete(proposal=own())
    @app_commands.rename(proposal="which")
    async def cancel(i: discord.Interaction, proposal: int):
        if not await ready(i) or not (found := await _proposal(i, proposal, "cancel orders on")):
            return
        x, c, quote, unit = found
        pending = [t for t in orders.working(x.id) if not t.order.parentId and t.order.orderType != "STP"]
        if not pending:
            await style.say(i, f"#{x.id} has no unfilled orders. A stop is changed with `/stop`.")
            return
        gone = [order_text(t.order.action, t.order.totalQuantity - t.orderStatus.filled,
                           t.order.lmtPrice if t.order.orderType == "LMT" else None, unit) for t in pending]
        if any(s.order.parentId in {t.order.orderId for t in pending} for s in orders.stops(x.id)):
            gone.append("Its stop goes too: it was attached to this order and only starts once the order fills.")
        lines = [f"**{x.name}** · today {px(quote, unit)}", ""] + [f"**Cancel** {g}" for g in gone[:len(pending)]]
        notes = gone[len(pending):] + [f"The {label(x).split()[0]} stays open"]

        async def place(bi):
            for t in pending:   # said here, so it isn't also announced as an order that ended unfilled
                record.note(x.id, "announced", str(t.order.permId))
            await orders.cancel_trades(pending)
            await announce(x, "cancelled", "ORDER CANCELLED" if len(pending) == 1 else "ORDERS CANCELLED",
                           "\n".join(gone) + f"\nThe {label(x).split()[0]} stays open", by=bi.user.display_name)
            await style.say(bi, "Cancelled.")

        await confirm(i, "cancelled", f"Cancel · {x.ticker} · {label(x)}", lines, [], place, "Confirm: cancel them",
                      notes)

    async def admin(i: discord.Interaction, verb: str) -> bool:
        if not await here(i):
            return False
        if not is_admin(i.user):
            await style.say(i, f"Only admins and the {config.ADMIN_ROLE} role can {verb} trading.")
            return False
        return True

    @app_commands.default_permissions(manage_guild=True)   # hidden from everyone else; Integrations can add a role
    @tree.command(name="halt", description="Admins: cancel every working order and stop new ones")
    async def halt(i: discord.Interaction):
        if not await admin(i, "halt"):
            return
        HALT.parent.mkdir(exist_ok=True)
        HALT.touch()
        if config.ORDERS_ENABLED:
            await orders.halt()
        await i.channel.send(view=style.card("alert", "TRADING HALTED", "Every working order is cancelled, stops "
                                             "included. Positions stay as they are.", foot=f"{i.user.display_name} · {style.ago()}"))
        await style.say(i, "Halted.")

    @app_commands.default_permissions(manage_guild=True)   # hidden from everyone else; Integrations can add a role
    @tree.command(name="resume", description="Admins: allow orders again after a halt")
    async def resume(i: discord.Interaction):
        if not await admin(i, "resume"):
            return
        HALT.unlink(missing_ok=True)
        await i.channel.send(view=style.card("ok", "TRADING RESUMED", "Stops cancelled by the halt are not restored: "
                                             "set them again with `/stop`.", foot=f"{i.user.display_name} · {style.ago()}"))
        await style.say(i, "Resumed.")
