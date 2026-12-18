"""The pinned board: the whole book at a glance, edited in place so it never pings anyone."""
import asyncio
import datetime as dt

import discord

import config
from book import money, record
from bot import style
from broker import ibkr, orders
from review import performance

TITLE = "Live book"
last_refresh = ""
_message: discord.Message | None = None


def mismatches(positions) -> list[str]:
    """Shares the record expects against what IBKR holds. A gap means fills were missed — Gateway only hands over today's,
    so anything that filled while it was down before midnight never reached the bot — or a trade was made outside it."""
    expected: dict[int, list] = {}
    for x in record.open_ideas():
        expected.setdefault(x.con_id, [x.ticker, 0.0])[1] += x.shares
    held = {p.con_id: (p.ticker, p.quantity) for p in positions}
    return ([f"{ticker}: the record says {want:,g} shares, IBKR holds {held.get(cid, ('', 0.0))[1]:,g}"
             for cid, (ticker, want) in expected.items() if abs(want - held.get(cid, ("", 0.0))[1]) > 1e-6]
            + [f"{ticker}: IBKR holds {qty:,g} shares with no proposal behind them"
               for cid, (ticker, qty) in held.items() if cid not in expected])

async def _today(r) -> str:
    """The stock's move since the previous close, or a dash when IBKR has no close (a new listing, a holiday)."""
    try:
        price, close = await ibkr.day(await ibkr.resolve(str(r.con_id)))
        return f"{price / close - 1:+.1%}" if price and close else "–"
    except Exception:
        return "–"


async def view() -> discord.ui.LayoutView:
    """The book as it stands, straight from IBKR, as one card. If IBKR can't be reached, says so instead of failing."""
    try:
        acct, rows = await ibkr.account(), await ibkr.positions()
        if acct.net_liquidation <= 0:
            raise ibkr.IBKRError("IBKR has not sent account values yet")
    except Exception as e:
        return style.card("alert", TITLE, f"Can't read the account. Is IB Gateway running and logged in?\n`{e}`"[:1500],
                          foot=f"updated {style.ago()}")
    nav = acct.net_liquidation
    since_start = nav / config.STARTING_CASH - 1
    gross, net = sum(abs(r.value_book) for r in rows), sum(r.value_book for r in rows)
    try:
        bench = await performance.benchmark(config.START_DATE)
    except Exception:
        bench = None
    realized = sum(money.to_book(f.get("realized", 0.0), f["currency"]) for x in record.load() for f in x.fills)
    biggest = sorted((abs(r.value_book) / nav for r in rows), reverse=True)
    summary = [f"Value       {money.show(nav)}  ({since_start:+.2%} since start)",
               f"vs {config.BENCHMARK_TICKER:8} " + (f"{bench:+.2%}, so the book is {since_start - bench:+.2%} against it"
                                                     if bench is not None else "not available"),
               f"Cash        {money.show(acct.cash)}",
               f"P&L         {money.show(sum(r.pnl_book for r in rows))} open · {money.show(realized)} realized",
               f"Exposure    {gross / nav:.0%} gross · {net / nav:+.0%} net",
               f"Largest     {biggest[0]:.1%} · top 3 {sum(biggest[:3]):.1%}" if biggest else "Largest     none",
               f"Margin      {acct.cushion:.0%} spare"]
    parts = ["```\n" + "\n".join(summary) + "\n```"]
    if rows:
        rows.sort(key=lambda r: -abs(r.value_book))
        today = await asyncio.gather(*(_today(r) for r in rows))
        each = lambda r, p: f"{money.symbol(r.currency)}{p:,.2f}"   # per share, in the stock's own money
        table = [f"{'':6} {'shares':>7} {'avg':>10} {'last':>10} {'value':>9} {'book':>5}"]
        table += [f"{r.ticker:6} {r.quantity:>7,.0f} {each(r, (r.value - r.pnl) / r.quantity):>10} "
                  f"{each(r, r.price / r.magnifier):>10} {money.show(r.value_book):>9} {r.value_book / nav:>5.1%}"
                  f"{'' if r.units_ok else ' ⚠'}" for r in rows]
        table += ["", f"{'':6} {'P&L':>9} {'today':>6} {'since in':>8}"]
        table += [f"{r.ticker:6} {money.show(r.pnl_book):>9} {t:>6} {r.pnl / abs(r.value - r.pnl):>+8.1%}"
                  for r, t in zip(rows, today)]
        sectors: dict[str, float] = {}
        for r in rows:
            sectors[r.industry or "Unknown"] = sectors.get(r.industry or "Unknown", 0.0) + abs(r.value_book)
        parts.append("**Positions**\n```\n" + "\n".join(table)[:1500] + "\n```\n**By sector:** " + " · ".join(
            f"{s} {v / nav:.0%}" for s, v in sorted(sectors.items(), key=lambda kv: -kv[1])))
        if odd := [r.ticker for r in rows if not r.units_ok]:
            parts.append(f"⚠ **Check before trusting the totals:** IBKR's price and value disagree by about 100× for "
                         f"{', '.join(odd)}, a pence/pounds mix-up.")
    else:
        parts.append("**Positions:** none yet.")
    if ideas := record.open_ideas():
        parts.append("**Positions and proposals**\n" + "\n".join(
            f"{record.label(x).capitalize()} {x.ticker} {x.side} · {x.author} · " + (f"<#{x.thread_id}> · " if x.thread_id else "")
            + (f"{abs(x.shares):,g} shares" + (f", {abs(x.shares) / x.plan_shares:.0%} of plan" if x.plan_shares else "")
               if x.shares else "order working" if orders.working(x.id) else "proposed")
            for x in ideas[-10:])[:1200])
    if odd := mismatches(rows):
        parts.append("⚠ **The record and IBKR disagree**\n" + "\n".join(odd)[:800])
    box = discord.ui.Container(discord.ui.TextDisplay(f"## 📊 {TITLE}"), accent_colour=0x2E7D32 if since_start >= 0 else 0xC62828)
    for n, part in enumerate(parts):
        if n:
            box.add_item(discord.ui.Separator())
        box.add_item(discord.ui.TextDisplay(part))
    box.add_item(discord.ui.TextDisplay(f"-# IBKR paper account · prices 15 minutes delayed · updated {style.ago()}"))
    layout = discord.ui.LayoutView(timeout=None)
    layout.add_item(box)
    return layout


SAVED = record.FILE.parent / "board"   # the board message's id: new-layout messages carry no embed to recognise them by


async def refresh(channel: discord.TextChannel, me: discord.ClientUser) -> None:
    """Edit the pinned board, or post and pin a new one. An old embed board can't be turned into the new layout, so it is
    replaced once: the new one pinned, the old one deleted."""
    global _message, last_refresh
    board = await view()
    if _message is None and SAVED.exists():
        try:
            _message = await channel.fetch_message(int(SAVED.read_text()))
        except discord.HTTPException:
            _message = None
    try:
        if _message:
            await _message.edit(view=board)
        else:
            _message = await channel.send(view=board, silent=True)
            await _message.pin()
            SAVED.parent.mkdir(exist_ok=True)
            SAVED.write_text(str(_message.id))
            for old in [m async for m in channel.pins() if m.author.id == me.id and m.embeds and m.id != _message.id]:
                await old.delete()   # the old embed board
    except discord.NotFound:
        _message = None   # deleted by hand; posted again next time
        raise
    last_refresh = dt.datetime.now().strftime("%H:%M")
