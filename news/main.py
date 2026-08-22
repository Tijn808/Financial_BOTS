"""
NORA — news scanner for names SINSI and TINA are already tracking.

Runs as its own service so it never competes with the SEC scanners for their
request budget, and reads SINSI's watchlist and flag state read-only. Its
universe therefore grows by itself: a ticker SINSI auto-adds after two flags is
picked up here on the next cycle.

  cd news && ../.venv/bin/python main.py            # run the loop
  cd news && ../.venv/bin/python main.py --once     # a single pass
  cd news && ../.venv/bin/python main.py --universe # show what is tracked
"""

import sys
import time
from pathlib import Path

if not Path("config.py").exists():
    print("ERROR: run this from the news/ directory.", file=sys.stderr)
    sys.exit(1)

import config
import filters
import poster
import sources
import state as st
import universe


def _collect(ticker: str, s: dict, company: str = "") -> list[dict]:
    """New, relevant, non-noise, recent headlines for one ticker."""
    out = []
    for item in sources.fetch(ticker):
        if st.is_seen(s, item["id"]):
            continue
        age = item.get("age_days")
        if age is not None and age > config.MAX_HEADLINE_AGE_DAYS:
            continue
        if filters.is_noise(item["title"]) or not filters.is_relevant(
                item["title"], ticker, company):
            st.mark_seen(s, item["id"])   # never reconsider it
            continue
        item["tags"] = filters.material_tags(item["title"])
        out.append(item)
        if len(out) >= config.MAX_ITEMS_PER_TICKER:
            break
    return out


def run_once(s: dict, quiet: bool = False) -> int:
    uni = universe.tickers()
    print(f"[nora] {len(uni)} ticker(s) tracked")
    posted = 0

    for ticker, meta in sorted(uni.items()):
        why     = meta["why"]
        company = meta.get("company", "")
        if posted >= config.MAX_ITEMS_PER_CYCLE:
            print(f"[nora] cycle cap reached ({config.MAX_ITEMS_PER_CYCLE}); "
                  f"remaining tickers roll to the next pass")
            break

        items = _collect(ticker, s, company)
        time.sleep(config.FINVIZ_DELAY)
        if not items:
            continue

        if quiet:
            # First run: remember everything, announce nothing. Without this the
            # first cycle would dump days of backlog for 44 tickers at once.
            for i in items:
                st.mark_seen(s, i["id"])
            posted += len(items)
            continue

        print(f"  [nora] {ticker}: {len(items)} new "
              f"({', '.join(t for i in items for t in i['tags']) or 'no tags'})")
        if poster.post_batch(ticker, why, items):
            for i in items:
                st.mark_seen(s, i["id"])
            posted += 1
            time.sleep(1)

    st.trim(s)
    st.save(s)
    return posted


def main() -> None:
    if "--universe" in sys.argv:
        for t, meta in sorted(universe.tickers().items()):
            print(f"  {t:<8} {meta['why']:<22} {meta.get('company','')}")
        return

    if not poster.configured():
        print("ERROR: DISCORD_NEWS_WEBHOOK_URL is not set in news/.env", file=sys.stderr)
        sys.exit(1)

    s = st.load()
    if not s.get("seeded"):
        print("[nora] First run — recording current headlines silently so the "
              "channel does not open with a backlog")
        n = run_once(s, quiet=True)
        s["seeded"] = True
        st.save(s)
        print(f"[nora] Seeded {n} headline(s); new ones will post from here")
        if "--once" in sys.argv:
            return

    if "--once" in sys.argv:
        run_once(s)
        return

    print(f"[nora] Polling every {config.POLL_INTERVAL}s")
    while True:
        try:
            run_once(s)
        except Exception as e:
            print(f"[nora] cycle failed: {e}")
        time.sleep(config.POLL_INTERVAL)


if __name__ == "__main__":
    main()
