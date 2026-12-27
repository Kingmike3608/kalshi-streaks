"""Do streaks beat Kalshi's price? Replays this page's own rules against settled markets.

For every past day it rebuilds the rows the page would have listed (the same functions, using only games
played before that day), looks up Kalshi's last quote before the start, and compares the season record, the
price and what happened. The page's Track record tab and its "lines like this" notes come from here.

    python backtest.py props NBA         # player streaks (NBA, NHL or NFL)
    python backtest.py lines NBA         # the ladder's winners, spreads, totals and team totals
    python backtest.py page              # combine what's saved into backtest.json for the page

Slow by design: Kalshi's public API allows about six market-list calls every few seconds, so a full league
takes 10 to 20 minutes. Everything is saved under backtest/ as it goes, and a rerun only fetches what's new.
Needs numpy for the report. No account or key.
"""
import collections
import json
import math
import random
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import streaks

DIR = Path(__file__).with_name("backtest")
FEE = 0.07


def kalshi(path, tries=40):
    """GET from Kalshi, paced by the rate-limit headers it sends."""
    req = urllib.request.Request(streaks.KALSHI + path, headers={"User-Agent": "streaks/1.0"})
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                d, h = json.load(r), r.headers
                left, cost = float(h.get("x-ratelimit-remaining") or 1e9), float(h.get("x-ratelimit-cost") or 0)
                if left < cost * 1.2:
                    time.sleep(min(15, float(h.get("x-ratelimit-reset") or 0) + 0.05))
                return d
        except urllib.error.HTTPError as e:
            if e.code != 429 or i == tries - 1:
                raise
            time.sleep(min(15, float(e.headers.get("x-ratelimit-reset") or 2) + 0.1 + random.random() * 0.3))
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i == tries - 1:
                raise
            time.sleep(min(15, 1.5 ** i))


def settled(series, have):
    """Settled markets of a series, newest first, stopping at the first page with nothing new."""
    cursor, out = "", []
    while True:
        d = kalshi(f"/markets?series_ticker={series}&status=settled&limit=1000&cursor={cursor}")
        new = [m for m in d.get("markets", []) if m["ticker"] not in have]
        out += [[series, m["ticker"], m["event_ticker"], m["title"], m.get("yes_sub_title") or "", m.get("floor_strike"),
                 m.get("result"), m.get("settlement_value_dollars")] for m in new]
        cursor = d.get("cursor") or ""
        print(f"  {series}: {len(out)} new", file=sys.stderr)
        if not cursor or not new:
            return out


def load(name, default):
    p = DIR / name
    return json.loads(p.read_text()) if p.exists() else default


def save(name, data):
    DIR.mkdir(exist_ok=True)
    (DIR / name).write_text(json.dumps(data))


def fetch(name, series):
    markets = load(name, [])
    have = {m[1] for m in markets}
    for s in series:
        markets += settled(s, have)
        save(name, markets)
    return markets


def all_teams(cfg):
    d = streaks.get(f"{streaks.ESPN}/{cfg['path']}/teams?limit=100")
    return [dict(id=t["team"]["id"], abbr=t["team"]["abbreviation"], name=t["team"]["displayName"],
                 short=t["team"]["shortDisplayName"]) for t in d["sports"][0]["leagues"][0]["teams"]]


def prop_rows(league):
    """The page's player rows, day by day: the highest line hit in each of the last N games before that day."""
    cfg = streaks.LEAGUES[league]
    markets = fetch(f"{league}-props.json", cfg["series"])
    teams = all_teams(cfg)
    teams += teams[:len(teams) % 2]
    index = streaks.roster_index(cfg["path"], [dict(date="", teams=teams[i:i + 2]) for i in range(0, len(teams), 2)])
    streaks.md = lambda iso: iso  # keep ESPN's full start time in the game labels

    def log(item):
        try:
            return item[0], [(streaks.local_day(g["_g"][2]), g["_g"][2], g) for g in streaks.game_log(cfg["path"], item[1]["id"]) if g["_g"][2]]
        except Exception:  # one missing log shouldn't sink the test
            return item[0], []
    logs = dict(ThreadPoolExecutor(10).map(log, index.items()))
    groups, starts = collections.defaultdict(dict), collections.defaultdict(collections.Counter)
    for series, ticker, event, title, _, _, result, value in markets:
        groups[(streaks.norm(title.split(":")[0].strip()), series, event)][int(ticker.rsplit("-", 1)[1])] = (ticker, result, value)
    for player, _, event in groups:
        for day, iso, _ in logs.get(player, []):
            if day == str(streaks.event_date(event)):
                starts[event][iso] += 1
    rows = []
    for (player, series, event), lines in groups.items():
        day = str(streaks.event_date(event))
        values = [cfg["series"][series][1](g) for d, _, g in logs.get(player, []) if d < day and "Regular Season" in g["_type"]]
        known, options = [v for v in values if v is not None], []
        for line in sorted(lines, reverse=True):  # best line first, as streaks.best_line picks it
            streak = streaks.streak(values, line)
            if streak >= cfg["min_games"]:
                ticker, result, value = lines[line]
                hits = sum(v >= line for v in known)
                options.append(dict(ticker=ticker, streak=streak, n=len(known), rec=(hits + 1) / (len(known) + 2), result=result,
                                    value=float(value or 0)))
        if options and starts[event]:
            rows.append(dict(options[0], day=day, t0=starts[event].most_common(1)[0][0], who=player, kind=series, lower=options[1:]))
    return rows


def line_rows(league):
    """The ladder's team lines with a season record of 60% or better, day by day."""
    cfg = streaks.LEAGUES[league]
    kinds = {f"KX{cfg['code']}{k}": k for k in ("GAME", "TEAMTOTAL", "TOTAL", "SPREAD")}
    markets, teams = fetch(f"{league}-lines.json", kinds), all_teams(cfg)
    history = dict(zip([t["id"] for t in teams], ThreadPoolExecutor(8).map(lambda t: streaks.team_games(cfg["path"], t["id"]), teams)))
    games = {(streaks.local_day(g["date"]), frozenset((tid, g["opp"]))): g["date"] for tid, gs in history.items() for g in gs}
    codes = {m[1].rsplit("-", 1)[1]: m[4] for m in markets if kinds[m[0]] == "GAME" and not m[1].endswith("-TIE")}
    team = {c: streaks.match_team(c, name, teams) for c, name in codes.items()}
    margin = lambda g: g["scored"] - g["allowed"]
    stat = dict(GAME=margin, SPREAD=margin, TOTAL=lambda g: g["total"], TEAMTOTAL=lambda g: g["scored"])
    rows = []
    for series, ticker, event, _, _, strike, result, value in markets:
        kind, pair, day = kinds[series], streaks.game_codes(event, codes), str(streaks.event_date(event))
        if ticker.endswith("-TIE") or not pair or not all(team.get(c) for c in pair):
            continue
        a, b = (team[c]["id"] for c in pair)
        start = games.get((day, frozenset((a, b))))
        code = re.match(r"[A-Z]+", ticker.rsplit("-", 1)[1])
        me = a if kind == "TOTAL" else (team.get(code[0]) or {}).get("id") if code else None
        if not start or me not in (a, b):
            continue
        need = 1 if kind == "GAME" else math.floor(float(strike)) + 1
        past = lambda tid: [stat[kind](g) for g in history[tid] if streaks.local_day(g["date"]) < day]
        mine, theirs = past(me), past(b if me == a else a)
        if min(len(mine), len(theirs) if kind == "TOTAL" else len(mine)) < streaks.LADDER_MIN_GAMES:
            continue
        chance = lambda vals: (sum(v >= need for v in vals) + 1) / (len(vals) + 2)
        rec = (chance(mine) + chance(theirs)) / 2 if kind == "TOTAL" else chance(mine)
        if rec >= 0.6:
            rows.append(dict(ticker=ticker, day=day, t0=start, who=event, kind=kind, streak=streaks.streak(mine, need), n=len(mine),
                             rec=rec, result=result, value=float(value or 0)))
    return rows


def add_prices(name, rows):
    """Kalshi's last hourly YES bid and ask at or before each start time. Kalshi opens extra lines during a game (higher
    ones when a player runs hot). Those have no quote before the start and were never on the page, so the row falls back
    to the next line down, as the page would have shown it; dropping the row instead would drop the good games."""
    prices = load(name, {})
    ts = lambda iso: int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
    while True:
        todo = collections.defaultdict(list)
        for r in rows:
            if r["ticker"] not in prices:
                todo[r["day"]].append((r["ticker"], ts(r["t0"])))
        batches = [day[i:i + 100] for day in todo.values() for i in range(0, len(day), 100)]
        for k, batch in enumerate(batches):
            begin, end = min(t for _, t in batch) - 6 * 3600, max(t for _, t in batch)
            d = kalshi(f"/markets/candlesticks?market_tickers={','.join(t for t, _ in batch)}&start_ts={begin}&end_ts={end}&period_interval=60")
            candles = {m["market_ticker"]: m["candlesticks"] for m in d.get("markets", [])}
            for ticker, start in batch:
                before = [c for c in candles.get(ticker, []) if c["end_period_ts"] <= start and c["yes_ask"].get("close_dollars")]
                prices[ticker] = [float(before[-1]["yes_bid"].get("close_dollars") or 0), float(before[-1]["yes_ask"]["close_dollars"])] if before else None
            if k % 10 == 9 or k == len(batches) - 1:
                save(name, prices)
                print(f"  prices: {k + 1} of {len(batches)} batches", file=sys.stderr)
        late = [r for r in rows if prices[r["ticker"]] is None and r.get("lower")]
        if not late:
            break
        print(f"  {len(late)} lines opened too late, trying the next one down", file=sys.stderr)
        for r in late:
            r.update(r["lower"][0], lower=r["lower"][1:])
    out = []
    for r in rows:
        p = prices[r["ticker"]]
        if p and 0 < p[1] < 1:
            out.append({**{k: v for k, v in r.items() if k != "lower"}, "bid": p[0], "ask": p[1]})
    return out


# ---- report -------------------------------------------------------------------------------------------------
def cost(r):
    return r["ask"] + FEE * r["ask"] * (1 - r["ask"])


def value(r):
    """What one YES contract paid: 1, 0, or Kalshi's refund price when a player sat out."""
    return {"yes": 1.0, "no": 0.0}.get(r["result"], r["value"])


def returned(rows):
    return sum(value(r) - cost(r) for r in rows) / sum(cost(r) for r in rows)


def span(rows, measure, draws=600):
    """95% range, resampling whole days, since one night's lines move together."""
    import numpy as np
    rng, by = np.random.default_rng(7), collections.defaultdict(list)
    for r in rows:
        by[r["day"]].append(r)
    days = list(by.values())
    return [float(x) for x in np.percentile([measure([r for i in rng.integers(len(days), size=len(days)) for r in days[i]])
                                             for _ in range(draws)], [2.5, 97.5])]


def group(rows):
    """[lines, season record, price, hit rate, return after fee, low, high]. Record, price and hit rate cover the lines
    whose player played, so they compare like with like; the return also counts refunds when one sat out."""
    played = [r for r in rows if r["result"] in ("yes", "no")]
    mean = lambda xs: sum(xs) / len(xs)
    return [len(rows), mean([r["rec"] for r in played]), mean([r["ask"] for r in played]), mean([value(r) for r in played]),
            returned(rows), *span(rows, returned)]


def odds(p):
    p = min(.99, max(.01, p))
    return math.log(p / (1 - p))


def fit(x, y):
    """Logistic regression by Newton's method."""
    import numpy as np
    w = np.zeros(x.shape[1])
    for _ in range(40):
        p = 1 / (1 + np.exp(-x @ w))
        w = w + np.linalg.solve((x * (p * (1 - p))[:, None]).T @ x + 1e-6 * np.eye(len(w)), x.T @ (y - p))
    return w


def record_adds(rows):
    """Does the season record improve on the asking price? Ten-fold, whole days held out. Returns the two prediction
    errors (log loss, lower is better) and the 95% range of the difference; a range spanning zero means it adds nothing."""
    import numpy as np
    rng, days = np.random.default_rng(3), sorted({r["day"] for r in rows})
    fold = {d: k % 10 for k, d in enumerate(rng.permutation(days))}
    held, y = np.array([fold[r["day"]] for r in rows]), np.array([value(r) for r in rows])
    price = np.array([[1, odds(r["ask"])] for r in rows])
    both = np.array([[1, odds(r["ask"]), odds(r["rec"])] for r in rows])
    loss = []
    for x in (price, both):
        p = np.zeros(len(y))
        for k in range(10):
            p[held == k] = 1 / (1 + np.exp(-x[held == k] @ fit(x[held != k], y[held != k])))
        loss.append(-(y * np.log(p) + (1 - y) * np.log(1 - p)))
    gap, day = loss[1] - loss[0], np.array([r["day"] for r in rows])
    sums, counts = np.array([gap[day == d].sum() for d in days]), np.array([(day == d).sum() for d in days])
    draws = [(lambda k: sums[k].sum() / counts[k].sum())(rng.integers(len(days), size=len(days))) for _ in range(600)]
    return [float(loss[0].mean()), float(loss[1].mean()), *(float(v) for v in np.percentile(draws, [2.5, 97.5]))]


def summary(rows):
    import numpy as np
    played = [r for r in rows if r["result"] in ("yes", "no")]
    days = sorted({r["day"] for r in rows})
    err = lambda r: math.sqrt(r["rec"] * (1 - r["rec"]) / (r["n"] + 3))
    pick = lambda f: [r for r in rows if f(r)]
    out = {"from": days[0], "to": days[-1], "days": len(days), "all": group(rows),
           # what an asking price has really been worth: log-odds of hitting = cal[0] + cal[1] x log-odds of the ask
           "cal": [float(v) for v in fit(np.array([[1, odds(r["ask"])] for r in played]), np.array([value(r) for r in played]))],
           "adds": record_adds(played),
           "price": [[a, b, *group(g)] for a, b in ((.3, .65), (.65, .75), (.75, .85), (.85, .92), (.92, 1)) if len(g := pick(lambda r: a <= r["ask"] < b)) > 60],
           "streak": [[a, b, *group(g)] for a, b in ((1, 6), (6, 8), (8, 12), (12, 999)) if len(g := pick(lambda r: a <= r["streak"] < b)) > 60]}
    edge = pick(lambda r: r["n"] >= 8 and .3 <= r["ask"] <= .97 and r["rec"] - r["ask"] > err(r))
    if len(edge) > 60:
        out["edge"] = group(edge)
    return out


def replay_ladder(rows):
    """The page's ladder pick for every past day (the same search as ladderPick in streaks.py), and how it did."""
    by, rungs = collections.defaultdict(list), []
    for r in rows:
        by[r["day"]].append(r)
    for day in sorted(by):
        pool, seen = [], collections.Counter()
        good = [r for r in by[day] if r["n"] >= 8 and 1 / 2.4 <= r["ask"] <= .97 and r["rec"] >= .6
                and r["rec"] - r["ask"] > math.sqrt(r["rec"] * (1 - r["rec"]) / (r["n"] + 3))]
        for r in sorted(good, key=lambda r: r["ask"] / r["rec"]):
            who = r["who"].split("-")[1] if r["who"].startswith("KX") else r["who"]  # one leg per game or player
            seen[who] += 1
            if seen[who] <= 2:
                pool.append((r["ask"], math.log(r["rec"]), who, r))
            if len(pool) == 30:
                break
        best, looked = None, 0

        def search(start, legs, used, price, score):
            nonlocal best, looked
            looked += 1
            if looked > 120000:
                return
            if len(legs) >= 2 and price <= .5:
                if math.exp(score) > price + FEE * price * (1 - price) and (best is None or score > best[0] + 1e-9):
                    best = (score, price, legs)
                return
            if len(legs) >= 6:
                return
            for k in range(start, len(pool)):
                ask, rec, who, r = pool[k]
                if who not in used and price * ask >= 1 / 2.4:
                    search(k + 1, legs + [r], used | {who}, price * ask, score + rec)
        search(0, [], frozenset(), 1.0, 0.0)
        if best:
            rungs.append((math.exp(best[0]), best[1], all(value(r) == 1 for r in best[2]), len(best[2])))
    run = longest = 0
    for _, _, hit, _ in rungs:
        run = run + 1 if hit else 0
        longest = max(longest, run)
    return dict(rungs=len(rungs), hit=sum(h for _, _, h, _ in rungs), promised=sum(p for p, _, _, _ in rungs),
                priced=sum(p for _, p, _, _ in rungs), longest=longest, legs=sum(n for *_, n in rungs) / max(1, len(rungs)))


def show(name, s):
    pct = lambda x: f"{x:.1%}"
    row = lambda label, g: print(f"  {label:<26}{g[0]:>6}  record {pct(g[1])}  price {pct(g[2])}  hit {pct(g[3])}  return {g[4]:+.1%}  [{g[5]:+.1%}, {g[6]:+.1%}]")
    print(f"\n{name}: {s['from']} to {s['to']}, {s['days']} days")
    row("every line", s["all"])
    if "edge" in s:
        row("record well above price", s["edge"])
    for a, b, *g in s["price"]:
        row(f"price {a:.2f} to {b:.2f}", g)
    for a, b, *g in s["streak"]:
        row(f"streak {a}+" if b > 99 else f"streak {a} to {b - 1}", g)
    a, b, lo, hi = s["adds"]
    print(f"  prediction error on held-out days: price {a:.4f}, price + season record {b:.4f}, difference [{lo:+.4f}, {hi:+.4f}]")
    print(f"  asks calibrate as {s['cal'][0]:+.3f} + {s['cal'][1]:.3f} x log-odds")


def page():
    """Write backtest.json, which streaks.py puts on the page: the Track record tab and the "lines like this" notes."""
    got = {what: {lg: load(f"{lg}-{what}-rows.json", []) for lg in ("NBA", "NFL", "NHL")} for what in ("props", "lines")}
    merged = {what: [r for rows in by.values() for r in rows] for what, by in got.items()}
    out = dict(summary(merged["props"]), leagues=[[lg, *group(rows)] for lg, rows in got["props"].items() if len(rows) > 60])
    if merged["lines"]:
        s = summary(merged["lines"])
        out["lines"] = {k: s[k] for k in ("from", "to", "days", "all", "edge", "cal", "adds") if k in s}
        out["lines"]["leagues"] = [[lg, *group(rows)] for lg, rows in got["lines"].items() if len(rows) > 60]
    if got["props"]["NBA"] and got["lines"]["NBA"]:  # both halves of the ladder's pool, over the days they share
        first = max(min(r["day"] for r in got[w]["NBA"]) for w in got)
        out["ladder"] = dict(replay_ladder([r for w in got for r in got[w]["NBA"] if r["day"] >= first]), league="NBA", **{"from": first})
        print("ladder:", out["ladder"])
    tidy = lambda x: round(x, 4) if isinstance(x, float) else [tidy(v) for v in x] if isinstance(x, (list, tuple)) else \
        {k: tidy(v) for k, v in x.items()} if isinstance(x, dict) else x
    Path(__file__).with_name("backtest.json").write_text(json.dumps(tidy(out), separators=(",", ":")) + "\n")
    for what, rows in merged.items():
        if rows:
            show(what, summary(rows))


def main():
    if sys.argv[1:] == ["page"]:
        return page()
    what, league = sys.argv[1], sys.argv[2]
    rows = {"props": prop_rows, "lines": line_rows}[what](league)
    print(f"{league} {what}: {len(rows)} rows rebuilt", file=sys.stderr)
    rows = add_prices(f"{league}-{what}-prices.json", rows)
    save(f"{league}-{what}-rows.json", rows)
    show(f"{league} {what}", summary(rows))


if __name__ == "__main__":
    main()
