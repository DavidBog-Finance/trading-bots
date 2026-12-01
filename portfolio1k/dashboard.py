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


def collect(status: str | None = None) -> dict:
    """Everything the page shows, from the bot's own memory (no network)."""
    from portfolio1k import runner
    trades = store.closed_trades()
    card = R.scorecard(trades, S.REAL_COST_PER_CONTRACT)
    curve = []
    for t in trades:
        if t.get("equity_before") is not None and t.get("closed"):
            if not curve:
                curve.append({"t": t["opened"], "eq": round(t["equity_before"], 2)})
            curve.append({"t": t["closed"], "eq": round(t["equity_before"] + (t["pnl"] or 0), 2)})
    rows = []
    for t in reversed(trades[-200:]):
        try:
            grade = json.loads(t.get("claude") or "{}").get("grade")
        except (TypeError, ValueError):
            grade = None
        rows.append({"closed": (t.get("closed") or "")[:16].replace("T", " "), "contract": R.contract_label(t["symbol"]),
                     "setup": t.get("setup"), "grade": grade, "qty": t.get("qty"), "entry": t.get("entry"),
                     "exit": t.get("exit"), "pnl": t.get("pnl"),
                     "pct": round(t["pnl"] / t["cost"], 4) if t.get("cost") else None, "why": t.get("reason")})
    pos = store.get("position")
    sections = [
        ("Record", [runner.scorecard_line(card), runner.cost_line(trades), runner.grade_lines(trades),
                    runner.luck_line(trades), runner.claude_line(trades)]),
        ("Trade funnel (setups to trades)", R.funnel_report(store.all_events())[-12:]),
        ("Setup scoreboard (the stock's move the setup's way)", R.scoreboard_report(store.get("board_results") or [])),
        ("Filter tests (logged only)", R.shadow_report(trades, S.REAL_COST_PER_CONTRACT)),
        ("Other paper tests", [R.runner_report(store.get("runner_results") or []),
                               R.hold_report(store.get("hold_results") or []), R.excursion_report(trades)]),
    ]
    return {
        "updated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "status": status,
        "kpi": {"trades": card["trades"], "win_rate": card.get("win_rate"), "net": card.get("net"),
                "paper_net": card.get("paper_net"), "max_dd": card.get("max_drawdown"),
                "pf": None if card.get("profit_factor") in (None, float("inf")) else card.get("profit_factor"),
                "equity": curve[-1]["eq"] if curve else None},
        "open": {"contract": R.contract_label(pos["symbol"]), "qty": pos["qty"], "entry": pos["entry"],
                 "last": pos.get("last_mark"), "stop": pos["stop"]} if pos else None,
        "curve": curve,
        "trades": rows,
        "sections": [{"title": t, "lines": [x for x in lines if x]} for t, lines in sections],
        "lessons": list(reversed((store.get("lessons") or [])[-5:])),
    }


def build(out_dir: str, password: str, status: str | None = None) -> str:
    os.makedirs(out_dir, exist_ok=True)
    blob = encrypt(json.dumps(collect(status), default=str).encode(), password)
    path = os.path.join(out_dir, "index.html")
    with open(path, "w") as f:
        f.write(PAGE.replace("__BLOB__", json.dumps(blob)))
    open(os.path.join(out_dir, ".nojekyll"), "w").close()
    return path


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Options bot</title>
<style>
:root{--bg:#f7f7f5;--card:#fff;--ink:#1d1d1b;--muted:#6b6b66;--line:#e4e3de;--up:#1f8a4c;--down:#c0392b;--accent:#2b6cb0}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--card:#1e1e1c;--ink:#ecebe6;--muted:#9b9a94;--line:#33322f;--up:#4cc27f;--down:#ef6b5b;--accent:#6ea8e8}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:760px;margin:0 auto;padding:16px}h1{font-size:20px;margin:4px 0 2px}h2{font-size:15px;margin:0 0 8px}
.muted{color:var(--muted);font-size:13px}.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin:12px 0}
.kpis{display:grid;grid-template-columns:repeat(2,1fr);gap:10px}@media(min-width:560px){.kpis{grid-template-columns:repeat(4,1fr)}}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px 12px}.kpi b{display:block;font-size:20px}
.up{color:var(--up)}.down{color:var(--down)}ul{margin:0;padding-left:18px}li{margin:3px 0}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:6px 4px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:600}td.n{text-align:right;white-space:nowrap}.scroll{overflow-x:auto}
input,button{font:inherit;padding:10px 12px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--ink)}
button{background:var(--accent);color:#fff;border:0}form{display:flex;gap:8px;flex-wrap:wrap}pre{white-space:pre-wrap;margin:0;font:13px/1.4 ui-monospace,monospace}
svg text{fill:var(--muted);font-size:22px}
</style></head><body><main>
<h1>Options bot</h1><div class="muted">Paper account dashboard. The data on this page is encrypted.</div>
<div id="lock" class="card"><form id="f"><input id="pw" type="password" autocomplete="current-password" placeholder="Password">
<button>Open</button></form><div id="err" class="muted" style="margin-top:8px"></div></div>
<div id="app"></div>
</main>
<script>
const BLOB = __BLOB__;
const b64 = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));
const enc = new TextEncoder();
async function hmacKey(raw){return crypto.subtle.importKey('raw', raw, {name:'HMAC', hash:'SHA-256'}, false, ['sign'])}
async function open_(pw){
  const salt=b64(BLOB.salt), nonce=b64(BLOB.nonce), data=b64(BLOB.data), tag=b64(BLOB.tag);
  const base = await crypto.subtle.importKey('raw', enc.encode(pw), 'PBKDF2', false, ['deriveBits']);
  const bits = new Uint8Array(await crypto.subtle.deriveBits({name:'PBKDF2', salt, iterations:BLOB.rounds, hash:'SHA-256'}, base, 512));
  const ek = await hmacKey(bits.slice(0,32)), mk = await hmacKey(bits.slice(32));
  const macIn = new Uint8Array(nonce.length + data.length); macIn.set(nonce); macIn.set(data, nonce.length);
  const mac = new Uint8Array(await crypto.subtle.sign('HMAC', mk, macIn));
  if (mac.length !== tag.length || mac.some((x,i) => x !== tag[i])) throw new Error('Wrong password');
  const blocks = Math.ceil(data.length / 32), jobs = [];
  for (let i = 0; i < blocks; i++){const m = new Uint8Array(20); m.set(nonce); new DataView(m.buffer).setUint32(16, i); jobs.push(crypto.subtle.sign('HMAC', ek, m));}
  const ks = await Promise.all(jobs), out = new Uint8Array(data.length);
  for (let i = 0; i < data.length; i++) out[i] = data[i] ^ new Uint8Array(ks[i >> 5])[i & 31];
  return JSON.parse(new TextDecoder().decode(out));
}
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const money = x => x == null ? '-' : (x < 0 ? '-$' : '$') + Math.abs(x).toLocaleString('en-US',{minimumFractionDigits:2, maximumFractionDigits:2});
const pct = x => x == null ? '-' : (x > 0 ? '+' : '') + (x*100).toFixed(0) + '%';
const cls = x => x > 0 ? 'up' : x < 0 ? 'down' : '';
function curve(pts){
  if (pts.length < 2) return '<div class="muted">The equity curve appears after the first closed trade.</div>';
  const W=700,H=200,L=96,R=10,T=10,B=24, ys=pts.map(p=>p.eq), lo=Math.min(...ys), hi=Math.max(...ys), span=(hi-lo)||1;
  const x=i=>L+i*(W-L-R)/(pts.length-1), y=v=>T+(hi-v)*(H-T-B)/span;
  const d=pts.map((p,i)=>(i?'L':'M')+x(i).toFixed(1)+' '+y(p.eq).toFixed(1)).join('');
  const up = ys[ys.length-1] >= ys[0];
  return `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Equity after each trade">
  <line x1="${L}" x2="${W-R}" y1="${y(ys[0])}" y2="${y(ys[0])}" stroke="var(--line)" stroke-dasharray="4 4"/>
  <path d="${d}" fill="none" stroke="var(${up?'--up':'--down'})" stroke-width="2"/>
  <text x="${L-6}" y="${y(hi)+4}" text-anchor="end">${money(hi).replace('.00','')}</text>
  <text x="${L-6}" y="${y(lo)+4}" text-anchor="end">${money(lo).replace('.00','')}</text>
  <text x="${L}" y="${H-6}">${esc(pts[0].t.slice(5,10))}</text><text x="${W-R}" y="${H-6}" text-anchor="end">${esc(pts[pts.length-1].t.slice(5,10))}</text></svg>`;
}
function render(d){
  const k=d.kpi, o=d.open;
  let h = `<div class="muted">Updated ${esc(new Date(d.updated).toLocaleString())}</div>
  <div class="kpis" style="margin-top:10px">
   <div class="kpi"><span class="muted">Account (last trade)</span><b>${money(k.equity)}</b></div>
   <div class="kpi"><span class="muted">Net after costs</span><b class="${cls(k.net)}">${money(k.net)}</b></div>
   <div class="kpi"><span class="muted">Trades / win rate</span><b>${k.trades} / ${k.win_rate==null?'-':(k.win_rate*100).toFixed(0)+'%'}</b></div>
   <div class="kpi"><span class="muted">Worst drop / PF</span><b>${k.max_dd==null?'-':(k.max_dd*100).toFixed(0)+'%'} / ${k.pf==null?'-':k.pf.toFixed(2)}</b></div></div>`;
  h += `<div class="card"><h2>Open trade</h2>${o ? `${esc(o.contract)}: ${o.qty} @ ${money(o.entry)}, last ${money(o.last)}, stop ${money(o.stop)}` : '<span class="muted">None</span>'}</div>`;
  h += `<div class="card"><h2>Equity after each trade</h2>${curve(d.curve)}</div>`;
  if (d.status) h += `<div class="card"><h2>Status</h2><pre>${esc(d.status)}</pre></div>`;
  if (d.lessons.length) h += `<div class="card"><h2>Claude's notes after the close</h2>` + d.lessons.map(l =>
     `<p style="margin:6px 0 2px"><b>${esc(l.day)}</b> ${esc(l.summary||'')}</p><ul>${(l.lessons||[]).map(x=>`<li>${esc(x)}</li>`).join('')}</ul>`
     + (l.watch_tomorrow ? `<div class="muted">Next day: ${esc(l.watch_tomorrow)}</div>` : '')).join('') + `</div>`;
  h += `<div class="card"><h2>Trades</h2><div class="scroll"><table><tr><th>Closed</th><th>Contract</th><th>Setup</th><th>Grade</th><th class="n">P&amp;L</th><th>Why</th></tr>` +
    (d.trades.length ? d.trades.map(t => `<tr><td>${esc(t.closed.slice(5))}</td><td>${esc(t.contract)}</td><td>${esc(t.setup)}</td><td>${esc(t.grade||'')}</td>
    <td class="n ${cls(t.pnl)}">${money(t.pnl)}<br><span class="muted">${pct(t.pct)}</span></td><td>${esc(t.why)}</td></tr>`).join('') : '<tr><td colspan="6" class="muted">No closed trades yet</td></tr>') + `</table></div></div>`;
  for (const s of d.sections) if (s.lines.length) h += `<div class="card"><h2>${esc(s.title)}</h2><ul>${s.lines.map(x=>`<li>${esc(x).replace(/\n/g,'<br>')}</li>`).join('')}</ul></div>`;
  document.getElementById('app').innerHTML = h;
}
async function go(pw){
  try { const d = await open_(pw); document.getElementById('lock').style.display='none'; render(d);
        try { sessionStorage.setItem('p1k', pw) } catch (e) {} }
  catch (e) { document.getElementById('err').textContent = e.message === 'Wrong password' ? 'Wrong password.' : 'Could not open: ' + e.message; }
}
document.getElementById('f').addEventListener('submit', e => { e.preventDefault(); go(document.getElementById('pw').value); });
try { const s = sessionStorage.getItem('p1k'); if (s) go(s); } catch (e) {}
</script></body></html>
"""
