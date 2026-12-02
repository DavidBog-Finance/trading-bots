"""Phone dashboard: one web page with the account, equity curve, trades, trade funnel, setup scoreboard,
filter tests and Claude's latest notes.

The repo is public, so the page is published to GitHub Pages ENCRYPTED with the password in the GitHub secret
DASHBOARD_PASSWORD. The page holds only scrambled data; your phone's browser unscrambles it after you type the
password (nothing is sent anywhere). Without the password the page shows a password box and nothing else.

Encryption uses only the Python standard library and the browser's built-in WebCrypto:
  key   = PBKDF2-SHA256(password, random salt, 200,000 rounds) -> 64 bytes (32 to encrypt, 32 to check)
  data  = XOR with an HMAC-SHA256 counter keystream (random 16-byte nonce)
  check = HMAC-SHA256 over nonce + data, so a wrong password or a changed file is detected

  python -m portfolio1k dashboard --out _site      (writes _site/index.html when DASHBOARD_PASSWORD is set)
"""
import base64
import hashlib
import hmac
import json
import os
import shutil
from datetime import datetime, timezone

from portfolio1k import rules as R, settings as S, store

ROUNDS = 200_000


def _keys(password: str, salt: bytes) -> tuple:
    k = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ROUNDS, 64)
    return k[:32], k[32:]


def _stream(key: bytes, nonce: bytes, n: int) -> bytes:
    out = bytearray()
    i = 0
    while len(out) < n:
        out += hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
        i += 1
    return bytes(out[:n])


def encrypt(plain: bytes, password: str) -> dict:
    salt, nonce = os.urandom(16), os.urandom(16)
    ek, mk = _keys(password, salt)
    ct = bytes(a ^ b for a, b in zip(plain, _stream(ek, nonce, len(plain))))
    tag = hmac.new(mk, nonce + ct, hashlib.sha256).digest()
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return {"v": 1, "rounds": ROUNDS, "salt": b64(salt), "nonce": b64(nonce), "data": b64(ct), "tag": b64(tag)}


def decrypt(blob: dict, password: str) -> bytes:
    """The same as the page's JavaScript; used by the tests. Raises ValueError on a wrong password."""
    d = {k: base64.b64decode(blob[k]) for k in ("salt", "nonce", "data", "tag")}
    ek, mk = _keys(password, d["salt"])
    if not hmac.compare_digest(hmac.new(mk, d["nonce"] + d["data"], hashlib.sha256).digest(), d["tag"]):
        raise ValueError("wrong password or damaged page")
    return bytes(a ^ b for a, b in zip(d["data"], _stream(ek, d["nonce"], len(d["data"]))))


def _grade(t: dict) -> tuple:
    try:
        c = json.loads(t.get("claude") or "{}")
        return c.get("grade"), c.get("win_prob")
    except (TypeError, ValueError):
        return None, None


def collect(account: dict | None = None) -> dict:
    """Everything the page shows, from the bot's own memory (no network). `account`: live numbers from
    Alpaca when the caller could reach it (see __main__.py)."""
    import config as C
    from portfolio1k import runner
    trades = store.closed_trades()
    card = R.scorecard(trades, S.REAL_COST_PER_CONTRACT)
    ci = R.expectancy_ci(trades, S.REAL_COST_PER_CONTRACT)
    curve = []
    for t in trades:
        if t.get("equity_before") is not None and t.get("closed"):
            if not curve:
                curve.append({"t": t["opened"], "eq": round(t["equity_before"], 2)})
            curve.append({"t": t["closed"], "eq": round(t["equity_before"] + (t["pnl"] or 0), 2),
                          "label": R.contract_label(t["symbol"]), "pnl": t["pnl"]})
    rows = []
    for t in reversed(trades[-300:]):
        grade, wp = _grade(t)
        rows.append({"opened": t.get("opened"), "closed": t.get("closed"), "contract": R.contract_label(t["symbol"]),
                     "underlying": t.get("underlying"), "setup": t.get("setup"), "direction": t.get("direction"),
                     "grade": grade, "win_prob": wp, "qty": t.get("qty"), "entry": t.get("entry"), "exit": t.get("exit"),
                     "pnl": t.get("pnl"), "pct": round(t["pnl"] / t["cost"], 4) if t.get("cost") else None,
                     "kind": t.get("kind"), "why": t.get("reason"), "mfe": t.get("mfe"), "mae": t.get("mae")})
    opens = store.positions()
    ghosts = store.get("ghost_results") or []
    b = R.brier(trades)
    board = store.get("board_results") or []
    prep = store.get("prep") or {}
    golive = [
        {"name": "Trades", "now": card["trades"], "goal": 40, "ok": card["trades"] >= 40, "fmt": "n"},
        {"name": "Profit factor", "now": None if card["profit_factor"] == float("inf") else round(card["profit_factor"], 2),
         "goal": 1.3, "ok": card["profit_factor"] >= 1.3, "fmt": "x"},
        {"name": "Worst drop", "now": round(card["max_drawdown"], 4), "goal": 0.35, "ok": card["max_drawdown"] < 0.35,
         "fmt": "pct_max"},
        {"name": "Better than luck", "now": round(ci["lo"], 2) if ci else None, "goal": 0, "ok": bool(ci and ci["lo"] > 0),
         "fmt": "luck", "note": ci["verdict"] if ci else "needs 5+ trades"},
    ]
    return {
        "updated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "paper": bool(C.PAPER),
        "repo": os.getenv("GITHUB_REPOSITORY") or "DavidBog-Finance/trading-bots",
        "control": {"alerts_topic": C.NTFY_TOPIC, "control_topic": C.CONTROL_TOPIC, "pin": S.CONTROL_PIN},
        "account": account,
        "limits": {"size": S.STANDARD_PCT, "stop": S.STANDARD_STOP, "tp1": S.TP1, "tp2": S.TP2, "trail": S.TRAIL,
                   "daily_loss": S.DAILY_LOSS, "weekly_loss": S.WEEKLY_LOSS, "kill": S.KILL_PCT,
                   "per_day": S.MAX_TRADES_DAY, "per_week": S.MAX_TRADES_WEEK, "max_open": S.MAX_OPEN,
                   "watchlist": S.WATCHLIST},
        "kpi": {"trades": card["trades"], "win_rate": card["win_rate"] if trades else None, "net": card["net"],
                "paper_net": card["paper_net"], "max_dd": card["max_drawdown"],
                "pf": None if card["profit_factor"] == float("inf") or not trades else round(card["profit_factor"], 2),
                "avg": ci["mean"] if ci else None},
        "golive": golive,
        "opens": [{"contract": R.contract_label(pos["symbol"]), "root": pos.get("root"), "qty": pos["qty"], "entry": pos["entry"],
                   "last": pos.get("last_mark"), "stop": pos["stop"], "tp1": round(pos["entry"] * (1 + S.TP1), 2),
                   "tp2": round(pos["entry"] * (1 + S.TP2), 2), "setup": pos.get("setup"), "opened": pos.get("opened"),
                   "tp1_done": pos.get("tp1_done")} for pos in opens],
        "curve": curve,
        "trades": rows,
        "funnel": R.funnel_days(store.all_events())[:15],
        "board": R.scoreboard_groups(board),
        "board_n": len(board),
        "shadow": R.shadow_table(trades, S.REAL_COST_PER_CONTRACT),
        "grades": R.grade_card(trades, S.REAL_COST_PER_CONTRACT) or {},
        "claude": {"plan": prep.get("plan"), "plan_day": prep.get("day"),
                   "brier": b, "rejected": {"n": len(ghosts),
                                            "avg": round(sum(g["result"] for g in ghosts) / len(ghosts), 4) if ghosts else None},
                   "lessons": list(reversed((store.get("lessons") or [])[-10:]))},
        "tests": [x for x in (runner.cost_line(trades), R.runner_report(store.get("runner_results") or []),
                              R.hold_report(store.get("hold_results") or []), R.excursion_report(trades),
                              *R.context_report(trades, S.REAL_COST_PER_CONTRACT)) if x],
        "events": [{"ts": e["ts"], "kind": e["kind"], "text": e["text"][:400]} for e in store.events(60)],
    }


def build(out_dir: str, password: str, account: dict | None = None) -> str:
    os.makedirs(out_dir, exist_ok=True)
    blob = encrypt(json.dumps(collect(account), default=str).encode(), password)
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")) as f:
        page = f.read()
    path = os.path.join(out_dir, "index.html")
    with open(path, "w") as f:
        f.write(page.replace("__BLOB__", json.dumps(blob)))
    open(os.path.join(out_dir, ".nojekyll"), "w").close()
    # Home-screen app: icon and manifest, so "Add to Home Screen" gives a full-screen app with its own icon
    app = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app")
    for name in os.listdir(app):
        shutil.copyfile(os.path.join(app, name), os.path.join(out_dir, name))
    return path
