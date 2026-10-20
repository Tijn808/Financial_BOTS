"""
One book, several currencies.

The account is held in pounds and the people using it trade on both sides of
the Atlantic, so a fill arrives in whatever currency the instrument trades in
and has to reach the book in the currency the account is actually denominated
in. Everything here exists to make that conversion explicit rather than
accidental.

Two traps this is built around.

The London Stock Exchange quotes most shares in pence, not pounds. Yahoo says
so honestly — it returns currency "GBp" with a price of 3938.0 for Shell, which
is £39.38 and not £3,938. Reading that as pounds is wrong by a factor of a
hundred, in the direction that makes a position look affordable when it is not.

An exchange rate is a price like any other and goes stale. A rate fetched once
and kept forever is worse than no rate at all, because it looks right. Rates
are cached for minutes, not hours, and a conversion that cannot find one says
so rather than guessing at parity.

    cd Live-portfolio && ../.venv/bin/python money.py
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import requests

import config

# Free, no key, European Central Bank reference rates. Frankfurter publishes on
# weekdays, so a weekend asks for Friday's rate, which is what the market would
# have given anyway. er-api is the spare: a different operator entirely, so one
# of them being down is not both of them being down.
_SOURCES = (
    ("frankfurter", "https://api.frankfurter.app/latest"),
    ("er-api",      "https://open.er-api.com/v6/latest/{base}"),
)

# Currencies that are really a hundredth of another one. GBp (or GBX) is the
# pence quote used for most London listings; ZAc and ILA are the same idea.
_MINOR = {"GBP": 100.0, "ZAR": 100.0, "ILS": 100.0,
          "USD": 100.0, "EUR": 100.0}
_SUBUNIT = {"GBX": "GBP", "GBP_PENCE": "GBP", "ZAC": "ZAR", "ILA": "ILS",
            # Spread bets are quoted in points, and a point is one minor unit
            # of whatever the instrument trades in: a cent on a US share, a
            # penny on a London one. IG shows SoFi as 1430 rather than 14.30,
            # so the same hazard as pence applies to Wall Street here.
            "USC": "USD", "EUC": "EUR"}

_lock  = threading.Lock()
_rates: dict[tuple[str, str], tuple[float, float]] = {}    # (from,to) -> (rate, ts)


class RateError(RuntimeError):
    """No source could give an exchange rate. The caller must not guess one."""


@dataclass(frozen=True)
class Money:
    """An amount and what it is actually denominated in."""
    amount:   float
    currency: str

    def __str__(self) -> str:
        return f"{symbol(self.currency)}{self.amount:,.2f}"


def normalise(currency: str) -> tuple[str, float]:
    """
    (major currency, how many minor units make one).

    "GBp" is not a currency, it is pounds counted in pence. Everything
    downstream works in the major unit, so the split happens once, here.
    """
    code = (currency or "").strip()
    if not code:
        return config.BOOK_CURRENCY, 1.0
    upper = code.upper()
    if upper in _SUBUNIT:
        return _SUBUNIT[upper], _MINOR[_SUBUNIT[upper]]
    # Yahoo writes the pence quote as "GBp": same letters as GBP, different
    # case, hundredth of the value. Case is the only thing telling them apart,
    # which is why this compares exactly rather than folding case first.
    # Case is the only thing separating GBp from GBP, so these compare
    # exactly rather than folding case first.
    if code in ("GBp", "USc", "EUc"):
        return {"GBp": "GBP", "USc": "USD", "EUc": "EUR"}[code], 100.0
    return upper, 1.0


def minor_of(currency: str) -> str:
    """
    The points form of a currency: USD -> USc, GBP -> GBp.

    A spread bet is denominated per point, and a point is one minor unit, so
    this is how an ordinary quote currency is restated in the units the
    broker's ticket actually shows.
    """
    major, per_major = normalise(currency)
    if per_major != 1.0:
        return currency          # already in points
    return {"USD": "USc", "GBP": "GBp", "EUR": "EUc"}.get(major, major)


def points(price: float, currency: str) -> float:
    """
    A price expressed in points. One point is one minor unit of the quote.

    $14.30 is 1,430 points; 614p is 614 points. This is the number a spread
    bet is sized against, and the reason a stake works out the same way for a
    London share and a New York one.
    """
    _, per_major = normalise(currency)
    return price if per_major != 1.0 else price * 100.0


def quote_to_book(price: float, currency: str) -> float:
    """
    A quoted price in book money. This is the one to use for prices.

    On a spread bet the exchange rate must not enter, and getting that wrong
    is not a rounding error. The stake is in pounds per point, so a point is
    worth a hundredth of a pound whatever the instrument is quoted in, and no
    currency is ever exchanged. Converting the quote at the live rate instead
    manufactures an FX exposure the account does not have: on a £23 a point
    SoFi bet that went 70 points the right way, it reports a £699 loss against
    a real £1,610 profit. The wrong sign, stated confidently.

    to_book stays the true currency conversion and is still right for amounts
    that really are in another currency, such as a commission floor quoted in
    dollars. Prices come here.
    """
    if config.SPREAD_BET:
        return points(price, currency) / 100.0
    return to_book(price, currency)


def stake_per_point(shares: float, price_in_book: float,
                    price_native: float, currency: str) -> float:
    """
    What a share count is worth as a spread bet, in book currency per point.

    Exposure is the stake times the price in points, so the stake is simply
    the exposure divided back out. It holds for both markets because the
    conversion is already inside the book price: a pound of exposure is a
    pound whichever exchange it came from.
    """
    pts = points(price_native, currency)
    if pts <= 0:
        return 0.0
    return abs(shares) * price_in_book / pts


def shares_for_stake(stake: float, price_in_book: float,
                     price_native: float, currency: str) -> float:
    """The other direction, for anyone who thinks in stake and wants shares."""
    if price_in_book <= 0:
        return 0.0
    return stake * points(price_native, currency) / price_in_book


def symbol(currency: str) -> str:
    major, _ = normalise(currency)
    return {"GBP": "£", "USD": "$", "EUR": "€", "JPY": "¥", "CHF": "CHF "}.get(
        major, f"{major} ")


def rate(base: str, quote: str, *, max_age: float | None = None) -> float:
    """
    How many units of `quote` one unit of `base` buys.

    Raises rather than returning 1.0 when nothing can be reached. A missing
    rate silently treated as parity would mark a dollar position as though it
    were a pound one, which is a 33% error reported with total confidence.
    """
    base, _  = normalise(base)
    quote, _ = normalise(quote)
    if base == quote:
        return 1.0

    max_age = config.FX_MAX_AGE_SECONDS if max_age is None else max_age
    with _lock:
        hit = _rates.get((base, quote))
        if hit and (time.time() - hit[1]) <= max_age:
            return hit[0]

    for name, url in _SOURCES:
        try:
            r = requests.get(url.format(base=base),
                             params={"from": base, "to": quote} if "frankfurter" in name else None,
                             timeout=config.FX_TIMEOUT_SECONDS)
            if r.status_code != 200:
                continue
            value = (r.json().get("rates") or {}).get(quote)
            if not value or float(value) <= 0:
                continue
            value = float(value)
        except Exception:
            continue
        with _lock:
            _rates[(base, quote)] = (value, time.time())
        return value

    # Nothing fresh. A stale rate beats no rate, as long as it is known to be
    # stale — a price that is an hour old still converts a position far better
    # than refusing to show the book at all.
    with _lock:
        hit = _rates.get((base, quote))
    if hit:
        return hit[0]
    raise RateError(f"no exchange rate for {base}/{quote}")


def to_book(amount: float, currency: str, *, fx: float | None = None) -> float:
    """
    Convert into the currency the book is kept in.

    `fx` is the rate that was used at the time, passed in when replaying a
    fill so an old trade converts at the rate it actually got rather than at
    today's. Live valuation passes nothing and gets the current rate.
    """
    major, per_major = normalise(currency)
    major_amount = amount / per_major
    if major == config.BOOK_CURRENCY:
        return major_amount
    if fx is None:
        fx = rate(major, config.BOOK_CURRENCY)
    return major_amount * fx


def book_rate(currency: str) -> float:
    """The rate to record against a fill, in major units."""
    major, _ = normalise(currency)
    return 1.0 if major == config.BOOK_CURRENCY else rate(major, config.BOOK_CURRENCY)


def describe() -> str:
    try:
        usd = rate("USD", config.BOOK_CURRENCY)
    except RateError:
        return f"book in {config.BOOK_CURRENCY}; no exchange rate available"
    return (f"book in {config.BOOK_CURRENCY} · "
            f"USD/{config.BOOK_CURRENCY} {usd:,.4f}")


def _check() -> int:
    print("Money\n")
    ok = True

    for given, want in (("GBp", ("GBP", 100.0)), ("GBX", ("GBP", 100.0)),
                        ("GBP", ("GBP", 1.0)), ("usd", ("USD", 1.0)),
                        ("", (config.BOOK_CURRENCY, 1.0))):
        got = normalise(given)
        print(f"  {'ok  ' if got == want else 'FAIL'}  {given!r:6} -> {got}")
        ok &= got == want

    # Shell at 3938 pence is £39.38, not £3,938.
    pounds = to_book(3938.0, "GBp")
    good = abs(pounds - 39.38) < 0.01
    print(f"  {'ok  ' if good else 'FAIL'}  SHEL.L 3938 GBp -> {symbol('GBP')}{pounds:,.2f}")
    ok &= good

    try:
        usd = rate("USD", "GBP")
        print(f"  ok    USD/GBP {usd:,.4f}")
        ok &= 0.3 < usd < 3.0
    except RateError as e:
        print(f"  FAIL  {e}")
        ok = False

    print("\n  " + ("Conversions work." if ok else "Something is wrong."))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(_check())
