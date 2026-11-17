"""Sportsbook odds from The Odds API (the-odds-api.com), turned into fair win probabilities.

Why: sportsbooks set sharp lines on NBA/NFL games. Remove their built-in margin (the "vig")
and you get a fair probability for each side. When Kalshi sells that side for less than the
fair probability (after Kalshi's fee), that's an edge.

Free tier: 500 credits a month. One call for one league with winners, spreads and totals
from US books costs 3 credits, so a run with all four leagues in season costs 12. Responses
are cached for a few minutes so re-running doesn't spend credits.
"""

from __future__ import annotations

import hashlib
import json
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import NormalDist

import requests

ODDS_URL = "https://api.the-odds-api.com/v4/sports/{sport}/odds"
SPORTS_URL = "https://api.the-odds-api.com/v4/sports"  # list of sports; costs no credits
CREDITS_PER_CALL = 3  # one league, three bet types (h2h, spreads, totals), one region
ALL_MARKETS = "h2h,spreads,totals"


# The books asked for by default. The Odds API charges a list of up to 10 books the same as
# one region, so this costs exactly what `regions=us` did, but it adds Pinnacle (the
# sharpest book, listed under Europe) and drops the paid-plan-only books (Caesars,
# Fanatics) that the free tier never returned anyway. Set ODDS_BOOKMAKERS to change it,
# or to "off" to go back to ODDS_REGIONS.
DEFAULT_BOOKMAKERS = ("pinnacle,betonlineag,lowvig,betanysports,"
                      "draftkings,fanduel,betmgm,betrivers,bovada,espnbet")


def _count(text: str | None) -> int:
    return len([x for x in (text or "").split(",") if x.strip()])


def credits_for(markets: str = ALL_MARKETS, regions: str = "us", bookmakers: str | None = None) -> int:
    """What one call costs: one credit per bet type per region, where every 10 books in a
    `bookmakers` list count as one region."""
    places = -(-_count(bookmakers) // 10) if _count(bookmakers) else _count(regions)
    return max(1, _count(markets)) * max(1, places)


def bookmakers_setting(value: str | None) -> str | None:
    """ODDS_BOOKMAKERS as given: unset or blank means the default list, "off" means
    use ODDS_REGIONS instead (None)."""
    value = (value or "").strip()
    if value.lower() in ("off", "none", "regions"):
        return None
    return ",".join(x.strip() for x in (value or DEFAULT_BOOKMAKERS).split(",") if x.strip())
_NORMAL = NormalDist()


class OddsAPIError(RuntimeError):
    pass


def fetch_odds(sport_key: str, api_key: str, *, regions: str = "us",
               cache_dir: Path | None = None, cache_minutes: float = 10,
               timeout: int = 20, markets: str = ALL_MARKETS,
               bookmakers: str | None = None) -> tuple[list[dict], str | None]:
    """Upcoming games with moneyline, spread and total odds from each bookmaker (or just
    the bet types in `markets`, which costs less: see credits_for). With `bookmakers`
    (a comma-separated list of book keys), those books are asked for instead of `regions`.
    Returns (games, credits_remaining). Never puts the API key in an error message."""
    suffix = "" if markets == ALL_MARKETS else "-" + markets.replace(",", "_")
    where = ("books" + hashlib.sha1(bookmakers.encode()).hexdigest()[:8] if bookmakers
             else regions.replace(",", "_"))
    cache = cache_dir / f"{sport_key}-{where}{suffix}.json" if cache_dir else None
    if cache and cache.exists():
        saved = json.loads(cache.read_text())
        if time.time() - saved["fetched_at"] < cache_minutes * 60:
            return saved["games"], "cached"

    params = {"apiKey": api_key, "markets": markets, "oddsFormat": "american", "dateFormat": "iso"}
    if bookmakers:
        params["bookmakers"] = bookmakers
    else:
        params["regions"] = regions
    try:
        resp = requests.get(ODDS_URL.format(sport=sport_key), params=params, timeout=timeout)
    except requests.RequestException as e:
        raise OddsAPIError(f"couldn't reach The Odds API ({type(e).__name__})") from None
    if resp.status_code == 401:
        raise OddsAPIError("The Odds API rejected the key. Check ODDS_API_KEY in your .env file.")
    if resp.status_code == 429:
        raise OddsAPIError("The Odds API says you're out of credits or sending too fast. "
                           "The free tier resets monthly.")
    if resp.status_code == 422:
        raise OddsAPIError(f"The Odds API doesn't know the sport '{sport_key}' (or it's off-season).")
    if resp.status_code >= 400:
        raise OddsAPIError(f"The Odds API returned HTTP {resp.status_code}.")
    games = resp.json()
    remaining = resp.headers.get("x-requests-remaining")
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"fetched_at": time.time(), "games": games}))
    return games, remaining


def credits_left(value) -> int | None:
    """The x-requests-remaining header as a number ("412" or "412.0"), else None."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def fetch_credits(api_key: str, timeout: int = 15) -> int | None:
    """Check the key and read how many credits are left, using an endpoint that costs
    none. Raises OddsAPIError (never containing the key) if the key is rejected or the
    service can't be reached. None if the key works but no count came back."""
    try:
        resp = requests.get(SPORTS_URL, params={"apiKey": api_key}, timeout=timeout)
    except requests.RequestException as e:
        raise OddsAPIError(f"couldn't reach The Odds API ({type(e).__name__})") from None
    if resp.status_code == 401:
        raise OddsAPIError("The Odds API rejected the key. Check ODDS_API_KEY in your .env file.")
    if resp.status_code >= 400:
        raise OddsAPIError(f"The Odds API returned HTTP {resp.status_code}.")
    return credits_left(resp.headers.get("x-requests-remaining"))


def american_to_prob(price: float) -> float:
    """-150 -> 0.600, +130 -> 0.435 (includes the book's margin)."""
    price = float(price)
    return -price / (-price + 100) if price < 0 else 100 / (price + 100)


def devig(probs: list[float]) -> list[float]:
    """Remove the bookmaker's margin so the outcomes add up to 100%.

    Two outcomes (every market this bot reads): take the same amount off each side. For
    two outcomes that is exactly what Shin's method gives, and it tracks real results
    better than scaling both sides by one factor, because books pad the underdog's price
    the most. Example: -300 / +250 makes the underdog 26.8%, where scaling says 27.6%.
    Any other number of outcomes: scale them, the simple method."""
    if len(probs) == 2:
        a, b = probs
        return [(1 + a - b) / 2, (1 + b - a) / 2]
    total = sum(probs)
    return [p / total for p in probs]


def shift_line(prob_over: float, book_line: float, target_line: float, sd: float) -> float:
    """Move a probability from one line to a nearby one, treating the final margin (or
    total) as a normal distribution with standard deviation `sd`.
    prob_over = P(result > book_line); returns P(result > target_line).
    A rough approximation, especially in the NFL where 3 and 7 are much more common
    margins than a bell curve says, so callers only allow small shifts."""
    prob_over = min(max(prob_over, 1e-6), 1 - 1e-6)
    mean = book_line + sd * _NORMAL.inv_cdf(prob_over)
    return 1 - _NORMAL.cdf((target_line - mean) / sd)


EXACT_BOOKS = 3  # with this many books at Kalshi's exact line, ignore the books that need nudging

# Sharp books: they take big bets from professionals and move their lines fast, so their
# prices predict results better than the big US apps, which shade lines toward what the
# public likes to bet. Weights inside the sharp group: Pinnacle is the benchmark.
SHARP_BOOKS = {"pinnacle": 3.0, "circasports": 2.0, "betonlineag": 1.0, "lowvig": 1.0,
               "betanysports": 1.0, "bookmaker": 1.0}
SHARP_SHARE = 0.75  # when a sharp book prices the bet, it sets this share of the fair price


def is_sharp(book_key: str | None) -> bool:
    return (book_key or "").lower() in SHARP_BOOKS


def blend(probs: dict[str, tuple[str | None, float]]) -> tuple[float, list[str]]:
    """The fair probability from each book's own fair probability, given as
    {book name: (book key, probability)}. With no sharp book: the median, as before.
    With sharp books: SHARP_SHARE from their weighted average (Pinnacle counts 3x), the
    rest from the median of the other books (or all of it, if only sharp books priced it).
    Returns (probability, names of the sharp books used)."""
    sharp = {name: (SHARP_BOOKS[key.lower()], p) for name, (key, p) in probs.items() if is_sharp(key)}
    rest = [p for name, (_, p) in probs.items() if name not in sharp]
    if not sharp:
        return statistics.median(rest), []
    weight = sum(w for w, _ in sharp.values())
    sharp_prob = sum(w * p for w, p in sharp.values()) / weight
    if not rest:
        return sharp_prob, sorted(sharp)
    return SHARP_SHARE * sharp_prob + (1 - SHARP_SHARE) * statistics.median(rest), sorted(sharp)


@dataclass
class FairValue:
    prob: float  # fair probability that the Kalshi market resolves YES
    books: int  # how many bookmakers went into the estimate
    max_shift: float = 0.0  # biggest line adjustment used, in points (0 = exact line)
    by_book: dict[str, float] = field(default_factory=dict)
    book_lines: list[float] = field(default_factory=list)  # the books' own lines (spread/total)
    sharp: list[str] = field(default_factory=list)  # sharp books that weighed in (see `blend`)
    median: float | None = None  # the plain median across every book, for comparison

    @property
    def sharp_label(self) -> str:
        """Which sharp books set the price, in plain words. Says "Pinnacle-weighted" only
        when Pinnacle actually priced this bet; otherwise names the other sharp books.
        "" when no sharp book weighed in."""
        if not self.sharp:
            return ""
        if any(name.lower() == "pinnacle" for name in self.sharp):
            return "Pinnacle-weighted"
        return f"sharp-book-weighted ({', '.join(self.sharp)})"

    @property
    def source(self) -> str:
        """Where the fair price came from, in a few words, e.g. "Pinnacle-weighted, 6 books"."""
        if self.sharp:
            return f"{self.sharp_label}, {self.books} books"
        return f"median of {self.books} books, no sharp book"

    @property
    def book_range(self) -> float:
        """How far apart the books are (highest fair chance minus lowest). A wide range
        means the line is moving or one book is stale, so the median is less trustworthy."""
        values = list(self.by_book.values())
        return max(values) - min(values) if values else 0.0


def _two_way(market: dict) -> list[dict] | None:
    outcomes = market.get("outcomes") or []
    return outcomes if len(outcomes) >= 2 else None


def crosses_key_number(a: float, b: float, key_numbers: tuple[int, ...]) -> bool:
    """True if moving a spread line from `a` to `b` touches a margin that games land on
    far more (or far less) often than a bell curve expects: a key number such as 3 or 7
    in football, or 0 (games almost never end level).
    Both ends count. A sportsbook line of exactly -3 refunds the bet when the margin is 3,
    so turning it into Kalshi's "wins by over 3.5" depends entirely on how often the
    margin is exactly 3, which is the one thing the bell curve gets badly wrong.
    Moving -2.5 to -3.5 or -3 to -3.5 touches 3; moving -3.5 to -4.5 doesn't."""
    lo, hi = sorted((a, b))
    return any(lo <= sign * k <= hi for k in (0, *key_numbers) for sign in (1, -1))


def book_probability(book: dict, kind: str, *, team: str | None, line: float | None,
                     sd: float, max_shift: float,
                     key_numbers: tuple[int, ...] = ()) -> tuple[float, float, float | None] | None:
    """One bookmaker's fair probability for a Kalshi-style question, plus how far the line
    had to be moved, plus the book's own line. kind: 'winner' (team wins), 'spread' (team
    wins by more than line), 'total' (combined points over line). None if this book doesn't
    offer it, its line is too far from Kalshi's, or (spreads) moving it would touch a key
    number like 3 or 7 in football, where a bell curve badly underestimates how often
    games land exactly on that margin."""
    key = {"winner": "h2h", "spread": "spreads", "total": "totals"}[kind]
    market = next((m for m in book.get("markets", []) if m.get("key") == key), None)
    outcomes = _two_way(market) if market else None
    if not outcomes:
        return None
    fair = devig([american_to_prob(o["price"]) for o in outcomes])
    by_name = {o["name"]: (o, p) for o, p in zip(outcomes, fair)}

    if kind == "winner":
        return (by_name[team][1], 0.0, None) if team in by_name else None

    if kind == "spread":
        if team not in by_name or by_name[team][0].get("point") is None:
            return None
        outcome, prob = by_name[team]
        book_line = -float(outcome["point"])  # "-6.5" means the team must win by more than 6.5
    else:
        if "Over" not in by_name or by_name["Over"][0].get("point") is None:
            return None
        outcome, prob = by_name["Over"]
        book_line = float(outcome["point"])

    shift = abs(line - book_line)
    if shift < 1e-9:
        return prob, 0.0, book_line
    if shift > max_shift:
        return None
    if kind == "spread" and crosses_key_number(book_line, line, key_numbers):
        return None
    return shift_line(prob, book_line, line, sd), shift, book_line


def fair_value(game: dict, kind: str, *, team: str | None = None, line: float | None = None,
               sd: float = 13.0, max_shift: float = 1.5, min_books: int = 2,
               key_numbers: tuple[int, ...] = ()) -> FairValue | None:
    """Fair probability across bookmakers, leaning on the sharp ones (see `blend`). None if
    fewer than `min_books` offer it (at or near the Kalshi line). When at least EXACT_BOOKS
    books post Kalshi's exact line, only those are used: a real quote at the line beats one
    moved there with a formula."""
    exact: dict[str, tuple] = {}
    nudged: dict[str, tuple] = {}
    for book in game.get("bookmakers", []):
        result = book_probability(book, kind, team=team, line=line, sd=sd, max_shift=max_shift,
                                  key_numbers=key_numbers)
        if result:
            name = book.get("title") or book.get("key", "?")
            (exact if result[1] == 0 else nudged)[name] = (*result, book.get("key"))
    used = exact if len(exact) >= max(min_books, EXACT_BOOKS) else {**exact, **nudged}
    if len(used) < min_books:
        return None
    by_book = {name: r[0] for name, r in used.items()}
    lines = sorted({r[2] for r in used.values() if r[2] is not None})
    prob, sharp = blend({name: (r[3], r[0]) for name, r in used.items()})
    return FairValue(prob, len(by_book), max(r[1] for r in used.values()), by_book, lines,
                     sharp, statistics.median(by_book.values()))


def commence_time(game: dict) -> datetime | None:
    value = game.get("commence_time")
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def upcoming(games: list[dict], now: datetime | None = None) -> list[dict]:
    """Drop games that already started: their odds are live in-game prices."""
    now = now or datetime.now(timezone.utc)
    return [g for g in games if (commence_time(g) or now) > now]
