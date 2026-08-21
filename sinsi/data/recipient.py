"""
Federal award recipient → ticker resolution.

A federal award is only a tradeable signal if the recipient is a listed company.
Most large awards are not: the top of the USASpending firehose is dominated by
national-laboratory operating LLCs (Sandia, Livermore, Oak Ridge, Argonne),
universities, and nonprofits. In a live 30-day sample of the 100 largest awards,
exactly ONE of 79 distinct recipients was publicly traded.

So resolution is not an enrichment step here — it is the primary filter. An
unresolved recipient means there is nothing to trade and the award is dropped.

Government recipient names differ from the names EDGAR lists in three ways that
plain matching gets wrong:

  Legal-form noise   "SIGA TECHNOLOGIES, INC." vs "SIGA Technologies Inc"
  Leading article    "THE BOEING COMPANY" — EDGAR lists "Boeing Co"
  Operating units    "HONEYWELL FEDERAL MANUFACTURING & TECHNOLOGIES, LLC" and
                     "LEIDOS BIOMEDICAL RESEARCH INC" are subsidiaries whose
                     parent is the listed entity

The first two are handled by normalisation. The third is handled by dropping
trailing words one at a time and re-testing for an EXACT index hit, which maps
the Honeywell and Leidos cases to HON and LDOS. Those are reported with lower
confidence and the matched name is shown on the alert, because a prefix match is
an inference rather than a fact.
"""

import importlib.util
import re
from pathlib import Path

# TINA already maintains an EDGAR name→ticker index (company_tickers_exchange.json,
# cached locally). Loaded by path rather than imported: SINSI must not take a
# package dependency on TINA, matching the approach in tina_bridge.py.
_NT_PATH = Path(__file__).resolve().parents[2] / "tina" / "data" / "name_ticker.py"

_nt = None


def _name_ticker():
    global _nt
    if _nt is None:
        spec = importlib.util.spec_from_file_location("_sinsi_name_ticker", _NT_PATH)
        mod  = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _nt = mod
    return _nt


# Entity types that can never be traded. Checked before any lookup so a
# university or lab consortium never reaches the index and cannot produce a
# spurious prefix match ("BATTELLE ENERGY ALLIANCE" must not become anything).
_NEVER_PUBLIC = re.compile(
    r"\b("
    r"UNIVERSITY|UNIV|COLLEGE|REGENTS|TRUSTEES|SCHOOL|ACADEMY|"
    r"NATIONAL\s+SECURITY|NATIONAL\s+LABORATOR|"
    r"MEMORIAL\s+INSTITUTE|RESEARCH\s+FOUNDATION|FOUNDATION|"
    r"INSTITUTE\s+(OF|FOR)|CLEANUP|REMEDIATION|"
    r"CITY\s+OF|COUNTY\s+OF|STATE\s+OF|COMMONWEALTH|DEPARTMENT\s+OF|"
    r"MUNICIPAL|BOARD\s+OF|AUTHORITY|DISTRICT|TRIBE|TRIBAL|NATION\s+OF|"
    r"HOSPITAL|MEDICAL\s+CENTER|CHARIT|NONPROFIT|NON-PROFIT|"
    # Management & Operating vehicles: single-purpose LLCs that run a government
    # site under cost-reimbursement terms. They carry a parent's name but the
    # award is site operating budget, not parent revenue, so attributing it to
    # the parent's market cap produces nonsense — "FLUOR MARINE PROPULSION"
    # (Naval Nuclear Laboratory) scored as an award worth 210% of Fluor.
    r"MARINE\s+PROPULSION|NUCLEAR\s+SOLUTIONS|SITE\s+SERVICES|"
    r"PROTECTION\s+SOLUTIONS|TEST\s+SERVICES|SCIENCE\s+ASSOCIATES|"
    r"ENERGY\s+ALLIANCE|FORWARD\s+DISCOVERY"
    r")\b",
    re.IGNORECASE,
)

# Joint ventures are named by hyphenating both parents ("FLUOR-BWXT PORTSMOUTH").
# The award belongs to the JV, not wholly to either parent, so resolving it to
# one of them overstates that company's share by an unknown factor.
_JOINT_VENTURE = re.compile(r"^[A-Z][A-Z0-9]{1,}\s*-\s*[A-Z][A-Z0-9]{1,}\b", re.IGNORECASE)

# Words that mark a government-facing operating unit rather than the parent.
# Stripping these is what lets HONEYWELL FEDERAL MANUFACTURING reach HON.
_UNIT_WORDS = {
    "FEDERAL", "GOVERNMENT", "DEFENSE", "MISSION", "SUPPORT", "SERVICES",
    "SOLUTIONS", "TECHNOLOGIES", "MANUFACTURING", "BIOMEDICAL", "RESEARCH",
    "SYSTEMS", "OPERATIONS", "MARINE", "PROPULSION", "SECURITY", "ALLIANCE",
    "PARTNERS", "ENTERPRISES", "LABS", "LABORATORIES", "NATIONAL", "AMERICA",
    "AMERICAS", "USA", "US", "INTERNATIONAL", "GLOBAL", "NORTH",
}

# Leading words too generic to identify a company on their own. Every one of
# these was observed producing a wrong match against real award data.
_AMBIGUOUS_LEAD = {
    "SOUTHERN", "NORTHERN", "EASTERN", "WESTERN", "CENTRAL", "PACIFIC",
    "ATLANTIC", "MIDWEST", "AMERICAN", "AMERICA", "NATIONAL", "GENERAL",
    "UNITED", "FIRST", "PREMIER", "ADVANCED", "APPLIED", "INTEGRATED",
    "STRATEGIC", "DYNAMIC", "PROFESSIONAL", "TECHNICAL", "SCIENTIFIC",
    "ENVIRONMENTAL", "INDUSTRIAL", "COMMERCIAL", "CONSOLIDATED", "UNIVERSAL",
    "STANDARD", "SUPERIOR", "PIONEER", "SUMMIT", "SIERRA", "CASCADE",
    "FRONTIER", "LIBERTY", "PATRIOT", "EAGLE", "FALCON", "PHOENIX",
    "FERMI", "TRIAD", "MISSION", "ALLIANCE", "COMMUNITY", "REGIONAL",
    # Added from observed false positives on live award data.
    "DIXIE", "PRUDENTIAL", "CITIZENS", "GRANITE", "POLARIS", "COMPASS",
    "SUMMIT", "HORIZON", "MERIDIAN", "CARDINAL", "KEYSTONE", "EMPIRE",
}

_LEGAL_TAIL = re.compile(
    r"[\s,]+(INCORPORATED|CORPORATION|COMPANY|CORP|INC|CO|LTD|LLC|L\.L\.C|"
    r"LP|L\.P|PLC|PLLC|LLP|NV|SA|AG|SE|GMBH|PTY|TRUST)\.?$",
    re.IGNORECASE,
)


def _clean(name: str) -> str:
    """Strip government formatting quirks before handing the name to the index."""
    n = (name or "").upper().strip()
    n = re.sub(r"\s*\(.*?\)\s*", " ", n)          # "ACME (DBA WIDGETS)"
    n = re.sub(r"\s+D/?B/?A\s+.*$", "", n)         # "ACME DBA WIDGETS"
    n = n.replace("&", " AND ")
    n = re.sub(r"[^A-Z0-9 ]+", " ", n)
    n = re.sub(r"\s+", " ", n).strip()
    n = re.sub(r"^THE\s+", "", n)                  # "THE BOEING COMPANY"
    for _ in range(3):
        prev = n
        n = _LEGAL_TAIL.sub("", n).strip()
        if n == prev:
            break
    return n


def is_never_public(name: str) -> bool:
    n = name or ""
    return bool(_NEVER_PUBLIC.search(n) or _JOINT_VENTURE.match(n.strip()))


def _stem_is_distinctive(tokens: list[str]) -> bool:
    """
    Is this shortened name specific enough to identify one company?

    Whether a match came from peeling unit words or from the leading word turns
    out not to be the thing that separates right from wrong. What separates them
    is whether the remaining stem is a distinctive company name or an ordinary
    English word that happens to also be one. "ACCENTURE" and "INFLEQTION"
    identify a company; "GAP", "DIXIE" and "SUMMIT" do not, and matched Gap Inc
    and Dixie Group against unrelated federal contractors in live sampling.

    Multi-word stems ("LOCKHEED MARTIN") are inherently specific and pass.
    """
    if len(tokens) > 1:
        return True
    if not tokens:
        return False
    stem = tokens[0]
    return len(stem) >= 5 and stem not in _AMBIGUOUS_LEAD and stem not in _UNIT_WORDS


def resolve(name: str) -> tuple[str | None, str]:
    """
    Resolve a federal award recipient to a ticker.

    Returns (ticker, confidence) where confidence is one of:

      "exact"  the recipient name matched a listed company outright
      "unit"   a government operating unit whose parent name is intact
               ("ACCENTURE FEDERAL SERVICES LLC" → ACN) — reliable
      "lead"   inferred from the leading word alone — an informed guess that
               collides with ordinary words, so callers gate it harder
      "none"   untradeable; the award should be dropped
    """
    if not name or is_never_public(name):
        return None, "none"

    nt    = _name_ticker()
    index = nt._get_index()
    clean = _clean(name)
    if not clean:
        return None, "none"

    # 1. Exact match on the normalised full name.
    key = nt._normalise(clean)
    if key in index:
        return index[key], "exact"

    # 2. Peel operating-unit words off the tail, one at a time, and retest.
    #    Only exact index hits are accepted, so this narrows the name without
    #    ever loosening the comparison itself.
    tokens = clean.split()
    while len(tokens) > 1:
        if tokens[-1] not in _UNIT_WORDS:
            break
        tokens = tokens[:-1]
        cand = nt._normalise(" ".join(tokens))
        if cand and cand in index and _stem_is_distinctive(tokens):
            # "unit": the name was <PARENT> followed by government-unit words,
            # so what remains is the parent's actual name. Reliable — every
            # match of this shape in live sampling was correct (ACCENTURE
            # FEDERAL SERVICES, AMGEN USA, FLUOR MARINE PROPULSION).
            return index[cand], "unit"

    # 3. Last resort: the leading token alone, for cases like
    #    "ORACLE HEALTH GOVERNMENT SERVICES" → ORCL.
    #
    #    Gated hard by _AMBIGUOUS_LEAD. Without it this step is a false-positive
    #    factory, and a false positive here is worse than a miss: materiality
    #    would be computed against the wrong company's market cap and the alert
    #    would be confidently wrong. Live sampling produced exactly this —
    #    "SOUTHERN OHIO CLEANUP" → Southern Company, "EASTERN AIR EXPRESS" →
    #    Eastern Co, "NORTHERN CALIFORNIA INSTITUTE" → Northern Trust.
    if tokens and _stem_is_distinctive(tokens[:1]):
        cand = nt._normalise(tokens[0])
        if cand and cand in index:
            # "lead": inferred from the first word alone. Much weaker than
            # "unit" — a company name that happens to start with an ordinary
            # word collides easily, and live sampling produced GAP SOLUTIONS →
            # Gap Inc, DIXIE MARINE → Dixie Group, PRUDENTIAL PROTECTIVE
            # SERVICES → Prudential plc. Callers hold these to a higher bar.
            return index[cand], "lead"

    return None, "none"


def resolve_many(names: list[str]) -> dict[str, tuple[str, str]]:
    """Resolve a batch. Returns {name: (ticker, confidence)} for matches only."""
    out = {}
    for n in dict.fromkeys(names):
        t, c = resolve(n)
        if t:
            out[n] = (t, c)
    return out
