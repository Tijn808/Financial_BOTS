# Live Book

A shared paper trading book in Discord, on an IBKR paper account. Why it exists and
every open decision: [docs/FOUNDATION.md](docs/FOUNDATION.md).

```
config.py           settings (secrets go in .env)
broker/ibkr.py      the IBKR account: positions, prices, sectors, borrow — read only
book/money.py       every amount into the book's currency (watch the LSE pence trap)
review/lessons.py   notes drawn from a member's own record
docs/               design notes; IBKR_API.md lists what IBKR already provides
```

The Discord bot itself goes in `bot/` (not `discord/`, which would hide the library).

Needs IB Gateway running on this machine, logged into the **paper** account, API on
port 4002. Check everything works, from this folder:

    ../.venv/bin/python -m broker.ibkr
