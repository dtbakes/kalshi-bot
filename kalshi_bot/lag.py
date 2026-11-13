"""Lag alerts: catch Kalshi lagging the sportsbooks, not just disagreeing with them.

When news breaks (a star ruled out an hour before tip-off), sportsbooks move their line
within a minute or two. Kalshi's price is set by people trading, and it can sit at the old
price for a while. In that window the other side is on sale at an out-of-date price.

How it's spotted: every run (the daily picks and each lag check) saves a snapshot of the
books' fair chance and Kalshi's price for every market it compared. A lag check compares
now with the last snapshot. It's a LAG when, for one side of a market:

1. the books' fair chance for that side went up by at least `min_move` (3 points),
2. Kalshi's price for it moved less than half as much (it hasn't caught up), and
3. buying it now still beats the books' fair price after Kalshi's fee by the usual margin.

Those then go through the same checks and sizing as SAFE picks (live order book, Kelly,
caps, nothing already held) and are paper-traded as their own tier, "lag", so the
scoreboard shows whether they work.

Credits: a lag check asks the odds feed only for the bet types in `markets` (game winners
by default, 1 credit per league) and only for leagues with a game on Kalshi in the next few
hours. With `budget_ok`, it also never spends credits the daily runs will need before the
monthly reset.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .sports import Edge

SNAPSHOT_FILE = "lag_snapshots.json"
KEEP = timedelta(days=1)  # forget snapshots older than this
MIN_GAP = timedelta(minutes=10)  # a snapshot newer than this can't show a move yet
MAX_AGE = timedelta(hours=12)  # older than this, Kalshi has had all the time it needs

# Odds API bet types -> this bot's market kinds (and the Kalshi series to fetch).
KINDS = {"h2h": "winner", "spreads": "spread", "totals": "total"}


@dataclass
class Lag:
    edge: Edge
    fair_then: float  # the books' fair chance for this side at the last snapshot
    mark_then: float  # Kalshi's price for this side then (bid/ask middle)
    mark_now: float
    since: datetime  # when the last snapshot was taken

    @property
    def book_move(self) -> float:
        return self.edge.win_prob - self.fair_then

    @property
    def kalshi_move(self) -> float:
        return self.mark_now - self.mark_then


def _when(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def load_snapshots(out_dir: Path) -> dict[str, dict]:
    try:
        data = json.loads((out_dir / SNAPSHOT_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_snapshots(out_dir: Path, edges: list[Edge], now: datetime | None = None) -> int:
    """Remember what the books and Kalshi said about every market in `edges` (YES side).
    Older snapshots of other markets are kept for a day. Returns how many were saved."""
    now = now or datetime.now(timezone.utc)
    snaps = {t: s for t, s in load_snapshots(out_dir).items()
             if (_when(s.get("at")) or now - 2 * KEEP) > now - KEEP}
    saved = set()
    for e in edges:
        ticker = e.sm.market.ticker
        mid = e.sm.market.implied_probability
        if ticker in saved or mid is None:
            continue
        snaps[ticker] = {"fair": round(e.fair.prob, 4), "mid": round(mid, 4), "books": e.fair.books,
                         "at": now.isoformat(timespec="seconds")}
        saved.add(ticker)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / (SNAPSHOT_FILE + ".tmp")
    tmp.write_text(json.dumps(snaps, indent=0))
    os.replace(tmp, out_dir / SNAPSHOT_FILE)
    return len(saved)


def find_lags(edges: list[Edge], snapshots: dict[str, dict], *, min_move: float = 0.03,
              follow: float = 0.5, min_edge: float = 0.02, now: datetime | None = None) -> list[Lag]:
    """Sides where the books moved at least `min_move` toward them since the last snapshot,
    Kalshi moved less than `follow` times as much, and the edge now clears `min_edge`.
    Biggest gap first."""
    now = now or datetime.now(timezone.utc)
    lags: list[Lag] = []
    for e in edges:
        snap = snapshots.get(e.sm.market.ticker)
        since = _when((snap or {}).get("at"))
        mid = e.sm.market.implied_probability
        if not snap or not since or mid is None or not MIN_GAP <= now - since <= MAX_AGE:
            continue
        yes = e.side == "YES"
        fair_then = snap["fair"] if yes else 1 - snap["fair"]
        mark_then = snap["mid"] if yes else 1 - snap["mid"]
        lag = Lag(e, fair_then, mark_then, mid if yes else 1 - mid, since)
        if lag.book_move >= min_move and lag.kalshi_move < follow * lag.book_move and e.score >= min_edge:
            lags.append(lag)
    lags.sort(key=lambda g: g.book_move - g.kalshi_move, reverse=True)
    return lags


def days_until_reset(today: date, reset_day: int = 1) -> int:
    """Days from today up to the odds feed's monthly credit reset (today counts)."""
    reset_day = min(max(reset_day, 1), 28)
    nxt = today.replace(day=reset_day)
    if nxt <= today:
        nxt = (nxt.replace(day=1) + timedelta(days=32)).replace(day=reset_day)
    return (nxt - today).days


def budget_ok(credits: int | None, cost: int, *, today: date, reserve_per_day: float,
              reset_day: int = 1, spent_today: int = 0) -> tuple[bool, str]:
    """May a lag check spend `cost` credits? What's left after the daily runs' share
    (`reserve_per_day` credits a day until the monthly reset) is spread evenly over the
    days left, so the spare credits don't all go on the 1st. `spent_today` is what lag
    checks already spent today. An unknown balance is allowed once: the reply says it."""
    if credits is None:
        return True, "credits left unknown; this check will find out"
    days = days_until_reset(today, reset_day)
    spare = credits - reserve_per_day * days  # what the daily runs won't need
    allowance = (spare + spent_today) / days  # today's fair share of it
    if spare >= cost and spent_today + cost <= allowance:
        return True, f"{credits} credits left, about {allowance:.0f} a day to spare for lag checks"
    if spare < cost:
        return False, (f"{credits} credits left and the daily runs need about {reserve_per_day * days:.0f} "
                       f"until the monthly reset, so no lag check this time")
    return False, (f"today's share of the spare credits (about {allowance:.0f}) is used up; "
                   f"lag checks resume tomorrow")
