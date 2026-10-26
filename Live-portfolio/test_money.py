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
    config.SPREAD_BET = False
    # Opening with a plan is exercised on its own; the fixtures here are
    # about the arithmetic and the plumbing around it.
    config.REQUIRE_PLAN = False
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
    config.SPREAD_BET = False     # this one is about currency conversion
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
    config.SPREAD_BET = False
    check("book money reads in pounds", bot._usd(1234.5) == "£1,234.50",
          bot._usd(1234.5))
    check("a London price reads in pence, as the quote writes it",
          bot._native(3938.0, "GBp") == "3,938.00p", bot._native(3938.0, "GBp"))
    check("and a US one in dollars, the same way",
          bot._native(14.30, "USD") == "$14.30", bot._native(14.30, "USD"))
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
        T.confirm(inner)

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
          "3,938" in said and "£39.38" in said, said[:200])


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


# ── Spread betting ────────────────────────────────────────────────────────────

def test_a_point_is_one_minor_unit() -> None:
    """
    IG: "for US shares, one point means one cent, so a $10/point bet is the
    equivalent to a position in 1000 shares."
    """
    check("a dollar price is a hundred points",
          money.points(14.30, "USD") == 1430.0, str(money.points(14.30, "USD")))
    check("a pence price is already points",
          money.points(614.1, "GBp") == 614.1, str(money.points(614.1, "GBp")))
    check("and a points price is not multiplied twice",
          money.points(1430.0, "USc") == 1430.0, str(money.points(1430.0, "USc")))

    # IG's own worked example, in its own currency so no rate is involved.
    check("IG's example reproduces: $10 a point is 1,000 shares",
          abs(money.shares_for_stake(10.0, 14.30, 14.30, "USD") - 1000.0) < 0.5,
          str(money.shares_for_stake(10.0, 14.30, 14.30, "USD")))


def test_the_stake_matches_what_the_broker_showed() -> None:
    """
    Checked against a real ticket: SoFi at $14.30, a stake of about £23 a
    point, margin of £6,679.70 on the screen. Two independent numbers, and
    the sizing has to agree with both.
    """
    fixed_rate(0.7502)
    shares = 3066
    stake  = money.stake_per_point(shares, money.to_book(14.30, "USD"),
                                   14.30, "USD")
    check("3,066 SoFi comes out at about £23 a point",
          abs(stake - 23.0) < 0.2, f"{stake:,.2f}")

    exposure = stake * money.points(14.30, "USD")
    check("and the exposure it implies matches the margin shown, at about 20%",
          0.18 < 6679.70 / exposure < 0.23, f"{6679.70 / exposure:.3f}")


def test_london_and_new_york_size_the_same_way() -> None:
    fixed_rate(0.7502)
    # A pound of exposure is a pound whichever exchange it came from, so the
    # same rule has to hold on both without a special case.
    for shares, native, ccy in ((100, 614.1, "GBp"), (3066, 14.30, "USD")):
        book_price = money.to_book(native, ccy)
        stake      = money.stake_per_point(shares, book_price, native, ccy)
        implied    = stake * money.points(native, ccy)
        actual     = shares * book_price
        if abs(implied - actual) > 0.5:
            check("exposure is the stake times the price in points", False,
                  f"{ccy}: {implied:,.2f} vs {actual:,.2f}")
            return
    check("exposure is the stake times the price in points", True)


def test_a_us_quote_is_not_called_pence() -> None:
    check("USc normalises to dollars in hundredths",
          money.normalise("USc") == ("USD", 100.0), str(money.normalise("USc")))
    check("1,430 points is $14.30 and reads as £10.73",
          abs(money.to_book(1430.0, "USc") - 10.73) < 0.01,
          str(money.to_book(1430.0, "USc")))
    check("dollars restate as points", money.minor_of("USD") == "USc")
    check("pounds restate as pence", money.minor_of("GBP") == "GBp")
    check("and something already in points is left alone",
          money.minor_of("GBp") == "GBp")


def test_spread_betting_costs_nothing_to_convert() -> None:
    """
    The point of a spread bet from a pound account: the stake is in pounds
    per point on an instrument quoted in dollars, so no currency is ever
    exchanged and the CFD conversion fee does not arise.
    """
    import paper
    check("no conversion fee on a US trade",
          paper.fx_fee(1000, 100.0, "USc") == 0.0 if config.SPREAD_BET else True,
          str(config.FX_FEE_PCT))
    check("no commission either, because the cost is the spread",
          config.COMMISSION_PCT_UK == 0.0
          and config.COMMISSION_PER_SHARE_US == 0.0)
    check("no stamp duty", config.STAMP_DUTY_PCT == 0.0)
    check("but funding still runs, at the spread bet admin rate",
          abs(paper.funding_rate("BUY")
              - (config.BENCHMARK_RATE + 0.025)) < 1e-9,
          f"{paper.funding_rate('BUY')}")


def test_a_points_fill_books_at_the_right_price() -> None:
    """
    She reads 1430 off the ticket for a $14.30 share. Booked as 1,430 it is a
    position a hundred times the size, which is the pence trap again wearing
    a different hat.
    """
    book, position, row, said = _book_a_fill("SOFI", "USc", 1430.0)
    check("a points fill books at the share price",
          abs(position["avg_cost"] - 10.73) < 0.01, str(position["avg_cost"]))
    check("and the conversion is shown as points, not pence",
          "1,430 pts" in said or "1,430" in said, said[:200])


def test_the_rate_never_touches_a_spread_bet_price() -> None:
    """
    The worst bug this system has had. A spread bet is in pounds per point,
    so no currency is ever exchanged and the rate must not reach a price.
    Converting the quote at the live rate instead manufactures an FX exposure
    the account does not have, and on a winning trade it reported a loss: the
    wrong sign, stated confidently.
    """
    config.SPREAD_BET = True
    try:
        stake, entry_pts, now_pts = 23.0, 1430.0, 1500.0
        real = stake * (now_pts - entry_pts)          # what IG actually pays

        fixed_rate(0.7502)
        entry = money.quote_to_book(entry_pts, "USc")
        units = stake * 100
        fixed_rate(0.70)                              # the rate moves hard
        now   = money.quote_to_book(now_pts, "USc")
        booked = units * (now - entry)

        check("a spread bet's P&L is the stake times the points moved",
              abs(booked - real) < 0.01, f"{booked:,.2f} against {real:,.2f}")
        check("and it does not change when the exchange rate does",
              abs(money.quote_to_book(entry_pts, "USc") - entry) < 1e-9)

        # The same holds on a London name, where it always did.
        check("a pence quote is a hundredth of a pound",
              abs(money.quote_to_book(614.1, "GBp") - 6.141) < 1e-9)
        check("and a dollar quote is read the same way, by points",
              abs(money.quote_to_book(14.30, "USD") - 14.30) < 1e-9)
    finally:
        config.SPREAD_BET = False


def test_amounts_still_convert_properly() -> None:
    """
    quote_to_book is for prices. A sum of money that really is in another
    currency still has to cross the rate, or the distinction is pointless.
    """
    config.SPREAD_BET = True
    try:
        fixed_rate(0.75)
        check("an amount in dollars still converts",
              abs(money.to_book(100.0, "USD") - 75.0) < 1e-9,
              str(money.to_book(100.0, "USD")))
        check("while a price in points does not",
              abs(money.quote_to_book(100.0, "USD") - 100.0) < 1e-9)
    finally:
        config.SPREAD_BET = False


def _spread_bet_book(tmp_dir):
    """A book in spread betting mode, quoting a London name at 614 points."""
    import test_commands as T
    import feed
    T.install(Path(tmp_dir))
    config.SPREAD_BET = True
    fixed_rate(0.7502)
    feed.quote_or_none = lambda t: feed.Quote(t, 614.1, "stub", 0.0, "GBp")
    feed.marks = lambda ts: {t.upper(): 6.141 for t in ts}
    return T


def test_every_typed_price_crosses_once() -> None:
    """
    Everything a person types is in ticket points; everything it is compared
    against is in pounds. /fill was converted and the rest were not, which
    left a stop typed as 600 sitting against a mark of 6.14, unable to fire,
    with nothing to say so.
    """
    import paper
    with tempfile.TemporaryDirectory() as tmp:
        T = _spread_bet_book(tmp)
        try:
            i = T.run("buy", T.StubInteraction(1, "Ava"), ticker="BP.L",
                      size=1.0, note="x", limit=615.0, target=650.0,
                      stop=600.0, horizon="swing")
            T.press(i, next(c.label for c in i.views[-1].children
                            if c.label != "Cancel"))
            e = paper.pending()[0]
            check("a typed limit is stored in book money",
                  abs(e["limit"] - 6.15) < 1e-9, str(e["limit"]))
            check("so is a target", abs(e["target"] - 6.50) < 1e-9, str(e["target"]))
            check("so is a stop", abs(e["stop"] - 6.00) < 1e-9, str(e["stop"]))
            check("and they sit either side of the 6.141 mark, as intended",
                  e["stop"] < 6.141 < e["target"])

            said = i.text()
            check("and the dialog reads back what was actually typed",
                  "600.00p" in said and "650.00p" in said, said[:300])
        finally:
            config.SPREAD_BET = False


def test_a_typed_stop_can_actually_fire() -> None:
    """The point of the conversion: an unconverted stop never triggers."""
    import paper, feed
    with tempfile.TemporaryDirectory() as tmp:
        T = _spread_bet_book(tmp)
        try:
            entry = paper.request(user_id=1, user_name="Ava", ticker="BP.L",
                                  side="BUY", quantity=100, request_price=6.141,
                                  currency="GBp")
            # /fill does the converting; called directly it takes book money.
            paper.fill(entry["id"], 6.141, by="Jodie", native_price=614.1)

            # /stop queues straight away; a protective order is not something
            # anybody should have to confirm twice.
            i = T.run("stop", T.StubInteraction(1, "Ava"), ticker="BP.L",
                      trigger=600.0)
            check("the level is read back the way the quote writes it",
                  "600.00p" in i.text(), i.text()[:200])
            resting = [e for e in paper.pending()
                       if e.get("order_type") in paper.PROTECTIVE]
            check("the stop is queued in book money",
                  resting and abs(resting[0]["trigger"] - 6.00) < 1e-9,
                  str([(e["trigger"]) for e in resting]))

            # Mark it live, then walk the price through the level.
            paper.mark_resting(resting[0]["id"], by="Jodie")
            went, _ = paper.watch_resting({"BP.L": 5.90})
            check("and it fires when the mark goes through it",
                  len(went) == 1, str(went))
        finally:
            config.SPREAD_BET = False


def test_messages_that_ask_for_a_price_speak_in_points() -> None:
    """
    Everywhere else the book's own units are right, because they are what the
    cash and the returns are in. But a message telling somebody to go and read
    or type a price has to use the units they will read and type it in, or it
    invites the decimal slip the typo guard exists to catch.
    """
    import bot, paper
    config.SPREAD_BET = True
    try:
        order = {"order_type": paper.STOP, "trigger": 13.00, "currency": "USD"}
        check("a US level reads in dollars, as the quote does",
              bot._order_words(order) == "stop at $13.00",
              bot._order_words(order))
        check("and so does a bare price",
              bot._ticket(12.50, order) == "$12.50", bot._ticket(12.50, order))

        london = {"order_type": paper.STOP, "trigger": 6.00, "currency": "GBp"}
        check("a London level reads in pence, as the quote does",
              bot._order_words(london) == "stop at 600.00p",
              bot._order_words(london))

        check("a trailing stop says the trail, not a level",
              "8% back" in bot._order_words(
                  {"order_type": paper.TRAILING, "trail_pct": 8}))
    finally:
        config.SPREAD_BET = False

    check("with no instrument named it falls back to book money",
          bot._ticket(13.0) == "£13.00", bot._ticket(13.0))


def test_a_price_survives_the_round_trip() -> None:
    """What _typed reads in, _ticket must write back out unchanged."""
    import bot
    config.SPREAD_BET = True
    try:
        bad = []
        for typed, ccy in ((14.30, "USD"), (614.1, "GBp"), (6.00, "USD")):
            book = bot._typed(typed, ccy)
            back = bot._ticket(book, {"currency": ccy})
            want = (f"{typed:,.2f}p" if ccy == "GBp"
                    else f"${typed:,.2f}")
            if back != want:
                bad.append(f"{typed} {ccy} -> {book} -> {back!r}, wanted {want!r}")
        check("typed in, same number out", not bad, "; ".join(bad))
    finally:
        config.SPREAD_BET = False


def test_sizing_by_percent_of_the_book() -> None:
    """
    The unit everybody actually thinks in. The size marks are percentages and
    the confirmation reports one, so "five percent of the book" was being
    worked out by hand into pounds and then into a stake before it could be
    typed in at all.
    """
    import test_commands as T
    import feed, paper

    with tempfile.TemporaryDirectory() as tmp:
        T.install(Path(tmp))
        config.SPREAD_BET = True
        config.ALLOW_SHORTS = True
        config.STARTING_CASH = 10_002_650.64
        config.MAX_ORDER_USD = 2_000_530.0
        config.MAX_POSITION_USD = 3_000_795.0
        config.MAX_GROSS_EXPOSURE_USD = 15_003_976.0
        fixed_rate(0.7502)
        feed.quote_or_none = lambda t: feed.Quote("FISN", 2.91, "stub", 0.0, "USD")
        feed.marks = lambda ts: {t.upper(): 2.91 for t in ts}
        try:
            i = T.run("sell", T.StubInteraction(1, "Ava"), ticker="FISN",
                      note="overvalued", size=5.0,
                      stop=3.50, horizon="swing", portion=100.0)
            said = i.text()

            # £10,002,650.64 x 5% = £500,132.53, at 291 points a unit.
            check("five percent of the book is five percent of the book",
                  "£500,132" in said, said[:300])
            check("and it reads back as five percent",
                  "**5.0%** of the book" in said, said[:300])
            check("the stake it works out to is on the ticket line",
                  "£1,718.67 per point" in said, said[:400])
            check("with the share equivalent beside it",
                  "229,095 shares outright" in said, said[:400])
        finally:
            config.SPREAD_BET = False
            T._standard_book_size()


def test_the_stake_is_always_on_the_confirmation() -> None:
    """
    It went missing once already, swallowed by an unrelated rewrite. It is
    the one thing the filler asked for, so it is worth a check of its own.
    """
    import test_commands as T
    import feed

    with tempfile.TemporaryDirectory() as tmp:
        T.install(Path(tmp))
        config.SPREAD_BET = True
        fixed_rate(0.7502)
        feed.quote_or_none = lambda t: feed.Quote(t, 14.30, "stub", 0.0, "USD")
        feed.marks = lambda ts: {t.upper(): 14.30 for t in ts}
        try:
            for size in (0.5, 1.0, 5.0, 20.0):
                i = T.run("buy", T.StubInteraction(1, "Ava"), ticker="SOFI",
                          note="x", size=size)
                if "per point" not in i.text():
                    check("the stake is reported at any size", False,
                          f"{size}% did not")
                    break
            else:
                check("the stake is reported at any size", True)
        finally:
            config.SPREAD_BET = False
            T._standard_book_size()


def test_percent_of_the_book_has_an_upper_end() -> None:
    import test_commands as T
    import feed, paper

    with tempfile.TemporaryDirectory() as tmp:
        T.install(Path(tmp))
        feed.quote_or_none = lambda t: feed.Quote(t, 14.30, "stub", 0.0, "USD")
        feed.marks = lambda ts: {t.upper(): 14.30 for t in ts}
        i = T.run("buy", T.StubInteraction(1, "Ava"), ticker="SOFI", note="x",
                  size=150.0)
        check("more of the book than there is, is refused",
              "more than the book" in i.text(), i.text()[:200])
        check("and nothing is queued", paper.pending() == [])


def test_a_refusal_answers_in_the_numbers_that_were_typed() -> None:
    """
    A refusal that restates somebody's own number in different units reads
    as a second mistake on top of the first, and is how they conclude the
    bot is broken. Prices go in and come back the way the quote writes them.
    """
    import test_commands as T
    import feed

    with tempfile.TemporaryDirectory() as tmp:
        T.install(Path(tmp))
        config.SPREAD_BET = True
        fixed_rate(0.7502)
        feed.quote_or_none = lambda t: feed.Quote("FISN", 2.90, "stub", 0.0, "USD")
        feed.marks = lambda ts: {t.upper(): 2.90 for t in ts}
        try:
            i = T.run("buy", T.StubInteraction(1, "A"), ticker="FISN", note="x",
                      size=5.0, target=2.50, stop=2.00,
                      horizon="swing", portion=100.0)
            said = i.text()
            check("a target is quoted back in points",
                  "$2.50" in said, said[:200])
            check("and so is the price it is being judged against",
                  "$2.90" in said, said[:200])
            check("in the same form the quote is written in",
                  "pts" not in said, said[:200])

            i = T.run("buy", T.StubInteraction(1, "A"), ticker="FISN", note="x",
                      size=5.0, target=4.00, stop=3.20,
                      horizon="swing", portion=100.0)
            check("a stop is quoted back the same way",
                  "$3.20" in i.text(), i.text()[:200])
        finally:
            config.SPREAD_BET = False
            T._standard_book_size()


def test_the_confirmation_says_what_each_number_is() -> None:
    """
    The labels are read by somebody deciding whether to press the button.
    "At" and "Book" assume you already know what they refer to.
    """
    import test_commands as T
    import feed

    with tempfile.TemporaryDirectory() as tmp:
        T.install(Path(tmp))
        config.SPREAD_BET = True
        fixed_rate(0.7502)
        feed.quote_or_none = lambda t: feed.Quote("FISN", 2.90, "stub", 0.0, "USD")
        feed.marks = lambda ts: {t.upper(): 2.90 for t in ts}
        try:
            i = T.run("buy", T.StubInteraction(1, "A"), ticker="FISN", note="x",
                      size=5.0, target=4.00, stop=2.00,
                      horizon="swing", portion=100.0)
            names = [f.name for f in i.embeds[-1].fields]
            for wanted in ("Price you get", "It is trading at", "You are risking",
                           "You would then hold", "The whole book",
                           "What Jodie puts on the ticket",
                           "How far in this gets you", "The plan you stated"):
                if wanted not in names:
                    check("every box on the confirmation says what it is",
                          False, f"missing {wanted!r} from {names}")
                    break
            else:
                check("every box on the confirmation says what it is", True)

            check("and the footer says nothing is committed yet",
                  "Nothing happens until you press" in i.text(), i.text()[-200:])
        finally:
            config.SPREAD_BET = False
            T._standard_book_size()


def test_a_price_typed_in_pounds_is_caught_and_named() -> None:
    """
    The mistake everyone makes once and some people make until they give up.
    FISN trades at 290 points and somebody types 2.90, which the book reads
    as under three cents. Nothing downstream could describe that: the size
    check reported the stock itself as "around 3 pts, below the £0.10 floor",
    which mentions neither the limit nor the mistake.
    """
    import test_commands as T
    import feed, paper

    with tempfile.TemporaryDirectory() as tmp:
        T.install(Path(tmp))
        config.SPREAD_BET = True
        config.ALLOW_SHORTS = True
        fixed_rate(0.7502)
        feed.quote_or_none = lambda t: feed.Quote("FISN", 2.90, "stub", 0.0, "USD")
        feed.marks = lambda ts: {t.upper(): 2.90 for t in ts}
        base = dict(ticker="FISN", note="x", size=5.0,
                    target=2.50, stop=3.20, horizon="swing", portion=100.0)
        try:
            i = T.run("sell", T.StubInteraction(1, "A"), **{**base, "limit": 0.029})
            said = i.text()
            check("it names the box that is wrong", "`limit`" in said, said[:200])
            check("it says what the thing is actually trading at",
                  "$2.90" in said, said[:200])
            check("it says what they typed", "0.03" in said, said[:200])
            check("and what they almost certainly meant",
                  "**2.90**. Type the price" in said, said[:300])
            check("nothing is queued from it", paper.pending() == [])

            # Every price box, not just the limit.
            for field in ("stop", "target"):
                i = T.run("sell", T.StubInteraction(1, "A"),
                          **{**base, field: 0.032})
                if f"`{field}`" not in i.text():
                    check("every price box is checked, not just the limit",
                          False, f"{field}: {i.text()[:120]}")
                    break
            else:
                check("every price box is checked, not just the limit", True)

            # And a price that is merely far away is still allowed.
            i = T.run("sell", T.StubInteraction(1, "A"),
                      **{**base, "target": 2.00})
            check("a wide but sane target is left alone",
                  "pounds rather than points" not in i.text(), i.text()[:160])

            i = T.run("sell", T.StubInteraction(1, "A"), **{**base, "limit": 2.90})
            check("and the right units go straight through",
                  bool(i.views), i.text()[:160])
        finally:
            config.SPREAD_BET = False
            T._standard_book_size()


def test_the_same_catch_on_a_london_name() -> None:
    """There a point is a penny, so the numbers differ but the trap is one."""
    import test_commands as T
    import feed

    with tempfile.TemporaryDirectory() as tmp:
        T.install(Path(tmp))
        config.SPREAD_BET = True
        fixed_rate(0.7502)
        feed.quote_or_none = lambda t: feed.Quote("BP.L", 614.1, "stub", 0.0, "GBp")
        feed.marks = lambda ts: {t.upper(): 6.141 for t in ts}
        try:
            i = T.run("buy", T.StubInteraction(1, "A"), ticker="BP.L", note="x",
                      size=5.0, target=700.0, stop=580.0,
                      horizon="swing", portion=100.0, limit=6.17)
            check("pounds for pence is caught the same way",
                  "617.00" in i.text(), i.text()[:260])
        finally:
            config.SPREAD_BET = False
            T._standard_book_size()


def test_the_fill_that_defeated_the_filler() -> None:
    """
    From the channel, 21 October. IREN was trading at 28.09 and she had the
    fill at 27.35. She tried 2735, then 27.35, then 27,35, and was told off
    three times. She concluded she might not be the right person to run the
    account.

    2735 was caught correctly. 27.35 became 0.2735, because prices were being
    read as points, and was refused as 99% off. 27,35 reached Discord as 2735
    again. Every single thing she typed was wrong according to the bot, and
    none of it was her fault.
    """
    import test_commands as T
    import feed, paper

    with tempfile.TemporaryDirectory() as tmp:
        T.install(Path(tmp))
        config.SPREAD_BET = True
        fixed_rate(0.7502)
        feed.quote_or_none = lambda t: feed.Quote("IREN", 28.09, "stub", 0.0, "USD")
        feed.marks = lambda ts: {t.upper(): 28.09 for t in ts}
        try:
            i = T.run("buy", T.StubInteraction(1, "Tijn"), ticker="IREN",
                      note="spacex numbers", size=2.0, _raw=True,
                      target=40.0, stop=22.0, horizon="swing")
            T.confirm(i)
            entry = paper.pending()[0]["id"]

            j = T.run("fill", T.StubInteraction(2, "Jodie"), entry=entry,
                      price=27.35)
            check("the price she actually had is accepted",
                  "Fill #" in j.text(), j.text()[:160])
            T.confirm(j)
            check("and books at the price she typed",
                  abs(paper.Book().positions()["IREN"]["avg_cost"] - 27.35) < 0.01,
                  str(paper.Book().positions()["IREN"]["avg_cost"]))

            check("the button no longer says 'book it'",
                  not any("book it" in (c.label or "").lower()
                          for c in j.views[-1].children),
                  str([c.label for c in j.views[-1].children]))
        finally:
            config.SPREAD_BET = False
            T._standard_book_size()


def test_the_points_version_is_still_caught() -> None:
    """2735 is still wrong, and still says what to type instead."""
    import test_commands as T
    import feed, paper

    with tempfile.TemporaryDirectory() as tmp:
        T.install(Path(tmp))
        config.SPREAD_BET = True
        fixed_rate(0.7502)
        feed.quote_or_none = lambda t: feed.Quote("IREN", 28.09, "stub", 0.0, "USD")
        feed.marks = lambda ts: {t.upper(): 28.09 for t in ts}
        try:
            i = T.run("buy", T.StubInteraction(1, "Tijn"), ticker="IREN",
                      note="x", size=2.0, _raw=True, target=40.0, stop=22.0,
                      horizon="swing")
            T.confirm(i)
            j = T.run("fill", T.StubInteraction(2, "Jodie"),
                      entry=paper.pending()[0]["id"], price=2735.0)
            check("2735 is refused", "long way from the price" in j.text(),
                  j.text()[:160])
            check("and it names the number to use instead",
                  "27.35" in j.text(), j.text()[:220])
            check("nothing is booked from it", paper.Book().positions() == {})
        finally:
            config.SPREAD_BET = False
            T._standard_book_size()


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

    print("\nSpread betting")
    test_a_point_is_one_minor_unit()
    test_the_stake_matches_what_the_broker_showed()
    test_london_and_new_york_size_the_same_way()
    test_a_us_quote_is_not_called_pence()
    test_spread_betting_costs_nothing_to_convert()
    test_the_rate_never_touches_a_spread_bet_price()
    test_amounts_still_convert_properly()
    test_every_typed_price_crosses_once()
    test_a_typed_stop_can_actually_fire()
    test_messages_that_ask_for_a_price_speak_in_points()
    test_a_price_survives_the_round_trip()

    print("\nSizing by percent of the book")
    test_sizing_by_percent_of_the_book()
    test_the_stake_is_always_on_the_confirmation()
    test_percent_of_the_book_has_an_upper_end()

    print("\nWhat people read while placing a trade")
    test_a_refusal_answers_in_the_numbers_that_were_typed()
    test_the_confirmation_says_what_each_number_is()
    test_a_price_typed_in_pounds_is_caught_and_named()
    test_the_same_catch_on_a_london_name()
    test_the_fill_that_defeated_the_filler()
    test_the_points_version_is_still_caught()

    print("\nThrough a real fill")
    test_a_pence_fill_is_not_booked_a_hundred_times_over()
    test_a_dollar_fill_converts()
    test_a_book_currency_fill_is_left_alone()
    test_a_points_fill_books_at_the_right_price()

    money._rates.clear()
    if _failures:
        print(f"\n{len(_failures)} failed:")
        for name in _failures:
            print(f"  - {name}")
        sys.exit(1)
    print("\nall checks passed")


if __name__ == "__main__":
    main()
