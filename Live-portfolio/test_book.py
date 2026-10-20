"""
Tests for the book, the queue and the pre-entry checks.

The arithmetic is the product, so it is pinned down here: a pending request
must not touch the book at all, a fill must move cash and shares by exactly the
right amount, costs must land on the right side, a short must make money when
the price falls and cost money every day it is held, and removing an entry from
the middle of the history must leave a book identical to one where it never
happened.

Commission is switched off for the sections testing position arithmetic, so a
wrong number means a wrong calculation rather than an unaccounted fee, and
tested on its own. Shorting is set explicitly wherever it changes the answer.

No network: nothing here asks the feed for anything.

    cd Live-portfolio && ../.venv/bin/python test_book.py
"""

import sys
import time
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import config
import money
import paper
import risk

_failures: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  pass  {name}")
    else:
        print(f"  FAIL  {name}{' — ' + detail if detail else ''}")
        _failures.append(name)


def close_to(a: float, b: float, tol: float = 0.005) -> bool:
    return abs(a - b) <= tol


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


def fresh_book(tmp: Path) -> None:
    _standard_book_size()
    paper._BOOK_FILE = tmp / "state" / "book.json"
    if paper._BOOK_FILE.exists():
        paper._BOOK_FILE.unlink()


def zero_costs() -> None:
    """Costs off, so a test about the arithmetic is only about the arithmetic."""
    config.COMMISSION_PCT_UK       = 0.0
    config.COMMISSION_MIN_UK       = 0.0
    config.COMMISSION_PER_SHARE_US = 0.0
    config.COMMISSION_MIN_US       = 0.0
    config.COMMISSION_FLAT         = 0.0
    config.COMMISSION_MAX_PCT      = 0.0
    config.FX_FEE_PCT              = 0.0
    config.STAMP_DUTY_PCT          = 0.0


def real_costs() -> None:
    """IG's share CFD schedule, as config ships it."""
    config.COMMISSION_PCT_UK       = 0.0010
    config.COMMISSION_MIN_UK       = 10.00
    config.COMMISSION_PER_SHARE_US = 0.02
    config.COMMISSION_MIN_US       = 15.00
    config.COMMISSION_FLAT         = 0.0
    config.COMMISSION_MAX_PCT      = 0.0
    config.FX_FEE_PCT              = 0.008
    config.STAMP_DUTY_PCT          = 0.0


def ask(user_id, ticker, side, qty, request_price=100.0, name="Tester", **kw):
    return paper.request(user_id=user_id, user_name=name, ticker=ticker,
                         side=side, quantity=qty, request_price=request_price, **kw)


def trade(user_id, ticker, side, qty, price, name="Tester", benchmark=500.0, **kw):
    """Request and fill in one go, for tests about the book rather than the queue."""
    entry = ask(user_id, ticker, side, qty, kw.pop("request_price", price), name, **kw)
    return paper.fill(entry["id"], price, "Filler", benchmark)


# ── The queue ─────────────────────────────────────────────────────────────────

def test_queue(tmp: Path) -> None:
    print("\nthe queue")
    fresh_book(tmp); zero_costs()

    entry = ask(1, "AAA", "BUY", 10, 100.0, name="Alice")
    check("a request starts pending", entry["status"] == paper.PENDING)
    check("it records the market at the time it was asked",
          close_to(entry["request_price"], 100.0))
    check("it is on the queue", len(paper.pending()) == 1)
    check("it is on that member's queue", len(paper.pending(1)) == 1)

    # The whole point: asking for something is not owning it.
    account = paper.Book()
    check("a pending request leaves cash alone",
          close_to(account.cash, config.STARTING_CASH), f"{account.cash}")
    check("a pending request is not a position", account.positions() == {})
    check("a pending request is not a filled trade", account.trades == 0)
    check("it does not count towards the standings",
          close_to(account.equity(), config.STARTING_CASH))

    filled = paper.fill(entry["id"], 101.0, "Filler")
    check("filling marks it filled", filled["status"] == paper.FILLED)
    check("the fill price is what she reported", close_to(filled["fill_price"], 101.0))
    check("the request price is kept alongside it",
          close_to(filled["request_price"], 100.0))
    check("it records who filled it", filled["filled_by"] == "Filler")

    account = paper.Book()
    check("now the cash has moved",
          close_to(account.cash, config.STARTING_CASH - 1_010), f"{account.cash}")
    check("now there is a position", close_to(account.position_size("AAA"), 10))
    check("cost basis is the fill, not the request",
          close_to(account.positions()["AAA"]["avg_cost"], 101.0))
    check("the queue is empty again", paper.pending() == [])

    try:
        paper.fill(entry["id"], 102.0, "Filler")
        check("filling twice is refused", False, "it filled again")
    except paper.TradeError as e:
        check("filling twice is refused", "already filled" in str(e), str(e))


def test_cancel_and_reject(tmp: Path) -> None:
    print("\ncancelling and rejecting")
    fresh_book(tmp); zero_costs()

    a = ask(1, "AAA", "BUY", 10, 100.0, name="Alice")
    paper.cancel_request(a["id"], 1)
    check("cancelling clears it from the queue", paper.pending() == [])
    check("a cancelled request never touched the book",
          paper.Book().trades == 0
          and close_to(paper.Book().cash, config.STARTING_CASH))

    b = ask(1, "BBB", "BUY", 10, 100.0, name="Alice")
    try:
        paper.cancel_request(b["id"], 2)
        check("you cannot cancel someone else's request", False)
    except paper.TradeError as e:
        check("you cannot cancel someone else's request", "someone else" in str(e))
    paper.cancel_request(b["id"], 2, force=True)
    check("the filler can cancel it for them", paper.pending() == [])

    c = ask(1, "CCC", "SELL", 10, 100.0, name="Alice")
    rejected = paper.reject(c["id"], "Filler", "halted, no fill")
    check("rejecting clears the queue", paper.pending() == [])
    check("the reason is kept", rejected["reject_reason"] == "halted, no fill")
    check("a rejected request never touched the book",
          paper.Book().trades == 0)

    try:
        paper.reject(c["id"], "Filler")
        check("rejecting twice is refused", False)
    except paper.TradeError:
        check("rejecting twice is refused", True)

    d = ask(1, "DDD", "BUY", 10, 100.0, name="Alice")
    paper.reject(d["id"], "Filler")
    check("a reason is not required", True)

    # The queue is a working list, not a dumping ground.
    original = config.MAX_PENDING_PER_USER
    config.MAX_PENDING_PER_USER = 2
    try:
        fresh_book(tmp)
        ask(1, "E1", "BUY", 1, 100.0)
        ask(1, "E2", "BUY", 1, 100.0)
        try:
            ask(1, "E3", "BUY", 1, 100.0)
            check("too many pending requests is refused", False, "it queued")
        except paper.TradeError as e:
            check("too many pending requests is refused", "waiting" in str(e))
    finally:
        config.MAX_PENDING_PER_USER = original


def test_fill_rechecks(tmp: Path) -> None:
    print("\nfilling re-checks the book as it stands")
    fresh_book(tmp); zero_costs()
    original = config.MAX_ORDER_USD
    config.MAX_ORDER_USD = 10**9
    try:
        # Two large requests that are each affordable alone, but not together.
        a = ask(1, "AAA", "BUY", 700, 100.0, name="Alice")
        b = ask(1, "BBB", "BUY", 700, 100.0, name="Alice")
        paper.fill(a["id"], 100.0, "Filler")
        try:
            paper.fill(b["id"], 100.0, "Filler")
            check("the second fill is refused once the cash is gone", False, "it filled")
        except paper.TradeError as e:
            check("the second fill is refused once the cash is gone",
                  "cash" in str(e), str(e))
        check("the refused fill left it pending",
              len(paper.pending(1)) == 1, f"{paper.pending(1)}")
        check("and left the book alone",
              close_to(paper.Book().position_size("BBB"), 0))
    finally:
        config.MAX_ORDER_USD = original

    try:
        paper.fill(9_999, 100.0, "Filler")
        check("filling an unknown id is refused", False)
    except paper.TradeError as e:
        check("filling an unknown id is refused", "No entry" in str(e))

    fresh_book(tmp)
    a = ask(1, "AAA", "BUY", 10, 100.0)
    try:
        paper.fill(a["id"], -5.0, "Filler")
        check("a negative fill price is refused", False)
    except paper.TradeError:
        check("a negative fill price is refused", True)


# ── Position arithmetic ───────────────────────────────────────────────────────

def test_buy_and_sell(tmp: Path) -> None:
    print("\nbuying and selling")
    fresh_book(tmp); zero_costs()

    trade(1, "AAA", "BUY", 50, 100.0)
    acct = paper.Book()
    check("cash falls by exactly quantity times price",
          close_to(acct.cash, config.STARTING_CASH - 5_000), f"{acct.cash}")
    check("the position is the shares bought", close_to(acct.position_size("AAA"), 50))
    check("nothing is realised yet", close_to(acct.realized, 0.0))

    trade(1, "AAA", "SELL", 50, 120.0)
    acct = paper.Book()
    check("closing removes the position", acct.positions() == {})
    check("realised P&L is the move times the shares",
          close_to(acct.realized, 1_000.0), f"{acct.realized}")
    check("cash is the starting cash plus the gain",
          close_to(acct.cash, config.STARTING_CASH + 1_000), f"{acct.cash}")

    fresh_book(tmp)
    trade(2, "BBB", "BUY", 10, 50.0)
    trade(2, "BBB", "SELL", 10, 40.0)
    check("a loss is realised negative",
          close_to(paper.Book().realized, -100.0), f"{paper.Book().realized}")


def test_averaging_and_partial(tmp: Path) -> None:
    print("\naveraging and partial closes")
    fresh_book(tmp); zero_costs()

    trade(1, "CCC", "BUY", 100, 10.0)
    trade(1, "CCC", "BUY", 100, 20.0)
    acct = paper.Book()
    check("the position is the sum", close_to(acct.position_size("CCC"), 200))
    check("average cost is the weighted mean",
          close_to(acct.positions()["CCC"]["avg_cost"], 15.0),
          f"{acct.positions()['CCC']['avg_cost']}")

    trade(1, "CCC", "SELL", 50, 30.0)
    acct = paper.Book()
    check("a partial close leaves the rest", close_to(acct.position_size("CCC"), 150))
    check("it realises only that fraction",
          close_to(acct.realized, (30.0 - 15.0) * 50), f"{acct.realized}")
    check("average cost is untouched by a partial close",
          close_to(acct.positions()["CCC"]["avg_cost"], 15.0))

    fresh_book(tmp)
    trade(1, "DDD", "BUY", 300, 10.0)
    trade(1, "DDD", "BUY", 100, 20.0)
    check("the weighting follows the sizes, not the count",
          close_to(paper.Book().positions()["DDD"]["avg_cost"], 12.5),
          f"{paper.Book().positions()['DDD']['avg_cost']}")


# ── Costs ─────────────────────────────────────────────────────────────────────

def test_costs(tmp: Path) -> None:
    """
    IG's share CFD schedule: a percentage with a floor on UK names, per share
    with a floor on US ones, and conversion on anything not in book currency.
    """
    print("\ncommission and conversion")
    fresh_book(tmp); real_costs()
    money._rates.clear()
    money._rates[("USD", "GBP")] = (0.75, time.time())

    # UK: 0.10% of consideration, floored at £10.
    check("a UK trade pays a percentage of what it is worth",
          close_to(paper.commission(1_000, 100.0, "GBP"), 100.0),
          f"{paper.commission(1_000, 100.0, 'GBP')}")
    check("and a small UK trade pays the floor instead",
          close_to(paper.commission(10, 100.0, "GBP"), 10.0),
          f"{paper.commission(10, 100.0, 'GBP')}")
    check("a pence quote is the same market, so the same schedule",
          close_to(paper.commission(1_000, 100.0, "GBp"),
                   paper.commission(1_000, 100.0, "GBP")))

    # US: 2c a share, floored at $15, both converted into book money.
    check("a US trade pays per share, converted",
          close_to(paper.commission(1_000, 100.0, "USD"), 20.0 * 0.75),
          f"{paper.commission(1_000, 100.0, 'USD')}")
    check("and a small US trade pays the converted floor",
          close_to(paper.commission(10, 100.0, "USD"), 15.0 * 0.75),
          f"{paper.commission(10, 100.0, 'USD')}")

    # Conversion: both ways, and much the larger of the two.
    check("nothing is converted when it is already book money",
          close_to(paper.fx_fee(1_000, 100.0, "GBP"), 0.0))
    check("a US trade pays conversion on its whole value",
          close_to(paper.fx_fee(1_000, 100.0, "USD"), 100_000 * 0.008),
          f"{paper.fx_fee(1_000, 100.0, 'USD')}")
    check("conversion is charged on the way out too",
          close_to(paper.reg_fees("SELL", 1_000, 100.0, "USD"), 800.0))
    check("and it dwarfs the commission beside it",
          paper.fx_fee(1_000, 100.0, "USD")
          > 10 * paper.commission(1_000, 100.0, "USD"))

    # A CFD is not a transfer of title, so no stamp duty either way.
    check("a CFD buy pays no stamp duty",
          close_to(paper.reg_fees("BUY", 1_000, 100.0, "GBP"), 0.0))
    original_stamp = config.STAMP_DUTY_PCT
    config.STAMP_DUTY_PCT = 0.005
    try:
        check("but the arithmetic is there if an account ever pays it",
              close_to(paper.reg_fees("BUY", 1_000, 100.0, "GBP"), 500.0))
        check("and it lands on purchases only",
              close_to(paper.reg_fees("SELL", 1_000, 100.0, "GBP"), 0.0))
    finally:
        config.STAMP_DUTY_PCT = original_stamp

    # Through the book.
    comm = paper.commission(100, 50.0, "GBP")
    trade(1, "EEE", "BUY", 100, 50.0)
    acct = paper.Book()
    check("a buy costs the value plus commission",
          close_to(acct.cash, config.STARTING_CASH - 5_000 - comm), f"{acct.cash}")
    check("commission is tracked", close_to(acct.fees, comm))
    check("average cost stays the clean price",
          close_to(acct.positions()["EEE"]["avg_cost"], 50.0))

    trade(1, "EEE", "SELL", 100, 50.0)
    acct = paper.Book()
    check("a flat round trip loses both commissions",
          close_to(acct.cash, config.STARTING_CASH - comm * 2 - acct.reg_fees),
          f"{acct.cash}")
    check("realised P&L is net of every cost",
          close_to(acct.realized, -(comm * 2 + acct.reg_fees)), f"{acct.realized}")

    zero_costs()
    check("costs can be switched off entirely",
          close_to(paper.commission(100, 50.0, "GBP"), 0.0)
          and close_to(paper.reg_fees("SELL", 100, 50.0, "USD"), 0.0))
    real_costs()


def test_a_record_needs_the_right_sign(tmp: Path) -> None:
    """
    The first trade used to become both the best and the worst, because the
    only test was whether anything was there yet. One winning trade was
    posted as the biggest loss, with its profit beside it.
    """
    print("\nrecords need the right sign")
    fresh_book(tmp); zero_costs()

    trade(1, "WIN", "BUY", 100, 10.0, name="Ava")
    trade(1, "WIN", "SELL", 100, 12.0, name="Ava")
    r = paper.records()
    check("one winner is the biggest win",
          r["biggest_win"] and r["biggest_win"]["value"] > 0,
          str(r["biggest_win"]))
    check("and there is no biggest loss yet",
          r["biggest_loss"] is None, str(r["biggest_loss"]))

    trade(1, "LOSE", "BUY", 100, 10.0, name="Ava")
    trade(1, "LOSE", "SELL", 100, 8.0, name="Ava")
    r = paper.records()
    check("a real loser takes the loss record",
          r["biggest_loss"] and r["biggest_loss"]["ticker"] == "LOSE"
          and r["biggest_loss"]["value"] < 0, str(r["biggest_loss"]))
    check("and the winner keeps the win record",
          r["biggest_win"]["ticker"] == "WIN", str(r["biggest_win"]))
    check("the two are different trades",
          r["biggest_win"]["id"] != r["biggest_loss"]["id"])

    real_costs()


def test_overnight_funding(tmp: Path) -> None:
    """
    A CFD long is a borrowed position, so it costs money to hold. A cash
    account would not pay this, and it is the cost people most often forget
    exists at all.
    """
    print("\novernight funding")
    long_rate  = paper.funding_rate("BUY")
    short_rate = paper.funding_rate("SELL")
    check("a long pays the benchmark plus the admin fee",
          close_to(long_rate, config.BENCHMARK_RATE + config.OVERNIGHT_ADMIN_PCT),
          f"{long_rate}")
    check("holding a long is not free, unlike in a cash account",
          long_rate > 0, f"{long_rate}")
    check("a short has the admin fee taken off the benchmark",
          close_to(short_rate,
                   max(0.0, config.OVERNIGHT_ADMIN_PCT - config.BENCHMARK_RATE)),
          f"{short_rate}")
    check("and it never pays the book to be short",
          short_rate >= 0, f"{short_rate}")


# ── Shorting and borrow ───────────────────────────────────────────────────────

def test_shorting(tmp: Path) -> None:
    print("\nshorting")
    fresh_book(tmp); zero_costs()
    original = config.ALLOW_SHORTS
    config.ALLOW_SHORTS = True
    try:
        trade(1, "SSS", "SELL", 100, 50.0)
        acct = paper.Book()
        check("selling what you do not hold opens a short",
              close_to(acct.position_size("SSS"), -100))
        check("a short credits cash rather than spending it",
              close_to(acct.cash, config.STARTING_CASH + 5_000))
        check("a short is worth less as the price rises",
              acct.equity({"SSS": 60.0}) < acct.equity({"SSS": 40.0}))
        check("it shows up as a short", list(acct.shorts()) == ["SSS"])

        trade(1, "SSS", "BUY", 100, 40.0)
        acct = paper.Book()
        check("buying back closes the short", acct.positions() == {})
        check("a short that fell realises a gain",
              close_to(acct.realized, 1_000.0), f"{acct.realized}")

        fresh_book(tmp)
        trade(2, "SSS", "SELL", 100, 50.0)
        trade(2, "SSS", "BUY", 100, 60.0)
        check("a short that rose realises a loss",
              close_to(paper.Book().realized, -1_000.0))

        fresh_book(tmp)
        trade(3, "XXX", "BUY", 100, 10.0)
        trade(3, "XXX", "SELL", 150, 20.0)
        acct = paper.Book()
        check("a sell past a long crosses into a short",
              close_to(acct.position_size("XXX"), -50))
        check("it realises the long's gain only on what it closed",
              close_to(acct.realized, 1_000.0), f"{acct.realized}")
        check("the new short is based at the crossing price",
              close_to(acct.positions()["XXX"]["avg_cost"], 20.0))

        config.ALLOW_SHORTS = False
        fresh_book(tmp)
        entry = ask(4, "SSS", "SELL", 10, 50.0)
        try:
            paper.fill(entry["id"], 50.0, "Filler")
            check("with shorts off the fill is refused", False, "it filled")
        except paper.TradeError as e:
            check("with shorts off the fill is refused", "shorting is off" in str(e))
    finally:
        config.ALLOW_SHORTS = original


def test_borrow(tmp: Path) -> None:
    print("\nshort borrow cost")
    fresh_book(tmp); zero_costs()
    original = config.ALLOW_SHORTS
    config.ALLOW_SHORTS = True
    try:
        check("every name charges the one rate",
              close_to(paper.borrow_rate("ANY"), config.DEFAULT_BORROW_RATE))
        original_rate = config.DEFAULT_BORROW_RATE
        config.DEFAULT_BORROW_RATE = 0.50

        trade(1, "HTB", "SELL", 100, 20.0)
        cash_before = paper.Book().cash

        charges = paper.accrue_borrow({"HTB": 20.0})
        check("a day's borrow is charged", len(charges) == 1, f"{charges}")
        # 100 shares x $20 x 50% / 365 = $2.74 a day.
        check("the amount follows the rate and the position",
              close_to(charges[0]["amount"], 100 * 20 * 0.50 / 365, 0.02),
              f"{charges[0]['amount']}")
        check("it comes out of cash",
              close_to(paper.Book().cash, cash_before - charges[0]["amount"]))
        check("it is tracked separately",
              close_to(paper.Book().borrow, charges[0]["amount"]))
        check("it reduces realised P&L",
              paper.Book().realized < 0)

        check("running it again the same day charges nothing",
              paper.accrue_borrow({"HTB": 20.0}) == [])

        # A long is never charged borrow.
        fresh_book(tmp)
        trade(2, "LONG", "BUY", 100, 20.0)
        check("a long position is not charged borrow",
              paper.accrue_borrow({"LONG": 20.0}) == [])

        # If the bot was down for days, the missed days are caught up.
        fresh_book(tmp)
        config.DEFAULT_BORROW_RATE = 0.50
        trade(3, "HTB", "SELL", 100, 20.0)
        with paper._lock:
            data = paper.load()
            data["last_borrow_date"] = (date.today() - timedelta(days=4)).isoformat()
            paper.save(data)
        charges = paper.accrue_borrow({"HTB": 20.0})
        check("days missed while down are caught up",
              charges and charges[0]["days"] == 4, f"{charges}")
        check("the charge scales with the days",
              close_to(charges[0]["amount"], 100 * 20 * 0.50 / 365 * 4, 0.05),
              f"{charges[0]['amount']}")

    finally:
        config.ALLOW_SHORTS = original
        config.DEFAULT_BORROW_RATE = original_rate


# ── Snapshots, drawdown, benchmark ────────────────────────────────────────────

def test_snapshots_and_drawdown(tmp: Path) -> None:
    print("\nsnapshots, drawdown and the benchmark")
    fresh_book(tmp); zero_costs()

    trade(1, "AAA", "BUY", 100, 100.0, name="Alice")
    check("one snapshot a day is taken for the book",
          paper.snapshot({"AAA": 100.0}, 500.0) == 1)
    trade(2, "AAA", "BUY", 1, 100.0, name="Bob")
    check("a second member does not add a second row",
          paper.snapshot({"AAA": 100.0}, 500.0) == 0)
    check("running it again the same day takes none",
          paper.snapshot({"AAA": 100.0}, 500.0) == 0)
    curve = paper.equity_curve()
    check("the curve has one row for the book", len(curve) == 1, f"{curve}")
    check("it records the equity",
          close_to(curve[0]["equity"], config.STARTING_CASH), f"{curve[0]}")
    check("it records the benchmark alongside",
          close_to(curve[0]["benchmark"], 500.0))

    # Build a history by hand: up, then down, then partway back.
    with paper._lock:
        data = paper.load()
        data["snapshots"] = []
        base = datetime.now(timezone.utc).date()
        for i, equity in enumerate([100_000, 120_000, 90_000, 110_000]):
            data["snapshots"].append({
                "date":      (base - timedelta(days=3 - i)).isoformat(),
                "equity":    equity,
                "benchmark": 500.0,
            })
        paper.save(data)

    dd = paper.max_drawdown()
    check("drawdown finds the worst peak-to-trough",
          close_to(dd["pct"], 25.0), f"{dd}")
    check("and its size in dollars", close_to(dd["amount"], 30_000), f"{dd}")
    check("it counts the days it has", dd["days"] == 4, f"{dd}")

    dd = paper.max_drawdown(current_equity=60_000)
    check("the current equity extends the series",
          close_to(dd["pct"], 50.0), f"{dd}")

    check("with fewer than two points there is no drawdown to report",
          paper.max_drawdown()["pct"] >= 0.0)

    # Benchmark is measured from the member's first fill, not a fixed date.
    bench = paper.benchmark_return(550.0)
    check("the benchmark return is measured from the first fill",
          bench is not None and close_to(bench, 10.0), f"{bench}")
    check("with no benchmark price there is no figure",
          paper.benchmark_return(None) is None)
    check("the baseline is the book's first filled trade, not a member's",
          paper.benchmark_return(550.0) is not None)

    # If the benchmark could not be priced when the first trade filled, the
    # baseline has to come from the next fill that did have one — otherwise one
    # feed hiccup costs that member their benchmark for good.
    fresh_book(tmp)
    blind = ask(7, "AAA", "BUY", 1, 10.0, name="Unlucky")
    paper.fill(blind["id"], 10.0, "Filler", None)
    check("a fill with no benchmark price leaves no baseline",
          paper.benchmark_return(550.0) is None)
    later = ask(7, "AAA", "BUY", 1, 10.0, name="Unlucky")
    paper.fill(later["id"], 10.0, "Filler", 500.0)
    bench = paper.benchmark_return(550.0)
    check("a later priced fill supplies the baseline",
          bench is not None and close_to(bench, 10.0), f"{bench}")

    summary = paper.book_summary({"AAA": 100.0}, 550.0)
    check("the book summary carries the benchmark",
          summary["benchmark"] is not None, f"{summary}")
    check("and the book's own return", "pnl_pct" in summary)


# ── Holding period, plan, review ──────────────────────────────────────────────

def test_holding_and_review(tmp: Path) -> None:
    print("\nholding period and review")
    fresh_book(tmp); zero_costs()

    # A winner held briefly and a loser held a long time — the classic pattern.
    trade(1, "WIN", "BUY", 100, 10.0, name="Alice", note="cheap on the dip")
    trade(1, "LOSE", "BUY", 100, 50.0, name="Alice", note="chasing it")
    with paper._lock:
        data = paper.load()
        now  = datetime.now(timezone.utc)
        for e in data["entries"]:
            if e["ticker"] == "WIN":
                e["filled_at"] = (now - timedelta(days=2)).isoformat()
            if e["ticker"] == "LOSE":
                e["filled_at"] = (now - timedelta(days=40)).isoformat()
        paper.save(data)

    trade(1, "WIN", "SELL", 100, 20.0, name="Alice", note="target hit")
    trade(1, "LOSE", "SELL", 100, 40.0, name="Alice", note="finally cut it")
    trade(1, "OPEN", "BUY", 100, 10.0, name="Alice", note="holding")

    stats = paper.closed_stats(1)
    check("only closing trades count as closed", stats["closed"] == 2, f"{stats['closed']}")
    check("the win and the loss are counted",
          stats["wins"] == 1 and stats["losses"] == 1)
    check("the hit rate is right", close_to(stats["win_rate"], 50.0))
    check("the average win is right", close_to(stats["avg_win"], 1_000.0))
    check("the average loss is right", close_to(stats["avg_loss"], -1_000.0))
    check("the winner's holding period is recorded",
          1.5 < stats["hold_wins"] < 2.5, f"{stats['hold_wins']}")
    check("the loser's is much longer",
          stats["hold_losses"] > 35, f"{stats['hold_losses']}")
    check("best and worst are identified",
          stats["best"]["ticker"] == "WIN" and stats["worst"]["ticker"] == "LOSE")
    check("the note is carried for reading back",
          stats["best"]["note"] == "target hit")
    check("the open position is counted apart", stats["open"] == 1)

    mine = {n["ticker"]: n for n in paper.by_ticker({"OPEN": 15.0}, 1)}
    check("a member's own closed winner is credited to them",
          close_to(mine["WIN"]["realized"], 1_000.0), f"{mine['WIN']}")
    check("an open position is NOT credited to them — it is the book's",
          close_to(mine["OPEN"]["unrealized"], 0.0), f"{mine['OPEN']}")

    book = {n["ticker"]: n for n in paper.by_ticker({"OPEN": 15.0})}
    check("the book's view does carry the unrealised",
          close_to(book["OPEN"]["unrealized"], 500.0), f"{book['OPEN']}")
    check("names are ranked best first",
          paper.by_ticker({"OPEN": 15.0})[0]["ticker"] == "WIN")

    fresh_book(tmp)
    trade(5, "ONLY", "BUY", 10, 10.0)
    stats = paper.closed_stats(5)
    check("a book with nothing closed reports no closed trades",
          stats["closed"] == 0 and stats["wins"] == 0)


def test_slippage(tmp: Path) -> None:
    print("\nexecution slippage")
    fresh_book(tmp); zero_costs()

    # Asked at 100, got 102 — two percent worse on a buy.
    e = ask(1, "AAA", "BUY", 10, 100.0, name="Alice")
    paper.fill(e["id"], 102.0, "Filler")
    stats = paper.closed_stats(1)
    check("a buy filled higher is worse",
          close_to(stats["slippage"], 2.0, 0.01), f"{stats['slippage']}")

    # On a sell, filling lower is the one that hurts.
    fresh_book(tmp)
    trade(2, "BBB", "BUY", 10, 100.0)
    e = ask(2, "BBB", "SELL", 10, 100.0)
    paper.fill(e["id"], 98.0, "Filler")
    stats = paper.closed_stats(2)
    check("a sell filled lower is also worse", stats["slippage"] > 0,
          f"{stats['slippage']}")

    fresh_book(tmp)
    e = ask(3, "CCC", "BUY", 10, 100.0)
    paper.fill(e["id"], 98.0, "Filler")
    check("filling better than asked shows as negative",
          paper.closed_stats(3)["slippage"] < 0,
          f"{paper.closed_stats(3)['slippage']}")


def test_plan_adherence(tmp: Path) -> None:
    print("\nplan adherence")
    fresh_book(tmp); zero_costs()

    # Said target 20, actually took 20.
    trade(1, "KEPT", "BUY", 10, 10.0, name="Alice", target=20.0, stop=8.0)
    trade(1, "KEPT", "SELL", 10, 20.5, name="Alice")
    # Said stop 45, actually cut at 38 — well past it.
    trade(1, "BROKE", "BUY", 10, 50.0, name="Alice", target=60.0, stop=45.0)
    trade(1, "BROKE", "SELL", 10, 38.0, name="Alice")
    # Said both, closed in between for no stated reason.
    trade(1, "DRIFT", "BUY", 10, 30.0, name="Alice", target=40.0, stop=25.0)
    trade(1, "DRIFT", "SELL", 10, 32.0, name="Alice")
    # Still open.
    trade(1, "LIVE", "BUY", 10, 10.0, name="Alice", target=15.0, stop=8.0)

    plans   = paper.plan_adherence(1, {"LIVE": 12.0})
    verdict = {p["ticker"]: p["verdict"] for p in plans}
    check("every planned trade is reported", len(plans) == 4, f"{verdict}")
    check("hitting the target is recognised",
          verdict.get("KEPT") == "target reached", f"{verdict}")
    check("blowing through the stop is recognised",
          verdict.get("BROKE") == "stopped out", f"{verdict}")
    check("closing between target and stop is off-plan",
          verdict.get("DRIFT") == "closed off-plan", f"{verdict}")
    check("an open position is still open",
          verdict.get("LIVE") == "still open", f"{verdict}")

    broke = next(p for p in plans if p["ticker"] == "BROKE")
    check("the stated stop and the real exit are both kept",
          close_to(broke["stop"], 45.0) and close_to(broke["exit"], 38.0), f"{broke}")

    fresh_book(tmp)
    trade(2, "NOPLAN", "BUY", 10, 10.0)
    check("trades with no plan are not reported", paper.plan_adherence(2) == [])


# ── Other entries ─────────────────────────────────────────────────────────────

def test_r_multiple(tmp: Path) -> None:
    """
    The result in units of what was risked. Only computable because the stop is
    captured at entry, and the one number that makes a win on a tight stop
    comparable with a win on a wide one.
    """
    print("\nR-multiples")
    fresh_book(tmp); zero_costs()

    # Long: in at 100, stop 90 -> 10 of risk. Out at 130 is +3R.
    trade(1, "AAA", "BUY", 10, 100.0, name="Alice", target=130.0, stop=90.0)
    trade(1, "AAA", "SELL", 10, 130.0, name="Alice")
    # Long that respected its stop: in 50, stop 45, out 45 is -1R.
    trade(1, "BBB", "BUY", 10, 50.0, name="Alice", target=70.0, stop=45.0)
    trade(1, "BBB", "SELL", 10, 45.0, name="Alice")
    # Long that blew through it: in 50, stop 45, out 35 is -3R.
    trade(1, "CCC", "BUY", 10, 50.0, name="Alice", target=70.0, stop=45.0)
    trade(1, "CCC", "SELL", 10, 35.0, name="Alice")

    by = {p["ticker"]: p for p in paper.plan_adherence(1)}
    check("a 3:1 winner is +3R", close_to(by["AAA"]["r_multiple"], 3.0, 0.01),
          f"{by['AAA']['r_multiple']}")
    check("a trade stopped where it said is -1R",
          close_to(by["BBB"]["r_multiple"], -1.0, 0.01), f"{by['BBB']['r_multiple']}")
    check("blowing through the stop shows worse than -1R",
          close_to(by["CCC"]["r_multiple"], -3.0, 0.01), f"{by['CCC']['r_multiple']}")

    # Short: in at 100, stop 110 -> 10 of risk. Covered at 80 is +2R.
    fresh_book(tmp)
    original = config.ALLOW_SHORTS
    config.ALLOW_SHORTS = True
    try:
        trade(2, "SSS", "SELL", 10, 100.0, name="Bob", target=80.0, stop=110.0)
        trade(2, "SSS", "BUY", 10, 80.0, name="Bob")
        by = {p["ticker"]: p for p in paper.plan_adherence(2)}
        check("a short that fell is a positive R",
              close_to(by["SSS"]["r_multiple"], 2.0, 0.01), f"{by['SSS']['r_multiple']}")
    finally:
        config.ALLOW_SHORTS = original

    # No stop, no R — nothing to measure the result against.
    fresh_book(tmp)
    trade(3, "DDD", "BUY", 10, 10.0, target=20.0)
    trade(3, "DDD", "SELL", 10, 20.0)
    rows = paper.plan_adherence(3)
    check("without a stop there is no R", rows and rows[0]["r_multiple"] is None,
          f"{rows}")


def test_expectancy_and_sizing(tmp: Path) -> None:
    print("\nexpectancy, profit factor and position size")
    fresh_book(tmp); zero_costs()

    # Two winners of +100, one loser of -100.
    for tk, out in (("W1", 110.0), ("W2", 110.0), ("L1", 90.0)):
        trade(1, tk, "BUY", 10, 100.0, name="Alice")
        trade(1, tk, "SELL", 10, out, name="Alice")

    stats = paper.closed_stats(1)
    check("expectancy is the mean of the closed trades",
          close_to(stats["expectancy"], (100 + 100 - 100) / 3), f"{stats['expectancy']}")
    check("profit factor is gross win over gross loss",
          close_to(stats["profit_factor"], 2.0), f"{stats['profit_factor']}")
    check("a high hit rate does not imply a good expectancy",
          stats["win_rate"] > 60 and stats["expectancy"] > 0)

    # A losing book with a winning hit rate — the case the metric exists for.
    fresh_book(tmp)
    for tk in ("A", "B", "C"):
        trade(2, tk, "BUY", 10, 100.0, name="Bob")
        trade(2, tk, "SELL", 10, 101.0, name="Bob")       # +10 each
    trade(2, "D", "BUY", 10, 100.0, name="Bob")
    trade(2, "D", "SELL", 10, 90.0, name="Bob")           # -100
    stats = paper.closed_stats(2)
    check("75% winners can still be negative expectancy",
          close_to(stats["win_rate"], 75.0) and stats["expectancy"] < 0,
          f"{stats['win_rate']}% / {stats['expectancy']}")
    check("and a profit factor under 1",
          stats["profit_factor"] < 1.0, f"{stats['profit_factor']}")

    # Sizing is recorded on risk going on, not on closing.
    fresh_book(tmp)
    trade(3, "AAA", "BUY", 100, 100.0, name="Cara")        # 10,000 of 100,000
    acct = paper.Book()
    sizes = acct.size_pct_by_trade
    check("a sizing figure is recorded for the entry", len(sizes) == 1, f"{sizes}")
    check("it is the share of the book at the time",
          close_to(list(sizes.values())[0], 10.0, 0.1), f"{sizes}")

    trade(3, "AAA", "SELL", 100, 100.0, name="Cara")
    check("closing is not a sizing decision",
          len(paper.Book().size_pct_by_trade) == 1,
          f"{paper.Book().size_pct_by_trade}")

    fresh_book(tmp)
    for qty in (20, 50, 200):
        trade(4, f"T{qty}", "BUY", qty, 100.0, name="Dee")
    stats = paper.closed_stats(4)
    check("the spread of sizes is reported",
          stats["size_min"] < stats["size_median"] < stats["size_max"],
          f"{stats['size_min']} {stats['size_median']} {stats['size_max']}")
    check("an uneven book shows a wide range",
          stats["size_max"] > 15, f"{stats['size_max']}")
    check("they are counted", stats["sized_trades"] == 3)


def test_real_costs_and_reconciling(tmp: Path) -> None:
    """
    The trades are real, so the costs are knowable. A formula should only ever
    be a fallback for when nobody looked them up — and the real account must
    always be able to settle the argument.
    """
    print("\nreal costs and reconciling")
    fresh_book(tmp); real_costs()

    # Estimated: no cost given, so the formula fills in and says so.
    e = ask(1, "AAA", "BUY", 100, 50.0, name="Alice")
    f = paper.fill(e["id"], 50.0, "Jodie", 600.0)
    check("without a cost it estimates", f["costs_actual"] is False)
    check("the estimate is non-zero", f["commission"] > 0)
    check("the book tracks how much was guessed",
          paper.Book().estimated_costs > 0, f"{paper.Book().estimated_costs}")

    # Actual: the number off the confirmation wins outright.
    e = ask(1, "BBB", "BUY", 100, 50.0, name="Alice")
    f = paper.fill(e["id"], 50.0, "Jodie", 600.0, 3.47)
    check("a supplied cost is marked as real", f["costs_actual"] is True)
    check("it is used exactly, not adjusted",
          close_to(f["commission"], 3.47) and close_to(f["reg_fees"], 0.0), f"{f}")

    book = paper.Book()
    check("a real cost does not count as estimated",
          close_to(book.estimated_costs,
                   book.fees + book.reg_fees - 3.47), f"{book.estimated_costs}")

    # Reconciling: the account settles it.
    before = paper.Book().cash
    paper.record_adjustment(user_id=9, user_name="Jodie", amount=-12.50,
                            reason="broker took more than we guessed")
    after = paper.Book()
    check("an adjustment moves the cash",
          close_to(after.cash, before - 12.50), f"{after.cash}")
    check("it shows in realised P&L too",
          close_to(after.adjustments, -12.50), f"{after.adjustments}")
    check("it belongs to the book, not a person",
          "9" not in paper.members(), f"{paper.members()}")

    paper.record_adjustment(user_id=9, user_name="Jodie", amount=+4.00)
    check("it works in both directions",
          close_to(paper.Book().adjustments, -8.50),
          f"{paper.Book().adjustments}")

    try:
        paper.record_adjustment(user_id=9, user_name="Jodie", amount=0)
        check("a zero adjustment is refused", False)
    except paper.TradeError as err:
        check("a zero adjustment is refused", "nothing to adjust" in str(err))

    check("an adjustment does not touch any position",
          close_to(paper.Book().position_size("AAA"), 100))
    zero_costs()


def test_reconciliation_reminder(tmp: Path) -> None:
    """
    The book only knows what it was told, so it has to admit how long it is
    since anyone checked that against the account.
    """
    print("\nstaying square with the account")
    fresh_book(tmp); zero_costs()

    days, drift = paper.reconciliation_age()
    check("a book with nothing in it is not nagged", days is None, f"{days}")
    check("and nothing is due", paper.reconcile_due() is False)

    trade(1, "AAA", "BUY", 10, 100.0, name="Alice")
    days, drift = paper.reconciliation_age()
    check("once there are entries, the age is measured", days == 0, f"{days}")
    check("a fresh book is not overdue", paper.reconcile_due() is False)

    # Age the first entry past the threshold.
    with paper._lock:
        data = paper.load()
        old  = (datetime.now(timezone.utc)
                - timedelta(days=config.RECONCILE_EVERY_DAYS + 2)).isoformat()
        for e in data["entries"]:
            e["filled_at"] = e["requested_at"] = old
        paper.save(data)
    days, _ = paper.reconciliation_age()
    check("an old book is flagged as overdue",
          paper.reconcile_due() is True, f"{days} days")

    paper.record_adjustment(user_id=9, user_name="Jodie", amount=-1.0)
    check("reconciling resets the clock", paper.reconcile_due() is False)
    check("and the age starts again", paper.reconciliation_age()[0] == 0)

    # Estimated costs are the reason to go and look.
    fresh_book(tmp); real_costs()
    e = ask(1, "BBB", "BUY", 100, 50.0, name="Alice")
    paper.fill(e["id"], 50.0, "Jodie", 600.0)
    _, drift = paper.reconciliation_age()
    check("costs the book guessed at are reported as drift",
          drift > 0, f"{drift}")

    e = ask(1, "CCC", "BUY", 100, 50.0, name="Alice")
    paper.fill(e["id"], 50.0, "Jodie", 600.0, 2.00)
    _, drift2 = paper.reconciliation_age()
    check("a cost read off the confirmation adds no drift",
          close_to(drift2, drift), f"{drift} -> {drift2}")
    zero_costs()


def test_dividends(tmp: Path) -> None:
    print("\ndividends")
    fresh_book(tmp); zero_costs()

    trade(1, "DIV", "BUY", 100, 50.0)
    cash_before = paper.Book().cash

    paper.record_dividend(user_id=1, user_name="Tester", ticker="DIV", amount=125.0)
    acct = paper.Book()
    check("a dividend adds cash", close_to(acct.cash, cash_before + 125.0))
    check("it counts as realised", close_to(acct.realized, 125.0))
    check("it does not touch the position", close_to(acct.position_size("DIV"), 100))

    try:
        paper.record_dividend(user_id=1, user_name="t", ticker="DIV",
                              amount=config.MAX_ORDER_USD * 10)
        check("an absurd dividend is refused", False)
    except paper.TradeError as e:
        check("an absurd dividend is refused", "cap" in str(e))

    try:
        paper.record_dividend(user_id=1, user_name="t", ticker="DIV", amount=-5)
        check("a negative dividend is refused", False)
    except paper.TradeError:
        check("a negative dividend is refused", True)


def test_remove_and_undo(tmp: Path) -> None:
    print("\nremoving and undoing")
    fresh_book(tmp); zero_costs()

    # The book as it should look with the middle entry gone.
    trade(9, "RRR", "BUY", 100, 10.0, name="Ref")
    trade(9, "RRR", "BUY", 100, 30.0, name="Ref")
    expected = paper.Book()
    exp_cash, exp_avg = expected.cash, expected.positions()["RRR"]["avg_cost"]

    fresh_book(tmp)
    trade(1, "RRR", "BUY", 100, 10.0)
    middle = trade(1, "RRR", "BUY", 100, 20.0)
    trade(1, "RRR", "BUY", 100, 30.0)
    paper.remove(middle["id"], 1)
    acct = paper.Book()
    check("removing from the middle leaves 200 shares",
          close_to(acct.position_size("RRR"), 200))
    check("the book matches one where that entry never happened",
          close_to(acct.cash, exp_cash)
          and close_to(acct.positions()["RRR"]["avg_cost"], exp_avg),
          f"{acct.cash} vs {exp_cash}")

    other = trade(2, "RRR", "BUY", 1, 10.0, name="Other")
    try:
        paper.remove(other["id"], 1)
        check("you cannot remove someone else's entry", False)
    except paper.TradeError as e:
        check("you cannot remove someone else's entry", "someone else" in str(e))
    check("an admin can", paper.remove(other["id"], 1, force=True)["id"] == other["id"])

    fresh_book(tmp)
    trade(1, "FFF", "BUY", 10, 100.0)
    before = paper.Book()
    snap   = (before.cash, dict(before.positions()))
    trade(1, "FFF", "BUY", 10, 200.0)
    paper.undo_last(1)
    after = paper.Book()
    check("undo restores cash exactly", close_to(after.cash, snap[0]), f"{after.cash}")
    check("undo restores the position exactly",
          close_to(after.position_size("FFF"), snap[1]["FFF"]["qty"])
          and close_to(after.positions()["FFF"]["avg_cost"],
                       snap[1]["FFF"]["avg_cost"]))

    fresh_book(tmp)
    try:
        paper.undo_last(99)
        check("undo with no entries is refused", False)
    except paper.TradeError:
        check("undo with no entries is refused", True)


def test_marks(tmp: Path) -> None:
    print("\nmanual marks")
    fresh_book(tmp); zero_costs()

    trade(1, "MMM", "BUY", 100, 10.0)
    check("without a mark a position is valued at cost",
          close_to(paper.Book().equity(), config.STARTING_CASH))

    paper.set_mark("MMM", 15.0, "Alice")
    merged, manual = paper.apply_manual_marks({})
    check("a manual mark appears", close_to(merged.get("MMM", 0), 15.0))
    check("it is reported as manual", manual == {"MMM"})
    check("it lifts equity",
          close_to(paper.Book().equity(merged), config.STARTING_CASH + 500))

    merged, _ = paper.apply_manual_marks({"MMM": 11.0})
    check("a manual mark overrides the feed", close_to(merged["MMM"], 15.0))

    paper.set_mark("MMM", 0, "Alice")
    merged, manual = paper.apply_manual_marks({"MMM": 11.0})
    check("a price of zero clears it", close_to(merged["MMM"], 11.0))
    check("and it is no longer manual", manual == set())

    paper.set_mark("$lower", 5.0, "Alice")
    check("a mark is stored upper-case without the dollar sign",
          "LOWER" in paper.manual_marks())


def test_streaks_and_holding(tmp: Path) -> None:
    print("\nstreaks, holding periods and crowding")
    fresh_book(tmp); zero_costs()

    def closed(uid, tk, entry_px, exit_px, days, name="Alice"):
        trade(uid, tk, "BUY", 10, entry_px, name=name)
        with paper._lock:
            data = paper.load()
            for e in data["entries"]:
                if e["ticker"] == tk and e["side"] == "BUY":
                    e["filled_at"] = (datetime.now(timezone.utc)
                                      - timedelta(days=days)).isoformat()
            paper.save(data)
        trade(uid, tk, "SELL", 10, exit_px, name=name)

    # Win, win, loss, loss, loss — currently three down.
    for i, (entry, exit_, days) in enumerate(
            [(10, 12, 0.2), (10, 12, 0.5), (10, 8, 3), (10, 8, 10), (10, 8, 40)]):
        closed(1, f"T{i}", entry, exit_, days)

    stats = paper.closed_stats(1)
    check("the current streak is the run it is on",
          stats["streak_now"] == -3, f"{stats['streak_now']}")
    check("the best run is found", stats["streak_best"] == 2, f"{stats['streak_best']}")
    check("the worst run is found", stats["streak_worst"] == -3, f"{stats['streak_worst']}")

    labels = {b["label"]: b for b in stats["by_hold"]}
    check("same-day trades are bucketed",
          labels.get("under a day", {}).get("count") == 2, f"{labels}")
    check("week-long trades are bucketed",
          labels.get("1–7 days", {}).get("count") == 1, f"{labels}")
    check("month-plus trades are bucketed",
          labels.get("over a month", {}).get("count") == 1, f"{labels}")
    check("each bucket carries its own P&L",
          labels["under a day"]["pnl"] > 0 and labels["over a month"]["pnl"] < 0,
          f"{labels}")
    check("and how many of them worked",
          labels["under a day"]["wins"] == 2 and labels["over a month"]["wins"] == 0)

    # A book with nothing closed must not report a streak of anything.
    fresh_book(tmp)
    trade(9, "ZZZ", "BUY", 1, 10.0, name="New")
    s2 = paper.closed_stats(9)
    check("no closed trades means no streak",
          s2["streak_now"] == 0 and s2["by_hold"] == [], f"{s2['by_hold']}")


def test_awards(tmp: Path) -> None:
    """
    Several things to be good at, so being behind on P&L is not being out of
    it. The property that matters: different behaviour wins different awards,
    and nobody wins one on two trades.
    """
    print("\nawards")
    fresh_book(tmp); zero_costs()

    check("nothing to award on an empty book", paper.awards() == [])

    # Patient holds winners for weeks; Quick flips them the same day.
    for i in range(3):
        trade(1, f"P{i}", "BUY", 10, 100.0, name="Patient")
        with paper._lock:
            data = paper.load()
            for e in data["entries"]:
                if e["ticker"] == f"P{i}" and e["side"] == "BUY":
                    e["filled_at"] = (datetime.now(timezone.utc)
                                      - timedelta(days=30)).isoformat()
            paper.save(data)
        trade(1, f"P{i}", "SELL", 10, 110.0, name="Patient")
    for i in range(3):
        trade(2, f"Q{i}", "BUY", 10, 100.0, name="Quick")
        trade(2, f"Q{i}", "SELL", 10, 101.0, name="Quick")

    by_key = {a["key"]: a for a in paper.awards()}
    check("patience is rewarded",
          by_key["patient"]["holder"] == "Patient", f"{by_key.get('patient')}")
    check("so is being quick",
          by_key["quick"]["holder"] == "Quick", f"{by_key.get('quick')}")
    check("each award explains itself",
          all(a["detail"] for a in paper.awards()))
    check("different people hold different awards",
          len({a["holder"] for a in paper.awards()}) > 1)

    # Somebody under the threshold is not in the running.
    trade(3, "NEW", "BUY", 1, 10.0, name="Newcomer")
    holders = {a["holder"] for a in paper.awards()}
    check("one entry is not enough to win anything",
          "Newcomer" not in holders, f"{holders}")

    # Notes are worth a prize, because they are what make a review readable.
    fresh_book(tmp)
    for i in range(3):
        trade(1, f"W{i}", "BUY", 1, 10.0, name="Writer", note="a reason")
        trade(2, f"S{i}", "BUY", 1, 10.0, name="Silent")
    by_key = {a["key"]: a for a in paper.awards()}
    check("writing down why is rewarded",
          by_key["scribe"]["holder"] == "Writer", f"{by_key.get('scribe')}")

    # Stop discipline is a different skill from picking well.
    fresh_book(tmp)
    for i in range(2):
        trade(1, f"D{i}", "BUY", 10, 100.0, name="Disciplined", stop=95.0, target=130.0)
        trade(1, f"D{i}", "SELL", 10, 95.0, name="Disciplined")      # exactly -1R
        trade(2, f"L{i}", "BUY", 10, 100.0, name="Loose", stop=95.0, target=130.0)
        trade(2, f"L{i}", "SELL", 10, 80.0, name="Loose")            # -4R
    by_key = {a["key"]: a for a in paper.awards()}
    check("respecting stops wins the discipline award",
          by_key["discipline"]["holder"] == "Disciplined",
          f"{by_key.get('discipline')}")


def test_new_high(tmp: Path) -> None:
    print("\nnew highs for the book")
    fresh_book(tmp); zero_costs()

    check("no history means no high to beat", paper.new_high(120_000.0) is None)

    trade(1, "AAA", "BUY", 100, 100.0, name="Alice")
    paper.snapshot({"AAA": 100.0}, 600.0)

    check("the same equity is not a new high",
          paper.new_high(config.STARTING_CASH) is None)
    high = paper.new_high(config.STARTING_CASH + 5_000)
    check("a higher equity is", high is not None, f"{high}")
    check("it reports what was beaten",
          close_to(high["was"], config.STARTING_CASH), f"{high}")
    check("a lower equity is not", paper.new_high(50_000.0) is None)


def test_records(tmp: Path) -> None:
    """
    All-time bests, computed from the log rather than stored. The property
    that matters: removing a trade must correct the records, because a stored
    table would leave a high score nobody actually set.
    """
    print("\nrecords")
    fresh_book(tmp); zero_costs()

    check("an empty book has no records", paper.records()["entries"] == 0)

    trade(1, "AAA", "BUY", 100, 10.0, name="Alice", target=20.0, stop=8.0,
          note="the dip")
    trade(1, "AAA", "SELL", 100, 25.0, name="Alice")      # +1500, R = 15/2 = 7.5
    trade(2, "BBB", "BUY", 50, 40.0, name="Bob", target=60.0, stop=35.0)
    trade(2, "BBB", "SELL", 50, 30.0, name="Bob")         # -500, R = -10/5 = -2

    r = paper.records()
    check("the biggest win is found",
          close_to(r["biggest_win"]["value"], 1500.0) and r["biggest_win"]["who"] == "Alice",
          f"{r['biggest_win']}")
    check("the biggest loss is found",
          close_to(r["biggest_loss"]["value"], -500.0) and r["biggest_loss"]["who"] == "Bob")
    check("the note survives into the record",
          "dip" in (r["biggest_win"].get("note") or ""), f"{r['biggest_win']}")

    # R is a property of the round trip, keyed to where the stop was set.
    check("the best R is measured against the stop",
          close_to(r["best_r"]["r"], 7.5, 0.01), f"{r['best_r']}")
    check("the worst R too", close_to(r["worst_r"]["r"], -2.0, 0.01), f"{r['worst_r']}")
    check("the R record carries the stop and the exit",
          close_to(r["best_r"]["stop"], 8.0) and close_to(r["best_r"]["exit"], 25.0))

    check("the biggest single trade is by value",
          close_to(r["biggest_trade"]["value"], 2500.0), f"{r['biggest_trade']}")
    check("it counts the entries", r["entries"] == 4 and r["members"] == 2)

    # A new best displaces the old one, and is announced when it lands.
    trade(2, "CCC", "BUY", 100, 50.0, name="Bob")
    closing = trade(2, "CCC", "SELL", 100, 100.0, name="Bob")   # +5000
    r = paper.records()
    check("a bigger win takes the record",
          r["biggest_win"]["who"] == "Bob" and close_to(r["biggest_win"]["value"], 5000.0),
          f"{r['biggest_win']}")
    check("the trade that took it knows",
          "biggest win in the channel" in paper.beats_record(closing["id"]),
          f"{paper.beats_record(closing['id'])}")
    # An R record is earned when the position closes, so the closing trade
    # claims it as well as the one that set the stop.
    opening = [e for e in paper.load()["entries"]
               if e["user_id"] == "1" and e["side"] == "BUY"][0]
    closing_one = [e for e in paper.load()["entries"]
                   if e["user_id"] == "1" and e["side"] == "SELL"][0]
    check("the trade that set the stop holds the R record",
          "best R-multiple in the channel" in paper.beats_record(opening["id"]))
    check("the trade that closed it claims it too",
          "best R-multiple in the channel" in paper.beats_record(closing_one["id"]),
          f"{paper.beats_record(closing_one['id'])}")

    unrelated = [e for e in paper.load()["entries"]
                 if e["user_id"] == "2" and e["side"] == "BUY"][0]
    check("a trade that took nothing says nothing",
          paper.beats_record(unrelated["id"]) == [],
          f"{paper.beats_record(unrelated['id'])}")

    # The point of computing rather than storing.
    paper.remove(closing["id"], 2, force=True)
    r = paper.records()
    check("removing the trade hands the record back",
          r["biggest_win"]["who"] == "Alice", f"{r['biggest_win']}")

    # Equity records come from the snapshots.
    with paper._lock:
        data = paper.load()
        data["snapshots"] = [
            {"date": "2026-03-02", "equity": 100_000.0, "benchmark": 500.0},
            {"date": "2026-03-06", "equity": 115_000.0, "benchmark": 500.0},
            {"date": "2026-03-09", "equity": 103_000.0, "benchmark": 500.0},
        ]
        paper.save(data)
    r = paper.records()
    check("the best week is the book's best calendar week",
          r["best_week"]["who"] == "the book"
          and close_to(r["best_week"]["value"], 15.0), f"{r['best_week']}")
    check("the highest book ever is found",
          close_to(r["peak_equity"]["value"], 115_000.0), f"{r['peak_equity']}")

    check("holding records are found",
          r["longest_hold"] is not None and r["fastest_flip"] is not None)


def test_scoreboard(tmp: Path) -> None:
    """
    One book, but each person still has a record. The score is what their own
    trades realised — not a share of the book, which nobody owns.
    """
    print("\nthe scoreboard")
    fresh_book(tmp); zero_costs()

    # Alice opens, Bob closes. Nothing is split: the realised P&L lands on the
    # trade that produced it.
    trade(1, "AAA", "BUY", 100, 10.0, name="Alice")
    trade(2, "AAA", "SELL", 100, 20.0, name="Bob")
    trade(1, "BBB", "BUY", 50, 10.0, name="Alice")
    trade(1, "BBB", "SELL", 50, 6.0, name="Alice")

    book = paper.Book()
    check("there is one book, not two",
          close_to(book.realized, 1_000.0 - 200.0), f"{book.realized}")
    check("its cash is shared",
          close_to(book.cash, config.STARTING_CASH + 800.0), f"{book.cash}")

    rows = {r["name"]: r for r in paper.scoreboard()}
    check("both members appear", set(rows) == {"Alice", "Bob"}, f"{list(rows)}")
    check("the closing trade carries the P&L",
          close_to(rows["Bob"]["realized"], 1_000.0), f"{rows['Bob']}")
    check("and the member's own loss is theirs",
          close_to(rows["Alice"]["realized"], -200.0), f"{rows['Alice']}")
    check("the better record ranks first", list(rows)[0] == "Bob")
    check("wins and losses are counted per member",
          rows["Bob"]["wins"] == 1 and rows["Alice"]["losses"] == 1, f"{rows}")

    # Opening a position credits nobody until it closes.
    fresh_book(tmp)
    trade(1, "CCC", "BUY", 10, 10.0, name="Alice")
    rows = {r["name"]: r for r in paper.scoreboard()}
    check("an open position scores nothing for anyone",
          close_to(rows["Alice"]["realized"], 0.0), f"{rows['Alice']}")
    check("but the trade is counted", rows["Alice"]["trades"] >= 1)

    summary = paper.book_summary({"CCC": 20.0}, None)
    check("the book's equity includes the open position",
          close_to(summary["equity"], config.STARTING_CASH + 100.0),
          f"{summary['equity']}")
    check("the book knows how many people are in it", summary["members"] == 1)


def test_resting_orders(tmp: Path) -> None:
    """
    Stops live at the broker and fire on their own, possibly overnight. The bot
    has to be the one that notices, because nobody is watching at 3am.
    """
    print("\nresting orders")
    fresh_book(tmp); zero_costs()

    # A stop stated on the way in becomes a real order to place.
    e = ask(1, "AAA", "BUY", 100, 100.0, name="Alice", stop=90.0)
    f = paper.fill(e["id"], 100.0, "Jodie", 600.0)
    guard = paper.protect_from(f, 100.0)
    check("a stated stop is raised as an order", guard is not None, f"{guard}")
    check("it sells what the buy bought",
          guard["side"] == "SELL" and guard["quantity"] == 100, f"{guard}")
    check("at the level they said", close_to(guard["trigger"], 90.0))
    check("and it knows what it protects", guard["protects"] == f["id"])
    check("raising it twice does not happen",
          paper.protect_from(guard, 100.0) is None)

    # It waits on a person first, then on the market.
    check("it starts on the queue", guard["status"] == paper.PENDING)
    placed = paper.mark_resting(guard["id"], "Jodie")
    check("placing it moves it to resting", placed["status"] == paper.RESTING)
    check("it leaves the queue", paper.pending() == [])
    check("and shows as resting", len(paper.resting()) == 1)
    try:
        paper.mark_resting(guard["id"], "Jodie")
        check("placing it twice is refused", False)
    except paper.TradeError:
        check("placing it twice is refused", True)

    # It does not reserve the shares it is guarding, nor throttle anybody.
    check("a stop reserves no cash", paper.committed()["cash"] == 0.0)
    check("and lays no claim to the position",
          paper.committed()["tickers"].get("AAA", 0) == 0,
          f"{paper.committed()}")
    check("nor does it count as a trade for the rate limits",
          all(x.get("order_type") not in paper.PROTECTIVE
              for x in paper.trades_within(3600)))

    # The market going through it is noticed, not assumed to be a fill.
    went, near = paper.watch_resting({"AAA": 95.0})
    check("a price comfortably above the stop says nothing",
          not went and not near, f"{went} {near}")

    went, near = paper.watch_resting({"AAA": 91.5})
    check("creeping up on it warns", not went and len(near) == 1, f"{near}")
    check("and only warns once",
          paper.watch_resting({"AAA": 91.5}) == ([], []))

    went, _ = paper.watch_resting({"AAA": 88.0})
    check("going through the level fires it", len(went) == 1, f"{went}")
    check("it is marked triggered, not filled",
          went[0]["status"] == paper.TRIGGERED, f"{went[0]['status']}")
    check("the position is still there until somebody confirms",
          close_to(paper.Book().position_size("AAA"), 100))
    check("and the price that set it off is kept",
          close_to(went[0]["trigger_price"], 88.0))

    paper.fill(went[0]["id"], 87.40, "Jodie", 600.0)
    check("confirming the real price closes it",
          paper.Book().positions() == {})

    # Trailing stops ratchet one way only.
    fresh_book(tmp)
    trade(2, "BBB", "BUY", 100, 100.0, name="Bob")
    t = ask(2, "BBB", "SELL", 100, 100.0, name="Bob",
            order_type=paper.TRAILING, trail_pct=10.0)
    paper.mark_resting(t["id"], "Jodie")
    check("a trailing stop starts below the price",
          close_to(paper.trigger_level(paper.resting()[0]), 90.0),
          f"{paper.trigger_level(paper.resting()[0])}")

    paper.watch_resting({"BBB": 150.0})
    check("it follows the price up",
          close_to(paper.trigger_level(paper.resting()[0]), 135.0),
          f"{paper.trigger_level(paper.resting()[0])}")
    # A pullback that does not reach the trailed level must not loosen it.
    went, _ = paper.watch_resting({"BBB": 140.0})
    check("a pullback does not fire it", not went, f"{went}")
    check("and never loosens the level",
          close_to(paper.trigger_level(paper.resting()[0]), 135.0),
          "a trailing stop that loosens is not a trailing stop")

    went, _ = paper.watch_resting({"BBB": 134.0})
    check("it fires at the trailed level, not the original 90",
          len(went) == 1, f"{went}")
    check("which is well above where it started",
          close_to(went[0]["trigger_price"], 134.0), f"{went[0]}")


def test_queue_is_counted(tmp: Path) -> None:
    """
    A request has to be checked against the book as it will be once the queue
    clears, not as it is now.

    Otherwise several people each ask for something comfortably inside every
    limit, all are approved, and whoever is filling discovers the shortfall
    several fills in — having already placed the earlier ones for real.
    """
    print("\nthe queue counts against the book")
    # fresh_book() resets the limits to the standard fixture, so the per-trade
    # cap has to be lifted again after every reset in this test.
    def roomy():
        config.MAX_ORDER_USD = 30_000

    fresh_book(tmp); zero_costs(); roomy()
    original = config.MAX_ORDER_USD
    try:
        def ask_for(uid, tk, qty, px=100.0):
            return risk.check_request(paper.Book(), user_id=uid, ticker=tk,
                                      side="BUY", quantity=qty, market_price=px)

        check("nothing queued, nothing committed",
              paper.committed()["cash"] == 0.0)

        # Four requests of 22,000 against a 100,000 book leave 12,000; a fifth
        # of 22,000 cannot fit, though it is legal on its own.
        for i in range(4):
            d = ask_for(i + 1, f"T{i}", 220)
            check(f"request {i + 1} of 22,000 is allowed", d.ok, d.reason)
            ask(i + 1, f"T{i}", "BUY", 220, 100.0, name=f"M{i+1}")

        c = paper.committed()
        check("the queue reports what it has promised",
              close_to(c["cash"], 88_000.0), f"{c}")
        check("and how many requests that is", c["requests"] == 4, f"{c}")

        d = ask_for(5, "T5", 220)
        check("the fifth is refused before it reaches the queue", not d.ok, d.reason)
        check("the refusal names what is already promised",
              "already promised" in d.reason, d.reason)
        check("and what is actually left", "leaving" in d.reason, d.reason)
        check("and what would fit instead", "room for" in d.reason, d.reason)

        # Cancelling one frees it again.
        paper.cancel_request(paper.pending()[0]["id"], 1)
        check("cancelling releases the commitment",
              close_to(paper.committed()["cash"], 66_000.0),
              f"{paper.committed()}")
        check("and the next request fits again", ask_for(5, "T5", 220).ok)

        # Pending buys count towards the per-ticker limit too.
        fresh_book(tmp); roomy()
        per = config.MAX_POSITION_USD / 100.0
        ask(1, "SAME", "BUY", per * 0.7, 100.0, name="Alice")
        d = ask_for(2, "SAME", per * 0.7)
        check("a second request in the same name sees the first",
              d.oversized and "single name" in d.warning, d.warning[:100])
        check("and says the queue is why",
              "on the queue" in d.warning, d.warning[:160])

        # A pending sell is not credited back as cash.
        fresh_book(tmp); roomy()
        trade(1, "HELD", "BUY", 100, 100.0, name="Alice")
        cash_now = paper.Book().cash
        ask(1, "HELD", "SELL", 100, 100.0, name="Alice")
        check("a pending sell does not hand back cash early",
              close_to(paper.committed()["cash"], 0.0)
              and close_to(paper.Book().cash, cash_now),
              "money that has not arrived must not be spendable")
    finally:
        config.MAX_ORDER_USD = original


def test_halt_and_duplicates(tmp: Path) -> None:
    print("\nhalt and duplicates")
    fresh_book(tmp); zero_costs()

    paper.set_halted(True, "tester")
    try:
        ask(1, "JJJ", "BUY", 1, 10.0)
        check("the book refuses requests while halted", False)
    except paper.TradeError as e:
        check("the book refuses requests while halted", "halted" in str(e).lower())

    # Anything already queued must still be fillable, or a halt traps her.
    paper.set_halted(False, "tester")
    queued = ask(1, "JJJ", "BUY", 1, 10.0)
    paper.set_halted(True, "tester")
    paper.fill(queued["id"], 10.0, "Filler")
    check("a halt does not block filling what is already queued",
          paper.Book().trades == 1)
    paper.set_halted(False, "tester")

    check("the identical request again is a duplicate",
          paper.is_duplicate(1, "JJJ", "BUY", 1, 60))
    check("a different ticker is not", not paper.is_duplicate(1, "KKK", "BUY", 1, 60))
    check("the other side is not", not paper.is_duplicate(1, "JJJ", "SELL", 1, 60))
    check("another member is not", not paper.is_duplicate(2, "JJJ", "BUY", 1, 60))
    check("a different size is not", not paper.is_duplicate(1, "JJJ", "BUY", 5, 60))

    cancelled = ask(1, "QQQ", "BUY", 7, 10.0)
    paper.cancel_request(cancelled["id"], 1)
    check("a cancelled request is not a duplicate blocker",
          not paper.is_duplicate(1, "QQQ", "BUY", 7, 60))

    # Retrying after she could not fill it is the expected next move, not a
    # double-tap — a rejection must not lock the member out of asking again.
    turned_down = ask(1, "ZZZ", "BUY", 3, 10.0)
    paper.reject(turned_down["id"], "Filler", "no borrow")
    check("a rejected request is not a duplicate blocker either",
          not paper.is_duplicate(1, "ZZZ", "BUY", 3, 60))


# ── The gates ─────────────────────────────────────────────────────────────────

def test_check_request(tmp: Path) -> None:
    print("\nrequest checks")
    fresh_book(tmp); zero_costs()

    def decide(user_id=20, **kw):
        base = dict(ticker="LLL", side="BUY", quantity=10, market_price=100.0)
        return risk.check_request(paper.Book(), user_id=user_id,
                                  **{**base, **kw})

    # 10,000 at 100 is 1,000,000 against a 100,000 book: past every size mark
    # and also past the cash, so this one is refused on the cash. Size alone is
    # checked below, where the money is not the binding constraint.
    d = decide(quantity=10_000)
    check("a trade the book cannot pay for is still refused",
          not d.ok and "The book holds" in d.reason, d.reason)

    original_order = config.MAX_ORDER_USD
    config.MAX_ORDER_USD = 500.0
    try:
        d = decide(quantity=10)          # 1,000, affordable, past the mark
        check("past the per-trade mark is allowed but flagged",
              d.ok and d.oversized, f"ok={d.ok} oversized={d.oversized}")
        check("and the warning says what share of the book it is",
              "of the whole book" in d.warning, d.warning[:100])
        check("and invites them to go ahead if they meant it",
              "meant it" in d.warning, d.warning[:160])

        d = decide(quantity=1)           # 100, well under
        check("an ordinary trade is not flagged",
              d.ok and not d.oversized and not d.warning, d.warning[:80])
    finally:
        config.MAX_ORDER_USD = original_order

    d = decide(market_price=0.01)
    check("a sub-floor price is refused", not d.ok and "floor" in d.reason, d.reason)

    d = decide(market_price=None)
    check("no price and no limit cannot be size-checked",
          not d.ok and "size-checked" in d.reason, d.reason)
    d = decide(market_price=None, limit=50.0)
    check("a limit lets it through without a quote", d.ok, d.reason)

    # Target and stop on the wrong side is never intentional.
    d = decide(target=90.0)
    check("a target below a buy is refused",
          not d.ok and "Targets go" in d.reason, d.reason)
    d = decide(stop=110.0)
    check("a stop above a buy is refused",
          not d.ok and "trigger immediately" in d.reason, d.reason)
    d = decide(target=120.0, stop=90.0)
    check("a sensible target and stop is fine", d.ok, d.reason)
    d = decide(side="SELL", target=80.0, stop=120.0)
    check("for a short the directions invert", d.ok, d.reason)
    d = decide(side="SELL", target=120.0)
    check("a short target above the entry is refused", not d.ok, d.reason)

    original_short = config.ALLOW_SHORTS
    config.ALLOW_SHORTS = False
    try:
        d = decide(side="SELL", quantity=10)
        check("with shorts off, selling nothing is refused",
              not d.ok and "shorting is off" in d.reason, d.reason)
        trade(21, "LLL", "BUY", 20, 100.0)
        d = decide(user_id=21, side="SELL", quantity=500)
        check("with shorts off, an oversized sell is clamped",
              d.ok and close_to(d.quantity, 20) and "reduced" in d.note, f"{d}")

        config.ALLOW_SHORTS = True
        # A fresh book, because the book is shared: the buy above is already in
        # it, so a sell against it reduces rather than opening a short.
        fresh_book(tmp)
        d = decide(user_id=22, side="SELL", quantity=10)
        check("with shorts on, selling what the book does not hold is allowed",
              d.ok, d.reason)
        check("and it warns, naming the borrow cost",
              "short" in d.warning and "%/yr" in d.warning, f"{d.warning!r}")
    finally:
        config.ALLOW_SHORTS = original_short

    original = config.MAX_ORDER_USD
    config.MAX_ORDER_USD = 10**9
    try:
        d = decide(quantity=5_000)
        check("past the book's cash is refused early",
              not d.ok and "The book holds" in d.reason, d.reason)
        check("and it says how much room there actually is",
              "room for" in d.reason, d.reason)
    finally:
        config.MAX_ORDER_USD = original

    near = int(config.MAX_POSITION_USD / 100.0) - 5
    trade(23, "LLL", "BUY", near, 100.0)
    d = decide(user_id=23, quantity=20)
    # Size is a judgment rather than an impossibility, so it is said loudly and
    # left to the person. What must hold is that it is noticed at all, and that
    # it is flagged as a size matter rather than buried with everything else
    # worth reading — the button is renamed off that distinction.
    check("the per-ticker mark is measured on the resulting position",
          d.ok and d.oversized and "single name" in d.warning,
          f"ok={d.ok} oversized={d.oversized} {d.warning[:80]}")

    config.ALLOW_SHORTS = True
    try:
        d = decide(user_id=23, side="SELL", quantity=near)
        check("closing is never blocked for being too big", d.ok, d.reason)
    finally:
        config.ALLOW_SHORTS = original_short


def test_check_fill(tmp: Path) -> None:
    print("\nfill checks")
    fresh_book(tmp); zero_costs()

    entry = ask(1, "AAA", "BUY", 10, 100.0, limit=101.0)

    d = risk.check_fill(entry, 34.50, 345.0)
    check("a fill far from the market is refused as a typo",
          not d.ok and "typo" in d.reason, d.reason)
    d = risk.check_fill(entry, 345.0, 345.0)
    check("a fill at the market is fine", d.ok, d.reason)
    d = risk.check_fill(entry, 34.50, None)
    check("with no mark the typo guard cannot run and does not block", d.ok, d.reason)
    d = risk.check_fill(entry, 0.001, 0.001)
    check("a sub-floor fill is refused", not d.ok and "floor" in d.reason, d.reason)
    d = risk.check_fill(entry, -1.0, None)
    check("a negative fill is refused", not d.ok)

    # Worse than the limit is allowed but flagged, because she may have had a
    # good reason and rejecting it is her call, not the bot's.
    d = risk.check_fill(entry, 101.5, 101.0)
    check("a fill worse than the limit is allowed with a warning",
          d.ok and "limit" in d.warning, f"{d}")

    d = risk.check_fill(entry, 105.0, 105.0)
    check("a fill well off the request price is flagged",
          d.ok and "worse than when it was requested" in d.warning, f"{d}")


def test_durability(tmp: Path) -> None:
    """
    What happens when the file on disk goes wrong.

    This is the failure that matters most and is least likely to be noticed:
    treating an unreadable book as an empty one makes every position vanish
    silently, and the next write makes that permanent. Everything here exists
    to make sure that cannot happen.
    """
    print("\ndurability")
    fresh_book(tmp); zero_costs()

    for tk, qty, px in (("AAA", 10, 100.0), ("BBB", 5, 50.0), ("CCC", 2, 20.0)):
        trade(1, tk, "BUY", qty, px, name="Alice")
    healthy = paper.Book()
    check("the book is healthy to start", healthy.trades == 3)

    backups = paper._backup_paths()
    check("a backup is kept beside it", bool(backups), f"{backups}")
    check("there is a daily copy too",
          any("bak-" in p.name for p in backups), f"{[p.name for p in backups]}")

    # Corrupt it the way a half-finished write or a bad hand-edit would.
    paper._BOOK_FILE.write_text('{"entries": [{"id": 1, "kind": "TRA')
    recovered = paper.Book()
    check("an unreadable book is NOT treated as an empty one",
          recovered.trades != 0, "every trade vanished")
    check("it recovers the whole book, losing nothing",
          recovered.trades == healthy.trades
          and close_to(recovered.cash, healthy.cash), f"{recovered.trades}")
    check("it says where it recovered from",
          paper.recovered_from.startswith("book.bak"), paper.recovered_from)

    # Writing again must preserve the evidence, not bulldoze it.
    paper.save(paper.load())
    kept = list(paper._BOOK_FILE.parent.glob("book.corrupt-*.json"))
    check("the unreadable file is kept for inspection", bool(kept), f"{kept}")
    check("the book is whole afterwards", paper.Book().trades == 3)

    # Junk that parses but is not a book must not be accepted either.
    paper._BOOK_FILE.write_text('{"something": "else"}')
    check("valid JSON that is not a book is rejected too",
          paper.Book().trades == 3, "it accepted the wrong shape")

    # Nothing to fall back on: refuse rather than invent an empty book.
    import tempfile as _tf
    lone = Path(_tf.mkdtemp())
    original, paper._BOOK_FILE = paper._BOOK_FILE, lone / "book.json"
    try:
        paper._BOOK_FILE.write_text("not json")
        try:
            paper.load()
            check("with no backup it refuses to load", False, "it returned a book")
        except paper.BookError as e:
            check("with no backup it refuses to load", "cannot be read" in str(e))
            check("and says nothing was written", "as you left it" in str(e))
    finally:
        paper._BOOK_FILE = original

    # A missing file is a new book, which is different from a broken one.
    paper._BOOK_FILE.unlink()
    for b in paper._backup_paths():
        b.unlink()
    check("a missing book is simply a new one",
          paper.Book().trades == 0
          and close_to(paper.Book().cash, config.STARTING_CASH))

    # Daily copies are pruned, not hoarded.
    fresh_book(tmp)
    trade(1, "AAA", "BUY", 1, 10.0)
    folder = paper._BOOK_FILE.parent
    for day in range(1, 25):
        (folder / f"book.bak-2026-01-{day:02d}.json").write_text('{"entries": []}')
    trade(1, "AAA", "BUY", 1, 10.0)
    dailies = list(folder.glob("book.bak-*.json"))
    check("old daily backups are pruned",
          len(dailies) <= config.KEEP_BACKUP_DAYS + 1, f"{len(dailies)} kept")


def test_housekeeping_is_gated(tmp: Path) -> None:
    """
    The background task wakes every minute; the work it guards happens once a
    day. The check that decides must be free, and must go quiet once done.
    """
    print("\nhousekeeping only runs when owed")
    fresh_book(tmp); zero_costs()
    original = config.ALLOW_SHORTS
    config.ALLOW_SHORTS = True
    try:
        check("nothing owed on an empty book", paper.housekeeping_due() is False)

        trade(1, "AAA", "SELL", 10, 50.0, name="Alice")
        check("a new member's snapshot is owed", paper.housekeeping_due() is True)

        paper.accrue_borrow({"AAA": 50.0})
        paper.snapshot({"AAA": 50.0}, 600.0)
        check("once both are done, nothing is owed",
              paper.housekeeping_due() is False)

        # A second member changes nothing: one book, one snapshot a day.
        trade(2, "BBB", "BUY", 1, 10.0, name="Bob")
        check("a second member does not owe a snapshot of their own",
              paper.housekeeping_due() is False)

        # A new day owes borrow again.
        with paper._lock:
            data = paper.load()
            data["last_borrow_date"] = "2020-01-01"
            paper.save(data)
        check("a new day owes borrow", paper.housekeeping_due() is True)
    finally:
        config.ALLOW_SHORTS = original


def test_invariants(tmp: Path) -> None:
    """
    Random sequences, checked against properties that must hold whatever
    happened. Hand-written cases only test the situations someone thought of;
    this is for the ones nobody did.
    """
    print("\ninvariants under random activity")
    import random

    original = (config.ALLOW_SHORTS, config.MAX_PENDING_PER_USER,
                config.DUPLICATE_WINDOW_SECONDS)
    config.ALLOW_SHORTS            = True
    config.MAX_PENDING_PER_USER    = 10_000
    config.DUPLICATE_WINDOW_SECONDS = 0
    broken: list[str] = []

    try:
        for seed in range(25):
            random.seed(seed)
            fresh_book(tmp)
            real_costs() if seed % 2 else zero_costs()
            tickers = ["AA", "BB", "CC"]

            for _ in range(40):
                uid = random.choice([1, 2])
                tk  = random.choice(tickers)
                act = random.random()
                try:
                    if act < 0.65:
                        trade(uid, tk, random.choice(["BUY", "SELL"]),
                              random.choice([1, 5, 20]),
                              round(random.uniform(5, 60), 2), name=f"M{uid}")
                    elif act < 0.75:
                        paper.record_dividend(user_id=uid, user_name=f"M{uid}",
                                              ticker=tk,
                                              amount=round(random.uniform(1, 50), 2))
                    elif act < 0.85:
                        paper.accrue_borrow({t: 30.0 for t in tickers},
                                            today=f"2026-01-{random.randint(1, 28):02d}")
                    elif act < 0.95:
                        e = ask(uid, tk, "BUY", 5, 30.0, name=f"M{uid}")
                        if random.random() < 0.5:
                            paper.cancel_request(e["id"], uid)
                        else:
                            paper.reject(e["id"], "Jodie", "no")
                    else:
                        try:
                            paper.undo_last(uid)
                        except paper.TradeError:
                            pass
                except paper.TradeError:
                    pass    # refusals are a normal outcome, not a failure

            marks = {t: round(random.uniform(5, 60), 2) for t in tickers}
            book  = paper.Book()

            # One book, so these are asserted once rather than per person.
            total = sum(book.pnl_by_trade.values())
            if not close_to(book.realized, total, 0.02):
                broken.append(f"seed {seed}: realised {book.realized:.2f} "
                              f"!= sum of entries {total:.2f}")

            mv = sum(p["qty"] * marks.get(t, p["avg_cost"])
                     for t, p in book.positions().items())
            if not close_to(book.equity(marks), book.cash + mv, 0.02):
                broken.append(f"seed {seed}: equity != cash + value")

            for t, pos in book.positions().items():
                if pos["qty"] == 0:
                    broken.append(f"seed {seed}: {t} kept at zero")
                if pos["avg_cost"] < 0:
                    broken.append(f"seed {seed}: {t} negative avg cost")

            again = paper.Book()
            if not (close_to(book.cash, again.cash, 0.001)
                    and book.positions() == again.positions()):
                broken.append(f"seed {seed}: replay is not deterministic")

            # Every entry belongs to somebody (or to the book, for borrow).
            scored = sum(r["realized"] for r in paper.scoreboard())
            owned  = sum(v for k, v in book.pnl_by_trade.items()
                         if book.owner_of.get(k))
            if not close_to(scored, owned, 0.05):
                broken.append(f"seed {seed}: scores {scored:.2f} != owned "
                              f"entries {owned:.2f}")

            try:
                paper.scoreboard()
                paper.book_summary(marks, 600.0)
                paper.settled_today()
                paper.closed_stats()
                paper.by_ticker(marks)
                paper.plan_adherence(None, marks)
                paper.history("AA")
                paper.max_drawdown(book.equity(marks))
                paper.records()
                for uid in (1, 2):
                    paper.closed_stats(uid)
                    paper.by_ticker(marks, uid)
                    paper.plan_adherence(uid, marks)
                    paper.history("AA", uid)
            except Exception as e:
                broken.append(f"seed {seed}: {type(e).__name__} {e}")

        check("25 random books hold every invariant", not broken,
              "; ".join(broken[:4]))
    finally:
        (config.ALLOW_SHORTS, config.MAX_PENDING_PER_USER,
         config.DUPLICATE_WINDOW_SECONDS) = original


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        test_queue(root)
        test_cancel_and_reject(root)
        test_fill_rechecks(root)
        test_buy_and_sell(root)
        test_averaging_and_partial(root)
        test_costs(root)
        test_a_record_needs_the_right_sign(root)
        test_overnight_funding(root)
        test_shorting(root)
        test_borrow(root)
        test_snapshots_and_drawdown(root)
        test_holding_and_review(root)
        test_slippage(root)
        test_plan_adherence(root)
        test_r_multiple(root)
        test_expectancy_and_sizing(root)
        test_real_costs_and_reconciling(root)
        test_reconciliation_reminder(root)
        test_dividends(root)
        test_remove_and_undo(root)
        test_marks(root)
        test_streaks_and_holding(root)
        test_awards(root)
        test_new_high(root)
        test_records(root)
        test_scoreboard(root)
        test_resting_orders(root)
        test_queue_is_counted(root)
        test_halt_and_duplicates(root)
        test_check_request(root)
        test_check_fill(root)
        test_durability(root)
        test_housekeeping_is_gated(root)
        test_invariants(root)
    real_costs()

    print()
    if _failures:
        print(f"{len(_failures)} FAILED:")
        for f in _failures:
            print(f"  - {f}")
        sys.exit(1)
    print("all checks passed")
