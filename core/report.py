"""Portfolio returns and risk · 份额净值、回撤与敞口。"""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime
from math import fsum, isclose

from . import DAY, HOUR, LOCAL, MINUTE

WINDOWS = (0, 30, 7)
Series = dict[int, float]


def next_sample(t, minutes):
    """First scheduled minute strictly after the previous sample."""
    minute = (t // MINUTE) % 60
    delay = min((m - minute) % 60 or 60 for m in minutes)
    return t + delay * MINUTE


def change(values: Series, start: int, end: int):
    if start >= end or values.get(start, 0) <= 0 or end not in values:
        return None
    return (values[end] / values[start] - 1) * 100


def percent(value):
    if value is None:
        return "—"
    return "0.00%" if abs(value) < 0.005 else f"{value:+.2f}%"


def risk_metrics(positions, equity):
    """Combine same-direction positions before measuring the largest underlying."""
    if equity <= 0:
        return {}
    sides = {"long": defaultdict(float), "short": defaultdict(float)}
    for wallet in positions.values():
        for key, notional in wallet.items():
            side, asset = key.split(":", 1)
            sides[side][asset] += notional
    out = {}
    for name, assets in sides.items():
        out[name] = fsum(assets.values()) * 100 / equity
        out[name + "_count"] = len(assets)
        out[name + "_max"] = max(assets.values(), default=0) * 100 / equity
    out["net"] = out["long"] - out["short"]
    return out


def unit_curve(
    values: Series,
    flows: Series,
    *,
    account_flows=None,
    changes: Series | None = None,
    payouts: Series | None = None,
):
    """Price ongoing transfers at prior NAV and settle internal exits at proceeds."""
    times = sorted(values)
    first = next((t for t in times if values[t] > 0), None)
    if first is None:
        return {}, False
    adjustments = changes or {}
    initial = account_flows and first > times[0] and first not in adjustments
    funding = flows.get(first, 0) if initial else 0
    units = funding if funding > 0 else values[first]
    nav = values[first] / units
    series = {first: nav}
    for t in times[1:]:
        if t not in flows and t not in adjustments:
            break
        if t <= first:
            continue
        if nav == 0 and (account_flows or changes is not None or values[t] == flows[t] == 0):
            # New capital cannot reverse a total loss in the account's linked return.
            series[t] = 0.0
            continue
        if nav <= 0:
            break
        if t in adjustments:
            nav *= adjustments[t]
            series[t] = nav
            units = values[t] / nav if nav > 0 else 0
            continue
        if values[t] == 0:
            proceeds = -flows[t]
            if isclose(proceeds, units * nav, rel_tol=1e-12):
                units = 0
                continue
            if (
                units > 0
                and proceeds > 0
                and account_flows
                and (
                    isclose(payouts[t], proceeds, rel_tol=1e-12)
                    if payouts is not None and t in payouts
                    else any(other.get(t) == proceeds for other in account_flows.values())
                )
            ):
                nav = proceeds / units
                series[t] = nav
                units = 0
                continue
        # A withdrawal funded by same-period gains must settle after those gains.
        if units > 0 and -flows[t] >= units * nav:
            nav = (values[t] - flows[t]) / units
            series[t] = nav
            units = values[t] / nav if nav > 0 else 0
            continue
        units += flows[t] / nav
        if units <= 0:
            break
        nav = values[t] / units
        series[t] = nav
    else:
        return series, True
    # If unit accounting breaks, use raw equity throughout the window.
    return {t: values[t] / values[first] for t in times if t >= first}, False


def drawdown(nav: Series):
    peak = 0
    curve = {}
    for t in sorted(nav):
        peak = max(peak, nav[t])
        if peak > 0:
            curve[t] = 100 * (nav[t] / peak - 1)
    return curve


@dataclass
class Report:
    end: int
    days: int
    accounts: dict[str, Series]
    prices: dict[str, Series]
    markets: dict[str, str]
    warnings: dict[str, str]
    portfolio: str = "Total"
    minutes: tuple[int, ...] = (0,)
    risk: dict[int, dict[str, float]] = field(default_factory=dict)
    flows: Series = field(default_factory=dict)
    leverage_limit: float = 1.0
    account_flows: dict[str, Series] = field(default_factory=dict)
    changed: bool = False
    gap_ms: int = 0
    partial: bool = False
    bar_ms: int = HOUR
    legacy_end: int = 0
    breaks: dict[int, int] | None = None
    pending: int = 0
    transitions: dict[int, int] = field(default_factory=dict)
    internal: dict[int, dict[str, float]] = field(default_factory=dict)
    changes: Series = field(init=False, default_factory=dict)

    def __post_init__(self):
        # Retire at the last in-scope balance. Admit at the first in-scope balance.
        if not self.transitions:
            return
        self.flows = self.flows.copy()
        for t, prior in self.transitions.items():
            old = {k: s[prior] for k, s in self.accounts.items() if prior in s}
            new = {k: s[t] for k, s in self.accounts.items() if t in s}
            kept = old.keys() & new.keys()
            if any(t not in self.account_flows.get(k, {}) for k in kept):
                self.flows.pop(t, None)
                continue
            cash = fsum(self.account_flows[k][t] for k in kept)
            opening = fsum(old[k] for k in kept)
            closing = fsum(new[k] for k in kept)
            joining = new.keys() - kept
            # Only the continuing accounts earn this return. Add capital at closing NAV.
            transferred = (
                isclose(fsum(self.internal[t].get(k, 0) for k in joining), -cash, rel_tol=1e-12)
                if t in self.internal
                else any(self.account_flows.get(k, {}).get(t) == -cash for k in joining)
            )
            redemption = closing == 0 and cash < 0 and (
                isclose(-cash, opening, rel_tol=1e-12) or transferred
            )
            if opening > 0 and (redemption or opening + cash <= 0):
                self.changes[t] = (closing - cash) / opening
            else:
                self.changes[t] = closing / (opening + cash) if opening + cash > 0 else 1.0
            joined = fsum(new[k] for k in joining)
            retired = fsum(old[k] for k in old.keys() - kept)
            self.flows[t] = fsum((cash, joined, -retired))

    @property
    def name(self):
        return f"{self.days}D" if self.days else "ALL"

    @property
    def start(self):
        return min(min(series) for series in self.accounts.values())

    @property
    def close(self):
        return self.end // self.bar_ms * self.bar_ms

    @property
    def market_start(self):
        interval = HOUR if self.plot_start < self.legacy_end else self.bar_ms
        return self.plot_start // interval * interval

    @property
    def plot_start(self):
        if self.start < self.end:
            return self.start
        return self.end - (self.days or 1) * DAY

    @property
    def flow_boundary(self):
        # A missing transfer can turn a deposit into apparent profit.
        missing = set().union(*self.accounts.values()) - self.flows.keys()
        for name, values in self.accounts.items():
            for t in values.keys() - self.account_flows.get(name, {}).keys():
                if t not in self.transitions or self.transitions[t] in values:
                    missing.add(t)
        return max(missing, default=self.start)

    def window(self, days):
        start = max(self.start, self.end - days * DAY) if days else self.start
        cutoff = max(start, self.flow_boundary)
        accounts = {
            k: series
            for k, s in self.accounts.items()
            if (series := {t: v for t, v in s.items() if cutoff <= t <= self.end})
        }
        first = min(min(s) for s in accounts.values())
        view = replace(
            self,
            days=days,
            partial=self.partial or cutoff > start,
            accounts=accounts,
            transitions={t: p for t, p in self.transitions.items() if p >= first},
            risk={t: row for t, row in self.risk.items() if first <= t <= self.end},
            flows={t: v for t, v in self.flows.items() if first < t <= self.end},
            account_flows={
                name: {t: v for t, v in series.items() if first < t <= self.end}
                for name, series in self.account_flows.items()
            },
        )
        beginning = view.market_start
        view.prices = {
            k: {t: v for t, v in s.items() if beginning <= t <= self.close}
            for k, s in self.prices.items()
        }
        return view

    def account_nav(self, alias: str) -> tuple[Series, bool]:
        """Internal transfers change account units even when the portfolio flow is zero."""
        values = self.accounts[alias]
        flows = self.account_flows.get(alias, {})
        # Relink a returning account without counting its time outside the portfolio.
        reentry = {t: 1.0 for t, p in self.transitions.items() if p not in values and t in values}
        payouts = {t: -net.get(alias, 0) for t, net in self.internal.items() if values.get(t) == 0}
        return unit_curve(
            values, flows, account_flows=self.account_flows, changes=reentry, payouts=payouts
        )

    @property
    def total(self) -> Series:
        series = self.accounts.values()
        if not self.transitions:
            stamps = set.intersection(*(set(s) for s in series))
            return {t: fsum(s[t] for s in series) for t in sorted(stamps)}
        times = sorted(set().union(*series))
        return {t: fsum(s[t] for s in series if t in s) for t in times}

    def summary(self):
        total = self.total
        end = datetime.fromtimestamp(self.end / 1000, LOCAL)
        rows = [f"组合权益  ·  {end:%Y-%m-%d %H:%M}  UTC+8", f"合计  {total[self.end]:,.2f} USDT"]
        rows.append(
            "权益变化  "
            + "   ".join(
                f"{label} {percent(change(total, self.end - delta, self.end))}"
                for label, delta in (("1H", HOUR), ("24H", DAY), ("7D", 7 * DAY), ("30D", 30 * DAY))
            )
        )
        latest = self.risk.get(self.end)
        if latest:
            rows.append(
                f"多头 {latest['long']:.2f}%   空头 {latest['short']:.2f}%   净敞口 {latest['net']:+.2f}%"
            )
        else:
            rows.append("本期敞口留空。")
        details = [
            f"{key}  {s[self.end]:,.2f} USDT" for key, s in self.accounts.items() if self.end in s
        ]
        if len("\n".join(details).encode()) <= 1200:
            rows.extend(details)
        else:
            rows.append(f"{len(details)} 个账户，明细见图。")
        if self.changed:
            rows.append("账户组已变更，按在组期间核算。")
        elif len(total) == 1:
            rows.append("首笔采样。")
        elif self.gap_ms and (
            self.end in self.breaks
            if self.breaks is not None
            else next_sample(self.end - self.gap_ms, self.minutes) < self.end
        ):
            rows.append(f"距上次采样 {self.gap_ms // MINUTE} 分钟。缺测处断线。")
        if self.pending:
            when = datetime.fromtimestamp(self.pending / 1000, LOCAL)
            rows.append(f"{when:%m-%d %H:%M} 权益待核，未计入曲线。")
        boundary = self.flow_boundary
        if boundary > self.start:
            since = datetime.fromtimestamp(boundary / 1000, LOCAL)
            rows.append(f"充提或划转待核，净值暂从 {since:%m-%d %H:%M} 起算。")
        rows.append("权益变化含出入金。净值仅调整已识别的资金流。")
        if self.warnings:
            rows.append("行情缺失  " + "、".join(self.warnings)[:76])
        return "\n".join(rows)
