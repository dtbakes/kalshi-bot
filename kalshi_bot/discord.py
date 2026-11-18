"""Post sports picks to a Discord channel through a webhook, as easy-to-read cards.

A webhook is a private URL that lets this script post into one channel, with no bot
account. Treat the URL like a password: anyone who has it can post in that channel.
Put it in .env as DISCORD_WEBHOOK_URL (see README, "Discord alerts").
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone

import requests

from .sports import Edge, Slip, SportsPick, shared_legs

BOT_NAME = "Choppa"  # change with CHOPPA_NAME in .env
COLORS = {"header": 0x5865F2, "results": 0xF1C40F, "scoreboard": 0x34495E, "safe": 0x2ECC71, "safe combo": 0x1ABC9C,
          "best 2": 0x16A085, "bold": 0xE67E22, "crazy": 0x9B59B6, "ludicrous": 0xE91E63, "chalk": 0xECF0F1, "sharp": 0x3498DB, "none": 0x95A5A6, "open": 0x607D8B,
          "problem": 0xE74C3C, "lag": 0xF1C40F}
SLIP_ICONS = {"best 2": "✌️", "bold": "🟠", "chalk": "🖍️",
              "below the bar": "⚠️",  # the pooled scoreboard line for slips posted with a warning
              # Retired 2026-11-18, kept so older paper trades still show on the scoreboard.
              "safe combo": "🔷", "sharp": "🔵", "crazy": "🟣", "ludicrous": "🚀"}
RETIRED_TIERS = ("safe combo", "sharp", "crazy", "ludicrous")
_MAX_EMBEDS = 10  # Discord's limit per post
_MAX_DESC = 4000  # Discord allows 4096 characters per card
_MAX_TOTAL = 5500  # ...and 6000 characters of card text per post; leave some headroom
_PAUSE = 0.4  # seconds between posts, so a multi-post run stays in order and under the rate limit


class DiscordError(RuntimeError):
    pass


# --- keeping secrets out of anything that gets posted -------------------------

_SECRET_ENV = ("ODDS_API_KEY", "ANTHROPIC_API_KEY", "DISCORD_WEBHOOK_URL")
_SECRET_SHAPES = (
    (re.compile(r"https://discord(?:app)?\.com/api/webhooks/[^\s\"'<>)]+", re.IGNORECASE), "[webhook hidden]"),
    (re.compile(r"(api_?key=)[^&\s\"'<>)]+", re.IGNORECASE), r"\1[hidden]"),
    (re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}"), "[key hidden]"),
)


def scrub(text: str) -> str:
    """Blank out anything that is, or looks like, one of the secrets in .env, so an error
    message can never carry a key or the webhook link into Discord or a saved log."""
    for name in _SECRET_ENV:
        value = os.getenv(name, "").strip()
        if len(value) < 8:
            continue
        text = text.replace(value, "[hidden]")
        if name == "DISCORD_WEBHOOK_URL":
            token = value.rstrip("/").rsplit("/", 1)[-1]
            if len(token) >= 8:
                text = text.replace(token, "[hidden]")
    for pattern, replacement in _SECRET_SHAPES:
        text = pattern.sub(replacement, text)
    return text


def _scrubbed(item):
    if isinstance(item, str):
        return scrub(item)
    if isinstance(item, dict):
        return {k: _scrubbed(v) for k, v in item.items()}
    if isinstance(item, list):
        return [_scrubbed(v) for v in item]
    return item


# --- small formatters -----------------------------------------------------------

def _when(dt: datetime | None) -> str:
    """Discord shows <t:...> timestamps in each viewer's own time zone."""
    if not dt:
        return "time TBD"
    ts = int(dt.timestamp())
    return f"<t:{ts}:f> (<t:{ts}:R>)"


def _cents(edge: float) -> str:
    return f"{edge * 100:+.1f}¢"


def _money(x: float) -> str:
    return f"{'+' if x >= 0 else '-'}${abs(x):.2f}"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _time(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


# --- cards ------------------------------------------------------------------------

def pick_card(i: int, pick: SportsPick, bankroll: float) -> dict:
    e, s = pick.edge, pick.sizing
    fair = e.fair.source + ("" if e.fair.max_shift == 0 else f", line moved {e.fair.max_shift:g} pt")
    limit = (f"Still a pick up to **${pick.max_price:.2f}**" if pick.max_price > e.price + 0.001
             else "Only at this price or lower")
    lines = [
        f"**{e.matchup}** · {e.sm.league.name}",
        _when(e.starts),
        "",
        f"On Kalshi: buy **{e.kalshi_order}** @ **${e.price:.2f}**",
        f"{limit}; above that the edge is too thin",
        f"Fair chance **{e.win_prob:.1%}** ({fair})",
        f"Edge **{_cents(e.edge)}** per contract after fees",
        "",
        f"Stake **{s.contracts} contracts = ${s.cost:.2f}** ({s.cost / bankroll:.1%} of bankroll)",
        f"Win **+${s.profit_if_win:.2f}** · Lose **-${s.cost:.2f}** · Expected **+${s.expected_profit:.2f}**",
    ]
    if e.injury:
        lines += ["", e.injury]
        if e.injury_risk:
            where = "in this game" if e.sm.kind == "total" else "on your side"
            lines.append(f"⚠️ _Injury news {where}. The books may already have it priced in, "
                         "but check who's playing before you buy. Stake kept at the 1% cap._")
    if e.suspect:
        lines.append("⚠️ _Unusually big edge. Check the teams, the line and the start time on Kalshi "
                     "before trusting it; stake kept small._")
    if not pick.liquidity_known:
        lines.append("_Order book not checked: confirm the price on Kalshi._")
    return {"title": f"🟢 SAFE {i} · {e.bet}"[:256], "url": e.sm.market.url, "color": COLORS["safe"],
            "description": "\n".join(lines)[:_MAX_DESC]}


def lag_card(i: int, pick: SportsPick, lag, bankroll: float) -> dict:
    """A lag alert (kalshi_bot.lag.Lag): the SAFE-style card plus what moved and when."""
    card = pick_card(i, pick, bankroll)
    since = int(lag.since.timestamp())
    moved = [
        f"⚡ Sportsbooks moved **{lag.fair_then:.0%} → {pick.edge.win_prob:.0%}** since <t:{since}:t> "
        f"(<t:{since}:R>); Kalshi only **{lag.mark_then * 100:.0f}¢ → {lag.mark_now * 100:.0f}¢**.",
        "Usually news (an injury, a lineup change). These windows close fast: check the price on Kalshi now.",
        "",
    ]
    card["title"] = f"⚡ LAG {i} · {pick.edge.bet}"[:256]
    card["color"] = COLORS["lag"]
    card["description"] = ("\n".join(moved) + card["description"])[:_MAX_DESC]
    return card


def lag_message(found: list, bankroll: float, name: str = BOT_NAME, mention: str = "") -> dict:
    """The post for a lag check that found something: `found` is [(SportsPick, Lag)]."""
    text = f"⚡ {_plural(len(found), 'lag alert')}: Kalshi hasn't caught up with the sportsbooks"
    return {"username": name, "content": f"{mention} {text}" if mention else text,
            "embeds": [lag_card(i, p, g, bankroll) for i, (p, g) in enumerate(found, 1)]
            + [{"color": COLORS["none"], "description": (
                "Paper-traded as LAG and scored on the scoreboard. "
                "Research only, not financial advice. Prices move: re-check Kalshi before trading.")}]}


def _leg(e: Edge, filler: bool = False, weak: bool = False) -> str:
    return (f"• **{e.bet}**" + (" · 🔻 weak" if weak else " · ⚪ filler" if filler else "") + f"\n  {e.sm.league.name} · {e.matchup}\n"
            f"  On Kalshi: buy **{e.kalshi_order}** @ ${e.price:.2f}\n"
            f"  fair {e.win_prob:.0%} · edge {_cents(e.edge)}"
            + (f" · line nudged {e.fair.max_shift:g} pt" if e.fair.max_shift else "")
            + (f" · {e.fair.sharp_label}" if e.fair.sharp else "")
            + "".join(f"\n  {line}" for line in e.injury.splitlines()))


def slip_card(tier: str, slip: Slip, stake: float) -> dict:
    blurb = {
        "best 2": ("The two strongest legs today, from different games (SAFE picks first). "
                   "Small edges, so still fun money."),
        "bold": "Just for fun, a long shot. No leg is priced worse than fair.",
        "chalk": ("The day's biggest favorites, one game winner per game, stacked. **No edge claimed:** this is "
                  "favorites-stacking, paper-traded on its own scoreboard line to see if the style pays. "
                  "Legs priced worse than fair are marked 🔻."),
    }[tier]
    if slip.below_bar:
        n, real = len(slip.legs), slip.real_legs
        why = [f"only {real} of {n} legs {'has' if real == 1 else 'have'} a real edge"]
        if slip.filler:
            why.append(f"{_plural(len(slip.filler), '⚪ filler leg')} at about fair")
        if slip.weak:
            why.append(f"{_plural(len(slip.weak), '🔻 weak leg')} priced worse than fair")
        blurb = {"bold": "Just for fun, a long shot."}.get(tier, blurb)
        blurb = (f"⚠️ **Below the bar today:** {', '.join(why)}. Choppa wouldn't take this one. It's shown "
                 f"for fun only and scored on its own scoreboard line, apart from the main record.\n{blurb}")
    elif slip.filler:
        blurb += (f"\n**{slip.real_legs} of {len(slip.legs)} legs have a real edge.** The ⚪ filler legs are "
                  "priced at about fair: they complete the slip but add no edge.")
    first = slip.first_start
    lines = [blurb, ""] + [_leg(e, e.sm.market.ticker in slip.filler, e.sm.market.ticker in slip.weak) for e in slip.legs] + [
        "",
        f"Hits **{slip.win_prob:.1%}** (about 1 in {slip.fair_payout:.0f})",
        f"Fair payout **{slip.fair_payout:.1f}x** · ${stake:.2f} should return about ${stake * slip.fair_payout:.2f}",
        f"The legs multiplied at Kalshi's prices would pay {1 / slip.price:.1f}x.",
        f"Compare with Kalshi's combo quote: below {slip.fair_payout:.1f}x means you're paying extra.",
    ] + ([f"First game starts <t:{int(first.timestamp())}:R>"] if first else [])
    title = f"{SLIP_ICONS[tier]} {tier.upper()} · {len(slip.legs)} legs" + (" · ⚠️ below the bar" if slip.below_bar else "")
    return {"title": title, "color": COLORS["none"] if slip.below_bar else COLORS[tier],
            "description": "\n".join(lines)[:_MAX_DESC]}


def skipped_card(skipped: list[tuple[str, list[Edge], int]], slip_min_edge: float,
                 slip_min_real: int = 2, slip_weak_edge: float | None = None) -> dict | None:
    """Slips that sat out this run, with the real legs each one found, so a quiet day still
    shows what was close. With `slip_weak_edge` set, slips that only miss the quality bar
    are posted with a warning instead, so these are the ones short of games altogether."""
    if not skipped:
        return None
    if slip_weak_edge is None:
        lines = [f"A slip needs a full set of legs priced at fair or better, and at least {slip_min_real} of them "
                 f"beating the sportsbooks' fair price by {_cents(slip_min_edge)} or more after fees (nudged lines "
                 "need more). These didn't get there, so they sat out instead of being filled with coin flips.", ""]
    else:
        lines = [f"Not enough games today had a leg within {abs(slip_weak_edge) * 100:.0f}¢ of the sportsbooks' fair "
                 "price, or none of the legs beat fair. A slip with no real leg is only paying Kalshi's combo "
                 "markup, so these sat out.", ""]
    for tier, legs, need in skipped:
        found = _plural(len(legs), "favorite") + " found" if tier == "chalk" else _plural(len(legs), "real leg")
        lines.append(f"{SLIP_ICONS[tier]} **{tier.upper()}** · {found}, needs {need} legs in all")
    best: dict[str, Edge] = {}
    for tier, legs, _ in skipped:
        if tier == "chalk":
            continue  # favorites, not edge legs
        for e in legs:
            best.setdefault(e.sm.market.ticker, e)
    if best:
        lines += ["", "Real legs found:"] + [_leg(e) for e in list(best.values())[:6]]
    return {"title": "⏸️ Slips sitting out", "color": COLORS["none"], "description": "\n".join(lines)[:_MAX_DESC]}


def results_card(settled: list[dict]) -> dict | None:
    """Choppa's paper trades that just finished: a check or a cross for each (a white
    circle for one Kalshi settled with no winner, like a cancelled game)."""
    if not settled:
        return None

    def icon(s: dict) -> str:
        return "⚪" if s.get("void") else "✅" if s["won"] else "❌"

    lines = [f"{icon(s)} **{s['label']}** · {s['text']} · {_money(s['pnl'])}" for s in settled[:15]]
    if len(settled) > 15:
        lines.append(f"...and {len(settled) - 15} more")
    net = sum(s["pnl"] for s in settled)
    void = sum(bool(s.get("void")) for s in settled)
    wins = sum(bool(s["won"]) for s in settled)
    tally = f"{wins} won, {len(settled) - wins - void} lost" + (f", {void} void (no winner, stake back)" if void else "")
    lines += ["", f"{tally} · net **{_money(net)}** (paper money)"]
    return {"title": "🧾 Paper trades that just settled", "color": COLORS["results"],
            "description": "\n".join(lines)[:_MAX_DESC]}


def open_card(open_trades: dict | None, bankroll: float = 0, now: datetime | None = None) -> dict | None:
    """Paper trades still waiting on a result (tracker.open_trades), soonest game first,
    with what Kalshi and the sportsbooks said at this run."""
    safe = list((open_trades or {}).get("safe") or [])
    slips = (open_trades or {}).get("slips") or {}
    if not safe and not slips:
        return None
    now = now or datetime.now(timezone.utc)
    far = datetime.max.replace(tzinfo=timezone.utc)
    safe.sort(key=lambda r: _time(r.get("starts")) or far)
    lines = []
    for r in safe[:8]:
        price, cost = _num(r.get("price")) or 0, _num(r.get("cost")) or 0
        tag = "⚡ " if r.get("tier") == "lag" else ""
        line = f"• {tag}**{r.get('bet', r.get('ticker', '?'))}** · {r.get('side', '')} @ ${price:.2f} · ${cost:.2f} at risk"
        starts = _time(r.get("starts"))
        detail = []
        if starts and starts > now:
            detail.append(f"starts <t:{int(starts.timestamp())}:R>")
            mark, fair = _num(r.get("last_mark")), _num(r.get("last_fair"))
            if mark is not None:
                detail.append(f"Kalshi now ${mark:.2f}")
            if fair is not None:
                detail.append(f"books' fair {fair:.0%}")
        elif starts:
            detail.append("in play or waiting on the result")
        lines.append(line + ("\n  " + " · ".join(detail) if detail else ""))
    if len(safe) > 8:
        lines.append(f"...and {len(safe) - 8} more picks")
    total = []
    lags = sum(r.get("tier") == "lag" for r in safe)
    if len(safe) - lags:
        total.append(_plural(len(safe) - lags, "SAFE pick"))
    if lags:
        total.append(_plural(lags, "LAG pick"))
    if slips:
        total.append("slips: " + ", ".join(f"{tier.upper()} {n}" for tier, n in slips.items()))
    at_risk = (open_trades or {}).get("at_risk") or 0
    share = f" ({at_risk / bankroll:.1%} of bankroll)" if bankroll else ""
    lines += ["", f"**${at_risk:.2f}** at risk{share} · " + " · ".join(total)]
    return {"title": "📂 Open paper trades", "color": COLORS["open"], "description": "\n".join(lines)[:_MAX_DESC]}


def _record(groups: dict) -> str:
    return " · ".join(f"{name} {g['wins']}-{g['settled'] - g['wins']} ({_money(g['pnl'])})"
                      for name, g in groups.items())


def _counts(t: dict) -> str:
    still_open = t.get("open", t["logged"] - t["settled"])
    return f"{t['settled']} settled, {still_open} open" + (f", {t['void']} void" if t.get("void") else "")


def scoreboard_card(summary: dict, bankroll: float = 0) -> dict | None:
    """Running totals for every tier, from tracker.summary()."""
    if not summary:
        return None
    lines = []
    overall = summary.get("overall")
    if overall:
        line = f"💰 **Overall** · paper P/L **{_money(overall['pnl'])}**"
        if bankroll:
            line += f" · bankroll would be ${bankroll + overall['pnl']:,.2f}"
        if overall.get("at_risk"):
            line += f" · ${overall['at_risk']:.2f} at risk now"
        lines.append(line)
    safe = summary.get("safe")
    if safe:
        line = f"🟢 **SAFE** · {_counts(safe)}"
        if safe["settled"]:
            roi = safe["pnl"] / safe["staked"] if safe["staked"] else 0
            line += (f"\nWon {safe['wins']} (books expected {safe['expected_wins']:.1f}) · "
                     f"P/L **{_money(safe['pnl'])}** ({roi:+.1%}) · expected {_money(safe['expected_pnl'])}")
        if safe["settled"] >= 4:
            if len(safe.get("by_league") or {}) > 1:
                line += f"\nBy league (won-lost): {_record(safe['by_league'])}"
            if len(safe.get("by_type") or {}) > 1:
                line += f"\nBy bet type: {_record(safe['by_type'])}"
        lines.append(line)
        check = safe.get("line_check")
        if check:
            line = (f"📈 **Line check** · {_plural(check['n'], 'SAFE pick')} looked at again later\n"
                    f"Edge when picked {_cents(check['edge_then'])}, at the last look {_cents(check['edge_later'])}")
            if check.get("marked"):
                line += (f"\nKalshi's price moved our way on {check['moved_our_way']} of {check['marked']} "
                         f"(average {_cents(check['avg_move'])})")
            lines.append(line)
    lag = summary.get("lag")
    if lag:
        line = f"⚡ **LAG** · {_counts(lag)}"
        if lag["settled"]:
            line += (f"\nWon {lag['wins']} (books expected {lag['expected_wins']:.1f}) · "
                     f"P/L **{_money(lag['pnl'])}** · expected {_money(lag['expected_pnl'])}")
        check = lag.get("line_check")
        if check and check.get("marked"):
            line += (f"\nKalshi caught up (moved our way) on {check['moved_our_way']} of {check['marked']}, "
                     f"average {_cents(check['avg_move'])}")
        lines.append(line)
    legs = summary.get("legs")
    if legs and legs["settled"]:
        line = (f"🧩 **Slip legs, one by one** · {_counts(legs)}\n"
                f"Hit {legs['wins']} (fair odds expected {legs['expected_wins']:.1f})")
        kinds = [f"{k} {g['wins']}-{g['settled'] - g['wins']}" for k, g in legs["by_type"].items()]
        if len(kinds) > 1:
            line += "\nBy leg type (won-lost): " + " · ".join(kinds)
        check = legs.get("line_check")
        if check and check.get("marked"):
            line += (f"\nKalshi's price moved our way on {check['moved_our_way']} of {check['marked']} "
                     f"(average {_cents(check['avg_move'])})")
        lines.append(line)
    for tier, icon in SLIP_ICONS.items():
        t = summary.get(tier)
        if t:
            line = f"{icon} **{tier.upper()}**" + (" (retired)" if tier in RETIRED_TIERS else "") + f" · {_counts(t)}"
            if tier == "below the bar":
                line += "\nSlips posted with a warning. Tracked for curiosity, not counted in the overall P/L."
            if t["settled"]:
                line += f"\nHit {t['wins']} (fair odds expected {t['expected_wins']:.1f}) · P/L **{_money(t['pnl'])}**"
            lines.append(line)
    general = summary.get("general")
    if general and general["settled"]:
        lines.append(f"📰 **NEWS PICKS** (general mode) · won {general['wins']} of {general['settled']} · "
                     f"P/L **{_money(general['pnl'])}**")
    if not lines:
        return None
    settled = (safe or {}).get("settled", 0)
    note = ("Still noise: wait for about 50 settled SAFE picks." if settled < 50
            else "Enough SAFE picks to start trusting the numbers.")
    return {"title": "📊 Scoreboard", "color": COLORS["scoreboard"], "description": "\n\n".join(lines)[:_MAX_DESC],
            "footer": {"text": f"{note} ({settled} so far)"}}


def problem_card(problems: list[str] | None) -> dict | None:
    """Things that went wrong this run, so a quiet post isn't mistaken for a quiet day."""
    if not problems:
        return None
    lines = [f"• {p}" for p in problems[:12]]
    if len(problems) > 12:
        lines.append(f"...and {len(problems) - 12} more (see output/runs/latest.txt)")
    return {"title": "⚠️ Heads up", "color": COLORS["problem"], "description": "\n".join(lines)[:_MAX_DESC]}


def crash_message(error: str, name: str = BOT_NAME) -> dict:
    """What to post when a run dies partway: enough for a screenshot to explain it."""
    return {"username": name, "content": f"⚠️ {name} hit an error and didn't finish this run.",
            "embeds": [{"title": f"⚠️ {name} hit an error", "color": COLORS["problem"],
                        "description": (f"```\n{error[:1500]}\n```\n"
                                        "Nothing is lost: saved paper trades are untouched and the next run "
                                        "starts fresh. If it keeps happening, send Claude a screenshot of this.")}]}


def scoreboard_message(summary: dict, settled: list[dict], name: str = BOT_NAME,
                       open_trades: dict | None = None, bankroll: float = 0) -> dict:
    embeds = [c for c in (results_card(settled), open_card(open_trades, bankroll),
                          scoreboard_card(summary, bankroll)) if c]
    if not embeds:
        embeds = [{"title": "📊 Scoreboard", "color": COLORS["none"], "description": "No paper trades logged yet."}]
    return {"username": name, "embeds": embeds}


def _headline(picks: list, slips: list, settled: list, problems: list, sample: bool, mention: str) -> str:
    """The plain line above the cards. It's what a phone notification shows, so it says
    at a glance whether the post is worth opening."""
    parts = [f"🟢 {_plural(len(picks), 'new SAFE pick')}" if picks else "No new SAFE picks"]
    if slips:
        parts.append(_plural(len(slips), "slip"))
    if settled:
        parts.append(f"{_plural(len(settled), 'result')} in")
    if problems:
        parts.append("⚠️ see the heads-up card")
    text = " · ".join(parts) + (" (sample data)" if sample else "")
    return f"{mention} {text}" if mention and picks and not sample else text


def build_message(*, picks: list[SportsPick], slips: list[tuple[str, Slip, float]], bankroll: float,
                  compared: int, min_edge: float, sample: bool = False, now: datetime | None = None,
                  settled: list[dict] | None = None, summary: dict | None = None,
                  name: str = BOT_NAME, note: str = "", open_trades: dict | None = None,
                  problems: list[str] | None = None, credits: int | None = None,
                  mention: str = "", skipped: list | None = None,
                  slip_min_edge: float = 0.005, slip_min_real: int = 2,
                  slip_weak_edge: float | None = None) -> dict:
    """The webhook payload: a headline, a header card, any problems, one card per new SAFE
    pick, the slips, then (when given) open paper trades, trades that just settled and the
    scoreboard. It can hold more than one post's worth; `send` splits it up."""
    now = now or datetime.now()
    settled, problems = settled or [], problems or []
    extra = ([f"📝 {note}"] if note else []) + (
        [f"🎟️ {credits} sportsbook-odds credits left this month"] if credits is not None else [])
    extra += [f"🔗 **{e.bet.split(' (')[0]}** is in {count} of the {len(slips)} slips. If it misses, they all miss, "
              "so they aren't separate bets." for e, count in shared_legs([slip for _, slip, _ in slips])[:2]]
    header = {
        "title": f"🏀🏈 {name}'s picks" + ("  (SAMPLE DATA, prices made up)" if sample else ""),
        "color": COLORS["header"],
        "description": "\n".join([
            f"{now:%a %b %d, %-I:%M %p} · bankroll ${bankroll:,.0f}",
            f"Compared **{compared}** Kalshi markets with sportsbook prices.",
            f"**{len(picks)}** new SAFE pick{'s' if len(picks) != 1 else ''}, {_plural(len(slips), 'slip')}.",
            *extra]),
        "footer": {"text": "Research only, not financial advice. Prices move: re-check Kalshi before trading."},
    }
    embeds = [header]
    trouble = problem_card(problems)
    if trouble:
        embeds.append(trouble)
    if not picks and not (problems and not compared):
        held = len((open_trades or {}).get("safe") or [])
        why = (f"No Kalshi price beats the sportsbooks by {_cents(min_edge)} or more after fees. "
               "That's normal: Kalshi usually tracks the books closely.")
        if held:
            embeds.append({"title": "No new SAFE picks right now", "color": COLORS["none"],
                           "description": f"{why}\n{_plural(held, 'earlier pick')} still open (see Open paper trades)."})
        else:
            embeds.append({"title": "No SAFE picks right now", "color": COLORS["none"], "description": why})
    embeds += [pick_card(i, p, bankroll) for i, p in enumerate(picks, 1)]
    embeds += [slip_card(tier, slip, stake) for tier, slip, stake in slips]
    embeds += [c for c in (skipped_card(skipped or [], slip_min_edge, slip_min_real, slip_weak_edge),) if c]
    embeds += [c for c in (open_card(open_trades, bankroll), results_card(settled),
                           scoreboard_card(summary or {}, 0 if sample else bankroll)) if c]
    return {"username": name, "content": _headline(picks, slips, settled, problems, sample, mention),
            "embeds": embeds}


# --- sending --------------------------------------------------------------------------

def _size(embed: dict) -> int:
    """Characters Discord counts toward its per-post limit (emoji can count double)."""
    parts = [embed.get("title", ""), embed.get("description", ""),
             (embed.get("footer") or {}).get("text", ""), (embed.get("author") or {}).get("name", "")]
    parts += [f.get("name", "") + f.get("value", "") for f in embed.get("fields", [])]
    return sum(len(part.encode("utf-16-le")) // 2 for part in parts)


def split_message(message: dict) -> list[dict]:
    """Discord takes at most 10 cards and 6,000 characters of card text in one post, so a
    busy run goes out as two or three posts, in order, with nothing dropped."""
    batches: list[list[dict]] = [[]]
    used = 0
    for embed in message.get("embeds") or []:
        size = _size(embed)
        if batches[-1] and (len(batches[-1]) >= _MAX_EMBEDS or used + size > _MAX_TOTAL):
            batches.append([])
            used = 0
        batches[-1].append(embed)
        used += size
    base = {k: v for k, v in message.items() if k not in ("embeds", "content")}
    posts = [{**base, "embeds": batch} for batch in batches]
    if message.get("content"):
        posts[0]["content"] = message["content"][:2000]
    return posts


def _retry_after(resp) -> float:
    """Seconds Discord asked us to wait after a "slow down" (HTTP 429) reply."""
    wait = None
    try:
        wait = float(resp.json().get("retry_after"))
    except Exception:
        try:
            wait = float((getattr(resp, "headers", None) or {}).get("Retry-After"))
        except (TypeError, ValueError):
            wait = None
    if wait is None:
        return 1.0
    if wait > 60:  # older Discord API versions answer in milliseconds
        wait /= 1000
    return min(max(wait, 0.2), 10.0)


def _post(webhook_url: str, payload: dict, timeout: int) -> None:
    for attempt in range(4):
        try:
            resp = requests.post(webhook_url, json=payload, timeout=timeout)
        except requests.RequestException as e:
            raise DiscordError(f"couldn't reach Discord ({type(e).__name__})") from None
        if resp.status_code != 429 or attempt == 3:
            break
        time.sleep(_retry_after(resp))
    if resp.status_code in (401, 403, 404):
        raise DiscordError("Discord rejected the webhook. It may have been deleted; make a new one "
                           "and update DISCORD_WEBHOOK_URL in .env.")
    if resp.status_code == 429:
        raise DiscordError("Discord is rate limiting this webhook; the next run will post normally.")
    if resp.status_code >= 400:
        raise DiscordError(f"Discord returned HTTP {resp.status_code}: {scrub(str(resp.text)[:200])}")


def _require_webhook(webhook_url: str) -> None:
    if not webhook_url.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
        raise DiscordError("DISCORD_WEBHOOK_URL doesn't look like a Discord webhook link. "
                           "It should start with https://discord.com/api/webhooks/")


def check_webhook(webhook_url: str, timeout: int = 15) -> str:
    """Ask Discord whether the webhook still exists, without posting anything.
    Returns the webhook's name. Raises DiscordError (never containing the URL) if not."""
    _require_webhook(webhook_url)
    try:
        resp = requests.get(webhook_url, timeout=timeout)
    except requests.RequestException as e:
        raise DiscordError(f"couldn't reach Discord ({type(e).__name__})") from None
    if resp.status_code in (401, 403, 404):
        raise DiscordError("Discord rejected the webhook. It may have been deleted; make a new one "
                           "and update DISCORD_WEBHOOK_URL in .env.")
    if resp.status_code >= 400:
        raise DiscordError(f"Discord returned HTTP {resp.status_code}")
    try:
        return str(resp.json().get("name") or "")
    except (ValueError, AttributeError):
        return ""


def send(webhook_url: str, message: dict, timeout: int = 15) -> int:
    """Post the message, as several posts when it's too big for one. Returns how many
    posts went out. Errors never include the webhook URL (it's a secret), and anything
    that looks like a key is blanked out of the text before it's sent."""
    _require_webhook(webhook_url)
    posts = split_message(_scrubbed(message))
    for i, post in enumerate(posts):
        if i:
            time.sleep(_PAUSE)
        _post(webhook_url, post, timeout)
    return len(posts)
