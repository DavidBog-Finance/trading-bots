"""Portfolio 1k memory: its own SQLite file (logs/portfolio1k.db), separate from the other bots.
Holds the risk-limit state, the open trade, the trade log and Claude's notes. In GitHub Actions
the file is carried between runs by the Actions cache; on a home computer it just sits on disk."""
import json
import os
import sqlite3
from datetime import datetime, timezone

from portfolio1k import settings as S

_SCHEMA = """
create table if not exists kv(key text primary key, value text);
create table if not exists trades(id integer primary key autoincrement, opened text, closed text, symbol text,
    underlying text, setup text, direction text, tier text, qty integer, entry real, exit real, pnl real,
    cost real, equity_before real, kind text, slip real, reason text, claude text);
create table if not exists events(ts text, kind text, text text);
create table if not exists bars5(symbol text, ts text, open real, high real, low real, close real, volume real,
    primary key(symbol, ts));
create table if not exists dailyc(symbol text, day text, close real, primary key(symbol, day));
create table if not exists chains(ts text, under text, dir text, rows text);
create table if not exists optq(ts text, symbol text, bid real, ask real);
create index if not exists optq_sym on optq(symbol, ts);
"""
# Cost log columns, added to older databases on first open.
_COST_COLS = {"feed": "text", "entry_bid": "real", "entry_ask": "real", "entry_slip": "real", "entry_slip_pct": "real",
              "entry_spread_pct": "real", "exit_bid": "real", "exit_ask": "real", "exit_slip": "real",
              "exit_slip_pct": "real", "fees": "real", "shadow": "text",
              "context": "text", "mfe": "real", "mae": "real"}


def db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(S.DB_PATH), exist_ok=True)
    con = sqlite3.connect(S.DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.executescript(_SCHEMA)
    have = {r[1] for r in con.execute("pragma table_info(trades)")}
    for col, typ in _COST_COLS.items():
        if col not in have:
            con.execute(f"alter table trades add column {col} {typ}")
    return con


def get(key: str, default=None):
    with db() as con:
        row = con.execute("select value from kv where key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def put(key: str, value):
    with db() as con:
        con.execute("insert or replace into kv values(?,?)", (key, json.dumps(value)))


def positions() -> list:
    """Open trades the bot manages. Several can be open at once since 2026-12-01; older memory kept one
    trade under the key 'position', which is read here until the first write moves it."""
    ps = get("positions")
    if ps is None:
        old = get("position")
        ps = [old] if old else []
    return list(ps)


def save_positions(ps: list):
    put("positions", ps)
    if get("position") is not None:
        put("position", None)


def state() -> dict:
    return get("risk", {}) or {}


def save_state(st: dict):
    put("risk", st)


def event(kind: str, text: str):
    with db() as con:
        con.execute("insert into events values(?,?,?)", (datetime.now(timezone.utc).isoformat(timespec="seconds"), kind, text[:2000]))


def events_since(ts: str) -> list:
    """Events at or after a UTC ISO time, oldest first."""
    with db() as con:
        return [dict(r) for r in con.execute("select * from events where ts >= ? order by ts", (ts,))]


def all_events() -> list:
    with db() as con:
        return [dict(r) for r in con.execute("select * from events order by ts")]


def events(limit: int = 20) -> list:
    with db() as con:
        return [dict(r) for r in con.execute("select * from events order by ts desc limit ?", (limit,))]


def open_trade(**row) -> int:
    cols = ",".join(row)
    with db() as con:
        cur = con.execute(f"insert into trades({cols}) values({','.join('?' * len(row))})", list(row.values()))
        return cur.lastrowid


def close_trade(tid: int, **row):
    sets = ",".join(f"{k}=?" for k in row)
    with db() as con:
        con.execute(f"update trades set {sets} where id=?", [*row.values(), tid])


def closed_trades() -> list:
    with db() as con:
        return [dict(r) for r in con.execute("select * from trades where closed is not null order by id")]


# ---------- price recorder for the replay tool ----------

def save_bars(bars: dict):
    """Today's 5-minute bars per symbol (ET-indexed DataFrames). Re-saving a bar replaces it."""
    rows = [(sym, ts.isoformat(), float(r.open), float(r.high), float(r.low), float(r.close), float(r.volume))
            for sym, df in bars.items() if df is not None for ts, r in df.iterrows()]
    if rows:
        with db() as con:
            con.executemany("insert or replace into bars5 values(?,?,?,?,?,?,?)", rows)


def save_daily(daily: dict):
    rows = []
    for sym, s in daily.items():
        if hasattr(s, "items"):   # a date-indexed Series; plain lists carry no dates and are skipped
            rows += [(sym, d.date().isoformat() if hasattr(d, "date") else str(d)[:10], float(v)) for d, v in s.items()]
    if rows:
        with db() as con:
            con.executemany("insert or replace into dailyc values(?,?,?)", rows)


def save_chain(ts: str, under: str, direction: str, rows: list):
    keep = [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items() if k != "quote_time"}
            for r in rows]
    with db() as con:
        con.execute("insert into chains values(?,?,?,?)", (ts, under, direction, json.dumps(keep)))


def save_quotes(ts: str, quotes: dict):
    """quotes: {occ symbol: (bid, ask)}"""
    with db() as con:
        con.executemany("insert into optq values(?,?,?,?)", [(ts, s, b, a) for s, (b, a) in quotes.items()])


def prune_prices(before: str):
    """Drop recorded prices older than an ISO date (keeps the memory file small)."""
    with db() as con:
        for t in ("bars5", "chains", "optq"):
            con.execute(f"delete from {t} where ts < ?", (before,))
        con.execute("delete from dailyc where day < ?", (before,))


def recorded_days() -> list:
    with db() as con:
        return [r[0] for r in con.execute("select distinct substr(ts, 1, 10) from bars5 order by 1")]


def day_prices(day: str) -> tuple:
    """(bars {sym: rows}, daily {sym: [(day, close)] before the day}, chains, quotes {occ: [(ts, bid, ask)]})."""
    nxt = day + "T99"
    with db() as con:
        b = [dict(r) for r in con.execute("select * from bars5 where ts >= ? and ts < ? order by symbol, ts", (day, nxt))]
        d = [dict(r) for r in con.execute("select * from dailyc where day < ? order by symbol, day", (day,))]
        c = [dict(r) for r in con.execute("select * from chains where ts >= ? and ts < ? order by ts", (day, nxt))]
        q = [tuple(r) for r in con.execute("select symbol, ts, bid, ask from optq where ts >= ? and ts < ? "
                                           "order by symbol, ts", (day, nxt))]
    bars: dict = {}
    for r in b:
        bars.setdefault(r["symbol"], []).append(r)
    daily: dict = {}
    for r in d:
        daily.setdefault(r["symbol"], []).append((r["day"], r["close"]))
    quotes: dict = {}
    for sym, ts, bid, ask in q:
        quotes.setdefault(sym, []).append((ts, bid, ask))
    return bars, daily, [{"ts": r["ts"], "under": r["under"], "dir": r["dir"], "rows": json.loads(r["rows"])} for r in c], quotes
