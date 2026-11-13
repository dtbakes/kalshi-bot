"""Lag alerts: snapshots, the lag test itself, the credit budget, and a full lag check."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta, timezone

import pytest

from kalshi_bot import discord, kalshi, lag, odds, sports, tracker
from tests.test_tuneup import SAMPLE, _rows, live  # noqa: F401  (live is a fixture)

NBA, NFL = sports.LEAGUES["nba"], sports.LEAGUES["nfl"]


def _edges(boston_ml=None):
    raw, games, _ = sports.load_sample(SAMPLE)
    if boston_ml:
        _move_boston(games["nba"], boston_ml)
    return sports.find_edges(kalshi.parse_markets(raw), games, [NBA, NFL]), games


def _move_boston(games, ml):
    game = next(g for g in games if g["home_team"] == "Boston Celtics")
    for book in game["bookmakers"]:
        h2h = next(m for m in book["markets"] if m["key"] == "h2h")
        for o in h2h["outcomes"]:
            o["price"] = ml[0] if o["name"] == "Boston Celtics" else ml[1]


def _age(snapshots: dict, minutes: float) -> dict:
    then = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    return {t: {**s, "at": then} for t, s in snapshots.items()}


def test_lag_needs_the_books_to_move_and_kalshi_to_stay(tmp_path):
    edges, games = _edges()
    lag.save_snapshots(tmp_path, edges)
    snaps = lag.load_snapshots(tmp_path)
    bos = next(t for t in snaps if t.endswith("LALBOS-BOS"))
    assert set(snaps[bos]) == {"fair", "mid", "books", "at"}
    assert lag.find_lags(edges, _age(snaps, 30)) == []  # nothing moved

    # News: the books move Boston from about 65% to about 73%. Kalshi's price stays.
    old = _age(snaps, 30)
    edges, _ = _edges(boston_ml=(-300, 250))
    found = lag.find_lags(edges, old)
    assert [(g.edge.sm.market.ticker, g.edge.side) for g in found] == [(bos, "YES")]
    assert found[0].book_move == pytest.approx(0.084, abs=2e-3) and found[0].kalshi_move == pytest.approx(0)

    # Kalshi already followed most of the way: not a lag, just the new price.
    followed = json.loads(json.dumps(old))
    followed[bos]["mid"] -= 0.05
    assert lag.find_lags(edges, followed) == []
    # Too fresh to say anything, or so old that Kalshi had all day to catch up.
    assert lag.find_lags(edges, {**old, bos: {**old[bos], "at": datetime.now(timezone.utc).isoformat()}}) == []
    stale = (datetime.now(timezone.utc) - timedelta(hours=13)).isoformat()
    assert lag.find_lags(edges, {**old, bos: {**old[bos], "at": stale}}) == []


def test_old_snapshots_are_forgotten(tmp_path):
    edges, _ = _edges()
    (tmp_path / lag.SNAPSHOT_FILE).write_text(json.dumps({
        "KXOLD-1": {"fair": 0.5, "mid": 0.5, "books": 3, "at": "2020-01-01T00:00:00+00:00"},
        "KXRECENT-1": {"fair": 0.5, "mid": 0.5, "books": 3,
                       "at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()}}))
    lag.save_snapshots(tmp_path, edges)
    snaps = lag.load_snapshots(tmp_path)
    assert "KXOLD-1" not in snaps and "KXRECENT-1" in snaps


def test_credit_budget_keeps_enough_for_the_daily_runs():
    assert lag.days_until_reset(date(2026, 11, 13)) == 18
    assert lag.days_until_reset(date(2026, 11, 1)) == 30
    assert lag.days_until_reset(date(2026, 12, 31)) == 1
    assert lag.days_until_reset(date(2026, 11, 13), reset_day=20) == 7
    # Mid-month on the free tier: 18 days x 14 credits = 252 kept back.
    assert lag.budget_ok(300, 2, today=date(2026, 11, 13), reserve_per_day=14)[0]
    ok, why = lag.budget_ok(253, 2, today=date(2026, 11, 13), reserve_per_day=14)
    assert not ok and "252" in why
    # 336 left: 84 to spare over 18 days, so about 4.7 a day, not all of it at once.
    assert lag.budget_ok(336, 3, today=date(2026, 11, 13), reserve_per_day=14, spent_today=0)[0]
    ok, why = lag.budget_ok(333, 3, today=date(2026, 11, 13), reserve_per_day=14, spent_today=3)
    assert not ok and "resume tomorrow" in why
    assert lag.budget_ok(20000, 3, today=date(2026, 11, 13), reserve_per_day=14, spent_today=300)[0]  # paid tier
    assert lag.budget_ok(None, 2, today=date(2026, 11, 13), reserve_per_day=14)[0]
    assert odds.credits_for("h2h") == 1 and odds.credits_for() == 3 and odds.credits_for("h2h,spreads", "us,eu") == 4


def test_lag_check_end_to_end(live, tmp_path, monkeypatch, capsys):  # noqa: F811
    main, posts, results, raw = live
    assert main.main() == 0  # the daily run saves the first snapshot
    assert (tmp_path / lag.SNAPSHOT_FILE).exists()
    daily = len(_rows(tmp_path / "sports_trades.csv"))

    monkeypatch.setattr(sys, "argv", ["main.py", "--lag", "--lag-hours", "10"])
    posts.clear()
    assert main.main() == 0
    assert posts == [] and "No lags right now" in capsys.readouterr().out  # nothing moved: quiet

    # Half an hour later the books jump on Boston; Kalshi hasn't moved.
    snaps = _age(lag.load_snapshots(tmp_path), 30)
    (tmp_path / lag.SNAPSHOT_FILE).write_text(json.dumps(snaps))
    _move_boston(odds.fetch_odds("basketball_nba", "key")[0], (-300, 250))

    monkeypatch.setattr(sys, "argv", ["main.py", "--lag", "--lag-hours", "10", "--force-lag"])
    assert main.main() == 0
    assert posts[0]["content"] == "⚡ 1 lag alert: Kalshi hasn't caught up with the sportsbooks"
    card = posts[0]["embeds"][0]
    assert card["title"] == "⚡ LAG 1 · Boston Celtics to win"
    assert "Sportsbooks moved **65% → 73%**" in card["description"] and "Kalshi only **65¢ → 65¢**" in card["description"]
    rows = _rows(tmp_path / "sports_trades.csv")
    assert len(rows) == daily + 1 and rows[-1]["tier"] == "lag" and rows[-1]["bet"] == "Boston Celtics to win"

    # The next check doesn't alert again on the same trade, and checks too close together are skipped.
    posts.clear()
    assert main.main() == 0 and posts == []
    monkeypatch.setattr(sys, "argv", ["main.py", "--lag"])
    assert main.main() == 0 and "Lag check skipped" in capsys.readouterr().out

    # It settles and scores as LAG, separately from SAFE.
    results[rows[-1]["ticker"]] = "yes"
    tracker.settle(tmp_path)
    board = tracker.summary(tmp_path)
    assert board["lag"]["wins"] == 1 and board["safe"]["logged"] == daily
    assert "⚡ **LAG**" in discord.scoreboard_card(board)["description"]


def test_lag_check_spends_nothing_without_games_or_budget(live, tmp_path, monkeypatch, capsys):  # noqa: F811
    main, posts, results, raw = live
    calls = []
    monkeypatch.setattr(odds, "fetch_odds", lambda *a, **k: calls.append(k) or ([], "400"))
    monkeypatch.setattr(sys, "argv", ["main.py", "--lag", "--lag-hours", "1", "--leagues", "nfl"])
    assert main.main() == 0 and calls == []  # the NFL game is two days away
    assert "no games starting soon" in capsys.readouterr().out

    from kalshi_bot import state
    state.update(tmp_path, odds_credits=30, odds_credits_at=datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(sys, "argv", ["main.py", "--lag", "--lag-hours", "10", "--force-lag"])
    assert main.main() == 0 and calls == []  # 30 credits can't cover the daily runs to month's end
    assert "kept for the daily runs" not in (out := capsys.readouterr().out) and "skipped" in out

    monkeypatch.setattr(sys, "argv", ["main.py", "--lag", "--lag-hours", "10", "--force-lag", "--lag-reserve", "0"])
    assert main.main() == 0 and calls and calls[0]["markets"] == "h2h"  # paid tier: guard off, winners only
