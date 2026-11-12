"""Team names, so Kalshi markets ("LAL", "LA Lakers", "Los Angeles L") can be matched to
sportsbook games ("Los Angeles Lakers"). Full names are spelled the way The Odds API spells them.

College teams have no table: there are hundreds and Kalshi spells them inconsistently, so they
are matched by name only (see `name_matches`)."""

from __future__ import annotations

import re
from collections import Counter

# Full name -> abbreviations seen in Kalshi tickers (and common alternates).
NBA = {
    "Atlanta Hawks": ["ATL"], "Boston Celtics": ["BOS"], "Brooklyn Nets": ["BKN", "BRK"],
    "Charlotte Hornets": ["CHA", "CHO"], "Chicago Bulls": ["CHI"], "Cleveland Cavaliers": ["CLE"],
    "Dallas Mavericks": ["DAL"], "Denver Nuggets": ["DEN"], "Detroit Pistons": ["DET"],
    "Golden State Warriors": ["GSW", "GS"], "Houston Rockets": ["HOU"], "Indiana Pacers": ["IND"],
    "Los Angeles Clippers": ["LAC"], "Los Angeles Lakers": ["LAL"], "Memphis Grizzlies": ["MEM"],
    "Miami Heat": ["MIA"], "Milwaukee Bucks": ["MIL"], "Minnesota Timberwolves": ["MIN"],
    "New Orleans Pelicans": ["NOP", "NO"], "New York Knicks": ["NYK", "NY"],
    "Oklahoma City Thunder": ["OKC"], "Orlando Magic": ["ORL"], "Philadelphia 76ers": ["PHI"],
    "Phoenix Suns": ["PHX", "PHO"], "Portland Trail Blazers": ["POR"], "Sacramento Kings": ["SAC"],
    "San Antonio Spurs": ["SAS", "SA"], "Toronto Raptors": ["TOR"], "Utah Jazz": ["UTA", "UTAH"],
    "Washington Wizards": ["WAS", "WSH"],
}

NFL = {
    "Arizona Cardinals": ["ARI"], "Atlanta Falcons": ["ATL"], "Baltimore Ravens": ["BAL"],
    "Buffalo Bills": ["BUF"], "Carolina Panthers": ["CAR"], "Chicago Bears": ["CHI"],
    "Cincinnati Bengals": ["CIN"], "Cleveland Browns": ["CLE"], "Dallas Cowboys": ["DAL"],
    "Denver Broncos": ["DEN"], "Detroit Lions": ["DET"], "Green Bay Packers": ["GB"],
    "Houston Texans": ["HOU"], "Indianapolis Colts": ["IND"], "Jacksonville Jaguars": ["JAX", "JAC"],
    "Kansas City Chiefs": ["KC"], "Las Vegas Raiders": ["LV", "LVR"], "Los Angeles Chargers": ["LAC"],
    "Los Angeles Rams": ["LAR", "LA"], "Miami Dolphins": ["MIA"], "Minnesota Vikings": ["MIN"],
    "New England Patriots": ["NE"], "New Orleans Saints": ["NO"], "New York Giants": ["NYG"],
    "New York Jets": ["NYJ"], "Philadelphia Eagles": ["PHI"], "Pittsburgh Steelers": ["PIT"],
    "San Francisco 49ers": ["SF"], "Seattle Seahawks": ["SEA"], "Tampa Bay Buccaneers": ["TB"],
    "Tennessee Titans": ["TEN"], "Washington Commanders": ["WAS", "WSH"],
}

_TWO_WORD_NICKNAMES = {"Trail Blazers"}


def norm(text: str) -> str:
    text = text.lower().replace("&", " and ").replace("st.", "st")
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", text).split())


def _split(full: str) -> tuple[str, str]:
    """("Los Angeles", "Lakers")"""
    for nick in _TWO_WORD_NICKNAMES:
        if full.endswith(nick):
            return full[: -len(nick)].strip(), nick
    city, _, nick = full.rpartition(" ")
    return city, nick


class TeamTable:
    """Abbreviations and name variants for one pro league."""

    def __init__(self, teams: dict[str, list[str]]):
        self.by_abbr: dict[str, str] = {}
        self.aliases: dict[str, set[str]] = {}
        for full, abbrs in teams.items():
            for a in abbrs:
                self.by_abbr[a] = full
        city_count = Counter(_split(full)[0] for full in teams)
        for full, abbrs in teams.items():
            city, nick = _split(full)
            initials = "".join(w[0] for w in city.split())
            names = {full, nick, f"{initials} {nick}", f"{city} {nick[0]}", *abbrs}
            if city_count[city] == 1:  # "Los Angeles" alone could be either LA team
                names |= {city, initials if len(city.split()) > 1 else city}
            self.aliases[full] = {norm(n) for n in names}

    def split_code(self, code: str) -> tuple[str, str] | None:
        """'LALBOS' -> ('Los Angeles Lakers', 'Boston Celtics'). None if it can't be split
        into exactly one pair of known abbreviations."""
        pairs = {
            (self.by_abbr[code[:i]], self.by_abbr[code[i:]])
            for i in range(2, len(code) - 1)
            if code[:i] in self.by_abbr and code[i:] in self.by_abbr
        }
        return pairs.pop() if len(pairs) == 1 else None


TABLES = {"nba": TeamTable(NBA), "nfl": TeamTable(NFL)}


# Words that continue a school's name, so "Kansas" must not match "Kansas St Wildcats"
# and "Miami" must not match "Miami (OH) RedHawks".
_SCHOOL_CONTINUES = {"st", "tech", "a", "am", "and", "southern", "northern", "eastern", "western",
                     "central", "international", "christian", "oh", "fl", "baptist", "poly", "city"}
# Kalshi short names -> how The Odds API starts the same school's name.
_COLLEGE_ALIASES = {"unc": "north carolina", "pitt": "pittsburgh", "umass": "massachusetts",
                    "cal": "california", "ole miss": "ole miss", "uva": "virginia",
                    "ucf": "ucf", "usf": "south florida", "fiu": "florida international",
                    "fau": "florida atlantic", "smu": "smu", "tcu": "tcu", "lsu": "lsu",
                    "byu": "byu", "uconn": "uconn"}


def college_norm(text: str) -> str:
    """Spell schools one way: "Iowa St." / "Iowa State" -> "iowa st", "Saint Mary's" ->
    "st mary s", "Texas A&M" -> "texas am"."""
    words = norm(text.replace("A&M", "AM").replace("a&m", "am")).split()
    words = ["st" if w in ("state", "saint") else w for w in words]
    return " ".join(words)


def name_matches(full_name: str, query: str, table: TeamTable | None = None) -> bool:
    """Does `query` (from Kalshi) refer to the team `full_name` (from the sportsbook)?
    Pro teams: an exact alias from the table. College: the school name at the start
    ("Duke" -> "Duke Blue Devils", "Iowa St." -> "Iowa State Cyclones"), as long as the
    next word isn't part of a longer school name ("Kansas" is not "Kansas State")."""
    if table and full_name in table.aliases:
        return norm(query) in table.aliases[full_name]
    q, n = college_norm(query), college_norm(full_name)
    if not q:
        return False
    q = college_norm(_COLLEGE_ALIASES.get(q, q))
    if q == n:
        return True
    if not n.startswith(q + " "):
        return False
    return n[len(q) + 1:].split()[0] not in _SCHOOL_CONTINUES
