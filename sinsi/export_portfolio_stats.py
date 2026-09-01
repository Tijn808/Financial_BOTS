"""
Export aggregate, non-identifying flag-performance stats for the portfolio
site. Run from sinsi/, writes JSON to stdout:

    python export_portfolio_stats.py > /path/to/portfolio/src/data/sinsi-performance.json

Deliberately excludes tickers, company names and insider names. The portfolio
site is public; a per-ticker breakdown would be a live, free trading signal
for anyone flagged and still open, including thin microcaps where that is a
real front-running risk. Only aggregate win rate and average move survive.
"""
import json
import statistics as st
import sys
from datetime import datetime, timezone

from data.performance import all_flags, summarise_flag


def band(score):
    if score is None:
        return "unknown"
    if score < 40:
        return "under_40"
    if score < 60:
        return "40_to_59"
    return "60_plus"


def bucket_stats(rows):
    if not rows:
        return None
    wins = sum(1 for r in rows if r["change_pct"] > 0)
    return {
        "n": len(rows),
        "win_rate": round(wins / len(rows), 4),
        "avg_change_pct": round(st.fmean(r["change_pct"] for r in rows), 4),
    }


def main():
    state = json.load(open("state/state.json"))
    flags = all_flags(state)
    rows = [summarise_flag(e) for e in flags]
    scored = [r for r in rows if r["change_pct"] is not None]
    days = [r["days"] for r in rows if r["days"] is not None]

    by_kind = {}
    for r in scored:
        by_kind.setdefault(r["first_kind"], []).append(r)

    by_band = {}
    for r in scored:
        by_band.setdefault(band(r["first_score"]), []).append(r)

    out = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_flags": len(rows),
        "measurable": len(scored),
        "overall": bucket_stats(scored),
        "by_kind": {k: bucket_stats(v) for k, v in sorted(by_kind.items(), key=lambda kv: -len(kv[1]))},
        "by_score_band": {k: bucket_stats(v) for k, v in by_band.items()},
        "days_tracked": {
            "min": min(days) if days else None,
            "max": max(days) if days else None,
            "median": st.median(days) if days else None,
        },
    }
    json.dump(out, sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()
