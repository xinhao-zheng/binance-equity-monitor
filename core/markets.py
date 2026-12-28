"""Hourly USDT closes · 币安小时收盘价。"""

import math
import re
import time

from . import DAY, HOUR

KLINES = {"spot": "/api/v3/klines", "fapi": "/fapi/v1/klines"}


def validate_markets(markets: dict[str, str]) -> None:
    for label, source in markets.items():
        if not isinstance(label, str) or not label.strip():
            raise ValueError("基准名称不能为空")
        if not isinstance(source, str) or not re.fullmatch(r"(spot|fapi):[A-Z0-9]+USDT", source):
            raise ValueError("基准格式须为 spot:交易对 或 fapi:交易对，以 USDT 报价")
        if source == "fapi:SPXUSDT":
            raise ValueError("SPXUSDT 是加密资产。标普 500 可用 SPYB 现货或 SPY 永续追踪")


def _bars(client, source, first, last, limit):
    venue, symbol = source.split(":")
    prices = {}
    # The 09:00 bar closes at 10:00, including for a 10:10 sample.
    params = {
        "symbol": symbol,
        "interval": "1h",
        "startTime": first - HOUR,
        "endTime": last - 1,
        "limit": limit,
    }
    rows = client.get(KLINES[venue], params, base=venue)
    if not isinstance(rows, list) or (first == HOUR and limit == 1 and len(rows) > 1):
        raise ValueError("K 线格式无效")
    for row in rows:
        try:
            slot = int(row[6]) + 1
            if slot % HOUR or not first <= slot <= last or int(row[0]) != slot - HOUR:
                continue
            price = float(row[4])
            if math.isfinite(price) and price > 0 and int(row[8]) > 0:
                prices[slot] = price
        except (IndexError, KeyError, TypeError, ValueError, OverflowError):
            continue
    return prices


def _pages(first, last, known):
    """Read newest gaps first. Each page has at most 1,000 missing bars."""
    for slot in [*reversed(known), first - HOUR]:
        while last > slot:
            start = max(slot + HOUR, last - 999 * HOUR)
            yield start, last
            last = start - HOUR
        last = slot - HOUR


def _cache(db, source, start, end, prices, now):
    # A just-closed bar may still be publishing. Only historical gaps back off.
    rows = (
        (source, t, prices.get(t), now + DAY)
        for t in range(start, end + 1, HOUR)
        if t < now or t in prices
    )
    with db:
        db.executemany(
            """INSERT INTO market_bars VALUES (?, ?, ?, ?)
               ON CONFLICT(source,slot) DO UPDATE SET price=excluded.price, retry=excluded.retry
               WHERE market_bars.price IS NULL""",
            rows,
        )


def fetch_markets(
    client, start_ms: int, end_ms: int, markets: dict[str, str], *, db=None
) -> tuple[dict[str, dict[int, float]], dict[str, str]]:
    """Return hourly closes on [start_ms, end_ms] and warnings. Gaps stay empty."""
    if start_ms < HOUR or start_ms > end_ms or start_ms % HOUR or end_ms % HOUR:
        raise ValueError("基准起止时间须为递增的整点毫秒时间戳")
    validate_markets(markets)
    if db is not None:
        _schema(db)
    now = time.time_ns() // 1_000_000 // HOUR * HOUR
    last = min(end_ms, now)
    series, warnings = {}, {}
    for label, source in markets.items():
        first, known, listed = start_ms, {}, None
        if db is not None:
            row = db.execute("SELECT slot FROM market_first WHERE source=?", (source,)).fetchone()
            if row:
                listed = row[0]
                first = max(first, listed)
            known = dict(
                db.execute(
                    """SELECT slot, price FROM market_bars WHERE source=? AND slot BETWEEN ? AND ?
                       AND (price IS NOT NULL OR (slot<? AND retry>?)) ORDER BY slot""",
                    (source, first, last, now, now),
                )
            )
        prices = {t: value for t, value in known.items() if value is not None}
        try:
            for start, end in _pages(first, last, known):
                if end < first:
                    break
                start = max(start, first)
                page = _bars(client, source, start, end, (end - start) // HOUR + 1)
                prices.update(page)
                if db is None:
                    continue
                _cache(db, source, start, end, page, now)
                # A short page alone cannot establish a listing date.
                if listed is not None or start >= now or start in page or start_ms in known:
                    continue
                probe = _bars(client, source, HOUR, now, 1)
                if not probe or min(probe) > min(prices, default=now):
                    continue
                listed = min(probe)
                first = max(first, listed)
                with db:
                    db.execute("INSERT OR IGNORE INTO market_first VALUES (?,?)", (source, listed))
        except (RuntimeError, OSError, ValueError):
            warnings[label] = "行情请求失败"
        series[label] = dict(sorted(prices.items()))
        count = max(0, (end_ms - first) // HOUR + 1)
        missing = count - len(series[label])
        if missing and label not in warnings:
            warnings[label] = f"缺少 {missing}/{count} 个小时收盘价"
    return series, warnings


def _schema(db):
    """Key prices by venue and symbol so alias changes preserve history."""
    db.execute("""CREATE TABLE IF NOT EXISTS market_bars (
        source TEXT, slot INTEGER, price REAL, retry INTEGER, PRIMARY KEY (source, slot)
    )""")
    db.execute("CREATE TABLE IF NOT EXISTS market_first (source TEXT PRIMARY KEY, slot INTEGER)")
