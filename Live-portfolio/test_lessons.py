"""
Tests for the notes raised in /review.

Two things matter here and neither is the wording. First, that a note only
fires on a real pattern — a note that appears for everybody is noise, and one
that fires on four trades is worse than noise. Second, that it quotes the
member's own numbers, because that is the entire difference between a useful
observation and a fortune cookie.

    cd Live-portfolio && ../.venv/bin/python test_lessons.py
"""

import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config
import lessons
import paper

_failures: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  pass  {name}")
    else:
        print(f"  FAIL  {name}{' — ' + detail if detail else ''}")
        _failures.append(name)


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


def fresh(tmp: Path) -> None:
    _standard_book_size()
    paper._BOOK_FILE = tmp / "state" / "book.json"
    if paper._BOOK_FILE.exists():
        paper._BOOK_FILE.unlink()
    for k in ("COMMISSION_MIN", "COMMISSION_PER_SHARE", "COMMISSION_MAX_PCT",
              "SEC_FEE_PER_MILLION", "FINRA_TAF_PER_SHARE", "FINRA_TAF_MIN"):
        setattr(config, k, 0.0)


def t(tk, side, qty, px, uid=1, days_ago=0, **kw):
    e = paper.request(user_id=uid, user_name="Alice", ticker=tk, side=side,
                      quantity=qty, request_price=px, **kw)
    f = paper.fill(e["id"], px, "Jodie", 600.0)
    if days_ago:
        with paper._lock:
            data = paper.load()
            for x in data["entries"]:
                if x["id"] == f["id"]:
                    x["filled_at"] = (datetime.now(timezone.utc)
                                      - timedelta(days=days_ago)).isoformat()
            paper.save(data)
    return f


def notes_for(uid=1, pnl_pct=0.0, benchmark=None):
    return lessons.review_notes(
        stats=paper.closed_stats(uid), plans=paper.plan_adherence(uid),
        account=paper.Book(), pnl_pct=pnl_pct, benchmark=benchmark,
    )


def titles(notes):
    return [n.title for n in notes]


def body_of(notes, fragment):
    return next((n.body for n in notes if fragment in n.title), "")


# ── Nothing fires on a clean or tiny book ────────────────────────────────────

def test_quiet_by_default(tmp: Path) -> None:
    print("\nquiet unless there is something to say")
    fresh(tmp)
    check("an empty book raises nothing", notes_for() == [])

    # A short, well-behaved book: winners held, stops respected, steady sizing.
    for i in range(4):
        t(f"G{i}", "BUY", 10, 100.0, days_ago=20, stop=90.0, target=130.0)
        t(f"G{i}", "SELL", 10, 130.0)
    raised = titles(notes_for(pnl_pct=12.0, benchmark=5.0))
    check("a tidy book is not told it holds losers too long",
          "You are holding losers longer than winners" not in raised, f"{raised}")
    check("nor that its sizing jumps around",
          "Your position sizes jump around" not in raised, f"{raised}")
    check("nor that it is losing to the index",
          not any("Doing nothing" in r for r in raised), f"{raised}")
    check("it is told planning worked, which it did",
          any("planned" in r for r in raised), f"{raised}")


def test_small_samples_stay_quiet(tmp: Path) -> None:
    print("\nthin books are left alone")
    fresh(tmp)
    # Two losers nursed, two winners flipped — the pattern, but on four trades.
    for i in range(2):
        t(f"W{i}", "BUY", 10, 100.0, days_ago=1)
        t(f"W{i}", "SELL", 10, 110.0)
        t(f"L{i}", "BUY", 10, 100.0, days_ago=60)
        t(f"L{i}", "SELL", 10, 90.0)
    raised = titles(notes_for())
    check("four trades is not enough to call it a pattern",
          "You are holding losers longer than winners" not in raised, f"{raised}")

    raised = titles(notes_for(pnl_pct=-5.0, benchmark=10.0))
    check("nor enough to say the index beat them",
          not any("Doing nothing" in r for r in raised), f"{raised}")


# ── Each note fires on its own pattern ───────────────────────────────────────

def test_stop_not_taken(tmp: Path) -> None:
    print("\nstops that were not taken")
    fresh(tmp)
    t("AAA", "BUY", 10, 100.0, stop=95.0, target=130.0)
    t("AAA", "SELL", 10, 88.0)                       # -2.4R
    notes = notes_for()
    check("it fires", "A stop you do not take is not a stop" in titles(notes))
    body = body_of(notes, "stop you do not take")
    check("it quotes the R", "-2.40R" in body, body)
    check("it names the level they set and the one they took",
          "95.00" in body and "88.00" in body, body)
    check("it is marked as definitional, not an empirical claim",
          next(n.grade for n in notes if "stop" in n.title) == "mechanical")

    fresh(tmp)
    t("BBB", "BUY", 10, 100.0, stop=95.0, target=130.0)
    t("BBB", "SELL", 10, 95.0)                       # exactly -1R, respected
    check("respecting the stop raises nothing",
          "A stop you do not take is not a stop" not in titles(notes_for()))


def test_disposition_effect(tmp: Path) -> None:
    print("\nholding losers longer than winners")
    fresh(tmp)
    for i in range(6):
        t(f"W{i}", "BUY", 10, 100.0, days_ago=3)
        t(f"W{i}", "SELL", 10, 105.0)
    for i in range(5):
        t(f"L{i}", "BUY", 10, 100.0, days_ago=50)
        t(f"L{i}", "SELL", 10, 92.0)
    notes = notes_for()
    check("it fires", "You are holding losers longer than winners" in titles(notes))
    body = body_of(notes, "holding losers")
    check("it quotes both holding periods", "days" in body and "." in body, body)
    check("it cites the study rather than asserting",
          "Odean (1998)" in body and "10,000" in body, body)
    check("it is graded as documented",
          next(n.grade for n in notes if "holding losers" in n.title) == "documented")


def test_sizing(tmp: Path) -> None:
    print("\nsizing")
    fresh(tmp)
    for i in range(5):
        t(f"S{i}", "BUY", 10, 100.0)         # ~1% each
    t("BIG", "BUY", 200, 100.0)              # ~20%
    notes = notes_for()
    check("an outsized trade is noticed",
          "Your position sizes jump around" in titles(notes), f"{titles(notes)}")
    body = body_of(notes, "sizes jump around")
    check("it compares typical against biggest", "%" in body and "×" in body, body)
    check("it cites the finding",
          "Journal of Empirical Finance" in body, body)

    fresh(tmp)
    for i in range(6):
        t(f"E{i}", "BUY", 10, 100.0)
    check("steady sizing raises nothing",
          "Your position sizes jump around" not in titles(notes_for()))


def test_revenge_sizing(tmp: Path) -> None:
    print("\nsizing up after a loss")
    fresh(tmp)
    # Three small trades, each followed by a loss, then a big one each time.
    for i in range(3):
        t(f"N{i}", "BUY", 10, 100.0)
        t(f"N{i}", "SELL", 10, 90.0)          # a loss closes
        t(f"R{i}", "BUY", 60, 100.0)          # then size up
        t(f"R{i}", "SELL", 60, 100.0)
    notes = notes_for()
    check("it fires", "You size up after losing" in titles(notes), f"{titles(notes)}")
    body = body_of(notes, "size up after losing")
    check("it quotes both averages", body.count("%") >= 2, body)
    check("it is graded as measured from their own book",
          next(n.grade for n in notes if "size up" in n.title) == "measured")

    fresh(tmp)
    for i in range(3):
        t(f"C{i}", "BUY", 10, 100.0)
        t(f"C{i}", "SELL", 10, 90.0)
        t(f"D{i}", "BUY", 10, 100.0)          # same size after a loss
        t(f"D{i}", "SELL", 10, 100.0)
    check("steady sizing after losses raises nothing",
          "You size up after losing" not in titles(notes_for()))


def test_benchmark_and_costs(tmp: Path) -> None:
    print("\nlosing to the index, and costs")
    fresh(tmp)
    for i in range(config.MIN_SAMPLE_FOR_STATS + 2):
        t(f"B{i}", "BUY", 10, 100.0, days_ago=10)
        t(f"B{i}", "SELL", 10, 101.0)
    notes = notes_for(pnl_pct=2.0, benchmark=12.0)
    check("being well behind the index is raised",
          any("Doing nothing" in x for x in titles(notes)), f"{titles(notes)}")
    body = body_of(notes, "Doing nothing")
    check("it quotes both returns and the gap",
          "+2.00%" in body and "+12.00%" in body, body)
    check("it cites the study with its real numbers",
          "66,465" in body and "11.4%" in body and "17.9%" in body, body)

    check("beating the index raises nothing",
          not any("Doing nothing" in x
                  for x in titles(notes_for(pnl_pct=14.0, benchmark=12.0))))
    check("no benchmark means no claim either way",
          not any("Doing nothing" in x
                  for x in titles(notes_for(pnl_pct=2.0, benchmark=None))))


def test_ordering(tmp: Path) -> None:
    print("\nwhat gets shown")
    fresh(tmp)
    for i in range(6):
        t(f"W{i}", "BUY", 10, 100.0, days_ago=3)
        t(f"W{i}", "SELL", 10, 104.0)
    for i in range(5):
        t(f"L{i}", "BUY", 10, 100.0, days_ago=50, stop=95.0, target=130.0)
        t(f"L{i}", "SELL", 10, 88.0)
    t("BIG", "BUY", 180, 100.0)

    notes = notes_for()
    check("a messy book raises several", len(notes) >= 4, f"{len(notes)}")
    shown = lessons.most_useful(notes)
    check("only a few are shown", len(shown) == 3, f"{len(shown)}")
    check("the least evidenced one does not crowd out the documented ones",
          sum(1 for n in shown if n.grade == "documented") >= 1,
          f"{[(n.grade, n.title) for n in shown]}")
    check("every note carries a grade",
          all(n.grade in ("measured", "documented", "mechanical", "convention")
              for n in notes))
    check("every note says something specific, not a platitude",
          all(any(ch.isdigit() for ch in n.body) for n in notes),
          "a note with no numbers in it is a fortune cookie")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        test_quiet_by_default(root)
        test_small_samples_stay_quiet(root)
        test_stop_not_taken(root)
        test_disposition_effect(root)
        test_sizing(root)
        test_revenge_sizing(root)
        test_benchmark_and_costs(root)
        test_ordering(root)

    print()
    if _failures:
        print(f"{len(_failures)} FAILED:")
        for f in _failures:
            print(f"  - {f}")
        sys.exit(1)
    print("all checks passed")
