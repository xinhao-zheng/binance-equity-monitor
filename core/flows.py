"""Net cash flows in USDT · 母子账户净资金流。"""

import re
from datetime import datetime, timezone
from decimal import Decimal
from itertools import product
from math import isfinite

from . import DAY, MASTER, MINUTE
from .accounts import DATA_ERRORS, Sample, parse_amount, selected_accounts

UNIVERSAL = "/sapi/v1/sub-account/universalTransfer"
SPOT = "/sapi/v1/sub-account/sub/transfer/history"
WEEK = 7 * DAY
DEPOSIT = "/sapi/v1/capital/deposit/hisrec"
SUB_DEPOSIT = "/sapi/v1/capital/deposit/subHisrec"
WITHDRAW = "/sapi/v1/capital/withdraw/history"


def _history(client, path, email, side, start, end):
    limit = 500 if path == UNIVERSAL else 200
    params = {side: email, "startTime": start, "endTime": end, "limit": limit}
    seen = set()
    total = None
    page = 1
    while True:
        data = client.get(path, dict(params, page=page), signed=True)
        if path == UNIVERSAL:
            count = data["totalCount"]
            if type(count) is not int or count < 0 or total not in (None, count):
                raise RuntimeError("划转总数缺失或发生变化")
            total, rows = count, data["result"]
        else:
            rows = data
        if not isinstance(rows, list) or len(rows) > limit:
            raise RuntimeError("划转明细格式无效")
        for row in rows:
            key = str(row["tranId"])
            if not key.isdecimal() or key in seen:
                raise RuntimeError("划转编号无效或分页重复")
            seen.add(key)
            yield key, row
        if total is not None:
            if len(seen) == total:
                return
            if not rows or len(seen) > total:
                raise RuntimeError("划转分页不完整")
        elif len(rows) < limit:
            return
        page += 1


def _rate(client, asset, timestamp):
    if asset == "USDT":
        return Decimal(1)
    # The previous minute must have traded. A live quote would include later moves.
    end = timestamp // MINUTE * MINUTE
    rows = client.get(
        "/api/v3/klines",
        {
            "symbol": asset + "USDT",
            "interval": "1m",
            "startTime": end - MINUTE,
            "endTime": end - 1,
            "limit": 1,
        },
    )
    (bar,) = rows
    rate = Decimal(str(bar[4]))
    if (
        bar[0] != end - MINUTE
        or bar[6] != end - 1
        or int(bar[8]) <= 0
        or not rate.is_finite()
        or rate <= 0
    ):
        raise RuntimeError("缺少划转时点的折算价格")
    return rate


def _event(path, row):
    if row["status"] != "SUCCESS":
        raise RuntimeError("划转状态未确认")
    if path == UNIVERSAL:
        time, qty = row["createTimeStamp"], row["amount"]
        src, dst = row["fromEmail"], row["toEmail"]
    else:
        time, qty = row["time"], row["qty"]
        src, dst = row["from"], row["to"]
    src, dst = src.strip().lower(), dst.strip().lower()
    asset, amount = row["asset"], Decimal(str(qty))
    if type(time) is not int or time <= 0 or "@" not in src or "@" not in dst:
        raise RuntimeError("划转时间或账户无效")
    if not re.fullmatch("[A-Z0-9]+", asset) or not amount.is_finite() or amount <= 0:
        raise RuntimeError("划转币种或数量无效")
    return time, src, dst, asset, amount


def _events(client, emails, start, end):
    # Both endpoints and both sides can report the same transfer.
    seen = {}
    for left in range(start + 1, end + 1, WEEK):
        right = min(end, left + WEEK - 1)
        for email, side, path in product(emails, ("fromEmail", "toEmail"), (UNIVERSAL, SPOT)):
            for key, row in _history(client, path, email, side, left, right):
                if row["status"] in ("FAILED", "FAILURE"):
                    continue
                event = _event(path, row)
                time, src, dst, *_ = event
                if not left <= time <= right:
                    raise RuntimeError("划转时间超出查询区间")
                if src == dst:
                    continue
                if email != (src if side == "fromEmail" else dst):
                    raise RuntimeError("划转明细与查询账户不符")
                if key in seen:
                    if seen[key] != event:
                        raise RuntimeError("同一划转编号的明细不一致")
                    continue
                seen[key] = event
                yield event


def _capital(client, path, start, end, email=None):
    # Leave one day for the settlement lookback within Binance's 90-day query window.
    span = 88 * DAY
    for left in range(start, end, span):
        yield from _settled(client, path, left, min(left + span, end), email)


def _settled(client, path, start, end, email):
    # Binance filters by submission time. Assign settled funds to (start, end] only once.
    limit = 200 if email else 1000
    params = {"startTime": max(0, start - DAY), "endTime": end, "limit": limit}
    if email:
        params["email"] = email
    seen = set()
    while True:
        rows = client.get(path, dict(params, offset=len(seen)), signed=True)
        if not isinstance(rows, list) or len(rows) > limit:
            raise RuntimeError("充提记录不完整")
        for row in rows:
            key = row["id"]
            if not key or key in seen:
                raise RuntimeError("充提记录编号缺失或重复")
            seen.add(key)
            if int(row.get("walletType", 0)) != 0:
                continue
            if path == WITHDRAW:
                if int(row["status"]) != 6:
                    continue
                stamp = datetime.fromisoformat(row.get("completeTime") or row["applyTime"])
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                time = int(stamp.timestamp() * 1000)
            else:
                if int(row["status"]) not in (1, 6):
                    continue
                time = int(row.get("completeTime") or row["insertTime"])
            if start < time <= end:
                amount = parse_amount(row["amount"])
                if amount <= 0:
                    raise RuntimeError("充提金额无效")
                value = amount * _rate(client, row["coin"], time)
                yield -value if path == WITHDRAW else value
        if len(rows) < limit:
            return


def fetch_flows(client, accounts: dict[str, str], start_ms: int, end_ms: int) -> dict[str, float]:
    """Net inflow over (start, end]. Internal transfers cancel at portfolio level."""
    if type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms < end_ms:
        raise RuntimeError("划转查询区间无效")
    try:
        sample = client if isinstance(client, Sample) else Sample(client)
        roster = selected_accounts(sample, accounts)
        # Query all sub-accounts, including those outside a selected reporting group.
        net = dict.fromkeys(sample.status, Decimal(0))
        other = set()
        for timestamp, src, dst, asset, amount in _events(sample, net, start_ms, end_ms):
            other.update({src, dst} - net.keys())
            if len(other) > 1:
                raise RuntimeError("母账户划转对手方不一致")
            value = amount * _rate(sample, asset, timestamp)
            if src in net:
                net[src] -= value
            if dst in net:
                net[dst] += value
        # Sub-account transfers are internal. External deposits and withdrawals are not.
        master = -sum(net.values(), Decimal(0))
        for path in (DEPOSIT, WITHDRAW):
            master += sum(_capital(sample, path, start_ms, end_ms))
        result = {MASTER: float(master)}
        for name, email in roster.items():
            deposits = _capital(sample, SUB_DEPOSIT, start_ms, end_ms, email)
            result[name] = float(net[email] + sum(deposits))
        if not all(map(isfinite, result.values())):
            raise RuntimeError("资金流超出有效范围")
        return result
    except (*DATA_ERRORS, IndexError, OSError):
        raise RuntimeError("无法核实资金流或折算价格") from None
