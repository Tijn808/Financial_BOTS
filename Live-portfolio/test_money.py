"""
Currency, and the two ways it goes quietly wrong.

The book is kept in pounds and the people using it trade on both sides of the
Atlantic. That makes two silent failures possible, and silent is the operative
word: both produce a number that looks entirely reasonable.

The first is pence. London quotes most shares in pence, so Shell shows as
3938.0 and means £39.38. Read as pounds it is out by a factor of a hundred,
in the direction that makes a position look affordable when it is not.

The second is a missing exchange rate treated as parity. A dollar position
marked as though it were a pound one is a 25% error reported with complete
confidence, and nothing about the output says anything is wrong.

    cd Live-portfolio && ../.venv/bin/python test_money.py
"""

import sys
import tempfile
import time
from pathlib import Path

import config
import money

_failures: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  pass  {name}")
    else:
        print(f"  FAIL  {name}{' — ' + detail if detail else ''}")
        _failures.append(name)


def fixed_rate(value: float = 0.75):
    """Pin the rate so the arithmetic is checkable without the network."""
    money._rates.clear()
    money._rates[("USD", "GBP")] = (value, time.time())
    money._rates[("GBP", "USD")] = (1 / value, time.time())


# ── Pence ─────────────────────────────────────────────────────────────────────

def test_pence_is_not_pounds() -> None:
    check("GBp is pounds counted in pence",
          money.normalise("GBp") == ("GBP", 100.0), str(money.normalise("GBp")))
    check("GBX is the same thing",
          money.normalise("GBX") == ("GBP", 100.0), str(money.normalise("GBX")))
    check("GBP is itself",
          money.normalise("GBP") == ("GBP", 1.0), str(money.normalise("GBP")))

    # The case is the only thing telling GBp from GBP. If that ever folds,
    # every London position in the book is out by a hundred.
    check("case is what separates them, and it is respected",
          money.normalise("GBp")[1] == 100.0 and money.normalise("GBP")[1] == 1.0)


def test_the_hundredfold_error_cannot_happen() -> None:
    cases = [
        (3938.0, "GBp", 39.38),     # Shell
        (614.1,  "GBp", 6.141),     # BP
        (122.05, "GBp", 1.2205),    # Vodafone
        (1059.4, "GBp", 10.594),    # the FTSE tracker
    ]
    bad = []
    for price, ccy, want in cases:
        got = money.to_book(price, ccy)
        if abs(got - want) > 0.001:
            bad.append(f"{price} {ccy} -> {got}, wanted {want}")
    check("London prices convert out of pence", not bad, "; ".join(bad))

    check("and a pound-quoted price is left alone",
          abs(money.to_book(39.38, "GBP") - 39.38) < 1e-9)


def test_unknown_currency_is_treated_as_the_book_currency() -> None:
    # Not a guess: an empty currency means the caller already had book money.
    check("a blank currency passes straight through",
          abs(money.to_book(100.0, "") - 100.0) < 1e-9)


# ── Rates ─────────────────────────────────────────────────────────────────────

def test_dollars_convert() -> None:
    fixed_rate(0.75)
    check("a dollar price becomes pounds",
          abs(money.to_book(100.0, "USD") - 75.0) < 1e-9,
          str(money.to_book(100.0, "USD")))
    check("the same currency needs no rate", money.rate("GBP", "GBP") == 1.0)


def test_a_recorded_rate_is_used_instead_of_todays() -> None:
    """A fill converts at the rate it actually got, not at the rate now."""
    fixed_rate(0.75)
    then = money.to_book(100.0, "USD", fx=0.60)
    check("a passed rate wins", abs(then - 60.0) < 1e-9, str(then))
    fixed_rate(0.90)
    check("and it does not drift when the market does",
          abs(money.to_book(100.0, "USD", fx=0.60) - 60.0) < 1e-9)


def test_a_missing_rate_is_refused_not_guessed() -> None:
    """
    The whole point. Returning 1.0 here would mark a dollar position as a
    pound one and report it with total confidence.
    """
    money._rates.clear()
    real_sources = money._SOURCES
    money._SOURCES = (("dead", "http://127.0.0.1:9/{base}"),)
    try:
        try:
            money.rate("USD", "GBP")
            check("an unreachable rate raises rather than assuming parity", False,
                  "it returned a number")
        except money.RateError:
            check("an unreachable rate raises rather than assuming parity", True)

        try:
            money.to_book(100.0, "USD")
            check("and a conversion that needs it refuses too", False,
                  "it converted anyway")
        except money.RateError:
            check("and a conversion that needs it refuses too", True)
    finally:
        money._SOURCES = real_sources
        money._rates.clear()


def test_a_stale_rate_beats_no_rate() -> None:
    """
    Refusing to show the book at all because a rate is an hour old helps
    nobody. A stale rate still values a position far better than nothing.
    """
    money._rates.clear()
    money._rates[("USD", "GBP")] = (0.75, time.time() - 86_400)
    real_sources = money._SOURCES
    money._SOURCES = (("dead", "http://127.0.0.1:9/{base}"),)
    try:
        got = money.rate("USD", "GBP")
        check("a stale rate is used when nothing fresher can be had",
              abs(got - 0.75) < 1e-9, str(got))
    except money.RateError:
        check("a stale rate is used when nothing fresher can be had", False,
              "it raised instead")
    finally:
        money._SOURCES = real_sources
        money._rates.clear()


def test_the_cache_is_actually_used() -> None:
    fixed_rate(0.75)
    real_sources = money._SOURCES
    money._SOURCES = (("dead", "http://127.0.0.1:9/{base}"),)
    try:
        start = time.time()
        for _ in range(500):
            money.rate("USD", "GBP")
        check("a cached rate costs nothing", time.time() - start < 0.3,
              f"{time.time() - start:.2f}s for 500")
    finally:
        money._SOURCES = real_sources


def test_symbols() -> None:
    check("pounds", money.symbol("GBP") == "£")
    check("pence shows as its parent currency", money.symbol("GBp") == "£")
    check("dollars", money.symbol("USD") == "$")
    check("something unknown still prints", money.symbol("SEK").strip() == "SEK")


# ── Against the feed and the bot ──────────────────────────────────────────────

def test_the_feed_states_its_currency() -> None:
    import feed
    q = feed.Quote("SHEL.L", 3938.0, "yahoo", 0.0, "GBp")
    check("a quote converts itself into book money",
          abs(q.in_book - 39.38) < 0.001, str(q.in_book))

    q = feed.Quote("AAPL", 100.0, "finnhub", 0.0, "USD")
    fixed_rate(0.75)
    check("and a dollar quote converts too", abs(q.in_book - 75.0) < 1e-9,
          str(q.in_book))


def test_the_book_only_ever_sees_one_currency() -> None:
    """
    marks() is what the book is valued from. Everything in it has to already
    be in book money, or the cash, the limits and the standings are mixing
    units without saying so.
    """
    import feed
    fixed_rate(0.75)
    real = feed.quotes
    feed.quotes = lambda ts: {
        "AAPL":   feed.Quote("AAPL", 100.0, "stub", 0.0, "USD"),
        "SHEL.L": feed.Quote("SHEL.L", 3938.0, "stub", 0.0, "GBp"),
    }
    try:
        got = feed.marks(["AAPL", "SHEL.L"])
        check("dollars arrive converted", abs(got["AAPL"] - 75.0) < 1e-9, str(got))
        check("pence arrive converted", abs(got["SHEL.L"] - 39.38) < 0.001, str(got))
    finally:
        feed.quotes = real


def test_the_display_shows_both() -> None:
    import bot
    check("book money reads in pounds", bot._usd(1234.5) == "£1,234.50",
          bot._usd(1234.5))
    check("a London price reads in pence, as the broker shows it",
          bot._native(3938.0, "GBp") == "3,938.00p", bot._native(3938.0, "GBp"))
    check("a US price reads in dollars",
          bot._native(343.46, "USD") == "$343.46", bot._native(343.46, "USD"))


def test_percent_of_book() -> None:
    import bot
    check("a fifth of the book reads as one",
          bot._share(2_000_530.13, 10_002_650.64) == "20.0%",
          bot._share(2_000_530.13, 10_002_650.64))
    check("an empty book does not divide by zero", bot._share(100, 0) == "—")



# ── Through a real fill ───────────────────────────────────────────────────────

def _book_a_fill(ticker: str, native: str, typed: float) -> tuple:
    """Run the real /fill command and report what the book ended up with."""
    import test_commands as T
    import feed, paper

    with tempfile.TemporaryDirectory() as tmp:
        T.install(Path(tmp))
        fixed_rate(0.75)
        feed.quote_or_none = lambda t: feed.Quote(t.upper(), typed, "stub", 0.0, native)
        feed.marks = lambda ts: {t.upper(): money.to_book(typed, native) for t in ts}

        entry = paper.request(user_id=1, user_name="Ava", ticker=ticker,
                              side="BUY", quantity=100,
                              request_price=money.to_book(typed, native),
                              currency=native)
        inner = T.StubInteraction(2, "Jodie")
        T.run("fill", inner, entry=entry["id"], price=typed)
        T.press(inner, "Yes, book it")

        book = paper.Book()
        row  = [e for e in paper.load()["entries"] if e["id"] == entry["id"]][0]
        return book, book.positions()[ticker], row, inner.text()


def test_a_pence_fill_is_not_booked_a_hundred_times_over() -> None:
    """
    The single most dangerous input in the system: she reads 3938 off IG,
    which is £39.38 a share, and types it. Booked as pounds it is a position
    a hundred times the size, bought with money the account does not have.
    """
    book, position, row, said = _book_a_fill("SHEL.L", "GBp", 3938.0)
    check("a pence fill books at the right price",
          abs(position["avg_cost"] - 39.38) < 0.01, str(position["avg_cost"]))
    # 100 at £39.38 is £3,938, plus IG's UK commission. The point of the
    # check is the 3,938 rather than the commission, so the tolerance is the
    # commission's size and no more.
    spent = config.STARTING_CASH - book.cash
    check("and costs the book what it should",
          abs(spent - 3938.0) <= config.COMMISSION_MIN_UK + 1.0,
          f"spent {spent:,.2f}")
    check("what she typed is kept, so the fill can be checked against IG",
          row["native_price"] == 3938.0, str(row.get("native_price")))
    check("and the conversion is shown rather than done silently",
          "3,938.00p" in said and "£39.38" in said, said[:200])


def test_a_dollar_fill_converts() -> None:
    book, position, row, said = _book_a_fill("AAPL", "USD", 100.0)
    check("a dollar fill books in pounds",
          abs(position["avg_cost"] - 75.0) < 0.01, str(position["avg_cost"]))
    check("and the conversion is shown",
          "$100.00" in said and "£75.00" in said, said[:200])


def test_a_book_currency_fill_is_left_alone() -> None:
    book, position, row, said = _book_a_fill("ISF.L", "GBP", 10.59)
    check("a price already in book money is not converted",
          abs(position["avg_cost"] - 10.59) < 0.001, str(position["avg_cost"]))
    check("and nothing about a conversion is claimed",
          "Converted" not in said, said[:200])


# ── Run ───────────────────────────────────────────────────────────────────────

def main() -> None:
    print("Currency\n")
    print("Pence")
    test_pence_is_not_pounds()
    test_the_hundredfold_error_cannot_happen()
    test_unknown_currency_is_treated_as_the_book_currency()

    print("\nRates")
    test_dollars_convert()
    test_a_recorded_rate_is_used_instead_of_todays()
    test_a_missing_rate_is_refused_not_guessed()
    test_a_stale_rate_beats_no_rate()
    test_the_cache_is_actually_used()
    test_symbols()

    print("\nThrough the feed and the bot")
    test_the_feed_states_its_currency()
    test_the_book_only_ever_sees_one_currency()
    test_the_display_shows_both()
    test_percent_of_book()

    print("\nThrough a real fill")
    test_a_pence_fill_is_not_booked_a_hundred_times_over()
    test_a_dollar_fill_converts()
    test_a_book_currency_fill_is_left_alone()

    money._rates.clear()
    if _failures:
        print(f"\n{len(_failures)} failed:")
        for name in _failures:
            print(f"  - {name}")
        sys.exit(1)
    print("\nall checks passed")


if __name__ == "__main__":
    main()
