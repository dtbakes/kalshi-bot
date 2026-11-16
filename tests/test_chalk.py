"""CHALK: the day's biggest favorites stacked, one game winner per game, no edge claimed,
paper-traded on its own scoreboard line."""

import sys

from kalshi_bot import discord, kalshi, sports, tracker
from tests.test_tuneup import NBA, NFL, SAMPLE, live, sample  # noqa: F401  (fixtures)


def test_chalk_takes_the_biggest_favorite_from_each_game(sample):
    markets, games, _ = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    slip, found = sports.build_chalk_slip(edges, legs=7, need=2)
    assert slip and slip.legs == found
    assert all(e.sm.kind == "winner" for e in slip.legs)
    assert len({e.sm.game_id for e in slip.legs}) == len(slip.legs)  # one leg per game
    probs = [e.win_prob for e in slip.legs]
    assert probs == sorted(probs, reverse=True)
    for e in slip.legs:
        assert sports.CHALK_MIN_PROB <= e.win_prob <= sports.CHALK_MAX_PROB
        # Each leg is the likelier winner of its game.
        rivals = [x for x in edges if x.sm.game_id == e.sm.game_id and x.sm.kind == "winner"
                  and sports.CHALK_MIN_PROB <= x.win_prob <= sports.CHALK_MAX_PROB and not x.suspect]
        assert e.win_prob >= max(x.win_prob for x in rivals) - 0.001
    assert slip.weak == {e.sm.market.ticker for e in slip.legs if e.edge < 0}
    assert not slip.below_bar

    # Fewer favorites than needed: it sits out and says what it found.
    none, found = sports.build_chalk_slip(edges, legs=7)
    assert none is None and len(found) < 5
    assert sports.build_chalk_slip(edges, legs=0)[0] is None


def test_chalk_skips_long_shots_near_locks_and_bad_prices(sample):
    markets, games, _ = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    slip, _ = sports.build_chalk_slip(edges, legs=7, need=1, max_prob=0.0)
    assert slip is None
    slip, _ = sports.build_chalk_slip(edges, legs=7, need=1, worst_edge=1.0)
    assert slip is None


def test_chalk_posts_paper_trades_and_gets_its_own_scoreboard_line(live, capsys, monkeypatch):
    main, posts, results, raw = live
    monkeypatch.setattr(sys, "argv", ["main.py", "--sports", "--chalk-legs", "2"])
    assert main.main() == 0
    card = next(e for p in posts for e in p["embeds"] if e["title"].startswith("🖍️ CHALK"))
    assert "No edge claimed" in card["description"]
    assert "Paper-traded this run" in posts[0]["embeds"][0]["description"]
    assert "CHALK" in posts[0]["embeds"][0]["description"]
    assert "CHALK  ·  the day's biggest favorites" in capsys.readouterr().out
    open_ = tracker.open_trades(main.OUTPUT)["slips"]
    assert open_.get("chalk") == 1

    # One CHALK per day, and it counts on its own scoreboard line.
    posts.clear()
    assert main.main() == 0
    assert tracker.open_trades(main.OUTPUT)["slips"]["chalk"] == 1
    summary = tracker.summary(main.OUTPUT)
    assert summary["chalk"]["logged"] == 1
    assert any("🖍️ **CHALK** ·" in e.get("description", "") for p in posts for e in p["embeds"])


def test_chalk_sits_out_on_a_small_slate(live, capsys):
    main, posts, results, raw = live
    assert main.main() == 0  # default 7 legs, needs 5: the sample has 3 games
    sitting = next(e for p in posts for e in p["embeds"] if e["title"] == "⏸️ Slips sitting out")["description"]
    assert "🖍️ **CHALK** ·" in sitting and "favorite" in sitting and "needs 5 legs in all" in sitting
    assert "CHALK: sitting out." in capsys.readouterr().out
