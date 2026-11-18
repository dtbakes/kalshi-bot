"""Sports mode: compare Kalshi game markets (winner, spread, total) with sportsbook odds.

The sportsbook consensus is the fair price. A pick is a Kalshi contract selling for less
than that fair price after Kalshi's fee, sized with fractional Kelly and hard caps.
No AI is involved, and nothing here places orders.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from . import odds
from .kalshi import Market, TopOfBook
from .sizing import Sizing, fee_per_contract, size_bet
from .teams import TABLES, TeamTable, name_matches

EASTERN = ZoneInfo("America/New_York")

# Fine-tuning knobs for how much a fair price is trusted.
NUDGE_PENALTY = 0.015  # extra edge needed per point the sportsbooks' line was moved to Kalshi's
SUSPECT_EDGE = 0.08  # an edge this big on a game market is more often a data problem than a gift
BOOKS_AGREE = 0.04  # sportsbooks within 4 points of each other count as agreeing
MIN_LEAD = timedelta(minutes=5)  # skip games about to start: no time to act, odds are going live


@dataclass(frozen=True)
class League:
    key: str
    name: str
    odds_sport: str  # The Odds API sport key
    series: dict[str, str]  # Kalshi series ticker -> "winner" | "spread" | "total"
    margin_sd: float  # typical spread between final margin and the closing spread, in points
    total_sd: float  # same for the combined score vs the closing total
    max_shift: float  # furthest we'll move a sportsbook line to match Kalshi's line
    key_numbers: tuple[int, ...] = ()  # common final margins a spread line must not be moved across

    @property
    def table(self) -> TeamTable | None:
        return TABLES.get(self.key)


# Standard deviations are long-run rules of thumb, used only to nudge a line by a point or two.
LEAGUES = {
    "nba": League("nba", "NBA", "basketball_nba",
                  {"KXNBAGAME": "winner", "KXNBASPREAD": "spread", "KXNBATOTAL": "total"},
                  margin_sd=12.0, total_sd=18.0, max_shift=2.0),
    "nfl": League("nfl", "NFL", "americanfootball_nfl",
                  {"KXNFLGAME": "winner", "KXNFLSPREAD": "spread", "KXNFLTOTAL": "total"},
                  margin_sd=13.5, total_sd=13.5, max_shift=1.0, key_numbers=(3, 7)),
    # College: softer lines but thinner Kalshi books. Tickers look like
    # KXNCAAMBGAME-26NOV06CSNKSU and team names like "Iowa St.", matched by school name.
    "ncaab": League("ncaab", "NCAA basketball", "basketball_ncaab",
                    {"KXNCAAMBGAME": "winner", "KXNCAAMBSPREAD": "spread", "KXNCAAMBTOTAL": "total"},
                    margin_sd=11.0, total_sd=16.0, max_shift=1.5),
    "ncaaf": League("ncaaf", "NCAA football", "americanfootball_ncaaf",
                    {"KXNCAAFGAME": "winner", "KXNCAAFSPREAD": "spread", "KXNCAAFTOTAL": "total"},
                    margin_sd=15.5, total_sd=16.0, max_shift=1.0, key_numbers=(3, 7)),
}

_TICKER = re.compile(
    r"^(?P<series>[A-Z0-9]+)-(?P<yy>\d{2})(?P<mon>[A-Z]{3})(?P<dd>\d{2})(?:\d{4})?(?P<code>[A-Z]+)"
    r"-(?P<outcome>[A-Z0-9.]+)$")
_MONTHS = {m: i for i, m in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
_LINE = re.compile(r"over\s+(\d+(?:\.\d+)?)", re.IGNORECASE)
_WINS_BY = re.compile(r"^(.*?)\s+wins?\s+by\s+over", re.IGNORECASE)
_MATCHUP = re.compile(r"^(.*?)\s+(?:at|vs\.?|@)\s+(.*?)(?:\s*:.*|\s+winner.*|\?)?$", re.IGNORECASE)


@dataclass
class SportsMarket:
    market: Market
    league: League
    kind: str  # winner | spread | total
    game_date: date  # date in the Kalshi ticker (US date of the game)
    game_code: str  # e.g. "LALBOS"
    outcome: str  # last part of the ticker, e.g. "LAL" or "BOS7"
    line: float | None  # spread/total line, e.g. 7.5

    @property
    def game_id(self) -> tuple:
        return (self.league.key, self.game_date, self.game_code)

    def team_queries(self) -> list[str]:
        """Strings that might name the team this market is about."""
        m = self.market
        out = []
        letters = re.sub(r"[^A-Z]", "", self.outcome)
        if letters:
            out.append(letters)
        for text in (m.title, m.event_title):
            hit = _WINS_BY.match(text or "")
            if hit:
                out.append(hit.group(1))
        if self.kind == "winner" and m.title:
            out.append(m.title)
        return out

    def matchup_queries(self) -> list[str]:
        hit = _MATCHUP.match(self.market.event_title or "")
        return [hit.group(1), hit.group(2)] if hit else []


def ticker_game(ticker: str) -> tuple[tuple, str] | None:
    """(game id, bet type) read from a Kalshi sports ticker alone, e.g.
    "KXNBASPREAD-26NOV12OKCDEN-DEN8" -> (("nba", date(2026, 11, 12), "OKCDEN"), "spread").
    Lets saved paper trades be tied back to their game. None for anything else."""
    hit = _TICKER.match(ticker or "")
    if not hit or hit["mon"] not in _MONTHS:
        return None
    for league in LEAGUES.values():
        if hit["series"] in league.series:
            try:
                day = date(2000 + int(hit["yy"]), _MONTHS[hit["mon"]], int(hit["dd"]))
            except ValueError:
                return None
            return (league.key, day, hit["code"]), league.series[hit["series"]]
    return None


def parse_sports_market(m: Market, league: League) -> SportsMarket | None:
    hit = _TICKER.match(m.ticker)
    if not hit or hit["series"] not in league.series or hit["mon"] not in _MONTHS:
        return None
    kind = league.series[hit["series"]]
    line = None
    if kind in ("spread", "total"):
        line = m.floor_strike
        if line is None:
            found = _LINE.search(f"{m.title} {m.event_title}")
            line = float(found.group(1)) if found else None
        if line is None:
            return None
    return SportsMarket(m, league, kind, date(2000 + int(hit["yy"]), _MONTHS[hit["mon"]], int(hit["dd"])),
                        hit["code"], hit["outcome"], line)


def _local_date(game: dict) -> date | None:
    start = odds.commence_time(game)
    return start.astimezone(EASTERN).date() if start else None


def _resolve(team_query: str, names: list[str], table: TeamTable | None) -> str | None:
    """The one name in `names` that `team_query` refers to, if exactly one."""
    if table and team_query in table.by_abbr:
        full = table.by_abbr[team_query]
        return full if full in names else None
    hits = [n for n in names if name_matches(n, team_query, table)]
    return hits[0] if len(hits) == 1 else None


def match_game(group: list[SportsMarket], games: list[dict]) -> dict | None:
    """Find the sportsbook game for all Kalshi markets that share a ticker suffix
    (winner, spreads and totals for one game). Requires exactly one match."""
    first = group[0]
    table = first.league.table
    pair = table.split_code(first.game_code) if table else None
    for window in (0, 1):  # same US date first, then allow a day either side
        nearby = [g for g in games
                  if (d := _local_date(g)) and abs((d - first.game_date).days) <= window]
        if pair:
            hits = [g for g in nearby if {g["home_team"], g["away_team"]} == set(pair)]
        else:
            queries = {q for sm in group for q in sm.team_queries() + sm.matchup_queries()}
            hits = [g for g in nearby
                    if all(any(name_matches(t, q, table) for q in queries)
                           for t in (g["home_team"], g["away_team"]))]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            return None
    return None


def market_team(sm: SportsMarket, game: dict) -> str | None:
    names = [game["away_team"], game["home_team"]]
    for q in sm.team_queries():
        team = _resolve(q, names, sm.league.table)
        if team:
            return team
    return None


@dataclass
class Edge:
    sm: SportsMarket
    game: dict
    team: str | None
    fair: odds.FairValue
    side: str  # YES or NO
    price: float
    win_prob: float
    injury: str = ""  # injury label from ESPN's report (see kalshi_bot.injuries), "" if none
    injury_risk: bool = False  # that label touches the team this bet needs

    @property
    def edge(self) -> float:
        """Expected profit per $1 contract after Kalshi's fee."""
        return self.win_prob - self.price - fee_per_contract(self.price)

    @property
    def score(self) -> float:
        """The edge, marked down when the sportsbooks' line had to be moved to Kalshi's
        line: the further the move, the rougher the fair price. Picks and slip legs are
        ranked and judged by this, so a nudged line has to clear a higher bar."""
        return self.edge - NUDGE_PENALTY * self.fair.max_shift

    @property
    def suspect(self) -> bool:
        """Too good to be true? Kalshi's game markets rarely sit this far from the books."""
        return self.edge >= SUSPECT_EDGE

    @property
    def mark(self) -> float | None:
        """What this side is worth on Kalshi right now: the middle of the bid and ask."""
        mid = self.sm.market.implied_probability
        if mid is None:
            return None
        return mid if self.side == "YES" else 1 - mid

    @property
    def matchup(self) -> str:
        return f"{self.game['away_team']} at {self.game['home_team']}"

    @property
    def starts(self) -> datetime | None:
        return odds.commence_time(self.game)

    @property
    def book_lines(self) -> str:
        """The sportsbooks' own line, e.g. "New York Giants -2.5" or "total 220.5"."""
        lines = self.fair.book_lines
        if not lines:
            return ""
        if self.sm.kind == "spread":
            return f"{self.team} " + " / ".join(f"{-x:+g}" for x in lines)
        return "total " + " / ".join(f"{x:g}" for x in lines)

    @property
    def bet(self) -> str:
        """What you're actually betting on, in sportsbook terms."""
        other = next((t for t in (self.game["away_team"], self.game["home_team"]) if t != self.team), "")
        line = self.sm.line
        if self.sm.kind == "winner":
            return f"{self.team} to win" if self.side == "YES" else f"{other} to win (NO on {self.team})"
        if self.sm.kind == "spread":
            if self.side == "YES":
                return f"{self.team} -{line:g} (must win by more than {line:g})"
            return f"{other} +{line:g} ({self.team} doesn't win by more than {line:g})"
        return f"Over {line:g} total points" if self.side == "YES" else f"Under {line:g} total points"

    @property
    def kalshi_market(self) -> str:
        """The market as the Kalshi app names it, e.g. "Over 38.5 points scored" or "Denver".
        Kalshi only lists one direction (always Over, always "wins by over"), so the bet
        above can be the opposite of this name: that's what buying NO is for."""
        title = (self.sm.market.title or "").strip().rstrip("?")
        if title:
            return title
        if self.sm.kind == "winner":
            return self.team or ""
        if self.sm.kind == "spread":
            return f"{self.team} wins by over {self.sm.line:g} points"
        return f"Over {self.sm.line:g} points scored"

    @property
    def kalshi_order(self) -> str:
        """How to place it in the Kalshi app: which button, on which market."""
        return f'{self.side} on "{self.kalshi_market}"'


def find_edges(markets: list[Market], games_by_league: dict[str, list[dict]],
               leagues: list[League], *, min_books: int = 2, max_days: float | None = None,
               now: datetime | None = None, stats: Counter | None = None,
               unmatched: list[str] | None = None) -> list[Edge]:
    """Every Kalshi side with a sportsbook fair price, best first by `Edge.score` (including
    negative edges, so callers can show near misses). Pass every game the odds feed returned, with
    `max_days`: games that already started or start later are skipped here, with the reason.
    Pass a list as `unmatched` to collect games that should have matched but didn't."""
    now = now or datetime.now(timezone.utc)
    stats = stats if stats is not None else Counter()
    groups: dict[tuple, list[SportsMarket]] = defaultdict(list)
    for m in markets:
        for league in leagues:
            sm = parse_sports_market(m, league)
            if sm:
                groups[sm.game_id].append(sm)
                break
        else:
            stats["not a winner/spread/total market we can read"] += 1

    def skip_reason(group: list[SportsMarket], game: dict | None) -> str | None:
        start = odds.commence_time(game) if game else None
        if start and start <= now:
            return "game already started"
        if start and start <= now + MIN_LEAD:
            return f"game starts in under {MIN_LEAD.seconds // 60} minutes"
        if max_days is not None:
            too_far = (start > now + timedelta(days=max_days) if start else
                       group[0].game_date > (now + timedelta(days=max_days)).astimezone(EASTERN).date())
            if too_far:
                return f"game more than {max_days:g} days out (--days)"
        if not game:
            return "no sportsbook odds for this game (not posted yet, or team names didn't match)"
        return None

    edges: list[Edge] = []
    for group in groups.values():
        league = group[0].league
        game = match_game(group, games_by_league.get(league.key, []))
        reason = skip_reason(group, game)
        if reason:
            stats[reason] += len(group)
            if not game and unmatched is not None and reason.startswith("no sportsbook"):
                title = next((sm.market.event_title for sm in group if _MATCHUP.match(sm.market.event_title or "")),
                             group[0].market.event_title)
                unmatched.append(f"{league.name} {group[0].game_date:%b %d}: {title}  [{group[0].market.event_ticker}]")
            continue
        for sm in group:
            team = market_team(sm, game) if sm.kind != "total" else None
            if sm.kind != "total" and not team:
                stats["couldn't tell which team the market is about"] += 1
                continue
            sd = league.total_sd if sm.kind == "total" else league.margin_sd
            fair = odds.fair_value(game, sm.kind, team=team, line=sm.line, sd=sd,
                                   max_shift=league.max_shift, min_books=min_books,
                                   key_numbers=league.key_numbers)
            if not fair:
                stats[f"fewer than {min_books} sportsbooks at or near Kalshi's line "
                      f"(Kalshi lists many alternate lines)"] += 1
                continue
            m = sm.market
            no_ask = m.no_ask or (round(1 - m.yes_bid, 2) if m.yes_bid else None)
            for side, price, prob in (("YES", m.yes_ask, fair.prob), ("NO", no_ask, 1 - fair.prob)):
                if price and 0.02 <= price <= 0.98:
                    edges.append(Edge(sm, game, team, fair, side, price, prob))
    edges.sort(key=lambda e: e.score, reverse=True)
    return edges


@dataclass
class SportsPick:
    edge: Edge
    sizing: Sizing
    liquidity_known: bool
    max_stake: float  # the cap that applied to this pick, in dollars
    max_price: float = 0.0  # still a pick up to this Kalshi price; above it the edge is too thin

    @property
    def expected_roi(self) -> float:
        return self.sizing.expected_profit / self.sizing.cost


def price_limit(e: Edge, min_edge: float) -> float:
    """The highest Kalshi price at which this is still a pick. Prices move between the
    post and the trade, so this is the number to check against before buying."""
    price = e.price
    while price + 0.01 < 0.99 and replace(e, price=round(price + 0.01, 2)).score >= min_edge:
        price = round(price + 0.01, 2)
    return price


def choose_picks(edges: list[Edge], *, bankroll: float, kelly_mult: float = 0.25,
                 max_pct: float = 0.02, min_pct: float = 0.01, game_cap_pct: float | None = None,
                 min_edge: float = 0.02, max_picks: int = 5,
                 min_prob: float = 0.15, max_prob: float = 0.85,
                 top_of_book: Callable[[str], TopOfBook | None] | None = None,
                 held: list[dict] | None = None, max_open_pct: float | None = None,
                 stats: Counter | None = None) -> list[SportsPick]:
    """Pick the best edges, at most one per game and bet type, and size them.

    Stake caps: `max_pct` of bankroll (2% = $30 on $1,500) when the fair price is solid
    (3+ sportsbooks at Kalshi's exact line that agree with each other, the order book was
    checked, the edge isn't suspiciously large, and there's no injury news on the team the
    bet needs). Otherwise `min_pct` (1% = $15). The
    total on any one game is capped at `game_cap_pct` (default: the same as max_pct), since
    a team's winner and spread markets move together.
    Sides with a fair chance outside `min_prob`..`max_prob` are skipped: the fair price is
    least reliable for long shots and heavy favorites.
    `held` is the paper trades still open from earlier runs (rows with ticker, side, cost).
    They aren't picked again, they count toward their game's cap, and with `max_open_pct`
    the total at risk across all open trades stays under that share of the bankroll.
    Kalshi's order book is checked right before sizing, so the price is current and the
    size never exceeds what's offered at that price."""
    stats = stats if stats is not None else Counter()
    game_cap = bankroll * (game_cap_pct if game_cap_pct is not None else max_pct)
    exposure: Counter = Counter()
    taken: set[tuple] = set()
    holding: set[tuple[str, str]] = set()
    at_risk = 0.0
    for row in held or []:
        try:
            cost = float(row.get("cost") or 0)
        except ValueError:
            cost = 0.0
        at_risk += cost
        holding.add((row.get("ticker", ""), (row.get("side") or "").upper()))
        game = ticker_game(row.get("ticker", ""))
        if game:
            exposure[game[0]] += cost
            taken.add(game)
    open_room = bankroll * max_open_pct - at_risk if max_open_pct is not None else None

    picks: list[SportsPick] = []
    for e in edges:
        if len(picks) >= max_picks or e.score < min_edge:
            break
        if not min_prob <= e.win_prob <= max_prob:
            # Sportsbook prices are least reliable at the extremes, so a "5% fair chance"
            # at 3 cents is usually not a real edge.
            stats[f"long shot or heavy favorite (fair chance outside {min_prob:.0%}-{max_prob:.0%}); "
                  f"sportsbook odds are unreliable there"] += 1
            continue
        if (e.sm.market.ticker, e.side) in holding:
            stats["already an open paper trade from an earlier run"] += 1
            continue
        slot = (e.sm.game_id, e.sm.kind)
        if slot in taken:
            stats["already have a pick of this type on this game"] += 1
            continue
        room = game_cap - exposure[e.sm.game_id]
        if room < 1:
            stats["already at the per-game limit"] += 1
            continue
        if open_room is not None and open_room < 1:
            stats[f"open paper trades already at {max_open_pct:.0%} of bankroll (--max-open-pct)"] += 1
            break

        available = None
        if top_of_book:
            try:
                top = top_of_book(e.sm.market.ticker)
            except Exception:
                top = None
            if top:
                price, available = (top.yes_ask, top.yes_ask_size) if e.side == "YES" else (top.no_ask, top.no_ask_size)
                if not price or available < 1:
                    stats["no one is selling that side right now"] += 1
                    continue
                e = replace(e, price=price)  # a copy, so the caller's list is untouched
                if e.score < min_edge:
                    stats["edge disappeared at the live order-book price"] += 1
                    continue
        solid = (e.fair.books >= 3 and e.fair.max_shift == 0 and available is not None
                 and e.fair.book_range <= BOOKS_AGREE and not e.suspect and not e.injury_risk)
        cap = bankroll * (max_pct if solid else min_pct)
        sizing = size_bet(e.win_prob, e.price, bankroll=bankroll, kelly_mult=kelly_mult,
                          max_stake=cap, available=available, game_room=room, open_room=open_room)
        if not sizing:
            stats["Kelly stake is less than one contract"] += 1
            continue
        picks.append(SportsPick(e, sizing, available is not None, cap, price_limit(e, min_edge)))
        taken.add(slot)
        exposure[e.sm.game_id] += sizing.cost
        if open_room is not None:
            open_room -= sizing.cost
    return picks


def kalshi_games_in_window(markets: list[Market], league: League, max_days: float,
                           now: datetime | None = None) -> int:
    """How many distinct games this league has on Kalshi from today through `max_days` out,
    judged by the date in the ticker. Free to compute, so a run can skip the odds call
    (3 credits) for a league with nothing on Kalshi, like college football midweek."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(EASTERN).date()
    last = (now + timedelta(days=max_days)).astimezone(EASTERN).date()
    games = set()
    for m in markets:
        sm = parse_sports_market(m, league)
        if sm and today <= sm.game_date <= last:
            games.add(sm.game_id)
    return len(games)


def in_window(game: dict, max_days: float, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    start = odds.commence_time(game)
    return bool(start) and now < start <= now + timedelta(days=max_days)


def load_sample(path) -> tuple[list[dict], dict[str, list[dict]], dict[str, TopOfBook]]:
    """Bundled offline data for `--sports --sample`. Games store "starts_in_hours" and
    tickers contain {DATE}, so the sample never goes stale."""
    import json
    from pathlib import Path

    data = json.loads(Path(path).read_text())
    now = datetime.now(timezone.utc)

    def start(hours: float) -> datetime:
        return now + timedelta(hours=hours)

    games_by_league = {}
    for league, games in data["games"].items():
        for g in games:
            g["commence_time"] = start(g.pop("starts_in_hours")).isoformat()
        games_by_league[league] = games
    markets, books = [], {}
    for raw in data["markets"]:
        stamp = start(raw.pop("starts_in_hours")).astimezone(EASTERN).strftime("%y%b%d").upper()
        raw["ticker"] = raw["ticker"].replace("{DATE}", stamp)
        raw["event_ticker"] = raw["ticker"].rsplit("-", 1)[0]
        if "book" in raw:
            books[raw["ticker"]] = TopOfBook(**raw.pop("book"))
        markets.append(raw)
    return markets, games_by_league, books


@dataclass
class Slip:
    """A multi-leg slip (Kalshi combo) with every leg from a different game.
    BEST 2 takes the two strongest legs (SAFE picks first). BOLD uses the best-value side
    from each game, priced at or near the sportsbooks' fair price; stacking legs multiplies
    the risk, so it's a long shot, not an edge bet. CHALK stacks favorites, no edge claimed."""
    legs: list[Edge]
    filler: frozenset = frozenset()  # tickers of legs that only fill the slip (see `fill_slip`)
    weak: frozenset = frozenset()  # tickers of legs priced a little worse than fair (see `weak_slip`)
    below_bar: bool = False  # shown with a warning: it missed the quality bar (see `weak_slip`)

    @property
    def real_legs(self) -> int:
        return sum(e.sm.market.ticker not in self.filler | self.weak for e in self.legs)

    @property
    def win_prob(self) -> float:
        """Assumes legs from different games are independent, which is close to true."""
        result = 1.0
        for leg in self.legs:
            result *= leg.win_prob
        return result

    @property
    def price(self) -> float:
        """What the slip costs per $1 payout if Kalshi priced it as the legs multiplied.
        Kalshi's real combo quote is usually higher."""
        result = 1.0
        for leg in self.legs:
            result *= leg.price
        return result

    @property
    def fair_payout(self) -> float:
        """Fair payout multiple, e.g. 12.5 means a $1 bet should return $12.50."""
        return 1 / self.win_prob

    @property
    def first_start(self) -> datetime | None:
        """When the earliest leg's game starts: the slip has to be placed before then."""
        starts = [leg.starts for leg in self.legs if leg.starts]
        return min(starts) if starts else None


BoldSlip = Slip  # older name


SLIP_MIN_EDGE = 0.005  # a "real" slip leg beats fair by this much (after fee and nudge penalty)
SLIP_FILLER_EDGE = 0.0  # a filler leg is at least fair: it tops a fun slip up, and is never negative
SLIP_WEAK_EDGE = -0.02  # the worst leg a below-the-bar slip may use: within 2 cents of fair
SLIP_MIN_REAL = 2  # a fun slip needs this many real legs before filler may complete it
WEAK_MIN_REAL = 1  # a below-the-bar slip still needs one real leg, or it sits out


def slip_legs(edges: list[Edge], *, limit: int, min_edge: float = -0.02,
              min_prob: float = 0.30, max_prob: float = 0.80, exact_only: bool = False) -> list[Edge]:
    """The legs a fun slip may use: the best side from each game, up to `limit` games.
    Each must clear `min_edge` (judged on `Edge.score`, so a nudged line needs more), sit
    between `min_prob` and `max_prob`, not be flagged suspect and, with `exact_only`, need
    no line adjustment at all."""
    chosen: list[Edge] = []
    games: set[tuple] = set()
    for e in edges:  # already sorted best first
        if len(chosen) >= limit:
            break
        if e.score < min_edge:
            break
        if e.sm.game_id in games or not min_prob <= e.win_prob <= max_prob:
            continue
        if e.suspect:
            continue  # an edge that big is likelier a data problem; don't build a slip on it
        if exact_only and e.fair.max_shift > 0:
            continue  # only legs where the sportsbooks' line is exactly Kalshi's line
        chosen.append(e)
        games.add(e.sm.game_id)
    return chosen


def build_bold_slip(edges: list[Edge], *, legs: int = 4, min_edge: float = -0.02,
                    min_prob: float = 0.30, max_prob: float = 0.80,
                    min_legs: int | None = None, exact_only: bool = False) -> Slip | None:
    """Best edge from each game, up to `legs` games (see `slip_legs`). None if fewer than
    `min_legs` games qualify (default: 3, or `legs` if smaller). The run itself passes
    `min_edge=SLIP_MIN_EDGE` and the full leg count, so a slip is skipped rather than
    padded with legs that are only "close to fair"."""
    chosen = slip_legs(edges, limit=legs, min_edge=min_edge, min_prob=min_prob,
                       max_prob=max_prob, exact_only=exact_only)
    need = min_legs if min_legs is not None else min(legs, 3)
    return Slip(chosen) if len(chosen) >= need else None


def fill_slip(edges: list[Edge], *, legs: int, need: int | None = None,
              min_edge: float = SLIP_MIN_EDGE, filler_edge: float = SLIP_FILLER_EDGE,
              min_real: int = SLIP_MIN_REAL, exact_only: bool = False) -> tuple[Slip | None, list[Edge]]:
    """A BOLD slip: real legs first (score >= `min_edge`), topped up to
    `legs` with filler legs (score >= `filler_edge`, so at least fair) and marked as such.
    Needs `need` legs in all (default: `legs`) and `min_real` real ones. Returns
    (slip or None, the real legs found), so a slip that sits out can say what it had."""
    floor = min(min_edge, filler_edge)
    chosen = slip_legs(edges, limit=legs, min_edge=floor, exact_only=exact_only)  # best first
    real = [e for e in chosen if e.score >= min_edge]
    need = legs if need is None else need
    if len(chosen) < need or len(real) < min(min_real, need):
        return None, real
    return Slip(chosen, frozenset(e.sm.market.ticker for e in chosen if e.score < min_edge)), real


def weak_slip(edges: list[Edge], *, legs: int, need: int | None = None,
              min_edge: float = SLIP_MIN_EDGE, filler_edge: float = SLIP_FILLER_EDGE,
              weak_edge: float = SLIP_WEAK_EDGE, exact_only: bool = False,
              min_real: int = WEAK_MIN_REAL) -> Slip | None:
    """What a slip that missed the bar would look like, to show with a warning instead of
    hiding it: the best legs available down to `weak_edge` (a little worse than fair),
    with filler and weak legs marked and `below_bar` set. None if even that can't find
    `need` legs, or if fewer than `min_real` of them are real: a slip made only of legs at
    or worse than fair is just paying Kalshi's combo markup, so it sits out instead."""
    floor = min(min_edge, filler_edge, weak_edge)
    chosen = slip_legs(edges, limit=legs, min_edge=floor, exact_only=exact_only)
    if len(chosen) < (legs if need is None else need):
        return None
    if sum(e.score >= min_edge for e in chosen) < min_real:
        return None
    return Slip(chosen,
                filler=frozenset(e.sm.market.ticker for e in chosen if filler_edge <= e.score < min_edge),
                weak=frozenset(e.sm.market.ticker for e in chosen if e.score < min(filler_edge, min_edge)),
                below_bar=True)


def shared_legs(slips: list[Slip], min_slips: int = 3) -> list[tuple[Edge, int]]:
    """Legs that sit in `min_slips` or more of today's slips, most-shared first. The slips
    all draw on the same few best legs, so one miss can sink several at once: they are
    not separate bets."""
    seen: dict[tuple[str, str], tuple[Edge, int]] = {}
    for slip in slips:
        for e in slip.legs:
            key = (e.sm.market.ticker, e.side)
            seen[key] = (e, seen.get(key, (e, 0))[1] + 1)
    shared = [pair for pair in seen.values() if pair[1] >= min_slips]
    return sorted(shared, key=lambda pair: pair[1], reverse=True)


def build_best2(edges: list[Edge], *, picks: list[SportsPick] | None = None,
                min_edge: float = SLIP_MIN_EDGE) -> Slip | None:
    """BEST 2: the two strongest legs from different games, whenever there are two. SAFE
    picks go first (strongest edge first), so on a day with two SAFE picks this is them
    stacked (the old SAFE COMBO); the rest is filled with the best real slip legs."""
    chosen: list[Edge] = []
    games: set[tuple] = set()
    pool = [p.edge for p in sorted(picks or [], key=lambda p: p.edge.edge, reverse=True)]
    pool += slip_legs(edges, limit=len(edges), min_edge=min_edge)
    for e in pool:
        if len(chosen) < 2 and e.sm.game_id not in games:
            chosen.append(e)
            games.add(e.sm.game_id)
    return Slip(chosen) if len(chosen) == 2 else None


CHALK_MIN_PROB = 0.55  # a CHALK leg is a real favorite...
CHALK_MAX_PROB = 0.95  # ...but not a near-lock that adds nothing and has a thin Kalshi book
CHALK_WORST_EDGE = -0.03  # and isn't priced more than 3 cents worse than the books' fair price


def build_chalk_slip(edges: list[Edge], *, legs: int = 7, need: int | None = None,
                     min_prob: float = CHALK_MIN_PROB, max_prob: float = CHALK_MAX_PROB,
                     worst_edge: float = CHALK_WORST_EDGE) -> tuple[Slip | None, list[Edge]]:
    """CHALK: the day's biggest favorites, stacked. One game-winner leg per game (the side
    the sportsbooks make likeliest to win), heaviest favorites first, up to `legs`. No edge
    is claimed: legs only have to sit between `min_prob` and `max_prob` and be priced no
    worse than `worst_edge` against fair; legs priced worse than fair are marked weak.
    Needs `need` legs (default: 5, or `legs` if smaller). Returns (slip or None, the
    favorites found)."""
    best: dict[tuple, Edge] = {}
    for e in edges:
        if e.sm.kind != "winner" or e.suspect or e.score < worst_edge:
            continue
        if not min_prob <= e.win_prob <= max_prob:
            continue
        cur = best.get(e.sm.game_id)
        # YES on one team and NO on the other are the same bet: keep the cheaper one.
        if cur is None or (round(e.win_prob, 3), e.score) > (round(cur.win_prob, 3), cur.score):
            best[e.sm.game_id] = e
    chosen = sorted(best.values(), key=lambda e: e.win_prob, reverse=True)[:max(legs, 0)]
    need = min(5, legs) if need is None else need
    if legs <= 0 or len(chosen) < need:
        return None, chosen
    return Slip(chosen, weak=frozenset(e.sm.market.ticker for e in chosen if e.edge < 0)), chosen

