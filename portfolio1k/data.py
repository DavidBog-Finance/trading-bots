"""Market data for Portfolio 1k (Alpaca free plan: IEX stock bars, indicative option quotes).
Everything that touches the network lives here, so rules.py stays pure and testable."""
import json
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
from alpaca.data.enums import DataFeed, OptionsFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.historical.option import OptionHistoricalDataClient
from alpaca.data.requests import OptionBarsRequest, OptionChainRequest, OptionSnapshotRequest, StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.enums import ContractType
from alpaca.trading.requests import GetOptionContractsRequest

import broker as B
import config as C
from portfolio1k import settings as S

ET = ZoneInfo("America/New_York")


def _stocks():
    return StockHistoricalDataClient(C.ALPACA_API_KEY, C.ALPACA_SECRET_KEY)


def _options():
    return OptionHistoricalDataClient(C.ALPACA_API_KEY, C.ALPACA_SECRET_KEY)


def intraday_bars(symbols: list, now_et: datetime) -> dict:
    """Today's CLOSED 5-minute bars per symbol (IEX feed, real time on the free plan)."""
    start = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    req = StockBarsRequest(symbol_or_symbols=symbols, timeframe=TimeFrame(5, TimeFrameUnit.Minute),
                           start=start.astimezone(timezone.utc), feed=DataFeed.IEX)
    df = _stocks().get_stock_bars(req).df
    out = {}
    if df.empty:
        return out
    cutoff = now_et - timedelta(minutes=5)  # a bar that started less than 5 min ago is still forming
    for sym in symbols:
        if sym not in df.index.get_level_values(0):
            continue
        d = df.xs(sym)[["open", "high", "low", "close", "volume"]].copy()
        d.index = pd.to_datetime(d.index).tz_convert(ET)
        out[sym] = d[d.index <= cutoff]
    return out


def history_bars(symbols: list, days: int, today: date) -> dict:
    """5-minute IEX bars for about the last `days` COMPLETED sessions (today excluded), regular hours only:
    {symbol: {date: DataFrame}}. Used by `validate` to replay the setups on names before adding them."""
    end = datetime(today.year, today.month, today.day, tzinfo=ET)
    start = end - timedelta(days=int(days * 1.5) + 4)
    req = StockBarsRequest(symbol_or_symbols=symbols, timeframe=TimeFrame(5, TimeFrameUnit.Minute),
                           start=start.astimezone(timezone.utc), end=end.astimezone(timezone.utc), feed=DataFeed.IEX)
    df = _stocks().get_stock_bars(req).df
    out = {}
    if df.empty:
        return out
    for sym in symbols:
        if sym not in df.index.get_level_values(0):
            continue
        d = df.xs(sym)[["open", "high", "low", "close", "volume"]].copy()
        d.index = pd.to_datetime(d.index).tz_convert(ET)
        d = d[[(t.hour, t.minute) >= (9, 30) and (t.hour, t.minute) < (16, 0) for t in d.index]]
        by_day = {k: g for k, g in d.groupby(d.index.date)}
        out[sym] = dict(sorted(by_day.items())[-days:])
    return out


def daily_bars(symbols: list, days: int = 60) -> dict:
    """Daily OHLCV (SIP, split-adjusted) for completed sessions: {symbol: DataFrame indexed by date}."""
    from alpaca.data.enums import Adjustment
    end = datetime.now(timezone.utc) - timedelta(minutes=16)
    req = StockBarsRequest(symbol_or_symbols=symbols, timeframe=TimeFrame.Day, start=end - timedelta(days=int(days * 1.5)),
                           end=end, adjustment=Adjustment.SPLIT, feed=DataFeed.SIP)
    df = _stocks().get_stock_bars(req).df
    out = {}
    for sym in symbols:
        if df.empty or sym not in df.index.get_level_values(0):
            continue
        d = df.xs(sym)[["open", "high", "low", "close", "volume"]].copy()
        d.index = pd.to_datetime(d.index).tz_convert(ET).date
        out[sym] = d
    return out


def daily_closes(symbols: list) -> dict:
    out = {}
    for s in symbols:
        try:
            out[s] = B.stock_daily_closes(s, days=40)
        except Exception as e:
            B.log.warning("[1k] daily closes for %s failed: %s", s, e)
    return out


def last_trade_age_ok(df: pd.DataFrame, now_et: datetime) -> bool:
    """Stale-data guard: the newest closed bar must be recent."""
    return not df.empty and (now_et - df.index[-1]) <= timedelta(minutes=12)


def candidates(trading_client, underlying: str, direction: str, spot: float, today: date) -> list:
    """Calls or puts 2-7 days out (single stocks: up to 14) near the money, with quote, delta, implied
    volatility, open interest and (if available) volume."""
    from portfolio1k.rules import max_dte
    ctype = ContractType.CALL if direction == "call" else ContractType.PUT
    lo, hi = spot * 0.95, spot * 1.05
    top = today + timedelta(days=max_dte(underlying))
    chain = _options().get_option_chain(OptionChainRequest(
        underlying_symbol=underlying, type=ctype, feed=option_feed(),
        expiration_date_gte=today + timedelta(days=S.MIN_DTE), expiration_date_lte=top,
        strike_price_gte=lo, strike_price_lte=hi))
    oi = {}
    resp = trading_client.get_option_contracts(GetOptionContractsRequest(
        underlying_symbols=[underlying], type=ctype,
        expiration_date_gte=today + timedelta(days=S.MIN_DTE), expiration_date_lte=top,
        strike_price_gte=f"{lo:.2f}", strike_price_lte=f"{hi:.2f}", limit=1000))
    for c in resp.option_contracts or []:
        oi[c.symbol] = (float(c.open_interest or 0), c.expiration_date, float(c.strike_price))
    rows = []
    for sym, snap in chain.items():
        if sym not in oi or not snap.latest_quote:
            continue
        q = snap.latest_quote
        rows.append({"symbol": sym, "expiry": oi[sym][1], "strike": oi[sym][2], "oi": oi[sym][0],
                     "delta": snap.greeks.delta if snap.greeks else None,
                     "iv": float(snap.implied_volatility) if getattr(snap, "implied_volatility", None) else None,
                     "bid": float(q.bid_price or 0), "ask": float(q.ask_price or 0),
                     "quote_time": q.timestamp, "volume": None})
    add_volume(rows, today)
    return rows


def latest_price(symbol: str) -> float | None:
    from alpaca.data.requests import StockLatestTradeRequest
    try:
        t = _stocks().get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX))
        return float(t[symbol].price)
    except Exception as e:
        B.log.info("[1k] latest price for %s failed: %s", symbol, e)
        return None


def chain_view(trading_client, underlying: str, expiry: date | None, today: date, max_days: int = 60) -> tuple:
    """(share price, expiry dates, chosen expiry, rows) for the dashboard's option chain. rows hold both calls
    and puts for ONE expiry within 15% of the share price: strike, side, bid, ask, delta, iv, open interest."""
    spot = latest_price(underlying)
    lo, hi = (spot * 0.85, spot * 1.15) if spot else (None, None)
    req = dict(underlying_symbols=[underlying], expiration_date_gte=today,
               expiration_date_lte=today + timedelta(days=max_days), limit=1000)
    if spot:
        req.update(strike_price_gte=f"{lo:.2f}", strike_price_lte=f"{hi:.2f}")
    contracts = trading_client.get_option_contracts(GetOptionContractsRequest(**req)).option_contracts or []
    expiries = sorted({c.expiration_date for c in contracts})
    if not expiries:
        return spot, [], None, []
    if expiry not in expiries:
        later = [e for e in expiries if (e - today).days >= S.MIN_DTE]
        expiry = later[0] if later else expiries[0]
    oi = {c.symbol: float(c.open_interest or 0) for c in contracts if c.expiration_date == expiry}
    creq = dict(underlying_symbol=underlying, feed=option_feed(), expiration_date=expiry)
    if spot:
        creq.update(strike_price_gte=lo, strike_price_lte=hi)
    chain = _options().get_option_chain(OptionChainRequest(**creq))
    from portfolio1k.rules import parse_occ
    rows = []
    for sym, snap in chain.items():
        info = parse_occ(sym)
        if not info or not snap.latest_quote:
            continue
        q = snap.latest_quote
        rows.append({"strike": info["strike"], "side": "C" if info["direction"] == "call" else "P",
                     "bid": float(q.bid_price or 0), "ask": float(q.ask_price or 0),
                     "delta": snap.greeks.delta if snap.greeks else None,
                     "iv": float(snap.implied_volatility) if getattr(snap, "implied_volatility", None) else None,
                     "oi": oi.get(sym, 0.0)})
    return spot, expiries, expiry, rows


def add_volume(rows: list, today: date):
    """Today's contract volume from option daily bars (best effort; None if the feed doesn't have it)."""
    near = [r for r in rows if r["delta"] is not None and 0.3 <= abs(r["delta"]) <= 0.65][:100]
    if not near:
        return
    try:
        bars = _options().get_option_bars(OptionBarsRequest(symbol_or_symbols=[r["symbol"] for r in near],
                                                            timeframe=TimeFrame.Day, start=today))
        vol = {s: float(sum(b.volume for b in bl)) for s, bl in bars.data.items()}
        for r in near:
            r["volume"] = vol.get(r["symbol"], 0.0)
    except Exception as e:
        B.log.info("[1k] option volume unavailable (%s); open-interest filter still applies", e)


def option_feed() -> OptionsFeed:
    """Named on every request, so a change in Alpaca's default can never silently switch feeds."""
    return OptionsFeed.OPRA if S.OPTION_FEED == "opra" else OptionsFeed.INDICATIVE


def option_quote(symbol: str) -> tuple[float, float, datetime | None]:
    snap = _options().get_option_snapshot(OptionSnapshotRequest(symbol_or_symbols=symbol, feed=option_feed()))[symbol]
    q = snap.latest_quote
    return float(q.bid_price or 0), float(q.ask_price or 0), q.timestamp


def option_quotes(symbols: list) -> dict:
    """{occ: (bid, ask)} for many contracts in one request (the replay price recorder)."""
    if not symbols:
        return {}
    snaps = _options().get_option_snapshot(OptionSnapshotRequest(symbol_or_symbols=list(symbols), feed=option_feed()))
    return {s: (float(v.latest_quote.bid_price or 0), float(v.latest_quote.ask_price or 0))
            for s, v in snaps.items() if v and v.latest_quote}


def earnings_dates(symbols: list, today: date, days: int = 10) -> dict:
    """Next earnings date per watchlist stock from Nasdaq's public calendar. If the calendar can't
    be read, single stocks are marked unknown (None in the dict) and the runner skips them that day."""
    want = {s for s in symbols if s not in S.ETFS}
    found, ok = {}, True
    for i in range(days + 1):
        d = today + timedelta(days=i)
        if d.weekday() >= 5:
            continue
        try:
            req = urllib.request.Request(f"https://api.nasdaq.com/api/calendar/earnings?date={d.isoformat()}",
                                         headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                rows = (json.load(r).get("data") or {}).get("rows") or []
        except Exception as e:
            B.log.warning("[1k] earnings calendar failed for %s: %s", d, e)
            ok = False
            break
        for row in rows:
            s = (row.get("symbol") or "").upper()
            if s in want and s not in found:
                found[s] = d.isoformat()
    return {s: found.get(s) if ok else "unknown" for s in want}
