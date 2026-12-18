"""Read the IBKR paper account through IB Gateway. Placing orders lives in broker/orders.py."""
import asyncio
import datetime as dt
import time
from dataclasses import dataclass

from ib_async import IB, Contract, OrderStatus, Stock

import config
from book import money

_details: dict[int, tuple[str, str, int, str]] = {}   # conId -> (industry, category, priceMagnifier, name)
_searches: dict[str, list[tuple[int, str]]] = {}
_history: dict[tuple, dict[str, float]] = {}
_ib: IB | None = None
_lock, _search_lock = asyncio.Lock(), asyncio.Lock()
_last_search = 0.0
on_fill: list = []   # callables(fill, live), every fill with its commission; live=False for today's fills found on connect
on_done: list = []   # callables(trade), when an order is finished: filled, cancelled or expired


class IBKRError(RuntimeError):
    pass


def price_currency(currency: str, magnifier: int) -> str:
    """The currency a price is really in. IBKR labels SHEL as GBP but sends pence (3863.50 is £38.63), and says so only
    through priceMagnifier. The exchange cannot tell you: VUSA on LSEETF quotes in pounds. Unknown cases refuse."""
    if magnifier == 1:
        return currency
    if magnifier == 100 and currency == "GBP":
        return "GBp"
    raise IBKRError(f"unexpected priceMagnifier {magnifier} for {currency}")


@dataclass(slots=True)
class Position:
    ticker: str
    currency: str          # the instrument's; value and pnl are in it, in major units (pounds, not pence)
    quantity: float        # negative is short
    price: float           # as IBKR quotes it: pence when magnifier is 100
    value: float
    pnl: float             # unrealised
    industry: str = ""
    category: str = ""
    magnifier: int = 1
    con_id: int = 0

    @property
    def value_book(self) -> float:
        return money.to_book(self.value, self.currency)

    @property
    def pnl_book(self) -> float:
        return money.to_book(self.pnl, self.currency)

    @property
    def units_ok(self) -> bool:
        """IBKR's value should equal quantity × price in major units. Its portfolio gives pounds even for pence-quoted
        shares (LLOY: 0.9788, 4 Nov 2026), so positions() multiplies by the magnifier; a 100x gap here means that broke."""
        return abs(self.quantity * self.price / self.magnifier - self.value) <= 0.02 * max(abs(self.value), 1.0)


@dataclass(slots=True)
class Account:
    account: str
    currency: str = ""
    net_liquidation: float = 0.0
    cash: float = 0.0
    gross_value: float = 0.0
    buying_power: float = 0.0
    cushion: float = 0.0     # spare margin as a fraction of net liquidation
    leverage: float = 0.0

    @property
    def is_paper(self) -> bool:
        return self.account.startswith("DU")


async def connect() -> IB:
    """One shared session: an IBKR username can hold only one at a time across all platforms."""
    global _ib
    async with _lock:
        if _ib is None or not _ib.isConnected():
            ib = IB()
            try:
                await ib.connectAsync(config.IBKR_HOST, config.IBKR_PORT, clientId=config.IBKR_CLIENT_ID,
                                      timeout=config.IBKR_TIMEOUT, readonly=not config.ORDERS_ENABLED)
            except Exception as e:
                raise IBKRError(f"cannot reach IB Gateway at {config.IBKR_HOST}:{config.IBKR_PORT} as client "
                                 f"{config.IBKR_CLIENT_ID}: {e!r}") from e
            ib.reqMarketDataType(3)   # delayed: free, and fine for positions held for months
            ib.commissionReportEvent += lambda trade, fill, report: _filled(fill, True)
            ib.orderStatusEvent += lambda trade: [h(trade) for h in on_done] if trade.orderStatus.status in OrderStatus.DoneStates else None
            _ib = ib
            for fill in ib.fills():   # Gateway only keeps today's; anything missed before midnight is caught here
                _filled(fill, False)
        return _ib


async def account() -> Account:
    """Streamed by IBKR since connecting, so this costs no request. Refreshes on a trade or every 3 minutes."""
    ib = await connect()
    out = Account(ib.managedAccounts()[0])
    fields = {"NetLiquidation": "net_liquidation", "TotalCashValue": "cash", "GrossPositionValue": "gross_value",
              "BuyingPower": "buying_power", "Cushion": "cushion", "Leverage-S": "leverage"}
    for v in ib.accountValues(out.account):
        if v.tag in fields:
            setattr(out, fields[v.tag], float(v.value))
            out.currency = v.currency or out.currency
    return out


async def catch_up() -> None:
    """Today's fills asked for again, for any whose live message never arrived (an order placed outside the bot, a dropped
    link to IBKR). Only those over two minutes old, so one still arriving the normal way isn't taken first; fills already
    recorded are skipped by their id."""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=2)
    for fill in await (await connect()).reqExecutionsAsync():
        if fill.time < cutoff:
            _filled(fill, False)


async def positions() -> list[Position]:
    """Open positions as IBKR's portfolio window has them. Virtual FX rows are dropped: nobody traded them."""
    ib = await connect()
    out = []
    for p in ib.portfolio(ib.managedAccounts()[0]):
        c = p.contract
        if c.secType == "CASH" or not p.position:
            continue
        industry, category, magnifier, _ = await details(c)
        out.append(Position(c.symbol, c.currency, float(p.position), p.marketPrice * magnifier, p.marketValue, p.unrealizedPNL,
                            industry, category, magnifier, c.conId))
    return out


async def search(text: str) -> list[tuple[int, str]]:
    """Stocks matching a ticker or company name, as (conId, 'SHEL · SHELL PLC · LSE · GBP'). One search a second at most."""
    global _last_search
    text = text.strip().upper()
    if text and text not in _searches:
        async with _search_lock:
            await asyncio.sleep(max(0.0, _last_search + 1.05 - time.monotonic()))
            found = await (await connect()).reqMatchingSymbolsAsync(text) or []
            _last_search = time.monotonic()
        _searches[text] = [(d.contract.conId, f"{d.contract.symbol} · {d.contract.description} · "
                            f"{d.contract.primaryExchange} · {d.contract.currency}") for d in found
                           if d.contract.secType == "STK" and d.contract.currency in config.CURRENCIES]
    return _searches.get(text, [])


async def resolve(text: str) -> Contract:
    """A stock from an autocomplete pick (its conId) or a typed ticker. A ticker on several markets is refused, not guessed."""
    text = text.strip()
    if text.isdigit():
        found = await (await connect()).qualifyContractsAsync(Contract(conId=int(text)))
        if found and found[0]:
            return found[0]
        raise IBKRError(f"IBKR does not know contract {text}")
    exact = [(cid, label) for cid, label in await search(text) if label.split(" · ")[0] == text.upper()]
    if len(exact) == 1:
        return await resolve(str(exact[0][0]))
    if not exact:
        raise IBKRError(f"no stock with the ticker {text.upper()} — pick one from the list as you type")
    raise IBKRError(f"{text.upper()} trades on several markets ({'; '.join(l for _, l in exact)}). Pick one from the list.")


async def stock(ticker: str, exchange: str = "SMART", currency: str = "USD") -> Contract:
    found = await (await connect()).qualifyContractsAsync(Stock(ticker, exchange, currency))
    if not found or found[0] is None:   # ambiguous tickers such as BP come back as [None]
        raise IBKRError(f"IBKR does not know {ticker} on {exchange} in {currency}")
    return found[0]


async def details(c: Contract) -> tuple[str, str, int, str]:
    """(industry, category, priceMagnifier, company name), cached. Not guessed on failure: a wrong magnifier is a 100x error."""
    if c.conId not in _details:
        d = await (await connect()).reqContractDetailsAsync(Contract(conId=c.conId))
        if not d:
            raise IBKRError(f"IBKR has no contract details for conId {c.conId}")
        _details[c.conId] = (d[0].industry, d[0].category, d[0].priceMagnifier or 1, d[0].longName)
    return _details[c.conId]


async def quote(c: Contract) -> tuple[float, str]:
    """(delayed price, the currency code that describes it). Hand both to money.to_book."""
    return _price(await _ticks(c)), price_currency(c.currency, (await details(c))[2])


async def day(c: Contract) -> tuple[float, float]:
    """(delayed price, the previous session's close), in the same units as quote(); 0.0 for whichever IBKR doesn't have."""
    t = await _ticks(c)
    real = lambda p: float(p) if p == p and p > 0 else 0.0
    return real(t.marketPrice()), real(t.close)


async def context(c: Contract) -> dict:
    """Market facts for a proposal: delayed price, 52-week range, 30-day volatility, and dividend yield — the yield only
    where the units are certain (no pence magnifier), because a pence/pounds mix-up would make it 100x wrong."""
    t = await _ticks(c, "165,456,104", wait=5)
    price, magnifier = _price(t) or (await quote(c))[0], (await details(c))[2]   # the close can lag the extra ticks
    paid = t.dividends.past12Months if t.dividends and magnifier == 1 else None
    real = lambda x: x if x == x and x else None   # IBKR's blanks arrive as NaN or 0
    return {"price": price, "low52": real(t.low52week), "high52": real(t.high52week), "vol": real(t.histVolatility),
            "yield": paid / price if paid and price else None}


async def history(c: Contract, days: int = 400) -> dict[str, float]:
    """Daily closes, split- and dividend-adjusted, as {"YYYY-MM-DD": close}, in the same units as quote(). Cached per
    stock per day: the scorecard and check-ins ask for the same names repeatedly, and IBKR paces history requests."""
    key = (c.conId, days, dt.date.today())
    if key not in _history:
        span = f"{days} D" if days <= 365 else f"{-(-days // 365)} Y"   # IBKR times out on more than 365 D
        bars = await (await connect()).reqHistoricalDataAsync(c, "", span, "1 day", "ADJUSTED_LAST", True)
        _history[key] = {str(b.date): b.close for b in bars or []}
    return _history[key]


async def shortable(c: Contract) -> float:
    """Shares available to borrow; 0.0 when IBKR will not say."""
    n = (await _ticks(c, "236", wait=5)).shortableShares
    return float(n) if n == n and n else 0.0


async def _ticks(c: Contract, generic: str = "", wait: float = 4):
    ib = await connect()
    t = ib.reqMktData(c, generic)
    await asyncio.sleep(wait)
    ib.cancelMktData(c)
    return t


def _filled(fill, live: bool) -> None:
    for handler in on_fill:
        handler(fill, live)


def _price(t) -> float:
    """Last delayed price, or the close when the market is shut."""
    return next((float(p) for p in (t.marketPrice(), t.close) if p == p and p > 0), 0.0)


async def _check() -> None:
    a = await account()
    assert a.is_paper, f"{a.account[:2]}*** is not a paper account — stopping"
    assert a.currency == config.BOOK_CURRENCY, f"account is {a.currency}, config says {config.BOOK_CURRENCY}"
    print(f"paper account, net liq {a.net_liquidation:,.2f} {a.currency}")
    for p in await positions():
        print(f"  {p.ticker:6} {p.quantity:>10,.0f} @ {p.price:,.2f}  {p.value_book:>14,.2f}  {p.industry}"
              f"{'' if p.units_ok else '  UNITS DISAGREE'}")
    for ticker, venue, unit in (("SHEL", "LSE", "GBp"), ("VUSA", "LSEETF", "GBP")):   # same exchange, different units
        px, ccy = await quote(await stock(ticker, venue, "GBP"))
        value = money.to_book(px, ccy)
        assert ccy == unit and 5 < value < 300, f"pence trap: {ticker} {px} {ccy} -> {value:,.2f}"
        print(f"pence guard ok: {ticker} {px} {ccy} -> {value:,.2f} {config.BOOK_CURRENCY}")


if __name__ == "__main__":
    config.IBKR_CLIENT_ID += 1   # the running bot holds its own client id
    asyncio.run(_check())
