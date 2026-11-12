"""Kalshi picks bot: scans open markets, reads the news, and suggests trades.

Research tool only. It never places orders.

    python main.py                  # full run (needs ANTHROPIC_API_KEY in .env)
    python main.py --no-ai          # just list candidate markets and their news
    python main.py --sample         # use bundled sample data instead of live Kalshi data
    python main.py --category economics --markets 8
    python main.py --sports         # NBA + NFL: Kalshi vs sportsbook odds, Kelly-sized stakes
    python main.py --sports --leagues nba,nfl,ncaab,ncaaf --bankroll 1500
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from kalshi_bot import kalshi, news, odds, sports, tracker
from kalshi_bot.picks import Combo, Pick, build_combos, rank_singles

ROOT = Path(__file__).parent
DISCLAIMER = (
    "Research only, not financial advice. These are an AI's estimates and prediction "
    "markets are usually priced efficiently. Never risk money you can't afford to lose."
)

SPORTS_DISCLAIMER = (
    "Research only, not financial advice. Fair prices come from sportsbook consensus, which is "
    "sharp but not perfect, and a small edge loses often. Never risk money you can't afford to lose."
)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Suggest Kalshi trades from market data and news.")
    p.add_argument("--markets", type=int, default=12, help="how many markets to analyze (default 12)")
    p.add_argument("--category", help="only markets whose category contains this, e.g. economics")
    p.add_argument("--days", type=float, default=3,
                   help="only markets that resolve within N days (default 3)")
    p.add_argument("--min-hours", type=float, default=12,
                   help="skip markets resolving sooner than this, so there's time to research (default 12)")
    p.add_argument("--min-volume", type=int, default=100, help="minimum 24h volume in contracts (default 100)")
    p.add_argument("--min-edge", type=float,
                   help="minimum expected profit per $1 contract after fees "
                        "(default 0.05, or 0.02 with --sports)")
    p.add_argument("--max-picks", type=int, help="most single picks to show (default 3, or 5 with --sports)")
    p.add_argument("--no-ai", action="store_true", help="skip Claude; show candidates and news only")
    p.add_argument("--sample", action="store_true", help="use sample_data/events.json instead of the live API")
    p.add_argument("--save", action="store_true", help="also write the results to output/ as JSON")
    p.add_argument("--scoreboard", action="store_true",
                   help="check results of past picks and show the paper-trading scoreboard")
    p.add_argument("--stake", type=float, default=10.0, help="pretend dollars per paper trade (default 10)")

    s = p.add_argument_group("sports mode (--sports)")
    s.add_argument("--sports", action="store_true",
                   help="compare Kalshi game markets with sportsbook odds (needs ODDS_API_KEY)")
    s.add_argument("--leagues", default="nba,nfl",
                   help=f"comma-separated, from {','.join(sports.LEAGUES)} (default nba,nfl)")
    s.add_argument("--bankroll", type=float, default=1500, help="bankroll in dollars (default 1500)")
    s.add_argument("--kelly", type=float, default=0.25,
                   help="fraction of full Kelly to bet (default 0.25 = quarter Kelly)")
    s.add_argument("--max-stake-pct", type=float, default=2.0,
                   help="most to risk on one pick with a solid fair price, %% of bankroll (default 2)")
    s.add_argument("--min-stake-pct", type=float, default=1.0,
                   help="cap when the fair price is shakier (few books, adjusted line), %% (default 1)")
    s.add_argument("--min-books", type=int, default=2,
                   help="sportsbooks needed to trust a fair price (default 2)")
    args = p.parse_args()
    if args.min_edge is None:
        args.min_edge = 0.02 if args.sports else 0.05
    if args.max_picks is None:
        args.max_picks = 5 if args.sports else 3
    return args


def fmt_pick(i: int, pick: Pick) -> str:
    m, est = pick.market, pick.estimate
    return "\n".join([
        f"{i}. BUY {pick.side} @ ${pick.price:.2f}  |  {m.display_title}",
        f"   Market says {m.implied_probability:.0%} YES, bot says {est.probability_yes:.0%} YES "
        f"({est.confidence} confidence)",
        f"   Expected profit per contract: ${pick.edge:+.2f} after fees  |  "
        f"pays {pick.return_if_right:.0%} if right",
        f"   Why: {est.reasoning}",
        f"   {m.url}",
    ])


def fmt_combo(i: int, combo: Combo) -> str:
    legs = "\n".join(f"     - {p.side} on {p.market.display_title} (${p.price:.2f})" for p in combo.legs)
    return (
        f"{i}. {len(combo.legs)}-leg combo  |  est. win chance {combo.win_probability:.0%}, "
        f"est. cost ${combo.price:.2f} per $1 payout\n{legs}\n"
        f"   Assumes the legs are independent. Check Kalshi's actual combo price before trading."
    )


def _et(dt) -> str:
    return dt.astimezone(sports.EASTERN).strftime("%a %b %d, %-I:%M %p ET") if dt else "time TBD"


def fmt_sports_pick(i: int, pick: sports.SportsPick, bankroll: float, kelly: float) -> str:
    e, s = pick.edge, pick.sizing
    m = e.sm.market
    fair_src = f"median of {e.fair.books} sportsbooks, " + (
        "exact line" if e.fair.max_shift == 0 else
        f"books have {e.book_lines}, moved up to {e.fair.max_shift:g} pt to Kalshi's line")
    book = "order book checked" if pick.liquidity_known else "order book not checked; confirm the price"
    return "\n".join([
        f"{i}. {e.sm.league.name}  ·  {e.matchup}  ·  {_et(e.starts)}",
        f"   BET:    {e.bet}",
        f"   Kalshi: BUY {e.side} @ ${e.price:.2f}  ({book})",
        f"   Fair:   {e.win_prob:.1%} ({fair_src})",
        f"   Edge:   ${e.edge:+.3f} per contract after Kalshi's fee",
        f"   Stake:  {s.contracts} contracts = ${s.contracts * s.price:.2f} + ${s.fee:.2f} fee = ${s.cost:.2f} "
        f"({s.cost / bankroll:.1%} of bankroll; set by {s.limited_by}, cap ${pick.max_stake:.0f})",
        f"   Payoff: win +${s.profit_if_win:.2f}  |  lose -${s.cost:.2f}  |  "
        f"expected +${s.expected_profit:.2f} ({pick.expected_roi:+.1%})",
        f"   Kelly:  full Kelly {s.kelly_full:.1%} of bankroll, you bet {kelly:g}x of that",
        f"   {m.url}   [{m.ticker}]",
    ])


def run_sports(args: argparse.Namespace) -> int:
    try:
        leagues = [sports.LEAGUES[k.strip().lower()] for k in args.leagues.split(",") if k.strip()]
    except KeyError as e:
        print(f"Unknown league {e}. Choose from: {', '.join(sports.LEAGUES)}")
        return 1

    if args.sample:
        raw_markets, games_by_league, books = sports.load_sample(ROOT / "sample_data" / "sports.json")
        top_of_book = books.get
        print("Using bundled sample data (prices are made up).")
    else:
        api_key = os.getenv("ODDS_API_KEY")
        if not api_key:
            print("ODDS_API_KEY isn't set. Get a free key at https://the-odds-api.com and add a line\n"
                  "ODDS_API_KEY=your-key to the .env file (see README, \"Sports mode setup\").\n"
                  "Or try: python main.py --sports --sample")
            return 1
        regions = os.getenv("ODDS_REGIONS", "us")
        raw_markets, games_by_league = [], {}
        for league in leagues:
            try:
                games, remaining = odds.fetch_odds(league.odds_sport, api_key, regions=regions,
                                                   cache_dir=ROOT / "output" / "odds_cache")
            except odds.OddsAPIError as e:
                print(f"  {league.name}: {e}")
                continue
            games_by_league[league.key] = games
            soon = [g for g in odds.upcoming(games) if sports.in_window(g, args.days)]
            note = "from cache, no credits used" if remaining == "cached" else f"{remaining} credits left this month"
            print(f"  {league.name}: {len(soon)} games in the next {args.days:g} days "
                  f"from the sportsbooks ({note})")
            if not soon:
                continue  # don't spend Kalshi requests on a league with no games
            for series in league.series:
                try:
                    found = kalshi.fetch_series_markets(series)
                except Exception as e:
                    print(f"  Kalshi {series}: couldn't fetch ({e})")
                    continue
                print(f"  Kalshi {series}: {len(found)} open markets")
                raw_markets.extend(found)
        top_of_book = kalshi.fetch_top_of_book

    markets = kalshi.parse_markets(raw_markets)
    stats: Counter = Counter()
    edges = sports.find_edges(markets, games_by_league, leagues, min_books=args.min_books,
                              max_days=args.days, stats=stats)
    picks = sports.choose_picks(
        edges, bankroll=args.bankroll, kelly_mult=args.kelly, max_pct=args.max_stake_pct / 100,
        min_pct=args.min_stake_pct / 100, min_edge=args.min_edge, max_picks=args.max_picks,
        top_of_book=top_of_book, stats=stats)

    print("\n" + "=" * 72)
    print(f"KALSHI SPORTS PICKS  ·  {datetime.now():%Y-%m-%d %H:%M}  ·  bankroll ${args.bankroll:,.0f}")
    print("=" * 72)
    print(f"Compared {len({id(e.sm) for e in edges})} Kalshi markets with sportsbook prices.")
    if picks:
        for i, pick in enumerate(picks, 1):
            print("\n" + fmt_sports_pick(i, pick, args.bankroll, args.kelly))
        total = sum(p.sizing.cost for p in picks)
        print(f"\nTotal at risk: ${total:.2f} ({total / args.bankroll:.1%} of bankroll)")
    else:
        print(f"\nNo Kalshi price beats the sportsbooks by {args.min_edge:.2f} or more after fees right now.")
        print("That's normal: Kalshi's sports prices usually track the books closely.")
    near, seen = [], set()
    for e in edges:
        # YES on one team and NO on the other is the same bet; show it once.
        key = (e.sm.game_id, e.sm.kind, e.bet.split(" (")[0])
        if e.edge < args.min_edge and key not in seen and len(near) < 5:
            seen.add(key)
            near.append(e)
    if near:
        print("\nClosest calls (not recommended):")
        for e in near:
            print(f"  {e.edge:+.3f}  {e.sm.league.name} {e.matchup}: {e.bet}, "
                  f"Kalshi {e.side} ${e.price:.2f} vs fair {e.win_prob:.1%}")
    if stats:
        print("\nSkipped:")
        for reason, count in stats.most_common():
            print(f"  {count:>5}  {reason}")
    print("\nSportsbook odds can move before you trade. Check the Kalshi price again first.")
    print(SPORTS_DISCLAIMER + "\n")

    if picks and not args.sample:
        added = tracker.record_sports_picks(picks, ROOT / "output")
        print(f"Paper trading: logged {added} new picks to output/sports_trades.csv. "
              f"Run `python3 main.py --scoreboard` after the games.")
    return 0


def main() -> int:
    load_dotenv(ROOT / ".env")
    args = parse_args()

    if args.scoreboard:
        print("Checking Kalshi for results...")
        settled = tracker.settle(ROOT / "output")
        print(f"{settled} results updated.")
        print(tracker.scoreboard(ROOT / "output"))
        return 0

    if args.sports:
        return run_sports(args)

    print("Fetching open Kalshi markets...")
    if args.sample:
        markets = kalshi.parse_events(kalshi.load_sample_events(ROOT / "sample_data" / "events.json"))
    else:
        try:
            markets = kalshi.parse_markets(kalshi.fetch_open_markets(max_days=args.days, min_hours=args.min_hours))
        except Exception as e:  # network or API problem
            print(f"Couldn't reach Kalshi ({e}). Try again, or use --sample to test offline.")
            return 1

    stats: Counter = Counter()
    filters = dict(max_days=args.days, min_hours=args.min_hours, min_volume=args.min_volume)
    if args.sample:
        candidates = kalshi.select_candidates(
            markets, limit=args.markets, category=args.category, one_per_game=True,
            stats=stats, **filters)
    else:
        # Event titles and categories need one request per event, so look them up only for
        # the busiest markets, then pick a mix: one market per game and at most a third of
        # the slots from any one category. Sports are skipped unless you ask for them with
        # --category sports; use --sports for those.
        pool = kalshi.select_candidates(markets, limit=300, one_per_game=True, stats=stats, **filters)
        kalshi.attach_event_info(pool)
        if not args.category:
            # Game markets get a proper sportsbook comparison in --sports mode, so leave
            # this mode's slots for everything else (economics, politics, weather, ...).
            pool = [m for m in pool if m.category.lower() != "sports"]
        candidates = kalshi.select_candidates(
            pool, limit=args.markets, category=args.category, one_per_game=True,
            max_per_category=None if args.category else math.ceil(args.markets / 3),
            stats=Counter(), **filters)

    print(f"Found {len(markets)} open markets; looking for ones that resolve "
          f"{args.min_hours:g} hours to {args.days:g} days from now. "
          f"Analyzing the {len(candidates)} most active that fit your filters.")
    if not candidates:
        print("Nothing matched. Markets were skipped because they were:")
        for reason, count in stats.most_common():
            print(f"  {count:>6}  {reason}")
        print("Try a larger --days, a smaller --min-hours or --min-volume, or no --category.")
        return 0

    print("Reading the news...")
    for m in candidates:
        try:
            m.news = news.fetch_headlines(m.display_title)
        except Exception:
            m.news = []

    if args.no_ai:
        for m in candidates:
            print(f"\n- {m.display_title}  [{m.ticker}]  ~{m.implied_probability:.0%} YES, "
                  f"24h volume {m.volume_24h}")
            for n in m.news[:3]:
                print(f"    {n['published']}  {n['title']}")
        return 0

    if not os.getenv("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY isn't set. Add it to a .env file (see .env.example), or run with --no-ai.")
        return 1

    from kalshi_bot.analyst import analyze  # imported here so --no-ai works without the SDK set up

    print(f"Asking Claude to estimate {len(candidates)} markets (this can take a minute)...")
    estimates = analyze(candidates)
    singles = rank_singles(candidates, estimates, min_edge=args.min_edge, max_picks=args.max_picks)
    combos = build_combos(singles)

    print("\n" + "=" * 72)
    print(f"KALSHI PICKS  ·  {datetime.now():%Y-%m-%d %H:%M}")
    print("=" * 72)
    if not singles:
        print("\nNo recommended trades right now. Nothing cleared the edge bar, which is the honest")
        print("answer most of the time. Try again later or lower --min-edge.")
    else:
        print("\nSINGLE TRADES")
        for i, pick in enumerate(singles, 1):
            print("\n" + fmt_pick(i, pick))
        if combos:
            print("\nCOMBOS")
            for i, combo in enumerate(combos, 1):
                print("\n" + fmt_combo(i, combo))
    print(f"\n{DISCLAIMER}\n")

    if not args.sample:
        added = tracker.record_run(candidates, estimates, singles, ROOT / "output", stake=args.stake)
        print(f"Paper trading: logged {len(estimates)} estimates and {added} new picks to output/. "
              f"Run `python3 main.py --scoreboard` after they settle.")

    if args.save:
        out = ROOT / "output"
        out.mkdir(exist_ok=True)
        path = out / f"picks-{datetime.now():%Y%m%d-%H%M%S}.json"
        path.write_text(json.dumps({
            "generated_at": datetime.now().isoformat(),
            "singles": [
                {"ticker": p.market.ticker, "market": p.market.display_title, "side": p.side,
                 "price": p.price, "bot_probability_yes": p.estimate.probability_yes,
                 "edge": round(p.edge, 4), "confidence": p.estimate.confidence,
                 "reasoning": p.estimate.reasoning, "evidence": p.estimate.key_evidence}
                for p in singles
            ],
            "combos": [
                {"legs": [f"{p.side} {p.market.ticker}" for p in c.legs],
                 "win_probability": round(c.win_probability, 4), "price": round(c.price, 4)}
                for c in combos
            ],
            "all_estimates": {t: e.model_dump() for t, e in estimates.items()},
        }, indent=2))
        print(f"Saved to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
