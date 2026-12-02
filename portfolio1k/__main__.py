"""python -m portfolio1k run [--max-minutes N] | once | status | scorecard | probe [--symbols A,B] | dashboard --out DIR
| kill | more-today"""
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


def main():
    ap = argparse.ArgumentParser(prog="portfolio1k")
    ap.add_argument("cmd", choices=["run", "once", "status", "scorecard", "probe", "dashboard", "kill", "more-today"])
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
