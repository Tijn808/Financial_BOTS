"""Notes drawn from a member's own record. Each quotes their own numbers, fires only on a real pattern,
and is graded by how well the claim behind it is evidenced:
measured (their own numbers), documented (published research), mechanical (true by definition),
convention (practitioner folklore).

stats keys: closed, hold_wins, hold_losses, sized_trades, size_median, size_max, after_loss_size,
normal_size, realized, costs, streak_now, streak_pnl. plans: dicts with ticker, stop, exit, r_multiple."""
from dataclasses import dataclass

import config


@dataclass(slots=True)
class Lesson:
    title: str
    body: str
    grade: str
    priority: int = 5


def review_notes(stats: dict, plans: list[dict], pnl_pct: float, benchmark: float | None,
                 limit: int = 3) -> list[Lesson]:
    """The most useful notes this record has earned. Capped, because a wall of criticism gets skimmed."""
    out, closed = [], stats.get("closed", 0)
    rs = [p for p in plans if p.get("r_multiple") is not None]

    worst = min(rs, key=lambda p: p["r_multiple"], default=None)
    if worst and worst["r_multiple"] < -1.5:
        out.append(Lesson("A stop you do not take is not a stop",
            f"Your worst trade against its own stop was **{worst['r_multiple']:+.2f}R**: on **${worst['ticker']}** "
            f"you said {worst['stop']:,.2f} and came out at {worst['exit']:,.2f}. The size of a loss is the one "
            "part of a trade that is entirely your choice, until the level goes past.", "mechanical", 1))

    wins, losses = stats.get("hold_wins", 0), stats.get("hold_losses", 0)
    if closed >= config.MIN_SAMPLE_FOR_STATS // 2 and 0 < wins * 1.5 < losses:
        out.append(Lesson("You are holding losers longer than winners",
            f"Winners went **{wins:.1f} days**, losers **{losses:.1f}**. Odean (1998), on 10,000 brokerage "
            "accounts, found people sell winners and keep losers, and the losers they kept did not go on to "
            "justify the wait.", "documented", 2))

    median, biggest = stats.get("size_median", 0), stats.get("size_max", 0)
    if stats.get("sized_trades", 0) >= 5 and biggest > max(2.5 * median, 1.0) and biggest > 12:
        out.append(Lesson("Your position sizes jump around",
            f"Typical position **{median:.1f}%** of the book, biggest **{biggest:.1f}%**, about "
            f"{biggest / max(median, 0.1):.0f}× normal. Retail brokerage data (*Journal of Empirical Finance*) "
            "links relatively large positions with worse timing: the outsized ones are the convinced ones.",
            "documented", 2))

    after, normal = stats.get("after_loss_size"), stats.get("normal_size")
    if after and normal and after > normal * 1.5:
        out.append(Lesson("You size up after losing",
            f"Positions opened straight after a loss averaged **{after:.1f}%** of the book against "
            f"**{normal:.1f}%** otherwise. Nothing about a position needs to be bigger because the last one went "
            "wrong, and it is how accounts end suddenly rather than slowly.", "measured", 1))

    if len(rs) >= 4 and (avg := sum(p["r_multiple"] for p in rs) / len(rs)) > 0:
        out.append(Lesson("The trades you planned are the ones that worked",
            f"Across **{len(rs)}** trades with a stop set at entry you averaged **{avg:+.2f}R**: your own record "
            "making the case for writing the level down first.", "measured", 4))

    costs = stats.get("costs", 0)
    gross = stats.get("realized", 0) + costs
    if costs > 0 and gross > 0 and costs > gross * 0.25:
        out.append(Lesson("Costs are taking a real share of this",
            f"Commission, borrow and interest came to **{costs:,.2f}** against **{gross:,.2f}** made before them, "
            f"about **{costs / gross * 100:.0f}%**. They scale with how often you trade, not how well.",
            "mechanical", 3))

    if benchmark is not None and closed >= config.MIN_SAMPLE_FOR_STATS and benchmark - pnl_pct > 3:
        out.append(Lesson("Doing nothing would have beaten this",
            f"**{pnl_pct:+.2f}%** over a stretch {config.BENCHMARK_TICKER} did **{benchmark:+.2f}%**. Barber and "
            "Odean (2000), 66,465 households: the most active fifth made 11.4% a year while the market made 17.9%.",
            "documented", 2))

    if (run := -stats.get("streak_now", 0)) >= 3:
        out.append(Lesson(f"{run} losses in a row",
            f"The run has cost **{abs(stats.get('streak_pnl', 0.0)):,.2f}**. It does not make the next idea bad; "
            "it is the point where people trade to win it back rather than because they found something.",
            "convention", 3))

    return sorted(out, key=lambda l: l.priority)[:limit]
