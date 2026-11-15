from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from kalshi_bot import kalshi, odds, sports
from kalshi_bot.kalshi import TopOfBook
from kalshi_bot.sizing import kelly_fraction, order_fee, size_bet
from kalshi_bot.teams import TABLES, name_matches

SAMPLE = Path(__file__).parent.parent / "sample_data" / "sports.json"
NBA, NFL = sports.LEAGUES["nba"], sports.LEAGUES["nfl"]


# --- Kalshi rate limiting ---------------------------------------------------

class Resp:
    def __init__(self, status, data=None, headers=None):
        self.status_code, self.data, self.headers = status, data or {}, headers or {}

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


def test_429_waits_and_retries_instead_of_truncating(monkeypatch):
    replies = iter([Resp(429, headers={"Retry-After": "3"}), Resp(429), Resp(200, {"markets": [1]})])
    sleeps = []
    monkeypatch.setattr(kalshi.requests, "get", lambda *a, **k: next(replies))
    monkeypatch.setattr(kalshi.time, "sleep", sleeps.append)
    assert kalshi._get_with_retry("u", {}, 5) == {"markets": [1]}
    assert 3.0 in sleeps  # honored Retry-After


def test_429_gives_up_eventually(monkeypatch):
    monkeypatch.setattr(kalshi.requests, "get", lambda *a, **k: Resp(429))
    monkeypatch.setattr(kalshi.time, "sleep", lambda s: None)
    with pytest.raises(kalshi.requests.HTTPError):
        kalshi._get_with_retry("u", {}, 5, rate_limit_attempts=3)


def test_rate_limiter_spaces_requests(monkeypatch):
    clock = [100.0]
    sleeps = []
    monkeypatch.setattr(kalshi.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(kalshi.time, "sleep", sleeps.append)
    limiter = kalshi._RateLimiter(per_second=4)
    for _ in range(3):
        limiter.wait()
    assert sleeps == [pytest.approx(0.25), pytest.approx(0.5)]


def test_top_of_book_from_bids():
    book = {"orderbook_fp": {"yes_dollars": [["0.4000", "50.00"], ["0.4200", "10.00"]],
                             "no_dollars": [["0.5500", "120.00"], ["0.5000", "300.00"]]}}
    top = kalshi.parse_top_of_book(book)
    assert (top.yes_ask, top.yes_ask_size) == (pytest.approx(0.45), 120)
    assert (top.no_ask, top.no_ask_size) == (pytest.approx(0.58), 10)
    legacy = kalshi.parse_top_of_book({"orderbook": {"yes": [[42, 10]], "no": [[55, 120]]}})
    assert legacy.yes_ask == pytest.approx(0.45)


# --- odds math ---------------------------------------------------------------

def test_american_odds_and_devig():
    assert odds.american_to_prob(-150) == pytest.approx(0.6)
    assert odds.american_to_prob(130) == pytest.approx(100 / 230)
    fair = odds.devig([odds.american_to_prob(-110), odds.american_to_prob(-110)])
    assert fair == [pytest.approx(0.5), pytest.approx(0.5)]


def test_devig_takes_the_same_off_each_side():
    # -300 / +250: scaling both sides would call the underdog 27.6%. Books pad the
    # underdog more than that, so the same amount comes off each side: 26.8%.
    favorite, underdog = odds.devig([odds.american_to_prob(-300), odds.american_to_prob(250)])
    assert favorite + underdog == pytest.approx(1)
    assert underdog == pytest.approx(0.2679, abs=0.0005)
    long_shot = odds.devig([odds.american_to_prob(1700), odds.american_to_prob(-5000)])[0]
    assert 0.03 < long_shot < 0.04  # was 5.4% the old way, which made a 3-cent contract look cheap
    assert odds.devig([0.5, 0.3, 0.3]) == [pytest.approx(0.5 / 1.1), pytest.approx(0.3 / 1.1), pytest.approx(0.3 / 1.1)]


def test_shift_line_moves_probability_the_right_way():
    assert odds.shift_line(0.5, 3.5, 3.5, 12) == pytest.approx(0.5)
    harder = odds.shift_line(0.5, 3.5, 5.5, 12)  # must win by more
    assert 0.40 < harder < 0.5
    assert odds.shift_line(0.5, 220.5, 219.5, 18) > 0.5  # lower total, easier over


def _book(title, team_a, team_b, ml, spread, total):
    return {"title": title, "markets": [
        {"key": "h2h", "outcomes": [{"name": team_a, "price": ml[0]}, {"name": team_b, "price": ml[1]}]},
        {"key": "spreads", "outcomes": [{"name": team_a, "price": -110, "point": -spread},
                                        {"name": team_b, "price": -110, "point": spread}]},
        {"key": "totals", "outcomes": [{"name": "Over", "price": -110, "point": total},
                                       {"name": "Under", "price": -110, "point": total}]}]}


def test_fair_value_median_and_line_limits():
    game = {"bookmakers": [_book("A", "Denver Nuggets", "OKC", (-150, 130), 3.5, 228.5),
                           _book("B", "Denver Nuggets", "OKC", (-160, 140), 3.5, 228.5),
                           _book("C", "Denver Nuggets", "OKC", (-140, 120), 4.5, 229.5)]}
    win = odds.fair_value(game, "winner", team="Denver Nuggets")
    assert win.books == 3 and 0.57 < win.prob < 0.60
    exact = odds.fair_value(game, "spread", team="Denver Nuggets", line=3.5, sd=12, max_shift=0)
    assert exact.books == 2 and exact.prob == pytest.approx(0.5) and exact.max_shift == 0
    near = odds.fair_value(game, "spread", team="Denver Nuggets", line=3.5, sd=12, max_shift=1)
    assert near.books == 3 and near.max_shift == 1
    assert odds.fair_value(game, "total", line=235.5, sd=18, max_shift=2) is None  # too far from every book


# --- fees and sizing ---------------------------------------------------------

def test_order_fee_rounds_up_once_per_order():
    assert order_fee(1, 0.50) == pytest.approx(0.02)
    assert order_fee(100, 0.50) == pytest.approx(1.75)  # not 100 x $0.02
    assert order_fee(10, 0.90) == pytest.approx(0.07)


def test_kelly_and_caps():
    assert kelly_fraction(0.6, 0.5) == pytest.approx(0.2)
    assert kelly_fraction(0.5, 0.55) < 0
    s = size_bet(0.60, 0.50, bankroll=1500, kelly_mult=0.25, max_stake=30, available=None)
    assert s.limited_by == "max stake" and s.cost <= 30 and s.contracts == 57
    small = size_bet(0.60, 0.50, bankroll=1500, kelly_mult=0.25, max_stake=30, available=12)
    assert small.contracts == 12 and small.limited_by == "top of book"
    kelly = size_bet(0.53, 0.50, bankroll=1500, kelly_mult=0.25, max_stake=30, available=None)
    assert kelly.limited_by == "kelly" and kelly.cost < 30
    assert size_bet(0.51, 0.50, bankroll=1500, kelly_mult=0.25, max_stake=30, available=None) is None


# --- team and market parsing -------------------------------------------------

def test_team_names_and_ticker_codes():
    nba = TABLES["nba"]
    assert nba.split_code("LALBOS") == ("Los Angeles Lakers", "Boston Celtics")
    assert nba.split_code("NOPSAS") == ("New Orleans Pelicans", "San Antonio Spurs")
    assert name_matches("Los Angeles Lakers", "LA Lakers", nba)
    assert name_matches("Golden State Warriors", "GS Warriors", nba)
    assert name_matches("Los Angeles Lakers", "Los Angeles L", nba)
    assert not name_matches("Los Angeles Clippers", "Los Angeles", nba)  # ambiguous city
    assert name_matches("Duke Blue Devils", "Duke")  # college: school name prefix
    assert not name_matches("Duke Blue Devils", "Duk")


def _market(ticker, title="", sub="", strike=None, ya=0.5, yb=0.48):
    raw = {"ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0], "title": title,
           "yes_sub_title": sub, "yes_ask_dollars": str(ya), "yes_bid_dollars": str(yb),
           "no_ask_dollars": str(round(1 - yb, 2)), "no_bid_dollars": str(round(1 - ya, 2))}
    if strike is not None:
        raw["floor_strike"] = strike
    return kalshi.parse_markets([raw])[0]


def test_parses_spread_and_total_markets():
    spread = sports.parse_sports_market(
        _market("KXNBASPREAD-26NOV12OKCDEN-DEN8", "Denver wins by over 8.5 points?", strike=8.5), NBA)
    assert (spread.kind, spread.line, spread.game_code) == ("spread", 8.5, "OKCDEN")
    assert spread.game_date.isoformat() == "2026-11-12"
    no_strike = sports.parse_sports_market(
        _market("KXNFLTOTAL-26NOV16KCBUF-47", "Over 47.5 points scored?"), NFL)
    assert no_strike.line == 47.5  # read from the title when floor_strike is missing
    assert sports.parse_sports_market(_market("KXNBAGAME-26NOV12OKCDEN-DEN"), NFL) is None
    assert sports.parse_sports_market(_market("KXFED-26DEC-H0"), NBA) is None


# --- end to end on the sample ----------------------------------------------

@pytest.fixture
def sample():
    raw, games, books = sports.load_sample(SAMPLE)
    return kalshi.parse_markets(raw), games, books


def test_sample_finds_value_and_explains_skips(sample):
    markets, games, books = sample
    stats = Counter()
    edges = sports.find_edges(markets, games, [NBA, NFL], stats=stats)
    assert stats["no sportsbook odds for this game (not posted yet, or team names didn't match)"] == 1
    assert stats["fewer than 2 sportsbooks at or near Kalshi's line (Kalshi lists many alternate lines)"] == 1
    picks = sports.choose_picks(edges, bankroll=1500, top_of_book=books.get, stats=stats)
    by_ticker = {p.edge.sm.market.ticker.split("-")[-1]: p for p in picks}
    assert set(by_ticker) == {"DEN", "221"}

    den = by_ticker["DEN"]
    assert den.edge.side == "YES" and den.edge.bet == "Denver Nuggets to win"
    assert den.max_stake == 30  # 4 books, exact line, order book checked -> 2% cap
    total = by_ticker["221"]
    assert total.edge.side == "NO" and total.edge.bet.startswith("Under 221.5")
    assert total.max_stake == 15  # line was moved 1 point -> 1% cap
    assert total.sizing.contracts == 20 and total.sizing.limited_by == "top of book"
    assert stats["already have a pick of this type on this game"] == 1  # OKC NO = Denver win again


def test_per_game_cap_and_live_price(sample):
    markets, games, books = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    moved = {t: (TopOfBook(0.57, 100, 0.45, 100) if t.endswith("-DEN") else
                 TopOfBook(0.44, 100, 0.58, 100) if t.endswith("-OKC") else b) for t, b in books.items()}
    stats = Counter()
    picks = sports.choose_picks(edges, bankroll=1500, top_of_book=moved.get, stats=stats)
    assert [p.edge.sm.market.ticker[-3:] for p in picks] == ["221"]  # Denver now costs $0.57
    assert stats["edge disappeared at the live order-book price"] == 2

    capped = sports.choose_picks(edges, bankroll=1500, game_cap_pct=0.005, top_of_book=books.get)
    assert all(p.sizing.cost <= 7.5 for p in capped)


def test_started_games_are_dropped():
    now = datetime.now(timezone.utc)
    games = [{"commence_time": (now - timedelta(minutes=5)).isoformat()},
             {"commence_time": (now + timedelta(hours=2)).isoformat()}]
    assert len(odds.upcoming(games)) == 1
    assert sports.in_window(games[1], max_days=1) and not sports.in_window(games[1], max_days=0.05)


def test_sports_paper_trades_settle(tmp_path, sample):
    from kalshi_bot import tracker
    markets, games, books = sample
    picks = sports.choose_picks(sports.find_edges(markets, games, [NBA, NFL]), bankroll=1500,
                                top_of_book=books.get)
    assert tracker.record_sports_picks(picks, tmp_path) == 2
    assert tracker.record_sports_picks(picks, tmp_path) == 0  # no double logging
    results = {p.edge.sm.market.ticker: "yes" for p in picks}
    assert tracker.settle(tmp_path, fetch=results.get) == 2
    board = tracker.scoreboard(tmp_path)
    assert "Sports picks: 2 logged, 2 settled" in board and "Won 1 of 2" in board


def test_odds_fetch_caches_and_hides_key(monkeypatch, tmp_path):
    calls = []

    class R:
        status_code, headers = 200, {"x-requests-remaining": "497"}

        def json(self):
            return [{"id": "g"}]

    monkeypatch.setattr(odds.requests, "get", lambda url, params, timeout: calls.append(params) or R())
    games, left = odds.fetch_odds("basketball_nba", "SECRET", cache_dir=tmp_path)
    assert games == [{"id": "g"}] and left == "497"
    assert calls[0]["markets"] == "h2h,spreads,totals"
    assert odds.fetch_odds("basketball_nba", "SECRET", cache_dir=tmp_path)[1] == "cached"
    assert len(calls) == 1  # second run spent no credits

    def boom(*a, **k):
        raise odds.requests.ConnectionError("https://api.the-odds-api.com/?apiKey=SECRET")
    monkeypatch.setattr(odds.requests, "get", boom)
    with pytest.raises(odds.OddsAPIError) as err:
        odds.fetch_odds("americanfootball_nfl", "SECRET")
    assert "SECRET" not in str(err.value)


def test_college_games_match_by_name():
    ncaab = sports.LEAGUES["ncaab"]
    start = datetime(2026, 11, 13, 0, 0, tzinfo=timezone.utc).isoformat()  # Nov 12, 7pm ET
    games = [{"home_team": "Duke Blue Devils", "away_team": "Army Knights", "commence_time": start,
              "bookmakers": []},
             {"home_team": "Kansas Jayhawks", "away_team": "Kentucky Wildcats", "commence_time": start,
              "bookmakers": []}]
    group = [sports.parse_sports_market(_market("KXNCAAMBGAME-26NOV12ARMYDUKE-DUKE", sub="Duke"), ncaab),
             sports.parse_sports_market(_market("KXNCAAMBGAME-26NOV12ARMYDUKE-ARMY", sub="Army"), ncaab)]
    game = sports.match_game(group, games)
    assert game["home_team"] == "Duke Blue Devils"
    assert sports.market_team(group[1], game) == "Army Knights"


def test_nfl_spreads_never_move_across_3_or_7():
    assert odds.crosses_key_number(2.5, 3.5, (3, 7))
    assert odds.crosses_key_number(7.5, 6.5, (3, 7))
    assert not odds.crosses_key_number(3.5, 4.5, (3, 7))
    # A sportsbook line of exactly -3 (bet refunded on a 3-point win) can't be turned into
    # Kalshi's "wins by over 3.5" or "over 2.5" either: that's all about the margin being 3.
    assert odds.crosses_key_number(3, 3.5, (3, 7)) and odds.crosses_key_number(3, 2.5, (3, 7))
    assert odds.crosses_key_number(7, 7.5, (3, 7))
    assert odds.crosses_key_number(-0.5, 0.5, ())  # games don't end level
    assert not odds.crosses_key_number(4, 4.5, (3, 7))
    on_three = {"bookmakers": [_book(b, "West Virginia Mountaineers", "Colorado Buffaloes", (-160, 135), 3, 55.5)
                               for b in "ABC"]}
    assert odds.fair_value(on_three, "spread", team="West Virginia Mountaineers", line=3.5, sd=15.5,
                           max_shift=1.0, key_numbers=(3, 7)) is None
    game = {"bookmakers": [_book(b, "New York Giants", "Washington Commanders", (-140, 120), 2.5, 44.5)
                           for b in "ABC"]}
    kw = dict(team="New York Giants", sd=13.5, max_shift=1.0, key_numbers=(3, 7))
    assert odds.fair_value(game, "spread", line=3.5, **kw) is None  # -2.5 -> -3.5 crosses 3
    ok = odds.fair_value(game, "spread", line=1.5, **kw)  # -2.5 -> -1.5 is fine
    assert ok and ok.book_lines == [2.5] and ok.max_shift == 1.0


def test_skip_reasons_say_started_or_too_far(sample):
    markets, games, books = sample
    now = datetime.now(timezone.utc)
    stats = Counter()
    sports.find_edges(markets, games, [NBA, NFL], max_days=1, stats=stats)
    assert stats["game more than 1 days out (--days)"] == 2  # both NFL markets, game in 50h
    later = Counter()
    sports.find_edges(markets, games, [NBA, NFL], now=now + timedelta(hours=7), stats=later)
    assert later["game already started"] == 3  # the three Denver markets


def test_college_names_kalshi_style():
    assert name_matches("Iowa State Cyclones", "Iowa St.")
    assert name_matches("St. John's Red Storm", "St. John's")
    assert name_matches("Saint Mary's Gaels", "St. Mary's")
    assert name_matches("Texas A&M Aggies", "Texas A&M")
    assert name_matches("North Carolina Tar Heels", "UNC")
    assert not name_matches("Kansas State Wildcats", "Kansas")  # different school
    assert not name_matches("Texas Tech Red Raiders", "Texas")
    assert not name_matches("Miami (OH) RedHawks", "Miami")


def test_college_game_from_vs_title_and_spread_text():
    ncaab = sports.LEAGUES["ncaab"]
    start = datetime(2026, 11, 14, 1, 0, tzinfo=timezone.utc).isoformat()  # Nov 13, 8pm ET
    books = [_book(b, "Kansas Jayhawks", "Iowa State Cyclones", (-180, 150), 4.5, 141.5) for b in "ABC"]
    games = [{"home_team": "Kansas Jayhawks", "away_team": "Iowa State Cyclones", "commence_time": start,
              "bookmakers": books},
             {"home_team": "Kansas State Wildcats", "away_team": "Army Knights", "commence_time": start,
              "bookmakers": []}]
    markets = [_market("KXNCAAMBGAME-26NOV13ISUKU-KU", "Iowa St. vs Kansas Winner?", "Kansas", ya=0.60),
               _market("KXNCAAMBSPREAD-26NOV13ISUKU-KU4", "Kansas wins by over 4.5 points?", strike=4.5),
               _market("KXNCAAMBTOTAL-26NOV13ISUKU-141", "Iowa St. vs Kansas: Over 141.5 points?", strike=141.5)]
    stats = Counter()
    edges = sports.find_edges(markets, {"ncaab": games}, [ncaab], max_days=3,
                              now=datetime(2026, 11, 13, 12, tzinfo=timezone.utc), stats=stats)
    kinds = {(e.sm.kind, e.team) for e in edges}
    assert kinds == {("winner", "Kansas Jayhawks"), ("spread", "Kansas Jayhawks"), ("total", None)}
    assert not stats


def test_skip_odds_call_when_kalshi_has_no_games(sample):
    markets, _, _ = sample
    assert sports.kalshi_games_in_window(markets, NBA, max_days=3) == 3
    assert sports.kalshi_games_in_window(markets, NFL, max_days=1) == 0  # NFL game is ~50h out
    assert sports.kalshi_games_in_window(markets, sports.LEAGUES["ncaaf"], max_days=3) == 0


def test_bold_slip_one_leg_per_game_and_settles(tmp_path, sample):
    from kalshi_bot import tracker
    markets, games, _ = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    slip = sports.build_bold_slip(edges, legs=4)
    assert slip and len(slip.legs) == 3  # only 3 games in the sample
    assert len({e.sm.game_id for e in slip.legs}) == 3
    assert all(e.edge >= -0.02 and 0.3 <= e.win_prob <= 0.8 for e in slip.legs)
    assert slip.win_prob == pytest.approx(0.522 * 0.580 * 0.457, abs=0.002)
    assert sports.build_bold_slip(edges, legs=4, min_edge=0.04) is None  # not enough good legs

    assert tracker.record_bold_slip(slip, 5, tmp_path)
    assert not tracker.record_bold_slip(slip, 5, tmp_path)  # same open slip isn't logged twice
    first = slip.legs[0]
    losing = "no" if first.side == "YES" else "yes"
    assert tracker.settle(tmp_path, fetch={first.sm.market.ticker: losing}.get) == 1  # one leg lost = slip lost
    assert "BOLD slips: 1 logged, 1 settled" in tracker.scoreboard(tmp_path)


def test_safe_combo_and_crazy_tiers(tmp_path, sample):
    from kalshi_bot import tracker
    markets, games, books = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    picks = sports.choose_picks(edges, bankroll=1500, top_of_book=books.get)
    combo = sports.build_safe_combo(picks)
    assert combo and len(combo.legs) == 2 and all(e.edge > 0 for e in combo.legs)
    assert len({e.sm.game_id for e in combo.legs}) == 2
    assert sports.build_safe_combo(picks[:1]) is None  # a combo needs 2 games

    # CRAZY needs at least 6 games; the sample has 3.
    assert sports.build_bold_slip(edges, legs=7, min_legs=6) is None
    assert sports.build_bold_slip(edges, legs=7, min_legs=3)

    assert tracker.record_bold_slip(combo, 15, tmp_path, tier="safe combo")
    board = tracker.scoreboard(tmp_path)
    assert "SAFE COMBO slips: 1 logged, 0 settled" in board


def test_discord_message_cards(sample, monkeypatch):
    from kalshi_bot import discord
    markets, games, books = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    picks = sports.choose_picks(edges, bankroll=1500, top_of_book=books.get)
    slips = [("safe combo", sports.build_safe_combo(picks), 14.89),
             ("bold", sports.build_bold_slip(edges, legs=4), 5.0)]
    msg = discord.build_message(picks=picks, slips=slips, bankroll=1500, compared=6, min_edge=0.02, sample=True)
    titles = [e["title"] for e in msg["embeds"]]
    assert "SAMPLE" in titles[0]
    assert titles[1].startswith("🟢 SAFE 1") and titles[3].startswith("🔷 SAFE COMBO") and titles[4].startswith("🟠 BOLD")
    assert all(len(e["description"]) <= 4096 for e in msg["embeds"])
    assert "<t:" in msg["embeds"][1]["description"]  # shows in the viewer's time zone

    empty = discord.build_message(picks=[], slips=[], bankroll=1500, compared=0, min_edge=0.02)
    assert empty["embeds"][1]["title"] == "No SAFE picks right now"

    sent = []

    class R:
        status_code, text = 404, "Unknown Webhook"

    monkeypatch.setattr(discord.requests, "post", lambda url, json, timeout: sent.append(json) or R())
    url = "https://discord.com/api/webhooks/123/SECRETTOKEN"
    with pytest.raises(discord.DiscordError) as err:
        discord.send(url, msg)
    assert "SECRETTOKEN" not in str(err.value) and sent
    with pytest.raises(discord.DiscordError):
        discord.send("https://example.com/hook", msg)  # not a Discord webhook: never posted
    assert len(sent) == 1


def test_choppa_posts_results_and_scoreboard(tmp_path, sample):
    from kalshi_bot import discord, tracker
    markets, games, books = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    picks = sports.choose_picks(edges, bankroll=1500, top_of_book=books.get)
    bold = sports.build_bold_slip(edges, legs=4)
    tracker.record_sports_picks(picks, tmp_path)
    tracker.record_bold_slip(bold, 5, tmp_path, tier="bold")

    newly = []
    results = {p.edge.sm.market.ticker: "yes" for p in picks}  # DEN YES wins, 221 NO loses
    tracker.settle(tmp_path, fetch=results.get, newly=newly)
    assert sorted((n["label"], n["won"]) for n in newly) == [("BOLD", False), ("SAFE", False), ("SAFE", True)]
    again = []
    tracker.settle(tmp_path, fetch=results.get, newly=again)
    assert again == []  # each result is announced once

    summary = tracker.summary(tmp_path)
    assert summary["safe"]["settled"] == 2 and summary["safe"]["wins"] == 1
    assert summary["bold"]["settled"] == 1 and summary["bold"]["wins"] == 0

    msg = discord.build_message(picks=picks, slips=[("bold", bold, 5.0)], bankroll=1500, compared=6,
                                min_edge=0.02, settled=newly, summary=summary,
                                note="Paper-traded this run: 2 SAFE picks, BOLD.")
    assert msg["username"] == "Choppa" and "Choppa's picks" in msg["embeds"][0]["title"]
    assert "Paper-traded this run" in msg["embeds"][0]["description"]
    titles = [e["title"] for e in msg["embeds"]]
    assert titles[-2:] == ["🧾 Paper trades that just settled", "📊 Scoreboard"]
    assert "✅" in msg["embeds"][-2]["description"] and "❌" in msg["embeds"][-2]["description"]
    assert "Won 1" in msg["embeds"][-1]["description"]

    board = discord.scoreboard_message(summary, [], name="Chop")
    assert board["username"] == "Chop" and board["embeds"][0]["title"] == "📊 Scoreboard"
    assert discord.scoreboard_message({}, [])["embeds"][0]["description"] == "No paper trades logged yet."


def test_safe_picks_skip_long_shots():
    # Boston College at +1200 / Notre Dame at -5000: fair chance about 4.8%, Kalshi asks 2 cents.
    game = {"home_team": "Notre Dame Fighting Irish", "away_team": "Boston College Eagles",
            "commence_time": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
            "bookmakers": [{"title": b, "markets": [{"key": "h2h", "outcomes": [
                {"name": "Boston College Eagles", "price": 1200},
                {"name": "Notre Dame Fighting Irish", "price": -5000}]}]} for b in "ABCD"]}
    date = (datetime.now(timezone.utc) + timedelta(days=2)).astimezone(sports.EASTERN).strftime("%y%b%d").upper()
    m = _market(f"KXNCAAFGAME-{date}BCND-BC", "Boston College at Notre Dame Winner?", "Boston College",
                ya=0.02, yb=0.01)
    edges = sports.find_edges([m], {"ncaaf": [game]}, [sports.LEAGUES["ncaaf"]])
    assert edges[0].side == "YES" and edges[0].edge > 0.02 and edges[0].win_prob < 0.06
    stats = Counter()
    assert sports.choose_picks(edges, bankroll=1500, stats=stats) == []
    assert any("long shot" in k for k in stats)
    assert len(sports.choose_picks(edges, bankroll=1500, min_prob=0.01, max_prob=0.99)) == 1


def test_sharp_slip_uses_exact_line_legs_only(sample):
    from kalshi_bot import discord
    markets, games, _ = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    bold = sports.build_bold_slip(edges, legs=4)
    assert any(e.fair.max_shift > 0 for e in bold.legs)  # the Under 221.5 leg was nudged 1 pt
    sharp = sports.build_bold_slip(edges, legs=4, exact_only=True, min_legs=2)
    assert sharp and all(e.fair.max_shift == 0 for e in sharp.legs)
    assert len({e.sm.game_id for e in sharp.legs}) == len(sharp.legs)
    assert "line nudged 1 pt" in discord.slip_card("bold", bold, 5)["description"]
    card = discord.slip_card("sharp", sharp, 5)
    assert card["title"].startswith("🔵 SHARP") and "nudged" not in card["description"].split("\n", 2)[2]


def test_slip_legs_floor_drops_weak_and_negative_legs(sample):
    markets, games, _ = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    loose = sports.slip_legs(edges, limit=4)
    tight = sports.slip_legs(edges, limit=4, min_edge=sports.SLIP_MIN_EDGE)
    assert len(loose) == 3 and min(e.edge for e in loose) < 0  # the old rule let a negative leg in
    assert len(tight) == 2 and all(e.score >= 0.01 for e in tight)
    assert len({e.sm.game_id for e in tight}) == 2
    # A nudged line is judged on its marked-down score, so it needs more than a raw 1 cent.
    nudged = next(e for e in tight if e.fair.max_shift)
    assert nudged.edge - sports.NUDGE_PENALTY * nudged.fair.max_shift >= 0.01
    assert sports.slip_legs(edges, limit=4, min_edge=nudged.edge) != tight


def test_fill_slip_needs_real_legs_and_marks_filler(sample):
    markets, games, _ = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    slip, real = sports.fill_slip(edges, legs=3)  # default filler floor is 0: the -1.2 cent leg can't fill
    assert slip is None and len(real) == 2
    slip, real = sports.fill_slip(edges, legs=3, filler_edge=-0.02)
    assert slip and len(slip.legs) == 3 and slip.real_legs == 2 and len(slip.filler) == 1
    assert [e.sm.market.ticker in slip.filler for e in slip.legs] == [False, False, True]  # real legs first
    assert sports.fill_slip(edges, legs=3, filler_edge=-0.02, min_real=3)[0] is None
    best = sports.build_best2(edges)
    assert best and [e.sm.market.ticker for e in best.legs] == [e.sm.market.ticker for e in real]
    assert sports.build_best2(edges, min_edge=0.03) is None  # only one leg that strong


def test_legs_name_the_kalshi_market_and_which_side_to_buy(sample):
    """Kalshi only lists "Over X" and "Team wins by over X", so an Under or an underdog bet
    is a NO on a market whose name says the opposite. Cards spell that out."""
    from kalshi_bot import discord
    markets, games, _ = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    under = next(e for e in edges if e.bet == "Under 221.5 total points")
    assert under.side == "NO" and under.kalshi_order == 'NO on "Over 221.5 points scored"'
    leg = discord._leg(under)
    assert "**Under 221.5 total points**" in leg and 'On Kalshi: buy **NO on "Over 221.5 points scored"** @ $' in leg
    winner = next(e for e in edges if e.bet == "Denver Nuggets to win")
    assert winner.kalshi_order == 'YES on "Denver"'
    dog = next(e for e in edges if e.sm.kind == "spread" and e.side == "NO")
    assert dog.bet.startswith("Oklahoma City Thunder +3.5") and dog.kalshi_order == 'NO on "Denver wins by over 3.5 Points"'
    # No name from Kalshi: build the same wording from the line.
    under.sm.market.title = ""
    assert under.kalshi_order == 'NO on "Over 221.5 points scored"'
