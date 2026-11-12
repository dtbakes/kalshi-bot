from pathlib import Path

import pytest

from kalshi_bot import kalshi
from kalshi_bot.analyst import MarketEstimate
from kalshi_bot.news import build_query
from kalshi_bot.picks import build_combos, rank_singles, taker_fee

SAMPLE = Path(__file__).parent.parent / "sample_data" / "events.json"


@pytest.fixture
def candidates():
    markets = kalshi.parse_events(kalshi.load_sample_events(SAMPLE))
    return kalshi.select_candidates(markets, limit=20, max_days=30, min_volume=500)


def est(ticker, p, conf="medium"):
    return MarketEstimate(ticker=ticker, probability_yes=p, confidence=conf,
                          reasoning="test", key_evidence=[])


def test_parses_cents_and_dollar_prices(candidates):
    by_ticker = {m.ticker: m for m in candidates}
    assert by_ticker["KXFEDDECISION-26OCT-C25"].yes_ask == pytest.approx(0.64)
    assert by_ticker["KXCPIYOY-26SEP-T2.8"].yes_ask == pytest.approx(0.43)


def test_filters_near_certain_and_illiquid(candidates):
    tickers = {m.ticker for m in candidates}
    assert "KXBTCD-26OCT10-T150000" not in tickers  # 2% priced
    assert "KXBTCD-26OCT10-T120000" not in tickers  # low volume
    assert candidates[0].ticker == "KXNFLGAME-26OCT11KCBUF-KC"  # most volume first


def test_taker_fee():
    assert taker_fee(0.50) == pytest.approx(0.02)
    assert taker_fee(0.05) == pytest.approx(0.01)


def test_no_picks_when_bot_agrees_with_market(candidates):
    estimates = {m.ticker: est(m.ticker, m.implied_probability) for m in candidates}
    assert rank_singles(candidates, estimates, min_edge=0.05, max_picks=3) == []


def test_picks_yes_and_no_sides(candidates):
    estimates = {m.ticker: est(m.ticker, m.implied_probability) for m in candidates}
    estimates["KXFEDDECISION-26OCT-C25"] = est("KXFEDDECISION-26OCT-C25", 0.80, "high")
    estimates["KXCPIYOY-26SEP-T2.8"] = est("KXCPIYOY-26SEP-T2.8", 0.25)
    picks = rank_singles(candidates, estimates, min_edge=0.05, max_picks=3)
    sides = {p.market.ticker: p.side for p in picks}
    assert sides == {"KXFEDDECISION-26OCT-C25": "YES", "KXCPIYOY-26SEP-T2.8": "NO"}
    assert picks[0].market.ticker == "KXFEDDECISION-26OCT-C25"  # bigger, higher-confidence edge


def test_low_confidence_needs_double_edge(candidates):
    estimates = {"KXNFLGAME-26OCT11KCBUF-KC": est("KXNFLGAME-26OCT11KCBUF-KC", 0.57, "low")}
    assert rank_singles(candidates, estimates, min_edge=0.05, max_picks=3) == []


def test_combos_use_different_events_only(candidates):
    estimates = {
        "KXFEDDECISION-26OCT-C25": est("KXFEDDECISION-26OCT-C25", 0.85, "high"),
        "KXFEDDECISION-26OCT-H0": est("KXFEDDECISION-26OCT-H0", 0.10, "high"),
        "KXCPIYOY-26SEP-T2.8": est("KXCPIYOY-26SEP-T2.8", 0.20, "high"),
    }
    singles = rank_singles(candidates, estimates, min_edge=0.05, max_picks=5)
    combos = build_combos(singles)
    assert combos
    for c in combos:
        events = [p.market.event_ticker for p in c.legs]
        assert len(events) == len(set(events))
        assert c.edge > 0


def test_news_query_drops_filler():
    assert build_query("Will the Fed cut rates in October?") == "Fed cut rates October"


# Field names and formats copied from a live /markets response (Oct 2026).
LIVE_MARKET = {
    "ticker": "KXWTI-26NOV03-T94.99", "event_ticker": "KXWTI-26NOV03", "status": "active",
    "title": "Will the WTI front-month settle oil price be >94.99 on Nov 3, 2026?",
    "yes_sub_title": "$95 or above", "yes_bid_dollars": "0.3300", "yes_ask_dollars": "0.4300",
    "no_bid_dollars": "0.5700", "no_ask_dollars": "0.6700", "last_price_dollars": "0.3800",
    "volume_24h_fp": "340.00", "open_interest_fp": "40007.57", "close_time": "2026-11-03T19:30:00Z",
}


class FakeResponse:
    status_code = 200

    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


def test_fetches_markets_across_pages_and_attaches_event_info(monkeypatch):
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append((url, dict(params or {})))
        if url.endswith("/markets"):
            if "cursor" not in (params or {}):
                return FakeResponse({"markets": [LIVE_MARKET], "cursor": "page2"})
            return FakeResponse({"markets": [dict(LIVE_MARKET, ticker="KXWTI-26NOV03-T95.99")], "cursor": ""})
        return FakeResponse({"event": {"title": "Oil Price (WTI) on Election Day?", "category": "Commodities"}})

    monkeypatch.setattr(kalshi.requests, "get", fake_get)
    markets = kalshi.parse_markets(kalshi.fetch_open_markets(max_days=60))
    assert [m.ticker for m in markets] == ["KXWTI-26NOV03-T94.99", "KXWTI-26NOV03-T95.99"]
    assert calls[0][1]["mve_filter"] == "exclude" and "max_close_ts" in calls[0][1]

    m = markets[0]
    assert (m.yes_bid, m.yes_ask, m.volume_24h) == (pytest.approx(0.33), pytest.approx(0.43), 340)
    kalshi.attach_event_info(markets)
    assert m.category == "Commodities"
    assert m.display_title == "Oil Price (WTI) on Election Day?: $95 or above"
    event_calls = [c for c in calls if "/events/" in c[0]]
    assert len(event_calls) == 1  # both markets share one event


def test_filter_stats_explain_skips(candidates):
    from collections import Counter
    stats = Counter()
    markets = kalshi.parse_events(kalshi.load_sample_events(SAMPLE))
    kalshi.select_candidates(markets, limit=20, max_days=30, min_volume=500, stats=stats)
    assert stats["priced below 5% or above 95%"] == 1
    assert stats["under 500 contracts traded in 24h"] == 1


def test_retries_gateway_timeouts_and_keeps_partial_results(monkeypatch):
    class Resp(FakeResponse):
        def __init__(self, data, status=200):
            super().__init__(data)
            self.status_code = status

    pages = iter([Resp({"markets": [LIVE_MARKET], "cursor": "p2"}),
                  Resp({}, 504),
                  Resp({"markets": [dict(LIVE_MARKET, ticker="SECOND")], "cursor": "p3"})]
                 + [Resp({}, 504)] * 4)
    monkeypatch.setattr(kalshi.requests, "get", lambda *a, **k: next(pages))
    monkeypatch.setattr(kalshi.time, "sleep", lambda s: None)
    markets = kalshi.fetch_open_markets(max_days=30)
    assert [m["ticker"] for m in markets] == ["KXWTI-26NOV03-T94.99", "SECOND"]


def test_uses_game_time_not_trading_close_time():
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 10, 5, 2, 0, tzinfo=timezone.utc)
    tonight = dict(LIVE_MARKET, ticker="TONIGHT", close_time="2026-10-07T00:20:00Z",
                   expected_expiration_time="2026-10-05T03:20:00Z")  # game ends in ~1h
    in_two_days = dict(LIVE_MARKET, ticker="SOON", close_time="2026-10-09T00:20:00Z",
                       expected_expiration_time="2026-10-07T03:20:00Z")
    next_week = dict(LIVE_MARKET, ticker="LATER", close_time="2026-10-14T00:20:00Z",
                     expected_expiration_time="2026-10-12T03:20:00Z")
    markets = kalshi.parse_markets([tonight, in_two_days, next_week])
    picked = kalshi.select_candidates(markets, limit=10, max_days=3, min_hours=12,
                                      min_volume=100, now=now)
    assert [m.ticker for m in picked] == ["SOON"]


def _live(ticker, event, volume, category=""):
    m = kalshi.parse_markets([dict(LIVE_MARKET, ticker=ticker, event_ticker=event,
                                   volume_24h_fp=str(volume), close_time="2026-10-08T00:00:00Z")])[0]
    m.category = category
    return m


def test_one_market_per_game_and_category_mix():
    from datetime import datetime, timezone
    now = datetime(2026, 10, 6, tzinfo=timezone.utc)
    markets = [
        _live("ATL", "KXNFLGAME-26OCT05ATLNO", 900, "Sports"),
        _live("NO", "KXNFLGAME-26OCT05ATLNO", 800, "Sports"),             # same game
        _live("LONDON", "KXNFLTD-26OCT05ATLNO", 700, "Sports"),           # same game, other series
        _live("NYY", "KXMLBGAME-26OCT052000NYYTB", 600, "Sports"),
        _live("ESP", "KXUEFANLGAME-26OCT06CROESP", 500, "Sports"),
        _live("WTI", "KXWTI-26NOV03", 100, "Commodities"),
        _live("CPI", "KXCPI-26NOV03", 100, "Economics"),                  # same date, different event
    ]
    picked = kalshi.select_candidates(markets, limit=4, max_days=30, min_volume=50, now=now,
                                      one_per_game=True, max_per_category=2)
    assert [m.ticker for m in picked] == ["ATL", "NYY", "WTI", "CPI"]
    # with spare slots, the category cap tops up from what it held back
    picked = kalshi.select_candidates(markets, limit=5, max_days=30, min_volume=50, now=now,
                                      one_per_game=True, max_per_category=2)
    assert [m.ticker for m in picked] == ["ATL", "NYY", "WTI", "CPI", "ESP"]


def test_paper_trading_log_settles_and_scores(tmp_path, candidates):
    from kalshi_bot import tracker
    estimates = {m.ticker: est(m.ticker, m.implied_probability) for m in candidates}
    estimates["KXFEDDECISION-26OCT-C25"] = est("KXFEDDECISION-26OCT-C25", 0.80, "high")
    picks = rank_singles(candidates, estimates, min_edge=0.05, max_picks=3)
    assert tracker.record_run(candidates, estimates, picks, tmp_path, stake=10) == 1
    assert tracker.record_run(candidates, estimates, picks, tmp_path, stake=10) == 0  # no double logging

    results = {"KXFEDDECISION-26OCT-C25": "yes", "KXNFLGAME-26OCT11KCBUF-KC": "no"}
    assert tracker.settle(tmp_path, fetch=results.get) == 3  # 2 estimates + 1 trade
    trade = tracker._read(tmp_path / "paper_trades.csv")[0]
    assert trade["result"] == "won"
    # 15 contracts at $0.64 plus $0.02 fee each = $9.90 cost, pays $15
    assert (trade["contracts"], float(trade["cost"]), float(trade["pnl"])) == ("15", 9.9, 5.1)
    board = tracker.scoreboard(tmp_path)
    assert "Won 1 of 1" in board and "Bot error score" in board
