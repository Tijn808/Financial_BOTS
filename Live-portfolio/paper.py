"""
The book — requests, fills, positions, cash and P&L.

Nobody types a fill price. A member *requests* a trade, it goes on the queue,
and whoever is filling enters what she actually got. The book then holds both
numbers: the price at the moment the idea was had, and the price it was done
at. The gap between them is real execution cost, and it is the one measurement
that separates a bad idea from a fine idea badly executed.

Everything is one append-only list of entries, replayed to produce the book.
Four kinds live in it:

    TRADE      shares and cash. Carries a status — PENDING until filled, then
               FILLED, or CANCELLED by the requester, or REJECTED as unfillable.
               Only FILLED trades touch the book.
    DIVIDEND   cash in, no shares.
    BORROW     the daily cost of holding a short.
    (snapshots live separately, see snapshot())

Replay is why removing or correcting an entry is safe: there is no fill to
unwind, only a row to drop and a recount.

State is one JSON file, state/book.json, written atomically.
"""

import json
import os
import shutil
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import config
import money

_BOOK_FILE = Path("state/book.json")
_ET        = ZoneInfo("America/New_York")

# One process, several coroutines, one file. Every read-modify-write goes
# through this so two people acting in the same instant cannot interleave.
_lock = threading.RLock()

# A request's life. PENDING is waiting on the person who fills; RESTING is
# sitting at the broker waiting on the market, which is a different kind of
# waiting and has to be visible as one. TRIGGERED means the feed says the level
# went, and the only thing left is somebody confirming what it actually filled
# at — a stop can go through at three in the morning with nobody watching, so
# the bot has to be the one that notices.
PENDING, RESTING, TRIGGERED = "PENDING", "RESTING", "TRIGGERED"
FILLED, CANCELLED, REJECTED = "FILLED", "CANCELLED", "REJECTED"

OPEN_STATES = (PENDING, RESTING, TRIGGERED)

MARKET, LIMIT, STOP, TRAILING, STOP_LIMIT = (
    "MARKET", "LIMIT", "STOP", "TRAILING", "STOP_LIMIT")
PROTECTIVE = (STOP, TRAILING, STOP_LIMIT)

_EMPTY: dict = {
    "halted":    False,
    "halted_by": "",
    "halted_at": "",

    # Append-only, oldest first. The source of truth for everything.
    "entries":   [],
    "next_id":   1,

    # TICKER → {price, ts, by}. Manual marks for names the feed cannot price.
    "marks":        {},

    # One per member per day: {date, user_id, equity, benchmark}.
    "snapshots":  [],

    # Bookkeeping for the pinned board and the ping debounce.
    "board_message_id": None,
    "last_ping_at":     "",
    "last_digest_date": "",
    "last_borrow_date": "",
    "last_reconciled":  "",
    "last_wrap_date":   "",
    "last_standings":   "",
    "big_moves":        {},     # "TICKER:date" -> already said

    # How the bot picks up after being off: the last message it has already
    # considered, and when it was last known to be running. Downtime is the
    # gap between that and now.
    "last_seen_message_id": None,
    "last_online_at":       "",

    # Whether Discord actually hands over message text. Asking the gateway for
    # a privileged intent that was never granted is a hard refusal at connect,
    # so this cannot be guessed at startup — it is probed once connected and
    # remembered, and the next start is the one that can rely on it.
    "message_content_ok":   None,
    # When the gateway last refused the privileged intent. Direct evidence,
    # and it outranks anything inferred from reading messages.
    "message_content_refused_at": "",
    # Said once, when text requests actually start working.
    "said_text_requests":   False,
}


class TradeError(RuntimeError):
    """The action cannot be taken. The message is shown to the member."""


class BookError(RuntimeError):
    """The book on disk cannot be read and no backup could stand in for it."""


# Set when load() had to fall back to a backup, so the bot can say so loudly
# rather than quietly carrying on with a stale book.
recovered_from: str = ""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _ts(iso: str) -> datetime:
    try:
        return datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return datetime.min.replace(tzinfo=timezone.utc)


# ── Persistence ───────────────────────────────────────────────────────────────

def _read(path: Path) -> dict | None:
    """Parse a book file, or None if it is missing, unreadable or not a book."""
    try:
        data = json.loads(path.read_text())
    except Exception:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        return None
    return data


def _backup_paths() -> list[Path]:
    """Backups, newest first."""
    folder = _BOOK_FILE.parent
    if not folder.exists():
        return []
    stem = _BOOK_FILE.stem
    found = sorted(folder.glob(f"{stem}.bak*.json"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    return found


def load() -> dict:
    """
    Read the book.

    An unreadable file is never treated as an empty one. That distinction is
    the whole point: returning an empty book for a corrupt file means every
    position silently disappears and the very next write persists that over
    the real data. Being loud and briefly stale beats being quiet and wrong.
    """
    from copy import deepcopy
    global recovered_from

    if not _BOOK_FILE.exists():
        return deepcopy(_EMPTY)

    data = _read(_BOOK_FILE)
    if data is not None:
        recovered_from = ""
        return {**deepcopy(_EMPTY), **data}

    for backup in _backup_paths():
        data = _read(backup)
        if data is not None:
            recovered_from = backup.name
            print(f"  [book] {_BOOK_FILE.name} is unreadable — fell back to "
                  f"{backup.name}, which holds everything up to the last "
                  "completed write.", file=sys.stderr)
            return {**deepcopy(_EMPTY), **data}

    raise BookError(
        f"{_BOOK_FILE} cannot be read and no usable backup was found in "
        f"{_BOOK_FILE.parent}. Nothing will be written until this is sorted out, "
        "so the file is exactly as you left it."
    )


def save(data: dict) -> None:
    """
    Write the book atomically, keeping the previous good copy.

    The backup is copied from the newly written file, *after* the write, not
    from the one being replaced. Backing up first would leave the backup one
    version behind, so recovering from a corrupt book would always cost the
    most recent trade. Copying afterwards means the backup holds everything up
    to the last successful write, and recovery costs nothing.

    A file that does not parse is moved aside rather than overwritten —
    whatever is wrong with it, it is still a record of what happened.
    """
    _BOOK_FILE.parent.mkdir(exist_ok=True)

    if _BOOK_FILE.exists() and _read(_BOOK_FILE) is None:
        stamp  = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        ruined = _BOOK_FILE.with_name(f"{_BOOK_FILE.stem}.corrupt-{stamp}.json")
        try:
            os.replace(_BOOK_FILE, ruined)
            print(f"  [book] unreadable file kept as {ruined.name}", file=sys.stderr)
        except OSError:
            pass

    fd, tmp = tempfile.mkstemp(dir=str(_BOOK_FILE.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, _BOOK_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

    _rotate_backups()


def _rotate_backups() -> None:
    """
    Keep the previous good write, plus the first good state of each day.

    Two different kinds of accident: a bad write or a mistaken /remove wants
    the last version back, while noticing something went wrong on Tuesday
    wants a day-level history to go back to.
    """
    stem   = _BOOK_FILE.stem
    folder = _BOOK_FILE.parent
    try:
        shutil.copy2(_BOOK_FILE, folder / f"{stem}.bak.json")

        daily = folder / f"{stem}.bak-{datetime.now(timezone.utc):%Y-%m-%d}.json"
        if not daily.exists():
            shutil.copy2(_BOOK_FILE, daily)

        # Pruned on every write rather than only when a new day's copy is made.
        # Tied to that, a backlog left by an earlier run would sit there until
        # the date happened to roll over.
        for old in sorted(folder.glob(f"{stem}.bak-*.json"),
                          key=lambda p: p.name, reverse=True)[config.KEEP_BACKUP_DAYS:]:
            old.unlink(missing_ok=True)
    except OSError as e:
        print(f"  [book] could not write a backup: {e}", file=sys.stderr)


# ── Halt switch ───────────────────────────────────────────────────────────────

def is_halted() -> tuple[bool, str]:
    data = load()
    return bool(data.get("halted")), data.get("halted_by", "")


def set_halted(halted: bool, by: str) -> None:
    with _lock:
        data = load()
        data["halted"]    = halted
        data["halted_by"] = by if halted else ""
        data["halted_at"] = _now() if halted else ""
        save(data)


# ── Costs ─────────────────────────────────────────────────────────────────────

def commission(quantity: float, price: float, currency: str = "") -> float:
    """
    IG's share CFD commission, per side.

    Charged differently by market: UK shares are a percentage of consideration
    with a floor, US shares are per share with a floor. `price` is in book
    money; `currency` says which market the instrument actually trades in,
    since that is what decides the schedule rather than what the book is
    denominated in.
    """
    value = abs(quantity) * price
    major, _ = money.normalise(currency or config.BOOK_CURRENCY)

    if major == "USD":
        # Quoted in dollars, so the floor is too; the book is not.
        fee   = abs(quantity) * config.COMMISSION_PER_SHARE_US
        floor = config.COMMISSION_MIN_US
        fee   = money.to_book(max(fee, floor), "USD")
    else:
        fee = max(value * config.COMMISSION_PCT_UK, config.COMMISSION_MIN_UK)

    fee += config.COMMISSION_FLAT
    if config.COMMISSION_MAX_PCT:
        fee = min(fee, value * config.COMMISSION_MAX_PCT)
    return round(fee, 2)


def fx_fee(quantity: float, price: float, currency: str = "") -> float:
    """
    What IG takes for converting, charged each way on anything not in the
    account currency.

    Separate from commission because it is much the larger of the two and
    behaves differently: it scales with the whole trade rather than with the
    share count, so it is the thing that decides whether a US trade is worth
    doing at all from a pound account.
    """
    major, _ = money.normalise(currency or config.BOOK_CURRENCY)
    if major == config.BOOK_CURRENCY or not config.FX_FEE_PCT:
        return 0.0
    return round(abs(quantity) * price * config.FX_FEE_PCT, 2)


def reg_fees(side: str, quantity: float, price: float,
             currency: str = "") -> float:
    """
    The costs that are not commission: conversion, and stamp duty if the
    account ever pays it.

    Modelled apart from commission because they are not symmetric with it.
    Conversion is charged both ways and scales with value; stamp duty, on an
    account that pays it, lands on purchases only. A CFD account pays no stamp
    duty, so that term is zero here and the arithmetic still says why.
    """
    fees = fx_fee(quantity, price, currency)
    if side.upper() == "BUY" and config.STAMP_DUTY_PCT:
        fees += abs(quantity) * price * config.STAMP_DUTY_PCT
    return round(fees, 2)


def total_cost(side: str, quantity: float, price: float,
               currency: str = "") -> tuple[float, float]:
    """(commission, everything else) for one side of a trade."""
    return (commission(quantity, price, currency),
            reg_fees(side, quantity, price, currency))


def funding_rate(side: str) -> float:
    """
    What holding a CFD overnight costs, per year.

    A CFD long is a borrowed position, so it is charged to hold — which a cash
    account would not be, and which is the cost people most often forget is
    there. IG adds its admin fee to the benchmark for a long, and takes it off
    for a short, which at ordinary rates leaves a short paying too.
    """
    if side.upper() == "BUY":
        return config.BENCHMARK_RATE + config.OVERNIGHT_ADMIN_PCT
    return max(0.0, config.OVERNIGHT_ADMIN_PCT - config.BENCHMARK_RATE)


def borrow_rate(ticker: str) -> float:
    """
    What a short costs to hold, per year.

    One number for everything. Per-ticker rates were settable once, which meant
    modelling a cost the broker already charges and the account already knows —
    `/reconcile` is what makes the book match the real bill. This accrual
    exists so the cost shows up as it builds rather than arriving as one
    unexplained gap, so being approximately right is the whole job.
    """
    return config.DEFAULT_BORROW_RATE


# ── The book, derived ─────────────────────────────────────────────────────────

class Book:
    """
    The book. One cash balance, one set of positions, shared by everybody.

    Replayed from every filled entry regardless of who made it, because there
    is one account and one pot. What stays per-person is the *credit*: each
    entry's realised P&L, holding period and size are recorded against whoever
    made that trade, and the member summaries are built from those. Nobody owns
    a share of the book; they own their own record of decisions.

    Also the shape risk.py checks against — position_size(), gross_exposure()
    and cash — so the rules are written once and do not know where the numbers
    came from.
    """

    def __init__(self, data: dict | None = None):
        book = data if data is not None else load()

        self.cash:      float = config.STARTING_CASH
        self.realized:  float = 0.0     # net of all costs
        self.fees:      float = 0.0     # commission
        self.reg_fees:  float = 0.0     # SEC + FINRA, sells only
        self.borrow:    float = 0.0     # short borrow charged
        self.adjustments: float = 0.0   # reconciled against the real account
        self.estimated_costs: float = 0.0   # cost the bot guessed rather than read
        self.trades:    int   = 0       # filled trades only
        self.first_benchmark: float | None = None

        self._positions: dict[str, dict] = {}
        self.pnl_by_trade:     dict[int, float] = {}
        self.closing_by_trade: dict[int, float] = {}
        self.hold_days:        dict[int, float] = {}
        # Entry id -> the trade's size as a percentage of the book at the time,
        # recorded only for trades that put risk on. Relative position size is
        # the best-evidenced retail failure mode there is: a Journal of
        # Empirical Finance study of retail data found that traders taking
        # relatively larger positions showed measurably worse entry and exit
        # timing, and that this was a better overconfidence signal than how
        # often they traded. An absolute dollar figure cannot show it; a
        # percentage of the book can.
        self.size_pct_by_trade: dict[int, float] = {}
        # Entry id -> who made it, so a summary can be built per person without
        # the book itself being split.
        self.owner_of: dict[int, str] = {}

        for entry in book["entries"]:
            kind = entry.get("kind", "TRADE")
            if kind == "TRADE":
                if entry.get("status") != FILLED:
                    continue
                self._apply_trade(entry)
                self.trades += 1
                if self.first_benchmark is None and entry.get("benchmark_price"):
                    self.first_benchmark = float(entry["benchmark_price"])
            elif kind == "DIVIDEND":
                self._apply_dividend(entry)
            elif kind == "BORROW":
                self._apply_borrow(entry)
            elif kind == "ADJUST":
                self._apply_adjustment(entry)
            self.owner_of[entry["id"]] = entry["user_id"]

    # -- replay ------------------------------------------------------------

    def _apply_dividend(self, entry: dict) -> None:
        amount = float(entry["amount"])
        self.cash     += amount
        self.realized += amount
        self.pnl_by_trade[entry["id"]]     = amount
        self.closing_by_trade[entry["id"]] = 0.0

    def _apply_adjustment(self, entry: dict) -> None:
        """Cash moved to match the real account, either way."""
        amount = float(entry["amount"])
        self.cash     += amount
        self.realized += amount
        self.adjustments += amount
        self.pnl_by_trade[entry["id"]]     = amount
        self.closing_by_trade[entry["id"]] = 0.0

    def _apply_borrow(self, entry: dict) -> None:
        amount = float(entry["amount"])
        self.cash     -= amount
        self.realized -= amount
        self.borrow   += amount
        self.pnl_by_trade[entry["id"]]     = -amount
        self.closing_by_trade[entry["id"]] = 0.0

    def _apply_trade(self, entry: dict) -> None:
        ticker = entry["ticker"]
        qty    = float(entry["quantity"])
        price  = float(entry["fill_price"])
        comm   = float(entry.get("commission") or 0.0)
        reg    = float(entry.get("reg_fees") or 0.0)
        cost   = comm + reg
        signed = qty if entry["side"] == "BUY" else -qty
        when   = _ts(entry.get("filled_at") or entry["requested_at"]).timestamp()

        book_before = self.cash + sum(p["qty"] * p["avg_cost"]
                                      for p in self._positions.values())

        pos  = self._positions.setdefault(
            ticker, {"qty": 0.0, "avg_cost": 0.0, "open_ts": when}
        )
        held = pos["qty"]
        avg  = pos["avg_cost"]
        realised = 0.0
        closing  = 0.0
        hold     = 0.0

        if held == 0 or (held > 0) == (signed > 0):
            # Risk going on, so this one counts as a sizing decision.
            if book_before > 0:
                self.size_pct_by_trade[entry["id"]] = qty * price / book_before * 100
            # Opening, or adding in the same direction. The open timestamp is
            # weighted the same way the cost is, so holding period means
            # "weighted average time held" rather than "since the first lot".
            new_qty         = held + signed
            pos["avg_cost"] = (abs(held) * avg + qty * price) / abs(new_qty)
            pos["open_ts"]  = ((abs(held) * pos["open_ts"] + qty * when)
                               / abs(new_qty)) if held else when
            pos["qty"]      = new_qty
        else:
            closing  = min(qty, abs(held))
            realised = (price - avg) * closing * (1 if held > 0 else -1)
            hold     = max(0.0, (when - pos["open_ts"]) / 86_400.0)
            new_qty  = held + signed
            pos["qty"] = new_qty
            if qty > closing:
                pos["avg_cost"] = price      # crossed flat and opened the other way
                pos["open_ts"]  = when
            elif new_qty == 0:
                pos["avg_cost"] = 0.0

        self.cash     -= signed * price
        self.cash     -= cost
        self.fees     += comm
        self.reg_fees += reg
        if not entry.get("costs_actual"):
            self.estimated_costs += comm + reg
        self.realized += realised - cost

        self.pnl_by_trade[entry["id"]]     = realised - cost
        self.closing_by_trade[entry["id"]] = closing
        if closing:
            self.hold_days[entry["id"]] = hold

        if pos["qty"] == 0:
            self._positions.pop(ticker, None)

    # -- views -------------------------------------------------------------

    def positions(self) -> dict[str, dict]:
        return dict(self._positions)

    def position_size(self, ticker: str) -> float:
        pos = self._positions.get(ticker.upper())
        return float(pos["qty"]) if pos else 0.0

    def gross_exposure(self, marks: dict[str, float] | None = None) -> float:
        marks = marks or {}
        return sum(abs(p["qty"] * marks.get(t, p["avg_cost"]))
                   for t, p in self._positions.items())

    def market_value(self, marks: dict[str, float] | None = None) -> float:
        marks = marks or {}
        return sum(p["qty"] * marks.get(t, p["avg_cost"])
                   for t, p in self._positions.items())

    def equity(self, marks: dict[str, float] | None = None) -> float:
        return self.cash + self.market_value(marks)

    def shorts(self) -> dict[str, dict]:
        return {t: p for t, p in self._positions.items() if p["qty"] < 0}

    def entries_of(self, user_id: int | str) -> list[int]:
        """Entry ids this member is responsible for."""
        uid = str(user_id)
        return [eid for eid, owner in self.owner_of.items() if owner == uid]


def members(data: dict | None = None) -> list[str]:
    """
    Everybody who has made an entry.

    Borrow charges carry an empty user_id on purpose — they are the book's cost
    rather than anybody's trade — so they are filtered out here. Without this
    the scoreboard grows a phantom member whose entire record is the interest
    on the shorts.
    """
    seen: list[str] = []
    for entry in (data or load())["entries"]:
        uid = entry.get("user_id")
        if uid and uid not in seen:
            seen.append(uid)
    return seen


def held_tickers() -> set[str]:
    return set(Book().positions())


def traded_tickers(user_id: int) -> list[str]:
    seen: list[str] = []
    for entry in reversed(load()["entries"]):
        t = entry.get("ticker")
        if entry["user_id"] == str(user_id) and t and t not in seen:
            seen.append(t)
    return seen


def pnl_by_trade() -> dict[int, float]:
    return Book().pnl_by_trade


# ── Manual marks ──────────────────────────────────────────────────────────────

def set_mark(ticker: str, price: float, by: str) -> None:
    ticker = ticker.upper().strip().lstrip("$")
    with _lock:
        data = load()
        if price <= 0:
            data["marks"].pop(ticker, None)
        else:
            data["marks"][ticker] = {"price": float(price), "ts": _now(), "by": by}
        save(data)


def manual_marks() -> dict[str, dict]:
    return load()["marks"]


def apply_manual_marks(marks: dict[str, float]) -> tuple[dict[str, float], set[str]]:
    """Overlay manual marks on feed marks. Returns (merged, which are manual)."""
    merged = dict(marks)
    manual = manual_marks()
    for ticker, entry in manual.items():
        merged[ticker] = float(entry["price"])
    return merged, set(manual)


# ── The queue ─────────────────────────────────────────────────────────────────

def _append(data: dict, entry: dict) -> dict:
    entry["id"] = data["next_id"]
    data["next_id"] += 1
    data["entries"].append(entry)
    return entry


def request(
    *,
    user_id: int,
    user_name: str,
    ticker: str,
    side: str,
    quantity: float,
    request_price: float | None,
    limit: float | None = None,
    target: float | None = None,
    stop: float | None = None,
    note: str = "",
    benchmark_price: float | None = None,
    order_type: str = "",
    trigger: float | None = None,
    trail_pct: float | None = None,
    protects: int | None = None,
    currency: str = "",
    horizon: str = "",
    portion: float | None = None,
    stake: float | None = None,
) -> dict:
    """
    Put a trade on the queue. Nothing happens to the book yet.

    request_price is the market at the moment the idea was had, kept so the
    fill can be measured against it later. A pending request is not a position
    and deliberately has no effect on cash, exposure or the standings.
    """
    ticker = ticker.upper().strip().lstrip("$")
    side   = side.upper()

    if side not in ("BUY", "SELL"):
        raise TradeError("Side must be BUY or SELL.")
    if quantity <= 0:
        raise TradeError("Quantity must be positive.")

    halted, by = is_halted()
    if halted:
        raise TradeError(f"The book is halted{f' by {by}' if by else ''}.")

    with _lock:
        data = load()
        mine = [e for e in data["entries"]
                if e.get("kind", "TRADE") == "TRADE"
                and e["user_id"] == str(user_id)
                and e.get("status") == PENDING]
        mine = [e for e in mine if e.get("order_type") not in PROTECTIVE]
        if len(mine) >= config.MAX_PENDING_PER_USER:
            raise TradeError(
                f"You already have {len(mine)} requests waiting, the limit. "
                "Let those fill or cancel one first."
            )

        kind_of_order = order_type or (LIMIT if limit else MARKET)
        entry = _append(data, {
            "kind":            "TRADE",
            "status":          PENDING,
            "order_type":      kind_of_order,
            "trigger":         float(trigger) if trigger else None,
            "trail_pct":       float(trail_pct) if trail_pct else None,
            # Where the trail is measured from, updated as the price moves.
            "high_water":      float(request_price) if trail_pct and request_price else None,
            "protects":        int(protects) if protects else None,
            "user_id":         str(user_id),
            "user_name":       user_name,
            "ticker":          ticker,
            "side":            side,
            "quantity":        float(quantity),
            "limit":           float(limit) if limit else None,
            "target":          float(target) if target else None,
            "stop":            float(stop) if stop else None,
            "note":            note[:200],
            "requested_at":    _now(),
            "request_price":   float(request_price) if request_price else None,
            # What the exchange quotes this in, as the feed reported it. Every
            # number in the book is in the book's own currency; this is kept so
            # a price typed off the broker's screen can be read back in the
            # units it was actually shown in. London quotes in pence, and a
            # pence price read as pounds is wrong by a hundred.
            "currency":        currency or "",
            "native_price":    None,
            # What goes on the ticket. Worked out at request time and stored,
            # rather than recomputed wherever it is shown, so the number she
            # reads in the queue is the number she was pinged with.
            "stake":           round(float(stake), 2) if stake else None,
            # How long this was meant to last. Part of the plan, like the
            # target and the stop, and checked the same way afterwards.
            "horizon":         horizon if horizon in config.HORIZONS else "",
            # Scaling in, as a share of a full position rather than a share
            # count and a number of goes. "A third of a full position" is how
            # people actually think about it, and it needs no decision about
            # the final size before the first trade is on.
            "portion":         float(portion) if portion else None,
            "benchmark_price": None,
            "fill_price":      None,
            "filled_at":       None,
            "filled_by":       "",
            "commission":      None,
            "reg_fees":        None,
            "reject_reason":   "",
        })
        save(data)
        return dict(entry)


def fill(entry_id: int, price: float, by: str,
         benchmark_price: float | None = None,
         cost: float | None = None,
         native_price: float | None = None) -> dict:
    """
    Record what was actually got. This is the moment the book changes.

    `price` is in the book's own currency, converted before it gets here.
    `native_price` is what was actually typed, in whatever the exchange quotes
    in, kept only so the fill can be read back in the units it was read off.

    `cost` is what the broker actually charged, taken off the confirmation.
    Supply it and the book matches the statement exactly. Left out, the cost is
    estimated from a formula and flagged as an estimate — because a guess at a
    number somebody can simply read is a guess that did not need making.

    Re-checks cash and the shorting rule against the book as it stands now,
    because a request can sit on the queue while other trades fill around it.
    """
    if price <= 0:
        raise TradeError("A fill price must be positive.")

    with _lock:
        data  = load()
        entry = _find(data, entry_id)
        if entry.get("kind", "TRADE") != "TRADE":
            raise TradeError(f"Entry #{entry_id} is not a trade request.")
        # A resting order can be confirmed too: the bot may have spotted it
        # going, or she may simply have seen the fill before the bot did.
        if entry["status"] not in (PENDING, RESTING, TRIGGERED):
            raise TradeError(f"#{entry_id} is already {entry['status'].lower()}.")

        qty  = float(entry["quantity"])
        side = entry["side"]
        if cost is None:
            comm, reg = total_cost(side, qty, price, entry.get("currency", ""))
            actual    = False
        else:
            comm, reg, actual = float(cost), 0.0, True

        account = Book(data)
        held    = account.position_size(entry["ticker"])

        if side == "BUY" and qty * price + comm + reg > account.cash + 1e-6:
            raise TradeError(
                f"{entry['user_name']} no longer has the cash for this: it costs "
                f"{qty * price + comm + reg:,.2f} and they have "
                f"{account.cash:,.2f}. Reject it, or they can cancel and re-request smaller."
            )
        if not config.ALLOW_SHORTS and side == "SELL" and qty > max(held, 0.0):
            raise TradeError(
                f"{entry['user_name']} only holds {held:,.0f} {entry['ticker']} "
                "now, and shorting is off. Reject it."
            )

        entry["status"]          = FILLED
        entry["fill_price"]      = float(price)
        entry["filled_at"]       = _now()
        entry["filled_by"]       = by
        entry["commission"]      = comm
        entry["reg_fees"]        = reg
        entry["costs_actual"]    = actual
        entry["benchmark_price"] = float(benchmark_price) if benchmark_price else None
        entry["native_price"]    = float(native_price) if native_price else None
        save(data)
        return dict(entry)


def cancel_request(entry_id: int, user_id: int, *, force: bool = False) -> dict:
    with _lock:
        data  = load()
        entry = _find(data, entry_id)
        if entry.get("status") != PENDING:
            raise TradeError(f"#{entry_id} is not pending.")
        if not force and entry["user_id"] != str(user_id):
            raise TradeError("That request is someone else's.")
        entry["status"]    = CANCELLED
        entry["closed_at"]  = _now()
        save(data)
        return dict(entry)


def reject(entry_id: int, by: str, reason: str = "") -> dict:
    """
    Mark a request unfillable — halted, no borrow, no liquidity, gone too far.

    The queue needs this or it jams on the first thing that cannot be done.
    """
    with _lock:
        data  = load()
        entry = _find(data, entry_id)
        if entry.get("status") != PENDING:
            raise TradeError(f"#{entry_id} is not pending.")
        entry["status"]        = REJECTED
        entry["reject_reason"] = reason[:200] or "unfillable"
        entry["filled_by"]     = by
        entry["closed_at"]     = _now()
        save(data)
        return dict(entry)


def _find(data: dict, entry_id: int) -> dict:
    for entry in data["entries"]:
        if entry["id"] == int(entry_id):
            return entry
    raise TradeError(f"No entry with id {entry_id}.")


def get_entry(entry_id: int) -> dict:
    """One entry by id, as a copy. Raises if it is not there."""
    return dict(_find(load(), entry_id))


def last_entry(user_id: int) -> dict:
    """A member's most recent entry, without removing it — for /undo's preview."""
    for entry in reversed(load()["entries"]):
        if entry["user_id"] == str(user_id):
            return dict(entry)
    raise TradeError("You have no entries to undo.")


def preview_without(entry_id: int) -> tuple[dict, "Account"]:
    """
    What the book would look like with this entry gone, without removing it.

    Only possible because positions are replayed rather than mutated: drop the
    row from a copy held in memory, replay, and the result is exactly what a
    real removal would produce. So a confirmation can show the consequence
    instead of asking "are you sure?" about nothing in particular.
    """
    data  = load()
    entry = dict(_find(data, entry_id))
    data["entries"] = [e for e in data["entries"] if e["id"] != int(entry_id)]
    return entry, Book(data)


def pending(user_id: int | None = None) -> list[dict]:
    """Waiting on whoever fills. Oldest first — the order to work them in."""
    out = [e for e in load()["entries"]
           if e.get("kind", "TRADE") == "TRADE" and e.get("status") == PENDING]
    if user_id is not None:
        out = [e for e in out if e["user_id"] == str(user_id)]
    return out


def resting(user_id: int | None = None) -> list[dict]:
    """
    Sitting at the broker, waiting on the market rather than on a person.

    Kept apart from pending on purpose: one is a to-do list and the other is
    protection already in place, and showing them together would make the queue
    look permanently full.
    """
    out = [e for e in load()["entries"]
           if e.get("kind", "TRADE") == "TRADE"
           and e.get("status") in (RESTING, TRIGGERED)]
    if user_id is not None:
        out = [e for e in out if e["user_id"] == str(user_id)]
    return out


def protect_from(entry: dict, price: float | None) -> dict | None:
    """
    Turn a stated stop into a real order to be placed.

    Somebody who wrote `stop:320` on the way in meant it. Making them type it
    again as a separate command is how a stated plan stays a stated plan — so
    the order is raised automatically the moment the position exists, and the
    only thing left is placing it.
    """
    stop = entry.get("stop")
    if not stop or entry.get("order_type") in PROTECTIVE:
        return None
    side = "SELL" if entry["side"] == "BUY" else "BUY"
    return request(
        user_id=int(entry["user_id"]), user_name=entry["user_name"],
        ticker=entry["ticker"], side=side, quantity=float(entry["quantity"]),
        request_price=price, order_type=STOP, trigger=float(stop),
        protects=entry["id"],
        note=f"the stop they set on #{entry['id']}",
    )


def protection_on(ticker: str) -> list[dict]:
    """Orders standing guard over a ticker, queued or already at the broker."""
    ticker = ticker.upper()
    return [e for e in load()["entries"]
            if e.get("kind", "TRADE") == "TRADE"
            and e.get("ticker") == ticker
            and e.get("order_type") in PROTECTIVE
            and e.get("status") in (PENDING, RESTING)]


def mark_resting(entry_id: int, by: str) -> dict:
    """Record that the order is now live at the broker."""
    with _lock:
        data  = load()
        entry = _find(data, entry_id)
        if entry.get("status") != PENDING:
            raise TradeError(f"#{entry_id} is {entry.get('status','').lower()}, "
                             "not waiting to be placed.")
        entry["status"]    = RESTING
        entry["placed_at"] = _now()
        entry["filled_by"] = by
        save(data)
        return dict(entry)


def trigger_level(entry: dict) -> float | None:
    """
    Where this order actually fires right now.

    For a trailing stop that is not the number anybody typed: it is the high
    water mark since it was placed, less the trail. The broker tracks its own;
    this exists so the channel can see where the protection currently sits
    rather than where it started.
    """
    if entry.get("order_type") == TRAILING:
        high = entry.get("high_water")
        pct  = entry.get("trail_pct")
        if not high or not pct:
            return entry.get("trigger")
        if entry["side"] == "SELL":          # protecting a long
            return round(high * (1 - pct / 100.0), 4)
        return round(high * (1 + pct / 100.0), 4)   # protecting a short
    return entry.get("trigger")


def fired(entry: dict, price: float) -> bool:
    """Has the market gone through this order's level?"""
    level = trigger_level(entry)
    if not level:
        return False
    return price <= level if entry["side"] == "SELL" else price >= level


def watch_resting(marks: dict[str, float]) -> tuple[list[dict], list[dict]]:
    """
    Move trailing stops up, and catch the ones the market has gone through.

    Returns (fired, nearly). This is the part that means nobody has to sit
    watching: a stop can go at three in the morning, and the person filling
    should be told it went rather than having to notice.

    A trigger is not a fill — the price is whatever the broker actually got,
    which only a human can read. So this marks it TRIGGERED and asks.
    """
    went: list[dict] = []
    close: list[dict] = []
    with _lock:
        data    = load()
        changed = False
        for entry in data["entries"]:
            if (entry.get("kind", "TRADE") != "TRADE"
                    or entry.get("status") != RESTING):
                continue
            price = marks.get(entry["ticker"])
            if not price:
                continue

            # Trailing stops only ever ratchet in the direction that protects.
            if entry.get("order_type") == TRAILING and entry.get("trail_pct"):
                high = entry.get("high_water") or price
                moved = (price > high) if entry["side"] == "SELL" else (price < high)
                if moved:
                    entry["high_water"] = price
                    changed = True

            level = trigger_level(entry)
            if not level:
                continue

            if fired(entry, price):
                entry["status"]       = TRIGGERED
                entry["triggered_at"] = _now()
                entry["trigger_price"] = price
                went.append(dict(entry))
                changed = True
            elif not entry.get("warned_near"):
                gap = abs(price - level) / level * 100
                if gap <= config.STOP_WARN_PCT:
                    entry["warned_near"] = True
                    changed = True
                    close.append({**entry, "level": level, "price": price,
                                  "gap": gap})
        if changed:
            save(data)
    return went, close


def committed(marks: dict[str, float] | None = None) -> dict:
    """
    What the queue has already spoken for.

    Checking a request against the book alone is checking it against a book
    that does not exist yet. Six people can each ask for something comfortably
    inside every limit and collectively ask for more than the account holds —
    every one of them approved, and the person filling finds out five fills
    later. The queue has to count.

    Pending sells are deliberately not credited back as cash. They have not
    happened, and being optimistic about money that has not arrived is how the
    gap opens in the first place.
    """
    marks = marks or {}
    cash  = 0.0
    tickers: dict[str, float] = {}
    # Only what is waiting on a person. Orders already resting at the broker
    # are exits on positions the book already has; counting them would reserve
    # cash against a sale.
    for e in pending():
        # Protective orders are exits on a position the book already holds, so
        # they reserve nothing. Counting them would make a stop look like a
        # sale that had already happened.
        if e.get("order_type") in PROTECTIVE:
            continue
        ticker = e["ticker"]
        qty    = float(e["quantity"])
        basis  = (e.get("limit") or marks.get(ticker)
                  or e.get("request_price") or 0.0)
        if e["side"] == "BUY":
            cash += qty * float(basis)
            tickers[ticker] = tickers.get(ticker, 0.0) + qty
        else:
            tickers[ticker] = tickers.get(ticker, 0.0) - qty
    return {"cash": round(cash, 2), "tickers": tickers,
            "requests": len(pending())}


def settled_since(start: datetime) -> list[dict]:
    """
    Requests that stopped being outstanding since `start` — filled, rejected or
    cancelled. The other half of the picture: a queue that only shows what is
    left says nothing about whether anything is getting done.
    """
    out = []
    for e in load()["entries"]:
        if e.get("kind", "TRADE") != "TRADE":
            continue
        if e.get("status") not in (FILLED, REJECTED, CANCELLED):
            continue
        when = e.get("filled_at") or e.get("closed_at")
        if when and _ts(when) >= start:
            out.append(e)
    return sorted(out, key=lambda e: e.get("filled_at") or e.get("closed_at") or "")


def settled_today() -> list[dict]:
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return settled_since(start)


# ── Other entries ─────────────────────────────────────────────────────────────

def record_dividend(*, user_id: int, user_name: str, ticker: str,
                    amount: float, note: str = "") -> dict:
    ticker = ticker.upper().strip().lstrip("$")
    if amount <= 0:
        raise TradeError("A dividend amount must be positive.")
    if amount > config.MAX_ORDER_USD:
        raise TradeError(
            f"{amount:,.2f} is over the {config.MAX_ORDER_USD:,.0f} cap on a "
            "single entry. Check the decimal point."
        )
    halted, by = is_halted()
    if halted:
        raise TradeError(f"The book is halted{f' by {by}' if by else ''}.")

    with _lock:
        data  = load()
        entry = _append(data, {
            "kind":      "DIVIDEND",
            "ts":        _now(),
            "user_id":   str(user_id),
            "user_name": user_name,
            "ticker":    ticker,
            "amount":    float(amount),
            "note":      note[:200],
        })
        save(data)
        return dict(entry)


def reconciliation_age() -> tuple[int | None, float]:
    """
    (days since the book was last squared against the account, drift so far).

    The second number is what the book had to guess at rather than read — the
    likeliest source of any gap, and the reason to go and look.
    """
    data = load()
    book = Book(data)
    last = data.get("last_reconciled") or ""
    if not last:
        # Never reconciled: measure from the first entry instead, so a brand
        # new book is not nagged on day one.
        first = next((e for e in data["entries"] if e.get("ts")
                      or e.get("requested_at")), None)
        if not first:
            return None, 0.0
        last = first.get("filled_at") or first.get("requested_at") or first.get("ts")
    days = (datetime.now(timezone.utc) - _ts(last)).days
    return days, book.estimated_costs


def reconcile_due() -> bool:
    days, _ = reconciliation_age()
    return days is not None and days >= config.RECONCILE_EVERY_DAYS


def record_adjustment(*, user_id: int, user_name: str, amount: float,
                      reason: str = "") -> dict:
    """
    Move the book's cash to match the real account.

    The catch-all for everything a formula would otherwise have to guess:
    commission the estimate got wrong, borrow actually charged, interest,
    corporate actions, a fee nobody predicted. Rather than model each one,
    read the real balance and book the difference — the account is the source
    of truth, and this is how the book defers to it.
    """
    if amount == 0:
        raise TradeError("That is already the book's cash — nothing to adjust.")

    with _lock:
        data  = load()
        data["last_reconciled"] = _now()
        entry = _append(data, {
            "kind":      "ADJUST",
            "ts":        _now(),
            "user_id":   "",             # the book's, not anybody's trade
            "user_name": user_name,
            "ticker":    "",
            "amount":    float(amount),
            "note":      (reason or "reconciled against the account")[:200],
        })
        save(data)
        return dict(entry)


def remove(entry_id: int, user_id: int, *, force: bool = False) -> dict:
    """Delete any one entry. Safe because the book is replayed, not mutated."""
    with _lock:
        data = load()
        for i, entry in enumerate(data["entries"]):
            if entry["id"] != int(entry_id):
                continue
            if not force and entry["user_id"] != str(user_id):
                raise TradeError("That entry belongs to someone else.")
            removed = data["entries"].pop(i)
            save(data)
            return removed
    raise TradeError(f"No entry with id {entry_id}.")


def undo_last(user_id: int) -> dict:
    with _lock:
        data = load()
        for i in range(len(data["entries"]) - 1, -1, -1):
            if data["entries"][i]["user_id"] == str(user_id):
                entry = data["entries"].pop(i)
                save(data)
                return entry
    raise TradeError("You have no entries to undo.")


# ── Short borrow accrual ──────────────────────────────────────────────────────

def accrue_borrow(marks: dict[str, float] | None = None,
                  today: str | None = None) -> list[dict]:
    """
    Charge a day's borrow on every open short. Idempotent per calendar day.

    Approximate in one respect worth naming: a day is charged at the mark
    available when the accrual runs, not that day's close. Over a long short
    that drifts, but the alternative is a historical price series this does not
    have, and the error is small beside the rate itself.
    """
    marks  = marks or {}
    today  = today or _today()
    charges: list[dict] = []

    with _lock:
        data = load()
        last = data.get("last_borrow_date") or ""
        if last >= today:
            return []

        # Catch up a day at a time if the bot was down, so a week offline does
        # not silently waive a week of borrow.
        start = date.fromisoformat(last) + timedelta(days=1) if last else date.fromisoformat(today)
        end   = date.fromisoformat(today)
        days  = (end - start).days + 1
        if days <= 0:
            data["last_borrow_date"] = today
            save(data)
            return []

        account = Book(data)
        # Charged once against the book, not once per member: there is one
        # short position, so there is one borrow bill.
        for ticker, pos in account.shorts().items():
            mark = marks.get(ticker, pos["avg_cost"])
            rate = borrow_rate(ticker)
            amount = abs(pos["qty"]) * mark * rate / config.BORROW_DAY_COUNT * days
            if amount < 0.01:
                continue
            charges.append(_append(data, {
                "kind":      "BORROW",
                "ts":        _now(),
                "user_id":   "",            # the book's cost, nobody's trade
                "user_name": "the book",
                "ticker":    ticker,
                "amount":    round(amount, 2),
                "rate":      rate,
                "days":      days,
                "note":      f"{rate * 100:.1f}%/yr on {abs(pos['qty']):,.0f} "
                             f"shares for {days} day(s)",
            }))
        data["last_borrow_date"] = today
        save(data)
    return [dict(c) for c in charges]


# ── Snapshots, drawdown and the benchmark ─────────────────────────────────────

def snapshot(marks: dict[str, float] | None = None,
             benchmark: float | None = None,
             today: str | None = None) -> int:
    """
    Record each member's equity for the day. Idempotent per member per day.

    Max drawdown and an equity curve cannot be reconstructed after the fact, so
    this is the one thing that has to be written as it happens rather than
    derived later.
    """
    marks = marks or {}
    today = today or _today()
    taken = 0
    with _lock:
        data = load()
        if today not in {s["date"] for s in data["snapshots"]}:
            data["snapshots"].append({
                "date":      today,
                "equity":    round(Book(data).equity(marks), 2),
                "benchmark": float(benchmark) if benchmark else None,
            })
            taken = 1
        if taken:
            cutoff = (datetime.now(timezone.utc).date()
                      - timedelta(days=config.KEEP_SNAPSHOT_DAYS)).isoformat()
            data["snapshots"] = [s for s in data["snapshots"] if s["date"] >= cutoff]
            save(data)
    return taken


def expire_stale(max_age_hours: float | None = None) -> list[dict]:
    """
    Take requests off the queue once the idea behind them has gone stale.

    A request is an opinion about a price. Left on the queue for two days it
    is an opinion about a price that no longer exists, and filling it is worse
    than not filling it — the person who asked has moved on, and the filler is
    being asked to place yesterday's trade at today's price.

    Protective orders are exempt. A stop waiting to be placed is protecting a
    position that still exists, and quietly dropping it would leave the book
    unguarded without anybody being told.
    """
    hours  = config.REQUEST_EXPIRY_HOURS if max_age_hours is None else max_age_hours
    if not hours:
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

    gone: list[dict] = []
    with _lock:
        data = load()
        for entry in data["entries"]:
            if (entry.get("kind", "TRADE") != "TRADE"
                    or entry.get("status") != PENDING
                    or entry.get("order_type") in PROTECTIVE):
                continue
            if _ts(entry["requested_at"]) >= cutoff:
                continue
            entry["status"]        = CANCELLED
            entry["cancelled_at"]  = _now()
            entry["reject_reason"] = f"expired after {hours:g}h unfilled"
            gone.append(dict(entry))
        if gone:
            save(data)
    return gone


def cancel_all(user_id: int) -> list[dict]:
    """Everything of theirs still waiting. Protective orders stay."""
    gone: list[dict] = []
    with _lock:
        data = load()
        for entry in data["entries"]:
            if (entry.get("kind", "TRADE") != "TRADE"
                    or entry.get("status") != PENDING
                    or entry.get("order_type") in PROTECTIVE
                    or entry["user_id"] != str(user_id)):
                continue
            entry["status"]       = CANCELLED
            entry["cancelled_at"] = _now()
            gone.append(dict(entry))
        if gone:
            save(data)
    return gone


def content_intent_ok() -> bool:
    """Did the last run find that message text comes through? Unknown is no."""
    return bool(load().get("message_content_ok"))


def content_intent_refused(within_hours: float = 24.0) -> bool:
    """Did the gateway turn us down recently? Then stop guessing otherwise."""
    when = load().get("message_content_refused_at") or ""
    if not when:
        return False
    try:
        then = datetime.fromisoformat(when)
    except ValueError:
        return False
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds() < within_hours * 3600


def note_content_refused() -> None:
    with _lock:
        data = load()
        data["message_content_ok"] = False
        data["message_content_refused_at"] = _now()
        save(data)


def set_content_intent(ok: bool) -> None:
    with _lock:
        data = load()
        if data.get("message_content_ok") != ok:
            data["message_content_ok"] = ok
            save(data)


def mark_online(message_id: int | str | None = None) -> None:
    """
    Note that the bot is running, and how far it has read.

    Called on a heartbeat rather than only at startup, so the record of when
    it was last alive is accurate to the minute. That is what makes the length
    of an absence knowable: nothing else in the file would show it.
    """
    with _lock:
        data = load()
        data["last_online_at"] = _now()
        if message_id is not None:
            # Snowflakes only ever increase, so never walk the mark backwards:
            # a message handled out of order must not re-expose older ones.
            current = int(data.get("last_seen_message_id") or 0)
            if int(message_id) > current:
                data["last_seen_message_id"] = str(message_id)
        save(data)


def absence() -> tuple[str, float]:
    """
    (when it was last running, hours since). ("", 0.0) the first time ever.

    First run is deliberately not an absence. There is no history to recover
    and announcing a downtime that never happened is worse than saying nothing.
    """
    data = load()
    last = data.get("last_online_at") or ""
    if not last:
        return "", 0.0
    try:
        then = datetime.fromisoformat(last)
    except ValueError:
        return "", 0.0
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    gap = (datetime.now(timezone.utc) - then).total_seconds() / 3600
    return last, max(0.0, gap)


def housekeeping_due(today: str | None = None) -> bool:
    """
    Is there a borrow charge or an equity snapshot still owed for today?

    Checked before any price is fetched. Both jobs run once a day, but the
    background task wakes every minute — asking the feed for every held ticker
    each time spent a fifth of the daily quote budget to discover, 1,439 times
    out of 1,440, that there was nothing to do.
    """
    today  = today or _today()
    data   = load()
    people = members(data)
    if not people:
        return False      # nobody has traded, so there is nothing to charge or record
    if (data.get("last_borrow_date") or "") < today:
        return True
    return today not in {s["date"] for s in data["snapshots"]}


def equity_curve() -> list[dict]:
    return sorted(load()["snapshots"], key=lambda s: s["date"])


def max_drawdown(current_equity: float | None = None) -> dict:
    """
    Worst peak-to-trough fall in equity, from the daily snapshots.

    Reported as the single best risk number for a book like this: two members
    can finish at the same return having taken wildly different routes, and
    this is what tells them apart.
    """
    series = [s["equity"] for s in equity_curve()]
    if current_equity is not None:
        series.append(current_equity)
    if len(series) < 2:
        return {"pct": 0.0, "amount": 0.0, "days": len(series)}

    peak = series[0]
    worst_pct = worst_amt = 0.0
    for value in series:
        peak = max(peak, value)
        if peak > 0:
            fall = peak - value
            if fall / peak > worst_pct:
                worst_pct, worst_amt = fall / peak, fall
    return {"pct": worst_pct * 100, "amount": worst_amt, "days": len(series)}


def benchmark_return(benchmark_now: float | None) -> float | None:
    """
    What the index did over the stretch the book has been running.

    Measured from the first filled trade rather than a fixed date, so the
    comparison covers exactly the period the money was actually at risk.
    """
    if not benchmark_now:
        return None
    account = Book()
    if not account.first_benchmark:
        return None
    return (benchmark_now / account.first_benchmark - 1.0) * 100


# ── Reading ───────────────────────────────────────────────────────────────────

def recent(limit: int = 15, user_id: int | None = None) -> list[dict]:
    entries = load()["entries"]
    if user_id is not None:
        entries = [e for e in entries if e["user_id"] == str(user_id)]
    return entries[-limit:][::-1]


def history(ticker: str, user_id: int | None = None) -> tuple[list[dict], float, float]:
    """
    The book's entries in one ticker, oldest first, with the running position.

    Narrowed to one member only on request: the position is shared, so the
    useful default is everything that happened in the name, whoever did it.
    """
    ticker  = ticker.upper().strip().lstrip("$")
    data    = load()
    account = Book(data)

    rows: list[dict] = []
    running = realised = 0.0
    for entry in data["entries"]:
        if entry.get("ticker") != ticker:
            continue
        if user_id is not None and entry["user_id"] != str(user_id):
            continue
        if entry.get("kind", "TRADE") == "TRADE" and entry.get("status") != FILLED:
            continue
        if entry.get("kind", "TRADE") == "TRADE":
            running += entry["quantity"] if entry["side"] == "BUY" else -entry["quantity"]
        pnl = account.pnl_by_trade.get(entry["id"], 0.0)
        realised += pnl
        rows.append({**entry, "running": running, "pnl": pnl})
    return rows, running, realised


# ── Queries the risk rules ask ────────────────────────────────────────────────

def _discretionary(entry: dict) -> bool:
    """
    A trade somebody chose to make, as opposed to a stop.

    The rate limits exist to stop one person running away with the book. A
    protective order does the opposite — and several are raised automatically
    from stops people stated on the way in, so counting them would throttle
    somebody out of trading as a punishment for setting stops.
    """
    return (entry.get("kind", "TRADE") == "TRADE"
            and entry.get("order_type") not in PROTECTIVE)


def trades_today(user_id: int | None = None) -> list[dict]:
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    out = [e for e in load()["entries"]
           if _ts(e.get("requested_at") or e.get("ts", "")) >= start
           and _discretionary(e)
           and e.get("status") != CANCELLED]
    if user_id is not None:
        out = [e for e in out if e["user_id"] == str(user_id)]
    return out


def trades_within(seconds: int) -> list[dict]:
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return [e for e in load()["entries"]
            if _ts(e.get("requested_at") or e.get("ts", "")) >= cutoff
            and _discretionary(e)]


def is_duplicate(user_id: int, ticker: str, side: str,
                 quantity: float, within_seconds: int) -> bool:
    """
    Has this member just requested the identical trade?

    Matched on size as well as ticker and side — a double-tap repeats the same
    request, while a deliberate second trade almost never has the same size.
    There is no price to compare now: the requester does not supply one.

    Cancelled and rejected requests do not count. A rejection means she could
    not fill it, and trying again is the expected next move — not a double-tap
    to be refused for twenty seconds.
    """
    ticker, side = ticker.upper(), side.upper()
    return any(
        e["user_id"] == str(user_id)
        and e["ticker"] == ticker
        and e["side"] == side
        and abs(e["quantity"] - quantity) < 1e-9
        and e.get("status") not in (CANCELLED, REJECTED)
        # A protective stop is not a discretionary trade. Counting it would
        # block somebody from selling by hand the very position they had just
        # protected, which is the opposite of helpful.
        and e.get("order_type") not in PROTECTIVE
        for e in trades_within(within_seconds)
    )


# ── Review ────────────────────────────────────────────────────────────────────

def by_ticker(marks: dict[str, float] | None = None,
              user_id: int | None = None) -> list[dict]:
    """
    Per-name scorecard, best total first, realised and open kept apart.

    Narrowed to one member, only the realised side is theirs: an open position
    belongs to the book, not to whoever happened to open it.
    """
    marks   = marks or {}
    data    = load()
    account = Book(data)
    rows: dict[str, dict] = {}

    def row(ticker: str) -> dict:
        return rows.setdefault(ticker, {
            "ticker": ticker, "realized": 0.0, "unrealized": 0.0,
            "qty": 0.0, "avg_cost": 0.0, "entries": 0,
        })

    for entry in data["entries"]:
        if not entry.get("ticker"):
            continue
        if user_id is not None and entry["user_id"] != str(user_id):
            continue
        if entry.get("kind", "TRADE") == "TRADE" and entry.get("status") != FILLED:
            continue
        r = row(entry["ticker"])
        r["realized"] += account.pnl_by_trade.get(entry["id"], 0.0)
        r["entries"]  += 1

    if user_id is None:
        for ticker, pos in account.positions().items():
            r    = row(ticker)
            mark = marks.get(ticker, pos["avg_cost"])
            r["qty"]        = pos["qty"]
            r["avg_cost"]   = pos["avg_cost"]
            r["unrealized"] = (mark - pos["avg_cost"]) * pos["qty"]

    for r in rows.values():
        r["total"] = r["realized"] + r["unrealized"]
    return sorted(rows.values(), key=lambda r: r["total"], reverse=True)


def closed_stats(user_id: int | None = None) -> dict:
    """
    How the closed trades went — hit rate, average win against average loss,
    how long winners were held against losers, the best and worst single
    trades, and how execution compared with the price at request.
    """
    data    = load()
    account = Book(data)

    closed: list[dict] = []
    slippage: list[float] = []
    for entry in data["entries"]:
        if entry.get("kind", "TRADE") != "TRADE":
            continue
        if user_id is not None and entry["user_id"] != str(user_id):
            continue
        if entry.get("status") != FILLED:
            continue

        # Execution cost: what it moved against you between asking and getting.
        req, got = entry.get("request_price"), entry.get("fill_price")
        if req and got:
            drift = (got - req) / req * (1 if entry["side"] == "BUY" else -1)
            slippage.append(drift * 100)

        if account.closing_by_trade.get(entry["id"], 0.0) <= 0:
            continue
        closed.append({
            **entry,
            "pnl":  account.pnl_by_trade.get(entry["id"], 0.0),
            "held": account.hold_days.get(entry["id"], 0.0),
        })

    closed.sort(key=lambda c: c.get("filled_at") or "")

    wins   = [c for c in closed if c["pnl"] > 0]
    losses = [c for c in closed if c["pnl"] < 0]

    # Streaks. Worth having because of what they predict rather than what they
    # describe: the run straight after a few losses is where people double up
    # to win it back, and knowing you are in one is the only warning available.
    streak_now = best_run = worst_run = 0
    streak_pnl = 0.0
    for c in closed:
        if c["pnl"] > 0:
            streak_now = streak_now + 1 if streak_now > 0 else 1
            streak_pnl = streak_pnl + c["pnl"] if streak_now > 1 else c["pnl"]
            best_run = max(best_run, streak_now)
        elif c["pnl"] < 0:
            streak_now = streak_now - 1 if streak_now < 0 else -1
            streak_pnl = streak_pnl + c["pnl"] if streak_now < -1 else c["pnl"]
            worst_run = min(worst_run, streak_now)

    # What kind of trade actually makes the money. An average holding period
    # says nothing when quick flips and long holds behave completely
    # differently, and most people are good at one and not the other.
    buckets = [("under a day", 0.0, 1.0), ("1–7 days", 1.0, 7.0),
               ("1–4 weeks", 7.0, 30.0), ("over a month", 30.0, float("inf"))]
    by_hold = []
    for label, low, high in buckets:
        rows = [c for c in closed if low <= c["held"] < high]
        if rows:
            by_hold.append({
                "label": label, "count": len(rows),
                "pnl": sum(c["pnl"] for c in rows),
                "wins": sum(1 for c in rows if c["pnl"] > 0),
            })

    def avg(values):
        return sum(values) / len(values) if values else 0.0

    gross_win  = sum(c["pnl"] for c in wins)
    gross_loss = sum(c["pnl"] for c in losses)

    # Did they size up straight after a loss? Walked in order, classifying each
    # opening trade by whether the last thing to close went against them. The
    # pattern it looks for is trading to get it back, which is a different
    # reason to be in a position than finding something.
    after_loss, normal = [], []
    last_closed_lost = False
    for entry in data["entries"]:
        if (entry.get("kind", "TRADE") != "TRADE"
                or entry.get("status") != FILLED):
            continue
        if user_id is not None and entry["user_id"] != str(user_id):
            continue
        size = account.size_pct_by_trade.get(entry["id"])
        if size is not None:
            (after_loss if last_closed_lost else normal).append(size)
        if account.closing_by_trade.get(entry["id"], 0.0) > 0:
            last_closed_lost = account.pnl_by_trade.get(entry["id"], 0.0) < 0

    # Scoped totals. account.realized is the BOOK's; a member's share of the
    # record is the sum over the entries they are responsible for.
    if user_id is None:
        mine_realized = account.realized
        mine_fees     = account.fees
        mine_reg      = account.reg_fees
        sizes         = sorted(account.size_pct_by_trade.values())
    else:
        owned         = set(account.entries_of(user_id))
        mine_realized = sum(v for k, v in account.pnl_by_trade.items() if k in owned)
        mine_fees     = sum(float(e.get("commission") or 0.0) for e in data["entries"]
                            if e["id"] in owned)
        mine_reg      = sum(float(e.get("reg_fees") or 0.0) for e in data["entries"]
                            if e["id"] in owned)
        sizes         = sorted(v for k, v in account.size_pct_by_trade.items()
                               if k in owned)

    def pct(p: float) -> float:
        return sizes[min(int(len(sizes) * p), len(sizes) - 1)] if sizes else 0.0

    return {
        # Expectancy is the number to watch: a high hit rate still loses money
        # when the losers are bigger than the winners, and this is the figure
        # that collapses both into one.
        "expectancy":   avg([c["pnl"] for c in closed]),
        "profit_factor": (gross_win / abs(gross_loss)) if gross_loss else
                         (float("inf") if gross_win else 0.0),
        "after_loss_size": (sum(after_loss) / len(after_loss)
                            if len(after_loss) >= 2 else 0.0),
        "normal_size":     (sum(normal) / len(normal) if normal else 0.0),
        "size_median":  pct(0.5),
        "size_max":     sizes[-1] if sizes else 0.0,
        "size_min":     sizes[0] if sizes else 0.0,
        "sized_trades": len(sizes),
        "closed":      len(closed),
        "wins":        len(wins),
        "losses":      len(losses),
        "win_rate":    (len(wins) / len(closed) * 100) if closed else 0.0,
        "avg_win":     avg([c["pnl"] for c in wins]),
        "avg_loss":    avg([c["pnl"] for c in losses]),
        "hold_wins":   avg([c["held"] for c in wins]),
        "hold_losses": avg([c["held"] for c in losses]),
        "slippage":    avg(slippage),
        "streak_now":  streak_now,
        "streak_pnl":  streak_pnl,
        "streak_best": best_run,
        "streak_worst": worst_run,
        "by_hold":     by_hold,
        "best":        max(closed, key=lambda c: c["pnl"]) if closed else None,
        "worst":       min(closed, key=lambda c: c["pnl"]) if closed else None,
        "realized":    mine_realized,
        "fees":         mine_fees,
        "reg_fees":     mine_reg,
        # Borrow is a cost of the book's shorts, not of anybody's trade.
        "borrow":      account.borrow if user_id is None else 0.0,
        "open":        len(account.positions()),
    }


def build_plan(user_id: int | str, ticker: str,
               data: dict | None = None) -> dict | None:
    """
    How far into a full position somebody is, as they themselves sized it.

    Each trade says what share of a full position it is, and they add up. No
    final share count is ever decided, which is the point: "a third in" is
    what people mean, and it survives the price moving between tranches in a
    way a fixed share count does not.

    The book is shared, but an intention is not: two people buying the same
    name are not working on each other's position, so this counts only their
    own filled trades.

    Returns None when nobody has said what share anything was, which is the
    ordinary case for a one-off trade and not something to nag about.
    """
    data   = data if data is not None else load()
    ticker = ticker.upper().strip().lstrip("$")
    mine   = [e for e in data["entries"]
              if e.get("kind", "TRADE") == "TRADE"
              and e["ticker"] == ticker
              and str(e["user_id"]) == str(user_id)
              and e.get("order_type") not in PROTECTIVE]

    stated = [e for e in mine if e.get("portion")]
    if not stated:
        return None

    # A position closed and reopened is a new idea, so only what has been
    # built since the name was last flat counts towards being "in".
    account = Book(data)
    if not account.position_size(ticker):
        filled_since = [e for e in stated if e.get("status") == FILLED]
        if filled_since:
            return None

    side  = stated[0]["side"]
    built = sum(float(e["portion"]) * (1 if e["side"] == side else -1)
                for e in stated if e.get("status") == FILLED)
    first = float(stated[0]["portion"])

    return {
        "built": built,
        # What the opening tranche was, so another one the same can be sized
        # without asking. Units rather than money: somebody scaling in adds
        # similar size, and it is the number they will recognise.
        "opening_size": float(stated[0]["quantity"]),
        "left": max(0.0, 100.0 - built),
        "portion": first,
        "side": side,
        "trades": len([e for e in stated if e.get("status") == FILLED]),
        "complete": built >= 100.0 - config.PORTION_FULL_TOLERANCE,
        "overbuilt": built > 100.0 + config.PORTION_FULL_TOLERANCE,
        "stated_at": stated[0]["id"],
        "target":  stated[-1].get("target"),
        "stop":    stated[-1].get("stop"),
        "horizon": stated[-1].get("horizon") or "",
        "note":    stated[-1].get("note", ""),
    }


def open_plan(user_id: int | str, ticker: str,
              data: dict | None = None) -> dict | None:
    """
    The plan already on record for this person in this name, if any.

    Falls back to the last filled trade when no build size was stated, so a
    second buy in something somebody already holds still inherits the target,
    the stop and the horizon rather than demanding them again.
    """
    data = data if data is not None else load()
    plan = build_plan(user_id, ticker, data)
    if plan:
        # Returned even when the position is full, so the caller can say so
        # rather than claiming there is no plan at all. Whether there is room
        # left is the caller's question, not this one's.
        return plan

    ticker = ticker.upper().strip().lstrip("$")
    mine   = [e for e in data["entries"]
              if e.get("kind", "TRADE") == "TRADE"
              and e["ticker"] == ticker
              and str(e["user_id"]) == str(user_id)
              and e.get("status") == FILLED
              and e.get("order_type") not in PROTECTIVE
              and (e.get("target") or e.get("stop") or e.get("horizon")
                   or e.get("portion"))]
    if not mine:
        return None

    last = mine[-1]
    held = Book(data).position_size(ticker)
    if not held:
        return None          # the position is closed; the plan went with it
    return {
        "built": 100.0, "left": 0.0, "portion": None, "side": last["side"],
        "trades": 1, "complete": True, "overbuilt": False,
        "stated_at": last["id"],
        "target": last.get("target"), "stop": last.get("stop"),
        "horizon": last.get("horizon") or "", "note": last.get("note", ""),
    }


def horizon_verdict(horizon: str, held_days: float | None) -> str:
    """
    Whether a trade lasted as long as it was meant to.

    Only overrunning is called out. Closing early is a judgment somebody made
    with information they did not have at the start, and treating it as a
    failure would push people to sit in trades they want out of — the opposite
    of the habit this is for.
    """
    if not horizon or horizon not in config.HORIZONS or held_days is None:
        return ""
    _, limit, _ = config.HORIZONS[horizon]
    if limit is None:
        return "as planned"
    return "as planned" if held_days <= limit else "held longer than planned"


def horizon_label(horizon: str) -> str:
    row = config.HORIZONS.get(horizon or "")
    return row[0] if row else ""


def plan_adherence(user_id: int | None = None,
                   marks: dict[str, float] | None = None) -> list[dict]:
    """
    Where a trade had a stated target and stop, what actually happened.

    The most useful thing the book can tell you, and the only one needing no
    market knowledge to act on: a plan is either followed or it is not. "Cut at
    38 having said 45" is a fact about you, not about the stock.

    Built from a single pass. The obvious shape — ask history() for the ticker
    each time a planned trade comes up — reloads and replays the whole book per
    trade, which measured at half a second on a year's activity and would only
    get worse.
    """
    marks   = marks or {}
    data    = load()
    account = Book(data)

    # Filled trades grouped by ticker, in the order they happened.
    by_ticker: dict[str, list[dict]] = {}
    for entry in data["entries"]:
        if (entry.get("kind", "TRADE") != "TRADE"
                or entry.get("status") != FILLED):
            continue
        if user_id is not None and entry["user_id"] != str(user_id):
            continue
        by_ticker.setdefault(entry["ticker"], []).append(entry)

    out: list[dict] = []
    for ticker, entries in by_ticker.items():
        closers = [e for e in entries
                   if account.closing_by_trade.get(e["id"], 0.0) > 0]
        for entry in entries:
            if not (entry.get("target") or entry.get("stop")
                    or entry.get("horizon")):
                continue

            # The first trade that closed anything in this name after it.
            closer  = next((c for c in closers if c["id"] > entry["id"]), None)
            exit_at = float(closer["fill_price"]) if closer else None
            still_open = account.position_size(ticker) != 0 and exit_at is None

            verdict = "still open"
            if exit_at is not None:
                target, stop = entry.get("target"), entry.get("stop")
                long_side    = entry["side"] == "BUY"
                if target and ((exit_at >= target) if long_side else (exit_at <= target)):
                    verdict = "target reached"
                elif stop and ((exit_at <= stop) if long_side else (exit_at >= stop)):
                    verdict = "stopped out"
                else:
                    verdict = "closed off-plan"

            # R-multiple: the result measured in units of what was risked, so
            # a win on a tight stop and a win on a wide one are comparable.
            # Only possible because the stop is captured at entry — a journal
            # that records fills alone cannot produce this number.
            entered = float(entry["fill_price"])
            stop    = entry.get("stop")
            r = None
            if stop and exit_at is not None:
                risk = abs(entered - float(stop))
                if risk > 1e-9:
                    gain = (exit_at - entered) if entry["side"] == "BUY" \
                        else (entered - exit_at)
                    r = gain / risk

            # How long it actually ran, against how long it was meant to.
            held = None
            if closer is not None:
                held = max(0.0, (_ts(closer["filled_at"])
                                 - _ts(entry["filled_at"])).total_seconds() / 86_400)
            elif still_open:
                held = max(0.0, (datetime.now(timezone.utc)
                                 - _ts(entry["filled_at"])).total_seconds() / 86_400)

            out.append({
                "id": entry["id"], "ticker": ticker, "side": entry["side"],
                "entry": entered,
                "target": entry.get("target"), "stop": stop,
                "exit": exit_at, "exit_id": closer["id"] if closer else None,
                "current": marks.get(ticker), "open": still_open,
                "verdict": verdict, "r_multiple": r, "note": entry.get("note", ""),
                "horizon": entry.get("horizon", ""),
                "held_days": held,
                "horizon_verdict": horizon_verdict(entry.get("horizon", ""), held),
            })
    return sorted(out, key=lambda r: r["id"])


# ── Records ───────────────────────────────────────────────────────────────────

def _week_of(iso_date: str) -> str:
    y, w, _ = date.fromisoformat(iso_date).isocalendar()
    return f"{y}-W{w:02d}"


def records() -> dict:
    """
    The channel's all-time bests, computed from the log rather than stored.

    Nothing here is written down anywhere. The entry log is already permanent
    and complete, so a record is a question asked of it — which means removing
    a mistyped trade corrects the records automatically instead of leaving a
    high score nobody actually set. A stored table would be a second source of
    truth, and the two would drift.
    """
    data     = load()
    people   = members(data)
    account = Book(data)
    plans   = {uid: {p["id"]: p for p in plan_adherence(uid)} for uid in people}

    best: dict[str, dict | None] = {
        "biggest_win": None, "biggest_loss": None, "best_r": None,
        "worst_r": None, "best_pct": None, "longest_hold": None,
        "fastest_flip": None, "biggest_trade": None,
    }

    def offer(key: str, row: dict, value: float, better, *,
              sign: int = 0) -> None:
        """
        Keep this row if it beats what is there.

        `sign` is what stops the first trade becoming both the best and the
        worst at once: a record for the biggest loss is only a record if it
        actually lost. Without it a single winning trade was posted under
        both headings, with the same number beside each.
        """
        if sign > 0 and value <= 0:
            return
        if sign < 0 and value >= 0:
            return
        current = best[key]
        if current is None or better(value, current["value"]):
            best[key] = {**row, "value": value}

    # The reason a trade worked is written when it is opened, not when it is
    # closed, so a winning record with "cheap on the dip" on it is worth far
    # more than the same record with the blank note from the sell.
    thesis: dict[tuple[str, str], str] = {}

    for entry in data["entries"]:
        if entry.get("kind", "TRADE") != "TRADE" or entry.get("status") != FILLED:
            continue
        uid    = entry["user_id"]
        key    = (uid, entry["ticker"])
        closed = account.closing_by_trade.get(entry["id"], 0.0)
        if not closed and entry.get("note"):
            thesis[key] = entry["note"]

        row = {
            "id": entry["id"], "who": entry.get("user_name", uid),
            "user_id": uid, "ticker": entry["ticker"], "side": entry["side"],
            "quantity": entry["quantity"], "price": float(entry["fill_price"]),
            "when": entry.get("filled_at", ""),
            "note": entry.get("note") or (thesis.get(key, "") if closed else ""),
        }

        value = entry["quantity"] * float(entry["fill_price"])
        offer("biggest_trade", row, value, lambda a, b: a > b)

        if closed <= 0:
            continue

        pnl = account.pnl_by_trade.get(entry["id"], 0.0)
        offer("biggest_win",  row, pnl, lambda a, b: a > b, sign=1)
        offer("biggest_loss", row, pnl, lambda a, b: a < b, sign=-1)

        held = account.hold_days.get(entry["id"], 0.0)
        offer("longest_hold", row, held, lambda a, b: a > b)
        if held > 0:
            offer("fastest_flip", row, held, lambda a, b: a < b)

    # R records come from the plan rows, not the loop above: an R-multiple
    # belongs to a round trip, and plan_adherence keys those by the opening
    # trade, where the stop was set. Looking them up by the closing trade's id
    # simply never matched. They only exist where a stop was set at all, so
    # these two reward planning as much as outcome.
    for uid, rows in plans.items():
        for plan in rows.values():
            r = plan.get("r_multiple")
            if r is None:
                continue
            row = {
                "id": plan["id"],
                "who": _name_of(data, uid), "user_id": uid,
                "ticker": plan["ticker"], "side": plan["side"],
                "quantity": 0.0, "price": plan["entry"],
                "when": "", "note": plan.get("note", ""), "r": r,
                "stop": plan.get("stop"), "exit": plan.get("exit"),
                "exit_id": plan.get("exit_id"),
            }
            offer("best_r",  row, r, lambda a, b: a > b, sign=1)
            offer("worst_r", row, r, lambda a, b: a < b, sign=-1)

    # Equity records, from the snapshots.
    peak = None
    weeks: dict[str, list[dict]] = {}
    for snap in data["snapshots"]:
        if peak is None or snap["equity"] > peak["equity"]:
            peak = snap
        weeks.setdefault(_week_of(snap["date"]), []).append(snap)

    best_week = None
    for week, rows in weeks.items():
        rows = sorted(rows, key=lambda s: s["date"])
        if len(rows) < 2 or not rows[0]["equity"]:
            continue
        pct = (rows[-1]["equity"] - rows[0]["equity"]) / rows[0]["equity"] * 100
        if best_week is None or pct > best_week["value"]:
            best_week = {"who": "the book", "week": week, "value": pct}

    if peak:
        peak = {"who": "the book", "when": peak["date"], "value": peak["equity"]}

    return {**best, "best_week": best_week, "peak_equity": peak,
            "entries": len(data["entries"]), "members": len(people)}


def new_high(equity: float) -> dict | None:
    """
    Has the book just set a new high? Returns the old peak if so.

    The one celebration a shared book can genuinely have: nobody's personal
    number went up, the thing everybody is in went up.
    """
    snaps = load()["snapshots"]
    if not snaps:
        return None
    prior = max(snaps, key=lambda s: s["equity"])
    if equity > prior["equity"] * 1.0001:
        return {"was": prior["equity"], "when": prior["date"], "now": equity}
    return None


def awards() -> list[dict]:
    """
    Several different things to be good at, each with a holder.

    The leaderboard has one winner. That is fine for a week and corrosive over
    a season, because everybody who is not winning eventually works out there
    is nothing in it for them. These are all computed from the same log and
    reward different behaviour — patience, discipline, consistency, writing
    things down — so being behind on P&L does not mean being out of it.
    """
    data    = load()
    people  = members(data)
    if not people:
        return []

    book  = Book(data)
    stats = {uid: closed_stats(uid) for uid in people}
    plans = {uid: plan_adherence(uid) for uid in people}
    notes = {uid: 0 for uid in people}
    total = {uid: 0 for uid in people}
    for entry in data["entries"]:
        uid = entry.get("user_id")
        if uid in total:
            total[uid] += 1
            if (entry.get("note") or "").strip():
                notes[uid] += 1

    eligible = [uid for uid in people
                if total[uid] >= config.AWARD_MIN_TRADES]
    out: list[dict] = []

    def give(key, title, flavour, pool, score, fmt, best=max):
        pool = [uid for uid in pool if score(uid) is not None]
        if not pool:
            return
        uid = best(pool, key=score)
        out.append({"key": key, "title": title, "flavour": flavour,
                    "holder": _name_of(data, uid), "user_id": uid,
                    "detail": fmt(uid)})

    closed_enough = [uid for uid in eligible if stats[uid]["closed"] >= 2]

    give("patient", "🧘 Most patient", "holds them longest", closed_enough,
         lambda u: stats[u]["hold_wins"] or None,
         lambda u: f"{stats[u]['hold_wins']:.1f} days on average, on the ones that worked")

    give("quick", "⚡ Quickest trigger", "in and out fastest", closed_enough,
         lambda u: -(stats[u]["hold_wins"] or 1e9),
         lambda u: f"{stats[u]['hold_wins']:.1f} days on average")

    give("sharp", "🏹 Best hit rate", "right most often", closed_enough,
         lambda u: stats[u]["win_rate"] if stats[u]["closed"] >= 3 else None,
         lambda u: f"{stats[u]['win_rate']:.0f}% over {stats[u]['closed']} closed")

    give("expectancy", "💰 Best expectancy", "makes the most per trade",
         closed_enough,
         lambda u: stats[u]["expectancy"] if stats[u]["closed"] >= 3 else None,
         lambda u: f"{stats[u]['expectancy']:+,.2f} a trade")

    def worst_r(uid):
        rs = [p["r_multiple"] for p in plans[uid] if p.get("r_multiple") is not None]
        return min(rs) if len(rs) >= 2 else None

    # Rewards never blowing through a stop, which is a different skill from
    # picking well and a rarer one.
    give("discipline", "🛡️ Best stop discipline", "never lets one run",
         eligible, worst_r,
         lambda u: f"worst loss only {worst_r(u):+.2f}R")

    def spread(uid):
        s = stats[uid]
        return -(s["size_max"] - s["size_min"]) if s["sized_trades"] >= 3 else None

    give("steady", "📏 Steadiest sizing", "same bet every time", eligible, spread,
         lambda u: f"{stats[u]['size_min']:.1f}–{stats[u]['size_max']:.1f}% of the book")

    give("busy", "🧮 Most active", "never not trading", eligible,
         lambda u: total[u],
         lambda u: f"{total[u]} entries")

    # Worth a prize because the notes are what make a review readable later.
    give("scribe", "📝 Best notes", "writes down why", eligible,
         lambda u: (notes[u] / total[u]) if total[u] else None,
         lambda u: f"{notes[u]} of {total[u]} entries explained")

    return out


def beats_record(entry_id: int) -> list[str]:
    """
    Which all-time records this entry has just taken, if any.

    Asked right after a fill so the moment can be marked when it is earned
    rather than discovered weeks later by somebody running /records.
    """
    current = records()      # once, not once per record
    taken   = []

    for key, label in (("biggest_win",   "biggest win in the channel"),
                       ("biggest_loss",  "biggest loss in the channel"),
                       ("best_r",        "best R-multiple in the channel"),
                       ("longest_hold",  "longest hold in the channel"),
                       ("biggest_trade", "biggest trade in the channel")):
        row = current.get(key)
        if not row:
            continue
        # An R-multiple belongs to the round trip: the record is keyed to the
        # trade that set the stop, but it is only earned when the position is
        # closed, so the closing trade claims it too.
        if row.get("id") == int(entry_id) or row.get("exit_id") == int(entry_id):
            taken.append(label)
    return taken


# ── Leaderboard ───────────────────────────────────────────────────────────────

def _name_of(data: dict, user_id: str) -> str:
    """The display name last seen on that member's entries."""
    for entry in reversed(data["entries"]):
        if entry["user_id"] == str(user_id) and entry.get("user_name"):
            return entry["user_name"]
    return str(user_id)


def book_summary(marks: dict[str, float] | None = None,
                 benchmark_now: float | None = None) -> dict:
    """Where the one shared book stands."""
    account = Book()
    equity  = account.equity(marks)
    start   = config.STARTING_CASH
    return {
        "equity":    equity,
        "cash":      account.cash,
        "realized":  account.realized,
        "fees":      account.fees + account.reg_fees,
        "borrow":    account.borrow,
        "pnl":       equity - start,
        "pnl_pct":   (equity - start) / start * 100 if start else 0.0,
        "benchmark": benchmark_return(benchmark_now),
        "positions": len(account.positions()),
        "trades":    account.trades,
        "members":   len(members()),
    }


def scoreboard(since: str | None = None) -> list[dict]:
    """
    Each member's record: the trades they made and how those went.

    Not a slice of the book — nobody owns part of it. This is a summary of a
    person's own decisions, scored on what their trades realised, so somebody
    can be looked up and read. Open positions are deliberately absent: they
    belong to the book, and crediting them to whoever happened to open them
    would be inventing ownership that does not exist.
    """
    data    = load()
    account = Book(data)
    rows    = []
    for uid in members(data):
        owned = set(account.entries_of(uid))
        if since:
            owned = {e["id"] for e in data["entries"]
                     if e["id"] in owned
                     and (e.get("filled_at") or e.get("ts") or "") >= since}
        if not owned:
            continue

        pnls   = [v for k, v in account.pnl_by_trade.items() if k in owned]
        closes = [k for k in owned if account.closing_by_trade.get(k, 0.0) > 0]
        wins   = [account.pnl_by_trade[k] for k in closes
                  if account.pnl_by_trade.get(k, 0.0) > 0]
        losses = [account.pnl_by_trade[k] for k in closes
                  if account.pnl_by_trade.get(k, 0.0) < 0]
        holds  = [account.hold_days[k] for k in closes if k in account.hold_days]

        rows.append({
            "user_id":  uid,
            "name":     _name_of(data, uid),
            "realized": sum(pnls),
            "trades":   len(owned),
            "closed":   len(closes),
            "wins":     len(wins),
            "losses":   len(losses),
            "win_rate": (len(wins) / len(closes) * 100) if closes else 0.0,
            "avg_hold": (sum(holds) / len(holds)) if holds else 0.0,
            "best":     max(wins) if wins else 0.0,
            "worst":    min(losses) if losses else 0.0,
            "pending":  len(pending(int(uid)) if uid.isdigit() else []),
        })
    return sorted(rows, key=lambda r: r["realized"], reverse=True)
