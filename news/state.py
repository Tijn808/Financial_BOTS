"""NORA state — which headlines have already been posted."""

import json
from copy import deepcopy
from pathlib import Path

import config

_FILE = Path("state/state.json")

_EMPTY: dict = {
    "seen":   [],   # headline ids already posted, oldest first
    "seeded": False, # True once the first silent pass has run
}


def load() -> dict:
    if _FILE.exists():
        try:
            return {**deepcopy(_EMPTY), **json.loads(_FILE.read_text())}
        except Exception:
            pass
    return deepcopy(_EMPTY)


def save(s: dict) -> None:
    _FILE.parent.mkdir(exist_ok=True)
    _FILE.write_text(json.dumps(s, indent=2))


def is_seen(s: dict, hid: str) -> bool:
    return hid in _index(s)


def mark_seen(s: dict, hid: str) -> None:
    if hid not in _index(s):
        s["seen"].append(hid)
        _index(s).add(hid)


_INDEX: dict[int, set] = {}


def _index(s: dict) -> set:
    """Set view over the seen list — membership is checked once per headline."""
    key = id(s)
    cached = _INDEX.get(key)
    if cached is None or len(cached) != len(s["seen"]):
        cached = set(s["seen"])
        _INDEX[key] = cached
    return cached


def trim(s: dict) -> None:
    if len(s["seen"]) > config.SEEN_CAP:
        s["seen"] = s["seen"][-config.SEEN_CAP:]
        _INDEX.pop(id(s), None)
