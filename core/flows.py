"""Net cash flows in USDT · 母子账户净资金流。"""

import re
from bisect import bisect_left
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from itertools import product
from math import isfinite

from . import DAY, MASTER, MINUTE
from .accounts import DATA_ERRORS, Sample, parse_amount

UNIVERSAL = "/sapi/v1/sub-account/universalTransfer"
SPOT = "/sapi/v1/sub-account/sub/transfer/history"
FUNDING = "/sapi/v1/asset/transfer"
WEEK = 7 * DAY
DEPOSIT = "/sapi/v1/capital/deposit/hisrec"
SUB_DEPOSIT = "/sapi/v1/capital/deposit/subHisrec"
WITHDRAW = "/sapi/v1/capital/withdraw/history"
INCLUDED = {"SPOT", "MARGIN", "USDT_FUTURE", "COIN_FUTURE"}
EXCLUDED = {"ISOLATED_MARGIN", "FUNDING", "EARN"}


class Flows(dict):
    """Net amounts by account, backed by the individual postings for this interval."""

    def __init__(self, events, names=()):
        self.events = events
        totals = dict.fromkeys(names, Decimal(0))
        for legs in events.values():
            for name, value in legs.items():
                totals[name] = totals.get(name, 0) + Decimal(value)
        super().__init__((name, float(value)) for name, value in totals.items())
        if not all(map(isfinite, self.values())):
            raise RuntimeError("资金流超出有效范围")


def _history(client, path, value, field, start, end):
    limit = {UNIVERSAL: 500, SPOT: 200, FUNDING: 100}[path]
    size, index = ("size", "current") if path == FUNDING else ("limit", "page")
    params = {field: value, "startTime": start, "endTime": end, size: limit}
    seen = set()
    total = None
    page = 1
    while True:
        data = client.get(path, {**params, index: page}, signed=True)
        if path != SPOT:
            if path == FUNDING:
                count, rows = data["total"], data.get("rows", [])
            else:
                count, rows = data["totalCount"], data["result"]
            if type(count) is not int or count < 0 or total not in (None, count):
                raise RuntimeError("划转总数缺失或发生变化")
            total = count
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
    # Legacy records have no wallet fields. Keep their account-level treatment.
    wallets = ("SPOT", "SPOT")
    if "fromAccountType" in row or "toAccountType" in row:
        wallets = row.get("fromAccountType"), row.get("toAccountType")
    if not set(wallets) <= INCLUDED | EXCLUDED:
        raise RuntimeError("划转钱包类型未知")
    return time, src, dst, asset, amount, wallets


def _events(client, emails, start, end):
    # Both endpoints and both sides can report the same transfer.
    seen = {}
    for left in range(start + 1, end + 1, WEEK):
        right = min(end, left + WEEK - 1)
        # Read typed transfers first. The spot history can repeat them without wallet types.
        for path, email, side in product((UNIVERSAL, SPOT), emails, ("fromEmail", "toEmail")):
            for key, row in _history(client, path, email, side, left, right):
                if row["status"] in ("FAILED", "FAILURE"):
                    continue
                event = _event(path, row)
                time, src, dst, *_ = event
                if not left <= time <= right:
                    raise RuntimeError("划转时间超出查询区间")
                if email != (src if side == "fromEmail" else dst):
                    raise RuntimeError("划转明细与查询账户不符")
                if key in seen:
                    if seen[key][:-1] != event[:-1] or (path == UNIVERSAL and seen[key] != event):
                        raise RuntimeError("同一划转编号的明细不一致")
                    continue
                seen[key] = event
                yield key, event


def _funding(client, start, end):
    """Only the selected master's trading wallets are inside the boundary."""
    for left in range(start + 1, end + 1, WEEK):
        right = min(end, left + WEEK - 1)
        for wallet, sign in product(("MAIN", "MARGIN", "UMFUTURE", "CMFUTURE"), (1, -1)):
            kind = f"FUNDING_{wallet}" if sign > 0 else f"{wallet}_FUNDING"
            for key, row in _history(client, FUNDING, kind, "type", left, right):
                if row["status"] == "FAILED":
                    continue
                time, asset, amount = row["timestamp"], row["asset"], parse_amount(row["amount"])
                if row["type"] != kind or row["status"] != "CONFIRMED":
                    raise RuntimeError("资金钱包划转类型或状态未确认")
                if type(time) is not int or not left <= time <= right:
                    raise RuntimeError("资金钱包划转时间超出查询区间")
                if not re.fullmatch("[A-Z0-9]+", asset) or amount <= 0:
                    raise RuntimeError("资金钱包划转币种或数量无效")
                yield key, time, sign * amount * _rate(client, asset, time)


def _capital(client, path, start, end, email, booked):
    # Leave one day for the settlement lookback within Binance's 90-day query window.
    span = 88 * DAY
    for left in range(start, end, span):
        yield from _settled(client, path, left, min(left + span, end), email, booked)


def _settled(client, path, start, end, email, booked):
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
                # A later completion time cannot move an already credited deposit.
                event = sha256(f"{path}|{email}|{key}".encode()).hexdigest()
                if booked and booked(event):
                    continue
                amount = parse_amount(row["amount"])
                if amount <= 0:
                    raise RuntimeError("充提金额无效")
                value = amount * _rate(client, row["coin"], time)
                yield event, time, -value if path == WITHDRAW else value
        if len(rows) < limit:
            return


def _postings(sample, roster, start, end, booked):
    # Only the master is absent from the full sub-account list.
    aliases = {email: name for name, email in roster.items() if email}
    master = None
    emails = sample.status if MASTER in roster else aliases
    for key, (time, src, dst, asset, amount, wallets) in _events(sample, emails, start, end):
        if src == dst and (wallets[0] in INCLUDED) == (wallets[1] in INCLUDED):
            continue
        legs = {}
        for email, wallet, qty in zip((src, dst), wallets, (-amount, amount)):
            if MASTER in roster and email not in sample.status:
                if master and master != email:
                    raise RuntimeError("母账户划转对手方不一致")
                master = email
                aliases[email] = MASTER
            if email in aliases:
                value = qty * _rate(sample, asset, time) if wallet in INCLUDED else Decimal(0)
                legs[aliases[email]] = legs.get(aliases[email], 0) + value
        if legs:
            yield f"T:{key}", time, legs
    if MASTER in roster:
        for key, time, value in _funding(sample, start, end):
            yield f"F:{key}", time, {MASTER: value}
    for name, email in roster.items():
        paths = (DEPOSIT, WITHDRAW) if name == MASTER else (SUB_DEPOSIT,)
        for path in paths:
            for key, time, value in _capital(sample, path, start, end, email, booked):
                yield key, time, {name: value}


def flow_history(client, accounts, start, ends, *, recheck=True, booked=None):
    """Assign each posting to the first observation at or after settlement."""
    try:
        sample = client if isinstance(client, Sample) else Sample(client)
        roster = sample.roster(accounts)
        if any(email and email not in sample.status for email in roster.values()):
            raise RuntimeError("划转账户不完整")
        # On replay only explicit postings may change a previously recorded balance.
        batches = {end: {} for end in ends}
        for key, time, legs in _postings(sample, roster, start, ends[-1], booked):
            stop = ends[bisect_left(ends, time)]
            batches[stop][key] = {name: str(value) for name, value in legs.items()}
        return {stop: Flows(events, () if recheck else roster) for stop, events in batches.items()}
    except (*DATA_ERRORS, IndexError, OSError):
        raise RuntimeError("无法核实资金流或折算价格") from None


def fetch_flows(client, accounts, start_ms, end_ms, *, recheck=False, booked=None):
    """Net inflow over (start, end]. Internal transfers cancel at portfolio level."""
    if type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms < end_ms:
        raise RuntimeError("划转查询区间无效")
    totals = flow_history(client, accounts, start_ms, [end_ms], recheck=recheck, booked=booked)
    return totals[end_ms]
