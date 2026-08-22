"""
Which tickers NORA watches.

Read-only from SINSI's files, never written to — the same one-way arrangement
sinsi/tina_bridge.py uses for TINA's state. NORA holding a second writer on
SINSI's state.json would let two processes clobber each other, since both write
the whole file at once.

The universe therefore grows on its own: when SINSI's auto-watchlist adds a
ticker after two flags, NORA picks it up on the next cycle with no action here.
"""

import json
from pathlib import Path

import config

_SINSI = Path(__file__).resolve().parent.parent / "sinsi"


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except Exception:
        return {}


def tickers() -> dict[str, dict]:
    """
    Return {ticker: {"why": ..., "company": ...}}.

    The company name matters: the relevance filter uses it to tell an article
    about the company from one that merely mentions its ticker in passing.
    """
    out: dict[str, dict] = {}

    if config.INCLUDE_WATCHLIST:
        wl = _read(_SINSI / "watchlist.json")
        for e in wl.get("tickers", []):
            t = (e.get("ticker") or "").upper()
            if t:
                out[t] = {"why": "watchlist", "company": e.get("name") or ""}

    if config.INCLUDE_FLAGGED:
        st = _read(_SINSI / "state" / "state.json")
        for t, entry in (st.get("flagged") or {}).items():
            t = (t or "").upper()
            if t and t not in out:
                kind = entry.get("first_kind") or "flagged"
                out[t] = {"why": f"flagged ({kind})",
                          "company": entry.get("company") or ""}

    return out
