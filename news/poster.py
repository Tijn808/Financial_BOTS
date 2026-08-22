"""Discord output for NORA."""

import os

import requests
from dotenv import load_dotenv

load_dotenv()

_WEBHOOK = os.environ.get("DISCORD_NEWS_WEBHOOK_URL")

_COLOR = 0x5B8DEF
_TAG_EMOJI = {
    "contract": "🏛️", "clinical": "🧪", "m&a": "🤝",
    "capital": "💵", "guidance": "📈", "insider": "👤", "legal": "⚖️",
}


def configured() -> bool:
    return bool(_WEBHOOK)


def post_batch(ticker: str, why: str, items: list[dict]) -> bool:
    """
    Post one card per ticker rather than one per headline.

    A company mid-news-cycle produces several stories at once, and a card each
    would bury every other name in the channel. Grouping keeps one loud ticker
    to one card.
    """
    if not _WEBHOOK or not items:
        return False

    lines = []
    for i in items:
        tags = "".join(_TAG_EMOJI.get(t, "") for t in i.get("tags", []))
        when = f"{i['age_days']:.0f}d ago" if i.get("age_days") is not None else "recent"
        title = i["title"][:150]
        lines.append(
            f"{tags + ' ' if tags else ''}[{title}]({i['url']})\n"
            f"`{when}` · {i['source']}" if i.get("url")
            else f"{tags} {title}\n`{when}` · {i['source']}"
        )

    all_tags = sorted({t for i in items for t in i.get("tags", [])})
    header = f"📰 News — ${ticker}"
    if all_tags:
        header += "  ·  " + " ".join(f"{_TAG_EMOJI.get(t,'')}{t}" for t in all_tags)

    embed = {
        "title":       header,
        "color":       _COLOR,
        "description": "\n\n".join(lines)[:4000],
        "footer":      {"text": f"tracked because: {why}"},
    }
    components = [{
        "type": 1,
        "components": [
            {"type": 2, "style": 5, "label": "📊 Finviz",
             "url": f"https://finviz.com/quote.ashx?t={ticker}"},
            {"type": 2, "style": 5, "label": "🔎 SEC Filings",
             "url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&company={ticker}&type=&dateb=&owner=include&count=40"},
        ],
    }]
    try:
        r = requests.post(_WEBHOOK, json={"embeds": [embed], "components": components},
                          timeout=15)
        r.raise_for_status()
        return True
    except Exception as e:
        print(f"  [nora] post failed for {ticker}: {e}")
        return False
