"""Tests for the tune-up: stricter fair prices, held paper trades, the line check, void
results, Discord post splitting and problem reports, the setup check, and a full
scheduled-style run with every network call faked."""

import csv
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from kalshi_bot import discord, doctor, kalshi, odds, sports, state, tracker
from kalshi_bot.kalshi import TopOfBook
from kalshi_bot.sizing import size_bet
from tests.test_sports import _book, _market

SAMPLE = Path(__file__).parent.parent / "sample_data" / "sports.json"
NBA, NFL = sports.LEAGUES["nba"], sports.LEAGUES["nfl"]
WEBHOOK = "https://discord.com/api/webhooks/123/SECRETTOKEN99"


@pytest.fixture
def sample():
    raw, games, books = sports.load_sample(SAMPLE)
    return kalshi.parse_markets(raw), games, books


def _rows(path):
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


# --- fair prices --------------------------------------------------------------------

def test_exact_line_books_are_preferred_over_nudged_ones():
    books = [_book(b, "Denver Nuggets", "OKC", (-150, 130), 3.5, 228.5) for b in "ABC"]
    books += [_book(b, "Denver Nuggets", "OKC", (-150, 130), 4.5, 228.5) for b in "DE"]
    fair = odds.fair_value({"bookmakers": books}, "spread", team="Denver Nuggets", line=3.5, sd=12, max_shift=2)
    assert fair.books == 3 and fair.max_shift == 0 and fair.prob == pytest.approx(0.5)
    # With only two books at the exact line, the nudged ones are still needed.
    mixed = odds.fair_value({"bookmakers": books[1:]}, "spread", team="Denver Nuggets", line=3.5, sd=12, max_shift=2)
    assert mixed.books == 4 and mixed.max_shift == 1
    assert mixed.book_range > 0 and fair.book_range == 0


def test_nudged_lines_need_more_edge(sample):
    markets, games, books = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    under = next(e for e in edges if e.sm.market.ticker.endswith("-221") and e.side == "NO")
    den = next(e for e in edges if e.sm.market.ticker.endswith("-DEN") and e.side == "YES")
    assert under.edge > den.edge  # the bigger raw edge...
    assert under.score == pytest.approx(under.edge - sports.NUDGE_PENALTY)  # ...but its line was moved a point
    assert edges[0] is den and den.score == den.edge
    picks = sports.choose_picks(edges, bankroll=1500, min_edge=0.035, top_of_book=books.get)
    assert [p.edge.sm.market.ticker[-3:] for p in picks] == ["DEN"]


def test_price_limit_says_how_far_the_price_can_move(sample):
    markets, games, books = sample
    picks = sports.choose_picks(sports.find_edges(markets, games, [NBA, NFL]), bankroll=1500, top_of_book=books.get)
    den = picks[0]
    assert den.edge.price == 0.53 and den.max_price == 0.54  # at $0.55 the edge is under 2 cents
    assert picks[1].max_price == picks[1].edge.price  # the nudged under has no room


def test_suspiciously_big_edges_are_flagged_and_kept_small():
    start = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
    game = {"home_team": "Denver Nuggets", "away_team": "Oklahoma City Thunder", "commence_time": start,
            "bookmakers": [_book(b, "Denver Nuggets", "Oklahoma City Thunder", (-150, 130), 3.5, 228.5) for b in "ABCD"]}
    date = (datetime.now(timezone.utc) + timedelta(hours=5)).astimezone(sports.EASTERN).strftime("%y%b%d").upper()
    m = _market(f"KXNBAGAME-{date}OKCDEN-DEN", "Oklahoma City at Denver Winner?", "Denver", ya=0.42, yb=0.40)
    edges = sports.find_edges([m], {"nba": [game]}, [NBA])
    book = {m.ticker: TopOfBook(0.42, 500, 0.60, 500)}
    pick = sports.choose_picks(edges, bankroll=1500, top_of_book=book.get)[0]
    assert pick.edge.suspect and pick.edge.edge > sports.SUSPECT_EDGE
    assert pick.max_stake == 15  # 4 books at the exact line would normally mean the 2% cap
    assert "Unusually big edge" in discord.pick_card(1, pick, 1500)["description"]
    assert sports.build_bold_slip(edges, legs=4, min_legs=1) is None  # never a slip leg


def test_games_about_to_start_are_skipped(sample):
    markets, games, _ = sample
    stats = Counter()
    soon = datetime.now(timezone.utc) + timedelta(hours=6) - timedelta(minutes=3)  # Denver tips in 3 minutes
    sports.find_edges(markets, games, [NBA, NFL], now=soon, stats=stats)
    assert stats["game starts in under 5 minutes"] == 3


# --- held paper trades ---------------------------------------------------------------

def test_held_trades_are_not_picked_again_and_count_toward_caps(tmp_path, sample):
    markets, games, books = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    first = sports.choose_picks(edges, bankroll=1500, top_of_book=books.get)
    assert tracker.record_sports_picks(first, tmp_path) == 2
    held = tracker.open_trades(tmp_path)["safe"]
    assert {r["ticker"][-3:] for r in held} == {"DEN", "221"}

    stats = Counter()
    again = sports.choose_picks(edges, bankroll=1500, top_of_book=books.get, held=held, stats=stats)
    assert again == []
    assert stats["already an open paper trade from an earlier run"] == 2
    assert stats["already have a pick of this type on this game"] == 1  # NO on OKC = Denver again

    assert sports.ticker_game(held[0]["ticker"])[1] in ("winner", "total")
    assert sports.ticker_game("KXFED-26DEC-H0") is None


def test_total_open_exposure_is_capped(sample):
    markets, games, books = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    stats = Counter()
    capped = sports.choose_picks(edges, bankroll=1500, top_of_book=books.get, max_open_pct=0.01, stats=stats)
    assert sum(p.sizing.cost for p in capped) <= 15
    assert capped[0].sizing.limited_by == "open-trades cap"
    full = [{"ticker": "KXNBAGAME-26JAN01AAABBB-AAA", "side": "YES", "cost": "300"}]
    assert sports.choose_picks(edges, bankroll=1500, top_of_book=books.get, held=full, max_open_pct=0.2) == []
    assert size_bet(0.6, 0.5, bankroll=1500, kelly_mult=0.25, max_stake=30, available=None,
                    open_room=5).limited_by == "open-trades cap"


# --- line check, slips and void results ------------------------------------------------

def test_line_check_compares_later_looks_with_the_entry(tmp_path, sample):
    markets, games, books = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    picks = sports.choose_picks(edges, bankroll=1500, top_of_book=books.get)
    tracker.record_sports_picks(picks, tmp_path)
    now = datetime.now(timezone.utc)

    assert tracker.record_marks(edges, tmp_path, now=now + timedelta(minutes=5)) == 2
    assert "line_check" not in tracker.summary(tmp_path)["safe"]  # too soon to mean anything

    # Two hours later Kalshi has moved toward Denver: bid/ask 55/57 instead of 51/53.
    for m in markets:
        if m.ticker.endswith("OKCDEN-DEN"):
            m.yes_bid, m.yes_ask = 0.55, 0.57
    later = sports.find_edges(markets, games, [NBA, NFL])
    assert tracker.record_marks(later, tmp_path, now=now + timedelta(hours=2)) == 2
    check = tracker.summary(tmp_path)["safe"]["line_check"]
    assert check["n"] == 2 and check["marked"] == 2 and check["moved_our_way"] == 1
    assert check["avg_move"] == pytest.approx(0.02)  # +4 cents on one, 0 on the other
    assert check["edge_later"] == pytest.approx(check["edge_then"], abs=0.001)  # the books didn't move
    den = next(r for r in tracker.open_trades(tmp_path)["safe"] if r["ticker"].endswith("-DEN"))
    assert float(den["entry_mark"]) == pytest.approx(0.52) and float(den["last_mark"]) == pytest.approx(0.56)
    assert "Line check" in discord.scoreboard_card(tracker.summary(tmp_path))["description"]
    assert "Line check on 2 picks" in tracker.scoreboard(tmp_path)


def test_one_fun_slip_per_tier_per_day(tmp_path, sample):
    markets, games, _ = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    now = datetime.now(timezone.utc)
    three, two = sports.build_bold_slip(edges, legs=4), sports.build_bold_slip(edges, legs=2, min_legs=2)
    assert tracker.record_bold_slip(three, 5, tmp_path, tier="bold", now=now)
    assert not tracker.record_bold_slip(two, 5, tmp_path, tier="bold", now=now)  # different legs, same day
    assert tracker.record_bold_slip(two, 2, tmp_path, tier="crazy", now=now)  # another tier is fine
    assert tracker.record_bold_slip(two, 5, tmp_path, tier="bold", now=now + timedelta(days=1))
    assert tracker.record_bold_slip(two, 9, tmp_path, tier="safe combo", now=now)  # combos aren't limited...
    assert not tracker.record_bold_slip(two, 9, tmp_path, tier="safe combo", now=now)  # ...except exact repeats
    assert tracker.open_trades(tmp_path)["slips"] == {"bold": 2, "crazy": 1, "safe combo": 1}


def test_void_and_never_settled_trades_stop_counting_as_open(tmp_path, sample):
    markets, games, books = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    picks = sports.choose_picks(edges, bankroll=1500, top_of_book=books.get)
    tracker.record_sports_picks(picks, tmp_path)
    tracker.record_bold_slip(sports.build_bold_slip(edges, legs=4), 5, tmp_path, tier="bold")
    den, under = (p.edge.sm.market.ticker for p in picks)

    # Kalshi settles Denver's game at 50 cents a side (no winner); the under never settles.
    newly = []
    assert tracker.settle(tmp_path, fetch={den: "0.5000"}.get, newly=newly) == 1
    assert newly[0]["label"] == "SAFE" and newly[0]["void"] and not newly[0]["won"]
    row = next(r for r in _rows(tmp_path / "sports_trades.csv") if r["ticker"] == den)
    assert row["result"] == "void"
    assert float(row["pnl"]) == pytest.approx(0.5 * int(row["contracts"]) - float(row["cost"]))
    assert tracker.open_trades(tmp_path)["slips"] == {"bold": 1}  # the slip waits on its other legs

    assert tracker.settle(tmp_path, fetch={}.get) == 0  # the under is still waiting...
    month_later = datetime.now(timezone.utc) + timedelta(days=30)
    late = []
    assert tracker.settle(tmp_path, fetch={}.get, newly=late, now=month_later) == 2  # ...but not forever
    assert sorted(n["label"] for n in late) == ["BOLD", "SAFE"]  # no leg lost, so the slip is void too
    assert all(n["void"] and n["pnl"] == 0 for n in late)
    card = discord.results_card(newly + late)["description"]
    assert "⚪" in card and "0 won, 0 lost, 3 void" in card
    board = tracker.summary(tmp_path)
    assert board["safe"]["open"] == 0 and board["safe"]["settled"] == 0 and board["safe"]["void"] == 2
    assert board["bold"]["void"] == 1 and board["bold"]["open"] == 0
    assert tracker.open_trades(tmp_path) == {"safe": [], "slips": {}, "at_risk": 0}
    assert "2 void" in tracker.scoreboard(tmp_path)


def test_a_lost_leg_beats_a_void_leg(tmp_path, sample):
    markets, games, _ = sample
    slip = sports.build_bold_slip(sports.find_edges(markets, games, [NBA, NFL]), legs=4)
    tracker.record_bold_slip(slip, 5, tmp_path)
    a, b = slip.legs[0], slip.legs[1]
    losing = "no" if b.side == "YES" else "yes"
    newly = []
    tracker.settle(tmp_path, fetch={a.sm.market.ticker: "void", b.sm.market.ticker: losing}.get, newly=newly)
    assert newly == [{"label": "BOLD", "text": newly[0]["text"], "won": False, "void": False, "pnl": -5.0}]


def test_fetch_result_reads_no_winner_settlements(monkeypatch):
    replies = {"A": {"result": "yes"}, "B": {"result": "", "status": "active"},
               "C": {"result": "scalar", "settlement_value_dollars": "0.5000"},
               "D": {"result": "", "status": "finalized"}}
    monkeypatch.setattr(tracker, "_get_with_retry", lambda url, *a, **k: {"market": replies[url[-1]]})
    assert [tracker.fetch_result(t) for t in "ABCD"] == ["yes", None, "0.5000", "void"]


def test_old_csv_files_without_the_new_columns_still_work(tmp_path):
    old = ["logged_at", "ticker", "league", "game", "starts", "bet_type", "bet", "side", "price", "contracts",
           "fee", "cost", "fair_prob", "edge", "books", "line_shift", "limited_by", "result", "pnl"]
    with (tmp_path / "sports_trades.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=old)
        writer.writeheader()
        writer.writerow(dict(zip(old, ["2026-11-12T08:15:00+00:00", "KXNBAGAME-26NOV12OKCDEN-DEN", "NBA",
                                       "Oklahoma City Thunder at Denver Nuggets", "2026-11-13T02:00:00+00:00",
                                       "winner", "Denver Nuggets to win", "YES", "0.53", "28", "0.49", "15.33",
                                       "0.5826", "0.0352", "4", "0.0", "max stake", "", ""])))
    held = tracker.open_trades(tmp_path)
    assert held["at_risk"] == 15.33 and discord.open_card(held, 1500)
    assert tracker.settle(tmp_path, fetch={"KXNBAGAME-26NOV12OKCDEN-DEN": "yes"}.get,
                          now=datetime(2026, 11, 13, 6, tzinfo=timezone.utc)) == 1
    row = _rows(tmp_path / "sports_trades.csv")[0]
    assert row["result"] == "won" and row["last_fair"] == ""  # new columns added, left blank
    assert tracker.summary(tmp_path)["safe"]["wins"] == 1


# --- Discord ------------------------------------------------------------------------------

class Reply:
    def __init__(self, status=204, body=None, text=""):
        self.status_code, self.body, self.text, self.headers = status, body or {}, text, {}

    def json(self):
        return self.body


def test_long_posts_are_split_and_nothing_is_dropped(monkeypatch):
    embeds = [{"title": f"card {i}", "description": "x" * 900} for i in range(14)]
    posts = discord.split_message({"username": "Choppa", "content": "headline", "embeds": embeds})
    assert len(posts) == 3  # 6000 characters of card text per post
    assert all(len(p["embeds"]) <= 10 and sum(discord._size(e) for e in p["embeds"]) <= 6000 for p in posts)
    assert [e["title"] for p in posts for e in p["embeds"]] == [f"card {i}" for i in range(14)]
    assert posts[0]["content"] == "headline" and "content" not in posts[1]
    assert all(p["username"] == "Choppa" for p in posts)
    assert len(discord.split_message({"embeds": [{"title": "t", "description": "d"}] * 12})) == 2  # 10 per post

    sent, naps = [], []
    monkeypatch.setattr(discord.requests, "post", lambda url, json, timeout: sent.append(json) or Reply())
    monkeypatch.setattr(discord.time, "sleep", naps.append)
    assert discord.send(WEBHOOK, {"username": "Choppa", "embeds": embeds}) == 3
    assert len(sent) == 3 and len(naps) == 2


def test_discord_slow_down_reply_is_retried(monkeypatch):
    replies = iter([Reply(429, {"retry_after": 0.5}), Reply(429, {"retry_after": 700}), Reply(204)])
    naps = []
    monkeypatch.setattr(discord.requests, "post", lambda url, json, timeout: next(replies))
    monkeypatch.setattr(discord.time, "sleep", naps.append)
    assert discord.send(WEBHOOK, {"embeds": [{"title": "t"}]}) == 1
    assert naps == [0.5, 0.7]  # the second answer was in milliseconds

    monkeypatch.setattr(discord.requests, "post", lambda url, json, timeout: Reply(429))
    with pytest.raises(discord.DiscordError, match="rate limiting"):
        discord.send(WEBHOOK, {"embeds": [{"title": "t"}]})


def test_secrets_never_reach_discord(monkeypatch):
    monkeypatch.setenv("ODDS_API_KEY", "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    leaky = ("HTTPSConnectionPool: /v4/sports?apiKey=0123456789abcdef0123456789abcdef&regions=us "
             f"and {WEBHOOK} and token SECRETTOKEN99 and apikey=OTHERKEY and sk-ant-abc123def456")
    clean = discord.scrub(leaky)
    for secret in ("0123456789abcdef", "SECRETTOKEN99", "OTHERKEY", "sk-ant-abc123"):
        assert secret not in clean
    sent = []
    monkeypatch.setattr(discord.requests, "post", lambda url, json, timeout: sent.append(json) or Reply())
    discord.send(WEBHOOK, discord.crash_message(leaky))
    assert "SECRETTOKEN99" not in str(sent) and "0123456789abcdef" not in str(sent)
    assert "hit an error" in sent[0]["content"]


def test_message_has_headline_problems_and_open_trades(tmp_path, sample):
    markets, games, books = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    picks = sports.choose_picks(edges, bankroll=1500, top_of_book=books.get)
    tracker.record_sports_picks(picks, tmp_path)
    tracker.record_marks(edges, tmp_path)
    still_open = tracker.open_trades(tmp_path)
    bold = sports.build_bold_slip(edges, legs=4)

    msg = discord.build_message(picks=picks, slips=[("bold", bold, 5.0)], bankroll=1500, compared=6, min_edge=0.02,
                                open_trades=still_open, credits=412, mention="@everyone",
                                summary=tracker.summary(tmp_path))
    assert msg["content"] == "@everyone 🟢 2 new SAFE picks · 1 slip"
    assert "412 sportsbook-odds credits left" in msg["embeds"][0]["description"]
    titles = [e["title"] for e in msg["embeds"]]
    assert titles[-2:] == ["📂 Open paper trades", "📊 Scoreboard"]
    held = msg["embeds"][-2]["description"]
    assert "Denver Nuggets to win" in held and "Kalshi now $0.52" in held and "starts <t:" in held
    assert "at risk (2.6% of bankroll) · 2 SAFE picks" in held
    assert "Still a pick up to **$0.54**" in msg["embeds"][1]["description"]
    assert "First game starts <t:" in discord.slip_card("bold", bold, 5)["description"]
    assert "bankroll would be $1,500.00" in msg["embeds"][-1]["description"]

    # A later run with nothing new: the earlier picks are still shown as open.
    quiet = discord.build_message(picks=[], slips=[], bankroll=1500, compared=6, min_edge=0.02,
                                  open_trades=still_open, mention="@everyone")
    assert quiet["content"] == "No new SAFE picks"  # no ping when there's nothing new
    assert quiet["embeds"][1]["title"] == "No new SAFE picks right now"
    assert "2 earlier picks still open" in quiet["embeds"][1]["description"]

    # A run where nothing could be compared says why, instead of "that's normal".
    broken = discord.build_message(picks=[], slips=[], bankroll=1500, compared=0, min_edge=0.02,
                                   problems=["NBA: The Odds API says you're out of credits or sending too fast."])
    assert [e["title"] for e in broken["embeds"]] == ["🏀🏈 Choppa's picks", "⚠️ Heads up"]
    assert "out of credits" in broken["embeds"][1]["description"] and "heads-up" in broken["content"]


# --- setup check -----------------------------------------------------------------------------

def test_setup_check_reports_each_part(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("ODDS_API_KEY=x\n")
    monkeypatch.setattr(kalshi, "_get_with_retry", lambda *a, **k: {"markets": []})
    monkeypatch.setattr(odds, "fetch_credits", lambda key: 412)
    monkeypatch.setattr(discord, "check_webhook", lambda url: "Kalshi Picks")
    monkeypatch.setattr(doctor, "check_schedule", lambda **_: (doctor.OK, "Automatic runs: scheduled."))
    env = {"ODDS_API_KEY": "KEY12345678", "DISCORD_WEBHOOK_URL": WEBHOOK}
    results = doctor.run(tmp_path, tmp_path / "output", env=env)
    text = doctor.report(results)
    assert all(status != doctor.BAD for status, _ in results)
    assert "412 credits left this month" in text and "about 34 runs" in text
    assert 'named "Kalshi Picks"' in text and "KEY12345678" not in text and "SECRETTOKEN99" not in text

    def down(*a, **k):
        raise kalshi.requests.ConnectionError("no network")

    def rejected(key):
        raise odds.OddsAPIError("The Odds API rejected the key. Check ODDS_API_KEY in your .env file.")

    monkeypatch.setattr(kalshi, "_get_with_retry", down)
    monkeypatch.setattr(odds, "fetch_credits", rejected)
    bad = doctor.run(tmp_path, tmp_path / "output", env={"ODDS_API_KEY": "KEY12345678"})
    assert sum(status == doctor.BAD for status, _ in bad) == 2
    assert "2 thing(s) need fixing" in doctor.report(bad)
    assert any(status == doctor.WARN and "DISCORD_WEBHOOK_URL" in line for status, line in bad)


def test_credit_and_webhook_checks_cost_nothing_and_hide_secrets(monkeypatch):
    calls = []

    class R:
        status_code, headers = 200, {"x-requests-remaining": "388"}

        def json(self):
            return {"name": "Kalshi Picks"}

    monkeypatch.setattr(odds.requests, "get", lambda url, params, timeout: calls.append(url) or R())
    assert odds.fetch_credits("SECRET") == 388 and calls == [odds.SPORTS_URL]  # the free endpoint
    assert odds.credits_left("412.0") == 412 and odds.credits_left(None) is None

    monkeypatch.setattr(discord.requests, "get", lambda url, timeout: R())
    assert discord.check_webhook(WEBHOOK) == "Kalshi Picks"

    def boom(*a, **k):
        raise discord.requests.ConnectionError(WEBHOOK)
    monkeypatch.setattr(discord.requests, "get", boom)
    with pytest.raises(discord.DiscordError) as err:
        discord.check_webhook(WEBHOOK)
    assert "SECRETTOKEN99" not in str(err.value)


# --- a whole run, the way the schedule does it --------------------------------------------------

@pytest.fixture
def live(tmp_path, monkeypatch):
    """main.py wired to the sample data through fake network calls. Returns (main, posts,
    results, raw): `posts` collects what would go to Discord, `results` maps a ticker to
    its result, and `raw` is the list of open Kalshi markets (edit it to end a game)."""
    import main

    raw, games, books = sports.load_sample(SAMPLE)
    posts: list[dict] = []
    results: dict[str, str] = {}
    by_sport = {league.odds_sport: games.get(key, []) for key, league in sports.LEAGUES.items()}

    def kalshi_get(url, *a, **k):
        return {"market": {"result": results.get(url.rsplit("/", 1)[-1], ""), "status": "active"}}

    monkeypatch.setattr(main, "OUTPUT", tmp_path)
    monkeypatch.setattr(kalshi, "fetch_series_markets", lambda series: [m for m in raw if m["ticker"].startswith(series + "-")])
    monkeypatch.setattr(kalshi, "fetch_top_of_book", lambda ticker: books.get(ticker))
    monkeypatch.setattr(odds, "fetch_odds", lambda sport, key, **k: (by_sport[sport], "497"))
    monkeypatch.setattr(tracker, "_get_with_retry", kalshi_get)
    monkeypatch.setattr(discord.requests, "post", lambda url, json, timeout: posts.append(json) or Reply())
    monkeypatch.setattr(discord.time, "sleep", lambda s: None)
    monkeypatch.setattr(main, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("ODDS_API_KEY", "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    monkeypatch.delenv("DISCORD_MENTION", raising=False)
    monkeypatch.delenv("CHOPPA_NAME", raising=False)
    monkeypatch.setattr(sys, "argv", ["main.py", "--sports"])
    return main, posts, results, raw


def _titles(posts):
    return [e["title"] for p in posts for e in p["embeds"]]


def test_scheduled_style_runs_end_to_end(live, tmp_path, capsys, monkeypatch):
    main, posts, results, raw = live
    # The sample slate is small, so let BOLD run on 3 near-fair legs as it did before the leg floor.
    monkeypatch.setattr(sys, "argv", ["main.py", "--sports", "--bold-legs", "3", "--slip-min-edge", "-0.02"])

    assert main.main() == 0
    assert posts[0]["content"] == "🟢 2 new SAFE picks · 2 slips" and posts[0]["username"] == "Choppa"
    first = _titles(posts)
    assert first[0] == "🏀🏈 Choppa's picks" and first[1].startswith("🟢 SAFE 1") and first[2].startswith("🟢 SAFE 2")
    assert first[-2:] == ["📂 Open paper trades", "📊 Scoreboard"]
    header = posts[0]["embeds"][0]["description"]
    assert "Paper-traded this run: 2 SAFE picks, BEST 2, BOLD." in header and "497 sportsbook-odds credits" in header
    assert len(_rows(tmp_path / "sports_trades.csv")) == 2 and len(_rows(tmp_path / "bold_slips.csv")) == 2
    assert state.load(tmp_path)["odds_credits"] == 497

    # Second run a moment later: nothing is recommended or logged twice.
    posts.clear()
    assert main.main() == 0
    assert posts[0]["content"] == "No new SAFE picks · 2 slips"  # BEST 2 and BOLD are still shown, not re-logged
    assert "No new SAFE picks right now" in _titles(posts) and "📂 Open paper trades" in _titles(posts)
    assert len(_rows(tmp_path / "sports_trades.csv")) == 2 and len(_rows(tmp_path / "bold_slips.csv")) == 2
    assert "already an open paper trade from an earlier run" in capsys.readouterr().out

    # The NBA games finish (Denver wins, the total goes over) and leave Kalshi's open list.
    for row in _rows(tmp_path / "sports_trades.csv"):
        results[row["ticker"]] = "yes"
    raw[:] = [m for m in raw if m["ticker"].startswith("KXNFL")]
    posts.clear()
    assert main.main() == 0
    assert posts[0]["content"] == "No new SAFE picks · 4 results in"  # 2 picks and 2 slips
    assert _titles(posts) == ["🏀🏈 Choppa's picks", "No SAFE picks right now", "⏸️ Slips sitting out",
                              "🧾 Paper trades that just settled", "📊 Scoreboard"]
    settled = posts[0]["embeds"][3]["description"]
    assert "✅ **SAFE** · Denver Nuggets to win" in settled and "❌ **SAFE** · Under 221.5" in settled
    assert "1 won, 3 lost" in settled
    board = tracker.summary(tmp_path)
    assert board["safe"]["settled"] == 2 and board["safe"]["open"] == 0 and board["bold"]["wins"] == 0
    assert board["overall"]["at_risk"] == 0
    assert all(len(p["embeds"]) <= 10 and sum(discord._size(e) for e in p["embeds"]) <= 6000 for p in posts)

    posts.clear()
    monkeypatch.setattr(sys, "argv", ["main.py", "--scoreboard"])
    assert main.main() == 0  # results are only announced once
    assert _titles(posts) == ["📊 Scoreboard"] and "Won 1" in posts[0]["embeds"][0]["description"]


def test_a_crash_is_reported_to_discord_without_secrets(live, monkeypatch, capsys):
    main, posts, _, _ = live

    def boom(*a, **k):
        raise RuntimeError(f"bad reply from https://x.test/?apiKey=0123456789abcdef0123456789abcdef via {WEBHOOK}")

    monkeypatch.setattr(sports, "find_edges", boom)
    assert main.main() == 1
    assert len(posts) == 1 and "hit an error" in posts[0]["content"]
    card = posts[0]["embeds"][0]["description"]
    assert "RuntimeError" in card and "Where: main.py:" in card  # enough to debug from a screenshot
    everything = str(posts) + capsys.readouterr().out
    assert "0123456789abcdef" not in everything and "SECRETTOKEN99" not in everything


def test_odds_feed_trouble_shows_up_in_the_post(live, monkeypatch):
    main, posts, _, _ = live

    def out_of_credits(sport, key, **k):
        raise odds.OddsAPIError("The Odds API says you're out of credits or sending too fast. "
                                "The free tier resets monthly.")

    monkeypatch.setattr(odds, "fetch_odds", out_of_credits)
    assert main.main() == 0
    assert _titles(posts) == ["🏀🏈 Choppa's picks", "⚠️ Heads up"]
    assert "NBA: The Odds API says you're out of credits" in posts[0]["embeds"][1]["description"]
    assert "heads-up" in posts[0]["content"]


def test_default_run_skips_slips_without_enough_good_legs(live, capsys):
    """The small sample slate has 2 real legs and nothing else at fair or better, so BOLD
    can't fill up: it sits out, says so in Discord, and isn't paper-traded."""
    main, posts, results, raw = live
    assert main.main() == 0
    assert posts[0]["content"] == "🟢 2 new SAFE picks · 1 slip"  # BEST 2: the two SAFE picks stacked
    card = next(e for p in posts for e in p["embeds"] if e["title"] == "⏸️ Slips sitting out")
    text = card["description"]
    assert "within 2¢" in text and "**BOLD** · 2 real legs, needs 4 legs in all" in text
    assert "Real legs found:" in text and "Kansas City Chiefs" not in text  # the -1.2¢ leg is out
    assert "Paper-traded this run: 2 SAFE picks, BEST 2." in posts[0]["embeds"][0]["description"]
    assert "BOLD: sitting out. Needs 4 games" in capsys.readouterr().out


def test_filler_tops_up_a_slip_and_best2_posts_alone(live, monkeypatch):
    """With filler allowed down to -2 cents, 3-leg BOLD fills with one tagged filler leg.
    BEST 2 stacks the two SAFE picks; on the second run they're already held, and BEST 2
    still shows the same two real legs without logging them again."""
    main, posts, results, raw = live
    monkeypatch.setattr(sys, "argv", ["main.py", "--sports", "--bold-legs", "3", "--slip-filler-edge", "-0.02"])
    assert main.main() == 0
    bold = next(e for p in posts for e in p["embeds"] if e["title"] == "🟠 BOLD · 3 legs")["description"]
    assert "**2 of 3 legs have a real edge.**" in bold
    assert bold.count("⚪ filler\n") == 1 and "**Kansas City Chiefs to win** · ⚪ filler" in bold
    assert "✌️ BEST 2 · 2 legs" in _titles(posts)
    best = next(e for p in posts for e in p["embeds"] if e["title"] == "✌️ BEST 2 · 2 legs")["description"]
    assert "filler" not in best and "Denver Nuggets to win" in best and "Under 221.5" in best
    assert "BEST 2" in posts[0]["embeds"][0]["description"]  # paper-traded

    posts.clear()
    assert main.main() == 0
    assert "✌️ BEST 2 · 2 legs" in _titles(posts)

    # --no-filler: BOLD sits out again.
    posts.clear()
    monkeypatch.setattr(sys, "argv", ["main.py", "--sports", "--bold-legs", "3", "--slip-filler-edge", "-0.02",
                                      "--no-filler"])
    assert main.main() == 0
    assert "🟠 BOLD · 3 legs" not in _titles(posts) and "⏸️ Slips sitting out" in _titles(posts)


def test_slip_below_the_bar_is_shown_with_a_warning_and_tracked_apart(live, capsys, monkeypatch):
    """A 3-leg BOLD on the sample slate has 2 real legs and one priced worse than fair. It
    used to sit out; now it posts with a warning and weak-leg tag, and is scored on its own line."""
    main, posts, results, raw = live
    monkeypatch.setattr(sys, "argv", ["main.py", "--sports", "--bold-legs", "3"])
    assert main.main() == 0
    card = next(e for p in posts for e in p["embeds"] if e["title"] == "🟠 BOLD · 3 legs · ⚠️ below the bar")
    text = card["description"]
    assert text.startswith("⚠️ **Below the bar today:** only 2 of 3 legs have a real edge, 1 🔻 weak leg priced worse than fair.")
    assert "scored on its own scoreboard line" in text and "**Kansas City Chiefs to win** · 🔻 weak" in text
    assert "No leg is priced worse than fair" not in text
    header = posts[0]["embeds"][0]["description"]
    assert "Paper-traded this run: 2 SAFE picks, BEST 2. Tracked apart as below the bar: BOLD." in header
    bold_rows = [r for r in _rows(main.OUTPUT / "bold_slips.csv") if r["tier"] == "bold"]
    assert len(bold_rows) == 1 and bold_rows[0]["warned"] == "1"
    board = next(e for p in posts for e in p["embeds"] if e["title"] == "📊 Scoreboard")["description"]
    assert "⚠️ **BELOW THE BAR**" in board and "not counted in the overall P/L" in board
    assert "🟠 **BOLD**" not in board  # it doesn't count toward BOLD's own record
    opened = tracker.open_trades(main.OUTPUT)
    safe_cost = sum(float(r["cost"]) for r in opened["safe"])
    combo_stake = sum(float(r["stake"]) for r in _rows(main.OUTPUT / "bold_slips.csv") if not r["warned"])
    assert opened["slips"]["below the bar"] == 1 and opened["at_risk"] == round(safe_cost + combo_stake, 2)
    out = capsys.readouterr().out
    assert "BELOW THE BAR (2 real, 0 filler, 1 weak)" in out and "WEAK (worse than fair)" in out

    # --hide-weak-slips: back to sitting out, with the quality-bar explanation.
    posts.clear()
    monkeypatch.setattr(sys, "argv", ["main.py", "--sports", "--bold-legs", "3", "--hide-weak-slips"])
    assert main.main() == 0
    titles = _titles(posts)
    assert not any(t.startswith("🟠 BOLD") for t in titles) and "⏸️ Slips sitting out" in titles
    sitting = next(e for p in posts for e in p["embeds"] if e["title"] == "⏸️ Slips sitting out")["description"]
    assert "+0.5¢" in sitting and "**BOLD** · 2 real legs, needs 3 legs in all" in sitting

    # Every game finishes with our side losing: the warned BOLD shows up in the results with
    # its ⚠️, and its $5 loss stays out of the overall P/L.
    for m in raw:
        results[m["ticker"]] = "no"
    for row in _rows(main.OUTPUT / "sports_trades.csv"):
        results[row["ticker"]] = "yes" if row["side"] == "NO" else "no"
    raw[:] = []
    posts.clear()
    assert main.main() == 0
    settled = next(e for p in posts for e in p["embeds"] if e["title"] == "🧾 Paper trades that just settled")
    assert "**BOLD ⚠️**" in settled["description"]
    summary = tracker.summary(main.OUTPUT)
    assert summary["below the bar"]["settled"] == 1 and summary["below the bar"]["pnl"] == -5.0
    counted = [t for t in summary if t not in ("overall", "below the bar", "legs")]
    assert "best 2" in counted
    others = sum(summary[t]["pnl"] for t in counted)
    assert summary["overall"]["pnl"] == round(others, 2)


def test_shared_leg_note_and_retired_slips(live, capsys, monkeypatch):
    """When one leg carries several slips the header says so. SHARP, CRAZY and LUDICROUS
    are retired: their flags are gone, and none of their cards post."""
    main, posts, results, raw = live
    monkeypatch.setattr(sys, "argv", ["main.py", "--sports", "--bold-legs", "3"])
    assert main.main() == 0
    titles = _titles(posts)
    assert not any(t.startswith(("🔵", "🟣", "🚀", "🔷")) for t in titles)
    header = posts[0]["embeds"][0]["description"]
    assert "🔗" not in header  # only 2 slips share the legs; the note needs 3
    monkeypatch.setattr(sys, "argv", ["main.py", "--sports", "--crazy-legs", "3"])
    with pytest.raises(SystemExit):
        main.main()


def test_slip_with_no_real_leg_sits_out(sample):
    """A below-the-bar slip still needs one leg that beats fair; legs that are only at
    fair or worse are just paying Kalshi's combo markup."""
    markets, games, _ = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    assert sports.weak_slip(edges, legs=3, need=3)  # 2 real legs + 1 weak: shown with a warning
    assert sports.weak_slip(edges, legs=3, need=3, min_edge=0.5) is None  # nothing that good: sits out
    assert sports.weak_slip(edges, legs=3, need=3, min_edge=0.5, min_real=0)  # old behaviour on request


def test_slip_legs_are_tracked_and_scored_one_by_one(tmp_path, sample):
    """Every leg of a logged slip goes to slip_legs.csv once (a leg in two slips is one row
    listing both tiers), gets the line check, and settles on its own."""
    markets, games, books = sample
    edges = sports.find_edges(markets, games, [NBA, NFL])
    picks = sports.choose_picks(edges, bankroll=1500, top_of_book=books.get)
    best = sports.build_best2(edges, picks=picks)
    weak = sports.weak_slip(edges, legs=3, need=3)
    now = datetime(2026, 11, 18, 20, tzinfo=timezone.utc)
    assert tracker.record_bold_slip(best, 5, tmp_path, tier="best 2", now=now)
    assert tracker.record_bold_slip(weak, 5, tmp_path, tier="bold", now=now, warned=True)
    legs = _rows(tmp_path / "slip_legs.csv")
    assert len(legs) == 3 and sorted(r["leg_type"] for r in legs) == ["real", "real", "weak"]
    assert {r["tiers"] for r in legs} == {"best 2;bold", "bold"}

    assert tracker.record_marks(edges, tmp_path, now=now + timedelta(hours=2)) >= 3
    first, second = best.legs
    results = {first.sm.market.ticker: first.side.lower(),
               second.sm.market.ticker: "no" if second.side == "YES" else "yes"}
    tracker.settle(tmp_path, fetch=results.get, now=now + timedelta(hours=6))
    summary = tracker.summary(tmp_path)["legs"]
    assert summary["settled"] == 2 and summary["wins"] == 1 and summary["open"] == 1
    assert summary["by_type"]["real"]["settled"] == 2 and summary["line_check"]["n"] == 3
    card = discord.scoreboard_card(tracker.summary(tmp_path))["description"]
    assert "🧩 **Slip legs, one by one** · 2 settled, 1 open" in card and "Hit 1 (fair odds expected" in card
    assert "Slip legs, one by one: 3 logged, 2 settled, 1 open" in tracker.scoreboard(tmp_path)
