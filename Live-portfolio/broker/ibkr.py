"""Read the IBKR paper account through IB Gateway. Places nothing: no order type is imported."""
import asyncio
from dataclasses import dataclass

from ib_async import IB, Contract, Stock

import config
from book import money

_PENCE_VENUES = {"LSE", "LSEETF"}
_sectors: dict[int, tuple[str, str]] = {}
_ib: IB | None = None
_lock = asyncio.Lock()


class IBKRError(RuntimeError):
    pass


def quote_currency(exchange: str, currency: str) -> str:
    """IBKR labels LSE prices GBP but sends pence: SHEL 3863.50 means £38.63."""
    return "GBp" if currency == "GBP" and exchange in _PENCE_VENUES else currency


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

    def _in_book(self, px: float) -> float:
        return self.quantity * money.to_book(px, quote_currency(self.exchange, self.currency))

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
        pos.industry, pos.category = await _sector(ib, Contract(conId=c.conId))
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
    return _price(await _ticks(c)), quote_currency(c.primaryExchange or c.exchange, c.currency)


async def shortable(ticker: str, exchange: str = "SMART", currency: str = "USD") -> float:
    """Shares available to borrow; 0.0 when IBKR will not say."""
    n = (await _ticks(await _contract(ticker, exchange, currency), "236", wait=5)).shortableShares
    return float(n) if n == n and n else 0.0


async def sector(ticker: str, exchange: str = "SMART", currency: str = "USD") -> tuple[str, str]:
    """(industry, category), e.g. ('Financial', 'Banks')."""
    return await _sector(await connect(), await _contract(ticker, exchange, currency))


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


async def _sector(ib: IB, c: Contract) -> tuple[str, str]:
    if c.conId not in _sectors:
        try:
            d = await ib.reqContractDetailsAsync(c)
            _sectors[c.conId] = (d[0].industry, d[0].category) if d else ("", "")
        except Exception:
            return "", ""
    return _sectors[c.conId]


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
    px, ccy = await quote("SHEL", "LSE", "GBP")
    shel = money.to_book(px, ccy)
    assert ccy == "GBp" and 5 < shel < 200, f"pence trap: SHEL {px} {ccy} -> {shel:,.2f}"
    print(f"pence guard ok: SHEL {px} {ccy} -> {shel:,.2f} {config.BOOK_CURRENCY}")


if __name__ == "__main__":
    asyncio.run(_check())
