"""
Unified alert card — one embed per ticker per trigger event.

Instead of each scanner independently posting to Discord, qualifying signals
are collected into an InsiderBuyAlert and rendered as a single card showing:
  • Significance score + tier
  • Three-dimension breakdown: Conviction / Materiality / Corroboration
  • Transaction details
  • Market context: squeeze score, borrow rate, price action
  • Score breakdown (why this scored what it did)

Standalone signals (squeeze-only, dilution-only, activist-only) still post
independently via discord_bot.py. The Alert is only built when an insider buy
is the primary trigger.
"""

from dataclasses import dataclass, field


@dataclass
class InsiderBuyAlert:
    # ── Primary signal ─────────────────────────────────────────────────────────
    ticker:      str
    company:     str
    filing:      dict        # {accession, filed, link}
    details:     dict        # {owner_name, role, is_10b5_plan, is_officer, is_director}
    txn:         dict        # {shares, price, value, owned_after, acquired}
    score:       int
    sig_factors: list[str]

    # ── Market data (from Finviz) ──────────────────────────────────────────────
    market: dict = field(default_factory=dict)

    # ── Enriched context ───────────────────────────────────────────────────────
    squeeze_score:   int | None   = None
    squeeze_factors: list[str]    = field(default_factory=list)
    borrow_rate:     float | None = None
    is_cluster:      bool         = False
    cluster_buys:    list[dict]   = field(default_factory=list)

    # Repeat-buy history for THIS insider at THIS issuer — accumulation.summarise()
    # output. Distinct from cluster_buys, which is several insiders in one window.
    accum_stats:     dict         = field(default_factory=dict)
    cluster_span:    int          = 0

    # Prior-flag record for this ticker (data/performance.get_flag output), set
    # when SINSI has called this name before. Empty on a first flag.
    prior_flag:      dict         = field(default_factory=dict)

    # ── Source flags ───────────────────────────────────────────────────────────
    is_director_special: bool = False
    is_discovery:        bool = False

    # Set by post(): True when this alert established the ticker's first flag.
    was_first_flag:      bool = False

    # ── Tier ───────────────────────────────────────────────────────────────────

    def tier(self) -> tuple[str, str]:
        """(label, emoji)"""
        if self.score >= 70: return "Exceptional", "💎"
        if self.score >= 50: return "Strong",      "🔥"
        return                      "Notable",     "⭐"

    # ── Three-dimension summaries ──────────────────────────────────────────────

    def _conviction_summary(self) -> str:
        parts = []
        owned_after = self.txn.get("owned_after") or 0
        shares      = self.txn.get("shares")      or 0
        pos_before  = owned_after - shares

        # Mirror the score's framing: when the insider has been accumulating,
        # the meaningful position change is the one across the whole window, not
        # this single instalment. Showing "+0% position" next to a 40-day
        # campaign would contradict the score the card is explaining.
        pct_txn = (shares / pos_before) if pos_before > 0 else 0.0
        pct_win = 0.0
        pos_start  = self.accum_stats.get("position_before_window") or 0
        shares_cum = self.accum_stats.get("total_shares") or 0
        if pos_start > 0 and shares_cum > 0:
            pct_win = shares_cum / pos_start

        if pos_before > 0 or pct_win > 0:
            pct = max(pct_txn, pct_win)
            suffix = " (window)" if pct_win > pct_txn else ""
            parts.append(f"+{pct:.0%} position{suffix}")
        elif pos_before <= 0 < shares:
            parts.append("New position")

        if not self.details.get("is_10b5_plan"):
            parts.append("Discretionary")

        price  = self.market.get("price")
        low_52 = self.market.get("week_52_low")
        if price and low_52 and low_52 > 0 and (price - low_52) / low_52 <= 0.20:
            parts.append("Near 52W low")

        return " · ".join(parts) or "—"

    def _materiality_summary(self) -> str:
        value    = self.txn.get("value")    or 0
        cap      = self.market.get("market_cap")
        price    = self.market.get("price")
        float_sh = self.market.get("float_shares")
        avg_vol  = self.market.get("avg_volume")

        parts = []
        if cap and cap > 0:
            parts.append(f"{value / cap:.2%} of cap")
        if float_sh and price and float_sh > 0:
            parts.append(f"{value / (float_sh * price):.2%} of float")
        if avg_vol and avg_vol > 0 and price:
            days = value / (avg_vol * price)
            if days >= 0.3:
                parts.append(f"{days:.1f}× avg vol")

        return " · ".join(parts) if parts else _fmt_usd(value)

    def _corroboration_summary(self) -> str:
        parts = [self.details.get("role", "Insider")]
        if self.is_cluster:
            n = len(self.cluster_buys) + 1
            parts.append(f"Cluster ×{n}")
        if self.is_accumulating():
            parts.append(f"Accumulating ×{self.accum_stats['buy_days']}d")
        if self.squeeze_score and self.squeeze_score >= 40:
            parts.append(f"Squeeze {self.squeeze_score}/100")
        if self.borrow_rate and self.borrow_rate >= 0.05:
            parts.append(f"Borrow {self.borrow_rate:.1%}")
        return " · ".join(parts)

    # ── Accumulation history ───────────────────────────────────────────────────

    def is_accumulating(self) -> bool:
        import config
        return (self.accum_stats.get("buy_days") or 0) >= config.ACCUM_MIN_BUY_DAYS

    def _accumulation_field(self) -> dict | None:
        """
        Render this insider's repeat-buy campaign.

        The point is to answer at a glance the question the old per-transaction
        card could not: is this one purchase, or the latest instalment of a
        standing campaign — and how is the buyer doing on it?
        """
        s = self.accum_stats
        if not self.is_accumulating():
            return None

        lines = []

        span = ""
        if s.get("first_date") and s.get("last_date"):
            span = f" · {s['first_date']} → {s['last_date']}"
        lines.append(
            f"**{s['buy_days']} buy days** across {s.get('months_active', 0)} "
            f"month(s){span}"
        )

        cum = f"**{_fmt_usd(s.get('total_value', 0))}** cumulative"
        if s.get("total_shares"):
            cum += f" · {s['total_shares']:,.0f} shares"
        lines.append(cum)

        avg   = s.get("avg_price")
        price = self.market.get("price")
        if avg:
            line = f"Avg cost **${avg:.2f}**"
            if price:
                pnl = (price - avg) / avg
                line += f" vs **${price:.2f}** now (**{pnl:+.1%}**)"
            lines.append(line)

        tags = []
        if s.get("underwater"):
            tags.append("🔻 still buying while underwater")
        elif s.get("averaging_down"):
            tags.append("📉 averaging down")
        pos_start = s.get("position_before_window") or 0
        if pos_start > 0 and s.get("total_shares"):
            tags.append(f"position +{s['total_shares'] / pos_start:.0%} over window")
        if tags:
            lines.append(" · ".join(tags))

        return {
            "name":   "🔁 Accumulation History",
            "value":  "\n".join(lines),
            "inline": False,
        }

    def _cluster_field(self) -> dict | None:
        """
        Render the other insiders buying alongside this one.

        Kept separate from Accumulation History because the two answer different
        questions — depth versus breadth — and collapsing them would hide which
        of the two is actually carrying the score.
        """
        if not self.is_cluster or not self.cluster_buys:
            return None

        n_total = len(self.cluster_buys) + 1
        head = f"**{n_total} different insiders** bought in the last {self._cluster_window()}d"
        if self.cluster_span:
            head += f" · spread over {self.cluster_span}d"

        lines = [head]
        combined = (self.txn.get("value") or 0) + sum(
            c.get("value") or 0 for c in self.cluster_buys
        )
        lines.append(f"Combined **{_fmt_usd(combined)}**")

        # Cap the roster so a very wide cluster cannot blow the embed limit.
        for c in self.cluster_buys[:6]:
            days = c.get("buy_days") or 1
            suffix = f" ×{days}d" if days > 1 else ""
            lines.append(
                f"• {c.get('name', '?')} ({c.get('role', 'Insider')}) — "
                f"{_fmt_usd(c.get('value') or 0)}{suffix}"
            )
        if len(self.cluster_buys) > 6:
            lines.append(f"• …and {len(self.cluster_buys) - 6} more")

        return {
            "name":   "👥 Cluster — Other Insiders Buying",
            "value":  "\n".join(lines),
            "inline": False,
        }

    @staticmethod
    def _cluster_window() -> int:
        import config
        return config.CLUSTER_WINDOW_DAYS

    def _prior_flag_field(self) -> dict | None:
        """
        What has happened since SINSI first called this name.

        Shown on repeat alerts so a second card is read against the first rather
        than as fresh news — a ticker flagged again after running +30% is a very
        different proposition from one flagged again after falling 20%.

        Rendering lives in data/performance.flag_field() so that every alert
        type produces an identical block. Keeping a private copy here is what
        left cluster, sell and squeeze alerts with no flag context at all.
        """
        from data.performance import summarise_flag, flag_field, is_bearish

        # prior_flag is captured by the scanner before recording, so prefer it;
        # fall back to the ambient state for callers that do not set it.
        if not self.prior_flag or not self.prior_flag.get("first_price"):
            return flag_field(self.ticker, self.market.get("price"))

        s = summarise_flag(self.prior_flag, self.market.get("price"))
        if s["change_pct"] is None:
            return None

        days  = s["days"]
        when  = f"{days}d ago" if days else "today"
        good  = (s["change_pct"] < 0) if is_bearish(s["first_kind"]) else (s["change_pct"] > 0)
        arrow = "🟢" if good else ("🔴" if s["change_pct"] else "⚪")

        lines = [
            f"{arrow} First flagged **{when}** ({s['first_date']}) at "
            f"**${s['first_price']:.2f}**"
            + (f" · score {s['first_score']}" if s['first_score'] else "")
            + f" ({s['first_kind']})",
            f"Now **${s['price']:.2f}** — **{s['change_pct']:+.1%}** since flag",
        ]

        extra = []
        if s["peak_pct"] is not None and s["peak_pct"] > 0.005:
            extra.append(f"peak {s['peak_pct']:+.1%}")
        if s["drawdown_pct"] is not None and s["drawdown_pct"] < -0.01:
            extra.append(f"{s['drawdown_pct']:.1%} off peak")
        if s["alert_count"]:
            extra.append(f"**{s['alert_count']}** prior alert(s)")
        if extra:
            lines.append(" · ".join(extra))

        return {
            "name":   "📌 Since First Flag",
            "value":  "\n".join(lines),
            "inline": False,
        }

    # ── Render ─────────────────────────────────────────────────────────────────

    def render(self) -> tuple[dict, list[dict]]:
        """
        Build (embed dict, buttons list) ready to POST to Discord.
        Color is set by post() based on channel.
        """
        from data.market import price_action_summary

        tier_label, tier_emoji = self.tier()
        is_big  = self.txn.get("value", 0) >= 500_000
        is_plan = self.details.get("is_10b5_plan", False)

        # ── Title ──────────────────────────────────────────────────────────────
        if self.is_director_special:
            title = f"🎯 Director Buy — ${self.ticker}"
        elif self.is_cluster and self.cluster_buys:
            # Breadth leads over depth: several people acting independently is a
            # stronger headline than one person acting repeatedly.
            title = f"👥 Cluster Buy — ${self.ticker}"
        elif self.is_accumulating():
            title = f"🔁 Insider Accumulating — ${self.ticker}"
        elif tier_label == "Exceptional":
            title = f"💎 Exceptional Insider Buy — ${self.ticker}"
        elif tier_label == "Strong":
            title = f"🔥 Strong Insider Buy — ${self.ticker}"
        else:
            title = f"⭐ Insider Buy — ${self.ticker}"

        # ── Description ────────────────────────────────────────────────────────
        plan_line = (
            "📋 Pre-scheduled 10b5-1 plan"
            if is_plan else
            "✅ Open market purchase — not a 10b5-1 plan"
        )
        if self.is_director_special:
            short = self.market.get("short_pct_float")
            extra = f"\n> 🎯 Micro-cap director · {short:.0%} short interest" if short else "\n> 🎯 Micro-cap director"
        else:
            extra = ""

        description = (
            f"**{self.details['owner_name']}** ({self.details['role']}) bought "
            f"**{_fmt_usd(self.txn['value'])}** of **${self.ticker}**\n"
            f"> {plan_line}{extra}"
        )

        # ── Fields ─────────────────────────────────────────────────────────────
        fields = [
            # Score bar
            {
                "name":   f"Significance  ·  {tier_label}  {tier_emoji}",
                "value":  _score_bar(self.score),
                "inline": False,
            },
            # Three-dimension breakdown
            {"name": "Conviction",    "value": self._conviction_summary(),    "inline": True},
            {"name": "Materiality",   "value": self._materiality_summary(),   "inline": True},
            {"name": "Corroboration", "value": self._corroboration_summary(), "inline": True},
            # Transaction details
            {"name": "Shares", "value": f"{self.txn.get('shares', 0):,.0f}", "inline": True},
            {"name": "Price",  "value": f"${self.txn.get('price', 0):.2f}",  "inline": True},
            {"name": "Value",  "value": f"**{_fmt_usd(self.txn.get('value', 0))}**", "inline": True},
        ]

        # Repeat-buy campaign, if any — placed directly under the transaction so
        # this buy is immediately read in the context of the ones before it.
        accum_field = self._accumulation_field()
        if accum_field:
            fields.append(accum_field)

        cluster_field = self._cluster_field()
        if cluster_field:
            fields.append(cluster_field)

        prior_field = self._prior_flag_field()
        if prior_field:
            fields.append(prior_field)

        # Market context (squeeze + price action on one field)
        ctx_parts = []
        short = self.market.get("short_pct_float")
        dtc   = self.market.get("short_ratio")
        cap   = self.market.get("market_cap")

        if short:     ctx_parts.append(f"Short **{short:.0%}**")
        if dtc:       ctx_parts.append(f"DTC **{dtc:.1f}**")
        if self.borrow_rate:
            ctx_parts.append(f"Borrow **{self.borrow_rate:.1%}**")
        if self.squeeze_score is not None:
            ctx_parts.append(f"Squeeze **{self.squeeze_score}/100**")
        if cap:
            ctx_parts.append(f"Cap **{_fmt_cap(cap)}**")

        pa_lines, pa_notable = price_action_summary(self.market)

        ctx_lines = []
        if ctx_parts:
            ctx_lines.append("  ·  ".join(ctx_parts))
        if pa_lines:
            ctx_lines.append("  ·  ".join(pa_lines))

        if ctx_lines:
            fields.append({
                "name":   "Market Context" + (" ⚡" if pa_notable else ""),
                "value":  "\n".join(ctx_lines),
                "inline": False,
            })

        # Score breakdown (why)
        if self.sig_factors:
            fields.append({
                "name":   "Score Breakdown",
                "value":  "\n".join(f"• {f}" for f in self.sig_factors),
                "inline": False,
            })

        # ── Embed ──────────────────────────────────────────────────────────────
        embed = {
            "author":      {"name": self.company},
            "title":       title,
            "url":         self.filing.get("link", ""),
            "description": description,
            "fields":      fields,
            "footer":      {
                "text": (
                    f"Filed {self.filing.get('filed', '?')} · "
                    f"{self.filing.get('accession', '')}"
                )
            },
        }

        # ── Buttons ────────────────────────────────────────────────────────────
        btns = [
            ("📄 View Filing", self.filing.get("link", "")),
            ("📊 Finviz",      f"https://finviz.com/quote.ashx?t={self.ticker}"),
        ]
        if self.borrow_rate and self.borrow_rate >= 0.05:
            btns.append(("💸 iborrowdesk", f"https://iborrowdesk.com/report/{self.ticker}"))

        return embed, _buttons(*btns)

    def kind(self) -> str:
        """Which signal is carrying this alert — used for flag stats and gating."""
        if self.is_director_special:
            return "director"
        if self.is_cluster and self.cluster_buys:
            return "cluster"
        if self.is_accumulating():
            return "accumulation"
        return "discovery" if self.is_discovery else "insider_buy"

    def post(self) -> bool:
        """
        Post this alert and record the flag. Returns False if the guard held it.

        Gating, posting and recording are deliberately one operation. Splitting
        them — posting here and recording in the caller — is what let the two
        drift apart: the volume guard reads the recorded history, so a path that
        posted without recording was silently never rate-limited at all.
        """
        from data import performance
        from discord_bot import _gate, _post

        kind = self.kind()
        if not _gate(self.ticker, kind, self.score):
            return False

        embed, components = self.render()
        channel = "discovery" if self.is_discovery else "insider_buy"
        _post(channel, embed, components)

        self.was_first_flag = performance.note_alert(
            self.ticker, self.market.get("price"), self.score, kind,
            company=self.company,
        )
        return True


# ── Shared formatting helpers (used by both Alert and discord_bot) ─────────────

def _fmt_usd(value: float) -> str:
    if value >= 1_000_000:
        return f"${value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"${value / 1_000:.1f}K"
    return f"${value:.0f}"


def _fmt_cap(cap: float | None) -> str:
    if cap is None:
        return "N/A"
    if cap >= 1e12: return f"${cap/1e12:.1f}T"
    if cap >= 1e9:  return f"${cap/1e9:.1f}B"
    return f"${cap/1e6:.0f}M"


def _score_bar(score: int, total: int = 100) -> str:
    filled = round(score / total * 10)
    return f"`{'█' * filled}{'░' * (10 - filled)}`  **{score}/{total}**"


def _buttons(*links: tuple[str, str]) -> list[dict]:
    return [{
        "type": 1,
        "components": [
            {"type": 2, "style": 5, "label": label, "url": url}
            for label, url in links
            if url
        ],
    }]
