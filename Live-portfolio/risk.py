"""
Checks, in two places.

check_request() runs when a member asks for a trade. There is no price to typo
at that point — they do not supply one — so this is about size, cash, exposure,
double-taps, and whether a stated target and stop make sense on the side being
traded.

check_fill() runs when the filler reports what she got. That is where a
mistyped price can enter, so that is where the price is sanity-checked against
the market.

Both take an `account` — anything exposing position_size(), gross_exposure()
and cash, which paper.Account does — and both return a Decision rather than
raising, because not every outcome is a yes or a no.
"""

from dataclasses import dataclass

import config
import money
import paper


@dataclass(slots=True)
class Decision:
    ok:         bool
    reason:     str = ""      # set when refused — shown to the member verbatim
    quantity:   float = 0.0   # the size actually approved, which may be smaller
    note:       str = ""      # set when the request was altered rather than refused
    warning:    str = ""      # allowed, but worth reading twice
    # Past one of the size marks. Distinct from `warning`, which covers other
    # things worth reading too: only this one changes what the button says,
    # because only this one is the fat-finger case.
    oversized:  bool = False


def _share_of_book(value: float) -> str:
    """A size as a share of the book, which is the only scale that means much."""
    base = config.STARTING_CASH or 1.0
    return f"{value / base * 100:,.1f}%"


def _ticket(price: float | None, currency: str = "") -> str:
    """
    A price written the way it was typed in.

    Every price a person enters is in ticket points, so a refusal that
    answers in pounds restates their own number in different units and reads
    as a second mistake on top of the first. "A stop at 2.80" when they typed
    280 is how somebody concludes the bot is broken.
    """
    if price is None:
        return "—"
    # Back into the form the quote is written in, which is what the person
    # typed. On a US listing the book price is already that number; on a
    # London one the book keeps pounds and the quote is in pence.
    major, per = money.normalise(currency or config.BOOK_CURRENCY)
    shown = price * per if per != 1.0 else price
    if per != 1.0:
        return f"{shown:,.2f}p"
    return f"{money.symbol(major)}{shown:,.2f}"


def _money(value: float) -> str:
    """An amount in whatever the book is actually denominated in."""
    return f"{money.symbol(config.BOOK_CURRENCY)}{value:,.2f}"


def check_request(
    account,
    *,
    user_id: int,
    ticker: str,
    side: str,
    quantity: float,
    market_price: float | None,
    limit: float | None = None,
    target: float | None = None,
    stop: float | None = None,
    marks: dict[str, float] | None = None,
    currency: str = "",
) -> Decision:
    ticker = ticker.upper()
    side   = side.upper()

    # Everything below is measured against the book as it will be once the
    # queue clears, not as it is now. Otherwise a request can pass every check,
    # sit behind five others that also passed, and fail when somebody has
    # already gone to the trouble of placing it.
    queued    = paper.committed(marks)
    spoken_for = queued["cash"]

    halted, halted_by = paper.is_halted()
    if halted:
        who = f" by {halted_by}" if halted_by else ""
        return Decision(False, f"The book is halted{who}. An admin can lift it with `/resume`.")

    if quantity <= 0:
        return Decision(False, "Quantity must be positive.")

    # Something has to price the request to size-check it. A limit bounds the
    # worst case even with no quote; without either there is nothing to measure
    # against, and guessing is how a hundred-thousand-dollar typo gets through.
    basis = limit or market_price
    if not basis or basis <= 0:
        return Decision(
            False,
            f"No price available for **${ticker}**, so the request cannot be "
            "size-checked. Add a limit price and it can.",
        )
    if basis < config.MIN_PRICE_USD:
        return Decision(
            False,
            f"**${ticker}** is around {_ticket(basis, currency)} — below the "
            f"{_money(config.MIN_PRICE_USD)} floor this book trades.",
        )

    # A target or stop on the wrong side of the entry is never intentional.
    if target or stop:
        long_side = side == "BUY"
        if target and ((target <= basis) if long_side else (target >= basis)):
            return Decision(
                False,
                f"A target of {_ticket(target, currency)} is "
                f"{'below' if long_side else 'above'} the "
                f"{_ticket(basis, currency)} you would "
                f"{'buy' if long_side else 'sell'} at. Targets go in the "
                "direction you expect it to move.",
            )
        if stop and ((stop >= basis) if long_side else (stop <= basis)):
            return Decision(
                False,
                f"A stop at {_ticket(stop, currency)} is already "
                f"{'above' if long_side else 'below'} the "
                f"{_ticket(basis, currency)} you would "
                f"{'buy' if long_side else 'sell'} at — it would trigger "
                "immediately. Stops go the other way.",
            )

    note      = ""
    oversized = False
    warnings: list[str] = []
    position = account.position_size(ticker) + queued["tickers"].get(ticker, 0.0)

    if side == "SELL" and quantity > position:
        if not config.ALLOW_SHORTS:
            if position <= 0:
                return Decision(
                    False,
                    f"You hold no **${ticker}** to sell, and shorting is off — a "
                    "sell here would open a short rather than close anything.",
                )
            note     = f"reduced from {quantity:,.0f} to your full position of {position:,.0f}"
            quantity = position
        else:
            opening = quantity - max(position, 0.0)
            rate    = paper.borrow_rate(ticker)
            warnings.append(
                (f"This goes beyond your position and opens a short of "
                 f"{opening:,.0f} **${ticker}**."
                 if position > 0 else
                 f"You hold none — this opens a short of {quantity:,.0f} **${ticker}**.")
                + f" Borrow is charged daily at about {rate * 100:.1f}%/yr; "
                  "the real cost lands on the account and `/reconcile` squares it."
            )

    notional = quantity * basis

    # The per-trade cap catches a fat-fingered size, so it applies to trades
    # that put risk on. A trade that only reduces a position is exempt, bounded
    # by what is already held — otherwise a position built up in legal steps
    # could never be closed in one go and /close would simply fail.
    reducing = quantity <= abs(position) and (
        (side == "SELL" and position > 0) or (side == "BUY" and position < 0)
    )
    # Size is a judgment, not an impossibility, so it is said loudly and left
    # to the person. The job this does is catching an extra zero, and somebody
    # who meant it should not have to fight the bot to place it.
    if not reducing and notional > config.MAX_ORDER_USD:
        oversized = True
        warnings.append(
            f"**This is {_share_of_book(notional)} of the whole book** "
            f"({_money(notional)}), past the {config.MAX_ORDER_PCT:.0%} mark "
            "a single trade is normally kept under. If you meant it, go ahead. "
            "If there is an extra zero in it, this is where you notice."
        )

    # Cash, counting what the queue has already promised away.
    if side == "BUY":
        fee       = (paper.commission(quantity, basis, currency)
                     + paper.fx_fee(quantity, basis, currency))
        free      = account.cash - spoken_for
        if notional + fee > free:
            detail = (f"The book holds {_money(account.cash)}"
                      + (f", but {_money(spoken_for)} of that is already "
                         f"promised to {queued['requests']} request(s) waiting, "
                         f"leaving **{_money(free)}**" if spoken_for else "")
                      + ".")
            affordable = int(max(free - fee, 0) // basis)
            suggestion = (f" At about {_ticket(basis, currency)} that is room for "
                          f"{affordable:,.0f} share(s)." if affordable
                          else " There is no room for this one until something "
                               "fills or is cancelled.")
            return Decision(
                False,
                f"That costs about {_money(notional + fee)} with commission. "
                f"{detail}{suggestion}",
            )

    delta     = quantity if side == "BUY" else -quantity
    after     = position + delta
    resulting = abs(after) * basis
    if resulting > config.MAX_POSITION_USD:
        oversized = True
        already = queued["tickers"].get(ticker, 0.0)
        queued_note = (f", {already:+,.0f} of it already on the queue"
                       if already else "")
        warnings.append(
            f"That leaves **{_share_of_book(resulting)} of the book in a single "
            f"name** ({_money(resulting)} of **${ticker}**{queued_note}), past "
            f"the {config.MAX_POSITION_PCT:.0%} mark."
        )

    # Total size, checked only when the trade increases exposure — closing
    # something must never be blocked for being too big.
    if abs(after) > abs(position):
        gross = (account.gross_exposure(marks)
                 - abs(position) * basis
                 + abs(after) * basis)
        gross += spoken_for
        if gross > config.MAX_GROSS_EXPOSURE_USD:
            oversized = True
            warnings.append(
                f"The book would be **{_share_of_book(gross)} invested** "
                f"({_money(gross)}"
                + (f", including {_money(spoken_for)} still on the queue"
                   if spoken_for else "")
                + f"), past the {config.MAX_GROSS_EXPOSURE_PCT:.0%} mark."
            )

    # Scaling in is the one case where an identical repeat is deliberate: a
    # position built in thirds is three identical orders, and refusing the
    # second as a double-tap would block the exact thing the person said they
    # were going to do.
    building = paper.build_plan(user_id, ticker)
    scaling  = bool(building and not building["complete"]
                    and building["side"] == side)

    if not scaling and paper.is_duplicate(user_id, ticker, side, quantity,
                                          config.DUPLICATE_WINDOW_SECONDS):
        return Decision(
            False,
            f"You already requested {side} {quantity:,.0f} **${ticker}** in the "
            f"last {config.DUPLICATE_WINDOW_SECONDS}s. Refused as a double-tap — "
            "change the size, or wait a moment if you really want two.",
        )

    mine = len(paper.trades_today(user_id))
    if mine >= config.MAX_TRADES_PER_USER_PER_DAY:
        return Decision(
            False,
            f"You have requested {mine} trades today, the daily limit. "
            "Resets at 00:00 UTC.",
        )

    recent = len(paper.trades_within(60))
    if recent >= config.MAX_TRADES_PER_MINUTE:
        return Decision(
            False,
            f"{recent} requests went in this minute. Throttled — try again shortly.",
        )

    return Decision(True, quantity=quantity, note=note,
                    warning="\n\n".join(warnings), oversized=oversized)


def check_fill(entry: dict, price: float, market_price: float | None) -> Decision:
    """
    Sanity-check a reported fill.

    This is the only place a price is typed, so it is the only place a decimal
    can slip — and a wrong fill price is the one mistake that corrupts the
    standings without anyone noticing.
    """
    if price <= 0:
        return Decision(False, "A fill price must be positive.")
    if price < config.MIN_PRICE_USD:
        return Decision(
            False,
            f"{price:,.4f} is below the {config.MIN_PRICE_USD:,.2f} floor. "
            "Check the decimal point.",
        )

    if config.PRICE_SANITY_PCT and market_price and market_price > 0:
        drift = abs(price - market_price) / market_price
        if drift > config.PRICE_SANITY_PCT:
            return Decision(
                False,
                f"You entered {price:,.4f} but **${entry['ticker']}** is around "
                f"{market_price:,.2f} — off by {drift * 100:,.0f}%. Refused in "
                "case that is a typo; run it again if the fill really was there.",
            )

    warning = ""
    limit   = entry.get("limit")
    if limit:
        worse = price > limit if entry["side"] == "BUY" else price < limit
        if worse:
            warning = (f"This is worse than the {limit:,.2f} limit they asked "
                       f"for. Booking it anyway — reject it instead if that is wrong.")

    req = entry.get("request_price")
    if req and req > 0:
        drift = (price - req) / req * (1 if entry["side"] == "BUY" else -1)
        if drift > 0.02:
            warning = ((warning + " ") if warning else "") + (
                f"{drift * 100:,.1f}% worse than when it was requested "
                f"({req:,.2f})."
            )

    return Decision(True, quantity=float(entry["quantity"]), warning=warning)
