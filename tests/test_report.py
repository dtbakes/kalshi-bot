"""The weekly report card."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

from kalshi_bot import discord, report, tracker
from tests.test_tuneup import live  # noqa: F401  (fixture)

NOW = datetime(2026, 11, 15, 17, 0, tzinfo=timezone.utc)


def _sports_row(league, kind, result, *, days_ago, tier="safe", cost=10.0, contracts=20, fair=0.55, settled=True):
    pnl = {"won": contracts - cost, "lost": -cost, "void": 0.0}[result]
    when = (NOW - timedelta(days=days_ago)).isoformat()
    return {"logged_at": when, "ticker": f"KX{league}-{days_ago}-{kind}", "league": league, "game": "A at B",
            "starts": when, "bet_type": kind, "bet": f"{league} {kind}", "side": "YES", "price": 0.5,
            "contracts": contracts, "fee": 0.2, "cost": cost, "fair_prob": fair, "edge": 0.03, "books": 3,
            "line_shift": 0, "limited_by": "Kelly", "result": result, "pnl": pnl, "tier": tier,
            "settled_at": when if settled else ""}


def _write(tmp_path, sports, slips=()):
    tracker._write(tmp_path / "sports_trades.csv", tracker.SPORTS_FIELDS, list(sports))
    tracker._write(tmp_path / "bold_slips.csv", tracker.BOLD_FIELDS, list(slips))


def test_report_splits_the_week_from_all_time(tmp_path):
    rows = [
        _sports_row("NBA", "winner", "won", days_ago=1),
        _sports_row("NBA", "winner", "lost", days_ago=2),
        _sports_row("NBA", "spread", "won", days_ago=3, tier="lag"),
        _sports_row("NFL", "total", "lost", days_ago=4, settled=False),  # older row: start time stands in
        _sports_row("NFL", "winner", "won", days_ago=20),  # last month
        _sports_row("NBA", "total", "void", days_ago=1),
        {**_sports_row("NBA", "winner", "won", days_ago=1), "result": "", "pnl": "", "settled_at": ""},  # open
    ]
    slips = [{"logged_at": (NOW - timedelta(days=2)).isoformat(), "tier": "bold", "legs": "A:YES;B:NO",
              "bets": "a + b", "fair_prob": 0.1, "price": 0.1, "stake": 5, "result": "lost", "pnl": -5,
              "settled_at": (NOW - timedelta(days=1)).isoformat()}]
    _write(tmp_path, rows, slips)
    rep = report.build(tmp_path, now=NOW)

    week = rep["week"]
    assert week["by_tier"]["SAFE"]["settled"] == 3 and week["by_tier"]["SAFE"]["void"] == 1
    assert week["by_tier"]["LAG"]["wins"] == 1
    assert week["by_league"]["NBA"]["settled"] == 3 and week["by_league"]["NFL"]["settled"] == 1
    assert "NFL winners" not in week["by_combo"] and rep["all"]["by_combo"]["NFL winners"]["wins"] == 1
    assert week["slips"]["bold"]["pnl"] == -5 and week["slips"]["bold"]["expected_pnl"] == 0
    assert week["by_league"]["NBA"]["pnl"] == 10 - 10 + 10  # won, lost, won (the void adds nothing)
    # Expected P/L from the books' fair price: 0.55 x 20 contracts - $10 = +$1 a pick.
    assert round(week["by_type"]["winners"]["expected_pnl"], 2) == 2.0

    msg = report.message(rep, bankroll=1500)
    titles = [e["title"] for e in msg["embeds"]]
    assert titles == ["📅 Weekly report card", "🏀🏈 By sport · this week", "🎯 By bet type · this week",
                      "🏷️ By tier · this week", "📚 All time · sport and bet type", "🧠 What it says"]
    assert msg["content"] == "📅 Weekly report card · -$5.00 this week"  # even on picks, -$5 on BOLD
    sport = msg["embeds"][1]["description"]
    assert "🟢 **NBA** 2-1, 1 void · **+$10.00** (+33%)" in sport and "⚪ **NFL** 0-1" in sport
    says = msg["embeds"][-1]["description"]
    assert "don't change settings on it yet" in says and "no best or worst" in says
    assert all(len(p["embeds"]) <= 10 for p in discord.split_message(msg))
    assert "WEEKLY REPORT CARD" in report.text(rep) and "**" not in report.text(rep)


def test_report_names_best_and_worst_once_there_are_enough(tmp_path):
    rows = [_sports_row("NBA", "spread", "won", days_ago=d % 6) for d in range(14)]
    rows += [_sports_row("NBA", "spread", "lost", days_ago=d % 6) for d in range(8)]
    rows += [_sports_row("NFL", "total", "lost", days_ago=d % 6) for d in range(14)]
    rows += [_sports_row("NFL", "total", "won", days_ago=d % 6) for d in range(8)]
    _write(tmp_path, rows)
    says = report.verdicts(report.build(tmp_path, now=NOW))
    assert any("Best so far: **NBA spreads**" in s for s in says)
    assert any("Weakest: **NFL totals**" in s for s in says)
    assert any("Luck check" in s for s in says)


def test_settling_stamps_the_time(tmp_path):
    row = {**_sports_row("NBA", "winner", "won", days_ago=0), "result": "", "pnl": "", "settled_at": "",
           "ticker": "KXNBAGAME-26NOV14OKCDEN-DEN"}
    _write(tmp_path, [row])
    tracker.settle(tmp_path, fetch=lambda t: "yes", now=NOW)
    assert tracker._read(tmp_path / "sports_trades.csv")[0]["settled_at"] == NOW.isoformat(timespec="seconds")


def test_report_command_posts_the_card(live, tmp_path, monkeypatch):  # noqa: F811
    main, posts, results, raw = live
    assert main.main() == 0  # a normal run logs some picks
    for row in tracker._read(tmp_path / "sports_trades.csv"):
        results[row["ticker"]] = "yes"
    posts.clear()
    monkeypatch.setattr(sys, "argv", ["main.py", "--report"])
    assert main.main() == 0
    assert posts[0]["content"].startswith("📅 Weekly report card")
    assert "NBA" in posts[0]["embeds"][1]["description"]
