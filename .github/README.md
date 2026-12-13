# 100% Streaks

A daily page of Kalshi player-prop and goal-line streaks for the NBA, NHL, NFL, EPL, La Liga, Ligue 1 and MLS, club competitions (Champions League, Europa League, Conference League, domestic cups, Libertadores and more) and international soccer (World Cup, Nations League, AFCON, friendlies and more), plus a Games view with each team's last-10 scoring ranges next to Kalshi's game total.

`streaks.py` pulls open markets from Kalshi's public API and game logs from ESPN, then writes a single HTML page. A GitHub Action rebuilds it every hour from 09:17 to 23:17 UTC, and on every push to main, and publishes it on GitHub Pages.

```bash
python3 streaks.py             # build streaks.html locally (Python 3.9+, no extra libraries)
python3 streaks.py --selftest  # check the streak math
python3 streaks.py --sample    # write sample.html with made-up data to test the layout offline
```

Suggested parlays near 1.5×, 2×, 3× and 5× sit above the list, built from the streaks on screen: 2 to 6 legs, one per player, paying up to 20% over the target, with the longest shortest-streak preferred. The **Longshots** tab does the same for 10×, 20×, 50×, 100× or any target you type, with up to 10 legs: it starts from the longest streaks and lets shorter ones in only as far as the target needs. The **Ladder** tab runs one challenge per sport (basketball, hockey, football, soccer): a parlay paying about 2× each day, with the payout rolled into the next rung until one misses, then a new run from your stake. Its picks mix player and team streaks with winners, spreads, game totals and team totals, choosing the mix where this season's record beats Kalshi's price by the most, and every leg shows its last 10 games, season hit rate, record against the opponent and risk flags. Rungs mark themselves: every build publishes `results.json` with Kalshi's public settlement results for each market the ladder could pick, and the page marks a rung hit when every leg settles YES, missed when any settles NO, and leaves a voided leg to you. You can still mark a rung by hand; ladders are saved in your browser. **Injuries and lineups** come from ESPN on every build: NBA, NHL and NFL injury reports (a tag next to the player, and a list under each game in **Games**), NHL starting goalies, and soccer starting XIs once ESPN posts them, about an hour before kickoff. Suggested parlays and longshots leave out players listed out or doubtful, the ladder leaves out anyone on the report, and ladder legs on team markets flag injuries added this week. ESPN has no soccer injury report and no NBA or NFL starters before the game. Tap **Use this** to load one, or **Add** on any streak to build your own. The slip at the bottom shows the combined YES price and what a stake would pay, warns when the same player appears twice, and copies the tickers. It is saved in your browser until you clear it.

First-time visitors get a 7-step tour of the page; **New here? Take the 1-minute tour** under the title replays it.

To rebuild the live page now, open the Actions tab, pick **Streaks page** and click **Run workflow**.

Streaks show past results against Kalshi lines. They are not predictions or betting advice.
