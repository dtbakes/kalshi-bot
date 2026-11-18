"""Kalshi picks bot: scans open markets, reads the news, and suggests trades.

Research tool only. It never places orders.

    python main.py                  # full run (needs ANTHROPIC_API_KEY in .env)
    python main.py --no-ai          # just list candidate markets and their news
    python main.py --sample         # use bundled sample data instead of live Kalshi data
    python main.py --category economics --markets 8
    python main.py --sports         # NBA, NFL, college: Kalshi vs sportsbook odds, Kelly-sized stakes
    python main.py --sports --leagues nba,nfl --bankroll 1500
    python main.py --check          # is everything set up and working?
    python main.py --lag            # lag check: ping Discord only if Kalshi is behind the sportsbooks
    python main.py --report         # weekly report card: which sport and bet type win on paper
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import traceback
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

from kalshi_bot import discord, injuries, kalshi, lag, news, odds, sports, state, tracker
from kalshi_bot.picks import Combo, Pick, build_combos, rank_singles
from kalshi_bot.sizing import size_bet

ROOT = Path(__file__).parent
OUTPUT = ROOT / "output"  # paper trades, saved runs, the odds cache (never goes to GitHub)
LOW_CREDITS = 60  # warn when the odds feed has fewer credits than this left for the month
DISCLAIMER = (
    "Research only, not financial advice. These are an AI's estimates and prediction "
    "markets are usually priced efficiently. Never risk money you can't afford to lose."
)

SPORTS_DISCLAIMER = (
    "Research only, not financial advice. Fair prices come from sportsbook consensus, which is "
    "sharp but not perfect, and a small edge loses often. Never risk money you can't afford to lose."
)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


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
    p.add_argument("--report", action="store_true",
                   help="weekly report card: settle results, then show (and post) which sport, bet type "
                        "and tier are winning on paper")
    p.add_argument("--stake", type=float, default=10.0, help="pretend dollars per paper trade (default 10)")

    s = p.add_argument_group("sports mode (--sports)")
    s.add_argument("--sports", action="store_true",
                   help="compare Kalshi game markets with sportsbook odds (needs ODDS_API_KEY)")
    s.add_argument("--leagues", default="nba,nfl,ncaab,ncaaf",
                   help=f"comma-separated, from {','.join(sports.LEAGUES)} (default: all four)")
    s.add_argument("--bankroll", type=float, default=1500, help="bankroll in dollars (default 1500)")
    s.add_argument("--kelly", type=float, default=0.25,
                   help="fraction of full Kelly to bet (default 0.25 = quarter Kelly)")
    s.add_argument("--max-stake-pct", type=float, default=2.0,
                   help="most to risk on one pick with a solid fair price, %% of bankroll (default 2)")
    s.add_argument("--min-stake-pct", type=float, default=1.0,
                   help="cap when the fair price is shakier (few books, adjusted line), %% (default 1)")
    s.add_argument("--bold-legs", type=int, default=4,
                   help="legs on the BOLD slip, each from a different game; 0 to hide it (default 4)")
    s.add_argument("--bold-stake", type=float, default=5.0, help="fun-money dollars for the BOLD slip (default 5)")
    s.add_argument("--sharp-legs", type=int, default=4,
                   help="legs on the SHARP slip (only legs at Kalshi's exact line); 0 to hide it (default 4)")
    s.add_argument("--crazy-legs", type=int, default=7,
                   help="legs on the CRAZY slip (needs at least 6 games); 0 to hide it (default 7)")
    s.add_argument("--crazy-stake", type=float, default=2.0, help="fun-money dollars for the CRAZY slip (default 2)")
    s.add_argument("--ludicrous-legs", type=int, default=10,
                   help="legs on the LUDICROUS slip (needs at least 8 games); 0 to hide it (default 10)")
    s.add_argument("--ludicrous-stake", type=float, default=1.0,
                   help="fun-money dollars for the LUDICROUS slip (default 1)")
    s.add_argument("--chalk-legs", type=int, default=7,
                   help="legs on the CHALK slip, the day's biggest favorites (needs at least 5 games); "
                        "0 to hide it (default 7)")
    s.add_argument("--chalk-stake", type=float, default=2.0, help="fun-money dollars for the CHALK slip (default 2)")
    s.add_argument("--slip-min-edge", type=float, default=sports.SLIP_MIN_EDGE,
                   help="a real slip leg beats fair by this much after fees, in dollars; nudged lines need "
                        "1.5 cents more per point (default 0.005 = half a cent)")
    s.add_argument("--slip-filler-edge", type=float, default=sports.SLIP_FILLER_EDGE,
                   help="filler legs that top up SHARP/BOLD/CRAZY must be at least this good (default 0 = at "
                        "least fair, never negative)")
    s.add_argument("--no-filler", action="store_true",
                   help="no filler legs: SHARP/BOLD/CRAZY sit out unless every leg is a real one")
    s.add_argument("--slip-min-real", type=int, default=sports.SLIP_MIN_REAL,
                   help="real legs a SHARP/BOLD/CRAZY slip needs before filler may complete it (default 2)")
    s.add_argument("--slip-weak-edge", type=float, default=sports.SLIP_WEAK_EDGE,
                   help="a SHARP/BOLD/CRAZY slip that misses the bar is still shown, with a warning, using legs "
                        "down to this edge (default -0.02 = within 2 cents of fair). Scored on its own scoreboard line")
    s.add_argument("--hide-weak-slips", action="store_true",
                   help="don't show slips that miss the bar at all: they sit out instead")
    s.add_argument("--best2-stake", type=float, default=5.0,
                   help="fun-money dollars for the BEST 2 mini slip; 0 to hide it (default 5)")
    s.add_argument("--discord", action="store_true",
                   help="post to Discord even with --sample (normal runs post whenever DISCORD_WEBHOOK_URL is set)")
    s.add_argument("--no-discord", action="store_true", help="don't post this run to Discord")
    s.add_argument("--no-injuries", action="store_true",
                   help="skip the ESPN injury check (it's free; this only saves a few seconds)")
    s.add_argument("--odds-cache-minutes", type=float, default=10,
                   help="reuse sportsbook odds fetched within this many minutes, at no credit cost (default 10)")
    s.add_argument("--min-prob", type=float, default=0.15,
                   help="SAFE picks need a fair chance between this and 1 minus this (default 0.15); "
                        "long-shot edges are usually fake")
    s.add_argument("--min-books", type=int, default=2,
                   help="sportsbooks needed to trust a fair price (default 2)")
    s.add_argument("--max-open-pct", type=float, default=20.0,
                   help="most of the bankroll at risk across all open SAFE paper trades, %% (default 20)")
    g = p.add_argument_group("lag alerts (--lag)")
    g.add_argument("--lag", action="store_true",
                   help="lag check: look for sportsbook lines that moved while Kalshi's price didn't, "
                        "and post to Discord only when one turns up")
    g.add_argument("--lag-every", type=float, default=_env_float("LAG_EVERY_MINUTES", 30),
                   help="skip a lag check if the last one was less than this many minutes ago "
                        "(default 30, or LAG_EVERY_MINUTES)")
    g.add_argument("--lag-hours", type=float, default=_env_float("LAG_HOURS", 3),
                   help="only games starting within this many hours; late injury news lands in the last "
                        "two or three (default 3, or LAG_HOURS)")
    g.add_argument("--lag-markets", default=os.getenv("LAG_MARKETS", "h2h").strip() or "h2h",
                   help="bet types to check, from h2h,spreads,totals; each costs 1 credit per league "
                        "(default h2h = game winners, or LAG_MARKETS)")
    g.add_argument("--lag-move", type=float, default=_env_float("LAG_MOVE", 0.03),
                   help="how far the books' fair chance must move, 0.03 = 3 points (default, or LAG_MOVE)")
    g.add_argument("--lag-reserve", type=float, default=_env_float("LAG_RESERVE_PER_DAY", 14),
                   help="odds credits a day kept for the daily runs until the monthly reset; "
                        "0 turns the budget guard off (default 14, or LAG_RESERVE_PER_DAY)")
    g.add_argument("--force-lag", action="store_true", help="run the lag check even if one ran recently")
    p.add_argument("--check", action="store_true",
                   help="check the setup: keys, Kalshi, odds credits, Discord, the schedule (posts nothing "
                        "unless you add --discord)")
    args = p.parse_args()
    if args.min_edge is None:
        args.min_edge = 0.02 if (args.sports or args.lag) else 0.05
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


def bot_name() -> str:
    return os.getenv("CHOPPA_NAME", "").strip() or discord.BOT_NAME


def _local(dt) -> str:
    """A game time on this computer's clock, e.g. "Thu Nov 12, 4:00 PM PST"."""
    return dt.astimezone().strftime("%a %b %d, %-I:%M %p %Z") if dt else "time TBD"


def fmt_sports_pick(i: int, pick: sports.SportsPick, bankroll: float, kelly: float) -> str:
    e, s = pick.edge, pick.sizing
    m = e.sm.market
    fair_src = f"{e.fair.source}, " + (
        "exact line" if e.fair.max_shift == 0 else
        f"books have {e.book_lines}, moved up to {e.fair.max_shift:g} pt to Kalshi's line")
    book = "order book checked" if pick.liquidity_known else "order book not checked; confirm the price"
    limit = (f"still a pick up to ${pick.max_price:.2f}" if pick.max_price > e.price + 0.001
             else "only at this price or lower")
    warning = ("  ** unusually big: check the teams, line and start time on Kalshi first **"
               if e.suspect else "")
    return "\n".join([
        f"{i}. {e.sm.league.name}  ·  {e.matchup}  ·  {_local(e.starts)}",
        f"   BET:    {e.bet}",
        f"   Kalshi: BUY {e.kalshi_order} @ ${e.price:.2f}  ({book}; {limit})",
        f"   Fair:   {e.win_prob:.1%} ({fair_src})",
        f"   Edge:   ${e.edge:+.3f} per contract after Kalshi's fee{warning}",
        *[f"   Injury: {line.removeprefix('🩹 ')}" for line in e.injury.splitlines()],
        f"   Stake:  {s.contracts} contracts = ${s.contracts * s.price:.2f} + ${s.fee:.2f} fee = ${s.cost:.2f} "
        f"({s.cost / bankroll:.1%} of bankroll; set by {s.limited_by}, cap ${pick.max_stake:.0f})",
        f"   Payoff: win +${s.profit_if_win:.2f}  |  lose -${s.cost:.2f}  |  "
        f"expected +${s.expected_profit:.2f} ({pick.expected_roi:+.1%})",
        f"   Kelly:  full Kelly {s.kelly_full:.1%} of bankroll, you bet {kelly:g}x of that",
        f"   {m.url}   [{m.ticker}]",
    ])


def fmt_slip(title: str, slip: sports.Slip, stake: float, note: str) -> str:
    lines = [f"{title}  ·  {len(slip.legs)} legs from different games"
             + (f"  ·  BELOW THE BAR ({slip.real_legs} real, {len(slip.filler)} filler, {len(slip.weak)} weak)"
                if slip.below_bar else "")]
    for e in slip.legs:
        nudged = f", line nudged {e.fair.max_shift:g} pt" if e.fair.max_shift else ""
        filler = (", FILLER" if e.sm.market.ticker in slip.filler
                  else ", WEAK (worse than fair)" if e.sm.market.ticker in slip.weak else "")
        lines.append(f"   - {e.sm.league.name} {e.matchup}: {e.bet}  "
                     f"(Kalshi: {e.kalshi_order} @ ${e.price:.2f}, fair {e.win_prob:.0%}, "
                     f"edge {e.edge:+.3f}{nudged}{filler})")
        lines += [f"       {line}" for line in e.injury.splitlines()]
    if slip.first_start:
        lines.append(f"   First game starts {_local(slip.first_start)}.")
    lines += [
        f"   Hits {slip.win_prob:.1%} of the time (about 1 in {slip.fair_payout:.0f}). "
        f"Fair payout: {slip.fair_payout:.1f}x, so ${stake:.2f} should pay about ${stake * slip.fair_payout:.2f}.",
        f"   Legs multiplied at Kalshi prices: ${slip.price:.3f} per $1 (pays {1 / slip.price:.1f}x).",
        f"   Build it as a combo on Kalshi and compare: if Kalshi pays less than {slip.fair_payout:.1f}x,",
        f"   {note}",
    ]
    return "\n".join(lines)


def check_injuries(edges: list, leagues: list, *, sample: bool = False,
                   problems: list[str] | None = None) -> None:
    """Label edges with ESPN injury news (kalshi_bot.injuries). Free: no Odds API credits.
    If ESPN can't be reached for the NBA or NFL, say so in `problems` so the Discord post
    doesn't look like nobody is hurt. College reports are patchy, so a miss there is quiet."""
    wanted = {e.sm.league.key for e in edges}
    reports: dict = {}
    if sample:
        data = json.loads((ROOT / "sample_data" / "sports.json").read_text()).get("injuries", {})
        reports = {k: injuries.parse(v, k) for k, v in data.items() if k in wanted}
    else:
        for league in leagues:
            if league.key not in wanted:
                continue
            try:
                reports[league.key] = injuries.fetch(league.key, cache_dir=OUTPUT / "injury_cache")
            except injuries.InjuryError as e:
                print(f"  {league.name} injury report: {e}")
                if league.key in ("nba", "nfl") and problems is not None:
                    problems.append(f"The {league.name} injury report didn't load ({e}), so picks "
                                    f"have no injury labels this run. Check injuries yourself.")
    labeled = injuries.annotate(edges, reports)
    if reports:
        print(f"  Injury check: {', '.join(sorted(k.upper() for k in reports))} reports read, "
              f"{labeled} Kalshi sides have injury news.")


def _remember_credits(seen: int | None) -> int | None:
    """Save the odds-credit count when the feed just reported one. Otherwise (this run
    used saved odds, or skipped every league) reuse a count saved in the last day."""
    now = datetime.now(timezone.utc)
    if seen is not None:
        state.update(OUTPUT, odds_credits=seen, odds_credits_at=now.isoformat(timespec="seconds"))
        return seen
    saved = state.load(OUTPUT)
    try:
        fresh = now - datetime.fromisoformat(saved["odds_credits_at"]) < timedelta(days=1)
        return int(saved["odds_credits"]) if fresh else None
    except (KeyError, TypeError, ValueError):
        return None


def _post(message: dict, done: str) -> None:
    """Send to Discord if a webhook is set up; say what happened either way."""
    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    try:
        posts = discord.send(webhook, message)
        print(done if posts == 1 else f"{done} ({posts} posts, Discord's size limit)")
    except discord.DiscordError as e:
        print(f"Couldn't post to Discord: {e}")


def run_sports(args: argparse.Namespace) -> int:
    try:
        leagues = [sports.LEAGUES[k.strip().lower()] for k in args.leagues.split(",") if k.strip()]
    except KeyError as e:
        print(f"Unknown league {e}. Choose from: {', '.join(sports.LEAGUES)}")
        return 1

    live = not args.sample
    problems: list[str] = []  # things worth knowing about this run; shown in Discord too
    credits: int | None = None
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
        bookmakers = odds.bookmakers_setting(os.getenv("ODDS_BOOKMAKERS"))
        raw_markets, games_by_league = [], {}
        seen_credits = None
        for league in leagues:
            # Kalshi first: it's free, and if Kalshi has no games for this league in the
            # window, there's no reason to spend Odds API credits on it.
            found = []
            for series in league.series:
                try:
                    found += kalshi.fetch_series_markets(series)
                except Exception as e:
                    print(f"  Kalshi {series}: couldn't fetch ({discord.scrub(str(e))})")
                    problems.append(f"Kalshi didn't answer for {league.name} ({series}), "
                                    f"so those markets were skipped this run.")
            n_games = sports.kalshi_games_in_window(kalshi.parse_markets(found), league, args.days)
            print(f"  {league.name}: {len(found)} open Kalshi markets, {n_games} games in the next {args.days:g} days")
            if not n_games:
                print(f"  {league.name}: skipping the sportsbook odds (saves {odds.CREDITS_PER_CALL} credits)")
                continue
            try:
                games, remaining = odds.fetch_odds(league.odds_sport, api_key, regions=regions,
                                                   bookmakers=bookmakers, cache_dir=OUTPUT / "odds_cache",
                                                   cache_minutes=args.odds_cache_minutes)
            except odds.OddsAPIError as e:
                print(f"  {league.name}: {e}")
                problems.append(f"{league.name}: {e}")
                continue
            games_by_league[league.key] = games
            raw_markets.extend(found)
            soon = [g for g in odds.upcoming(games) if sports.in_window(g, args.days)]
            if remaining == "cached":
                note = "from cache, no credits used"
            else:
                note = f"{remaining} credits left this month"
                seen_credits = odds.credits_left(remaining) if odds.credits_left(remaining) is not None else seen_credits
            print(f"  {league.name}: {len(soon)} games with sportsbook odds ({note})")
        credits = _remember_credits(seen_credits)
        if credits is not None and credits < LOW_CREDITS:
            warning = (f"Only {credits} sportsbook-odds credits left this month. A run uses "
                       f"{odds.CREDITS_PER_CALL} per league (up to {odds.CREDITS_PER_CALL * len(leagues)}); "
                       f"--leagues nba,nfl uses fewer.")
            print(f"  Heads up: {warning}")
            problems.append(warning)
        top_of_book = kalshi.fetch_top_of_book

    # Settle first, so a pick whose game just finished isn't still counted as held.
    settled_now: list[dict] = []
    held: list[dict] = []
    if live:
        try:
            tracker.settle(OUTPUT, newly=settled_now)
        except Exception as e:
            print(f"Couldn't check results on Kalshi ({discord.scrub(str(e))}); will try next run.")
            problems.append("Couldn't check results on Kalshi this run; it will try again next run.")
        held = tracker.open_trades(OUTPUT)["safe"]

    markets = kalshi.parse_markets(raw_markets)
    stats: Counter = Counter()
    unmatched: list[str] = []
    edges = sports.find_edges(markets, games_by_league, leagues, min_books=args.min_books,
                              max_days=args.days, stats=stats, unmatched=unmatched)
    compared = len({id(e.sm) for e in edges})
    if edges and not args.no_injuries:
        check_injuries(edges, leagues, sample=args.sample, problems=problems)
    picks = sports.choose_picks(
        edges, bankroll=args.bankroll, kelly_mult=args.kelly, max_pct=args.max_stake_pct / 100,
        min_pct=args.min_stake_pct / 100, min_edge=args.min_edge, max_picks=args.max_picks,
        min_prob=args.min_prob, max_prob=1 - args.min_prob,
        top_of_book=top_of_book, held=held, max_open_pct=args.max_open_pct / 100, stats=stats)

    print("\n" + "=" * 72)
    print(f"KALSHI SPORTS PICKS  ·  {datetime.now():%Y-%m-%d %H:%M}  ·  bankroll ${args.bankroll:,.0f}")
    print("=" * 72)
    print(f"Compared {compared} Kalshi markets with sportsbook prices.")
    if picks:
        print(f"\nSAFE PICKS  ·  each has an edge over the sportsbooks, sized with {args.kelly:g}x Kelly")
        for i, pick in enumerate(picks, 1):
            print("\n" + fmt_sports_pick(i, pick, args.bankroll, args.kelly))
        total = sum(p.sizing.cost for p in picks)
        print(f"\nTotal at risk on new SAFE picks: ${total:.2f} ({total / args.bankroll:.1%} of bankroll)")
    elif problems and not compared:
        print("\nSAFE PICKS: none, because nothing could be compared this run (see the problems below).")
    else:
        print(f"\nSAFE PICKS: none new. No Kalshi price beats the sportsbooks by {args.min_edge:.2f} or more after fees.")
        print("That's normal: Kalshi's sports prices usually track the books closely.")

    slips: list[tuple[str, sports.Slip, float]] = []
    combo = sports.build_safe_combo(picks)
    if combo:
        sizing = size_bet(combo.win_prob, combo.price, bankroll=args.bankroll, kelly_mult=args.kelly,
                          max_stake=args.bankroll * args.min_stake_pct / 100, available=None)
        if sizing:
            print("\n" + fmt_slip("SAFE COMBO  ·  SAFE picks stacked", combo, sizing.cost,
                                   f"the edge is gone; skip it. Stake ${sizing.cost:.2f} ({args.kelly:g}x Kelly, "
                                   f"capped at {args.min_stake_pct:g}%)."))
            slips.append(("safe combo", combo, sizing.cost))
    # SHARP, BOLD and CRAZY: real legs beat fair by --slip-min-edge; filler legs (at least
    # fair, tagged) may top a slip up once it has --slip-min-real real ones. Otherwise it sits out.
    filler_edge = args.slip_min_edge if args.no_filler else args.slip_filler_edge
    best2 = sports.build_best2(edges, min_edge=args.slip_min_edge) if args.best2_stake > 0 else None
    if best2 and combo and ({e.sm.market.ticker for e in best2.legs} == {e.sm.market.ticker for e in combo.legs}):
        best2 = None  # the SAFE COMBO already is these two legs
    if best2:
        print("\n" + fmt_slip("BEST 2  ·  the two strongest legs today", best2, args.best2_stake,
                               f"the small edge is gone. Fun money only (${args.best2_stake:.2f})."))
        slips.append(("best 2", best2, args.best2_stake))
    skipped: list[tuple[str, list, int]] = []

    def fun_slip(tier: str, legs: int, need: int, exact_only: bool = False) -> sports.Slip | None:
        if legs <= 0:
            return None
        slip, real = sports.fill_slip(edges, legs=legs, need=need, min_edge=args.slip_min_edge,
                                      filler_edge=filler_edge, min_real=args.slip_min_real,
                                      exact_only=exact_only)
        if not slip and not args.hide_weak_slips:
            # Missed the bar: show what it would be, with a warning, rather than hiding it.
            slip = sports.weak_slip(edges, legs=legs, need=need, min_edge=args.slip_min_edge,
                                    filler_edge=filler_edge, weak_edge=args.slip_weak_edge,
                                    exact_only=exact_only)
        if not slip:
            skipped.append((tier, real, need))
        return slip

    def warned(slip: sports.Slip, note: str) -> str:
        return ("this one is BELOW THE BAR: for fun only, tracked on its own scoreboard line." if slip.below_bar else note)

    bold = fun_slip("bold", args.bold_legs, args.bold_legs)
    sharp = fun_slip("sharp", args.sharp_legs, args.sharp_legs, exact_only=True)
    crazy = fun_slip("crazy", args.crazy_legs, min(6, args.crazy_legs))
    ludicrous = fun_slip("ludicrous", args.ludicrous_legs, min(8, args.ludicrous_legs))
    if sharp and bold and [e.sm.market.ticker for e in bold.legs] == [e.sm.market.ticker for e in sharp.legs]:
        print("\nSHARP: same legs as BOLD today (every BOLD leg is at Kalshi's exact line).")
    elif sharp:
        print("\n" + fmt_slip("SHARP  ·  exact-line legs only, no line nudging", sharp, args.bold_stake,
                               warned(sharp, f"you're paying extra for the fun. Fun money only (${args.bold_stake:.2f}).")))
        slips.append(("sharp", sharp, args.bold_stake))
    if bold:
        print("\n" + fmt_slip("BOLD  ·  just for fun, a long shot", bold, args.bold_stake,
                               warned(bold, f"you're paying extra for the fun. Fun money only (${args.bold_stake:.2f}).")))
        slips.append(("bold", bold, args.bold_stake))
    if crazy:
        print("\n" + fmt_slip("CRAZY  ·  it almost never hits", crazy, args.crazy_stake,
                               warned(crazy, "you're paying extra for the fun. "
                                             f"Lottery-ticket money only (${args.crazy_stake:.2f}).")))
        slips.append(("crazy", crazy, args.crazy_stake))
    if ludicrous:
        print("\n" + fmt_slip("LUDICROUS  ·  because why not", ludicrous, args.ludicrous_stake,
                               warned(ludicrous, "you're paying extra for the fun. "
                                                 f"Pocket change only (${args.ludicrous_stake:.2f}).")))
        slips.append(("ludicrous", ludicrous, args.ludicrous_stake))
    if args.chalk_legs > 0:
        chalk, favorites = sports.build_chalk_slip(edges, legs=args.chalk_legs)
        if chalk:
            print("\n" + fmt_slip("CHALK  ·  the day's biggest favorites, no edge claimed", chalk, args.chalk_stake,
                                   f"you're paying extra for the chalk. Fun money only (${args.chalk_stake:.2f})."))
            slips.append(("chalk", chalk, args.chalk_stake))
        else:
            skipped.append(("chalk", favorites, min(5, args.chalk_legs)))
    for e, count in sports.shared_legs([slip for _, slip, _ in slips]):
        print(f"\nSame leg in {count} of {len(slips)} slips: {e.bet}. If it misses, they all miss.")
    for tier, chosen, need in (skipped if compared else []):
        if tier == "chalk":
            print(f"\nCHALK: sitting out. Found {len(chosen)} game-winner favorites between "
                  f"{sports.CHALK_MIN_PROB:.0%} and {sports.CHALK_MAX_PROB:.0%}, needs {need}.")
        elif args.hide_weak_slips:
            print(f"\n{tier.upper()}: sitting out. Needs {need} legs at fair or better, at least "
                  f"{min(args.slip_min_real, need)} of them beating fair by {args.slip_min_edge * 100:.1f} cents; "
                  f"found {len(chosen)} that beat it.")
        else:
            print(f"\n{tier.upper()}: sitting out. Couldn't find {need} games with a leg within "
                  f"{abs(args.slip_weak_edge) * 100:.0f} cents of fair, even counting weak ones.")

    near, seen = [], set()
    for e in edges:
        # YES on one team and NO on the other is the same bet; show it once.
        key = (e.sm.game_id, e.sm.kind, e.bet.split(" (")[0])
        if e.score < args.min_edge and key not in seen and len(near) < 5:
            seen.add(key)
            near.append(e)
    if near:
        print("\nClosest calls (not recommended):")
        for e in near:
            nudged = f" (line nudged {e.fair.max_shift:g} pt, so it needs more)" if e.fair.max_shift else ""
            print(f"  {e.edge:+.3f}  {e.sm.league.name} {e.matchup}: {e.bet}, "
                  f"Kalshi {e.kalshi_order} @ ${e.price:.2f} vs fair {e.win_prob:.1%}{nudged}")
    if stats:
        print("\nSkipped:")
        for reason, count in stats.most_common():
            print(f"  {count:>5}  {reason}")
    if unmatched:
        print("\nGames on Kalshi with no sportsbook match (send these to Claude if a real game is missing):")
        for line in unmatched[:8]:
            print(f"  {line}")
        if len(unmatched) > 8:
            print(f"  ...and {len(unmatched) - 8} more")
    print("\nSportsbook odds can move before you trade. Check the Kalshi price again first.")
    print(SPORTS_DISCLAIMER + "\n")

    # Paper trading, before the Discord post, so the post can say what was logged and what settled.
    summary: dict = {}
    still_open: dict = {}
    paper_note = ""
    if live:
        tracker.record_marks(edges, OUTPUT)  # the line check on picks from earlier runs
        lag.save_snapshots(OUTPUT, edges)  # what the next lag check compares against
        logged = [tier for tier, slip, stake in slips
                  if not slip.below_bar and tracker.record_bold_slip(slip, stake, OUTPUT, tier=tier)]
        tracked = [tier for tier, slip, stake in slips
                   if slip.below_bar and tracker.record_bold_slip(slip, stake, OUTPUT, tier=tier, warned=True)]
        added = tracker.record_sports_picks(picks, OUTPUT) if picks else 0
        if added or logged:
            parts = ([f"{added} SAFE pick{'s' if added != 1 else ''}"] if added else []) + [t.upper() for t in logged]
            paper_note = "Paper-traded this run: " + ", ".join(parts) + "."
        if tracked:
            paper_note += ((" " if paper_note else "") + "Tracked apart as below the bar: "
                           + ", ".join(t.upper() for t in tracked) + ".")
        if paper_note:
            print(paper_note + " Saved in output/ and scored automatically.")
        not_logged = [tier.upper() for tier, slip, _ in slips if tier not in logged and not slip.below_bar]
        if not_logged:
            print(f"Not logged again ({', '.join(not_logged)}): one slip per tier per day is paper-traded.")
        for s_ in settled_now:
            verdict = "VOID" if s_.get("void") else "WON " if s_["won"] else "LOST"
            print(f"  {verdict} {s_['label']}: {s_['text']} ({s_['pnl']:+.2f})")
        summary = tracker.summary(OUTPUT)
        still_open = tracker.open_trades(OUTPUT)
        if still_open["safe"]:
            print(f"\nOPEN PAPER TRADES  ·  ${still_open['at_risk']:.2f} at risk, slips included")
            for r in still_open["safe"]:
                now_text = (f"  |  Kalshi now ${float(r['last_mark']):.2f}, books' fair {float(r['last_fair']):.0%}"
                            if r.get("last_mark") and r.get("last_fair") else "")
                print(f"  {r['bet']}  ({r['game']})  {r['side']} @ ${float(r['price']):.2f}, "
                      f"${float(r['cost']):.2f} at risk{now_text}")
    if problems:
        print("\nProblems this run:")
        for line in problems:
            print(f"  - {line}")

    if live:
        state.update(OUTPUT, last_run_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if webhook and not args.no_discord and (args.discord or live):
        _post(discord.build_message(
            picks=picks, slips=slips, bankroll=args.bankroll, compared=compared, min_edge=args.min_edge,
            skipped=skipped if compared else [], slip_min_edge=args.slip_min_edge,
            slip_min_real=args.slip_min_real,
            slip_weak_edge=None if args.hide_weak_slips else args.slip_weak_edge,
            sample=args.sample, settled=settled_now, summary=summary, note=paper_note, name=bot_name(),
            open_trades=still_open, problems=problems, credits=credits,
            mention=os.getenv("DISCORD_MENTION", "").strip()), "Posted to Discord.")
    elif args.discord and not webhook:
        print("DISCORD_WEBHOOK_URL isn't set (in .env, or in the repository's Actions secrets for cloud runs), "
              "so nothing was posted (see README, \"Discord alerts\").")
    return 0


def _game_soon(sm: sports.SportsMarket, now: datetime, horizon: datetime) -> bool:
    """Could this Kalshi market's game start between now and `horizon`? Free to check, so a
    lag check spends odds credits only on leagues with a game coming up. Kalshi's expected
    end time (about 3 hours after the start) narrows it when it's there and sensible;
    otherwise the date in the ticker decides."""
    end = sm.market.resolves_at
    if end and abs((end.astimezone(sports.EASTERN).date() - sm.game_date).days) <= 1:
        start = end - timedelta(hours=3)
        return now - timedelta(hours=1) < start <= horizon
    return now.astimezone(sports.EASTERN).date() <= sm.game_date <= horizon.astimezone(sports.EASTERN).date()


def fmt_lag(i: int, g: lag.Lag, pick: sports.SportsPick, bankroll: float, kelly: float) -> str:
    return (f"LAG  ·  the books moved {g.book_move * 100:+.1f} points since {_local(g.since)}, "
            f"Kalshi only {g.kalshi_move * 100:+.1f}¢\n" + fmt_sports_pick(i, pick, bankroll, kelly))


def run_lag(args: argparse.Namespace) -> int:
    """One lag check. Quiet (nothing posted) unless a lag turns up."""
    now = datetime.now(timezone.utc)
    saved = state.load(OUTPUT)
    try:
        last = datetime.fromisoformat(saved["last_lag_at"])
    except (KeyError, TypeError, ValueError):
        last = None
    if last and not args.force_lag and now - last < timedelta(minutes=max(args.lag_every - 2, 0)):
        print(f"Lag check skipped: the last one was {(now - last).seconds // 60} minutes ago "
              f"(checks at most every {args.lag_every:g} minutes; LAG_EVERY_MINUTES).")
        return 0

    try:
        leagues = [sports.LEAGUES[k.strip().lower()] for k in args.leagues.split(",") if k.strip()]
    except KeyError as e:
        print(f"Unknown league {e}. Choose from: {', '.join(sports.LEAGUES)}")
        return 1
    bet_types = [m.strip() for m in args.lag_markets.split(",") if m.strip()]
    if not bet_types or any(m not in lag.KINDS for m in bet_types):
        print(f"--lag-markets takes {', '.join(lag.KINDS)} (comma-separated), not {args.lag_markets!r}.")
        return 1
    kinds = {lag.KINDS[m] for m in bet_types}
    api_key = os.getenv("ODDS_API_KEY")
    if not api_key:
        print("ODDS_API_KEY isn't set, so there's nothing to compare. See README, \"Sports mode setup\".")
        return 1
    regions = os.getenv("ODDS_REGIONS", "us")
    bookmakers = odds.bookmakers_setting(os.getenv("ODDS_BOOKMAKERS"))
    cost = odds.credits_for(",".join(bet_types), regions, bookmakers)
    horizon = now + timedelta(hours=args.lag_hours)
    try:
        reset_day = int(os.getenv("ODDS_RESET_DAY", "1") or 1)
    except ValueError:
        reset_day = 1

    print(f"Lag check {datetime.now():%Y-%m-%d %H:%M}: games starting in the next {args.lag_hours:g} hours, "
          f"{', '.join(bet_types)} ({cost} credit{'s' if cost != 1 else ''} per league).")
    credits = _remember_credits(None)
    today = datetime.now().date()
    spent_before = int(saved.get("lag_spent", 0)) if saved.get("lag_spent_on") == today.isoformat() else 0
    raw_markets, games_by_league = [], {}
    spent = 0
    for league in leagues:
        found = []
        for series, kind in league.series.items():
            if kind not in kinds:
                continue
            try:
                found += kalshi.fetch_series_markets(series)
            except Exception as e:
                print(f"  Kalshi {series}: couldn't fetch ({discord.scrub(str(e))})")
        soon = {sm.game_id for m in kalshi.parse_markets(found)
                for sm in [sports.parse_sports_market(m, league)] if sm and _game_soon(sm, now, horizon)}
        if not soon:
            print(f"  {league.name}: no games starting soon on Kalshi (no credits used)")
            continue
        if args.lag_reserve > 0:
            ok, why = lag.budget_ok(credits, cost, today=today, reserve_per_day=args.lag_reserve,
                                    reset_day=reset_day, spent_today=spent_before + spent)
            if not ok:
                print(f"  {league.name}: skipped. {why}. (LAG_RESERVE_PER_DAY; README, \"Lag alerts\")")
                state.update(OUTPUT, lag_budget_skip_at=now.isoformat(timespec="seconds"))
                continue
        try:
            games, remaining = odds.fetch_odds(league.odds_sport, api_key, regions=regions,
                                               bookmakers=bookmakers,
                                               cache_dir=OUTPUT / "odds_cache", cache_minutes=1,
                                               markets=",".join(bet_types))
        except odds.OddsAPIError as e:
            print(f"  {league.name}: {e}")
            continue
        if remaining != "cached":
            spent += cost
            left = odds.credits_left(remaining)
            credits = left if left is not None else (credits - cost if credits is not None else None)
        games_by_league[league.key] = games
        raw_markets.extend(found)
        print(f"  {league.name}: {len(soon)} games soon, odds fetched"
              + (f" ({credits} credits left)" if credits is not None else ""))
    if spent:
        state.update(OUTPUT, lag_spent=spent_before + spent, lag_spent_on=today.isoformat())
    if credits is not None and spent:
        state.update(OUTPUT, odds_credits=credits, odds_credits_at=now.isoformat(timespec="seconds"))
    state.update(OUTPUT, last_lag_at=now.isoformat(timespec="seconds"))
    if not games_by_league:
        print("Nothing to compare this time.")
        return 0

    markets = kalshi.parse_markets(raw_markets)
    edges = sports.find_edges(markets, games_by_league, leagues, min_books=args.min_books,
                              max_days=args.lag_hours / 24)
    snapshots = lag.load_snapshots(OUTPUT)
    lags = lag.find_lags(edges, snapshots, min_move=args.lag_move, min_edge=args.min_edge)
    lag.save_snapshots(OUTPUT, edges)
    tracker.record_marks(edges, OUTPUT)
    by_side = {(g.edge.sm.market.ticker, g.edge.side): g for g in lags}
    if lags and not getattr(args, "no_injuries", False):
        check_injuries([g.edge for g in lags], leagues)
    stats: Counter = Counter()
    picks = sports.choose_picks(
        [g.edge for g in lags], bankroll=args.bankroll, kelly_mult=args.kelly,
        max_pct=args.max_stake_pct / 100, min_pct=args.min_stake_pct / 100, min_edge=args.min_edge,
        max_picks=3, min_prob=args.min_prob, max_prob=1 - args.min_prob,
        top_of_book=kalshi.fetch_top_of_book, held=tracker.open_trades(OUTPUT)["safe"],
        max_open_pct=args.max_open_pct / 100, stats=stats)
    found_lags = [(p, by_side[(p.edge.sm.market.ticker, p.edge.side)]) for p in picks]
    compared = len({e.sm.market.ticker for e in edges})
    with_snap = sum(e.sm.market.ticker in snapshots for e in edges if e.side == "YES")
    print(f"Compared {compared} Kalshi markets; {with_snap} had an earlier snapshot to compare with. "
          f"{len(lags)} possible lag(s), {len(found_lags)} after the usual checks.")
    for reason, count in stats.most_common():
        print(f"  skipped {count}: {reason}")
    if not found_lags:
        print("No lags right now. Nothing posted.")
        return 0
    for i, (pick, g) in enumerate(found_lags, 1):
        print("\n" + fmt_lag(i, g, pick, args.bankroll, args.kelly))
    added = tracker.record_sports_picks(picks, OUTPUT, tier="lag")
    print(f"\nPaper-traded {added} LAG pick(s); they're scored on the scoreboard as LAG.")
    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if webhook and not args.no_discord:
        _post(discord.lag_message(found_lags, bankroll=args.bankroll, name=bot_name(),
                                  mention=os.getenv("DISCORD_MENTION", "").strip()), "Posted the lag alert to Discord.")
    return 0


def report_crash(error: Exception, args: argparse.Namespace) -> int:
    """A run died partway. Say why in the terminal and the saved run file, and in Discord
    too, since that's where the picks were expected. Secrets are blanked out everywhere."""
    frames = traceback.extract_tb(error.__traceback__)[-3:]  # the last few steps, innermost last
    where = " > ".join(f"{Path(f.filename).name}:{f.lineno}" for f in frames) or "unknown"
    text = discord.scrub(f"{type(error).__name__}: {error}\nWhere: {where}")
    print("\nThe run stopped on an error:\n" + text + "\n")
    print(discord.scrub("".join(traceback.format_exception(type(error), error, error.__traceback__))))
    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if args.lag:
        # Lag checks run every half hour: one error card every 6 hours is plenty.
        last = state.load(OUTPUT).get("lag_crash_at")
        try:
            recent = datetime.now(timezone.utc) - datetime.fromisoformat(last) < timedelta(hours=6)
        except (TypeError, ValueError):
            recent = False
        if recent:
            return 1
        state.update(OUTPUT, lag_crash_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if webhook and not args.no_discord and (args.discord or not args.sample):
        _post(discord.crash_message(text, name=bot_name()), "Reported the error to Discord.")
    return 1


def run_check(args: argparse.Namespace) -> int:
    from kalshi_bot import doctor

    print("Checking the setup (this spends no odds credits)...\n")
    results = doctor.run(ROOT, OUTPUT)
    text = doctor.report(results)
    print(text + "\n")
    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if args.discord and webhook:
        _post({"username": bot_name(),
               "embeds": [{"title": f"🩺 {bot_name()}'s checkup", "color": discord.COLORS["header"],
                           "description": text[:4000]}]}, "Posted the checkup to Discord.")
    return 1 if any(status == doctor.BAD for status, _ in results) else 0


def run_report(args: argparse.Namespace) -> int:
    from kalshi_bot import report

    print("Checking Kalshi for results...")
    try:
        tracker.settle(OUTPUT)
    except Exception as e:
        print(f"Couldn't check results on Kalshi ({discord.scrub(str(e))}); reporting what's saved.")
    rep = report.build(OUTPUT)
    print("\n" + report.text(rep) + "\n")
    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if webhook and not args.no_discord:
        _post(report.message(rep, name=bot_name(), bankroll=args.bankroll), "Posted the report card to Discord.")
    return 0


def run_scoreboard(args: argparse.Namespace) -> int:
    print("Checking Kalshi for results...")
    settled_now: list[dict] = []
    settled = tracker.settle(OUTPUT, newly=settled_now)
    print(f"{settled} results updated.")
    print(tracker.scoreboard(OUTPUT))
    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if webhook and not args.no_discord:
        _post(discord.scoreboard_message(tracker.summary(OUTPUT), settled_now, name=bot_name(),
                                         open_trades=tracker.open_trades(OUTPUT), bankroll=args.bankroll),
              "Posted the scoreboard to Discord.")
    return 0


def main() -> int:
    load_dotenv(ROOT / ".env")
    args = parse_args()

    if args.check:
        return run_check(args)
    if args.scoreboard or args.sports or args.lag or args.report:
        try:
            if args.lag:
                return run_lag(args)
            if args.report:
                return run_report(args)
            return run_scoreboard(args) if args.scoreboard else run_sports(args)
        except Exception as e:  # report it where it'll be seen, instead of dying quietly
            return report_crash(e, args)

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
        added = tracker.record_run(candidates, estimates, singles, OUTPUT, stake=args.stake)
        print(f"Paper trading: logged {len(estimates)} estimates and {added} new picks to output/. "
              f"Run `python3 main.py --scoreboard` after they settle.")

    if args.save:
        out = OUTPUT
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
