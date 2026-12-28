"""Scheduled capture, rendering and delivery · 采样、制图与推送。"""

import logging
import time
from contextlib import closing
from datetime import datetime, timedelta
from math import fsum
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import DAY, HOUR, LOCAL, MINUTE, delivery, wecom
from .accounts import Sample, fetch_equities
from .chart import render_set
from .exposure import fetch_exposure
from .flows import fetch_flows
from .history import History
from .markets import fetch_markets
from .report import WINDOWS, Report, risk_metrics
from .settings import DATA, next_slot

log = logging.getLogger(__name__)


def _reconcile(sample, history, accounts, balances, end):
    # Rotate older gaps so one failed lookup cannot block the rest.
    recent = history.recent(accounts, balances, end)
    missing = history.gaps(accounts, balances, end - 1)
    spans = [recent] if recent else []
    if missing:
        spans.append(missing[(end // HOUR) % len(missing)])
    for span in spans:
        slot, start, stop = span
        recheck = span == recent
        try:
            transfers = fetch_flows(sample, accounts, start, stop)
            if recheck and all(
                history.account_flows.get(alias, {}).get(slot) == net
                for alias, net in transfers.items()
            ):
                continue
            if history.repair(accounts, balances, slot, transfers, recheck=recheck):
                log.info("transfers reconciled  %s", slot)
        except (RuntimeError, ValueError) as exc:
            log.warning("transfer check deferred  %s  %s", slot, exc)


def collect(client, settings, slot, history, *, probe=False):
    end = int(slot.timestamp()) * 1000
    sample = Sample(client)
    accounts = settings.accounts
    balances = fetch_equities(sample, accounts)
    observed = int(time.time() * 1000)
    if not probe and not end <= observed < end + MINUTE:
        raise RuntimeError("采样已跨分钟，跳过当前快照")

    risk = {}
    try:
        positions = fetch_exposure(sample, accounts)
        if not probe and int(time.time() * 1000) >= end + MINUTE:
            raise RuntimeError("持仓读取已跨分钟，本期敞口留空")
        if positions.keys() != balances.keys():
            raise RuntimeError("持仓账户不完整")
        risk = risk_metrics(positions, fsum(balances.values()))
    except RuntimeError as exc:
        log.warning("positions unavailable  %s", exc)

    previous = observed - HOUR if probe else history.previous(accounts, balances, end)
    flow = transfers = None
    if previous is not None:
        try:
            transfers = fetch_flows(sample, accounts, previous, observed)
            if transfers.keys() != balances.keys():
                raise RuntimeError("划转账户不完整")
            flow = fsum(transfers.values())
        except RuntimeError as exc:
            transfers = None
            log.warning("transfers unavailable  %s", exc)

    curves = history.record(
        accounts,
        balances,
        0,
        end,
        risk=risk or None,
        flow=flow,
        observed_ms=observed,
        account_flows=transfers,
    )
    if not probe and previous is not None:
        _reconcile(sample, history, accounts, balances, end)
    if history.changed:
        log.warning("account group changed  new baseline  accounts=%d", len(balances))
    close = end // HOUR * HOUR
    first = min(next(iter(curves.values())))
    start = min(close - max(WINDOWS) * DAY, first // HOUR * HOUR)
    quotes, warnings = fetch_markets(client, start, close, settings.markets, db=history.db)
    return Report(
        end,
        0,
        curves,
        quotes,
        settings.markets,
        warnings,
        minutes=settings.minutes,
        risk=history.risk,
        flows=history.flows,
        leverage_limit=settings.leverage_limit,
        account_flows=history.account_flows,
        changed=history.changed,
        gap_ms=history.gap_ms,
    )


def _images(report):
    images = render_set(report)
    for png in images.values():
        wecom.validate_image(png)
    return images


def check(client, settings, slot):
    with closing(History(":memory:")) as history:
        report = collect(client, settings, slot, history, probe=True)
    sizes = "  ".join(f"{name}={len(png)}" for name, png in _images(report).items())
    risk, flows = report.end in report.risk, report.end in report.flows
    print(
        f"accounts={len(report.accounts)}  markets={len(report.markets)}  "
        f"positions={risk}  transfers={flows}  {sizes}"
    )
    for label, warning in report.warnings.items():
        print(label, warning)
    return int(bool(report.warnings) or not risk or not flows)


def _publish(history, webhook, slot, images, text):
    delivery.enqueue(history.db, slot, webhook, images, text)
    delivery.flush(history.db, webhook, int(time.time() * 1000))


def execute(client, settings, slot, webhook="", directory=DATA):
    directory.mkdir(parents=True, exist_ok=True)
    with closing(History(directory / "equity.sqlite3")) as history:
        end = int(slot.timestamp()) * 1000
        if webhook and delivery.reserved(history.db, end):
            delivery.flush(history.db, webhook, int(time.time() * 1000))
            return
        report = collect(client, settings, slot, history)
        log.info(
            "snapshot %s  accounts=%d  bars_incomplete=%d",
            slot.isoformat(),
            len(report.accounts),
            len(report.warnings),
        )
        if webhook and not settings.should_send(slot.hour):
            return
        images = _images(report)
        for name, png in images.items():
            with NamedTemporaryFile(dir=directory, delete=False) as file:
                file.write(png)
            Path(file.name).replace(directory / f"{name}.png")
        if webhook:
            text = report.summary() if settings.send_text else ""
            _publish(history, webhook, report.end, images, text)


def _resume(directory, webhook, now):
    path = directory / "equity.sqlite3"
    if path.is_file():
        with closing(History(path)) as history:
            delivery.flush(history.db, webhook, int(now.timestamp() * 1000))


def run(client, settings, webhook, directory=DATA):
    wecom.validate_webhook(webhook)
    log.info("binance-equity-monitor  UTC+8  minutes=%s", settings.minutes)
    last = None
    while True:
        now = datetime.now(LOCAL)
        slot = next_slot(now, settings.minutes)
        if last is not None and slot <= last:
            slot = next_slot(last + timedelta(minutes=1), settings.minutes)
        # At :00 the exchange may still be publishing the hourly close.
        delay = (slot - now).total_seconds() + (5 if not slot.minute else 0)
        if delay > 0:
            if delay > 45:
                started = time.monotonic()
                _resume(directory, webhook, now)
                delay -= time.monotonic() - started
            time.sleep(max(0, min(delay, 30)))
            continue
        last = slot
        try:
            execute(client, settings, slot, webhook, directory)
        except Exception as exc:
            # Unexpected exceptions may contain request URLs or account identifiers.
            reason = str(exc) if isinstance(exc, RuntimeError | ValueError) else type(exc).__name__
            log.error("report %s  %s", slot.isoformat(), reason)
            if settings.send_text and settings.should_send(slot.hour):
                directory.mkdir(parents=True, exist_ok=True)
                message = f"权益报表  ·  {slot:%Y-%m-%d %H:%M}  UTC+8\n本期生成失败，请检查服务日志。"
                with closing(History(directory / "equity.sqlite3")) as history:
                    _publish(history, webhook, int(slot.timestamp()) * 1000, {}, message)
