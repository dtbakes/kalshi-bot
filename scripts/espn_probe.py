import json, requests
UAS = {"bot": "choppa-picks-bot", "none": None,
       "browser": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"}
URLS = [
 "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries",
 "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba/injuries",
 "https://site.api.espn.com/apis/site/v2/sports/football/nfl/injuries",
 "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/injuries",
 "https://site.api.espn.com/apis/site/v2/sports/football/college-football/injuries",
 "https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/injuries?limit=5",
 "https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/teams/1/injuries?limit=5",
 "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/1?enable=injuries",
 "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
 "https://cdn.espn.com/core/nba/injuries?xhr=1",
]
for u in URLS:
    for name, ua in UAS.items():
        h = {"Accept": "application/json"}
        if ua: h["User-Agent"] = ua
        if name == "browser": h.update({"Accept-Language": "en-US,en;q=0.9", "Referer": "https://www.espn.com/", "Origin": "https://www.espn.com"})
        try:
            r = requests.get(u, headers=h, timeout=15)
            body = r.text[:200].replace("\n", " ")
            try:
                d = r.json(); info = f"keys={list(d)[:8]}"
                if "injuries" in d and isinstance(d["injuries"], list): info += f" n={len(d['injuries'])} first={json.dumps(d['injuries'][0])[:600] if d['injuries'] else ''}"
            except Exception: info = body
            print(r.status_code, name, u, info[:900], flush=True)
        except Exception as e:
            print("ERR", name, u, type(e).__name__, e)
