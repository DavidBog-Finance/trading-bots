"""The Portfolio 1k loop. One program for every phase:

  python -m portfolio1k run                     # always-on computer: runs forever, sleeps when the market is shut
  python -m portfolio1k run --max-minutes 340   # GitHub Actions: one long run inside a job, then exits
  python -m portfolio1k status | scorecard | once

Every LOOP_SEC (15 s) during market hours it: reads phone commands, manages every open trade
(stop, take-profits, setup stop, time stop), and looks for a setup on a stock it is not already trading.
"""
import json
import re
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import broker as B
import config as C
import news as N
import state as global_state
from portfolio1k import brain, data, rules as R, settings as S, store, trader

ET = ZoneInfo("America/New_York")


def now_et() -> datetime:
    return datetime.now(ET)


def occ_root(symbol: str) -> str:
    i = 0
    while i < len(symbol) and symbol[i].isalpha():
        i += 1
    return symbol[:i]


fmt_money = R.fmt_money


class Runner:
    def __init__(self, client=None):
        self.client = client or B.trading_client()
        self.st = store.state()
        if not S.STREAK_PAUSE_DAYS and self.st.pop("pause_until", None):
            # A losing-streak pause set before the pause was switched off (2026-12-01) must not keep blocking trades
            self.st.pop("pause_why", None)
            self.save()
        self.bars, self.daily = {}, {}
        self.last_cmd = 0.0
        self.last_news = 0.0

    # ---------- plumbing ----------
    def save(self):
        store.save_state(self.st)

    def positions(self) -> list:
        return store.positions()

    def position_for(self, symbol: str) -> dict | None:
        return next((p for p in store.positions() if p["symbol"] == symbol), None)

    def set_position(self, p: dict):
        """Remember an open trade (new, or updated after a fill or stop change)."""
        ps = [x for x in store.positions() if x["trade_id"] != p["trade_id"]]
        store.save_positions(ps + [p])

    def drop_position(self, p: dict):
        store.save_positions([x for x in store.positions() if x["trade_id"] != p["trade_id"]])

    def account(self):
        a = self.client.get_account()
        if a.trading_blocked or a.account_blocked:
            raise RuntimeError("Alpaca account is blocked from trading")
        return a

    def deposits(self) -> float:
        cached = store.get("deposits")
        if cached and cached.get("day") == date.today().isoformat():
            return cached["value"]
        v = B.net_deposits(self.client)
        if v > 0:
            store.put("deposits", {"day": date.today().isoformat(), "value": v})
        elif S.KILL_PCT and self.st.get("dep_warn_day") != date.today().isoformat():
            # 0 turns the 50% account floor off, so say so (set NET_DEPOSITS_OVERRIDE on a paper account)
            self.st["dep_warn_day"] = date.today().isoformat()
            self.problem("Deposits read as $0, so the account-floor kill switch is OFF. "
                         "Set the NET_DEPOSITS_OVERRIDE variable to what you put in.")
        return v

    def notify(self, msg: str, kind: str, prio: str = "default", title: str | None = None, tags: str | None = None):
        """kind is what the day's event log records (BUY, SELL, ...); title is what the phone shows."""
        store.event(kind, msg)
        B.notify(msg, title or kind, prio, tags)

    # ---------- price recorder for the replay tool ----------
    def record_chain(self, under: str, direction: str, cands: list):
        """Save the option chain a setup looked at, and follow its near-the-money contracts minute by minute."""
        if not S.RECORD or not cands:
            return
        try:
            store.save_chain(now_et().isoformat(timespec="seconds"), under, direction, cands)
            day = now_et().date().isoformat()
            w = self.st.get("rec_watch") or {}
            syms = w.get("syms", []) if w.get("day") == day else []
            near = [c["symbol"] for c in cands if c.get("delta") is not None and 0.25 <= abs(c["delta"]) <= 0.70]
            merged = [x for x in syms if x not in near] + near        # newest setups last
            self.st["rec_watch"] = {"day": day, "syms": merged[-S.RECORD_MAX:]}
        except Exception as e:
            B.log.info("[1k] recording the chain failed: %s", e)

    def record_prices(self, now: datetime):
        """Every RECORD_EVERY_SEC in market hours: quotes for the watched contracts and the open trades;
        every 5 minutes: today's stock bars. Once a day: daily closes and pruning of old prices."""
        if not S.RECORD:
            return
        t = time.time()
        try:
            if t - getattr(self, "_rec_q_t", 0) >= S.RECORD_EVERY_SEC:
                self._rec_q_t = t
                w = self.st.get("rec_watch") or {}
                syms = set(w.get("syms", []) if w.get("day") == now.date().isoformat() else [])
                syms |= {p["symbol"] for p in self.positions()}
                syms |= {g["symbol"] for g in (store.get("ghosts") or []) if g.get("symbol")}
                if syms:
                    store.save_quotes(now.isoformat(timespec="seconds"), data.option_quotes(sorted(syms)[:S.RECORD_MAX + 20]))
            if t - getattr(self, "_rec_b_t", 0) >= 300 and self.bars:
                self._rec_b_t = t
                store.save_bars(self.bars)
            if self.st.get("rec_day") != now.date().isoformat() and self.daily:
                self.st["rec_day"] = now.date().isoformat()
                store.save_daily(self.daily)
                store.prune_prices((now.date() - timedelta(days=S.RECORD_DAYS)).isoformat())
        except Exception as e:
            B.log.info("[1k] price recorder failed: %s", e)

    # ---------- filter suggestions from the nightly review (you answer yes/no) ----------
    def offer_proposal(self, prop: dict | None, today: str) -> str:
        """Keeps Claude's suggestion waiting for your yes/no and returns it in plain words for the evening
        message ('' when there is none or the trade log doesn't back it)."""
        enabled = store.get("filters_on") or []
        ok, why = R.valid_proposal(prop, store.closed_trades(), enabled, S.REAL_COST_PER_CONTRACT, S.PROPOSAL_MIN_TRADES)
        if not ok:
            if prop and prop.get("change") in ("turn_on", "turn_off"):
                B.log.info("[1k] Claude's suggestion ignored: %s", why)
            return ""
        f, on = prop["filter"], prop["change"] == "turn_on"
        store.put("proposal", {"day": today, "filter": f, "on": on, "why": prop.get("why", ""), "evidence": why})
        store.event("suggestion", f"{'on' if on else 'off'} {f}: {why}")
        return (f"Claude suggests a change: {'start' if on else 'stop'} using the rule \"{R.SHADOW_FILTERS.get(f, f)}\". "
                f"Why: {prop.get('why', '')[:200]} Proof so far: {why}. "
                f"Reply 'yes 1k' to do it or 'no 1k' to skip it. Nothing changes without your yes.")

    def answer_proposal(self, yes: bool):
        prop = store.get("proposal")
        if not prop:
            B.notify("There is no suggestion waiting.", "Nothing to answer", "low", "information_source")
            return
        store.put("proposal", None)
        if not yes:
            self.notify(f"OK, the '{prop['filter']}' filter stays {'off' if prop['on'] else 'on'}.", "Suggestion skipped",
                        tags="x")
            return
        on = [f for f in (store.get("filters_on") or []) if f != prop["filter"]] + ([prop["filter"]] if prop["on"] else [])
        store.put("filters_on", on)
        self.notify(f"Done: the '{prop['filter']}' filter is now {'ON' if prop['on'] else 'OFF'}. Filters on: "
                    f"{', '.join(on) or 'none'}. 'nofilters 1k' switches them all off.", "Filter changed", tags="gear")

    def pricey_filter_on(self) -> bool:
        """The 'option too pricey' filter (rules.pricey_gate). Tells you once when auto mode switches it on or off."""
        g = R.pricey_gate(store.closed_trades(), S.REAL_COST_PER_CONTRACT, S.PRICEY_FILTER,
                          S.PRICEY_MIN_TRADES, S.PRICEY_MIN_EACH)
        was = bool(store.get("pricey_gate_on"))
        if g["on"] != was:
            store.put("pricey_gate_on", g["on"])
            if S.PRICEY_FILTER == "auto":
                self.notify(("Now skipping options priced for a much bigger move than the stock usually makes: "
                             if g["on"] else "Stopped skipping pricey options: ") + g["why"],
                            "Pricey filter on" if g["on"] else "Pricey filter off", tags="money_with_wings")
        return g["on"]

    def record_error(self, what: str):
        """Error brake: ERROR_BRAKE_N errors within ERROR_BRAKE_WINDOW_MIN stop new buys until
        ERROR_BRAKE_QUIET_MIN minutes pass with no new error. Exits and the resting stops keep working."""
        now = time.time()
        window = S.ERROR_BRAKE_WINDOW_MIN * 60
        st = self.st
        st["err_times"] = [t for t in st.get("err_times", []) if now - t <= window] + [now]
        if R.brake_on(st, now):
            st["brake_until"] = now + S.ERROR_BRAKE_QUIET_MIN * 60   # still failing: keep the brake on
        elif R.error_brake(st["err_times"], now, S.ERROR_BRAKE_N, window):
            st["brake_until"] = now + S.ERROR_BRAKE_QUIET_MIN * 60
            self.notify(f"{len(st['err_times'])} errors in {S.ERROR_BRAKE_WINDOW_MIN:g} minutes (last: {what[:150]}).\n"
                        f"No new buys until {S.ERROR_BRAKE_QUIET_MIN:g} minutes pass with no error. Open trades are "
                        f"still managed and their stops rest at Alpaca. Send 'resume 1k' to clear it now.",
                        "Error brake on", prio="high", tags="rotating_light")
        try:
            self.save()
        except Exception:
            pass

    def brake_check(self) -> str | None:
        """Why new buys are braked, or None. Says so once when the brake comes off by itself."""
        st = self.st
        if not st.get("brake_until"):
            return None
        if R.brake_on(st, time.time()):
            return "error brake (too many errors in a row)"
        st.pop("brake_until", None)
        st["err_times"] = []
        self.notify("No errors for a while: looking for trades again.", "Error brake off", tags="white_check_mark")
        return None

    def problem(self, msg: str):
        """Phone alert for something that needs a look. The same alert (numbers aside) goes out at most once per
        30 minutes; every one is still written to the log."""
        self.st["problem_day"] = now_et().date().isoformat()
        store.event("problem", msg)
        send, self.st["problem_sent"] = R.should_send(self.st.get("problem_sent"), re.sub(r"[\d$.,:%+-]+", "#", msg)[:90],
                                                      time.time())
        self.save()
        if send:
            B.alert(msg, "Needs attention")

    # ---------- rebuilding memory from Alpaca ----------
    def startup(self):
        """Run once when the program starts. GitHub's cache can be evicted or roll back to an older copy,
        so Alpaca (the broker) is the source of truth: adopt a position the memory lost, close one that is
        gone, fix a quantity, and rebuild today's and this week's trade counts from Alpaca's order history."""
        if C.DRY_RUN:
            return
        try:
            self.roll(now_et(), float(self.account().equity))
            self._reconcile()
            self._rebuild_counts(now_et())
        except Exception as e:
            B.log.warning("[1k] startup check with Alpaca failed: %s", e)

    def _held_options(self) -> dict:
        """Long option positions on the watchlist, skipping any root that also has a short leg (a spread
        from another bot is never adopted)."""
        held, short_roots = {}, set()
        for pos in self.client.get_all_positions():
            info = R.parse_occ(pos.symbol)
            if not info:
                continue
            q = int(float(pos.qty))
            if q < 0:
                short_roots.add(info["root"])
            elif info["root"] in S.WATCHLIST or info["root"] in (store.get("manual_roots") or []):
                held[pos.symbol] = (q, float(pos.avg_entry_price or 0))
        return {s: v for s, v in held.items() if R.parse_occ(s)["root"] not in short_roots}

    def _reconcile(self):
        held = self._held_options()
        for action, sym in R.reconcile_many(self.positions(), {s: q for s, (q, _) in held.items()}):
            self._reconcile_one(action, sym, held)

    def _reconcile_one(self, action: str, sym: str, held: dict):
        if action == "resize":
            local = self.position_for(sym)
            old = local["qty"]
            local["qty"] = held[sym][0]
            self.set_position(local)
            self.problem(f"{R.contract_label(sym)}: memory said {old} contracts, Alpaca holds {local['qty']}. "
                         f"Using Alpaca's number.")
        elif action == "adopt":
            q, entry = held[sym]
            info = R.parse_occ(sym)
            stop = round(entry * (1 - S.STANDARD_STOP), 2)
            opened = datetime.now(timezone.utc).isoformat(timespec="seconds")
            review = {"take": True, "grade": "none", "reason": "recovered from Alpaca after the memory was lost"}
            tid = store.open_trade(opened=opened, symbol=sym, underlying=info["root"], setup="recovered",
                                   direction=info["direction"], tier="standard", qty=q, entry=entry, cost=entry * q * 100,
                                   equity_before=float(self.account().equity), claude=json.dumps(review), feed=S.OPTION_FEED)
            self.set_position({"trade_id": tid, "symbol": sym, "root": info["root"], "direction": info["direction"],
                               "setup": "recovered", "tier": "standard", "qty": q, "qty_open": q, "entry": entry,
                               "stop": stop, "stop_id": trader.open_stop_for(self.client, sym), "tp1_done": False,
                               "high": entry, "level": None, "expiry": info["expiry"].isoformat(),
                               "cost": entry * q * 100, "realized": 0.0, "opened": opened})
            self.notify(f"{q} @ ${entry:.2f}, stop ${stop:.2f}\nThe bot's memory had lost this open trade, so it "
                        f"took it back from Alpaca and manages it with the normal rules.", "Recovered trade",
                        title=f"RECOVERED {R.contract_label(sym)}", tags="arrows_counterclockwise")
        # "gone" is handled by manage() on the first tick, using the real closing fill price

    def _rebuild_counts(self, now: datetime):
        day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week0 = day0 - timedelta(days=now.weekday())
        orders = trader.recent_orders(self.client, week0.astimezone(timezone.utc))
        if not orders:
            return
        st = self.st
        today, wk = now.date().isoformat(), R.iso_week(now.date())
        n_day = R.bot_buys_since(orders, day0.astimezone(timezone.utc).isoformat())
        n_week = R.bot_buys_since(orders, week0.astimezone(timezone.utc).isoformat())
        if st.get("day") == today and n_day > st.get("trades_day", 0):
            st["trades_day"] = n_day
        if st.get("week") == wk and n_week > st.get("trades_week", 0):
            st["trades_week"] = n_week
        self.save()

    # ---------- day bookkeeping ----------
    def roll(self, now: datetime, equity: float):
        today = now.date().isoformat()
        if self.st.get("day") != today:
            self.st.update(day=today, day_start_equity=equity, trades_day=0, seen=[], scored=[])
        wk = R.iso_week(now.date())
        if self.st.get("week") != wk:
            self.st.update(week=wk, week_start_equity=equity, trades_week=0)
        self.save()

    def prep(self, now: datetime):
        """Once a day from 08:00 New York: earnings calendar, daily closes, Claude's game plan."""
        today = now.date().isoformat()
        p = store.get("prep") or {}
        if p.get("day") == today or now.hour < 8:
            return
        try:
            earn = data.earnings_dates(S.WATCHLIST, now.date())
        except Exception as e:
            B.log.warning("[1k] earnings calendar failed (%s); single stocks skipped today", e)
            earn = {s: "unknown" for s in S.WATCHLIST if s not in S.ETFS}
        try:
            plan = brain.game_plan(S.WATCHLIST, earn, self.recent_lessons()) \
                if S.USE_CLAUDE and not brain.available() else None
        except Exception as e:
            B.log.warning("[1k] no game plan today: %s", e)
            plan = None
        store.put("prep", {"day": today, "earnings": earn, "plan": plan})
        spy_closes(refresh=True)
        if plan:
            store.event("plan", plan.get("summary", ""))
        B.log.info("[1k] prep done: earnings %s; plan: %s", earn, (plan or {}).get("summary", "none")[:200])

    # ---------- phone commands ----------
    def commands(self):
        if not C.CONTROL_TOPIC or time.time() - self.last_cmd < 30:
            return
        self.last_cmd = time.time()
        since = store.get("cmd_since") or "10m"
        try:
            with urllib.request.urlopen(f"https://ntfy.sh/{C.CONTROL_TOPIC}/json?poll=1&since={since}", timeout=10) as r:
                lines = r.read().decode().splitlines()
        except Exception as e:
            B.log.warning("[1k] command poll failed: %s", e)
            return
        for line in lines:
            try:
                msg = json.loads(line)
            except ValueError:
                continue   # one garbled line never blocks the others
            if msg.get("event") != "message" or not msg.get("id"):
                continue
            age = time.time() - float(msg.get("time") or time.time())
            cmd, problem = R.parse_command(msg.get("message") or "", S.CONTROL_PIN, age)
            if problem == "missing or wrong PIN":
                B.log.warning("[1k] phone command '%s' ignored: missing or wrong PIN", cmd)
                B.notify(f"'{cmd}' needs your PIN, e.g. '{cmd} 1k <PIN>'.", "Command ignored", "default", "no_entry")
            elif problem:
                B.log.info("[1k] phone message ignored (%s)", problem)
            else:
                try:
                    self.handle(cmd, msg.get("message") or "")
                except Exception as e:
                    # Not marked done, so the next poll tries it again (3 tries, then give up and say so)
                    tries = self.st.get("cmd_tries", {})
                    tries[msg["id"]] = tries.get(msg["id"], 0) + 1
                    self.st["cmd_tries"] = {k: v for k, v in tries.items() if k == msg["id"]}
                    if tries[msg["id"]] < 3:
                        B.log.warning("[1k] phone command '%s' failed (%s); retrying", cmd, e)
                        self.save()
                        return
                    self.problem(f"Your '{cmd}' command failed 3 times ({type(e).__name__}: {str(e)[:120]}). "
                                 f"Check the Alpaca app.")
            store.put("cmd_since", msg["id"])

    def handle(self, cmd: str, text: str = ""):
        B.log.info("[1k] phone command: %s", cmd)
        if cmd == "status":
            B.notify(self.status_text(), "Status", "low", "bar_chart")
        elif cmd == "pause":
            self.st["paused"] = True
            self.notify("No new trades. Open trades are still managed.\nSend 'resume 1k' to restart.", "Paused",
                        tags="pause_button")
        elif cmd == "resume":
            self.st.update(paused=False, killed=False, err_times=[])
            self.st.pop("brake_until", None)
            self.notify("Looking for trades again.", "Resumed", tags="arrow_forward")
        elif cmd in ("yes", "no"):
            self.answer_proposal(cmd == "yes")
        elif cmd == "nofilters":
            store.put("filters_on", [])
            self.notify("All switched-on filters are off again (they are still logged).", "Filters off", tags="gear")
        elif cmd == "close":
            root = R.parse_close(text, S.CONTROL_PIN)
            ps = [p for p in self.positions() if root is None or p["root"] == root]
            for p in ps:
                self.exit(p, R.Exit(p["qty"], "you sold it from your phone", "manual"))
            if not ps:
                B.notify(f"There is no open {root + ' ' if root else ''}trade to sell.", "Close", "low", "information_source")
        elif cmd == "kill":
            self.kill("kill command from your phone")
        elif cmd in ("nofull", "full"):
            self.st["full_enabled"] = cmd == "full"
            self.notify(f"Full-port trades are {'ON' if cmd == 'full' else 'OFF'}.", "Setting", tags="gear")
        elif cmd == "loose":
            self.st["loose_day"] = now_et().date().isoformat()
            self.notify("For the rest of today the bot takes more setups: looser option rules, and a so-so grade "
                        "from Claude is OK. Stops and exits stay the same.\nSend 'strict 1k' to go back.",
                        "Less picky today", tags="mag")
        elif cmd == "strict":
            self.st.pop("loose_day", None)
            self.notify("Back to the normal filters.", "Normal filters", tags="straight_ruler")
        elif cmd == "buy":
            self.manual_buy(text)
        elif cmd == "help":
            B.notify("status 1k: account and open trades\nhelp 1k: this list\npause 1k / resume 1k: stop or restart new trades\n"
                     "close 1k: sell every open trade now\nclose NVDA 1k: sell just the NVDA trade\nkill 1k: sell everything and stop\nfull 1k / nofull 1k: full-port on/off\n"
                     "loose 1k / strict 1k: less picky today / back to normal\n"
                     "buy NVDA 142P 12/5 1k: buy that option now (add 'qty 2' to cap contracts); normal stop and exits\n"
                     "yes 1k / no 1k: accept or skip Claude's filter suggestion\nnofilters 1k: switch every suggested filter off"
                     + ("\nCommands that change anything need your PIN at the end, e.g. 'kill 1k 1234'." if S.CONTROL_PIN else ""),
                     "Commands", "low", "information_source")
        self.save()

    def kill(self, why: str):
        self.st["killed"] = True
        self.save()
        for p in self.positions():
            try:
                self.exit(p, R.Exit(p["qty"], why, "kill"))
            except Exception as e:
                B.log.warning("[1k] kill exit failed: %s", e)
        left = {}
        if not C.DRY_RUN:
            # The memory can be out of date, so also sell any watchlist option Alpaca still holds
            try:
                for sym, (q, _) in self._held_options().items():
                    trader.cancel_open_sells(self.client, sym)
                    sold, _ = trader.sell(self.client, sym, q, 0.0, 0.0, urgent=True)
                    if sold < q:
                        left[sym] = q - sold
            except Exception as e:
                B.log.warning("[1k] kill sweep failed: %s", e)
                left["(could not check)"] = 0
        msg = (f"{why}.\nEverything is sold and trading is stopped." if not left else
               f"{why}.\nTrading is stopped, but these could not be sold now (market closed or no bid): "
               f"{', '.join(R.contract_label(s) for s in left)}. Check the Alpaca app.")
        self.notify(msg + "\nSend 'resume 1k' to restart.", "KILLED", "high", title="KILLED: trading stopped",
                    tags="rotating_light")

    # ---------- managing the open trades ----------
    def manage(self, now: datetime, next_day: date):
        """Manage every open trade. A failure on one trade does not stop the others from being checked."""
        err = None
        for p in self.positions():
            try:
                self._manage_one(p, now, next_day)
            except Exception as e:
                B.log.warning("[1k] managing %s failed: %s", p.get("symbol"), e)
                self.record_error(f"managing {p.get('symbol')}: {e}")
                err = err or e
        if err:
            raise err

    def _manage_one(self, p: dict, now: datetime, next_day: date):
        # 1) Did the stop at Alpaca fill (maybe while this program was down)?
        q, px = trader.stop_filled(self.client, p.get("stop_id"))
        if q:
            self.finish(p, px, q, R.Exit(q, "stop filled at Alpaca", "stop"))
            return
        held = self.held_qty(p["symbol"]) if not C.DRY_RUN else p["qty"]
        if held == 0 and not C.DRY_RUN:
            px = self.closing_fill(p) or p.get("last_mark", p["entry"])
            self.problem(f"{R.contract_label(p['symbol'])} is no longer in the account, but the bot did not sell it. "
                         f"Recording it closed at ${px:.2f}.")
            self.finish(p, px, p["qty"], R.Exit(p["qty"], "position gone", "unknown"))
            return
        if held != p["qty"]:   # a stop or exit filled in part, or a buy filled late: Alpaca's number wins
            self.problem(f"{R.contract_label(p['symbol'])}: memory said {p['qty']} contracts, Alpaca holds {held}. "
                         f"Using Alpaca's number and re-placing the stop.")
            trader.cancel_open_sells(self.client, p["symbol"])
            p["qty"], p["stop_id"] = held, None
            self.set_position(p)
        # 2) Make sure a stop for the full quantity is resting at Alpaca
        active, stop_qty = trader.stop_state(self.client, p.get("stop_id"))
        if active and stop_qty is not None and stop_qty != p["qty"]:
            trader.cancel_open_sells(self.client, p["symbol"])
            active = False
        if active is False:
            p["stop_id"] = trader.place_stop(self.client, p["symbol"], occ_root(p["symbol"]), p["qty"], p["stop"])
            if not p["stop_id"] and not p.get("stop_alerted"):
                p["stop_alerted"] = True
                self.problem(f"{R.contract_label(p['symbol'])}: no stop order is resting at Alpaca and placing one failed. "
                             f"The bot still watches the -{R.stop_pct(p['tier']):.0%} stop every {S.LOOP_SEC:.0f} s "
                             f"while it runs, but nothing protects the trade if it stops. Check the Alpaca app.")
            elif p["stop_id"] and p.get("stop_alerted"):
                p["stop_alerted"] = False
                self.notify(f"Stop ${p['stop']:.2f} for {p['qty']} contracts is resting at Alpaca again.", "Stop restored",
                            title=f"Stop restored {R.contract_label(p['symbol'])}", tags="shield")
            self.set_position(p)
        # 3) Price-based exits
        bid, ask, ts = data.option_quote(p["symbol"])
        fresh = ts is not None and (datetime.now(timezone.utc) - ts).total_seconds() <= S.QUOTE_MAX_AGE_SEC
        if bid <= 0 or ask <= 0:
            # No usable quote: price exits can't be judged, but end-of-day and expiry exits must still happen
            ex = R.exit_decision({**p, "expiry": date.fromisoformat(p["expiry"]), "stop": 0.0, "level": None,
                                  "tp1_done": False}, p.get("last_mark", p["entry"]), now, None, next_day,
                                 getattr(self, "close_today", None))
            if ex and ex.kind in ("time", "expiry"):
                self.exit(p, ex, max(bid, 0.0), max(ask, 0.0))
            return
        mark = (bid + ask) / 2
        p["last_mark"] = mark
        p["high"] = max(p.get("high", p["entry"]), mark)
        p["low"] = min(p.get("low", p["entry"]), mark)
        p = R.lock_step(p, mark, S.LOCK_ARM)
        self.set_position(p)
        under = self.bars.get(p["root"])
        last_close = float(under["close"].iloc[-1]) if under is not None and len(under) else None
        ex = R.exit_decision({**p, "expiry": date.fromisoformat(p["expiry"])}, mark, now, last_close, next_day,
                             getattr(self, "close_today", None))
        if ex and (fresh or ex.kind in ("time", "expiry", "setup_stop")):
            self.exit(p, ex, bid, ask)

    def held_qty(self, symbol: str) -> int:
        """Contracts Alpaca holds. 0 only when Alpaca says the position does not exist (checked twice);
        a timeout or server error raises, so a hiccup is never mistaken for 'the trade is gone'."""
        try:
            return int(float(self.client.get_open_position(symbol).qty))
        except Exception as e:
            txt = str(e).lower()
            if getattr(e, "status_code", None) != 404 and "does not exist" not in txt and "not found" not in txt:
                raise
        for pos in self.client.get_all_positions():
            if pos.symbol == symbol:
                return int(float(pos.qty))
        return 0

    def exit(self, p: dict, ex: R.Exit, bid: float | None = None, ask: float | None = None):
        if bid is None or ask is None:
            try:
                bid, ask, _ = data.option_quote(p["symbol"])
            except Exception:
                bid, ask = p.get("last_mark", p["entry"]), 0.0
        trader.cancel(self.client, p.get("stop_id"))
        trader.cancel_open_sells(self.client, p["symbol"])   # anything else holding the contracts
        q, px = trader.stop_filled(self.client, p.get("stop_id"))  # filled while we were cancelling?
        if q:
            self.finish(p, px, q, R.Exit(q, "stop filled at Alpaca", "stop"))
            return
        qty = min(ex.qty, p["qty"])
        sold, px = trader.sell(self.client, p["symbol"], qty, bid, ask or 0.0, urgent=R.exit_is_urgent(ex.kind),
                               steps=R.ladder_steps(ex.kind))
        if sold <= 0:   # nothing filled (halt, no bid, market closed): still holding, so protect it again
            p["stop_id"] = trader.place_stop(self.client, p["symbol"], occ_root(p["symbol"]), p["qty"], p["stop"])
            self.set_position(p)
            self.problem(f"{R.contract_label(p['symbol'])}: tried to sell ({ex.reason}) but nothing filled. Still holding "
                         f"{p['qty']}, stop re-placed at ${p['stop']:.2f}. Trying again on the next check.")
            return
        fc = R.fill_cost("sell", bid or 0, ask or 0, px)
        if fc["slip"] is not None:
            p["exit_slip_q"] = p.get("exit_slip_q", 0.0) + fc["slip"] * sold
            p["exit_slip_pct_q"] = p.get("exit_slip_pct_q", 0.0) + fc["slip_pct"] * sold
            p["exit_q"] = p.get("exit_q", 0) + sold
            p["exit_bid"], p["exit_ask"] = bid, ask
        if sold < p["qty"]:   # take profit 1 on 2+ contracts, or an exit that filled only in part
            p["realized"] = p.get("realized", 0.0) + (px - p["entry"]) * sold * 100
            p["qty"] -= sold
            if ex.kind == "tp1":
                p["tp1_done"] = True
                p["stop"] = p["entry"]
            p["stop_id"] = trader.place_stop(self.client, p["symbol"], occ_root(p["symbol"]), p["qty"], p["stop"])
            self.set_position(p)
            if ex.kind == "tp1":
                title, body = R.trim_alert(p["symbol"], sold, p["entry"], px, p["qty"], p["stop"])
                self.notify(body, "SELL (half)", title=title, tags="moneybag")
            else:
                self.problem(f"{R.contract_label(p['symbol'])}: sold only {sold} of {sold + p['qty']} ({ex.reason}). Holding "
                             f"{p['qty']} with the stop at ${p['stop']:.2f}; trying again on the next check.")
            return
        if ex.kind == "tp1":
            p["tp1_done"] = True
            if p.get("realized", 0.0) == 0.0:   # the whole trade went at TP1 (one contract): test letting it run
                try:
                    runners = store.get("runners") or []
                    runners.append(R.runner_ghost(p, (bid + ask) / 2 if bid and ask else px, px))
                    store.put("runners", runners)
                except Exception as e:
                    B.log.info("[1k] could not start the paper runner: %s", e)
        self.finish(p, px, sold, ex)

    def closing_fill(self, p: dict) -> float | None:
        """Average price of the sells that closed this contract while the program was not watching."""
        since = datetime.fromisoformat(p.get("opened") or (datetime.now(timezone.utc) - timedelta(days=7)).isoformat())
        rows = [o for o in trader.recent_orders(self.client, since)
                if o["symbol"] == p["symbol"] and o["side"] == "sell" and o["status"] == "filled" and o["qty"] > 0]
        q = sum(o["qty"] for o in rows)
        return sum(o["qty"] * o["price"] for o in rows) / q if q else None

    def finish(self, p: dict, px: float, qty: int, ex: R.Exit):
        if ex.kind == "time" and px > 0:   # paper test: what if it had been held overnight instead?
            try:
                holds = store.get("holds") or []
                holds.append(R.hold_ghost({**p, "qty": qty}, px, now_et().date()))
                store.put("holds", holds)
            except Exception as e:
                B.log.info("[1k] could not start the overnight-hold test: %s", e)
        pnl = p.get("realized", 0.0) + (px - p["entry"]) * qty * 100
        if p.get("lock_armed") and p.get("cost"):   # lock-in test: log only
            store.put("lock_results", (store.get("lock_results") or [])[-500:] +
                      [{"trade_id": p.get("trade_id"), "hit": bool(p.get("lock_hit")), "actual": round(pnl / p["cost"], 4)}])
        slip = None
        if ex.kind == "stop" and not p.get("tp1_done"):
            planned = -R.stop_pct(p["tier"])
            slip = round((planned - (px / p["entry"] - 1)) * 100, 1)
        result = "win" if pnl > 0 else "loss" if pnl < 0 else "flat"
        eq_n = p.get("exit_q", 0)
        store.close_trade(p["trade_id"], closed=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          exit=px, pnl=round(pnl, 2), kind=ex.kind, slip=slip, reason=ex.reason,
                          exit_bid=p.get("exit_bid"), exit_ask=p.get("exit_ask"),
                          exit_slip=round(p["exit_slip_q"] / eq_n, 4) if eq_n else None,
                          exit_slip_pct=round(p["exit_slip_pct_q"] / eq_n, 4) if eq_n else None,
                          fees=round(S.FEE_PER_CONTRACT_SIDE * 2 * p.get("qty_open", qty), 2),
                          mfe=round(max(p.get("high", p["entry"]), px) / p["entry"] - 1, 4) if p["entry"] else None,
                          mae=round(min(p.get("low", p["entry"]), px) / p["entry"] - 1, 4) if p["entry"] else None)
        self.st = R.after_close(self.st, result, now_et().date())
        self.save()
        self.drop_position(p)
        eq = float(self.account().equity) if not C.DRY_RUN else 0
        day0 = self.st.get("day_start_equity")
        title, body, tags = R.sell_alert(p["symbol"], qty, p["entry"], px, pnl, p["cost"], R.EXIT_WORDS.get(ex.kind, ex.reason),
                                         R.held_for(p.get("opened"), datetime.now(timezone.utc)), eq,
                                         eq - day0 if eq and day0 else None)
        if self.st.get("pause_until", "") > now_et().date().isoformat():
            body += f"\nNo new trades until {self.st['pause_until']}: {self.st['pause_why']}."
        self.notify(body, "SELL", title=title, tags=tags)

    # ---------- looking for a trade ----------
    def scan(self, now: datetime, acct, equity: float):
        st = self.st
        prep = store.get("prep") or {}
        earn = prep.get("earnings", {})
        plan = prep.get("plan") or {}
        avoid = set(plan.get("avoid", []))
        spy = self.bars.get("SPY")
        if spy is None or not data.last_trade_age_ok(spy, now):
            return "SPY data stale"
        news_rows = global_state.recent_scores(hours=2, min_materiality=S.NEWS_MIN_MATERIALITY)
        raw = []
        for sym in S.WATCHLIST:
            df = self.bars.get(sym)
            if df is None or not data.last_trade_age_ok(df, now):
                continue
            if sym in avoid or earn.get(sym) == "unknown":
                continue
            for sig in (R.orb_signal(sym, df, now),
                        R.pullback_signal(sym, df, self.daily.get(sym, []), now) if sym in self.daily else None,
                        R.news_signal(sym, df, R.strong_news([r for r in news_rows if r["symbol"] == sym],
                                                             datetime.now(timezone.utc)), now)):
                if sig:
                    raw.append(sig)
        # One key per setup per 5-min bar: it is scored once and tried once
        sigs = []
        for sig in R.merge_signals(raw):
            sig.extra["key"] = (f"{sig.symbol}|{'+'.join([sig.setup, *sig.extra.get('also', [])])}|{sig.direction}|"
                                f"{self.bars[sig.symbol].index[-1].isoformat()}")
            sigs.append(sig)
        # Setup scoreboard: every new setup is recorded, whatever happens to it next
        scored = st.setdefault("scored", [])
        board = {}
        for sig in sigs:
            if sig.extra["key"] not in scored:
                scored.append(sig.extra["key"])
                rec = R.setup_record(sig, self.bars[sig.symbol], now)
                if rec:
                    board[sig.extra["key"]] = rec
        ps = self.positions()
        why = R.entry_block(st, now, equity, self.deposits(), len(ps), S.FOMC_DAYS,
                            getattr(self, "close_today", None))
        busy = R.busy_roots(ps)
        try:
            todo = [] if why else [s for s in sigs if s.extra["key"] not in st.get("seen", [])]
            for sig in todo:
                st.setdefault("seen", []).append(sig.extra["key"])
            self.save()
            if todo and not C.DRY_RUN and set(self._held_options()) - {p["symbol"] for p in ps}:
                self._reconcile()   # Alpaca holds an option the memory lost: take it back instead of buying another
                why = "Alpaca holds an option the memory did not know about"
                todo = []
            rel = {s.symbol: R.rel_volume(self.bars.get(s.symbol)) or 0.0 for s in todo}
            todo = R.rank_signals(todo, plan.get("bias"), rel)
            for i, sig in enumerate(todo):
                rec = board.get(sig.extra["key"])
                store.event("setup", f"{sig.symbol} {'+'.join([sig.setup, *sig.extra.get('also', [])])} {sig.direction}")
                if sig.symbol in busy:
                    store.event("skip:held", f"{sig.symbol} {sig.setup} {sig.direction}: already in an open {sig.symbol} trade")
                    if rec:
                        rec["fate"] = "already in a trade"
                    continue
                if not R.spy_agrees(spy, sig.direction) and not R.loose_on(st, now.date()):
                    store.event("skip:spy", f"{sig.symbol} {sig.setup} {sig.direction}: SPY disagrees")
                    if rec:
                        rec["fate"] = "SPY against it"
                    continue
                self.skip_why = "skipped"
                if self.try_trade(sig, now, acct, equity, earn):
                    if rec:
                        rec["fate"] = "traded"
                    for later in todo[i + 1:]:
                        if board.get(later.extra["key"]):
                            board[later.extra["key"]]["fate"] = "another setup traded"
                    return None
                if rec:
                    rec["fate"] = self.skip_why
            return why
        finally:
            for rec in board.values():
                if rec["fate"] is None:
                    rec["fate"] = "blocked" if why else "skipped"
                    if why:
                        rec["why"] = why[:80]
            if board:
                store.put("board_open", (store.get("board_open") or []) + list(board.values()))

    def try_trade(self, sig: R.Signal, now: datetime, acct, equity: float, earn: dict) -> bool:
        df = self.bars[sig.symbol]
        spot = float(df["close"].iloc[-1])
        cash = float(acct.cash)
        today = now.date()
        e = earn.get(sig.symbol)
        cands = data.candidates(self.client, sig.symbol, sig.direction, spot, today)
        self.record_chain(sig.symbol, sig.direction, cands)
        full_budget = R.budget_for("full", equity, cash)
        loose = R.loose_on(self.st, today)
        pick, reasons = R.pick_contract(cands, sig.symbol, today, date.fromisoformat(e) if e else None,
                                        R.budget_for("standard", equity, cash), getattr(self, "next_day", None),
                                        loose=loose)
        if not pick:
            store.event("skip:contract", f"{sig.symbol} {sig.setup} {sig.direction}: no contract passed ({reasons})")
            self.skip_why = "no good contract"
            return False
        review = None
        rv = R.realized_vol(self.daily.get(sig.symbol, []))
        ratio = R.iv_ratio(pick.get("iv"), rv)
        if ratio is not None and ratio >= S.PRICEY_IV_RATIO and self.pricey_filter_on():
            store.event("skip:pricey", f"{pick['symbol']}: implied volatility {ratio:.1f}x the stock's real moves "
                                       f"(limit {S.PRICEY_IV_RATIO:.1f}x)")
            self.skip_why = "option too pricey"
            return False
        try:
            shadow = R.shadow_filters(sig, now, df, self.daily.get(sig.symbol, []), self.bars.get("SPY"))
        except Exception as e:
            B.log.info("[1k] shadow filters failed: %s", e)
            shadow = {}
        blocked = R.filter_block(shadow, store.get("filters_on") or [])
        if blocked:
            store.event("skip:filter", f"{sig.symbol} {sig.setup} {sig.direction}: filter '{blocked}' "
                                       f"({R.SHADOW_FILTERS.get(blocked, '')})")
            self.skip_why = f"filter {blocked}"
            return False
        if S.USE_CLAUDE:
            board = store.get("board_results") or []
            mine = [t for t in store.closed_trades() if (t.get("setup") or "").split("+")[0] == sig.setup]
            review = brain.review({
                "setup": sig.setup, "also": sig.extra.get("also", []), "direction": sig.direction, "symbol": sig.symbol,
                "why": sig.note, "underlying_last_12_bars_5min": df.tail(12).round(2).reset_index().astype(str).values.tolist(),
                "vwap": round(float(R.vwap(df).iloc[-1]), 2), "spy_last": round(float(self.bars["SPY"]["close"].iloc[-1]), 2),
                "spy_vwap": round(float(R.vwap(self.bars["SPY"]).iloc[-1]), 2),
                "news": [r for r in global_state.recent_scores(sig.symbol, hours=24)][:8],
                "game_plan": (store.get("prep") or {}).get("plan"),
                "contract": {k: pick[k] for k in ("symbol", "expiry", "strike", "delta", "bid", "ask", "oi")},
                "account_equity": round(equity, 2), "time_new_york": now.strftime("%H:%M"),
                "recent_trades": store.closed_trades()[-5:],
                "rel_volume_last_bar": R.rel_volume(df),
                "option_iv": pick.get("iv"), "realized_vol_20d": rv, "iv_vs_realized": R.iv_ratio(pick.get("iv"), rv),
                "days_to_expiry": (pick["expiry"] - today).days,
                "setup_scoreboard": {"this_setup_and_direction": R.scoreboard_stats(board, sig.setup, sig.direction),
                                     "this_symbol": R.scoreboard_stats(board, symbol=sig.symbol)},
                "my_trades_with_this_setup": {"n": len(mine), "wins": sum(t["pnl"] > 0 for t in mine),
                                              "net": round(sum(t["pnl"] for t in mine), 2)},
                "recent_lessons": self.recent_lessons()})
        if review is None:
            if sig.setup == "news" and not sig.extra.get("also"):
                store.event("skip:claude", f"{sig.symbol} news setup: Claude unavailable")
                self.skip_why = "Claude unavailable (news setup)"
                return False
            review = {"take": True, "grade": "A", "reason": "rules only (Claude unavailable)"}
        if not review["take"] and loose and review.get("grade") == "B":
            review = {**review, "take": True, "reason": f"less picky day: took a B. {review.get('reason', '')}"}
        if not review["take"]:
            store.event("skip:claude", f"{sig.symbol} {sig.setup} {sig.direction}: Claude {review['grade']}: {review['reason']}")
            self.add_ghost(sig, pick, review)
            self.skip_why = "Claude said no"
            return False
        if not C.DRY_RUN:
            try:
                b2, a2, _ = data.option_quote(pick["symbol"])
            except Exception:
                b2 = a2 = 0
            if b2 > 0 and a2 > 0:
                pick = {**pick, "bid": b2, "ask": a2}
            bad = R.contract_problems(pick, sig.symbol, today, date.fromisoformat(e) if e else None,
                                      getattr(self, "next_day", None), loose=loose)
            late = R.entry_block(self.st, now_et(), equity, self.deposits(), len(self.positions()), S.FOMC_DAYS,
                                 getattr(self, "close_today", None))
            if bad or late:
                store.event("skip:contract", f"{pick['symbol']}: after Claude's review: {late or bad}")
                self.skip_why = "changed during Claude's review"
                return False
        tier, tier_why = R.choose_tier(sig, review["grade"], True, self.st, R.iso_week(today))
        budget = full_budget if tier == "full" else R.budget_for("standard", equity, cash)
        mult = R.vol_size_mult(rv, S.VOL_TARGET, S.VOL_SIZE_FLOOR) if S.VOL_SIZE and tier == "standard" else 1.0
        qty = R.sized_qty(budget, mult, pick["ask"])
        if qty < 1:
            store.event("skip:size", f"{pick['symbol']}: one contract costs more than the {tier} budget")
            self.skip_why = "too expensive"
            return False
        shadow["old_contract_rules"] = bool(R.contract_problems(pick, sig.symbol, today, None, None, strict=True))
        shadow["loose_mode"] = loose and (bool(R.contract_problems(pick, sig.symbol, today, None, None))
                                          or not R.spy_agrees(self.bars["SPY"], sig.direction)
                                          or review.get("grade") == "B")
        if sig.symbol not in S.ETFS:
            shadow["later_expiry"] = (pick["expiry"] - today).days > S.MAX_DTE
        if ratio is not None:
            shadow["pricey_option"] = ratio >= S.PRICEY_IV_RATIO
        try:
            context = R.trade_context(sig, now, df, self.daily.get(sig.symbol, []), self.bars.get("SPY"))
        except Exception as e:
            B.log.info("[1k] trade context failed: %s", e)
            context = {}
        if ratio is not None:
            context.update(iv=pick.get("iv"), rv20=rv, iv_ratio=ratio)
        context["size_mult"] = mult
        try:   # odds check: the option's own price, logged next to Claude's win chance (never used to decide)
            context["odds_win"] = R.odds_win((pick["bid"] + pick["ask"]) / 2, pick.get("delta"), spot, pick.get("iv"),
                                             R.minutes_to(now, S.TIME_STOP), S.TP1, R.stop_pct(tier))
        except Exception as e:
            B.log.info("[1k] odds check failed: %s", e)
        setup = "+".join([sig.setup, *sig.extra.get("also", [])])
        p = self._buy_and_track(pick, sig.symbol, sig.direction, setup, tier, qty, equity, review, sig.level,
                                shadow, context)
        if not p:
            self.skip_why = "not filled"
            return False
        title, body = R.buy_alert(pick["symbol"], p["qty"], p["entry"], p["stop"],
                                  R.stop_pct(tier), S.TP1, S.TP2, setup, sig.note, review["grade"],
                                  review.get("win_prob"), review["reason"], tier,
                                  tier_why if tier == "standard" and review["grade"] == "A+" else "")
        if mult < 1:
            body += f"\nSmaller bet ({mult:.0%} of normal): {sig.symbol} has been jumpy lately."
        if context.get("odds_win") is not None:
            body += f"\nWin chance from the option's price alone: {context['odds_win']:.0%}."
        self.notify(body, "BUY", title=title, tags="green_circle")
        return True

    def _buy_and_track(self, pick: dict, root: str, direction: str, setup: str, tier: str, qty: int, equity: float,
                       review: dict, level, shadow: dict, context: dict) -> dict | None:
        """Buy, place the resting stop, and remember the trade. Shared by the bot's own setups and your picks,
        so both get exactly the same stop, take-profits, trailing and time exits."""
        filled, px = trader.buy(self.client, pick["symbol"], root, qty, pick["bid"], pick["ask"])
        if not filled:
            store.event("skip:fill", f"{pick['symbol']} not filled within 60 s")
            return None
        stop = round(px * (1 - R.stop_pct(tier)), 2)
        stop_id = trader.place_stop(self.client, pick["symbol"], root, filled, stop)
        cost = px * filled * 100
        opened = datetime.now(timezone.utc).isoformat(timespec="seconds")
        fc = R.fill_cost("buy", pick["bid"], pick["ask"], px)
        tid = store.open_trade(opened=opened, symbol=pick["symbol"],
                               underlying=root, setup=setup,
                               direction=direction, tier=tier, qty=filled, entry=px, cost=cost,
                               equity_before=equity, claude=json.dumps(review), feed=S.OPTION_FEED,
                               entry_bid=pick["bid"], entry_ask=pick["ask"], entry_slip=fc["slip"],
                               entry_slip_pct=fc["slip_pct"], entry_spread_pct=fc["spread_pct"],
                               shadow=json.dumps(shadow), context=json.dumps(context))
        p = {"trade_id": tid, "symbol": pick["symbol"], "root": root, "direction": direction,
             "setup": setup, "tier": tier, "qty": filled, "qty_open": filled, "entry": px, "stop": stop,
             "stop_id": stop_id, "tp1_done": False, "high": px, "low": px, "level": level,
             "expiry": pick["expiry"].isoformat(), "cost": cost, "realized": 0.0, "opened": opened}
        self.set_position(p)
        st = self.st
        today = now_et().date()
        st["trades_day"] = st.get("trades_day", 0) + 1
        st["trades_week"] = st.get("trades_week", 0) + 1
        if tier == "full":
            wk = R.iso_week(today)
            st["full_count"] = (st.get("full_count", 0) if st.get("full_week") == wk else 0) + 1
            st["full_week"] = wk
        self.save()
        return p

    # ---------- live option chains for the dashboard's Trade screen ----------
    def answer_chain(self, text: str, sent: float) -> dict | None:
        """Answer one 'chain NVDA [date] #id' request: fetch the chain and publish it to
        <CONTROL_TOPIC>-chain, where the dashboard picks it up. Requests older than a minute are skipped."""
        req = R.parse_chain_request(text, now_et().date())
        if not req or time.time() - sent > 60:
            return None
        today = now_et().date()
        try:
            spot, exps, exp, rows = data.chain_view(self.client, req["sym"], req["expiry"], today)
            body = R.chain_payload(req["sym"], spot, exps, exp, rows, req["rid"], today, getattr(self, "next_day", None))
            if not exps:
                body["error"] = f"no options found for {req['sym']}"
        except Exception as e:
            B.log.warning("[1k] chain for %s failed: %s", req["sym"], e)
            body = {"rid": req["rid"], "sym": req["sym"], "error": f"could not load {req['sym']} ({type(e).__name__})"}
        urllib.request.urlopen(urllib.request.Request(
            f"https://ntfy.sh/{C.CONTROL_TOPIC}-chain", data=json.dumps(body, separators=(",", ":")).encode(),
            headers={"Title": f"chain {req['sym']}", "Priority": "min"}), timeout=10)
        return body

    def serve_chains(self):
        """Background thread while the bot runs: listens to the control topic as a stream, so a chain lookup
        from the dashboard is answered within a second or two (orders still go through the normal command
        loop with its PIN check). It never trades; it only reads prices."""
        if not C.CONTROL_TOPIC:
            return

        def loop():
            since, wait = str(int(time.time())), 2
            while True:
                try:
                    url = f"https://ntfy.sh/{C.CONTROL_TOPIC}/json?since={since}"
                    with urllib.request.urlopen(url, timeout=120) as r:
                        wait = 2
                        for line in r:
                            try:
                                msg = json.loads(line)
                            except ValueError:
                                continue
                            if msg.get("event") != "message":
                                continue
                            since = msg.get("id") or since
                            text = msg.get("message") or ""
                            if text.lower().startswith("chain "):
                                try:
                                    self.answer_chain(text, float(msg.get("time") or time.time()))
                                except Exception as e:
                                    B.log.warning("[1k] chain answer failed: %s", e)
                except Exception as e:
                    B.log.info("[1k] chain listener reconnecting (%s)", type(e).__name__)
                    time.sleep(wait)
                    wait = min(wait * 2, 60)

        import threading
        threading.Thread(target=loop, name="chains", daemon=True).start()

    # ---------- your own pick ("buy" from the phone or the dashboard) ----------
    def manual_buy(self, text: str):
        """Buy the option you named, with the normal size (50%), stop, take-profits, trailing and time exits.
        Claude does not grade it and the bot's contract filters do not apply, but every account limit does
        (hours, and any kill floor, open-trade limit, loss pause or trade cap that is switched on)."""
        now = now_et()
        today = now.date()

        def no(why):
            store.event("manual:refused", f"{text[:80]}: {why}")
            self.notify(f"Not bought: {why}.", "Your pick", title="Your pick: not bought", tags="no_entry")

        occ, cap, problem = R.parse_buy(text, today, S.CONTROL_PIN)
        if problem:
            return no(problem)
        info = R.parse_occ(occ)
        acct = self.account()
        equity, cash = float(acct.equity), float(acct.cash)
        self.roll(now, equity)
        ps = self.positions()
        why = R.manual_block(self.st, now, equity, self.deposits(), len(ps), S.FOMC_DAYS,
                             getattr(self, "close_today", None))
        if not why and any(p["symbol"] == occ for p in ps):
            why = f"you already hold {R.contract_label(occ)}"
        if not why and not C.DRY_RUN and set(self._held_options()) - {p["symbol"] for p in ps}:
            why = "Alpaca holds an option the bot's memory does not know about yet; try again in a minute"
        if why:
            return no(why)
        try:
            bid, ask, _ = data.option_quote(occ)
        except Exception as e:
            return no(f"could not get a price for {R.contract_label(occ)} ({type(e).__name__}); check the strike and date")
        budget = R.budget_for("standard", equity, cash)
        bad = R.manual_problems(info, bid, ask, today, getattr(self, "next_day", None), budget)
        if bad:
            return no("; ".join(bad))
        qty = R.contracts_for(budget, ask)
        if cap:
            qty = min(qty, cap)
        roots = store.get("manual_roots") or []
        if info["root"] not in roots:
            store.put("manual_roots", (roots + [info["root"]])[-20:])
        review = {"take": True, "grade": "manual", "reason": "your pick"}
        pick = {"symbol": occ, "bid": bid, "ask": ask, "expiry": info["expiry"]}
        p = self._buy_and_track(pick, info["root"], info["direction"], "manual", "standard", qty, equity, review,
                                None, {}, {})
        if not p:
            return no("the order did not fill within 60 seconds (nothing was bought)")
        title, body = R.buy_alert(occ, p["qty"], p["entry"], p["stop"], R.stop_pct("standard"), S.TP1, S.TP2,
                                  "manual", "you picked this option", "manual", None, "your pick", "standard", "")
        self.notify(body, "BUY", title=title, tags="green_circle")

    # ---------- trades Claude said no to, followed on paper ----------
    def add_ghost(self, sig, pick: dict, review: dict):
        if not (pick.get("ask") or 0) > 0:
            return
        entry = float(pick["ask"])   # what buying would have cost
        ghosts = store.get("ghosts") or []
        ghosts.append({"symbol": pick["symbol"], "root": sig.symbol, "direction": sig.direction, "setup": sig.setup,
                       "tier": "standard", "qty": 2, "qty0": 2, "entry": entry,
                       "stop": round(entry * (1 - R.stop_pct("standard")), 2), "tp1_done": False, "high": entry,
                       "level": sig.level, "expiry": pick["expiry"].isoformat(), "realized": 0.0,
                       "opened": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       "grade": review.get("grade"), "win_prob": review.get("win_prob")})
        store.put("ghosts", ghosts[-10:])

    def track_ghosts(self, now: datetime, next_day: date):
        """Follow on paper (once a minute): trades Claude rejected, one-contract winners as if they had
        kept running, and 3:45 exits as if they had been held overnight."""
        if time.time() - getattr(self, "_ghost_t", 0) < 60:
            return
        self._ghost_t = time.time()
        for key, out_key in (("ghosts", "ghost_results"), ("runners", "runner_results"), ("holds", "hold_results")):
            items = store.get(key) or []
            if not items:
                continue
            keep, done = [], store.get(out_key) or []
            for g in items:
                bid, ask, _ = data.option_quote(g["symbol"])
                if bid <= 0 or ask <= 0:
                    keep.append(g)
                    continue
                under = self.bars.get(g["root"])
                last_close = float(under["close"].iloc[-1]) if under is not None and len(under) else None
                if key == "holds":
                    g, result = R.hold_step(g, (bid + ask) / 2, now, next_day, getattr(self, "close_today", None))
                else:
                    g, result = R.ghost_step(g, (bid + ask) / 2, now, last_close, next_day, getattr(self, "close_today", None))
                if result is None:
                    keep.append(g)
                elif key == "ghosts":
                    done.append({"opened": g["opened"], "symbol": g["symbol"], "grade": g.get("grade"),
                                 "win_prob": g.get("win_prob"), "result": round(result, 4)})
                    store.event("ghost", f"{g['symbol']} (Claude said no): {result:+.0%} on paper")
                elif key == "holds":
                    cps = g.get("checkpoints") or []
                    done.append({"opened": g.get("opened"), "symbol": g["symbol"], "trade_id": g.get("trade_id"),
                                 "actual": g["actual"], "day1": cps[0]["result"] if cps else round(result, 4),
                                 "result": round(result, 4)})
                    store.event("hold", f"{g['symbol']}: sold at 3:45 {g['actual']:+.0%}, holding would have made {result:+.0%}")
                else:
                    done.append({"opened": g.get("opened"), "symbol": g["symbol"], "trade_id": g.get("trade_id"),
                                 "actual": g["actual"], "result": round(result, 4)})
                    store.event("runner", f"{g['symbol']}: sold at {g['actual']:+.0%}, running would have made {result:+.0%}")
            store.put(key, keep)
            store.put(out_key, done[-500:])

    # ---------- setup scoreboard ----------
    def track_setups(self, final: bool = False):
        """Once a minute: score open setups with the latest bars. final=True (after the close) closes
        every open one with what is known. A setup from an earlier day is closed as it stands."""
        if not final and time.time() - getattr(self, "_board_t", 0) < 60:
            return
        self._board_t = time.time()
        recs = store.get("board_open") or []
        if not recs:
            return
        today = now_et().date().isoformat()
        keep, done = [], []
        for rec in recs:
            stale = rec.get("day") != today
            rec, fin = R.setup_update(rec, None if stale else self.bars.get(rec["sym"]), final or stale)
            (done if fin else keep).append(rec)
        store.put("board_open", keep)
        if done:
            store.put("board_results", ((store.get("board_results") or []) + done)[-S.SCOREBOARD_KEEP:])

    # ---------- Claude's after-close review ----------
    def recent_lessons(self, days: int = 3) -> list:
        return [{k: x.get(k) for k in ("day", "lessons", "watch_tomorrow")} for x in (store.get("lessons") or [])[-days:]]

    def daily_review(self, now: datetime):
        """Once a day after the close: Claude reads the day and writes 3 lessons, kept for the next game plan
        and trade reviews, and sent to the phone. Text only: it changes no rule, limit or order."""
        today = now.date().isoformat()
        if self.st.get("review_day") == today or self.st.get("summary_day") != today:
            return None
        self.st["review_day"] = today
        self.save()
        try:
            self.track_setups(final=True)
        except Exception as e:
            B.log.info("[1k] scoring today's setups failed: %s", e)
        board = [r for r in (store.get("board_results") or []) if r.get("day") == today]
        trades = [t for t in store.closed_trades() if (t.get("closed") or "") and
                  datetime.fromisoformat(t["closed"]).astimezone(ET).date().isoformat() == today]
        if not S.USE_CLAUDE or not (board or trades):
            return None
        keys = ("sym", "setup", "dir", "time", "fate", "m30", "m60", "close", "best", "worst")
        day0 = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
        payload = {"day": today,
                   "trades": [{k: t.get(k) for k in ("symbol", "setup", "direction", "entry", "exit", "pnl", "kind",
                                                     "reason", "claude", "mfe", "mae")} for t in trades],
                   "setups": [{k: r.get(k) for k in keys} for r in board][-120:],
                   "setup_scoreboard_today": R.scoreboard_report(board, min_n=3),
                   "setup_scoreboard_all_time": R.scoreboard_report(store.get("board_results") or []),
                   "trades_you_said_no_to": [g for g in (store.get("ghost_results") or []) if (g.get("opened") or "") >= day0],
                   "funnel": R.funnel_report(store.events_since(day0)),
                   "record": scorecard_line(R.scorecard(store.closed_trades(), S.REAL_COST_PER_CONTRACT)),
                   "your_earlier_lessons": self.recent_lessons(),
                   "filter_tests": R.shadow_report(store.closed_trades(), S.REAL_COST_PER_CONTRACT),
                   "filters_on": store.get("filters_on") or [],
                   "filters_you_may_suggest": {f: R.SHADOW_FILTERS[f] for f in S.PROPOSABLE_FILTERS}}
        out = brain.lessons(payload)
        if not out:
            return None
        hist = (store.get("lessons") or []) + [{"day": today, **out}]
        store.put("lessons", hist[-20:])
        store.event("lessons", json.dumps(out)[:1900])
        try:
            out["suggestion"] = self.offer_proposal(out.get("proposal"), today)
        except Exception as e:
            B.log.info("[1k] filter suggestion failed: %s", e)
        return out   # sent inside the evening wrap-up

    # ---------- news ----------
    def news(self, now: datetime):
        """Score fresh watchlist headlines with Claude every 5 minutes, 09:00-14:30 New York."""
        if not S.USE_CLAUDE or time.time() - self.last_news < 300 or not R.between(now, "09:00", S.ENTRY_END):
            return
        self.last_news = time.time()
        try:
            arts = [a for a in N.fetch_new_articles() if set(a["symbols"]) & set(S.WATCHLIST)]
            if arts and brain.available() is None and brain.CC.allow("held"):
                for i in range(0, len(arts), N.BATCH):
                    N.score(arts[i:i + N.BATCH])
        except Exception as e:
            B.log.warning("[1k] news scoring failed: %s", e)

    # ---------- reports ----------
    def status_text(self) -> str:
        acct = self.account()
        eq = float(acct.equity)
        dep = self.deposits()
        st = self.st
        lines = [f"Account: {fmt_money(eq)}"
                 + (f" ({R.fmt_signed(eq - st['day_start_equity'])} today)" if st.get("day_start_equity") else "")
                 + f". Cash free: {fmt_money(float(acct.cash))}."]
        if S.KILL_PCT:
            lines.append(f"Kill floor: {fmt_money(dep * S.KILL_PCT)}.")
        ps = self.positions()
        for p in ps:
            lines.append(f"Open: {R.plain_open(p)}, stop ${p['stop']:.2f}.")
        if not ps:
            lines.append("Open: nothing.")
        lines.append(f"Trades: {st.get('trades_day', 0)}{f' of {S.MAX_TRADES_DAY}' if S.MAX_TRADES_DAY else ''} today, "
                     f"{st.get('trades_week', 0)}{f' of {S.MAX_TRADES_WEEK}' if S.MAX_TRADES_WEEK else ''} this week.")
        flags = [k for k in ("killed", "paused") if st.get(k)]
        if st.get("pause_until", "") > now_et().date().isoformat():
            flags.append(f"no new trades until {st['pause_until']}")
        if st.get("full_enabled", S.FULL_PORT_ENABLED):
            flags.append("full-size trades on")
        if R.loose_on(st, now_et().date()):
            flags.append("less picky today")
        if R.brake_on(st, time.time()):
            flags.append("error brake on (no new buys)")
        if store.get("filters_on"):
            flags.append("filters on: " + ", ".join(store.get("filters_on")))
        if flags:
            lines.append("Note: " + ", ".join(flags) + ".")
        trades = store.closed_trades()
        lines.append(R.plain_record(R.scorecard(trades, S.REAL_COST_PER_CONTRACT)))
        lines += [x for x in (plain_yardstick_line(trades),) if x]
        lines.append("More numbers: your dashboard.")
        return "\n".join(lines)

    def daily_summary(self, now: datetime):
        today = now.date().isoformat()
        # 16:15 on a normal day, 13:15 on a half day (the last run of a half day can end before 16:15)
        close = getattr(self, "close_today", None) if getattr(self, "close_day", None) == now.date() else None
        if R.close_adjusted(now, close).time() < R.hm(S.SUMMARY) \
                or self.st.get("summary_day") == today:
            return
        self.st["summary_day"] = today
        self.save()
        # One evening message (2026-12-01, David: fewer, plainer alerts). It replaces 'Setups today',
        # 'Daily summary' and 'Claude's notes'. The detailed numbers live on the dashboard.
        notes = None
        try:
            notes = self.daily_review(now)
        except Exception as e:
            B.log.warning("[1k] after-close review failed: %s", e)
        day0 = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat(timespec="seconds")
        events = store.events_since(day0)
        trades = store.closed_trades()
        todays = [t for t in trades if t.get("closed") and
                  datetime.fromisoformat(t["closed"]).astimezone(ET).date() == now.date()]
        friday = now.weekday() == 4
        opens = self.positions()
        if not (todays or (opens and now.weekday() < 5) or notes or friday or self.st.get("trades_day")
                or self.st.get("problem_day") == today or any(e["kind"] == "setup" for e in events)):
            return
        try:
            eq = float(self.account().equity)
        except Exception:
            eq = None
        yard = plain_yardstick_line(trades) if friday else ""
        title, body = R.evening_wrap(eq, self.st.get("day_start_equity") if self.st.get("day") == today else None,
                                     todays, opens, events, R.scorecard(trades, S.REAL_COST_PER_CONTRACT), notes,
                                     friday, yard,
                                     R.early_line(trades, S.REAL_COST_PER_CONTRACT) if friday else "")
        B.notify(body, title, "low", "bar_chart")

    # ---------- main ----------
    def tick(self):
        now = now_et()
        self.commands()
        clock = self.client.get_clock()
        acct = self.account()
        equity = float(acct.equity)
        self.roll(now, equity)
        dep = self.deposits()
        if S.KILL_PCT and dep > 0 and equity <= dep * S.KILL_PCT and not self.st.get("killed"):
            self.kill(f"Equity {fmt_money(equity)} hit the floor ({S.KILL_PCT:.0%} of {fmt_money(dep)} deposited)")
            return
        if clock.is_open:
            # Protect the open trades first: nothing slow or fragile (Claude, news, earnings) runs before them
            syms = sorted(set(S.WATCHLIST) | {"SPY"} | R.busy_roots(self.positions()))
            try:
                self.bars = data.intraday_bars(syms, now)
            except Exception as e:
                B.log.warning("[1k] bars failed: %s", e)
                self.record_error(f"price data: {e}")
                self.bars = {}
            next_day = clock.next_open.astimezone(ET).date() if clock.next_open.astimezone(ET).date() > now.date() \
                else R.add_trading_days(now.date(), 1)
            try:
                self.close_today = clock.next_close.astimezone(ET).time()   # 13:00 on half days
                self.close_day = now.date()
            except Exception:
                self.close_today = None
            self.next_day = next_day
            self.manage(now, next_day)
            self.record_prices(now)
            try:
                self.track_ghosts(now, next_day)
            except Exception as e:
                B.log.info("[1k] paper-tracking rejected trades failed: %s", e)
            try:
                self.track_setups()
            except Exception as e:
                B.log.info("[1k] setup scoreboard failed: %s", e)
        try:
            self.prep(now)
        except Exception as e:
            B.log.warning("[1k] morning prep failed: %s", e)
        if not clock.is_open:
            self.daily_summary(now)   # also runs Claude's after-close review
            return
        if not self.daily:
            try:
                self.daily = data.daily_closes(S.WATCHLIST)
            except Exception as e:
                B.log.warning("[1k] daily closes failed: %s", e)
        self.news(now)
        why = self.brake_check() or self.scan(now, acct, equity)
        if why and why != self.st.get("last_block"):
            self.st["last_block"] = why
            B.log.info("[1k] no new entries: %s", why)

    def run(self, max_minutes: float | None = None):
        start = time.time()
        self.startup()
        end_et = None
        if max_minutes:
            today_end = now_et().replace(hour=16, minute=20, second=0, microsecond=0)
            end_et = min(now_et() + timedelta(minutes=max_minutes), today_end)
            try:
                clock = self.client.get_clock()
                no_session = not clock.is_open and clock.next_open.astimezone(ET).date() != now_et().date()
            except Exception as e:
                B.log.warning("[1k] clock check failed (%s); running anyway", e)
                no_session = False
            if now_et() >= today_end or no_session:
                B.log.info("[1k] no session left today; exiting")
                self.tick_safely()  # still answers phone commands and sends the summary
                return
        B.log.info("[1k] running%s", f" until {end_et:%H:%M} New York" if end_et else " (always on)")
        self.serve_chains()
        while True:
            self.tick_safely()
            if end_et and now_et() >= end_et:
                B.log.info("[1k] session slice done after %.0f min", (time.time() - start) / 60)
                return
            time.sleep(S.LOOP_SEC if self.market_open_cached() else 60)

    def market_open_cached(self) -> bool:
        if time.time() - getattr(self, "_clock_t", 0) > 60:
            self._clock_t = time.time()
            try:
                self._clock_open = bool(self.client.get_clock().is_open)
            except Exception:
                self._clock_open = False
        return self._clock_open

    def tick_safely(self) -> bool:
        try:
            self.tick()
            return True
        except Exception as e:
            B.log.exception("[1k] tick failed")
            self.record_error(f"{type(e).__name__}: {e}")
            last = store.get("last_error_alert") or 0
            if time.time() - last > 3600:
                store.put("last_error_alert", time.time())
                self.problem(f"Error: {type(e).__name__}: {str(e)[:200]}\nThe bot keeps running, and the stop at Alpaca "
                             f"still protects any open trade.")
            return False


def cost_line(trades: list) -> str:
    """The cost log in one line: what the fills gave up versus the mid, and what that adds up to per year."""
    if not trades:
        return ""
    first = datetime.fromisoformat(trades[0]["opened"]) if trades[0].get("opened") else datetime.now(timezone.utc)
    days = max(1.0, (datetime.now(timezone.utc) - first).total_seconds() / 86400)
    c = R.cost_report(trades, S.FEE_PER_CONTRACT_SIDE, days)
    if not c:
        return ""
    return (f"Costs ({c['trades']} trades, {S.OPTION_FEED} quotes): paid {c['entry_slip_pct']:+.1%} vs mid in, "
            f"{c['exit_slip_pct']:+.1%} out, spread {c['spread_pct']:.1%}; about {fmt_money(c['avg_round_trip'])} per round trip "
            f"x {c['trades_per_year']:.0f} trades/yr = {fmt_money(c['cost_per_year'])}/yr")


def spy_closes(refresh: bool = False) -> dict:
    """SPY daily closes {"YYYY-MM-DD": close}, kept in memory so the history grows past what one fetch returns.
    refresh=True fetches from Alpaca first (once a day at prep, and for the scorecard button)."""
    have = store.get("spy_closes") or {}
    if refresh:
        try:
            s = B.stock_daily_closes("SPY", days=400)
            have.update({d.date().isoformat(): round(float(v), 4) for d, v in s.items()})
            store.put("spy_closes", dict(sorted(have.items())[-800:]))
        except Exception as e:
            B.log.info("[1k] SPY closes for the yardstick failed: %s", e)
    return have


def yardstick_line(trades: list, refresh: bool = False) -> str:
    """Did we beat just holding SPY over the same days, and do our results simply follow the market?"""
    try:
        return R.yardstick_line(R.spy_yardstick(trades, spy_closes(refresh), S.REAL_COST_PER_CONTRACT))
    except Exception as e:   # a report line must never break the status message
        B.log.info("[1k] SPY yardstick failed: %s", e)
        return ""


def plain_yardstick_line(trades: list, refresh: bool = False) -> str:
    """The SPY comparison in plain words, for the phone."""
    try:
        return R.plain_yardstick(R.spy_yardstick(trades, spy_closes(refresh), S.REAL_COST_PER_CONTRACT))
    except Exception as e:   # a report line must never break the status message
        B.log.info("[1k] SPY yardstick failed: %s", e)
        return ""


def grade_lines(trades: list) -> str:
    """Report card for Claude's grades: does A+ really beat A and B after costs?"""
    card = R.grade_card(trades, S.REAL_COST_PER_CONTRACT)
    if not card:
        return ""
    order = ["A+", "A", "B", "rules only", "none"]
    rows = [f"{g}: {c['trades']} trades, win {c['win_rate']:.0%}, avg {fmt_money(c['avg'])}"
            for g, c in sorted(card.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else 9)]
    return "Grades: " + "; ".join(rows) + (" (under 20 trades each is mostly luck)" if min(c["trades"] for c in card.values()) < 20 else "")


def luck_line(trades: list) -> str:
    """Luck check: is the average result per trade clearly above $0, or still inside what luck explains?"""
    ci = R.expectancy_ci(trades, S.REAL_COST_PER_CONTRACT)
    if not ci:
        return ""
    return (f"Luck check ({ci['n']} trades): average {fmt_money(ci['mean'])} per trade after costs, "
            f"95% range {fmt_money(ci['lo'])} to {fmt_money(ci['hi'])}: {ci['verdict']}")


def claude_line(trades: list) -> str:
    """How good are Claude's win chances, and how did the trades it rejected do on paper?"""
    out = []
    b = R.brier(trades)
    if b and b["n"] >= 5:
        better = "better than" if b["brier"] < b["base"] else "no better than"
        out.append(f"Claude's win chances ({b['n']} trades): said {b['avg_prob']:.0%} on average, won {b['win_rate']:.0%}; "
                   f"score {b['brier']:.3f}, {better} guessing the average ({b['base']:.3f})")
    o = R.odds_brier(trades)
    if o and o["n"] >= 5:
        vs = (f"; on the same {o['n_both']} trades Claude scored {o['claude_both']:.3f} vs {o['odds_both']:.3f}"
              f" ({'Claude' if o['claude_both'] < o['odds_both'] else 'the odds check'} predicts better so far)"
              if o["n_both"] else "")
        out.append(f"Odds check ({o['n']} trades): said {o['avg_odds']:.0%} on average, won {o['win_rate']:.0%}; "
                   f"score {o['odds']:.3f}{vs}")
    ghosts = store.get("ghost_results") or []
    if ghosts:
        avg = sum(g["result"] for g in ghosts) / len(ghosts)
        taken = [t["pnl"] / t["cost"] for t in trades if t.get("cost")]
        tk = f"; trades it took: {sum(taken) / len(taken):+.0%}" if taken else ""
        out.append(f"Claude said no to {len(ghosts)} setups: on paper they averaged {avg:+.0%} per trade{tk}")
    return "\n".join(out)


def shadow_lines(trades: list) -> str:
    rows = R.shadow_report(trades, S.REAL_COST_PER_CONTRACT)
    g = R.pricey_gate(trades, S.REAL_COST_PER_CONTRACT, S.PRICEY_FILTER, S.PRICEY_MIN_TRADES, S.PRICEY_MIN_EACH)
    gate = f"Pricey-option filter: {'ON, skipping them' if g['on'] else 'off'} ({S.PRICEY_FILTER}): {g['why']}"
    return (("Filter tests (logged only, not used yet):\n" + "\n".join(rows) + "\n") if rows else "") + gate


def research_lines(trades: list) -> str:
    """Friday-only lines from the quiet strategy tests: one-contract runners, best/worst points, and
    results by market condition."""
    out = [R.runner_report(store.get("runner_results") or []), R.hold_report(store.get("hold_results") or []),
           R.lock_report(store.get("lock_results") or []),
           R.excursion_report(trades)]
    out.append(board_lines())
    ctx = R.context_report(trades, S.REAL_COST_PER_CONTRACT)
    if ctx:
        out.append("By market condition:\n" + "\n".join(ctx))
    return "\n".join(x for x in out if x)


def board_lines() -> str:
    rows = R.scoreboard_report(store.get("board_results") or [])
    return ("Setup scoreboard (the stock's move the setup's way):\n" + "\n".join(rows)) if rows else ""


def scorecard_line(card: dict) -> str:
    if not card["trades"]:
        return "No closed trades yet."
    pf = "inf" if card["profit_factor"] == float("inf") else f"{card['profit_factor']:.2f}"
    slip = f", stop slip {card['avg_stop_slip']:.0f} pts" if card["avg_stop_slip"] is not None else ""
    return (f"Record: {card['trades']} trades, win {card['win_rate']:.0%}, profit factor {pf}, net {fmt_money(card['net'])} "
            f"after est. real costs (paper {fmt_money(card['paper_net'])}), max DD {card['max_drawdown']:.0%}{slip}")
