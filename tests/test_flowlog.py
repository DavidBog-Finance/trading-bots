from datetime import date, datetime

import pandas as pd
import pytest

from flowlog import app, outcomes as O, parse as P, store as S

ET = app.ET
TODAY = date(2026, 11, 20)


@pytest.fixture(autouse=True)
def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", str(tmp_path / "flow.db"))
    monkeypatch.setattr(app, "FLOW_TOPIC", "")
    monkeypatch.setattr(app, "_option_closes", lambda *a: None)    # no network in tests


def test_parse_basic_call_on_ask():
    a = P.parse("AAPL 12/20 230C ask $250K sweep", TODAY)
    assert (a.symbol, a.expiry, a.strike, a.kind, a.side, a.premium) == ("AAPL", date(2026, 12, 20), 230, "call", "ask", 250_000)
    assert a.tags == ["sweep"] and a.direction == "bullish"


def test_parse_words_emoji_and_options():
    a = P.parse("$tsla 11/28 350 put 🦴 1.2M repeated vol>oi on 11/18 guess bull", TODAY)
    assert (a.symbol, a.strike, a.kind, a.side, a.premium) == ("TSLA", 350, "put", "bid", 1_200_000)
    assert a.tags == ["repeated", "vol>oi"] and a.alert_day == date(2026, 11, 18) and a.guess == "bull"
    assert a.direction == "bullish"   # put sold on the bid


def test_direction_table():
    assert P.direction("call", "ask") == "bullish"
    assert P.direction("call", "bid") == "bearish"
    assert P.direction("put", "ask") == "bearish"
    assert P.direction("put", "bid") == "bullish"
    assert P.direction("put", "") == "unclear"


def test_expiry_rolls_into_next_year_and_full_dates():
    assert P.parse("SPY 1/16 600C ask", date(2026, 12, 1)).expiry == date(2027, 1, 16)
    assert P.parse("SPY 2027-01-15 600P", TODAY).expiry == date(2027, 1, 15)


def test_parse_errors_are_plain():
    with pytest.raises(ValueError, match="ticker"):
        P.parse("bought calls on apple", TODAY)
    with pytest.raises(ValueError, match="call or a put"):
        P.parse("AAPL 12/20 ask 250K", TODAY)


def _closes(values, start="2026-11-16"):
    return pd.Series(values, index=pd.bdate_range(start, periods=len(values)))


def test_move_needs_closed_sessions():
    s = _closes([100, 102, 101, 103, 104, 110, 111])          # Mon 11/16 .. Tue 11/24
    assert O.move(s, date(2026, 11, 16), 1)[:2] == (100, 102)
    assert O.move(s, date(2026, 11, 16), 5)[:2] == (100, 110)
    assert O.move(s, date(2026, 11, 22), 1)[:2] == (104, 110)  # Sunday alert uses Friday's close
    assert O.move(s, date(2026, 11, 24), 1) is None              # tomorrow has not happened


def test_full_flow_log_and_scorecard():
    when = datetime(2026, 11, 16, 11, 0, tzinfo=ET)
    replies = app.add_text("AAPL 12/18 230C ask $600K sweep guess bull\nNVDA 12/18 150P ask 150K\nnonsense line", when)
    assert replies[0].startswith("Logged #1: AAPL") and "bet UP" in replies[0]
    assert "bet DOWN" in replies[1] and replies[2].startswith("Skipped")
    data = {"AAPL": _closes([100, 101, 99, 98, 97, 105]), "NVDA": _closes([50, 49, 48, 47, 46, 45]),
            "SPY": _closes([600, 601, 602, 603, 604, 606])}
    fn = lambda sym, oldest, now: data[sym]
    done = app.fill_outcomes(datetime(2026, 11, 23, 17, 0, tzinfo=ET), fn)
    assert len(done) == 4 and any("stock +5.0% in 1 week, market +1.0%. Right." in d for d in done)
    assert app.fill_outcomes(datetime(2026, 11, 23, 18, 0, tzinfo=ET), fn) == []   # nothing left to fill
    rs = S.rows()
    assert rs[0]["v_1d"] == "right" and rs[0]["v_1w"] == "right" and rs[1]["v_1w"] == "right"
    card = O.scorecard(rs)
    assert "1 week 2/2 (100%)" in card and "Your guesses" in card and "mostly luck" in card
    assert "size $500K-1M" in card and "tag sweep" in card


def test_phone_words():
    app.add_text("AMD 12/18 200C ask 300K", datetime(2026, 11, 16, 11, 0, tzinfo=ET))
    assert "#1" in app.command("list")
    assert app.command("delete 1") == "Deleted #1."
    assert app.command("delete 1") == "No alert #1."
    assert "report" in app.command("help")
    assert app.command("AMD 12/18 200C") is None


def test_today_forming_bar_is_ignored(monkeypatch):
    import broker as B
    s = _closes([100, 101, 102, 103, 104])          # last bar is Fri 11/20
    monkeypatch.setattr(B, "stock_daily_closes", lambda sym, days: s)
    during = app._closes("AAPL", date(2026, 11, 16), datetime(2026, 11, 20, 12, 0, tzinfo=ET))
    after = app._closes("AAPL", date(2026, 11, 16), datetime(2026, 11, 20, 16, 30, tzinfo=ET))
    assert len(during) == 4 and len(after) == 5


def test_export(tmp_path):
    app.add_text("META 12/18 700C ask 200K block", datetime(2026, 11, 16, 11, 0, tzinfo=ET))
    p = tmp_path / "out.csv"
    assert app.export(str(p)) == 1 and "META" in p.read_text()


def test_scan_picks_unusual_contracts():
    from flowlog import scan as SC
    d = date(2026, 11, 20)
    C = SC.Contract
    pool = [C("A1", "AAPL", date(2026, 12, 18), 230, "call", 400, 3000, 2.0),   # $600K, vol 7.5x OI
            C("A2", "AAPL", date(2026, 12, 18), 240, "call", 400, 2000, 1.0),   # $200K, 5x OI: ranks below A3, capped at 2 per stock
            C("A3", "AAPL", date(2026, 12, 18), 250, "call", 100, 1000, 1.5),   # $150K, 10x OI
            C("N1", "NVDA", date(2026, 12, 18), 150, "put", 9000, 3000, 3.0),   # volume below OI
            C("N2", "NVDA", date(2026, 11, 20), 150, "put", 10, 5000, 1.0),     # expires today
            C("S1", "SPY", date(2026, 11, 27), 600, "put", 100, 400, 9.0)]      # too few contracts
    picked = SC.unusual(pool, d)
    assert [c.symbol for c in picked] == ["A1", "A3"]
    a = SC.to_alert(picked[0], "ask", d)
    assert a.direction == "bullish" and a.tags == ["scan", "delayed", "vol>oi", "est-side"] and a.premium == 600_000
    assert a.text.startswith("[scan, delayed data] AAPL 12/18 230C ask $600K")


def test_tick_rule_side():
    from flowlog import scan as SC
    assert SC.side_from_ticks([(1.00, 10), (1.05, 50), (1.10, 40), (1.08, 5)]) == "ask"
    assert SC.side_from_ticks([(2.00, 10), (1.90, 60), (1.80, 30), (1.85, 10)]) == "bid"
    assert SC.side_from_ticks([(1.00, 10), (1.10, 50), (1.00, 50)]) == ""
    assert SC.side_from_ticks([]) == ""


def test_app_scan_runs_once_after_close():
    from flowlog import scan as SC
    c = SC.Contract("A1", "AAPL", date(2026, 12, 18), 230, "call", 400, 3000, 2.0)
    fn = lambda day: [SC.to_alert(c, "bid", day)]
    assert app.scan(datetime(2026, 11, 20, 15, 0, tzinfo=ET), fn) == []          # market still open
    lines = app.scan(datetime(2026, 11, 20, 16, 30, tzinfo=ET), fn)
    assert len(lines) == 1 and "bet DOWN" in lines[0] and "OI" not in lines[0]
    assert app.scan(datetime(2026, 11, 20, 18, 30, tzinfo=ET), fn) == []         # once a day
    assert S.rows()[0]["tags"] == ["scan", "delayed", "vol>oi", "est-side"]
    assert app.scan(datetime(2026, 11, 21, 17, 0, tzinfo=ET), fn) == []          # Saturday


def test_catch_up_scan_uses_last_closed_session():
    from flowlog import scan as SC
    c = SC.Contract("A1", "AAPL", date(2026, 12, 18), 230, "call", 400, 3000, 2.0)
    seen = []
    fn = lambda day: seen.append(day) or [SC.to_alert(c, "", day)]
    assert app.last_session(datetime(2026, 11, 23, 9, 0, tzinfo=ET)) == date(2026, 11, 20)   # Monday morning -> Friday
    lines = app.scan(datetime(2026, 11, 20, 1, 0, tzinfo=ET), fn, catch_up=True)
    assert seen == [date(2026, 11, 19)] and "Mixed buying and selling" in lines[0]
    assert S.rows()[0]["alert_day"] == "2026-11-19"


def test_week_results_wait_for_friday(monkeypatch):
    sent = []
    monkeypatch.setattr(app, "say", lambda text, title="Flow log": sent.append((title, text)))
    app.add_text("AAPL 12/18 230C ask $600K sweep", datetime(2026, 11, 16, 11, 0, tzinfo=ET))
    data = {"AAPL": _closes([100, 101, 99, 98, 97, 105]), "SPY": _closes([600, 601, 602, 603, 604, 606])}
    fn = lambda sym, oldest, now: data[sym]
    monkeypatch.setattr(app, "_closes", fn)
    app.run_once(datetime(2026, 11, 23, 17, 0, tzinfo=ET))           # Monday: both results filled
    assert [t for t, _ in sent] == ["Option bets: 1 of 1 right"] and "in 1 day" in sent[0][1] and "1 week" not in sent[0][1]
    app.run_once(datetime(2026, 11, 27, 17, 30, tzinfo=ET))          # Friday evening
    assert sent[-1][0] == "Option bets: the week" and "stock +5.0% in 1 week" in sent[-1][1] and "Right after 1 week" in sent[-1][1]
    assert S.get("week_queue") == []


def test_option_price_is_graded_too():
    assert O.occ("AAPL", date(2026, 12, 18), "call", 230) == "AAPL261218C00230000"
    assert O.occ("SPY", date(2026, 11, 27), "put", 592.5) == "SPY261127P00592500"
    stock = _closes([100, 101, 99, 98, 97, 105])                      # Mon 11/16 .. Mon 11/23
    opt = _closes([2.0, 2.4, 1.5, 1.2, 0.8, 4.0])
    assert O.option_move(opt, stock, date(2026, 11, 16), 1, date(2026, 12, 18), 100, "call") == pytest.approx(0.2)
    assert O.option_move(opt, stock, date(2026, 11, 16), 5, date(2026, 12, 18), 100, "call") == pytest.approx(1.0)
    # expired before the 1-week date: worth 0 if the stock closed below a call's strike on expiry day
    assert O.option_move(opt, stock, date(2026, 11, 16), 5, date(2026, 11, 19), 100, "call") == pytest.approx(-1.0)
    # a put that expired in the money is worth strike - stock
    assert O.option_move(opt, stock, date(2026, 11, 16), 5, date(2026, 11, 19), 100, "put") == pytest.approx(-0.0)

    app.add_text("AAPL 12/18 100C ask $600K sweep", datetime(2026, 11, 16, 11, 0, tzinfo=ET))
    data = {"AAPL": stock, "SPY": _closes([600, 601, 602, 603, 604, 606])}
    done = app.fill_outcomes(datetime(2026, 11, 23, 17, 0, tzinfo=ET), lambda sym, o, n: data[sym],
                             lambda code, o, n: opt if code == "AAPL261218C00100000" else None)
    assert any("stock +5.0% in 1 week, market +1.0%. Right. The option: +100%." in d for d in done)
    card = O.scorecard(S.rows())
    assert "The option itself" in card and "1 week avg +100%, made money 1/1" in card


def test_beta_and_fair_edge_by_day():
    import numpy as np
    idx = pd.bdate_range("2026-05-01", periods=160)
    rng = np.random.default_rng(1)
    m = pd.Series(100 * np.cumprod(1 + rng.normal(0, 0.01, 160)), index=idx)
    s = pd.Series(50 * np.cumprod(1 + 2 * m.pct_change().fillna(0).values), index=idx)   # moves 2x the market
    b = O.beta(s, m, idx[-1].date())
    assert b == pytest.approx(2.0, abs=0.05)
    assert O.beta(s.tail(10), m.tail(10), idx[-1].date()) is None                         # too little history
    # high-beta bullish alert on an up day: raw "right", but the fair edge is zero
    rows = [{"direction": "bullish", "alert_day": "2026-11-02", "v_1w": "right", "m_1w": 0.04, "spy_1w": 0.02, "beta": 2.0},
            {"direction": "bullish", "alert_day": "2026-11-02", "v_1w": "right", "m_1w": 0.06, "spy_1w": 0.02, "beta": 2.0},
            {"direction": "bearish", "alert_day": "2026-11-03", "v_1w": "right", "m_1w": -0.03, "spy_1w": -0.01, "beta": 1.0}]
    assert O._beta_edge(rows, "1w").startswith("+1.3%")       # (0 + 2% + 2%) / 3
    assert O._by_day(rows, "1w").startswith("+1.5% over 2 days")   # day1 avg 1%, day2 2%
    assert "Fair edge" in O.scorecard(rows) and "Counted by day" in O.scorecard(rows)


def test_simple_report_and_full_report():
    from flowlog import app
    assert O.simple_scorecard([]) == "No option bets logged yet."
    rows = [{"direction": "bullish", "v_1d": "right", "v_1w": "wrong", "m_1w": -0.02, "spy_1w": 0.01, "o_1w": -0.5,
             "alert_day": "2026-11-16", "tags": [], "premium": 1}]
    txt = O.simple_scorecard(rows)
    assert "Right after 1 day: 1 of 1 (100%)." in txt and "Right after 1 week: 0 of 1 (0%)." in txt
    assert "made money 0 of 1 times" in txt and "report full" in txt and "Fair edge" not in txt
    assert app.command("report full") is not None and app.command("report") != app.command("report full")
