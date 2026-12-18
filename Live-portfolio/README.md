# Live Book

A shared paper trading book in Discord, on an IBKR paper account. Why it exists and
every open decision: [docs/FOUNDATION.md](docs/FOUNDATION.md).

```
config.py           settings (secrets go in .env)
bot/                the Discord bot: pinned board, /portfolio, /status
broker/ibkr.py      the IBKR account: positions, prices, sectors, borrow — read only
book/money.py       every amount into the book's currency (watch the LSE pence trap)
review/lessons.py   notes drawn from a member's own record
docs/               design notes; IBKR_API.md lists what IBKR already provides
```

Needs IB Gateway running on this machine, logged into the **paper** account, API on
port 4002. From this folder:

    ../.venv/bin/python -m broker.ibkr    # check the IBKR connection and the pence guard
    ../.venv/bin/python -m bot            # run the bot by hand

Normally it runs as the `live-book` user service, which starts on boot and restarts itself:

    systemctl --user status live-book     # logs go to bot-logs.txt

Don't name a folder `discord/`: it would hide the discord.py library.
