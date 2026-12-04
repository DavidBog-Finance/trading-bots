"""python -m portfolio1k run [--max-minutes N] | once | status | scorecard | probe [--symbols A,B] | dashboard --out DIR
| kill | more-today | replay [--days N] [--set KEY=VALUE ...] [--filter NAME ...]
| validate [--symbols A,B] [--days N]"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import broker as B  # noqa: E402
from portfolio1k import rules as R, runner, settings as S, store  # noqa: E402


def probe(symbols: list | None = None):
    """Diagnostics only: for each watchlist name (or `symbols`, to check names before adding them) and side,
    how many near-the-money contracts pass each 'What to trade' filter, and what stopped the nearest one.
    Places no orders."""
    from datetime import date as _date
    from statistics import median
    from portfolio1k import data
    client = B.trading_client()
    today = _date.today()
    nxt = R.add_trading_days(today, 1)
    for sym in symbols or S.WATCHLIST:
        try:
            spot = float(list(B.stock_daily_closes(sym, days=5))[-1])
        except Exception as e:
            print(f"{sym}: no price ({e})")
            continue
        for side in ("call", "put"):
            try:
                cands = data.candidates(client, sym, side, spot, today)
            except Exception as e:
                print(f"{sym} {side}: chain failed ({type(e).__name__})")
                continue
            dok = [c for c in cands if S.MIN_DELTA <= abs(c.get("delta") or 0) <= S.MAX_DELTA]
            fails = {}
            for c in dok:
                for b in R.contract_problems(c, sym, today, None, nxt):
                    k = b.split(" ")[0]
                    fails[k] = fails.get(k, 0) + 1
            sp = [(c["ask"] - c["bid"]) / ((c["ask"] + c["bid"]) / 2) for c in dok if c["bid"] > 0 and c["ask"] > 0]
            ois = [c["oi"] for c in dok]
            vols = [c["volume"] for c in dok if c["volume"] is not None]
            pick, why = R.pick_contract(cands, sym, today, None, 10_000, nxt)
            print(f"{sym} {side}: {len(cands)} contracts, {len(dok)} with delta {S.MIN_DELTA}-{S.MAX_DELTA}; "
                  f"fails among those {fails or 'none'}; median OI {median(ois) if ois else 0:.0f}, "
                  f"median spread {median(sp) if sp else 0:.1%}, volume known {len(vols)}/{len(dok)} "
                  f"(median {median(vols) if vols else 0:.0f}); "
                  + (f"PASS {pick['symbol']}" if pick else f"nearest miss: {why.get('_closest', '-')}"))


def validate(symbols: list, days: int = 20):
    """Check names BEFORE they join the watchlist (repo rule: new symbols only after validation). For each:
    live option chains on both sides through the bot's own contract filters, the cheapest passing contract
    against today's trade budget, the setups replayed on the last `days` sessions of 5-minute bars (with the
    SPY check), daily range and dollar volume. Prints one line per name and a suggested watchlist.
    Places no orders."""
    from datetime import date as _date
    from portfolio1k import data
    client = B.trading_client()
    acct = client.get_account()
    budget = float(acct.equity) * S.STANDARD_PCT   # the normal budget, not today's cash (a trade may be open)
    today = _date.today()
    nxt = R.add_trading_days(today, 1)
    names = list(dict.fromkeys(symbols))
    bars = data.history_bars(sorted(set(names) | {"SPY"}), days, today)
    daily = data.daily_bars(names, 60)
    print(f"Validating {len(names)} names on {days} sessions of 5-min bars; trade budget now ${budget:,.0f}")
    passed = []
    for sym in names:
        if sym not in daily or sym not in bars:
            print(f"{sym}: no price data")
            continue
        study = R.signal_study(sym, bars[sym], daily[sym], bars.get("SPY"))
        spot = float(daily[sym]["close"].iloc[-1])
        ok, fits, costs = {}, {}, {}
        for side in ("call", "put"):
            try:
                cands = data.candidates(client, sym, side, spot, today)
                any_pick, _ = R.pick_contract(cands, sym, today, None, 1e9, nxt)
                pick, _ = R.pick_contract(cands, sym, today, None, budget, nxt)
            except Exception as e:
                print(f"{sym} {side}: chain failed ({type(e).__name__})")
                any_pick = pick = None
            ok[side], fits[side] = any_pick is not None, pick is not None
            if pick or any_pick:
                costs[side] = (pick or any_pick)["ask"] * 100
        bad = R.validate_problems(study, ok, fits, budget)
        opts = ", ".join(f"{side} " + ("no" if not ok[side] else f"${costs[side]:,.0f}" + ("" if fits[side] else " (too pricey)"))
                         for side in ("call", "put"))
        print(f"{sym}: {'PASS' if not bad else 'fail'} | setups {study['signals']} in {study['days']} days "
              f"({study['per_day']:.2f}/day), 1h move {study['avg_move']:+.2%}, right way {study['win']:.0%} | "
              f"range {study['range']:.1%}/day, ${study['dollar_volume'] / 1e9:.1f}B/day | options {opts}")
        for b in bad:
            print(f"    - {b}")
        if not bad:
            passed.append(sym)
    print("Passed:", ",".join(passed) or "none")


def replay(days: int = 20, sets: list | None = None, filters: list | None = None) -> list:
    """Rerun the last `days` recorded days with today's rules, and again with the changes in `sets`
    (settings, e.g. TP1=0.3) and `filters` (logged filters switched on). Prints both. Places no orders."""
    import pandas as pd
    from datetime import date as _date
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    saved = store.recorded_days()[-days:]
    if not saved:
        print("No recorded days yet: the bot saves prices while it trades, so the first replay works after a session.")
        return []

    def run_all() -> dict:
        out = []
        for d in saved:
            rows, daily_rows, chains, quotes = store.day_prices(d)
            bars = {}
            for sym, rs in rows.items():
                df = pd.DataFrame(rs)
                df.index = pd.to_datetime(df["ts"].tolist(), utc=True).tz_convert(et)
                bars[sym] = df[["open", "high", "low", "close", "volume"]]
            daily = {sym: [c for _, c in v] for sym, v in daily_rows.items()}
            out.append(R.replay_day(_date.fromisoformat(d), bars, daily, chains, quotes, filters if variant else []))
        return R.replay_summary(out)

    bad = [f for f in filters or [] if f not in R.SHADOW_FILTERS]
    if bad:
        print(f"unknown filter {', '.join(bad)}; choose from {', '.join(R.SHADOW_FILTERS)}")
        return []
    changes = {}
    for kv in sets or []:
        k, _, v = kv.partition("=")
        k = k.strip().upper()
        if not hasattr(S, k):
            print(f"unknown setting {k}; see portfolio1k/settings.py")
            return []
        old = getattr(S, k)
        changes[k] = (old, type(old)(v) if isinstance(old, (int, float)) and not isinstance(old, bool) else v)
    lines = []
    variant = False
    base = run_all()
    lines.append(R.replay_line("Rules now", base))
    if changes or filters:
        variant = True
        try:
            for k, (_, new) in changes.items():
                setattr(S, k, new)
            alt = run_all()
        finally:
            for k, (old, _) in changes.items():
                setattr(S, k, old)
        name = ", ".join([f"{k}={new}" for k, (_, new) in changes.items()] + [f"filter {f}" for f in filters or []])
        lines.append(R.replay_line(f"With {name}", alt))
    lines.append("Skipped setups (rules now): " + (", ".join(f"{k} {v}" for k, v in base["skipped"].items()) or "none"))
    lines.append("Replay: orb and pullback setups only; Claude's grade and news setups are not replayed, cash is not "
                 "limited, and days with few saved quotes lean on estimates. Use it to compare rule changes, not as a forecast.")
    for x in lines:
        print(x)
    return lines


def main():
    ap = argparse.ArgumentParser(prog="portfolio1k")
    ap.add_argument("cmd", choices=["run", "once", "status", "scorecard", "probe", "dashboard", "kill", "more-today",
                                    "replay", "validate"])
    ap.add_argument("--days", type=int, default=20, help="replay: how many recorded days")
    ap.add_argument("--set", action="append", default=[], help="replay: a setting to change, e.g. --set TP1=0.3")
    ap.add_argument("--filter", action="append", default=[], help="replay: a logged filter to switch on, e.g. lunch")
    ap.add_argument("--args", default="", help="replay: all replay options as one string (GitHub button)")
    ap.add_argument("--symbols", default="", help="probe: comma-separated names to check instead of the watchlist")
    ap.add_argument("--out", default="_site", help="dashboard: folder to write index.html into")
    ap.add_argument("--max-minutes", type=float, default=None,
                    help="exit after this many minutes or at 16:20 New York (GitHub Actions); omit to run forever")
    a = ap.parse_args()
    if a.cmd == "scorecard":
        trades = store.closed_trades()
        card = R.scorecard(trades, S.REAL_COST_PER_CONTRACT)
        print(runner.scorecard_line(card))
        for line in (runner.cost_line(trades), runner.yardstick_line(trades, refresh=True), runner.grade_lines(trades), runner.luck_line(trades),
                     runner.claude_line(trades), runner.shadow_lines(trades), runner.research_lines(trades)):
            if line:
                print(line)
        todo = R.go_live_ready(card, 0, R.expectancy_ci(trades, S.REAL_COST_PER_CONTRACT))
        print("Go-live bars still open:", ", ".join(todo) if todo else "none, all met")
        print("Trade funnel (setups -> trades):")
        for line in R.funnel_report(store.all_events()):
            print(" ", line)
        print("By name (setups that never become trades point to a watchlist swap):")
        for line in R.funnel_by_name(store.all_events(), trades):
            print(" ", line)
        return
    if a.cmd == "replay":
        import shlex
        extra = shlex.split(a.args)
        sets, filters, days = list(a.set), list(a.filter), a.days
        for i, w in enumerate(extra):
            nxt = extra[i + 1] if i + 1 < len(extra) else ""
            if w == "--set" and nxt:
                sets.append(nxt)
            elif w == "--filter" and nxt:
                filters.append(nxt)
            elif w == "--days" and nxt.isdigit():
                days = int(nxt)
        replay(days, sets, filters)
        return
    if a.cmd == "validate":
        validate([x.strip().upper() for x in a.symbols.split(",") if x.strip()]
                 or list(S.WATCHLIST) + [c for c in S.CANDIDATES if c not in S.WATCHLIST], a.days)
        return
    if a.cmd == "probe":
        probe([x.strip().upper() for x in a.symbols.split(",") if x.strip()] or None)
        return
    if a.cmd == "dashboard":
        if not S.DASHBOARD_PASSWORD:
            print("DASHBOARD_PASSWORD is not set; no dashboard built (the repo is public, so it is never built unlocked)")
            return
        from portfolio1k import dashboard
        if len(S.DASHBOARD_PASSWORD) < 12:
            print("warning: DASHBOARD_PASSWORD is short; the page is public, so use 12+ characters")
        account = None
        try:   # live numbers from Alpaca; if unreachable the page still shows the bot's own memory
            r = runner.Runner()
            acct, st = r.account(), r.st
            eq, dep = float(acct.equity), r.deposits()
            account = {"equity": eq, "cash": float(acct.cash), "day_start": st.get("day_start_equity"),
                       "week_start": st.get("week_start_equity"), "deposits": dep, "kill_floor": dep * S.KILL_PCT,
                       "trades_day": st.get("trades_day", 0), "trades_week": st.get("trades_week", 0),
                       "paused": bool(st.get("paused")), "killed": bool(st.get("killed")),
                       "pause_until": st.get("pause_until"), "pause_why": st.get("pause_why"), "day": st.get("day"),
                       "loose_day": st.get("loose_day")}
        except Exception as e:
            print("account unavailable:", e)
        print("dashboard written:", dashboard.build(a.out, S.DASHBOARD_PASSWORD, account))
        return
    if a.cmd == "more-today":
        # exit code 0 = today's session still has time left, so the cloud run should hand off to a new one
        from portfolio1k.runner import ET, now_et
        more = None
        for _ in range(3):
            try:
                clock = B.trading_client().get_clock()
                more = R.more_session_today(now_et(), clock.is_open, clock.next_open.astimezone(ET))
                break
            except Exception as e:
                print("clock check failed:", e)
        if more is None:   # Alpaca unreachable: assume a normal weekday session rather than drop the day
            n = now_et()
            more = n.weekday() < 5 and R.hm("09:00") <= n.time() < R.hm("15:55")
        print("more session today:", "yes" if more else "no")
        sys.exit(0 if more else 1)
    r = runner.Runner()
    if a.cmd == "run":
        r.run(a.max_minutes)
    elif a.cmd == "once":
        r.startup()
        r.tick_safely()
    elif a.cmd == "status":
        txt = r.status_text()
        if S.USE_CLAUDE:
            from portfolio1k import brain
            txt += "\nClaude: " + brain.check()
        print(txt)
        B.notify(txt, "Status", "low", "bar_chart")
    elif a.cmd == "kill":
        r.kill("kill button pressed")


if __name__ == "__main__":
    main()
