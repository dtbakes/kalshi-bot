# Kalshi Picks Bot

# I wanted to design a trading agent that does research on sports markets (as the priority), and other markets on Kalshi. From there, the agent will send "Picks", through discord for a user to look at and get an idea on where they possible want to place their money in. I've decided to build this project using Claude's codebase to improve my workflow. This started as simply a fun project I wanted to build and a portfolio piece, I'm not getting my hopes up with the possible return of money from using this agents recommended picks (as no one should get their hopes up with anything similar to this), but I'll be building and refining this project on my free time in the future. 

A Python command-line tool with two modes:

- **Sports mode** (`--sports`, the main one): compares Kalshi's NBA, NFL and college basketball/football game markets (winners, spreads, totals) with sportsbook odds, flags Kalshi prices that are cheaper than the sportsbooks' fair price after Kalshi's fee, and sizes each bet with fractional Kelly.
- **General mode**: scans other open [Kalshi](https://kalshi.com) prediction markets (economics, politics, weather...), pulls recent news for each one, asks Claude to estimate the real probability, and prints a short list of suggested trades: single picks, 2 to 3 leg combos, or nothing at all when there's no edge.

> **Status: paper trading.** Sports mode runs on a schedule and posts to Discord as Choppa. It's paper trading until about 50 SAFE picks have settled, to see whether the picks actually beat the market.

> **Research tool, not financial advice.** It never places orders. Prediction markets already price in most public news, so expect "no recommended trades" often. That's the bot being honest, not broken.

## How it works

```
Kalshi public API ──► filter to liquid markets closing soon (5%–95% priced)
                          │
Google News RSS ────► attach recent headlines to each market
                          │
Claude API ─────────► estimate P(YES) + confidence + reasoning for each market
                          │
picks.py ───────────► edge = bot's win chance − price − Kalshi fee
                      keep picks above --min-edge, rank them, build combos
```

| File | What it does |
|---|---|
| `main.py` | Command-line entry point and output formatting |
| `kalshi_bot/kalshi.py` | Fetches and filters markets from Kalshi's public API (no account needed) |
| `kalshi_bot/news.py` | Gets recent headlines from Google News RSS (free, no key) |
| `kalshi_bot/analyst.py` | Sends markets + news to Claude and gets structured estimates back |
| `kalshi_bot/picks.py` | Edge math, fees, ranking, combos |
| `kalshi_bot/tracker.py` | Paper trading: logs every estimate and pick, settles them, prints the scoreboard |
| `kalshi_bot/sports.py` | Sports mode: reads Kalshi game markets, matches them to sportsbook games, finds edges, picks and sizes bets |
| `kalshi_bot/odds.py` | Sportsbook odds from The Odds API, vig removal, consensus fair price, small line adjustments |
| `kalshi_bot/sizing.py` | Kalshi taker fee per order and fractional Kelly stake sizing with caps |
| `kalshi_bot/teams.py` | NBA/NFL team names and ticker abbreviations, for matching Kalshi to sportsbooks |
| `kalshi_bot/discord.py` | Discord cards, splitting big posts, hiding secrets from anything posted |
| `kalshi_bot/doctor.py` | `--check`: is everything set up and working? |
| `kalshi_bot/state.py` | Small facts kept between runs (odds credits left) |
| `tests/test_picks.py` | Unit tests that run offline against `sample_data/events.json` |
| `tests/test_sports.py` | Sports-mode tests that run offline against `sample_data/sports.json` |

## Setup (VS Code, first time)

You need Python 3.10 or newer. Check with `python --version` (on Mac it may be `python3`).

1. Put the `kalshi-bot` folder somewhere on your computer and open it in VS Code (**File → Open Folder**).
2. Open the terminal in VS Code (**Terminal → New Terminal**) and create a virtual environment so the packages stay inside this project:

   ```bash
   # Mac / Linux
   python3 -m venv .venv
   source .venv/bin/activate

   # Windows (PowerShell)
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   ```

   You'll see `(.venv)` at the start of your terminal prompt when it's active. Activate it again each time you open a new terminal.
3. Install the packages:

   ```bash
   pip install -r requirements.txt
   ```
4. Get a Claude API key at [console.anthropic.com](https://console.anthropic.com/) (it's pay-as-you-go; one run of 12 markets is a few cents).
5. Copy `.env.example` to a new file named `.env` and paste your key in:

   ```
   ANTHROPIC_API_KEY=sk-ant-...
   ```
   `.env` is in `.gitignore`, so your key won't end up on GitHub.

## Daily cheat sheet

You shouldn't need the terminal day to day: Choppa posts every scheduled run to Discord. When you do:

```bash
python main.py --check              # is everything working? keys, Kalshi, odds credits, Discord, schedule
python main.py --check --discord    # same, and post the checkup to Discord
python main.py --scoreboard         # results so far (also posted to Discord)
bash scripts/run_picks.sh           # run the picks right now, same as the schedule does
git pull                            # get the latest version after a pull request is merged
```

## Running it

```bash
python main.py --sample --no-ai   # check your setup: offline sample data, no API calls
python -m pytest                  # run the tests
python main.py --no-ai            # live Kalshi markets + news, no Claude call (free)
python main.py                    # the full thing
```

Useful options:

```bash
python main.py --category economics      # only one category (economics, sports, politics, crypto...)
python main.py --markets 8 --days 7      # fewer markets, resolving within a week
python main.py --min-hours 24            # skip anything resolving in the next 24 hours
python main.py --category sports         # general mode skips sports unless you ask (use --sports)
python main.py --min-edge 0.03           # lower the bar (more picks, less conviction)
python main.py --save                    # also write results to output/picks-<time>.json
python main.py --help                    # everything else
```

Example output (from the sample data with made-up estimates):

```
SINGLE TRADES

1. BUY YES @ $0.64  |  Fed decision in October 2026: Cut 25bps
   Market says 63% YES, bot says 78% YES (high confidence)
   Expected profit per contract: $+0.12 after fees  |  pays 56% if right
   Why: Recent Fed speakers signaled a cut; market lags.

COMBOS

1. 2-leg combo  |  est. win chance 56%, est. cost $0.38 per $1 payout
   ...
```

## Sports mode

```
The Odds API ──► NBA/NFL/college games with moneyline, spread and total odds from 10 books
                     │  (Pinnacle + 3 other sharp books + 6 big US apps)
                     │  remove each book's vig; sharp books set 3/4 of the fair price
ESPN ──────────► injury reports (free), shown as labels on picks and slip legs
Kalshi API ────► open markets in KXNBAGAME / KXNBASPREAD / KXNBATOTAL (and the NFL ones)
                     │  match each market to its game, adjust the book line by up to 1-2 points
                     │  if Kalshi's line is different (e.g. Kalshi 8.5, books 7.5)
sports.py ─────► edge = fair chance − Kalshi ask − Kalshi fee, best edges first
                     │  re-check Kalshi's live order book for price and contracts available
sizing.py ─────► quarter Kelly, capped at 2% of bankroll (1% if the fair price is shakier),
                    the contracts offered at that price, and 2% total per game
```

No Claude call is needed here, so a run costs nothing but Odds API credits.

### Sports mode setup (one time, about 5 minutes)

1. Go to **https://the-odds-api.com**, click **Get API Key**, pick the **Starter (free)** plan and enter your email. The key arrives by email (a long string of letters and numbers).
2. In VS Code, open the `.env` file in the `kalshi-bot` folder (the same file that has your Anthropic key).
3. Add this line at the bottom, pasting your key after the `=` with no spaces or quotes:

   ```
   ODDS_API_KEY=paste-your-key-here
   ```

4. Save the file (**Cmd+S**). `.env` is in `.gitignore`, so the key never goes to GitHub.
5. In the VS Code terminal, with the virtual environment active, run:

   ```bash
   python main.py --sports
   ```

The free plan gives 500 credits a month. Each league costs 3 credits per run (winners, spreads and totals from US books). The bot checks Kalshi first, which is free, and only buys odds for leagues that have Kalshi games in your `--days` window, so a midweek run usually skips NFL and college football. A typical run costs 6 to 9 credits, worst case 12 for all four leagues: one or two runs a day fits the free plan. Re-running within 10 minutes reuses the saved odds and costs nothing (`--odds-cache-minutes` changes that). The output shows how many credits are left and warns below 60. The $30/month plan (20,000 credits) is the upgrade for full slates and frequent runs.

### Running sports mode

```bash
python main.py --sports                            # NBA, NFL, college basketball + football, next 3 days
python main.py --sports --sample                   # offline demo with made-up prices
python main.py --sports --leagues nba,nfl          # pros only (saves credits)
python main.py --sports --bold-legs 6 --bold-stake 5    # bigger just-for-fun slip
python main.py --sports --days 1                   # tonight and tomorrow only
python main.py --sports --bankroll 1500 --kelly 0.25 --max-stake-pct 2 --min-stake-pct 1
python main.py --sports --min-edge 0.03            # stricter: 3 cents of edge per contract
```

Each pick shows the bet in sportsbook terms (for example "Denver Nuggets -8.5"), the Kalshi side and price to buy, the fair chance, the edge per contract after fees, the stake (contracts, cost, fee, and what limited the size), and the payoff if it wins or loses.

How stakes are sized, for a $1,500 bankroll:

- Start from **quarter Kelly**: a quarter of the bankroll share the Kelly formula says to bet given the fair chance and the Kalshi price plus fee.
- Cap at **2% ($30)** when the fair price is solid: 3 or more sportsbooks at exactly Kalshi's line, and Kalshi's order book was checked.
- Cap at **1% ($15)** otherwise: only 2 books, the line had to be adjusted, or there's injury news on the team the bet needs.
- Never more contracts than are offered at the best Kalshi price (**top of book**).
- No long shots or heavy favorites: SAFE picks need a fair chance between 15% and 85% (`--min-prob`). Sportsbooks pad long-shot prices the most, so a 3-cent contract that looks 2 cents underpriced usually isn't.
- At most 2% ($30) total on one game, since a team's winner and spread markets win or lose together. Only one pick per game per bet type.
- Picks from earlier runs that haven't settled count too: they're never recommended again, they use up their game's 2%, and all open SAFE picks together stay under 20% of the bankroll (`--max-open-pct`).

How the fair price is kept honest:

- **Vig removal**: each book's margin comes off both sides equally (for two outcomes this is Shin's method). Scaling both sides instead overstates underdogs, which is how a 3-cent long shot once looked like a SAFE pick.
- **Sharp books count most**: Pinnacle, BetOnline, LowVig and BetAnySports (and Circa or Bookmaker, if you add them) take bets from professionals, so their prices predict results better than the big US apps. When any of them prices a bet, they set **75%** of the fair price (Pinnacle counts 3 times as much as the others) and the median of the other books sets the rest. When none does, it's the plain median of every book, as before. Each pick says which it was ("Pinnacle-weighted, 6 books" or "median of 4 books, no sharp book").
- **Which books**: by default Choppa asks for exactly 10 books (`ODDS_BOOKMAKERS` in `.env` or the repository variables). The Odds API charges a list of up to 10 books the same as one region, so this costs the same 3 credits per league as before, and it's how Pinnacle (listed under Europe) comes in for free. Set `ODDS_BOOKMAKERS=off` to go back to `ODDS_REGIONS`. Pinnacle's odds on the free plan come from its public website and can be a few minutes behind.
- **Exact lines first**: when 3 or more books post Kalshi's exact line, books at other lines are ignored.
- **Nudged lines need more edge**: 1.5 cents more per point the line was moved.
- **Football key numbers**: a spread is never moved onto or across 3 or 7 (or 0). A book line of exactly -3 refunds bets on a 3-point win, so it says little about Kalshi's "wins by over 3.5".
- **Too good to be true**: an edge of 8 cents or more is flagged "check by hand", kept at the 1% cap, and never used in a slip. On game markets that size is usually a data problem.
- Books that disagree with each other by more than 4 points also keep a pick at the 1% cap, and games starting within 5 minutes are skipped.
- Each pick says how high the Kalshi price can go before it stops being a pick ("still a pick up to $0.54").

**Injury labels** (free, from ESPN's public injury reports, no Odds API credits): every SAFE pick and slip leg lists players on either team who are questionable, doubtful, day-to-day or a game-time decision, and anyone ruled out or suspended in the last 3 days (🆕 means the last 24 hours). Long-term injuries and injured reserve are left off, since every price already has them. Football quarterbacks are marked 🔑. "Your side" is the team the bet needs; "Opponent" is the other one; a total lists both. With injury news on your side the card says to check who's playing first, and the stake stays at the 1% cap. Nothing is hidden because of an injury. ESPN's report doesn't say who's a star, so for basketball read the names yourself. If ESPN doesn't answer for the NBA or NFL, the Discord heads-up card says the picks have no injury labels that run. College reports are thin: ESPN currently lists no men's college basketball injuries at all and only a few stale college football ones, so college picks will rarely carry a label. `--no-injuries` skips the check.

Kalshi's taker fee is 7% × contracts × price × (1 − price), rounded up to the cent once per order. Some series use a different rate; check kalshi.com/fee-schedule.

College games are matched by school name ("Iowa St." to "Iowa State Cyclones"), since there are too many teams for a table. If a Kalshi game can't be matched, the run lists it under "Games on Kalshi with no sportsbook match" so it can be fixed.

### Pick tiers: SAFE, SAFE COMBO, SHARP, BOLD, CRAZY

| Tier | What it is | Stake |
|---|---|---|
| **SAFE** | Single picks where Kalshi is cheaper than the sportsbooks' fair price after fees | Quarter Kelly, capped at 1-2% |
| **SAFE COMBO** | 2 or 3 SAFE picks from different games, stacked | Quarter Kelly, capped at 1% |
| **SHARP** | Like BOLD, but only legs where the sportsbooks' line is exactly Kalshi's line (`--sharp-legs`) | Fun money, $5 (`--bold-stake`) |
| **BOLD** | Best-value leg from each of 4 games (`--bold-legs`) | Fun money, $5 (`--bold-stake`) |
| **CRAZY** | Same idea with 7 legs (`--crazy-legs`, needs at least 6 games) | Lottery-ticket money, $2 (`--crazy-stake`) |
| **LUDICROUS** | Same idea with 10 legs, because why not (`--ludicrous-legs`, needs at least 8 games). Hits about 1 time in 1,000 | Pocket change, $1 (`--ludicrous-stake`) |
| **CHALK** | The day's biggest favorites: one game-winner leg per game, heaviest favorites first, 7 legs (`--chalk-legs`, needs at least 5 games). Each leg is a 55-95% favorite priced no more than 3 cents worse than fair; legs worse than fair are marked 🔻. **No edge is claimed**: it's favorites-stacking, paper-traded on its own scoreboard line to see if the style pays | Fun money, $2 (`--chalk-stake`) |

When Kalshi's spread or total line differs from the sportsbooks' line, the bot nudges the fair price by a point or two; those legs are marked "line nudged" and are a bit less reliable. SHARP uses none of them. SHARP, BOLD and CRAZY are built from **real legs** first: ones that beat the sportsbooks' fair price by at least half a cent after Kalshi's fee (a nudged line needs 1.5 cents more per point moved), between a 30% and 80% chance. A slip with at least 2 real legs may be topped up to its full size (4 for SHARP and BOLD, at least 6 for CRAZY) with **filler legs**: priced at fair or better, never negative, and tagged "⚪ filler" in Discord so you can see which legs carry the edge. A slip that still misses that bar is **posted anyway with a warning**: the card is grey, titled "⚠️ below the bar", says how many legs are real, filler and weak, and may use "🔻 weak" legs priced up to 2 cents worse than fair. Choppa paper-trades those apart from the rest: they're scored together on one **⚠️ BELOW THE BAR** scoreboard line, show in results as e.g. "CRAZY ⚠️", and stay out of each tier's own record, the overall P/L and the money at risk. That way the scoreboard shows whether the bar actually matters. A slip only **sits out** when there aren't enough games to build it even that way (the "Slips sitting out" card says so). `--hide-weak-slips` hides below-the-bar slips instead, and `--slip-weak-edge` sets how weak a leg may be (default `-0.02`). **BEST 2** is a mini slip of the two strongest real legs from different games; it posts whenever there are two (unless the SAFE COMBO is already those same two). Settings: `--slip-min-edge` (real-leg bar in dollars, default `0.005`), `--slip-filler-edge` (filler bar, default `0`), `--slip-min-real` (default 2), `--no-filler` (every leg must be real), `--best2-stake` (default 5, `0` hides BEST 2). LUDICROUS follows the same rules as CRAZY, so on most days it posts as a below-the-bar slip. The slips all draw on the same few best legs, so when one leg sits in 3 or more of the day's slips the header card says so ("🔗 ... is in 4 of the 5 slips"): if that leg misses they all miss, so they aren't separate bets. Each slip card also shows what the legs multiplied at Kalshi's prices would pay, next to the fair payout. Stacking legs still makes any slip a long shot. Every slip uses legs from different games only, since legs from the same game move together. Each slip shows how often it should hit and its fair payout. Build it as a combo on Kalshi and compare Kalshi's payout with the fair payout: if Kalshi pays less, a SAFE COMBO has lost its edge (skip it) and a BOLD or CRAZY slip costs extra for the fun. All slips are logged to `output/bold_slips.csv` and scored by tier in `--scoreboard`. SHARP, BOLD and CRAZY are paper-traded once per day each, so the scoreboard doesn't count the same bet several times.

### Discord alerts

Each run can post its picks to a Discord channel as cards that are easy to read on your phone: a summary card, one green card per SAFE pick (bet, price, fair chance, stake, payoff), and one card each for SAFE COMBO, BOLD and CRAZY. Game times show in your own time zone. Scheduled runs post too.

Setup, one time (about 5 minutes):

1. Install Discord (app or discord.com) and sign in.
2. Make a private server for yourself: click the **+** at the bottom of the server list on the left, choose **Create My Own**, then **For me and my friends**, and name it (e.g. "Kalshi Bot").
3. Optional: make a channel just for picks. Click **+** next to "Text Channels" and name it `picks`.
4. Hover over the channel, click the **gear** (Edit Channel), then **Integrations**, then **Webhooks**, then **New Webhook**.
5. Click the new webhook, name it "Kalshi Picks" if you like, and click **Copy Webhook URL**.
6. In VS Code, open `.env` and add this line at the bottom, pasting the URL after the `=` with no spaces or quotes, then save (Cmd+S):

   ```
   DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
   ```

7. Send a test post with the sample data:

   ```bash
   python main.py --sports --sample --discord
   ```

   Cards marked "SAMPLE DATA" should appear in the channel within a few seconds.

The bot posts as **Choppa** (set `CHOPPA_NAME=` in `.env` to rename it). Set `DISCORD_MENTION=@everyone` to get pinged only when there are new SAFE picks. Busy runs go out as two or three posts (Discord allows 10 cards per post), and a run that hits a problem (odds credits out, Kalshi down) says so in a ⚠️ card instead of looking like a quiet day. If a run crashes, Choppa posts the error, with keys and the webhook blanked out. Besides the picks, each post says which picks and slips Choppa paper-traded this run, lists paper trades that just settled with a ✅ or ❌ and the pretend profit or loss, shows the **open paper trades** still waiting (with Kalshi's price now), and ends with a **scoreboard** card: overall P/L, wins, P/L and what was expected for each tier, by league and bet type once there are enough, and a **line check**: for picks looked at again before the game, did the edge hold up and did Kalshi's price move our way? That shows whether the edges are real much sooner than wins and losses do. Kalshi games settled with no winner show as ⚪ void, and anything Kalshi never settles is voided after 10 days so it stops counting as open. Results are checked on every run, so you never need the terminal for the scoreboard. `python main.py --scoreboard` still works and posts the scoreboard to Discord too.

**Reading a pick.** Every pick and leg shows two things: the bet in plain words ("Under 38.5 total points") and how to place it in the Kalshi app (buy NO on "Over 38.5 points scored"). Kalshi only lists totals as Over and spreads as "wins by over", so an Under or an underdog bet is a NO on a market named the other way.

From then on, every `python main.py --sports` run, including the scheduled ones, posts to Discord. Use `--no-discord` to skip a run. Treat the webhook URL like a password: anyone who has it can post in your channel. It lives only in `.env`, which never goes to GitHub. If it leaks, delete the webhook in Discord and make a new one.

### Automatic runs (Mac)

The best time to look is shortly after injury news, when sportsbooks move first and Kalshi sometimes lags. The schedule runs every day at **2:30 PM** (NBA and college basketball game-day injury updates are out, first tip is around 4 PM Pacific) and **Sundays at 9:00 AM** (NFL inactives come out 90 minutes before the 10 AM Pacific kickoffs). With all four leagues in season a run uses up to 12 Odds API credits, so about 400 a month, inside the free 500. `python main.py --check` shows how many are left, and so does the Discord header.

Set it up once, from the `kalshi-bot` folder in the VS Code terminal:

```bash
bash scripts/install_schedule.sh
```

It runs a test right away. Each run saves its output to `output/runs/` (the newest is always `output/runs/latest.txt`) and shows a Mac notification. Without Discord set up it also opens the results in TextEdit when there are SAFE picks. After the Mac wakes up, the run waits up to 2 minutes for the internet to come back.

- Other times: `DAILY=15:00 SUNDAY=09:15 bash scripts/install_schedule.sh`
- Run it by hand the same way: `bash scripts/run_picks.sh`
- Stop it: `bash scripts/uninstall_schedule.sh`
- If the Mac is asleep at run time, the run happens as soon as it wakes. It can't run while the Mac is shut down.
- If the test says it couldn't produce results, macOS is blocking scheduled jobs from the Desktop folder. The installer prints the fix (allow `/bin/bash` under System Settings > Privacy & Security > Full Disk Access).

Every sports pick is logged to `output/sports_trades.csv` with its stake, and `python main.py --scoreboard` settles them along with the general-mode picks. Player props aren't included yet: their settlement rules and liquidity need checking first.

### Automatic runs (cloud)

Choppa can run on GitHub's computers instead of the Mac, so picks show up in Discord even when the laptop is closed. Same times as the Mac schedule: every day at **2:30 PM** and **Sundays at 9:07 AM** Pacific (GitHub often starts scheduled runs 5 to 20 minutes late, which is normal). It's free: this repo is private, and GitHub gives private repos 2,000 minutes of cloud runs a month; a run takes about a minute.

Choppa's memory (paper trades, open trades, the scoreboard, one fun slip per day, odds credits) is kept on a branch of this repo called **choppa-state**, which only holds the `output/` folder. Each run loads it first and saves it after, and every save is a commit, so you can see the history of every run on GitHub. Your keys never go there.

Setup, one time (about 10 minutes, all in the browser):

1. **Add your keys as secrets.** On github.com, open this repo, click **Settings** (top right of the repo, the gear), then in the left menu **Secrets and variables > Actions**. On the **Secrets** tab click **New repository secret**:
   - Name `ODDS_API_KEY`. For the value, open `.env` in VS Code and copy everything after `ODDS_API_KEY=` (no spaces). Click **Add secret**.
   - Again: name `DISCORD_WEBHOOK_URL`, value everything after `DISCORD_WEBHOOK_URL=` in `.env`.
   - GitHub hides secrets once saved; nobody, including Claude, can read them back. Never paste them in a chat.
2. **Optional settings** go on the **Variables** tab of the same page (**New repository variable**): `DISCORD_MENTION` (e.g. `@everyone`), `CHOPPA_NAME`, `CHOPPA_ARGS` (extra options for scheduled runs, e.g. `--leagues nba,nfl`), `CHOPPA_TIMEZONE` (default `America/Los_Angeles`).
3. **Test it.** Click the **Actions** tab, then **Choppa** on the left, then **Run workflow** (right side), choose **checkup**, and click the green **Run workflow**. In about a minute a "checkup" card appears in Discord. A red ❌ in the card says what to fix. To also test the pick cards without using odds credits, run it again with **sample-test**.
4. **Bring your paper trades over from the Mac** (so the scoreboard keeps its history). Do this right after the checkup, before the first real cloud run. On the repo's main page, click the branch menu (it says **main**) and pick **choppa-state**. Click **Add file > Upload files**. In Finder, open the `kalshi-bot/output` folder and drag in `sports_trades.csv`, `bold_slips.csv`, `state.json`, and `estimates.csv` / `paper_trades.csv` if you have them. Click **Commit changes**.
5. **Turn the Mac schedule off**, so runs don't post twice. In the VS Code terminal, from the `kalshi-bot` folder: `bash scripts/uninstall_schedule.sh`. (You can turn it back on any time with `bash scripts/install_schedule.sh`.)

GitHub's scheduler is best-effort: scheduled runs often start 5 to 20 minutes late, and now and then one is skipped (especially in the first day after a schedule is added). Choppa covers for that: there's a backup run at 3:40 PM (9:40 AM Sundays), and a lag check that sees the picks run is 20+ minutes overdue does it first. Each picks time runs once, whichever gets there first.

In practice GitHub's scheduler ran this repo's jobs 3 to 4 hours late and dropped most of the half-hourly lag checks. So the picks run is started on time from outside GitHub: anything that can press the **Run workflow** button with **scheduled-picks** chosen (a Claude scheduled task, or a free timer service such as cron-job.org calling GitHub's `workflow_dispatch` API with a token). `scheduled-picks` is the regular 2:30 PM / Sunday 9:07 AM run (Sunday morning's includes the report card); it may start up to 10 minutes early, and it does nothing if that time's run already happened, so GitHub's own late copies stay as a harmless backup.

After that, the Actions tab lists every run with a ✅ or ❌; click one and then **run** to see the same output you'd see in the terminal. **Run workflow** works from the GitHub phone app too: **picks** does a normal run now, **scoreboard** posts the scoreboard. If a run fails, Choppa posts the error to Discord, and GitHub emails you. To pause the cloud runs, click **Choppa** on the Actions tab, then **...** (top right) > **Disable workflow**.

### Lag alerts

Once a day, Kalshi has usually caught up with the sportsbooks, so the daily run finds small edges or none. The real openings come in the minutes after news (a star ruled out an hour before tip-off): the sportsbooks move their line right away, and Kalshi, where the price is set by people trading, can sit at the old price for a while. A **lag check** looks for exactly that, and Choppa posts to Discord **only when it finds one** (a yellow ⚡ LAG card), so quiet checks don't spam the channel.

How it decides: every run saves what the books and Kalshi said about each market. A lag check compares with the last one, and it's a lag when the books' fair chance for one side went up by at least 3 points (`LAG_MOVE`), Kalshi's price moved less than half as much, and buying now still beats the books' fair price by the usual 2¢ after Kalshi's fee. It then goes through the same checks and sizing as a SAFE pick (live order book, quarter Kelly, 1-2% caps, nothing already held, the 20% open-risk cap). Lag picks are paper-traded as their own tier, **LAG**, on the scoreboard, so you can see whether they work before trusting them.

In the cloud it's on by default: GitHub runs a check every half hour from about 7 AM to 8 PM Pacific (the "Choppa lag check" workflow). A check spends odds credits only when a game on Kalshi starts in the next 3 hours (`LAG_HOURS`), and asks only for game winners (`LAG_MARKETS=h2h`), which costs 1 credit per league.

**What the free tier allows.** The free odds plan has 500 credits a month and the daily runs use about 400 of them when all four leagues are in season. A budget guard keeps about 14 credits a day for the daily runs until the monthly reset (`LAG_RESERVE_PER_DAY`) and spreads what's left evenly over the month, so lag checks never starve the daily picks. That leaves about 3 credits a day: **roughly 1 to 3 lag checks a day**, on game winners only. Enough to see whether lag picks show up at all, not enough to catch most of them.

**What the ~$30 a month plan buys** (about 20,000 credits; check the-odds-api.com for current plans): every half-hour check on every game day, and room to add spreads and totals (`LAG_MARKETS=h2h,spreads,totals`, 3 credits per league per check), which still uses well under half the credits. Nothing else changes: upgrade the plan on the-odds-api.com and the same key gets the new credits. A good time to decide is once the LAG line on the scoreboard has a few settled picks.

Settings (repository variables, Settings > Secrets and variables > Actions > Variables; all optional):

| Variable | Default | What it does |
|---|---|---|
| `LAG_ALERTS` | on | `off` stops lag checks (or disable the "Choppa lag check" workflow on the Actions tab) |
| `LAG_EVERY_MINUTES` | 30 | at most one check this often |
| `LAG_HOURS` | 3 | only games starting within this many hours |
| `LAG_MARKETS` | h2h | bet types to check: any of `h2h,spreads,totals` (1 credit each per league) |
| `LAG_MOVE` | 0.03 | how far the books must move (0.03 = 3 points) |
| `LAG_RESERVE_PER_DAY` | 14 | credits a day kept for the daily runs; 0 turns the guard off |
| `ODDS_RESET_DAY` | 1 | day of the month your odds credits reset |

**Running the checks on time.** GitHub's own scheduler has been starting this repo's checks hours late and skipping most of them, so a free outside timer (cron-job.org) starts them instead:

1. On github.com: your picture (top right) > **Settings** > **Developer settings** > **Personal access tokens** > **Fine-grained tokens** > **Generate new token**. Name it `choppa-timer`, pick the longest expiration, **Only select repositories** > `kalshi-bot`, then **Repository permissions** > **Actions** > **Read and write**. Generate it and copy the token (it starts with `github_pat_`). Treat it like a password: paste it only into cron-job.org.
2. On cron-job.org: make a free account, then **Create cronjob**.
   - Title: `Choppa lag check`
   - URL: `https://api.github.com/repos/dtbakes/kalshi-bot/actions/workflows/choppa-lag.yml/dispatches`
   - Schedule: **Custom**, time zone `America/Los_Angeles`, every day, hours 7 through 19, minutes 15 and 45.
   - **Advanced** tab: request method **POST**; headers `Authorization` = `Bearer ` followed by your token, `Accept` = `application/vnd.github+json`, `Content-Type` = `application/json`; request body `{"ref":"main","inputs":{"timer":"true"}}`
3. Click **Test run**. A status of **204** means GitHub started the check; it shows up on the Actions tab within a few seconds.

GitHub's own schedule stays on as a backup: a check that starts within half an hour of the last one does nothing. A lag check also does the picks run if that is 20+ minutes overdue, so this timer backs up the 2:30 PM picks too. When the token expires, the test run shows 401: make a new token and paste it into the header.

To run one right now: Actions tab > **Choppa lag check** > **Run workflow**. On the Mac: `python main.py --lag --force-lag`. GitHub minutes: about 28 checks a day is roughly 850 of the 2,000 free minutes a month.

### Weekly report card

Every **Sunday morning** (with the 9 AM run, in the cloud or on the Mac) Choppa posts a report card to Discord: the week's record and paper P/L for SAFE and LAG picks, then the same split **by sport**, **by bet type** and **by tier** (slips included), an **all-time sport and bet type** table (e.g. "NBA spreads"), and a short **What it says** card. Each line shows won-lost, P/L, return, and what the sportsbooks' fair prices expected, with 🟢 when a group is ahead of that, 🔴 when behind, and ⚪ when fewer than 3 have settled. The takeaways stay careful: no best or worst is named until a sport and bet type has 20 settled picks, and under 50 settled picks in total it says not to change settings yet. It also says whether Kalshi's price tended to move our way after picks (the earliest sign an edge is real) and how much of the P/L is luck.

Any time: `python main.py --report`, or Actions > Choppa > Run workflow > **report**. It uses no odds credits.

## Paper trading (do this before using real money)

Every full run logs to two files in `output/`:

- `estimates.csv`: every market Claude analyzed, with its odds next to the market's odds.
- `paper_trades.csv`: every pick, with a pretend stake (`--stake`, default $10).

After the games or events finish, run:

```bash
python main.py --scoreboard
```

It asks Kalshi for the results, fills in wins, losses and fake profit, and prints:

- **Fake profit/loss** on the picks, after fees.
- **Error score** (a Brier score) for the bot and for the market across every analyzed market. Lower is better. If the bot's score isn't lower than the market's over a few hundred markets, it has no edge.
- **Calibration**: when the bot says 70%, does it happen about 70% of the time?

Give it about 50 settled picks before trusting anything it says.

## Reading the output

- **Edge** is the expected profit on one $1 contract: the bot's chance of winning minus what you pay minus Kalshi's taker fee (7% × P × (1−P), rounded up per contract). An edge of $0.05 means "if the bot's estimate is right, you'd make 5 cents per contract on average."
- **Low-confidence** picks must clear twice the edge bar, and they're left out of combos.
- **Combos** multiply the legs' odds, which assumes the outcomes are independent. Related markets (a Fed cut and a low CPI print) usually aren't, so treat combo numbers as rough, and check Kalshi's real combo price.

## Pushing it to GitHub

```bash
git init
git add .
git commit -m "Kalshi picks bot v1"
```
Then create an empty repo on github.com (no README), and run the two `git remote add origin ...` / `git push -u origin main` lines GitHub shows you. Double-check `.env` is **not** in `git status` before your first commit.

## Ideas for v2

- Let Claude search the web itself (Claude's web search tool) instead of relying on RSS headlines.
- Sports: player props, once their settlement rules and liquidity are checked.
- Once paper trading shows an edge (much later, carefully): order placement via Kalshi's authenticated API.

## Notes

- Kalshi's market data endpoints are public; this project only reads them. API docs: [docs.kalshi.com](https://docs.kalshi.com).
- The model defaults to `claude-opus-5-5` at `medium` effort. Change `CLAUDE_MODEL` / `CLAUDE_EFFORT` in `.env` (e.g. `claude-sonnet-5-5` is cheaper).
- Market links go to `kalshi.com/markets/<event>`; if one doesn't open the right page, search the ticker on Kalshi.
