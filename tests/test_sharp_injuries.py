"""Tests for sharp-book weighting (Pinnacle and friends count more) and the ESPN injury check."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import main
from kalshi_bot import discord, injuries, kalshi, odds, sports
from tests.test_sports import _book

SAMPLE = Path(__file__).parent.parent / "sample_data" / "sports.json"
NOW = datetime(2026, 11, 15, 20, 0, tzinfo=timezone.utc)


def _keyed(key, *args):
    book = _book(*args)
    book["key"] = key
    return book


# --- sharp books ------------------------------------------------------------------

def test_blend_without_sharp_books_is_the_median():
    prob, sharp = odds.blend({"A": ("draftkings", 0.50), "B": ("fanduel", 0.60), "C": ("betmgm", 0.55)})
    assert prob == pytest.approx(0.55) and sharp == []


def test_blend_leans_on_pinnacle():
    prob, sharp = odds.blend({"Pinnacle": ("pinnacle", 0.60), "A": ("draftkings", 0.50),
                              "B": ("fanduel", 0.52), "C": ("betmgm", 0.54)})
    assert sharp == ["Pinnacle"]
    assert prob == pytest.approx(0.75 * 0.60 + 0.25 * 0.52)


def test_blend_weights_pinnacle_above_other_sharp_books():
    prob, sharp = odds.blend({"Pinnacle": ("pinnacle", 0.60), "LowVig.ag": ("lowvig", 0.56)})
    assert prob == pytest.approx((3 * 0.60 + 0.56) / 4)  # only sharp books: all of it from them
    assert sharp == ["LowVig.ag", "Pinnacle"]


def test_fair_value_uses_sharp_books_and_keeps_the_plain_median():
    books = [_keyed(k, t, "Denver Nuggets", "OKC", ml, 3.5, 228.5) for k, t, ml in (
        ("pinnacle", "Pinnacle", (-200, 180)),
        ("draftkings", "DraftKings", (-150, 130)),
        ("fanduel", "FanDuel", (-150, 130)),
        ("betmgm", "BetMGM", (-150, 130)))]
    fair = odds.fair_value({"bookmakers": books}, "winner", team="Denver Nuggets")
    assert fair.sharp == ["Pinnacle"] and fair.books == 4
    assert fair.prob > fair.median  # Pinnacle likes Denver more, and it counts most
    assert "Pinnacle-weighted" in fair.source
    plain = odds.fair_value({"bookmakers": books[1:]}, "winner", team="Denver Nuggets")
    assert plain.sharp == [] and plain.prob == pytest.approx(plain.median)
    assert plain.source == "median of 3 books, no sharp book"


def test_nudged_sharp_book_is_dropped_when_three_books_sit_on_the_exact_line():
    books = [_keyed("pinnacle", "Pinnacle", "Denver Nuggets", "OKC", (-150, 130), 4.5, 228.5)]
    books += [_keyed(k, k, "Denver Nuggets", "OKC", (-150, 130), 3.5, 228.5) for k in ("a", "b", "c")]
    fair = odds.fair_value({"bookmakers": books}, "spread", team="Denver Nuggets", line=3.5, sd=12, max_shift=2)
    assert fair.max_shift == 0 and fair.sharp == []  # the exact-line rule still comes first


def test_ten_books_cost_the_same_as_one_region():
    assert odds.credits_for("h2h,spreads,totals", "us", odds.DEFAULT_BOOKMAKERS) == 3
    assert odds.credits_for("h2h", "us", odds.DEFAULT_BOOKMAKERS) == 1
    assert odds.credits_for("h2h,spreads,totals", "us", ",".join(f"b{i}" for i in range(11))) == 6
    assert odds.credits_for("h2h,spreads,totals", "us,eu") == 6
    assert len(odds.DEFAULT_BOOKMAKERS.split(",")) == 10 and "pinnacle" in odds.DEFAULT_BOOKMAKERS


def test_bookmakers_setting():
    assert odds.bookmakers_setting(None) == odds.DEFAULT_BOOKMAKERS
    assert odds.bookmakers_setting("  ") == odds.DEFAULT_BOOKMAKERS
    assert odds.bookmakers_setting("off") is None
    assert odds.bookmakers_setting("pinnacle, fanduel") == "pinnacle,fanduel"


def test_fetch_odds_asks_for_books_instead_of_regions(monkeypatch, tmp_path):
    sent = []

    class Resp:
        status_code, headers = 200, {"x-requests-remaining": "400"}

        def json(self):
            return []

    monkeypatch.setattr(odds.requests, "get", lambda url, params, timeout: sent.append(params) or Resp())
    odds.fetch_odds("basketball_nba", "KEY", bookmakers="pinnacle,fanduel", cache_dir=tmp_path)
    assert sent[0]["bookmakers"] == "pinnacle,fanduel" and "regions" not in sent[0]
    odds.fetch_odds("basketball_nba", "KEY", cache_dir=tmp_path)  # a different cache file
    assert sent[1]["regions"] == "us" and "bookmakers" not in sent[1]
    assert odds.fetch_odds("basketball_nba", "KEY", bookmakers="pinnacle,fanduel", cache_dir=tmp_path)[1] == "cached"


# --- injury report ----------------------------------------------------------------

def _espn(team, *players):
    return {"injuries": [{"displayName": team, "injuries": [
        {"status": status, "date": when.strftime("%Y-%m-%dT%H:%MZ"),
         "athlete": {"displayName": name, "position": {"abbreviation": pos}}, "details": {"type": "Knee"}}
        for name, pos, status, when in players]}]}


def test_parse_and_what_counts_as_news():
    data = _espn("Kansas City Chiefs",
                 ("Fresh Out", "WR", "Out", NOW - timedelta(hours=5)),
                 ("Old Out", "RB", "Out", NOW - timedelta(days=20)),
                 ("Maybe", "QB", "Questionable", NOW - timedelta(days=4)),
                 ("Surely Plays", "TE", "Probable", NOW),
                 ("Season Over", "LB", "Injured Reserve", NOW))
    report = injuries.parse(data, "nfl")
    players = report["Kansas City Chiefs"]
    assert len(players) == 5
    shown = injuries.worth_noting(players, NOW)
    assert [p.player for p in shown] == ["Maybe", "Fresh Out"]  # key QB first, then by status
    assert shown[0].key and shown[0].text(NOW) == "🔑 Maybe (QB) Questionable"
    assert shown[1].text(NOW) == "Fresh Out (WR) Out 🆕"


def test_parse_skips_junk():
    report = injuries.parse({"injuries": [{"displayName": "X", "injuries": [{"status": "Out"}, {}]},
                                          {"injuries": None}]})
    assert report == {}
    assert injuries.parse({}) == {}


def test_team_names_match_espn_spelling():
    report = injuries.parse(_espn("LA Clippers", ("Someone", "G", "Questionable", NOW)), "nba")
    assert injuries.team_injuries(report, "Los Angeles Clippers", "nba")
    assert injuries.team_injuries(report, "Los Angeles Lakers", "nba") is None
    college = injuries.parse(_espn("Iowa State Cyclones", ("Someone", "G", "Out", NOW)), "ncaab")
    assert injuries.team_injuries(college, "Iowa State Cyclones", "ncaab")


@pytest.fixture
def edges():
    raw, games, books = sports.load_sample(SAMPLE)
    return sports.find_edges(kalshi.parse_markets(raw), games, list(sports.LEAGUES.values()))


def _edge(edges, kind, side, team=None):
    return next(e for e in edges if e.sm.kind == kind and e.side == side and (team is None or e.team == team))


def test_note_says_which_side_is_yours(edges):
    now = datetime.now(timezone.utc)
    report = injuries.parse(_espn("Denver Nuggets", ("Nugget", "C", "Doubtful", now)), "nba")
    yes = injuries.note_for(_edge(edges, "winner", "YES", "Denver Nuggets"), report, now)
    assert yes.risk and yes.text == "🩹 Your side, Denver Nuggets: Nugget (C) Doubtful 🆕"
    no = injuries.note_for(_edge(edges, "winner", "NO", "Denver Nuggets"), report, now)
    assert not no.risk and no.text.startswith("🩹 Opponent, Denver Nuggets:")
    total = [e for e in edges if e.sm.kind == "total" and "Denver Nuggets" in e.matchup]
    if total:  # a total needs both teams, so news on either one counts
        assert injuries.note_for(total[0], report, now).risk


def test_annotate_and_cards_show_the_label(edges):
    now = datetime.now(timezone.utc)
    report = injuries.parse(_espn("Denver Nuggets", ("Nugget", "C", "Questionable", now)), "nba")
    assert injuries.annotate(edges, {"nba": report}, now) > 0
    e = _edge(edges, "winner", "YES", "Denver Nuggets")
    assert e.injury_risk and "Nugget" in e.injury
    pick = sports.choose_picks([replace(e, price=0.40)], bankroll=1500)[0]
    card = discord.pick_card(1, pick, 1500)["description"]
    assert "🩹 Your side, Denver Nuggets" in card and "check who's playing" in card
    assert "Nugget" in discord._leg(e)


def test_injury_news_on_your_side_keeps_the_stake_small(edges):
    e = replace(_edge(edges, "winner", "YES", "Denver Nuggets"), price=0.53)
    book = lambda t: kalshi.TopOfBook(yes_ask=0.53, yes_ask_size=1000, no_ask=0.49, no_ask_size=1000)
    clean = sports.choose_picks([e], bankroll=1500, top_of_book=book)[0]
    hurt = sports.choose_picks([replace(e, injury="🩹 x", injury_risk=True)], bankroll=1500, top_of_book=book)[0]
    assert clean.max_stake == 30 and hurt.max_stake == 15


def test_fetch_caches_and_reports_errors(monkeypatch, tmp_path):
    monkeypatch.undo()  # the real fetch, not conftest's stand-in
    calls = []

    class Resp:
        def __init__(self, code):
            self.status_code = code

        def json(self):
            return _espn("Boston Celtics", ("Celt", "F", "Questionable", NOW))

    monkeypatch.setattr(injuries.requests, "get", lambda url, **kw: calls.append(url) or Resp(200))
    assert "Boston Celtics" in injuries.fetch("nba", cache_dir=tmp_path)
    assert "Boston Celtics" in injuries.fetch("nba", cache_dir=tmp_path)
    assert len(calls) == 1 and calls[0].endswith("/basketball/nba/injuries")
    monkeypatch.setattr(injuries.requests, "get", lambda url, **kw: Resp(503))
    with pytest.raises(injuries.InjuryError, match="503"):
        injuries.fetch("nfl")


def test_fetch_falls_back_to_second_espn_host_and_sends_no_custom_user_agent(monkeypatch):
    monkeypatch.undo()
    calls = []

    class Resp:
        def __init__(self, code):
            self.status_code = code

        def json(self):
            return _espn("Denver Nuggets", ("Jokic", "C", "Questionable", NOW))

    def fake_get(url, **kw):
        calls.append((url, kw.get("headers")))
        return Resp(403 if "site.api.espn.com" in url else 200)

    monkeypatch.setattr(injuries.requests, "get", fake_get)
    assert "Denver Nuggets" in injuries.fetch("nba")
    assert [u.split("/")[2] for u, _ in calls] == ["site.api.espn.com", "site.web.api.espn.com"]
    assert all(h is None for _, h in calls)  # the old "choppa-picks-bot" User-Agent got 403s


def test_espn_outage_is_reported_for_pro_leagues_only(monkeypatch, edges):
    def down(league_key, **kw):
        raise injuries.InjuryError("couldn't reach ESPN (ConnectionError)")

    monkeypatch.setattr(injuries, "fetch", down)
    problems = []
    main.check_injuries(edges, list(sports.LEAGUES.values()), problems=problems)
    assert len(problems) == len({e.sm.league.key for e in edges} & {"nba", "nfl"}) > 0
    assert "injury report didn't load" in problems[0]


def test_sample_run_shows_sharp_and_injury_labels(edges):
    main.check_injuries(edges, list(sports.LEAGUES.values()), sample=True)
    assert any(e.injury for e in edges)
    assert any(e.fair.sharp == ["Pinnacle"] for e in edges)


def test_sharp_label_says_pinnacle_only_when_pinnacle_priced_it():
    with_pin = odds.FairValue(0.5, 5, sharp=["LowVig.ag", "Pinnacle"])
    assert with_pin.sharp_label == "Pinnacle-weighted"
    assert with_pin.source == "Pinnacle-weighted, 5 books"
    without = odds.FairValue(0.5, 6, sharp=["BetAnySports", "BetOnline.ag", "LowVig.ag"])
    assert without.sharp_label == "sharp-book-weighted (BetAnySports, BetOnline.ag, LowVig.ag)"
    assert without.source == "sharp-book-weighted (BetAnySports, BetOnline.ag, LowVig.ag), 6 books"
    assert odds.FairValue(0.5, 3).sharp_label == ""
