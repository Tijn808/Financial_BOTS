"""Read the IBKR paper account through IB Gateway. Places nothing: no order type is imported."""
import asyncio
from dataclasses import dataclass

from ib_async import IB, Contract, Stock

import config
from book import money

_details: dict[int, tuple[str, str, int]] = {}   # conId -> (industry, category, priceMagnifier)
_ib: IB | None = None
_lock = asyncio.Lock()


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
    exchange: str
    currency: str
    quantity: float        # negative is short
    avg_cost: float        # assumed in the same unit as the price; unverified until we hold a UK name
    price: float = 0.0
    industry: str = ""
    category: str = ""
    magnifier: int = 1

    def _in_book(self, px: float) -> float:
        return self.quantity * money.to_book(px, price_currency(self.currency, self.magnifier))

    @property
    def value(self) -> float:
        return self._in_book(self.price)

    @property
    def pnl(self) -> float:
        return self._in_book(self.price) - self._in_book(self.avg_cost)


@dataclass(slots=True)
class Account:
    account: str
    currency: str = ""
    net_liquidation: float = 0.0
    cash: float = 0.0
    buying_power: float = 0.0
    gross_value: float = 0.0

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
                                      timeout=config.IBKR_TIMEOUT, readonly=True)
            except Exception as e:
                raise IBKRError(f"cannot reach IB Gateway at {config.IBKR_HOST}:{config.IBKR_PORT}: {e}") from e
            ib.reqMarketDataType(3)   # delayed: free, and fine for positions held for months
            _ib = ib
        return _ib


async def account() -> Account:
    ib = await connect()
    out = Account(ib.managedAccounts()[0])
    fields = {"NetLiquidation": "net_liquidation", "TotalCashValue": "cash",
              "BuyingPower": "buying_power", "GrossPositionValue": "gross_value"}
    for row in await ib.accountSummaryAsync(out.account):
        if row.tag in fields:
            setattr(out, fields[row.tag], float(row.value))
            out.currency = row.currency
    return out


async def positions() -> list[Position]:
    """Open positions with sector and a delayed price. Virtual FX rows are dropped: nobody traded them."""
    ib = await connect()
    out, subs = [], []
    for p in ib.positions():
        c = p.contract
        if c.secType == "CASH" or not p.position:
            continue
        pos = Position(c.symbol, c.primaryExchange or c.exchange, c.currency, float(p.position), float(p.avgCost))
        pos.industry, pos.category, pos.magnifier = await _contract_details(ib, Contract(conId=c.conId))
        quoted = await _contract(pos.ticker, pos.exchange or "SMART", pos.currency)
        subs.append((pos, quoted, ib.reqMktData(quoted)))
        out.append(pos)
    if subs:
        await asyncio.sleep(4)   # delayed ticks are not instant
    for pos, quoted, ticker in subs:
        pos.price = _price(ticker)
        ib.cancelMktData(quoted)
    return out


async def quote(ticker: str, exchange: str = "SMART", currency: str = "USD") -> tuple[float, str]:
    """(price, the currency code that describes it). Hand both to money.to_book."""
    c = await _contract(ticker, exchange, currency)
    magnifier = (await _contract_details(await connect(), c))[2]
    return _price(await _ticks(c)), price_currency(c.currency, magnifier)


async def shortable(ticker: str, exchange: str = "SMART", currency: str = "USD") -> float:
    """Shares available to borrow; 0.0 when IBKR will not say."""
    n = (await _ticks(await _contract(ticker, exchange, currency), "236", wait=5)).shortableShares
    return float(n) if n == n and n else 0.0


async def sector(ticker: str, exchange: str = "SMART", currency: str = "USD") -> tuple[str, str]:
    """(industry, category), e.g. ('Financial', 'Banks')."""
    return (await _contract_details(await connect(), await _contract(ticker, exchange, currency)))[:2]


async def _contract(ticker: str, exchange: str, currency: str) -> Contract:
    found = await (await connect()).qualifyContractsAsync(Stock(ticker, exchange, currency))
    if not found or found[0] is None:   # ambiguous tickers such as BP come back as [None]
        raise IBKRError(f"IBKR does not know {ticker} on {exchange} in {currency}")
    return found[0]


async def _ticks(c: Contract, generic: str = "", wait: float = 4):
    ib = await connect()
    t = ib.reqMktData(c, generic)
    await asyncio.sleep(wait)
    ib.cancelMktData(c)
    return t


async def _contract_details(ib: IB, c: Contract) -> tuple[str, str, int]:
    """(industry, category, priceMagnifier), cached. Not guessed on failure: a wrong magnifier is a 100x price error."""
    if c.conId not in _details:
        d = await ib.reqContractDetailsAsync(c)
        if not d:
            raise IBKRError(f"IBKR has no contract details for conId {c.conId}")
        _details[c.conId] = (d[0].industry, d[0].category, d[0].priceMagnifier or 1)
    return _details[c.conId]


def _price(t) -> float:
    """Last delayed price, or the close when the market is shut."""
    return next((float(p) for p in (t.marketPrice(), t.close) if p == p and p > 0), 0.0)


async def _check() -> None:
    a = await account()
    assert a.is_paper, f"{a.account[:2]}*** is not a paper account — stopping"
    assert a.currency == config.BOOK_CURRENCY, f"account is {a.currency}, config says {config.BOOK_CURRENCY}"
    print(f"paper account, net liq {a.net_liquidation:,.2f} {a.currency}")
    for p in await positions():
        print(f"  {p.ticker:6} {p.quantity:>10,.0f} @ {p.price:,.2f}  {p.value:>14,.2f}  {p.industry}")
    for ticker, venue, unit in (("SHEL", "LSE", "GBp"), ("VUSA", "LSEETF", "GBP")):   # same exchange, different units
        px, ccy = await quote(ticker, venue, "GBP")
        value = money.to_book(px, ccy)
        assert ccy == unit and 5 < value < 300, f"pence trap: {ticker} {px} {ccy} -> {value:,.2f}"
        print(f"pence guard ok: {ticker} {px} {ccy} -> {value:,.2f} {config.BOOK_CURRENCY}")


if __name__ == "__main__":
    asyncio.run(_check())
