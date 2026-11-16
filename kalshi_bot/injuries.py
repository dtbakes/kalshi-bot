"""Injury check: ESPN's free, public injury reports, so a pick can carry an honest label
when a player on either team is out or might not play.

Why: sportsbooks usually adjust within minutes of injury news, but not always, and
Kalshi can lag behind them. A pick on a team whose starter was just ruled out is the
kind of "edge" that's really stale news. This never hides a pick; it labels it.

What gets shown, per team:
- Questionable, doubtful, day-to-day or game-time decision: always (nobody knows yet
  whether they play, so the price can still move a lot).
- Out or suspended: only when ESPN updated it in the last NEWS_HOURS. Someone out for
  weeks is already in every price; fresh news might not be.
- Injured reserve and other long-term absences: never (long since priced in).
- Football quarterbacks are marked 🔑 key. ESPN's report doesn't say who's a star, so in
  other spots read the names yourself.

Costs no Odds API credits. One small request per league per run, cached a few minutes.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from .teams import TABLES, college_norm, name_matches

# Two ESPN hosts that serve the same public report. The first one refused our old custom
# User-Agent ("choppa-picks-bot") with HTTP 403 from GitHub's runners, while the plain
# python-requests default went through, so we no longer set one. If a host still refuses,
# the second is tried before giving up.
URLS = ("https://site.api.espn.com/apis/site/v2/sports/{path}/injuries",
        "https://site.web.api.espn.com/apis/site/v2/sports/{path}/injuries")
URL = URLS[0]
PATHS = {"nba": "basketball/nba", "nfl": "football/nfl",
         "ncaab": "basketball/mens-college-basketball", "ncaaf": "football/college-football"}
NEWS_HOURS = 72  # an "out" this recent may not be fully priced in yet
FRESH_HOURS = 24  # marked 🆕
MAX_PER_TEAM = 3  # names shown per team on a card; the rest are counted

UNSURE = {"questionable", "doubtful", "day-to-day", "game-time decision", "gtd", "probable"}
OUT = {"out", "suspension", "suspended"}
# Order on the card: the most likely to matter first.
_RANK = {"out": 0, "suspension": 0, "suspended": 0, "doubtful": 1, "questionable": 2,
         "game-time decision": 2, "gtd": 2, "day-to-day": 3, "probable": 4}
KEY_POSITIONS = {"nfl": {"QB"}, "ncaaf": {"QB"}}


class InjuryError(RuntimeError):
    pass


@dataclass(frozen=True)
class Injury:
    player: str
    position: str
    status: str  # as ESPN writes it, e.g. "Out", "Questionable", "Day-To-Day"
    updated: datetime | None
    detail: str = ""  # e.g. "Knee"
    key: bool = False  # a football quarterback

    @property
    def unsure(self) -> bool:
        return self.status.lower() in UNSURE

    def fresh(self, now: datetime, hours: float = FRESH_HOURS) -> bool:
        return bool(self.updated) and now - self.updated <= timedelta(hours=hours)

    def matters(self, now: datetime) -> bool:
        """Worth a label: undecided, or freshly ruled out (see the module notes)."""
        status = self.status.lower()
        if status in UNSURE:
            return status != "probable"  # "probable" almost always plays
        return status in OUT and self.fresh(now, NEWS_HOURS)

    def text(self, now: datetime) -> str:
        pos = f" ({self.position})" if self.position else ""
        return (("🔑 " if self.key else "") + f"{self.player}{pos} {self.status}"
                + (" 🆕" if self.fresh(now) else ""))


def _when(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse(data: dict, league_key: str = "") -> dict[str, list[Injury]]:
    """ESPN's injuries JSON -> {team name: [Injury]}. Skips anything it can't read rather
    than failing: this is a label, not something a run should crash over."""
    key_positions = KEY_POSITIONS.get(league_key, set())
    out: dict[str, list[Injury]] = {}
    for team in data.get("injuries") or []:
        name = team.get("displayName") or ""
        players = []
        for item in team.get("injuries") or []:
            athlete = item.get("athlete") or {}
            player = athlete.get("displayName") or athlete.get("shortName")
            status = item.get("status") or (item.get("type") or {}).get("description") or ""
            if not player or not status:
                continue
            position = ((athlete.get("position") or {}).get("abbreviation") or "").upper()
            details = item.get("details") or {}
            players.append(Injury(player, position, status.strip(),
                                  _when(item.get("date")), str(details.get("type") or ""),
                                  position in key_positions))
        if name and players:
            out[name] = players
    return out


def fetch(league_key: str, *, cache_dir: Path | None = None, cache_minutes: float = 20,
          timeout: int = 15) -> dict[str, list[Injury]]:
    """This league's injury report from ESPN, {team name: [Injury]}. Raises InjuryError
    if ESPN can't be reached or answers with an error."""
    path = PATHS.get(league_key)
    if not path:
        raise InjuryError(f"no injury report for {league_key}")
    cache = cache_dir / f"{league_key}.json" if cache_dir else None
    data = None
    if cache and cache.exists():
        try:
            saved = json.loads(cache.read_text())
            if time.time() - saved["fetched_at"] < cache_minutes * 60:
                data = saved["data"]
        except (ValueError, KeyError):
            data = None
    if data is None:
        data = _download(path, timeout)
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"fetched_at": time.time(), "data": data}))
    return parse(data, league_key)


def _download(path: str, timeout: int) -> dict:
    """The report JSON, trying each host in URLS. Raises InjuryError with the first host's
    problem if none of them answer with JSON."""
    errors = []
    for url in URLS:
        try:
            resp = requests.get(url.format(path=path), timeout=timeout)
        except requests.RequestException as e:
            errors.append(f"couldn't reach ESPN ({type(e).__name__})")
            continue
        if resp.status_code >= 400:
            errors.append(f"ESPN returned HTTP {resp.status_code}")
            continue
        try:
            return resp.json()
        except ValueError:
            errors.append("ESPN sent something that isn't JSON")
    raise InjuryError(errors[0])


def team_injuries(report: dict[str, list[Injury]], team: str, league_key: str) -> list[Injury] | None:
    """The report's list for `team` (named the way the odds feed names it). None if the
    report doesn't list that team at all (which usually means nobody is hurt)."""
    if team in report:
        return report[team]
    table = TABLES.get(league_key)
    hits = [name for name in report
            if name_matches(team, name, table) or college_norm(name) == college_norm(team)]
    return report[hits[0]] if len(hits) == 1 else None


def worth_noting(players: list[Injury] | None, now: datetime) -> list[Injury]:
    chosen = [p for p in players or [] if p.matters(now)]
    return sorted(chosen, key=lambda p: (not p.key, _RANK.get(p.status.lower(), 5), p.player))


@dataclass
class Note:
    text: str  # the label, one line per team, "" when there's nothing to say
    risk: bool  # injury news on the side this bet needs (or either team, for a total)


def _line(label: str, players: list[Injury], now: datetime) -> str:
    shown = ", ".join(p.text(now) for p in players[:MAX_PER_TEAM])
    more = f", +{len(players) - MAX_PER_TEAM} more" if len(players) > MAX_PER_TEAM else ""
    return f"🩹 {label}: {shown}{more}"


def note_for(edge, report: dict[str, list[Injury]], now: datetime | None = None) -> Note:
    """The injury label for one Kalshi side (a sports.Edge). For a winner or spread it says
    which team is yours (the one this bet needs to play well); for a total, both count."""
    now = now or datetime.now(timezone.utc)
    league = edge.sm.league.key
    away, home = edge.game["away_team"], edge.game["home_team"]
    if edge.sm.kind == "total":
        sides = [(away, away, True), (home, home, True)]
    else:
        ours = edge.team if edge.side == "YES" else next((t for t in (away, home) if t != edge.team), "")
        theirs = home if ours == away else away
        sides = [(ours, f"Your side, {ours}", True), (theirs, f"Opponent, {theirs}", False)]
    lines, risk = [], False
    for team, label, counts in sides:
        players = worth_noting(team_injuries(report, team, league), now)
        if players:
            lines.append(_line(label, players, now))
            risk = risk or counts
    return Note("\n".join(lines), risk)


def annotate(edges: list, reports: dict[str, dict[str, list[Injury]]], now: datetime | None = None) -> int:
    """Set `injury` and `injury_risk` on every edge whose league has a report. Returns how
    many edges got a label."""
    labeled = 0
    for e in edges:
        report = reports.get(e.sm.league.key)
        if report is None:
            continue
        note = note_for(e, report, now)
        e.injury, e.injury_risk = note.text, note.risk
        labeled += bool(note.text)
    return labeled
