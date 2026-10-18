"""
Trade requests typed as ordinary messages.

Slash commands are the better way in: they autocomplete, they validate before
anything is sent, and they cannot be typo'd into something else. They have one
fatal property for a bot that runs on somebody's desk, though — Discord keeps
no record of an interaction nobody answered. A `/buy` typed while the machine
is asleep is gone, and not recoverable by any API.

Plain messages are kept forever. So the same requests are accepted as text,
which makes them survive downtime: on startup the bot reads back what it
missed and replays it. Text is the durable path, not the preferred one.

Nothing here imports discord or touches the book. It turns a string into an
intent, or says why it could not, and that is all.

    buy AAPL 10
    buy AAPL 10 limit 190 stop 180 target 220
    !sell TSLA 5 note taking half off
    close NVDA
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# A bare "buy AAPL 10" is convenient but lives in a channel where people also
# talk. So a leading ! means "this is definitely a command, tell me if it is
# malformed", and without it a line has to parse completely and unambiguously
# or it is treated as conversation and ignored. That asymmetry is the whole
# design: no false positives on chat, no silent failures on real commands.
SIGIL = "!"

_VERBS = {
    "buy":   "BUY",
    "b":     "BUY",
    "sell":  "SELL",
    "s":     "SELL",
    "close": "CLOSE",
    "flat":  "CLOSE",
}

# Each takes one number after it. Several spellings because people type what
# they think in, and "sl" for stop-loss is as common as the word.
_FIELDS = {
    "limit": "limit", "lmt": "limit", "l": "limit", "@": "limit",
    "stop": "stop",   "sl": "stop",
    "target": "target", "tgt": "target", "tp": "target", "t": "target",
}

_TICKER = re.compile(r"^\$?([A-Za-z][A-Za-z.\-]{0,5})$")
_NUMBER = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)$")

# Markdown and mentions wrapped around a request. People bold things, reply
# with an @, quote each other and finish with a rocket, and a request that
# silently does nothing because of a trailing emoji is the exact failure this
# whole feature exists to prevent.
_MENTION  = re.compile(r"^<[@#][!&]?\d+>$")
_EMOJI_ID = re.compile(r"^<a?:\w+:\d+>$")
_SHORT    = re.compile(r"^:[\w+-]+:$")
_WORDISH  = re.compile(r"[0-9A-Za-z$@]")


def _decoration(token: str) -> bool:
    """
    A token carrying no instruction: an emoji, a mention, a bare symbol.

    A lone question mark is deliberately not decoration. "buy AAPL 10 ?" is
    a question with a space in it, and dropping the mark before the question
    is noticed would turn it into an order.
    """
    if "?" in token:
        return False
    return bool(_MENTION.match(token) or _EMOJI_ID.match(token)
                or _SHORT.match(token) or not _WORDISH.search(token))


def _undecorate(line: str) -> str:
    """
    Peel off quoting, mentions, emoji and emphasis without touching what is
    inside. The emoji have to go before the emphasis is matched, or a bolded
    line that ends in a rocket never looks bolded: "**buy AAPL 10** 🚀" does
    not start and end with the same marker until the rocket is gone.
    """
    line = line.strip()
    while line[:1] == ">":
        line = line[1:].lstrip()                    # a quoted reply, nested
    line = " ".join(t for t in line.split() if not _decoration(t))
    for wrap in ("```", "``", "`", "***", "**", "*", "___", "__", "_"):
        while (line.startswith(wrap) and line.endswith(wrap)
               and len(line) > 2 * len(wrap)):
            line = line[len(wrap):-len(wrap)].strip()
    return line


@dataclass(frozen=True)
class TextRequest:
    """A parsed intent. quantity is None for CLOSE: the book decides the size."""
    side:     str                   # BUY or SELL
    ticker:   str
    quantity: float | None
    limit:    float | None = None
    target:   float | None = None
    stop:     float | None = None
    note:     str = ""
    closing:  bool = False
    explicit: bool = False          # typed with the sigil


@dataclass(frozen=True)
class Problem:
    """It was meant as a command and is wrong. Only raised for sigil lines."""
    message: str


def _number(token: str) -> float | None:
    token = token.replace(",", "").replace("$", "")
    if not _NUMBER.match(token):
        return None
    return float(token)


def parse(text: str) -> TextRequest | Problem | None:
    """
    None means "this is conversation, leave it alone".

    A Problem is only ever returned for a line that opened with the sigil,
    because that is the only case where we can be sure somebody meant to give
    an instruction and deserves to be told it did not work.
    """
    if not text:
        return None

    raw      = text.strip()
    explicit = raw.startswith(SIGIL)
    if explicit:
        raw = raw[len(SIGIL):].strip()

    # One request per message. A line break means they moved on to prose.
    # splitlines() on an empty string gives nothing at all, so this has to be
    # guarded rather than indexed: a message of pure whitespace is common.
    raw = _undecorate(next(iter(raw.splitlines()), ""))
    if not raw:
        return Problem("Nothing after the !.") if explicit else None

    # A question is not an instruction. "buy AAPL 10?" is somebody asking,
    # and a question mark is the clearest signal of that in the language.
    if raw.endswith("?"):
        return Problem("That reads as a question.") if explicit else None
    raw = raw.rstrip(".!,;")

    tokens = raw.split()
    if not tokens:
        return Problem("Nothing but decoration there.") if explicit else None
    verb   = _VERBS.get(tokens[0].lower().rstrip(":"))
    if verb is None:
        return None             # not addressed to us at all, either way

    rest = tokens[1:]

    # Everything after `note` is prose, not fields.
    note = ""
    for i, token in enumerate(rest):
        if token.lower() in ("note", "because", "#"):
            note = " ".join(rest[i + 1:]).strip()
            rest = rest[:i]
            break

    ticker: str | None = None
    quantity: float | None = None
    fields: dict[str, float] = {}

    i = 0
    while i < len(rest):
        token = rest[i]
        key   = _FIELDS.get(token.lower().rstrip(":"))

        if key is not None:
            if i + 1 >= len(rest):
                return Problem(f"`{token}` needs a number after it.") if explicit else None
            value = _number(rest[i + 1])
            if value is None:
                return (Problem(f"`{rest[i + 1]}` is not a number for {key}.")
                        if explicit else None)
            if value <= 0:
                return Problem(f"{key} has to be above zero.") if explicit else None
            if key in fields:
                return Problem(f"Two {key}s given.") if explicit else None
            fields[key] = value
            i += 2
            continue

        # "@190" with no space, which is how people write a limit.
        if token.startswith("@") and len(token) > 1:
            value = _number(token[1:])
            if value is None or value <= 0:
                return Problem(f"`{token}` is not a price.") if explicit else None
            fields["limit"] = value
            i += 1
            continue

        value = _number(token)
        if value is not None:
            if quantity is not None:
                return Problem("Two quantities given.") if explicit else None
            if value != int(value) or value <= 0:
                return Problem("Quantity has to be a whole number above zero.") \
                    if explicit else None
            quantity = float(int(value))
            i += 1
            continue

        match = _TICKER.match(token)
        if match:
            if ticker is not None:
                return Problem("Two tickers given.") if explicit else None
            # On a bare line the ticker has to look like one: written in caps,
            # or with a $. Without this, "sell 10 shares" reads as a trade in
            # SHARES and "buy the dip" nearly does too. Anyone who wants to
            # type it in lower case can say so with the sigil.
            if not explicit and not (token.startswith("$") or token.isupper()):
                return None
            ticker = match.group(1).upper()
            i += 1
            continue

        return Problem(f"Did not understand `{token}`.") if explicit else None

    if ticker is None:
        return Problem("No ticker in that.") if explicit else None

    if verb == "CLOSE":
        if quantity is not None:
            return Problem("`close` takes no quantity; it sells the lot.") \
                if explicit else None
        if fields.get("stop") or fields.get("target"):
            return Problem("A plan on a close makes no sense.") if explicit else None
        return TextRequest(side="SELL", ticker=ticker, quantity=None,
                           limit=fields.get("limit"), note=note,
                           closing=True, explicit=explicit)

    if quantity is None:
        return Problem("No quantity in that. `buy AAPL 10`.") if explicit else None

    return TextRequest(side=verb, ticker=ticker, quantity=quantity,
                       limit=fields.get("limit"), target=fields.get("target"),
                       stop=fields.get("stop"), note=note, explicit=explicit)


def describe(request: TextRequest) -> str:
    """How the request reads back, so somebody can check it was understood."""
    if request.closing:
        at = f" at {request.limit:,.2f}" if request.limit else ""
        return f"close ${request.ticker}{at}"
    bits = [f"{request.side.lower()} {request.quantity:,.0f} ${request.ticker}"]
    bits.append(f"limit {request.limit:,.2f}" if request.limit else "at market")
    if request.target:
        bits.append(f"target {request.target:,.2f}")
    if request.stop:
        bits.append(f"stop {request.stop:,.2f}")
    return " · ".join(bits)
