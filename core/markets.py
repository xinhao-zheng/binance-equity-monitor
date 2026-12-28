"""USDT closes · 币安小时与五分钟收盘价。"""

import math
import re
import time

from . import DAY, HOUR, MINUTE

FIVE_MINUTES = 5 * MINUTE
INTERVALS = {HOUR: "1h", FIVE_MINUTES: "5m"}
PAGE_SIZE = 1000
MAX_5M_PAGES = 12  # A 30-day window needs nine pages. Resume deeper backfills on the next run.
KLINES = {"spot": "/api/v3/klines", "fapi": "/fapi/v1/klines"}


def validate_markets(markets: dict[str, str]) -> None:
    for label, source in markets.items():
        if not isinstance(label, str) or not label.strip():
            raise ValueError("基准名称不能为空")
        if not isinstance(source, str) or not re.fullmatch(r"(spot|fapi):[A-Z0-9]+USDT", source):
            raise ValueError("基准格式须为 spot:交易对 或 fapi:交易对，以 USDT 报价")
        if source == "fapi:SPXUSDT":
            raise ValueError("SPXUSDT 是加密资产。标普 500 可用 SPYB 现货或 SPY 永续追踪")


def _bars(client, source, first, last, interval, *, probe=False):
    venue, symbol = source.split(":")
    prices = {}
    # Binance filters by opening time. Our keys are the following close boundaries.
    params = {
        "symbol": symbol,
        "interval": INTERVALS[interval],
        "startTime": first - interval,
        "endTime": last - 1,
        "limit": 1 if probe else (last - first) // interval + 1,
    }
    rows = client.get(KLINES[venue], params, base=venue)
    if not isinstance(rows, list) or (probe and len(rows) > 1):
        raise ValueError("K 线格式无效")
    for row in rows:
        try:
            slot = int(row[6]) + 1
            if slot % interval or not first <= slot <= last or int(row[0]) != slot - interval:
                continue
            price, trades = float(row[4]), int(row[8])
            if math.isfinite(price) and price > 0 and trades >= 0:
                # A published, flat zero-volume candle still has an exchange close.
                flat = not trades and float(row[5]) == 0 and all(float(v) == price for v in row[1:4])
                prices[slot] = price if trades or flat else None
        except (IndexError, KeyError, TypeError, ValueError, OverflowError):
            continue
    return prices


def _pages(first, last, known, interval):
    """Group sparse gaps into at most one request per 1,000 slots, newest first."""
    for end in range(last, first - 1, -PAGE_SIZE * interval):
        start = max(first, end - (PAGE_SIZE - 1) * interval)
        missing = [t for t in range(start, end + 1, interval) if t not in known]
        if missing:
            yield missing


def _cache(db, source, missing, prices, now):
    # A just-closed bar may still be publishing.
    rows = (
        (source, t, prices.get(t), None if t in prices else now + DAY)
        for t in missing
        if t < now or prices.get(t) is not None
    )
    with db:
        db.executemany(
            """INSERT INTO market_bars VALUES (?, ?, ?, ?)
               ON CONFLICT(source,slot) DO UPDATE SET price=excluded.price, retry=excluded.retry
               WHERE market_bars.price IS NULL""",
            rows,
        )


def fetch_markets(
    client, start_ms: int, end_ms: int, markets: dict[str, str], *, db=None, interval: int = HOUR
) -> tuple[dict[str, dict[int, float]], dict[str, str]]:
    """Return closed bars on [start_ms, end_ms] and warnings. Gaps stay empty."""
    if interval not in INTERVALS:
        raise ValueError("基准周期须为 1 小时或 5 分钟")
    if start_ms < interval or start_ms > end_ms or start_ms % interval or end_ms % interval:
        raise ValueError("基准起止时间须为递增且对齐周期的毫秒时间戳")
    validate_markets(markets)
    if db is not None:
        _schema(db)
    now = time.time_ns() // 1_000_000 // interval * interval
    last = min(end_ms, now)
    series, warnings = {}, {}
    for label, source in markets.items():
        # Keep legacy hourly keys intact, including their first listed close.
        key = source if interval == HOUR else f"{source}:{INTERVALS[interval]}"
        first, known, listed = start_ms, {}, None
        if db is not None:
            row = db.execute("SELECT slot FROM market_first WHERE source=?", (key,)).fetchone()
            if row:
                listed = row[0]
                first = max(first, listed)
            known = dict(
                db.execute(
                    """SELECT slot, price FROM market_bars WHERE source=? AND slot BETWEEN ? AND ?
                       AND (price IS NOT NULL OR (slot<? AND (retry IS NULL OR retry>?)))""",
                    (key, first, last, now, now),
                )
            )
        prices = {t: value for t, value in known.items() if value is not None}
        try:
            probed = False
            for index, gaps in enumerate(_pages(first, last, known, interval)):
                if gaps[-1] < first or (interval == FIVE_MINUTES and index >= MAX_5M_PAGES):
                    break
                gaps = [t for t in gaps if t >= first]
                start = gaps[0]
                page = _bars(client, source, start, gaps[-1], interval)
                prices.update((t, page[t]) for t in gaps if page.get(t) is not None)
                if db is None:
                    continue
                _cache(db, key, gaps, page, now)
                # A short page alone cannot establish a listing date.
                if listed is not None or probed or start >= now or start in page or start_ms in known:
                    continue
                probed = True
                probe = _bars(client, source, interval, now, interval, probe=True)
                if not probe or min(probe) > min(prices, default=now):
                    continue
                listed = min(probe)
                first = max(first, listed)
                with db:
                    db.execute("INSERT OR IGNORE INTO market_first VALUES (?,?)", (key, listed))
        except (RuntimeError, OSError, ValueError):
            warnings[label] = "行情请求失败"
        series[label] = dict(sorted(prices.items()))
        count = max(0, (end_ms - first) // interval + 1)
        missing = count - len(series[label])
        if missing and label not in warnings:
            unit = "小时" if interval == HOUR else " 5 分钟"
            warnings[label] = f"缺少 {missing}/{count} 个{unit}收盘价"
    return series, warnings


def _schema(db):
    """Key prices by venue and symbol so alias changes preserve history."""
    db.execute("""CREATE TABLE IF NOT EXISTS market_bars (
        source TEXT, slot INTEGER, price REAL, retry INTEGER, PRIMARY KEY (source, slot)
    )""")
    db.execute("CREATE TABLE IF NOT EXISTS market_first (source TEXT PRIMARY KEY, slot INTEGER)")
