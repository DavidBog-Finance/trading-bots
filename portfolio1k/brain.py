"""Claude's part in Portfolio 1k. Claude never places orders and never changes limits:
  1. Morning game plan: reads overnight news for the watchlist, notes the day's risks and a bias per name.
  2. Trade review: when a setup fires, Claude sees the setup, the chart numbers, SPY, news and the
     picked contract, writes the best case for and against the trade (bull vs bear check), then answers
     take/skip plus a grade (A+ / A / B). Code decides size from the grade
     and the full-port rules. If Claude is unavailable, setups 1 and 2 still trade at standard size.
  3. News scoring (news.py) feeds setup 3.
  4. After the close: reviews the day (trades, skipped setups, the setup scoreboard) and writes 3 short
     lessons. The next game plan and trade reviews see the latest lessons. It may also suggest switching one
     logged filter on or off; code checks the evidence and only you can say yes (phone). It changes no rule itself."""
import json

import broker as B
import claude_client as CC
import config as C
import state as global_state
from portfolio1k import settings as S

PLAN_SYSTEM = """You are the pre-market analyst for a small options day-trading account that buys 2-7 day
calls or puts on this watchlist only. You are given overnight and recent headlines with scores.
Write a short game plan: what matters today, which names have a clear bias and why, and any risk
(scheduled macro events, earnings, big gaps) that should make the trader more careful.
Be concrete and brief. Do not invent facts not in the input.
recent_lessons are notes you wrote after recent closes about what worked and what didn't; use them as
context, not as rules."""

PLAN_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["summary", "bias", "avoid"],
               "properties": {
                   "summary": {"type": "string"},
                   "bias": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                       "required": ["symbol", "direction", "why"],
                                                       "properties": {"symbol": {"type": "string"},
                                                                      "direction": {"type": "string", "enum": ["call", "put", "none"]},
                                                                      "why": {"type": "string"}}}},
                   "avoid": {"type": "array", "items": {"type": "string"},
                             "description": "watchlist symbols to skip today, with no other text"}}}

REVIEW_SYSTEM = """You review one proposed options day trade for a $1,000-class account. Hard rules (stops,
take-profits, size caps, time limits) are enforced by code; your job is judgment: does this setup make
sense right now given the chart numbers, the market (SPY), the news and the morning game plan?

First argue both sides, before deciding anything:
  case_for: the strongest reason this trade works (at most 25 words).
  case_against: the strongest honest reason it fails: the bear case for a call, the bull case for a put
  (at most 25 words). Look for it properly: the tape, SPY, the news, the price of the option, the time of day.
Then grade it, weighing both. If the case against is about as strong as the case for, it is a B.
  A+  exceptional: the setup is clean, the news/market strongly agree, nothing argues against it
  A   a good, normal setup
  B   marginal: something argues against it (choppy tape, news against it, late in the move)
take=false for B or anything you would not put real money on. Be strict: skipping is cheap,
bad trades are not. reason: at most 30 words, written for the account owner in plain everyday words, the way
you'd explain it to a friend: no abbreviations or trading jargon (not VWAP, OI, IV, ORB, R/R; say "today's average
price", "the option is expensive", "the early breakout").
win_prob: your honest probability (0-1) that this trade ends with a profit under the code's exit rules
(stop -30%, half off at +40%, rest at +80% or the trailing/time exits). It is scored against outcomes,
so do not round toward 0.5 or 1 - be calibrated.
Extra facts you may get: rel_volume_last_bar (1.0 = a normal bar for today), option_iv vs realized_vol_20d
(iv_vs_realized well above 1 means the option is expensive and needs a bigger move), setup_scoreboard (how far
the stock moved the setup's way 1 hour after this kind of setup fired, across all recent setups),
my_trades_with_this_setup, and recent_lessons you wrote after earlier closes. Small samples are noise."""

# case_for and case_against come first so they are written before the decision (bull vs bear check).
REVIEW_SCHEMA = {"type": "object", "additionalProperties": False,
                 "required": ["case_for", "case_against", "take", "grade", "reason", "win_prob"],
                 "properties": {"case_for": {"type": "string"},
                                "case_against": {"type": "string"},
                                "take": {"type": "boolean"},
                                "grade": {"type": "string", "enum": ["A+", "A", "B"]},
                                "reason": {"type": "string"},
                                "win_prob": {"type": "number", "minimum": 0, "maximum": 1}}}


def ask(purpose: str, system: str, payload: dict, schema: dict) -> dict:
    prompt = json.dumps(payload, default=str)
    if CC.use_pro():
        return CC.cli_json(purpose, system, prompt, schema, timeout=180)
    resp = CC.create(purpose, C.AGENT_MODEL, max_tokens=2000, system=system,
                     output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
                     messages=[{"role": "user", "content": prompt}])
    return json.loads(CC.text_of(resp))


def available() -> str | None:
    return CC.available()


def game_plan(watchlist: list, earnings: dict, recent_lessons: list | None = None) -> dict | None:
    news = [r for r in global_state.recent_scores(hours=18) if r["symbol"] in watchlist][:60]
    try:
        return ask("p1k_plan", PLAN_SYSTEM, {"watchlist": watchlist, "earnings_next_10_days": earnings,
                                             "headlines": news, "recent_lessons": recent_lessons or []}, PLAN_SCHEMA)
    except Exception as e:  # any Claude failure (limit, timeout, bad JSON, outage): carry on without it
        B.log.warning("[1k] no game plan today: %s", e)
        return None


LESSONS_SYSTEM = """You are the after-hours coach of a small options day-trading bot. The code's rules decide
entries, size and exits; you never change them. Read today's numbers: trades and how they ended, setups that
fired and what happened to them (skipped by contract filters, by you, by SPY, or traded), the setup scoreboard
(how far the stock moved the setup's way 1 hour later and by the close), and trades you said no to, followed on
paper. Write exactly 3 short lessons (at most 25 words each) that should change how you grade setups tomorrow,
each backed by a number from the input. Say plainly when the sample is too small to mean anything.
watch_tomorrow: one sentence. Do not invent facts not in the input.
The owner reads this on a phone and is not a trader: use plain everyday words and short sentences. No abbreviations
or jargon (no VWAP, OI, IV, ORB, m30/m60, "B-grade"): say "today's average price", "the early breakout", "setups you
rated so-so", "an hour later".
proposal: you may suggest switching ONE logged filter on or off (the owner answers yes/no on the phone; code checks
the evidence and drops a suggestion it doesn't support). Only suggest turning a filter on when filter_tests shows
it logged on 20+ trades and the trades it would have skipped lost money; suggest turning one off (filters_on) when
it is clearly blocking winners. Otherwise change="none". why: at most 30 plain words, with the numbers."""

LESSONS_SCHEMA = {"type": "object", "additionalProperties": False,
                  "required": ["summary", "lessons", "watch_tomorrow", "proposal"],
                  "properties": {"summary": {"type": "string", "description": "the day in at most 30 plain words"},
                                 "lessons": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 3},
                                 "watch_tomorrow": {"type": "string"},
                                 "proposal": {"type": "object", "additionalProperties": False,
                                              "required": ["change", "filter", "why"],
                                              "properties": {"change": {"type": "string",
                                                                        "enum": ["none", "turn_on", "turn_off"]},
                                                             "filter": {"type": "string",
                                                                        "enum": ["none", *S.PROPOSABLE_FILTERS]},
                                                             "why": {"type": "string"}}}}}


def lessons(payload: dict) -> dict | None:
    """The after-close review. None if Claude is unavailable or fails (nothing else depends on it)."""
    if not CC.allow("material"):
        return None
    try:
        return ask("p1k_lessons", LESSONS_SYSTEM, payload, LESSONS_SCHEMA)
    except Exception as e:  # any Claude failure: skip today's notes
        B.log.warning("[1k] no lessons today: %s", e)
        return None


def review(payload: dict) -> dict | None:
    """None = Claude unavailable (caller falls back to the rules)."""
    if not CC.allow("agent"):
        return None
    try:
        return ask("p1k_review", REVIEW_SYSTEM, payload, REVIEW_SCHEMA)
    except Exception as e:  # any Claude failure (limit, timeout, bad JSON, outage): carry on without it
        B.log.warning("[1k] trade review unavailable: %s", e)
        return None


def check() -> str:
    """One tiny Claude call, for the status button: 'OK' or why Claude can't be reached."""
    why = available()
    if why:
        return why
    try:
        CC.cli_json("p1k-check", "Reply with ok=true.", "ping", {"type": "object", "additionalProperties": False,
                                                                 "required": ["ok"], "properties": {"ok": {"type": "boolean"}}},
                    timeout=120)
        return "OK"
    except Exception as e:
        return str(e)[:300]
