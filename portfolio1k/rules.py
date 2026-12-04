"""Every Portfolio 1k rule as a pure function: no network, no clock, fully unit tested.

Bars are pandas DataFrames of today's 5-minute bars (open, high, low, close, volume) indexed by
bar START time in New York time. Only CLOSED bars are passed in (the runner drops the forming one).
"""
import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

import pandas as pd

from portfolio1k import settings as S


def hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def between(now: datetime, start: str, end: str) -> bool:
    return hm(start) <= now.time() < hm(end)


def close_adjusted(now: datetime, close: time | None) -> datetime:
    """The clock the end-of-day rules read. On a half day (close 13:00) it runs 3 h ahead, so the
    14:30 entry cutoff, 15:00/15:30 expiry closes and 15:45 time stop land at 11:30/12:00/12:30/12:45."""
    if close is None or close >= time(16, 0):
        return now
    return now + (datetime.combine(now.date(), time(16, 0)) - datetime.combine(now.date(), close))


# ---------- indicators ----------

def vwap(df: pd.DataFrame) -> pd.Series:
    tp = (df["high"] + df["low"] + df["close"]) / 3
    vol = df["volume"].replace(0, 1e-9)
    return (tp * vol).cumsum() / vol.cumsum()


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def opening_range(df: pd.DataFrame) -> tuple[float, float] | None:
    """High and low of the first 15 minutes (the 09:30, 09:35 and 09:40 bars)."""
    first = df[[hm("09:30") <= t.time() < hm("09:45") for t in df.index]]
    if len(first) < 3:
        return None
    return float(first["high"].max()), float(first["low"].min())


# ---------- setups ----------

@dataclass
class Signal:
    symbol: str
    setup: str              # orb | pullback | news
    direction: str          # call | put
    level: float            # the price that, if lost on a 5-min close, kills the idea (setup stop)
    note: str = ""
    extra: dict = field(default_factory=dict)


def orb_signal(sym: str, df: pd.DataFrame, now: datetime) -> Signal | None:
    """Setup 1: a 5-min bar closes beyond the 15-min opening range, on above-average volume,
    on the same side of VWAP. Only the FIRST bar that breaks counts (no chasing later bars)."""
    if not between(now, S.ORB_START, S.ORB_END) or len(df) < 4:
        return None
    rng = opening_range(df)
    if not rng:
        return None
    hi, lo = rng
    last, prev = df.iloc[-1], df.iloc[-2]
    vw = float(vwap(df).iloc[-1])
    avg_vol = float(df["volume"].iloc[:-1].mean())
    if last["volume"] <= avg_vol:
        return None
    if last["close"] > hi and prev["close"] <= hi and last["close"] > vw:
        return Signal(sym, "orb", "call", hi, f"closed {last['close']:.2f} above the opening-range high {hi:.2f}")
    if last["close"] < lo and prev["close"] >= lo and last["close"] < vw:
        return Signal(sym, "orb", "put", lo, f"closed {last['close']:.2f} below the opening-range low {lo:.2f}")
    return None


def pullback_signal(sym: str, df: pd.DataFrame, daily_closes: pd.Series, now: datetime) -> Signal | None:
    """Setup 2: daily trend up (last close above the 20-day average), price dips to VWAP or the
    9-bar EMA within the last 3 bars, then the newest bar makes a higher low and closes back above
    both. Mirror image for puts."""
    if not between(now, S.PULLBACK_START, S.ENTRY_END) or len(df) < 6 or len(daily_closes) < 20:
        return None
    sma20 = float(daily_closes.iloc[-20:].mean())
    trend_up = float(daily_closes.iloc[-1]) > sma20
    trend_dn = float(daily_closes.iloc[-1]) < sma20
    vw, e9 = vwap(df), ema(df["close"], 9)
    last, prev = df.iloc[-1], df.iloc[-2]
    recent = df.iloc[-4:-1]
    sup = max(float(vw.iloc[-1]), float(e9.iloc[-1]))
    res = min(float(vw.iloc[-1]), float(e9.iloc[-1]))
    if trend_up:
        touched = any(r["low"] <= max(vw.loc[t], e9.loc[t]) * 1.001 for t, r in recent.iterrows())
        if touched and last["low"] > prev["low"] and last["close"] > sup and last["close"] > last["open"]:
            return Signal(sym, "pullback", "call", float(vw.iloc[-1]), "uptrend pullback to VWAP/EMA9 held with a higher low")
    if trend_dn:
        touched = any(r["high"] >= min(vw.loc[t], e9.loc[t]) * 0.999 for t, r in recent.iterrows())
        if touched and last["high"] < prev["high"] and last["close"] < res and last["close"] < last["open"]:
            return Signal(sym, "pullback", "put", float(vw.iloc[-1]), "downtrend bounce to VWAP/EMA9 failed with a lower high")
    return None


def strong_news(rows: list, now_utc: datetime) -> dict | None:
    """The strongest fresh Claude-scored headline among `rows` (one symbol), or None."""
    best = None
    for r in rows:
        ts = datetime.fromisoformat(r["ts"])
        if now_utc - ts > timedelta(minutes=S.NEWS_MAX_AGE_MIN):
            continue
        if abs(r["score"]) >= S.NEWS_MIN_SCORE and r["materiality"] >= S.NEWS_MIN_MATERIALITY:
            if not best or abs(r["score"]) * r["materiality"] > abs(best["score"]) * best["materiality"]:
                best = r
    return best


def news_signal(sym: str, df: pd.DataFrame, news: dict | None, now: datetime) -> Signal | None:
    """Setup 3: strong fresh headline AND price confirms by closing beyond the prior 5-min bar."""
    if not news or not between(now, S.NEWS_START, S.ENTRY_END) or len(df) < 2:
        return None
    last, prev = df.iloc[-1], df.iloc[-2]
    if news["score"] > 0 and last["close"] > prev["high"]:
        return Signal(sym, "news", "call", float(prev["low"]), f"news: {news.get('headline', '')[:90]}", {"news": news})
    if news["score"] < 0 and last["close"] < prev["low"]:
        return Signal(sym, "news", "put", float(prev["high"]), f"news: {news.get('headline', '')[:90]}", {"news": news})
    return None


def spy_agrees(spy: pd.DataFrame, direction: str) -> bool:
    """No calls while SPY is below VWAP and falling; no puts while above VWAP and rising."""
    if len(spy) < 2:
        return False
    last, prev = spy["close"].iloc[-1], spy["close"].iloc[-2]
    vw = float(vwap(spy).iloc[-1])
    if direction == "call":
        return not (last < vw and last < prev)
    return not (last > vw and last > prev)


def merge_signals(sigs: list) -> list:
    """Same symbol and direction from two setups = a stronger (A+ candidate) signal."""
    by = {}
    for s in sigs:
        k = (s.symbol, s.direction)
        if k in by:
            by[k].extra.setdefault("also", []).append(s.setup)
            by[k].note += f"; also {s.setup}: {s.note}"
        else:
            by[k] = s
    return list(by.values())


# ---------- contract picker ----------

def tick(symbol_root: str, price: float) -> float:
    """Minimum option price increment: $0.01 on the penny-program ETFs and under $3, else $0.05."""
    return 0.01 if symbol_root in S.ETFS or price < 3 else 0.05


def round_tick(root: str, price: float, up: bool = False) -> float:
    t = tick(root, price)
    n = price / t
    return round((math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)) * t, 2)


def contract_problems(c: dict, underlying: str, today: date, earnings: date | None,
                      next_trading_day: date | None = None, strict: bool = False, loose: bool = False) -> list:
    """Why a contract fails 'What to trade' (empty list = passes). c has: expiry, delta, bid, ask, oi, volume.
    `next_trading_day`: a contract expiring by then would be force-sold at 15:30 today, so it is skipped
    (before a holiday, 2 calendar days can be just 1 trading day).
    strict=True: the tighter rules used until 2026-11-30 (OI 1000+ always, ETF spread $0.03 flat).
    loose=True: "less picky today" (settings LOOSE_*)."""
    bad = []
    dte = (c["expiry"] - today).days
    if not S.MIN_DTE <= dte <= max_dte(underlying):
        bad.append(f"{dte} days to expiry")
    elif next_trading_day and c["expiry"] <= next_trading_day:
        bad.append("expires next trading day")
    d = abs(c.get("delta") or 0)
    lo_d, hi_d = (S.LOOSE_MIN_DELTA, S.LOOSE_MAX_DELTA) if loose else (S.MIN_DELTA, S.MAX_DELTA)
    if not lo_d <= d <= hi_d:
        bad.append(f"delta {d:.2f}")
    bid, ask = c.get("bid") or 0, c.get("ask") or 0
    if bid <= 0 or ask <= 0 or ask < bid:
        bad.append("no two-sided quote")
    else:
        mid, spread = (bid + ask) / 2, ask - bid
        etf_pct = S.LOOSE_MAX_SPREAD_ETF_PCT if loose else S.MAX_SPREAD_ETF_PCT
        etf_max = S.MAX_SPREAD_ETF if strict else max(S.MAX_SPREAD_ETF, etf_pct * mid)
        if underlying in S.ETFS and spread > etf_max + 1e-9:
            bad.append(f"spread ${spread:.2f}")
        elif spread > (S.LOOSE_MAX_SPREAD_PCT if loose else S.MAX_SPREAD_PCT) * mid + 1e-9:
            bad.append(f"spread {spread / mid:.0%} of mid")
    oi, vol = c.get("oi") or 0, c.get("volume")
    min_oi, floor, liquid, min_vol = ((S.LOOSE_MIN_OI, S.LOOSE_OI_FLOOR, S.LOOSE_LIQUID_VOLUME, S.LOOSE_MIN_VOLUME) if loose
                                      else (S.MIN_OI, S.OI_FLOOR, S.LIQUID_VOLUME, S.MIN_VOLUME))
    busy = not strict and oi >= floor and vol is not None and vol >= liquid
    if oi < min_oi and not busy:
        bad.append(f"open interest {oi:.0f}")
    if c.get("volume") is not None and c["volume"] < min_vol:
        bad.append(f"volume {c['volume']:.0f}")
    if earnings and today <= earnings <= c["expiry"]:
        bad.append(f"earnings {earnings} before expiry")
    return bad


def max_dte(underlying: str) -> int:
    """ETFs have daily expiries, so this week's options are enough; single stocks may use next week's too."""
    return S.MAX_DTE if underlying in S.ETFS else max(S.MAX_DTE, S.MAX_DTE_STOCK)


def pick_contract(cands: list, underlying: str, today: date, earnings: date | None, budget: float,
                  next_trading_day: date | None = None, loose: bool = False):
    """Best passing contract that fits at least 1 whole contract in `budget`, or (None, reasons)."""
    ok, reasons = [], {}
    for c in cands:
        bad = contract_problems(c, underlying, today, earnings, next_trading_day, loose=loose)
        if not bad and contracts_for(budget, c["ask"]) < 1:
            bad = [f"1 contract costs ${c['ask'] * 100:.0f}, budget ${budget:.0f}"]
        if bad:
            for b in bad:
                key = b.split(" ")[0]
                reasons[key] = reasons.get(key, 0) + 1
            if "_closest" not in reasons or len(bad) < reasons["_closest_n"]:
                # the contract that came nearest to passing, and exactly what stopped it
                reasons["_closest"], reasons["_closest_n"] = "; ".join(bad), len(bad)
            continue
        ok.append(c)
    if not ok:
        reasons.pop("_closest_n", None)
        return None, reasons

    def rank(c):
        dte = (c["expiry"] - today).days
        # a Friday 3+ days out is preferred, but only within this week's window: next week's options are a fallback
        friday = c["expiry"].weekday() == 4 and 3 <= dte <= S.MAX_DTE
        return (not friday, dte, abs(abs(c["delta"]) - 0.475), (c["ask"] - c["bid"]) / c["ask"])
    return sorted(ok, key=rank)[0], reasons


# ---------- sizing ----------

def contracts_for(budget: float, ask: float) -> int:
    return int(budget // (ask * 100)) if ask > 0 else 0


def budget_for(tier: str, equity: float, cash: float) -> float:
    pct = S.FULL_PCT if tier == "full" else S.STANDARD_PCT
    return max(0.0, min(equity * pct, cash))


def stop_pct(tier: str) -> float:
    return S.FULL_STOP if tier == "full" else S.STANDARD_STOP


def choose_tier(sig: Signal, grade: str, spy_ok: bool, st: dict, week: str) -> tuple[str, str]:
    """Full port only when: enabled, Claude grades it A+, two setups agree, SPY agrees, the last trade
    was not a loss, no full port yet this week, and not in the post-losing-streak standard-only period."""
    why = []
    if not st.get("full_enabled", S.FULL_PORT_ENABLED):
        why.append("full port switched off")
    if grade != "A+":
        why.append(f"grade {grade}")
    if not sig.extra.get("also"):
        why.append("only one setup")
    if not spy_ok:
        why.append("SPY not agreeing")
    if st.get("last_result") == "loss":
        why.append("last trade lost")
    if st.get("full_week") == week and st.get("full_count", 0) >= S.FULL_PER_WEEK:
        why.append("already used this week's full port")
    if st.get("standard_only_left", 0) > 0:
        why.append("standard size after losing streak")
    return ("standard", "; ".join(why)) if why else ("full", "A+ and every full-port rule met")


# ---------- risk limits ----------

def iso_week(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def entry_block(st: dict, now: datetime, equity: float, deposits: float, open_count: int,
                fomc_days: set, close: time | None = None, start: str | None = None, end: str | None = None) -> str | None:
    """Why no new trade may open right now (None = allowed). `now` is New York time,
    `close` today's market close (earlier on half days). start/end override the entry hours.
    open_count is how many trades are open now (only matters when MAX_OPEN is set)."""
    today = now.date().isoformat()
    if st.get("killed"):
        return "killed (send 'resume 1k' to restart)"
    if S.KILL_PCT and deposits > 0 and equity <= deposits * S.KILL_PCT:
        return "KILL: equity at or below the account floor"
    if st.get("paused"):
        return "paused from phone"
    if S.MAX_OPEN and open_count >= S.MAX_OPEN:
        return "one position at a time" if S.MAX_OPEN == 1 else f"{S.MAX_OPEN} trades already open (the most at once)"
    if not (hm(start or S.NEWS_START) <= now.time() and close_adjusted(now, close).time() < hm(end or S.ENTRY_END)):
        return "outside entry hours" if not start else f"outside hours for your own picks ({start} to 45 min before the close)"
    if today in fomc_days and between(now, "13:30", "14:30"):
        return "Fed decision window"
    if S.STREAK_PAUSE_DAYS and st.get("pause_until") and today < st["pause_until"]:
        return f"paused until {st['pause_until']} ({st.get('pause_why', '')})"
    day_start = st.get("day_start_equity") if st.get("day") == today else None
    if S.DAILY_LOSS and day_start and equity <= day_start * (1 - S.DAILY_LOSS):
        return f"down {S.DAILY_LOSS:.0%}+ today"
    if S.WEEKLY_LOSS and st.get("week") == iso_week(now.date()) and st.get("week_start_equity") and \
            equity <= st["week_start_equity"] * (1 - S.WEEKLY_LOSS):
        return f"down {S.WEEKLY_LOSS:.0%}+ this week"
    if S.MAX_TRADES_DAY and st.get("day") == today and st.get("trades_day", 0) >= S.MAX_TRADES_DAY:
        return f"{S.MAX_TRADES_DAY} trades today already"
    if S.MAX_TRADES_WEEK and st.get("week") == iso_week(now.date()) and st.get("trades_week", 0) >= S.MAX_TRADES_WEEK:
        return f"{S.MAX_TRADES_WEEK} trades this week already"
    return None


def add_trading_days(d: date, n: int, holidays=None) -> date:
    """n market days after d, skipping weekends and NYSE holidays (settings.MARKET_HOLIDAYS)."""
    hol = S.MARKET_HOLIDAYS if holidays is None else holidays
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5 and d.isoformat() not in hol:
            n -= 1
    return d


def after_close(st: dict, result: str, today: date) -> dict:
    """Update streak counters when a trade closes. result: win | loss | flat."""
    st = dict(st)
    st["last_result"] = result
    if st.get("standard_only_left", 0) > 0:
        st["standard_only_left"] -= 1
    st["loss_streak"] = st.get("loss_streak", 0) + 1 if result == "loss" else 0
    if st["loss_streak"] >= S.STREAK_LOSSES and S.STREAK_PAUSE_DAYS > 0:
        st["pause_until"] = add_trading_days(today, S.STREAK_PAUSE_DAYS + 1).isoformat()
        st["pause_why"] = f"{S.STREAK_LOSSES} losses in a row"
        st["standard_only_left"] = S.STREAK_STANDARD_TRADES
        st["loss_streak"] = 0
    return st


# ---------- exits ----------

@dataclass
class Exit:
    qty: int
    reason: str
    kind: str               # stop | setup_stop | tp1 | tp2 | trail | time | expiry


def exit_decision(p: dict, mark: float, now: datetime, last_close: float | None, next_trading_day: date,
                  close: time | None = None) -> Exit | None:
    """What to sell now, if anything. p: entry, qty, tier, direction, level, expiry (date), tp1_done,
    high, stop (current stop price). `last_close` = underlying's last closed 5-min bar."""
    entry, qty = p["entry"], p["qty"]
    gain = mark / entry - 1
    if mark <= p["stop"]:
        return Exit(qty, f"stop hit ({gain:+.0%})", "stop")
    if last_close is not None and p.get("level"):
        if (p["direction"] == "call" and last_close < p["level"]) or (p["direction"] == "put" and last_close > p["level"]):
            return Exit(qty, f"setup failed: underlying closed {last_close:.2f} back through {p['level']:.2f}", "setup_stop")
    late = close_adjusted(now, close).time()   # end-of-day rules move earlier on half days
    if p["expiry"] <= now.date() and late >= hm(S.EXPIRY_DAY_CLOSE):
        return Exit(qty, "expires today (Alpaca force-sells expiring options before the close)", "expiry")
    if p["expiry"] <= next_trading_day and late >= hm(S.EXPIRY_CLOSE):
        return Exit(qty, "expires next trading day", "expiry")
    if late >= hm(S.TIME_STOP):
        dte = (p["expiry"] - now.date()).days
        if p["tier"] == "full" or not (gain >= S.HOLD_OVERNIGHT_GAIN and dte >= S.HOLD_OVERNIGHT_DTE):
            return Exit(qty, f"time stop ({gain:+.0%})", "time")
    if not p.get("tp1_done") and gain >= S.TP1:
        sell = qty // 2 if qty >= 2 else qty
        return Exit(sell, f"take profit 1 (+{gain:.0%})", "tp1")
    if p.get("tp1_done"):
        if gain >= S.TP2:
            return Exit(qty, f"take profit 2 (+{gain:.0%})", "tp2")
        if p.get("high") and mark <= p["high"] * (1 - S.TRAIL):
            return Exit(qty, f"trailing stop {S.TRAIL:.0%} under the high ({gain:+.0%})", "trail")
    return None


# ---------- scorecard ----------

def scorecard(trades: list, cost_per_contract: float = 0.0) -> dict:
    """trades: closed trades with pnl, qty, cost, kind, slip (stop slippage in % points, or None).
    cost_per_contract: dollars subtracted per contract per round trip, because paper fills are better
    than real ones. Every number in the card is AFTER that cost; paper_net is the raw paper result."""
    adj = [t["pnl"] - cost_per_contract * (t.get("qty") or 0) for t in trades]
    wins = [p for p in adj if p > 0]
    losses = [-p for p in adj if p < 0]
    eq, peak, dd = 0.0, 0.0, 0.0
    base = trades[0]["equity_before"] if trades else 0
    for p in adj:
        eq += p
        peak = max(peak, eq)
        if base:
            dd = max(dd, (peak - eq) / (base + peak))
    slips = [t["slip"] for t in trades if t.get("slip") is not None]
    return {"trades": len(trades), "win_rate": len(wins) / len(trades) if trades else 0.0,
            "profit_factor": (sum(wins) / sum(losses)) if losses else (math.inf if wins else 0.0),
            "net": sum(adj), "paper_net": sum(t["pnl"] for t in trades), "max_drawdown": dd,
            "avg_stop_slip": sum(slips) / len(slips) if slips else None}


def go_live_ready(card: dict, rule_breaks: int, ci: dict | None = None) -> list:
    """The plan's go-live bars that are NOT yet met (empty = ready). See portfolio1k/GO_LIVE.md.
    ci: expectancy_ci(); its low end must be above $0 (results better than luck)."""
    out = []
    if card["trades"] < 40:
        out.append(f"{card['trades']}/40 trades")
    if card["profit_factor"] < 1.3:
        out.append(f"profit factor {card['profit_factor']:.2f} < 1.3")
    if card["max_drawdown"] >= 0.35:
        out.append(f"max drawdown {card['max_drawdown']:.0%}")
    if card["avg_stop_slip"] is not None and card["avg_stop_slip"] >= 10:
        out.append(f"stop slippage {card['avg_stop_slip']:.0f} pts")
    if rule_breaks:
        out.append(f"{rule_breaks} rule breaks")
    if ci is not None and ci["lo"] <= 0:
        out.append(f"luck check: average per trade ${ci['mean']:+.0f}, 95% range ${ci['lo']:+.0f} to ${ci['hi']:+.0f} includes $0")
    return out


# ---------- order prices (patient limit orders instead of paying the full spread) ----------

def sell_ladder(root: str, bid: float, ask: float, steps: int = 4) -> list:
    """Limit prices for a patient sell: start at the mid and step down to the bid in `steps` moves
    (at least one tick each). Empty list = no usable quote, so the caller sells at market."""
    if bid <= 0 or ask <= 0 or ask < bid:
        return []
    start = round_tick(root, (bid + ask) / 2, up=True)
    if start >= ask:
        start = round_tick(root, ask - tick(root, ask), up=False)
    start = max(start, bid)
    step = max(tick(root, bid), round_tick(root, (start - bid) / steps, up=True))
    out, p = [], start
    while p > bid + 1e-9:
        out.append(round(p, 2))
        p = round(p - step, 2)
    out.append(round(bid, 2))
    return out


URGENT_EXITS = ("stop", "kill", "unknown", "manual")
QUICK_EXITS = ("setup_stop", "expiry")   # a short limit ladder first (about 15 s), then market


def more_session_today(now_et: datetime, is_open: bool, next_open_et: datetime | None,
                       cutoff: str = "15:55") -> bool:
    """Should a cloud run that just ended start another one? Yes while today's session still has
    time left (it is open now, or opens later today) and it is before `cutoff` New York time.
    GitHub's timer often skips runs, so each run hands off to the next instead of waiting for it."""
    hh, mm = (int(x) for x in cutoff.split(":"))
    if now_et.time() >= time(hh, mm):
        return False
    return is_open or (next_open_et is not None and next_open_et.date() == now_et.date())


def exit_is_urgent(kind: str) -> bool:
    """Stops, kills and your phone 'close' sell at market right away. Everything else tries a limit
    ladder first (see ladder_steps), then sells any remainder at market."""
    return kind in URGENT_EXITS


def ladder_steps(kind: str) -> int:
    """How many price steps the sell ladder takes from the mid down to the bid (about 5 s each).
    0 = market at once. 'Setup failed' and expiry exits get a short ladder: they should not wait long,
    but a market order on a thin 2-7 day option gives away much of the spread."""
    if exit_is_urgent(kind):
        return 0
    return 2 if kind in QUICK_EXITS else 4


# ---------- cost log ----------

def fill_cost(side: str, bid: float, ask: float, px: float) -> dict:
    """How much a fill gave up versus the mid at the moment of the order. side: buy | sell.
    Positive slip = paid more than mid (buy) or got less than mid (sell)."""
    if bid <= 0 or ask <= 0 or px <= 0:
        return {"mid": None, "slip": None, "slip_pct": None, "spread_pct": None}
    mid = (bid + ask) / 2
    slip = (px - mid) if side == "buy" else (mid - px)
    return {"mid": round(mid, 4), "slip": round(slip, 4), "slip_pct": round(slip / mid, 4),
            "spread_pct": round((ask - bid) / mid, 4)}


def cost_report(trades: list, fee_per_contract_side: float, days_live: float) -> dict | None:
    """Averages from the per-trade cost log. trades: closed trades with qty and the cost-log columns
    (entry_slip, exit_slip, entry_spread_pct). None = no trade has cost data yet."""
    rows = [t for t in trades if t.get("entry_slip") is not None]
    if not rows:
        return None
    n = len(rows)
    per_trade = []
    for t in rows:
        q = t.get("qty") or 0
        slip = (t.get("entry_slip") or 0) + (t.get("exit_slip") or 0)
        per_trade.append(slip * 100 * q + fee_per_contract_side * 2 * q)
    avg = sum(per_trade) / n
    per_year = n / max(days_live, 1) * 365
    return {"trades": n,
            "entry_slip_pct": sum(t.get("entry_slip_pct") or 0 for t in rows) / n,
            "exit_slip_pct": sum(t.get("exit_slip_pct") or 0 for t in rows if t.get("exit_slip_pct") is not None)
            / max(1, sum(1 for t in rows if t.get("exit_slip_pct") is not None)),
            "spread_pct": sum(t.get("entry_spread_pct") or 0 for t in rows) / n,
            "avg_round_trip": avg, "trades_per_year": per_year, "cost_per_year": avg * per_year}


# ---------- grade report card ----------

def grade_card(trades: list, cost_per_contract: float = 0.0) -> dict:
    """Win rate and average result per Claude grade (A+, A, B, rules-only), after the estimated real
    costs. trades: closed trades whose `claude` column is the JSON review saved at entry."""
    import json
    out: dict = {}
    for t in trades:
        try:
            review = json.loads(t.get("claude") or "{}") or {}
        except (ValueError, TypeError):
            review = {}
        g = "rules only" if "rules only" in str(review.get("reason") or "") else (review.get("grade") or "none")
        pnl = (t.get("pnl") or 0) - cost_per_contract * (t.get("qty") or 0)
        row = out.setdefault(g, {"trades": 0, "wins": 0, "net": 0.0})
        row["trades"] += 1
        row["wins"] += pnl > 0
        row["net"] += pnl
    for row in out.values():
        row["win_rate"] = row["wins"] / row["trades"]
        row["avg"] = row["net"] / row["trades"]
    return out


# ---------- phone commands ----------

SAFE_COMMANDS = {"status", "help", "no"}     # 'no' only turns down a suggestion, so it needs no PIN
COMMANDS = {"status", "help", "pause", "resume", "close", "kill", "full", "nofull", "loose", "strict", "buy",
            "yes", "no", "nofilters"}


def parse_command(text: str, pin: str, age_sec: float, max_age_sec: float = 600) -> tuple:
    """(command, problem). A command that changes anything needs the PIN somewhere in the message
    when a PIN is set ("kill 4821", "kill 1k 4821"). Messages older than max_age_sec are ignored, so
    an old command can never be replayed. problem is None when the command may run."""
    words = (text or "").strip().lower().split()
    words = [w for w in words if w != "1k"]
    if not words:
        return "", "empty"
    cmd, rest = words[0], words[1:]
    if cmd not in COMMANDS:
        return cmd, "unknown command"
    if age_sec > max_age_sec:
        return cmd, f"ignored: sent {age_sec / 60:.0f} min ago"
    if pin and cmd not in SAFE_COMMANDS and pin.lower() not in rest:
        return cmd, "missing or wrong PIN"
    return cmd, None


def loose_on(st: dict, today: date) -> bool:
    """'Less picky' lasts for the day it was switched on."""
    return st.get("loose_day") == today.isoformat()


def parse_buy(text: str, today: date, pin: str = "") -> tuple:
    """'buy NVDA261205P00142000 [qty 2] 1k 4821' or 'buy NVDA 142P 12/5 1k 4821' / 'buy nvda 142.5 put 12/5' ->
    (OCC symbol, contract cap or None, problem or None). Everything after '1k' (the PIN) is ignored."""
    words = (text or "").replace(",", " ").split()
    low = [w.lower() for w in words]
    if "1k" in low:
        words = words[:low.index("1k")]
    words = [w for w in words if w.lower() != "buy" and not (pin and w.lower() == pin.lower())]
    cap = None
    for i, w in enumerate(words):
        if w.lower() in ("qty", "x") and i + 1 < len(words) and words[i + 1].isdigit():
            cap = int(words[i + 1])
            words = words[:i] + words[i + 2:]
            break
    for w in words:
        if parse_occ(w.upper()):
            return w.upper(), cap, None
    if len(words) < 3:
        return None, cap, "say which option, e.g. 'buy NVDA 142P 12/5'"
    root = words[0].upper()
    if not root.isalpha():
        return None, cap, f"'{words[0]}' is not a ticker"
    strike = side = exp = None
    for w in words[1:]:
        lw = w.lower()
        if lw in ("call", "calls", "c"):
            side = "C"
        elif lw in ("put", "puts", "p"):
            side = "P"
        elif "/" in lw or "-" in lw:
            parts = lw.replace("-", "/").split("/")
            try:
                if len(parts[0]) == 4:          # 2026-12-05
                    exp = date(int(parts[0]), int(parts[1]), int(parts[2]))
                else:                           # 12/5 or 12/5/26
                    m, d = int(parts[0]), int(parts[1])
                    y = (2000 + int(parts[2]) % 100) if len(parts) > 2 else today.year
                    exp = date(y, m, d)
                    if len(parts) == 2 and exp < today:
                        exp = date(y + 1, m, d)
            except (ValueError, IndexError):
                return None, cap, f"can't read the date '{w}'"
        else:
            num = lw[:-1] if lw[-1:] in ("c", "p") else lw
            if lw[-1:] in ("c", "p"):
                side = lw[-1].upper()
            try:
                strike = float(num)
            except ValueError:
                return None, cap, f"can't read '{w}'"
    if strike is None or side is None or exp is None:
        return None, cap, "need ticker, strike, call or put, and expiry, e.g. 'buy NVDA 142P 12/5'"
    return f"{root}{exp:%y%m%d}{side}{round(strike * 1000):08d}", cap, None


def manual_problems(info: dict, bid: float, ask: float, today: date, next_trading_day: date | None,
                    budget: float) -> list:
    """Why your own pick can't be bought (empty = OK). Only sanity checks: the bot's own contract filters do
    NOT apply to a contract you chose, but the size, stop and exit rules do."""
    bad = []
    dte = (info["expiry"] - today).days
    if dte < 0:
        bad.append("that option has expired")
    elif next_trading_day and info["expiry"] <= next_trading_day:
        bad.append("it expires by the next trading day, so the expiry rule would sell it today")
    elif dte > S.MANUAL_MAX_DTE:
        bad.append(f"it is {dte} days out (limit {S.MANUAL_MAX_DTE})")
    if bid <= 0 or ask <= 0 or ask < bid:
        bad.append("no two-sided quote right now")
    elif (ask - bid) > S.MANUAL_MAX_SPREAD_PCT * (ask + bid) / 2:
        bad.append(f"the spread is {(ask - bid) / ((ask + bid) / 2):.0%} of the price (limit {S.MANUAL_MAX_SPREAD_PCT:.0%})")
    elif contracts_for(budget, ask) < 1:
        bad.append(f"one contract costs ${ask * 100:,.0f}, more than this trade's ${budget:,.0f} budget")
    return bad


def manual_block(st: dict, now: datetime, equity: float, deposits: float, open_count: int,
                 fomc_days: set, close: time | None = None) -> str | None:
    """The same limits as the bot's own entries, but your pick may be bought from 09:35 until 45 minutes
    before the close (15:15, or 12:15 on a half day); the bot's own setups stop at 14:30."""
    return entry_block(st, now, equity, deposits, open_count, fomc_days, close, start="09:35", end="15:15")


def parse_chain_request(text: str, today: date) -> dict | None:
    """'chain NVDA', 'chain nvda 2026-12-12 #k3x9' -> {"sym", "expiry" (date or None), "rid"}. None if not a
    chain request. Read-only (it only fetches prices), so it needs no PIN."""
    words = (text or "").split()
    if not words or words[0].lower() != "chain" or len(words) < 2:
        return None
    sym = words[1].upper()
    if not sym.isalpha() or len(sym) > 6:
        return None
    out = {"sym": sym, "expiry": None, "rid": ""}
    for w in words[2:]:
        if w.startswith("#"):
            out["rid"] = w[1:13]
        else:
            try:
                out["expiry"] = date.fromisoformat(w)
            except ValueError:
                pass
    return out


def chain_payload(sym: str, spot: float | None, expiries: list, expiry: date | None, rows: list, rid: str = "",
                  today: date | None = None, next_trading_day: date | None = None, n: int = 24,
                  limit: int = 3900) -> dict:
    """The option chain the dashboard shows, small enough for one ntfy message (4 KB).
    rows: {strike, side 'C'/'P', bid, ask, delta, iv, oi}. Keeps the n strikes nearest the share price
    (fewer if it would not fit). Each side lists [strike, bid, ask, delta, iv, open interest, ok], where ok = 1
    when the contract would also pass the bot's own filters (2 = passes 'less picky' only)."""
    import json as _json
    strikes = sorted({r["strike"] for r in rows})
    center = spot if spot else (strikes[len(strikes) // 2] if strikes else 0)
    near = sorted(sorted(strikes, key=lambda k: abs(k - center))[:n])

    def row(r):
        c = {"expiry": expiry, "delta": r.get("delta"), "bid": r.get("bid"), "ask": r.get("ask"),
             "oi": r.get("oi"), "volume": None}
        ok = 0
        if today and expiry:
            ok = 1 if not contract_problems(c, sym, today, None, next_trading_day) else \
                2 if not contract_problems(c, sym, today, None, next_trading_day, loose=True) else 0
        d = r.get("delta")
        return [r["strike"], round(r.get("bid") or 0, 2), round(r.get("ask") or 0, 2),
                round(abs(d), 2) if d is not None else None, round(r["iv"], 2) if r.get("iv") else None,
                int(r.get("oi") or 0), ok]

    while True:
        keep = set(near)
        body = {"rid": rid, "sym": sym, "spot": round(spot, 2) if spot else None,
                "expiries": [e.isoformat() for e in expiries][:16], "expiry": expiry.isoformat() if expiry else None,
                "calls": [row(r) for r in sorted(rows, key=lambda r: r["strike"]) if r["side"] == "C" and r["strike"] in keep],
                "puts": [row(r) for r in sorted(rows, key=lambda r: r["strike"]) if r["side"] == "P" and r["strike"] in keep]}
        if len(_json.dumps(body, separators=(",", ":"))) <= limit or len(near) <= 4:
            return body
        drop = max(near, key=lambda k: abs(k - center))
        near.remove(drop)


# ---------- rebuilding memory from Alpaca ----------

def parse_occ(symbol: str) -> dict | None:
    """'NVDA261120C00190000' -> root NVDA, expiry 2026-11-20, direction call, strike 190.0."""
    i = 0
    while i < len(symbol) and symbol[i].isalpha():
        i += 1
    rest = symbol[i:]
    if len(rest) != 15 or rest[6] not in "CP" or not rest[:6].isdigit() or not rest[7:].isdigit():
        return None
    return {"root": symbol[:i], "expiry": date(2000 + int(rest[:2]), int(rest[2:4]), int(rest[4:6])),
            "direction": "call" if rest[6] == "C" else "put", "strike": int(rest[7:]) / 1000}



# ---------- phone alerts: one clean format everywhere (pure, so tests pin the exact text) ----------

SETUP_NAMES = {"orb": "Opening-range breakout", "pullback": "VWAP pullback", "news": "News",
               "recovered": "Recovered from Alpaca", "manual": "Your pick"}


def fmt_money(x: float) -> str:
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def fmt_signed(x: float) -> str:
    """+$12.50 / -$190.00, for P&L."""
    return f"+${x:,.2f}" if x > 0 else fmt_money(x)


def contract_label(symbol: str) -> str:
    """'NVDA261127P00142500' -> 'NVDA 142.5P 11/27'. The raw symbol if it does not parse."""
    info = parse_occ(symbol)
    if not info:
        return symbol
    e = info["expiry"]
    return f"{info['root']} {info['strike']:g}{info['direction'][0].upper()} {e.month}/{e.day}"


def held_for(opened_iso: str | None, now: datetime) -> str:
    """'35m', '2h 05m' or '3d 4h' since the trade opened ('' if unknown)."""
    if not opened_iso:
        return ""
    try:
        mins = int((now - datetime.fromisoformat(opened_iso)).total_seconds() // 60)
    except (TypeError, ValueError):
        return ""
    if mins < 0:
        return ""
    if mins < 60:
        return f"{mins}m"
    if mins < 24 * 60:
        return f"{mins // 60}h {mins % 60:02d}m"
    return f"{mins // 1440}d {mins % 1440 // 60}h"


def setup_name(setup: str) -> str:
    """'orb+news' -> 'Opening-range breakout + News'."""
    return " + ".join(SETUP_NAMES.get(s, s) for s in (setup or "").split("+") if s) or "-"


def _short(text: str, n: int = 160) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 3].rstrip() + "..."


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def buy_alert(symbol: str, qty: int, price: float, stop: float, stop_pct: float, tp1: float, tp2: float,
              setup: str, note: str, grade: str, win_prob, reason: str, size: str, size_why: str = "") -> tuple:
    """(title, body) for a filled buy. Titles stay plain ASCII (HTTP headers)."""
    claude = ("You picked it (Claude didn't grade it)." if grade == "manual" else
              f"Claude: grade {grade}" + (f", {float(win_prob):.0%} chance to win" if win_prob is not None else "")
              + f". {_short(reason)}")
    lines = [f"Bought {qty} contract{'s' if qty != 1 else ''} at ${price:.2f}, cost {fmt_money(price * qty * 100)}.",
             f"Stop loss ${stop:.2f}: sells if it drops {stop_pct:.0%}.",
             f"Takes profit at ${price * (1 + tp1):.2f} (+{tp1:.0%}) and ${price * (1 + tp2):.2f} (+{tp2:.0%}).",
             f"Why: {setup_name(setup)}. {_cap(_short(note, 110))}" if grade != "manual" else "Why: your pick.",
             claude]
    return f"BUY {plain_contract(symbol)}", "\n".join(lines)


def sell_alert(symbol: str, qty: int, entry: float, price: float, pnl: float, cost: float, why: str,
               held: str = "", equity: float | None = None, day_pnl: float | None = None) -> tuple:
    """(title, body, tags) for a trade that is now fully closed. pnl covers every part of the trade."""
    pct = pnl / cost if cost else 0.0
    lines = [f"{_cap(plain_money(pnl))} ({pct:+.0%})" + (f" in {held}" if held else "") + ".",
             f"Sold {qty} at ${price:.2f} (bought at ${entry:.2f}).",
             f"Why: {why}."]
    if equity:
        lines.append(f"Account: {fmt_money(equity)}" + (f" ({fmt_signed(day_pnl)} today)" if day_pnl is not None else ""))
    tags = "white_check_mark" if pnl > 0 else "x" if pnl < 0 else "heavy_minus_sign"
    return f"SELL {plain_contract(symbol)} {pct:+.0%}", "\n".join(lines), tags


def trim_alert(symbol: str, sold: int, entry: float, price: float, left: int, new_stop: float) -> tuple:
    """(title, body) for take profit 1: part of the trade sold, the rest rides with a breakeven stop."""
    gain = price / entry - 1 if entry else 0.0
    body = (f"Sold {sold} at ${price:.2f} (bought at ${entry:.2f}) and locked in {fmt_signed((price - entry) * sold * 100)}.\n"
            f"Still holding {left}. The stop is now at what you paid (${new_stop:.2f}), so the rest can't lose money.")
    return f"SOLD HALF {plain_contract(symbol)} {gain:+.0%}", body


def trade_line(t: dict) -> str:
    """One closed trade for the daily summary: 'NVDA 142P 11/27  -$101.00 (-26%)  stop hit'."""
    pct = t["pnl"] / t["cost"] if t.get("cost") else 0.0
    why = (t.get("reason") or t.get("kind") or "").split(" (")[0]
    return f"{contract_label(t['symbol'])}: {fmt_signed(t['pnl'] or 0)} ({pct:+.0%})" + (f", {why}" if why else "")

def reconcile(local: dict | None, held: dict) -> tuple:
    """Compare the bot's memory with what Alpaca actually holds. held: {option symbol: qty} for every
    option position in the account. Returns (action, symbol): ok | adopt (Alpaca has a position the
    memory lost) | gone (memory has a trade Alpaca no longer holds) | resize (quantities differ)."""
    if local:
        q = held.get(local["symbol"], 0)
        if q == 0:
            return "gone", local["symbol"]
        if q != local["qty"]:
            return "resize", local["symbol"]
        return "ok", local["symbol"]
    opts = [s for s, q in held.items() if q > 0 and parse_occ(s)]
    if opts:
        return "adopt", sorted(opts)[0]
    return "ok", None


def reconcile_many(local: list, held: dict) -> list:
    """reconcile() for several open trades: one (action, symbol) per remembered trade, plus ('adopt', symbol)
    for every option Alpaca holds that the memory does not know."""
    out = [reconcile(p, held) for p in local]
    mine = {p["symbol"] for p in local}
    return out + [("adopt", s) for s in sorted(held) if s not in mine and held[s] > 0 and parse_occ(s)]


def busy_roots(positions: list) -> set:
    """Stocks the bot already has an open trade in. The bot opens at most one trade per stock at a time."""
    return {p["root"] for p in positions}


def bot_buys_since(orders: list, since_iso: str) -> int:
    """How many Portfolio 1k entries filled at or after since_iso (UTC ISO). orders: dicts with
    client_order_id, side, status, filled_at. Used to rebuild the trade counters if memory was lost."""
    n = 0
    for o in orders:
        cid = o.get("client_order_id") or ""
        if cid.startswith("p1k-") and not cid.startswith(("p1k-stop", "p1k-exit")) and o.get("side") == "buy" \
                and (o.get("status") == "filled" or (o.get("qty") or 0) > 0) \
                and (o.get("filled_at") or "") >= since_iso:
            n += 1
    return n


# ---------- near-miss report ----------

SKIP_LABELS = {"skip:spy": "SPY was moving the other way", "skip:contract": "no option passed the spread/OI/expiry filters",
               "skip:claude": "Claude said no", "skip:size": "one contract cost more than the budget",
               "skip:fill": "order didn't fill in 60 s", "skip:held": "already in a trade on that stock",
               "skip:pricey": "the option was priced for a much bigger move than the stock usually makes",
               "skip:filter": "a filter you switched on (from Claude's suggestion) blocked it"}


def near_miss(events: list, examples: int = 3) -> str:
    """The day's setups in plain words: how many fired, how many became trades, why the rest were skipped,
    and a few examples. events: dicts with kind and text (oldest first). '' when no setup fired."""
    seen = [e for e in events if e["kind"] == "setup"]
    if not seen:
        return ""
    bought = sum(e["kind"] == "BUY" for e in events)
    skips = [e for e in events if e["kind"].startswith("skip:")]
    lines = [f"{len(seen)} setup{'s' if len(seen) != 1 else ''} fired today, {bought} became a trade."]
    counts: dict = {}
    for e in skips:
        counts[e["kind"]] = counts.get(e["kind"], 0) + 1
    for k, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        lines.append(f"- {n} skipped: {SKIP_LABELS.get(k, k)}")
    if skips:
        lines.append("Examples:\n" + "\n".join("- " + _short(e["text"], 120) for e in skips[-examples:]))
    return "\n".join(lines)


# ---------- shadow tests: research-backed filters, logged only (they never change a trade) ----------

SHADOW_FILTERS = {
    "lunch": "no new entries 11:30-13:30 (intraday momentum pauses at lunch)",
    "strict_puts": "puts only when SPY is down 0.3%+ on the day and below its VWAP",
    "vol_gate": "only when today's range is at least 3/4 of the stock's typical daily move",
    "news_veto": "Claude's news score may only block trades, not start them",
    "macro_day": "no new entries on CPI or jobs-report days (like Fed days)",
    "old_contract_rules": "the stricter contract rules used until Nov 30 (open interest 1000+, ETF spread $0.03)",
    "later_expiry": "this week's options only: no single-stock contract 8-14 days out (added Dec 1)",
    "pricey_option": "skip when the option's implied volatility is 1.5x+ the stock's last 20 days of real moves",
    "loose_mode": "trades only the normal rules allow (no 'less picky' trades)",
    "early": "no new entries before 10:30 New York, 7:30 AM Pacific (owner's test, Dec 1)",
}


def shadow_filters(sig, now: datetime, df: pd.DataFrame, daily_closes, spy: pd.DataFrame | None) -> dict:
    """{filter: True if it WOULD have blocked this entry}. Pure; the result is stored with the trade."""
    out = {"lunch": between(now, "11:30", "13:30")}
    strict = False
    if sig.direction == "put" and spy is not None and len(spy):
        o, last = float(spy["open"].iloc[0]), float(spy["close"].iloc[-1])
        strict = not (last <= o * 0.997 and last < float(vwap(spy).iloc[-1]))
    out["strict_puts"] = strict
    closes = [float(x) for x in list(daily_closes)[-15:]]
    moves = [abs(b / a - 1) for a, b in zip(closes, closes[1:]) if a]
    rng = (float(df["high"].max()) - float(df["low"].min())) / float(df["open"].iloc[0]) if len(df) else 0.0
    out["vol_gate"] = bool(moves) and rng < 0.75 * (sum(moves) / len(moves))
    out["news_veto"] = sig.setup == "news" and not sig.extra.get("also")
    out["macro_day"] = now.date().isoformat() in S.MACRO_DAYS
    out["early"] = now.time() < time(10, 30)
    return out


def shadow_report(trades: list, cost_per_contract: float = 0.0) -> list:
    """One line per filter: how the trades it would have skipped actually did. trades: closed trades
    with a 'shadow' JSON dict, pnl and qty. Needs about 20+ trades per side before it means much."""
    import json as _json
    rows = []
    for t in trades:
        try:
            sh = _json.loads(t.get("shadow") or "{}")
        except (TypeError, ValueError):
            sh = {}
        if sh:
            rows.append((sh, t["pnl"] - cost_per_contract * (t.get("qty") or 0)))
    out = []
    for name in SHADOW_FILTERS:
        blocked = [p for sh, p in rows if sh.get(name)]
        kept = [p for sh, p in rows if name in sh and not sh.get(name)]
        if not blocked and not kept:
            continue
        out.append(f"{name}: would have skipped {len(blocked)} of {len(blocked) + len(kept)} "
                   f"(those made ${sum(blocked):+,.0f}; the rest ${sum(kept):+,.0f})")
    return out


# ---------- Claude as a forecaster, and the trades it said no to ----------

def brier(trades: list) -> dict | None:
    """Score Claude's win_prob against what happened (0 = perfect, 0.25 = coin flip). Compared with
    always guessing the overall win rate: Claude adds value only if its score is lower."""
    import json as _json
    pairs = []
    for t in trades:
        try:
            wp = _json.loads(t.get("claude") or "{}").get("win_prob")
        except (TypeError, ValueError):
            wp = None
        if wp is not None:
            pairs.append((float(wp), 1.0 if t["pnl"] > 0 else 0.0))
    if not pairs:
        return None
    base = sum(o for _, o in pairs) / len(pairs)
    return {"n": len(pairs), "brier": sum((p - o) ** 2 for p, o in pairs) / len(pairs),
            "base": sum((base - o) ** 2 for _, o in pairs) / len(pairs),
            "avg_prob": sum(p for p, _ in pairs) / len(pairs), "win_rate": base}


def ghost_step(g: dict, mark: float, now: datetime, last_close: float | None, next_trading_day: date,
               close: time | None = None) -> tuple:
    """Follow a trade Claude rejected, on paper, with the same exit rules (2 contracts, filled at the mid).
    Returns (g, None) while open, or (g, result as a fraction of the premium) once closed."""
    g = dict(g)
    g["high"] = max(g.get("high", g["entry"]), mark)
    ex = exit_decision({**g, "expiry": date.fromisoformat(g["expiry"])}, mark, now, last_close,
                       next_trading_day, close)
    if not ex:
        return g, None
    px = max(mark, 0.0)
    if ex.qty < g["qty"]:
        g["realized"] = g.get("realized", 0.0) + (px - g["entry"]) * ex.qty
        g["qty"] -= ex.qty
        g["tp1_done"], g["stop"] = True, g["entry"]
        return g, None
    total = g.get("realized", 0.0) + (px - g["entry"]) * ex.qty
    return g, total / (g["entry"] * g["qty0"])


# ---------- luck check ----------

def expectancy_ci(trades: list, cost_per_contract: float = 0.0, n_boot: int = 4000) -> dict | None:
    """Average P&L per trade after costs with a 95% bootstrap range. If the range includes $0, the
    results so far can't be told apart from luck."""
    import random
    pnl = [t["pnl"] - cost_per_contract * (t.get("qty") or 0) for t in trades]
    if len(pnl) < 5:
        return None
    rnd = random.Random(7)
    means = sorted(sum(rnd.choice(pnl) for _ in pnl) / len(pnl) for _ in range(n_boot))
    lo, hi = means[int(0.025 * n_boot)], means[int(0.975 * n_boot) - 1]
    verdict = ("probably a real edge so far" if lo > 0 else "losing, more than luck explains" if hi < 0
               else "can't tell from luck yet")
    return {"n": len(pnl), "mean": sum(pnl) / len(pnl), "lo": lo, "hi": hi, "verdict": verdict}


# ---------- "let one-contract winners run", tested on paper ----------

def runner_ghost(p: dict, mark: float, sold_at: float) -> dict:
    """A 1-contract trade just sold everything at take profit 1. Follow the same contract on paper as if
    it had kept running: stop at breakeven, take profit 2 or the trailing stop, same end-of-day rules
    (exactly what the second half of a 2-lot trade does). sold_at: the real sale price."""
    return {"symbol": p["symbol"], "root": p["root"], "direction": p["direction"], "tier": p.get("tier", "standard"),
            "setup": p.get("setup"), "qty": 1, "qty0": 1, "entry": p["entry"], "stop": p["entry"], "tp1_done": True,
            "high": max(mark, sold_at), "level": p.get("level"), "expiry": p["expiry"], "opened": p.get("opened"),
            "trade_id": p.get("trade_id"), "actual": round(sold_at / p["entry"] - 1, 4) if p["entry"] else 0.0}


def runner_report(results: list) -> str:
    """Friday line: one-contract winners sold at +40% versus letting them run. results: dicts with
    actual and result (fractions of the premium)."""
    if not results:
        return ""
    n = len(results)
    act = sum(r["actual"] for r in results) / n
    run = sum(r["result"] for r in results) / n
    better = sum(r["result"] > r["actual"] for r in results)
    verdict = ("letting them run is ahead" if run > act else "selling at +40% is ahead") + \
              (" (under 10 trades is mostly luck)" if n < 10 else "")
    return (f"One-contract winners ({n}): sold at {act:+.0%} on average; letting them run would have made "
            f"{run:+.0%} ({better} of {n} better): {verdict}")


# ---------- market conditions and best/worst point, recorded with every trade ----------

def trade_context(sig, now: datetime, df: pd.DataFrame, daily_closes, spy: pd.DataFrame | None) -> dict:
    """Conditions at entry, stored with the trade so later reports can say WHEN the setups work.
    Pure; any piece that can't be computed is left out."""
    ctx = {"time": "open" if now.time() < time(10, 30) else "midday" if now.time() < time(13, 30) else "afternoon",
           "weekday": now.strftime("%a")}
    closes = [float(x) for x in list(daily_closes)[-15:]]
    if df is not None and len(df):
        o = float(df["open"].iloc[0])
        if closes and closes[-1]:
            ctx["gap"] = round(o / closes[-1] - 1, 4)
        moves = [abs(b / a - 1) for a, b in zip(closes, closes[1:]) if a]
        if moves and o:
            rng = (float(df["high"].max()) - float(df["low"].min())) / o
            ctx["range_vs_avg"] = round(rng / (sum(moves) / len(moves)), 2)
    if spy is not None and len(spy):
        so, sl = float(spy["open"].iloc[0]), float(spy["close"].iloc[-1])
        if so:
            ctx["spy_day"] = round(sl / so - 1, 4)
            up = sl >= so
            ctx["with_spy"] = (sig.direction == "call") == up
        ctx["spy_above_vwap"] = sl > float(vwap(spy).iloc[-1])
    return ctx


def _ctx_buckets(ctx: dict) -> dict:
    out = {"time of day": ctx.get("time")}
    if "with_spy" in ctx:
        out["SPY"] = "with SPY's move" if ctx["with_spy"] else "against SPY's move"
    if "gap" in ctx:
        out["gap"] = "gap over 1%" if abs(ctx["gap"]) > 0.01 else "gap under 1%"
    if "range_vs_avg" in ctx:
        out["volatility"] = "busy day" if ctx["range_vs_avg"] >= 1 else "quiet day"
    return {k: v for k, v in out.items() if v}


def context_report(trades: list, cost_per_contract: float = 0.0, min_trades: int = 10) -> list:
    """Win rate and net result by market condition. Empty until min_trades trades carry context."""
    import json as _json
    rows = []
    for t in trades:
        try:
            ctx = _json.loads(t.get("context") or "{}")
        except (TypeError, ValueError):
            ctx = {}
        if ctx:
            rows.append((_ctx_buckets(ctx), t["pnl"] - cost_per_contract * (t.get("qty") or 0)))
    if len(rows) < min_trades:
        return []
    out = []
    for dim in ("time of day", "SPY", "gap", "volatility"):
        groups: dict = {}
        for b, pnl in rows:
            if dim in b:
                groups.setdefault(b[dim], []).append(pnl)
        if groups:
            out.append(f"{dim}: " + "; ".join(f"{k} {len(v)} trades, win {sum(x > 0 for x in v) / len(v):.0%}, "
                                               f"net ${sum(v):+,.0f}" for k, v in sorted(groups.items())))
    return out


def excursion_report(trades: list) -> str:
    """Best and worst point during each trade (vs the entry price): are the stops too tight, and do
    winners get given back?"""
    rows = [t for t in trades if t.get("mfe") is not None and t.get("mae") is not None]
    if len(rows) < 5:
        return ""
    wins = [t for t in rows if t["pnl"] > 0]
    losses = [t for t in rows if t["pnl"] <= 0]
    parts = []
    if wins:
        parts.append(f"winners dipped to {sum(t['mae'] for t in wins) / len(wins):+.0%} on average before working")
    if losses:
        gave = sum(t["mfe"] >= 0.20 for t in losses)
        parts.append(f"{gave} of {len(losses)} losers were up +20% or more at some point")
    return f"Best/worst points ({len(rows)} trades): " + "; ".join(parts)


# ---------- trade funnel: where setups drop out (to tune for about one good trade a day) ----------

def funnel_report(events: list) -> list:
    """Setups -> skips by reason -> trades, per day and in total, plus which contract filters fail most
    and Claude's grades on rejections. events: dicts with ts, kind, text (any order)."""
    import ast
    import re
    days: dict = {}
    filters: dict = {}
    closest: dict = {}
    grades: dict = {}
    for e in events:
        k, day = e["kind"], (e.get("ts") or "")[:10]
        if k in ("setup", "BUY") or k.startswith("skip:"):
            d = days.setdefault(day, {})
            d[k] = d.get(k, 0) + 1
        if k == "skip:contract":
            m = re.search(r"\((\{.*\})\)\s*$", e["text"])
            if m:
                try:
                    for f, n in ast.literal_eval(m.group(1)).items():
                        if isinstance(n, int):
                            filters[f] = filters.get(f, 0) + n
                        elif f == "_closest":
                            only = n.split(" ")[0] if ";" not in n else "two or more"
                            closest[only] = closest.get(only, 0) + 1
                except (ValueError, SyntaxError):
                    pass
        if k == "skip:claude":
            m = re.search(r"Claude (A\+|A|B|C|none)\b", e["text"])
            g = m.group(1) if m else "unavailable"
            grades[g] = grades.get(g, 0) + 1
    if not days:
        return []
    out = []
    for day in sorted(days):
        d = days[day]
        skips = ", ".join(f"{k[5:]} {n}"
                          for k, n in sorted(d.items()) if k.startswith("skip:"))
        out.append(f"{day}: {d.get('setup', 0)} setups, {d.get('BUY', 0)} trades" + (f" (skipped: {skips})" if skips else ""))
    tot: dict = {}
    for d in days.values():
        for k, n in d.items():
            tot[k] = tot.get(k, 0) + n
    out.append(f"Total {len(days)} days: {tot.get('setup', 0)} setups, {tot.get('BUY', 0)} trades; "
               + ", ".join(f"{k[5:]} {n}" for k, n in sorted(tot.items(), key=lambda kv: -kv[1]) if k.startswith("skip:")))
    if filters:
        out.append("Contract filter failures (contracts): " + ", ".join(f"{f} {n}" for f, n in sorted(filters.items(), key=lambda kv: -kv[1])))
    if closest:
        out.append("Nearest contract was blocked only by: " + ", ".join(f"{f} {n}" for f, n in sorted(closest.items(), key=lambda kv: -kv[1])))
    if grades:
        out.append("Claude rejections by grade: " + ", ".join(f"{g} {n}" for g, n in sorted(grades.items())))
    return out


# ---------- "hold overnight instead of selling at 3:45", tested on paper ----------

HOLD_TEST_DAYS = 3


def hold_ghost(p: dict, sold_at: float, today: date) -> dict:
    """A trade was just sold by the 3:45 time stop. Follow the same contracts on paper for up to
    HOLD_TEST_DAYS more trading days with the same stop, targets, trailing and expiry rules (the setup stop
    is left out: it is a same-day rule). Records the value at each later day's 3:45 as a checkpoint."""
    return {"symbol": p["symbol"], "root": p["root"], "direction": p["direction"], "tier": "standard",
            "setup": p.get("setup"), "qty": p["qty"], "qty0": p["qty"], "entry": p["entry"], "stop": p["stop"],
            "tp1_done": bool(p.get("tp1_done")), "high": max(p.get("high", p["entry"]), sold_at), "level": None,
            "expiry": p["expiry"], "opened": p.get("opened"), "trade_id": p.get("trade_id"), "realized": 0.0,
            "actual": round(sold_at / p["entry"] - 1, 4) if p["entry"] else 0.0, "start_day": today.isoformat(),
            "hold_until": add_trading_days(today, HOLD_TEST_DAYS).isoformat(), "checkpoints": []}


def hold_step(g: dict, mark: float, now: datetime, next_trading_day: date, close: time | None = None) -> tuple:
    """Advance a hold_ghost. Returns (g, None) while open, or (g, result as a fraction of the premium)."""
    g = dict(g)
    today = now.date().isoformat()
    if today <= g["start_day"]:
        return g, None
    g["high"] = max(g.get("high", g["entry"]), mark)

    def value(px):
        return (g.get("realized", 0.0) + (px - g["entry"]) * g["qty"]) / (g["entry"] * g["qty0"])

    late = close_adjusted(now, close).time() >= hm(S.TIME_STOP)
    if late and today >= g["hold_until"]:
        return g, value(max(mark, 0.0))
    ex = exit_decision({**g, "expiry": date.fromisoformat(g["expiry"])}, mark, now, None, next_trading_day, close)
    if late and not any(c["day"] == today for c in g["checkpoints"]):
        g["checkpoints"] = [*g["checkpoints"], {"day": today, "result": round(value(max(mark, 0.0)), 4)}]
    if not ex or ex.kind == "time":
        return g, None
    px = max(mark, 0.0)
    if ex.qty < g["qty"]:
        g["realized"] = g.get("realized", 0.0) + (px - g["entry"]) * ex.qty
        g["qty"] -= ex.qty
        g["tp1_done"], g["stop"] = True, g["entry"]
        return g, None
    return g, value(px)


def hold_report(results: list) -> str:
    """Friday line: trades sold at 3:45 versus holding 1 more day and up to HOLD_TEST_DAYS more days."""
    if not results:
        return ""
    n = len(results)
    act = sum(r["actual"] for r in results) / n
    day1 = sum(r.get("day1", r["result"]) for r in results) / n
    full = sum(r["result"] for r in results) / n
    best = max((("selling at 3:45", act), ("holding 1 more day", day1), (f"holding up to {HOLD_TEST_DAYS} days", full)),
               key=lambda kv: kv[1])[0]
    return (f"Held overnight test ({n}): sold at 3:45 {act:+.0%} on average; 1 more day {day1:+.0%}; "
            f"up to {HOLD_TEST_DAYS} days {full:+.0%}. Best so far: {best}"
            + (" (under 15 trades is mostly luck)" if n < 15 else ""))


# ---------- setup scoreboard: every setup scored on the stock, traded or not ----------

def setup_record(sig, df: pd.DataFrame, now: datetime) -> dict | None:
    """A setup to score later: the stock's price when it fired (last closed 5-min bar) and which way it
    pointed. Every setup gets one, whatever happens to it (traded, skipped, blocked)."""
    if df is None or not len(df):
        return None
    return {"ts": now.isoformat(timespec="seconds"), "day": now.date().isoformat(), "sym": sig.symbol,
            "setup": "+".join([sig.setup, *sig.extra.get("also", [])]), "dir": sig.direction,
            "time": "open" if now.time() < time(10, 30) else "midday" if now.time() < time(13, 30) else "afternoon",
            "bar": df.index[-1].isoformat(), "px": round(float(df["close"].iloc[-1]), 4), "fate": None,
            "m30": None, "m60": None, "close": None, "best": 0.0, "worst": 0.0}


def setup_update(rec: dict, df: pd.DataFrame | None, final: bool = False) -> tuple:
    """Score a setup with today's 5-min bars: the stock's move IN THE SETUP'S DIRECTION 30 and 60 minutes
    after it fired, at the close (final=True, or the bars reach 15:55), and its best and worst point.
    Returns (rec, done)."""
    rec = dict(rec)
    if df is not None and len(df) and rec.get("px"):
        t0 = datetime.fromisoformat(rec["bar"])
        sign = 1.0 if rec["dir"] == "call" else -1.0
        px = rec["px"]
        after = df[df.index > t0]
        if len(after):
            hi = sign * (float(after["high"].max() if sign > 0 else after["low"].min()) / px - 1)
            lo = sign * (float(after["low"].min() if sign > 0 else after["high"].max()) / px - 1)
            rec["best"], rec["worst"] = round(max(rec.get("best", 0.0), hi), 5), round(min(rec.get("worst", 0.0), lo), 5)
            for key, mins in (("m30", 30), ("m60", 60)):
                if rec.get(key) is None:
                    hit = after[after.index >= t0 + timedelta(minutes=mins)]
                    if len(hit):
                        rec[key] = round(sign * (float(hit["close"].iloc[0]) / px - 1), 5)
            rec["last"] = round(sign * (float(after["close"].iloc[-1]) / px - 1), 5)
            if after.index[-1].time() >= time(15, 55):
                final = True
    if final:
        rec["close"] = rec.get("last", 0.0)
        return rec, True
    return rec, False


def _board_stats(rows: list) -> str:
    n = len(rows)
    m60 = [r["m60"] for r in rows if r.get("m60") is not None]
    cl = [r["close"] for r in rows if r.get("close") is not None]
    parts = [f"{n} setups"]
    if m60:
        parts.append(f"1 hr {sum(m60) / len(m60):+.2%} avg, right {sum(x > 0 for x in m60) / len(m60):.0%}")
    if cl:
        parts.append(f"close {sum(cl) / len(cl):+.2%}")
    return ", ".join(parts)


def scoreboard_stats(results: list, setup: str | None = None, direction: str | None = None,
                     symbol: str | None = None) -> dict | None:
    """Numbers for one slice of the scoreboard (for Claude's review): n, average 1-hour move, share right."""
    rows = [r for r in results if (setup is None or r["setup"].split("+")[0] == setup)
            and (direction is None or r["dir"] == direction) and (symbol is None or r["sym"] == symbol)
            and r.get("m60") is not None]
    if not rows:
        return None
    m = [r["m60"] for r in rows]
    return {"n": len(rows), "avg_1h_move": round(sum(m) / len(m), 5), "right_1h": round(sum(x > 0 for x in m) / len(m), 3)}


def scoreboard_report(results: list, min_n: int = 5) -> list:
    """The setup scoreboard, one line per slice: how far the STOCK moved the setup's way 1 hour later
    and by the close, by setup, direction, time of day and what happened to the setup. A setup with an
    edge shows a positive average and right > 50% across many setups; under ~50 setups a slice is noise."""
    if len(results) < min_n:
        return []
    out = [f"All: {_board_stats(results)}"]
    dims = (("setup", lambda r: r["setup"].split("+")[0] + (" (2 setups agreed)" if "+" in r["setup"] else "")),
            ("direction", lambda r: r["dir"] + "s"),
            ("time", lambda r: r.get("time") or "?"),
            ("what happened", lambda r: r.get("fate") or "?"))
    for name, key in dims:
        groups: dict = {}
        for r in results:
            groups.setdefault(key(r), []).append(r)
        out.append(f"By {name}: " + "; ".join(f"{k}: {_board_stats(v)}" for k, v in sorted(groups.items())
                                               if len(v) >= min_n or name == "what happened"))
    by_sym: dict = {}
    for r in results:
        if r.get("m60") is not None:
            by_sym.setdefault(r["sym"], []).append(r["m60"])
    ranked = sorted(((sum(v) / len(v), k, len(v)) for k, v in by_sym.items() if len(v) >= min_n), reverse=True)
    if len(ranked) >= 2:
        out.append("Best names (1 hr): " + ", ".join(f"{k} {a:+.2%} ({n})" for a, k, n in ranked[:3])
                   + "; worst: " + ", ".join(f"{k} {a:+.2%} ({n})" for a, k, n in ranked[-3:][::-1]))
    return out


# ---------- picking the best setup when several fire together ----------

SETUP_ORDER = {"news": 0, "orb": 1, "pullback": 2}


def rank_signals(sigs: list, bias: list | None = None, rel_vol: dict | None = None) -> list:
    """Try the strongest setup first: two setups agreeing, then the morning game plan's bias (a setup
    against the bias goes last), then news > opening range > pullback, then the busier stock (last bar's
    volume vs today's average). Pure; the order only matters because one trade is open at a time."""
    lean = {}
    for b in bias or []:
        if b.get("direction") in ("call", "put"):
            lean[(b.get("symbol") or "").upper()] = b["direction"]

    def key(s):
        want = lean.get(s.symbol)
        b = 0 if want == s.direction else 2 if want else 1
        return (0 if s.extra.get("also") else 1, b, SETUP_ORDER.get(s.setup, 9), -(rel_vol or {}).get(s.symbol, 0.0))
    return sorted(sigs, key=key)


def rel_volume(df: pd.DataFrame | None) -> float | None:
    """Last closed 5-min bar's volume vs today's earlier bars (1.0 = normal for today)."""
    if df is None or len(df) < 3:
        return None
    avg = float(df["volume"].iloc[:-1].mean())
    return round(float(df["volume"].iloc[-1]) / avg, 2) if avg > 0 else None


# ---------- is the option expensive? (logged only) ----------

def realized_vol(daily_closes, days: int = 20) -> float | None:
    """The stock's real day-to-day moves over the last `days` sessions, annualised (same units as
    implied volatility)."""
    import math
    closes = [float(x) for x in list(daily_closes)[-(days + 1):]]
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    if len(rets) < 10:
        return None
    m = sum(rets) / len(rets)
    var = sum((r - m) ** 2 for r in rets) / (len(rets) - 1)
    return round(math.sqrt(var) * math.sqrt(252), 4)


def iv_ratio(iv: float | None, rv: float | None) -> float | None:
    return round(iv / rv, 2) if iv and rv and rv > 0 else None


def pricey_gate(trades: list, cost_per_contract: float = 0.0, mode: str = "auto", min_trades: int = 20,
                min_each: int = 5) -> dict:
    """Should the 'option too pricey' filter skip trades? mode on/off forces it. In auto it switches on only
    when the log shows pricey options did worse: at least `min_trades` closed trades with the test recorded,
    `min_each` on each side, pricey ones lost money overall, and their average result (as a share of what
    was paid) is below the others'. Returns {on, why, n, pricey, rest, pricey_avg, rest_avg}."""
    import json as _json
    out = {"on": mode == "on", "n": 0, "pricey": 0, "rest": 0, "pricey_avg": None, "rest_avg": None}
    flagged, kept = [], []
    for t in trades:
        try:
            sh = _json.loads(t.get("shadow") or "{}")
        except (TypeError, ValueError):
            sh = {}
        if "pricey_option" not in sh or not t.get("cost"):
            continue
        r = (t["pnl"] - cost_per_contract * (t.get("qty") or 0)) / t["cost"]
        (flagged if sh["pricey_option"] else kept).append(r)
    out.update(n=len(flagged) + len(kept), pricey=len(flagged), rest=len(kept),
               pricey_avg=sum(flagged) / len(flagged) if flagged else None,
               rest_avg=sum(kept) / len(kept) if kept else None)
    if mode == "on":
        return {**out, "why": "switched on by setting"}
    if mode == "off":
        return {**out, "on": False, "why": "switched off by setting (still logged)"}
    if out["n"] < min_trades or len(flagged) < min_each or len(kept) < min_each:
        return {**out, "on": False, "why": f"waiting for data: {out['n']}/{min_trades} trades, "
                                           f"{len(flagged)}/{min_each} pricey, {len(kept)}/{min_each} not"}
    worse = sum(flagged) < 0 and out["pricey_avg"] < out["rest_avg"]
    return {**out, "on": worse,
            "why": (f"pricey options averaged {out['pricey_avg']:+.0%} vs {out['rest_avg']:+.0%} for the rest "
                    f"({len(flagged)} vs {len(kept)} trades)") + ("" if worse else ": not worse, so not skipping")}


# ---------- SPY yardstick: did we beat just holding SPY? ----------

def spy_yardstick(trades: list, spy: dict, cost_per_contract: float = 0.0) -> dict | None:
    """Compare the account with holding SPY over the same days. trades: closed trades (oldest first) with
    opened, closed, pnl, qty, equity_before. spy: {"YYYY-MM-DD": close}. Returns ours/spy returns since the
    day before the first trade, and how closely our daily results follow SPY's daily moves (beta, correlation;
    needs 10+ market days). None without trades or SPY prices."""
    trades = [t for t in trades if t.get("closed") and t.get("opened")]
    if not trades or not spy:
        return None
    base = trades[0].get("equity_before") or 0
    if base <= 0:
        return None
    d0 = trades[0]["opened"][:10]
    days = sorted(spy)
    before = [d for d in days if d < d0]
    start = before[-1] if before else days[0]
    span = [d for d in days if d >= start]
    if len(span) < 2:
        return None
    by_day: dict = {}
    for t in trades:
        by_day[t["closed"][:10]] = by_day.get(t["closed"][:10], 0.0) + t["pnl"] - cost_per_contract * (t.get("qty") or 0)
    net = sum(by_day.values())
    ours_d, spy_d, eq = [], [], base
    for a, b in zip(span, span[1:]):
        p = by_day.get(b, 0.0)
        ours_d.append(p / eq if eq > 0 else 0.0)
        spy_d.append(spy[b] / spy[a] - 1 if spy[a] else 0.0)
        eq += p
    out = {"start": start, "days": len(span) - 1, "ours": net / base, "spy": spy[span[-1]] / spy[start] - 1,
           "beta": None, "corr": None}
    out["ahead"] = out["ours"] - out["spy"]
    if len(ours_d) >= 10:
        mo, ms = sum(ours_d) / len(ours_d), sum(spy_d) / len(spy_d)
        cov = sum((o - mo) * (x - ms) for o, x in zip(ours_d, spy_d))
        vs = sum((x - ms) ** 2 for x in spy_d)
        vo = sum((o - mo) ** 2 for o in ours_d)
        if vs > 0:
            out["beta"] = cov / vs
        if vs > 0 and vo > 0:
            out["corr"] = cov / math.sqrt(vs * vo)
    return out


def yardstick_line(y: dict | None) -> str:
    if not y:
        return ""
    d = y["start"]
    line = (f"SPY yardstick ({y['days']} market days since {int(d[5:7])}/{int(d[8:10])}): we made {y['ours']:+.1%} "
            f"after costs, holding SPY made {y['spy']:+.1%}, so we are {'ahead' if y['ahead'] >= 0 else 'behind'} "
            f"by {abs(y['ahead']) * 100:.1f} points")
    if y.get("beta") is not None and y.get("corr") is not None:
        link = "mostly follows SPY" if abs(y["corr"]) >= 0.6 else "partly follows SPY" if abs(y["corr"]) >= 0.3 \
            else "doesn't just follow SPY"
        line += f". Market link: beta {y['beta']:.2f}, correlation {y['corr']:+.2f} (our result {link})"
    else:
        line += ". Market link: needs 10+ market days"
    if y["days"] < 20:
        line += ". Under 20 days, this is mostly noise"
    return line


# ---------- error brake ----------

def error_brake(times: list, now_ts: float, n: int = 5, window_s: float = 300) -> bool:
    """True when at least `n` errors happened in the last `window_s` seconds. times: epoch seconds."""
    return n > 0 and sum(1 for t in times if now_ts - t <= window_s) >= n


def brake_on(st: dict, now_ts: float) -> bool:
    return bool(st.get("brake_until")) and now_ts < st["brake_until"]


# ---------- size by how jumpy the stock is ----------

def vol_size_mult(rv: float | None, target: float = 0.35, floor: float = 0.7) -> float:
    """Share of the normal budget for a stock whose last 20 days moved `rv` (annualised). Only scales down,
    never below `floor`; unknown volatility keeps the full size."""
    if not rv or rv <= target:
        return 1.0
    return round(max(floor, target / rv), 2)


def sized_qty(budget: float, mult: float, ask: float) -> int:
    """Contracts for the scaled budget, but never 0 when the normal budget could afford one."""
    q = contracts_for(budget * mult, ask)
    return q if q >= 1 else min(1, contracts_for(budget, ask))


# ---------- odds check: the option's own price says how likely +40% is before -30% ----------

def odds_win(premium: float, delta: float | None, spot: float, iv: float | None, minutes_left: float,
             tp: float = 0.40, stop: float = 0.30, paths: int = 2000, steps: int = 60, seed: int = 11) -> float | None:
    """Chance the trade ends in profit under the code's exits, from the option's implied volatility alone:
    the stock moves randomly (no drift) at the option's IV; the option gains about delta x the stock's move.
    Win = the stock reaches the +40% move before the -30% move, or neither by the time stop and it is up.
    Ignores time decay and gamma, so it is a rough yardstick for Claude's win chance, not a forecast."""
    import random
    if not (premium and delta and spot and iv) or minutes_left <= 0 or iv <= 0:
        return None
    d = abs(delta)
    up, down = tp * premium / (d * spot), stop * premium / (d * spot)       # stock move needed, as a fraction
    sd = iv * math.sqrt(minutes_left / (390 * 252) / steps)
    rnd = random.Random(seed)
    wins = 0
    for _ in range(paths):
        x = 0.0
        for _ in range(steps):
            x += rnd.gauss(0.0, sd)
            if x >= up:
                wins += 1
                break
            if x <= -down:
                break
        else:
            wins += x > 0
    return round(wins / paths, 3)


def minutes_to(now: datetime, hhmm: str) -> float:
    end = now.replace(hour=hm(hhmm).hour, minute=hm(hhmm).minute, second=0, microsecond=0)
    return max(0.0, (end - now).total_seconds() / 60)


def odds_brier(trades: list) -> dict | None:
    """Score the odds check and Claude's win chance on the same trades (0 = perfect, 0.25 = coin flip)."""
    import json as _json
    rows = []
    for t in trades:
        try:
            o = _json.loads(t.get("context") or "{}").get("odds_win")
            c = _json.loads(t.get("claude") or "{}").get("win_prob")
        except (TypeError, ValueError):
            continue
        if o is not None:
            rows.append((float(o), None if c is None else float(c), 1.0 if t["pnl"] > 0 else 0.0))
    if not rows:
        return None
    both = [r for r in rows if r[1] is not None]
    return {"n": len(rows), "odds": sum((o - w) ** 2 for o, _, w in rows) / len(rows),
            "avg_odds": sum(o for o, _, _ in rows) / len(rows), "win_rate": sum(w for _, _, w in rows) / len(rows),
            "n_both": len(both), "odds_both": sum((o - w) ** 2 for o, _, w in both) / len(both) if both else None,
            "claude_both": sum((c - w) ** 2 for _, c, w in both) / len(both) if both else None}


# ---------- lock-in test: breakeven stop once up +20% (log only) ----------

def lock_step(p: dict, mark: float, arm: float = 0.20) -> dict:
    """Before the +40% trim: arms once the option is up `arm`, then notes if it fell back to the entry price
    (where a breakeven stop would have sold it). Changes nothing about the real trade."""
    if p.get("tp1_done") or not p.get("entry"):
        return p
    p = dict(p)
    if mark >= p["entry"] * (1 + arm):
        p["lock_armed"] = True
    if p.get("lock_armed") and mark <= p["entry"]:
        p["lock_hit"] = True
    return p


def lock_report(results: list) -> str:
    """results: {hit, actual} per trade that reached the arm level (actual = real result as a share of cost).
    With the lock, the ones that fell back to entry would have made 0 instead of `actual`."""
    if not results:
        return ""
    n, hit = len(results), [r for r in results if r.get("hit")]
    actual = sum(r["actual"] for r in results) / n
    locked = sum(0.0 if r.get("hit") else r["actual"] for r in results) / n
    better = "the lock would have helped" if locked > actual else "the lock would have hurt" if locked < actual \
        else "no difference"
    return (f"Lock-in test ({n} trades reached +{S.LOCK_ARM:.0%}): {len(hit)} fell back to the entry price first. "
            f"Real result {actual:+.0%} on average; with a breakeven stop {locked:+.0%}: {better}"
            + (" (under 15 trades is mostly luck)" if n < 15 else ""))


# ---------- filters Claude may suggest (you answer yes/no) ----------

def valid_proposal(prop: dict | None, trades: list, enabled: list, cost_per_contract: float = 0.0,
                   min_trades: int = 20) -> tuple:
    """(ok, evidence or why not). Claude may suggest turning ONE logged filter on or off. On: the filter must have
    been logged on min_trades+ trades and the trades it would have skipped must have lost money after costs.
    Off: it must be on now. Anything else is ignored."""
    import json as _json
    if not prop or prop.get("change") not in ("turn_on", "turn_off"):
        return False, "no suggestion"
    f = prop.get("filter")
    if f not in S.PROPOSABLE_FILTERS:
        return False, f"{f} can't be switched by a suggestion"
    if prop["change"] == "turn_off":
        return (True, f"{f} is on now") if f in enabled else (False, f"{f} is already off")
    if f in enabled:
        return False, f"{f} is already on"
    blocked, kept = [], []
    for t in trades:
        try:
            sh = _json.loads(t.get("shadow") or "{}")
        except (TypeError, ValueError):
            continue
        if f in sh:
            (blocked if sh[f] else kept).append(t["pnl"] - cost_per_contract * (t.get("qty") or 0))
    n = len(blocked) + len(kept)
    if n < min_trades:
        return False, f"only {n}/{min_trades} trades logged for {f}"
    if not blocked or sum(blocked) >= 0:
        return False, f"the trades {f} would have skipped made money"
    return True, (f"it would have skipped {len(blocked)} of {n} trades, which made ${sum(blocked):+,.0f} after costs "
                  f"(the rest ${sum(kept):+,.0f})")


def filter_block(shadow: dict, enabled: list) -> str | None:
    """The first switched-on filter that blocks this entry, or None."""
    for f in enabled:
        if shadow.get(f):
            return f
    return None


# ---------- replay: rerun saved days with today's (or changed) rules ----------

def _at(series: list, ts: str):
    """Last (ts, value...) row at or before ts in a time-sorted list, else None."""
    lo, hi, best = 0, len(series) - 1, None
    while lo <= hi:
        mid = (lo + hi) // 2
        if series[mid][0] <= ts:
            best, lo = series[mid], mid + 1
        else:
            hi = mid - 1
    return best


def replay_day(day: date, bars: dict, daily: dict, chains: list, quotes: dict, filters: list | None = None) -> dict:
    """Rerun one saved day with the rules as they are set now (orb and pullback setups; news setups and Claude's
    grade are not replayed, so every setup that passes the rules counts as taken). One trade per stock at a time;
    cash is not limited. Prices: the saved option quotes when there are any for that minute, otherwise an
    estimate from the stock's 5-min bars and the option's delta.
    bars: {sym: 5-min DataFrame for the day (ET index)}. daily: {sym: daily closes before the day}.
    chains: [{"ts": iso, "under": sym, "dir": call|put, "rows": [contract dicts]}]. quotes: {occ: [(iso ts, bid, ask)]}.
    Returns {"trades": [...], "skipped": {reason: n}, "real_marks": n, "est_marks": n}."""
    filters = filters or []
    nxt = add_trading_days(day, 1)
    spy_all = bars.get("SPY")
    out = {"trades": [], "skipped": {}, "real_marks": 0, "est_marks": 0}
    if spy_all is None or not len(spy_all):
        return out
    chains = sorted(chains, key=lambda c: c["ts"])
    open_tr: dict = {}

    def skip(why):
        out["skipped"][why] = out["skipped"].get(why, 0) + 1

    def mark_of(tr, ts, df_t):
        q = _at(quotes.get(tr["symbol"], []), ts)
        if q and q[1] > 0 and q[2] > 0 and ts_minutes(ts) - ts_minutes(q[0]) <= 10:
            out["real_marks"] += 1
            return (q[1] + q[2]) / 2
        out["est_marks"] += 1
        move = float(df_t["close"].iloc[-1]) - tr["spot"]
        return max(0.01, tr["entry"] + tr["delta"] * move)

    times = [t + pd.Timedelta(minutes=5) for t in spy_all.index]
    for now in times:
        ts = now.isoformat()
        cut = now - pd.Timedelta(minutes=5)
        # 1) exits for open trades, with this bar's close
        for sym, tr in list(open_tr.items()):
            df_t = bars[sym][bars[sym].index <= cut]
            if not len(df_t):
                continue
            mark = mark_of(tr, ts, df_t)
            g, res = ghost_step(tr["g"], mark, now.to_pydatetime(), float(df_t["close"].iloc[-1]), nxt)
            tr["g"] = g
            if res is not None:
                out["trades"].append({**{k: tr[k] for k in ("sym", "setup", "dir", "symbol", "opened", "entry")},
                                      "closed": ts, "result": round(res, 4)})
                del open_tr[sym]
        # 2) new setups
        spy_t = spy_all[spy_all.index <= cut]
        for sym, df in bars.items():
            if sym in open_tr:
                continue
            df_t = df[df.index <= cut]
            if len(df_t) < 2:
                continue
            nowp = now.to_pydatetime()
            for sig in (orb_signal(sym, df_t, nowp),
                        pullback_signal(sym, df_t, daily.get(sym, []), nowp) if daily.get(sym) is not None else None):
                if not sig or sym in open_tr:
                    continue
                if not spy_agrees(spy_t, sig.direction):
                    skip("SPY against it")
                    continue
                if filters:
                    try:
                        sh = shadow_filters(sig, nowp, df_t, daily.get(sym, []), spy_t)
                    except Exception:
                        sh = {}
                    if filter_block(sh, filters):
                        skip("filter")
                        continue
                snaps = [c for c in chains if c["under"] == sym and c["dir"] == sig.direction
                         and abs(ts_minutes(c["ts"]) - ts_minutes(ts)) <= 60]
                if not snaps:
                    skip("no saved option prices")
                    continue
                snap = min(snaps, key=lambda c: abs(ts_minutes(c["ts"]) - ts_minutes(ts)))
                rows = [{**r, "expiry": date.fromisoformat(r["expiry"]) if isinstance(r["expiry"], str) else r["expiry"]}
                        for r in snap["rows"]]
                pick, _ = pick_contract(rows, sym, day, None, 1e9, nxt)
                if not pick:
                    skip("no contract passed the filters")
                    continue
                q = _at(quotes.get(pick["symbol"], []), ts)
                ask = q[2] if q and q[2] > 0 and ts_minutes(ts) - ts_minutes(q[0]) <= 10 else pick["ask"]
                g = {"symbol": pick["symbol"], "root": sym, "direction": sig.direction, "tier": "standard", "qty": 2,
                     "qty0": 2, "entry": ask, "stop": round(ask * (1 - stop_pct("standard")), 2), "tp1_done": False,
                     "high": ask, "level": sig.level, "expiry": pick["expiry"].isoformat(), "realized": 0.0}
                open_tr[sym] = {"sym": sym, "setup": sig.setup, "dir": sig.direction, "symbol": pick["symbol"],
                                "opened": ts, "entry": ask, "spot": float(df_t["close"].iloc[-1]),
                                "delta": float(pick.get("delta") or 0.45) * (1 if sig.direction == "call" else -1), "g": g}
    for sym, tr in open_tr.items():   # still open at the end of the saved bars: closed at the last mark
        g = tr["g"]
        last = bars[sym]
        mark = mark_of(tr, (last.index[-1] + pd.Timedelta(minutes=5)).isoformat(), last)
        out["trades"].append({**{k: tr[k] for k in ("sym", "setup", "dir", "symbol", "opened", "entry")},
                              "closed": "end of data", "result": round((g.get("realized", 0.0) + (mark - g["entry"]) * g["qty"])
                                                                        / (g["entry"] * g["qty0"]), 4)})
    return out


def ts_minutes(ts: str) -> float:
    return datetime.fromisoformat(ts).timestamp() / 60


def replay_summary(days: list) -> dict:
    """days: replay_day outputs. Trades, win rate, average and total result (share of premium per trade)."""
    tr = [t for d in days for t in d["trades"]]
    real = sum(d["real_marks"] for d in days)
    est = sum(d["est_marks"] for d in days)
    skipped: dict = {}
    for d in days:
        for k, v in d["skipped"].items():
            skipped[k] = skipped.get(k, 0) + v
    res = [t["result"] for t in tr]
    return {"days": len(days), "trades": len(tr), "win_rate": sum(r > 0 for r in res) / len(res) if res else 0.0,
            "avg": sum(res) / len(res) if res else 0.0, "total": sum(res), "skipped": skipped,
            "real_share": real / (real + est) if real + est else 0.0}


def replay_line(name: str, s: dict) -> str:
    return (f"{name}: {s['trades']} trades over {s['days']} days, win {s['win_rate']:.0%}, avg {s['avg']:+.0%} of the "
            f"premium per trade, total {s['total']:+.0%} (sum of per-trade results); "
            f"{s['real_share']:.0%} of prices were real saved quotes, the rest estimated")


# ---------- structured numbers for the phone dashboard (the text reports above, as tables) ----------

def _board_row(name: str, rows: list) -> dict:
    m60 = [r["m60"] for r in rows if r.get("m60") is not None]
    cl = [r["close"] for r in rows if r.get("close") is not None]
    return {"name": name, "n": len(rows), "scored": len(m60),
            "avg_1h": round(sum(m60) / len(m60), 5) if m60 else None,
            "right_1h": round(sum(x > 0 for x in m60) / len(m60), 3) if m60 else None,
            "avg_close": round(sum(cl) / len(cl), 5) if cl else None}


def scoreboard_groups(results: list) -> dict:
    """The setup scoreboard as tables: {dimension: [row, ...]}, each row n / average 1-hour move / share
    right / average move by the close (moves in the setup's direction, as fractions)."""
    keys = {"Setup": lambda r: r["setup"].split("+")[0] + (" + another" if "+" in r["setup"] else ""),
            "Direction": lambda r: r["dir"] + "s",
            "Time of day": lambda r: r.get("time") or "?",
            "What happened": lambda r: r.get("fate") or "?",
            "Symbol": lambda r: r["sym"]}
    out = {}
    for dim, key in keys.items():
        groups: dict = {}
        for r in results:
            groups.setdefault(key(r), []).append(r)
        out[dim] = sorted((_board_row(k, v) for k, v in groups.items()), key=lambda x: -x["n"])
    out["All"] = [_board_row("All setups", results)] if results else []
    return out


def funnel_days(events: list) -> list:
    """Per day, newest first: setups seen, trades, and skips by reason."""
    days: dict = {}
    for e in events:
        k, day = e["kind"], (e.get("ts") or "")[:10]
        if k in ("setup", "BUY") or k.startswith("skip:"):
            d = days.setdefault(day, {"day": day, "setups": 0, "trades": 0, "skips": {}})
            if k == "setup":
                d["setups"] += 1
            elif k == "BUY":
                d["trades"] += 1
            else:
                d["skips"][k[5:]] = d["skips"].get(k[5:], 0) + 1
    return [days[k] for k in sorted(days, reverse=True)]


def shadow_table(trades: list, cost_per_contract: float = 0.0) -> list:
    """The filter tests as rows: how many trades each filter would have skipped and how those did."""
    import json as _json
    rows = []
    for t in trades:
        try:
            sh = _json.loads(t.get("shadow") or "{}")
        except (TypeError, ValueError):
            sh = {}
        if sh:
            rows.append((sh, t["pnl"] - cost_per_contract * (t.get("qty") or 0)))
    out = []
    for name, desc in SHADOW_FILTERS.items():
        blocked = [p for sh, p in rows if sh.get(name)]
        kept = [p for sh, p in rows if name in sh and not sh.get(name)]
        out.append({"name": name, "rule": desc, "tested": len(blocked) + len(kept), "would_skip": len(blocked),
                    "skipped_net": round(sum(blocked), 2), "kept_net": round(sum(kept), 2)})
    return out


# ---------- plain-words phone messages (2026-12-01, David: "simple, basic words, but gets the point across") ----------

EXIT_WORDS = {"stop": "it hit the stop loss", "setup_stop": "the stock turned against the setup",
              "tp1": "it hit the first profit target", "tp2": "it hit the profit target",
              "trail": "it started giving back its gain, so the bot locked it in",
              "time": "the bot sells before the close", "expiry": "the option was about to expire",
              "manual": "you sold it", "kill": "the kill command", "unknown": "it closed outside the bot"}

PLAIN_SKIPS = {"skip:claude": "Claude said no", "skip:contract": "no good option to buy",
               "skip:spy": "the market was going the other way", "skip:size": "too expensive",
               "skip:fill": "the order didn't fill", "skip:held": "already in that stock",
               "skip:pricey": "the option was overpriced"}


def plain_contract(symbol: str) -> str:
    """'SPY261204P00736000' -> 'SPY $736 put (Dec 4)'."""
    info = parse_occ(symbol)
    if not info:
        return symbol
    e = info["expiry"]
    return f"{info['root']} ${info['strike']:g} {info['direction']} ({e:%b} {e.day})"


def plain_money(x: float) -> str:
    """'made $52' / 'lost $39' / 'broke even'."""
    if round(x) == 0:
        return "broke even"
    return f"{'made' if x > 0 else 'lost'} ${abs(x):,.0f}"


def plain_record(card: dict) -> str:
    if not card["trades"]:
        return "Record so far: no closed trades yet."
    wins = round(card["win_rate"] * card["trades"])
    return (f"Record so far: {card['trades']} trades, {wins} won, {plain_money(card['net'])} after costs. "
            f"Biggest drop from a high: {card['max_drawdown']:.0%}.")


def plain_trade(t: dict) -> str:
    """One closed trade: 'SPY $736 put (Dec 4): lost $39 (-8%). The stock turned against the setup.'"""
    pct = t["pnl"] / t["cost"] if t.get("cost") else 0.0
    why = EXIT_WORDS.get(t.get("kind") or "", "")
    return f"{plain_contract(t['symbol'])}: {plain_money(t['pnl'] or 0)} ({pct:+.0%})" + (f", because {why}." if why else ".")


def plain_open(p: dict) -> str:
    last = p.get("last_mark", p["entry"])
    return f"{plain_contract(p['symbol'])}, {p['qty']} contract{'s' if p['qty'] != 1 else ''}, {last / p['entry'] - 1:+.0%} so far"


def plain_setups(events: list) -> str:
    """'Setups: 11 showed up, 1 traded. Skipped: Claude said no (5), no good option to buy (4).' '' if none."""
    seen = sum(e["kind"] == "setup" for e in events)
    if not seen:
        return ""
    bought = sum(e["kind"] == "BUY" for e in events)
    counts: dict = {}
    for e in events:
        if e["kind"].startswith("skip:"):
            label = PLAIN_SKIPS.get(e["kind"], e["kind"][5:])
            counts[label] = counts.get(label, 0) + 1
    line = f"Setups: {seen} showed up, {bought} traded."
    if counts:
        line += " Skipped: " + ", ".join(f"{k} ({n})" for k, n in sorted(counts.items(), key=lambda kv: -kv[1])) + "."
    return line


def plain_yardstick(y: dict | None) -> str:
    if not y:
        return ""
    d = y["start"]
    verdict = "ahead of" if y["ahead"] >= 0 else "behind"
    line = (f"Versus just holding SPY since {int(d[5:7])}/{int(d[8:10])}: we're {y['ours']:+.1%}, SPY is {y['spy']:+.1%}, "
            f"so we're {verdict} it.")
    return line + (" Too early to mean much." if y["days"] < 20 else "")


def early_line(trades: list, cost_per_contract: float = 0.0) -> str:
    """Friday line for the owner's test: trades made before 10:30 New York vs later ones, after costs."""
    import json as _json
    rows = []
    for t in trades:
        try:
            sh = _json.loads(t.get("shadow") or "{}")
        except (TypeError, ValueError):
            sh = {}
        if "early" in sh and t.get("pnl") is not None:
            rows.append((bool(sh["early"]), t["pnl"] - cost_per_contract * (t.get("qty") or 0)))
    if not rows:
        return ""
    e = [p for early, p in rows if early]
    rest = [p for early, p in rows if not early]
    return (f"Early trades (before 7:30 AM your time): {len(e)}, {plain_money(sum(e))}. "
            f"Later trades: {len(rest)}, {plain_money(sum(rest))}."
            + (" Too few to judge yet." if len(rows) < 20 else ""))


def evening_wrap(equity: float | None, day_start: float | None, todays: list, opens: list, events: list,
                 card: dict, notes: dict | None, friday: bool = False, yardstick: str = "", early: str = "") -> tuple:
    """(title, body): the one evening message. Replaces 'Setups today', 'Daily summary' and 'Claude's notes'."""
    day_pnl = sum(t.get("pnl") or 0 for t in todays)
    title = ("Week wrap-up" if friday else "Today") + (f": {plain_money(day_pnl)}" if todays else ": no trades closed")
    lines = []
    if equity:
        lines.append(f"Account: {fmt_money(equity)}" + (f" ({fmt_signed(equity - day_start)} today)" if day_start else ""))
    if todays:
        lines.append("Closed today:")
        lines += [f"- {plain_trade(t)}" for t in todays]
    if opens:
        lines.append("Still open: " + "; ".join(plain_open(p) for p in opens) + ".")
    setups = plain_setups(events)
    if setups:
        lines.append(setups)
    lines.append(plain_record(card))
    if friday:
        lines += [x for x in (yardstick, early) if x]
    if notes:
        lines += ["", "Claude's take: " + str(notes.get("summary") or "").strip()]
        lines += [f"- {x}" for x in (notes.get("lessons") or [])[:3]]
        if notes.get("watch_tomorrow"):
            lines.append("Tomorrow: " + notes["watch_tomorrow"])
        if notes.get("suggestion"):
            lines += ["", notes["suggestion"]]
    if friday:
        lines += ["", "All the detailed numbers are on your dashboard."]
    return title, "\n".join(lines)


def should_send(sent: dict, key: str, now_ts: float, quiet_s: float = 1800) -> tuple:
    """(send?, updated sent map). The same problem alert is sent at most once per quiet_s seconds, so a
    retry every 15 seconds doesn't buzz the phone every 15 seconds. Old keys are dropped after a day."""
    sent = {k: t for k, t in (sent or {}).items() if now_ts - t < 86400}
    if key in sent and now_ts - sent[key] < quiet_s:
        return False, sent
    sent[key] = now_ts
    return True, sent


def parse_close(text: str, pin: str = "") -> str | None:
    """'close NVDA 1k 4821' -> 'NVDA'; 'close 1k' -> None (close everything)."""
    words = (text or "").split()
    low = [w.lower() for w in words]
    if "1k" in low:
        words = words[:low.index("1k")]
    for w in words[1:]:
        if w.isalpha() and w.lower() not in ("all", "close") and not (pin and w.lower() == pin.lower()):
            return w.upper()
    return None


# ---------- watchlist validation: replay the setups on a name before it is added ----------

VALIDATE_MIN_SIGNALS_PER_DAY = 0.3   # the setups must fire often enough to matter
VALIDATE_MIN_RANGE = 0.012           # average day's high-low range of 1.2%+ (the setups need movement)
VALIDATE_MIN_DOLLAR_VOLUME = 1e9     # $1B+ of shares a day: deep, hard-to-push markets


def signal_study(sym: str, days: dict, daily: pd.DataFrame, spy_days: dict | None = None,
                 hold_bars: int = 12) -> dict:
    """Replay the opening-range breakout and the trend pullback on past 5-minute bars of one name, with the
    same SPY check the bot uses. For the first signal of each setup and side per day, measure the stock's
    move in the trade's direction over the next `hold_bars` bars (12 = one hour). Pure; nothing about the
    rules is fitted here, so a new name is an out-of-sample test of rules set on the original watchlist.
    days: {date: 5-min bars}; daily: daily OHLCV indexed by date; spy_days like days, for SPY."""
    moves, n_days = [], 0
    for d, df in days.items():
        if len(df) < 20:
            continue
        n_days += 1
        closes = daily["close"][[i < d for i in daily.index]]
        spy = (spy_days or {}).get(d)
        seen = set()
        for i in range(4, len(df) - 1):
            part = df.iloc[: i + 1]
            now = part.index[-1] + timedelta(minutes=5)
            for sig in (orb_signal(sym, part, now),
                        pullback_signal(sym, part, closes, now) if len(closes) >= 20 else None):
                if not sig or (sig.setup, sig.direction) in seen:
                    continue
                if spy is not None:
                    sp = spy[spy.index <= part.index[-1]]
                    if len(sp) >= 2 and not spy_agrees(sp, sig.direction):
                        continue
                seen.add((sig.setup, sig.direction))
                entry = float(part["close"].iloc[-1])
                later = float(df["close"].iloc[min(i + hold_bars, len(df) - 1)])
                sign = 1 if sig.direction == "call" else -1
                moves.append(sign * (later / entry - 1))
    rng = ((daily["high"] - daily["low"]) / daily["open"]).tail(20)
    dv = (daily["close"] * daily["volume"]).tail(20)
    return {"symbol": sym, "days": n_days, "signals": len(moves),
            "per_day": len(moves) / n_days if n_days else 0.0,
            "avg_move": sum(moves) / len(moves) if moves else 0.0,
            "win": sum(m > 0 for m in moves) / len(moves) if moves else 0.0,
            "range": float(rng.mean()) if len(rng) else 0.0,
            "dollar_volume": float(dv.mean()) if len(dv) else 0.0}


def validate_problems(study: dict, options_ok: dict, affordable: dict, budget: float) -> list:
    """Why a name should NOT join the watchlist (empty = it passes). options_ok: {"call": bool, "put": bool},
    True when some contract passes the bot's filters in a live chain check; affordable: same, but also
    within the normal trade budget (what the bot would actually pick)."""
    bad = []
    failed = [side for side, ok in options_ok.items() if not ok]
    if failed:
        bad.append("no option passed the filters for " + " and ".join(failed) + "s")
    pricey = [side for side, ok in affordable.items() if options_ok.get(side) and not ok]
    if pricey:
        bad.append(f"no passing {' or '.join(pricey)} fits the ${budget:,.0f} trade budget")
    if study["per_day"] < VALIDATE_MIN_SIGNALS_PER_DAY:
        bad.append(f"setups fired only {study['per_day']:.2f} times a day")
    if study["signals"] and study["avg_move"] < 0:
        bad.append(f"after a setup the stock moved the wrong way on average ({study['avg_move']:+.2%} in an hour)")
    if study["range"] < VALIDATE_MIN_RANGE:
        bad.append(f"moves only {study['range']:.1%} a day")
    if study["dollar_volume"] < VALIDATE_MIN_DOLLAR_VOLUME:
        bad.append(f"only ${study['dollar_volume'] / 1e9:.1f}B of shares trade a day")
    return bad


def funnel_by_name(events: list, trades: list) -> list:
    """Setups, trades and skip reasons per underlying, busiest first. Names that fire setups but never
    trade are watchlist swap candidates."""
    rows: dict = {}
    for e in events:
        k = e["kind"]
        if k != "setup" and not k.startswith("skip:"):
            continue
        first = (e.get("text") or "").split(" ")[0].rstrip(":")
        root = (parse_occ(first) or {}).get("root", first)
        if not root:
            continue
        r = rows.setdefault(root, {})
        r[k] = r.get(k, 0) + 1
    for t in trades:
        root = t.get("underlying") or (parse_occ(t.get("symbol") or "") or {}).get("root")
        if root:
            rows.setdefault(root, {})["trades"] = rows.setdefault(root, {}).get("trades", 0) + 1
    out = []
    for root, r in sorted(rows.items(), key=lambda kv: -kv[1].get("setup", 0)):
        skips = ", ".join(f"{k[5:]} {n}" for k, n in sorted(r.items(), key=lambda kv: -kv[1]) if k.startswith("skip:"))
        out.append(f"{root}: {r.get('setup', 0)} setups, {r.get('trades', 0)} trades" + (f" (skipped: {skips})" if skips else ""))
    return out
