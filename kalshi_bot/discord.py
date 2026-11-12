"""Post sports picks to a Discord channel through a webhook, as easy-to-read cards.

A webhook is a private URL that lets this script post into one channel, with no bot
account. Treat the URL like a password: anyone who has it can post in that channel.
Put it in .env as DISCORD_WEBHOOK_URL (see README, "Discord alerts").
"""

from __future__ import annotations

from datetime import datetime

import requests

from .sports import Edge, Slip, SportsPick

BOT_NAME = "Choppa"  # change with CHOPPA_NAME in .env
COLORS = {"header": 0x5865F2, "results": 0xF1C40F, "scoreboard": 0x34495E, "safe": 0x2ECC71, "safe combo": 0x1ABC9C, "bold": 0xE67E22,
          "crazy": 0x9B59B6, "sharp": 0x3498DB, "none": 0x95A5A6}
_MAX_EMBEDS = 10  # Discord's limit per message
_MAX_DESC = 4000  # Discord allows 4096 characters per card


class DiscordError(RuntimeError):
    pass


def _when(dt: datetime | None) -> str:
    """Discord shows <t:...> timestamps in each viewer's own time zone."""
    if not dt:
        return "time TBD"
    ts = int(dt.timestamp())
    return f"<t:{ts}:f> (<t:{ts}:R>)"


def _cents(edge: float) -> str:
    return f"{edge * 100:+.1f}¢"


def pick_card(i: int, pick: SportsPick, bankroll: float) -> dict:
    e, s = pick.edge, pick.sizing
    fair = f"{e.fair.books} books" + ("" if e.fair.max_shift == 0 else f", line moved {e.fair.max_shift:g} pt")
    lines = [
        f"**{e.matchup}** · {e.sm.league.name}",
        _when(e.starts),
        "",
        f"Buy **{e.side} @ ${e.price:.2f}** on Kalshi",
        f"Fair chance **{e.win_prob:.1%}** ({fair})",
        f"Edge **{_cents(e.edge)}** per contract after fees",
        "",
        f"Stake **{s.contracts} contracts = ${s.cost:.2f}** ({s.cost / bankroll:.1%} of bankroll)",
        f"Win **+${s.profit_if_win:.2f}** · Lose **-${s.cost:.2f}** · Expected **+${s.expected_profit:.2f}**",
    ]
    if not pick.liquidity_known:
        lines.append("_Order book not checked: confirm the price on Kalshi._")
    return {"title": f"🟢 SAFE {i} · {e.bet}", "url": e.sm.market.url, "color": COLORS["safe"],
            "description": "\n".join(lines)[:_MAX_DESC]}


def _leg(e: Edge) -> str:
    return (f"• **{e.bet}**\n  {e.sm.league.name} · {e.matchup}\n"
            f"  Kalshi {e.side} ${e.price:.2f} · fair {e.win_prob:.0%} · edge {_cents(e.edge)}"
            + (f" · line nudged {e.fair.max_shift:g} pt" if e.fair.max_shift else ""))


def slip_card(tier: str, slip: Slip, stake: float) -> dict:
    icon, blurb = {
        "safe combo": ("🔷", "SAFE picks stacked. Only take it if Kalshi's combo pays at least the fair payout."),
        "sharp": ("🔵", "Like BOLD, but only legs where the sportsbooks' line is exactly Kalshi's line. "
                        "No line nudging, so these fair prices are the most reliable."),
        "bold": ("🟠", "Just for fun, a long shot. Every leg is priced close to fair."),
        "crazy": ("🟣", "Every leg near fair, but it almost never hits. Lottery-ticket money."),
    }[tier]
    lines = [blurb, ""] + [_leg(e) for e in slip.legs] + [
        "",
        f"Hits **{slip.win_prob:.1%}** (about 1 in {slip.fair_payout:.0f})",
        f"Fair payout **{slip.fair_payout:.1f}x** · ${stake:.2f} should return about ${stake * slip.fair_payout:.2f}",
        f"Compare with Kalshi's combo quote: below {slip.fair_payout:.1f}x means you're paying extra.",
    ]
    return {"title": f"{icon} {tier.upper()} · {len(slip.legs)} legs", "color": COLORS[tier],
            "description": "\n".join(lines)[:_MAX_DESC]}


def results_card(settled: list[dict]) -> dict | None:
    """Choppa's paper trades that just finished: a check or a cross for each."""
    if not settled:
        return None
    lines = [f"{'✅' if s['won'] else '❌'} **{s['label']}** · {s['text']} · "
             f"{'+' if s['pnl'] >= 0 else '-'}${abs(s['pnl']):.2f}" for s in settled[:15]]
    if len(settled) > 15:
        lines.append(f"...and {len(settled) - 15} more")
    net = sum(s["pnl"] for s in settled)
    wins = sum(s["won"] for s in settled)
    lines += ["", f"{wins} won, {len(settled) - wins} lost · net **{'+' if net >= 0 else '-'}${abs(net):.2f}** (paper money)"]
    return {"title": "🧾 Paper trades that just settled", "color": COLORS["results"],
            "description": "\n".join(lines)[:_MAX_DESC]}


def _money(x: float) -> str:
    return f"{'+' if x >= 0 else '-'}${abs(x):.2f}"


def scoreboard_card(summary: dict) -> dict | None:
    """Running totals for every tier, from tracker.summary()."""
    if not summary:
        return None
    lines = []
    safe = summary.get("safe")
    if safe:
        line = f"🟢 **SAFE** · {safe['settled']} settled, {safe['logged'] - safe['settled']} open"
        if safe["settled"]:
            roi = safe["pnl"] / safe["staked"] if safe["staked"] else 0
            line += (f"\nWon {safe['wins']} (books expected {safe['expected_wins']:.1f}) · "
                     f"P/L **{_money(safe['pnl'])}** ({roi:+.1%}) · expected {_money(safe['expected_pnl'])}")
        lines.append(line)
    for tier, icon in (("safe combo", "🔷"), ("sharp", "🔵"), ("bold", "🟠"), ("crazy", "🟣")):
        t = summary.get(tier)
        if t:
            line = f"{icon} **{tier.upper()}** · {t['settled']} settled, {t['logged'] - t['settled']} open"
            if t["settled"]:
                line += f"\nHit {t['wins']} (fair odds expected {t['expected_wins']:.1f}) · P/L **{_money(t['pnl'])}**"
            lines.append(line)
    general = summary.get("general")
    if general and general["settled"]:
        lines.append(f"📰 **NEWS PICKS** (general mode) · won {general['wins']} of {general['settled']} · "
                     f"P/L **{_money(general['pnl'])}**")
    settled = (safe or {}).get("settled", 0)
    note = ("Still noise: wait for about 50 settled SAFE picks." if settled < 50
            else "Enough SAFE picks to start trusting the numbers.")
    return {"title": "📊 Scoreboard", "color": COLORS["scoreboard"], "description": "\n\n".join(lines)[:_MAX_DESC],
            "footer": {"text": f"{note} ({settled} so far)"}}


def scoreboard_message(summary: dict, settled: list[dict], name: str = BOT_NAME) -> dict:
    embeds = [c for c in (results_card(settled), scoreboard_card(summary)) if c]
    if not embeds:
        embeds = [{"title": "📊 Scoreboard", "color": COLORS["none"], "description": "No paper trades logged yet."}]
    return {"username": name, "embeds": embeds}


def build_message(*, picks: list[SportsPick], slips: list[tuple[str, Slip, float]], bankroll: float,
                  compared: int, min_edge: float, sample: bool = False, now: datetime | None = None,
                  settled: list[dict] | None = None, summary: dict | None = None,
                  name: str = BOT_NAME, note: str = "") -> dict:
    """The webhook payload: a header card, one card per SAFE pick, the slips, then
    (when given) paper trades that just settled and the scoreboard."""
    now = now or datetime.now()
    header = {
        "title": f"🏀🏈 {name}'s picks" + ("  (SAMPLE DATA, prices made up)" if sample else ""),
        "color": COLORS["header"],
        "description": (f"{now:%a %b %d, %-I:%M %p} · bankroll ${bankroll:,.0f}\n"
                        f"Compared **{compared}** Kalshi markets with sportsbook prices.\n"
                        f"**{len(picks)}** SAFE pick{'s' if len(picks) != 1 else ''}, "
                        f"{len(slips)} slip{'s' if len(slips) != 1 else ''}."
                        + (f"\n📝 {note}" if note else "")),
        "footer": {"text": "Research only, not financial advice. Prices move: re-check Kalshi before trading."},
    }
    embeds = [header]
    if not picks:
        embeds.append({"title": "No SAFE picks right now", "color": COLORS["none"],
                       "description": f"No Kalshi price beats the sportsbooks by {_cents(min_edge)} or more "
                                      "after fees. That's normal: Kalshi usually tracks the books closely."})
    embeds += [pick_card(i, p, bankroll) for i, p in enumerate(picks, 1)]
    embeds += [slip_card(tier, slip, stake) for tier, slip, stake in slips]
    tail = [c for c in (results_card(settled or []), scoreboard_card(summary or {})) if c]
    room = _MAX_EMBEDS - len(tail)
    if len(embeds) > room:
        embeds = embeds[:room - 1] + [{"title": "More in output/runs/latest.txt",
                                       "color": COLORS["none"], "description": "Discord fits 10 cards per post."}]
    return {"username": name, "embeds": embeds + tail}


def send(webhook_url: str, message: dict, timeout: int = 15) -> None:
    """Post the message. Errors never include the webhook URL (it's a secret)."""
    if not webhook_url.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
        raise DiscordError("DISCORD_WEBHOOK_URL doesn't look like a Discord webhook link. "
                           "It should start with https://discord.com/api/webhooks/")
    try:
        resp = requests.post(webhook_url, json=message, timeout=timeout)
    except requests.RequestException as e:
        raise DiscordError(f"couldn't reach Discord ({type(e).__name__})") from None
    if resp.status_code in (401, 403, 404):
        raise DiscordError("Discord rejected the webhook. It may have been deleted; make a new one "
                           "and update DISCORD_WEBHOOK_URL in .env.")
    if resp.status_code >= 400:
        raise DiscordError(f"Discord returned HTTP {resp.status_code}: {resp.text[:200]}")
