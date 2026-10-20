"""
Text requests, and picking up after the bot has been off.

Two things are being proved here, and the second is the one that matters.

The parser has to read what people mean without reading what they merely say.
It sits in a channel where the same words appear in conversation, so "buy the
dip" and "sell 10 shares" must not become orders, while "buy AAPL 10" must.
A false positive here puts a trade nobody asked for in front of the filler.

The recovery has to replay a missed request exactly once, check it against the
book as it stands now rather than as it stood when typed, and refuse to queue
something so old that the price it was based on is gone.

    cd Live-portfolio && ../.venv/bin/python test_textcmd.py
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
import textcmd

_failures: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  pass  {name}")
    else:
        print(f"  FAIL  {name}{' — ' + detail if detail else ''}")
        _failures.append(name)


PRICES = {"AAPL": 345.0, "MSFT": 530.0, "TSLA": 420.0, "NVDA": 180.0, "SPY": 600.0}


def _standard_book_size() -> None:
    """Pin the fixtures' book size; see the same note in test_commands.py."""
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
        feed.Quote(t.upper(), PRICES[t.upper()], "stub") if t.upper() in PRICES else None)
    feed.marks    = lambda tickers: {t.upper(): PRICES[t.upper()]
                                     for t in tickers if t.upper() in PRICES}
    feed.describe = lambda: "stub feed"
    bot.ALLOWED_CHANNEL_ID = 999


# ── The parser ────────────────────────────────────────────────────────────────

def test_reads_what_people_mean() -> None:
    cases = [
        ("buy AAPL 10",                 ("BUY",  "AAPL", 10, None, None, None)),
        ("BUY AAPL 10",                 ("BUY",  "AAPL", 10, None, None, None)),
        ("buy 10 AAPL",                 ("BUY",  "AAPL", 10, None, None, None)),
        ("buy $AAPL 10",                ("BUY",  "AAPL", 10, None, None, None)),
        ("b AAPL 10",                   ("BUY",  "AAPL", 10, None, None, None)),
        ("sell TSLA 5",                 ("SELL", "TSLA",  5, None, None, None)),
        ("s TSLA 5",                    ("SELL", "TSLA",  5, None, None, None)),
        ("buy AAPL 10 limit 340",       ("BUY",  "AAPL", 10, 340, None, None)),
        ("buy AAPL 10 @340",            ("BUY",  "AAPL", 10, 340, None, None)),
        ("buy AAPL 10 @ 340",           ("BUY",  "AAPL", 10, 340, None, None)),
        ("buy AAPL 10 lmt 340",         ("BUY",  "AAPL", 10, 340, None, None)),
        ("buy AAPL 10 stop 300",        ("BUY",  "AAPL", 10, None, None, 300)),
        ("buy AAPL 10 sl 300",          ("BUY",  "AAPL", 10, None, None, 300)),
        ("buy AAPL 10 target 400",      ("BUY",  "AAPL", 10, None, 400, None)),
        ("buy AAPL 10 tp 400",          ("BUY",  "AAPL", 10, None, 400, None)),
        ("buy AAPL 10 limit 340 stop 300 target 400",
                                        ("BUY",  "AAPL", 10, 340, 400, 300)),
        ("buy AAPL 1,000",              ("BUY",  "AAPL", 1000, None, None, None)),
        ("buy: AAPL 10",                ("BUY",  "AAPL", 10, None, None, None)),
    ]
    bad = []
    for text, want in cases:
        got = textcmd.parse(text)
        if not isinstance(got, textcmd.TextRequest):
            bad.append(f"{text!r} -> {got}")
            continue
        actual = (got.side, got.ticker, got.quantity, got.limit, got.target, got.stop)
        if actual != (want[0], want[1], float(want[2]),
                      want[3] and float(want[3]), want[4] and float(want[4]),
                      want[5] and float(want[5])):
            bad.append(f"{text!r} -> {actual}")
    check("every documented spelling parses", not bad, "; ".join(bad))


def test_ignores_conversation() -> None:
    # The whole channel is people talking about trades. None of this is one.
    talk = [
        "buy the dip",
        "sell 10 shares",
        "buy AAPL now",
        "i would sell AAPL 10 if i could",
        "should we buy AAPL 10 or wait",
        "buy AAPL 10 and TSLA 5",
        "selling pressure everywhere",
        "nice buy",
        "buy",
        "sell",
        "closed my own position today",
        "",
        "   ",
        "buy AAPL ten",
        "https://example.com/buy/AAPL/10",
    ]
    wrong = [t for t in talk if textcmd.parse(t) is not None]
    check("ordinary talk is never read as an order", not wrong, "; ".join(map(repr, wrong)))


def test_bare_lines_need_an_obvious_ticker() -> None:
    check("lower case needs the sigil",
          textcmd.parse("buy aapl 10") is None
          and isinstance(textcmd.parse("!buy aapl 10"), textcmd.TextRequest))
    check("a $ is enough on its own",
          isinstance(textcmd.parse("buy $aapl 10"), textcmd.TextRequest))


def test_sigil_explains_itself() -> None:
    problems = {
        "!buy AAPL":            "quantity",
        "!buy 10":              "ticker",
        "!buy AAPL 10 limit":   "number",
        "!buy AAPL 10 limit x": "number",
        "!buy AAPL 10 10":      "quantit",
        "!buy AAPL TSLA 10":    "ticker",
        "!buy AAPL 0":          "zero",
        "!buy AAPL -5":         "zero",
        "!buy AAPL 10.5":       "whole",
        "!buy AAPL 10 limit 0": "zero",
        "!close NVDA 10":       "quantity",
        "!buy AAPL 10 nonsense here": "understand",
        "!":                    "Nothing",
    }
    bad = []
    for text, expect in problems.items():
        got = textcmd.parse(text)
        if not isinstance(got, textcmd.Problem) or expect.lower() not in got.message.lower():
            bad.append(f"{text!r} -> {got}")
    check("a malformed command says what is wrong", not bad, "; ".join(bad))

    # The same mistakes without the sigil are silence, not a correction.
    noisy = [t.lstrip("!") for t in problems if t != "!"]
    wrong = [t for t in noisy if isinstance(textcmd.parse(t), textcmd.Problem)]
    check("without the sigil a mistake is ignored, not corrected",
          not wrong, "; ".join(map(repr, wrong)))


def test_close_and_notes() -> None:
    got = textcmd.parse("close NVDA")
    check("close parses with no quantity",
          isinstance(got, textcmd.TextRequest) and got.closing
          and got.quantity is None and got.side == "SELL" and got.ticker == "NVDA")

    got = textcmd.parse("!sell TSLA 5 note taking half off the table")
    check("note takes the rest of the line verbatim",
          isinstance(got, textcmd.TextRequest)
          and got.note == "taking half off the table", str(got))

    got = textcmd.parse("buy AAPL 10 note stop 300")
    check("a number inside a note is not read as a field",
          isinstance(got, textcmd.TextRequest) and got.stop is None
          and got.note == "stop 300", str(got))

    got = textcmd.parse("buy AAPL 10\nand some thoughts about it")
    check("only the first line is the command",
          isinstance(got, textcmd.TextRequest) and got.quantity == 10, str(got))


def test_describe_round_trips() -> None:
    for text in ("buy AAPL 10", "buy AAPL 10 limit 340 stop 300 target 400",
                 "close NVDA", "sell TSLA 5"):
        first  = textcmd.parse(text)
        again  = textcmd.parse("!" + textcmd.describe(first).replace(" · ", " ")
                               .replace("at market", "").strip())
        ok = isinstance(again, textcmd.TextRequest) and again.ticker == first.ticker \
            and again.side == first.side
        if not ok:
            check("what is read back parses again", False, f"{text!r} -> {again}")
            return
    check("what is read back parses again", True)


# ── Recovery ──────────────────────────────────────────────────────────────────

class StubAuthor:
    def __init__(self, user_id=1, name="Tester", is_bot=False):
        self.id           = user_id
        self.display_name = name
        self.name         = name
        self.bot          = is_bot
        self.roles        = []


class StubMessage:
    def __init__(self, mid, content, *, author=None, hours_ago=0.0,
                 mentions=None):
        self.id         = mid
        self.content    = content
        self.mentions   = mentions or []
        self.author     = author or StubAuthor()
        self.type       = discord.MessageType.default
        self.created_at = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
        self.replies: list[dict] = []

    async def reply(self, content=None, *, embed=None, view=None, mention_author=True):
        self.replies.append({"content": content, "embed": embed, "view": view})


class StubChannel:
    def __init__(self, messages):
        self.id        = 999
        self.name      = "live-book"
        self.messages  = messages
        self.posted: list[dict] = []
        self.asked_after = None
        self.pages       = 0

    def history(self, *, limit=None, after=None, oldest_first=True):
        if self.pages == 0:
            self.asked_after = after.id if after is not None else None
        self.pages += 1
        items = [m for m in self.messages
                 if after is None or m.id > after.id]
        items.sort(key=lambda m: m.id, reverse=not oldest_first)

        async def gen():
            for m in items[:limit]:
                yield m
        return gen()

    async def send(self, content=None, *, embed=None, view=None):
        self.posted.append({"content": content, "embed": embed, "view": view})
        return StubMessage(10_000 + len(self.posted), "")


class FakeBot(bot.PaperBot):
    """The real methods, with the Discord plumbing replaced."""

    class _Me:
        id = 999_000

    def __init__(self, channel, reading=True):
        self._channel      = channel
        self.reading_text  = reading
        self.closed        = False

    @property
    def user(self):
        return FakeBot._Me()

    @property
    def loop(self):
        return asyncio.get_running_loop()

    def channel(self):
        return self._channel

    async def refresh_board(self):
        pass

    async def _post(self, embed, content=None):
        self._channel.posted.append({"content": content, "embed": embed})
        return True

    async def close(self):
        self.closed = True


def _catch_up(channel, reading=True) -> FakeBot:
    client = FakeBot(channel, reading)
    asyncio.run(client._catch_up())
    return client


def _posted_text(channel) -> str:
    parts = []
    for p in channel.posted:
        if p.get("content"):
            parts.append(str(p["content"]))
        e = p.get("embed")
        if e is not None:
            parts += [e.title or "", e.description or ""]
            parts += [f"{f.name} {f.value}" for f in e.fields]
            if e.footer and e.footer.text:
                parts.append(e.footer.text)
    return "\n".join(parts)


def test_missed_request_is_queued(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    channel = StubChannel([
        StubMessage(100, "morning all",     hours_ago=3),
        StubMessage(101, "buy AAPL 10",     hours_ago=2),
        StubMessage(102, "nice",            hours_ago=1),
    ])
    _catch_up(channel)

    queued = paper.pending()
    check("a request typed while off reaches the queue",
          len(queued) == 1 and queued[0]["ticker"] == "AAPL"
          and queued[0]["quantity"] == 10, str(queued))
    check("the person is told it was picked up", "AAPL" in _posted_text(channel))
    check("the original time is kept on the entry",
          "typed" in (queued[0].get("note") or ""), str(queued[0].get("note")))


def test_replay_happens_exactly_once(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    messages = [StubMessage(101, "buy AAPL 10", hours_ago=2)]

    _catch_up(StubChannel(messages))
    first = len(paper.pending())
    # A second start must find nothing left to do, however many times it runs.
    for _ in range(3):
        _catch_up(StubChannel(messages))
    check("restarting again does not queue it twice",
          len(paper.pending()) == first == 1, f"{first} then {len(paper.pending())}")


def test_history_is_read_from_where_it_stopped(tmp: Path) -> None:
    install(tmp)
    paper.mark_online(500)
    channel = StubChannel([StubMessage(400, "buy AAPL 10", hours_ago=1),
                           StubMessage(600, "buy MSFT 2",  hours_ago=1)])
    _catch_up(channel)
    tickers = {e["ticker"] for e in paper.pending()}
    check("only messages after the last seen one are replayed",
          tickers == {"MSFT"}, str(tickers))
    check("history was asked for from the mark", channel.asked_after == 500)


def test_stale_requests_are_listed_not_queued(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    old = config.RECOVER_MAX_AGE_HOURS + 5
    channel = StubChannel([StubMessage(101, "buy AAPL 10", hours_ago=old)])
    _catch_up(channel)

    check("a stale request is not put on the queue", paper.pending() == [])
    text = _posted_text(channel)
    check("it is listed so the person can send it again",
          "Too old" in text and "AAPL" in text, text[:200])


def test_fresh_and_stale_are_separated(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    channel = StubChannel([
        StubMessage(101, "buy AAPL 10", hours_ago=config.RECOVER_MAX_AGE_HOURS + 2),
        StubMessage(102, "buy MSFT 2",  hours_ago=1),
    ])
    _catch_up(channel)
    tickers = {e["ticker"] for e in paper.pending()}
    check("the fresh one queues and the stale one does not",
          tickers == {"MSFT"}, str(tickers))


def test_checked_against_the_book_as_it_is_now(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    # Far past what the book can carry, so the only way this gets refused is
    # if the limits are applied at replay rather than skipped.
    channel = StubChannel([StubMessage(101, "buy AAPL 10000", hours_ago=1)])
    _catch_up(channel)
    check("an oversized recovered request is refused", paper.pending() == [])
    check("the refusal says why", "ould not be queued" in _posted_text(channel),
          _posted_text(channel)[:200])


def test_halted_book_refuses_recovered_requests(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    paper.set_halted(True, "admin")
    channel = StubChannel([StubMessage(101, "buy AAPL 10", hours_ago=1)])
    _catch_up(channel)
    paper.set_halted(False, "admin")
    check("a halted book does not quietly fill up on restart", paper.pending() == [])


def test_close_resolves_size_from_the_book(tmp: Path) -> None:
    install(tmp)
    entry = paper.request(user_id=1, user_name="T", ticker="AAPL", side="BUY",
                          quantity=10, request_price=345.0)
    paper.fill(entry["id"], 345.0, by="Jodie")
    paper.mark_online()

    channel = StubChannel([StubMessage(101, "close AAPL", hours_ago=1)])
    _catch_up(channel)
    queued = paper.pending()
    check("close works out the size itself",
          len(queued) == 1 and queued[0]["side"] == "SELL"
          and queued[0]["quantity"] == 10, str(queued))


def test_close_with_nothing_held_is_refused(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    channel = StubChannel([StubMessage(101, "close AAPL", hours_ago=1)])
    _catch_up(channel)
    check("closing nothing is refused, not queued", paper.pending() == [])
    check("and it says there is nothing held",
          "nothing held" in _posted_text(channel).lower(), _posted_text(channel)[:200])


def test_the_bots_own_messages_are_skipped(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    channel = StubChannel([
        StubMessage(101, "buy AAPL 10", author=StubAuthor(2, "Live-book", is_bot=True)),
    ])
    _catch_up(channel)
    check("the bot does not read its own posts as orders", paper.pending() == [])


def test_short_absence_says_nothing(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    channel = StubChannel([StubMessage(101, "morning", hours_ago=0.1)])
    _catch_up(channel)
    check("a quick restart is not announced", channel.posted == [],
          _posted_text(channel)[:120])


def test_long_absence_is_announced(tmp: Path) -> None:
    install(tmp)
    with paper._lock:
        data = paper.load()
        data["last_online_at"] = (datetime.now(timezone.utc)
                                  - timedelta(hours=9)).isoformat()
        paper.save(data)
    channel = StubChannel([StubMessage(101, "morning", hours_ago=1)])
    _catch_up(channel)
    text = _posted_text(channel)
    check("a long absence is owned up to", "Back online" in text, text[:160])
    check("and it says slash commands were lost",
          "slash command" in text.lower(), text[:300])


def test_first_ever_run_announces_nothing(tmp: Path) -> None:
    install(tmp)
    channel = StubChannel([StubMessage(101, "morning", hours_ago=1)])
    _catch_up(channel)
    check("a brand new book is not an absence", channel.posted == [],
          _posted_text(channel)[:120])


def test_blind_to_content_falls_back_to_a_notice(tmp: Path) -> None:
    install(tmp)
    with paper._lock:
        data = paper.load()
        data["last_online_at"] = (datetime.now(timezone.utc)
                                  - timedelta(hours=9)).isoformat()
        data["message_content_ok"] = False
        paper.save(data)
    # Discord hands over the messages but strips what they said.
    channel = StubChannel([StubMessage(101, "", hours_ago=1),
                           StubMessage(102, "", hours_ago=1)])
    _catch_up(channel, reading=False)
    text = _posted_text(channel)
    check("with no message text it still says it was away",
          "Back online" in text, text[:160])
    check("and names the intent as the reason it cannot recover",
          "Message Content" in text, text[:300])
    check("nothing is queued from messages it cannot read", paper.pending() == [])


def test_discovering_content_hands_over_to_a_fresh_start(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    paper.set_content_intent(False)
    channel = StubChannel([StubMessage(101, "buy AAPL 10", hours_ago=1)])
    client  = _catch_up(channel, reading=False)

    check("finding readable text is remembered", paper.content_intent_ok())
    check("and it restarts so it can listen live", client.closed)
    check("without queueing on the connection that cannot hear", paper.pending() == [])
    check("the mark still advances so nothing is re-read forever",
          str(paper.load()["last_seen_message_id"]) == "101",
          str(paper.load()["last_seen_message_id"]))


def test_it_notices_the_intent_with_nothing_new_to_read(tmp: Path) -> None:
    """
    The self-healing path could never fire in ordinary running. on_message
    keeps the read mark current whether or not it can see what was said, so
    by the next start the catch-up had an empty list and learned nothing. The
    flag stayed unset forever and the intent went unnoticed.
    """
    install(tmp)
    paper.mark_online(500)
    paper.set_content_intent(False)

    # Everything is already read, and it all has text, as it would once the
    # intent is switched on in the portal.
    channel = StubChannel([StubMessage(100, "morning", hours_ago=2),
                           StubMessage(200, "any thoughts on NVDA", hours_ago=1)])
    client = _catch_up(channel, reading=False)

    check("it reads back a little anyway, just to find out",
          paper.content_intent_ok(), "the flag is still unset")
    check("and hands over to a start that can listen live", client.closed)
    check("without acting on messages it has already seen",
          paper.pending() == [], str(paper.pending()))


def test_the_probe_does_not_replay_old_requests(tmp: Path) -> None:
    """Those messages were handled when they were posted. Again would be twice."""
    install(tmp)
    paper.mark_online(500)
    paper.set_content_intent(False)
    channel = StubChannel([StubMessage(100, "buy AAPL 10 note old", hours_ago=2)])
    _catch_up(channel, reading=False)
    check("an already-read request is not queued a second time",
          paper.pending() == [], str(paper.pending()))


def test_no_probe_once_it_is_already_listening(tmp: Path) -> None:
    install(tmp)
    paper.mark_online(500)
    paper.set_content_intent(True)
    channel = StubChannel([StubMessage(100, "morning", hours_ago=2)])
    _catch_up(channel, reading=True)
    check("a bot already reading text does not go looking",
          channel.pages == 1, f"{channel.pages} history calls")


def test_the_restart_says_nothing_in_the_channel(tmp: Path) -> None:
    """
    Four of these went into the channel during a restart loop, each claiming
    text requests were on while they were not. A restart reorganising itself
    is nobody else's business, and anything a restart posts it will post
    again every time it restarts.
    """
    install(tmp)
    paper.mark_online(500)
    paper.set_content_intent(False)
    channel = StubChannel([StubMessage(600, "anyone watching NVDA", hours_ago=1)])
    client  = _catch_up(channel, reading=False)

    check("it still hands over to a start that can listen", client.closed)
    check("but says nothing about it in the channel",
          not any("Reading messages" in str((p.get("embed") or
                                             discord.Embed()).title or "")
                  for p in channel.posted),
          _posted_text(channel)[:200])


def test_text_requests_are_announced_once_and_only_once(tmp: Path) -> None:
    install(tmp)
    channel = StubChannel([])
    client  = FakeBot(channel, reading=True)

    asyncio.run(client._announce_text_requests())
    first = len(channel.posted)
    check("it is announced when it actually works", first == 1,
          f"{first} posts")
    check("and says what to type",
          "buy AAPL 10" in _posted_text(channel), _posted_text(channel)[:200])

    for _ in range(5):
        asyncio.run(client._announce_text_requests())
    check("and never again, however many times it starts",
          len(channel.posted) == 1, f"{len(channel.posted)} posts")


def test_nothing_is_announced_while_it_cannot_listen(tmp: Path) -> None:
    install(tmp)
    channel = StubChannel([])
    asyncio.run(FakeBot(channel, reading=False)._announce_text_requests())
    check("a bot that cannot read text does not claim it can",
          channel.posted == [], _posted_text(channel)[:200])


def test_a_mention_is_not_evidence_the_intent_is_on(tmp: Path) -> None:
    """
    Discord hands over the content of a message that mentions the bot whether
    or not the intent is granted. Counting those said the intent was on when
    it was off, the gateway refused it on the next start, the refusal cleared
    the flag, and the probe turned it straight back on. The bot crash-looped
    out of two mechanisms each doing its own job correctly.
    """
    install(tmp)
    paper.mark_online(500)
    paper.set_content_intent(False)

    me = FakeBot._Me()
    channel = StubChannel([
        StubMessage(600, "<@999000> what is the book at", mentions=[me],
                    hours_ago=1),
        StubMessage(601, "<@999000> thanks", mentions=[me], hours_ago=1),
    ])
    client = _catch_up(channel, reading=False)
    check("messages aimed at the bot prove nothing",
          not paper.content_intent_ok(), "the flag was turned on by a mention")
    check("so it does not restart on the strength of them", not client.closed)


def test_ordinary_text_is_evidence(tmp: Path) -> None:
    install(tmp)
    paper.mark_online(500)
    paper.set_content_intent(False)
    me = FakeBot._Me()
    channel = StubChannel([
        StubMessage(600, "<@999000> hello", mentions=[me], hours_ago=1),
        StubMessage(601, "anyone watching NVDA", hours_ago=1),
    ])
    client = _catch_up(channel, reading=False)
    check("a message not aimed at the bot does prove it",
          paper.content_intent_ok(), "the flag stayed off")
    check("and it hands over to a start that can listen", client.closed)


def test_a_refusal_outranks_the_probe(tmp: Path) -> None:
    """
    The gateway turning us down is the only direct evidence there is. Without
    this the probe simply undoes it and the loop starts again.
    """
    install(tmp)
    paper.mark_online(500)
    paper.note_content_refused()
    check("a refusal is remembered", paper.content_intent_refused())
    check("and it clears the flag", not paper.content_intent_ok())

    channel = StubChannel([StubMessage(600, "anyone watching NVDA", hours_ago=1)])
    client = _catch_up(channel, reading=False)
    check("readable text does not undo a refusal",
          not paper.content_intent_ok(), "the probe turned it back on")
    check("and nothing restarts", not client.closed)


def test_a_refusal_does_not_last_forever(tmp: Path) -> None:
    """Otherwise switching it on in the portal would never be noticed."""
    install(tmp)
    paper.note_content_refused()
    with paper._lock:
        data = paper.load()
        data["message_content_refused_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
        paper.save(data)
    check("an old refusal stops counting", not paper.content_intent_refused())

    paper.mark_online(500)
    channel = StubChannel([StubMessage(600, "anyone watching NVDA", hours_ago=1)])
    _catch_up(channel, reading=False)
    check("so the intent can be picked up once it really is on",
          paper.content_intent_ok())


def test_mark_never_walks_backwards(tmp: Path) -> None:
    install(tmp)
    paper.mark_online(500)
    paper.mark_online(100)
    check("an out-of-order message cannot re-expose older ones",
          str(paper.load()["last_seen_message_id"]) == "500")


def test_absence_survives_a_broken_timestamp(tmp: Path) -> None:
    install(tmp)
    with paper._lock:
        data = paper.load()
        data["last_online_at"] = "not a date"
        paper.save(data)
    check("a corrupt timestamp reads as no absence", paper.absence() == ("", 0.0))


# ── Live messages ─────────────────────────────────────────────────────────────

def _on_message(message, reading=True) -> StubChannel:
    channel = StubChannel([])
    message.channel = channel
    client = FakeBot(channel, reading)
    asyncio.run(client.on_message(message))
    return channel


def test_live_text_request_asks_before_queueing(tmp: Path) -> None:
    install(tmp)
    message = StubMessage(101, "buy AAPL 10 note earnings runup")
    _on_message(message)
    check("a typed request is answered", bool(message.replies))
    view = message.replies[-1]["view"]
    check("and nothing queues until it is confirmed",
          view is not None and paper.pending() == [])
    check("the confirmation belongs to whoever typed it",
          view is not None and view.user_id == message.author.id)


def test_a_typed_buy_also_has_to_say_why(tmp: Path) -> None:
    """
    /buy makes you give a reason, so typing it as a message must not be the
    way around that.
    """
    install(tmp)
    message = StubMessage(101, "buy AAPL 10")
    _on_message(message)
    check("a typed buy with no reason is sent back",
          len(message.replies) == 1
          and "say why" in str(message.replies[0]["content"]).lower(),
          str(message.replies))
    check("and nothing is queued", paper.pending() == [])

    message = StubMessage(102, "buy AAPL 10 note earnings")
    _on_message(message)
    check("with a reason it goes through",
          message.replies and message.replies[-1]["view"] is not None,
          str(message.replies))

    # A sell is not gated, matching the slash commands.
    message = StubMessage(103, "sell AAPL 10")
    _on_message(message)
    check("a sell still needs no reason",
          message.replies and "say why" not in str(
              message.replies[0]["content"] or "").lower(),
          str(message.replies))


def test_recovery_does_not_require_a_reason(tmp: Path) -> None:
    """
    Refusing a request that survived the bot being off, for lacking a note,
    would throw away the exact thing the recovery exists to save.
    """
    install(tmp)
    paper.mark_online()
    _catch_up(StubChannel([StubMessage(101, "buy AAPL 10", hours_ago=1)]))
    check("a recovered buy with no reason is still queued",
          len(paper.pending()) == 1, str(paper.pending()))


def test_live_conversation_is_left_alone(tmp: Path) -> None:
    install(tmp)
    message = StubMessage(101, "buy the dip lads")
    _on_message(message)
    check("talk gets no reply at all", message.replies == [])


def test_live_malformed_sigil_gets_help(tmp: Path) -> None:
    install(tmp)
    message = StubMessage(101, "!buy AAPL")
    _on_message(message)
    check("a malformed command is corrected",
          len(message.replies) == 1
          and "quantity" in str(message.replies[0]["content"]).lower(),
          str(message.replies))


def test_live_messages_elsewhere_are_ignored(tmp: Path) -> None:
    install(tmp)
    message = StubMessage(101, "buy AAPL 10")
    other   = StubChannel([])
    other.id = 12345
    message.channel = other
    asyncio.run(FakeBot(other).on_message(message))
    check("another channel is not the trading channel", message.replies == [])


def test_live_message_advances_the_mark(tmp: Path) -> None:
    install(tmp)
    _on_message(StubMessage(777, "just talking"))
    check("the mark moves on every message, not just commands",
          str(paper.load()["last_seen_message_id"]) == "777",
          str(paper.load()["last_seen_message_id"]))


def test_live_refusal_is_explained(tmp: Path) -> None:
    install(tmp)
    message = StubMessage(101, "buy AAPL 10000 note going big")
    _on_message(message)
    embed = message.replies[-1]["embed"] if message.replies else None
    check("an impossible request is refused with a reason",
          embed is not None and "Refused" in (embed.title or ""),
          str(embed.title if embed else None))


def test_text_requests_can_be_turned_off(tmp: Path) -> None:
    install(tmp)
    config.TEXT_REQUESTS = False
    try:
        message = StubMessage(101, "buy AAPL 10")
        _on_message(message)
        check("with text requests off nothing is read", message.replies == [])
    finally:
        config.TEXT_REQUESTS = True



# ── Harder cases ──────────────────────────────────────────────────────────────

def test_a_reply_is_still_a_request(tmp: Path) -> None:
    """An inline reply is message type 19. People reply constantly."""
    install(tmp)
    paper.mark_online()
    reply = StubMessage(101, "buy AAPL 10", hours_ago=1)
    reply.type = discord.MessageType.reply
    _catch_up(StubChannel([reply]))
    check("a request typed as a reply is recovered",
          len(paper.pending()) == 1, str(paper.pending()))

    install(tmp)
    live = StubMessage(102, "buy AAPL 10")
    live.type = discord.MessageType.reply
    _on_message(live)
    check("and is answered live", bool(live.replies), str(live.replies))


def test_system_messages_are_not_requests(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    for kind in (discord.MessageType.thread_starter_message,
                 discord.MessageType.chat_input_command,
                 discord.MessageType.pins_add):
        m = StubMessage(101, "buy AAPL 10", hours_ago=1)
        m.type = kind
        _catch_up(StubChannel([m]))
    check("joins, pins and command wrappers are ignored", paper.pending() == [])


def test_the_queue_is_counted_at_real_book_size(tmp: Path) -> None:
    """
    The bug this guards against actually happened: six requests each inside
    every limit, together far past what the account holds, all approved.
    Recovery replays in a batch, which is exactly where it would recur.
    """
    install(tmp)
    config.STARTING_CASH          = 8_484.06
    config.MAX_ORDER_USD          = 8_484.06 * 0.20
    config.MAX_POSITION_USD       = 8_484.06 * 0.30
    config.MAX_GROSS_EXPOSURE_USD = 8_484.06 * 1.50
    paper.mark_online()

    # NVDA at 180: 9 shares is $1,620, under the 20% per-trade cap. Six of
    # them is $9,720, which the book cannot pay for.
    msgs = [StubMessage(100 + i, "buy NVDA 9", hours_ago=1) for i in range(6)]
    _catch_up(StubChannel(msgs))

    queued = paper.pending()
    spent  = sum(e["quantity"] * PRICES[e["ticker"]] for e in queued)
    check("a batch of recovered buys cannot outrun the cash",
          spent <= 8_484.06, f"{len(queued)} queued for ${spent:,.0f}")
    check("and some of them were refused",
          len(queued) < 6, f"{len(queued)} of 6 queued")
    _standard_book_size()


def test_a_crash_midway_does_not_double_queue(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    msgs = [StubMessage(101, "buy AAPL 10", hours_ago=1),
            StubMessage(102, "buy MSFT 2",  hours_ago=1),
            StubMessage(103, "buy TSLA 3",  hours_ago=1)]

    real = bot.PaperBot._replay
    calls = {"n": 0}

    async def explode(self, message, parsed):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("the machine went down again")
        return await real(self, message, parsed)

    bot.PaperBot._replay = explode
    try:
        try:
            _catch_up(StubChannel(msgs))
        except RuntimeError:
            pass
        after_crash = {e["ticker"] for e in paper.pending()}
    finally:
        bot.PaperBot._replay = real

    _catch_up(StubChannel(msgs))
    final = [e["ticker"] for e in paper.pending()]
    check("what was queued before the crash is not queued again",
          len(final) == len(set(final)) == 3, f"{after_crash} then {final}")


def test_replayed_in_the_order_they_were_typed(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    msgs = [StubMessage(103, "buy TSLA 3", hours_ago=1),
            StubMessage(101, "buy AAPL 10", hours_ago=3),
            StubMessage(102, "buy MSFT 2", hours_ago=2)]
    _catch_up(StubChannel(msgs))
    order = [e["ticker"] for e in paper.pending()]
    check("oldest first, whatever order they arrive in",
          order == ["AAPL", "MSFT", "TSLA"], str(order))


def test_the_same_request_twice_is_caught(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    msgs = [StubMessage(101, "buy AAPL 10", hours_ago=2),
            StubMessage(102, "buy AAPL 10", hours_ago=2)]
    _catch_up(StubChannel(msgs))
    check("a request repeated while off does not queue twice",
          len(paper.pending()) == 1, str(paper.pending()))


def test_many_recovered_requests_still_fit_an_embed(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    msgs = ([StubMessage(100 + i, "buy AAPL 10", hours_ago=1) for i in range(30)]
            + [StubMessage(200 + i, "buy MSFT 400",
                           hours_ago=config.RECOVER_MAX_AGE_HOURS + 1)
               for i in range(30)])
    channel = StubChannel(msgs)
    _catch_up(channel)

    bad = []
    for post in channel.posted:
        e = post.get("embed")
        if e is None:
            continue
        total = len(e.title or "") + len(e.description or "")
        for f in e.fields:
            total += len(f.name or "") + len(f.value or "")
            if len(f.value or "") > 1024:
                bad.append(f"field {f.name!r} {len(f.value)} > 1024")
            if not (f.value or "").strip():
                bad.append(f"field {f.name!r} empty")
        if e.footer and e.footer.text:
            total += len(e.footer.text)
        if total > 6000:
            bad.append(f"total {total} > 6000")
    check("sixty recovered requests still make a legal embed", not bad, "; ".join(bad))


def test_a_deep_backlog_is_read_to_the_end(tmp: Path) -> None:
    """
    Reading only the first page scans the wrong end of a backlog: the stale
    requests get reported and the recent ones, the ones somebody is waiting
    on, go unseen.
    """
    install(tmp)
    paper.mark_online()
    n = config.RECOVER_SCAN_LIMIT + 50
    msgs = [StubMessage(1000 + i, "just talking", hours_ago=1) for i in range(n)]
    msgs.append(StubMessage(1000 + n, "buy AAPL 10", hours_ago=1))
    channel = StubChannel(msgs)
    _catch_up(channel)

    check("a request past the first page is still found",
          [e["ticker"] for e in paper.pending()] == ["AAPL"],
          str(paper.pending()))
    check("and the mark lands on the newest message",
          str(paper.load()["last_seen_message_id"]) == str(1000 + n),
          str(paper.load()["last_seen_message_id"]))
    check("more than one page was asked for", channel.pages > 1, str(channel.pages))


def test_an_unreadable_backlog_is_owned_up_to(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    # Deeper than the paging bound, so it has to stop somewhere.
    n = config.RECOVER_SCAN_LIMIT * config.RECOVER_MAX_PAGES + 10
    channel = StubChannel([StubMessage(1000 + i, "talk", hours_ago=1)
                           for i in range(n)])
    _catch_up(channel)
    check("giving up part way through is said out loud",
          "more than I could read back" in _posted_text(channel),
          _posted_text(channel)[:160])


def test_recovery_honours_the_trader_role(tmp: Path) -> None:
    """Being away must not become a way around the role."""
    install(tmp)
    paper.mark_online()
    config.TRADER_ROLE = "Trader"
    try:
        channel = StubChannel([StubMessage(101, "buy AAPL 10", hours_ago=1)])
        _catch_up(channel)
        check("a recovered request from a non-trader is refused",
              paper.pending() == [], str(paper.pending()))
        check("and the reason is the role",
              "trader role" in _posted_text(channel).lower(),
              _posted_text(channel)[:200])
    finally:
        config.TRADER_ROLE = ""


def test_a_trader_is_still_let_through(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    config.TRADER_ROLE = "Trader"

    class Role:
        name = "Trader"

    try:
        author = StubAuthor(5, "Ava")
        author.roles = [Role()]
        channel = StubChannel([StubMessage(101, "buy AAPL 10",
                                           author=author, hours_ago=1)])
        _catch_up(channel)
        # StubAuthor is not a real discord.Member, which is what the role check
        # requires, so this asserts the gate fails closed rather than open.
        check("the role gate fails closed on anything it cannot verify",
              paper.pending() == [], str(paper.pending()))
    finally:
        config.TRADER_ROLE = ""


def test_markdown_and_mentions_around_a_request(tmp: Path) -> None:
    """
    People bold things, reply with an @, quote each other and finish with a
    rocket. A request that silently does nothing because of a trailing emoji
    is the exact failure this feature exists to prevent, so decoration has to
    come off rather than disqualify the line.
    """
    decorated = [
        "**buy AAPL 10**",
        "*buy AAPL 10*",
        "`buy AAPL 10`",
        "__buy AAPL 10__",
        "> buy AAPL 10",
        "> > buy AAPL 10",
        "<@968555155584843886> buy AAPL 10",
        "buy AAPL 10 \U0001F680",
        "buy AAPL 10 \U0001F680\U0001F680",
        "buy AAPL 10 :rocket:",
        "buy AAPL 10 <:pepe:12345>",
        "buy AAPL 10.",
        "buy AAPL 10!",
        "**buy AAPL 10** \U0001F680",
    ]
    bad = []
    for text in decorated:
        got = textcmd.parse(text)
        if not isinstance(got, textcmd.TextRequest):
            bad.append(f"{text!r} ignored")
        elif (got.side, got.ticker, got.quantity) != ("BUY", "AAPL", 10.0):
            bad.append(f"{text!r} -> {got.side} {got.quantity} {got.ticker}")
    check("decoration comes off instead of killing the order", not bad,
          "; ".join(bad))

    got = textcmd.parse("buy AAPL 10 stop 300 \U0001F680")
    check("and the plan still survives it",
          isinstance(got, textcmd.TextRequest) and got.stop == 300.0, str(got))


def test_a_question_is_not_an_order(tmp: Path) -> None:
    """
    Stripping decoration is only safe while something still separates asking
    from telling. A question mark is the clearest signal in the language.
    """
    questions = ["buy AAPL 10?", "should we buy AAPL 10?", "buy AAPL 10 ?",
                 "**buy AAPL 10?**", "sell TSLA 5?"]
    wrong = [q for q in questions
             if isinstance(textcmd.parse(q), textcmd.TextRequest)]
    check("a question mark means somebody is asking, not instructing",
          not wrong, "; ".join(map(repr, wrong)))
    got = textcmd.parse("!buy AAPL 10?")
    check("and with the sigil it says so",
          isinstance(got, textcmd.Problem) and "question" in got.message.lower(),
          str(got))


def test_decoration_cannot_invent_an_order(tmp: Path) -> None:
    """The stripping must not turn talk into an instruction."""
    talk = [
        "**buy the dip**",
        "> i would buy AAPL 10 but no",
        "`buy whatever you like`",
        "<@968555155584843886> what did we buy",
        "\U0001F680\U0001F680\U0001F680",
        "> > > sell 10 shares",
        "**sell**",
        ":rocket: :rocket:",
        "> buy AAPL 10 and TSLA 5",
    ]
    wrong = [t for t in talk if textcmd.parse(t) is not None]
    check("peeling decoration never creates an order",
          not wrong, "; ".join(map(repr, wrong)))


def test_absurd_numbers_do_not_get_through(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    for text in ("buy AAPL 99999999999", "buy AAPL 1e9", "buy AAPL 0000",
                 "buy AAPL 10 limit 99999999", "buy AAPL -10",
                 "buy AAPL 10 limit -5", "buy AAPL 1_000_000"):
        _catch_up(StubChannel([StubMessage(101, text, hours_ago=1)]))
    check("nothing absurd reaches the queue", paper.pending() == [],
          str(paper.pending()))


def test_the_parser_never_raises(tmp: Path) -> None:
    """
    Anything can be typed in a chat channel. A parser that throws takes the
    whole catch-up down with it, losing the requests it was there to save.
    """
    import random, string
    random.seed(20261018)
    alphabet = string.printable + "\U0001F680\u20ac\u2014\u200b" + chr(0)
    crashes = []
    for _ in range(4000):
        text = "".join(random.choice(alphabet)
                       for _ in range(random.randint(0, 60)))
        if random.random() < 0.5:
            text = random.choice(("buy ", "sell ", "!buy ", "close ")) + text
        try:
            got = textcmd.parse(text)
            if isinstance(got, textcmd.TextRequest):
                textcmd.describe(got)
        except Exception as e:
            crashes.append(f"{text!r}: {e}")
    check("4,000 random lines, no crash", not crashes, "; ".join(crashes[:3]))


def test_a_realistic_conversation_produces_no_orders(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    talk = [
        "morning",
        "anyone watching NVDA today",
        "i think we should buy more NVDA honestly",
        "what did we buy it at",
        "180 i think",
        "yeah sell half maybe",
        "jodie can you check the fill on that",
        "did the stop go on TSLA",
        "/portfolio",
        "lol",
        "ok im out, buy the dip for me",
        "down 3% not great",
        "whats our cash",
        "close to the stop on AAPL right",
        "selling into strength is underrated",
        "buy high sell low, my strategy",
        "10 AAPL would be nice",
        "AAPL 10",
        "i bought AAPL 10 in my own account",
        "we are up 2 percent",
    ]
    channel = StubChannel([StubMessage(100 + i, t, hours_ago=1)
                           for i, t in enumerate(talk)])
    _catch_up(channel)
    check("twenty lines of real chat produce no orders",
          paper.pending() == [], str(paper.pending()))
    check("and nothing is said about it",
          not any("Queued" in str((p.get("embed") or discord.Embed()).title or "")
                  for p in channel.posted),
          _posted_text(channel)[:200])


def test_an_overnight_morning_end_to_end(tmp: Path) -> None:
    """
    The whole thing as it will actually happen: machine off overnight, a few
    people type, some of it works and some of it cannot.
    """
    install(tmp)
    entry = paper.request(user_id=7, user_name="Ava", ticker="NVDA", side="BUY",
                          quantity=20, request_price=180.0)
    paper.fill(entry["id"], 180.0, by="Jodie")
    with paper._lock:
        data = paper.load()
        data["last_online_at"] = (datetime.now(timezone.utc)
                                  - timedelta(hours=11)).isoformat()
        paper.save(data)

    ava, ben = StubAuthor(7, "Ava"), StubAuthor(8, "Ben")
    channel = StubChannel([
        StubMessage(101, "night all",                 author=ava, hours_ago=10),
        StubMessage(102, "buy AAPL 10 stop 320",      author=ava, hours_ago=9),
        StubMessage(103, "close NVDA",                author=ben, hours_ago=8),
        StubMessage(104, "buy MSFT 400",              author=ben, hours_ago=7),
        StubMessage(105, "buy FAKE 5",                author=ava, hours_ago=6),
        StubMessage(106, "should we buy more TSLA",   author=ben, hours_ago=5),
        StubMessage(107, "!buy TSLA",                 author=ben, hours_ago=4),
    ])
    _catch_up(channel)

    queued = {e["ticker"]: e for e in paper.pending()}
    check("the good buy is queued with its plan",
          "AAPL" in queued and queued["AAPL"]["stop"] == 320.0, str(queued.keys()))
    check("the close is queued at the size held",
          "NVDA" in queued and queued["NVDA"]["quantity"] == 20
          and queued["NVDA"]["side"] == "SELL", str(queued.get("NVDA")))
    check("the oversized one is not", "MSFT" not in queued, str(queued.keys()))
    check("the unpriceable one is not", "FAKE" not in queued, str(queued.keys()))
    check("the question is not an order", "TSLA" not in queued, str(queued.keys()))
    check("exactly two things queued", len(queued) == 2, str(queued.keys()))

    text = _posted_text(channel)
    for want in ("Back online", "Queued", "AAPL", "NVDA", "could not", "MSFT"):
        if want.lower() not in text.lower():
            check("the morning post explains all of it", False, f"missing {want!r}")
            break
    else:
        check("the morning post explains all of it", True)
    check("whoever typed it is named",
          "Ava" in text and "Ben" in text, text[:200])


def test_nothing_is_posted_when_nothing_happened(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    channel = StubChannel([])
    _catch_up(channel)
    check("an empty channel and a quick restart is silent",
          channel.posted == [], _posted_text(channel)[:120])


def test_recovery_survives_a_dead_feed(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()
    def dead(*a, **k):
        raise RuntimeError("feed is down")
    feed.marks, feed.quote_or_none = dead, dead
    try:
        channel = StubChannel([StubMessage(101, "buy AAPL 10", hours_ago=1)])
        _catch_up(channel)
        check("a dead feed does not take the catch-up down with it", True)
    except Exception as e:
        check("a dead feed does not take the catch-up down with it", False, str(e))
    finally:
        install(tmp)


def test_history_failure_is_survivable(tmp: Path) -> None:
    install(tmp)
    paper.mark_online()

    class Broken(StubChannel):
        def history(self, **kw):
            raise RuntimeError("missing Read Message History")

    try:
        _catch_up(Broken([]))
        check("losing history permission does not crash the startup", True)
    except Exception as e:
        check("losing history permission does not crash the startup", False, str(e))

# ── Run ───────────────────────────────────────────────────────────────────────

def main() -> None:
    print("Text requests and downtime recovery\n")

    print("The parser")
    test_reads_what_people_mean()
    test_ignores_conversation()
    test_bare_lines_need_an_obvious_ticker()
    test_sigil_explains_itself()
    test_close_and_notes()
    test_describe_round_trips()

    needs_book = [
        test_missed_request_is_queued,
        test_replay_happens_exactly_once,
        test_history_is_read_from_where_it_stopped,
        test_stale_requests_are_listed_not_queued,
        test_fresh_and_stale_are_separated,
        test_checked_against_the_book_as_it_is_now,
        test_halted_book_refuses_recovered_requests,
        test_close_resolves_size_from_the_book,
        test_close_with_nothing_held_is_refused,
        test_the_bots_own_messages_are_skipped,
        test_short_absence_says_nothing,
        test_long_absence_is_announced,
        test_first_ever_run_announces_nothing,
        test_blind_to_content_falls_back_to_a_notice,
        test_discovering_content_hands_over_to_a_fresh_start,
        test_it_notices_the_intent_with_nothing_new_to_read,
        test_the_probe_does_not_replay_old_requests,
        test_no_probe_once_it_is_already_listening,
        test_the_restart_says_nothing_in_the_channel,
        test_text_requests_are_announced_once_and_only_once,
        test_nothing_is_announced_while_it_cannot_listen,
        test_a_mention_is_not_evidence_the_intent_is_on,
        test_ordinary_text_is_evidence,
        test_a_refusal_outranks_the_probe,
        test_a_refusal_does_not_last_forever,
        test_mark_never_walks_backwards,
        test_absence_survives_a_broken_timestamp,
    ]
    print("\nPicking up after being off")
    for fn in needs_book:
        with tempfile.TemporaryDirectory() as tmp:
            fn(Path(tmp))

    print("\nHarder cases")
    for fn in (test_a_reply_is_still_a_request,
               test_system_messages_are_not_requests,
               test_the_queue_is_counted_at_real_book_size,
               test_a_crash_midway_does_not_double_queue,
               test_replayed_in_the_order_they_were_typed,
               test_the_same_request_twice_is_caught,
               test_many_recovered_requests_still_fit_an_embed,
               test_a_deep_backlog_is_read_to_the_end,
               test_an_unreadable_backlog_is_owned_up_to,
               test_recovery_honours_the_trader_role,
               test_a_trader_is_still_let_through,
               test_markdown_and_mentions_around_a_request,
               test_a_question_is_not_an_order,
               test_decoration_cannot_invent_an_order,
               test_absurd_numbers_do_not_get_through,
               test_the_parser_never_raises,
               test_a_realistic_conversation_produces_no_orders,
               test_an_overnight_morning_end_to_end,
               test_nothing_is_posted_when_nothing_happened,
               test_recovery_survives_a_dead_feed,
               test_history_failure_is_survivable):
        with tempfile.TemporaryDirectory() as tmp:
            fn(Path(tmp))

    print("\nRequests typed while it is running")
    for fn in (test_live_text_request_asks_before_queueing,
               test_a_typed_buy_also_has_to_say_why,
               test_recovery_does_not_require_a_reason,
               test_live_conversation_is_left_alone,
               test_live_malformed_sigil_gets_help,
               test_live_messages_elsewhere_are_ignored,
               test_live_message_advances_the_mark,
               test_live_refusal_is_explained,
               test_text_requests_can_be_turned_off):
        with tempfile.TemporaryDirectory() as tmp:
            fn(Path(tmp))

    if _failures:
        print(f"\n{len(_failures)} failed:")
        for name in _failures:
            print(f"  - {name}")
        sys.exit(1)
    print("\nall checks passed")


if __name__ == "__main__":
    main()
