"""How the bot's messages look, using Discord's newer layout: one card per kind of message, with a colour bar and an
icon label saying what it is, the numbers on one line, who and when in small grey text, and an Open thread button."""
import time

import discord
from discord import ui

import config

# icon, colour bar
KINDS = {"proposal": ("📋", 0x1565C0), "buy": ("🟢", 0x2E7D32), "bought": ("✅", 0x2E7D32), "sell": ("🔴", 0xC62828),
         "sold": ("✅", 0xC62828), "stop": ("🛑", 0xEF6C00), "target": ("🎯", 0xF9A825), "cancelled": ("✖", 0x607D8B),
         "dropped": ("🗑", 0x607D8B), "check": ("🔎", 0x1565C0), "info": ("📊", 0x37474F), "alert": ("⚠", 0x37474F),
         "ok": ("✅", 0x2E7D32), "preview": ("👁", 0x1565C0), "warning": ("⚠", 0xF9A825),
         "up": ("📈", 0x2E7D32), "down": ("📉", 0xC62828)}


def ago() -> str:
    """A time each reader sees in their own time zone, as '2 minutes ago', updating itself."""
    return f"<t:{int(time.time())}:R>"


async def say(i: discord.Interaction, content: str | None = None, **kw) -> None:
    """A private reply that deletes itself after a few minutes: the cards in the channel are the record, not these."""
    message = await i.followup.send(content, ephemeral=True, wait=True, **kw)
    await message.delete(delay=config.PRIVATE_SECONDS)   # scheduled in the background


def box(kind: str, title: str, body: str = "", foot: str = "", url: str = "", rows=(), media: str | None = None,
        colour: int | None = None, more=()) -> ui.Container:
    icon, default = KINDS[kind]
    items: list = [ui.TextDisplay(f"### {icon} {title}")]
    if body and url:
        items.append(ui.Section(ui.TextDisplay(body[:3000]), accessory=ui.Button(label="Open thread", url=url)))
    elif body:
        items.append(ui.TextDisplay(body[:3000]))
    elif url:
        items.append(ui.ActionRow(ui.Button(label="Open thread", url=url)))
    for block in more:   # further blocks, each under a divider
        items += [ui.Separator(), ui.TextDisplay(block[:3000])]
    if media:
        items.append(ui.MediaGallery(discord.MediaGalleryItem(media)))
    if foot:
        items.append(ui.TextDisplay(f"-# {foot}"))
    items.extend(rows)
    return ui.Container(*items, accent_colour=colour or default)


def card(kind: str, title: str, body: str = "", **kw) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    view.add_item(box(kind, title, body, **kw))
    return view


class Confirm(ui.LayoutView):
    """A preview card with Confirm and Cancel inside it, for the person who asked only. Nothing happens until Confirm."""

    def __init__(self, user_id: int, content: ui.Container, on_yes, label: str = "Confirm: place it", timeout: float = 180):
        super().__init__(timeout=timeout)
        self.user_id, self.on_yes, self.content, self.message = user_id, on_yes, content, None
        yes, no = ui.Button(label=label, style=discord.ButtonStyle.success), ui.Button(label="Cancel")
        yes.callback, no.callback = self.yes, self.no
        self.row = ui.ActionRow(yes, no)
        content.add_item(self.row)
        self.add_item(content)

    async def on_timeout(self) -> None:
        """Nobody pressed anything: the expired preview goes, if Discord still allows it (15 minutes)."""
        try:
            await self.message.delete()
        except (discord.HTTPException, AttributeError):
            pass

    async def interaction_check(self, i: discord.Interaction) -> bool:
        return i.user.id == self.user_id

    async def yes(self, i: discord.Interaction):
        self.stop()
        self.content.remove_item(self.row)
        await i.response.edit_message(view=self)   # the preview stays readable, without its buttons, for a few minutes
        await self.on_yes(i)
        await self.gone(i)

    async def no(self, i: discord.Interaction):
        self.stop()
        await i.response.edit_message(view=card("cancelled", "Cancelled", "Nothing was placed."))
        await self.gone(i)

    @staticmethod
    async def gone(i: discord.Interaction) -> None:
        """The decided preview deletes itself after a few minutes, through the button press's own, fresh token."""
        try:
            await (await i.original_response()).delete(delay=config.PRIVATE_SECONDS)
        except discord.HTTPException:
            pass
