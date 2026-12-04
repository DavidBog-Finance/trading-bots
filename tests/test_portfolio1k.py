"""Portfolio 1k: every rule in the plan, plus a full trade lifecycle against a fake Alpaca (no network)."""
import json
import types
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

import broker as B
import config as C
import state as global_state
from portfolio1k import brain, data, rules as R, runner, settings as S, store, trader

ET = ZoneInfo("America/New_York")
DAY = date(2026, 11, 18)  # a Wednesday


def _pos():
    """The first open trade (most tests open just one)."""
    ps = store.positions()
    return ps[0] if ps else None


def at(hhmm: str, d: date = DAY) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ET)


def bars(closes, start="09:30", vols=None, spread=0.2):
    idx = pd.date_range(at(start), periods=len(closes), freq="5min")
    c = pd.Series(closes, index=idx, dtype=float)
    o = c.shift(1).fillna(c.iloc[0])
    return pd.DataFrame({"open": o, "high": pd.concat([o, c], axis=1).max(axis=1) + spread,
                         "low": pd.concat([o, c], axis=1).min(axis=1) - spread, "close": c,
                         "volume": vols or [1000] * len(closes)}, index=idx)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(S, "DB_PATH", str(tmp_path / "p1k.db"))
    monkeypatch.setattr(global_state, "DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setattr(B, "LOG_FILE", str(tmp_path / "t.csv"))
    sent = []
    monkeypatch.setattr(B, "notify", lambda msg, title="", prio="default", tags=None: sent.append((title, msg)))
    return sent


# ---------- setups ----------

def test_orb_breakout_fires_once_with_volume_and_vwap():
    df = bars([100, 100.3, 100.1, 100.2, 101.5], vols=[1000, 900, 800, 700, 3000])
    sig = R.orb_signal("NVDA", df, at("09:56"))
    assert sig and sig.direction == "call" and sig.setup == "orb"
    assert sig.level == pytest.approx(R.opening_range(df)[0])
    assert R.orb_signal("NVDA", bars([100, 100.3, 100.1, 100.2, 101.5, 101.9], vols=[1000] * 5 + [3000]), at("10:01")) is None  # no chasing
    weak = bars([100, 100.3, 100.1, 100.2, 101.5], vols=[1000, 900, 800, 700, 500])
    assert R.orb_signal("NVDA", weak, at("09:56")) is None                     # volume too low
    assert R.orb_signal("NVDA", df, at("11:05")) is None                       # window over


def test_orb_put_side():
    df = bars([100, 99.8, 100.1, 99.9, 98.6], vols=[1000, 900, 800, 700, 3000])
    sig = R.orb_signal("QQQ", df, at("09:56"))
    assert sig and sig.direction == "put"


def test_pullback_in_uptrend():
    daily = pd.Series([90 + i * 0.5 for i in range(25)])
    df = bars([100, 100.5, 101, 101.5, 102, 101.2, 100.9, 101.6], spread=0.1)
    df.iloc[-2, df.columns.get_loc("low")] = 100.6
    df.iloc[-1, df.columns.get_loc("low")] = 101.0
    sig = R.pullback_signal("AAPL", df, daily, at("10:15"))
    assert sig and sig.direction == "call"
    assert R.pullback_signal("AAPL", df, daily, at("09:55")) is None
    down = pd.Series([110 - i * 0.5 for i in range(25)])
    assert R.pullback_signal("AAPL", df, down, at("10:15")) is None


def test_news_signal_needs_strong_fresh_news_and_price_confirmation():
    now = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)
    rows = [{"ts": (now - timedelta(minutes=20)).isoformat(), "score": 0.8, "materiality": 0.9, "headline": "Big win"},
            {"ts": (now - timedelta(minutes=200)).isoformat(), "score": 0.9, "materiality": 0.9, "headline": "old"},
            {"ts": (now - timedelta(minutes=5)).isoformat(), "score": 0.3, "materiality": 0.9, "headline": "weak"}]
    n = R.strong_news(rows, now)
    assert n["headline"] == "Big win"
    df = bars([100, 100.2, 100.1, 100.9])
    assert R.news_signal("TSLA", df, n, at("10:00")).direction == "call"
    assert R.news_signal("TSLA", bars([100, 100.2, 100.1, 100.15]), n, at("10:00")) is None


def test_spy_filter_and_merge():
    falling_below = bars([100, 99.5, 99, 98.5])
    assert not R.spy_agrees(falling_below, "call") and R.spy_agrees(falling_below, "put")
    a = R.Signal("NVDA", "orb", "call", 100)
    b = R.Signal("NVDA", "news", "call", 99)
    merged = R.merge_signals([a, b])
    assert len(merged) == 1 and merged[0].extra["also"] == ["news"]


# ---------- contract picker ----------

def contract(**kw):
    c = {"symbol": "NVDA261120C00190000", "expiry": date(2026, 11, 20), "strike": 190, "delta": 0.48,
         "bid": 2.00, "ask": 2.08, "oi": 5000, "volume": 2000}
    c.update(kw)
    return c


def test_contract_filters():
    t = DAY
    assert R.contract_problems(contract(), "NVDA", t, None) == []
    assert "days" in R.contract_problems(contract(expiry=date(2026, 11, 19)), "NVDA", t, None)[0]       # 1 DTE
    assert "delta" in R.contract_problems(contract(delta=0.3), "NVDA", t, None)[0]
    assert "spread" in R.contract_problems(contract(bid=1.80, ask=2.10), "NVDA", t, None)[0]
    assert "spread" in R.contract_problems(contract(bid=2.00, ask=2.05), "SPY", t, None)[0]            # ETF $0.03 rule
    assert "open" in R.contract_problems(contract(oi=300, volume=600), "NVDA", t, None)[0]
    assert R.contract_problems(contract(oi=300, volume=2000), "NVDA", t, None) == []                  # busy new contract
    assert "open" in R.contract_problems(contract(oi=300, volume=2000), "NVDA", t, None, strict=True)[0]
    assert "open" in R.contract_problems(contract(oi=50, volume=5000), "NVDA", t, None)[0]            # below the floor
    assert "open" in R.contract_problems(contract(oi=300, volume=None), "NVDA", t, None)[0]           # volume unknown
    spy = contract(bid=6.00, ask=6.10, oi=5000)                                                        # $0.10 on $6.05
    assert R.contract_problems(spy, "SPY", t, None) == []
    assert "spread" in R.contract_problems(spy, "SPY", t, None, strict=True)[0]
    assert "volume" in R.contract_problems(contract(volume=100), "NVDA", t, None)[0]
    assert R.contract_problems(contract(volume=None), "NVDA", t, None) == []                          # unknown volume
    assert "earnings" in R.contract_problems(contract(), "NVDA", t, date(2026, 11, 19))[0]


def test_pick_prefers_friday_and_fits_budget():
    mon = contract(symbol="A", expiry=date(2026, 11, 23), delta=0.47)      # Monday, 5 DTE
    fri = contract(symbol="B", expiry=date(2026, 11, 20), delta=0.52)      # Friday, 2 DTE: not 3+ days
    nxt_fri = contract(symbol="C", expiry=date(2026, 11, 25), delta=0.50)  # Wednesday
    pick, _ = R.pick_contract([mon, fri, nxt_fri], "NVDA", DAY, None, 500)
    assert pick["symbol"] == "B"                                            # no Friday with 3+ days: nearest expiry
    tue = date(2026, 11, 17)
    fri3 = contract(symbol="F", expiry=date(2026, 11, 20), delta=0.42)      # Friday, 3 days left
    thu = contract(symbol="T", expiry=date(2026, 11, 19), delta=0.48)       # Thursday, 2 days
    pick, _ = R.pick_contract([thu, fri3], "NVDA", tue, None, 500)
    assert pick["symbol"] == "F"                                            # Friday with 3+ days left wins
    pick, why = R.pick_contract([contract(ask=6.0, bid=5.9)], "NVDA", DAY, None, 500)
    assert pick is None and "1" in why                                     # 1 contract = $600 > $500


def test_ticks_and_sizing():
    assert R.round_tick("SPY", 4.567) == 4.56 and R.round_tick("NVDA", 4.567) == 4.55
    assert R.round_tick("NVDA", 2.341, up=True) == 2.35
    assert R.contracts_for(500, 2.08) == 2 and R.contracts_for(100, 2.08) == 0
    assert R.budget_for("standard", 1000, 1000) == 500 and R.budget_for("full", 1000, 800) == 800


def test_full_port_retired_by_default():
    sig = R.Signal("NVDA", "orb", "call", 100, extra={"also": ["news"]})
    assert R.choose_tier(sig, "A+", True, {}, "2026-W47") == ("standard", "full port switched off")


def test_full_port_only_when_every_rule_holds():
    sig = R.Signal("NVDA", "orb", "call", 100, extra={"also": ["news"]})
    on = {"full_enabled": True}
    assert R.choose_tier(sig, "A+", True, on, "2026-W47")[0] == "full"
    assert R.choose_tier(sig, "A", True, on, "2026-W47")[0] == "standard"
    assert R.choose_tier(R.Signal("NVDA", "orb", "call", 100), "A+", True, on, "2026-W47")[0] == "standard"
    assert R.choose_tier(sig, "A+", True, {**on, "last_result": "loss"}, "2026-W47")[0] == "standard"
    assert R.choose_tier(sig, "A+", True, {**on, "full_week": "2026-W47", "full_count": 1}, "2026-W47")[0] == "standard"
    assert R.choose_tier(sig, "A+", True, {**on, "full_week": "2026-W46", "full_count": 1}, "2026-W47")[0] == "full"
    assert R.choose_tier(sig, "A+", True, {"full_enabled": False}, "2026-W47")[0] == "standard"
    assert R.choose_tier(sig, "A+", True, {**on, "standard_only_left": 2}, "2026-W47")[0] == "standard"


# ---------- risk limits ----------

def test_entry_blocks(monkeypatch):
    monkeypatch.setattr(S, "DAILY_LOSS", 0.20); monkeypatch.setattr(S, "WEEKLY_LOSS", 0.30)
    monkeypatch.setattr(S, "MAX_TRADES_DAY", 2); monkeypatch.setattr(S, "MAX_TRADES_WEEK", 8)
    monkeypatch.setattr(S, "STREAK_PAUSE_DAYS", 2)          # the limits as they were (now off by default)
    monkeypatch.setattr(S, "KILL_PCT", 0.50); monkeypatch.setattr(S, "MAX_OPEN", 1)
    now = at("10:30")
    base = {"day": DAY.isoformat(), "day_start_equity": 1000, "week": R.iso_week(DAY), "week_start_equity": 1000}
    ok = lambda st=base, eq=1000, **kw: R.entry_block(st, kw.get("now", now), eq, 1000, kw.get("pos", False), kw.get("fomc", set()))
    assert ok() is None
    assert "KILL" in ok(eq=500)
    assert "today" in ok(eq=790)
    assert "week" in ok(st={**base, "day_start_equity": 760}, eq=690)
    assert "one position" in ok(pos=True)
    assert "hours" in ok(now=at("09:40")) and "hours" in ok(now=at("14:31"))
    assert "Fed" in ok(now=at("13:45"), fomc={DAY.isoformat()})
    assert "trades today" in ok(st={**base, "trades_day": 2})
    assert "paused" in ok(st={**base, "paused": True})
    assert "killed" in ok(st={**base, "killed": True})


def test_losing_streak_pauses_two_days_then_standard_only(monkeypatch):
    monkeypatch.setattr(S, "DAILY_LOSS", 0.20); monkeypatch.setattr(S, "WEEKLY_LOSS", 0.30)
    monkeypatch.setattr(S, "MAX_TRADES_DAY", 2); monkeypatch.setattr(S, "MAX_TRADES_WEEK", 8)
    monkeypatch.setattr(S, "STREAK_PAUSE_DAYS", 2)          # the limits as they were (now off by default)
    monkeypatch.setattr(S, "KILL_PCT", 0.50); monkeypatch.setattr(S, "MAX_OPEN", 1)
    st = {}
    for _ in range(3):
        st = R.after_close(st, "loss", DAY)
    assert st["pause_until"] == "2026-11-23" and st["standard_only_left"] == 3
    assert "paused until" in R.entry_block({**st, "day": "x"}, at("10:30", date(2026, 11, 20)), 1000, 1000, False, set())
    st = R.after_close(st, "win", date(2026, 11, 23))
    assert st["standard_only_left"] == 2 and st["loss_streak"] == 0


# ---------- exits ----------

def pos(**kw):
    p = {"entry": 2.0, "qty": 2, "tier": "standard", "direction": "call", "level": 100.0, "expiry": date(2026, 11, 20),
         "tp1_done": False, "high": 2.0, "stop": 1.4}
    p.update(kw)
    return p


def test_exits():
    nxt = date(2026, 11, 19)
    assert R.exit_decision(pos(), 1.39, at("10:30"), 101, nxt).kind == "stop"
    assert R.exit_decision(pos(), 2.1, at("10:30"), 99.5, nxt).kind == "setup_stop"
    tp1 = R.exit_decision(pos(), 2.85, at("10:30"), 101, nxt)
    assert tp1.kind == "tp1" and tp1.qty == 1
    assert R.exit_decision(pos(qty=1), 2.85, at("10:30"), 101, nxt).qty == 1
    assert R.exit_decision(pos(tp1_done=True, qty=1, high=3.0, stop=2.0), 3.65, at("11:00"), 101, nxt).kind == "tp2"
    assert R.exit_decision(pos(tp1_done=True, qty=1, high=3.4, stop=2.0), 2.7, at("11:00"), 101, nxt).kind == "trail"
    assert R.exit_decision(pos(), 2.1, at("12:00"), 101, nxt) is None
    assert R.exit_decision(pos(), 2.1, at("15:46"), 101, nxt).kind == "time"
    keep = pos(expiry=date(2026, 11, 25))
    assert R.exit_decision(keep, 2.5, at("15:46"), 101, nxt) is None                 # +25%, 7 DTE: may hold overnight
    assert R.exit_decision({**keep, "tier": "full"}, 2.5, at("15:46"), 101, nxt).kind == "time"
    assert R.exit_decision(pos(expiry=nxt), 2.1, at("15:31"), 101, nxt).kind == "expiry"
    assert R.exit_decision(pos(direction="put", level=100), 2.1, at("10:30"), 100.5, nxt).kind == "setup_stop"


def test_scorecard_and_go_live():
    trades = [{"pnl": 100, "equity_before": 1000, "slip": None}, {"pnl": -50, "equity_before": 1100, "slip": 8},
              {"pnl": 80, "equity_before": 1050, "slip": None}]
    card = R.scorecard(trades)
    assert card["trades"] == 3 and card["profit_factor"] == pytest.approx(3.6) and card["avg_stop_slip"] == 8
    assert "3/40 trades" in R.go_live_ready(card, 0)


# ---------- the whole loop against a fake Alpaca ----------

class Fake:
    def __init__(self):
        self.equity, self.cash = 1000.0, 1000.0
        self.positions, self.orders, self.avg = {}, {}, {}
        self.is_open = True

    def get_account(self):
        return types.SimpleNamespace(equity=str(self.equity), cash=str(self.cash), daytrade_count=0,
                                     trading_blocked=False, account_blocked=False)

    def get_clock(self):
        now = datetime.now(timezone.utc)
        return types.SimpleNamespace(is_open=self.is_open, next_open=runner.now_et() + timedelta(days=1), timestamp=now,
                                     next_close=datetime.now(runner.ET).replace(hour=16, minute=0))  # a regular day

    def get_open_position(self, sym):
        if not self.positions.get(sym):
            e = Exception("position does not exist")
            e.status_code = 404
            raise e
        return types.SimpleNamespace(qty=str(self.positions[sym]))

    def get_order_by_id(self, oid):
        return self.orders[oid]

    def get_all_positions(self):
        return [types.SimpleNamespace(symbol=s, qty=str(q), avg_entry_price=str(self.avg.get(s, 2.0)))
                for s, q in self.positions.items() if q]

    def get_orders(self, req):
        return []


@pytest.fixture
def world(monkeypatch, isolated):
    fc = Fake()
    monkeypatch.setattr(C, "NET_DEPOSITS_OVERRIDE", 1000)
    monkeypatch.setattr(C, "CONTROL_TOPIC", "")
    monkeypatch.setattr(C, "DRY_RUN", False)
    clock = {"now": at("09:56")}
    monkeypatch.setattr(runner, "now_et", lambda: clock["now"])
    spy = bars([500, 500.5, 500.4, 500.6, 501.2], vols=[1000, 900, 800, 700, 3000])
    nvda = bars([100, 100.3, 100.1, 100.2, 101.5], vols=[1000, 900, 800, 700, 3000])
    feed = {"bars": {"SPY": spy, "NVDA": nvda}, "quote": (2.00, 2.04)}
    monkeypatch.setattr(S, "WATCHLIST", ["SPY", "NVDA"])
    monkeypatch.setattr(data, "intraday_bars", lambda syms, now: feed["bars"])
    monkeypatch.setattr(data, "daily_closes", lambda syms: {})
    monkeypatch.setattr(data, "last_trade_age_ok", lambda df, now: True)
    monkeypatch.setattr(data, "earnings_dates", lambda syms, today, days=10: {"NVDA": None})
    monkeypatch.setattr(data, "candidates", lambda client, u, d, spot, today: [contract(expiry=date(2026, 11, 20))] if u == "NVDA" else [])
    monkeypatch.setattr(data, "option_quote", lambda sym: (*feed["quote"], datetime.now(timezone.utc)))
    monkeypatch.setattr(brain, "available", lambda: None)
    monkeypatch.setattr(brain, "game_plan", lambda w, e, lessons=None: {"summary": "calm", "bias": [], "avoid": []})
    monkeypatch.setattr(brain, "review", lambda payload: {"take": True, "grade": "A", "reason": "clean breakout"})
    log = {"buys": [], "sells": [], "stops": [], "cancels": []}

    def buy(client, sym, root, qty, bid, ask):
        log["buys"].append((sym, qty))
        fc.positions[sym] = qty
        return qty, 2.04

    def place_stop(client, sym, root, qty, price):
        log["stops"].append((sym, qty, price))
        oid = f"stop{len(log['stops'])}"
        fc.orders[oid] = types.SimpleNamespace(status="accepted", filled_qty=0, filled_avg_price=None)
        return oid

    def sell(client, sym, qty, bid, ask=0.0, urgent=True, steps=4):
        log["sells"].append((sym, qty))
        log.setdefault("urgent", []).append(urgent)
        n = min(qty, log.get("fill_limit", qty))
        fc.positions[sym] -= n
        return n, (bid if n else 0.0)

    monkeypatch.setattr(trader, "buy", buy)
    monkeypatch.setattr(trader, "place_stop", place_stop)
    monkeypatch.setattr(trader, "sell", sell)
    monkeypatch.setattr(trader, "cancel", lambda client, oid: log["cancels"].append(oid))
    monkeypatch.setattr(trader, "cancel_open_sells", lambda client, sym: log["cancels"].append(f"all:{sym}"))
    monkeypatch.setattr(S, "USE_CLAUDE", True)
    monkeypatch.setattr(runner.N, "fetch_new_articles", lambda: [])
    monkeypatch.setattr(B, "stock_daily_closes", lambda sym, days=500: pd.Series(dtype=float))   # no network
    monkeypatch.setattr(data, "option_quotes", lambda syms: {s: feed["quote"] for s in syms})
    return fc, clock, feed, log, isolated


def test_trade_lifecycle_buy_tp1_then_stop(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    assert log["buys"] == [("NVDA261120C00190000", 2)]                 # 50% of $1,000 / $208 = 2 contracts
    assert log["stops"][0] == ("NVDA261120C00190000", 2, round(2.04 * 0.7, 2))
    assert any(t.startswith("BUY ") for t, _ in sent)
    assert R.busy_roots(store.positions()) == {"NVDA"}
    # +45%: take profit 1 sells half and moves the stop to breakeven
    clock["now"] = at("10:20")
    feed["bars"]["NVDA"] = bars([100, 100.3, 100.1, 100.2, 101.5, 102, 102.5, 103, 103.2])
    feed["quote"] = (2.94, 2.98)
    r.tick()
    assert log["sells"] == [("NVDA261120C00190000", 1)]
    p = _pos()
    assert p["qty"] == 1 and p["tp1_done"] and p["stop"] == 2.04 and log["stops"][-1][2] == 2.04
    # the breakeven stop fills at Alpaca
    fc.orders[p["stop_id"]] = types.SimpleNamespace(status="filled", filled_qty=1, filled_avg_price=2.0)
    clock["now"] = at("10:40")
    r.tick()
    assert _pos() is None
    t = store.closed_trades()[0]
    assert t["pnl"] == pytest.approx((2.94 - 2.04) * 100 + (2.0 - 2.04) * 100) and t["kind"] == "stop"
    assert t["slip"] is None                                        # breakeven stop, not the planned -30%
    assert store.state()["last_result"] == "win"
    assert any(title.startswith("SELL ") for title, _ in sent)


def test_claude_skip_and_fallback(world, monkeypatch):
    fc, clock, feed, log, sent = world
    monkeypatch.setattr(brain, "review", lambda payload: {"take": False, "grade": "B", "reason": "choppy"})
    runner.Runner(fc).tick()
    assert log["buys"] == [] and any("choppy" in e["text"] for e in store.events())


def test_claude_unavailable_rules_still_trade_at_standard(world, monkeypatch):
    fc, clock, feed, log, sent = world
    monkeypatch.setattr(brain, "review", lambda payload: None)
    runner.Runner(fc).tick()
    assert log["buys"] and _pos()["tier"] == "standard"


def test_kill_floor_and_phone_commands(world, monkeypatch):
    monkeypatch.setattr(S, "KILL_PCT", 0.50)                 # off by default since 2026-12-01; still works when set
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    fc.equity = 480
    r.tick()
    assert store.state()["killed"] and log["sells"] and _pos() is None
    assert any(t.startswith("KILLED") for t, _ in sent)
    r.handle("resume")
    assert not store.state()["killed"]
    r.handle("nofull")
    assert store.state()["full_enabled"] is False


def test_stop_replaced_each_morning(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    p = _pos()
    fc.orders[p["stop_id"]] = types.SimpleNamespace(status="expired", filled_qty=0, filled_avg_price=None)
    clock["now"] = at("09:35", date(2026, 11, 19))
    r.tick()
    assert len(log["stops"]) == 2 and _pos()["stop_id"] == "stop2"


def test_scorecard_subtracts_real_costs():
    trades = [{"pnl": 100, "qty": 2, "equity_before": 1000, "slip": None},
              {"pnl": -50, "qty": 1, "equity_before": 1100, "slip": None},
              {"pnl": 4, "qty": 1, "equity_before": 1050, "slip": None}]       # a tiny win becomes a loss
    card = R.scorecard(trades, 6.0)
    assert card["paper_net"] == 54 and card["net"] == 30
    assert card["win_rate"] == pytest.approx(1 / 3) and card["profit_factor"] == pytest.approx(88 / 58)
    assert "net $30.00 after est. real costs (paper $54.00)" in runner.scorecard_line(card)


# ---------- upgrades (2026-11-20): patient exits, cost log, stop check, rebuild from Alpaca, PIN, grades ----------

def test_sell_ladder_steps_from_mid_to_bid():
    assert R.sell_ladder("SPY", 2.00, 2.10) == [2.05, 2.03, 2.01, 2.0]
    assert R.sell_ladder("SPY", 2.00, 2.02) == [2.01, 2.0]
    assert R.sell_ladder("NVDA", 4.00, 4.40)[0] == 4.20 and R.sell_ladder("NVDA", 4.00, 4.40)[-1] == 4.0
    assert R.sell_ladder("SPY", 0, 2.0) == []
    assert R.exit_is_urgent("stop") and R.exit_is_urgent("kill") and not R.exit_is_urgent("tp1")


def test_fill_cost_and_cost_report():
    assert R.fill_cost("buy", 2.00, 2.10, 2.07)["slip"] == pytest.approx(0.02)
    assert R.fill_cost("sell", 2.00, 2.10, 2.03)["slip"] == pytest.approx(0.02)
    assert R.fill_cost("buy", 0, 2.10, 2.07)["slip"] is None
    trades = [{"qty": 2, "entry_slip": 0.02, "exit_slip": 0.03, "entry_slip_pct": 0.01, "exit_slip_pct": 0.015,
               "entry_spread_pct": 0.05}, {"qty": 1, "entry_slip": None}]
    c = R.cost_report(trades, 0.05, 36.5)
    assert c["trades"] == 1 and c["avg_round_trip"] == pytest.approx(0.05 * 100 * 2 + 0.05 * 2 * 2)
    assert c["trades_per_year"] == pytest.approx(10) and R.cost_report([{"qty": 1}], 0.05, 10) is None


def test_grade_card():
    import json
    t = lambda g, pnl, reason="x": {"pnl": pnl, "qty": 1, "claude": json.dumps({"grade": g, "reason": reason})}
    card = R.grade_card([t("A+", 50), t("A+", -20), t("A", 10), t("A", 10, "rules only (Claude unavailable)")], 6.0)
    assert card["A+"]["trades"] == 2 and card["A+"]["win_rate"] == 0.5 and card["A+"]["net"] == pytest.approx(18)
    assert card["rules only"]["trades"] == 1 and card["A"]["trades"] == 1


def test_parse_command_pin_and_age():
    assert R.parse_command("status", "4821", 5) == ("status", None)
    assert R.parse_command("kill 1k", "4821", 5) == ("kill", "missing or wrong PIN")
    assert R.parse_command("Kill 1k 4821", "4821", 5) == ("kill", None)
    assert R.parse_command("kill 4821", "4821", 900)[1].startswith("ignored")
    assert R.parse_command("kill", "", 5) == ("kill", None)                 # no PIN set: works as before
    assert R.parse_command("sell NVDA", "", 5)[1] == "unknown command"
    assert R.parse_command("buy NVDA 142P 12/5 1k", "4821", 5) == ("buy", "missing or wrong PIN")


def test_parse_occ_reconcile_and_counts():
    assert R.parse_occ("NVDA261120C00190000") == {"root": "NVDA", "expiry": date(2026, 11, 20), "direction": "call", "strike": 190.0}
    assert R.parse_occ("SPY") is None
    p = {"symbol": "NVDA261120C00190000", "qty": 2}
    assert R.reconcile(p, {"NVDA261120C00190000": 2}) == ("ok", "NVDA261120C00190000")
    assert R.reconcile(p, {}) == ("gone", "NVDA261120C00190000")
    assert R.reconcile(p, {"NVDA261120C00190000": 1})[0] == "resize"
    assert R.reconcile(None, {"QQQ261120P00500000": 1}) == ("adopt", "QQQ261120P00500000")
    orders = [{"client_order_id": "p1k-abc", "side": "buy", "status": "filled", "filled_at": "2026-11-20T15:00:00+00:00"},
              {"client_order_id": "p1k-stop-x", "side": "sell", "status": "filled", "filled_at": "2026-11-20T16:00:00+00:00"},
              {"client_order_id": "p1k-def", "side": "buy", "status": "filled", "filled_at": "2026-11-18T15:00:00+00:00"},
              {"client_order_id": "other", "side": "buy", "status": "filled", "filled_at": "2026-11-20T15:00:00+00:00"}]
    assert R.bot_buys_since(orders, "2026-11-20T05:00:00+00:00") == 1
    assert R.bot_buys_since(orders, "2026-11-16T05:00:00+00:00") == 2


def test_expiry_day_close_at_3pm():
    p = {"entry": 2.0, "qty": 1, "tier": "standard", "direction": "call", "level": None, "expiry": DAY,
         "tp1_done": False, "high": 2.0, "stop": 1.4}
    assert R.exit_decision(p, 2.1, at("14:55"), None, date(2026, 11, 19)) is None
    assert R.exit_decision(p, 2.1, at("15:00"), None, date(2026, 11, 19)).kind == "expiry"


def test_cost_log_written_and_patient_exit(world):
    fc, clock, feed, log, sent = world
    feed["quote"] = (2.00, 2.08)                 # the fresh quote after Claude's review = the chain's quote
    r = runner.Runner(fc)
    r.tick()
    with store.db() as con:
        row = dict(con.execute("select * from trades").fetchone())
    # contract quote 2.00 x 2.08, filled at 2.04 = exactly the mid; spread 0.08 / 2.04
    assert row["entry_bid"] == 2.00 and row["entry_slip"] == pytest.approx(0) and row["feed"] == S.OPTION_FEED
    assert row["entry_spread_pct"] == pytest.approx(0.08 / 2.04, abs=1e-4)
    clock["now"] = at("10:20")
    feed["bars"]["NVDA"] = bars([100, 100.3, 100.1, 100.2, 101.5, 102, 102.5, 103, 103.2])
    feed["quote"] = (2.94, 2.98)
    r.tick()
    assert log["urgent"] == [False]                                 # take profit uses the patient ladder
    p = _pos()
    assert p["exit_q"] == 1 and p["exit_slip_q"] == pytest.approx(0.02)
    r.handle("close")
    assert log["urgent"][-1] is True                                # your 'close' sells at market
    t = store.closed_trades()[0]
    assert t["exit_slip"] is not None and t["fees"] == pytest.approx(0.2)
    assert "Costs (" in runner.cost_line(store.closed_trades())
    assert "Grades: A:" in runner.grade_lines(store.closed_trades())


def test_missing_stop_alerts_once(world, monkeypatch):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    p = _pos()
    fc.orders[p["stop_id"]] = types.SimpleNamespace(status="canceled", filled_qty=0, filled_avg_price=None)
    alerts = []
    monkeypatch.setattr(B, "alert", lambda msg, title="": alerts.append(msg))
    monkeypatch.setattr(trader, "place_stop", lambda *a: None)
    clock["now"] = at("10:00")
    r.tick()
    r.tick()
    assert sum("no stop order" in a for a in alerts) == 1


def test_startup_adopts_a_position_the_memory_lost(world):
    fc, clock, feed, log, sent = world
    fc.positions["NVDA261120C00190000"] = 2
    fc.avg["NVDA261120C00190000"] = 2.10
    r = runner.Runner(fc)
    r.startup()
    p = _pos()
    assert p["qty"] == 2 and p["entry"] == 2.10 and p["setup"] == "recovered" and p["stop"] == round(2.10 * 0.7, 2)
    assert any(t.startswith("RECOVERED ") for t, _ in sent)
    fc.positions["NVDA261120C00190000"] = 1
    runner.Runner(fc).startup()
    assert _pos()["qty"] == 1


def test_phone_command_needs_pin(world, monkeypatch):
    fc, clock, feed, log, sent = world
    import io, json, time as _t
    monkeypatch.setattr(C, "CONTROL_TOPIC", "t")
    monkeypatch.setattr(S, "CONTROL_PIN", "4821")
    msgs = [{"event": "message", "id": "a", "time": _t.time(), "message": "pause 1k"}]
    monkeypatch.setattr(runner.urllib.request, "urlopen", lambda url, timeout=10: io.BytesIO("\n".join(json.dumps(m) for m in msgs).encode()))
    r = runner.Runner(fc)
    r.commands()
    assert not store.state().get("paused") and any(t == "Command ignored" for t, _ in sent)
    msgs[0] = {"event": "message", "id": "b", "time": _t.time(), "message": "pause 1k 4821"}
    r.last_cmd = 0
    r.commands()
    assert store.state().get("paused")


def test_trader_sell_ladder_then_market(monkeypatch):
    """A patient sell steps the limit down; whatever is still unsold goes out at market."""
    monkeypatch.setattr(C, "DRY_RUN", False)
    monkeypatch.setattr(trader.time, "sleep", lambda s: None)
    clock = {"t": 0.0}
    monkeypatch.setattr(trader.time, "time", lambda: clock.__setitem__("t", clock["t"] + 3) or clock["t"])
    calls = []

    class Cl:
        def __init__(self):
            self.o = {}

        def submit_order(self, req):
            oid = f"o{len(self.o)}"
            kind = type(req).__name__
            calls.append((kind, getattr(req, "limit_price", None), req.qty))
            filled = 1 if kind == "LimitOrderRequest" else req.qty
            self.o[oid] = types.SimpleNamespace(id=oid, status="new" if kind == "LimitOrderRequest" else "filled",
                                                filled_qty=0 if kind == "LimitOrderRequest" else filled,
                                                filled_avg_price=None if kind == "LimitOrderRequest" else 1.95)
            return self.o[oid]

        def get_order_by_id(self, oid):
            return self.o[oid]

        def replace_order_by_id(self, oid, req):
            calls.append(("replace", req.limit_price, None))
            return self.o[oid]

        def cancel_order_by_id(self, oid):
            o = self.o[oid]
            o.status, o.filled_qty, o.filled_avg_price = "canceled", 1, 2.03   # 1 of 2 filled before the cancel

    n, px = trader.sell(Cl(), "SPY261120C00500000", 2, 2.00, 2.10, urgent=False)
    assert n == 2
    assert calls[0] == ("LimitOrderRequest", 2.05, 2)
    assert [c[1] for c in calls if c[0] == "replace"] == [2.03, 2.01, 2.0]
    assert calls[-1] == ("MarketOrderRequest", None, 1)
    assert px == pytest.approx((2.03 + 1.95) / 2)


def test_near_miss_report():
    ev = [{"kind": "setup", "text": "NVDA orb call"}, {"kind": "skip:spy", "text": "NVDA orb call: SPY disagrees"},
          {"kind": "setup", "text": "QQQ pullback put"}, {"kind": "skip:claude", "text": "QQQ pullback put: Claude B: choppy"},
          {"kind": "setup", "text": "SPY orb call"}, {"kind": "BUY", "text": "Bought 2 SPY..."}]
    txt = R.near_miss(ev)
    assert txt.startswith("3 setups fired today, 1 became a trade.")
    assert "1 skipped: SPY was moving the other way" in txt and "Claude B: choppy" in txt
    assert R.near_miss([{"kind": "skip:spy", "text": "x"}]) == ""


def test_near_miss_logged_in_the_loop(world, monkeypatch):
    fc, clock, feed, log, sent = world
    monkeypatch.setattr(brain, "review", lambda payload: {"take": False, "grade": "B", "reason": "choppy"})
    runner.Runner(fc).tick()
    kinds = [e["kind"] for e in store.events(50)]
    assert "setup" in kinds and "skip:claude" in kinds
    txt = R.near_miss(store.events_since("2000-01-01"))
    assert "Claude said no" in txt


def test_more_session_today_hands_off_only_while_the_session_has_time():
    from datetime import datetime
    d = datetime(2026, 11, 25, 9, 0)
    assert R.more_session_today(d, False, datetime(2026, 11, 25, 9, 30))          # opens later today
    assert not R.more_session_today(d, False, datetime(2026, 11, 26, 9, 30))      # holiday / weekend
    assert R.more_session_today(datetime(2026, 11, 25, 12, 0), True, None)        # open now
    assert not R.more_session_today(datetime(2026, 11, 25, 15, 56), True, None)   # too close to the close
    assert not R.more_session_today(datetime(2026, 11, 25, 17, 0), False, datetime(2026, 11, 27, 9, 30))


def test_half_day_moves_end_of_day_rules_earlier():
    from datetime import date, datetime, time
    fri = datetime(2026, 11, 27, 12, 5)                         # day after Thanksgiving closes at 13:00
    p = {"entry": 2.0, "qty": 2, "tier": "standard", "direction": "call", "level": None,
         "expiry": date(2026, 11, 27), "tp1_done": False, "high": 2.0, "stop": 1.4}
    ex = R.exit_decision(p, 2.1, fri, None, date(2026, 11, 30), time(13, 0))
    assert ex and ex.kind == "expiry"                            # sold by noon, not 3 pm (after the close)
    assert R.exit_decision(p, 2.1, fri, None, date(2026, 11, 30)) is None   # a normal day would still hold
    later = {**p, "expiry": date(2026, 12, 4)}
    ex = R.exit_decision(later, 2.1, datetime(2026, 11, 27, 12, 50), None, date(2026, 11, 30), time(13, 0))
    assert ex and ex.kind == "time"                              # 15:45 time stop lands at 12:45
    st = {"day": "2026-11-27"}
    assert R.entry_block(st, datetime(2026, 11, 27, 11, 40), 1000, 1000, False, set(), time(13, 0)) == "outside entry hours"
    assert R.entry_block(st, datetime(2026, 11, 27, 10, 30), 1000, 1000, False, set(), time(13, 0)) != "outside entry hours"
    assert R.close_adjusted(fri, time(16, 0)) == fri and R.close_adjusted(fri, None) == fri


def test_no_contract_that_would_be_force_sold_today():
    from datetime import date
    wed, fri = date(2026, 11, 25), date(2026, 11, 27)            # Thanksgiving: Friday is the next trading day
    c = contract(expiry=fri)
    assert "expires next trading day" in R.contract_problems(c, "NVDA", wed, None, fri)
    assert R.contract_problems(c, "NVDA", wed, None) == []      # unchanged when the next trading day is unknown
    pick, why = R.pick_contract([c], "NVDA", wed, None, 500, fri)
    assert pick is None and "expires" in why


def test_half_day_summary_goes_out_after_the_early_close(world):
    from datetime import time
    fc, clock, feed, log, sent = world
    fri = date(2026, 11, 27)
    r = runner.Runner(fc)
    r.close_today, r.close_day = time(13, 0), fri
    r.daily_summary(at("13:20", fri))                       # the last run may end long before 16:15
    assert any(t.startswith("Week wrap-up") for t, _ in sent)
    sent.clear()
    r2 = runner.Runner(fc)
    r2.st["summary_day"] = ""
    r2.close_today, r2.close_day = time(16, 0), DAY       # a normal day: still waits for 16:15
    r2.daily_summary(at("13:20"))
    assert not sent


# ---------- regressions from the 2026-11-25 audit ----------

def _open(symbol="NVDA261120C00190000", qty=2, stop_id="s1"):
    return {"trade_id": store.open_trade(symbol=symbol, qty=qty, entry=2.0, cost=200 * qty),
            "symbol": symbol, "root": "NVDA", "direction": "call", "setup": "orb", "tier": "standard",
            "qty": qty, "qty_open": qty, "entry": 2.0, "stop": 1.4, "stop_id": stop_id, "tp1_done": False,
            "high": 2.0, "level": None, "expiry": "2026-11-20", "cost": 200 * qty, "realized": 0.0,
            "opened": "2026-11-18T15:00:00+00:00"}


def test_unfilled_exit_keeps_the_trade_and_re_places_the_stop(monkeypatch, isolated):
    monkeypatch.setattr(C, "DRY_RUN", False)
    monkeypatch.setattr(trader.time, "sleep", lambda s: None)
    t = {"t": 0.0}
    monkeypatch.setattr(trader.time, "time", lambda: t.__setitem__("t", t["t"] + 5) or t["t"])
    monkeypatch.setattr(B, "alert", lambda m, title="": None)

    class Cl(Fake):
        def __init__(self):
            super().__init__()
            self.positions = {"NVDA261120C00190000": 2}
            self.n = 0

        def submit_order(self, req):                       # nothing ever fills (halt / no bid)
            self.n += 1
            o = types.SimpleNamespace(id=f"o{self.n}", status="accepted", filled_qty=0, filled_avg_price=None, qty=2)
            self.orders[o.id] = o
            return o

        def cancel_order_by_id(self, oid):
            self.orders[oid].status = "canceled"
    cl = Cl()
    cl.orders["s1"] = types.SimpleNamespace(status="accepted", filled_qty=0, filled_avg_price=None, qty=2)
    r = runner.Runner(cl)
    p = _open()
    r.set_position(p)
    r.exit(p, R.Exit(2, "stop hit", "stop"), 1.5, 1.6)
    kept = _pos()
    assert kept and kept["qty"] == 2 and store.closed_trades() == []       # not booked as closed
    assert kept["stop_id"] and cl.orders[kept["stop_id"]].status == "accepted"   # protected again


def test_partial_exit_books_only_what_sold(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    fc.positions["NVDA261120C00190000"] = 2
    fc.orders["s1"] = types.SimpleNamespace(status="accepted", filled_qty=0, filled_avg_price=None, qty=2)
    p = _open()
    r.set_position(p)
    log["fill_limit"] = 1
    r.exit(p, R.Exit(2, "time stop", "time"), 2.5, 2.6)
    kept = _pos()
    assert kept["qty"] == 1 and not kept["tp1_done"] and kept["realized"] == pytest.approx(50)
    assert store.closed_trades() == []


def test_alpaca_hiccup_is_not_mistaken_for_a_closed_trade(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    assert _pos()
    fc.get_open_position = lambda s: (_ for _ in ()).throw(TimeoutError("read timed out"))
    clock["now"] = at("10:00")
    r.tick_safely()
    assert _pos() and store.closed_trades() == []


def test_claude_timeout_in_the_morning_does_not_block_exits(world, monkeypatch):
    import subprocess
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    store.put("prep", None)

    def boom(w, e):
        raise subprocess.TimeoutExpired("claude", 180)
    monkeypatch.setattr(brain, "game_plan", boom)
    clock["now"] = at("15:50")                             # past the 15:45 time stop
    r.tick_safely()
    assert log["sells"] and _pos() is None
    assert (store.get("prep") or {}).get("day") == DAY.isoformat()   # stored, not retried every tick


def test_stale_memory_adopts_the_real_position_instead_of_buying(world):
    fc, clock, feed, log, sent = world
    fc.positions = {"NVDA261127C00190000": 2}                # Alpaca holds Y; old memory says X
    store.put("position", _open(qty=1, stop_id=None))
    r = runner.Runner(fc)
    r.startup()
    clock["now"] = at("10:00")
    r.tick()                                               # X recorded gone
    r.tick()                                               # a signal fires: adopt Y, don't buy
    assert log["buys"] == []
    assert (_pos() or {}).get("symbol") == "NVDA261127C00190000"


def test_unknown_stop_state_does_not_stack_a_second_stop(world, monkeypatch):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    old = _pos()["stop_id"]
    n_stops = len(log["stops"])
    real_get = fc.get_order_by_id
    calls = {"n": 0}

    def flaky(oid):
        calls["n"] += 1
        if calls["n"] == 2:                                # 1st = stop_filled, 2nd = stop_state
            raise TimeoutError("timeout")
        return real_get(oid)
    fc.get_order_by_id = flaky
    clock["now"] = at("10:00")
    r.tick()
    assert _pos()["stop_id"] == old and len(log["stops"]) == n_stops


def test_quantity_mismatch_is_fixed_during_the_session(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    fc.positions["NVDA261120C00190000"] = 1                 # half the stop filled, then the order expired
    clock["now"] = at("10:00")
    r.tick()
    p = _pos()
    assert p["qty"] == 1 and log["stops"][-1][1] == 1


def test_kill_sells_what_alpaca_holds_even_if_memory_forgot(world):
    fc, clock, feed, log, sent = world
    fc.positions = {"NVDA261127C00190000": 2}
    r = runner.Runner(fc)
    r.kill("test")
    assert ("NVDA261127C00190000", 2) in log["sells"] and store.state()["killed"]


def test_zero_deposits_warns_instead_of_silently_disabling_the_floor(world, monkeypatch):
    monkeypatch.setattr(S, "KILL_PCT", 0.50)
    fc, clock, feed, log, sent = world
    monkeypatch.setattr(B, "net_deposits", lambda client: 0.0)
    alerts = []
    monkeypatch.setattr(B, "alert", lambda m, title="": alerts.append(m))
    r = runner.Runner(fc)
    assert r.deposits() == 0 and r.deposits() == 0
    assert len(alerts) == 1 and store.get("deposits") is None


# ---------- shadow filters, Claude scoring, rejected trades on paper, luck check ----------

def test_shadow_filters_flag_without_changing_anything():
    flat = bars([100, 100.05, 100.0, 100.05, 100.02], spread=0.01)
    spy_up = bars([500, 501, 502, 503, 504])
    daily = [100 * (1.02 if i % 2 else 0.98) for i in range(20)]        # ~4% typical daily moves
    put = R.Signal("NVDA", "orb", "put", 100.0)
    sh = R.shadow_filters(put, at("12:00"), flat, daily, spy_up)
    assert sh == {"lunch": True, "strict_puts": True, "vol_gate": True, "news_veto": False, "macro_day": False,
                  "early": False}
    call = R.Signal("NVDA", "news", "call", 100.0)
    sh = R.shadow_filters(call, at("10:15"), bars([100, 103, 105]), [100, 100.5, 101] * 6, spy_up)
    assert sh == {"lunch": False, "strict_puts": False, "vol_gate": False, "news_veto": True, "macro_day": False,
                  "early": True}
    assert R.shadow_filters(R.Signal("NVDA", "news", "call", 1, extra={"also": ["orb"]}), at("10:15"),
                            bars([100, 103]), [], None)["news_veto"] is False


def test_shadow_report_and_brier():
    import json as _j
    trades = [{"pnl": 100, "qty": 1, "shadow": _j.dumps({"lunch": True}), "claude": _j.dumps({"win_prob": 0.8})},
              {"pnl": -50, "qty": 1, "shadow": _j.dumps({"lunch": False}), "claude": _j.dumps({"win_prob": 0.6})},
              {"pnl": -40, "qty": 1, "shadow": None, "claude": "{}"}]
    rows = R.shadow_report(trades)
    assert rows == ["lunch: would have skipped 1 of 2 (those made $+100; the rest $-50)"]
    b = R.brier(trades)
    assert b["n"] == 2 and b["brier"] == pytest.approx(((0.8 - 1) ** 2 + 0.6 ** 2) / 2) and b["base"] == pytest.approx(0.25)


def test_ghost_follows_the_same_exit_rules():
    g = {"symbol": "X", "root": "NVDA", "direction": "call", "tier": "standard", "qty": 2, "qty0": 2, "entry": 2.0,
         "stop": 1.4, "tp1_done": False, "high": 2.0, "level": None, "expiry": "2026-11-27", "realized": 0.0}
    nxt = date(2026, 11, 19)
    g1, r = R.ghost_step(g, 1.3, at("10:30"), None, nxt)
    assert r == pytest.approx(-0.35)                                        # stopped at the -35% mark
    g2, r = R.ghost_step(g, 2.9, at("10:30"), None, nxt)                    # +45%: half off, stop to breakeven
    assert r is None and g2["qty"] == 1 and g2["stop"] == 2.0
    g3, r = R.ghost_step(g2, 1.95, at("10:40"), None, nxt)
    assert r == pytest.approx((0.9 - 0.05) / 4)


def test_luck_check_and_go_live_bar():
    assert R.expectancy_ci([{"pnl": 10}] * 4) is None
    sure = R.expectancy_ci([{"pnl": 50}, {"pnl": 60}, {"pnl": 40}, {"pnl": 55}, {"pnl": 45}, {"pnl": 52}])
    assert sure["lo"] > 0 and "real edge" in sure["verdict"]
    coin = R.expectancy_ci([{"pnl": p} for p in (140, 205, -190, -101, 120, -110)])
    assert coin["lo"] < 0 < coin["hi"] and "luck" in coin["verdict"]
    card = {"trades": 50, "profit_factor": 2.0, "max_drawdown": 0.1, "avg_stop_slip": None}
    assert any("luck check" in x for x in R.go_live_ready(card, 0, coin))
    assert R.go_live_ready(card, 0, sure) == []


def test_trade_stores_shadow_and_rejected_setup_is_followed_on_paper(world, monkeypatch):
    fc, clock, feed, log, sent = world
    monkeypatch.setattr(brain, "review", lambda payload: {"take": False, "grade": "B", "reason": "choppy", "win_prob": 0.3})
    r = runner.Runner(fc)
    r.tick()
    g = store.get("ghosts")
    assert log["buys"] == [] and len(g) == 1 and g[0]["entry"] == 2.08 and g[0]["win_prob"] == 0.3
    feed["quote"] = (1.30, 1.34)                                            # the rejected trade would have been stopped
    clock["now"] = at("10:05")
    r._ghost_t = 0
    r.tick()
    res = store.get("ghost_results")
    assert store.get("ghosts") == [] and res[0]["result"] < -0.3
    assert "Claude said no to 1" in runner.claude_line([])


def test_taken_trade_keeps_its_shadow_flags_and_win_chance(world, monkeypatch):
    import json as _j
    fc, clock, feed, log, sent = world
    monkeypatch.setattr(brain, "review", lambda payload: {"take": True, "grade": "A", "reason": "ok", "win_prob": 0.6})
    runner.Runner(fc).tick()
    assert log["buys"]
    with store.db() as con:
        row = dict(con.execute("select shadow, claude from trades").fetchone())
    # pricey_option needs the option's implied volatility, which this fake chain doesn't carry
    assert set(R.SHADOW_FILTERS) - set(_j.loads(row["shadow"])) == {"pricey_option"}
    assert _j.loads(row["claude"])["win_prob"] == 0.6


def test_phone_alert_format_is_clean_and_complete():
    from datetime import datetime, timedelta, timezone
    assert R.contract_label("NVDA261127P00142500") == "NVDA 142.5P 11/27"
    assert R.contract_label("SPY261204C00600000") == "SPY 600C 12/4"
    assert R.contract_label("weird") == "weird"
    title, body = R.buy_alert("NVDA261127P00142000", 2, 3.05, 2.29, 0.25, 0.40, 0.80, "orb", "closed below the range low",
                              "A+", 0.62, "clean break with volume", "standard", "")
    assert title == "BUY NVDA $142 put (Nov 27)" and title.isascii()
    assert body.splitlines()[0] == "Bought 2 contracts at $3.05, cost $610.00."
    assert "Stop loss $2.29: sells if it drops 25%." in body and "Takes profit at $4.27 (+40%) and $5.49 (+80%)." in body
    assert "Opening-range breakout" in body and "Claude: grade A+, 62% chance to win" in body
    title, body, tags = R.sell_alert("AMZN261127P00235000", 2, 3.05, 2.10, -190.0, 610.0, "stop hit (-31%)", "1h 05m",
                                     1053.62, -291.0)
    assert title == "SELL AMZN $235 put (Nov 27) -31%" and tags == "x"
    assert body.startswith("Lost $190 (-31%) in 1h 05m.") and "Account: $1,053.62 (-$291.00 today)" in body
    assert R.sell_alert("X261127C00010000", 1, 1, 2, 100.0, 100.0, "tp")[2] == "white_check_mark"
    title, body = R.trim_alert("QQQ261127C00500000", 1, 2.00, 2.80, 1, 2.00)
    assert title == "SOLD HALF QQQ $500 call (Nov 27) +40%" and "locked in +$80.00" in body and "($2.00)" in body
    now = datetime(2026, 11, 25, 16, 0, tzinfo=timezone.utc)
    assert R.held_for((now - timedelta(minutes=35)).isoformat(), now) == "35m"
    assert R.held_for((now - timedelta(minutes=125)).isoformat(), now) == "2h 05m"
    assert R.held_for(None, now) == "" and R.held_for("bad", now) == ""
    assert R.trade_line({"symbol": "NVDA261127P00142000", "pnl": -101.0, "cost": 390.0,
                         "reason": "setup failed: underlying closed 142.6 back through 142.5"}).startswith(
        "NVDA 142P 11/27: -$101.00 (-26%), setup failed")


def test_buy_and_sell_alerts_use_the_contract_label(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    buys = [(t, m) for t, m in sent if t.startswith("BUY ")]
    assert buys and buys[0][0].isascii() and buys[0][1].startswith("Bought ")


# ---------- quiet strategy tests and small safety fixes (2026-11-25) ----------

def test_quick_ladder_for_setup_failed_and_expiry_exits():
    assert R.ladder_steps("stop") == 0 and R.ladder_steps("kill") == 0 and R.ladder_steps("manual") == 0
    assert R.ladder_steps("setup_stop") == 2 and R.ladder_steps("expiry") == 2
    assert R.ladder_steps("tp1") == 4 and R.ladder_steps("time") == 4
    assert not R.exit_is_urgent("setup_stop")
    assert len(R.sell_ladder("NVDA", 2.00, 2.20, 2)) <= 3


def test_trading_days_skip_holidays():
    assert R.add_trading_days(date(2026, 11, 25), 1) == date(2026, 11, 27)     # Thanksgiving skipped
    assert R.add_trading_days(date(2026, 11, 25), 2) == date(2026, 11, 30)
    assert R.add_trading_days(date(2026, 11, 25), 1, holidays=set()) == date(2026, 11, 26)


def test_rebuilt_counts_include_partly_filled_buys():
    orders = [{"client_order_id": "p1k-abc", "side": "buy", "status": "canceled", "qty": 1, "filled_at": "2026-11-25T15:00:00"},
              {"client_order_id": "p1k-def", "side": "buy", "status": "canceled", "qty": 0, "filled_at": ""},
              {"client_order_id": "p1k-ghi", "side": "buy", "status": "filled", "qty": 2, "filled_at": "2026-11-25T16:00:00"}]
    assert R.bot_buys_since(orders, "2026-11-25T00:00:00") == 2


def test_macro_day_shadow_filter():
    sig = R.Signal("SPY", "orb", "call", 600.0)
    df = bars([100, 101])
    assert R.shadow_filters(sig, at("10:00", date(2026, 12, 4)), df, [], None)["macro_day"] is True   # jobs report
    assert R.shadow_filters(sig, at("10:00", date(2026, 12, 10)), df, [], None)["macro_day"] is True  # CPI
    assert R.shadow_filters(sig, at("10:00", date(2026, 12, 7)), df, [], None)["macro_day"] is False


def test_runner_report_and_excursions_and_context():
    p = {"symbol": "X", "root": "X", "direction": "call", "entry": 2.0, "expiry": "2026-11-27", "level": 99.0}
    g = R.runner_ghost(p, 2.85, 2.80)
    assert g["stop"] == 2.0 and g["tp1_done"] and g["qty0"] == 1 and g["actual"] == pytest.approx(0.40)
    _, res = R.ghost_step(g, 3.70, at("10:30", date(2026, 11, 24)), 100.0, date(2026, 11, 25))
    assert res == pytest.approx(0.85)                                           # +80% target hit
    txt = R.runner_report([{"actual": 0.40, "result": 0.85}, {"actual": 0.42, "result": 0.0}])
    assert "sold at +41%" in txt and "+42%" in txt and "1 of 2 better" in txt
    trades = [{"pnl": 50, "mfe": 0.45, "mae": -0.10}, {"pnl": -60, "mfe": 0.25, "mae": -0.30},
              {"pnl": -60, "mfe": 0.05, "mae": -0.30}, {"pnl": 80, "mfe": 0.60, "mae": -0.20},
              {"pnl": -40, "mfe": 0.00, "mae": -0.25}]
    ex = R.excursion_report(trades)
    assert "winners dipped to -15%" in ex and "1 of 3 losers were up +20%" in ex
    sig = R.Signal("NVDA", "orb", "call", 100.0)
    ctx = R.trade_context(sig, at("09:55"), bars([102, 103]), [100.0] * 5 + [101.0], bars([500, 501]))
    assert ctx["time"] == "open" and ctx["with_spy"] is True and ctx["gap"] == pytest.approx(102 / 101 - 1, abs=1e-4)
    import json as _j
    rows = [{"pnl": 10 if i % 2 else -10, "qty": 1, "context": _j.dumps(ctx)} for i in range(10)]
    rep = R.context_report(rows)
    assert rep[0].startswith("time of day: open 10 trades, win 50%")
    assert R.context_report(rows[:9]) == []


def test_one_contract_winner_is_followed_on_paper(world, monkeypatch):
    fc, clock, feed, log, sent = world
    monkeypatch.setattr(R, "contracts_for", lambda budget, ask: 1)
    r = runner.Runner(fc)
    r.tick()
    assert log["buys"] == [("NVDA261120C00190000", 1)]
    clock["now"] = at("10:20")
    feed["bars"]["NVDA"] = bars([100, 100.3, 100.1, 100.2, 101.5, 102, 102.5, 103, 103.2])
    feed["quote"] = (2.94, 2.98)
    r.tick()
    assert _pos() is None
    t = store.closed_trades()[0]
    assert t["kind"] == "tp1" and t["mfe"] == pytest.approx(2.96 / 2.04 - 1, abs=1e-3) and t["mae"] <= 0
    assert t["context"] and "time" in json.loads(t["context"])
    assert (store.get("runners") or [{}])[0].get("actual") == pytest.approx(2.94 / 2.04 - 1, abs=1e-3)
    clock["now"] = at("10:40")
    feed["quote"] = (3.78, 3.82)                                       # +86%: the paper runner hits +80%
    r._ghost_t = 0
    r.tick()
    res = store.get("runner_results")
    assert res and res[0]["result"] > res[0]["actual"] and not store.get("runners")


def test_failed_phone_command_is_retried_and_garbage_is_skipped(world, monkeypatch):
    fc, clock, feed, log, sent = world
    import io, time as _t
    monkeypatch.setattr(C, "CONTROL_TOPIC", "t")
    monkeypatch.setattr(S, "CONTROL_PIN", "")
    body = "not json\n" + json.dumps({"event": "message", "id": "c", "time": _t.time(), "message": "pause 1k"})
    monkeypatch.setattr(runner.urllib.request, "urlopen", lambda url, timeout=10: io.BytesIO(body.encode()))
    r = runner.Runner(fc)
    calls = []
    real = r.handle

    def flaky(cmd, text=""):
        calls.append(cmd)
        if len(calls) == 1:
            raise RuntimeError("Alpaca hiccup")
        real(cmd, text)
    r.handle = flaky
    r.commands()
    assert store.get("cmd_since") != "c" and not store.state().get("paused")
    r.last_cmd = 0
    r.commands()
    assert store.state().get("paused") and store.get("cmd_since") == "c"


def test_time_exit_still_happens_without_a_quote(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    assert _pos()
    clock["now"] = at("15:50")
    feed["quote"] = (0.0, 0.0)
    r.tick()
    assert log["sells"] and _pos() is None


def test_funnel_report_counts_where_setups_drop_out():
    ev = [{"ts": "2026-11-27T15:00:00", "kind": "setup", "text": "MSFT pullback put"},
          {"ts": "2026-11-27T15:00:01", "kind": "skip:contract",
           "text": "MSFT pullback put: no contract passed ({'expires': 20, 'open': 58, 'volume': 19})"},
          {"ts": "2026-11-27T16:00:00", "kind": "setup", "text": "SPY orb call"},
          {"ts": "2026-11-27T16:00:01", "kind": "skip:claude", "text": "SPY orb call: Claude B: choppy"},
          {"ts": "2026-11-30T15:00:00", "kind": "setup", "text": "NVDA orb call"},
          {"ts": "2026-11-30T15:00:05", "kind": "BUY", "text": "..."}]
    rep = R.funnel_report(ev)
    assert rep[0] == "2026-11-27: 2 setups, 0 trades (skipped: claude 1, contract 1)"
    assert rep[1] == "2026-11-30: 1 setups, 1 trades"
    assert "open 58, expires 20, volume 19" in rep[3] and rep[4] == "Claude rejections by grade: B 1"
    assert R.funnel_report([]) == []


def test_pick_contract_reports_the_nearest_miss():
    far = contract(symbol="A", delta=0.2, oi=10, volume=5)
    near = contract(symbol="B", oi=10)
    pick, reasons = R.pick_contract([far, near], "NVDA", DAY, None, 500)
    assert pick is None and reasons["_closest"] == "open interest 10" and "_closest_n" not in reasons
    ev = [{"ts": "2026-11-30T15:00:00", "kind": "skip:contract", "text": f"NVDA orb call: no contract passed ({reasons})"}]
    assert "Nearest contract was blocked only by: open 1" in R.funnel_report(ev)


def test_trades_record_whether_the_old_contract_rules_would_have_passed(world):
    fc, clock, feed, log, sent = world
    runner.Runner(fc).tick()
    t = _pos()
    assert t
    import sqlite3
    con = sqlite3.connect(S.DB_PATH)
    sh = json.loads(con.execute("select shadow from trades").fetchone()[0])
    assert "old_contract_rules" in sh


def test_overnight_hold_paper_test():
    p = {"symbol": "X", "root": "X", "direction": "call", "entry": 2.0, "stop": 1.40, "qty": 2, "tp1_done": False,
         "high": 2.3, "expiry": "2026-12-04", "level": 99.0}
    g = R.hold_ghost(p, 2.20, date(2026, 11, 30))
    assert g["actual"] == pytest.approx(0.10) and g["hold_until"] == "2026-12-03" and g["level"] is None
    g2, res = R.hold_step(g, 2.6, at("15:50", date(2026, 11, 30)), date(2026, 12, 1))
    assert res is None and g2["checkpoints"] == []                         # same day as the real sale: ignored
    g, res = R.hold_step(g, 2.4, at("10:00", date(2026, 12, 1)), date(2026, 12, 2))
    assert res is None
    g, res = R.hold_step(g, 2.5, at("15:50", date(2026, 12, 1)), date(2026, 12, 2))
    assert res is None and g["checkpoints"] == [{"day": "2026-12-01", "result": 0.25}]   # 1 more day: +25%
    g, res = R.hold_step(g, 1.3, at("09:35", date(2026, 12, 2)), date(2026, 12, 3))   # gap down through the stop
    assert res == pytest.approx(-0.35)
    g = R.hold_ghost(p, 2.20, date(2026, 11, 30))
    g, _ = R.hold_step(g, 2.3, at("15:50", date(2026, 12, 1)), date(2026, 12, 2))
    g, res = R.hold_step(g, 2.4, at("15:50", date(2026, 12, 3)), date(2026, 12, 4))
    assert res == pytest.approx(0.20)                                      # last test day: closed at 3:45
    txt = R.hold_report([{"actual": 0.10, "day1": 0.25, "result": -0.35}, {"actual": -0.05, "day1": 0.0, "result": 0.20}])
    assert "sold at 3:45 +2%" in txt and "1 more day +12%" in txt and "Best so far: holding 1 more day" in txt


def test_time_stop_exit_starts_the_hold_test(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    clock["now"] = at("15:50")
    r.tick()
    assert _pos() is None and store.closed_trades()[0]["kind"] == "time"
    holds = store.get("holds")
    assert holds and holds[0]["qty"] == 2 and holds[0]["hold_until"] > holds[0]["start_day"]


# ---------- 2026-12-01 upgrades: setup scoreboard, Claude's notes, best setup first, later expiry, ----------
# ---------- pricey-option test, phone dashboard ----------

def test_setup_scoreboard_scores_the_stock_move_the_setups_way():
    df = bars([100, 100, 100, 100], start="10:00")
    call = R.Signal("NVDA", "orb", "call", 99.0, "x")
    rec = R.setup_record(call, df, at("10:16"))
    assert rec["px"] == 100 and rec["fate"] is None and rec["time"] == "open"
    later = bars([100, 100, 100, 100, 101, 102, 101, 103, 104, 104, 104, 104, 102, 102, 102, 102], start="10:00")
    rec, done = R.setup_update(rec, later)
    assert not done and rec["m30"] == pytest.approx(0.04) and rec["m60"] == pytest.approx(0.02)   # 10:45 and 11:15 bars
    assert rec["best"] == pytest.approx(0.042) and rec["close"] is None
    rec, done = R.setup_update(rec, later, final=True)
    assert done and rec["close"] == pytest.approx(0.02)
    # a put gains when the stock falls
    put = R.setup_record(R.Signal("NVDA", "pullback", "put", 101.0, "x"), df, at("10:16"))
    put, _ = R.setup_update(put, bars([100, 100, 100, 100, 99, 98, 98, 98, 98, 98, 98, 98, 97, 97, 97, 97], start="10:00"))
    assert put["m30"] == pytest.approx(0.02) and put["m60"] == pytest.approx(0.03)
    # a setup from an earlier day is closed as it stands
    put, done = R.setup_update(put, None, final=True)
    assert done and put["close"] == pytest.approx(0.03)


def test_scoreboard_report_and_stats():
    rows = []
    for i in range(12):
        rows.append({"sym": "NVDA" if i % 2 else "AMD", "setup": "orb" if i < 6 else "pullback+orb", "dir": "call",
                     "time": "open", "fate": "traded" if i == 0 else "no good contract",
                     "m60": 0.01 if i < 6 else -0.005, "close": 0.0})
    lines = R.scoreboard_report(rows)
    assert lines[0].startswith("All: 12 setups, 1 hr +0.25% avg, right 50%")
    assert any("orb: 6 setups, 1 hr +1.00% avg, right 100%" in x for x in lines)
    assert any("pullback (2 setups agreed): 6 setups" in x for x in lines)
    assert any(x.startswith("By what happened:") and "traded: 1 setups" in x for x in lines)
    assert R.scoreboard_report(rows[:3]) == []
    st = R.scoreboard_stats(rows, "orb", "call")
    assert st == {"n": 6, "avg_1h_move": 0.01, "right_1h": 1.0}
    assert R.scoreboard_stats(rows, symbol="TSLA") is None


def test_best_setup_is_tried_first():
    pb = R.Signal("AAPL", "pullback", "call", 1, "x")
    orb = R.Signal("MSFT", "orb", "call", 1, "x")
    news = R.Signal("TSLA", "news", "put", 1, "x")
    both = R.Signal("NVDA", "pullback", "call", 1, "x", {"also": ["orb"]})
    busy = R.Signal("AMD", "pullback", "call", 1, "x")
    order = R.rank_signals([pb, orb, news, both, busy], [], {"AMD": 3.0, "AAPL": 1.0})
    assert [s.symbol for s in order] == ["NVDA", "TSLA", "MSFT", "AMD", "AAPL"]
    # the morning plan's bias goes first among single setups; a setup against it goes last
    order = R.rank_signals([orb, pb, news], [{"symbol": "AAPL", "direction": "call", "why": ""},
                                             {"symbol": "TSLA", "direction": "call", "why": ""}])
    assert [s.symbol for s in order] == ["AAPL", "MSFT", "TSLA"]
    assert R.rel_volume(bars([1, 1, 1, 1], vols=[100, 100, 100, 300])) == 3.0 and R.rel_volume(None) is None


def test_single_stocks_may_use_next_weeks_options_etfs_may_not():
    t = DAY   # Wednesday 11/18
    nxt = contract(expiry=date(2026, 11, 27))   # 9 days out
    assert R.contract_problems(nxt, "NVDA", t, None) == []
    assert "days" in R.contract_problems({**nxt, "symbol": "SPY261127C00600000"}, "SPY", t, None)[0]
    assert "days" in R.contract_problems(contract(expiry=date(2026, 12, 4)), "NVDA", t, None)[0]   # 16 days
    # the nearest passing expiry still wins
    this_week = contract(expiry=date(2026, 11, 20), symbol="NVDA261120C00190000")
    pick, _ = R.pick_contract([nxt, this_week], "NVDA", t, None, 10_000)
    assert pick["expiry"] == date(2026, 11, 20)
    pick, _ = R.pick_contract([nxt, {**this_week, "bid": 1.5}], "NVDA", t, None, 10_000)
    assert pick["expiry"] == date(2026, 11, 27)


def test_option_price_vs_real_moves():
    import math
    closes = [100 * math.exp(0.01 * (1 if i % 2 else -1)) ** 1 for i in range(25)]
    closes = [100.0]
    for i in range(24):
        closes.append(closes[-1] * (1.01 if i % 2 else 0.99))
    rv = R.realized_vol(closes)
    assert 0.15 < rv < 0.17                       # about 1% a day = about 16% a year
    assert R.iv_ratio(0.40, rv) > S.PRICEY_IV_RATIO and R.iv_ratio(None, rv) is None
    assert R.realized_vol([100, 101]) is None


def test_every_setup_lands_on_the_scoreboard_with_what_happened(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    assert log["buys"]
    recs = store.get("board_open")
    assert [(x["sym"], x["fate"]) for x in recs] == [("SPY", "no good contract"), ("NVDA", "traded")]
    # after the close every open setup is scored with what is known
    feed["bars"]["NVDA"] = bars([100, 100.3, 100.1, 100.2, 101.5, 101.4], vols=[1000, 900, 800, 700, 3000, 900])
    r.bars = feed["bars"]
    r.track_setups(final=True)
    done = store.get("board_results")
    assert len(done) == 2 and done[1]["fate"] == "traded" and done[1]["close"] == pytest.approx(-0.1 / 101.5, abs=1e-4)
    assert store.get("board_open") == []


def test_skipped_setup_records_why(world, monkeypatch):
    fc, clock, feed, log, sent = world
    monkeypatch.setattr(brain, "review", lambda payload: {"take": False, "grade": "B", "reason": "chop", "win_prob": 0.3})
    runner.Runner(fc).tick()
    assert not log["buys"]
    assert {x["sym"]: x["fate"] for x in store.get("board_open")}["NVDA"] == "Claude said no"


def test_claude_sees_the_new_facts_and_its_own_lessons(world, monkeypatch):
    fc, clock, feed, log, sent = world
    store.put("lessons", [{"day": "2026-11-17", "summary": "s", "lessons": ["puts lagged"], "watch_tomorrow": "w"}])
    seen = {}

    def review(payload):
        seen.update(payload)
        return {"take": True, "grade": "A", "reason": "ok", "win_prob": 0.55}
    monkeypatch.setattr(brain, "review", review)
    runner.Runner(fc).tick()
    for k in ("rel_volume_last_bar", "option_iv", "realized_vol_20d", "iv_vs_realized", "days_to_expiry",
              "setup_scoreboard", "my_trades_with_this_setup"):
        assert k in seen
    assert seen["recent_lessons"] == [{"day": "2026-11-17", "lessons": ["puts lagged"], "watch_tomorrow": "w"}]
    assert seen["rel_volume_last_bar"] == pytest.approx(3000 / 850, abs=0.01)


def test_after_close_claude_writes_lessons_once(world, monkeypatch):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()                                      # one trade, one setup on the scoreboard
    calls = []

    def lessons(payload):
        calls.append(payload)
        return {"summary": "one breakout", "lessons": ["a", "b", "c"], "watch_tomorrow": "NVDA follow-through"}
    monkeypatch.setattr(brain, "lessons", lessons)
    fc.is_open = False
    clock["now"] = at("16:16")
    r.tick()
    r.tick()
    assert len(calls) == 1 and {x["sym"]: x["fate"] for x in calls[0]["setups"]}["NVDA"] == "traded"
    assert store.get("lessons")[-1]["lessons"] == ["a", "b", "c"]
    wrap = [m for t, m in sent if t.startswith("Today")]
    assert len(wrap) == 1 and "Claude's take: one breakout" in wrap[0] and "- a" in wrap[0]
    assert not any(t in ("Claude's notes", "Setups today", "Daily summary") for t, _ in sent)   # one message now
    assert r.recent_lessons()[-1]["watch_tomorrow"] == "NVDA follow-through"


def test_dashboard_is_encrypted_and_opens_only_with_the_password(tmp_path):
    from portfolio1k import dashboard
    blob = dashboard.encrypt(b'{"hello": "world"}' * 50, "hunter2")
    assert dashboard.decrypt(blob, "hunter2") == b'{"hello": "world"}' * 50
    with pytest.raises(ValueError):
        dashboard.decrypt(blob, "wrong")
    store.open_trade(opened="2026-11-20T15:00:00+00:00", symbol="NVDA261127P00142000", underlying="NVDA", setup="orb",
                     direction="put", tier="standard", qty=1, entry=3.9, cost=390, equity_before=1000.0,
                     claude=json.dumps({"grade": "A"}))
    with store.db() as con:
        con.execute("update trades set closed='2026-11-20T16:00:00+00:00', exit=2.89, pnl=-101, reason='setup failed'")
    path = dashboard.build(str(tmp_path / "site"), "hunter2", {"equity": 899.0, "cash": 899.0})
    html = open(path).read()
    blob_txt = html.split("const BLOB = ")[1].split(";\n")[0]
    plain = html.replace(blob_txt, "")                          # base64 can contain "NVDA" by chance; check the rest
    assert "NVDA" not in plain and "899" not in plain          # nothing readable without the password
    page = json.loads(blob_txt)
    data = json.loads(dashboard.decrypt(page, "hunter2"))
    assert data["kpi"]["trades"] == 1 and data["trades"][0]["contract"] == "NVDA 142P 11/27"
    assert data["curve"][-1]["eq"] == 899.0 and data["account"]["equity"] == 899.0
    assert [g["name"] for g in data["golive"]] == ["Trades", "Profit factor", "Worst drop", "Better than luck"]
    assert {r["name"] for r in data["shadow"]} == set(R.SHADOW_FILTERS)
    assert "__BLOB__" not in html and "Unlock" in html
    site = tmp_path / "site"                                    # home-screen app files ride along
    assert (site / "icon-180.png").exists() and json.loads((site / "manifest.webmanifest").read_text())["display"] == "standalone"
    assert 'rel="manifest"' in html and 'apple-touch-icon' in html and 'data-cmd="loose"' in html and 'id="chainForm"' in html and 'id="menuBtn"' in html


def test_dashboard_tables():
    rows = [{"sym": "NVDA", "setup": "orb+pullback", "dir": "call", "time": "open", "fate": "traded", "m60": 0.01, "close": 0.02},
            {"sym": "AMD", "setup": "orb", "dir": "put", "time": "open", "fate": "Claude said no", "m60": -0.01, "close": None}]
    g = R.scoreboard_groups(rows)
    assert g["All"][0]["n"] == 2 and g["All"][0]["avg_1h"] == 0.0 and g["All"][0]["right_1h"] == 0.5
    assert {r["name"] for r in g["Setup"]} == {"orb + another", "orb"}
    ev = [{"ts": "2026-11-30T15:00:00", "kind": "setup", "text": ""}, {"ts": "2026-11-30T15:00:01", "kind": "skip:contract", "text": ""},
          {"ts": "2026-12-01T15:00:00", "kind": "setup", "text": ""}, {"ts": "2026-12-01T15:00:01", "kind": "BUY", "text": ""}]
    assert R.funnel_days(ev) == [{"day": "2026-12-01", "setups": 1, "trades": 1, "skips": {}},
                                 {"day": "2026-11-30", "setups": 1, "trades": 0, "skips": {"contract": 1}}]

# ---------- "less picky today" and "trade this option" (2026-12-01) ----------

def test_parse_buy_reads_contracts_and_ignores_the_pin():
    d = date(2026, 12, 1)
    assert R.parse_buy("buy NVDA 142P 12/5 1k 4821", d, "4821") == ("NVDA261205P00142000", None, None)
    assert R.parse_buy("buy nvda 142.5 put 12/5 qty 2", d) == ("NVDA261205P00142500", 2, None)
    assert R.parse_buy("buy SPY261204C00734000 qty 1 1k 9", d) == ("SPY261204C00734000", 1, None)
    assert R.parse_buy("buy aapl 230 call 2027-01-15", d)[0] == "AAPL270115C00230000"
    assert R.parse_buy("buy QQQ 520C 1/9", d)[0] == "QQQ270109C00520000"        # January means next year
    assert R.parse_buy("buy NVDA 142 12/5", d)[2]                                # call or put missing
    assert R.parse_buy("buy NVDA", d)[2]
    assert R.parse_buy("buy NVDA 142P 13/45", d)[2].startswith("can't read the date")


def test_loose_contract_filters():
    t = DAY
    meh = contract(delta=0.33, bid=2.00, ask=2.16, oi=300, volume=150)   # 8% spread, thin, low delta
    assert R.contract_problems(meh, "NVDA", t, None)
    assert R.contract_problems(meh, "NVDA", t, None, loose=True) == []
    assert R.contract_problems(contract(delta=0.25), "NVDA", t, None, loose=True)           # still too far out
    assert R.contract_problems(contract(bid=2.0, ask=2.4), "NVDA", t, None, loose=True)     # 18% spread: no
    assert R.loose_on({"loose_day": t.isoformat()}, t) and not R.loose_on({"loose_day": "2020-01-01"}, t)


def test_manual_block_hours_and_limits(monkeypatch):
    monkeypatch.setattr(S, "DAILY_LOSS", 0.20); monkeypatch.setattr(S, "WEEKLY_LOSS", 0.30)
    monkeypatch.setattr(S, "MAX_TRADES_DAY", 2); monkeypatch.setattr(S, "MAX_TRADES_WEEK", 8)
    monkeypatch.setattr(S, "STREAK_PAUSE_DAYS", 2)          # the limits as they were (now off by default)
    monkeypatch.setattr(S, "KILL_PCT", 0.50); monkeypatch.setattr(S, "MAX_OPEN", 1)
    st = {}
    assert R.manual_block(st, at("09:31"), 1000, 1000, False, set())
    assert R.manual_block(st, at("09:40"), 1000, 1000, False, set()) is None        # before the bot's 09:45
    assert R.manual_block(st, at("15:00"), 1000, 1000, False, set()) is None        # after the bot's 14:30
    assert R.manual_block(st, at("15:20"), 1000, 1000, False, set())
    from datetime import time as dtime
    assert R.manual_block(st, at("12:20"), 1000, 1000, False, set(), dtime(13, 0))   # half day: until 12:15
    assert R.manual_block(st, at("11:00"), 1000, 1000, True, set()) == "one position at a time"
    assert R.manual_block(st, at("11:00"), 400, 1000, False, set()).startswith("KILL")
    assert R.manual_block({"paused": True}, at("11:00"), 1000, 1000, False, set())
    day = {"day": DAY.isoformat(), "day_start_equity": 1000}
    assert "today" in R.manual_block(day, at("15:00"), 790, 1000, False, set())    # daily loss still counts late


def test_manual_problems():
    info = {"expiry": date(2026, 11, 27)}
    assert R.manual_problems(info, 2.0, 2.1, DAY, date(2026, 11, 19), 500) == []
    assert R.manual_problems(info, 2.0, 2.8, DAY, None, 500)                  # 33% spread
    assert R.manual_problems(info, 0, 2.1, DAY, None, 500)                    # no bid
    assert R.manual_problems(info, 6.0, 6.2, DAY, None, 500)                  # $620 > $500 budget
    assert R.manual_problems({"expiry": date(2026, 11, 19)}, 2.0, 2.1, DAY, date(2026, 11, 19), 500)
    assert R.manual_problems({"expiry": date(2027, 6, 18)}, 2.0, 2.1, DAY, None, 500)


def test_your_pick_buys_with_the_normal_stop_and_exits(world, monkeypatch):
    fc, clock, feed, log, sent = world
    monkeypatch.setattr(brain, "review", lambda payload: {"take": False, "grade": "B", "reason": "meh"})
    r = runner.Runner(fc)
    r.tick()
    assert log["buys"] == []                                          # the bot itself passed
    r.handle("buy", "buy AMD 150C 11/20 qty 1 1k")
    assert log["buys"] == [("AMD261120C00150000", 1)]
    p = _pos()
    assert p["setup"] == "manual" and p["root"] == "AMD" and p["stop"] == round(2.04 * 0.7, 2) and p["level"] is None
    assert "AMD" in store.get("manual_roots") and store.state()["trades_day"] == 1
    assert any(t.startswith("BUY AMD") for t, _ in sent)
    assert any("You picked it" in b for _, b in sent)
    r.handle("buy", "buy AMD 150C 11/20 1k")                         # the same contract twice is refused
    assert len(log["buys"]) == 1 and any("already hold" in b for _, b in sent)
    # the same take-profit rule as the bot's own trades
    clock["now"] = at("10:20")
    feed["bars"]["AMD"] = bars([150] * 9)
    feed["quote"] = (2.94, 2.98)
    fc.positions["AMD261120C00150000"] = 1
    r.tick()
    assert ("AMD261120C00150000", 1) in log["sells"]


def test_your_pick_refused_outside_hours(world):
    fc, clock, feed, log, sent = world
    clock["now"] = at("15:30")
    r = runner.Runner(fc)
    r.handle("buy", "buy NVDA 190C 11/20 1k")
    assert log["buys"] == [] and any("not bought" in t.lower() for t, _ in sent)


def test_less_picky_day_takes_a_b_and_ignores_spy(world, monkeypatch):
    fc, clock, feed, log, sent = world
    monkeypatch.setattr(brain, "review", lambda payload: {"take": False, "grade": "B", "reason": "ok-ish"})
    feed["bars"]["SPY"] = bars([500, 499.5, 499.4, 499.0, 498.2])     # SPY falling while NVDA breaks out
    r = runner.Runner(fc)
    r.handle("loose")
    assert R.loose_on(store.state(), clock["now"].date())
    r.tick()
    assert log["buys"] and _pos()["setup"].startswith("orb")
    assert any("less picky" in b for _, b in sent)
    r.handle("strict")
    assert not R.loose_on(store.state(), clock["now"].date())


def test_normal_day_skips_the_same_b(world, monkeypatch):
    fc, clock, feed, log, sent = world
    monkeypatch.setattr(brain, "review", lambda payload: {"take": False, "grade": "B", "reason": "ok-ish"})
    runner.Runner(fc).tick()
    assert log["buys"] == []


# ---------- live option chain for the dashboard's Trade screen (2026-12-01) ----------

def test_parse_chain_request():
    d = date(2026, 12, 1)
    assert R.parse_chain_request("chain nvda", d) == {"sym": "NVDA", "expiry": None, "rid": ""}
    assert R.parse_chain_request("chain SPY 2026-12-12 #k3x9", d) == {"sym": "SPY", "expiry": date(2026, 12, 12), "rid": "k3x9"}
    assert R.parse_chain_request("chain", d) is None and R.parse_chain_request("buy NVDA", d) is None
    assert R.parse_chain_request("chain ../x", d) is None


def _chain_rows(spot=140.0, step=1.0, n=120):
    rows = []
    for i in range(n):
        k = spot - n / 2 * step + i * step
        for side in "CP":
            d = max(0.02, min(0.98, 0.5 - (k - spot) / 40)) * (1 if side == "C" else -1) if side == "C" else \
                -max(0.02, min(0.98, 0.5 + (k - spot) / 40))
            rows.append({"strike": k, "side": side, "bid": 2.0, "ask": 2.06, "delta": d, "iv": 0.45, "oi": 3000})
    return rows


def test_chain_payload_fits_one_message_and_centers_on_the_price():
    exp = date(2026, 11, 20)
    body = R.chain_payload("NVDA", 140.2, [exp, date(2026, 11, 27)], exp, _chain_rows(), "ab", DAY, date(2026, 11, 19))
    size = len(json.dumps(body, separators=(",", ":")))
    assert size <= 3900 and len(body["calls"]) == len(body["puts"]) >= 12
    strikes = [r[0] for r in body["calls"]]
    assert min(strikes) < 140.2 < max(strikes) and strikes == sorted(strikes)
    atm = min(body["calls"], key=lambda r: abs(r[0] - 140.2))
    assert atm[6] == 1                                        # near the money, tight, busy: passes the bot's filters
    far = body["calls"][0]
    assert far[6] in (0, 2)                                   # deep in the money: delta outside 0.40-0.55
    assert body["rid"] == "ab" and body["expiries"] == ["2026-11-20", "2026-11-27"]


def test_answer_chain_publishes_to_the_chain_topic(world, monkeypatch):
    fc, clock, feed, log, sent = world
    import time as _t
    monkeypatch.setattr(C, "CONTROL_TOPIC", "ctl")
    exp = date(2026, 11, 20)
    monkeypatch.setattr(data, "chain_view", lambda client, sym, e, today: (140.0, [exp], exp, _chain_rows()))
    posted = []
    monkeypatch.setattr(runner.urllib.request, "urlopen", lambda req, timeout=10: posted.append(req))
    r = runner.Runner(fc)
    body = r.answer_chain("chain NVDA #q1", _t.time())
    assert posted[0].full_url == "https://ntfy.sh/ctl-chain" and json.loads(posted[0].data)["rid"] == "q1"
    assert body["sym"] == "NVDA" and body["calls"]
    assert r.answer_chain("chain NVDA #old", _t.time() - 300) is None          # stale request: skipped
    assert log["buys"] == []                                                       # looking never trades


def test_no_trade_caps_or_loss_pauses_by_default():
    """2026-12-01, David: unlimited trades, no daily/weekly loss pause, no losing-streak pause, no kill floor and
    no limit on open trades. Hours, pause and the 'kill 1k' command still apply."""
    now = at("10:30")
    st = {"day": DAY.isoformat(), "day_start_equity": 1000, "week": R.iso_week(DAY), "week_start_equity": 1000,
          "trades_day": 25, "trades_week": 90}
    assert R.entry_block(st, now, 600, 1000, False, set()) is None             # down 40% today, 25 trades: still on
    assert R.entry_block(st, now, 300, 1000, 0, set()) is None                 # no kill floor
    assert R.entry_block(st, now, 900, 1000, 5, set()) is None                 # five trades open: still on
    assert R.entry_block({**st, "killed": True}, now, 900, 1000, 0, set()).startswith("killed")
    assert R.entry_block({**st, "paused": True}, now, 900, 1000, 0, set()) == "paused from phone"
    streak = {}
    for _ in range(5):
        streak = R.after_close(streak, "loss", DAY)
    assert not streak.get("pause_until") and R.entry_block({**st, **streak}, now, 900, 1000, False, set()) is None


def test_reconcile_many_and_busy_roots():
    a, b = {"symbol": "NVDA261120C00190000", "qty": 2, "root": "NVDA"}, {"symbol": "AMD261120P00150000", "qty": 1, "root": "AMD"}
    held = {"NVDA261120C00190000": 2, "AMD261120P00150000": 3, "QQQ261120P00500000": 1}
    assert R.reconcile_many([a, b], held) == [("ok", a["symbol"]), ("resize", b["symbol"]), ("adopt", "QQQ261120P00500000")]
    assert R.reconcile_many([a], {}) == [("gone", a["symbol"])]
    assert R.reconcile_many([], {}) == []
    assert R.busy_roots([a, b]) == {"NVDA", "AMD"}


def test_old_single_position_memory_is_read_and_moved(isolated):
    store.put("position", {"trade_id": 1, "symbol": "NVDA261120C00190000", "root": "NVDA"})
    assert [p["trade_id"] for p in store.positions()] == [1]
    store.save_positions(store.positions() + [{"trade_id": 2, "symbol": "AMD261120C00150000", "root": "AMD"}])
    assert [p["trade_id"] for p in store.positions()] == [1, 2] and store.get("position") is None


def test_several_trades_open_at_once(world):
    """2026-12-01, David: no one-trade-at-a-time rule. Each trade gets 50% of the account, capped by the cash
    left, with its own stop; one trade per stock; every open trade is managed; kill sells them all."""
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    assert log["buys"] == [("NVDA261120C00190000", 2)]
    # the NVDA setup comes round again while the NVDA trade is open: skipped, not doubled
    r.st["seen"] = []
    r.tick()
    assert len(log["buys"]) == 1 and any(e["kind"] == "skip:held" for e in store.events())
    # your own pick on another stock opens beside it, with the normal size
    fc.cash = 590.0                                                   # Alpaca's cash after the first buy
    r.handle("buy", "buy AMD 150C 11/20 1k")
    assert log["buys"][-1] == ("AMD261120C00150000", 2)               # min(50% of $1,000, $590) / $204 = 2
    assert sorted(p["root"] for p in store.positions()) == ["AMD", "NVDA"]
    assert {s for s, _, _ in log["stops"]} == {"NVDA261120C00190000", "AMD261120C00150000"}
    # with only $150 cash left, a third trade cannot be sized
    fc.cash = 150.0
    r.handle("buy", "buy AMD 145C 11/20 1k")
    assert len(log["buys"]) == 2 and any("budget" in b for _, b in sent)
    # both are managed: the 15:45 time stop sells both
    feed["bars"]["AMD"] = bars([150] * 9)
    clock["now"] = at("15:50")
    r.tick()
    assert {s for s, _ in log["sells"]} == {"NVDA261120C00190000", "AMD261120C00150000"}
    assert store.positions() == [] and len(store.closed_trades()) == 2


def test_kill_command_sells_every_open_trade(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    r.handle("buy", "buy AMD 150C 11/20 1k")
    assert len(store.positions()) == 2
    r.handle("kill")
    assert store.positions() == [] and store.state()["killed"]
    assert {s for s, _ in log["sells"]} >= {"NVDA261120C00190000", "AMD261120C00150000"}


# ---------- upgrades borrowed from other bots: SPY yardstick, pricey filter, bull vs bear, error brake ----------

def _pricey_trades(pricey: list, rest: list) -> list:
    """Closed trades costing $100 each; pricey/rest are P&L in dollars."""
    return ([{"pnl": p, "qty": 1, "cost": 100, "shadow": json.dumps({"pricey_option": True})} for p in pricey]
            + [{"pnl": p, "qty": 1, "cost": 100, "shadow": json.dumps({"pricey_option": False})} for p in rest])


def test_pricey_filter_waits_for_data_then_switches_on_only_if_pricey_options_did_worse():
    few = R.pricey_gate(_pricey_trades([-20] * 4, [10] * 10))
    assert not few["on"] and "waiting for data" in few["why"]                   # 14 trades, 4 pricey: too few
    worse = R.pricey_gate(_pricey_trades([-20] * 6, [10] * 14))
    assert worse["on"] and worse["pricey_avg"] == pytest.approx(-0.2) and worse["rest_avg"] == pytest.approx(0.1)
    better = R.pricey_gate(_pricey_trades([30] * 6, [10] * 14))
    assert not better["on"] and "not worse" in better["why"]
    assert R.pricey_gate([], mode="on")["on"] and not R.pricey_gate(_pricey_trades([-20] * 6, [10] * 14), mode="off")["on"]
    # costs count: a small paper win that turns into a loss after costs is a loss
    assert R.pricey_gate(_pricey_trades([2] * 6, [10] * 14), cost_per_contract=6)["on"]
    # trades without the test logged (no implied volatility) are ignored
    assert R.pricey_gate([{"pnl": -50, "qty": 1, "cost": 100, "shadow": "{}"}] * 30)["n"] == 0


def test_pricey_option_is_skipped_before_claude_once_the_filter_is_on(world, monkeypatch):
    fc, clock, feed, log, sent = world
    asked = []
    monkeypatch.setattr(brain, "review", lambda payload: asked.append(1) or {"take": True, "grade": "A", "reason": "ok"})
    monkeypatch.setattr(data, "candidates", lambda client, u, d, spot, today:
                        [{**contract(expiry=date(2026, 11, 20)), "iv": 0.80}] if u == "NVDA" else [])
    closes = [100.0]
    for i in range(24):
        closes.append(closes[-1] * (1.01 if i % 2 else 0.99))                   # ~16% a year: 0.80 is 5x that
    monkeypatch.setattr(data, "daily_closes", lambda syms: {"NVDA": closes})
    monkeypatch.setattr(S, "PRICEY_FILTER", "on")
    r = runner.Runner(fc)
    r.tick()
    assert log["buys"] == [] and asked == []
    assert any(e["kind"] == "skip:pricey" for e in store.all_events())
    assert "priced for a much bigger move" in R.near_miss(store.all_events())


def test_auto_pricey_filter_tells_you_when_it_switches_on(world, monkeypatch):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    assert r.pricey_filter_on() is False and not any("Pricey" in t for t, _ in sent)
    monkeypatch.setattr(store, "closed_trades", lambda: _pricey_trades([-20] * 6, [10] * 14))
    assert r.pricey_filter_on() is True
    assert [t for t, _ in sent].count("Pricey filter on") == 1
    r.pricey_filter_on()
    assert [t for t, _ in sent].count("Pricey filter on") == 1                  # said once, not every time
    assert "ON, skipping them" in runner.shadow_lines(_pricey_trades([-20] * 6, [10] * 14))


def test_spy_yardstick_compares_with_holding_spy_and_measures_the_market_link():
    days = pd.bdate_range("2026-11-02", periods=25)
    spy, px = {}, 500.0
    for i, d in enumerate(days):
        px *= 1 if i == 0 else (1.01 if i % 2 else 0.995)                     # SPY: up 1%, down 0.5%, ...
        spy[d.date().isoformat()] = px
    # one trade a day from day 1, each making $2 per 1% SPY moved that day: results that just follow SPY
    trades = []
    for i, d in enumerate(days[1:], start=1):
        k = d.date().isoformat()
        prev = spy[days[i - 1].date().isoformat()]
        trades.append({"opened": k + "T15:00:00", "closed": k + "T16:00:00", "qty": 1, "equity_before": 1000,
                       "pnl": 1000 * (spy[k] / prev - 1) * 2 + (i % 3) * 0.01})
    y = R.spy_yardstick(trades, spy)
    assert y["start"] == "2026-11-02" and y["days"] == 24
    assert y["spy"] == pytest.approx(px / 500 - 1)
    assert y["ours"] == pytest.approx(sum(t["pnl"] for t in trades) / 1000)
    assert y["beta"] == pytest.approx(2, abs=0.2) and y["corr"] > 0.9
    line = R.yardstick_line(y)
    assert "holding SPY made" in line and "ahead" in line and "mostly follows SPY" in line and "noise" not in line
    # after costs, and too few days for a market link
    short = R.spy_yardstick(trades[:3], dict(list(spy.items())[:4]), cost_per_contract=6)   # 3 market days
    assert short["ours"] == pytest.approx((sum(t["pnl"] for t in trades[:3]) - 18) / 1000)
    assert "needs 10+ market days" in R.yardstick_line(short) and "noise" in R.yardstick_line(short)
    assert R.spy_yardstick([], spy) is None and R.spy_yardstick(trades, {}) is None and R.yardstick_line(None) == ""


def test_status_shows_the_spy_yardstick_from_saved_closes(world):
    fc, clock, feed, log, sent = world
    store.put("spy_closes", {"2026-11-16": 500.0, "2026-11-17": 505.0, "2026-11-18": 510.0})
    with store.db() as con:
        con.execute("insert into trades(opened, closed, symbol, qty, pnl, cost, equity_before) values "
                    "('2026-11-17T15:00:00+00:00', '2026-11-17T16:00:00+00:00', 'X', 1, 50, 100, 1000)")
    assert "SPY is +2.0%" in runner.Runner(fc).status_text()


def test_claude_writes_the_case_for_and_against_before_grading():
    props = list(brain.REVIEW_SCHEMA["properties"])
    assert props[:2] == ["case_for", "case_against"] and props.index("take") > 1
    assert {"case_for", "case_against"} <= set(brain.REVIEW_SCHEMA["required"])
    assert "case_against" in brain.REVIEW_SYSTEM and "it is a B" in brain.REVIEW_SYSTEM


def test_error_brake_rules():
    assert not R.error_brake([0, 10, 20, 30], 40)                              # 4 errors
    assert R.error_brake([0, 10, 20, 30, 40], 50)                              # 5 in 5 minutes
    assert not R.error_brake([0, 10, 20, 30, 400], 410)                        # spread out
    assert R.brake_on({"brake_until": 100}, 50) and not R.brake_on({"brake_until": 100}, 150) and not R.brake_on({}, 1)


def test_error_brake_stops_new_buys_but_not_exits_then_lifts(world, monkeypatch):
    fc, clock, feed, log, sent = world
    t = {"now": 1_000_000.0}
    monkeypatch.setattr(runner.time, "time", lambda: t["now"])
    r = runner.Runner(fc)
    for i in range(5):
        r.record_error(f"boom {i}")
        t["now"] += 10
    assert [x for x, _ in sent].count("Error brake on") == 1 and R.brake_on(r.st, t["now"])
    r.tick()
    assert log["buys"] == []                                                    # no new buys while braked
    assert "error brake on" in r.status_text()
    t["now"] += S.ERROR_BRAKE_QUIET_MIN * 60 + 1                                # 15 quiet minutes
    r.tick()
    assert "Error brake off" in [x for x, _ in sent] and log["buys"]


def test_resume_clears_the_error_brake(world, monkeypatch):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    for i in range(5):
        r.record_error("boom")
    assert r.st.get("brake_until")
    r.handle("resume")
    assert not r.st.get("brake_until") and r.st["err_times"] == []
    r.tick()
    assert log["buys"]


def test_open_trade_is_still_managed_while_the_brake_is_on(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    assert log["buys"]
    for i in range(5):
        r.record_error("boom")
    feed["quote"] = (1.30, 1.34)                                                # past the -30% stop
    clock["now"] = at("10:05")
    r.tick()
    assert log["sells"]


def test_old_losing_streak_pause_is_cleared_when_the_pause_is_off(world):
    """The 12/1 run (old code) set pause_until 2026-12-04 after 3 losses; with the pause off it must not block."""
    fc, clock, feed, log, sent = world
    store.save_state({"pause_until": "2026-12-04", "pause_why": "3 losses in a row", "loss_streak": 3})
    assert R.entry_block(store.state(), at("10:30"), 1000, 1000, 0, set()) is None
    r = runner.Runner(fc)
    assert "pause_until" not in r.st and "pause_until" not in store.state()
    r.tick()
    assert log["buys"]


# ---------- second batch: filter suggestions, odds check, jumpy-stock sizing, lock-in test, price replay ----------

def _jumpy_closes(daily_move=0.04, n=25):
    closes = [100.0]
    for i in range(n - 1):
        closes.append(closes[-1] * (1 + daily_move if i % 2 else 1 - daily_move))
    return closes


def test_jumpy_stocks_get_a_smaller_bet_but_never_lose_the_trade():
    assert R.vol_size_mult(None) == 1.0 and R.vol_size_mult(0.20) == 1.0           # calm or unknown: full size
    assert R.vol_size_mult(0.50) == pytest.approx(0.70)                              # 0.35/0.50
    assert R.vol_size_mult(1.20) == 0.7                                              # floor
    assert R.vol_size_mult(0.40) == pytest.approx(0.875, abs=0.006)
    assert R.sized_qty(1000, 0.7, 2.0) == 3                                          # $700 -> 3 contracts
    assert R.sized_qty(500, 0.7, 4.0) == 1                                           # $350 buys none, $500 buys 1: take 1
    assert R.sized_qty(300, 0.7, 4.0) == 0                                           # unaffordable either way


def test_jumpy_stock_buys_fewer_contracts_and_says_why(world, monkeypatch):
    fc, clock, feed, log, sent = world
    fc.equity = fc.cash = 2000.0
    monkeypatch.setattr(data, "daily_closes", lambda syms: {"NVDA": _jumpy_closes()})   # ~64% a year
    runner.Runner(fc).tick()
    assert log["buys"] == [("NVDA261120C00190000", 3)]                              # $1,000 x 0.7 / $208 = 3 (not 4)
    assert any("Smaller bet (70% of normal)" in m for t, m in sent)


def test_odds_check_is_a_sane_probability():
    p = R.odds_win(2.0, 0.45, 100, 0.40, 300)
    assert 0.3 < p < 0.6 and p == R.odds_win(2.0, 0.45, 100, 0.40, 300)          # deterministic
    assert R.odds_win(2.0, None, 100, 0.4, 300) is None and R.odds_win(2.0, 0.45, 100, 0.4, 0) is None
    # with little time left neither level is usually reached, so it is about whether the stock ends up
    assert 0.4 < R.odds_win(2.0, 0.45, 100, 0.40, 30) < 0.6
    assert R.minutes_to(at("15:00"), "15:45") == 45 and R.minutes_to(at("16:00"), "15:45") == 0


def test_odds_check_is_scored_next_to_claude():
    rows = [{"pnl": 10, "context": json.dumps({"odds_win": 0.6}), "claude": json.dumps({"win_prob": 0.9})},
            {"pnl": -10, "context": json.dumps({"odds_win": 0.4}), "claude": json.dumps({"win_prob": 0.8})},
            {"pnl": -5, "context": "{}", "claude": "{}"}]
    o = R.odds_brier(rows)
    assert o["n"] == 2 and o["odds"] == pytest.approx((0.4 ** 2 + 0.4 ** 2) / 2)
    assert o["claude_both"] == pytest.approx((0.1 ** 2 + 0.8 ** 2) / 2)


def test_trade_logs_the_odds_check_and_the_alert_shows_it(world, monkeypatch):
    fc, clock, feed, log, sent = world
    monkeypatch.setattr(data, "candidates", lambda client, u, d, spot, today:
                        [{**contract(expiry=date(2026, 11, 20)), "iv": 0.45}] if u == "NVDA" else [])
    runner.Runner(fc).tick()
    with store.db() as con:
        ctx = json.loads(con.execute("select context from trades").fetchone()["context"])
    assert 0 < ctx["odds_win"] < 1 and ctx["size_mult"] == 1.0
    assert any("Win chance from the option's price" in m for t, m in sent)


def test_lock_in_test_arms_at_plus_20_and_notes_a_fall_back_to_entry():
    p = {"entry": 2.0, "tp1_done": False}
    p = R.lock_step(p, 2.3)
    assert not p.get("lock_armed")
    p = R.lock_step(p, 2.45)
    assert p["lock_armed"] and not p.get("lock_hit")
    p = R.lock_step(p, 2.0)
    assert p["lock_hit"]
    assert not R.lock_step({"entry": 2.0, "tp1_done": True}, 3.0).get("lock_armed")  # after the trim: real stop is breakeven
    line = R.lock_report([{"hit": True, "actual": -0.3}, {"hit": False, "actual": 0.5}])
    assert "1 fell back" in line and "would have helped" in line
    assert "would have hurt" in R.lock_report([{"hit": True, "actual": 0.4}]) and R.lock_report([]) == ""


def test_trade_that_gave_back_its_gain_lands_in_the_lock_in_test(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    feed["quote"] = (2.48, 2.52)                                                     # +22%: armed
    clock["now"] = at("10:05")
    r.tick()
    feed["quote"] = (1.30, 1.34)                                                     # back through entry to the stop
    clock["now"] = at("10:10")
    r.tick()
    res = store.get("lock_results")
    assert res and res[0]["hit"] and res[0]["actual"] < 0


def test_filter_suggestion_needs_evidence():
    trades = [{"pnl": -30, "qty": 1, "shadow": json.dumps({"lunch": True})}] * 8 + \
             [{"pnl": 20, "qty": 1, "shadow": json.dumps({"lunch": False})}] * 14
    ok, why = R.valid_proposal({"change": "turn_on", "filter": "lunch", "why": "x"}, trades, [])
    assert ok and "skipped 8 of 22" in why
    assert not R.valid_proposal({"change": "turn_on", "filter": "lunch"}, trades[:10], [])[0]          # too few
    assert not R.valid_proposal({"change": "turn_on", "filter": "loose_mode"}, trades, [])[0]          # not allowed
    assert not R.valid_proposal({"change": "turn_on", "filter": "lunch"}, trades, ["lunch"])[0]        # already on
    assert R.valid_proposal({"change": "turn_off", "filter": "lunch"}, [], ["lunch"])[0]
    assert not R.valid_proposal({"change": "none", "filter": "none"}, trades, [])[0]
    winners = [{**t, "pnl": 30} if json.loads(t["shadow"])["lunch"] else t for t in trades]
    assert not R.valid_proposal({"change": "turn_on", "filter": "lunch"}, winners, [])[0]
    assert R.filter_block({"lunch": True, "vol_gate": False}, ["vol_gate", "lunch"]) == "lunch"
    assert R.filter_block({"lunch": True}, []) is None


def test_you_say_yes_and_the_filter_blocks_new_entries(world, monkeypatch):
    fc, clock, feed, log, sent = world
    trades = [{"pnl": -30, "qty": 1, "shadow": json.dumps({"news_veto": True})}] * 8 + \
             [{"pnl": 20, "qty": 1, "shadow": json.dumps({"news_veto": False})}] * 14
    r = runner.Runner(fc)
    monkeypatch.setattr(store, "closed_trades", lambda: trades)
    assert r.offer_proposal({"change": "turn_on", "filter": "vol_gate", "why": "no data"}, "2026-11-18") == ""
    assert store.get("proposal") is None                                             # no evidence: not offered
    text = r.offer_proposal({"change": "turn_on", "filter": "news_veto", "why": "news-only trades lost"}, "2026-11-18")
    assert "Claude suggests a change" in text and "yes 1k" in text
    _, body = R.evening_wrap(None, None, [], [], [], {"trades": 0}, {"summary": "ok", "suggestion": text})
    assert text in body
    r.handle("yes")
    assert store.get("filters_on") == ["news_veto"] and store.get("proposal") is None
    monkeypatch.setattr(R, "shadow_filters", lambda *a, **k: {"news_veto": True})
    r.tick()
    assert log["buys"] == [] and any(e["kind"] == "skip:filter" for e in store.all_events())
    r.handle("nofilters")
    assert store.get("filters_on") == []


def test_no_turns_down_a_suggestion_and_needs_no_pin():
    assert R.parse_command("no 1k", "4821", 5) == ("no", None)
    assert R.parse_command("yes 1k", "4821", 5)[1] == "missing or wrong PIN"
    assert R.parse_command("yes 1k 4821", "4821", 5) == ("yes", None)


def test_lessons_may_carry_one_filter_suggestion():
    prop = brain.LESSONS_SCHEMA["properties"]["proposal"]
    assert "proposal" in brain.LESSONS_SCHEMA["required"]
    assert set(prop["properties"]["filter"]["enum"]) == {"none", *S.PROPOSABLE_FILTERS}
    assert "loose_mode" not in S.PROPOSABLE_FILTERS and "lunch" in S.PROPOSABLE_FILTERS


def test_nightly_review_offers_claudes_suggestion(world, monkeypatch):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()                                                                          # a trade, so there is a day to review
    monkeypatch.setattr(brain, "lessons", lambda payload: {"summary": "ok", "lessons": ["a"], "watch_tomorrow": "b",
                                                           "proposal": {"change": "turn_on", "filter": "lunch", "why": "x"}})
    seen = []
    monkeypatch.setattr(runner.Runner, "offer_proposal", lambda self, prop, day: seen.append(prop) or "SUGGESTION")
    r.st["summary_day"] = DAY.isoformat()
    out = r.daily_review(at("16:20"))
    assert seen and seen[0]["filter"] == "lunch" and out["suggestion"] == "SUGGESTION"


def test_prices_are_recorded_for_replay(world):
    fc, clock, feed, log, sent = world
    r = runner.Runner(fc)
    r.tick()
    r._rec_q_t = 0
    r.record_prices(at("09:57"))                                                    # next minute: the bought contract
    bars, daily, chains, quotes = store.day_prices(DAY.isoformat())
    assert set(bars) == {"SPY", "NVDA"} and len(bars["NVDA"]) == 5
    assert chains and chains[0]["under"] == "NVDA" and chains[0]["rows"][0]["expiry"] == "2026-11-20"
    assert quotes["NVDA261120C00190000"][0][1:] == (2.00, 2.04)
    assert store.recorded_days() == [DAY.isoformat()]
    store.prune_prices("2026-12-31")
    assert store.recorded_days() == []


def _replay_world():
    nvda = bars([100, 100.3, 100.1, 100.2, 101.5, 102, 102.5, 103, 103.5, 104], vols=[1000, 900, 800, 700, 3000] + [1500] * 5)
    spy = bars([500, 500.5, 500.4, 500.6, 501.2, 501.5, 501.8, 502, 502.2, 502.5])
    chain = {"ts": at("09:55").isoformat(), "under": "NVDA", "dir": "call",
             "rows": [{**contract(), "expiry": "2026-11-20"}]}
    return {"SPY": spy, "NVDA": nvda}, chain


def test_replay_reruns_a_saved_day_with_real_quotes():
    b, chain = _replay_world()
    sym = "NVDA261120C00190000"
    quotes = {sym: [(at("09:55").isoformat(), 2.00, 2.08), (at("10:10").isoformat(), 2.95, 3.00),
                    (at("10:20").isoformat(), 3.70, 3.80)]}
    out = R.replay_day(DAY, b, {}, [chain], quotes)
    assert len(out["trades"]) == 1 and out["trades"][0]["setup"] == "orb"
    assert out["trades"][0]["result"] > 0.4 and out["real_marks"] > 0
    s = R.replay_summary([out])
    assert s["trades"] == 1 and s["win_rate"] == 1.0 and "1 trades over 1 days" in R.replay_line("Rules now", s)


def test_replay_estimates_prices_and_skips_setups_without_a_saved_chain():
    b, chain = _replay_world()
    est = R.replay_day(DAY, b, {}, [chain], {})
    assert len(est["trades"]) == 1 and est["est_marks"] > 0 and est["real_marks"] == 0
    none = R.replay_day(DAY, b, {}, [], {})
    assert none["trades"] == [] and none["skipped"].get("no saved option prices")


def test_replay_command_compares_a_changed_rule_and_restores_it(world, capsys):
    from portfolio1k import __main__ as M
    fc, clock, feed, log, sent = world
    runner.Runner(fc).tick()
    old = S.TP1
    lines = M.replay(5, ["TP1=0.25"], ["lunch"])
    assert S.TP1 == old
    assert lines[0].startswith("Rules now") and lines[1].startswith("With TP1=0.25, filter lunch")
    assert M.replay(5, ["NOPE=1"]) == [] and M.replay(5, [], ["madeup"]) == []

def test_plain_words_for_the_phone():
    assert R.plain_contract("SPY261204P00736000") == "SPY $736 put (Dec 4)"
    assert R.plain_money(52.4) == "made $52" and R.plain_money(-39) == "lost $39" and R.plain_money(0.2) == "broke even"
    t = {"symbol": "SPY261204P00736000", "pnl": -39.0, "cost": 489.0, "kind": "setup_stop"}
    assert R.plain_trade(t) == "SPY $736 put (Dec 4): lost $39 (-8%), because the stock turned against the setup."
    ev = [{"kind": "setup", "text": ""}] * 11 + [{"kind": "BUY", "text": ""}] + \
         [{"kind": "skip:claude", "text": ""}] * 5 + [{"kind": "skip:contract", "text": ""}] * 4
    assert R.plain_setups(ev) == "Setups: 11 showed up, 1 traded. Skipped: Claude said no (5), no good option to buy (4)."
    assert R.plain_setups([]) == ""
    card = {"trades": 5, "win_rate": 0.4, "net": -21.0, "max_drawdown": 0.27}
    assert R.plain_record(card) == "Record so far: 5 trades, 2 won, lost $21 after costs. Biggest drop from a high: 27%."
    title, body = R.evening_wrap(979.0, 1018.0, [t], [], ev, card,
                                 {"summary": "One loss.", "lessons": ["x", "y"], "watch_tomorrow": "z"})
    assert title == "Today: lost $39" and title.isascii()
    assert body.splitlines()[0] == "Account: $979.00 (-$39.00 today)"
    assert "Claude's take: One loss." in body and "Tomorrow: z" in body and "dashboard" not in body
    title, body = R.evening_wrap(None, None, [], [], [], card, None, friday=True, yardstick="Versus SPY.")
    assert title == "Week wrap-up: no trades closed" and "Versus SPY." in body and "dashboard" in body
    # nothing jargony in what the phone shows
    for word in ("P&L", "DD", "profit factor", "OI", " @ "):
        assert word not in body


def test_the_same_problem_alert_is_not_repeated(world, monkeypatch):
    fc, clock, feed, log, sent = world
    alerts = []
    monkeypatch.setattr(B, "alert", lambda m, title="": alerts.append(m))
    r = runner.Runner(fc)
    for px in (1.51, 1.52, 1.53):
        r.problem(f"NVDA 190C 11/20: tried to sell (stop) but nothing filled. Stop re-placed at ${px:.2f}.")
    assert len(alerts) == 1 and len([e for e in store.events() if e["kind"] == "problem"]) == 3
    r.problem("Something else went wrong.")
    assert len(alerts) == 2
    ok, m = R.should_send({"k": 0.0}, "k", 1801.0)
    assert ok and m["k"] == 1801.0


def test_close_one_trade_by_stock(world):
    fc, clock, feed, log, sent = world
    assert R.parse_close("close NVDA 1k 4821", "4821") == "NVDA"
    assert R.parse_close("close 1k 4821", "4821") is None and R.parse_close("close", "") is None
    r = runner.Runner(fc)
    r.tick()
    r.handle("buy", "buy AMD 150C 11/20 1k")
    assert sorted(p["root"] for p in store.positions()) == ["AMD", "NVDA"]
    r.handle("close", "close amd 1k")
    assert [p["root"] for p in store.positions()] == ["NVDA"] and ("AMD261120C00150000", 2) in log["sells"]
    r.handle("close", "close TSLA 1k")
    assert any("no open TSLA trade" in b for _, b in sent)
    r.handle("close", "close 1k")
    assert store.positions() == []


def test_early_trades_are_tagged_and_reported_on_friday():
    """2026-12-01, David said yes to the log-only test: are trades before 10:30 New York worse?"""
    put = R.Signal("NVDA", "orb", "put", 100.0)
    df = bars([100, 100.05, 100.0])
    assert R.shadow_filters(put, at("10:00"), df, [], None)["early"] is True
    assert R.shadow_filters(put, at("10:30"), df, [], None)["early"] is False
    trades = [{"pnl": -60.0, "qty": 2, "shadow": json.dumps({"early": True})},
              {"pnl": 100.0, "qty": 1, "shadow": json.dumps({"early": False})},
              {"pnl": 5.0, "qty": 1, "shadow": "{}"}]                         # your picks carry no tag
    line = R.early_line(trades, 6.0)
    assert line == "Early trades (before 7:30 AM your time): 1, lost $72. Later trades: 1, made $94. Too few to judge yet."
    assert R.early_line([], 6.0) == ""
    _, body = R.evening_wrap(None, None, [], [], [], {"trades": 0}, None, friday=True, early=line)
    assert line in body


# ---------- watchlist validation (2026-12-04) ----------

def test_signal_study_replays_setups_and_measures_the_next_hour():
    from datetime import date as _d
    d = _d(2026, 11, 18)
    closes = [100, 100.3, 100.1, 100.2, 101.5] + [101.5 + 0.1 * i for i in range(1, 30)]
    vols = [1000, 900, 800, 700, 3000] + [1000] * 29
    df = bars(closes, vols=vols)
    daily = pd.DataFrame({"open": [100.0] * 25, "high": [102.0] * 25, "low": [100.0] * 25,
                          "close": [100.0 + i * 0.1 for i in range(25)], "volume": [2e7] * 25},
                         index=[_d(2026, 10, 1) + timedelta(days=i) for i in range(25)])
    st = R.signal_study("NVDA", {d: df}, daily)
    assert st["days"] == 1 and st["signals"] >= 1 and st["avg_move"] > 0 and st["win"] > 0
    assert st["range"] == pytest.approx(0.02) and st["dollar_volume"] > 1e9
    assert R.validate_problems(st, {"call": True, "put": True}, {"call": True, "put": True}, 500.0) == []
    bad = R.validate_problems({**st, "per_day": 0.1, "avg_move": -0.01, "range": 0.005, "dollar_volume": 2e8},
                              {"call": True, "put": False}, {"call": False, "put": False}, 500.0)
    assert any("for puts" in b for b in bad) and any("no passing call fits the $500" in b for b in bad)
    assert any("0.10 times" in b for b in bad)
    assert any("wrong way" in b for b in bad) and any("0.5% a day" in b for b in bad) and any("$0.2B" in b for b in bad)


def test_funnel_by_name_shows_names_that_never_trade():
    ev = [{"kind": "setup", "text": "MSFT pullback put"}, {"kind": "skip:contract", "text": "MSFT pullback put: no contract"},
          {"kind": "setup", "text": "MSFT orb call"}, {"kind": "skip:contract", "text": "MSFT261204C00500000: after Claude's review: x"},
          {"kind": "setup", "text": "NVDA orb call"}, {"kind": "plan", "text": "NVDA looks strong"}]
    rows = R.funnel_by_name(ev, [{"underlying": "NVDA", "symbol": "NVDA261204C00150000"}])
    assert rows[0] == "MSFT: 2 setups, 0 trades (skipped: contract 2)"
    assert rows[1] == "NVDA: 1 setups, 1 trades"
