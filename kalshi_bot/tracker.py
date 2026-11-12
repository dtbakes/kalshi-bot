"""Paper trading: log every estimate and pick, then score them once the markets settle.

Two CSV files in output/ (open them in Excel, Numbers or VS Code):
- estimates.csv: every market Claude looked at, with its odds and the market's odds.
  This is the real test: over many markets, is the bot more accurate than the market?
- paper_trades.csv: every pick, with a pretend stake and its profit or loss once settled.
- sports_trades.csv: sports-mode picks (sportsbook fair price vs Kalshi), sized by Kelly.
"""

from __future__ import annotations

import csv
import math
from datetime import datetime, timezone
from pathlib import Path

from .analyst import MarketEstimate
from .kalshi import BASE_URL, Market, _get_with_retry
from .picks import Pick, taker_fee

ESTIMATE_FIELDS = ["logged_at", "ticker", "market", "category", "resolves_at",
                   "market_prob_yes", "bot_prob_yes", "confidence", "result"]
SPORTS_FIELDS = ["logged_at", "ticker", "league", "game", "starts", "bet_type", "bet", "side",
                 "price", "contracts", "fee", "cost", "fair_prob", "edge", "books", "line_shift",
                 "limited_by", "result", "pnl"]
BOLD_FIELDS = ["logged_at", "tier", "legs", "bets", "fair_prob", "price", "stake", "result", "pnl"]
TRADE_FIELDS = ["logged_at", "ticker", "market", "side", "price", "contracts", "cost",
                "bot_win_prob", "edge", "confidence", "result", "pnl"]


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def _write(path: Path, fields: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(exist_ok=True)
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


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


def record_sports_picks(picks, out_dir: Path) -> int:
    """Append sports-mode picks (kalshi_bot.sports.SportsPick) with their Kelly-sized stakes.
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
        })
        added += 1
    _write(path, SPORTS_FIELDS, rows)
    return added


def record_bold_slip(slip, stake: float, out_dir: Path, tier: str = "bold") -> bool:
    """Log a slip (kalshi_bot.sports.Slip) unless the same legs are already open.
    `tier` is "safe combo", "bold" or "crazy".
    Legs are stored as TICKER:SIDE;TICKER:SIDE. P/L assumes the legs-multiplied price."""
    path = out_dir / "bold_slips.csv"
    rows = _read(path)
    legs = ";".join(f"{e.sm.market.ticker}:{e.side}" for e in slip.legs)
    if any(r["legs"] == legs and not r["result"] for r in rows):
        return False
    rows.append({
        "logged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "tier": tier, "legs": legs,
        "bets": " + ".join(e.bet for e in slip.legs), "fair_prob": round(slip.win_prob, 4),
        "price": round(slip.price, 4), "stake": stake, "result": "", "pnl": "",
    })
    _write(path, BOLD_FIELDS, rows)
    return True


def _settle_slips(rows: list[dict], results: dict[str, str | None],
                  newly: list[dict] | None = None) -> int:
    """A slip loses as soon as one leg loses, and wins once every leg has won."""
    settled = 0
    for r in rows:
        if r["result"]:
            continue
        outcomes = []
        for leg in r["legs"].split(";"):
            ticker, side = leg.rsplit(":", 1)
            result = results.get(ticker)
            outcomes.append(None if not result else result == side.lower())
        if False in outcomes:
            r["result"], r["pnl"] = "lost", -float(r["stake"])
        elif all(outcomes):
            r["result"] = "won"
            r["pnl"] = round(float(r["stake"]) * (1 / float(r["price"]) - 1), 2)
        else:
            continue
        settled += 1
        if newly is not None:
            newly.append({"label": (r.get("tier") or "bold").upper(), "text": r["bets"],
                          "won": r["result"] == "won", "pnl": float(r["pnl"])})
    return settled


def fetch_result(ticker: str) -> str | None:
    """'yes' or 'no' once Kalshi has settled the market, otherwise None."""
    market = _get_with_retry(f"{BASE_URL}/markets/{ticker}", {}, timeout=20, attempts=2).get("market", {})
    result = (market.get("result") or "").lower()
    return result if result in ("yes", "no") else None


def settle(out_dir: Path, fetch=fetch_result, newly: list[dict] | None = None) -> int:
    """Look up results for every open row. Returns how many rows newly settled.
    Pass a list as `newly` to get each newly settled trade or slip as
    {"label", "text", "won", "pnl"} (for posting results to Discord)."""
    est_path, trade_path = out_dir / "estimates.csv", out_dir / "paper_trades.csv"
    sports_path, bold_path = out_dir / "sports_trades.csv", out_dir / "bold_slips.csv"
    est_rows, trade_rows, sports_rows = _read(est_path), _read(trade_path), _read(sports_path)
    bold_rows = _read(bold_path)
    results: dict[str, str | None] = {}
    tickers = {r["ticker"] for r in est_rows + trade_rows + sports_rows if not r["result"]}
    tickers |= {leg.rsplit(":", 1)[0] for r in bold_rows if not r["result"] for leg in r["legs"].split(";")}
    for ticker in tickers:
        try:
            results[ticker] = fetch(ticker)
        except Exception:
            results[ticker] = None  # try again next time

    settled = 0
    for r in est_rows:
        if not r["result"] and results.get(r["ticker"]):
            r["result"] = results[r["ticker"]]
            settled += 1
    for r in trade_rows + sports_rows:
        result = results.get(r["ticker"])
        if r["result"] or not result:
            continue
        won = r["side"].lower() == result
        r["result"] = "won" if won else "lost"
        payout = int(r["contracts"]) if won else 0
        r["pnl"] = round(payout - float(r["cost"]), 2)
        settled += 1
        if newly is not None:
            sports_row = "bet" in r
            newly.append({"label": "SAFE" if sports_row else "GENERAL",
                          "text": f"{r['bet']} ({r['game']})" if sports_row else f"{r['side']} on {r['market']}",
                          "won": won, "pnl": r["pnl"]})
    if est_rows:
        _write(est_path, ESTIMATE_FIELDS, est_rows)
    if trade_rows:
        _write(trade_path, TRADE_FIELDS, trade_rows)
    if sports_rows:
        _write(sports_path, SPORTS_FIELDS, sports_rows)
    if bold_rows:
        settled += _settle_slips(bold_rows, results, newly)
        _write(bold_path, BOLD_FIELDS, bold_rows)
    return settled


def summary(out_dir: Path) -> dict:
    """Scoreboard numbers as data (the Discord scoreboard card is built from this).
    Keys: "safe", "general" and one per slip tier, each with logged/settled/wins and P/L."""
    out: dict[str, dict] = {}
    rows = _read(out_dir / "sports_trades.csv")
    if rows:
        done = [r for r in rows if r["result"]]
        out["safe"] = {
            "logged": len(rows), "settled": len(done),
            "wins": sum(r["result"] == "won" for r in done),
            "pnl": sum(float(r["pnl"]) for r in done),
            "staked": sum(float(r["cost"]) for r in done),
            "expected_wins": sum(float(r["fair_prob"]) for r in done),
            "expected_pnl": sum(float(r["fair_prob"]) * int(r["contracts"]) - float(r["cost"]) for r in done),
        }
    rows = _read(out_dir / "paper_trades.csv")
    if rows:
        done = [r for r in rows if r["result"]]
        out["general"] = {"logged": len(rows), "settled": len(done),
                          "wins": sum(r["result"] == "won" for r in done),
                          "pnl": sum(float(r["pnl"]) for r in done),
                          "staked": sum(float(r["cost"]) for r in done),
                          "expected_wins": sum(float(r["bot_win_prob"]) for r in done)}
    slips = _read(out_dir / "bold_slips.csv")
    for tier in ("safe combo", "sharp", "bold", "crazy"):
        rows = [r for r in slips if (r.get("tier") or "bold") == tier]
        if rows:
            done = [r for r in rows if r["result"]]
            out[tier] = {"logged": len(rows), "settled": len(done),
                         "wins": sum(r["result"] == "won" for r in done),
                         "pnl": sum(float(r["pnl"]) for r in done),
                         "expected_wins": sum(float(r["fair_prob"]) for r in done)}
    return out


def _brier(rows: list[dict], key: str) -> float:
    """Mean squared error of the YES probability: 0 is perfect, 0.25 is a coin flip."""
    return sum((float(r[key]) - (r["result"] == "yes")) ** 2 for r in rows) / len(rows)


def scoreboard(out_dir: Path) -> str:
    est_rows = _read(out_dir / "estimates.csv")
    trade_rows = _read(out_dir / "paper_trades.csv")
    lines = ["", "PAPER TRADING SCOREBOARD", "=" * 72]

    done = [r for r in trade_rows if r["result"]]
    lines.append(f"Picks: {len(trade_rows)} logged, {len(done)} settled, "
                 f"{len(trade_rows) - len(done)} still open")
    if done:
        wins = sum(r["result"] == "won" for r in done)
        pnl = sum(float(r["pnl"]) for r in done)
        staked = sum(float(r["cost"]) for r in done)
        expected = sum(float(r["bot_win_prob"]) for r in done) / len(done)
        lines += [
            f"Won {wins} of {len(done)} ({wins / len(done):.0%}); the bot expected {expected:.0%}",
            f"Fake profit/loss: ${pnl:+.2f} on ${staked:.2f} staked ({pnl / staked:+.1%})",
        ]

    sports_rows = _read(out_dir / "sports_trades.csv")
    if sports_rows:
        sdone = [r for r in sports_rows if r["result"]]
        lines += ["", f"Sports picks: {len(sports_rows)} logged, {len(sdone)} settled"]
        if sdone:
            wins = sum(r["result"] == "won" for r in sdone)
            pnl = sum(float(r["pnl"]) for r in sdone)
            staked = sum(float(r["cost"]) for r in sdone)
            expected = sum(float(r["fair_prob"]) * int(r["contracts"]) - float(r["cost"]) for r in sdone)
            lines += [
                f"  Won {wins} of {len(sdone)} ({wins / len(sdone):.0%}); "
                f"sportsbooks gave them {sum(float(r['fair_prob']) for r in sdone) / len(sdone):.0%} on average",
                f"  Fake profit/loss: ${pnl:+.2f} on ${staked:.2f} staked ({pnl / staked:+.1%}); "
                f"expected ${expected:+.2f}",
            ]

    bold_rows = _read(out_dir / "bold_slips.csv")
    for tier in ("safe combo", "sharp", "bold", "crazy"):
        rows = [r for r in bold_rows if (r.get("tier") or "bold") == tier]
        if not rows:
            continue
        done = [r for r in rows if r["result"]]
        lines += ["", f"{tier.upper()} slips: {len(rows)} logged, {len(done)} settled"]
        if done:
            hits = sum(r["result"] == "won" for r in done)
            expected = sum(float(r["fair_prob"]) for r in done)
            pnl = sum(float(r["pnl"]) for r in done)
            lines.append(f"  Hit {hits} of {len(done)}; fair odds expected {expected:.1f} hits. "
                         f"P/L at legs-multiplied prices: ${pnl:+.2f}")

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
    if len(done) + len([r for r in sports_rows if r["result"]]) < 50:
        lines.append("\nTreat this as noise until about 50 picks have settled.")
    return "\n".join(lines)
