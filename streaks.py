"""Daily 100% streaks page for Kalshi lines (NBA, NHL, NFL, EPL, La Liga, Serie A, Bundesliga, Ligue 1, MLS, plus the
club and international soccer competitions in CUPS and INTL while Kalshi has games open for them).

Takes every open Kalshi player-prop market for today's games (the next 7 days for the NFL),
checks each player's ESPN game log, and keeps the highest Kalshi line the player has hit
in every one of their last N games. It also checks every game against today's opponent
over the last three seasons (H2H). Soccer streaks use Kalshi's team-goal and match-goal
lines over the next two weeks. A Games view adds each team's last-10 scoring ranges next
to Kalshi's game total. Writes streaks.html next to this file.

  python3 streaks.py             # rebuild today's page
  python3 streaks.py --out PATH  # write it somewhere else (the app's daily job does this)
  python3 streaks.py --if-due     # rebuild only if a RUN_HOURS slot passed since the last good build
  python3 streaks.py --out site/index.html --results site/results.json  # also publish settled results
  python3 streaks.py --selftest  # check the streak math
"""
import json
import math
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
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
    "NBA": dict(path="basketball/nba", code="NBA", days=1, injuries=True, min_games=5, min_h2h=3, series={
        "KXNBAPTS": ("Points", first("points")),
        "KXNBAREB": ("Rebounds", first("totalRebounds")),
        "KXNBAAST": ("Assists", first("assists")),
        "KXNBA3PT": ("3PTM", first("threePointFieldGoalsMade")),
    }),
    "NHL": dict(path="hockey/nhl", code="NHL", days=1, injuries=True, min_games=5, min_h2h=3, series={
        "KXNHLGOAL": ("Goals", first("goals")),
        "KXNHLAST": ("Assists", first("assists")),
        "KXNHLPTS": ("Points", first("points")),
    }),
    "NFL": dict(path="football/nfl", code="NFL", days=7, injuries=True, min_games=4, min_h2h=2, series={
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
    "Serie A": dict(path="soccer/ita.1", code="SERIEA", days=14, min_games=4, soccer=True, series={}),
    "Bundesliga": dict(path="soccer/ger.1", code="BUNDESLIGA", days=14, min_games=4, soccer=True, series={}),
    "MLS": dict(path="soccer/usa.1", code="MLS", days=14, min_games=4, soccer=True, series={}),
}
# Club and international competitions. A team's form there merges these games with its home league
# (clubs) or every national-team competition (INTL_PATHS). Skipped while Kalshi has no open games for them.
CUPS = {
    "Champions League": ("uefa.champions", "UCL"), "Europa League": ("uefa.europa", "UEL"),
    "Conference League": ("uefa.europa.conf", "UECL"), "UEFA Super Cup": ("uefa.super_cup", "UEFASC"),
    "FA Cup": ("eng.fa", "FACUP"), "Carabao Cup": ("eng.league_cup", "EFLCUP"),
    "Copa del Rey": ("esp.copa_del_rey", "COPADELREY"), "Supercopa": ("esp.super_cup", "ESPSUPERCUP"),
    "Coppa Italia": ("ita.coppa_italia", "COPPAITALIA"), "Supercoppa": ("ita.super_cup", "ITASUPERCUP"),
    "DFB-Pokal": ("ger.dfb_pokal", "DFBPOKAL"), "Coupe de France": ("fra.coupe_de_france", "COUPEDEFRANCE"),
    "Taça de Portugal": ("por.taca.portugal", "TACAPORT"), "Libertadores": ("conmebol.libertadores", "CONMEBOLLIB"),
    "Sudamericana": ("conmebol.sudamericana", "CONMEBOLSUD"), "CONCACAF Champions Cup": ("concacaf.champions", "CONCACAFCCUP"),
    "AFC Champions League": ("afc.champions", "AFCCL"), "Club World Cup": ("fifa.cwc", "CLUBWC"),
    "Intercontinental Cup": ("fifa.intercontinental_cup", "INTERCUP"),
}
INTL = {
    "World Cup": ("fifa.world", "WC"), "Nations League": ("uefa.nations", "UEFANL"),
    "CONCACAF Nations League": ("concacaf.nations.league", "CONCACAFNL"), "AFCON": ("caf.nations", "AFCON"),
    "Asian Cup": ("afc.asian.cup", "AFCAC"), "Int'l Friendlies": ("fifa.friendly", "INTLFRIENDLY"),
}
INTL_PATHS = ("fifa.friendly", "fifa.world", "fifa.worldq.uefa", "fifa.worldq.conmebol", "fifa.worldq.concacaf",
              "fifa.worldq.caf", "fifa.worldq.afc", "uefa.nations", "uefa.euro", "uefa.euroq", "conmebol.america",
              "concacaf.gold", "concacaf.nations.league", "caf.nations", "afc.asian.cup")
for _name, (_slug, _code) in CUPS.items():
    LEAGUES[_name] = dict(path=f"soccer/{_slug}", code=_code, days=14, min_games=4, soccer=True, series={}, cup=True)
for _name, (_slug, _code) in INTL.items():
    LEAGUES[_name] = dict(path=f"soccer/{_slug}", code=_code, days=14, min_games=4, soccer=True, series={}, intl=True)
NFL_TABS = ("QB", "RB", "WR", "TE")
SOCCER_TABS = ("Team Goals", "Match Goals")
RUN_HOURS = (10, 16)  # local (Mac clock) times the page is refreshed; a missed or failed slot is retried
INSIGHT_GAMES = 10  # the Games view summarizes each team's last 10 completed games
H2H_SEASONS = 3  # head-to-head looks at this season and the two before it, playoffs included


def get(url, tries=6):
    req = urllib.request.Request(url, headers={"User-Agent": "streaks/1.0"})
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or i == tries - 1:  # rate limited: back off and retry
                raise
            time.sleep(3 * (i + 1))


def norm(name):
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    name = re.sub(r"[^a-z ]", "", name)
    return " ".join(w for w in name.split() if w not in ("jr", "sr", "ii", "iii", "iv"))


def event_date(event_ticker):
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", event_ticker)
    return datetime(2000 + int(m[1]), MONTHS[m[2]], int(m[3])).date() if m else None


@lru_cache(maxsize=None)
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
                          short=c["team"].get("shortDisplayName", ""), logo=c["team"].get("logo", ""), goalie=goalie(c))
                     for c in e["competitions"][0]["competitors"]]
            if len(teams) == 2:
                games.append(dict(id=e["id"], date=e["date"], teams=teams))
    return games


def goalie(competitor):
    """NHL probable starting goalie from the scoreboard: {name, ok: confirmed by the team}, or None."""
    for p in competitor.get("probables") or []:
        if p.get("name") == "probableStartingGoalie" and p.get("athlete"):
            return dict(name=p["athlete"].get("displayName", ""), ok=(p.get("status") or {}).get("type") == "confirmed")
    return None


def injury_level(i):
    """ESPN injury entry -> (level, label): o = out, d = doubtful, q = may play; None for players listed as active."""
    st = (i.get("status") or "").lower()
    fantasy = (((i.get("details") or {}).get("fantasyStatus") or {}).get("abbreviation") or "").upper()
    if st == "active":
        return None
    if fantasy == "INACTIVE":
        return "o", "Inactive"
    if fantasy == "GTD":
        return "q", "Game-time decision"
    if st in ("day-to-day", "questionable"):
        return "q", "Day-to-day" if st == "day-to-day" else "Questionable"
    if st == "doubtful":
        return "d", "Doubtful"
    if "reserve" in st:
        return "o", "Injured reserve"
    if "suspen" in st:
        return "o", "Suspended"
    return "o", "Out"


def injury_report(path):
    """ESPN's league injury report: {team id: [{id, name, pos, lvl, st, why, ret, date, note}]}, worst first."""
    out = {}
    for t in get(f"{ESPN}/{path}/injuries").get("injuries", []):
        for i in t.get("injuries", []):
            lv = injury_level(i)
            a = i.get("athlete") or {}
            pid = next((m[1] for l in a.get("links", []) if (m := re.search(r"/id/(\d+)", l.get("href", "")))), None)
            if not lv or not pid:
                continue
            d = i.get("details") or {}
            out.setdefault(str(t.get("id")), []).append(dict(
                id=pid, name=a.get("displayName", ""), pos=(a.get("position") or {}).get("abbreviation", ""),
                lvl=lv[0], st=lv[1], why=" ".join(x for x in (d.get("side") if d.get("side") not in (None, "Not Specified") else "",
                                                             d.get("type") or "") if x).lower(),
                ret=(d.get("returnDate") or "")[:10], date=(i.get("date") or "")[:10],
                note=note if len(note := (i.get("shortComment") or "").strip()) >= 20 else ""))
    for v in out.values():
        v.sort(key=lambda x: ("odq".index(x["lvl"]), -int(x["date"].replace("-", "") or 0)))
    return out


NFL_DEFENSE = {"pyd": "passingYards", "ryd": "rushingYards", "rec": "receptions", "ptd": "passingTouchdowns",
               "rtd": "rushingTouchdowns", "pts": "totalPoints"}  # what each opponent allows per game, ESPN-ranked


def defense_ranks(league, cfg, team_ids):
    """{team id: {stat: [per game, rank]}, "_of": teams ranked}: rank 1 allows the least (scores the most for "off").
    NFL uses ESPN's own opponent stats; other leagues rank points or goals for and against from every team's schedule.
    Club cups and international competitions have no league table to rank against, so they get none."""
    if cfg.get("cup") or cfg.get("intl"):
        return {}
    out = {}
    if league == "NFL":
        def one(tid):
            try:
                cats = get(f"{ESPN}/{cfg['path']}/teams/{tid}/statistics").get("results", {}).get("opponent") or []
            except Exception:
                return tid, {}
            stats = {st["name"]: st for c in cats for st in c.get("stats", [])}
            return tid, {k: [round(stats[n].get("perGameValue") or stats[n].get("value") or 0, 1), stats[n].get("rank")] for k, n in NFL_DEFENSE.items()
                         if n in stats and stats[n].get("rank")}
        out = {tid: d for tid, d in ThreadPoolExecutor(8).map(one, sorted(set(team_ids))) if d}
        return dict(out, _of=32) if out else {}
    teams = [t["team"]["id"] for sp in get(f"{ESPN}/{cfg['path']}/teams").get("sports", [])
             for lg in sp.get("leagues", []) for t in lg.get("teams", [])]

    def one(tid):
        try:
            return tid, team_games(cfg["path"], tid)
        except Exception:
            return tid, []
    avg = {}
    for tid, gs in ThreadPoolExecutor(8).map(one, teams):
        if len(gs) >= 3:
            avg[tid] = (sum(g["allowed"] for g in gs) / len(gs), sum(g["scored"] for g in gs) / len(gs))
    if len(avg) < 4:
        return {}
    by_def = sorted(avg, key=lambda t: avg[t][0])
    by_off = sorted(avg, key=lambda t: -avg[t][1])
    for tid in avg:
        out[tid] = dict(pts=[round(avg[tid][0], 1), by_def.index(tid) + 1], off=[round(avg[tid][1], 1), by_off.index(tid) + 1])
    return dict(out, _of=len(avg))


LINEUP_HOURS = (-3, 4)  # soccer starting XIs are fetched for games that kicked off up to 3h ago or start within 4h


def soccer_lineups(path, games, now):
    """{(game id, team id): {f: formation, xi: [[short name, position], ...]}} for games near kickoff; ESPN posts the
    XI about an hour before."""
    near = [g for g in games
            if LINEUP_HOURS[0] <= (datetime.fromisoformat(g["date"].replace("Z", "+00:00")) - now).total_seconds() / 3600 <= LINEUP_HOURS[1]]

    def one(g):
        try:
            return g, get(f"{ESPN}/{path}/summary?event={g['id']}").get("rosters") or []
        except Exception as e:
            print(f"  no lineup for {g['id']}: {e}", file=sys.stderr)
            return g, []
    out = {}
    for g, rosters in ThreadPoolExecutor(8).map(one, near):
        for r in rosters:
            xi = [[(p.get("athlete") or {}).get("shortName", ""), (p.get("position") or {}).get("abbreviation", "")]
                  for p in r.get("roster", []) if p.get("starter")]
            if xi:
                out[(g["id"], str((r.get("team") or {}).get("id")))] = dict(f=r.get("formation", ""), xi=xi)
    return out


def roster_index(path, games):
    """Normalized name -> player info (incl. this window's opponent), for every team playing in the window."""
    opp, start = {}, {}  # team id -> (opponent id, opponent abbreviation); team id -> kickoff
    for g in games:
        a, b = g["teams"]
        opp.setdefault(a["id"], (b["id"], b["abbr"]))
        opp.setdefault(b["id"], (a["id"], a["abbr"]))
        start.setdefault(a["id"], g["date"])
        start.setdefault(b["id"], g["date"])
    index = {}
    for d in ThreadPoolExecutor(8).map(lambda t: get(f"{ESPN}/{path}/teams/{t}/roster"), opp):
        team = d.get("team", {})
        logo = (team.get("logo") or (team.get("logos") or [{}])[0].get("href", ""))
        groups = d.get("athletes", [])
        people = [p for g in groups for p in g.get("items", [])] if groups and "items" in groups[0] else groups
        opp_id, opp_abbr = opp.get(team.get("id"), ("", ""))
        for p in people:
            index[norm(p["displayName"])] = dict(id=p["id"], name=p["displayName"], team=team.get("abbreviation", ""),
                                                t0=start.get(team.get("id")),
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
                o = info.get("opponent", {})
                row = {"_opp": o.get("id"), "_type": st.get("displayName", ""),
                       "_g": [o.get("abbreviation", ""), logo_key(o.get("logo", "")), md(info.get("gameDate", ""))]}
                for n, v in zip(names, e["stats"]):
                    try:
                        row[n.split("-")[0]] = float(v.split("-")[0])  # "made-attempted": "3-7" -> made = 3
                    except ValueError:
                        pass
                games.append((info.get("gameDate", ""), row))
    return [g for _, g in sorted(games, key=lambda x: x[0], reverse=True)]


def logo_key(url):
    """ESPN logo URL -> the short part after /teamlogos/ (the page rebuilds the URL), to keep the page small."""
    return url.split("/teamlogos/", 1)[1] if "/teamlogos/" in url else ""


def md(iso):
    """ISO date, or an ESPN UTC time -> "12/13" for the chart labels: the US Eastern day it was played, since an
    8 pm tip-off is already tomorrow in UTC."""
    if len(iso) > 10:
        iso = local_day(iso)
    return f"{int(iso[5:7])}/{int(iso[8:10])}" if len(iso) >= 10 else ""


def score(competitor):
    sc = competitor.get("score")
    try:
        return int(float(sc["value"] if isinstance(sc, dict) else sc))
    except (TypeError, ValueError, KeyError):
        return None


@lru_cache(maxsize=None)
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
            ot = them[0]["team"]
            out.append((e["date"], dict(scored=s, allowed=a, total=s + a, opp=ot["id"], id=e["id"], date=e["date"],
                                        g=[ot.get("abbreviation", ""), logo_key((ot.get("logos") or [{}])[0].get("href", "") or ot.get("logo", "")),
                                           md(e["date"])])))
    return [g for _, g in sorted(out, key=lambda x: x[0], reverse=True)]


def merged_games(cfg, team_id):
    """Cup or international games plus the team's other competitions, newest first, each game once."""
    paths = [cfg["path"]]
    if cfg.get("intl"):
        paths += [f"soccer/{p}" for p in INTL_PATHS]
    else:
        try:
            home = (get(f"{ESPN}/{cfg['path']}/teams/{team_id}").get("team", {}).get("defaultLeague") or {}).get("slug")
            if home:
                paths.append(f"soccer/{home}")
        except Exception:
            pass
    def one(path):
        try:
            return team_games(path, team_id)
        except Exception:  # national teams 404 in competitions they never play
            return []
    by_id = {g["id"]: g for games in ThreadPoolExecutor(6).map(one, dict.fromkeys(paths)) for g in games}
    return sorted(by_id.values(), key=lambda g: g["date"], reverse=True)


@lru_cache(maxsize=None)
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


def quote(m):
    """YES ask and bid in dollars. An ask of $1.00 only means nobody is selling, so it counts as no price."""
    ask = float(m.get("yes_ask_dollars") or 0)
    return dict(ask=ask if ask < 1 else 0, bid=float(m.get("yes_bid_dollars") or 0))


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


def analysis(values, line, vs=None, labels=None):
    """What the page needs to explain a pick: the last 10 values (newest first), how often the line was hit in
    every game counted, the season average, and (for recent form) the record against today's opponent.
    labels (one [opponent, logo, "m/d"] per value) put who each game was against under the chart."""
    pairs = [(v, lb) for v, lb in zip(values, labels or [None] * len(values)) if v is not None]
    clean = [v for v, _ in pairs]
    a = dict(vals=[int(v) if float(v).is_integer() else round(v, 1) for v in clean[:10]],
             hits=sum(v >= line for v in clean), n=len(clean))
    if clean:
        a["avg"] = round(sum(clean) / len(clean), 1)
    if labels:
        a["g"] = [lb for _, lb in pairs[:10]]
    if vs is not None:
        cv = [v for v in vs if v is not None]
        a["vs"] = [sum(v >= line for v in cv), len(cv)]
    return a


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
    extra = cfg.get("cup") or cfg.get("intl")
    if extra and not kalshi_teams(cfg["code"], today, cfg["days"]):
        return [], []  # nothing to bet on, so skip the ESPN calls
    games = espn_games(cfg["path"], today, cfg["days"])
    if not games:
        return [], []
    rows = player_rows(league, cfg, today, games) if cfg["series"] else []
    teams = [t for g in games for t in g["teams"]]

    def history(t):
        try:
            return t["id"], merged_games(cfg, t["id"]) if extra else team_games(cfg["path"], t["id"])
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

    def team_row(tab, label, g, t, line, n, m, key):
        other = next(x for x in g["teams"] if x["id"] != t["id"])
        past = hist.get(t["id"], [])
        return dict(kind="form", league=league, tab=tab, name=t["name"], team=t["abbr"], opp=other["abbr"],
                    logo=t["logo"], label=label, line=line, streak=n, ticker=m["ticker"], is_team=True,
                    **quote(m), day=local_day(g["date"]), t0=g["date"],
                    an=analysis([x[key] for x in past], line, [x[key] for x in past if x["opp"] == other["id"]],
                                [x.get("g") for x in past]))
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
                rows.append(team_row("Team Goals", "Goals", by_id[gid], t, hit[0], hit[1], by_line[hit[0]], "scored"))
        for gid, by_line in totals.items():
            for t in by_id[gid]["teams"]:
                hit = best_line([x["total"] for x in hist.get(t["id"], [])], by_line, cfg["min_games"])
                if hit:
                    rows.append(team_row("Match Goals", "Match Goals", by_id[gid], t, hit[0], hit[1], by_line[hit[0]], "total"))
    lines = game_lines(league, cfg, today, games, hist, codes, find_game)
    news = {}  # (game id, team id) -> {inj, goalie, xi}
    report = {}
    if cfg.get("injuries"):
        try:
            report = injury_report(cfg["path"])
        except Exception as e:
            print(f"  no injury report: {e}", file=sys.stderr)
    xis = {}
    if cfg.get("soccer"):
        xis = soccer_lineups(cfg["path"], games, datetime.now(timezone.utc))
    try:
        ranks = defense_ranks(league, cfg, [t["id"] for g in games for t in g["teams"]])
    except Exception as e:
        print(f"  no defense ranks: {e}", file=sys.stderr)
        ranks = {}
    for g in games:
        for t in g["teams"]:
            d = ranks.get(t["id"])
            news[(g["id"], t["id"])] = dict(inj=report.get(t["id"], []), goalie=t.get("goalie"), xi=xis.get((g["id"], t["id"])),
                                            d=dict(d, of=ranks["_of"]) if d else None)
    by_pid = {i["id"]: i for v in report.values() for i in v}
    for r in rows:
        i = by_pid.get(r.get("pid"))
        if i:
            r["inj"] = {k: i[k] for k in ("lvl", "st", "why", "ret", "note")}
    for r in rows + lines:  # ESPN event id, so the page can follow the game live
        g = next((g for g in games if g["date"] == r.get("t0") and r.get("team") in {t["abbr"] for t in g["teams"]}), None)
        if g:
            r["eid"] = g["id"]
    print(f"{league}: {len(games)} games, {len(totals)} with a Kalshi total, {len(lines)} game lines for the ladder, "
          f"{sum(len(v) for v in report.values())} on the injury report, {len(xis)} lineups, "
          f"{max(0, len(ranks) - 1)} teams ranked", file=sys.stderr)
    return rows + lines, [dict(insight(league, g, hist, totals.get(g["id"], {}), news), eid=g["id"]) for g in games]


def season_chance(row):
    """The ladder's estimate: hit rate this season with one hit and one miss mixed in, both teams averaged for game totals."""
    f = lambda a: (a["hits"] + 1) / (a["n"] + 2)
    return (f(row["an"]) + f(row["an2"])) / 2 if "an2" in row else f(row["an"])


try:  # what backtest.py measured: the Track record tab and the "lines like this" notes (both hidden without it)
    BACKTEST = json.loads(Path(__file__).with_name("backtest.json").read_text())
except (OSError, ValueError):
    BACKTEST = None
LADDER_MIN_GAMES = 8  # a game line needs this many games of history before the ladder will consider it


def game_lines(league, cfg, today, games, hist, codes, find_game):
    """Winner, spread, game-total and team-total markets with each side's season record against the line, for the
    ladder (kind="game"). Kept only when priced 30-97 cents and both teams have LADDER_MIN_GAMES of history."""
    out = []

    def team_of(m, g):
        code = re.match(r"[A-Z]+", m["ticker"].rsplit("-", 1)[1])
        return g and code and code[0] in codes and match_team(code[0], codes[code[0]], g["teams"])

    def add(g, t, m, tab, desc, label, line, key, total=False):
        ask = float(m.get("yes_ask_dollars") or 0)
        other = next(x for x in g["teams"] if x["id"] != t["id"])
        mine, theirs = hist.get(t["id"], []), hist.get(other["id"], [])
        if not 0.3 <= ask <= 0.97 or min(len(mine), len(theirs) if total else len(mine)) < LADDER_MIN_GAMES:
            return
        vals = [key(x) for x in mine]
        row = dict(kind="game", league=league, tab=tab, name=t["name"], team=t["abbr"], opp=other["abbr"], logo=t["logo"],
                   label=label, line=line, streak=streak(vals, line), ticker=m["ticker"], **quote(m), is_team=True,
                   day=local_day(g["date"]), t0=g["date"], desc=desc, an=analysis(vals, line, [key(x) for x in mine if x["opp"] == other["id"]],
                                                                         [x.get("g") for x in mine]))
        if total:
            row["an2"] = dict(analysis([key(x) for x in theirs], line, labels=[x.get("g") for x in theirs]), team=other["abbr"])
        if season_chance(row) >= 0.6 and season_chance(row) > ask:  # the page's ladder only picks these
            out.append(row)
    unit = "goals" if cfg.get("soccer") or league == "NHL" else "points"
    for m in markets(f"KX{cfg['code']}GAME", today, cfg["days"]):
        if m["ticker"].endswith("-TIE"):
            continue
        g = find_game(m["event_ticker"])
        t = team_of(m, g)
        if t:
            add(g, t, m, "Winner", f"{t['name']} to win", "win margin", 1, lambda x: x["scored"] - x["allowed"])
    for m in markets(f"KX{cfg['code']}SPREAD", today, cfg["days"]):
        g = find_game(m["event_ticker"])
        t = team_of(m, g)
        if t:
            need = over_line(m)
            add(g, t, m, "Spread", f"{t['name']} to win by {need}+ {unit}", "win margin", need,
                lambda x: x["scored"] - x["allowed"])
    for m in markets(f"KX{cfg['code']}TOTAL", today, cfg["days"]):
        g = find_game(m["event_ticker"])
        if g:
            need = over_line(m)
            a, b = g["teams"]
            add(g, a, m, "Game total", f"{a['abbr']} vs {b['abbr']}: {need}+ total {unit}", f"total {unit}", need,
                lambda x: x["total"], total=True)
    if not cfg.get("soccer"):  # soccer team totals are already streak rows
        for m in markets(f"KX{cfg['code']}TEAMTOTAL", today, cfg["days"]):
            g = find_game(m["event_ticker"])
            t = team_of(m, g)
            if t:
                need = over_line(m)
                add(g, t, m, "Team total", f"{t['name']} {need}+ {unit}", unit, need, lambda x: x["scored"])
    return out


def local_day(iso):
    """ESPN UTC time -> US Eastern date string, the calendar Kalshi tickers use."""
    return str(datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York")).date())


def spread(values):
    return dict(avg=round(sum(values) / len(values), 1), min=min(values), max=max(values)) if values else None


def insight(league, g, hist, by_line, news=None):
    """Last-10 scoring ranges for both teams, next to Kalshi's main game total (the line priced nearest 50¢)."""
    main = min(by_line.items(), key=lambda kv: abs(float(kv[1].get("yes_ask_dollars") or 0) - 0.5)) if by_line else None
    sides = []
    for t in g["teams"]:
        last = hist.get(t["id"], [])[:INSIGHT_GAMES]
        extra = {k: v for k, v in ((news or {}).get((g["id"], t["id"])) or {}).items() if v}
        sides.append(dict(abbr=t["abbr"], name=t["name"], logo=t["logo"], n=len(last), **extra,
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
                values = [stat(g) for g in played]
                hit = best_line(values, by_line, min_games)
                if not hit:
                    continue
                line, n = hit
                m = by_line[line]
                rows.append(dict(kind=kind, league=league, tab=tab, name=p["name"], pid=p["id"], team=p["team"], opp=p["opp"],
                                 logo=p["logo"], label=label, line=line, streak=n, ticker=m["ticker"],
                                 **quote(m), day=str(event_date(m["event_ticker"])), t0=p.get("t0"),
                                 an=analysis(values, line, [stat(g) for g in h2h] if kind == "form" else None,
                                             [g.get("_g") for g in played] if kind == "form" else None)))
    return rows


def render(rows, games, today, built, sample=False):
    sub = {lg: list(NFL_TABS if lg == "NFL" else SOCCER_TABS if c.get("soccer") else (v[0] for v in c["series"].values()))
           for lg, c in LEAGUES.items()}
    data = json.dumps(dict(rows=rows, games=games, sub=sub, leagues=list(LEAGUES), paths={lg: c["path"] for lg, c in LEAGUES.items()},
                           today=today.strftime("%A, %B %-d"), iso=today.strftime("%Y-%m-%d"), built=built, sample=sample, bt=BACKTEST))
    return TEMPLATE.replace("__DATA__", data.replace("</", "<\\/"))


TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>100% Streaks</title>
<meta name="description" content="Kalshi player-prop and goal lines that a player or team has hit in every recent game.">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Big+Shoulders+Display:wght@700;800&family=Libre+Franklin:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
:root{--paper:#f1f3f4;--row:#fff;--ink:#1a2b3c;--mut:#5e6b78;--faint:#8a95a0;--rule:#d7dce0;--red:#d0202e;
  --disp:"Big Shoulders Display","Arial Narrow",sans-serif;--body:"Libre Franklin",-apple-system,"Segoe UI",sans-serif}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--paper);color:var(--ink);font:15px/1.45 var(--body)}
button,input,select{font:inherit;color:inherit}
:focus-visible{outline:2px solid var(--ink);outline-offset:2px}
.num{font-variant-numeric:tabular-nums}
.wrap{max-width:900px;margin:0 auto;padding:28px 18px 56px}
.sample{border-left:4px solid var(--red);background:#fff;padding:10px 14px;font-size:13.5px;margin-bottom:20px}
.sample b{color:var(--red)}

h1{font:800 clamp(52px,11vw,96px)/.86 var(--disp);margin:0;letter-spacing:-.01em;padding-bottom:.08em}
.kick{max-width:56ch;margin:12px 0 0;color:var(--ink);font-size:15.5px}
.stamp{color:var(--mut);font-size:13px;margin-top:4px}

/* Filters */
.bar{position:sticky;top:0;z-index:5;background:var(--paper);margin:22px -18px 0;padding:0 18px 12px;border-bottom:1px solid var(--rule)}
.views{display:flex;gap:22px;border-bottom:1px solid var(--rule);overflow-x:auto;scrollbar-width:none}
.views button{border:0;background:none;padding:14px 0 10px;font-weight:600;font-size:15px;color:var(--mut);cursor:pointer;white-space:nowrap;border-bottom:3px solid transparent;margin-bottom:-1px}
.views button[aria-pressed=true]{color:var(--ink);border-color:var(--ink)}
.views button:hover{color:var(--ink)}
.chips{display:flex;gap:4px;overflow-x:auto;scrollbar-width:none;margin-top:10px}
.chips::-webkit-scrollbar,.views::-webkit-scrollbar{display:none}
.chips:empty{display:none}
.chips button{flex:none;border:0;background:none;border-radius:4px;padding:5px 10px;font-size:14px;font-weight:600;cursor:pointer;white-space:nowrap}
.chips button span{color:var(--faint);font-weight:500;margin-left:5px}
.chips button:hover{background:#e3e7ea}
.chips button[aria-pressed=true]{background:var(--ink);color:#fff}
.chips button[aria-pressed=true] span{color:#b7c1cb}
.chips.sub{margin-top:4px}.chips.sub button{font-size:13px;font-weight:500;padding:4px 9px}
.tools{display:flex;gap:8px;margin-top:10px}
.tools input,.tools select{background:#fff;border:1px solid var(--rule);border-radius:4px;padding:8px 10px;font-size:14px;min-width:0}
.tools input{flex:1}.tools input::placeholder{color:var(--faint)}

/* Quick parlay */
.qp{margin-top:16px}
.qp h2{font:600 15px/1.3 var(--body);margin:0 0 2px}
.qp .hint{color:var(--mut);font-size:13px;margin:0 0 8px}
.sug{display:grid;grid-template-columns:64px minmax(0,1fr) auto auto;gap:4px 16px;align-items:center;background:#fff;padding:10px 14px 10px 12px;margin-bottom:3px}
.qp .sug:first-of-type{border-radius:6px 6px 0 0}.qp .sug:last-of-type{border-radius:0 0 6px 6px}
.sug .x{font:800 32px/1 var(--disp);text-align:center}
.sug .lg{font-size:14px;min-width:0}
.sug .lg span{white-space:nowrap}
@media(max-width:420px){.sug .lg span{white-space:normal}}
.sug .lg small{display:block;color:var(--mut);font-size:12.5px;margin-top:2px}
.sug .pr{text-align:right;white-space:nowrap}.sug .pr b{display:block;font-size:16px}.sug .pr small{color:var(--mut);font-size:12px}
.sug.none .lg{color:var(--mut)}
.aim{display:inline-flex;align-items:center;gap:5px;color:var(--ink);white-space:nowrap}
.count{flex-wrap:wrap;align-items:center}
.aim input{width:64px;background:#fff;border:1px solid var(--rule);border-radius:4px;padding:4px 7px;font-size:14px}
.longs{display:grid;gap:12px}
.long{background:#fff;border-radius:6px;padding:14px 16px 12px}
.lh{display:flex;align-items:center;gap:16px}
.lh .x{font:800 46px/1 var(--disp);min-width:96px}
.lh .pr{margin-left:auto;text-align:right}.lh .pr b{display:block;font-size:18px}.lh .pr small{color:var(--mut);font-size:12.5px}
.long.none .lh p{margin:0;color:var(--mut)}
.ll{list-style:none;margin:10px 0 0;padding:0}
.ll li{display:grid;grid-template-columns:36px minmax(0,1fr) auto;gap:12px;align-items:center;padding:8px 0;border-top:1px solid #eceff1}
.ll .sn{font:800 24px/1 var(--disp);text-align:center;color:var(--red)}
.ll .who{font-size:15px}.ll .sub{font-size:13px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ll .c{font-weight:700}
.lf{margin:8px 0 0;color:var(--mut);font-size:13px}
.rungs{list-style:none;margin:0;padding:0 0 2px;display:flex;gap:4px;overflow-x:auto;scrollbar-width:thin}
.rung{flex:1 0 72px}
.rung{background:#fff;border-radius:4px;padding:9px 2px 8px;text-align:center}
.rung b{display:block;font:800 24px/1 var(--disp)}
.rung small{display:block;font-size:11.5px;color:var(--mut);margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.rung.won{background:var(--ink);color:#fff}.rung.won small{color:#b7c1cb}
.rung.lost{background:var(--red);color:#fff}.rung.lost small{color:#fde0e3}
.rung.cur{box-shadow:inset 0 0 0 2px var(--ink)}
.lad{display:block;background:#fff;border-radius:6px;padding:14px 16px;margin-top:12px}
.lad h3{font:600 16px/1.35 var(--body);margin:0 0 6px}
.why{margin-top:14px;border-top:1px solid var(--rule);padding-top:12px}
.why h4,.deeps h4{font:600 15px var(--body);margin:0 0 4px}
.why ul{margin:0;padding-left:18px;font-size:14px}.why li{margin:5px 0;max-width:72ch}
.deeps{list-style:none;margin:12px 0 0;padding:0;display:grid;grid-template-columns:minmax(0,1fr);gap:10px}
.deep{border:1px solid var(--rule);border-radius:6px;padding:12px 14px}
.dh{display:flex;gap:12px;align-items:flex-start;justify-content:space-between}
.dh .who{font-size:15.5px}.dh .sub{font-size:13px;color:var(--mut)}
.dh .c{font-weight:700;color:var(--ink);text-decoration:none;white-space:nowrap}.dh .c:hover{text-decoration:underline}
.chart{position:relative;height:84px;display:flex;align-items:flex-end;gap:4px;margin:16px 24px 2px 0;border-bottom:1px solid var(--rule)}
.chart>span{flex:1;position:relative;height:100%;min-width:0}
.chart .cb{position:absolute;left:0;right:0;border-radius:2px;background:#c9d3dc}
.chart .cb.ok{background:var(--ink)}.chart .cb.no{background:#e9a1a8}
.chart i{position:absolute;left:0;right:0;text-align:center;font-style:normal;font-size:10.5px;color:var(--mut);line-height:14px;margin-bottom:1px}
.chart s{position:absolute;left:0;right:0;border-top:1px solid var(--faint)}
.chart-who{font-size:12.5px;color:var(--mut);margin-top:12px}
/* Ladder leg cards: a dark game-log card and the opponent's defense ranks */
.lt{flex-wrap:wrap;row-gap:4px}.lt b{font:700 20px/1.15 var(--display,inherit);letter-spacing:.01em}
.lt span{font-size:13px;font-weight:700;color:#1e9e4a;background:#e7f6ec;border-radius:3px;padding:1px 6px}.lt span.bad{color:var(--red);background:#fdf0f1}
.gc{background:#111418;color:#e8edf2;border-radius:12px;padding:12px 12px 8px;margin-top:10px}
.gch{display:flex;align-items:center;gap:8px 14px;flex-wrap:wrap;font-size:14px}.gch b{font-weight:700;margin-right:auto;display:flex;align-items:center;gap:7px;min-width:0}
.gch span{font-size:11px;letter-spacing:.06em;color:#8b95a1;white-space:nowrap}.gch em{font-style:normal;font-size:15px;font-weight:700;color:#38c76a;margin-right:3px}.gch em.bad{color:#ff5a5f}
.gcb{position:relative;height:150px;margin:14px 0 0 40px;display:flex;align-items:stretch;gap:4px}
.gcb .col{flex:1;position:relative;min-width:0}
.gcb .gbar{position:absolute;left:0;right:0;border-radius:5px;background:#2fbf5b}.gcb .gbar.no{background:#e5484d}
.gcb .gbar i{position:absolute;left:0;right:0;bottom:3px;text-align:center;font-style:normal;font-size:10.5px;font-weight:700;color:#fff}
.gcb .gbar.neg i{bottom:auto;top:3px}
.gcb .gq{position:absolute;left:2px;right:2px;bottom:0;height:38%;border:2px dashed #8b95a1;border-radius:6px;display:grid;place-items:center;color:#c8d0d8;font-weight:700}
.gcb .gln{position:absolute;left:-40px;right:0;border-top:2px dashed #f5c518;height:0;z-index:2;pointer-events:none}
.gcb .gln em{position:absolute;left:0;top:-11px;background:#f5c518;color:#111;font-style:normal;font-weight:800;font-size:11px;border-radius:5px;padding:2px 5px}
.gcb .gzero{position:absolute;left:0;right:0;border-top:1px solid #39424c}
.gcf{display:flex;gap:4px;margin:6px 0 0 40px}.gcf span{flex:1;min-width:0;text-align:center;font-size:9.5px;color:#8b95a1;line-height:1.25;overflow:hidden}
.gcf img{width:16px;height:16px;object-fit:contain;display:block;margin:0 auto 1px}.gcf b{display:block;font-weight:600;color:#c8d0d8;font-size:9.5px}
.dc{background:#111418;color:#e8edf2;border-radius:12px;margin-top:8px;overflow:hidden;font-size:13.5px}
.dc .nx{padding:10px 12px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;background:linear-gradient(90deg,#1a1f25,#2a1518)}
.dc .nx img{width:18px;height:18px;object-fit:contain}
.dc table{width:100%;border-collapse:collapse;margin:4px 0 6px}.dc th{font-weight:500;color:#8b95a1;font-size:12px;text-align:right;padding:6px 10px}
.dc th:first-child,.dc td:first-child{text-align:left}.dc td{padding:5px 10px;text-align:right;font-weight:600;white-space:nowrap}
.dc td small{display:block;font-weight:400;font-size:10.5px;color:#8b95a1}.dc .hl{background:#1c232b}
.dc .r1{color:#ff5a5f}.dc .r2{color:#f5a524}.dc .r3{color:#38c76a}
.dc .key{padding:0 12px 9px;font-size:11.5px;color:#8b95a1}.dtw{overflow-x:auto}
@media(max-width:420px){.gcb{margin-left:34px;height:130px}.gcf{margin-left:34px}.gcb .gln{left:-34px}.gcb .gbar i,.gcf span{font-size:9px}.gcf{gap:2px}.gcf span{font-size:8px;letter-spacing:-.02em;white-space:nowrap}.dc th,.dc td{padding:5px 6px}}
.chart b{position:absolute;left:0;right:0;border-top:2px dashed var(--red);height:0}
.chart b em{position:absolute;right:-24px;top:-9px;font-style:normal;font-size:11px;font-weight:700;color:var(--red);background:#fff;padding:0 3px}
.chart-cap{margin-right:24px;display:flex;justify-content:space-between;font-size:11px;color:var(--faint)}
.facts{display:grid;grid-template-columns:max-content 1fr;gap:4px 14px;margin:10px 0 0;font-size:14px}
.facts dt{color:var(--mut)}.facts dd{margin:0;min-width:0;overflow-wrap:anywhere}
.flags{margin:10px 0 0;padding:8px 10px 8px 26px;background:#fdf0f1;border-left:3px solid var(--red);font-size:13px}.flags li{margin:3px 0}
.mini{margin-top:4px;font-size:13px}.mini summary{cursor:pointer;color:var(--mut);text-decoration:underline;text-underline-offset:3px;width:max-content}
.lv:empty,.prop span.lv:empty{display:none}.lv,.prop span.lv{display:inline-flex;width:max-content;max-width:100%;overflow:hidden;text-overflow:ellipsis;align-items:center;gap:5px;font-size:12px;font-weight:600;padding:1px 7px;border-radius:9px;background:#e9edf0;color:var(--ink);white-space:nowrap;font-variant-numeric:tabular-nums;vertical-align:1px}
.lv.in::before{content:"";width:6px;height:6px;border-radius:50%;background:var(--red);animation:lvp 1.4s infinite}@keyframes lvp{50%{opacity:.25}}
.lv,.prop span.lv{font-size:12px;font-weight:600;color:var(--ink)}.lv.hit,.prop span.lv.hit{background:#dcf3e3;color:#11703a}.lv.miss,.prop span.lv.miss{background:#fbe1e3;color:#a3121e}
@media(prefers-reduced-motion:reduce){.lv.in::before{animation:none}}
.newbar{position:fixed;left:50%;transform:translateX(-50%);top:10px;z-index:60;background:var(--ink);color:#fff;padding:8px 10px 8px 14px;font-size:14px;display:flex;gap:12px;align-items:center;box-shadow:0 4px 18px rgba(0,0,0,.25);max-width:calc(100vw - 20px)}
.newbar button{background:#fff;color:var(--ink);border:0;padding:5px 12px;font-weight:600;cursor:pointer}
.who.wy{background:none;border:0;padding:0;max-width:100%;cursor:pointer;text-align:left}.wy .chev{width:12px;height:12px;flex:none;color:var(--faint);transition:rotate .18s}.wy:hover .chev{color:var(--ink)}.wy[aria-expanded=true] .chev{rotate:180deg}
.rowwhy{margin:-3px 0 3px;background:var(--row);padding:0 14px 14px}.rowwhy .dh{display:none}.rowwhy .deep{border:0;border-top:1px solid var(--rule);border-radius:0;padding:12px 0 0}
.vd{border-left:4px solid var(--faint);background:#f6f7f8;padding:10px 14px;margin:0 0 12px}.vd.high{border-color:var(--red)}.vd.wait{border-color:#c98a00}
.vh{display:block;font:800 24px/1.1 var(--disp)}.vd p{margin:6px 0 0;font-size:14.5px;max-width:66ch}
.trk{display:grid;grid-template-columns:minmax(0,1fr);gap:12px}.trk section{min-width:0;background:var(--row);padding:16px 18px}.trk h2{font:800 26px/1.05 var(--disp);margin:0 0 10px}.trk p{max-width:66ch;margin:10px 0 0}.trk ul{margin:0;padding-left:18px;max-width:66ch}.trk li{margin:5px 0}
.t3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}.t3 b{display:block;font:800 clamp(30px,8.4vw,52px)/1 var(--disp)}.t3 span{color:var(--mut);font-size:13px}
.tb{display:grid;grid-template-columns:150px 1fr 48px;gap:10px;align-items:center;margin:6px 0;font-size:14px}.tb i{display:block;height:16px;background:#eceff1}.tb i b{display:block;height:100%;background:var(--faint)}.tb.b i b{background:var(--ink)}.tb.c i b{background:var(--red)}.tb em{font-style:normal;font-weight:700;text-align:right}
.tw{overflow-x:auto;margin-top:12px}.trk table{border-collapse:collapse;width:100%;font-size:14px}.trk th,.trk td{padding:7px 8px 7px 0;text-align:right;border-bottom:1px solid var(--rule);font-weight:400;white-space:nowrap}.trk thead th{color:var(--mut);font-size:12.5px;white-space:normal;vertical-align:bottom}.trk tr>:first-child{text-align:left;font-weight:600}.trk td small{display:block;color:var(--mut);font-size:11.5px}.trk td.up b{color:#11703a}.trk td.dn b{color:#a3121e}
.defn p{margin:6px 0 2px;color:var(--ink);max-width:64ch;line-height:1.45}.rec{color:var(--ink);font-weight:700}
.mini ul{margin:6px 0 0;padding-left:16px;color:var(--ink)}.mini li{margin:3px 0}
.why1{white-space:normal!important;color:var(--faint)!important}
.lad p{margin:6px 0}
.lad summary{cursor:pointer;font-weight:600}
.inj{flex:none;font-size:11px;font-weight:700;letter-spacing:.03em;text-transform:uppercase;padding:1px 5px;border-radius:3px;line-height:1.5;white-space:nowrap}
.inj.o{background:var(--red);color:#fff}.inj.d{background:#fdf0f1;color:var(--red);box-shadow:inset 0 0 0 1px var(--red)}.inj.q{background:#eceff1;color:var(--ink);box-shadow:inset 0 0 0 1px var(--faint)}
.prop span.inj{display:inline-block;font-weight:700;vertical-align:2px;margin:0 2px;color:inherit;font-size:11px}.prop span.inj.o{color:#fff}.prop span.inj.d{color:var(--red)}.prop span.inj.q{color:var(--ink)}
.news{margin-top:10px;border-top:1px solid #eceff1;padding-top:8px;font-size:13.5px}
.news summary{cursor:pointer;font-weight:600;color:var(--ink)}.news summary small{font-weight:400;color:var(--mut);margin-left:6px}
.nw{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:4px 24px;margin-top:8px}
.nw h5{margin:6px 0 4px;font:700 13px/1.2 var(--body,inherit);text-transform:uppercase;letter-spacing:.06em;color:var(--mut)}
.nw ul{list-style:none;margin:0;padding:0}.nw li{padding:3px 0;display:flex;gap:6px;align-items:baseline;flex-wrap:wrap;overflow-wrap:anywhere}
.nw li small{color:var(--mut)}.nw .nt{flex-basis:100%;color:var(--mut);font-size:12.5px;margin-left:0}
.nw .xi{color:var(--ink);line-height:1.5}.nw p{margin:2px 0 6px;color:var(--mut)}
@media(max-width:600px){.nw{grid-template-columns:minmax(0,1fr)}}
.legstat{list-style:none;margin:10px 0 0;padding:0;font-size:14px}.legstat li{display:flex;gap:10px;align-items:baseline;padding:4px 0}
.ls{flex:none;width:68px;text-align:center;border-radius:3px;font-size:12px;font-weight:700;padding:2px 0;background:#eceff1;color:var(--mut)}
.ls.yes{background:var(--ink);color:#fff}.ls.no{background:var(--red);color:#fff}.ls.void{background:#fdf0f1;color:var(--red)}
.hist{margin:8px 0 0;padding-left:0;list-style:none;font-size:14px}.hist li{padding:4px 0}
.ll a.c{color:var(--ink);text-decoration:none}.ll a.c:hover{text-decoration:underline}
.btn{background:#fff;border:1px solid var(--rule);border-radius:4px;padding:6px 11px;font-size:13.5px;font-weight:600;cursor:pointer;text-decoration:none;display:inline-block;color:var(--ink)}
.btn:hover{border-color:var(--ink)}
.btn.go{background:var(--ink);color:#fff;border-color:var(--ink)}
.btn.quiet{border-color:transparent;background:none;color:var(--mut);font-weight:500;text-decoration:underline;text-underline-offset:3px}

/* Parlay slip */
body.has-slip .wrap{padding-bottom:110px}
.slip{position:fixed;z-index:10;left:50%;bottom:0;transform:translateX(-50%);width:min(864px,100%);background:#fff;border-radius:8px 8px 0 0;box-shadow:0 -6px 28px rgba(26,43,60,.22)}
.slip-bar{all:unset;box-sizing:border-box;cursor:pointer;width:100%;display:flex;align-items:baseline;flex-wrap:wrap;gap:2px 14px;padding:13px 16px;background:var(--ink);color:#fff;border-radius:8px 8px 0 0}
.slip-bar:focus-visible{outline:2px solid var(--red);outline-offset:-4px}
.slip-bar .t{font:800 22px/1 var(--disp)}
.slip-bar .p{font-weight:700}
.slip-bar .more{margin-left:auto;font-size:13.5px;text-decoration:underline;text-underline-offset:3px;color:#c9d3dc}
.slip-body{max-height:min(62vh,560px);overflow-y:auto;padding:4px 16px 16px}
.legs{list-style:none;margin:0;padding:0}
.leg{display:grid;grid-template-columns:minmax(0,1fr) auto 34px;gap:12px;align-items:center;padding:10px 0;border-bottom:1px solid #eceff1}
.leg .who{font-size:15px}.leg .sub{font-size:13px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.leg .c{font-weight:700;text-align:right;white-space:nowrap}
.leg button{width:34px;height:34px;border:0;background:none;border-radius:4px;cursor:pointer;color:var(--mut);font-size:20px;line-height:1}
.leg button:hover{background:#e9edf0;color:var(--red)}
.sum{display:grid;grid-template-columns:1fr auto;gap:4px 12px;margin:14px 0 4px;font-size:14.5px}
.sum b{text-align:right}.sum .big{font:800 28px/1 var(--disp)}
.stake{display:inline-flex;align-items:center;gap:4px}
.stake input{width:76px;background:#fff;border:1px solid var(--rule);border-radius:4px;padding:5px 8px;font-size:14px}
.warn{background:#fdf0f1;border-left:3px solid var(--red);padding:8px 10px;font-size:13px;margin-top:12px}
.slip-acts{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px;align-items:center}
.row.on{box-shadow:inset 4px 0 0 var(--ink)}
.acts .add{width:auto;padding:0 10px;gap:5px;display:inline-flex;align-items:center;border:1px solid var(--rule);color:var(--ink);font-weight:600;font-size:13.5px;margin-right:4px}
.acts .add:hover{border-color:var(--ink);background:none}
.acts .add[aria-pressed=true]{background:var(--ink);border-color:var(--ink);color:#fff}
.acts .add:disabled{opacity:.35;cursor:not-allowed}
.note{color:var(--mut);font-size:12.5px;margin-top:10px;max-width:70ch}

.count{color:var(--mut);font-size:13px;margin:18px 0 8px;display:flex;justify-content:space-between;gap:10px}
.list{display:grid;gap:3px}

/* Streak rows */
.row{display:grid;grid-template-columns:64px minmax(0,1fr) 168px 88px auto;align-items:center;gap:16px;background:var(--row);padding:10px 14px 10px 12px}
.list>.row:first-child{border-radius:6px 6px 0 0}.list>.row:last-child{border-radius:0 0 6px 6px}
.n{text-align:center;line-height:1}
.n b{display:block;font:800 44px/.9 var(--disp)}
.n small{display:block;font-size:11px;color:var(--mut);margin-top:3px;white-space:nowrap}
.who{display:flex;align-items:center;gap:7px;font-weight:700;font-size:16px;min-width:0}
.who span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.logo{flex:none;width:22px;height:22px;object-fit:contain}
.abbr{flex:none;display:inline-grid;place-items:center;height:20px;padding:0 4px;border:1px solid var(--rule);border-radius:3px;font-size:10px;font-weight:700;color:var(--mut)}
.prop{font-weight:600;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.prop span{color:var(--mut);font-weight:400}
.marks{display:flex;align-items:center;gap:4px;color:var(--red)}
.marks svg{display:block;overflow:visible}
.marks em{font-style:normal;font-weight:700;font-size:13px}
.price{text-align:right}
.price b{display:block;font-weight:700;font-size:17px;white-space:nowrap}
.price small{color:var(--mut);font-size:12px;white-space:nowrap}
.price.none b{font-size:13px;font-weight:500;color:var(--faint)}
.acts{display:flex;gap:2px}
.acts a,.acts button{display:grid;place-items:center;width:34px;height:34px;border-radius:4px;background:none;border:0;color:var(--mut);text-decoration:none;cursor:pointer}
.acts a:hover,.acts button:hover{background:#e9edf0;color:var(--ink)}
.acts svg{width:17px;height:17px}
.acts button.ok{color:var(--ink);font-weight:700}

.empty{color:var(--mut);padding:40px 16px;text-align:center;background:#fff;border-radius:6px}

/* Games */
.games{display:grid;gap:14px}
.game{background:#fff;border-radius:6px;padding:14px 16px 12px}
.gh{display:flex;justify-content:space-between;align-items:flex-start;gap:6px 16px;flex-wrap:wrap}
.match{font:800 30px/1 var(--disp);display:flex;align-items:center;gap:8px}
.match .vs{font:500 14px var(--body);color:var(--faint)}
.match .logo{width:26px;height:26px}.match .abbr{display:none}
.when{color:var(--mut);font-size:13px;margin-top:5px}
.k{text-align:right;font-size:14px}
.k b{color:var(--red)}
.k div+div{color:var(--mut);font-size:13px;margin-top:2px}
.side{display:grid;grid-template-columns:minmax(130px,190px) minmax(0,1fr) 64px;gap:4px 16px;align-items:center;padding:10px 0 4px}
.side+.side{border-top:1px solid #eceff1}
.side:first-of-type{margin-top:10px}
.nm{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sa{font-size:12.5px;color:var(--mut)}
.range{position:relative;height:30px}
.range .track{position:absolute;left:0;right:0;top:12px;height:1px;background:var(--rule)}
.range .span{position:absolute;top:8px;height:9px;background:#c9d3dc;border-radius:1px}
.range .avg{position:absolute;top:4px;width:2px;height:17px;background:var(--ink);margin-left:-1px}
.range .ln{position:absolute;top:0;height:22px;width:2px;background:var(--red);margin-left:-1px}
.range .lo,.range .hi{position:absolute;top:19px;font-size:10.5px;color:var(--mut);transform:translateX(-50%)}
.over{text-align:right;white-space:nowrap}.over b{font:800 22px var(--disp)}
.legend{display:flex;gap:16px;flex-wrap:wrap;color:var(--mut);font-size:12px;margin-top:8px}
.legend i{display:inline-block;vertical-align:-1px;margin-right:6px}
.legend .s{width:18px;height:9px;background:#c9d3dc}.legend .a{width:2px;height:12px;background:var(--ink)}.legend .l{width:2px;height:12px;background:var(--red)}

.foot{color:var(--mut);font-size:13px;margin-top:28px}
.tourlink{all:unset;cursor:pointer;margin-top:10px;display:inline-block;font-size:13.5px;font-weight:600;color:var(--ink);text-decoration:underline;text-underline-offset:3px}
.tourlink:focus-visible{outline:2px solid var(--ink);outline-offset:2px}
.tour{position:fixed;inset:0;z-index:50}
.tour .spot{position:fixed;border-radius:6px;box-shadow:0 0 0 200vmax rgba(26,43,60,.62);pointer-events:none}
.tour .spot.none{left:50%;top:40%;width:0;height:0}
.tcard{position:fixed;width:min(380px,calc(100vw - 24px));background:#fff;border-radius:8px;padding:16px 18px 14px;box-shadow:0 12px 40px rgba(26,43,60,.35)}
.tcard:focus{outline:none}
.tstep{margin:0;color:var(--mut);font-size:12.5px}
.tcard h2{font:800 30px/1 var(--disp);margin:6px 0 8px}
.tcard p#tourB{margin:0;font-size:14.5px;line-height:1.5}
.tacts{display:flex;justify-content:space-between;align-items:center;margin-top:14px;gap:8px}
.tacts .quiet{padding-left:0}
@media (prefers-reduced-motion:no-preference){.tour .spot{transition:left .25s,top .25s,width .25s,height .25s}}
@media (max-width:640px){.tcard{left:12px!important;right:12px;bottom:12px;top:auto!important;width:auto}}
.foot summary{cursor:pointer;color:var(--ink);font-weight:600}
.foot p{margin:10px 0 0;max-width:72ch}
@media (prefers-reduced-motion:no-preference){button{transition:background-color .12s,color .12s}}

@media (max-width:640px){
  .row{grid-template-columns:48px minmax(0,1fr) auto;grid-template-areas:"n main price" "n marks acts";gap:6px 12px;padding:10px 10px 8px 8px}
  .n{grid-area:n;align-self:start;padding-top:2px}.n b{font-size:36px}
  .main{grid-area:main;min-width:0}.price{grid-area:price;align-self:start}.marks{grid-area:marks}.acts{grid-area:acts;margin-right:-6px}
  .who{font-size:15px}
  .acts .cp{display:none}
  .rung{flex-basis:62px}
  .facts{grid-template-columns:minmax(0,1fr)}.facts dt{margin-top:6px}
  .lad,.deep{padding:12px}.chart{gap:2px}.chart i{font-size:9.5px}
  .views{gap:16px}.views button{font-size:14.5px}
  .lh .x{font-size:36px;min-width:0}.lh{flex-wrap:wrap;gap:8px 14px}.lh .btn{order:3;width:100%}
  .long.none .lh p{flex-basis:100%}
  .sug{grid-template-columns:44px minmax(0,1fr) auto;grid-template-areas:"x lg pr" "x lg go";padding:10px}
  .sug .x{grid-area:x;font-size:26px;align-self:start}.sug .lg{grid-area:lg}.sug .pr{grid-area:pr}.sug .btn{grid-area:go;justify-self:end}
  .slip-bar .t{font-size:19px}
  .prop{white-space:normal}.prop span{display:block;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .side{grid-template-columns:minmax(0,1fr) auto;grid-template-areas:"nm over" "rg rg"}
  .side>div:first-child{grid-area:nm;min-width:0}.side .range{grid-area:rg}.side .over{grid-area:over}
  .k{text-align:left}
}
</style></head><body><div class="wrap">
<div class="sample" id="sample" hidden><b>Sample data.</b> These players, teams and prices are made up to test the layout.</div>
<header>
  <h1 id="title">Streaks</h1>
  <p class="kick" id="kick"></p>
  <div class="stamp" id="stamp"></div>
  <button type="button" class="tourlink" id="tourgo">New here? Take the 1-minute tour</button>
</header>
<div class="bar">
  <div class="views" id="kind" role="group" aria-label="View"></div>
  <div class="chips" id="tabs" role="group" aria-label="League"></div>
  <div class="chips sub" id="sub" role="group" aria-label="Stat"></div>
  <div class="tools">
    <input type="search" id="q" placeholder="Search player or team" aria-label="Search player or team" autocomplete="off">
    <select id="sort" aria-label="Sort by">
      <option value="streak">Longest streak</option><option value="line">Highest line</option>
      <option value="cheap">Cheapest YES</option><option value="dear">Priciest YES</option>
    </select>
  </div>
</div>
<div class="qp" id="qp"></div>
<div class="count" id="count"></div>
<div class="list" id="list"></div>
<details class="foot"><summary>How this page works</summary><p id="foot"></p></details>
</div>
<aside class="slip" id="slip" aria-label="Parlay slip" hidden></aside>
<div class="tour" id="tour" hidden role="dialog" aria-modal="true" aria-labelledby="tourT" aria-describedby="tourB">
  <div class="spot" id="spot"></div>
  <div class="tcard" id="tcard" tabindex="-1"><p class="tstep num" id="tstep"></p><h2 id="tourT"></h2><p id="tourB"></p>
    <div class="tacts"><button type="button" class="btn quiet" id="tskip">Skip tour</button><span><button type="button" class="btn" id="tback">Back</button> <button type="button" class="btn go" id="tnext">Next</button></span></div></div>
</div>
<script>
const D=__DATA__;
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const TOKEN=new URLSearchParams(location.search).get('token');
const KINDS={form:'Recent form',h2h:'Head to head',games:'Games',longshot:'Longshots',ladder:'Ladder',...(D.bt?{track:'Track record'}:{})};
let AIM='';
const S=Object.assign({kind:'form',league:'All',tab:'',q:'',sort:'streak',qpN:4},
  Object.fromEntries(new URLSearchParams(location.hash.slice(1))));
S.qpN=+S.qpN||4;
const ICON_LINK='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/></svg>';
const ICON_COPY='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="1.5"/><path d="M5 15V5a1 1 0 0 1 1-1h9"/></svg>';
$('stamp').textContent=D.today+'. Updated '+D.built+'.'; $('sample').hidden=!D.sample;
function save(){const h=new URLSearchParams();for(const k of ['kind','league','tab','q','sort','sport'])if(S[k]&&!(k==='kind'&&S[k]==='form')&&!(k==='league'&&S[k]==='All')&&!(k==='sort'&&S[k]==='streak'))h.set(k,S[k]);
  history.replaceState(null,'',h.toString()?'#'+h:location.pathname+location.search)}
function nm(r){return r.is_team?r.name:short(r.name)}
function short(n){const p=n.split(' ');return p.length>1?p[0][0]+'. '+p.slice(1).join(' '):n}
function logo(src,alt){return src?`<img class="logo" src="${esc(src)}" alt="${esc(alt)}" loading="lazy" onerror="this.replaceWith(Object.assign(document.createElement('span'),{className:'abbr',textContent:this.alt}))">`:`<span class="abbr">${esc(alt)}</span>`}
function btns(el,items,cur,fn,count){el.innerHTML=items.map(t=>`<button type="button" aria-pressed="${t===cur}">${esc(t||'All')}${count?`<span class="num">${count(t)}</span>`:''}</button>`).join('');
  [...el.children].forEach((b,i)=>b.onclick=()=>fn(items[i]))}
// shortcut: the middle URL segment is Kalshi's cosmetic slug (not in the API); if links 404, open the event from Kalshi search
function kalshiUrl(t){const p=t.toLowerCase().split('-');return `https://kalshi.com/markets/${p[0]}/${p[0]}/${p[0]}-${p[1]}`}
const cents=a=>Math.round(a*100);
const lab=l=>/^[A-Z0-9 ]+s?$/.test(l)?l:l.toLowerCase();
const wday=d=>{const t=new Date(d+'T12:00:00');return isNaN(t)?d:t.toLocaleDateString([],{weekday:'short'})};
function copy(text,btn){navigator.clipboard&&navigator.clipboard.writeText(text);if(btn){btn.classList.add('ok');btn.setAttribute('aria-label','Copied '+text);btn.textContent='✓';setTimeout(()=>{btn.classList.remove('ok');btn.innerHTML=ICON_COPY;btn.setAttribute('aria-label','Copy ticker '+text)},1400)}}
// Tally marks: groups of five, the fifth struck through. Small fixed wobble so they read as hand-kept.
function tally(n){
  const cap=Math.min(n,15),W=5,G=8;let d='',x=1;
  for(let i=0;i<cap;i++){const k=i%5,j=((i*7)%5-2)*0.35;
    if(k<4)d+=`M${(x+k*W+j).toFixed(1)} 2.5L${(x+k*W-j).toFixed(1)} 17.5`;
    else d+=`M${x-2} 13.5L${x+3*W+2} 5.5`;
    if(k===4)x+=3*W+G+2;}
  const w=cap%5===0?x-G:x+((cap%5)-1)*W+2;
  return `<svg width="${w}" height="20" viewBox="0 0 ${w} 20" aria-hidden="true"><path d="${d}" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>${n>15?`<em class="num">+${n-15}</em>`:''}`}
// Parlay slip: picks are saved in this browser as kind|ticker and re-read from today's rows on load.
const MAX_LEGS=10,KEY='streaks-slip';
const rowKey=r=>r.kind+'|'+r.ticker;
const BYKEY=new Map(D.rows.map(r=>[rowKey(r),r]));
let SLIP=[],DROPPED=0,slipOpen=false,STAKE=10;
try{const saved=JSON.parse(localStorage.getItem(KEY)||'{}');STAKE=+saved.stake||10;
  for(const k of saved.legs||[]){const r=BYKEY.get(k);if(r&&r.ask)SLIP.push(r);else DROPPED++}}catch(e){}
function store(){try{localStorage.setItem(KEY,JSON.stringify({legs:SLIP.map(rowKey),stake:STAKE}))}catch(e){}}
const inSlip=r=>SLIP.some(l=>rowKey(l)===rowKey(r));
function toggleLeg(r){
  if(inSlip(r))SLIP=SLIP.filter(l=>rowKey(l)!==rowKey(r));
  else if(r.ask&&SLIP.length<MAX_LEGS){SLIP.push(r);if(SLIP.length===1)slipOpen=false}
  DROPPED=0;store();syncRows();drawSlip()}
function syncRows(){
  document.querySelectorAll('.row[data-k]').forEach(el=>{const r=BYKEY.get(el.dataset.k),on=inSlip(r);el.classList.toggle('on',on);
    const b=el.querySelector('.add');if(!b)return;b.setAttribute('aria-pressed',on);b.textContent=on?'Added':'Add';
    b.disabled=!r.ask||(!on&&SLIP.length>=MAX_LEGS);
    b.title=!r.ask?'No YES price to add':(!on&&SLIP.length>=MAX_LEGS)?'The slip holds '+MAX_LEGS+' legs':on?'Remove from parlay':'Add to parlay'})}
const money=v=>'$'+(v>=1000?Math.round(v).toLocaleString():v.toFixed(2));
function drawSlip(){
  const el=$('slip');
  document.body.classList.toggle('has-slip',SLIP.length>0||DROPPED>0);
  if(!SLIP.length&&!DROPPED){el.hidden=true;return}
  el.hidden=false;
  if(!SLIP.length){el.innerHTML=`<div class="slip-body" style="padding-top:14px">${DROPPED} saved leg${DROPPED===1?' is':'s are'} no longer on today's page, so the slip is empty. <button type="button" class="btn quiet" id="sx">Dismiss</button></div>`;
    $('sx').onclick=()=>{DROPPED=0;store();drawSlip()};return}
  const price=SLIP.reduce((p,r)=>p*r.ask,1),n=SLIP.length;
  const names={};SLIP.forEach(r=>names[r.name]=(names[r.name]||0)+1);
  const twice=Object.keys(names).filter(k=>names[k]>1);
  const tickers=SLIP.map(r=>r.ticker);
  el.innerHTML=`<button type="button" class="slip-bar" id="sbar" aria-expanded="${slipOpen}" aria-controls="sbody">
      <span class="t">Parlay</span><span>${n} leg${n===1?'':'s'}</span><span class="p num">${(price*100).toFixed(1)}¢</span><span class="num">pays ${(1/price).toFixed(2)}×</span><span class="more">${slipOpen?'Hide slip':'Show slip'}</span></button>
    <div class="slip-body" id="sbody"${slipOpen?'':' hidden'}>
      ${DROPPED?`<div class="warn">${DROPPED} saved leg${DROPPED===1?' was':'s were'} removed because ${DROPPED===1?'it is':'they are'} no longer on today's page.</div>`:''}
      <ol class="legs">${SLIP.map((r,i)=>`<li class="leg"><div style="min-width:0"><div class="who">${logo(r.logo,r.team)}<span>${esc(nm(r))}</span></div>
        <div class="sub">${r.desc?esc(r.desc):`${r.line}+ ${esc(lab(r.label))}, ${esc(r.team)} vs ${esc(r.opp)}, ${r.streak} ${r.kind==='h2h'?'meetings':'games'} in a row`}</div>${liveTag(r)?`<div class="sub">${liveTag(r)}</div>`:''}${recOf(r)?`<div class="sub num">Season record ${pct(phat(r))} (${recOf(r)} games)</div>`:''}</div>
        <div class="c num">${cents(r.ask)}¢</div><button type="button" data-i="${i}" aria-label="Remove ${esc(nm(r))} ${r.line}+ ${esc(lab(r.label))}" title="Remove">×</button></li>`).join('')}</ol>
      ${n<2?'<p class="note">Add at least one more leg to make a parlay.</p>':''}
      <div class="sum num"><span>Combined price, every leg must hit</span><b>${(price*100).toFixed(1)}¢</b>
        <span><label class="stake">Stake $<input type="number" id="stake" min="1" step="1" inputmode="decimal" value="${STAKE}" aria-label="Stake in dollars"></label></span>
        <b>pays <span class="big" id="ret">${money(STAKE/withFee(price))}</span></b>
        ${(()=>{const q=parlayMath(SLIP);return q.known?`<span>Season record${n>1?', every leg hits':''}</span><b class="rec">${pct(q.p)}</b>`:''})()}</div>
      ${(()=>{if(n<2)return '';const q=parlayMath(SLIP);return `<p class="note num">After Kalshi's fee (about ${money(STAKE*fee(price)/withFee(price))} on this stake) it has to hit ${pct(q.c)} of the time to break even.${TRUTH?` ${TRUTH} So over time expect to lose about ${Math.abs(q.ev*100).toFixed(1)}¢ per $1, which is Kalshi's fee.`:''}</p>`})()}
      ${recDef()}
      ${twice.length?`<div class="warn">${twice.map(k=>esc(nm(SLIP.find(r=>r.name===k)))).join(' and ')} ${twice.length===1?'appears':'appear'} more than once. Lines on the same player move together, so Kalshi's real price will be higher than this, or it may not offer the combo.</div>`:''}
      <div class="slip-acts">${TOKEN&&n>1?`<a class="btn go" href="/?token=${encodeURIComponent(TOKEN)}#parlay=${tickers.join(',')}" target="_blank" rel="noopener">Open in Kalshi Helper</a>`:''}
        <button type="button" class="btn${TOKEN?'':' go'}" id="scopy">Copy ${n} ticker${n===1?'':'s'}</button>
        <button type="button" class="btn quiet" id="sclear">Clear slip</button></div>
      <p class="note">The combined price multiplies the YES prices as if the legs were independent; the payout takes off Kalshi's standard fee. Kalshi quotes the real combo price and only combines legs from supported collections.</p>
    </div>`;
  $('sbar').onclick=()=>{slipOpen=!slipOpen;drawSlip()};
  el.querySelectorAll('.leg button').forEach(b=>b.onclick=()=>toggleLeg(SLIP[+b.dataset.i]));
  $('stake').oninput=e=>{const v=parseFloat(e.target.value);if(v>0){STAKE=v;store();$('ret').textContent=money(STAKE/withFee(price))}};
  $('scopy').onclick=e=>{copy(tickers.join(' '));e.target.textContent='Copied';setTimeout(()=>e.target.textContent=`Copy ${n} ticker${n===1?'':'s'}`,1400)};
  $('sclear').onclick=()=>{SLIP=[];DROPPED=0;slipOpen=false;store();syncRows();drawSlip()};
}
// Suggested parlays: for each target payout, the mix of streaks shown (2 to 6 legs, one per player)
// that pays between the target and 20% above it, preferring the strongest weakest leg, then fewer legs, then the closest payout.
const TARGETS=[1.5,2,3,5],LONG_TARGETS=[10,20,50,100];
function suggest(rows,T,o={}){
  const maxLegs=o.legs||6,cands=o.cands||20,hi=T*(o.slack||1.2);
  const seen=new Set(),c=[];
  for(const r of [...rows].sort(SORTS.streak)){if(!r.ask||r.ask>=1||seen.has(r.name)||!playable(r))continue;seen.add(r.name);c.push(r);if(c.length>=cands)break}
  // most[k]: the highest payout any k more legs could add (the k cheapest asks), to drop branches that can't reach T
  const asks=c.map(r=>r.ask).sort((x,y)=>x-y),most=[1];for(let k=1;k<=maxLegs;k++)most[k]=most[k-1]/(asks[k-1]||1);
  let best=null,nodes=0;
  const better=(a,b)=>!b||a.min>b.min||(a.min===b.min&&(a.legs.length<b.legs.length||(a.legs.length===b.legs.length&&Math.abs(a.pay-T)<Math.abs(b.pay-T))));
  (function dfs(start,legs,prod,min){
    if(++nodes>400000)return;
    const pay=1/prod;
    if(legs.length>=2&&pay>=T){const cand={legs,pay,min,price:prod};if(better(cand,best))best=cand;return}
    if(legs.length>=maxLegs||pay*most[maxLegs-legs.length]<T)return;
    for(let i=start;i<c.length;i++){const r=c[i],m=Math.min(min,r.streak);
      if(best&&m<best.min)break; // sorted by streak, so later legs only lower the weakest leg
      if(1/(prod*r.ask)>hi)continue;
      dfs(i+1,[...legs,r],prod*r.ask,m)}
  })(0,[],1,Infinity);
  return best}
// Longshots: lower the minimum streak one step at a time until some mix of up to 10 legs (one per player)
// pays between T and 25% over it; at that level take the fewest legs, then the payout closest to T.
function suggestLong(rows,T,maxLegs=10,slack=1.25){
  const priced=rows.filter(r=>r.ask>0&&r.ask<1&&playable(r)),hi=T*slack;
  for(const k of [...new Set(priced.map(r=>r.streak))].sort((x,y)=>y-x)){
    const c=priced.filter(r=>r.streak>=k).sort((x,y)=>x.ask-y.ask);
    const names=new Set(),cheap=[];for(const r of c){if(names.has(r.name))continue;names.add(r.name);cheap.push(r.ask)}
    if(cheap.length<2||1/cheap.slice(0,maxLegs).reduce((p,a)=>p*a,1)<T)continue;
    for(let L=2;L<=Math.min(maxLegs,cheap.length);L++){
      let best=null,nodes=0;
      (function dfs(start,legs,prod,used){
        if(++nodes>150000)return;
        const pay=1/prod;
        if(pay>hi)return;
        if(legs.length===L){if(pay>=T&&(!best||Math.abs(pay-T)<Math.abs(best.pay-T)))best={legs,pay,price:prod};return}
        let most=pay,n=L-legs.length;for(let i=start;i<c.length&&n;i++)if(!used.has(c[i].name)){most/=c[i].ask;n--}
        if(n||most<T)return; // even the cheapest remaining legs can't reach T
        for(let i=start;i<c.length;i++){const r=c[i];if(used.has(r.name))continue;
          used.add(r.name);dfs(i+1,[...legs,r],prod*r.ask,used);used.delete(r.name);
          if(best&&Math.abs(best.pay-T)<T*0.01)return}
      })(0,[],1,new Set());
      if(best){best.min=Math.min(...best.legs.map(r=>r.streak));return best}
    }
  }
  return null}
const fmtX=t=>String(t).replace(/[.]0$/,'')+'×';
function quick(rows){
  const el=$('qp');
  if(rows.filter(r=>r.ask).length<1){el.innerHTML='';return}
  const sugs=TARGETS.map(T=>({T,s:suggest(rows,T)}));
  el.innerHTML=`<h2>Suggested parlays</h2><p class="hint">Built from the streaks shown below, leaving out anyone listed out or doubtful. Tap <b>Add</b> on any streak to build your own.</p>${recDef()}`+
    sugs.map(({T,s},i)=>s?`<div class="sug"><div class="x num">${fmtX(T)}</div>
      <div class="lg">${s.legs.map(r=>`<span>${esc(nm(r))} ${r.line}+ ${esc(lab(r.label))}</span>`).join(', ')}
        <small>${(()=>{const q=parlayMath(s.legs);return `${q.known?`Season record <b class="rec">${pct(q.p)}</b>, Kalshi ${pct(s.price)}. `:''}${s.legs.length} legs, shortest streak ${s.min} ${S.kind==='h2h'?'meetings':'games'}`})()}</small>
        <details class="mini"><summary>Why</summary><ul>${s.legs.map(r=>`<li><b>${esc(nm(r))}</b>: ${reason(r)}.</li>`).join('')}</ul></details></div>
      <div class="pr num"><b>${(s.price*100).toFixed(1)}¢</b><small>pays ${s.pay.toFixed(2)}×</small></div>
      <button type="button" class="btn" data-s="${i}">Use this</button></div>`
      :`<div class="sug none"><div class="x num">${fmtX(T)}</div><div class="lg">No mix of these streaks pays between ${fmtX(T)} and ${fmtX(+(T*1.2).toFixed(1))}.</div></div>`).join('');
  el.querySelectorAll('button[data-s]').forEach(b=>b.onclick=()=>{SLIP=sugs[+b.dataset.s].s.legs.slice();DROPPED=0;slipOpen=true;store();syncRows();drawSlip()});
}
const SORTS={streak:(a,b)=>b.streak-a.streak||b.line-a.line,line:(a,b)=>b.line-a.line||b.streak-a.streak,
  cheap:(a,b)=>(a.ask||9)-(b.ask||9)||b.streak-a.streak,dear:(a,b)=>(b.ask||0)-(a.ask||0)||b.streak-a.streak};
function matchQ(...xs){const q=S.q.trim().toLowerCase();return !q||xs.some(x=>String(x||'').toLowerCase().includes(q))}
// Injuries and lineups, from ESPN as of the last build. A player listed out but due back by game day counts as "may play".
const md=d=>new Date(d+'T12:00:00').toLocaleDateString([],{month:'short',day:'numeric'});
function injNow(i,day){if(!i)return null;if(i.lvl==='o'&&i.ret&&day&&i.ret<=day)return {...i,lvl:'q',st:'Listed out, due back '+md(i.ret)};return i}
const INJ_SHORT={'Out':'Out','Injured reserve':'IR','Inactive':'Inactive','Suspended':'Suspended','Doubtful':'Doubtful','Game-time decision':'GTD','Day-to-day':'Day-to-day','Questionable':'Questionable'};
const injTag=i=>i?`<span class="inj ${i.lvl}" title="${esc(i.st+(i.why?', '+i.why:'')+(i.note?'. '+i.note:''))}">${esc(INJ_SHORT[i.st]||'May play')}</span>`:'';
const injOf=r=>r.inj&&!r.is_team?injNow(r.inj,r.day):null;
const playable=r=>{const i=injOf(r);return !i||i.lvl==='q'};
const fresh=i=>i.date&&(Date.parse(D.iso)-Date.parse(i.date))/864e5<=7;
function gameOf(r){return D.games.find(g=>g.league===r.league&&g.teams.some(t=>t.abbr===r.team)&&g.teams.some(t=>t.abbr===r.opp))}
const sideOf=(g,abbr)=>g&&g.teams.find(t=>t.abbr===abbr);
const gday=g=>g?new Date(g.date).toLocaleDateString('en-CA',{timeZone:'America/New_York'}):D.iso;
const nameList=(xs,max=4)=>xs.slice(0,max).join(', ')+(xs.length>max?` and ${xs.length-max} more`:'');
function teamNews(r){// fresh injury news for both teams in a team or game leg
  const g=gameOf(r);if(!g)return [];
  return [r.team,r.opp].map(a=>{const t=sideOf(g,a);const xs=(t&&t.inj||[]).map(i=>injNow(i,gday(g))).filter(i=>fresh(i));
    return xs.length?{abbr:a,xs}:null}).filter(Boolean)}
function toggleWhy(b){const el=b.closest('.row'),nx=el.nextElementSibling,open=nx&&nx.classList.contains('rowwhy');
  b.setAttribute('aria-expanded',!open);if(open)return nx.remove();
  const r=BYKEY.get(el.dataset.k),d=document.createElement('ol');d.className='deeps rowwhy';d.innerHTML=deepLeg(r);el.after(d)}
function row(r){
  const h2h=S.kind==='h2h';
  return `<article class="row" data-k="${esc(rowKey(r))}">
    <div class="n" title="${r.streak} ${h2h?'meetings':'games'} in a row at ${r.line} or more"><b class="num">${r.streak}</b><small>${h2h?'meetings':'in a row'}</small></div>
    <div class="main" style="min-width:0"><button type="button" class="who wy" aria-expanded="false" title="See the full breakdown">${logo(r.logo,r.team)}<span>${esc(nm(r))}</span><svg class="chev" viewBox="0 0 12 12" aria-hidden="true"><path d="M2.5 4.5 6 8l3.5-3.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg></button>
      <div class="prop">${r.line}+ ${esc(lab(r.label))} ${injTag(injOf(r))} ${liveTag(r)}<span>${esc(r.team)} vs ${esc(r.opp)}${r.league==='NFL'?', '+esc(wday(r.day)):''}${S.league==='All'?', '+esc(r.league):''}</span></div></div>
    <div class="marks">${tally(r.streak)}</div>
    <div class="price ${r.ask?'':'none'}">${r.ask?`<b class="num">YES ${cents(r.ask)}¢</b><small class="num">pays ${(1/r.ask).toFixed(2)}×</small>`:'<b>No price yet</b>'}</div>
    <div class="acts"><button type="button" class="add" aria-pressed="false">Add</button><a href="${kalshiUrl(r.ticker)}" target="_blank" rel="noopener" aria-label="Open ${esc(r.ticker)} on Kalshi" title="Open on Kalshi">${ICON_LINK}</a><button type="button" class="cp" data-t="${esc(r.ticker)}" aria-label="Copy ticker ${esc(r.ticker)}" title="Copy ticker">${ICON_COPY}</button></div>
  </article>`}
function draw(){
  if(!KINDS[S.kind])S.kind='form';
  save();
  btns($('kind'),Object.keys(KINDS).map(k=>KINDS[k]),KINDS[S.kind],v=>{S.kind=Object.keys(KINDS).find(k=>KINDS[k]===v);draw()});
  const games=S.kind==='games';
  $('kick').textContent={h2h:'Kalshi lines a player or team has hit in every recent meeting with today’s opponent, over the last three seasons.',form:'Kalshi lines a player or team has hit in every one of their most recent games this season.',games:'Each team’s last 10 game totals, next to the total Kalshi is offering.',ladder:'One ladder per sport. Bet a parlay paying about 2× once a day and roll the payout into the next rung. It keeps climbing until a rung misses, then starts again from your stake. Picks can mix streaks, winners, spreads and totals, and each one comes with the numbers behind it.',track:'We replayed this page day by day against Kalshi’s results, using only what was known before each game.',longshot:'Parlays paying 10× or more, built from the longest recent-form streaks. Most longshots lose: the prices below show how rarely Kalshi expects them to hit.'}[S.kind];
  const longs=S.kind==='longshot',ladder=S.kind==='ladder';
  $('q').hidden=ladder||S.kind==='track';
  if(S.kind==='track'){btns($('tabs'),[],'',()=>0);btns($('sub'),[],'',()=>0);$('sort').hidden=true;$('qp').hidden=true;
    $('title').textContent='Do streaks win?';document.title='Track record · 100% Streaks';return drawTrack()}
  const pool=games?D.games:D.rows.filter(r=>r.kind===(longs||ladder?'form':S.kind));
  if(ladder){const have=SPORTS.filter(sp=>ladderPool(sp).length);if(!have.includes(S.sport))S.sport=have[0]||SPORTS[0];
    btns($('tabs'),SPORTS,S.sport,v=>{S.sport=v;draw()},sp=>ladderPool(sp).length);btns($('sub'),[],'',()=>0);
    $('title').textContent=S.sport+' ladder';document.title=$('title').textContent+' · 100% Streaks';
    $('sort').hidden=true;$('qp').hidden=true;return drawLadder()}
  btns($('tabs'),['All',...D.leagues.filter(l=>pool.some(r=>r.league===l))],S.league,v=>{S.league=v;S.tab='';draw()},
    l=>pool.filter(r=>l==='All'||r.league===l).length);
  if(S.league!=='All'&&!pool.some(r=>r.league===S.league))S.league='All';
  const subs=S.league==='All'||games?[]:['',...D.sub[S.league]].filter(t=>!t||pool.some(r=>r.league===S.league&&r.tab===t));
  btns($('sub'),subs,S.tab,v=>{S.tab=v;draw()});
  const lg=S.league==='All'?'':S.league+' ';
  $('title').textContent=games?lg+'Games today':longs?lg+'Longshots':ladder?'Ladder challenge':S.kind==='h2h'?lg+'Head-to-head streaks':lg+'Streaks';
  document.title=$('title').textContent+' · 100% Streaks';
  $('sort').hidden=games||longs||ladder; $('qp').hidden=games||longs||ladder;
  $('q').placeholder=games?'Search team':'Search player or team';
  if(games)return drawGames();
  $('list').className='list';
  const rows=pool.filter(r=>(S.league==='All'||r.league===S.league)&&(!S.tab||r.tab===S.tab)&&matchQ(r.name,r.team,r.opp)).sort(SORTS[S.sort]);
  if(longs)return drawLongs(rows);
  quick(rows);
  const priced=rows.filter(r=>r.ask).length;
  $('count').innerHTML=`<span>${rows.length} streak${rows.length===1?'':'s'}</span><span>${priced} with a YES price</span>`;
  $('list').innerHTML=rows.length?rows.map(row).join(''):`<div class="empty">${S.q?`Nothing matches “${esc(S.q)}”. Try a last name or a team abbreviation.`:S.league!=='All'&&D.sub[S.league].includes('Team Goals')&&S.kind==='form'?'No soccer streaks yet. Kalshi lists team-goal and match-goal lines a few days before kickoff.':'No one has hit a Kalshi line in every recent game on this slate.'}</div>`;
  $('list').querySelectorAll('button[data-t]').forEach(b=>b.onclick=()=>copy(b.dataset.t,b));
  $('list').querySelectorAll('.add').forEach(b=>b.onclick=()=>toggleLeg(BYKEY.get(b.closest('.row').dataset.k)));
  $('list').querySelectorAll('.wy').forEach(b=>b.onclick=()=>toggleWhy(b));
  syncRows();
}
// Reasons for a pick, from the numbers the build saved with each streak (r.an).
const pct=x=>Math.round(x*100)+'%';
const pctS=x=>x<0.1?(x*100).toFixed(x<0.01?2:1)+'%':pct(x);
const unit=r=>lab(r.label);
function facts(r){const a=r.an||{},v=a.vals||[];
  const inStreak=v.slice(0,Math.min(r.streak,v.length));
  return {v,low:inStreak.length?Math.min(...inStreak):null,avg:v.length?v.reduce((x,y)=>x+y,0)/v.length:null,
    rate:a.n?a.hits/a.n:null,hits:a.hits,n:a.n,vs:a.vs}}
const n1x=v=>Number.isInteger(v)?String(v):v.toFixed(1);
function reason(r){const f=facts(r),bits=[`${r.streak} straight`];
  if(f.n)bits.push(`${f.hits} of ${f.n} ${r.kind==='h2h'?'meetings':'this season'}`);
  if(f.low!=null)bits.push(`closest call ${n1x(f.low)}`);
  bits.push(`Kalshi ${pct(r.ask)}`);
  const i=injOf(r);if(i)bits.push(`injury report: ${i.st.toLowerCase()}${i.why?' ('+i.why+')':''}`);
  return bits.join(', ')}
function flags(r){const f=facts(r),out=[],L=r.line;
  if(f.low!=null&&r.streak>1&&r.tab!=='Winner'&&f.low-L<=Math.max(0,Math.floor(L*0.1)))out.push(`Thin cushion: the closest call in the streak was ${n1x(f.low)}, ${f.low===L?'exactly on':'just over'} the ${L}+ line.`);
  if(f.n&&f.n<8)out.push(`Only ${f.n} games of data this season.`);
  if(f.rate!=null&&f.rate<0.7)out.push(`Cleared this line in only ${pct(f.rate)} of games this season.`);
  if(r.an2&&r.an2.n&&r.an2.hits/r.an2.n<0.6)out.push(`${esc(r.an2.team)}'s games reached it only ${r.an2.hits} of ${r.an2.n} times.`);
  if(f.vs&&f.vs[1]>=2&&f.vs[0]/f.vs[1]<0.5)out.push(`Has cleared it in only ${f.vs[0]} of ${f.vs[1]} games against ${esc(r.opp)}.`);
  const i=injOf(r);if(i)out.push(`On the injury report: ${esc(i.st.toLowerCase())}${i.why?' ('+esc(i.why)+')':''}.${i.note?' '+esc(i.note):''}`);
  if(r.is_team)for(const t of teamNews(r))out.push(`New on ${esc(t.abbr)}'s injury report this week: ${esc(nameList(t.xs.map(x=>`${x.name} (${x.st.replace(/^Listed/,'listed').replace(/^(Out|Doubtful|Questionable|Inactive|Suspended|Injured reserve|Game-time decision|Day-to-day)$/,m=>m.toLowerCase())})`)))}. The record above may not reflect ${t.xs.length===1?'this':'these'}.`);
  return out}
function chart(an,L,who){const v=(an&&an.vals||[]).slice().reverse();if(!v.length)return '';
  const lo=Math.min(0,L,...v),hi=Math.max(0,L,...v),span=(hi-lo)*1.12||1,y=x=>((x-lo)/span*100).toFixed(1);
  return `${who?`<div class="chart-who">${who}</div>`:''}<div class="chart" role="img" aria-label="Last ${v.length} games, oldest first: ${v.join(', ')}. Line ${L}.">
    ${v.map(x=>`<span><span class="cb ${x>=L?'ok':'no'}" style="bottom:${y(Math.min(0,x))}%;height:${Math.max(1.5,Math.abs(x)/span*100).toFixed(1)}%"></span><i class="num" style="bottom:${y(Math.max(0,x))}%">${n1x(x)}</i></span>`).join('')}
    ${lo<0?`<s style="bottom:${y(0)}%"></s>`:''}<b style="bottom:${y(L)}%"><em class="num">${L}</em></b></div><div class="chart-cap"><span>${v.length} games ago</span><span>latest</span></div>`}
// Ladder leg cards, in the style of the ladder-challenge videos: a game log with the line drawn across, then the
// opponent's defense ranks for the stat being bet.
const LOGO_BASE='https://a.espncdn.com/i/teamlogos/';
const ord=n=>n+(n%100>=11&&n%100<=13?'th':['th','st','nd','rd'][n%10]||'th');
function gcard(r,an,L,title,lg){const v=(an&&an.vals||[]).slice().reverse(),lab=(an&&an.g||[]).slice(0,v.length).reverse();
  if(!v.length)return '';
  const lo=Math.min(0,L,...v),hi=Math.max(L,...v),span=(hi-lo)*1.12||1,y=x=>((x-lo)/span*100).toFixed(1);
  const l10=v.reduce((a,b)=>a+b,0)/v.length,rate=an.n?an.hits/an.n:0,g=gameOf(r),opp=sideOf(g,r.opp);
  const em=(x,good)=>`<em class="${good?'':'bad'}">${x}</em>`;
  return `<div class="gc" role="img" aria-label="${esc(title)}: last ${v.length} games, oldest first: ${v.join(', ')}. Line ${L}.">
    <div class="gch"><b>${lg?logo(lg.logo,lg.team):''}<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(title)}</span></b>
      ${an.avg!=null?`<span>${em(n1x(an.avg),an.avg>=L)}${r.kind==='h2h'?'ALL':'SZN'}</span>`:''}<span>${em(n1x(+l10.toFixed(1)),l10>=L)}L${v.length}</span><span>${em(pct(rate),rate>=0.5)}HIT</span></div>
    <div class="gcb">${v.map(x=>{const neg=x<0;return `<span class="col"><span class="gbar${x>=L?'':' no'}${neg?' neg':''}" style="bottom:${y(Math.min(0,x))}%;height:${Math.max(2,Math.abs(x)/span*100).toFixed(1)}%"><i>${n1x(x)}</i></span></span>`}).join('')}
      <span class="col"><span class="gq">?</span></span>
      ${lo<0?`<span class="gzero" style="bottom:${y(0)}%"></span>`:''}<span class="gln" style="bottom:${y(L)}%"><em class="num">${L}</em></span></div>
    <div class="gcf">${v.map((_,k)=>{const b=lab[k];return `<span>${b&&b[1]?`<img src="${LOGO_BASE+esc(b[1])}" alt="" loading="lazy" onerror="this.remove()">`:''}<b>${esc(b&&b[0]||'')}</b>${esc(b&&b[2]||'')}</span>`}).join('')}
      <span>${opp&&opp.logo?`<img src="${esc(opp.logo)}" alt="" loading="lazy" onerror="this.remove()">`:''}<b>${esc(r.opp)}</b>next</span></div></div>`}
// which defense column matters for each market
const NFL_COL={'Pass Yds':'pyd','Rec Yds':'pyd','Rush Yds':'ryd','Receptions':'rec','TDs':'ptd'};
function dcard(r){const g=gameOf(r);if(!g)return '';
  const when=new Date(g.date).toLocaleString([],{weekday:'short',hour:'numeric',minute:'2-digit'}).toUpperCase();
  const a=sideOf(g,r.team),b=sideOf(g,r.opp);
  const head=`<div class="nx">Next game: ${esc(when)} &bull; ${a&&a.logo?`<img src="${esc(a.logo)}" alt="" onerror="this.remove()">`:''}<b>${esc(r.team)}</b> vs ${b&&b.logo?`<img src="${esc(b.logo)}" alt="" onerror="this.remove()">`:''}<b>${esc(r.opp)}</b></div>`;
  const cls=(k,of)=>k<=of/3?'r1':k<=2*of/3?'r2':'r3',cell=(x,of,hl,unit)=>x?`<td class="${cls(x[1],of)}${hl?' hl':''}">${ord(x[1])}<small>${n1x(x[0])}${unit?' '+unit:''}</small></td>`:'<td>&ndash;</td>';
  let body='';
  if(r.league==='NFL'){
    const hl=r.is_team?'pts':NFL_COL[r.label]||'';
    const cols=[['pyd','P YD'],['ryd','R YD'],['rec','REC'],['ptd','P TD'],['rtd','R TD'],['pts','PTS']];
    const rows=(r.kind==='game'&&r.tab==='Game total'?[a,b]:[b]).filter(t=>t&&t.d);
    if(!rows.length)return '';
    body=`<table><tr><th>Allowed / game</th>${cols.map(c=>`<th${c[0]===hl||(hl==='ptd'&&c[0]==='rtd'&&r.label==='TDs')?' class="hl"':''}>${c[1]}</th>`).join('')}</tr>
      ${rows.map(t=>`<tr><td>${esc(t.abbr)} D</td>${cols.map(c=>cell(t.d[c[0]],t.d.of,c[0]===hl||(r.label==='TDs'&&c[0]==='rtd'))).join('')}</tr>`).join('')}</table>`;
  }else{
    const unit=sportOf(r.league)==='Soccer'||r.league==='NHL'?'goals':'pts';
    const rows=(r.kind==='game'?[a,b]:[b]).filter(t=>t&&t.d);
    if(!rows.length)return '';
    body=`<table><tr><th>Per game</th><th class="hl">${unit==='goals'?'Goals':'Points'} allowed</th><th>${unit==='goals'?'Goals':'Points'} scored</th></tr>
      ${rows.map(t=>`<tr><td>${esc(t.abbr)}</td>${cell(t.d.pts,t.d.of,true)}${cell(t.d.off,t.d.of,false)}</tr>`).join('')}</table>`;
  }
  const of=(b&&b.d||a&&a.d||{}).of;
  return `<div class="dc">${head}<div class="dtw">${body}</div><div class="key">Rank out of ${of}: 1st allows the least (or scores the most). <span class="r1">Red</span> is a tough matchup for this bet, <span class="r3">green</span> a soft one.</div></div>`}
function deepLeg(r){const f=facts(r),L=r.line,u=unit(r),fl=flags(r),g=r.kind==='game',p=phat(r);
  const a2=r.an2,meet=r.kind==='h2h';
  const vsLabel=r.is_team?`Against ${esc(r.opp)} this season`:`Against ${esc(r.opp)}, last 3 seasons`;
  const hits=f.v.filter(x=>x>=L).length;
  return `<li class="deep"><div class="dh"><div style="min-width:0"><div class="who lt">${logo(r.logo,r.team)}<b>${esc(g?r.desc:`${r.name.split(' ').slice(-1)[0]} ${L}+ ${u}`)}</b>${f.v.length?`<span class="${hits/f.v.length>=0.7?'':'bad'}">Prev. ${hits}/${f.v.length}</span>`:''}</div>
      <div class="sub">${g?`${esc(r.tab)}, ${esc(r.team)} vs ${esc(r.opp)}`:`${esc(r.name)}, ${esc(r.team)} vs ${esc(r.opp)}`}, ${esc(r.league)} ${liveTag(r)}</div></div>
      <a class="c num" href="${kalshiUrl(r.ticker)}" target="_blank" rel="noopener" title="Open on Kalshi">YES ${cents(r.ask)}¢</a></div>
    ${verdictBox(r)}
    ${gcard(r,r.an,L,a2?`${r.team}'s games, ${u}`:g?`${r.team} ${u}`:r.name,r)}
    ${a2?gcard({...r,team:a2.team,opp:r.team},a2,L,`${a2.team}'s games, ${u}`,null):''}
    ${dcard(r)}
    <dl class="facts num">
      <dt>${g?'Current run':'Streak'}</dt><dd>${r.streak?`${r.streak} game${r.streak===1?'':'s'} in a row at ${L}+ ${esc(u)}`:`Missed ${L}+ last game`}</dd>
      ${a2&&a2.n?`<dt>${esc(a2.team)}'s games</dt><dd>${a2.hits} of ${a2.n} reached ${L}+ (${pct(a2.hits/a2.n)})</dd>`:''}
      ${f.n?`<dt>${a2?esc(r.team)+"'s games":meet?`Against ${esc(r.opp)}`:'This season'}</dt><dd>${f.hits} of ${f.n} games (${pct(f.rate)})</dd>`:''}
      ${f.avg!=null?`<dt>Last ${f.v.length} average</dt><dd>${n1x(+f.avg.toFixed(1))}, ${f.avg>=L?n1x(+(f.avg-L).toFixed(1))+' above':n1x(+(L-f.avg).toFixed(1))+' below'} the line</dd>`:''}
      ${f.low!=null&&r.streak>1?`<dt>Closest call</dt><dd>${n1x(f.low)} during the streak, ${f.low-L===0?'right on the line':n1x(+(f.low-L).toFixed(1))+' over'}</dd>`:''}
      ${f.vs&&f.vs[1]?`<dt>${vsLabel}</dt><dd>${f.vs[0]} of ${f.vs[1]} games</dd>`:''}
      ${lineupFacts(r)}
      ${r.ask?`<dt>Break-even</dt><dd>With the fee it costs ${(withFee(r.ask)*100).toFixed(1)}¢, so it has to hit ${pct(withFee(r.ask))} of the time${r.bid>0?`. The best bid is ${cents(r.bid)}¢`:''}</dd>`:''}
      ${meet?'':`<dt>Season record</dt><dd>${pct(p)}${a2?' (both teams averaged)':''}, with one hit and one miss added, give or take ${pts(perr(r))}</dd>`}
    </dl>
    ${fl.length?`<ul class="flags">${fl.map(x=>`<li>${x}</li>`).join('')}</ul>`:''}</li>`}
function lineupFacts(r){const g=gameOf(r);if(!g)return '';const out=[],day=gday(g);
  if(!r.is_team){const i=injOf(r);out.push(`<dt>Injury report</dt><dd>${i?`${esc(i.st)}${i.why?', '+esc(i.why):''}`:`Not listed${INJ_LEAGUES.has(r.league)?'':' (no report for this league)'}`}</dd>`);return out.join('')}
  if(r.league==='NHL'){const gs=g.teams.filter(t=>t.goalie).map(t=>`${esc(t.goalie.name)} for ${esc(t.abbr)} (${t.goalie.ok?'confirmed':'expected'})`);
    out.push(`<dt>Starting goalies</dt><dd>${gs.length?gs.join('; '):'Not announced yet'}</dd>`)}
  if(sportOf(r.league)==='Soccer'){const ts=g.teams.filter(t=>t.xi);
    out.push(`<dt>Lineups</dt><dd>${ts.length?ts.map(t=>`${esc(t.abbr)} ${esc(t.xi.f||'')}: ${esc(t.xi.xi.map(p=>p[0]).join(', '))}`).join('<br>'):'Not posted yet. ESPN usually has them about an hour before kickoff; check them before you bet.'}</dd>`)}
  if(INJ_LEAGUES.has(r.league))for(const a of [r.team,r.opp]){const t=sideOf(g,a),xs=(t&&t.inj||[]).map(i=>injNow(i,day)).filter(i=>i.lvl!=='q');
    out.push(`<dt>Missing for ${esc(a)}</dt><dd>${xs.length?esc(nameList(xs.map(x=>x.name),6)):'Nobody listed'}</dd>`)}
  return out.join('')}
function deepParlay(p){const legs=p.legs;
  const games={};legs.forEach(r=>{const k=[r.league,...[r.team,r.opp].sort()].join('|');(games[k]=games[k]||[]).push(r)});
  const same=Object.values(games).filter(g=>g.length>1);
  const kinds=[...new Set(legs.map(r=>r.kind==='game'?r.tab.toLowerCase():r.is_team?'team streak':'player streak'))];
  return `<div class="why"><h4>Why this mix</h4><ul>
    <li>The ladder scores every ${esc(S.sport.toLowerCase())} market it has a season record for: player and team streaks, winners, spreads, game totals and team totals, priced 42¢ to 97¢ with at least 8 games of history. Each gets a chance from its record this season (two made-up games, one hit and one miss, are mixed in so short records don't look perfect). A leg only counts when that chance beats Kalshi's price by more than its own margin of error, and the whole mix has to come out ahead after Kalshi's fee, going by those records. It then keeps the mix paying 2.00× to 2.40×, one leg per player or game, with the best combined chance.</li>
    <li>This mix uses ${kinds.join(', ')}.</li>${BT&&BT.ladder?`<li class="num">${ladderReplay()}</li>`:''}
    ${(()=>{const q=parlayMath(legs);return `<li class="num">Kalshi prices the parlay at ${(p.price*100).toFixed(1)}¢, a ${pct(p.price)} chance that every leg hits. With Kalshi's fee it costs about ${(q.c*100).toFixed(1)}¢ per $1 of payout, so it has to hit ${pct(q.c)} of the time to break even. Season records multiplied together give ${pct(q.p)}. ${TRUTH?`${TRUTH} So over time expect to lose about ${Math.abs(q.ev*100).toFixed(1)}¢ per $1, which is Kalshi's fee.`:''}</li>
    <li class="num">Sizing: the ladder rolls your whole bankroll into each rung, which is a challenge, not a staking plan. With no proven edge, the usual staking formulas say to stake nothing, so only play it with money you're fine losing.</li>`})()}
    ${same.length?same.map(g=>`<li>${g.map(r=>esc(r.desc||nm(r))).join(' and ')} come from the same game, so their results can move together.</li>`).join(''):'<li>No two legs share a game, so one bad game can sink only one leg.</li>'}
    <li>Injury report and lineups are ESPN’s as of ${esc(D.built)}. Players listed out, doubtful or questionable are left out of the ladder, and new injuries on either team are flagged under each leg. Not checked: rest days, travel and weather, or news since that update.</li></ul></div>`}
// Per-sport ladder pool and pick.
const SPORTS=['Basketball','Hockey','Football','Soccer'];
const sportOf=l=>l==='NBA'?'Basketball':l==='NHL'?'Hockey':l==='NFL'?'Football':'Soccer';
// What past lines like this one did (backtest.py). In that test Kalshi's asking price predicted results as well as anything
// we could add to it, the season record included, so nothing here claims to know better than the price.
const BT=D.bt;
const like=(t,x)=>{const g=t.find(g=>x>=g[0]&&x<g[1]);return g?{a:g[0],b:g[1],n:g[2],hit:g[5],ret:g[6],lo:g[7],hi:g[8]}:null};
const TRUTH=BT&&BT.edge&&BT.edge[3]-BT.edge[2]<.03&&BT.adds[3]>0?`Season records overstate: when we checked past ${BT.leagues.map(l=>l[0]).join(', ').replace(/, ([^,]*)$/,' and $1')} lines, they hit as often as Kalshi’s price said, whatever their record was.`:'';
const ret=x=>`${x<0?'lost':'made'} ${Math.abs(x*100).toFixed(1)}%`;
const cband=g=>`${Math.round(g.a*100)} to ${g.b>=1?99:Math.round(g.b*100)-1}¢`;
// The straight answer for one line.
function verdict(r){if(!r.ask)return {k:'',h:'No price right now',t:'Nobody is selling YES on this line at the moment.'};if(!BT)return null;
  const i=injOf(r),x=r.kind==='h2h'?BYKEY.get('form|'+r.ticker):r;
  if(i)return {k:'wait',h:i.lvl==='o'?'Listed out':'Wait for news',t:`On the injury report: ${i.st.toLowerCase()}${i.why?' ('+i.why.toLowerCase()+')':''}. ${i.lvl==='o'?'If a player never enters the game, Kalshi settles the line at a fair price, so it is neither a win nor a loss.':'The price will move one way or the other once that’s settled.'}`};
  if(x&&x.kind==='game'){const l=BT.lines&&BT.lines.leagues.find(l=>l[0]===x.league);
    return l?{k:l[7]<0?'high':'',h:l[7]<0?'Usually overpriced':'About fairly priced',t:`${l[1].toLocaleString()} ${x.league} team lines with a strong season record hit ${pct(l[4])} of the time at an average price of ${Math.round(l[3]*100)}¢, and ${ret(l[5])} after fees.`}
      :{k:'',h:'Not tested',t:`We haven't checked ${x.league} team lines against past results.`}}
  if(!x||!BT.leagues.some(l=>l[0]===x.league))return {k:'',h:'Not tested',t:`We haven't checked ${x?x.league:'head-to-head'} streaks against past results.`};
  const g=like(BT.price,r.ask),k=like(BT.streak,x.streak);
  if(!g)return {k:'',h:'Not tested',t:'Too few past streaks at this price to say anything useful.'};
  return {k:g.hi<0?'high':'',h:g.hi<0?'Usually overpriced':g.lo>0?'Usually underpriced':'About fairly priced',
    t:`${g.n.toLocaleString()} past streaks priced ${cband(g)} hit ${pct(g.hit)} of the time and ${ret(g.ret)} after fees.${k&&k.hi<0?` Streaks this short did worse: they ${ret(k.ret)}.`:''}${BT.leagues.length>1?(l=>` ${l[0]} alone: ${l[1].toLocaleString()} streaks hit ${pct(l[4])} at an average price of ${Math.round(l[3]*100)}¢.`)(BT.leagues.find(l=>l[0]===x.league)):''}`}}
const verdictBox=r=>{const v=verdict(r);return v?`<div class="vd ${v.k}"><b class="vh">${v.h}</b><p class="num">${esc(v.t)}</p><p class="num">${memo(r)}</p></div>`:''};
// Why, in plain words. Everything here is public, so it explains the price rather than beating it.
function memo(r){const f=facts(r),L=r.line,u=unit(r),out=[],meet=r.kind==='h2h';
  const season=f.n?`${f.hits} of ${f.n} ${meet?'meetings':'this season'}`:'';
  if(r.kind==='game')out.push(r.streak>1?`This has hit in ${r.streak} straight ${esc(r.team)} games, and in ${season}.`:`This has hit in ${f.hits} of ${f.n} ${esc(r.team)} games this season.`);
  else out.push(`${esc(nm(r))}${r.tab==='Match Goals'?'’s games have reached':r.is_team?' have scored':' has reached'} ${L}+ ${esc(u)} in ${r.streak} straight ${meet?'meetings with '+esc(r.opp):'games'}${season&&!meet?`, and in ${season}`:''}.`);
  if(f.avg!=null&&r.tab!=='Winner')out.push(`The last ${f.v.length} average ${n1x(+f.avg.toFixed(1))}${f.low!=null&&r.streak>1?`, and the closest call was ${n1x(f.low)}${f.low===L?', right on the line':''}`:''}.`);
  if(f.vs&&f.vs[1])out.push(`Against ${esc(r.opp)}: ${f.vs[0]} of ${f.vs[1]}.`);
  const b=sideOf(gameOf(r),r.opp),d=b&&b.d;
  if(d&&d.pts&&r.league!=='NFL')out.push(`${esc(r.opp)} ${d.pts[1]<=d.of/3?'is hard to score on':d.pts[1]>2*d.of/3?'gives up a lot':'is about average on defense'} (${ord(d.pts[1])} of ${d.of} in ${r.league==='NHL'||sportOf(r.league)==='Soccer'?'goals':'points'} allowed).`);
  if(r.ask)out.push('All of that is public, so expect it to be in the price already.');
  return out.join(' ')}
function phat(r){const f=a=>(a.hits+1)/(a.n+2),p=f(r.an||{hits:0,n:0});return r.an2?(p+f(r.an2))/2:p}
// Pricing math, after "The Quantitative Edge in Sports Pricing" (@holyliquidd): turn each price into the hit rate it
// needs, take Kalshi's fee and spread into account, and only call an edge an edge when it beats the estimate's own error.
const FEE_RATE=0.07; // Kalshi's standard trading fee: 7% x price x (1 - price) per contract, rounded up per order
const fee=a=>FEE_RATE*a*(1-a);
const withFee=a=>a+fee(a);                                   // what a $1-payout contract really costs
const mid=r=>r.bid>0&&r.ask>r.bid?(r.ask+r.bid)/2:null;      // Kalshi's own forecast, spread taken out
function perr(r){// one standard error of the season-record estimate
  const s=a=>{const p=(a.hits+1)/(a.n+2);return Math.sqrt(p*(1-p)/(a.n+2))},e=s(r.an||{hits:0,n:0});
  return r.an2?Math.hypot(e,s(r.an2))/2:e}
const edgeOk=r=>phat(r)-r.ask>perr(r);                       // the gap beats the estimate's own error
function parlayMath(legs){// price, cost with the fee, season record and expected return for a set of legs
  const a=legs.reduce((x,r)=>x*r.ask,1),c=withFee(a),p=legs.reduce((x,r)=>x*phat(r),1);
  const d=1/c;
  // When we checked (backtest.py), lines hit as often as their asking price said, whatever the season record was. So the
  // chance is the price, and over time a bet loses about the fee.
  return {a,c,p,ev:a*d-1,known:legs.every(r=>r.an&&r.an.n)}}
const recOf=r=>r.an&&r.an.n?`${r.an.hits}/${r.an.n}`:'';
const REC_DEF='How often this would have hit, going only by this season. Each leg starts from how often it reached its line this season. We add one hit and one miss so a short perfect run doesn’t read as a sure thing: 13 of 13 counts as 93%. Game totals and spreads average both teams. Then the legs are multiplied together, because a parlay needs every one. Compare it with the price: a 60¢ parlay has to hit a bit more than 60% of the time to break even once Kalshi’s fee is in.'+(TRUTH?' A season record above the price isn’t a bargain, though. '+TRUTH+' See the Track record tab.':' It assumes the season repeats, so treat it as a guide, not a promise.');
const recDef=()=>`<details class="mini defn"><summary>What is a season record %?</summary><p>${REC_DEF}</p></details>`;
const pts=x=>Math.round(x*100)+(Math.round(Math.abs(x)*100)===1?' point':' points');
const INJ_LEAGUES=new Set(['NBA','NHL','NFL']);
function ladderPool(sp){return D.rows.filter(r=>(r.kind==='form'||r.kind==='game')&&sportOf(r.league)===sp&&!injOf(r)&&r.ask>=0.3&&r.ask<=0.97&&r.an&&r.an.n>=8&&(!r.an2||r.an2.n>=8))}
const entity=r=>r.kind==='game'||r.is_team?'g:'+r.league+'|'+[r.team,r.opp].sort().join('|'):'p:'+r.name;
function ladderPick(sp){
  const T=2,hi=2.4,per={},c=[];
  // legs under 1/2.4 (about 42 cents) overshoot on their own; keep the best-value 30 others, at most 2 per player or game
  for(const x of ladderPool(sp).map(r=>({r,p:phat(r)})).filter(x=>x.p>=0.6&&edgeOk(x.r)&&x.r.ask>=1/hi)
      .sort((x,y)=>(Math.log(y.p)-Math.log(y.r.ask))-(Math.log(x.p)-Math.log(x.r.ask)))){
    const e=entity(x.r);if((per[e]=(per[e]||0)+1)>2)continue;c.push(x);if(c.length>=30)break}
  let best=null,nodes=0;
  (function dfs(start,legs,prod,score,used){
    if(++nodes>300000)return;
    const pay=1/prod;
    if(legs.length>=2&&pay>=T&&Math.exp(score)/withFee(prod)>1){if(!best||score>best.score+1e-9||(Math.abs(score-best.score)<1e-9&&legs.length<best.legs.length))best={legs:legs.map(x=>x.r),pay,price:prod,score,prob:Math.exp(score)};return}
    if(legs.length>=6)return;
    for(let i=start;i<c.length;i++){const x=c[i],e=entity(x.r);if(used.has(e)||1/(prod*x.r.ask)>hi)continue;
      used.add(e);dfs(i+1,[...legs,x],prod*x.r.ask,score+Math.log(x.p),used);used.delete(e)}
  })(0,[],1,0,new Set());
  if(best)best.min=Math.min(...best.legs.map(r=>r.streak));
  return best}
const lowerAsk=s=>s.replace('’',"'");

// Ladder challenge: one ~2x parlay a day, the payout rolled into the next rung, for as long as it keeps hitting.
// A miss starts a new run from the starting stake. Saved in this browser; results are marked by hand.
const LKEY='streaks-ladder',TODAY=D.iso||D.today,AHEAD=5;
function ladderState(sp=S.sport){let L;try{L=JSON.parse(localStorage.getItem(LKEY+'-'+sp)||'null')}catch(e){}
  return L&&Array.isArray(L.steps)?L:{start:10,steps:[]}}
function saveLadder(L,sp=S.sport){try{localStorage.setItem(LKEY+'-'+sp,JSON.stringify(L))}catch(e){}}
// Auto-marking: results.json (published by each build) holds Kalshi's settlement for every market the
// ladder could pick. All legs YES marks the rung hit, any NO marks it missed; a voided leg is left to you.
let RES=null,RES_AT='',RESC={};
const legResult=l=>RES&&RES[l.ticker]||'';
// Closing-price check: the last price before the start against the price the leg was locked at. Prices settle far
// faster than results, so a market that keeps moving toward the picks is the earliest sign the method has an edge.
const clv=l=>RESC[l.ticker]!=null&&l.ask?RESC[l.ticker]-l.ask:null;
const clvText=l=>{const x=clv(l);return x==null?'':` <small class="num">locked at ${cents(l.ask)}¢, ${l.t0&&Date.parse(l.t0)>Date.now()?'now':'last before the start'} ${cents(RESC[l.ticker])}¢</small>`};
function autoMark(){let changed=[];
  for(const sp of SPORTS){const L=ladderState(sp),st=L.steps[L.steps.length-1];if(!st||st.result)continue;
    const rs=st.legs.map(legResult);
    if(rs.includes('no')){st.result='lost';st.auto=true}else if(rs.length&&rs.every(r=>r==='yes')){st.result='won';st.auto=true}else continue;
    saveLadder(L,sp);changed.push(sp)}
  return changed}
// Live scores and stats from ESPN while games are on. Prices and streaks come from the page build (a few times a day).
const ESPN_API='https://site.api.espn.com/apis/site/v2/sports/',LIVE={},LIVE_REG={};
const LIVE_STAT={NBA:{Points:['PTS'],Rebounds:['REB'],Assists:['AST'],'3PTM':['3PT']},NHL:{Goals:['G'],Assists:['A'],Points:['G','A']},
  NFL:{'Pass Yds':['passing.YDS'],'Rush Yds':['rushing.YDS'],'Rec Yds':['receiving.YDS'],Receptions:['receiving.REC'],TDs:['rushing.TD','receiving.TD']}};
function liveTag(r){const eid=r.eid||(D.rows.find(x=>x.ticker===r.ticker)||{}).eid;if(!eid||!D.paths||!D.paths[r.league])return '';
  const k=r.game?'g'+eid:r.ticker;LIVE_REG[k]=r;(LIVE_REG['@'+eid]=LIVE_REG['@'+eid]||{league:r.league,t0:r.t0});
  return `<span class="lv" data-e="${esc(eid)}" data-k="${esc(k)}"></span>`}
function liveVal(r,ev){// how far the line has got: {v, done (can't change any more)}
  const me=ev.score[r.team],op=ev.score[r.opp];
  if(r.pid){const keys=(LIVE_STAT[r.league]||{})[r.label],b=ev.box[r.pid];if(!keys)return null;if(!b)return ev.box._has?{none:1}:null;
    return {v:keys.reduce((x,k)=>x+(b[k]||0),0),grows:1}}
  if(me==null||op==null)return null;
  if(/margin/.test(r.label))return {v:me-op};
  if(/total|Match/.test(r.label))return {v:me+op,grows:1};
  return {v:me,grows:1}}
function paintLive(){document.querySelectorAll('.lv').forEach(el=>{const ev=LIVE[el.dataset.e],r=LIVE_REG[el.dataset.k];
  if(!ev||!r||ev.state==='pre'){el.textContent='';el.className='lv';return}
  const st=ev.state==='in'?ev.detail:'Final';let txt=st,cls=ev.state;
  if(r.game){const [a,b]=r.game.teams;txt=`${st} · ${a.abbr} ${ev.score[a.abbr]??'–'}–${ev.score[b.abbr]??'–'} ${b.abbr}`}
  else{const x=liveVal(r,ev);
    if(x&&x.none)txt=`${st} · not in the box score`;
    else if(x){const ok=x.v>=r.line,u=/margin/.test(r.label)?(x.v>0?'up ':x.v<0?'down ':'level ')+Math.abs(x.v):`${x.v} of ${r.line}`;
      txt=`${st} · ${u}`;if(ok&&(x.grows||ev.state==='post')){cls+=' hit';txt+=' ✓'}else if(ev.state==='post'){cls+=' miss';txt+=' ✗'}}}
  el.textContent=txt;el.className='lv '+cls})}
async function pollLive(){if(document.hidden)return;const now=Date.now(),want=new Set([...document.querySelectorAll('.lv')].map(el=>el.dataset.e));
  const due=[...want].filter(e=>{const m=LIVE_REG['@'+e],t=Date.parse(m&&m.t0);const ev=LIVE[e];
    return m&&t&&now>t-5*60e3&&now<t+8*3600e3&&!(ev&&ev.state==='post')}).slice(0,16);
  await Promise.all(due.map(async e=>{const m=LIVE_REG['@'+e];try{
    const d=await (await fetch(`${ESPN_API}${D.paths[m.league]}/summary?event=${e}`)).json();
    const c=d.header.competitions[0],score={},box={};
    c.competitors.forEach(x=>{score[x.team.abbreviation]=x.score!=null&&x.score!==''?+x.score:null});
    ((d.boxscore||{}).players||[]).forEach(t=>t.statistics.forEach(g=>(g.athletes||[]).forEach(a=>{const b=box[a.athlete.id]=box[a.athlete.id]||{};box._has=1;
      (g.labels||[]).forEach((l,i)=>{const v=parseFloat(String(a.stats[i]).split(/[-/]/)[0]);if(!isNaN(v)){b[l]=v;if(g.name)b[g.name+'.'+l]=v}})})));
    LIVE[e]={state:c.status.type.state,detail:c.status.type.shortDetail||'',score,box}}catch(_){}}));
  paintLive()}
new MutationObserver(()=>{clearTimeout(window._lvT);window._lvT=setTimeout(()=>{paintLive();if(!window._lvFirst){window._lvFirst=1;pollLive()}},150)}).observe(document.body,{childList:true,subtree:true});
setInterval(pollLive,30e3);document.addEventListener('visibilitychange',()=>{if(!document.hidden)pollLive()});
// The page is rebuilt a few times a day: check for a newer build and offer it (reload by itself if the tab was in the background).
let NEWER=false;
async function checkBuild(){if(D.sample||location.protocol==='file:')return;try{
  const t=await (await fetch(location.pathname+'?b='+Date.now(),{cache:'no-store'})).text(),m=t.match(/"built": "([^"]+)"/);
  if(m&&m[1]!==D.built&&!NEWER){NEWER=true;if(document.hidden)return;
    const bar=document.createElement('div');bar.className='newbar';bar.setAttribute('role','status');
    bar.innerHTML='New prices and streaks are in. <button type="button">Refresh</button>';bar.querySelector('button').onclick=()=>location.reload();document.body.appendChild(bar)}}catch(_){}}
setInterval(checkBuild,5*60e3);document.addEventListener('visibilitychange',()=>{if(document.hidden)return;if(NEWER&&!document.querySelector('.newbar'))location.reload();else checkBuild()});
function loadResults(){
  if(!SPORTS.some(sp=>ladderState(sp).steps.length))return; // nobody has a ladder: don't fetch
  fetch('results.json',{cache:'no-store'}).then(r=>r.ok?r.json():null).then(d=>{if(!d)return;RES=d.results||{};RES_AT=d.updated||'';RESC=d.close||{};
    autoMark();if(S.kind==='ladder')draw()}).catch(()=>{})}
function ladderMath(L){const start=+L.start||10,steps=L.steps;
  let cut=-1;steps.forEach((st,i)=>{if(st.result==='lost')cut=i});
  const run=steps.slice(cut+1),last=steps[steps.length-1];
  let bank=start;for(const st of run)if(st.result==='won')bank=st.stake*st.pay;
  let best=0,cur=0;for(const st of steps){if(st.result==='won'){cur++;best=Math.max(best,cur)}else if(st.result==='lost')cur=0}
  const runs=steps.filter(st=>st.result==='lost').length+1;
  let lostRung=0;if(last&&last.result==='lost'){lostRung=1;for(let i=steps.length-2;i>=0&&steps[i].result==='won';i--)lostRung++}
  return {start,run,bank,last,runs,best,won:run.filter(st=>st.result==='won').length,pending:last&&!last.result?last:null,lostRung}}
const snap=r=>({eid:r.eid,pid:r.pid,t0:r.t0,desc:r.desc,tab:r.tab,an2:r.an2,day:r.day,ticker:r.ticker,kind:r.kind,name:r.name,line:r.line,label:r.label,team:r.team,opp:r.opp,league:r.league,streak:r.streak,ask:r.ask,logo:r.logo,is_team:r.is_team,an:r.an});
function ladderRecord(L){// closing-price shift across every leg, and how many rungs it takes to tell skill from luck
  const legs=L.steps.flatMap(st=>st.legs).filter(l=>clv(l)!=null),out=[];
  if(legs.length){const avg=legs.reduce((x,l)=>x+clv(l),0)/legs.length,up=legs.filter(l=>clv(l)>0).length;
    out.push(`Closing-price check: across ${legs.length} leg${legs.length===1?'':'s'}, Kalshi's price moved ${avg>=0?'up':'down'} ${Math.abs(avg*100).toFixed(1)}¢ on average between lock-in and the start (${up} moved up). ${avg>0?'Markets moving toward the picks is the earliest sign of an edge, well before results can show it.':'Markets moving away from the picks is an early warning, even when rungs hit.'}`)}
  const done=L.steps.filter(st=>st.result==='won'||st.result==='lost');
  if(done.length){const won=done.filter(st=>st.result==='won').length,exp=done.reduce((x,st)=>x+st.price,0),sd=Math.sqrt(done.reduce((x,st)=>x+st.price*(1-st.price),0));
    out.push(`${done.length} settled rung${done.length===1?'':'s'}, ${won} hit. Kalshi's prices implied about ${exp.toFixed(1)}, give or take ${sd.toFixed(1)}, so ${Math.abs(won-exp)<=2*sd?'this is within what luck alone would do':won>exp?'this is better than luck usually manages':'this is worse than bad luck usually explains'}.`)}
  return out.length?`<div class="lf">${out.map(x=>`<p>${x}</p>`).join('')}</div>`:''}
function drawLadder(){
  const L=ladderState(),M=ladderMath(L);
  const rung=M.pending?M.run.length:M.run.length+1;
  const W=L.steps.filter(st=>st.result==='won').length,Lo=L.steps.filter(st=>st.result==='lost').length;
  $('count').innerHTML=`<span>Run ${M.runs}, rung ${rung}${W+Lo?` &middot; <b class="num">${W}&ndash;${Lo}</b> all-time`:''}</span><span class="num">Bankroll ${money(M.bank)}${M.best?`, best run ${M.best} rung${M.best===1?'':'s'}`:''}</span>`;
  $('list').className='ladder';
  const cells=M.run.map((st,i)=>`<li class="rung ${st.result==='won'?'won':'cur'}"><b class="num">${i+1}</b><small class="num">${st.result==='won'?money(st.stake*st.pay):'today'}</small></li>`);
  let proj=M.pending?M.pending.stake*M.pending.pay:M.bank;
  for(let k=0;k<AHEAD;k++){if(k||!M.pending)proj*=2;else proj=proj*2;}
  proj=M.pending?M.pending.stake*M.pending.pay:M.bank;
  for(let k=M.run.length+1;k<=M.run.length+AHEAD;k++){proj*=2;cells.push(`<li class="rung${!M.pending&&k===M.run.length+1?' cur':''}"><b class="num">${k}</b><small class="num">${money(proj)}</small></li>`)}
  let html=`<ol class="rungs" aria-label="This run's rungs, then the next ${AHEAD} at 2× each">${cells.join('')}</ol>`;
  let pick=null;
  if(M.pending){const st=M.pending;
    html+=`<section class="lad"><h3>Rung ${rung} is locked in for ${esc(st.dayLabel||st.date)}</h3>
      <p class="num">${money(st.stake)} on ${st.legs.length} legs at ${(st.price*100).toFixed(1)}¢ pays about <b>${money(st.stake*st.pay)}</b> (${st.pay.toFixed(2)}×) if every leg hits.</p>
      <ul class="legstat">${st.legs.map(l=>{const r=legResult(l);return `<li><span class="ls ${r||'wait'}">${{yes:'Hit',no:'Missed',void:'Voided'}[r]||'Waiting'}</span>${esc(l.desc||nm(l)+' '+l.line+'+ '+lab(l.label))}${r?'':' '+liveTag(l)}${clvText(l)}${r?'':injTag(injOf(D.rows.find(x=>x.ticker===l.ticker)||{}))}</li>`}).join('')}</ul>
      <p class="lf">${RES?`Kalshi's results as of ${esc(RES_AT)}. `:''}This rung marks itself once Kalshi settles every leg (checked each time the page rebuilds, usually every few hours)${st.legs.some(l=>legResult(l)==='void')?'. A voided leg needs you to decide, so mark it yourself':''}. You can also mark it now.</p>
      <div class="slip-acts"><button type="button" class="btn go" id="lwon">Every leg hit</button><button type="button" class="btn" id="llost">A leg missed</button>
      <button type="button" class="btn" id="lslip">Load into slip</button><button type="button" class="btn quiet" id="lundo">Undo lock-in</button></div>
      ${deepParlay(st)}<ol class="deeps">${st.legs.map(deepLeg).join('')}</ol>
</section>`;
  } else if(M.last&&M.last.date===TODAY){
    html+=`<section class="lad"><h3>${M.last.result==='won'?`Rung ${M.run.length} hit${M.last.auto?', marked from Kalshi\u2019s results':''}. Bankroll ${money(M.bank)}.`:`Rung ${M.lostRung} missed${M.last.auto?', marked from Kalshi\u2019s results':''}. Run ${M.runs-1} ended ${M.lostRung===1?'on its first rung':`after ${M.lostRung-1} rung${M.lostRung===2?'':'s'} hit`}.`}</h3>
      <p class="lf">${M.last.result==='won'?'Rung '+(M.run.length+1)+' opens tomorrow with tomorrow’s streaks.':'Run '+M.runs+' starts tomorrow at rung 1 with '+money(M.start)+'.'}</p></section>`;
  } else {
    pick=ladderPick(S.sport);
    const stake=M.won?M.bank:M.start;
    html+=`<section class="lad"><h3>Today's pick for rung ${rung}</h3>`+(pick?`
      <p class="num"><b>${(pick.price*100).toFixed(1)}¢, pays ${pick.pay.toFixed(2)}×</b>. ${pick.legs.length} legs. Season record <b class="rec">${pct(pick.prob)}</b>, Kalshi ${pct(pick.price)}.</p>${recDef()}
      <div class="slip-acts">${M.won?`<span class="num">Stake: your bankroll, ${money(stake)}</span>`:`<label class="aim">Starting stake $<input type="number" id="lstake" min="1" step="1" inputmode="decimal" value="${M.start}" aria-label="Starting stake in dollars"></label>`}
        <span class="num">pays about <b id="lret">${money(stake*pick.pay)}</b></span></div>
      <div class="slip-acts"><button type="button" class="btn go" id="llock">Lock in rung ${rung}</button><button type="button" class="btn" id="lslip">Load into slip</button></div>
      ${deepParlay(pick)}<ol class="deeps">${pick.legs.map(deepLeg).join('')}</ol>
      <p class="lf">Each rung is about a coin flip at Kalshi's prices, and the chance of ${rung+9} rungs in a row is about 1 in ${Math.round(Math.pow(pick.pay,10)).toLocaleString()} from here, before fees. Only stake what you're fine losing.</p>`
      :`<p class="lf">No ${esc(S.sport.toLowerCase())} mix pays between 2× and 2.4× today with every leg's season record beating Kalshi's price by more than its margin of error and the parlay ahead after fees. Passing is part of the plan. Check back after the next update.</p>`)+`</section>`;
  }
  if(L.steps.length){let run=1,k=0;const items=L.steps.map(st=>{k++;const line=`<li class="num"><b>Run ${run}, rung ${k}</b>, ${esc(st.dayLabel||st.date)}: ${money(st.stake)} at ${st.pay.toFixed(2)}×, ${st.result==='won'?'hit':st.result==='lost'?'missed':'waiting'}${st.auto?' (from Kalshi)':''}<br><span class="sub">${st.legs.map(r=>r.desc?esc(r.desc):esc(nm(r))+' '+r.line+'+ '+esc(lab(r.label))).join(', ')}</span></li>`;if(st.result==='lost'){run++;k=0}return line});
    html+=`<details class="lad"><summary>Every rung so far (${L.steps.length})</summary>${ladderRecord(L)}<ol class="hist">${items.reverse().join('')}</ol></details>`}
  $('list').innerHTML=html;
  const redraw=()=>drawLadder(),on=(id,fn)=>{const el=$(id);if(el)el.onclick=fn};
  on('lwon',()=>{M.pending.result='won';saveLadder(L);redraw()});
  on('llost',()=>{if(confirm('Mark this rung as missed? This run ends and the next one starts from your starting stake.')){M.pending.result='lost';saveLadder(L);redraw()}});
  on('lundo',()=>{L.steps.pop();saveLadder(L);redraw()});
  on('lslip',()=>{const legs=(M.pending?M.pending.legs:pick.legs).map(l=>BYKEY.get(l.kind+'|'+l.ticker)).filter(Boolean);
    SLIP=legs.slice(0,MAX_LEGS);DROPPED=0;slipOpen=false;store();syncRows();drawSlip()});
  if($('lstake'))$('lstake').oninput=e=>{const v=parseFloat(e.target.value);if(v>0){L.start=v;saveLadder(L);$('lret').textContent=money(v*pick.pay)}};
  on('llock',()=>{L.steps.push({date:TODAY,dayLabel:D.today,stake:M.won?M.bank:M.start,legs:pick.legs.map(snap),price:pick.price,pay:pick.pay,prob:pick.prob,min:pick.min,result:null});saveLadder(L);redraw();loadResults()});
}
// Track record: what backtest.py found. Every number and claim is read from its output, so a rerun updates the page.
function ladderReplay(){const l=BT.ladder,day=d=>new Date(d+'T12:00:00').toLocaleDateString([],{month:'short',day:'numeric'});
  return `We replayed this ladder on ${l.league} lines from ${day(l.from)} to ${day(BT.to)}. It hit ${l.hit} of ${l.rungs} rungs. The season records promised about ${Math.round(l.promised)}, and Kalshi’s prices implied about ${Math.round(l.priced)}. The longest run was ${l.longest} rung${l.longest===1?'':'s'}.`}
function drawTrack(){
  const [n,,ask,hit,ret,lo,hi]=BT.all,e=BT.edge,p0=x=>Math.round(x*100)+'%',p1=x=>(x*100).toFixed(1)+'%',c0=x=>Math.round(x*100)+'¢',num=x=>x.toLocaleString();
  const sg=x=>(x>=0?'+':'\u2212')+Math.abs(x*100).toFixed(1)+'%',day=d=>new Date(d+'T12:00:00').toLocaleDateString([],{month:'long',day:'numeric'});
  const row=(label,g)=>`<tr><th scope="row">${label}</th><td>${num(g[0])}</td><td>${c0(g[2])}</td><td>${p0(g[3])}</td><td class="${g[5]>0?'up':g[6]<0?'dn':''}"><b>${sg(g[4])}</b><small>${sg(g[5])} to ${sg(g[6])}</small></td></tr>`;
  const groups=[...[...BT.streak,...BT.price].map(g=>g.slice(2)),...(BT.leagues.length>1?BT.leagues.map(g=>g.slice(1)):[])],won=groups.filter(g=>g[5]>0).length;
  const bar=(label,x,cls)=>`<div class="tb ${cls}"><span>${label}</span><i><b style="width:${(x*100).toFixed(1)}%"></b></i><em class="num">${p0(x)}</em></div>`;
  $('count').innerHTML='';$('list').className='trk';
  $('list').innerHTML=`<section><h2>${hi<0?'Not by themselves':lo>0?'So far, yes':'Too close to call'}</h2>
    <div class="t3 num"><div><b>${p1(hit)}</b><span>of streaks hit</span></div><div><b>${(ask*100).toFixed(1)}¢</b><span>average price</span></div><div><b>${sg(ret)}</b><span>return after fees</span></div></div>
    <p>From ${day(BT.from)} to ${day(BT.to)} this page would have listed <b class="num">${num(n)}</b> ${BT.leagues.map(l=>l[0]).join(', ').replace(/, ([^,]*)$/,' and $1')} player streaks with a price. Buying every one would have ${ret<0?'lost':'made'} ${p1(Math.abs(ret))} after Kalshi's fee.${lo>0?'':` A streak is public, so by the time you see it, it's already in the price.`}</p></section>
    ${e?`<section><h2>${e[3]-e[2]<.03?'When the record beats the price, believe the price':'When the record beats the price'}</h2>
    ${bar('Season record said',e[1],'a')}${bar('Kalshi’s price said',e[2],'b')}${bar('They hit',e[3],'c')}
    <p>On <b class="num">${num(e[0])}</b> of those lines the season record sat well above Kalshi's price. They look like the best bets on the page, and they hit ${Math.abs(e[3]-e[2])<.03?'about as often as the price said':e[3]>e[2]?'more often than the price said':'less often than the price said'}.</p></section>`:''}
    <section><h2>Which streaks cost least</h2>${BT.leagues.length>1?`<div class="tw"><table class="num"><thead><tr><th>League</th><th>Lines</th><th>Price</th><th>Hit</th><th>Return</th></tr></thead><tbody>${BT.leagues.map(([l,...g])=>row(l,g)).join('')}</tbody></table></div>`:''}
    <div class="tw"><table class="num"><thead><tr><th>Games in a row</th><th>Lines</th><th>Price</th><th>Hit</th><th>Return</th></tr></thead><tbody>
    ${BT.streak.map(([a,b,...g])=>row(b>99?`${a}+`:a===1?`Up to ${b-1}`:`${a} to ${b-1}`,g)).join('')}</tbody></table></div>
    <div class="tw"><table class="num"><thead><tr><th>Asking price</th><th>Lines</th><th>Average</th><th>Hit</th><th>Return</th></tr></thead><tbody>
    ${BT.price.map(([a,b,...g])=>row(`${Math.round(a*100)} to ${b>=1?99:Math.round(b*100)-1}¢`,g)).join('')}</tbody></table></div>
    <p>${won?`${won} of these groups made money by more than luck would explain.`:'None of these groups made money by more than luck would explain.'} Returns are after fees. The small numbers show the range the true return could sit in, since a few weeks is a small sample.</p></section>
    ${BT.ladder?`<section><h2>The ladder, replayed</h2>${bar('Records promised',BT.ladder.promised/BT.ladder.rungs,'a')}${bar('Prices implied',BT.ladder.priced/BT.ladder.rungs,'b')}${bar('Rungs that hit',BT.ladder.hit/BT.ladder.rungs,'c')}<p class="num">${ladderReplay()}</p></section>`:''}
    <section><h2>Can we do better than Kalshi's price?</h2>
    <p>${BT.adds[2]<0&&BT.adds[3]>0?`Not so far. We added the season record to the asking price and tested the mix on days it had never seen. Its predictions were no more accurate (an error of ${BT.adds[1].toFixed(3)} with the record, ${BT.adds[0].toFixed(3)} without).`:BT.adds[3]<=0?`A little. Adding the season record to the asking price made predictions slightly more accurate on days it had never seen (an error of ${BT.adds[1].toFixed(4)}, down from ${BT.adds[0].toFixed(4)}).`:'No. Adding the season record to the asking price made predictions worse on days it had never seen.'} So this page shows you how similar lines did, and doesn't tell you to take or pass.</p>
    ${(()=>{const t=BT.streak,p=BT.price,long=t[t.length-1][6]>t[0][6],dear=p[p.length-1][8]<0;return long||dear?`<p>If you bet anyway, cost is the one thing you control. ${long?`Streaks of ${t[t.length-1][0]} or more games returned ${sg(t[t.length-1][6])}, against ${sg(t[0][6])} for the shortest ones. `:''}${dear?`Paying ${Math.round(p[p.length-1][0]*100)}¢ or more was poor value: ${sg(p[p.length-1][6])}.`:''}</p>`:''})()}</section>
    <section><h2>What this doesn't cover</h2><ul>
    <li>Tested so far: ${BT.leagues.map(l=>`${num(l[1])} ${l[0]} player lines`).join(', ')}${BT.lines?`, and ${BT.lines.leagues.map(l=>`${num(l[1])} ${l[0]}`).join(', ')} team lines`:''}. Not tested yet: ${(()=>{const has=(t,x)=>t&&t.some(l=>l[0]===x),US=['NBA','NFL','NHL'],p=US.filter(x=>!has(BT.leagues,x)),t=US.filter(x=>!has(BT.lines&&BT.lines.leagues,x)&&!p.includes(x));return [...p,...(t.length?[t.join(' and ')+' team lines']:[]),'soccer','head-to-head streaks'].join(', ')})()}.</li>
    <li>Prices are Kalshi's last hourly quote before each game. What you pay depends on when you buy, and on the prices this page shows being hours old.</li>
    <li>Injury news isn't in the test, because past injury reports aren't published.</li>
    <li>Past results don't decide future ones. The code and method are in <a href="https://github.com/Kingmike3608/kalshi-streaks/blob/main/backtest.py" target="_blank" rel="noopener">backtest.py</a>.</li></ul></section>`}
function drawLongs(rows){
  const priced=rows.filter(r=>r.ask&&r.ask<1).length;
  const aim=parseFloat(AIM),targets=[...LONG_TARGETS];
  if(aim>=10&&!targets.includes(aim))targets.push(aim);
  targets.sort((x,y)=>x-y);
  $('count').innerHTML=`<span>Built from ${priced} streak${priced===1?'':'s'} with a YES price</span><label class="aim">Aim for <input type="number" id="aim" min="10" step="1" inputmode="numeric" value="${esc(AIM)}" placeholder="25" aria-label="Custom target payout, 10 or more">×</label>`;
  $('aim').onchange=e=>{AIM=e.target.value;drawLongs(rows);$('aim').focus()};
  $('list').className='longs';
  $('count').insertAdjacentHTML('beforeend',recDef());
  const sugs=targets.map(T=>({T,s:priced>=2?suggestLong(rows,T):null}));
  $('list').innerHTML=sugs.map(({T,s},i)=>s?`<section class="long">
    <div class="lh"><div class="x num">${fmtX(T)}</div><div class="pr num"><b>${(s.price*100).toFixed(2)}¢</b><small>pays ${s.pay.toFixed(1)}×</small></div><button type="button" class="btn go" data-s="${i}">Use this</button></div>
    <ol class="ll">${s.legs.map(r=>`<li><span class="sn num">${r.streak}</span><div style="min-width:0"><div class="who">${logo(r.logo,r.team)}<span>${esc(nm(r))}</span></div>
      <div class="sub">${r.line}+ ${esc(lab(r.label))}, ${esc(r.team)} vs ${esc(r.opp)}${S.league==='All'?', '+esc(r.league):''}</div><div class="sub why1">${reason(r)}</div></div><span class="c num">${cents(r.ask)}¢</span></li>`).join('')}</ol>
    <p class="lf num">${(()=>{const q=parlayMath(s.legs);return q.known?`Season record <b class="rec">${pctS(q.p)}</b>${q.p>0?`, about 1 in ${Math.max(1,Math.round(1/q.p))}`:''}. `:''})()}Kalshi ${pctS(s.price)}, about 1 in ${Math.round(s.pay)}. ${s.legs.length} legs, shortest streak ${s.min} games.${TRUTH?' '+TRUTH:''}</p></section>`
    :`<section class="long none"><div class="lh"><div class="x num">${fmtX(T)}</div><p>No mix of up to 10 of these streaks pays between ${fmtX(T)} and ${fmtX(+(T*1.25).toFixed(1))}.</p></div></section>`).join('');
  $('list').querySelectorAll('button[data-s]').forEach(b=>b.onclick=()=>{SLIP=sugs[+b.dataset.s].s.legs.slice(0,MAX_LEGS);DROPPED=0;slipOpen=true;store();syncRows();drawSlip()});
}
const n1=v=>Number.isInteger(v)?v:v.toFixed(1);
function bar(t,lo,hi,line){
  const x=v=>((v-lo)/(hi-lo||1)*100).toFixed(2)+'%';
  if(!t.total)return '<div class="range"><div class="track"></div></div>';
  return `<div class="range" role="img" aria-label="Game totals over the last ${t.n}: low ${t.total.min}, average ${n1(t.total.avg)}, high ${t.total.max}${line!=null?`, Kalshi line ${line-0.5}`:''}">
    <div class="track"></div><div class="span" style="left:${x(t.total.min)};width:calc(${x(t.total.max)} - ${x(t.total.min)})"></div>
    <div class="avg" style="left:${x(t.total.avg)}"></div>${line!=null?`<div class="ln" style="left:${x(line-0.5)}"></div>`:''}
    <span class="lo num" style="left:${x(t.total.min)}">${t.total.min}</span><span class="hi num" style="left:${x(t.total.max)}">${t.total.max}</span></div>`}
function newsPanel(g){const soccer=sportOf(g.league)==='Soccer',inj=INJ_LEAGUES.has(g.league),day=gday(g),started=Date.parse(g.date)<Date.now();
  const lists=g.teams.map(t=>(t.inj||[]).map(i=>injNow(i,day)));
  const out=lists.flat().filter(i=>i.lvl!=='q').length,maybe=lists.flat().filter(i=>i.lvl==='q').length;
  const xi=g.teams.filter(t=>t.xi).length,gl=g.teams.filter(t=>t.goalie).length;
  const sum=[soccer?(xi?'lineups posted':started?'':'lineups not posted yet'):'',g.league==='NHL'?(gl?'starting goalies':'goalies not announced'):'',
    inj?`${out} out${maybe?`, ${maybe} may play`:''}`:''].filter(Boolean).join(', ');
  const side=(t,list)=>{const fr=list.filter(fresh),old=list.filter(i=>!fresh(i));
    return `<div><h5>${esc(t.name)}</h5>
    ${g.league==='NHL'?`<p>Goalie: ${t.goalie?`<b>${esc(t.goalie.name)}</b>, ${t.goalie.ok?'confirmed':'expected'}`:'not announced yet'}</p>`:''}
    ${soccer?(t.xi?`<p class="xi"><b>${esc(t.xi.f||'Starting XI')}</b>: ${esc(t.xi.xi.map(p=>p[0]).join(', '))}</p>`:started?'<p>Kicked off before this page last checked lineups.</p>':'<p>Starting XI not posted yet. ESPN usually has it about an hour before kickoff.</p>'):''}
    ${inj?(list.length?`<ul>${[...fr,...old].map(i=>`<li>${injTag(i)}<b>${esc(i.name)}</b><small>${esc([i.pos,i.why,i.ret&&i.lvl!=='q'?'due back '+md(i.ret):''].filter(Boolean).join(', '))}${fresh(i)?', new this week':''}</small>${fresh(i)&&i.note?`<span class="nt">${esc(i.note)}</span>`:''}</li>`).join('')}</ul>`:'<p>Nobody on the injury report.</p>'):''}
    </div>`};
  return `<details class="news"><summary>Lineups and injuries<small>${esc(sum)}</small></summary><div class="nw">${g.teams.map((t,k)=>side(t,lists[k])).join('')}</div>
    <p class="lf">${soccer?'ESPN doesn’t publish injury reports for soccer, so check team news before kickoff. ':g.league==='NBA'?'NBA starters are announced about 30 minutes before tip-off, after most updates of this page. ':g.league==='NFL'?'NFL inactives come out about 90 minutes before kickoff. ':''}From ESPN, as of ${esc(D.built)}.</p></details>`}
function drawGames(){
  const games=D.games.filter(g=>(S.league==='All'||g.league===S.league)&&matchQ(...g.teams.flatMap(t=>[t.name,t.abbr])));
  $('count').innerHTML=`<span>${games.length} game${games.length===1?'':'s'}</span><span>${games.filter(g=>g.line!=null).length} with a Kalshi total</span>`;
  $('list').className='games';
  $('list').innerHTML=games.length?games.map(g=>{
    const vals=g.teams.flatMap(t=>t.total?[t.total.min,t.total.max]:[]).concat(g.line!=null?[g.line-0.5]:[]);
    const lo=Math.min(...vals),hi=Math.max(...vals),pad=(hi-lo)*0.08||1;
    const when=new Date(g.date).toLocaleString([],{weekday:'long',hour:'numeric',minute:'2-digit'});
    return `<section class="game">
    <div class="gh"><div><div class="match">${logo(g.teams[0].logo,g.teams[0].abbr)}${esc(g.teams[0].abbr)}<span class="vs">vs</span>${logo(g.teams[1].logo,g.teams[1].abbr)}${esc(g.teams[1].abbr)}</div>
      <div class="when">${esc(g.league)}, ${when} ${liveTag({eid:g.eid,league:g.league,t0:g.date,game:g})}</div></div>
      <div class="k num">${g.line!=null?`<div>Kalshi: over <b>${g.line-0.5}</b> at YES ${cents(g.ask)}¢</div>`:'<div>No Kalshi total yet</div>'}${g.proj!=null?`<div>Our projection ${n1(g.proj)}</div>`:''}</div></div>
    ${g.teams.map(t=>`<div class="side"><div><div class="nm">${esc(t.name)}</div><div class="sa num">${t.scored?`scores ${n1(t.scored.avg)}, allows ${n1(t.allowed.avg)}`:'no recent games'}</div></div>
      ${bar(t,lo-pad,hi+pad,g.line)}
      <div class="over num">${g.line!=null&&t.n?`<b>${t.over}</b><span class="sa"> of ${t.n} over</span>`:`<span class="sa">${t.n?'last '+t.n:''}</span>`}</div></div>`).join('')}
    <div class="legend"><span><i class="s"></i>lowest to highest total, last ${g.teams[0].n||10}</span><span><i class="a"></i>average</span>${g.line!=null?'<span><i class="l"></i>Kalshi line</span>':''}</div>${newsPanel(g)}</section>`}).join('')
    :`<div class="empty">${S.q?`No games match “${esc(S.q)}”.`:'No games in this window.'}</div>`;
}
$('q').value=S.q; $('sort').value=S.sort;
addEventListener('hashchange',()=>{Object.assign(S,{kind:'form',league:'All',tab:'',q:'',sort:'streak',sport:''},Object.fromEntries(new URLSearchParams(location.hash.slice(1))));
  $('q').value=S.q;$('sort').value=S.sort;draw()});
$('q').oninput=e=>{S.q=e.target.value;draw()};
$('sort').onchange=e=>{S.sort=e.target.value;draw()};
$('foot').textContent=`Updated ${D.built}. Recent form counts this season's most recent games in a row at or above the Kalshi line. Head to head counts the most recent meetings in a row with today's opponent over the last three seasons, playoffs included. Each row shows the highest line that qualifies. Soccer streaks use Kalshi team-goal and match-goal lines, which Kalshi lists a few days before kickoff. Each sport has its own ladder challenge, which picks from streaks, winners, spreads, game totals and team totals using each market's record this season against Kalshi's price, stakes it each day and rolls the payout into the next rung until one misses, then starts again; each rung marks itself from Kalshi's public settlement results (checked each time the page rebuilds, usually every few hours), or you can mark it yourself, and it is saved in this browser. Pick reasons use each streak's last 10 games, its hit rate this season and its record against today's opponent. Pricing follows "The Quantitative Edge in Sports Pricing" by @holyliquidd: each price is the hit rate it needs to break even; payouts take off Kalshi's standard fee (7% × price × (1 − price)); the ladder only uses legs whose season record beats the price by more than one standard error; and each ladder leg's price at lock-in is compared with the last price this page saw before the start. The Track record tab replays this page day by day against Kalshi's settled markets, and the notes on past lines like each streak come from it. Injuries come from ESPN's NBA, NHL and NFL injury reports, along with NHL starting goalies and soccer starting lineups (posted about an hour before kickoff), all as of the last update: suggested parlays and longshots leave out players listed out or doubtful, and the ladder leaves out anyone on the report. Longshots use recent-form streaks, one leg per player and up to 10 legs, paying up to 25% over each target: the search starts with only the longest streaks and lets shorter ones in until the target can be reached, then takes the fewest legs. Club competitions count each team's games in that competition and its home league; international competitions count every national-team match. Games shows each team's last 10 games: the bar runs from the lowest to the highest game total with the average marked, and the projection blends each side's scoring with what the other side allows. "Pays" is 1 divided by the YES price, before fees. None of this is a prediction.`;
draw();
drawSlip();
loadResults();setInterval(loadResults,15*60*1000);
// First-visit tour: points at real parts of the page, one step at a time. Seen once per browser; the link replays it.
const TOUR=[
  {t:'Welcome to 100% Streaks',b:'This page checks Kalshi player and team lines for upcoming games against real results, and lists the ones that have hit in every recent game. It rebuilds a few times a day (the time is at the top), so check Kalshi for the current price. Scores and stats update live while games are on.'},
  {el:()=>document.querySelector('.row'),t:'Reading a row',b:'The big number is how many games in a row the line has hit, drawn again as tally marks. Tap the name for the full breakdown: every recent game, the matchup, and how past lines like it did. On the right is Kalshi\u2019s YES price and what it pays. A red OUT or grey GTD tag next to a name is from the injury report. Add puts it in your parlay slip at the bottom of the page; the arrow opens it on Kalshi.'},
  {el:()=>$('kind'),t:D.bt?'Six views':'Five views',b:'Recent form counts this season. Head to head counts games against today\u2019s opponent. Games compares each team\u2019s scoring with Kalshi\u2019s total and lists lineups and injuries. Longshots builds parlays paying 10\u00d7 and up. Ladder is a daily 2\u00d7 challenge.'+(D.bt?' Track record shows whether streaks like these have beaten Kalshi\u2019s prices.':'')},
  {el:()=>$('tabs'),t:'Narrow it down',b:'Pick a league, then a stat, or search for a player or team. You can sort by streak length, line or price.'},
  {el:()=>{const q=$('qp');return q&&!q.hidden&&q.innerHTML?q:null},t:'Ready-made parlays',b:'Suggested parlays near 1.5\u00d7, 2\u00d7, 3\u00d7 and 5\u00d7 are built from the streaks on screen. Tap Why to see the reasons, or Use this to load one into your slip.'},
  {el:()=>$('kind').children[4],t:'The ladder challenge',b:'One ladder per sport. Each day it picks a parlay paying about 2\u00d7 and explains every leg: its last 10 games, its record this season and how that compares with Kalshi\u2019s price. Win, and the payout rides on the next rung.'},
  {t:'Before you bet',b:'Streaks are past results, not predictions, and Kalshi\u2019s prices already count them. Prices are before fees. Injury tags and lineups come from ESPN as of the last update, so check the news right before you bet. You can replay this tour from the link under the title.'}];
let TI=0,tourBack=null;
function tourShow(i){
  const steps=TOUR.filter(st=>!st.el||st.el());TI=Math.max(0,Math.min(i,steps.length-1));const st=steps[TI],el=st.el&&st.el();
  $('tstep').textContent=`${TI+1} of ${steps.length}`;$('tourT').textContent=st.t;$('tourB').textContent=st.b;
  $('tback').hidden=TI===0;$('tnext').textContent=TI===steps.length-1?'Start exploring':'Next';
  const spot=$('spot'),card=$('tcard');
  if(el){el.scrollIntoView({block:'center',behavior:'instant'});const pad=6,bar=document.querySelector('.bar');
    let lim=innerHeight;
    if(innerWidth<=640){ // the card sits at the bottom on phones: fit the target into the space above it
      lim=innerHeight-12-card.offsetHeight-14;
      if(!bar.contains(el)){const top=bar.getBoundingClientRect().bottom+pad+4,r0=el.getBoundingClientRect();
        const want=r0.height<=lim-pad-top?lim-pad-r0.height:top;document.documentElement.scrollTop+=r0.top-want}}
    const r=el.getBoundingClientRect(),bottom=Math.min(r.bottom+pad,lim);
    spot.className='spot';Object.assign(spot.style,{left:r.left-pad+'px',top:Math.max(0,r.top-pad)+'px',width:r.width+pad*2+'px',height:Math.max(0,bottom-Math.max(0,r.top-pad))+'px'});
    const below=r.bottom+pad+14,ch=card.offsetHeight||220;
    card.style.top=(below+ch<innerHeight?below:Math.max(12,r.top-pad-14-ch))+'px';
    card.style.left=Math.max(12,Math.min(r.left,innerWidth-card.offsetWidth-12))+'px';
  }else{spot.className='spot none';spot.removeAttribute('style');
    card.style.top=Math.max(12,(innerHeight-(card.offsetHeight||220))/2)+'px';card.style.left=Math.max(12,(innerWidth-card.offsetWidth)/2)+'px'}
  card.focus()}
function tourOpen(){tourBack=document.activeElement;$('tour').hidden=false;document.body.style.overflow='hidden';tourShow(0);requestAnimationFrame(()=>tourShow(0))}
function tourClose(){$('tour').hidden=true;document.body.style.overflow='';try{localStorage.setItem('streaks-tour-seen','1')}catch(e){}
  if(tourBack&&tourBack.focus)tourBack.focus()}
$('tourgo').onclick=tourOpen;
$('tnext').onclick=()=>{const n=TOUR.filter(st=>!st.el||st.el()).length;TI>=n-1?tourClose():tourShow(TI+1)};
$('tback').onclick=()=>tourShow(TI-1);
$('tskip').onclick=tourClose;
addEventListener('keydown',e=>{if($('tour').hidden)return;
  if(e.key==='Escape')tourClose();else if(e.key==='ArrowRight')$('tnext').click();else if(e.key==='ArrowLeft'&&TI>0)tourShow(TI-1);
  else if(e.key==='Tab'){const f=[...$('tcard').querySelectorAll('button:not([hidden])')];const i=f.indexOf(document.activeElement);
    if(e.shiftKey&&i<=0){e.preventDefault();f[f.length-1].focus()}else if(!e.shiftKey&&i===f.length-1){e.preventDefault();f[0].focus()}}});
addEventListener('resize',()=>{if(!$('tour').hidden)tourShow(TI)});
let seen=false;try{seen=!!localStorage.getItem('streaks-tour-seen')}catch(e){}
if(!seen&&!D.sample)setTimeout(tourOpen,400);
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
            r = rows[-1]
            r["bid"] = round(max(0, r["ask"] - rnd.choice([0.01, 0.02, 0.03])), 2) if r["ask"] else 0
            vals = [r["line"] + rnd.randint(0, 6) for _ in range(r["streak"])] + [max(0, r["line"] - rnd.randint(1, 4))]
            vals += [r["line"] + rnd.randint(-3, 6) for _ in range(8)]
            r["an"] = analysis(vals, r["line"], [r["line"] + rnd.randint(-2, 5) for _ in range(rnd.randint(0, 6))])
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
    for i, (league, unit) in enumerate([("NBA", "points"), ("NBA", "points"), ("NHL", "goals"), ("NFL", "points"),
                                         ("EPL", "goals"), ("NHL", "goals"), ("NFL", "points"), ("EPL", "goals")]):
        t, o = rnd.sample(teams, 2)
        need = rnd.choice([1, 3, 5]) if unit == "points" else 1
        vals = [need + rnd.randint(-4, 9) for _ in range(14)]
        rows.append(dict(kind="game", league=league, tab="Spread", name=t[1], team=t[0], opp=o[0], logo="", label="win margin",
                         line=need, streak=streak(vals, need), ticker=f"KXSAMPLESPREAD-{i}", ask=rnd.choice([0.55, 0.62, 0.7, 0.78]),
                         is_team=True, day="2026-12-13", desc=f"{t[1]} to win by {need}+ {unit}", an=analysis(vals, need, vals[:2])))
    hurt = [dict(lvl="o", st="Out", why="left ankle", ret="2026-12-20", date="2026-12-12", note="Sample: will miss at least a week."),
             dict(lvl="q", st="Game-time decision", why="knee", ret="2026-12-13", date="2026-12-13", note="Sample: a game-time call."),
             dict(lvl="d", st="Doubtful", why="illness", ret="", date="2026-12-11", note="")]
    for r, i in zip([r for r in rows if r["league"] in ("NBA", "NFL") and r["kind"] == "form"][:3], hurt):
        r["inj"] = i
    for g in games:
        for k, t in enumerate(g["teams"]):
            if g["league"] == "NHL":
                t["goalie"] = dict(name=f"Sample Goalie {k + 1}", ok=k == 0)
            elif g["league"] == "EPL" and g["line"]:
                t["xi"] = dict(f="4-3-3", xi=[[f"S. Player{n}", "M"] for n in range(11)])
            elif g["league"] == "NBA":
                t["inj"] = [dict(id=str(k), name=f"Sample Injured {k}", pos="G", **i) for i in hurt[k:]]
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
    assert quote({"yes_ask_dollars": "1.0000", "yes_bid_dollars": "0.9000"}) == dict(ask=0, bid=0.9)  # nobody selling
    assert quote({"yes_ask_dollars": "0.8400", "yes_bid_dollars": "0.8200"}) == dict(ask=0.84, bid=0.82)
    assert analysis([30, None, 25.0, 31.5], 26, [27, 20]) == dict(vals=[30, 25, 31.5], hits=2, n=3, avg=28.8, vs=[1, 2])
    assert analysis([5, None, 7], 6, labels=[["A"], ["B"], ["C"]])["g"] == [["A"], ["C"]]  # labels follow their values
    assert logo_key("https://a.espncdn.com/i/teamlogos/nfl/500/cin.png") == "nfl/500/cin.png" and md("2026-12-03T18:00Z") == "12/3"
    assert md("2026-12-27T00:30Z") == "12/26" and md("2026-12-27") == "12/27" and md("") == ""
    today = datetime(2026, 12, 13).date()
    watch, results = merge_watch(dict(watch={"OLD": "2026-12-01", "KEEP": "2026-12-10"}, results={"OLD": "yes", "KEEP": "no"}),
                                 ["KEEP", "NEW"], today)
    assert watch == {"KEEP": "2026-12-10", "NEW": "2026-12-13"} and results == {"KEEP": "no"}
    now = datetime(2026, 12, 13, 20, tzinfo=timezone.utc)
    rows = [dict(ticker="KEEP", ask=0.6, t0="2026-12-13T19:00Z"), dict(ticker="NEW", ask=0.55, t0="2026-12-13T23:00Z")]
    assert closing_prices(dict(close={"KEEP": 0.58, "OLD": 0.4}), rows, watch, now) == {"KEEP": 0.58, "NEW": 0.55}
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


RESULTS_DAYS = 8  # how long a ladder-eligible market is followed until Kalshi settles it


def merge_watch(prev, tickers, today):
    """Add today's ladder-eligible tickers to the follow list and drop anything first seen RESULTS_DAYS ago."""
    watch = {t: d for t, d in (prev.get("watch") or {}).items() if d >= str(today - timedelta(days=RESULTS_DAYS))}
    for t in tickers:
        watch.setdefault(t, str(today))
    results = {t: r for t, r in (prev.get("results") or {}).items() if t in watch}
    return watch, results


def closing_prices(prev, rows, watch, now):
    """Last YES ask seen before each followed market's game started (builds run a few times a day, so it can be hours early).
    Compared with the price a ladder leg was locked at, it shows whether the market moved toward the pick."""
    close = {t: v for t, v in (prev.get("close") or {}).items() if t in watch}
    for r in rows:
        t0 = r.get("t0")
        if r["ticker"] in watch and r["ask"] and t0 and datetime.fromisoformat(t0.replace("Z", "+00:00")) > now:
            close[r["ticker"]] = r["ask"]
    return close


def update_results(rows, today, prev):
    """Settlement of every market the ladder could have picked, so the page can mark rungs by itself.
    Public market data: no account or key involved. Each ticker is looked up once its game date has passed,
    until Kalshi reports a result: "yes", "no", or "void" when it finalized without one."""
    eligible = [r["ticker"] for r in rows if r["kind"] in ("form", "game") and 0.3 <= r["ask"] <= 0.97
                and r.get("an", {}).get("n", 0) >= LADDER_MIN_GAMES]
    watch, results = merge_watch(prev, eligible, today)
    due_now = [t for t in watch if t not in results and (event_date(t) or today) <= today]
    for i in range(0, len(due_now), 100):
        for m in get(f"{KALSHI}/markets?tickers={','.join(due_now[i:i + 100])}&limit=1000").get("markets", []):
            res = (m.get("result") or "").lower()
            if res in ("yes", "no"):
                results[m["ticker"]] = res
            elif m.get("status") in ("finalized", "settled"):
                results[m["ticker"]] = "void"
    close = closing_prices(prev, rows, watch, datetime.now(timezone.utc))
    print(f"results: following {len(watch)} markets, {len(results)} settled ({len(due_now)} checked), "
          f"{len(close)} pre-game prices", file=sys.stderr)
    return dict(updated=datetime.now(ZoneInfo("America/New_York")).strftime("%b %-d, %-I:%M %p ET"),
                results=results, watch=watch, close=close)


def previous_results(path):
    """Last run's results.json: from RESULTS_URL (the live site, since each CI run starts empty), else the local file."""
    import os
    url = os.environ.get("RESULTS_URL")
    try:
        if url:
            return get(url)
    except Exception as e:
        print(f"results: no previous file at {url} ({e})", file=sys.stderr)
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return {}


def write(out=OUT, results_path=None):
    wait_for_network()
    now = datetime.now(ZoneInfo("America/New_York"))
    rows, games = build(now.date())
    if results_path:  # a failure here only means rungs aren't marked this hour
        try:
            data = update_results(rows, now.date(), previous_results(results_path))
            Path(results_path).write_text(json.dumps(data, separators=(",", ":")))
        except Exception as e:
            print(f"results: not updated ({type(e).__name__}: {e})", file=sys.stderr)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(render(rows, games, now.date(), now.strftime("%b %-d, %-I:%M %p ET")))
    tmp.replace(out)  # swap in whole, so a reader never sees a half-written page
    return sum(r["kind"] != "game" for r in rows)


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
        results = Path(sys.argv[sys.argv.index("--results") + 1]) if "--results" in sys.argv else None
        print(f"{datetime.now():%Y-%m-%d %H:%M} wrote {out} ({write(out, results)} streaks)")
    except RuntimeError as e:  # offline: the next check retries
        print(f"{datetime.now():%Y-%m-%d %H:%M} not rebuilt: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
