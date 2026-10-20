"""
Read-only setup check. Posts nothing, changes nothing.

Answers the one question that matters before the first run: can this bot
actually see and use its channel, and can the person who fills get at it too?
Private channels grant access by explicit override, so being invited to the
server is not enough — and the failure looks identical to a broken bot.

    cd Live-portfolio && ../.venv/bin/python preflight.py
"""

import sys

import requests
from dotenv import dotenv_values

import config
import feed
import paper

API = "https://discord.com/api/v10"

ADMINISTRATOR        = 1 << 3
VIEW_CHANNEL         = 1 << 10
SEND_MESSAGES        = 1 << 11
MANAGE_MESSAGES      = 1 << 13
EMBED_LINKS          = 1 << 14
READ_MESSAGE_HISTORY = 1 << 16

NEEDED = [
    (VIEW_CHANNEL,         "View Channel",         True),
    (SEND_MESSAGES,        "Send Messages",        True),
    (EMBED_LINKS,          "Embed Links",          True),
    (READ_MESSAGE_HISTORY, "Read Message History", True),
    (MANAGE_MESSAGES,      "Manage Messages",      False),   # only to pin
]

_problems: list[str] = []


def ok(msg):    print(f"  ok    {msg}")
def note(msg):  print(f"  note  {msg}")
def bad(msg):   print(f"  FAIL  {msg}"); _problems.append(msg)


def effective_permissions(guild_id, channel, member_roles, user_id, roles_by_id):
    """
    Discord's documented permission resolution: role permissions, then the
    @everyone overwrite, then role overwrites, then the member overwrite.
    """
    everyone = roles_by_id.get(str(guild_id))
    perms = int(everyone["permissions"]) if everyone else 0
    for rid in member_roles:
        r = roles_by_id.get(str(rid))
        if r:
            perms |= int(r["permissions"])
    if perms & ADMINISTRATOR:
        return ~0

    ows = {str(o["id"]): o for o in channel.get("permission_overwrites", [])}

    base = ows.get(str(guild_id))
    if base:
        perms &= ~int(base.get("deny", 0))
        perms |= int(base.get("allow", 0))

    allow = deny = 0
    for rid in member_roles:
        o = ows.get(str(rid))
        if o:
            deny  |= int(o.get("deny", 0))
            allow |= int(o.get("allow", 0))
    perms &= ~deny
    perms |= allow

    mine = ows.get(str(user_id))
    if mine:
        perms &= ~int(mine.get("deny", 0))
        perms |= int(mine.get("allow", 0))
    return perms


def main() -> int:
    env = dotenv_values(".env")
    token = (env.get("DISCORD_BOT_TOKEN") or "").strip()
    gid   = (env.get("DISCORD_GUILD_ID") or "").strip()
    cid   = (env.get("ALLOWED_CHANNEL_ID") or "").strip()

    print("secrets")
    if not token or token == "YOUR_BOT_TOKEN":
        bad("DISCORD_BOT_TOKEN is not set"); return 1
    ok(f"bot token present ({len(token)} chars)")
    if not cid:
        bad("ALLOWED_CHANNEL_ID is not set"); return 1
    if not gid:
        note("DISCORD_GUILD_ID is not set — commands will register globally "
             "and can take an hour to appear")

    H = {"Authorization": f"Bot {token}"}

    r = requests.get(f"{API}/users/@me", headers=H, timeout=10)
    if r.status_code != 200:
        bad(f"Discord rejected the token (HTTP {r.status_code})"); return 1
    me = r.json()
    ok(f"token valid — {me['username']} (id {me['id']})")

    print("\nserver and channel")
    guilds = requests.get(f"{API}/users/@me/guilds", headers=H, timeout=10).json()
    if gid not in {g["id"] for g in guilds}:
        bad("the bot is not in that server — re-run the invite link"); return 1
    ok(f"bot is in the server")

    chans = requests.get(f"{API}/guilds/{gid}/channels", headers=H, timeout=10)
    if chans.status_code != 200:
        bad(f"cannot list channels (HTTP {chans.status_code})"); return 1
    channel = next((c for c in chans.json() if c["id"] == cid), None)
    if channel is None:
        bad("ALLOWED_CHANNEL_ID is not a channel in that server"); return 1
    ok(f"channel found — #{channel['name']}")

    roles_by_id = {r["id"]: r for r in
                   requests.get(f"{API}/guilds/{gid}/roles", headers=H, timeout=10).json()}

    bot_member = requests.get(f"{API}/guilds/{gid}/members/{me['id']}",
                              headers=H, timeout=10)
    if bot_member.status_code != 200:
        bad("cannot read the bot's own membership"); return 1
    perms = effective_permissions(gid, channel, bot_member.json().get("roles", []),
                                  me["id"], roles_by_id)

    print(f"\nwhat the bot can do in #{channel['name']}")
    for bit, label, required in NEEDED:
        if perms & bit:
            ok(label)
        elif required:
            bad(f"{label} — the bot cannot work without this")
        else:
            note(f"{label} missing — the board works, it just will not be pinned")

    print("\nthe person who fills")
    uid = str(config.FILLER_USER_ID or "")
    if not uid:
        note("FILLER_USER_ID is blank — nobody is ever pinged")
    else:
        m = requests.get(f"{API}/guilds/{gid}/members/{uid}", headers=H, timeout=10)
        if m.status_code != 200:
            bad(f"user {uid} is not in that server")
        else:
            mem  = m.json()
            name = mem.get("nick") or mem["user"]["username"]
            hers = effective_permissions(gid, channel, mem.get("roles", []),
                                         uid, roles_by_id)
            if hers & VIEW_CHANNEL:
                ok(f"{name} can see the channel")
            else:
                bad(f"{name} CANNOT see the channel — she needs access before "
                    "she can fill anything")

    print("\nthe book")
    try:
        data = paper.load()
        entries = len(data["entries"])
        people  = len(paper.members(data))
        ok(f"readable — {entries} entries, {people} member(s)")
        if paper.recovered_from:
            bad(f"the live file was unreadable and {paper.recovered_from} was "
                "used instead — look at state/ before trading on this")
        backups = paper._backup_paths()
        if backups:
            ok(f"{len(backups)} backup(s) beside it, newest {backups[0].name}")
        elif entries:
            note("no backups yet — the first write makes one")
        ruined = list(paper._BOOK_FILE.parent.glob("book.corrupt-*.json"))
        if ruined:
            note(f"{len(ruined)} quarantined file(s) from an earlier problem: "
                 + ", ".join(p.name for p in ruined[:3]))
    except paper.BookError as e:
        bad(str(e))

    print("\nprices")
    probe = feed.quote_or_none(config.BENCHMARK_TICKER)
    if probe:
        ok(f"{config.BENCHMARK_TICKER} {probe.price:,.2f} via {probe.source}")
    else:
        bad(f"no {config.BENCHMARK_TICKER} quote — the benchmark will be blank "
            "and the fill typo guard cannot run")

    print("\ncurrency and sizing")
    import money
    if config.SPREAD_BET:
        note(f"spread betting: positions are a stake per point, and a point is "
             "one minor unit of the quote (a cent on a US share, a penny on a "
             "London one)")
        note(f"the book is in {config.BOOK_CURRENCY} and the rate never touches "
             "a price, because a bet in pounds per point exchanges no currency")
    else:
        note(f"the book is kept in {config.BOOK_CURRENCY}; instrument prices "
             "are converted at the feed")
        try:
            usd = money.rate("USD", config.BOOK_CURRENCY)
            ok(f"USD/{config.BOOK_CURRENCY} {usd:,.4f}")
        except money.RateError as e:
            bad(f"{e} — dollar positions cannot be valued")

    for symbol in ("SHEL.L", "AAPL"):
        quote = feed.quote_or_none(symbol)
        if quote is None:
            note(f"no quote for {symbol} right now")
            continue
        book  = quote.in_book
        stake = money.stake_per_point(100, book, money.points(quote.price,
                                                             quote.currency),
                                      money.minor_of(quote.currency))
        ok(f"{symbol} {money.points(quote.price, quote.currency):,.0f} points "
           f"-> {money.symbol(config.BOOK_CURRENCY)}{book:,.2f} a unit"
           + (f" · 100 units is {money.symbol(config.BOOK_CURRENCY)}{stake:,.2f} "
              "a point" if config.SPREAD_BET else ""))

    print("\nsurviving a restart")
    # Probed rather than assumed: whether the application has the Message
    # Content intent cannot be read from the API directly, but a human message
    # coming back with its text intact proves it.
    try:
        recent = requests.get(f"{API}/channels/{channel['id']}/messages?limit=50",
                              headers=H, timeout=10).json()
    except Exception:
        recent = []
    # 0 is an ordinary message and 19 is an inline reply; both are a person
    # typing. Anything else is a join notice or a system message.
    #
    # Messages that mention the bot are excluded, and that exclusion is the
    # whole point: Discord hands over their content whether or not the intent
    # is granted, so counting them reports the intent as on when it is off.
    me_id = str(me["id"])
    theirs = [m for m in recent if isinstance(m, dict)
              and not m.get("author", {}).get("bot")
              and m.get("type") in (0, 19)
              and not any(u.get("id") == me_id for u in m.get("mentions", []))
              and f"<@{me_id}>" not in (m.get("content") or "")]
    if not config.TEXT_REQUESTS:
        note("TEXT_REQUESTS is off — nothing typed while the bot is away is "
             "recoverable, by design")
    elif not theirs:
        note("nobody has posted a plain message yet, so whether message text "
             "is readable cannot be checked — it settles itself on first use")
    elif any(m.get("content") for m in theirs):
        ok("message text is readable, so requests typed as messages survive "
           "a restart (slash commands never can)")
    else:
        bad("message text is withheld — switch on the Message Content intent "
            "at https://discord.com/developers/applications under Bot, or "
            "requests typed while the bot is off are lost")

    print("\nsettings")
    note(f"trading: {'anyone in the channel' if not config.TRADER_ROLE else config.TRADER_ROLE + ' role'}")
    note(f"filling: FILLER_USER_ID"
         + (f" + {config.FILLER_ROLE} role" if config.FILLER_ROLE else "")
         + " + server admins")
    note(f"the shared book starts from {money.symbol(config.BOOK_CURRENCY)}"
         f"{config.STARTING_CASH:,.2f} — set "
         "STARTING_CASH to what the account actually holds, every percentage "
         "is measured against it")

    print()
    if _problems:
        print(f"{len(_problems)} thing(s) to fix:")
        for p in _problems:
            print(f"  - {p}")
        return 1
    print("Ready. Next: ../.venv/bin/python bot.py --smoke")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
