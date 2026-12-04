# Portfolio 1k: options-only day-trading agent

Buys 2-7 day calls or puts (single stocks: up to 14 days) on SPY, QQQ, IWM and 9 big, heavily traded stocks
(AAPL, NVDA, AMZN, GOOGL, TSLA, AMD, PLTR, MSFT, HOOD) when one of three setups fires
(opening-range breakout, trend pullback, strong news) and Claude agrees. Several trades can be open at once
(one per stock),
a stop resting at Alpaca from the moment it fills, take profits at +40% (half) and +80%,
a setup stop, a 3:45 pm New York time stop, and nothing held into expiry or earnings.
Full plan: the "Portfolio 1k: options-only plan" doc. Paper first: 6+ weeks and 40+ trades.

| Hard limit (code, not Claude) | Value |
|---|---|
| Account floor (kill) | Off since 2026-12-01 (owner's call: the $1k is treated as already spent; was 50% of net deposits; `P1K_KILL_PCT=0.50` brings it back). The `kill` phone command still sells everything and stops |
| Daily / weekly loss pause | Off since 2026-12-01 (owner's call; was -20% / -30%; `P1K_DAILY_LOSS`, `P1K_WEEKLY_LOSS`) |
| Trades | No daily or weekly cap since 2026-12-01 (was 2 / 8; `P1K_MAX_TRADES_DAY`, `P1K_MAX_TRADES_WEEK`) |
| Open at once | No cap since 2026-12-01 (was 1; `P1K_MAX_OPEN`). One trade per stock. Each trade is sized at 50% of equity but never more than the cash left, so in practice about two fit at once and the next opens when cash frees up |
| Size | 50% of equity (stop -30%) on every trade, A+ included. Full port (100%, stop -25%) is retired; it can come back only if the owner sets `P1K_FULL_PORT=true` or sends `full` |
| Losing streak | No pause since 2026-12-01 (was 2 trading days after 3 losses; `P1K_STREAK_PAUSE_DAYS`). Claude's nightly notes and grades read the losses |
| Contract | delta 0.40-0.55, open interest 1,000+ (or 100+ with 1,000+ traded today), spread <= 5% of mid (ETFs: $0.03 or 2% of mid, whichever is larger), volume 500+ when known |

Claude (your Pro plan) writes a morning game plan, scores watchlist news, and grades each trade
A+/A/B before it is placed. Before grading it writes the best case for the trade and the best case against it
(bull vs bear check), and an even fight means a B. If Claude is unavailable, setups 1 and 2 still trade at standard size.

## Where it runs
- **Now: GitHub Actions** (`.github/workflows/options-agent.yml`), free on a public repo.
- **Later: any always-on computer.** `bash portfolio1k/deploy/install-linux.sh` (Linux, or Windows with WSL2)
  or `bash portfolio1k/deploy/install-mac.sh`. Same program, `python -m portfolio1k run`. Then set the GitHub
  variable `RUNNER=box`. To keep the trade history: Actions > options-agent > Run workflow > export-memory,
  download the artifact and put both files in `logs/` on the computer before installing.

## Commands
- Phone (ntfy, CONTROL_TOPIC): `status`, `help`, `pause`, `resume`, `close` (all open trades) or `close NVDA`
  (just that stock's trade; the dashboard has a Sell button on each open trade), `kill`, `nofull`, `full` (" 1k" optional).
  If the secret `CONTROL_PIN` is set, every command except `status` and `help` must include it: `kill 1k 4821`.
  Commands older than 10 minutes are ignored, so an old message can never be replayed.
  On GitHub they are read while a run is active (market hours); outside those hours use the buttons.
- GitHub: Actions > options-agent > Run workflow: status, scorecard, run-now, close-trade, kill, export-memory.
- Terminal: `python -m portfolio1k status | scorecard | once | run`.

## Known limits on the free Alpaca data plan
Option quotes are Alpaca's indicative feed (not the official OPRA feed), so spreads and fills on paper are
estimates and live fills will be somewhat worse. Stock bars come from IEX. In GitHub, stop checks pause for
1-3 minutes between runs; the stop order at Alpaca covers that gap.

## Orders

- Buys: a limit at the mid, raised one tick every 10 s up to 2% over the mid, cancelled after 60 s.
- Profit-taking, trailing and time exits: a limit at the mid stepped down to the bid in ~5 s steps,
  then market for anything left. "Setup failed" and expiry exits use a short version (about 15 s).
  Stops, kills and your phone `close` sell at market at once. With no quote at all, time and expiry exits
  still sell (at market).
- A stop for the full quantity must be resting at Alpaca at every check (every 15 s). If one is missing it is
  placed again; if that fails you get one alert per trade.
- Anything expiring today is sold by 3:00 pm New York (Alpaca force-sells expiring options from ~3:30 pm);
  anything expiring the next trading day is sold by 3:30 pm.
- Option quotes always name their feed (`P1K_OPTION_FEED`, default `indicative`, the free one; `opra` if you
  ever pay for Alpaca's real-time plan).

## Memory is rebuilt from Alpaca at every start

GitHub's cache can be evicted or roll back. At every start the program asks Alpaca what it really holds:
a position the memory lost is taken back (tagged `recovered`, normal stop), a position Alpaca no longer
holds is closed at its real fill price, a different quantity uses Alpaca's number, and today's / this
week's trade counts are rebuilt from Alpaca's order history so the daily and weekly limits still hold.
Each run stops at 330 minutes so the "Save memory" step always has time to run.

## Safety and yardsticks borrowed from other bots (Dec 2026)

- **SPY yardstick**: status, the daily summary and the scorecard button show what holding SPY made over the same
  days, after our estimated real costs, and (after 10+ market days) how closely our daily results follow SPY
  (beta and correlation). SPY closes are fetched once a day and kept in memory.
- **Option-too-pricey filter** (`P1K_PRICEY_FILTER`, default `auto`): options whose implied volatility is 1.5x+ the
  stock's last 20 days of real moves are logged. In `auto` they are skipped (before asking Claude) only once
  20+ trades with the test, 5+ on each side, show pricey ones lost money and did worse than the rest; you get one
  alert when it switches on or off. `on` always skips them, `off` only logs.
- **Error brake**: 5 errors within 5 minutes stop new buys until 15 minutes pass with no new error (one alert
  each way). Open trades are still managed and their stops rest at Alpaca. `resume 1k` clears it at once.
  `P1K_ERROR_BRAKE_N`, `P1K_ERROR_BRAKE_WINDOW_MIN`, `P1K_ERROR_BRAKE_QUIET_MIN`.

## Second batch (Dec 2026)

- **Claude's filter suggestions**: after the close Claude may suggest switching ONE logged filter (lunch, strict_puts,
  vol_gate, news_veto, macro_day) on or off. Code drops a suggestion the trade log doesn't back (on: 20+ trades logged
  and the trades it would have skipped lost money). It shows up in the evening message; `yes 1k <PIN>` applies it, `no 1k` skips
  it, `nofilters 1k <PIN>` switches every suggested filter off. Switched-on filters are checked before Claude is asked.
- **Odds check**: at each buy, the chance of +40% before -30% from the option's own implied volatility (a simple
  random-walk model) is logged and shown in the buy alert, and the scorecard compares it with Claude's win chance.
  It never decides anything.
- **Jumpy stocks bet a bit less**: a stock whose last 20 days moved more than 35% a year gets 35%/its move of the
  normal budget, never under 70%, and never so little that a trade the normal budget could afford is skipped
  (it then buys 1 contract). SPY/QQQ-like names keep the full size. `P1K_VOL_SIZE=false` turns it off.
- **Lock-in test (log only)**: notes trades that were up +20% before the +40% trim and then fell back to the entry
  price; the Friday report says whether a breakeven stop at +20% would have helped.
- **Price recorder and replay**: while trading, the bot saves today's 5-minute bars, every option chain a setup looked
  at, and quotes every 2 minutes for up to 30 near-the-money contracts plus open trades (kept 60 days, about 40 MB).
  `python -m portfolio1k replay --set TP1=0.3 --filter lunch` (or Actions > options-agent > replay, with the options in
  the text box) reruns saved days with today's rules and with the change, and prints both. It replays the opening
  breakout and pullback setups only, without Claude's grade or a cash limit, so use it to compare rule changes.

## Cost log and grade report card

Every trade records the bid, ask and fill at entry and exit, the feed, slippage versus the mid and estimated
fees (`P1K_FEE_PER_CONTRACT_SIDE`, default $0.05). The status, daily summary and scorecard show
"paid X% vs mid in, Y% out, spread Z%, about $N per round trip x trades/yr = $M/yr", plus win rate and
average result for each Claude grade (A+, A, B, rules only), so you can see whether the grades predict anything.

## Phone alerts

Plain words since 2026-12-01 (owner's ask: no clump of acronyms, no repeats). Every alert names the contract
the same way: ticker, strike, call or put, expiration (e.g. `NVDA $142 put (Nov 27)`).

| Alert | Title | Body |
| --- | --- | --- |
| Buy filled | `BUY NVDA $142 put (Nov 27)` | contracts and cost, stop loss, profit targets, why, Claude's grade and chance to win |
| Half sold | `SOLD HALF NVDA $142 put (Nov 27) +41%` | what was sold, profit locked in, what is left, stop moved to the entry price |
| Trade closed | `SELL NVDA $142 put (Nov 27) -26%` | made or lost $ and %, time held, prices, why, account and today's change |
| Problem | `Needs attention` | what went wrong and what the bot did. The same alert repeats at most once per 30 minutes |
| Evening | `Today: lost $39`, Friday `Week wrap-up: ...` | ONE message: account, trades closed, still open, setups and why they were skipped, record, Claude's take and lessons. Replaces "Setups today", "Daily summary" and "Claude's notes". Friday adds the SPY comparison; the detailed numbers are on the dashboard |

The `status` command answers in the same plain words. The scorecard button on GitHub still prints every number.

Green circle = buy, check mark = win, red X = loss, warning sign = problem. Paper alerts carry a small
"paper" label; live alerts start with "LIVE".

## Near-miss report

After the close (4:15 pm New York), on any day a setup fired, the evening message says how many setups
showed up, how many became trades, and why the others were skipped (Claude said no, no good option to buy,
the market going the other way, too expensive, already in that stock, not filled). It shows whether the bot is
too picky. `R.near_miss` still builds the longer version with examples for the logs.

## Honest paper results

Paper fills are kinder than real ones. The scorecard and the go-live check subtract
`P1K_REAL_COST_PER_CONTRACT` (default $6 per contract per round trip) from every trade before computing
win rate, profit factor, net and drawdown. The raw paper number is still shown as "paper".

## Missed-session warning (optional)

Add a GitHub secret `HEALTHCHECK_URL` (a healthchecks.io ping URL). Each scheduled run pings it when it
starts and pings `/fail` if the run fails, so healthchecks.io can warn you when a weekday passes with no run.

## Keeping GitHub happy

- Tries start at :17 and :47 past the hour from 5:17 am New York, away from GitHub's busy top-of-the-hour slot.
  GitHub's timer skipped almost every try on 11/23-11/24, so only one try has to land: each run then starts the
  next one itself (`python -m portfolio1k more-today`, then `gh workflow run`) until about 3:55 pm.
- Backup starter: whenever another workflow's timer lands (flow-log, agents, bots), its `kick-options` job starts
  the options agent if today's session has time left and no run is going (`.github/workflows/kick-options.yml`).
- Mac backup starter (optional): `portfolio1k/deploy/mac-backup-starter.sh` adds a launchd job on your Mac that checks
  every 15 min (weekdays 9:00 am-3:30 pm New York) and starts a run if none is going. It needs `gh auth login`; it never trades.
- healthchecks.io is pinged by every trading run (timer or run-now), so hand-off days don't look like missed days.
- The Claude token is cleaned of spaces and line breaks before use (`claude setup-token` wraps it over two lines).
- `keepalive.yml` re-enables the schedules once a month (GitHub turns them off after 60 quiet days in public repos).
- Dependabot opens a pull request once a month if a GitHub Actions step is out of date; tests run on it, you merge.

## Learning what works (added 2026-11-25)

- **Filter tests (logged only):** every trade stores whether four research-backed filters would have
  blocked it (`rules.SHADOW_FILTERS`: lunch window, strict puts, volatility gate, news as a veto only,
  CPI/jobs-report days from `P1K_MACRO_DAYS`).
  The Friday scorecard shows how the trades each filter would have skipped actually did. Nothing changes
  until a filter passes an out-of-sample backtest (repo rule).
- **Claude as a forecaster:** each review now includes `win_prob`. The status shows its Brier score against
  simply guessing the average win rate.
- **Trades Claude said no to** are followed on paper with the same exit rules (filled at the mid) and
  compared with the trades it took.
- **Luck check:** average result per trade after costs with a 95% bootstrap range. If the range includes
  $0, the results so far can't be told from luck. It is also a go-live bar; see `GO_LIVE.md`.
- **Pinned versions:** GitHub installs `requirements-lock.txt` and a fixed Claude Code version, so an
  upstream release can't break trading mid-week. `requirements.txt` keeps ranges for your own computer.
- **One-contract winners:** with 1 contract, take profit 1 sells everything at +40%, so +80% and the
  trailing stop never apply. Each such trade is followed on paper as if it had kept running (stop at
  breakeven, +80% target, 20% trail, same end-of-day rules). The Friday scorecard compares the two.
- **Market conditions and best/worst point:** each trade stores time of day, gap, the day's range versus
  normal, and whether it went with SPY's move (`trades.context`), plus its best and worst price versus
  entry (`mfe`, `mae`). From 10 trades the Friday scorecard breaks results down by condition.
- **Holidays:** "pause 2 trading days" skips NYSE holidays (`P1K_MARKET_HOLIDAYS`).
- **Holding overnight:** every trade the 3:45 time stop sells is followed on paper for up to 3 more trading
  days (same stop, targets, trailing and expiry rules; gaps through the stop count at the gap price). The
  Friday scorecard compares selling at 3:45, holding 1 more day, and holding up to 3 days. The hold bar
  (`P1K_HOLD_GAIN`, +20%) only changes once this shows holding wins over 15-20 trades.

## Upgrades added 2026-12-01

- **Setup scoreboard (log only):** every setup that fires, traded or not, is scored on the STOCK: how far it
  moved the setup's way 30 minutes and 1 hour later and by the close, plus its best and worst point, and what
  happened to the setup (traded, no good contract, Claude said no, SPY against it, blocked). That is 30-90
  data points a day instead of one trade, so it shows which setups, names and times work within weeks. The
  scorecard button and the Friday scorecard print it.
- **Claude's notes after the close:** Claude reads the day (trades, skipped setups, the scoreboard, trades it
  said no to) and writes 3 short lessons in plain words, sent inside the evening message. The next morning's game plan
  and every trade review see the latest lessons. Text only: Claude still never places orders or changes limits.
- **More facts for Claude's grade:** today's volume on the last bar vs normal, the option's implied volatility
  vs the stock's last 20 days of real moves, days to expiry, the scoreboard for this setup and this name, and
  the bot's own record with this setup.
- **Best setup first:** when several setups fire in the same 5 minutes they are tried in this order: two
  setups agreeing, then the morning plan's bias (a setup against it goes last), then news, opening range,
  pullback, then the busier stock.
- **Next week's options for single stocks:** single-stock weeklies expire on Fridays only, so with a 7-day limit
  Thursdays had no usable contract, and this week's chain is often too wide. Single stocks may now use 8-14 day
  options when this week's fail (`P1K_MAX_DTE_STOCK`, 14). The nearest passing expiry still wins. Such trades
  are flagged as the `later_expiry` filter test.
- **Option too pricey test (log only):** `pricey_option` flags a trade whose option's implied volatility is
  1.5x+ the stock's real moves (`P1K_PRICEY_IV_RATIO`). Nothing is blocked.
- **Phone dashboard:** add the GitHub secret `DASHBOARD_PASSWORD` (12+ characters) and set Settings > Pages > Source
  to "GitHub Actions". After each trading run (and the scorecard button) the workflow publishes
  https://davidbog-finance.github.io/trading-bots/ . The repo is public, so the page is encrypted with your password;
  without it the page is a password box and scrambled data. Tabs: Overview (account, equity curve, open trade,
  live alerts from your ntfy topic, go-live checklist, today's setups-to-trades, limits, Claude's latest notes),
  Trades, Setups (scoreboard by setup, direction, time, outcome and symbol), Claude (game plan, grade record,
  notes), Tests (filter tests, paper tests, recent activity) and Controls. Controls has two sets of buttons:
  phone commands (status, pause, resume, sell open trade, kill) sent to the running bot through CONTROL_TOPIC with
  your PIN, and GitHub buttons (start a trading run, refresh the page, status, sell, kill) that need a fine-grained
  GitHub token with only "Actions: read and write" on this repo, pasted once and kept only in your phone's browser.
  On your computer: `DASHBOARD_PASSWORD=... python -m portfolio1k dashboard --out site`.
- **Watchlist swap:** META and AVGO are out, PLTR and HOOD are in (NFLX was tried and swapped back for MSFT after the
  first market-hours probe on 2026-12-01: NFLX failed on both sides, MSFT passed on both). The old three failed the contract
  filters on both sides even after the Nov 30 loosening (median spread 8-17% of the mid, open interest under 60),
  so their setups could never become trades. The scorecard button keeps probing a bench of names, the dropped
  three included (`P1K_PROBE_SYMBOLS`), so the watchlist can follow how option chains actually pass the filters.
- **"Less picky today" (phone `loose 1k <PIN>`, dashboard button; `strict 1k <PIN>` goes back):** for the rest of
  that day the bot still waits for a real setup and keeps every limit, size, stop and exit, but accepts option
  delta 0.30-0.65, spreads up to 10% of the mid (ETFs 4%), open interest 100+ (or 25+ with 200+ traded today),
  volume 100+, SPY moving the other way, and a Claude grade B (`P1K_LOOSE_*`). It never forces a trade. Trades it
  takes only because of it are flagged as the `loose_mode` filter test, so you can see if they pay.
- **Early-trade test (2026-12-01, log only):** every bot trade is tagged `early` when it opens before 10:30 New
  York (7:30 AM Pacific), because Claude's notes found the first 45 minutes weaker. The Friday message compares
  early and later trades after costs. Nothing about entries changes; a later start would be the owner's call after
  about 20 tagged trades.
- **"Trade a specific option" (phone `buy NVDA 142P 12/5 1k <PIN>`, add `qty 2` to cap contracts; dashboard form):**
  the running bot buys your pick at a limit near the ask with the normal 50% size and then manages it with exactly
  the same stop, take-profits, trailing stop and end-of-day exits as its own trades. Claude does not grade it and
  the bot's contract filters do not apply; it only refuses a broken quote (spread over 25%, `P1K_MANUAL_MAX_SPREAD_PCT`),
  an option expiring by the next trading day or more than 60 days out, or one contract costing more than the budget.
  Every account limit still applies (hours, pause, and any kill floor, open-trade limit, loss pause or trade cap that is
  switched on), a contract you already hold is refused, and it buys
  from 09:35 until 45 minutes before the close. Any ticker works, also off the watchlist. It shows as setup "Your pick".
- **Home-screen app:** the published page now has an app icon and manifest. On iPhone: open the page in Safari,
  Share > Add to Home Screen. It then opens full screen from its own icon, like an app; tick "Remember on this
  phone" once so it opens without the password. (A home-screen app keeps its own storage, so paste the GitHub key
  once more inside it.)
- **Trade screen with live option chains (dashboard menu > Trade):** type a ticker (or tap a watchlist name) and the
  page posts `chain NVDA #id` to your control topic. While a run is on, a listener thread in the bot (it only reads
  prices, never trades) fetches that symbol's chain from Alpaca and posts it to `<CONTROL_TOPIC>-chain` within a
  second or two: share price, expiry dates up to 60 days, and the 24 strikes nearest the price for calls and puts
  with bid, ask, delta, IV, open interest, and whether the contract passes the bot's own or the "less picky"
  filters. Tap a price to see the details and buy it through the normal `buy` command (same size, stop and exits).
  The tabs moved into a menu (the three-line button, top left).

## Watchlist check (added 2026-12-04)

`python -m portfolio1k validate [--symbols A,B]` (GitHub: options-agent > Run workflow > `validate`) checks a name
before it joins the watchlist, and places no orders. Empty = the watchlist plus `P1K_CANDIDATES`. For each name:

| Check | Pass |
| --- | --- |
| Live option chains, calls and puts | a contract passes the bot's own contract filters on both sides |
| Price | that contract fits the normal trade budget (equity x `P1K_STANDARD_PCT`) |
| Setups replayed on the last 20 sessions of 5-minute bars, with the SPY check | fire 0.3+ times a day, and the stock moves the trade's way on average in the next hour |
| Daily range / dollar volume | 1.2%+ a day / $1B+ a day |

The rules were set on the original watchlist and are not refitted, so the replay on a new name is an out-of-sample
check. It is small (about 20 setups per name) and the chain check is one moment, so treat a pass as "worth trading on
paper", not as proof. The scorecard button also prints setups, trades and skip reasons per name.

First run, Fri 2026-12-04 (budget about $400, 52 names): SPY, IWM, NFLX, ORCL and INTC passed; NFLX, ORCL and INTC
were added. QQQ, NVDA, TSLA, AMD and MSFT have liquid options, but at today's budget even their cheapest passing
contract costs more than one trade may spend ($500-2,700); with GOOGL (whose options failed the filters) that is why
the funnel shows QQQ, TSLA, AMD, MSFT and GOOGL with 0 trades from about 200 setups. They stay on the list for when
the account is bigger.
