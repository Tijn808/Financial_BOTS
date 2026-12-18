"""Every amount into the book's currency. Two traps: London quotes in pence (GBp 3938 is £39.38),
and a missing exchange rate must never be treated as 1.0."""
import time

import requests

import config

_SUBUNITS = {"GBX": "GBP", "USC": "USD", "EUC": "EUR", "ZAC": "ZAR", "ILA": "ILS"}
_rates: dict[tuple[str, str], tuple[float, float]] = {}   # (base, quote) -> (rate, fetched at)


class RateError(RuntimeError):
    pass


def normalise(currency: str) -> tuple[str, float]:
    """(major currency, minor units per major). 'GBp' differs from 'GBP' only in case, so it is matched exactly."""
    code = (currency or "").strip() or config.BOOK_CURRENCY
    if code == "GBp" or code.upper() in _SUBUNITS:
        return _SUBUNITS.get(code.upper(), "GBP"), 100.0
    return code.upper(), 1.0


def rate(base: str, quote: str) -> float:
    """Units of quote per unit of base. Falls back to a stale rate, then raises — never guesses."""
    base, quote = normalise(base)[0], normalise(quote)[0]
    if base == quote:
        return 1.0
    cached = _rates.get((base, quote))
    if cached and time.time() - cached[1] <= config.FX_MAX_AGE_SECONDS:
        return cached[0]
    for url, params in (("https://api.frankfurter.app/latest", {"from": base, "to": quote}),
                        (f"https://open.er-api.com/v6/latest/{base}", None)):
        try:
            value = float(requests.get(url, params=params, timeout=config.FX_TIMEOUT_SECONDS).json()["rates"][quote])
        except Exception:
            continue
        if value > 0:
            _rates[(base, quote)] = (value, time.time())
            return value
    if cached:
        return cached[0]
    raise RateError(f"no exchange rate for {base}/{quote}")


def to_book(amount: float, currency: str, fx: float | None = None) -> float:
    """Convert into BOOK_CURRENCY. Pass fx to value an old trade at the rate it actually got."""
    major, per_major = normalise(currency)
    amount /= per_major
    return amount if major == config.BOOK_CURRENCY else amount * (fx or rate(major, config.BOOK_CURRENCY))


def symbol(currency: str) -> str:
    major = normalise(currency)[0]
    return {"GBP": "£", "USD": "$", "EUR": "€"}.get(major, f"{major} ")


def show(amount: float) -> str:
    """An amount held in book money, written in the display currency. Falls back to book money without a rate."""
    try:
        return f"{'-' if amount < 0 else ''}{symbol(config.DISPLAY_CURRENCY)}{abs(amount) * rate(config.BOOK_CURRENCY, config.DISPLAY_CURRENCY):,.0f}"
    except RateError:
        return f"{'-' if amount < 0 else ''}{symbol(config.BOOK_CURRENCY)}{abs(amount):,.0f}"
