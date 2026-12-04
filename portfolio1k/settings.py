"""Portfolio 1k settings. Every value can be overridden with an environment variable of the
same name prefixed with P1K_ (e.g. P1K_MAX_TRADES_DAY=1). Defaults follow the plan doc."""
import os


def _f(name, default):
    v = os.getenv("P1K_" + name, "")
    return float(v) if v.strip() else default


def _b(name, default):
    v = os.getenv("P1K_" + name, "")
    return v.strip().lower() in ("1", "true", "yes", "on") if v.strip() else default


def _l(name, default):
    v = os.getenv("P1K_" + name, "") or default
    return [s.strip().upper() for s in v.split(",") if s.strip()]


# 2026-12-01: MSFT, META and AVGO swapped for PLTR, NFLX and HOOD. On 11/30 the old three failed the contract
# filters on both sides after the loosening (median spreads 8-17% of mid, open interest under 60), so their setups
# could never become trades; the new three had the tightest chains of a 10-name bench probe. The scorecard button
# keeps probing the dropped names (P1K_PROBE_SYMBOLS) so they can come back.
# 2026-12-01 market-hours probe (10:46 ET): NFLX failed on both sides (nearest misses: spread 6% and 11% of mid),
# while MSFT passed on both (the 11/30 numbers were off-hours quotes). NFLX swapped back out for MSFT; NFLX joins
# the bench.
# NFLX, ORCL and INTC added 2026-12-04 after `python -m portfolio1k validate` (README "Watchlist check").
WATCHLIST = _l("WATCHLIST", "SPY,QQQ,IWM,AAPL,NVDA,AMZN,GOOGL,TSLA,AMD,PLTR,MSFT,HOOD,NFLX,ORCL,INTC")
# Names `python -m portfolio1k validate` checks besides the watchlist (none is traded until it is added above)
CANDIDATES = _l("CANDIDATES", "META,AVGO,NFLX,ORCL,MSTR,COIN,MU,SMCI,INTC,SOFI,UBER,BA,JPM,BAC,C,XLF,KRE,SMH,XLE,"
                              "GLD,SLV,TLT,DIA,ARM,MARA,RIVN,SNAP,DIS,XOM,CVX,CRWD,SHOP,BABA,PYPL,WMT,ADBE,CRM,"
                              "QCOM,MRVL,NKE")
ETFS = {"SPY", "QQQ", "IWM"}             # no earnings; tight $0.03 spread rule

# Contract filters ("What to trade")
MIN_DTE, MAX_DTE = int(_f("MIN_DTE", 2)), int(_f("MAX_DTE", 7))
# Single stocks may also use next week's options (added 2026-12-01). Their weekly options expire on Fridays only,
# so with a 7-day limit a Thursday had no usable expiry at all, and this week's chain is often too wide on the
# free feed. The picker still prefers the nearest passing expiry; trades that needed the later one are flagged
# ("later_expiry" filter test). ETFs have daily expiries and keep MAX_DTE.
MAX_DTE_STOCK = int(_f("MAX_DTE_STOCK", 14))
MIN_DELTA, MAX_DELTA = _f("MIN_DELTA", 0.40), _f("MAX_DELTA", 0.55)
MAX_SPREAD_PCT = _f("MAX_SPREAD_PCT", 0.05)
MAX_SPREAD_ETF = _f("MAX_SPREAD_ETF", 0.03)
MIN_OI = _f("MIN_OI", 1000)
MIN_VOLUME = _f("MIN_VOLUME", 500)
# Loosened 2026-11-30 (149 setups in 4 days, 114 had no contract pass, mostly on open interest and the ETF
# spread rule): short-dated ETF and mega-cap contracts are often brand new, so open interest is low while
# volume is in the thousands. A contract with OI_FLOOR+ open interest and LIQUID_VOLUME+ contracts traded
# today counts as liquid. ETF spreads may be $0.03 or MAX_SPREAD_ETF_PCT of the mid, whichever is larger
# (SPY near $700 makes ATM options $5+, where $0.03 is 0.5%). Trades that only pass the looser rules are
# flagged ("old_contract_rules" filter test) so the Friday report shows whether they cost more.
OI_FLOOR = _f("OI_FLOOR", 100)
LIQUID_VOLUME = _f("LIQUID_VOLUME", 1000)
MAX_SPREAD_ETF_PCT = _f("MAX_SPREAD_ETF_PCT", 0.02)

# "Less picky today" (phone command `loose`, dashboard button; ends at the close or with `strict`). Still waits
# for a real setup and keeps every risk limit, size, stop and exit; only these filters relax:
#   contracts: delta 0.30-0.65, spread up to 10% of the mid (ETFs 4%), open interest 100+ (or 25+ with 200+ traded
#   today), volume 100+; SPY moving the other way no longer blocks; a Claude grade B is taken instead of skipped.
LOOSE_MIN_DELTA, LOOSE_MAX_DELTA = _f("LOOSE_MIN_DELTA", 0.30), _f("LOOSE_MAX_DELTA", 0.65)
LOOSE_MAX_SPREAD_PCT, LOOSE_MAX_SPREAD_ETF_PCT = _f("LOOSE_MAX_SPREAD_PCT", 0.10), _f("LOOSE_MAX_SPREAD_ETF_PCT", 0.04)
LOOSE_MIN_OI, LOOSE_OI_FLOOR, LOOSE_LIQUID_VOLUME = _f("LOOSE_MIN_OI", 100), _f("LOOSE_OI_FLOOR", 25), _f("LOOSE_LIQUID_VOLUME", 200)
LOOSE_MIN_VOLUME = _f("LOOSE_MIN_VOLUME", 100)
# "Trade this option" (phone command `buy <contract>`, dashboard form): your pick, same size, stop and exits.
MANUAL_MAX_SPREAD_PCT = _f("MANUAL_MAX_SPREAD_PCT", 0.25)   # refuse only a plainly broken quote
MANUAL_MAX_DTE = int(_f("MANUAL_MAX_DTE", 60))

# Sizing
STANDARD_PCT, FULL_PCT = _f("STANDARD_PCT", 0.50), _f("FULL_PCT", 1.00)
STANDARD_STOP, FULL_STOP = _f("STANDARD_STOP", 0.30), _f("FULL_STOP", 0.25)
FULL_PORT_ENABLED = _b("FULL_PORT", False)   # retired 2026-11-20 by the owner; A+ trades use standard size
FULL_PER_WEEK = int(_f("FULL_PER_WEEK", 1))

# Exits
TP1, TP2, TRAIL = _f("TP1", 0.40), _f("TP2", 0.80), _f("TRAIL", 0.20)
# Paper fills are kinder than real ones. The scorecard and go-live check subtract this many dollars per
# contract per round trip (about 3 cents worse on each fill, x100 shares, plus small exchange fees).
REAL_COST_PER_CONTRACT = _f("REAL_COST_PER_CONTRACT", 6.0)
HOLD_OVERNIGHT_GAIN, HOLD_OVERNIGHT_DTE = _f("HOLD_GAIN", 0.20), int(_f("HOLD_DTE", 3))

# Risk limits
# 2026-12-01, David: no account kill floor ("the 1k is assumed as a loss already") and no limit on how many
# trades are open at once. 0 = off. To bring them back: P1K_KILL_PCT=0.50 (sell all and stop at 50% of
# deposits), P1K_MAX_OPEN=1 (one trade at a time). The per-trade stop and the 'kill 1k' phone command stay.
KILL_PCT = _f("KILL_PCT", 0)
MAX_OPEN = int(_f("MAX_OPEN", 0))
# 2026-12-01, David: no trade caps and no loss pauses; keep trading and learn from losses (Claude's nightly
# notes and every grade read the losses). 0 = off. The per-trade stop still applies.
# To bring a limit back: P1K_DAILY_LOSS=0.20, P1K_WEEKLY_LOSS=0.30, P1K_MAX_TRADES_DAY=2, P1K_MAX_TRADES_WEEK=8,
# P1K_STREAK_PAUSE_DAYS=2.
DAILY_LOSS, WEEKLY_LOSS = _f("DAILY_LOSS", 0), _f("WEEKLY_LOSS", 0)
MAX_TRADES_DAY, MAX_TRADES_WEEK = int(_f("MAX_TRADES_DAY", 0)), int(_f("MAX_TRADES_WEEK", 0))
STREAK_LOSSES, STREAK_PAUSE_DAYS, STREAK_STANDARD_TRADES = 3, int(_f("STREAK_PAUSE_DAYS", 0)), 3
QUOTE_MAX_AGE_SEC = _f("QUOTE_MAX_AGE", 30)

# Strong news = |score| >= 0.6 and materiality >= 0.7 (the plan's "8+ out of 10")
NEWS_MIN_SCORE, NEWS_MIN_MATERIALITY, NEWS_MAX_AGE_MIN = 0.6, 0.7, 90

# Times, New York (the plan's Pacific times + 3 h). Market 09:30-16:00.
PREMARKET = "08:30"
ORB_START, ORB_END = "09:45", "11:00"
PULLBACK_START = "10:00"
NEWS_START = "09:45"
ENTRY_END = "14:30"
EXPIRY_CLOSE = "15:30"                   # close anything expiring next trading day
EXPIRY_DAY_CLOSE = "15:00"               # and anything expiring TODAY by 3 pm (Alpaca force-sells from ~3:30)
TIME_STOP = "15:45"
SUMMARY = "16:15"
LOOP_SEC = _f("LOOP_SEC", 15)

# Fed decision days (14:00 ET): no entries 13:30-14:30. CPI/jobs come out at 08:30, before entries start.
# Override with P1K_FOMC_DAYS=... if the Fed moves a date.
# Decision days (2nd day of each meeting) from the Fed's calendar as of Nov 2026; tentative until confirmed.
FOMC_DAYS = set(_l("FOMC_DAYS", "2026-12-09,2027-01-27,2027-03-17,2027-04-28,2027-06-09,2027-07-28,"
                                "2027-09-15,2027-10-27,2027-11-17"))

# CPI and jobs-report days (08:30 ET releases), from the BLS schedule as of Nov 2026. Logged as a shadow
# test only ("macro_day"): the bot still trades them. Override with P1K_MACRO_DAYS=... if BLS moves one.
MACRO_DAYS = set(_l("MACRO_DAYS",
                    "2026-12-10,2027-01-13,2027-02-11,2027-03-10,2027-04-13,2027-05-12,2027-06-10,2027-07-14,"
                    "2027-08-11,2027-09-14,2027-10-14,2027-11-10,2027-12-10,"           # CPI
                    "2026-12-04,2027-01-08,2027-02-05,2027-03-05,2027-04-02,2027-05-07,2027-06-04,2027-07-02,"
                    "2027-08-06,2027-09-03,2027-10-08,2027-11-05,2027-12-03"))          # jobs report

# NYSE full-day closures, so "pause 2 trading days" skips holidays too.
MARKET_HOLIDAYS = set(_l("MARKET_HOLIDAYS",
                         "2026-11-26,2026-12-25,2027-01-01,2027-01-18,2027-02-15,2027-03-26,2027-05-31,"
                         "2027-06-18,2027-07-05,2027-09-06,2027-11-25,2027-12-24"))

USE_CLAUDE = _b("USE_CLAUDE", True)

# "Option too pricey" filter: the option's implied volatility vs the stock's last 20 days of real moves.
# auto (default): logged only until the trade log shows pricey options do worse (see rules.pricey_gate), then it
# skips them by itself and tells you. on: always skip them. off: log only, never skip.
PRICEY_IV_RATIO = _f("PRICEY_IV_RATIO", 1.5)
PRICEY_FILTER = (os.getenv("P1K_PRICEY_FILTER", "") or "auto").strip().lower()
PRICEY_MIN_TRADES = int(_f("PRICEY_MIN_TRADES", 20))     # trades with the test logged before auto can switch on
PRICEY_MIN_EACH = int(_f("PRICEY_MIN_EACH", 5))          # and at least this many on each side (pricey / not)
# Error brake: this many errors inside the window stops new buys (exits and stops keep working) until
# QUIET minutes pass with no new error, or you send 'resume 1k'.
ERROR_BRAKE_N = int(_f("ERROR_BRAKE_N", 5))
ERROR_BRAKE_WINDOW_MIN = _f("ERROR_BRAKE_WINDOW_MIN", 5)
ERROR_BRAKE_QUIET_MIN = _f("ERROR_BRAKE_QUIET_MIN", 15)
# Size by how jumpy the stock is: a stock whose last 20 days moved more than VOL_TARGET (annualised) gets a
# smaller budget, never below VOL_SIZE_FLOOR of normal, and never so small that a trade the normal budget could
# afford is skipped (it then buys 1 contract). Calmer names (SPY, QQQ) keep the full size. P1K_VOL_SIZE=false turns it off.
VOL_SIZE = _b("VOL_SIZE", True)
VOL_TARGET = _f("VOL_TARGET", 0.35)
VOL_SIZE_FLOOR = _f("VOL_SIZE_FLOOR", 0.7)
# Lock-in test (log only): what if the stop moved to breakeven once a trade was up LOCK_ARM, before the +40% trim?
LOCK_ARM = _f("LOCK_ARM", 0.20)
# Price recorder for the replay tool: quotes for up to RECORD_MAX contracts every 2 minutes, kept RECORD_DAYS (about 40 MB).
RECORD = _b("RECORD", True)
RECORD_MAX = int(_f("RECORD_MAX", 30))
RECORD_EVERY_SEC = _f("RECORD_EVERY_SEC", 120)
RECORD_DAYS = int(_f("RECORD_DAYS", 60))
# Filters Claude may suggest switching on or off after the close (you answer yes/no on the phone).
PROPOSABLE_FILTERS = ["lunch", "strict_puts", "vol_gate", "news_veto", "macro_day"]
PROPOSAL_MIN_TRADES = int(_f("PROPOSAL_MIN_TRADES", 20))
# Setup scoreboard: every setup is scored on the stock 30 and 60 minutes later and at the close.
SCOREBOARD_KEEP = int(_f("SCOREBOARD_KEEP", 4000))
# Password for the phone dashboard (GitHub secret DASHBOARD_PASSWORD). The page is encrypted with it.
DASHBOARD_PASSWORD = (os.getenv("DASHBOARD_PASSWORD", "") or "").strip()

# Option quotes: "indicative" is Alpaca's free feed (delayed trades, slightly altered quotes); "opra" needs
# the $99/month plan and a signed agreement. Named explicitly because Alpaca changed the default on 2026-11-10.
OPTION_FEED = (os.getenv("P1K_OPTION_FEED", "") or "indicative").strip().lower()
# Estimated exchange/regulatory fees per contract per side, used by the cost log (Alpaca passes these through).
FEE_PER_CONTRACT_SIDE = _f("FEE_PER_CONTRACT_SIDE", 0.05)
# Phone commands that change anything (pause, resume, close, kill, full, nofull) need this PIN in the message
# when it is set, e.g. "kill 4821". Set it as the GitHub secret CONTROL_PIN. status and help never need it.
CONTROL_PIN = (os.getenv("CONTROL_PIN", "") or "").strip()
DB_PATH = os.getenv("P1K_DB", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs", "portfolio1k.db"))
