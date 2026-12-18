"""Placing orders at IBKR — only after the person who proposed a trade has seen the preview and pressed Confirm.
Off unless config.ORDERS_ENABLED; while Read-Only API is ticked in Gateway, IBKR refuses them anyway."""
import asyncio
import datetime as dt
import math

from ib_async import Contract, LimitOrder, MarketOrder, Order, OrderState, StopOrder, Trade

import config
from broker import ibkr


def shares_for(pct: float, nav: float, price_book: float) -> int:
    """Whole shares worth pct% of the book: IBKR takes no fractional or cash-amount orders for stocks."""
    return math.floor(pct / 100 * nav / price_book) if price_book > 0 else 0


def build(action: str, qty: float, limit: float | None, idea_id: int,
          stop: float | None = None, target: float | None = None, good: str = "1 day") -> list[Order]:
    """The entry, plus a target and stop IBKR holds with it if given. Every order carries the idea's number. A limit
    lasts as long as `good` says (a key of config.GOOD_FOR); a market order only today."""
    expiry = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=config.GOOD_FOR[good])
    parent = (MarketOrder(action, qty, tif="DAY") if not limit else LimitOrder(action, qty, limit, tif="GTC")
              if not config.GOOD_FOR[good] else
              LimitOrder(action, qty, limit, tif="GTD", goodTillDate=expiry.strftime("%Y%m%d %H:%M:%S UTC")))
    exit_side = "SELL" if action == "BUY" else "BUY"
    children = ([LimitOrder(exit_side, qty, target, tif="GTC")] if target else []) + \
               ([StopOrder(exit_side, qty, stop, tif="GTC")] if stop else [])
    for o in (parent, *children):
        o.orderRef = f"idea-{idea_id}"
    return [parent, *children]


async def preview(c: Contract, order: Order) -> OrderState:
    """IBKR's own check without placing anything: commission, margin impact and any warning."""
    return await (await ibkr.connect()).whatIfOrderAsync(c, order)


async def place(c: Contract, orders: list[Order]) -> list[Trade]:
    """Children are held back until the last one is sent, so IBKR never sees an entry without its stop."""
    ib = await ibkr.connect()
    parent, *children = orders
    parent.orderId, parent.transmit = ib.client.getReqId(), not children
    for n, o in enumerate(children):
        o.parentId, o.transmit = parent.orderId, n == len(children) - 1
    return [ib.placeOrder(c, o) for o in orders]


async def accepted(trade: Trade, seconds: float = 8) -> str:
    """'' once IBKR has the order working or filled; otherwise IBKR's reason for refusing it."""
    for _ in range(int(seconds * 4)):
        if trade.orderStatus.status in ("PreSubmitted", "Submitted", "Filled"):
            return ""
        if trade.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive"):
            break
        await asyncio.sleep(0.25)
    errors = [e.message for e in trade.log if e.errorCode]
    return errors[-1] if errors else f"IBKR left it as {trade.orderStatus.status or 'unacknowledged'}"


def working(idea_id: int | None = None) -> list[Trade]:
    """Orders still open at IBKR, for one idea or all."""
    return [t for t in (ibkr._ib.openTrades() if ibkr._ib else [])
            if t.order.orderRef.startswith("idea-") and (idea_id is None or t.order.orderRef == f"idea-{idea_id}")]


def progress(idea) -> tuple[float, float]:
    """(filled, still on order) in shares, toward the idea's full position."""
    entry = "BUY" if idea.side == "long" else "SELL"
    ordered = sum(t.order.totalQuantity - t.orderStatus.filled for t in working(idea.id)
                  if not t.order.parentId and t.order.action == entry)
    return abs(idea.shares), ordered


async def cancel(idea_id: int) -> int:
    ib = await ibkr.connect()
    trades = working(idea_id)
    for t in trades:
        ib.cancelOrder(t.order)
    return len(trades)


def stops(idea_id: int) -> list[Trade]:
    return [t for t in working(idea_id) if t.order.orderType == "STP"]


async def set_stop(c: Contract, idea_id: int, exit_side: str, qty: float, price: float) -> str:
    """Move the idea's stop, or place one if it has none, covering qty shares. '' once IBKR has it, else IBKR's reason."""
    ib = await ibkr.connect()
    if found := stops(idea_id):
        t = found[0]
        t.order.auxPrice, t.order.totalQuantity = price, qty
        ib.placeOrder(t.contract, t.order)   # same order id: IBKR changes the order rather than adding one
        await asyncio.sleep(2)
        errors = [e.message for e in t.log[-3:] if e.errorCode and e.errorCode not in (399,)]
        return errors[-1] if errors and t.orderStatus.status not in ("PreSubmitted", "Submitted") else ""
    order = StopOrder(exit_side, qty, price, tif="GTC")
    order.orderRef = f"idea-{idea_id}"
    return await accepted((await place(c, [order]))[0])


async def cancel_trades(trades: list[Trade]) -> None:
    ib = await ibkr.connect()
    for t in trades:
        ib.cancelOrder(t.order)


async def shrink_protection(idea_id: int, remaining: float) -> None:
    """After a partial close, the stop and target must not cover more than is left — or they would flip the position."""
    ib = await ibkr.connect()
    for t in working(idea_id):
        if (t.order.parentId or t.order.orderType == "STP") and t.order.totalQuantity > remaining:
            t.order.totalQuantity = remaining
            ib.placeOrder(t.contract, t.order)


async def halt() -> None:
    (await ibkr.connect()).reqGlobalCancel()
