# 100% Streaks

A daily page of Kalshi player-prop and goal-line streaks for the NBA, NHL, NFL, EPL, La Liga, Ligue 1 and MLS, plus a Games view with each team's last-10 scoring ranges next to Kalshi's game total.

`streaks.py` pulls open markets from Kalshi's public API and game logs from ESPN, then writes a single HTML page. A GitHub Action rebuilds it every hour from 09:17 to 23:17 UTC, and on every push to main, and publishes it on GitHub Pages.

```bash
python3 streaks.py             # build streaks.html locally (Python 3.9+, no extra libraries)
python3 streaks.py --selftest  # check the streak math
python3 streaks.py --sample    # write sample.html with made-up data to test the layout offline
```

Tap **Add** on any streak to build a parlay. The slip at the bottom shows the combined YES price and what a stake would pay, warns when the same player appears twice, and copies the tickers. It is saved in your browser until you clear it.

To rebuild the live page now, open the Actions tab, pick **Streaks page** and click **Run workflow**.

Streaks show past results against Kalshi lines. They are not predictions or betting advice.
