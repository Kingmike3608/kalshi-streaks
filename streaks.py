"""Daily 100% streaks page for Kalshi lines (NBA, NHL, NFL, EPL, La Liga, Ligue 1, MLS).

Takes every open Kalshi player-prop market for today's games (the next 7 days for the NFL),
checks each player's ESPN game log, and keeps the highest Kalshi line the player has hit
in every one of their last N games. It also checks every game against today's opponent
over the last three seasons (H2H). Soccer streaks use Kalshi's team-goal and match-goal
lines over the next two weeks. A Games view adds each team's last-10 scoring ranges next
to Kalshi's game total. Writes streaks.html next to this file.

  python3 streaks.py             # rebuild today's page
  python3 streaks.py --out PATH  # write it somewhere else (the app's daily job does this)
  python3 streaks.py --if-due     # rebuild only if a RUN_HOURS slot passed since the last good build
  python3 streaks.py --selftest  # check the streak math
"""
import json
import math
import re
import sys
import time
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
ESPN = "https://site.api.espn.com/apis/site/v2/sports"
ESPN_LOG = "https://site.web.api.espn.com/apis/common/v3/sports"
OUT = Path(__file__).with_name("streaks.html")
MONTHS = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}


def first(*names):
    return lambda g: g.get(names[0])


def total(*names):
    return lambda g: sum(g.get(n, 0) for n in names) if any(n in g for n in names) else None


# series -> (label, stat from one game log row); a stat of None means the player has no such column
LEAGUES = {
    "NBA": dict(path="basketball/nba", code="NBA", days=1, min_games=5, min_h2h=3, series={
        "KXNBAPTS": ("Points", first("points")),
        "KXNBAREB": ("Rebounds", first("totalRebounds")),
        "KXNBAAST": ("Assists", first("assists")),
        "KXNBA3PT": ("3PTM", first("threePointFieldGoalsMade")),
    }),
    "NHL": dict(path="hockey/nhl", code="NHL", days=1, min_games=5, min_h2h=3, series={
        "KXNHLGOAL": ("Goals", first("goals")),
        "KXNHLAST": ("Assists", first("assists")),
        "KXNHLPTS": ("Points", first("points")),
    }),
    "NFL": dict(path="football/nfl", code="NFL", days=7, min_games=4, min_h2h=2, series={
        "KXNFLPASSYDS": ("Pass Yds", first("passingYards")),
        "KXNFLRSHYDS": ("Rush Yds", first("rushingYards")),
        "KXNFLRECYDS": ("Rec Yds", first("receivingYards")),
        "KXNFLREC": ("Receptions", first("receptions")),
        "KXNFLTD": ("TDs", total("rushingTouchdowns", "receivingTouchdowns")),
    }),
    # Soccer is team goals only; Kalshi lists those lines a few days before kickoff, hence the 2-week window.
    "EPL": dict(path="soccer/eng.1", code="EPL", days=14, min_games=4, soccer=True, series={}),
    "La Liga": dict(path="soccer/esp.1", code="LALIGA", days=14, min_games=4, soccer=True, series={}),
    "Ligue 1": dict(path="soccer/fra.1", code="LIGUE1", days=14, min_games=4, soccer=True, series={}),
    "MLS": dict(path="soccer/usa.1", code="MLS", days=14, min_games=4, soccer=True, series={}),
}
NFL_TABS = ("QB", "RB", "WR", "TE")
SOCCER_TABS = ("Team Goals", "Match Goals")
RUN_HOURS = (10, 16)  # local (Mac clock) times the page is refreshed; a missed or failed slot is retried
INSIGHT_GAMES = 10  # the Games view summarizes each team's last 10 completed games
H2H_SEASONS = 3  # head-to-head looks at this season and the two before it, playoffs included


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "streaks/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def norm(name):
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    name = re.sub(r"[^a-z ]", "", name)
    return " ".join(w for w in name.split() if w not in ("jr", "sr", "ii", "iii", "iv"))


def event_date(event_ticker):
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", event_ticker)
    return datetime(2000 + int(m[1]), MONTHS[m[2]], int(m[3])).date() if m else None


def markets(series, today, days):
    out, cursor = [], ""
    while True:
        d = get(f"{KALSHI}/markets?series_ticker={series}&status=open&limit=1000&cursor={cursor}")
        for m in d.get("markets", []):
            day = event_date(m["event_ticker"])
            if day and today <= day < today + timedelta(days=days):
                out.append(m)
        cursor = d.get("cursor")
        if not cursor:
            return out


def espn_games(path, today, days):
    """ESPN games in the window: [{id, date, teams: [{id, abbr, name, short, logo}, ...]}]."""
    games = []
    for i in range(days):
        day = (today + timedelta(days=i)).strftime("%Y%m%d")
        for e in get(f"{ESPN}/{path}/scoreboard?dates={day}").get("events", []):
            teams = [dict(id=c["team"]["id"], abbr=c["team"].get("abbreviation", ""), name=c["team"].get("displayName", ""),
                          short=c["team"].get("shortDisplayName", ""), logo=c["team"].get("logo", ""))
                     for c in e["competitions"][0]["competitors"]]
            if len(teams) == 2:
                games.append(dict(id=e["id"], date=e["date"], teams=teams))
    return games


def roster_index(path, games):
    """Normalized name -> player info (incl. this window's opponent), for every team playing in the window."""
    opp = {}  # team id -> (opponent id, opponent abbreviation)
    for g in games:
        a, b = g["teams"]
        opp.setdefault(a["id"], (b["id"], b["abbr"]))
        opp.setdefault(b["id"], (a["id"], a["abbr"]))
    index = {}
    for d in ThreadPoolExecutor(8).map(lambda t: get(f"{ESPN}/{path}/teams/{t}/roster"), opp):
        team = d.get("team", {})
        logo = (team.get("logo") or (team.get("logos") or [{}])[0].get("href", ""))
        groups = d.get("athletes", [])
        people = [p for g in groups for p in g.get("items", [])] if groups and "items" in groups[0] else groups
        opp_id, opp_abbr = opp.get(team.get("id"), ("", ""))
        for p in people:
            index[norm(p["displayName"])] = dict(id=p["id"], name=p["displayName"], team=team.get("abbreviation", ""),
                                                logo=logo, pos=(p.get("position") or {}).get("abbreviation", ""),
                                                opp_id=opp_id, opp=opp_abbr, season=d.get("season", {}).get("year"))
    return index


def game_log(path, athlete_id, season=None):
    """Regular-season and playoff games, most recent first, as {stat name: number, "_opp": id, "_type": name}."""
    d = get(f"{ESPN_LOG}/{path}/athletes/{athlete_id}/gamelog" + (f"?season={season}" if season else ""))
    names, meta, games = d.get("names", []), d.get("events", {}), []
    for st in d.get("seasonTypes", []):
        if "Preseason" in st.get("displayName", ""):
            continue
        for cat in st.get("categories", []):
            for e in cat.get("events", []):
                info = meta.get(e["eventId"], {})
                row = {"_opp": info.get("opponent", {}).get("id"), "_type": st.get("displayName", "")}
                for n, v in zip(names, e["stats"]):
                    try:
                        row[n.split("-")[0]] = float(v.split("-")[0])  # "made-attempted": "3-7" -> made = 3
                    except ValueError:
                        pass
                games.append((info.get("gameDate", ""), row))
    return [g for _, g in sorted(games, key=lambda x: x[0], reverse=True)]


def score(competitor):
    sc = competitor.get("score")
    try:
        return int(float(sc["value"] if isinstance(sc, dict) else sc))
    except (TypeError, ValueError, KeyError):
        return None


def team_games(path, team_id):
    """This season's completed games, newest first: {scored, allowed, total, opp}."""
    out = []
    for e in get(f"{ESPN}/{path}/teams/{team_id}/schedule").get("events", []):
        c = e["competitions"][0]
        if not c.get("status", {}).get("type", {}).get("completed"):
            continue
        me = [x for x in c["competitors"] if x["team"]["id"] == team_id]
        them = [x for x in c["competitors"] if x["team"]["id"] != team_id]
        if me and them and score(me[0]) is not None and score(them[0]) is not None:
            s, a = score(me[0]), score(them[0])
            out.append((e["date"], dict(scored=s, allowed=a, total=s + a, opp=them[0]["team"]["id"])))
    return [g for _, g in sorted(out, key=lambda x: x[0], reverse=True)]


def kalshi_teams(code, today, days):
    """Kalshi team code -> team name, from the league's game-winner markets."""
    return {m["ticker"].rsplit("-", 1)[1]: m.get("yes_sub_title") or ""
            for m in markets(f"KX{code}GAME", today, days) if not m["ticker"].endswith("-TIE")}


def match_team(code, name, teams):
    """The ESPN team for a Kalshi code: same abbreviation, else the one sharing the most name words (no ties)."""
    for t in teams:
        if t["abbr"] == code:
            return t
    words = set(norm(name).split())
    ranked = sorted(((len(words & set(norm(t["name"] + " " + t["short"]).split())), i) for i, t in enumerate(teams)),
                    reverse=True)
    if ranked and ranked[0][0] and (len(ranked) == 1 or ranked[0][0] > ranked[1][0]):
        return teams[ranked[0][1]]
    return None


def game_codes(event_ticker, codes):
    """'KXEPLTOTAL-26NOV23BREEVE' -> ('BRE', 'EVE') using the league's known Kalshi codes."""
    m = re.search(r"-\d{2}[A-Z]{3}\d{2}([A-Z0-9]+)$", event_ticker)
    key = m[1] if m else ""
    for i in range(2, len(key) - 1):
        if key[:i] in codes and key[i:] in codes:
            return key[:i], key[i:]
    return None


def over_line(m):
    """Kalshi 'Over 248.5' market -> 249 (the score needed), from its strike or ticker suffix."""
    strike = m.get("floor_strike")
    return math.floor(float(strike)) + 1 if strike is not None else int(re.sub(r"^[A-Z]+", "", m["ticker"].rsplit("-", 1)[1]))


def streak(values, line):
    """Consecutive most recent games at or above line."""
    n = 0
    for v in values:
        if v is None or v < line:
            break
        n += 1
    return n


def best_line(values, lines, min_games):
    """Highest line hit in the last min_games+ games in a row: (line, streak) or None."""
    for line in sorted(lines, reverse=True):
        s = streak(values, line)
        if s >= min_games:
            return line, s
    return None


def build(today):
    rows, games, failed = [], [], 0
    for league, cfg in LEAGUES.items():
        try:
            r, g = build_league(league, cfg, today)
        except Exception as e:  # one league's outage shouldn't blank the page
            print(f"{league}: skipped ({type(e).__name__}: {e})", file=sys.stderr)
            failed += 1
            continue
        rows += r
        games += g
    if failed == len(LEAGUES):  # offline: keep the last good page instead of writing an empty one
        raise RuntimeError("every league failed; page left unchanged")
    rows.sort(key=lambda r: (-r["streak"], -r["line"]))
    games.sort(key=lambda g: g["date"])
    return rows, games


def build_league(league, cfg, today):
    games = espn_games(cfg["path"], today, cfg["days"])
    if not games:
        return [], []
    rows = player_rows(league, cfg, today, games) if cfg["series"] else []
    teams = [t for g in games for t in g["teams"]]

    def history(t):
        try:
            return t["id"], team_games(cfg["path"], t["id"])
        except Exception as e:
            print(f"  no schedule for {t['name']}: {e}", file=sys.stderr)
            return t["id"], []
    hist = dict(ThreadPoolExecutor(8).map(history, teams))
    codes = kalshi_teams(cfg["code"], today, cfg["days"])

    def find_game(event_ticker):
        pair = game_codes(event_ticker, codes)
        ids = {t["id"] for c in pair or () if (t := match_team(c, codes[c], teams))}
        options = [g for g in games if len(ids) == 2 and {t["id"] for t in g["teams"]} == ids]
        day = str(event_date(event_ticker))
        return next((g for g in options if local_day(g["date"]) == day), options[0] if options else None)

    totals = {}  # ESPN game id -> {goals/points needed: market}
    for m in markets(f"KX{cfg['code']}TOTAL", today, cfg["days"]):
        g = find_game(m["event_ticker"])
        if g:
            totals.setdefault(g["id"], {})[over_line(m)] = m
    by_id = {g["id"]: g for g in games}

    def team_row(tab, label, g, t, line, n, m):
        other = next(x for x in g["teams"] if x["id"] != t["id"])
        return dict(kind="form", league=league, tab=tab, name=t["name"], team=t["abbr"], opp=other["abbr"],
                    logo=t["logo"], label=label, line=line, streak=n, ticker=m["ticker"], is_team=True,
                    ask=float(m.get("yes_ask_dollars") or 0), day=local_day(g["date"]))
    if cfg.get("soccer"):
        team_lines = {}  # (game id, team id) -> {goals needed: market}
        for m in markets(f"KX{cfg['code']}TEAMTOTAL", today, cfg["days"]):
            g = find_game(m["event_ticker"])
            code = re.match(r"[A-Z]+", m["ticker"].rsplit("-", 1)[1])
            t = g and code and code[0] in codes and match_team(code[0], codes[code[0]], g["teams"])
            if t:
                team_lines.setdefault((g["id"], t["id"]), {})[over_line(m)] = m
        for (gid, tid), by_line in team_lines.items():
            hit = best_line([x["scored"] for x in hist.get(tid, [])], by_line, cfg["min_games"])
            if hit:
                t = next(x for x in by_id[gid]["teams"] if x["id"] == tid)
                rows.append(team_row("Team Goals", "Goals", by_id[gid], t, hit[0], hit[1], by_line[hit[0]]))
        for gid, by_line in totals.items():
            for t in by_id[gid]["teams"]:
                hit = best_line([x["total"] for x in hist.get(t["id"], [])], by_line, cfg["min_games"])
                if hit:
                    rows.append(team_row("Match Goals", "Match Goals", by_id[gid], t, hit[0], hit[1], by_line[hit[0]]))
    print(f"{league}: {len(games)} games, {len(totals)} with a Kalshi total", file=sys.stderr)
    return rows, [insight(league, g, hist, totals.get(g["id"], {})) for g in games]


def local_day(iso):
    """ESPN UTC time -> US Eastern date string, the calendar Kalshi tickers use."""
    return str(datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York")).date())


def spread(values):
    return dict(avg=round(sum(values) / len(values), 1), min=min(values), max=max(values)) if values else None


def insight(league, g, hist, by_line):
    """Last-10 scoring ranges for both teams, next to Kalshi's main game total (the line priced nearest 50¢)."""
    main = min(by_line.items(), key=lambda kv: abs(float(kv[1].get("yes_ask_dollars") or 0) - 0.5)) if by_line else None
    sides = []
    for t in g["teams"]:
        last = hist.get(t["id"], [])[:INSIGHT_GAMES]
        sides.append(dict(abbr=t["abbr"], name=t["name"], logo=t["logo"], n=len(last),
                          scored=spread([x["scored"] for x in last]), allowed=spread([x["allowed"] for x in last]),
                          total=spread([x["total"] for x in last]),
                          over=sum(x["total"] >= main[0] for x in last) if main else None))
    a, b = sides
    proj = (round((a["scored"]["avg"] + b["allowed"]["avg"] + b["scored"]["avg"] + a["allowed"]["avg"]) / 2, 1)
            if all(s["scored"] for s in sides) else None)
    return dict(league=league, date=g["date"], teams=sides, proj=proj, line=main[0] if main else None,
                ask=float(main[1].get("yes_ask_dollars") or 0) if main else None, ticker=main[1]["ticker"] if main else None)


def player_rows(league, cfg, today, games):
    rows = []
    by_player = {}
    for series, (label, stat) in cfg["series"].items():
        for m in markets(series, today, cfg["days"]):
            name = m["title"].split(":")[0].strip()
            line = int(m["ticker"].rsplit("-", 1)[1])
            by_player.setdefault(norm(name), {}).setdefault(series, {})[line] = m
    if not by_player:
        return rows
    index = roster_index(cfg["path"], games)
    found = {k: index[k] for k in by_player if k in index}
    print(f"{league}: {len(by_player)} players with props, {len(found)} matched to ESPN", file=sys.stderr)

    def logs(item):
        key, p = item
        try:
            current = game_log(cfg["path"], p["id"])
        except Exception as e:  # one bad log shouldn't sink the page
            print(f"  skip {p['name']}: {e}", file=sys.stderr)
            return key, [], []
        past = []
        for back in range(1, H2H_SEASONS if p["season"] else 1):
            try:
                past += game_log(cfg["path"], p["id"], p["season"] - back)
            except Exception:  # rookies have no older seasons (ESPN 404s)
                break
        return key, current, current + past  # both lists are newest first
    for key, current, everything in ThreadPoolExecutor(12).map(logs, found.items()):
        p = found[key]
        form = [g for g in current if "Regular Season" in g["_type"]]
        h2h = [g for g in everything if p["opp_id"] and g["_opp"] == p["opp_id"]]
        for series, by_line in by_player[key].items():
            label, stat = cfg["series"][series]
            tab = label if league != "NFL" else (p["pos"] if p["pos"] in NFL_TABS else "")
            for kind, played, min_games in (("form", form, cfg["min_games"]), ("h2h", h2h, cfg["min_h2h"])):
                hit = best_line([stat(g) for g in played], by_line, min_games)
                if not hit:
                    continue
                line, n = hit
                m = by_line[line]
                rows.append(dict(kind=kind, league=league, tab=tab, name=p["name"], team=p["team"], opp=p["opp"],
                                 logo=p["logo"], label=label, line=line, streak=n, ticker=m["ticker"],
                                 ask=float(m.get("yes_ask_dollars") or 0), day=str(event_date(m["event_ticker"]))))
    return rows


def render(rows, games, today, built, sample=False):
    sub = {lg: list(NFL_TABS if lg == "NFL" else SOCCER_TABS if c.get("soccer") else (v[0] for v in c["series"].values()))
           for lg, c in LEAGUES.items()}
    data = json.dumps(dict(rows=rows, games=games, sub=sub, leagues=list(LEAGUES),
                           today=today.strftime("%A · %b %-d").upper(), built=built, sample=sample))
    return TEMPLATE.replace("__DATA__", data.replace("</", "<\\/"))


TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>100% Streaks</title>
<meta name="description" content="Kalshi player-prop and goal lines that a player or team has hit in every recent game.">
<style>
:root{--bg:#0d0f12;--card:#15181c;--card2:#1b1f24;--line:#262b31;--text:#eef0f3;--mut:#8b939e;--dim:#5f6670;
  --green:#3ddc84;--green-d:rgba(61,220,132,.14);--amber:#f5b841;--amber-d:rgba(245,184,65,.13);--r:16px}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 -apple-system,BlinkMacSystemFont,"Inter","Segoe UI",system-ui,sans-serif}
button,input,select{font:inherit;color:inherit}
:focus-visible{outline:2px solid var(--green);outline-offset:2px;border-radius:8px}
.num{font-variant-numeric:tabular-nums}
.wrap{max-width:920px;margin:0 auto;padding:22px 16px 48px}
.sample{background:#3a1d1d;color:#ffb4a8;border:1px solid #6b2d2d;border-radius:12px;padding:10px 14px;font-weight:600;font-size:13px;margin-bottom:16px}
.top{display:flex;flex-wrap:wrap;align-items:end;justify-content:space-between;gap:6px 16px}
.date{color:var(--mut);letter-spacing:.12em;font-size:12px;font-weight:700}
h1{font-size:clamp(30px,6vw,48px);line-height:1;margin:6px 0 0;font-weight:800;letter-spacing:-.03em}
h1 #pre{color:var(--green)}
.kick{color:var(--mut);font-size:13px;margin-top:8px}
.updated{color:var(--dim);font-size:12px;white-space:nowrap}

/* Sticky filter bar */
.bar{position:sticky;top:0;z-index:5;margin:18px -16px 0;padding:12px 16px 10px;background:rgba(13,15,18,.88);
  -webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px);border-bottom:1px solid var(--line)}
.seg{display:inline-flex;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:3px;gap:2px}
.seg button{border:0;background:none;padding:7px 14px;border-radius:9px;font-weight:600;font-size:14px;color:var(--mut);cursor:pointer;white-space:nowrap}
@media(max-width:640px){.seg{display:flex}.seg button{flex:1;padding:7px 6px}}
.seg button[aria-pressed=true]{background:var(--card2);color:var(--text);box-shadow:0 1px 0 rgba(255,255,255,.06) inset,0 2px 8px rgba(0,0,0,.35)}
.chips{display:flex;gap:6px;overflow-x:auto;scrollbar-width:none;margin-top:10px;padding-bottom:2px}
.chips::-webkit-scrollbar{display:none}
.chips:empty{display:none}
.chips button{flex:none;border:1px solid var(--line);background:var(--card);border-radius:999px;padding:6px 12px;font-size:13px;font-weight:600;cursor:pointer;white-space:nowrap;color:var(--text)}
.chips button span{color:var(--dim);font-weight:500;margin-left:5px}
.chips button[aria-pressed=true]{background:var(--green-d);border-color:var(--green);color:var(--green)}
.chips button[aria-pressed=true] span{color:inherit;opacity:.75}
.chips.sub button{padding:4px 11px;font-size:12.5px}
.tools{display:flex;gap:8px;margin-top:10px}
.tools input,.tools select{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:8px 11px;font-size:14px;min-width:0}
.tools input{flex:1}
.tools input::placeholder{color:var(--dim)}
@media (prefers-reduced-motion:no-preference){button,.row{transition:background .15s,border-color .15s,color .15s,scale .1s}button:active{scale:.96}}

/* Quick parlay */
.qp{background:var(--card);border:1px solid var(--line);border-radius:var(--r);margin-top:14px}
.qp summary{list-style:none;cursor:pointer;padding:13px 16px;display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px}
.qp summary::-webkit-details-marker{display:none}
.qp summary b{font-size:15px}.qp summary .pay{color:var(--amber);font-weight:700}
.qp summary::after{content:"Show legs";margin-left:auto;color:var(--mut);font-size:13px}
.qp[open] summary::after{content:"Hide"}
.qp .body{padding:0 16px 14px}
.qp ol{margin:0 0 12px;padding-left:20px}.qp li{margin:5px 0}.qp a{color:var(--green)}
.qp select,.qp .btn{background:var(--bg);border:1px solid var(--line);border-radius:999px;padding:5px 12px;font-size:13px;cursor:pointer;text-decoration:none;display:inline-block;color:var(--text)}
.qp .btn.go{border-color:var(--green);color:var(--green)}
.note{color:var(--mut);font-size:12px;margin-top:10px}

.count{color:var(--mut);font-size:13px;margin:16px 2px 8px;display:flex;justify-content:space-between;gap:10px}
.list{display:grid;gap:8px}

/* Streak rows */
.row{display:grid;grid-template-columns:42px minmax(0,1fr) auto auto auto;align-items:center;gap:14px;background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:12px 14px}
.row:hover{border-color:#343a42}
.logo{width:42px;height:42px;display:grid;place-items:center}
.logo img{width:100%;height:100%;object-fit:contain}
.abbr{width:38px;height:38px;border-radius:50%;background:var(--card2);border:1px solid var(--line);display:grid;place-items:center;font-size:11px;font-weight:700;color:var(--mut)}
.who{font-weight:700;font-size:16px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.meta{font-size:12.5px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.stat{display:flex;align-items:center;gap:14px}
.prop{background:var(--green-d);color:var(--green);border-radius:10px;padding:5px 10px;font-weight:700;white-space:nowrap;font-size:14px}
.streak{text-align:right;min-width:74px}
.streak b{font-size:22px;font-weight:800;line-height:1}
.streak small{display:block;white-space:nowrap;font-size:10.5px;letter-spacing:.1em;color:var(--mut);font-weight:700;margin-top:2px}
.ticks{display:flex;gap:2px;justify-content:flex-end;margin-top:5px}
.ticks i{width:5px;height:9px;border-radius:2px;background:var(--green)}
.ticks em{font-style:normal;font-size:10px;color:var(--green);line-height:9px;margin-left:2px}
.price{text-align:right;min-width:72px}
.price b{display:block;font-weight:700;color:var(--amber);font-size:15px;white-space:nowrap}
.price small{color:var(--mut);font-size:11.5px;white-space:nowrap}
.price.none b{color:var(--dim);font-weight:600;font-size:13px}
.acts{display:flex;gap:6px}
.acts a,.acts button{display:grid;place-items:center;width:34px;height:34px;border-radius:10px;background:var(--card2);border:1px solid var(--line);color:var(--mut);text-decoration:none;cursor:pointer;font-size:14px}
.acts a:hover,.acts button:hover{color:var(--text);border-color:#3a4048}
.acts svg{width:16px;height:16px}
.acts button.ok{color:var(--green);border-color:var(--green)}
.day{color:var(--mut);font-size:11.5px;letter-spacing:.1em;font-weight:700;margin:14px 2px 2px}

.empty{color:var(--mut);padding:36px 16px;text-align:center;background:var(--card);border:1px dashed var(--line);border-radius:var(--r)}

/* Games */
.game{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:14px 16px}
.gh{display:flex;justify-content:space-between;align-items:center;gap:8px 12px;flex-wrap:wrap;margin-bottom:12px}
.gh .teams{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;font-weight:700;font-size:16px;min-width:0}
.gh .when{flex-basis:100%;font-weight:400;margin-top:2px}
.gh .teams img,.gh .teams .abbr{width:24px;height:24px;font-size:9px}
.gh .teams .vs{color:var(--dim);font-weight:500;font-size:13px}
.chip{border-radius:999px;padding:4px 10px;font-size:12.5px;font-weight:700;white-space:nowrap}
.chip.k{background:var(--amber-d);color:var(--amber)}.chip.p{background:var(--card2);color:var(--mut);font-weight:600}
.chip.none{background:var(--card2);color:var(--dim)}
.side{display:grid;grid-template-columns:minmax(140px,200px) minmax(0,1fr) auto;gap:6px 14px;align-items:center;padding:9px 0;border-top:1px solid var(--line)}
.side .nm{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.side .sa{font-size:12px;color:var(--mut)}
.range{position:relative;height:26px}
.range .track{position:absolute;left:0;right:0;top:12px;height:2px;background:var(--line);border-radius:2px}
.range .span{position:absolute;top:9px;height:8px;border-radius:4px;background:rgba(61,220,132,.28)}
.range .avg{position:absolute;top:5px;width:3px;height:16px;border-radius:2px;background:var(--green);margin-left:-1.5px}
.range .ln{position:absolute;top:0;bottom:0;width:0;border-left:2px dashed var(--amber)}
.range .lo,.range .hi{position:absolute;top:15px;font-size:10px;color:var(--dim)}
.range .lo{transform:translateX(-50%)}.range .hi{transform:translateX(-50%)}
.over{text-align:right;font-size:13px;white-space:nowrap}.over b{font-size:15px}
.legend{display:flex;gap:14px;flex-wrap:wrap;color:var(--mut);font-size:11.5px;margin-top:10px}
.legend i{display:inline-block;vertical-align:middle;margin-right:5px}
.legend .a{width:3px;height:11px;background:var(--green);border-radius:2px}
.legend .s{width:16px;height:6px;background:rgba(61,220,132,.28);border-radius:3px}
.legend .l{width:0;height:11px;border-left:2px dashed var(--amber)}

.foot{color:var(--mut);font-size:12.5px;margin-top:22px;border-top:1px solid var(--line);padding-top:14px}
.foot summary{cursor:pointer;color:var(--text);font-weight:600}
.foot p{margin:10px 0 0;max-width:72ch}

@media (max-width:640px){
  .row{grid-template-columns:38px minmax(0,1fr) auto;grid-template-areas:"logo main price" "logo stat acts";gap:8px 12px;padding:12px}
  .logo{grid-area:logo;width:38px;height:38px;align-self:start}.main{grid-area:main}.price{grid-area:price}
  .stat{grid-area:stat;gap:10px}.acts{grid-area:acts}
  .streak{text-align:left;min-width:0;display:flex;align-items:center;gap:6px}
  .streak b{font-size:17px}.streak small{margin:0}.streak .ticks{display:none}
  .who{font-size:15px}
  .side{grid-template-columns:minmax(0,1fr) auto;grid-template-areas:"nm over" "rg rg"}
  .side>div:first-child{grid-area:nm}.side .range{grid-area:rg}.side .over{grid-area:over}
}
</style></head><body><div class="wrap">
<div class="sample" id="sample" hidden>SAMPLE DATA for layout testing. These players, teams and prices are made up.</div>
<header class="top">
  <div><div class="date" id="date"></div><h1><span id="pre">100%</span> <span id="title">Streaks</span></h1><div class="kick" id="kick"></div></div>
  <div class="updated" id="updated"></div>
</header>
<div class="bar">
  <div class="seg" id="kind" role="group" aria-label="View"></div>
  <div class="chips" id="tabs" role="group" aria-label="League"></div>
  <div class="chips sub" id="sub" role="group" aria-label="Stat"></div>
  <div class="tools" id="tools">
    <input type="search" id="q" placeholder="Search player or team" aria-label="Search player or team" autocomplete="off">
    <select id="sort" aria-label="Sort by">
      <option value="streak">Longest streak</option><option value="line">Highest line</option>
      <option value="cheap">Lowest YES price</option><option value="dear">Highest YES price</option>
    </select>
  </div>
</div>
<details class="qp" id="qp"></details>
<div class="count" id="count"></div>
<div class="list" id="list"></div>
<details class="foot"><summary>How this page works</summary><p id="foot"></p></details>
</div>
<script>
const D=__DATA__;
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const TOKEN=new URLSearchParams(location.search).get('token');
const KINDS={form:'Recent form',h2h:'Head to head',games:'Games'};
const S=Object.assign({kind:'form',league:'All',tab:'',q:'',sort:'streak',qpN:4},
  Object.fromEntries(new URLSearchParams(location.hash.slice(1))));
S.qpN=+S.qpN||4;
const ICON_LINK='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" aria-hidden="true"><path d="M7 17L17 7M9 7h8v8"/></svg>';
const ICON_COPY='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h8"/></svg>';
$('date').textContent=D.today; $('updated').textContent='Updated '+D.built; $('sample').hidden=!D.sample;
function save(){const h=new URLSearchParams();for(const k of ['kind','league','tab','q','sort'])if(S[k]&&!(k==='kind'&&S[k]==='form')&&!(k==='league'&&S[k]==='All')&&!(k==='sort'&&S[k]==='streak'))h.set(k,S[k]);
  history.replaceState(null,'',h.toString()?'#'+h:location.pathname+location.search)}
function nm(r){return r.is_team?r.name:short(r.name)}
function short(n){const p=n.split(' ');return p.length>1?p[0][0]+'. '+p.slice(1).join(' '):n}
function logo(src,alt){return src?`<img src="${esc(src)}" alt="${esc(alt)}" loading="lazy" onerror="this.replaceWith(Object.assign(document.createElement('span'),{className:'abbr',textContent:this.alt}))">`:`<span class="abbr">${esc(alt)}</span>`}
function btns(el,items,cur,fn,count){el.innerHTML=items.map(t=>`<button type="button" aria-pressed="${t===cur}">${esc(t||'All')}${count?`<span>${count(t)}</span>`:''}</button>`).join('');
  [...el.children].forEach((b,i)=>b.onclick=()=>fn(items[i]))}
// shortcut: the middle URL segment is Kalshi's cosmetic slug (not in the API); if links 404, open the event from Kalshi search
function kalshiUrl(t){const p=t.toLowerCase().split('-');return `https://kalshi.com/markets/${p[0]}/${p[0]}/${p[0]}-${p[1]}`}
const cents=a=>Math.round(a*100);
function copy(text,btn){navigator.clipboard&&navigator.clipboard.writeText(text);if(btn){btn.classList.add('ok');btn.setAttribute('aria-label','Copied '+text);btn.innerHTML='✓';setTimeout(()=>{btn.classList.remove('ok');btn.innerHTML=ICON_COPY;btn.setAttribute('aria-label','Copy ticker '+text)},1400)}}
function quick(rows){
  const seen=new Set(),legs=[];
  for(const r of [...rows].sort((a,b)=>b.streak-a.streak||b.line-a.line)){if(legs.length>=S.qpN)break;if(!r.ask||seen.has(r.name))continue;seen.add(r.name);legs.push(r)}
  const el=$('qp'),open=el.open;
  const pick=`<select id="qpn" aria-label="Number of legs">${[2,3,4,5,6].map(n=>`<option${n===S.qpN?' selected':''}>${n}</option>`).join('')}</select>`;
  if(legs.length<2){el.innerHTML=`<summary><b>Quick parlay</b> <span class="note" style="margin:0">Not enough legs with a YES price in this view.</span></summary>`;return}
  const price=legs.reduce((p,r)=>p*r.ask,1),tickers=legs.map(r=>r.ticker).join(',');
  el.innerHTML=`<summary><b>Quick parlay</b><span>${legs.length} longest streaks</span><span class="num">about ${(price*100).toFixed(1)}¢</span><span class="pay num">pays ${(1/price).toFixed(2)}×</span></summary>
  <div class="body"><div style="margin-bottom:10px">Legs: ${pick}</div>
  <ol>${legs.map(r=>`<li>${esc(nm(r))} ${r.line}+ ${esc(r.label)} · <span class="num">YES ${cents(r.ask)}¢</span> · <a href="${kalshiUrl(r.ticker)}" target="_blank" rel="noopener">Kalshi ↗</a></li>`).join('')}</ol>
  ${TOKEN?`<a class="btn go" href="/?token=${encodeURIComponent(TOKEN)}#parlay=${tickers}" target="_blank">Open as parlay in Kalshi Helper</a> `:''}<button type="button" class="btn" id="qpcopy">Copy tickers</button>
  <div class="note">Price multiplies the legs' YES prices as if independent. The real combo price is Kalshi's quote, and Kalshi only combines legs from supported collections.</div></div>`;
  el.open=open;
  $('qpcopy').onclick=e=>{copy(tickers.split(',').join(' '));e.target.textContent='Copied'};
  $('qpn').onchange=e=>{S.qpN=+e.target.value;draw()};
}
const SORTS={streak:(a,b)=>b.streak-a.streak||b.line-a.line,line:(a,b)=>b.line-a.line||b.streak-a.streak,
  cheap:(a,b)=>(a.ask||9)-(b.ask||9)||b.streak-a.streak,dear:(a,b)=>(b.ask||0)-(a.ask||0)||b.streak-a.streak};
function matchQ(...xs){const q=S.q.trim().toLowerCase();return !q||xs.some(x=>String(x||'').toLowerCase().includes(q))}
function ticks(n){return `<div class="ticks" aria-hidden="true">${'<i></i>'.repeat(Math.min(n,10))}${n>10?'<em>+</em>':''}</div>`}
function row(r){
  return `<article class="row">
    <div class="logo">${logo(r.logo,r.team)}</div>
    <div class="main" style="min-width:0"><div class="who">${esc(nm(r))}</div>
      <div class="meta">${esc(r.league)} · ${esc(r.team)} vs ${esc(r.opp)}${r.league==='NFL'?' · '+esc(r.day):''}</div></div>
    <div class="stat"><span class="prop">${r.line}+ ${esc(r.label)}</span>
      <div class="streak" title="${r.streak} games in a row at or above ${r.line}"><b class="num">${r.streak}</b><small>${S.kind==='h2h'?'H2H GAMES':'IN A ROW'}</small>${ticks(r.streak)}</div></div>
    <div class="price ${r.ask?'':'none'}">${r.ask?`<b class="num">YES ${cents(r.ask)}¢</b><small class="num">pays ${(1/r.ask).toFixed(2)}×</small>`:'<b>No ask</b>'}</div>
    <div class="acts"><a href="${kalshiUrl(r.ticker)}" target="_blank" rel="noopener" aria-label="Open ${esc(r.ticker)} on Kalshi" title="Open on Kalshi">${ICON_LINK}</a><button type="button" data-t="${esc(r.ticker)}" aria-label="Copy ticker ${esc(r.ticker)}" title="Copy ticker">${ICON_COPY}</button></div>
  </article>`}
function draw(){
  save();
  btns($('kind'),Object.keys(KINDS).map(k=>KINDS[k]),KINDS[S.kind],v=>{S.kind=Object.keys(KINDS).find(k=>KINDS[k]===v);draw()});
  const games=S.kind==='games';
  $('kick').textContent={h2h:'Kalshi lines hit in every recent game against today’s opponent (last 3 seasons)',form:'Kalshi lines hit in every one of this season’s most recent games',games:'Each team’s last 10 games next to Kalshi’s game total'}[S.kind];
  const pool=games?D.games:D.rows.filter(r=>r.kind===S.kind);
  btns($('tabs'),['All',...D.leagues.filter(l=>pool.some(r=>r.league===l))],S.league,v=>{S.league=v;S.tab='';draw()},
    l=>pool.filter(r=>l==='All'||r.league===l).length);
  if(S.league!=='All'&&!pool.some(r=>r.league===S.league))S.league='All';
  const subs=S.league==='All'||games?[]:['',...D.sub[S.league]].filter(t=>!t||pool.some(r=>r.league===S.league&&r.tab===t));
  btns($('sub'),subs,S.tab,v=>{S.tab=v;draw()});
  $('pre').textContent=games?'Today’s':'100%';
  $('title').textContent=(S.league==='All'?'':S.league+' ')+{h2h:'H2H Streaks',form:'Streaks',games:'Games'}[S.kind];
  $('sort').hidden=games; $('qp').hidden=games;
  $('q').placeholder=games?'Search team':'Search player or team';
  if(games)return drawGames();
  const rows=pool.filter(r=>(S.league==='All'||r.league===S.league)&&(!S.tab||r.tab===S.tab)&&matchQ(r.name,r.team,r.opp)).sort(SORTS[S.sort]);
  quick(rows);
  $('count').innerHTML=`<span>${rows.length} streak${rows.length===1?'':'s'}</span><span>${rows.filter(r=>r.ask).length} with a YES price</span>`;
  $('list').innerHTML=rows.length?rows.map(row).join(''):`<div class="empty">${S.q?`No streaks match “${esc(S.q)}”.`:S.league!=='All'&&D.sub[S.league].includes('Team Goals')&&S.kind==='form'?'No soccer streaks yet. Kalshi lists team-goal and match-goal lines a few days before kickoff.':'No 100% streaks on Kalshi lines for this slate.'}</div>`;
  $('list').querySelectorAll('button[data-t]').forEach(b=>b.onclick=()=>copy(b.dataset.t,b));
}
const n1=v=>Number.isInteger(v)?v:v.toFixed(1);
function bar(t,lo,hi,line){
  const x=v=>((v-lo)/(hi-lo||1)*100).toFixed(2)+'%';
  if(!t.total)return '<div class="range"><div class="track"></div></div>';
  return `<div class="range" role="img" aria-label="Game totals last ${t.n}: low ${t.total.min}, average ${n1(t.total.avg)}, high ${t.total.max}${line!=null?`, Kalshi line ${line-0.5}`:''}">
    <div class="track"></div><div class="span" style="left:${x(t.total.min)};width:calc(${x(t.total.max)} - ${x(t.total.min)})"></div>
    <div class="avg" style="left:${x(t.total.avg)}"></div>${line!=null?`<div class="ln" style="left:${x(line-0.5)}"></div>`:''}
    <span class="lo num" style="left:${x(t.total.min)}">${t.total.min}</span><span class="hi num" style="left:${x(t.total.max)}">${t.total.max}</span></div>`}
function drawGames(){
  const games=D.games.filter(g=>(S.league==='All'||g.league===S.league)&&matchQ(...g.teams.flatMap(t=>[t.name,t.abbr])));
  $('count').innerHTML=`<span>${games.length} game${games.length===1?'':'s'}</span><span>${games.filter(g=>g.line!=null).length} with a Kalshi total</span>`;
  $('list').innerHTML=games.length?games.map(g=>{
    const vals=g.teams.flatMap(t=>t.total?[t.total.min,t.total.max]:[]).concat(g.line!=null?[g.line-0.5]:[]);
    const lo=Math.min(...vals),hi=Math.max(...vals),pad=(hi-lo)*0.08||1;
    return `<div class="game">
    <div class="gh"><div class="teams">${logo(g.teams[0].logo,g.teams[0].abbr)}${esc(g.teams[0].abbr)}<span class="vs">vs</span>${logo(g.teams[1].logo,g.teams[1].abbr)}${esc(g.teams[1].abbr)}
      <span class="meta when">${esc(g.league)} · ${new Date(g.date).toLocaleString([],{weekday:'short',month:'short',day:'numeric',hour:'numeric',minute:'2-digit'})}</span></div>
      <div style="display:flex;gap:6px;flex-wrap:wrap">${g.line!=null?`<span class="chip k num">Kalshi over ${g.line-0.5} · YES ${cents(g.ask)}¢</span>`:'<span class="chip none">No Kalshi total yet</span>'}${g.proj!=null?`<span class="chip p num">Projected ${n1(g.proj)}</span>`:''}</div></div>
    ${g.teams.map(t=>`<div class="side"><div><div class="nm">${esc(t.name)}</div><div class="sa num">${t.scored?`scores ${n1(t.scored.avg)} · allows ${n1(t.allowed.avg)}`:'no recent games'}</div></div>
      ${bar(t,lo-pad,hi+pad,g.line)}
      <div class="over num">${g.line!=null&&t.n?`<b>${t.over}/${t.n}</b> <span class="sa">over</span>`:`<span class="sa">${t.n?'last '+t.n:''}</span>`}</div></div>`).join('')}
    <div class="legend"><span><i class="s"></i>low–high game total, last ${g.teams[0].n||10}</span><span><i class="a"></i>average</span>${g.line!=null?'<span><i class="l"></i>Kalshi line</span>':''}</div></div>`}).join('')
    :`<div class="empty">${S.q?`No games match “${esc(S.q)}”.`:'No games in this window.'}</div>`;
}
$('q').value=S.q; $('sort').value=S.sort;
addEventListener('hashchange',()=>{Object.assign(S,{kind:'form',league:'All',tab:'',q:'',sort:'streak'},Object.fromEntries(new URLSearchParams(location.hash.slice(1))));
  $('q').value=S.q;$('sort').value=S.sort;draw()});
$('q').oninput=e=>{S.q=e.target.value;draw()};
$('sort').onchange=e=>{S.sort=e.target.value;draw()};
$('foot').textContent=`Updated ${D.built}. Recent form = this season's most recent games in a row at or above the Kalshi line. H2H = most recent games in a row vs today's opponent over the last 3 seasons, playoffs included. Highest qualifying line shown. Soccer streaks use Kalshi team-goal and match-goal lines, which Kalshi lists a few days before kickoff. Games shows each team's last 10 games: the bar runs from the lowest to the highest game total, with the average marked; projected total blends each side's scoring with the other's allowed. "Pays" is 1 ÷ the YES price, before fees. Not a prediction.`;
draw();
</script></body></html>
"""


def sample_page():
    """Made-up rows for checking the layout offline (python3 streaks.py --sample). The page says it's sample data."""
    import random
    rnd = random.Random(7)
    teams = [("AAA", "Alpha City"), ("BBB", "Bravo Bay"), ("CCC", "Charlie Hills"), ("DDD", "Delta Park")]
    rows = []
    for i, (league, labels) in enumerate([("NBA", ["Points", "Rebounds", "Assists", "3PTM"]), ("NHL", ["Goals", "Points"]),
                                          ("NFL", ["Rec Yds", "Receptions"])] * 3):
        for label in labels:
            t, o = rnd.sample(teams, 2)
            rows.append(dict(kind=rnd.choice(["form", "form", "h2h"]), league=league, tab=label if league != "NFL" else "WR",
                             name=f"Sample Player {chr(65 + len(rows) % 26)}{len(rows)}", team=t[0], opp=o[0], logo="",
                             label=label, line=rnd.choice([1, 2, 5, 10, 15, 20, 25]), streak=rnd.randint(4, 14),
                             ticker=f"KXSAMPLE-26DEC13{t[0]}{o[0]}-{len(rows)}", ask=rnd.choice([0, 0.42, 0.58, 0.71, 0.86, 0.93]),
                             day="2026-12-13"))
    games = []
    for league, base in (("NBA", 220), ("NHL", 6), ("EPL", 3)):
        for k in range(2):
            t, o = rnd.sample(teams, 2)
            def side(tm):
                tot = [base + rnd.randint(-base // 8 - 2, base // 8 + 2) for _ in range(10)]
                sc = [x // 2 for x in tot]
                return dict(abbr=tm[0], name=tm[1], logo="", n=10, scored=spread(sc), allowed=spread([a - b for a, b in zip(tot, sc)]),
                            total=spread(tot), over=sum(x >= base for x in tot))
            games.append(dict(league=league, date=f"2026-12-14T0{k}:00:00Z", teams=[side(t), side(o)], proj=float(base),
                              line=base if k == 0 else None, ask=0.52 if k == 0 else None, ticker=f"KXSAMPLE-{league}{k}"))
    rows.sort(key=lambda r: (-r["streak"], -r["line"]))
    return render(rows, games, datetime(2026, 12, 13), "Dec 13, 10:00 AM ET", sample=True)


def selftest():
    assert streak([5, 6, 4, 9], 4) == 4
    assert streak([5, 3, 9], 4) == 1
    assert streak([None, 9], 1) == 0
    assert best_line([12, 15, 11, 14, 13, 2], [10, 15, 20], 5) == (10, 5)
    assert best_line([12, 15, 11], [10], 5) is None
    assert total("a", "b")({"a": 1}) == 1 and total("a", "b")({}) is None
    assert event_date("KXNBAPTS-26NOV11ORLUTA").isoformat() == "2026-11-11"
    assert norm("Luka Dončić Jr.") == "luka doncic"
    codes = {"BRE": "Brentford", "EVE": "Everton", "MCI": "Manchester City", "MUN": "Manchester United"}
    assert game_codes("KXEPLTOTAL-26NOV23BREEVE", codes) == ("BRE", "EVE")
    assert game_codes("KXEPLTOTAL-26NOV23MCIXXX", codes) is None
    espn = [dict(id="1", abbr="MNC", name="Manchester City", short="Man City"),
            dict(id="2", abbr="MAN", name="Manchester United", short="Man United")]
    assert match_team("MCI", codes["MCI"], espn)["id"] == "1" and match_team("MUN", codes["MUN"], espn)["id"] == "2"
    assert match_team("ZZZ", "Nowhere", espn) is None
    assert over_line({"floor_strike": 248.5, "ticker": "X-249"}) == 249 and over_line({"ticker": "X-MUN6"}) == 6
    assert score({"score": {"value": 3.0}}) == 3 and score({"score": "101"}) == 101 and score({}) is None
    assert spread([1, 3, 2]) == dict(avg=2.0, min=1, max=3)
    import os, tempfile
    with tempfile.NamedTemporaryFile() as f:
        page, day = Path(f.name), datetime(2026, 11, 14)
        os.utime(page, (0, day.replace(hour=16, minute=5).timestamp()))  # built yesterday 16:05
        assert due(page, day.replace(hour=9) + timedelta(days=1)) is False  # before 10:00: yesterday's 16:00 is covered
        assert due(page, day.replace(hour=10, minute=1) + timedelta(days=1)) is True
        assert due(page, day.replace(hour=15)) is False and due(page, day.replace(hour=16, minute=30)) is False
        os.utime(page, (0, day.replace(hour=11).timestamp()))
        assert due(page, day.replace(hour=16, minute=1)) is True
    assert due(Path("/nonexistent/streaks.html")) is True
    print("selftest OK")


def built_today(out=OUT):
    """True if the page at out was written today (US Eastern), so it doesn't need a rebuild."""
    tz = ZoneInfo("America/New_York")
    return out.exists() and datetime.fromtimestamp(out.stat().st_mtime, tz).date() == datetime.now(tz).date()


def due(out=OUT, now=None):
    """True if the latest RUN_HOURS slot has passed since the page was last written (failed runs don't write)."""
    now = now or datetime.now()
    slots = [now.replace(hour=h, minute=0, second=0, microsecond=0) for h in RUN_HOURS]
    passed = [t for t in slots if t <= now] or [slots[-1] - timedelta(days=1)]
    return not out.exists() or datetime.fromtimestamp(out.stat().st_mtime) < max(passed)


def wait_for_network(tries=10, pause=30):
    """Right after the Mac wakes, DNS can be down for a while; give it up to ~5 minutes."""
    for i in range(tries):
        try:
            return get(f"{KALSHI}/exchange/status")
        except OSError as e:
            if i == tries - 1:
                raise RuntimeError(f"no network ({e}); page left unchanged")
            time.sleep(pause)


def write(out=OUT):
    wait_for_network()
    now = datetime.now(ZoneInfo("America/New_York"))
    rows, games = build(now.date())
    tmp = out.with_suffix(".tmp")
    tmp.write_text(render(rows, games, now.date(), now.strftime("%b %-d, %-I:%M %p ET")))
    tmp.replace(out)  # swap in whole, so a reader never sees a half-written page
    return len(rows)


def main():
    if "--selftest" in sys.argv:
        return selftest()
    if "--sample" in sys.argv:  # layout check with made-up data; never used by the scheduled build
        out = Path(sys.argv[sys.argv.index("--out") + 1]) if "--out" in sys.argv else OUT.with_name("sample.html")
        return out.write_text(sample_page()) and print(f"wrote {out} (sample data)")
    out = Path(sys.argv[sys.argv.index("--out") + 1]) if "--out" in sys.argv else OUT
    if "--if-due" in sys.argv and not due(out):
        return
    try:
        print(f"{datetime.now():%Y-%m-%d %H:%M} wrote {out} ({write(out)} streaks)")
    except RuntimeError as e:  # offline: the next check retries
        print(f"{datetime.now():%Y-%m-%d %H:%M} not rebuilt: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
