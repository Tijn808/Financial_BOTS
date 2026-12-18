"""Slash commands. Read-only for now: the account is read, nothing is placed."""
import discord
from discord import app_commands

import config
from book import record
from bot import board, style
from broker import ibkr
from review import performance


_channel_id = 0


async def here(i: discord.Interaction, channel_id: int = 0) -> bool:
    """Only answer in the book's channel. Replies are private: the board and posted proposals are the public record."""
    channel_id = channel_id or _channel_id
    if i.channel_id != channel_id:
        await i.response.send_message(f"I only answer in <#{channel_id}>.", ephemeral=True, delete_after=config.PRIVATE_SECONDS)
        return False
    await i.response.defer(ephemeral=True)
    return True


def register(tree: app_commands.CommandTree, channel_id: int) -> None:
    global _channel_id
    _channel_id = channel_id
    @tree.command(name="portfolio", description="The book right now: positions, value, P&L and sectors")
    async def portfolio(i: discord.Interaction):
        if await here(i, channel_id):
            await style.say(i, view=await board.view())

    @tree.command(name="status", description="Is everything connected: Discord, IB Gateway and the account")
    async def status(i: discord.Interaction):
        if not await here(i, channel_id):
            return
        try:
            a = await ibkr.account()
            broker = f"connected · {a.account[:2]}*** · {'paper' if a.is_paper else 'NOT PAPER'} · {a.currency}"
        except Exception as e:
            broker = f"not reachable — {e}"
        lines = [f"Discord   connected · {i.client.latency * 1000:.0f} ms",
                 f"IBKR      {broker}",
                 f"Board     {'refreshed ' + board.last_refresh if board.last_refresh else 'not refreshed yet'}",
                 f"Orders    {'on' if config.ORDERS_ENABLED else 'off (read-only)'}"
                 f"{' · HALTED' if (record.FILE.parent / 'halted').exists() else ''} · prices 15 minutes delayed"]
        await style.say(i, view=style.card("info", "STATUS", "```\n" + "\n".join(lines) + "\n```"))

    @tree.command(name="scorecard", description="How every proposal has done since it was proposed, by member and source")
    async def scorecard(i: discord.Interaction):
        if await here(i, channel_id):
            await style.say(i, view=style.card("info", "SCORECARD", await performance.scorecard()))
