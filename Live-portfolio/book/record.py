"""The record of proposals: who proposed what and why, written down before the outcome is known. Never edited, only
added to: later notes and fills are appended, and a proposal given up is marked dropped with what it said left as written."""
import datetime as dt
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

FILE = Path(__file__).resolve().parents[1] / "state" / "ideas.json"
ARCHIVE = FILE.with_name("ideas-test.json")   # the test week, 3–9 Nov 2026: kept, counted nowhere, its numbers not reused


@dataclass
class Idea:
    """A proposal, and later the position it became."""
    id: int
    author_id: int
    author: str
    con_id: int
    ticker: str
    name: str
    exchange: str
    currency: str
    side: str                  # long | short
    thesis: str                # the proposal itself: the whole note, as written
    horizon: str               # 6 months | 12 months | several years
    conviction: str            # low | medium | high
    price: float               # the market price when proposed, in price_currency (GBp = pence)
    price_currency: str
    context: str               # IBKR's market facts when proposed: 52-week range, yield, volatility
    created: str               # UTC, ISO
    covers: list = field(default_factory=list)   # what the proposer ticked: Thesis, Valuation, Risks, Catalyst, Peers, Chart
    entry: float | None = None # the limit it was bought at, set by /buy; None = at the market
    full_size: float = 0.0     # the full position, % of the book, set by /buy
    status: str = "open"       # open | dropped | closed
    ended: str = ""
    end_note: str = ""
    plan_shares: float = 0.0   # the full position in shares, fixed at the first /buy
    thread_id: int = 0         # the proposal's discussion thread
    message_id: int = 0        # the proposal card in the channel
    poll_id: int = 0           # the vote in its thread
    price_target: float | None = None   # where the thesis says it's worth, as the market shows prices; optional
    source: str = ""           # own research | desk idea | other
    notes: list = field(default_factory=list)   # {time, kind, text, by}: adds, closes, check-ins, reminders asked
    fills: list = field(default_factory=list)   # {exec_id, time, side BOT|SLD, shares, price, commission, currency}

    @property
    def shares(self) -> float:
        """Net shares from this idea's fills: positive long, negative short."""
        return sum(f["shares"] * (1 if f["side"] == "BOT" else -1) for f in self.fills)


def load() -> list[Idea]:
    return [Idea(**d) for d in json.loads(FILE.read_text())] if FILE.exists() else []


def _save(ideas: list[Idea]) -> None:
    """Write to a temporary file and swap it in, keeping the previous version as ideas.bak."""
    FILE.parent.mkdir(exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps([asdict(i) for i in ideas], indent=1, ensure_ascii=False))
    if FILE.exists():
        FILE.replace(FILE.with_suffix(".bak"))
    tmp.replace(FILE)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def get(idea_id: int) -> Idea | None:
    return next((i for i in load() if i.id == idea_id), None)


def add(**fields) -> Idea:
    ideas = load()
    old = [d["id"] for d in json.loads(ARCHIVE.read_text())] if ARCHIVE.exists() else []
    idea = Idea(id=max([i.id for i in ideas] + old, default=0) + 1, created=_now(), **fields)
    _save(ideas + [idea])
    return idea


def _change(idea_id: int, change) -> Idea:
    ideas = load()
    idea = next(i for i in ideas if i.id == idea_id)
    change(idea)
    _save(ideas)
    return idea


def update(idea_id: int, **fields) -> Idea:
    """Bookkeeping only (the plan in shares, the thread): what the proposal said is never changed."""
    return _change(idea_id, lambda i: [setattr(i, k, v) for k, v in fields.items()])


def note(idea_id: int, kind: str, text: str, by: str = "", **extra) -> Idea:
    return _change(idea_id, lambda i: i.notes.append({"time": _now(), "kind": kind, "text": text, "by": by, **extra}))


def last(idea: Idea, *kinds: str) -> dict | None:
    """The most recent note of these kinds, if any."""
    return next((n for n in reversed(idea.notes) if n["kind"] in kinds), None)


def entry_price(idea: Idea) -> float | None:
    """Average price of the opening fills, in the price's own units (pence for SHEL)."""
    opening = [f for f in idea.fills if (f["side"] == "BOT") == (idea.side == "long")]
    shares = sum(f["shares"] for f in opening)
    return sum(f["shares"] * f["price"] for f in opening) / shares if shares else None


def label(x: Idea) -> str:
    """A proposal becomes a position once it's bought, and stays one after it's sold."""
    return f"{'position' if x.fills else 'proposal'} #{x.id}"


def first_fill(idea: Idea) -> str:
    return min((f["time"] for f in idea.fills), default="")


def drop(idea_id: int, reason: str) -> Idea:
    def change(i: Idea) -> None:
        if i.status != "open":
            raise ValueError(f"#{idea_id} is already {i.status}")
        i.status, i.ended, i.end_note = "dropped", _now(), reason
    return _change(idea_id, change)


def add_fill(idea_id: int, fill: dict) -> bool:
    """Store a fill once (by exec_id). The idea closes when its fills net to zero. True if the fill was new."""
    ideas = load()
    idea = next((i for i in ideas if i.id == idea_id), None)
    if idea is None:
        return False
    seen = next((f for f in idea.fills if f["exec_id"] == fill["exec_id"]), None)
    if seen:   # the commission can arrive after the fill
        if fill["commission"] and not seen["commission"]:
            seen["commission"] = fill["commission"]
            _save(ideas)
        return False
    idea.fills.append(fill)
    if abs(idea.shares) < 1e-9 and idea.status == "open":
        idea.status, idea.ended = "closed", _now()
    _save(ideas)
    return True


def open_ideas() -> list[Idea]:
    return [i for i in load() if i.status == "open"]


def held(idea: Idea, positions) -> bool:
    """Whether the book holds this idea's stock on the idea's side."""
    return any(p.con_id == idea.con_id and (p.quantity > 0) == (idea.side == "long") for p in positions)
