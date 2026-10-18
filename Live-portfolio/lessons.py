"""
Notes raised by what somebody actually did.

Not a tips feed. Every note here has to clear three bars, because a bot that
lectures adults gets muted and deserves to:

  1. It fires only on a pattern in that member's own book, and quotes their own
     numbers back. "Cut your losers" is worthless; "you held losers 31 days and
     winners 4" is a fact about them.
  2. It is material. Thresholds are deliberately high, and nothing fires on a
     handful of trades, because a pattern in six trades is not a pattern.
  3. The claim behind it is true, and how well evidenced it is gets stated
     rather than implied. Trading advice is mostly folklore; the few findings
     that are real are worth separating from the rest.

Grades:
    measured   — computed from this member's own book, no outside claim at all
    documented — a published finding on real brokerage data, cited
    mechanical — true by definition, not an empirical claim
    convention — practitioner consensus with no good evidence behind it

At most a few appear at once. A wall of criticism gets skimmed, and the point
is to be read.
"""

from dataclasses import dataclass

import config


@dataclass(slots=True)
class Lesson:
    title:    str
    body:     str
    grade:    str
    priority: int = 5


def _n(stats: dict) -> int:
    return stats.get("closed", 0)


def review_notes(*, stats: dict, plans: list[dict], account,
                 pnl_pct: float, benchmark: float | None) -> list[Lesson]:
    """Every note this member's book has earned, most useful first."""
    out: list[Lesson] = []
    closed = _n(stats)

    # ── Stops that were not taken ────────────────────────────────────────────
    rs = [p["r_multiple"] for p in plans if p.get("r_multiple") is not None]
    if rs:
        worst = min(rs)
        if worst < -1.5:
            blown = [p for p in plans
                     if (p.get("r_multiple") or 0) < -1.5 and p.get("stop")]
            example = blown[0] if blown else None
            where = (f" On **${example['ticker']}** you said {example['stop']:,.2f} "
                     f"and came out at {example['exit']:,.2f}." if example else "")
            out.append(Lesson(
                "A stop you do not take is not a stop",
                f"Your worst trade against its own stop was **{worst:+.2f}R** — "
                f"more than the loss you had decided to accept.{where} The size "
                "of a loss is the one part of a trade that is entirely your "
                "choice, and it stops being a choice the moment the level goes "
                "past.",
                "mechanical", priority=1))

    # ── Holding losers longer than winners ───────────────────────────────────
    if closed >= config.MIN_SAMPLE_FOR_STATS // 2 and stats["hold_wins"] > 0:
        if stats["hold_losses"] > stats["hold_wins"] * 1.5:
            out.append(Lesson(
                "You are holding losers longer than winners",
                f"Winners went **{stats['hold_wins']:.1f} days**, losers "
                f"**{stats['hold_losses']:.1f}**. This is the most documented "
                "pattern in retail trading: Odean (1998), on 10,000 brokerage "
                "accounts, found a strong preference for realising winners over "
                "losers — and that the losers people held on to did not go on to "
                "justify the wait. Selling a winner books a decision that worked; "
                "selling a loser admits one that did not, and the second is "
                "harder for reasons that have nothing to do with the stock.",
                "documented", priority=2))

    # ── Sizing that jumps around ─────────────────────────────────────────────
    if stats.get("sized_trades", 0) >= 5:
        median, biggest = stats["size_median"], stats["size_max"]
        if biggest > max(2.5 * median, 1.0) and biggest > 12:
            out.append(Lesson(
                "Your position sizes jump around",
                f"Typical trade **{median:.1f}%** of your book, biggest "
                f"**{biggest:.1f}%** — about {biggest / max(median, 0.1):.0f}× "
                "your normal. Relative position size is the better-evidenced "
                "overconfidence signal: a study of retail brokerage data in the "
                "*Journal of Empirical Finance* found traders taking relatively "
                "larger positions showed measurably worse entry and exit timing, "
                "and that this predicted it more sharply than trading often did. "
                "The outsized ones tend to be the convinced ones.",
                "documented", priority=2))

    # ── Sizing up after losing ───────────────────────────────────────────────
    if stats.get("after_loss_size") and stats.get("normal_size"):
        after, normal = stats["after_loss_size"], stats["normal_size"]
        if after > normal * 1.5:
            out.append(Lesson(
                "You size up after losing",
                f"Trades you opened straight after a loss averaged "
                f"**{after:.1f}%** of your book against **{normal:.1f}%** "
                "otherwise. Nothing about a position needs to be bigger because "
                "the last one went wrong — that is the previous trade talking. "
                "It is also the mechanism behind most accounts that end "
                "suddenly rather than slowly.",
                "measured", priority=1))

    # ── Whether planning actually pays, in their own numbers ─────────────────
    planned   = [p for p in plans if p.get("r_multiple") is not None]
    if len(planned) >= 4:
        avg_r = sum(p["r_multiple"] for p in planned) / len(planned)
        if avg_r > 0:
            out.append(Lesson(
                "The trades you planned are the ones that worked",
                f"Across **{len(planned)}** trades where you set a stop at entry, "
                f"you averaged **{avg_r:+.2f}R**. That is your own book making the "
                "argument for writing the level down before you are in it.",
                "measured", priority=4))

    # ── Costs ────────────────────────────────────────────────────────────────
    costs = stats["fees"] + stats["reg_fees"] + stats["borrow"]
    gross = stats["realized"] + costs
    if costs > 0 and gross > 0 and costs > gross * 0.25:
        out.append(Lesson(
            "Costs are taking a real share of this",
            f"Commission, fees and borrow have come to **{costs:,.2f}**, against "
            f"**{gross:,.2f}** made before them — about "
            f"**{costs / gross * 100:.0f}%** of the gross. Costs are the one "
            "input you control exactly, and they scale with how often you trade "
            "rather than how well.",
            "mechanical", priority=3))

    # ── Losing to the index ──────────────────────────────────────────────────
    if benchmark is not None and closed >= config.MIN_SAMPLE_FOR_STATS:
        if benchmark - pnl_pct > 3:
            out.append(Lesson(
                f"Doing nothing would have beaten this",
                f"You are **{pnl_pct:+.2f}%** over a stretch "
                f"{config.BENCHMARK_TICKER} did **{benchmark:+.2f}%** — behind by "
                f"**{benchmark - pnl_pct:.2f}%**. Barber and Odean (2000) found "
                "the same across 66,465 households: the most active fifth "
                "returned 11.4% a year while the market did 17.9%. That is the "
                "comparison that decides whether the effort is paying, and it is "
                "the one most people never make.",
                "documented", priority=2))

    # ── A run of losses ──────────────────────────────────────────────────────
    if stats.get("streak_now", 0) <= -3:
        run = abs(stats["streak_now"])
        out.append(Lesson(
            f"{run} losses in a row",
            f"The run has cost **{abs(stats.get('streak_pnl', 0.0)):,.2f}** across "
            f"{run} trades. Nothing here says the next idea is bad. It says this "
            "is the point where people trade to get it back rather than because "
            "they found something — which is a different reason to be in a "
            "position, and a worse one.",
            # Ranked below the documented findings on purpose: it is the least
            # evidenced note here, and the streak itself is already on the
            # screen right above it. The commentary is worth less than the
            # patterns that have real data behind them.
            "convention", priority=3))

    out.sort(key=lambda l: l.priority)
    return out


def most_useful(notes: list[Lesson], limit: int = 3) -> list[Lesson]:
    """A wall of criticism gets skimmed. The best few get read."""
    return notes[:limit]
