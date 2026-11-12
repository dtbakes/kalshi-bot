# Kalshi Picks Bot

A Python command-line tool with two modes:

- **Sports mode** (`--sports`, the main one): compares Kalshi's NBA, NFL and college basketball/football game markets (winners, spreads, totals) with sportsbook odds, flags Kalshi prices that are cheaper than the sportsbooks' fair price after Kalshi's fee, and sizes each bet with fractional Kelly.
- **General mode**: scans other open [Kalshi](https://kalshi.com) prediction markets (economics, politics, weather...), pulls recent news for each one, asks Claude to estimate the real probability, and prints a short list of suggested trades: single picks, 2 to 3 leg combos, or nothing at all when there's no edge.

> **Status: work in progress.** The pipeline runs end to end against live Kalshi data, and I'm paper trading it now to see whether its picks actually beat the market before adding alerts or anything else.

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
The Odds API ──► NBA/NFL/college games with moneyline, spread and total odds from ~8 US sportsbooks
                     │  remove each book's vig, take the median across books = fair price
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
- Cap at **1% ($15)** otherwise: only 2 books, or the line had to be adjusted.
- Never more contracts than are offered at the best Kalshi price (**top of book**).
- No long shots or heavy favorites: SAFE picks need a fair chance between 15% and 85% (`--min-prob`). Sportsbooks pad long-shot prices the most, so a 3-cent contract that looks 2 cents underpriced usually isn't.
- At most 2% ($30) total on one game, since a team's winner and spread markets win or lose together. Only one pick per game per bet type.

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

When Kalshi's spread or total line differs from the sportsbooks' line, the bot nudges the fair price by a point or two; those legs are marked "line nudged" and are a bit less reliable. SHARP uses none of them. SHARP, BOLD and CRAZY legs are each within 2 cents of the sportsbooks' fair price and between a 30% and 80% chance, so every leg has a reason, but stacking them makes the slip a long shot. Every slip uses legs from different games only, since legs from the same game move together. Each slip shows how often it should hit and its fair payout. Build it as a combo on Kalshi and compare Kalshi's payout with the fair payout: if Kalshi pays less, a SAFE COMBO has lost its edge (skip it) and a BOLD or CRAZY slip costs extra for the fun. All slips are logged to `output/bold_slips.csv` and scored by tier in `--scoreboard`.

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

The bot posts as **Choppa** (set `CHOPPA_NAME=` in `.env` to rename it). Besides the picks, each post says which picks and slips Choppa paper-traded this run, lists paper trades that just settled with a ✅ or ❌ and the pretend profit or loss, and ends with a **scoreboard** card: wins, P/L and what was expected for SAFE, SAFE COMBO, BOLD and CRAZY. Results are checked on every run, so you never need the terminal for the scoreboard. `python main.py --scoreboard` still works and posts the scoreboard to Discord too.

From then on, every `python main.py --sports` run, including the scheduled ones, posts to Discord. Use `--no-discord` to skip a run. Treat the webhook URL like a password: anyone who has it can post in your channel. It lives only in `.env`, which never goes to GitHub. If it leaks, delete the webhook in Discord and make a new one.

### Automatic runs (Mac)

The best time to look is shortly after injury news, when sportsbooks move first and Kalshi sometimes lags. The schedule runs every day at **2:30 PM** (NBA and college basketball game-day injury updates are out, first tip is around 4 PM Pacific) and **Sundays at 9:00 AM** (NFL inactives come out 90 minutes before the 10 AM Pacific kickoffs). That's about 320 Odds API credits a month, inside the free 500.

Set it up once, from the `kalshi-bot` folder in the VS Code terminal:

```bash
bash scripts/install_schedule.sh
```

It runs a test right away. Each run saves its output to `output/runs/` (the newest is always `output/runs/latest.txt`), shows a Mac notification, and opens the results in TextEdit when there are SAFE picks.

- Other times: `DAILY=15:00 SUNDAY=09:15 bash scripts/install_schedule.sh`
- Run it by hand the same way: `bash scripts/run_picks.sh`
- Stop it: `bash scripts/uninstall_schedule.sh`
- If the Mac is asleep at run time, the run happens as soon as it wakes. It can't run while the Mac is shut down.
- If the test says it couldn't produce results, macOS is blocking scheduled jobs from the Desktop folder. The installer prints the fix (allow `/bin/bash` under System Settings > Privacy & Security > Full Disk Access).

Every sports pick is logged to `output/sports_trades.csv` with its stake, and `python main.py --scoreboard` settles them along with the general-mode picks. Player props aren't included yet: their settlement rules and liquidity need checking first.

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
- Run it on a schedule and send picks to Discord or Telegram.
- Sports: track closing line value (did Kalshi's price move toward our side before the game?), which shows skill much sooner than win/loss does.
- Sports: player props, once their settlement rules and liquidity are checked.
- Once paper trading shows an edge (much later, carefully): order placement via Kalshi's authenticated API.

## Notes

- Kalshi's market data endpoints are public; this project only reads them. API docs: [docs.kalshi.com](https://docs.kalshi.com).
- The model defaults to `claude-opus-5-5` at `medium` effort. Change `CLAUDE_MODEL` / `CLAUDE_EFFORT` in `.env` (e.g. `claude-sonnet-5-5` is cheaper).
- Market links go to `kalshi.com/markets/<event>`; if one doesn't open the right page, search the ticker on Kalshi.
