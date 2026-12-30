"""Scheduled capture, rendering and delivery · 采样、制图与推送。"""

import logging
import time
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
from math import fsum, isclose
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import DAY, HOUR, LOCAL, MASTER, MINUTE, delivery, wecom
from .accounts import Sample, fetch_equities, needs_review
from .chart import render_set
from .exposure import fetch_exposure
from .flows import fetch_flows, flow_history
from .history import History
from .markets import FIVE_MINUTES, fetch_markets
from .report import WINDOWS, Report, next_sample, risk_metrics
from .settings import DATA, next_slot

log = logging.getLogger(__name__)


def _reconcile(sample, history, accounts, balances, end, full):
    _recheck(sample, history, accounts, balances, end, full)
    for stop, members, recent in history.past_groups(end, full):
        old = Sample(sample, tuple(members))
        try:
            emails = {sha256(email.encode()).hexdigest(): email for email in sample.status}
            previous = {k: emails[v] for k, v in members.items() if k != v}
            _recheck(old, history, previous, members, end, full, stop=stop, overlap=recent)
        except (KeyError, RuntimeError):
            log.warning("former account unavailable  before=%d", stop)


def _recheck(sample, history, accounts, balances, end, full, *, stop=None, overlap=True):
    stop = stop or end
    recent = history.overlap(accounts, balances, stop) if overlap else []
    batches = [(recent, True)] if recent else []
    # Rotate older gaps so one failed lookup cannot block the rest.
    missing = history.gaps(accounts, balances, stop - 1) if full else []
    if missing:
        batches.append(([missing[(end // HOUR) % len(missing)]], False))
    for spans, recheck in batches:
        start = spans[0][1]
        ends = [stop for _, _, stop in spans]
        try:
            if len(spans) == 1:
                net = fetch_flows(
                    sample, accounts, start, ends[0], recheck=recheck, booked=history.booked
                )
                totals = {ends[0]: net}
            else:
                totals = flow_history(sample, accounts, start, ends, booked=history.booked)
            for slot, _, stop in spans:
                net = totals[stop]
                if net and history.repair(accounts, balances, slot, net, recheck=recheck):
                    log.info("transfers reconciled  %s", slot)
        except (RuntimeError, ValueError) as exc:
            log.warning("transfer check deferred  %s  %s", start, exc)


class ReviewPending(RuntimeError):
    """Unverified readings remain outside the NAV series."""


def _transfers(sample, history, accounts, balances, end, observed, probe):
    previous = observed - HOUR if probe else history.previous(accounts, balances, end)
    if previous is None:
        return None
    try:
        transfers = fetch_flows(
            sample, accounts, previous, observed, booked=lambda key: history.booked(key, end)
        )
        if transfers.keys() != balances.keys():
            raise RuntimeError("划转账户不完整")
        return transfers
    except RuntimeError as exc:
        log.warning("transfers unavailable  %s", exc)
        return None


def _confirmed(candidates, before, wallets):
    # Trust a verified first observation even if the market has already rebounded.
    for i, (sample, values, observed) in enumerate(candidates):
        peers = [
            other
            for peer, other, _ in candidates[i + 1 :]
            if other.keys() == values.keys()
            and peer.wallet_values.get(MASTER, {}).keys() == sample.wallet_values.get(MASTER, {}).keys()
        ]
        if (before is None or before.keys() != values.keys()) and not peers:
            continue
        if (not sample.mode_changed(wallets) and sample.corroborated(wallets)) or any(
            all(isclose(v, other[k], rel_tol=0.05, abs_tol=0.01) for k, v in values.items())
            for other in peers
        ):
            return sample, values, observed
    raise ReviewPending("本期权益待核，原始读数已保留，未计入曲线。")


def _capture(client, accounts, end, history, probe, portfolio=()):
    before, wallets = history.baseline(accounts, end)
    readings, candidates = [], []
    transfers = first = None
    for attempt in range(3):
        if attempt:
            if not probe and time.time() * 1000 + 2000 >= end + MINUTE:
                break
            time.sleep(2)
        sample = Sample(client, portfolio)
        try:
            balances = fetch_equities(sample, accounts)
        except RuntimeError as exc:
            readings.append({"error": type(exc).__name__, "observed": int(time.time() * 1000)})
            history.review(end, readings)
            log.warning("equity read failed  %s", exc)
            continue
        observed = int(time.time() * 1000)
        if not probe and not end <= observed < end + MINUTE:
            if not attempt:
                raise RuntimeError("采样已跨分钟，跳过当前快照")
            break
        early = not attempt and needs_review(before, wallets, balances, sample, None)
        if not attempt:
            first = sample
            if early:
                history.review(
                    end, [{"observed": observed, "amounts": balances, "wallets": sample.wallet_values}]
                )
                sample.verify_spot(accounts)
            transfers = _transfers(sample, history, accounts, balances, end, observed, probe)
            if not needs_review(before, wallets, balances, sample, transfers):
                return sample, balances, observed, transfers

        if not early:
            sample.verify_spot(accounts)
        # A mode switch replaces only the master's margin and derivatives wallets.
        switched = sample.mode_changed(wallets)
        missing = any(
            value
            and (name not in sample.wallet_values.get(alias, {}) or (alias, name) in sample.missing)
            for alias, parts in wallets.items()
            if alias in balances
            for name, value in parts.items()
            if not (switched and alias == MASTER and name in {"margin", "usdm", "coinm", "portfolio"})
        )
        valid = not missing and not sample.inconsistent
        readings.append(
            {
                "observed": observed,
                "amounts": balances,
                "wallets": sample.wallet_values,
                "valid": valid,
                "verified": sorted(sample.verified),
            }
        )
        history.review(end, readings)
        if valid:
            candidates.append((sample, balances, observed))

    sample, balances, observed = _confirmed(candidates, before, wallets)
    if sample is not first:
        transfers = _transfers(sample, history, accounts, balances, end, observed, probe)
    log.info("equity verified  slot=%d  observed=%d", end, observed)
    return sample, balances, observed, transfers


def _quotes(client, history, markets, first, end, full):
    close = end // FIVE_MINUTES * FIVE_MINUTES
    # Wait for publication only after capturing the account at the scheduled minute.
    delay = (close + 5000 - time.time_ns() // 1_000_000) / 1000
    if 0 < delay <= 5:
        time.sleep(delay)
    start = (
        min(close - max(WINDOWS) * DAY, first // FIVE_MINUTES * FIVE_MINUTES)
        if full
        else close - FIVE_MINUTES
    )
    split = history.legacy_end // HOUR * HOUR
    quotes, warnings = fetch_markets(
        client, max(split, start), close, markets, db=history.db, interval=FIVE_MINUTES
    )
    if start < split:
        old, gaps = fetch_markets(client, start // HOUR * HOUR, split, markets, db=history.db)
        quotes = {name: old[name] | quotes[name] for name in quotes}
        warnings = gaps | warnings
    return quotes, warnings


def collect(client, settings, slot, history, *, probe=False, full=True):
    end = int(slot.timestamp()) * 1000
    accounts = settings.accounts
    portfolio = settings.portfolio_accounts
    history.select(accounts, portfolio)
    if portfolio:
        accounts = {k: v for k, v in accounts.items() if k in portfolio}
    sample, balances, observed, transfers = _capture(client, accounts, end, history, probe, portfolio)

    risk, positions = {}, None
    try:
        positions = fetch_exposure(sample, accounts)
        if not probe and int(time.time() * 1000) >= end + MINUTE:
            raise RuntimeError("持仓读取已跨分钟，本期敞口留空")
        if positions.keys() != balances.keys():
            raise RuntimeError("持仓账户不完整")
        risk = risk_metrics(positions, fsum(balances.values()))
    except RuntimeError as exc:
        log.warning("positions unavailable  %s", exc)

    curves = history.record(
        accounts,
        balances,
        0 if full else end - HOUR,
        end,
        risk=risk or None,
        positions=positions if risk else None,
        flow=fsum(transfers.values()) if transfers is not None else None,
        observed_ms=observed,
        account_flows=transfers,
        wallets=sample.wallet_values,
        next_ms=next_sample(end, settings.minutes),
    )
    if not probe and history.gap_ms:
        _reconcile(sample, history, accounts, balances, end, full)
    if history.changed:
        log.info("account group changed  accounts=%d", len(balances))
    first = min(min(series) for series in curves.values())
    quotes, warnings = _quotes(client, history, settings.markets, first, end, full)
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
        internal=history.internal,
        changed=history.changed,
        transitions=history.transitions,
        gap_ms=history.gap_ms,
        bar_ms=FIVE_MINUTES,
        legacy_end=history.legacy_end // HOUR * HOUR,
        breaks=history.breaks,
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
        f"master={MASTER in report.accounts}  accounts={len(report.accounts)}  "
        f"markets={len(report.markets)}  "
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
        full = not webhook or settings.should_send(slot)
        report = collect(client, settings, slot, history, full=full)
        log.info(
            "snapshot %s  accounts=%d  bars_incomplete=%d",
            slot.isoformat(),
            sum(end in series for series in report.accounts.values()),
            len(report.warnings),
        )
        if not full:
            return
        if webhook:
            report.pending = history.db.execute(
                """SELECT MAX(slot) FROM snapshot_reviews WHERE status='pending'
                   AND slot > COALESCE((SELECT MAX(slot) FROM deliveries WHERE status='complete'), 0)"""
            ).fetchone()[0]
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
    log.info(
        "binance-equity-monitor  UTC+8  sample=%s  send=%s", settings.minutes, settings.send_minutes
    )
    last = None
    while True:
        now = datetime.now(LOCAL)
        slot = next_slot(now, settings.minutes)
        if last is not None and slot <= last:
            slot = next_slot(last + timedelta(minutes=1), settings.minutes)
        delay = (slot - now).total_seconds()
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
            if settings.send_text and settings.should_send(slot):
                directory.mkdir(parents=True, exist_ok=True)
                detail = (
                    str(exc) if isinstance(exc, ReviewPending) else "本期生成失败，请检查服务日志。"
                )
                message = f"权益报表  ·  {slot:%Y-%m-%d %H:%M}  UTC+8\n{detail}"
                with closing(History(directory / "equity.sqlite3")) as history:
                    _publish(history, webhook, int(slot.timestamp()) * 1000, {}, message)
