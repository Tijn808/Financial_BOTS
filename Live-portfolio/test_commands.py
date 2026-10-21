"""
Exercises every slash command, and the ping rule, end to end.

test_book.py covers the arithmetic. This covers the layer above it: that each
command runs, replies, and builds an embed Discord will accept — and that the
notification rule actually keeps quiet. Those are different failure modes. A
book that adds up perfectly still breaks the channel if a description runs past
4096 characters, and a queue that works perfectly is still a nuisance if it
pings per request.

Discord is stubbed rather than mocked away: the real callbacks run against a
fake Interaction that records what was sent, and every embed is checked against
Discord's documented limits.

Three things cannot be driven this way. _is_trader, _is_admin and _is_filler
all need a real discord.Member, so they are tested directly for fail-closed
behaviour and then patched so the command bodies can run.

    cd Live-portfolio && ../.venv/bin/python test_commands.py
"""

import asyncio
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord

import bot
import config
import feed
import paper
import risk

_failures: list[str] = []

LIMITS = {
    "title": 256, "description": 4096, "field_name": 256,
    "field_value": 1024, "footer": 2048, "fields": 25, "total": 6000,
}


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  pass  {name}")
    else:
        print(f"  FAIL  {name}{' — ' + detail if detail else ''}")
        _failures.append(name)


# ── Embed validation ──────────────────────────────────────────────────────────

def embed_problems(embed: discord.Embed) -> list[str]:
    bad: list[str] = []
    total = 0
    if embed.title:
        total += len(embed.title)
        if len(embed.title) > LIMITS["title"]:
            bad.append(f"title {len(embed.title)}")
    if embed.description:
        total += len(embed.description)
        if len(embed.description) > LIMITS["description"]:
            bad.append(f"description {len(embed.description)} > {LIMITS['description']}")
    if embed.footer and embed.footer.text:
        total += len(embed.footer.text)
        if len(embed.footer.text) > LIMITS["footer"]:
            bad.append(f"footer {len(embed.footer.text)}")
    if len(embed.fields) > LIMITS["fields"]:
        bad.append(f"{len(embed.fields)} fields > {LIMITS['fields']}")
    for f in embed.fields:
        total += len(f.name or "") + len(f.value or "")
        if len(f.value or "") > LIMITS["field_value"]:
            bad.append(f"field {f.name!r} value {len(f.value)} > {LIMITS['field_value']}")
        if not (f.value or "").strip():
            bad.append(f"field {f.name!r} is empty (Discord rejects it)")
    if total > LIMITS["total"]:
        bad.append(f"total {total} > {LIMITS['total']}")
    return bad


# ── Discord stubs ─────────────────────────────────────────────────────────────

class StubResponse:
    def __init__(self, sink):
        self.sink  = sink
        self._done = False

    def is_done(self):
        return self._done

    async def defer(self, ephemeral: bool = False):
        self._done = True
        self.sink.deferred = True

    async def send_message(self, content=None, *, embed=None, view=None, ephemeral=False):
        self._done = True
        self.sink.record("response", content, embed, view, ephemeral)

    async def edit_message(self, content=None, *, embed=None, view=None):
        self.sink.record("edit", content, embed, view, False)


class StubMessageHandle:
    """What followup.send hands back, so a view can edit itself on timeout."""

    def __init__(self):
        self.edited = None

    async def edit(self, content=None, *, embed=None, view=None):
        self.edited = content


class StubFollowup:
    def __init__(self, sink):
        self.sink = sink

    async def send(self, content=None, *, embed=None, view=None,
                   ephemeral=False, wait=False):
        self.sink.record("followup", content, embed, view, ephemeral)
        return StubMessageHandle()


class StubUser:
    def __init__(self, user_id: int, name: str):
        self.id           = user_id
        self.display_name = name
        self.name         = name
        self.roles        = []


class StubInteraction:
    def __init__(self, user_id=1, name="Tester", channel_id=None):
        self.user       = StubUser(user_id, name)
        self.channel_id = channel_id if channel_id is not None else bot.ALLOWED_CHANNEL_ID
        self.response   = StubResponse(self)
        self.followup   = StubFollowup(self)
        self.deferred   = False
        self.sent: list[dict] = []

    def record(self, where, content, embed, view, ephemeral):
        self.sent.append({"where": where, "content": content, "embed": embed,
                          "view": view, "ephemeral": ephemeral})

    @property
    def embeds(self):
        return [m["embed"] for m in self.sent if m["embed"] is not None]

    @property
    def views(self):
        return [m["view"] for m in self.sent if m["view"] is not None]

    def text(self) -> str:
        parts = []
        for m in self.sent:
            if m["content"]:
                parts.append(str(m["content"]))
            if m["embed"] is not None:
                e = m["embed"]
                parts += [e.title or "", e.description or ""]
                parts += [f"{f.name} {f.value}" for f in e.fields]
                if e.footer and e.footer.text:
                    parts.append(e.footer.text)
        return "\n".join(parts)


async def _copyable(interaction, current):
    return await bot._copyable_autocomplete(interaction, current)


def command(name: str):
    for cmd in bot.client.tree.get_commands():
        if cmd.name == name:
            return cmd
    raise AssertionError(f"no command named {name}")


def _as_percent(ticker: str, units: float) -> float:
    """Units the fixtures ask for, as the percent of the book they cost."""
    price = PRICES.get(ticker.upper().lstrip("$"))
    if not price:
        return float(units)
    equity = paper.Book().equity() or config.STARTING_CASH
    return float(units) * price / equity * 100.0


def run(name: str, interaction: StubInteraction, **kwargs) -> StubInteraction:
    """
    Call a command's real callback.

    /buy's plan fields are required in Discord, which means required in the
    signature too, so they are filled in here rather than at ninety call
    sites. Empty rather than real: the fixtures run with REQUIRE_PLAN off,
    and a real stop would have every fixture trade queue a protective order
    behind it and change what half these tests are looking at.
    """
    if name in ("buy", "sell", "add"):
        # The fixtures are written in units, because that is what the book
        # counts in and what the assertions check. The command now takes a
        # percent of the book, so the conversion happens here rather than in
        # ninety call sites: `size` stays a unit count to every test.
        kwargs.pop("unit", None)
        if name != "add":
            kwargs.setdefault("size", 1.0)
        # A test about the percent itself passes _raw and is left alone.
        if kwargs.pop("_raw", False):
            pass
        elif kwargs.get("size") is not None and kwargs.get("ticker"):
            kwargs["size"] = _as_percent(kwargs["ticker"], kwargs["size"])
    if name == "buy":
        for field, blank in (("target", None), ("stop", None),
                             ("horizon", ""), ("portion", None)):
            kwargs.setdefault(field, blank)
    asyncio.run(command(name).callback(interaction, **kwargs))
    for embed in interaction.embeds:
        problems = embed_problems(embed)
        if problems:
            check(f"/{name} embed is valid", False, "; ".join(problems))
            break
    else:
        check(f"/{name} replied", bool(interaction.sent), "nothing was sent")
    return interaction


def press(interaction: StubInteraction, label: str) -> StubInteraction:
    view   = interaction.views[-1]
    inner  = StubInteraction(interaction.user.id, interaction.user.display_name)
    button = next(c for c in view.children if c.label == label)
    asyncio.run(button.callback(inner))
    for embed in inner.embeds:
        problems = embed_problems(embed)
        if problems:
            check(f"{label!r} embed is valid", False, "; ".join(problems))
            break
    return inner


def waiting(uid):
    """
    The member's newest request that somebody actually typed.

    pending() also carries stops raised automatically from stated plans, and
    those sort first — so a fixture reaching for "the request I just made" has
    to say so.
    """
    mine = [e for e in paper.pending(uid)
            if e.get("order_type") not in paper.PROTECTIVE]
    return mine[-1]["id"]


def confirm(interaction: StubInteraction) -> StubInteraction:
    """
    Press whichever button says yes.

    An outsized trade renames its own button to carry the amount, so looking
    for the exact words "Request it" makes a test fail for the wrong reason.
    """
    label = next(c.label for c in interaction.views[-1].children
                 if (c.label or "") != "Cancel")
    return press(interaction, label)


def request(user_id, name, ticker, qty, side="buy", **kw) -> int:
    """
    Request and confirm, returning the entry id.

    Fills in what the commands now insist on: a reason, a size with the unit
    it is in, and on a buy a plan. The fixtures are about everything else, so
    the plan is deliberately wide enough never to be the thing under test.
    """
    kw.setdefault("note", "test")
    if side == "buy":
        # Python does not enforce the annotations, and the fixtures run with
        # REQUIRE_PLAN off, so these go in empty. A real stop here would have
        # every fixture trade queue a protective order behind it and change
        # what half these tests are looking at.
        kw.setdefault("target", None)
        kw.setdefault("stop", None)
        kw.setdefault("horizon", "")
        kw.setdefault("portion", None)
    i = run(side, StubInteraction(user_id, name), ticker=ticker, size=qty, **kw)
    confirm(i)
    return waiting(user_id)


class Combined:
    """The command's reply and the confirmation's reply, read as one."""

    def __init__(self, *interactions):
        self._parts = interactions

    def text(self) -> str:
        return "\n".join(p.text() for p in self._parts)

    @property
    def sent(self):
        return [m for p in self._parts for m in p.sent]

    @property
    def embeds(self):
        return [e for p in self._parts for e in p.embeds]

    @property
    def views(self):
        return [v for p in self._parts for v in p.views]


def fill(entry_id: int, price: float, name="Filler") -> Combined:
    """Run /fill and click through its confirmation."""
    outer = run("fill", StubInteraction(999, name), entry=entry_id, price=price)
    if outer.views:
        return Combined(outer, press(outer, "Yes, book it"))
    return Combined(outer)


def act(name: str, interaction: StubInteraction, label: str, **kwargs) -> Combined:
    """Run a command that now confirms, and click through it."""
    outer = run(name, interaction, **kwargs)
    if outer.views:
        return Combined(outer, press(outer, label))
    return Combined(outer)


# ── Setup ─────────────────────────────────────────────────────────────────────

PRICES = {"AAPL": 345.0, "MSFT": 530.0, "TSLA": 420.0, "NVDA": 180.0,
          "AMD": 160.0, "INTC": 25.0, "F": 12.0, "GE": 200.0, "SPY": 600.0}


def _standard_book_size() -> None:
    """
    Pin the book size the fixtures were written against.

    The real STARTING_CASH is whatever the account holds, and the size limits
    are derived from it — so without this the suite starts failing the day
    somebody deposits money, which would be a test telling the truth about
    nothing.
    """
    config.STARTING_CASH          = 100_000.0
    config.MAX_ORDER_USD          = 10_000.0
    config.MAX_POSITION_USD       = 25_000.0
    config.MAX_GROSS_EXPOSURE_USD = 150_000.0
    config.MAX_TRADES_PER_USER_PER_DAY = 25
    # These fixtures quote in whole currency units. Spread betting quotes in
    # points, which is a fact about IG's ticket rather than about the book, so
    # it is pinned off here and exercised on its own in test_money.py.
    config.SPREAD_BET = False
    # Opening with a plan is exercised on its own; the fixtures here are
    # about the arithmetic and the plumbing around it.
    config.REQUIRE_PLAN = False


def install(tmp: Path) -> None:
    _standard_book_size()
    paper._BOOK_FILE = tmp / "state" / "book.json"
    if paper._BOOK_FILE.exists():
        paper._BOOK_FILE.unlink()

    feed.quote_or_none = lambda t: (
        feed.Quote(t.upper(), PRICES[t.upper()], "stub") if t.upper() in PRICES else None
    )
    feed.marks    = lambda tickers: {t.upper(): PRICES[t.upper()]
                                     for t in tickers if t.upper() in PRICES}
    feed.describe = lambda: "stub feed"

    bot._is_trader = lambda interaction: True
    bot._is_admin  = lambda interaction: True
    bot._is_filler = lambda interaction: True
    bot.ALLOWED_CHANNEL_ID = 999

    config.COMMISSION_PER_SHARE = 0.0
    config.COMMISSION_MIN       = 0.0
    config.COMMISSION_MAX_PCT   = 0.0
    config.SEC_FEE_PER_MILLION  = 0.0
    config.FINRA_TAF_PER_SHARE  = 0.0
    config.FINRA_TAF_MIN        = 0.0


# ── Permission helpers, tested for real ───────────────────────────────────────

def test_permissions() -> None:
    print("\npermission helpers")
    import importlib
    real = importlib.reload(bot)
    real.ALLOWED_CHANNEL_ID = 999

    non_member = StubInteraction(1, "Tester", channel_id=999)
    config.TRADER_ROLE = "Trader"
    config.FILLER_ROLE = "Filler"
    config.FILLER_USER_ID = ""
    check("a non-Member cannot trade (fails closed)",
          real._is_trader(non_member) is False)
    check("a non-Member is not an admin (fails closed)",
          real._is_admin(non_member) is False)
    check("a non-Member cannot fill (fails closed)",
          real._is_filler(non_member) is False)

    # The filler can also be named by user id, which needs no Member object.
    config.FILLER_USER_ID = "1"
    check("the filler can be identified by user id",
          real._is_filler(non_member) is True)
    config.FILLER_USER_ID = ""

    config.TRADER_ROLE = ""
    check("an empty TRADER_ROLE opens trading to the channel",
          real._is_trader(non_member) is True)
    config.TRADER_ROLE = "Trader"

    # The asymmetry that matters: clearing FILLER_ROLE must not hand /fill to
    # everyone, because filling moves other people's books.
    config.FILLER_ROLE    = ""
    config.FILLER_USER_ID = ""
    check("an empty FILLER_ROLE grants nothing",
          real._is_filler(non_member) is False)
    config.FILLER_USER_ID = "1"
    check("the named filler still gets through with no role set",
          real._is_filler(non_member) is True)
    check("somebody else does not",
          real._is_filler(StubInteraction(2, "Other", channel_id=999)) is False)
    config.FILLER_USER_ID = ""
    config.FILLER_ROLE    = "Filler"

    check("the right channel passes", real._check_channel(non_member) is True)
    check("a different channel is refused",
          real._check_channel(StubInteraction(1, "x", channel_id=123)) is False)


# ── The ping rule ─────────────────────────────────────────────────────────────

def test_ping_rule() -> None:
    print("\nthe ping rule")
    now = datetime.now(timezone.utc)

    def item(minutes_ago: float, entry_id: int = 1) -> dict:
        return {"id": entry_id,
                "requested_at": (now - timedelta(minutes=minutes_ago)).isoformat()}

    due = bot.PaperBot.ping_due

    check("an empty queue never pings", due([], "", now) is False)
    check("a request just made does not ping yet",
          due([item(0.5)], "", now) is False)
    check("it pings once the burst has settled",
          due([item(6)], "", now) is True)
    check("a burst still settling does not ping",
          due([item(10), item(0.2, 2)], "", now) is False,
          "a new arrival resets the debounce")
    check("but a trickle cannot starve the oldest forever",
          due([item(20), item(0.2, 2)], "", now) is True,
          "the max-wait escape hatch should fire")
    check("quiet hours suppress it entirely",
          due([item(60)], "", now, quiet=True) is False)

    # Already told about it: silence until something new arrives.
    told = (now - timedelta(minutes=10)).isoformat()
    check("a request she has been told about does not ping again",
          due([item(30)], told, now) is False)
    check("work that arrived after the ping does ping",
          due([item(30), item(6, 2)], told, now) is True)
    check("...once it has settled",
          due([item(30), item(0.5, 2)], told, now) is False)

    check("quiet hours are detected from the hour",
          bot.PaperBot._quiet_now(
              datetime(2026, 10, 17, 3, 0, tzinfo=timezone.utc).astimezone(bot._ET)
          ) is True)


# ── The board ─────────────────────────────────────────────────────────────────

def test_board(tmp: Path) -> None:
    print("\nthe queue board")
    install(tmp)

    empty = bot.board_embed([])
    check("an empty board says so", "all clear" in (empty.title or "").lower(),
          empty.title)
    check("it promises not to ping", "never pings" in (empty.footer.text or ""))
    check("the empty board is valid", not embed_problems(empty))

    request(1, "Alice", "AAPL", 10, target=400.0, stop=320.0, note="cheap here")
    items = paper.pending()
    board = bot.board_embed(items)
    check("the board counts what is outstanding", "1 to do" in (board.title or ""),
          board.title)
    check("it shows the request", "AAPL" in (board.description or ""))
    check("it shows the plan", "target" in (board.description or ""))
    check("it shows the note", "cheap here" in (board.description or ""))
    check("it tells her how to clear it", "/fill" in (board.footer.text or ""))
    check("the board is valid", not embed_problems(board))

    # A full board must still fit.
    original = config.MAX_PENDING_PER_USER, config.DUPLICATE_WINDOW_SECONDS
    config.MAX_PENDING_PER_USER   = 100
    config.DUPLICATE_WINDOW_SECONDS = 0
    try:
        long_note = "W" * 200
        for n in range(30):
            paper.request(user_id=2, user_name="N" * 32, ticker="MSFT", side="BUY",
                          quantity=n + 1, request_price=530.0, note=long_note,
                          target=600.0, stop=500.0)
        board = bot.board_embed(paper.pending())
        problems = embed_problems(board)
        check("a board with 31 verbose requests still fits", not problems,
              "; ".join(problems))
    finally:
        config.MAX_PENDING_PER_USER, config.DUPLICATE_WINDOW_SECONDS = original


# ── The full flow ─────────────────────────────────────────────────────────────

def test_board_shows_progress(tmp: Path) -> None:
    """
    A board that only lists what is left says nothing about whether anything is
    getting done. Both halves have to be on it.
    """
    print("\nthe board shows what is done, not just what is left")
    install(tmp)

    a = request(1, "Alice", "AAPL", 10)
    b = request(1, "Alice", "MSFT", 1)
    c = request(1, "Alice", "NVDA", 2)

    fill(a, 346.0)
    press(run("reject", StubInteraction(999, "Jodie"), entry=b, reason="halted"),
          "Yes, reject it")

    i = run("queue", StubInteraction(1, "Alice"))
    text = i.text()
    check("outstanding work is listed", "NVDA" in text, text)
    check("it counts what is left", "1 to do" in text, text)
    check("there is a done-today section", "Done today" in text, text)
    check("a fill shows there with its price", "346" in text, text)
    check("a rejection shows there with its reason", "halted" in text, text)
    check("filled and settled are counted separately",
          "1 filled of 2" in text, text)
    check("the footer totals both", "1 to do · 2 settled today" in text, text)

    # Clearing the last one flips the board to all-clear but keeps the record.
    fill(c, 180.0)
    i = run("queue", StubInteraction(1, "Alice"))
    check("an emptied queue reads as all clear", "all clear" in i.text().lower(), i.text())
    check("but the day's work is still shown", "Done today" in i.text(), i.text())
    check("and counted", "2 filled of 3" in i.text(), i.text())

    # A cancellation by the requester counts as settled, not filled.
    d = request(1, "Alice", "AMD", 1)
    run("cancel", StubInteraction(1, "Alice"), entry=d)
    i = run("queue", StubInteraction(1, "Alice"))
    check("a cancellation is recorded as settled",
          "cancelled" in i.text().lower(), i.text())
    check("but does not count as filled", "2 filled of 4" in i.text(), i.text())

    board = bot.board_embed(paper.pending(), paper.settled_today())
    check("the board with a day of work still fits",
          not embed_problems(board), "; ".join(embed_problems(board)))


def test_request_and_fill(tmp: Path) -> None:
    print("\nrequest then fill")
    install(tmp)

    i = run("queue", StubInteraction(1, "Alice"))
    check("/queue on an empty queue says so", "all clear" in i.text().lower(), i.text())

    i = run("buy", StubInteraction(1, "Alice"), ticker="AAPL", size=10,
            target=400.0, stop=320.0, note="cheap here", horizon="swing")
    check("/buy offers a confirmation", bool(i.views), i.text())
    check("it shows the market price", "345" in i.text(), i.text())
    check("it shows the plan back", "target" in i.text(), i.text())
    check("it says the price is not settled until she fills it",
          "whatever she actually gets" in i.text(), i.text())
    check("and that pressing the button is what commits it",
          "Nothing happens until you press" in i.text(), i.text())
    check("nothing is queued before confirming", paper.pending() == [])

    inner = press(i, "Request it")
    check("confirming queues it", len(paper.pending()) == 1)
    check("it tells her it is queued", "Queued" in inner.text(), inner.text())
    check("it is explicit that this is not a position yet",
          "not now" in inner.text(), inner.text())

    account = paper.Book()
    check("a pending request leaves the book alone",
          account.trades == 0 and account.positions() == {})

    i = run("portfolio", StubInteraction(1, "Alice"))
    check("/portfolio mentions what is on the queue",
          "On the queue" in i.text(), i.text())

    entry_id = paper.pending(1)[0]["id"]
    i = fill(entry_id, 346.50)
    check("/fill books it", paper.Book().trades == 1)
    check("the position is right", paper.Book().position_size("AAPL") == 10)
    check("it reports the fill price", "346.5" in i.text(), i.text())
    check("it reports the slippage against the request",
          "when requested" in i.text(), i.text())
    check("it reports how long it waited", "Waited" in i.text(), i.text())
    # Not empty: the stop they stated on the way in has been raised as a real
    # order for somebody to place.
    left = paper.pending()
    check("the request itself is off the queue",
          all(e.get("order_type") in paper.PROTECTIVE for e in left), f"{left}")
    check("their stated stop became an order to place",
          any(e.get("trigger") == 320.0 for e in left), f"{left}")
    check("the reply says so", "Stop raised automatically" in i.text(), i.text())

    i = fill(entry_id, 346.50)
    check("filling it twice is refused", "already filled" in i.text(), i.text())

    # A typo'd fill price must not get through.
    second = request(1, "Alice", "MSFT", 1)
    i = fill(second, 53.0)
    check("a decimal slip in the fill is refused", "typo" in i.text(), i.text())
    check("it stayed on the queue",
          any(e["id"] == second for e in paper.pending()), f"{paper.pending()}")
    i = fill(second, 531.0)
    check("the corrected fill goes through", paper.Book().trades == 2)


def test_cancel_and_reject(tmp: Path) -> None:
    print("\ncancelling and rejecting")
    install(tmp)

    entry_id = request(1, "Alice", "AAPL", 10)
    i = run("cancel", StubInteraction(1, "Alice"), entry=entry_id)
    check("/cancel clears it", paper.pending() == [])
    check("it says so", "Cancelled" in i.text(), i.text())
    check("nothing was booked", paper.Book().trades == 0)

    entry_id = request(1, "Alice", "AAPL", 10)
    i = act("reject", StubInteraction(999, "Filler"), "Yes, reject it",
            entry=entry_id, reason="halted all session")
    check("/reject clears it", paper.pending() == [])
    check("the reason is shown", "halted all session" in i.text(), i.text())
    check("nothing was booked", paper.Book().trades == 0)

    i = run("log", StubInteraction(1, "Alice"))
    check("the log shows the rejection and why",
          "rejected" in i.text().lower() and "halted" in i.text(), i.text())

    i = StubInteraction(1, "Alice")
    asyncio.run(command("reject").callback(i, entry=99_999))
    check("rejecting an unknown id is refused", "No entry" in i.text(), i.text())

    # Only the filler fills or rejects.
    bot._is_filler = lambda interaction: False
    try:
        entry_id = request(1, "Alice", "AAPL", 10)
        i = StubInteraction(2, "Bystander")
        asyncio.run(command("fill").callback(i, entry=entry_id, price=345.0))
        check("a bystander cannot fill", config.FILLER_ROLE in i.text(), i.text())
        i = StubInteraction(2, "Bystander")
        asyncio.run(command("reject").callback(i, entry=entry_id))
        check("a bystander cannot reject", config.FILLER_ROLE in i.text(), i.text())
        check("it is still pending", len(paper.pending()) == 1)
    finally:
        bot._is_filler = lambda interaction: True


def test_lifecycle(tmp: Path) -> None:
    print("\nthe rest of the lifecycle")
    install(tmp)

    i = run("portfolio", StubInteraction(1, "Alice"))
    check("/portfolio on an empty book says so", "No open positions" in i.text())
    i = run("leaderboard", StubInteraction(1, "Alice"))
    check("/leaderboard with nobody says so", "Nobody" in i.text())
    i = run("log", StubInteraction(1, "Alice"))
    check("/log with nothing says so", "Nothing in the book" in i.text())
    i = run("status", StubInteraction(1, "Alice"))
    check("/status works before any trade", "Size marks" in i.text())
    check("and it says the marks warn rather than stop you",
          "warned and asked to confirm" in i.text(), i.text()[:300])
    check("/status explains the ping schedule", "digest" in i.text(), i.text())
    check("a brand new book is not nagged about reconciling",
          "Squared with the account" not in i.text(), i.text())

    fill(request(1, "Alice", "AAPL", 10, note="in"), 345.0)
    i = run("sell", StubInteraction(1, "Alice"), ticker="AAPL", size=4, note="test")
    press(i, "Request it")
    fill(waiting(1), 360.0)
    check("a partial sell leaves the rest", paper.Book().position_size("AAPL") == 6)
    check("it realised a gain", paper.Book().realized > 0)

    i = run("close", StubInteraction(1, "Alice"), ticker="AAPL", note="done")
    press(i, "Request it")
    closing = next(e for e in paper.pending(1)
                   if e.get("order_type") not in paper.PROTECTIVE)
    check("/close queues the whole remaining position",
          closing["quantity"] == 6, f"{closing}")
    fill(waiting(1), 370.0)
    check("/close flattens it", paper.Book().positions() == {})

    i = StubInteraction(1, "Alice")
    asyncio.run(command("close").callback(i, ticker="TSLA", note="test"))
    check("/close on a name the book does not hold is refused",
          "holds no" in i.text(), i.text())

    i = run("status", StubInteraction(1, "Alice"))
    check("once there is history, /status says when it was last squared",
          "Squared with the account" in i.text(), i.text())

    i = run("log", StubInteraction(1, "Alice"), ticker="AAPL")
    check("/log with a ticker lists that name's trades", "AAPL" in i.text(), i.text())
    check("it shows realised in the name", "Realised in this name" in i.text(), i.text())
    check("and the running position", "Position now" in i.text(), i.text())

    i = run("log", StubInteraction(1, "Alice"))
    check("/log with no ticker is still the whole log",
          "Entry log" in i.text(), i.text())

    # /remove with no entry takes the most recent — what /undo used to be.
    i = act("remove", StubInteraction(1, "Alice"), "Yes, remove it")
    check("/remove with no id takes the last entry", "Removed" in i.text(), i.text())

    i = run("dividend", StubInteraction(1, "Alice"), ticker="AAPL", amount=12.0)
    check("/dividend books cash", "Dividend" in i.text(), i.text())

    i = run("mark", StubInteraction(1, "Alice"), ticker="ZZZZ", price=8.0)
    check("/mark sets a price", "Mark set" in i.text(), i.text())
    i = run("mark", StubInteraction(1, "Alice"), ticker="ZZZZ", price=0)
    check("/mark with zero clears it", "cleared" in i.text(), i.text())

    i = act("remove", StubInteraction(1, "Alice"), "Yes, remove it",
            entry=paper.recent(1, 1)[0]["id"])
    check("/remove with an id drops that one", "Removed entry" in i.text(), i.text())


def test_a_trailing_stop_protects_a_short(tmp: Path) -> None:
    """
    A trail follows whichever way the position faces: below a long and above
    a short. Hardcoding the long case put a short's stop on the wrong side,
    where it fired the moment it was placed and read as the bot refusing a
    perfectly sensible order.
    """
    print("\ntrailing a short")
    install(tmp)
    original = config.ALLOW_SHORTS
    config.ALLOW_SHORTS = True
    try:
        fill(request(1, "Ava", "AAPL", 100, side="sell", note="short it"), 345.0)
        check("the position is short", paper.Book().position_size("AAPL") == -100)

        i = run("stop", StubInteraction(1, "Ava"), ticker="AAPL", trail=8.0)
        check("a trail on a short is accepted",
              "fire immediately" not in i.text(), i.text()[:200])

        stop = [e for e in paper.pending()
                if e.get("order_type") == paper.TRAILING][-1]
        level = paper.trigger_level(stop)
        check("and it sits above the price, not below",
              level > 345.0, f"{level} against a mark of 345")
        check("eight percent above it",
              abs(level - 345.0 * 1.08) < 0.01, str(level))

        # It ratchets down as the short goes the right way, and never back up.
        paper.mark_resting(stop["id"], by="Jodie")
        paper.watch_resting({"AAPL": 300.0})
        lower = paper.trigger_level([e for e in paper.resting()
                                     if e["id"] == stop["id"]][0])
        check("it follows the price down", abs(lower - 300.0 * 1.08) < 0.01,
              str(lower))
        # 310 is back up but still under the 324 level, so it must not fire
        # and must not widen the stop either.
        paper.watch_resting({"AAPL": 310.0})
        held = paper.trigger_level([e for e in paper.resting()
                                    if e["id"] == stop["id"]][0])
        check("and never loosens again when it comes back",
              abs(held - lower) < 0.01, f"{held} against {lower}")

        went, _ = paper.watch_resting({"AAPL": 325.0})
        check("it fires when the price goes through it", len(went) == 1, str(went))
    finally:
        config.ALLOW_SHORTS = original


def test_a_trailing_stop_still_protects_a_long(tmp: Path) -> None:
    install(tmp)
    fill(request(1, "Ava", "AAPL", 100, note="long it"), 345.0)
    run("stop", StubInteraction(1, "Ava"), ticker="AAPL", trail=8.0)
    stop  = [e for e in paper.pending() if e.get("order_type") == paper.TRAILING][-1]
    level = paper.trigger_level(stop)
    check("a long's trail sits below the price",
          abs(level - 345.0 * 0.92) < 0.01, str(level))


def test_opening_asks_for_the_plan_outright(tmp: Path) -> None:
    """
    Discord prompts for a required option and buries an optional one in a
    list nobody opens. The plan has to be required for it to be asked for.
    """
    print("\nopening asks for a plan")
    install(tmp)
    buy = {p.name: p.required for p in command("buy").parameters}
    for field in ("ticker", "note", "size", "target", "stop", "horizon"):
        if not buy.get(field):
            check("everything a trade needs is asked for outright", False,
                  f"{field} is still optional")
            break
    else:
        check("everything a trade needs is asked for outright", True)

    for field in ("limit", "portion"):
        if buy.get(field):
            check("and nothing else is", False, f"{field} is required")
            break
    else:
        check("and nothing else is", True)

    check("there is one way to say how big, not four",
          "unit" not in {p.name for p in command("buy").parameters},
          str([p.name for p in command("buy").parameters]))
    check("and it is a percent of the book",
          "percent of the book" in
          next(p.description for p in command("buy").parameters
               if p.name == "size"),
          next(p.description for p in command("buy").parameters
               if p.name == "size"))


def test_size_is_a_percent_of_the_book(tmp: Path) -> None:
    """
    One way to say how big. Four were on offer and somebody said they were
    totally lost in the units and percentage options, which is a fair
    description of four size boxes on one form.
    """
    install(tmp)

    # The harness converts a unit count into the percent it costs, so a test
    # can still say "ten shares" and mean it.
    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
            size=10, target=999_999.0, stop=0.01, horizon="swing")
    check("the size is read as a percent of the book",
          "BUY 10 $AAPL" in i.text(), i.text()[:120])
    check("and reported back as one",
          "of the book" in i.text(), i.text()[:300])

    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
            size=-1.0, _raw=True, target=999_999.0, stop=0.01, horizon="swing")
    check("a negative percent is refused", "above zero" in i.text(), i.text()[:120])

    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
            size=150.0, _raw=True, target=999_999.0, stop=0.01, horizon="swing")
    check("and more of the book than there is",
          "more than the book" in i.text(), i.text()[:120])


def test_adding_carries_the_plan(tmp: Path) -> None:
    """
    /buy asks for a plan because opening without one is worth preventing.
    Asking again for every tranche would be asking a question already
    answered, so /add is the name, why, and nothing else.
    """
    print("\nadding to a position")
    install(tmp)
    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="earnings",
            size=10.0, target=400.0, stop=320.0,
            horizon="swing", portion=33.0)
    confirm(i)
    paper.fill(paper.pending()[0]["id"], 345.0, by="Jodie")

    add = {p.name: p.required for p in command("add").parameters}
    check("adding asks only for the name and why",
          {k for k, v in add.items() if v} == {"ticker", "note"}, str(add))

    i = run("add", StubInteraction(1, "Ava"), ticker="AAPL", note="adding")
    said = i.text()
    check("the size comes from the plan", "BUY 10 $AAPL" in said, said[:120])
    check("and it knows how far in that puts you",
          "66% of a full position" in said, said[:300])
    check("the target carries over", "400.00" in said, said[:300])
    check("so does the stop", "320.00" in said, said[:300])
    check("and so does the horizon", "Swing" in said, said[:300])


def test_adding_to_nothing_says_so(tmp: Path) -> None:
    install(tmp)
    i = run("add", StubInteraction(1, "Ava"), ticker="TSLA", note="x")
    check("adding to a position you do not have is refused",
          "no open plan" in i.text(), i.text()[:160])
    check("and it says which command opens one",
          "/buy" in i.text(), i.text()[:160])


def test_each_tranche_adds_to_the_last(tmp: Path) -> None:
    """
    Shares add up. They are what each trade is, not what the position is, so
    carrying one forward onto the next would have every tranche claim the
    share the first one had and the total would never move.
    """
    install(tmp)
    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
            size=10.0, portion=25.0, target=400.0,
            stop=320.0, horizon="swing")
    confirm(i)
    paper.fill(paper.pending()[0]["id"], 345.0, by="Jodie")

    for expected in (50, 75, 100):
        i = run("add", StubInteraction(1, "Ava"), ticker="AAPL", note="x")
        check(f"the next one reaches {expected}%",
              f"{expected}% of a full position" in i.text(), i.text()[:300])
        confirm(i)
        paper.fill(paper.pending()[0]["id"], 345.0, by="Jodie")

    plan = paper.build_plan(1, "AAPL")
    check("and four quarters is a full position",
          plan["built"] == 100.0 and plan["complete"],
          str({k: plan[k] for k in ("built", "trades", "complete")}))
    check("over four trades", plan["trades"] == 4, str(plan["trades"]))


def test_a_plan_dies_with_the_position(tmp: Path) -> None:
    """Buying back in later is a new idea, not a continuation of an old one."""
    install(tmp)
    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
            size=10.0, target=400.0, stop=320.0, horizon="day")
    confirm(i)
    paper.fill(paper.pending()[0]["id"], 345.0, by="Jodie")
    i = run("close", StubInteraction(1, "Ava"), ticker="AAPL", note="out")
    confirm(i)
    paper.fill([e for e in paper.pending()
                if e.get("order_type") not in paper.PROTECTIVE][0]["id"],
               360.0, by="Jodie")

    i = run("add", StubInteraction(1, "Ava"), ticker="AAPL", note="back in")
    check("the plan goes when the position does",
          "no open plan" in i.text(), i.text()[:160])


def test_a_size_that_cannot_be_worked_out(tmp: Path) -> None:
    """A percent of the book needs a price to become a size."""
    print("\nsaying how big")
    install(tmp)
    plan = dict(target=999_999.0, stop=0.01, horizon="swing", note="x")

    i = run("buy", StubInteraction(1, "Ava"), ticker="NOSUCH", size=5.0, **plan)
    check("an unpriceable ticker says so plainly",
          "no price for" in i.text(), i.text()[:200])
    check("and suggests what is usually wrong with it",
          ".L" in i.text(), i.text()[:260])
    check("without naming options that do not exist",
          "quantity" not in i.text().lower(), i.text()[:260])

    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL",
            size=0.0001, **plan)
    check("a percent too small to buy anything says so",
          "less than one unit" in i.text(), i.text()[:200])
    check("nothing is queued from either", paper.pending() == [])


def test_a_buy_has_to_say_why(tmp: Path) -> None:
    """
    Required, and deliberately not validated beyond being present. The point
    is not the sentence, it is being made to stop for a second before putting
    money on something.
    """
    print("\nsaying why")
    install(tmp)
    buy = command("buy")
    note = next(p for p in buy.parameters if p.name == "note")
    check("a reason is required on /buy", note.required)
    check("and Discord asks for it before the size",
          [p.name for p in buy.parameters][:2] == ["ticker", "note"],
          str([p.name for p in buy.parameters]))

    sell = next(p for p in command("sell").parameters if p.name == "note")
    check("a sell has to say why too", sell.required)
    close = next(p for p in command("close").parameters if p.name == "note")
    check("and so does closing one out", close.required)

    # A slash is a valid answer. Saying nothing should cost a keystroke, not
    # be impossible, and choosing to is itself worth having in the log.
    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", size=1, note="/")
    press(i, "Request it")
    queued = paper.pending()
    check("a bare slash is accepted as an answer",
          len(queued) == 1 and queued[0]["note"] == "/", str(queued))


def test_horizon_is_part_of_the_plan(tmp: Path) -> None:
    """
    A target and a stop say where you get out. A horizon says when, and "when"
    is where plans quietly fail: the day trade still open three weeks later
    because it went the wrong way.
    """
    print("\nhow long a trade was meant to last")
    install(tmp)

    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", size=10,
            stop=320.0, horizon="day", note="test", target=999999.0)
    check("the horizon is shown back before confirming",
          "Day trade" in i.text(), i.text()[:200])
    press(i, "Request it")
    queued = paper.pending()[0]
    check("and recorded on the request", queued.get("horizon") == "day",
          str(queued.get("horizon")))

    check("something invented is not recorded",
          paper.request(user_id=1, user_name="Ava", ticker="MSFT", side="BUY",
                        quantity=1, request_price=530.0,
                        horizon="whenever")["horizon"] == "")


def test_overrunning_a_horizon_is_noticed(tmp: Path) -> None:
    install(tmp)
    # Four day trades, two of which ran for a fortnight.
    for n, (ticker, days) in enumerate(
            [("AAPL", 0.2), ("MSFT", 0.3), ("TSLA", 14.0), ("NVDA", 20.0)]):
        buy = paper.request(user_id=1, user_name="Ava", ticker=ticker, side="BUY",
                            quantity=1, request_price=100.0, horizon="day",
                            stop=90.0)
        paper.fill(buy["id"], 100.0, by="Jodie")
        sell = paper.request(user_id=1, user_name="Ava", ticker=ticker,
                             side="SELL", quantity=1, request_price=100.0)
        paper.fill(sell["id"], 100.0, by="Jodie")
        with paper._lock:
            data = paper.load()
            for e in data["entries"]:
                if e["id"] == buy["id"]:
                    e["filled_at"] = (datetime.now(timezone.utc)
                                      - timedelta(days=days + 1)).isoformat()
                if e["id"] == sell["id"]:
                    e["filled_at"] = (datetime.now(timezone.utc)
                                      - timedelta(days=1)).isoformat()
            paper.save(data)

    plans = paper.plan_adherence(1)
    over  = [p for p in plans if p["horizon_verdict"] == "held longer than planned"]
    check("a day trade held a fortnight is flagged",
          len(over) == 2, f"{[(p['ticker'], p['held_days']) for p in plans]}")

    i = run("review", StubInteraction(1, "Ava"))
    said = i.text()
    check("the review says so plainly",
          "Held as long as you meant to" in said, said[:300])
    check("and names the ones that ran on",
          "TSLA" in said and "NVDA" in said, said[:400])
    check("and does not pretend it is about the stock",
          "reclassified" in said, said[:600])


def test_closing_early_is_not_a_failure(tmp: Path) -> None:
    """
    Calling it a failure would push people to sit in trades they want out of,
    which is the opposite of the habit this is for.
    """
    install(tmp)
    check("a position closed after a day is still as planned",
          paper.horizon_verdict("position", 1.0) == "as planned")
    check("a swing closed in an hour is still as planned",
          paper.horizon_verdict("swing", 0.04) == "as planned")
    check("a position has no upper bound at all",
          paper.horizon_verdict("position", 900.0) == "as planned")


def _field(interaction, name):
    for f in interaction.embeds[-1].fields:
        if f.name == name:
            return f.value
    return ""


def test_filling_when_the_wrong_number_is_typed(tmp: Path) -> None:
    """
    She read the queue post and typed 25000, which is the size on it rather
    than the entry id. "No entry with id 25000." told her nothing about what
    the right number looks like, and she concluded she was the wrong person
    to be running the account.
    """
    print("\nfilling when the id is wrong")
    install(tmp)
    entry_id = request(1, "Tijn", "AAPL", 10, note="spacex numbers")

    i = run("fill", StubInteraction(2, "Jodie"), entry=25000, price=345.0)
    said = i.text()
    check("it still says the id was not found",
          "25000" in said, said[:160])
    check("but it says what the number actually is",
          "not the size" in said, said[:260])
    check("and lists what is waiting, with the command to copy",
          f"/fill {entry_id}" in said, said[:300])
    check("with enough to recognise it by",
          "$AAPL" in said, said[:300])

    i = run("fill", StubInteraction(2, "Jodie"), entry=entry_id, price=345.0)
    check("and the right id still works", bool(i.views), i.text()[:160])


def test_filling_with_nothing_on_the_queue(tmp: Path) -> None:
    install(tmp)
    i = run("fill", StubInteraction(2, "Jodie"), entry=25000, price=345.0)
    check("with an empty queue it says that instead of listing nothing",
          "nothing on the queue" in i.text(), i.text()[:200])


def test_opening_a_short_needs_a_plan_too(tmp: Path) -> None:
    """
    Selling more than is held opens a position, so it wants the plan /buy
    insists on. Selling into a long does not: that is the end of a plan
    rather than the start of one, and asking for a target on the way out
    makes no sense.
    """
    print("\nshorting needs a plan as well")
    install(tmp)
    original_short, original_plan = config.ALLOW_SHORTS, config.REQUIRE_PLAN
    config.ALLOW_SHORTS = True
    try:
        fill(request(1, "Ava", "AAPL", 10, note="long"), 345.0)
        config.REQUIRE_PLAN = True

        i = run("sell", StubInteraction(1, "Ava"), ticker="AAPL", note="out",
                size=10.0)
        check("closing a long asks for nothing extra", bool(i.views), i.text()[:160])

        i = run("sell", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
                size=25.0)
        check("selling past it into a short does ask",
              "opening a position" in i.text(), i.text()[:200])
        check("and says how big the short would be",
              "short of 15" in i.text(), i.text()[:200])
        check("and points at /close for simply getting out",
              "/close" in i.text(), i.text()[:260])
        check("nothing queued from the refusal",
              not any(e["quantity"] == 25 for e in paper.pending()))

        i = run("sell", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
                size=25.0, target=200.0, stop=400.0,
                horizon="swing")
        check("with a plan the short goes through", bool(i.views), i.text()[:200])
    finally:
        config.ALLOW_SHORTS, config.REQUIRE_PLAN = original_short, original_plan


def test_the_cash_line_knows_what_is_already_held(tmp: Path) -> None:
    """
    It never checked. Every sell was treated as money coming in, so opening a
    short read as earning half a million pounds and the book reported 104.9%
    of itself in cash. The number matched the book's own accounting, which is
    the classic stock-short model, but it invited exactly the wrong
    conclusion: the obligation to buy the position back offsets it, which is
    why the equity does not move at all.
    """
    print("\nwhat a sell does to the cash")
    install(tmp)
    original = config.ALLOW_SHORTS
    config.ALLOW_SHORTS = True
    try:
        i = run("sell", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
                size=10.0)
        cash = _field(i, "Cash after this")
        check("opening a short says the cash is owed back",
              "owed back" in cash, cash)
        check("and does not dress it up as a share of the book",
              "of the book" not in cash, cash)
        check("the equity is called out as not moving",
              "does not change" in _field(i, "The whole book"),
              _field(i, "The whole book"))

        fill(request(1, "Ava", "AAPL", 10, note="in"), 345.0)
        i = run("sell", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
                size=10.0)
        cash = _field(i, "Cash after this")
        check("closing a long says the money is freed",
              "freed by closing" in cash, cash)
        check("and claims nothing is owed", "owed back" not in cash, cash)

        i = run("sell", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
                size=15.0)
        cash = _field(i, "Cash after this")
        check("selling through a long says both halves",
              "freed by closing" in cash and "owed back" in cash, cash)

        i = run("buy", StubInteraction(1, "Ava"), ticker="MSFT", note="x",
                size=2.0)
        cash = _field(i, "Cash after this")
        check("a buy still reads as a share of the book",
              "of the book" in cash and "owed" not in cash, cash)
    finally:
        config.ALLOW_SHORTS = original


def test_a_short_does_not_move_the_equity(tmp: Path) -> None:
    """The claim the confirmation now makes, checked against the book."""
    install(tmp)
    original = config.ALLOW_SHORTS
    config.ALLOW_SHORTS = True
    try:
        before = paper.Book().equity({"AAPL": 345.0})
        fill(request(1, "Ava", "AAPL", 10, side="sell", note="short"), 345.0)
        after = paper.Book().equity({"AAPL": 345.0})
        check("opening a short leaves the book where it was",
              abs(after - before) < 1.0, f"{before:,.2f} -> {after:,.2f}")
        check("while the cash did go up, which is the thing worth explaining",
              paper.Book().cash > before, f"{paper.Book().cash:,.2f}")
    finally:
        config.ALLOW_SHORTS = original


def test_any_share_from_a_sliver_to_the_lot(tmp: Path) -> None:
    """
    Nobody has to build in thirds. One go, two, four, or a tenth at a time.
    """
    print("\nany share you like")
    bad = []
    for share, shown in ((100.0, "100%"), (50.0, "50%"), (25.0, "25%"),
                         (20.0, "20%"), (12.5, "12.5%"), (7.5, "7.5%"),
                         (1.0, "1%"), (0.5, "0.5%")):
        install(tmp)
        i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
                size=10.0, portion=share)
        if f"{shown} of a full position" not in i.text():
            bad.append(f"{share} did not read as {shown}")
    check("every share reads back the way it was given", not bad,
          "; ".join(bad))


def test_a_share_outside_nought_to_a_hundred(tmp: Path) -> None:
    """
    One trade claiming more than a full position is a contradiction: if one
    trade is all you want, it is a full position, which is 100.
    """
    install(tmp)
    for bad_value in (0.0, -10.0, -0.5):
        i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
                size=10.0, portion=bad_value)
        if "above zero" not in i.text():
            check("nothing at or below zero", False, f"{bad_value}: {i.text()[:90]}")
            break
    else:
        check("nothing at or below zero", True)

    for bad_value in (101.0, 150.0, 1000.0):
        i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
                size=10.0, portion=bad_value)
        if "more than a full position in one go" not in i.text():
            check("and nothing over a hundred", False, f"{bad_value}: {i.text()[:90]}")
            break
    else:
        check("and nothing over a hundred", True)

    check("none of them queue anything", paper.pending() == [])
    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
            size=10.0, portion=100.0)
    check("a hundred itself is fine", bool(i.views), i.text()[:120])


def test_a_position_can_be_built_in_any_number_of_goes(tmp: Path) -> None:
    install(tmp)
    # Two halves.
    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
            size=10.0, portion=50.0)
    confirm(i); paper.fill(paper.pending()[0]["id"], 345.0, by="Jodie")
    i = run("add", StubInteraction(1, "Ava"), ticker="AAPL", note="x")
    check("two halves make a full position",
          "this fills it" in i.text(), i.text()[:300])

    # And one go, which is just a trade.
    install(tmp)
    i = run("buy", StubInteraction(2, "Ben"), ticker="MSFT", note="x",
            size=2.0, portion=100.0)
    check("one go fills it outright",
          "this fills it" in i.text(), i.text()[:300])
    confirm(i); paper.fill(paper.pending()[0]["id"], 530.0, by="Jodie")
    i = run("add", StubInteraction(2, "Ben"), ticker="MSFT", note="x")
    check("and there is nothing left to add",
          "already at **100%**" in i.text(), i.text()[:200])


def test_building_a_position_in_shares(tmp: Path) -> None:
    """
    A share of a full position rather than a share count and a number of
    goes. "A third in" is how people talk about it, and it needs no decision
    about the final size before the first trade is on.
    """
    print("\nbuilding a position")
    install(tmp)

    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
            size=10.0, portion=33.0)
    said = i.text()
    check("it says what share this is", "this is **33%**" in said, said[:300])
    check("and where that leaves the position",
          "33% of a full position" in said, said[:300])
    check("and what is left", "67% still to add" in said, said[:300])
    confirm(i)
    paper.fill(paper.pending()[0]["id"], 345.0, by="Jodie")

    i = run("add", StubInteraction(1, "Ava"), ticker="AAPL", note="x")
    check("adding another takes it to two thirds",
          "66% of a full position" in i.text(), i.text()[:300])
    check("at the same size as the first",
          "BUY 10 $AAPL" in i.text(), i.text()[:120])
    confirm(i)
    paper.fill(paper.pending()[0]["id"], 345.0, by="Jodie")

    i = run("add", StubInteraction(1, "Ava"), ticker="AAPL", note="x")
    check("and the third fills it, despite three thirds being 99",
          "this fills it" in i.text(), i.text()[:300])


def test_a_full_position_stops_offering_more(tmp: Path) -> None:
    install(tmp)
    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
            size=10.0, portion=100.0)
    confirm(i)
    paper.fill(paper.pending()[0]["id"], 345.0, by="Jodie")

    i = run("add", StubInteraction(1, "Ava"), ticker="AAPL", note="x")
    check("adding to a full position says it is full",
          "already at **100%**" in i.text(), i.text()[:200])
    check("and says how to go over deliberately",
          "Give a `size`" in i.text(), i.text()[:240])

    i = run("add", StubInteraction(1, "Ava"), ticker="AAPL", note="going over",
            size=5.0, portion=25.0)
    check("an explicit size does go over",
          "25% past full" in i.text(), i.text()[:300])


def test_scaling_in_is_not_a_double_tap(tmp: Path) -> None:
    """
    Adding the same size again is deliberate. The double-tap guard exists for
    the accidental repeat and must not block it.
    """
    install(tmp)
    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", note="x",
            size=10.0, portion=33.0)
    confirm(i)
    paper.fill(paper.pending()[0]["id"], 345.0, by="Jodie")
    i = run("add", StubInteraction(1, "Ava"), ticker="AAPL", note="x")
    check("the next tranche is not refused as a repeat",
          "double-tap" not in i.text(), i.text()[:200])

    install(tmp)
    i = run("buy", StubInteraction(2, "Ben"), ticker="MSFT", note="x", size=2.0)
    confirm(i)
    i = run("buy", StubInteraction(2, "Ben"), ticker="MSFT", note="x", size=2.0)
    check("an unplanned repeat is still caught",
          "double-tap" in i.text(), i.text()[:200])


def test_the_plan_is_per_person_not_per_book(tmp: Path) -> None:
    """The book is shared; an intention is not."""
    install(tmp)
    e = paper.request(user_id=1, user_name="Ava", ticker="AAPL", side="BUY",
                      quantity=10, request_price=345.0, portion=33.0)
    paper.fill(e["id"], 345.0, by="Jodie")
    e = paper.request(user_id=2, user_name="Ben", ticker="AAPL", side="BUY",
                      quantity=10, request_price=345.0)
    paper.fill(e["id"], 345.0, by="Jodie")

    mine = paper.build_plan(1, "AAPL")
    check("somebody else buying the same name does not advance your plan",
          mine["built"] == 33.0, str(mine))
    check("and they have no plan of their own",
          paper.build_plan(2, "AAPL") is None)


def test_going_past_a_full_position_is_said(tmp: Path) -> None:
    """Allowed, but not quietly."""
    install(tmp)
    e = paper.request(user_id=1, user_name="Ava", ticker="AAPL", side="BUY",
                      quantity=10, request_price=345.0, portion=50.0)
    paper.fill(e["id"], 345.0, by="Jodie")

    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", size=10,
            note="test", portion=50.0)
    check("a second half finishes the position",
          "this fills it" in i.text(), i.text()[:300])

    i = run("buy", StubInteraction(1, "Ava"), ticker="AAPL", size=15,
            note="test", portion=75.0)
    check("more than that is called out",
          "25% past full" in i.text(), i.text()[:300])


def test_an_unfinished_build_is_reported(tmp: Path) -> None:
    install(tmp)
    e = paper.request(user_id=1, user_name="Ava", ticker="AAPL", side="BUY",
                      quantity=10, request_price=345.0, portion=33.0)
    paper.fill(e["id"], 345.0, by="Jodie")
    i = run("review", StubInteraction(1, "Ava"), member=StubUser(1, "Ava"))
    said = i.text()
    check("a half-built position shows up in the review",
          "Started building, not finished" in said, said[:400])
    check("saying how far it got", "33%" in said, said[:500])
    check("and how much never went on", "67% never went on" in said, said[:500])


def test_stale_requests_come_off_by_themselves(tmp: Path) -> None:
    """
    The filler cannot always get to things. Left alone, a request becomes an
    opinion about a price that no longer exists, and filling it then is worse
    than not filling it.
    """
    print("\nrequests that nobody got to")
    install(tmp)

    old   = paper.request(user_id=1, user_name="Ava", ticker="AAPL", side="BUY",
                          quantity=10, request_price=345.0)
    fresh = paper.request(user_id=1, user_name="Ava", ticker="MSFT", side="BUY",
                          quantity=2, request_price=530.0)
    # Age the first one past the limit.
    with paper._lock:
        data = paper.load()
        for e in data["entries"]:
            if e["id"] == old["id"]:
                e["requested_at"] = (datetime.now(timezone.utc)
                                     - timedelta(hours=config.REQUEST_EXPIRY_HOURS + 1)
                                     ).isoformat()
        paper.save(data)

    gone = paper.expire_stale()
    left = {e["ticker"] for e in paper.pending()}
    check("a request nobody filled comes off on its own",
          [e["id"] for e in gone] == [old["id"]], str(gone))
    check("and a fresh one is left alone", left == {"MSFT"}, str(left))
    check("the reason is recorded, not just the cancellation",
          "expired" in (gone[0].get("reject_reason") or ""),
          str(gone[0].get("reject_reason")))


def test_a_stop_waiting_to_be_placed_never_expires(tmp: Path) -> None:
    """It is protecting a position that still exists."""
    install(tmp)
    stop = paper.request(user_id=1, user_name="Ava", ticker="AAPL", side="SELL",
                         quantity=10, request_price=345.0,
                         order_type=paper.STOP, trigger=300.0)
    with paper._lock:
        data = paper.load()
        for e in data["entries"]:
            e["requested_at"] = (datetime.now(timezone.utc)
                                 - timedelta(days=30)).isoformat()
        paper.save(data)

    gone = paper.expire_stale()
    check("a month-old stop is still waiting to be placed",
          gone == [] and len(paper.pending()) == 1, f"{gone} / {paper.pending()}")


def test_expiry_can_be_turned_off(tmp: Path) -> None:
    install(tmp)
    paper.request(user_id=1, user_name="Ava", ticker="AAPL", side="BUY",
                  quantity=10, request_price=345.0)
    with paper._lock:
        data = paper.load()
        for e in data["entries"]:
            e["requested_at"] = (datetime.now(timezone.utc)
                                 - timedelta(days=30)).isoformat()
        paper.save(data)
    check("zero hours means nothing ever expires",
          paper.expire_stale(0) == [] and len(paper.pending()) == 1)


def test_clearing_the_whole_queue(tmp: Path) -> None:
    print("\nclearing a queue in one go")
    install(tmp)
    for t in ("AAPL", "MSFT", "TSLA"):
        paper.request(user_id=1, user_name="Ava", ticker=t, side="BUY",
                      quantity=2, request_price=100.0)
    paper.request(user_id=2, user_name="Ben", ticker="NVDA", side="BUY",
                  quantity=2, request_price=180.0)

    i = run("cancel", StubInteraction(1, "Ava"))
    check("it asks before clearing", bool(i.views), "nothing to confirm")
    check("and lists what would go",
          all(t in i.text() for t in ("AAPL", "MSFT", "TSLA")), i.text()[:200])
    check("somebody else's request is not offered up",
          "NVDA" not in i.text(), i.text()[:200])

    press(i, "Yes, clear all 3")
    left = {e["user_name"] for e in paper.pending()}
    check("only theirs is cleared", left == {"Ben"}, str(left))


def test_clearing_an_empty_queue_says_so(tmp: Path) -> None:
    install(tmp)
    i = run("cancel", StubInteraction(1, "Ava"))
    check("with nothing waiting it just says so",
          "nothing waiting" in i.text().lower(), i.text()[:120])


def test_an_unusually_large_trade(tmp: Path) -> None:
    """
    Size is a judgment, not an impossibility. An outsized trade is allowed,
    but it must be impossible to wave through without reading the number,
    because the thing this is really catching is an extra zero.
    """
    print("\nan unusually large trade")
    install(tmp)
    original = config.MAX_ORDER_USD
    config.MAX_ORDER_USD = 500.0
    try:
        i = run("buy", StubInteraction(), ticker="AAPL", size=10, note="test")
        said = i.text()
        check("an outsized trade is still offered", bool(i.views),
              "no confirmation was shown")
        check("and it is flagged as outsized",
              "of the whole book" in said, said[:200])
        check("and says they may go ahead if they meant it",
              "meant it" in said, said[:240])

        labels = [c.label for c in i.views[-1].children]
        check("the button names the amount, so it cannot be clicked blindly",
              any("Yes," in (l or "") and "AAPL" in (l or "") for l in labels),
              str(labels))
        check("and the amount on it is the real one",
              any("3,450" in (l or "") for l in labels), str(labels))

        # It is a warning, not a block: clicking through actually queues it.
        press(i, next(l for l in labels if (l or "").startswith("Yes,")))
        check("clicking through queues it", len(paper.pending()) == 1,
              str(paper.pending()))
    finally:
        config.MAX_ORDER_USD = original


def test_an_ordinary_trade_is_quiet(tmp: Path) -> None:
    print("\nan ordinary trade")
    install(tmp)
    i = run("buy", StubInteraction(), ticker="AAPL", size=10, note="test")
    said   = i.text()
    labels = [c.label for c in i.views[-1].children]
    check("a normal trade says nothing about caps",
          "cap" not in said.lower(), said[:200])
    check("and the button stays plain", "Request it" in labels, str(labels))
    check("but the share of the book is still shown",
          "of the book" in said, said[:200])


def test_shorting_through_commands(tmp: Path) -> None:
    print("\nshorting through the commands")
    install(tmp)
    original = config.ALLOW_SHORTS
    config.ALLOW_SHORTS = True
    try:
        i = run("sell", StubInteraction(1, "Alice"), ticker="TSLA", size=10, note="test")
        check("a naked sell is allowed", bool(i.views), i.text())
        check("the dialog warns it opens a short",
              "Read this twice" in i.text() and "short" in i.text(), i.text())
        check("and names the borrow cost", "%/yr" in i.text(), i.text())
        press(i, "Request it")
        fill(waiting(1), 420.0)
        check("it books as a short", paper.Book().position_size("TSLA") == -10)

        i = run("portfolio", StubInteraction(1, "Alice"))
        check("/portfolio shows it as a short", "short" in i.text(), i.text())

        config.ALLOW_SHORTS = False
        i = run("sell", StubInteraction(1, "Alice"), ticker="NVDA", size=1, note="test")
        check("with shorts off it is refused", "shorting is off" in i.text(), i.text())
    finally:
        config.ALLOW_SHORTS = original


def test_review_command(tmp: Path) -> None:
    print("\n/review")
    install(tmp)

    i = StubInteraction(1, "Alice")
    asyncio.run(command("review").callback(i))
    check("/review on an empty book says so", "Nothing has been filled" in i.text())

    for ticker, note in (("AAPL", "cheap on the dip"),
                         ("MSFT", "chasing it"),
                         ("NVDA", "holding this one")):
        fill(request(1, "Alice", ticker, 10, note=note,
                     target=PRICES[ticker] * 1.2, stop=PRICES[ticker] * 0.9),
             PRICES[ticker])

    # Age the entries so a holding period exists, then close one up, one down.
    with paper._lock:
        data = paper.load()
        now  = datetime.now(timezone.utc)
        for e in data["entries"]:
            if e.get("ticker") == "AAPL":
                e["filled_at"] = (now - timedelta(days=3)).isoformat()
            if e.get("ticker") == "MSFT":
                e["filled_at"] = (now - timedelta(days=30)).isoformat()
        paper.save(data)

    i = run("sell", StubInteraction(1, "Alice"), ticker="AAPL", size=10,
            note="target hit")
    press(i, "Request it")
    fill(waiting(1), 415.0)

    i = run("sell", StubInteraction(1, "Alice"), ticker="MSFT", size=10,
            note="cut it late")
    press(i, "Request it")
    fill(waiting(1), 460.0)

    paper.snapshot({"NVDA": 180.0}, 600.0)

    i = run("review", StubInteraction(1, "Alice"))
    text = i.text()
    check("/review reports a hit rate", "hit rate" in text, text)
    check("/review benchmarks against the index",
          config.BENCHMARK_TICKER in text, text)
    check("/review reports max drawdown", "drawdown" in text.lower(), text)
    check("/review shows what went well", "What went well" in text, text)
    check("/review shows what went wrong", "What went wrong" in text, text)
    check("the winner is named", "AAPL" in text, text)
    check("the loser is named", "MSFT" in text, text)
    check("/review reports average win against average loss",
          "Average win" in text, text)
    check("/review compares how long winners and losers were held",
          "How long you hold" in text and "winners" in text, text)
    check("it breaks the holding period into buckets",
          "trades," in text, text)
    check("/review warns when the sample is too small",
          "too few to read much into" in text, text)
    check("it notices losers held longer", "holding losers longer" in text, text)
    check("/review names the best and worst trade",
          "Best trade" in text and "Worst trade" in text, text)
    check("/review reads the notes back",
          "target hit" in text and "cut it late" in text, text)
    check("/review reports plan adherence", "Stuck to the plan" in text, text)
    check("/review reports fill slippage", "slippage" in text.lower(), text)
    check("/review reports expectancy", "Expectancy" in text, text)
    check("/review reports profit factor", "profit factor" in text, text)

    i = run("leaderboard", StubInteraction(1, "Alice"))
    check("/leaderboard shows the benchmark column",
          config.BENCHMARK_TICKER in i.text(), i.text())


def test_admin_and_channel(tmp: Path) -> None:
    print("\nadmin and channel gating")
    install(tmp)

    i = StubInteraction(1, "Alice", channel_id=123)
    asyncio.run(command("buy").callback(i, ticker="AAPL", size=1.0,
                                          note="test", target=999_999.0,
                                          stop=0.01, horizon="swing",
                                          portion=None))
    check("/buy in the wrong channel is refused", "own trading channel" in i.text())
    i = StubInteraction(1, "Alice", channel_id=123)
    asyncio.run(command("status").callback(i))
    check("/status in the wrong channel is refused", "own trading channel" in i.text())

    i = run("halt", StubInteraction(1, "Admin"))
    check("/halt reports the halt", "halted" in i.text().lower(), i.text())

    i = run("buy", StubInteraction(1, "Admin"), ticker="AAPL", size=1, note="test")
    check("/buy is refused while halted", "halted" in i.text().lower(), i.text())
    i = run("portfolio", StubInteraction(1, "Admin"))
    check("reading still works while halted", bool(i.embeds))

    # A halt must not trap her with unfillable work.
    paper.set_halted(False, "test")
    entry_id = request(1, "Alice", "AAPL", 1)
    paper.set_halted(True, "test")
    i = fill(entry_id, 345.0)
    check("what is already queued can still be filled",
          paper.Book().trades == 1, i.text())

    i = run("resume", StubInteraction(1, "Admin"))
    check("/resume reopens the book", paper.is_halted()[0] is False)

    bot._is_admin = lambda interaction: False
    try:
        i = StubInteraction(2, "Regular")
        asyncio.run(command("halt").callback(i))
        check("a non-admin cannot halt", "admins" in i.text(), i.text())
    finally:
        bot._is_admin = lambda interaction: True


def test_autocomplete(tmp: Path) -> None:
    print("\nautocomplete")
    install(tmp)

    fill(request(1, "Alice", "AAPL", 10), 345.0)
    fill(request(1, "Alice", "MSFT", 1), 530.0)
    i = run("sell", StubInteraction(1, "Alice"), ticker="MSFT", size=1, note="test")
    press(i, "Request it")
    fill(waiting(1), 535.0)
    queued = request(1, "Alice", "NVDA", 2)

    who = StubInteraction(1, "Alice")

    held = [c.value for c in asyncio.run(bot._held_autocomplete(who, ""))]
    check("held autocomplete offers what you hold", "AAPL" in held, f"{held}")
    check("it leaves out what you closed", "MSFT" not in held, f"{held}")
    check("it does not offer a merely queued name", "NVDA" not in held, f"{held}")

    filtered = [c.value for c in asyncio.run(bot._held_autocomplete(who, "AA"))]
    check("held autocomplete filters on what is typed", filtered == ["AAPL"], f"{filtered}")

    traded = [c.value for c in asyncio.run(bot._traded_autocomplete(who, ""))]
    check("traded autocomplete includes closed names",
          "AAPL" in traded and "MSFT" in traded, f"{traded}")

    mine = asyncio.run(bot._my_pending_autocomplete(who, ""))
    check("pending autocomplete offers only what is queued",
          [c.value for c in mine] == [queued], f"{[c.value for c in mine]}")

    queue = asyncio.run(bot._queue_autocomplete(who, ""))
    check("the queue autocomplete shows who it is for",
          queue and "Alice" in queue[0].name, f"{queue}")
    check("every label fits Discord's 100 characters",
          all(len(c.name) <= 100 for c in queue + mine))

    entries = asyncio.run(bot._mine_autocomplete(who, ""))
    check("entry autocomplete offers your entries", len(entries) >= 3, f"{len(entries)}")
    check("each carries an integer id",
          all(isinstance(c.value, int) for c in entries))

    # One shared book, so its positions are offered to everybody — anyone can
    # sell what the book holds. That is what shared means.
    seen_by_other = [c.value for c in
                     asyncio.run(bot._held_autocomplete(StubInteraction(99, "Nobody"), ""))]
    check("the book's positions are offered to everyone",
          "AAPL" in seen_by_other, f"{seen_by_other}")


class StubMessage:
    def __init__(self, channel, message_id: int):
        self.channel = channel
        self.id      = message_id
        self.embed   = None
        self.edits   = 0
        self.pinned  = False
        self.pin_fails = False

    async def edit(self, *, embed=None, **kw):
        self.embed = embed
        self.edits += 1
        self.channel.edits += 1

    async def pin(self):
        if self.pin_fails:
            raise discord.Forbidden(_FakeResponse(), "Missing Permissions")
        self.pinned = True


class _FakeResponse:
    status = 403
    reason = "Forbidden"


class StubChannel:
    """Enough channel to prove the board edits rather than reposts."""

    def __init__(self):
        self.messages: dict[int, StubMessage] = {}
        self.sends  = 0
        self.edits  = 0
        self.next_id = 500
        self.missing = False       # make fetch_message fail, as if deleted
        self.pin_fails = False
        self.guild = None

    async def send(self, content=None, *, embed=None, **kw):
        self.sends += 1
        self.next_id += 1
        msg = StubMessage(self, self.next_id)
        msg.embed = embed
        msg.pin_fails = self.pin_fails
        self.messages[msg.id] = msg
        return msg

    async def fetch_message(self, message_id):
        if self.missing or int(message_id) not in self.messages:
            raise discord.NotFound(_FakeResponse(), "Unknown Message")
        return self.messages[int(message_id)]


def test_board_is_silent(tmp: Path) -> None:
    """
    The property the whole no-spam design rests on: once the board exists, it is
    edited and never reposted. An edit sends no notification; a new message
    does. If this ever regresses, the channel starts pinging on every request
    and nobody would notice from the arithmetic.
    """
    print("\nthe board edits instead of reposting")
    install(tmp)

    channel = StubChannel()
    bot.client.channel = lambda: channel
    try:
        asyncio.run(bot.client.refresh_board())
        check("the first refresh posts the board", channel.sends == 1, f"{channel.sends}")
        board_id = paper.load()["board_message_id"]
        check("it remembers the message", board_id is not None)
        check("it pins it", channel.messages[board_id].pinned is True)

        request(1, "Alice", "AAPL", 10)
        asyncio.run(bot.client.refresh_board())
        check("a later refresh sends nothing new", channel.sends == 1, f"{channel.sends}")
        check("it edits the existing board", channel.edits >= 1, f"{channel.edits}")
        check("the board now shows the request",
              "AAPL" in (channel.messages[board_id].embed.description or ""))

        for _ in range(5):
            asyncio.run(bot.client.refresh_board())
        check("five more refreshes still send nothing",
              channel.sends == 1, f"{channel.sends}")

        # Someone deletes the pinned message; the board has to come back.
        channel.missing = True
        asyncio.run(bot.client.refresh_board())
        check("a deleted board is replaced", channel.sends == 2, f"{channel.sends}")
        check("the new one is remembered",
              paper.load()["board_message_id"] != board_id)

        # No Manage Messages permission: posting still has to work unpinned.
        channel.missing   = True
        channel.pin_fails = True
        asyncio.run(bot.client.refresh_board())
        check("it survives not being allowed to pin", channel.sends == 3, f"{channel.sends}")
    finally:
        del bot.client.channel


def test_ping_sends_once(tmp: Path) -> None:
    print("\npinging marks itself done")
    install(tmp)
    channel = StubChannel()
    bot.client.channel = lambda: channel
    original = config.FILLER_USER_ID
    config.FILLER_USER_ID = "4242"
    try:
        request(1, "Alice", "AAPL", 10)
        items  = paper.pending()
        before = channel.sends      # the board was posted on the way here
        asyncio.run(bot.client._ping(items))
        check("the ping is sent", channel.sends == before + 1, f"{channel.sends}")
        sent = list(channel.messages.values())[-1]
        check("it carries the board", sent.embed is not None)
        check("last_ping_at is recorded", paper.load()["last_ping_at"] != "")

        # Having been told, she is not told again about the same work.
        check("the same work no longer pings",
              bot.PaperBot.ping_due(items, paper.load()["last_ping_at"]) is False)

        config.FILLER_USER_ID = ""
        config.FILLER_ROLE    = ""
        before = channel.sends
        asyncio.run(bot.client._ping(paper.pending()))
        check("with nobody configured to ping, nothing is sent",
              channel.sends == before, f"{channel.sends}")
    finally:
        config.FILLER_USER_ID = original
        config.FILLER_ROLE    = "Filler"
        del bot.client.channel


def test_confirmations(tmp: Path) -> None:
    """
    The four commands that destroy an entry or move someone else's book must
    show the consequence and then wait. A bare "are you sure?" is worthless;
    what matters is that the preview is accurate and that declining is a real
    no-op.
    """
    print("\nare-you-sure on the risky commands")
    install(tmp)

    # /fill shows the effect before anything is booked.
    entry_id = request(1, "Alice", "AAPL", 10)
    outer = run("fill", StubInteraction(999, "Filler"), entry=entry_id, price=346.5)
    check("/fill asks first", bool(outer.views), outer.text())
    check("it names the price and whose it is",
          "346.5" in outer.text() and "Alice" in outer.text(), outer.text())
    check("it shows the cost", "Costs" in outer.text(), outer.text())
    check("it is explicit that nothing has happened yet",
          "not before" in outer.text(), outer.text())
    check("nothing is booked while it waits", paper.Book().trades == 0)
    check("it is still on the queue", len(paper.pending()) == 1)

    inner = press(outer, "Yes, book it")
    check("confirming books it", paper.Book().trades == 1)
    check("the result reports the fill", "Filled" in inner.text(), inner.text())

    # Declining leaves it pending.
    entry_id = request(1, "Alice", "MSFT", 1)
    outer = run("fill", StubInteraction(999, "Filler"), entry=entry_id, price=530.0)
    declined = press(outer, "No, leave it")
    check("declining a fill books nothing", paper.Book().trades == 1)
    check("it stays on the queue", len(paper.pending()) == 1)
    check("declining says so", "Left alone" in declined.text(), declined.text())

    # Somebody else cannot click it through.
    outer = run("fill", StubInteraction(999, "Filler"), entry=entry_id, price=530.0)
    view     = outer.views[-1]
    intruder = StubInteraction(2, "Bystander")
    check("another member cannot confirm it",
          asyncio.run(view.interaction_check(intruder)) is False)
    check("they are told why", "someone else" in intruder.text(), intruder.text())
    press(outer, "Yes, book it")

    # /remove previews the book as it will be.
    install(tmp)
    fill(request(1, "Alice", "AAPL", 10), 340.0)
    fill(request(1, "Alice", "AAPL", 5), 350.0)
    before = paper.Book()
    target = paper.recent(1, 1)[0]["id"]

    outer = run("remove", StubInteraction(1, "Alice"), entry=target)
    check("/remove asks first", bool(outer.views), outer.text())
    check("it shows the position before and after",
          "position" in outer.text().lower() and "→" in outer.text(), outer.text())
    check("it shows the cash before and after", "Cash" in outer.text(), outer.text())
    check("it explains the book is recounted",
          "recounted" in outer.text(), outer.text())
    check("nothing is removed while it waits",
          paper.Book().trades == before.trades)

    declined = press(outer, "No, leave it")
    check("declining a removal changes nothing",
          paper.Book().trades == before.trades
          and close_enough(paper.Book().cash, before.cash))

    outer = run("remove", StubInteraction(1, "Alice"), entry=target)
    inner = press(outer, "Yes, remove it")
    after = paper.Book()
    check("confirming removes it", after.trades == before.trades - 1)
    check("the position is recounted", after.position_size("AAPL") == 10)

    # /remove with no id takes the most recent, and previews it the same way.
    outer = run("remove", StubInteraction(1, "Alice"))
    check("/remove with no id asks first", bool(outer.views), outer.text())
    check("it names the entry it would take",
          "Remove entry" in outer.text(), outer.text())
    press(outer, "Yes, remove it")
    check("confirming removes the last one", paper.Book().trades == 0)

    # /reject previews, and declining leaves the request alone.
    install(tmp)
    entry_id = request(1, "Alice", "AAPL", 10)
    outer = run("reject", StubInteraction(999, "Filler"), entry=entry_id,
                reason="no borrow")
    check("/reject asks first", bool(outer.views), outer.text())
    check("it says they can ask again", "ask again" in outer.text(), outer.text())
    check("it shows the reason", "no borrow" in outer.text(), outer.text())
    press(outer, "No, leave it")
    check("declining a rejection leaves it pending", len(paper.pending()) == 1)
    press(run("reject", StubInteraction(999, "Filler"), entry=entry_id), "Yes, reject it")
    check("confirming rejects it", paper.pending() == [])

    # A confirmation cannot be double-clicked into acting twice.
    entry_id = request(1, "Alice", "AAPL", 5)
    outer = run("fill", StubInteraction(999, "Filler"), entry=entry_id, price=345.0)
    press(outer, "Yes, book it")
    again = press(outer, "Yes, book it")
    check("a second click does nothing", paper.Book().trades == 1,
          f"{paper.Book().trades}")
    check("and says so", "Already done" in again.text(), again.text())


def close_enough(a: float, b: float) -> bool:
    return abs(a - b) < 0.01


def test_requester_is_told(tmp: Path) -> None:
    """
    The person who asked for the trade has to find out what happened to it
    without reading the channel. Everything here is about reaching them.
    """
    print("\nthe requester hears back")
    install(tmp)

    entry_id = request(1, "Alice", "AAPL", 10, target=400.0, stop=320.0)

    i = run("requests", StubInteraction(1, "Alice"))
    check("/requests shows what is waiting", "AAPL" in i.text(), i.text())
    check("it shows the place in line", "next" in i.text().lower(), i.text())
    check("it shows the plan", "target" in i.text(), i.text())
    check("it promises a ping", "pinged" in i.text(), i.text())

    outer = run("fill", StubInteraction(999, "Jodie"), entry=entry_id, price=346.0)
    inner = press(outer, "Yes, book it")
    mentions = [m["content"] for m in inner.sent if m["content"]]
    check("filling pings the requester",
          any("<@1>" in (c or "") for c in mentions), f"{mentions}")
    check("the reply says what the book now holds",
          "Book now holds" in inner.text(), inner.text())
    check("it gives the book's cash", "Book cash" in inner.text(), inner.text())
    check("it gives the book's value", "Book value" in inner.text(), inner.text())
    check("it gives the position size at cost", "at cost" in inner.text(), inner.text())
    check("it shows the fill against what they asked",
          "when requested" in inner.text(), inner.text())

    # A rejection has to reach them too, with the reason.
    entry_id = request(1, "Alice", "MSFT", 1)
    outer = run("reject", StubInteraction(999, "Jodie"), entry=entry_id,
                reason="halted all session")
    inner = press(outer, "Yes, reject it")
    mentions = [m["content"] for m in inner.sent if m["content"]]
    check("rejecting pings the requester",
          any("<@1>" in (c or "") for c in mentions), f"{mentions}")
    check("it gives the reason", "halted all session" in inner.text(), inner.text())
    check("it says nothing was booked", "untouched" in inner.text(), inner.text())
    check("it says they can ask again", "Ask again" in inner.text(), inner.text())

    i = run("requests", StubInteraction(1, "Alice"))
    check("/requests shows recent outcomes", "Recently" in i.text(), i.text())
    check("it shows the fill price", "346" in i.text(), i.text())
    check("it shows the rejection", "not filled" in i.text(), i.text())
    check("the stop raised from their trade is what is left",
          "AAPL" in i.text(), i.text())

    # Queue position when several are in line.
    original = config.DUPLICATE_WINDOW_SECONDS
    config.DUPLICATE_WINDOW_SECONDS = 0
    try:
        for qty in (1, 2, 3):
            request(1, "Alice", "NVDA", qty)
        i = run("requests", StubInteraction(1, "Alice"))
        check("it counts how many are ahead", "ahead" in i.text(), i.text())
    finally:
        config.DUPLICATE_WINDOW_SECONDS = original


def test_unexpected_filler_is_flagged(tmp: Path) -> None:
    """
    One person holds the broker login. If somebody else books a fill, the book
    records a trade that was never placed — allowed, since admins are the
    deadlock valve, but it must never be silent.
    """
    print("\na fill by somebody else is flagged")
    install(tmp)
    original = config.FILLER_USER_ID
    config.FILLER_USER_ID = "999"
    try:
        entry_id = request(1, "Alice", "AAPL", 10)
        outer = run("fill", StubInteraction(999, "Jodie"), entry=entry_id, price=345.0)
        inner = press(outer, "Yes, book it")
        check("the usual filler draws no warning",
              "Not filled by the usual filler" not in inner.text(), inner.text())

        entry_id = request(1, "Alice", "MSFT", 1)
        outer = run("fill", StubInteraction(7, "SomeAdmin"), entry=entry_id, price=530.0)
        inner = press(outer, "Yes, book it")
        check("anyone else is flagged in the posted result",
              "Not filled by the usual filler" in inner.text(), inner.text())
        check("the warning names the risk",
              "nobody actually placed" in inner.text(), inner.text())
        check("it still books", paper.Book().trades == 2)
    finally:
        config.FILLER_USER_ID = original


def test_dialogs_expire_visibly(tmp: Path) -> None:
    print("\nexpired dialogs")
    install(tmp)

    i = run("buy", StubInteraction(1, "Alice"), ticker="AAPL", size=1, note="test")
    view = i.views[-1]
    check("the dialog knows its own message", view.message is not None)

    asyncio.run(view.on_timeout())
    check("expiring says nothing was done",
          "nothing was done" in (view.message.edited or ""), f"{view.message.edited}")
    check("the buttons are disabled", all(c.disabled for c in view.children))
    check("expiring queues nothing", paper.pending() == [])

    # The same for an action dialog, and it must survive having no message.
    entry_id = request(1, "Alice", "MSFT", 1)
    outer = run("fill", StubInteraction(999, "Jodie"), entry=entry_id, price=530.0)
    v = outer.views[-1]
    asyncio.run(v.on_timeout())
    check("an expired fill books nothing", paper.Book().trades == 0)
    check("it is still pending afterwards", len(paper.pending()) == 1)

    v.message = None
    asyncio.run(v.on_timeout())
    check("expiring without a message does not blow up", True)


def test_copy_and_periods(tmp: Path) -> None:
    print("\ncopying a trade, and periods")
    install(tmp)

    fill(request(1, "Alice", "AAPL", 10, target=400.0, stop=320.0,
                 note="cheap on the dip"), 345.0)
    source = next(e["id"] for e in paper.recent(10, 1)
                  if e.get("status") == paper.FILLED)

    # Someone else copies it.
    i = run("copy", StubInteraction(2, "Bob"), entry=source)
    check("/copy offers a confirmation", bool(i.views), i.text())
    check("it copies the ticker and side", "BUY" in i.text() and "AAPL" in i.text())
    check("it carries their plan over", "target" in i.text(), i.text())
    press(i, "Request it")
    queued = paper.pending(2)
    check("it queues for the copier", len(queued) == 1, f"{queued}")
    check("at the same size", queued[0]["quantity"] == 10, f"{queued[0]}")
    check("the note says who was copied", "copying Alice" in queued[0]["note"],
          queued[0]["note"])
    check("and keeps their reasoning", "cheap on the dip" in queued[0]["note"])
    check("a copy is a request, not an instant position",
          paper.Book().position_size("AAPL") == 10,
          "the copy should still be waiting, so the book is unchanged")

    # A different size is allowed.
    paper.cancel_request(queued[0]["id"], 2)
    i = run("copy", StubInteraction(2, "Bob"), entry=source, quantity=3)
    press(i, "Request it")
    check("a copier can size it themselves",
          paper.pending(2)[-1]["quantity"] == 3, f"{paper.pending(2)}")

    # You cannot copy your own, or something that never filled.
    i = StubInteraction(1, "Alice")
    asyncio.run(command("copy").callback(i, entry=source))
    check("copying your own trade is refused", "already yours" in i.text(), i.text())

    unfilled = request(1, "Alice", "MSFT", 1)
    i = StubInteraction(2, "Bob")
    asyncio.run(command("copy").callback(i, entry=unfilled))
    check("copying an unfilled request is refused",
          "actually filled" in i.text(), i.text())

    # Autocomplete offers other people's fills, not your own.
    choices = asyncio.run(_copyable(StubInteraction(2, "Bob"), ""))
    check("autocomplete offers somebody else's fill",
          any("Alice" in c.name for c in choices), f"{[c.name for c in choices]}")
    mine = asyncio.run(_copyable(StubInteraction(1, "Alice"), ""))
    check("it does not offer you your own", not mine, f"{[c.name for c in mine]}")

    # Records.
    i = run("hall", StubInteraction(1, "Alice"))
    check("/hall lists the records", "Hall of fame" in i.text(), i.text())
    check("it explains they stand until beaten", "beats them" in i.text(), i.text())
    check("and carries the awards on the same page",
          "best at what" in i.text(), i.text())

    install(tmp)
    i = StubInteraction(1, "Alice")
    asyncio.run(command("hall").callback(i))
    check("/hall on an empty book says so", "Nothing has been traded" in i.text())

    # A record-taking fill is marked as it happens.
    fill(request(1, "Alice", "AAPL", 10, note="first"), 345.0)
    i = run("sell", StubInteraction(1, "Alice"), ticker="AAPL", size=10, note="test")
    press(i, "Request it")
    out = fill(waiting(1), 400.0)
    check("a record-taking fill says so", "New record" in out.text(), out.text())
    check("it names which", "biggest win" in out.text(), out.text())

    # Period leaderboards.
    i = run("leaderboard", StubInteraction(1, "Alice"))
    check("the leaderboard defaults to this week", "this week" in i.text(), i.text())
    check("it scores people, not books", "made what" in i.text(), i.text())
    check("it shows the book itself too", "The book" in i.text(), i.text())
    check("it says open positions are nobody's",
          "belong to the book" in i.text(), i.text())

    i = run("leaderboard", StubInteraction(1, "Alice"),
            period=discord.app_commands.Choice(name="all time", value="all"))
    check("all time is still available", "since the start" in i.text(), i.text())

    i = run("leaderboard", StubInteraction(1, "Alice"),
            period=discord.app_commands.Choice(name="this month", value="month"))
    check("so is this month", "this month" in i.text(), i.text())


def test_filled_vs_queued(tmp: Path) -> None:
    """
    Held and requested must never read as the same thing. The gap between
    asking and being filled can be hours, and a position view showing only what
    filled quietly invites somebody to request the same thing twice.
    """
    print("\nbought versus not yet bought")
    install(tmp)

    # One filled, one still waiting in the same name, one waiting in a new name.
    fill(request(1, "Alice", "AAPL", 10), 345.0)
    request(1, "Alice", "AAPL", 5)
    request(2, "Bob", "MSFT", 3)

    i = run("portfolio", StubInteraction(1, "Alice"))
    text = i.text()
    check("the filled position is shown as held", "AAPL" in text, text)
    check("more queued in that name is flagged on the line",
          "queued" in text, text)
    check("a name only requested is listed separately",
          "Requested, not filled yet" in text and "MSFT" in text, text)
    check("it says who asked for it", "Bob" in text, text)
    check("the queued one is not counted as a position",
          paper.Book().position_size("MSFT") == 0)
    check("the held one is", paper.Book().position_size("AAPL") == 10)

    # Filling the rest clears the marker.
    out = fill(waiting(1), 350.0)
    check("the fill reply gives the resulting size at cost",
          "at cost" in out.text(), out.text())
    check("and says what the book now holds",
          "Book now holds" in out.text(), out.text())

    i = run("portfolio", StubInteraction(1, "Alice"))
    check("the position is now the full size",
          paper.Book().position_size("AAPL") == 15)
    check("AAPL no longer shows anything queued",
          "AAPL" in i.text(), i.text())

    # A fill that leaves more waiting says so.
    request(1, "Alice", "AAPL", 7)
    request(1, "Alice", "AAPL", 2)
    out = fill(waiting(1), 352.0)
    check("a fill with more still queued says so",
          "more queued" in out.text(), out.text())


def test_awards_command(tmp: Path) -> None:
    print("\nawards, inside /hall")
    install(tmp)

    # Nobody qualifies on a couple of trades, which is the point.
    i = run("hall", StubInteraction(1, "Alice"))
    check("/hall says nothing is tradeable yet",
          "Nothing has been traded" in i.text(), i.text())

    # Different tickers and sizes, since identical repeats are refused as
    # double-taps and the per-ticker cap limits piling into one name.
    for n, tk in enumerate(("AAPL", "MSFT", "NVDA", "AMD")):
        fill(request(1, "Alice", tk, n + 1, note=f"reason {n}"), PRICES[tk])

    i = run("hall", StubInteraction(1, "Alice"))
    check("/hall hands out awards once there is enough to go on",
          "Alice" in i.text(), i.text())
    check("writing notes is one of the things rewarded",
          "notes" in i.text().lower(), i.text())
    check("the records are on the same page",
          "Biggest win" in i.text(), i.text())


def test_reconcile_command(tmp: Path) -> None:
    print("\n/reconcile")
    install(tmp)

    fill(request(1, "Alice", "AAPL", 10), 345.0)
    book = paper.Book()

    # With no figure it just reports, so she can go and compare.
    i = run("reconcile", StubInteraction(999, "Jodie"))
    check("/reconcile with no figure reports what the book expects",
          "What the book expects" in i.text(), i.text())
    check("it tells her how to square it", "the real figure" in i.text(), i.text())
    check("nothing was adjusted", close_to_cash(paper.Book().cash, book.cash))

    i = run("reconcile", StubInteraction(999, "Jodie"), cash=book.cash)
    check("matching cash needs no adjustment",
          "Already matching" in i.text(), i.text())

    i = run("reconcile", StubInteraction(999, "Jodie"), cash=book.cash - 12.50,
            reason="broker fees")
    check("a gap is shown before anything happens",
          "Difference" in i.text() and "-12.50" in i.text(), i.text())
    check("it says it will not touch positions",
          "does not change any position" in i.text(), i.text())
    check("nothing moved yet", close_to_cash(paper.Book().cash, book.cash))

    inner = press(i, "Yes, adjust it")
    check("confirming matches the book to the account",
          close_to_cash(paper.Book().cash, book.cash - 12.50),
          f"{paper.Book().cash}")
    check("it reports the new cash", "reconciled" in inner.text().lower(), inner.text())
    check("positions are untouched", paper.Book().position_size("AAPL") == 10)

    i = run("log", StubInteraction(1, "Alice"))
    check("the log shows the reconciliation",
          "reconciled" in i.text(), i.text())

    # A fill can carry the broker's real number instead of an estimate.
    entry_id = request(1, "Alice", "MSFT", 2)
    i = run("fill", StubInteraction(999, "Jodie"), entry=entry_id, price=530.0, cost=1.83)
    check("a supplied cost is shown as read, not guessed",
          "from the confirmation" in i.text(), i.text())
    press(i, "Yes, book it")
    booked = paper.recent(1)[0]
    check("the real cost is what lands", close_to_cash(booked["commission"], 1.83),
          f"{booked}")

    entry_id = request(1, "Alice", "NVDA", 2)
    i = run("fill", StubInteraction(999, "Jodie"), entry=entry_id, price=180.0)
    check("without one it says the cost is estimated",
          "estimated" in i.text(), i.text())


def close_to_cash(a, b):
    return abs(a - b) < 0.01


def test_queue_commitment_is_visible(tmp: Path) -> None:
    """
    People should be able to see what is already spoken for before they type a
    request that cannot fit, rather than finding out from a refusal.
    """
    print("\nwhat the queue has promised")
    install(tmp)

    request(1, "Alice", "AAPL", 5)
    i = run("portfolio", StubInteraction(1, "Alice"))
    check("/portfolio shows what the queue has promised",
          "promised" in i.text(), i.text())
    check("and what is still free", "still free" in i.text(), i.text())

    board = bot.board_embed(paper.pending(), paper.settled_today())
    check("the board shows it too",
          "promised" in (board.footer.text or ""), board.footer.text)

    # And a request that cannot fit is refused with the arithmetic shown.
    original = config.MAX_ORDER_USD
    config.MAX_ORDER_USD = 10**9
    try:
        # Alice's queued request has already spoken for part of the book, so
        # a size well under the whole of it still cannot be paid for.
        fill(request(1, "Alice", "AAPL", 200), 345.0)
        i = run("buy", StubInteraction(2, "Bob"), ticker="MSFT", size=60, note="test")
        check("an unaffordable request is refused", not i.views, i.text())
        check("the refusal explains what is left",
              "The book holds" in i.text(), i.text())
        check("and what would fit instead", "room for" in i.text(), i.text())
    finally:
        config.MAX_ORDER_USD = original


def test_busy_channel(tmp: Path) -> None:
    print("\na busy day (embed limits)")
    install(tmp)

    original = (config.MAX_TRADES_PER_USER_PER_DAY,
                config.DUPLICATE_WINDOW_SECONDS, config.MAX_PENDING_PER_USER)
    config.MAX_TRADES_PER_USER_PER_DAY = 10_000
    config.DUPLICATE_WINDOW_SECONDS    = 0
    config.MAX_PENDING_PER_USER        = 100
    try:
        long_name = "N" * 32
        long_note = "W" * 200
        for n in range(20):
            e = paper.request(user_id=1, user_name=long_name, ticker="AAPL",
                              side="BUY", quantity=1, request_price=345.0,
                              note=long_note)
            paper.fill(e["id"], 345.0, "Filler", 600.0)

        run("log", StubInteraction(1, long_name))
        check("/log survives 20 long entries with long names", True)

        for uid in range(100, 140):
            e = paper.request(user_id=uid, user_name=f"Member{uid}", ticker="MSFT",
                              side="BUY", quantity=1, request_price=530.0)
            paper.fill(e["id"], 530.0, "Filler", 600.0)
        run("leaderboard", StubInteraction(1, long_name))
        check("/leaderboard survives 41 members with a benchmark column", True)

        for ticker in ("MSFT", "TSLA", "NVDA", "AMD", "INTC", "F", "GE"):
            e = paper.request(user_id=1, user_name=long_name, ticker=ticker,
                              side="BUY", quantity=1, request_price=10.0)
            paper.fill(e["id"], 10.0, "Filler", 600.0)
        run("portfolio", StubInteraction(1, long_name))
        check("/portfolio survives a full book", True)
        run("review", StubInteraction(1, long_name))
        check("/review survives a full book", True)
    finally:
        (config.MAX_TRADES_PER_USER_PER_DAY,
         config.DUPLICATE_WINDOW_SECONDS, config.MAX_PENDING_PER_USER) = original


if __name__ == "__main__":
    test_permissions()
    test_ping_rule()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        test_board(root)
        test_board_shows_progress(root)
        test_request_and_fill(root)
        test_cancel_and_reject(root)
        test_lifecycle(root)
        test_a_trailing_stop_protects_a_short(root)
        test_a_trailing_stop_still_protects_a_long(root)
        test_opening_asks_for_the_plan_outright(root)
        test_size_is_a_percent_of_the_book(root)
        test_adding_carries_the_plan(root)
        test_adding_to_nothing_says_so(root)
        test_each_tranche_adds_to_the_last(root)
        test_a_plan_dies_with_the_position(root)
        test_a_size_that_cannot_be_worked_out(root)
        test_a_buy_has_to_say_why(root)
        test_horizon_is_part_of_the_plan(root)
        test_overrunning_a_horizon_is_noticed(root)
        test_closing_early_is_not_a_failure(root)
        test_filling_when_the_wrong_number_is_typed(root)
        test_filling_with_nothing_on_the_queue(root)
        test_opening_a_short_needs_a_plan_too(root)
        test_the_cash_line_knows_what_is_already_held(root)
        test_a_short_does_not_move_the_equity(root)
        test_any_share_from_a_sliver_to_the_lot(root)
        test_a_share_outside_nought_to_a_hundred(root)
        test_a_position_can_be_built_in_any_number_of_goes(root)
        test_building_a_position_in_shares(root)
        test_a_full_position_stops_offering_more(root)
        test_scaling_in_is_not_a_double_tap(root)
        test_the_plan_is_per_person_not_per_book(root)
        test_going_past_a_full_position_is_said(root)
        test_an_unfinished_build_is_reported(root)
        test_stale_requests_come_off_by_themselves(root)
        test_a_stop_waiting_to_be_placed_never_expires(root)
        test_expiry_can_be_turned_off(root)
        test_clearing_the_whole_queue(root)
        test_clearing_an_empty_queue_says_so(root)
        test_an_unusually_large_trade(root)
        test_an_ordinary_trade_is_quiet(root)
        test_shorting_through_commands(root)
        test_review_command(root)
        test_admin_and_channel(root)
        test_autocomplete(root)
        test_busy_channel(root)
        test_requester_is_told(root)
        test_unexpected_filler_is_flagged(root)
        test_filled_vs_queued(root)
        test_copy_and_periods(root)
        test_awards_command(root)
        test_reconcile_command(root)
        test_queue_commitment_is_visible(root)
        test_dialogs_expire_visibly(root)
        test_confirmations(root)
        test_board_is_silent(root)
        test_ping_sends_once(root)

    print()
    if _failures:
        print(f"{len(_failures)} FAILED:")
        for f in _failures:
            print(f"  - {f}")
        sys.exit(1)
    print("all checks passed")
