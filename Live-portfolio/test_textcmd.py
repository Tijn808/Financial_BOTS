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
    def __init__(self, mid, content, *, author=None, hours_ago=0.0):
        self.id         = mid
        self.content    = content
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

    def history(self, *, limit=None, after=None, oldest_first=True):
        self.asked_after = after.id if after is not None else None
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

    def __init__(self, channel, reading=True):
        self._channel      = channel
        self.reading_text  = reading
        self.closed        = False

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
    message = StubMessage(101, "buy AAPL 10")
    _on_message(message)
    check("a typed request is answered", bool(message.replies))
    view = message.replies[-1]["view"]
    check("and nothing queues until it is confirmed",
          view is not None and paper.pending() == [])
    check("the confirmation belongs to whoever typed it",
          view is not None and view.user_id == message.author.id)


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
    message = StubMessage(101, "buy AAPL 10000")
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
        test_mark_never_walks_backwards,
        test_absence_survives_a_broken_timestamp,
    ]
    print("\nPicking up after being off")
    for fn in needs_book:
        with tempfile.TemporaryDirectory() as tmp:
            fn(Path(tmp))

    print("\nRequests typed while it is running")
    for fn in (test_live_text_request_asks_before_queueing,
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
