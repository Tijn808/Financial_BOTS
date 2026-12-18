"""Starts the bot: logs into Discord, keeps the pinned board current. IBKR connects on first use and reconnects itself."""
import asyncio
import datetime as dt

import discord
from discord import app_commands
from dotenv import dotenv_values

from book import record
from bot import board, commands, proposals, reminders, sheet, style, trading
from broker import ibkr

ENV = dotenv_values(".env")
CHANNEL_ID = int(ENV["ALLOWED_CHANNEL_ID"])
GUILD = discord.Object(id=int(ENV["DISCORD_GUILD_ID"]))
BOARD_EVERY = 180   # seconds: IBKR refreshes account values every 3 minutes
DOWN_ALERT = dt.timedelta(minutes=15)   # longer than Gateway's nightly restart, so that one stays quiet
RESTART_EVERY = dt.timedelta(hours=1)   # if a restart doesn't help (IBKR maintenance), don't keep hammering it


class LiveBook(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.members = True   # to add everyone to each proposal's thread; switch on "Server Members Intent" in the portal
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        commands.register(self.tree, CHANNEL_ID)
        proposals.register(self.tree, CHANNEL_ID, self)
        trading.register(self.tree)

    async def setup_hook(self) -> None:
        self.add_dynamic_items(reminders.Check, reminders.TargetChoice)   # buttons keep working after a restart
        self.tree.copy_global_to(guild=GUILD)
        synced = await self.tree.sync(guild=GUILD)   # replaces whatever this bot had registered in the server
        print(f"commands: {', '.join('/' + c.name for c in synced)}", flush=True)
        self.loop.create_task(self._keep_board())

    async def on_ready(self) -> None:
        print(f"online as {self.user}", flush=True)
        for x in record.open_ideas():   # whoever joined the server since, or the threads from before this existed
            try:
                thread = await self.fetch_channel(x.thread_id)
                if not thread.archived:
                    await proposals.invite(thread)
            except discord.HTTPException as e:
                print(f"thread of #{x.id}: {e}", flush=True)

    async def _keep_board(self) -> None:
        """Every few minutes: the board, the sheet and the reminders. Says once in the channel when IBKR has been out of
        reach for a while, and once when it's back; until then the board shows it and the rest waits."""
        await self.wait_until_ready()
        channel, down_since, told, restarted = self.get_channel(CHANNEL_ID), None, False, dt.datetime.min
        while not self.is_closed():
            try:
                await ibkr.connect()
                up = True
            except ibkr.IBKRError:
                up = False
            now = dt.datetime.now()
            if up and told:
                await channel.send(view=style.card("ok", "IBKR CONNECTED AGAIN", "Orders, fills and reminders are back."))
            down_since, told = (None, False) if up else (down_since or now, told)
            if not up and not told and now - down_since > DOWN_ALERT:
                told = True
                await channel.send(view=style.card("alert", "NO CONNECTION TO IBKR", f"Since {down_since:%H:%M}. Orders, "
                                                   "fills and reminders wait. The bot restarts IB Gateway, which logs in "
                                                   "again, and tries again every hour."))
            if not up and now - down_since > DOWN_ALERT and now - restarted > RESTART_EVERY:
                restarted = now   # a stuck login popup, like IBKR's weekly "log in again" on Sunday night, needs a fresh start
                await (await asyncio.create_subprocess_exec("systemctl", "--user", "restart", "ib-gateway.service")).wait()
                print(f"IBKR down since {down_since:%H:%M}: restarted ib-gateway.service", flush=True)
            jobs = ([("fills", ibkr.catch_up())] if up else []) + [("board", board.refresh(channel, self.user))]
            if up:
                jobs += [("sheet", sheet.push()), ("reminders", reminders.run()), ("watch", reminders.watch())]
            for name, job in jobs:
                try:
                    await job
                except Exception as e:
                    print(f"{name} refresh failed: {e!r}", flush=True)
            await asyncio.sleep(BOARD_EVERY)

def run() -> None:
    LiveBook().run(ENV["DISCORD_BOT_TOKEN"])
