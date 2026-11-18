"""Paper trading: log every estimate and pick, then score them once the markets settle.

Two CSV files in output/ (open them in Excel, Numbers or VS Code):
- estimates.csv: every market Claude looked at, with its odds and the market's odds.
  This is the real test: over many markets, is the bot more accurate than the market?
- paper_trades.csv: every pick, with a pretend stake and its profit or loss once settled.
- sports_trades.csv: sports-mode SAFE picks (sportsbook fair price vs Kalshi), sized by Kelly,
  plus what the books and Kalshi said the last time each one was looked at again.
- bold_slips.csv: the multi-leg slips (BEST 2, BOLD, CHALK; older rows also hold the
  retired SAFE COMBO, SHARP, CRAZY and LUDICROUS).
- slip_legs.csv: every leg of every logged slip, scored on its own. A slip needs every leg
  to hit, so it takes hundreds of slips to judge them; legs settle one by one and say much
  sooner whether Choppa's legs are any good.

A row's `result` is empty while it's open, then "won", "lost" or "void" (Kalshi settled
it with no winner, or never settled it).
"""

from __future__ import annotations

import csv
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .analyst import MarketEstimate
from .kalshi import BASE_URL, Market, _get_with_retry
from .picks import Pick, taker_fee
from .sizing import fee_per_contract
from .sports import EASTERN, ticker_game

ESTIMATE_FIELDS = ["logged_at", "ticker", "market", "category", "resolves_at",
                   "market_prob_yes", "bot_prob_yes", "confidence", "result"]
SPORTS_FIELDS = ["logged_at", "ticker", "league", "game", "starts", "bet_type", "bet", "side",
                 "price", "contracts", "fee", "cost", "fair_prob", "edge", "books", "line_shift",
                 "limited_by", "result", "pnl",
                 # Line check: Kalshi's mid price when logged, then the books' fair chance and
                 # Kalshi's mid price at the most recent later run before the game.
                 "entry_mark", "last_fair", "last_mark", "last_checked",
                 # "safe" for the daily SAFE picks, "lag" for lag alerts (blank in older rows = safe).
                 "tier", "settled_at"]
SPORTS_TIERS = ("safe", "lag")
BOLD_FIELDS = ["logged_at", "tier", "legs", "bets", "fair_prob", "price", "stake", "result", "pnl", "settled_at",
               "warned"]  # "1" for a slip posted below the bar: scored on its own line, not with its tier
LEG_FIELDS = ["logged_at", "tiers", "ticker", "side", "league", "game", "starts", "bet_type", "bet",
              "price", "fair_prob", "edge", "leg_type",  # real, filler, weak (worse than fair) or favorite (CHALK)
              "entry_mark", "last_fair", "last_mark", "last_checked", "result", "settled_at"]
LEG_TYPES = ("real", "filler", "weak", "favorite")
TRADE_FIELDS = ["logged_at", "ticker", "market", "side", "price", "contracts", "cost",
                "bot_win_prob", "edge", "confidence", "result", "pnl"]

WARNED_TIER = "below the bar"  # every slip posted with a warning, pooled, kept out of the main record
SLIP_TIERS = ("best 2", "bold", "chalk", WARNED_TIER,
              # Retired 2026-11-18 (still scored, from older rows): SAFE COMBO went into BEST 2;
              # SHARP, CRAZY and LUDICROUS shared BOLD's legs, so they were the same bet again.
              "safe combo", "sharp", "crazy", "ludicrous")
RETIRED_TIERS = ("safe combo", "sharp", "crazy", "ludicrous")
DAILY_TIERS = ("best 2", "sharp", "bold", "crazy", "ludicrous", "chalk")  # fun slips: one of each per day is plenty
STALE_AFTER = timedelta(days=10)  # no result this long after the game: treat it as void
LATER_LOOK = timedelta(minutes=30)  # a re-check sooner than this says nothing about line movement


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def _write(path: Path, fields: list[str], rows: list[dict]) -> None:
    """Write to a temporary file, then swap it in, so a run that's cut off halfway (laptop
    lid closed, crash) can never leave a half-written history file behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, restval="", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)


def _when(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def _num(value, default: float | None = None) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _scored(rows: list[dict]) -> list[dict]:
    """Rows with a real result. Void rows count as neither settled nor open."""
    return [r for r in rows if r["result"] in ("won", "lost")]


def _raw_tier(row: dict) -> str:
    return row.get("tier") or "bold"


def _tier(row: dict) -> str:
    """The scoreboard line a slip counts toward: its own tier, or the pooled below-the-bar
    line when it was posted with a warning."""
    return WARNED_TIER if row.get("warned") else _raw_tier(row)


def sports_tier(row: dict) -> str:
    """"safe" or "lag" for a sports_trades.csv row."""
    return row.get("tier") or "safe"


def record_run(markets: list[Market], estimates: dict[str, MarketEstimate], picks: list[Pick],
               out_dir: Path, stake: float = 10.0) -> int:
    """Append this run's estimates and picks. A market that's already logged and still
    open isn't logged again, so running the bot twice a day doesn't double count.
    Returns how many new paper trades were added."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    est_path = out_dir / "estimates.csv"
    est_rows = _read(est_path)
    open_tickers = {r["ticker"] for r in est_rows if not r["result"]}
    for m in markets:
        est = estimates.get(m.ticker)
        if est is None or m.ticker in open_tickers:
            continue
        est_rows.append({
            "logged_at": now, "ticker": m.ticker, "market": m.display_title, "category": m.category,
            "resolves_at": m.resolves_at.isoformat() if m.resolves_at else "",
            "market_prob_yes": round(m.implied_probability, 4), "bot_prob_yes": round(est.probability_yes, 4),
            "confidence": est.confidence, "result": "",
        })
    _write(est_path, ESTIMATE_FIELDS, est_rows)

    trade_path = out_dir / "paper_trades.csv"
    trade_rows = _read(trade_path)
    open_trades = {r["ticker"] for r in trade_rows if not r["result"]}
    added = 0
    for p in picks:
        if p.market.ticker in open_trades:
            continue
        contracts = max(1, math.floor(stake / p.price))
        cost = contracts * (p.price + taker_fee(p.price))
        trade_rows.append({
            "logged_at": now, "ticker": p.market.ticker, "market": p.market.display_title,
            "side": p.side, "price": p.price, "contracts": contracts, "cost": round(cost, 2),
            "bot_win_prob": round(p.win_probability, 4), "edge": round(p.edge, 4),
            "confidence": p.estimate.confidence, "result": "", "pnl": "",
        })
        added += 1
    _write(trade_path, TRADE_FIELDS, trade_rows)
    return added


def record_sports_picks(picks, out_dir: Path, tier: str = "safe") -> int:
    """Append sports-mode picks (kalshi_bot.sports.SportsPick) with their Kelly-sized stakes.
    `tier` is "safe" (the regular runs) or "lag" (lag alerts), scored separately.
    A ticker that's already logged and unsettled isn't logged again. Returns how many were added."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    path = out_dir / "sports_trades.csv"
    rows = _read(path)
    open_tickers = {r["ticker"] for r in rows if not r["result"]}
    added = 0
    for p in picks:
        e, s = p.edge, p.sizing
        if e.sm.market.ticker in open_tickers:
            continue
        rows.append({
            "logged_at": now, "ticker": e.sm.market.ticker, "league": e.sm.league.name,
            "game": e.matchup, "starts": e.starts.isoformat() if e.starts else "",
            "bet_type": e.sm.kind, "bet": e.bet, "side": e.side, "price": e.price,
            "contracts": s.contracts, "fee": s.fee, "cost": s.cost,
            "fair_prob": round(e.win_prob, 4), "edge": round(e.edge, 4), "books": e.fair.books,
            "line_shift": e.fair.max_shift, "limited_by": s.limited_by, "result": "", "pnl": "",
            "entry_mark": "" if e.mark is None else round(e.mark, 4), "tier": tier,
        })
        added += 1
    _write(path, SPORTS_FIELDS, rows)
    return added


def record_marks(edges, out_dir: Path, now: datetime | None = None) -> int:
    """The line check. For every open SAFE paper trade whose game is still ahead, note what
    the sportsbooks and Kalshi say right now (`edges` is this run's sports.find_edges list).
    Open slip legs (slip_legs.csv) get the same check.
    Comparing the last look before the game with the entry price is the quickest honest
    test of the picks: a real edge is still there later and Kalshi's price drifts toward
    it, a fake one fades. Returns how many rows were updated."""
    current = {(e.sm.market.ticker, e.side): e for e in edges}
    stamp = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    total = 0
    for name, fields in (("sports_trades.csv", SPORTS_FIELDS), ("slip_legs.csv", LEG_FIELDS)):
        path = out_dir / name
        rows = _read(path)
        updated = 0
        for r in rows:
            e = None if r["result"] else current.get((r["ticker"], r["side"]))
            if e is None:
                continue
            r["last_fair"] = round(e.win_prob, 4)
            r["last_mark"] = "" if e.mark is None else round(e.mark, 4)
            r["last_checked"] = stamp
            updated += 1
        if updated:
            _write(path, fields, rows)
        total += updated
    return total


def open_trades(out_dir: Path) -> dict:
    """Paper trades still waiting on a result: {"safe": [rows], "slips": {tier: count},
    "at_risk": dollars}. The SAFE rows also tell the next run what's already held."""
    safe = [r for r in _read(out_dir / "sports_trades.csv") if not r["result"]]
    slips: dict[str, int] = {}
    at_risk = sum(_num(r.get("cost"), 0.0) for r in safe)
    for r in _read(out_dir / "bold_slips.csv"):
        if not r["result"]:
            slips[_tier(r)] = slips.get(_tier(r), 0) + 1
            if not r.get("warned"):  # warned slips are tracked for curiosity, not counted as money at risk
                at_risk += _num(r.get("stake"), 0.0)
    return {"safe": safe, "slips": slips, "at_risk": round(at_risk, 2)}


def record_bold_slip(slip, stake: float, out_dir: Path, tier: str = "bold",
                     now: datetime | None = None, warned: bool = False) -> bool:
    """Log a slip (kalshi_bot.sports.Slip). `tier` is one of SLIP_TIERS. Not logged when the
    same legs are already open in that tier, or (SHARP, BOLD, CRAZY) when one of that tier
    was already logged today: the legs shuffle a little from run to run, and several near-identical
    slips a day would be one bet counted over and over on the scoreboard.
    Legs are stored as TICKER:SIDE;TICKER:SIDE. P/L assumes the legs-multiplied price.
    `warned` marks a slip posted below the bar: it keeps its tier name but is scored on the
    pooled WARNED_TIER line and left out of the overall P/L and money at risk."""
    now = now or datetime.now(timezone.utc)
    path = out_dir / "bold_slips.csv"
    rows = _read(path)
    legs = ";".join(f"{e.sm.market.ticker}:{e.side}" for e in slip.legs)
    if any(r["legs"] == legs and _raw_tier(r) == tier and not r["result"] for r in rows):
        return False
    if tier in DAILY_TIERS:
        today = now.astimezone().date()
        for r in rows:
            logged = _when(r.get("logged_at"))
            if _raw_tier(r) == tier and logged and logged.astimezone().date() == today:
                return False
    rows.append({
        "logged_at": now.isoformat(timespec="seconds"), "tier": tier, "legs": legs,
        "bets": " + ".join(e.bet for e in slip.legs), "fair_prob": round(slip.win_prob, 4),
        "price": round(slip.price, 4), "stake": stake, "result": "", "pnl": "",
        "warned": "1" if warned else "",
    })
    _write(path, BOLD_FIELDS, rows)
    record_slip_legs(slip, out_dir, tier=tier, now=now)
    return True


def record_slip_legs(slip, out_dir: Path, tier: str, now: datetime | None = None) -> int:
    """Log each leg of a slip to slip_legs.csv, to be scored one by one. A leg that's
    already open (same ticker and side, from another slip) isn't logged twice: its row
    just adds this tier to `tiers`. Returns how many legs were added."""
    now = now or datetime.now(timezone.utc)
    path = out_dir / "slip_legs.csv"
    rows = _read(path)
    open_rows = {(r["ticker"], r["side"]): r for r in rows if not r["result"]}
    added = 0
    for e in slip.legs:
        ticker = e.sm.market.ticker
        row = open_rows.get((ticker, e.side))
        if row:
            if tier not in row["tiers"].split(";"):
                row["tiers"] = f"{row['tiers']};{tier}" if row["tiers"] else tier
            continue
        kind = ("filler" if ticker in slip.filler else "weak" if ticker in slip.weak
                else "favorite" if tier == "chalk" else "real")
        row = {
            "logged_at": now.isoformat(timespec="seconds"), "tiers": tier, "ticker": ticker, "side": e.side,
            "league": e.sm.league.name, "game": e.matchup, "starts": e.starts.isoformat() if e.starts else "",
            "bet_type": e.sm.kind, "bet": e.bet, "price": e.price, "fair_prob": round(e.win_prob, 4),
            "edge": round(e.edge, 4), "leg_type": kind,
            "entry_mark": "" if e.mark is None else round(e.mark, 4), "result": "",
        }
        rows.append(row)
        open_rows[(ticker, e.side)] = row
        added += 1
    _write(path, LEG_FIELDS, rows)
    return added


def _payout(result: str | None, side: str) -> float | None:
    """Dollars one contract on `side` paid out, given what fetch_result returned.
    None while unsettled, and for "void" (nothing known about the payout)."""
    if not result or result == "void":
        return None
    if result in ("yes", "no"):
        return 1.0 if result == side.lower() else 0.0
    value = _num(result)
    if value is None:
        return None
    value = min(max(value, 0.0), 1.0)
    return value if side.lower() == "yes" else 1 - value


def _game_long_over(ticker: str, now: datetime) -> bool:
    game = ticker_game(ticker)
    return bool(game) and game[0][1] + STALE_AFTER < now.astimezone(EASTERN).date()


def _not_played_yet(ticker: str, now: datetime) -> bool:
    """A game dated after tomorrow can't have a result, so there's no need to ask Kalshi."""
    game = ticker_game(ticker)
    return bool(game) and game[0][1] > (now + timedelta(days=1)).astimezone(EASTERN).date()


def _settle_slips(rows: list[dict], results: dict[str, str | None],
                  newly: list[dict] | None = None, now: datetime | None = None) -> int:
    """A slip loses as soon as one leg loses, and wins once every leg has won. If a leg is
    void (cancelled game, never settled) and none lost, the slip is void: stake back."""
    now = now or datetime.now(timezone.utc)
    settled = 0
    for r in rows:
        if r["result"]:
            continue
        outcomes: list[bool | str | None] = []
        for leg in r["legs"].split(";"):
            ticker, side = leg.rsplit(":", 1)
            result = results.get(ticker)
            payout = _payout(result, side)
            if payout in (0.0, 1.0):
                outcomes.append(payout == 1.0)
            elif result or _game_long_over(ticker, now):
                outcomes.append("void")
            else:
                outcomes.append(None)
        if False in outcomes:
            r["result"], r["pnl"] = "lost", -float(r["stake"])
        elif None in outcomes:
            continue
        elif "void" in outcomes:
            r["result"], r["pnl"] = "void", 0.0
        else:
            r["result"] = "won"
            r["pnl"] = round(float(r["stake"]) * (1 / float(r["price"]) - 1), 2)
        r["settled_at"] = now.isoformat(timespec="seconds")
        settled += 1
        if newly is not None:
            label = _raw_tier(r).upper() + (" ⚠️" if r.get("warned") else "")
            newly.append({"label": label, "text": r["bets"], "won": r["result"] == "won",
                          "void": r["result"] == "void", "pnl": float(r["pnl"])})
    return settled


def fetch_result(ticker: str) -> str | None:
    """'yes' or 'no' once Kalshi has settled the market, otherwise None.
    A market settled without a yes/no winner (a cancelled game, a tie) comes back as the
    dollars Kalshi paid the YES side, e.g. '0.5000', or 'void' if Kalshi doesn't say."""
    market = _get_with_retry(f"{BASE_URL}/markets/{ticker}", {}, timeout=20, attempts=2).get("market", {})
    result = (market.get("result") or "").lower()
    if result in ("yes", "no"):
        return result
    if result or (market.get("status") or "").lower() in ("finalized", "settled"):
        value = _num(market.get("settlement_value_dollars"))
        return "void" if value is None else f"{value:.4f}"
    return None


def settle(out_dir: Path, fetch=fetch_result, newly: list[dict] | None = None,
           now: datetime | None = None) -> int:
    """Look up results for every open row. Returns how many rows newly settled.
    Pass a list as `newly` to get each newly settled trade or slip as
    {"label", "text", "won", "void", "pnl"} (for posting results to Discord)."""
    now = now or datetime.now(timezone.utc)
    est_path, trade_path = out_dir / "estimates.csv", out_dir / "paper_trades.csv"
    sports_path, bold_path = out_dir / "sports_trades.csv", out_dir / "bold_slips.csv"
    est_rows, trade_rows, sports_rows = _read(est_path), _read(trade_path), _read(sports_path)
    bold_rows = _read(bold_path)
    leg_path = out_dir / "slip_legs.csv"
    leg_rows = _read(leg_path)
    results: dict[str, str | None] = {}
    tickers = {r["ticker"] for r in est_rows + trade_rows + sports_rows + leg_rows if not r["result"]}
    tickers |= {leg.rsplit(":", 1)[0] for r in bold_rows if not r["result"] for leg in r["legs"].split(";")}
    for ticker in tickers:
        if _not_played_yet(ticker, now):
            continue
        try:
            results[ticker] = fetch(ticker)
        except Exception:
            results[ticker] = None  # try again next time

    settled = 0
    for r in est_rows:
        if not r["result"] and results.get(r["ticker"]) in ("yes", "no"):
            r["result"] = results[r["ticker"]]
            settled += 1
    for r in trade_rows + sports_rows:
        if r["result"]:
            continue
        sports_row = "bet" in r
        result = results.get(r["ticker"])
        payout = _payout(result, r["side"])
        if payout is None:
            # Settled with nothing to go on, or a game market Kalshi never settled: stake back.
            if not (result or (sports_row and _game_long_over(r["ticker"], now))):
                continue
            r["result"], r["pnl"] = "void", 0.0
        else:
            r["result"] = "won" if payout == 1 else "lost" if payout == 0 else "void"
            r["pnl"] = round(payout * int(r["contracts"]) - float(r["cost"]), 2)
        if sports_row:
            r["settled_at"] = now.isoformat(timespec="seconds")
        settled += 1
        if newly is not None:
            newly.append({"label": sports_tier(r).upper() if sports_row else "GENERAL",
                          "text": f"{r['bet']} ({r['game']})" if sports_row else f"{r['side']} on {r['market']}",
                          "won": r["result"] == "won", "void": r["result"] == "void", "pnl": r["pnl"]})
    if est_rows:
        _write(est_path, ESTIMATE_FIELDS, est_rows)
    if trade_rows:
        _write(trade_path, TRADE_FIELDS, trade_rows)
    if sports_rows:
        _write(sports_path, SPORTS_FIELDS, sports_rows)
    if bold_rows:
        settled += _settle_slips(bold_rows, results, newly, now)
        _write(bold_path, BOLD_FIELDS, bold_rows)
    if leg_rows and _settle_legs(leg_rows, results, now):
        _write(leg_path, LEG_FIELDS, leg_rows)  # legs aren't counted in `settled`: they're not trades
    return settled


def _settle_legs(rows: list[dict], results: dict[str, str | None], now: datetime) -> int:
    """Score open slip legs: won or lost, or void for a cancelled or never-settled game."""
    settled = 0
    for r in rows:
        if r["result"]:
            continue
        result = results.get(r["ticker"])
        payout = _payout(result, r["side"])
        if payout in (0.0, 1.0):
            r["result"] = "won" if payout == 1.0 else "lost"
        elif result or _game_long_over(r["ticker"], now):
            r["result"] = "void"
        else:
            continue
        r["settled_at"] = now.isoformat(timespec="seconds")
        settled += 1
    return settled


def leg_summary(rows: list[dict]) -> dict | None:
    """How slip legs did one by one: {"logged", "settled", "open", "wins", "expected_wins",
    "by_type": {leg_type: {"settled", "wins", "expected_wins"}}, "line_check"}. Expected
    wins come from the books' fair chance when the leg was picked: legs that beat it are
    better than fair, legs that trail it are worse (with a small sample, mostly luck)."""
    if not rows:
        return None
    done = _scored(rows)
    by_type: dict[str, dict] = {}
    for r in done:
        g = by_type.setdefault(r.get("leg_type") or "real", {"settled": 0, "wins": 0, "expected_wins": 0.0})
        g["settled"] += 1
        g["wins"] += r["result"] == "won"
        g["expected_wins"] += float(r["fair_prob"])
    out = {"logged": len(rows), "settled": len(done), "open": sum(not r["result"] for r in rows),
           "wins": sum(r["result"] == "won" for r in done),
           "expected_wins": sum(float(r["fair_prob"]) for r in done),
           "by_type": {t: by_type[t] for t in LEG_TYPES if t in by_type}}
    check = _line_check(rows)
    if check:
        out["line_check"] = check
    return out


def _groups(rows: list[dict], key: str) -> dict[str, dict]:
    """Settled rows split by a column (league, bet type), busiest group first."""
    out: dict[str, dict] = {}
    for r in rows:
        g = out.setdefault(r.get(key) or "?", {"settled": 0, "wins": 0, "pnl": 0.0})
        g["settled"] += 1
        g["wins"] += r["result"] == "won"
        g["pnl"] += float(r["pnl"])
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["settled"]))


def _line_check(rows: list[dict]) -> dict | None:
    """How SAFE picks looked when they were checked again later (see record_marks).
    edge_then / edge_later: average edge per contract when picked, and at the last look,
    both against the price paid. moved_our_way: picks where Kalshi's own price rose after
    the pick, out of `marked`; avg_move is the average change in dollars per contract."""
    looked = []
    for r in rows:
        logged, checked = _when(r.get("logged_at")), _when(r.get("last_checked"))
        try:
            late_enough = bool(logged and checked) and checked - logged >= LATER_LOOK
        except TypeError:
            late_enough = False
        if late_enough and _num(r.get("last_fair")) is not None:
            looked.append(r)
    if not looked:
        return None
    moves = [float(r["last_mark"]) - float(r["entry_mark"]) for r in looked
             if _num(r.get("last_mark")) is not None and _num(r.get("entry_mark")) is not None]
    return {
        "n": len(looked),
        "edge_then": sum(float(r["edge"]) for r in looked) / len(looked),
        "edge_later": sum(float(r["last_fair"]) - float(r["price"]) - fee_per_contract(float(r["price"]))
                          for r in looked) / len(looked),
        "marked": len(moves),
        "moved_our_way": sum(m > 0 for m in moves),
        "avg_move": sum(moves) / len(moves) if moves else 0.0,
    }


def summary(out_dir: Path) -> dict:
    """Scoreboard numbers as data (the Discord scoreboard card is built from this).
    Keys: "safe", "general", one per slip tier, each with logged/settled/open/void, wins
    and P/L, and "overall" (sports P/L and dollars at risk across SAFE picks and slips)."""
    out: dict[str, dict] = {}
    total_pnl = at_risk = 0.0
    all_sports = _read(out_dir / "sports_trades.csv")
    for sport_tier in SPORTS_TIERS:
        rows = [r for r in all_sports if sports_tier(r) == sport_tier]
        if not rows:
            continue
        done = _scored(rows)
        closed = [r for r in rows if r["result"]]
        out[sport_tier] = {
            "logged": len(rows), "settled": len(done), "void": len(closed) - len(done),
            "open": len(rows) - len(closed),
            "wins": sum(r["result"] == "won" for r in done),
            "pnl": sum(float(r["pnl"]) for r in closed),
            "staked": sum(float(r["cost"]) for r in done),
            "expected_wins": sum(float(r["fair_prob"]) for r in done),
            "expected_pnl": sum(float(r["fair_prob"]) * int(r["contracts"]) - float(r["cost"]) for r in done),
            "by_league": _groups(done, "league"), "by_type": _groups(done, "bet_type"),
        }
        check = _line_check(rows)
        if check:
            out[sport_tier]["line_check"] = check
        total_pnl += out[sport_tier]["pnl"]
        at_risk += sum(_num(r.get("cost"), 0.0) for r in rows if not r["result"])
    rows = _read(out_dir / "paper_trades.csv")
    if rows:
        done = _scored(rows)
        out["general"] = {"logged": len(rows), "settled": len(done),
                          "wins": sum(r["result"] == "won" for r in done),
                          "pnl": sum(float(r["pnl"]) for r in done),
                          "staked": sum(float(r["cost"]) for r in done),
                          "expected_wins": sum(float(r["bot_win_prob"]) for r in done)}
    slips = _read(out_dir / "bold_slips.csv")
    for tier in SLIP_TIERS:
        rows = [r for r in slips if _tier(r) == tier]
        if rows:
            done = _scored(rows)
            closed = [r for r in rows if r["result"]]
            out[tier] = {"logged": len(rows), "settled": len(done), "void": len(closed) - len(done),
                         "open": len(rows) - len(closed),
                         "wins": sum(r["result"] == "won" for r in done),
                         "pnl": sum(float(r["pnl"]) for r in closed),
                         "expected_wins": sum(float(r["fair_prob"]) for r in done)}
            if tier != WARNED_TIER:  # kept apart: it doesn't move the overall record
                total_pnl += out[tier]["pnl"]
                at_risk += sum(_num(r.get("stake"), 0.0) for r in rows if not r["result"])
    legs = leg_summary(_read(out_dir / "slip_legs.csv"))
    if legs:
        out["legs"] = legs
    if any(t in out for t in (*SPORTS_TIERS, *SLIP_TIERS)):
        out["overall"] = {"pnl": round(total_pnl, 2), "at_risk": round(at_risk, 2)}
    return out


def _brier(rows: list[dict], key: str) -> float:
    """Mean squared error of the YES probability: 0 is perfect, 0.25 is a coin flip."""
    return sum((float(r[key]) - (r["result"] == "yes")) ** 2 for r in rows) / len(rows)


def _record(groups: dict[str, dict]) -> str:
    return "  |  ".join(f"{name} {g['wins']}-{g['settled'] - g['wins']} (${g['pnl']:+.2f})"
                        for name, g in groups.items())


def scoreboard(out_dir: Path) -> str:
    est_rows = _read(out_dir / "estimates.csv")
    trade_rows = _read(out_dir / "paper_trades.csv")
    totals = summary(out_dir)
    lines = ["", "PAPER TRADING SCOREBOARD", "=" * 72]

    done = _scored(trade_rows)
    lines.append(f"Picks: {len(trade_rows)} logged, {len(done)} settled, "
                 f"{sum(not r['result'] for r in trade_rows)} still open")
    if done:
        wins = sum(r["result"] == "won" for r in done)
        pnl = sum(float(r["pnl"]) for r in done)
        staked = sum(float(r["cost"]) for r in done)
        expected = sum(float(r["bot_win_prob"]) for r in done) / len(done)
        lines += [
            f"Won {wins} of {len(done)} ({wins / len(done):.0%}); the bot expected {expected:.0%}",
            f"Fake profit/loss: ${pnl:+.2f} on ${staked:.2f} staked ({pnl / staked:+.1%})",
        ]

    sports_rows = [r for r in _read(out_dir / "sports_trades.csv") if sports_tier(r) == "safe"]
    safe = totals.get("safe")
    if safe:
        sdone = _scored(sports_rows)
        lines += ["", f"Sports picks: {len(sports_rows)} logged, {len(sdone)} settled"
                      + (f", {safe['void']} void" if safe["void"] else "")]
        if sdone:
            lines += [
                f"  Won {safe['wins']} of {len(sdone)} ({safe['wins'] / len(sdone):.0%}); "
                f"sportsbooks gave them {safe['expected_wins'] / len(sdone):.0%} on average",
                f"  Fake profit/loss: ${safe['pnl']:+.2f} on ${safe['staked']:.2f} staked "
                f"({safe['pnl'] / safe['staked']:+.1%}); expected ${safe['expected_pnl']:+.2f}",
                f"  By league (won-lost): {_record(safe['by_league'])}",
                f"  By bet type (won-lost): {_record(safe['by_type'])}",
            ]
        check = safe.get("line_check")
        if check:
            lines.append(f"  Line check on {check['n']} picks looked at again later: edge when picked "
                         f"{check['edge_then'] * 100:+.1f}c, at the last look {check['edge_later'] * 100:+.1f}c.")
            if check["marked"]:
                lines.append(f"  Kalshi's price moved our way on {check['moved_our_way']} of {check['marked']} "
                             f"(average {check['avg_move'] * 100:+.1f}c per contract).")

    lag = totals.get("lag")
    if lag:
        lines += ["", f"LAG alerts: {lag['logged']} logged, {lag['settled']} settled"
                      + (f", {lag['void']} void" if lag["void"] else "")]
        if lag["settled"]:
            lines.append(f"  Won {lag['wins']} of {lag['settled']}; sportsbooks expected {lag['expected_wins']:.1f}. "
                         f"Fake P/L ${lag['pnl']:+.2f}; expected ${lag['expected_pnl']:+.2f}")

    for tier in SLIP_TIERS:
        t = totals.get(tier)
        if not t:
            continue
        apart = (" (warned slips, not in the overall P/L)" if tier == WARNED_TIER
                 else " (retired, older slips only)" if tier in RETIRED_TIERS else "")
        lines += ["", f"{tier.upper()} slips{apart}: {t['logged']} logged, {t['settled']} settled"
                      + (f", {t['void']} void" if t["void"] else "")]
        if t["settled"]:
            lines.append(f"  Hit {t['wins']} of {t['settled']}; fair odds expected {t['expected_wins']:.1f} hits. "
                         f"P/L at legs-multiplied prices: ${t['pnl']:+.2f}")
    legs = totals.get("legs")
    if legs:
        lines += ["", f"Slip legs, one by one: {legs['logged']} logged, {legs['settled']} settled, {legs['open']} open"]
        if legs["settled"]:
            lines.append(f"  Hit {legs['wins']} of {legs['settled']}; fair odds expected {legs['expected_wins']:.1f}")
            for kind, g in legs["by_type"].items():
                lines.append(f"  {kind}: hit {g['wins']} of {g['settled']} (expected {g['expected_wins']:.1f})")
        check = legs.get("line_check")
        if check and check["marked"]:
            lines.append(f"  Kalshi's price moved our way on {check['moved_our_way']} of {check['marked']} legs "
                         f"(average {check['avg_move'] * 100:+.1f}c)")
    overall = totals.get("overall")
    if overall:
        lines += ["", f"Sports paper P/L overall: ${overall['pnl']:+.2f}  |  "
                      f"${overall['at_risk']:.2f} at risk in open trades"]

    scored = [r for r in est_rows if r["result"]]
    lines += ["", f"Accuracy on every market analyzed ({len(scored)} settled of {len(est_rows)}):"]
    if scored:
        bot, market = _brier(scored, "bot_prob_yes"), _brier(scored, "market_prob_yes")
        verdict = "bot is ahead" if bot < market else "market is ahead"
        lines += [
            f"  Bot error score:    {bot:.3f}",
            f"  Market error score: {market:.3f}   (lower is better; {verdict})",
            "  Calibration (when the bot said X% YES, how often was it YES?):",
        ]
        for lo in range(0, 100, 20):
            bucket = [r for r in scored if lo <= float(r["bot_prob_yes"]) * 100 < lo + 20 or
                      (lo == 80 and float(r["bot_prob_yes"]) == 1.0)]
            if bucket:
                actual = sum(r["result"] == "yes" for r in bucket) / len(bucket)
                lines.append(f"    {lo:>3}-{lo + 20}%: YES {actual:.0%} of the time ({len(bucket)} markets)")
    if len(done) + len(_scored(sports_rows)) < 50:
        lines.append("\nTreat this as noise until about 50 picks have settled.")
    return "\n".join(lines)
