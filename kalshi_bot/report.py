"""The weekly report card: which sport, bet type and tier are winning on paper.

Posted to Discord every Sunday morning (and `python main.py --report` any time), so
tuning comes from results instead of gut feel. Built from the paper-trade files in
output/; it reads nothing from the internet itself.

Wins and losses alone are noisy for a long time. Each group is also compared with what
the sportsbooks' fair prices expected (expected P/L), and the line check says whether
Kalshi's price moved our way after the pick, which shows a real edge much sooner.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import discord, tracker

WEEK = timedelta(days=7)
ENOUGH = 20  # settled picks in a group before its record means much
TUNE_AT = 50  # settled SAFE + LAG picks before tuning on results at all
SPORTS_LABELS = {"safe": "SAFE", "lag": "LAG"}
TYPE_LABELS = {"winner": "winners", "spread": "spreads", "total": "totals"}


def _when(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None
    if dt and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _settled_time(row: dict) -> datetime | None:
    """When the row settled. Older rows have no settled_at: use the game's start (sports
    picks) or the time it was logged (slips), which is close enough for a weekly report."""
    return _when(row.get("settled_at")) or _when(row.get("starts")) or _when(row.get("logged_at"))


def _new_group() -> dict:
    return {"settled": 0, "wins": 0, "void": 0, "pnl": 0.0, "staked": 0.0,
            "expected_wins": 0.0, "expected_pnl": 0.0}


def _add(g: dict, row: dict, *, stake_key: str, slip: bool = False) -> None:
    if row["result"] == "void":
        g["void"] += 1
        return
    fair = float(row["fair_prob"])
    stake = float(row[stake_key])
    g["settled"] += 1
    g["wins"] += row["result"] == "won"
    g["pnl"] += float(row["pnl"])
    g["staked"] += stake
    g["expected_wins"] += fair
    if slip:  # pays stake/price if it hits
        g["expected_pnl"] += fair * stake / float(row["price"]) - stake
    else:
        g["expected_pnl"] += fair * int(row["contracts"]) - stake


def _grouped(rows: list[dict], key) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in rows:
        _add(out.setdefault(key(r), _new_group()), r, stake_key="cost")
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["settled"]))


def build(out_dir: Path, now: datetime | None = None) -> dict:
    """Report numbers. "week" and "all" each hold by_tier, by_league, by_type and by_combo
    ({"NBA spreads": group}), plus "slips" by tier; groups have settled/wins/void/pnl/
    staked/expected_wins/expected_pnl. Also "line_check" (all time), "since", "now"."""
    now = now or datetime.now(timezone.utc)
    since = now - WEEK
    sports_rows = [r for r in tracker._read(out_dir / "sports_trades.csv") if r.get("result")]
    slip_rows = [r for r in tracker._read(out_dir / "bold_slips.csv") if r.get("result")]

    def recent(r: dict) -> bool:
        t = _settled_time(r)
        return bool(t) and since < t <= now

    def section(rows: list[dict], slips: list[dict]) -> dict:
        slip_groups: dict[str, dict] = {}
        for r in slips:
            _add(slip_groups.setdefault(tracker._tier(r), _new_group()), r, stake_key="stake", slip=True)
        return {
            "by_tier": _grouped(rows, lambda r: SPORTS_LABELS[tracker.sports_tier(r)]),
            "by_league": _grouped(rows, lambda r: r.get("league") or "?"),
            "by_type": _grouped(rows, lambda r: TYPE_LABELS.get(r.get("bet_type"), r.get("bet_type") or "?")),
            "by_combo": _grouped(rows, lambda r: f"{r.get('league') or '?'} "
                                                 f"{TYPE_LABELS.get(r.get('bet_type'), r.get('bet_type') or '?')}"),
            "slips": {t: slip_groups[t] for t in tracker.SLIP_TIERS if t in slip_groups},
        }

    summary = tracker.summary(out_dir)
    return {
        "now": now, "since": since,
        "week": section([r for r in sports_rows if recent(r)], [r for r in slip_rows if recent(r)]),
        "all": section(sports_rows, slip_rows),
        "line_check": {t: summary[t]["line_check"] for t in tracker.SPORTS_TIERS
                       if t in summary and summary[t].get("line_check")},
        "open_at_risk": (summary.get("overall") or {}).get("at_risk", 0.0),
    }


# --- words -----------------------------------------------------------------------------

def _money(x: float) -> str:
    return f"{'+' if x >= 0 else '-'}${abs(x):.2f}"


def _mark(g: dict) -> str:
    """🟢 ahead of what the books expected, 🔴 behind, ⚪ too few to say."""
    if g["settled"] < 3:
        return "⚪"
    return "🟢" if g["pnl"] >= g["expected_pnl"] else "🔴"


def _line(name: str, g: dict) -> str:
    roi = f" ({g['pnl'] / g['staked']:+.0%})" if g["staked"] else ""
    void = f", {g['void']} void" if g["void"] else ""
    return (f"{_mark(g)} **{name}** {g['wins']}-{g['settled'] - g['wins']}{void} · "
            f"**{_money(g['pnl'])}**{roi} · books expected {_money(g['expected_pnl'])}")


def _block(groups: dict[str, dict], empty: str = "_nothing settled_") -> str:
    lines = [_line(name, g) for name, g in groups.items() if g["settled"] or g["void"]]
    return "\n".join(lines) if lines else empty


def _total(groups: dict[str, dict]) -> dict:
    out = _new_group()
    for g in groups.values():
        for k in out:
            out[k] += g[k]
    return out


def verdicts(rep: dict) -> list[str]:
    """Plain-language takeaways, careful about small samples."""
    out: list[str] = []
    everything = _total(rep["all"]["by_tier"])
    n = everything["settled"]
    if n < TUNE_AT:
        out.append(f"🧪 {n} SAFE + LAG picks settled so far. Under {TUNE_AT}, a record is mostly luck: "
                   f"don't change settings on it yet.")
    groups = {k: g for k, g in rep["all"]["by_combo"].items() if g["settled"] >= ENOUGH}
    if groups:
        best = max(groups.items(), key=lambda kv: kv[1]["pnl"] - kv[1]["expected_pnl"])
        worst = min(groups.items(), key=lambda kv: kv[1]["pnl"] - kv[1]["expected_pnl"])
        out.append(f"🏆 Best so far: **{best[0]}** ({_money(best[1]['pnl'])} on {best[1]['settled']} picks).")
        if worst[0] != best[0] and worst[1]["pnl"] < 0:
            out.append(f"🧊 Weakest: **{worst[0]}** ({_money(worst[1]['pnl'])} on {worst[1]['settled']} picks). "
                       f"If it's still last after {2 * ENOUGH} picks, consider leaving it out "
                       f"(e.g. CHOPPA_ARGS=--leagues ...).")
    else:
        out.append(f"No sport and bet type has {ENOUGH} settled picks yet, so there's no best or worst to call.")
    for tier, check in rep["line_check"].items():
        if check.get("marked"):
            share = check["moved_our_way"] / check["marked"]
            label = SPORTS_LABELS.get(tier, tier.upper())
            if share >= 0.5:
                sign = "a good sign: the edges look real"
            else:
                sign = "a warning sign: the edges may be smaller than they look"
            out.append(f"📈 {label}: Kalshi's price moved our way after {check['moved_our_way']} of "
                       f"{check['marked']} picks ({share:.0%}), {sign}.")
    if everything["settled"] >= 10:
        luck = everything["pnl"] - everything["expected_pnl"]
        out.append(f"🎲 Luck check: P/L {_money(everything['pnl'])} vs {_money(everything['expected_pnl'])} "
                   f"expected from the books' prices, so luck has been "
                   f"{'on our side' if luck >= 0 else 'against us'} by {_money(abs(luck))[1:]}.")
    return out


def text(rep: dict) -> str:
    """The report for the terminal (Discord markup stripped)."""
    week, allt = rep["week"], rep["all"]
    lines = [f"WEEKLY REPORT CARD  ·  {rep['since']:%b %d} to {rep['now']:%b %d}", "=" * 72,
             "This week:", _block(week["by_tier"]), "", "By sport this week:", _block(week["by_league"]),
             "", "By bet type this week:", _block(week["by_type"]),
             "", "Slips this week:", _block({t.upper(): g for t, g in week["slips"].items()}),
             "", "All time, sport and bet type:", _block(allt["by_combo"]),
             "", "All time, by tier:", _block({**allt["by_tier"], **{t.upper(): g for t, g in allt["slips"].items()}}),
             "", *verdicts(rep)]
    return "\n".join(lines).replace("**", "").replace("_nothing settled_", "nothing settled")


def message(rep: dict, *, name: str = discord.BOT_NAME, bankroll: float = 0) -> dict:
    """The Sunday Discord post."""
    week, allt = rep["week"], rep["all"]
    wk = _total(week["by_tier"])
    slips_wk = _total(week["slips"])
    pnl_week = wk["pnl"] + slips_wk["pnl"]
    head = [f"{rep['since']:%a %b %d} to {rep['now']:%a %b %d}",
            f"SAFE + LAG this week: **{wk['wins']}-{wk['settled'] - wk['wins']}** · **{_money(wk['pnl'])}** "
            f"(books expected {_money(wk['expected_pnl'])})",
            f"With slips: **{_money(pnl_week)}** this week"]
    every = _total(allt["by_tier"])
    every_pnl = every["pnl"] + _total(allt["slips"])["pnl"]
    line = f"All time: **{_money(every_pnl)}**"
    if bankroll:
        line += f" · paper bankroll ${bankroll + every_pnl:,.2f}"
    if rep.get("open_at_risk"):
        line += f" · ${rep['open_at_risk']:.2f} still open"
    head.append(line)
    color = discord.COLORS["safe"] if pnl_week >= 0 else discord.COLORS["problem"]
    embeds = [
        {"title": "📅 Weekly report card", "color": color, "description": "\n".join(head)},
        {"title": "🏀🏈 By sport · this week", "color": discord.COLORS["scoreboard"],
         "description": _block(week["by_league"])[:discord._MAX_DESC]},
        {"title": "🎯 By bet type · this week", "color": discord.COLORS["scoreboard"],
         "description": _block(week["by_type"])[:discord._MAX_DESC]},
        {"title": "🏷️ By tier · this week", "color": discord.COLORS["scoreboard"],
         "description": _block({**week["by_tier"], **{t.upper(): g for t, g in week["slips"].items()}})[:discord._MAX_DESC]},
        {"title": "📚 All time · sport and bet type", "color": discord.COLORS["scoreboard"],
         "description": _block(allt["by_combo"])[:discord._MAX_DESC]},
        {"title": "🧠 What it says", "color": discord.COLORS["header"],
         "description": "\n".join(verdicts(rep))[:discord._MAX_DESC],
         "footer": {"text": "🟢 ahead of what the books' prices expected · 🔴 behind · ⚪ fewer than 3 settled. "
                            "Paper money only."}},
    ]
    return {"username": name, "content": f"📅 Weekly report card · {_money(pnl_week)} this week", "embeds": embeds}
