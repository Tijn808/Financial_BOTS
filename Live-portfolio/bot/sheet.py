"""The book as a live Google Sheet: Summary, Positions, Proposals and Trades, rewritten every few minutes. The bot posts the
tables to a small Apps Script inside the sheet (docs/sheet.gs), so no Google account keys live on this machine — only the
script's web address and a shared secret, both in .env. Numbers go in as numbers, so people can sort and chart them."""
import asyncio
import datetime as dt

import requests
from dotenv import dotenv_values

import config
from book import money, record
from broker import ibkr

ENV = dotenv_values(".env")


def _thread(idea: record.Idea) -> str:
    url = f"https://discord.com/channels/{ENV.get('DISCORD_GUILD_ID')}/{idea.thread_id}"
    return f'=HYPERLINK("{url}", "#{idea.id} thread")' if idea.thread_id else ""


def _avg_entry(ideas: list[record.Idea]) -> float | str:
    """Average price of the opening fills, in the price's own units (pence for SHEL)."""
    fills = [f for x in ideas for f in x.fills if (f["side"] == "BOT") == (x.side == "long")]
    shares = sum(f["shares"] for f in fills)
    return sum(f["shares"] * f["price"] for f in fills) / shares if shares else ""


async def tables() -> dict[str, list[list]]:
    acct, positions, ideas = await ibkr.account(), await ibkr.positions(), record.load()
    nav = acct.net_liquidation
    realized = sum(money.to_book(f.get("realized", 0.0), f["currency"]) for x in ideas for f in x.fills)
    unrealized = sum(p.pnl_book for p in positions)
    sectors: dict[str, float] = {}
    for p in positions:
        sectors[p.industry or "Unknown"] = sectors.get(p.industry or "Unknown", 0.0) + abs(p.value_book)
    biggest = max(positions, key=lambda p: abs(p.value_book), default=None)
    summary = [["Measure", "Value"],
               ["Updated (UTC)", dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")],
               [f"Value ({acct.currency})", nav], [f"Started with ({acct.currency})", config.STARTING_CASH],
               ["Return since start", nav / config.STARTING_CASH - 1], [f"Cash ({acct.currency})", acct.cash],
               [f"Unrealized P&L ({acct.currency})", unrealized], [f"Realized P&L ({acct.currency})", realized],
               ["Gross exposure, % of book", sum(abs(p.value_book) for p in positions) / nav],
               ["Net exposure, % of book", sum(p.value_book for p in positions) / nav],
               ["Margin spare (cushion)", acct.cushion],
               ["Largest position", f"{biggest.ticker} {abs(biggest.value_book) / nav:.1%}" if biggest else "none"]]
    summary += [[f"Sector: {s}", v / nav] for s, v in sorted(sectors.items(), key=lambda kv: -kv[1])]

    rows = [["Ticker", "Company", "Side", "Shares", "Avg entry", "Price", "Price unit", f"Value ({acct.currency})",
             "% of book", f"Unrealized P&L ({acct.currency})", "Sector", "Proposal", "Proposed by", "Thread"]]
    for p in sorted(positions, key=lambda p: -abs(p.value_book)):
        mine = [x for x in ideas if x.con_id == p.con_id and x.status == "open"]
        rows.append([p.ticker, mine[0].name if mine else "", "long" if p.quantity > 0 else "short", p.quantity,
                     _avg_entry(mine), p.price, ibkr.price_currency(p.currency, p.magnifier), p.value_book,
                     p.value_book / nav, p.pnl_book, p.industry, ", ".join(f"#{x.id}" for x in mine),
                     ", ".join(x.author for x in mine), _thread(mine[0]) if mine else ""])

    proposals = [["#", "Ticker", "Company", "Side", "Status", "Proposed by", "Proposed (UTC)", "Target entry", "Price unit",
                  "Full size, % of book", "Built", "Conviction", "Horizon", "The idea", "Covers", "Outcome", "Thread"]]
    for x in reversed(ideas):
        outcome = next((n["text"] for n in reversed(x.notes) if n["kind"] == "close"), x.end_note)
        proposals.append([x.id, x.ticker, x.name, x.side, x.status, x.author, x.created[:16].replace("T", " "),
                          x.entry or ("market" if x.plan_shares else ""), x.price_currency, x.full_size / 100,
                          abs(x.shares) / x.plan_shares if x.plan_shares else 0, x.conviction, x.horizon, x.thesis,
                          ", ".join(x.covers), outcome, _thread(x)])

    trades = [["Time (UTC)", "#", "Ticker", "Side", "Shares", "Price", "Price unit", "Commission", "Commission currency",
               "Realized P&L", "P&L currency"]]
    for x, f in sorted(((x, f) for x in ideas for f in x.fills), key=lambda xf: xf[1]["time"], reverse=True):
        trades.append([f["time"][:16].replace("T", " "), x.id, x.ticker, "buy" if f["side"] == "BOT" else "sell",
                       f["shares"], f["price"], x.price_currency, f["commission"], f["currency"],
                       f.get("realized", 0.0), f["currency"]])
    return {"Summary": summary, "Positions": rows, "Proposals": proposals, "Trades": trades}


async def push() -> None:
    """Rewrite the sheet. Does nothing until SHEET_URL is set in .env."""
    if not ENV.get("SHEET_URL"):
        return
    body = {"secret": ENV.get("SHEET_SECRET", ""), "tables": await tables()}
    r = await asyncio.to_thread(requests.post, ENV["SHEET_URL"], json=body, timeout=30)
    if r.text.strip() != "ok":
        raise RuntimeError(f"sheet refused the update: {r.status_code} {r.text[:200]}")
