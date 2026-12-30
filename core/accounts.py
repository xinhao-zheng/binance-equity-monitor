"""Account equity in USDT · 母子账户权益估值。"""

from decimal import Decimal, DecimalException
from functools import cached_property
from hashlib import sha256
from math import fsum, isclose, isfinite

from . import MASTER

DATA_ERRORS = (KeyError, TypeError, ValueError, AttributeError, DecimalException, OverflowError)


class Sample:
    """Cache successful reads for one observation."""

    def __init__(self, client, portfolio=()):
        self.client = client
        self.portfolio = portfolio
        self._reads = {}
        self.wallet_values: dict[str, dict[str, float]] = {}
        self.inconsistent: bool = False
        self.verified = set()
        self.missing = set()

    def get(self, path, params=None, *, signed=False, base="spot"):
        key = (base, path, signed, tuple(sorted((params or {}).items())))
        if key not in self._reads:
            self._reads[key] = self.client.get(path, params, signed=signed, base=base)
        return self._reads[key]

    @cached_property
    def status(self):
        return _status(self)

    @cached_property
    def master(self):
        return self.get("/sapi/v1/account/info", signed=True)

    @property
    def unified(self):
        enabled = self.master.get("isPortfolioMarginRetailEnabled")
        if not isinstance(enabled, bool):
            raise RuntimeError("母账户保证金模式无效")
        return enabled

    def mode_changed(self, old):
        previous = old.get(MASTER)
        current = self.wallet_values.get(MASTER)
        if previous is None or current is None:
            return False
        return ("portfolio" in previous) != ("portfolio" in current)

    def roster(self, accounts):
        available = {MASTER: None, **selected_accounts(self, accounts)}
        if not self.portfolio:
            return available
        if set(self.portfolio) - available.keys():
            raise RuntimeError("portfolio_accounts 包含未知账户")
        return {name: available[name] for name in self.portfolio}

    def wallets(self, accounts):
        status = self.status
        for alias, email in self.roster(accounts).items():
            info = self.master if email is None else status[email]
            margin = info["isMarginEnabled"]
            futures = info["isFutureEnabled"]
            if not isinstance(margin, bool) or not isinstance(futures, bool):
                raise RuntimeError("账户钱包状态无效")
            yield alias, email, margin, futures

    def price(self, asset):
        if asset == "USDT":
            return Decimal(1)
        symbol = asset + "USDT"
        quote = self.get("/api/v3/ticker/price", {"symbol": symbol})
        rate = parse_amount(quote["price"])
        if quote["symbol"] != symbol or rate <= 0:
            raise RuntimeError("资产折算价格无效")
        return rate

    def margin(self, email):
        if email is None:
            return self.get("/sapi/v1/margin/account", signed=True)
        wallet = self.get("/sapi/v1/sub-account/margin/account", {"email": email}, signed=True)
        if _email(wallet) != email:
            raise RuntimeError("杠杆账户标识不一致")
        return wallet

    def balances(self, email):
        if email is None:
            return self.get("/api/v3/account", {"omitZeroBalances": "true"}, signed=True)["balances"]
        return self.get("/sapi/v4/sub-account/assets", {"email": email}, signed=True)["balances"]

    def verify_spot(self, accounts):
        """Use the separate balance breakdown only during a review."""
        if not self.wallet_values:
            return
        for alias, email, _, _ in self.wallets(accounts):
            try:
                total = Decimal(0)
                for row in self.balances(email):
                    units = sum(
                        parse_amount(row.get(k, 0)) for k in ("free", "locked", "freeze", "withdrawing")
                    )
                    if units:
                        total += units * self.price(row["asset"])
                if _summary_differs(total, self.wallet_values[alias]["spot"], Decimal(1)):
                    self.inconsistent = True
                else:
                    self.verified.add((alias, "spot"))
            except (RuntimeError, *DATA_ERRORS):
                # An unavailable cross-check is not evidence of a zero balance.
                continue

    def corroborated(self, old):
        return bool(self.wallet_values) and all(
            (alias, name) in self.verified
            for alias, values in self.wallet_values.items()
            for name, value in values.items()
            if not isclose(old.get(alias, {}).get(name, 0), value, rel_tol=0.01)
        )


def needs_review(before, wallets, balances, sample, transfers):
    if before is None or sample.inconsistent or (before and before.keys() != balances.keys()):
        return True
    if not before:
        return False
    if sample.mode_changed(wallets):
        return True
    for alias, parts in wallets.items():
        current = sample.wallet_values.get(alias, {})
        if any(value and not current.get(name) for name, value in parts.items()):
            return True

    def moved(previous, current, net):
        base = previous + net
        return base > 0 and abs(current - base) >= 0.30 * base

    flows = transfers or {}
    return moved(fsum(before.values()), fsum(balances.values()), fsum(flows.values())) or any(
        moved(value, balances[name], flows.get(name, 0)) for name, value in before.items()
    )


def _email(row):
    email = row["email"].strip().lower()
    if "@" not in email:
        raise RuntimeError("子账户标识缺失")
    return email


def parse_amount(value) -> Decimal:
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise RuntimeError("账户金额或价格无效")
    return amount


def _spot(client):
    balances = {}
    page = 1
    count = None
    while True:
        data = client.get("/sapi/v1/sub-account/spotSummary", {"page": page, "size": 20}, signed=True)
        rows = data["spotSubUserAssetBtcVoList"]
        total = int(data["totalCount"])
        if count is not None and count != total:
            raise RuntimeError("采样期间子账户数量改变")
        count = total
        for row in rows:
            email = _email(row)
            if email in balances:
                raise RuntimeError("现货汇总包含重复子账户")
            balances[email] = parse_amount(row["totalAsset"])
        if len(balances) == total:
            return balances
        if not rows or len(balances) > total:
            raise RuntimeError("现货汇总分页不完整")
        page += 1


def _summary_differs(total, summary, rate):
    try:
        reported = parse_amount(summary) * rate
    except (DecimalException, RuntimeError):
        return True
    tolerance = max(1, max(abs(total), abs(reported)) * Decimal("0.05"))
    return abs(total - reported) > tolerance


def _futures(sample, email, alias):
    values = {}
    for kind, key, name, unit, field in (
        (1, "futureAccountResp", "usdm", "USDT", "totalMarginBalance"),
        (2, "deliveryAccountResp", "coinm", "BTC", "totalMarginBalanceOfBTC"),
    ):
        if email is None:
            base, path = ("fapi", "/fapi/v3/account") if kind == 1 else ("dapi", "/dapi/v1/account")
            data = sample.get(path, base=base, signed=True)
        else:
            data = sample.get(
                "/sapi/v2/sub-account/futures/account",
                {"email": email, "futuresType": kind},
                signed=True,
            )[key]
        if not isinstance(data["assets"], list) or (email is not None and _email(data) != email):
            raise RuntimeError("合约账户返回不完整")
        seen = set()
        funded = set()
        total = Decimal(0)
        for row in data["assets"]:
            asset = row["asset"]
            if not asset or asset in seen:
                raise RuntimeError("合约保证金币种缺失或重复")
            seen.add(asset)
            # Margin balance already includes unrealized P&L.
            balance = parse_amount(row["marginBalance"])
            if balance:
                funded.add(asset)
                total += balance * sample.price(asset)
        if not funded:
            reported = data[field] if kind == 1 else data.get(field, 0)
            if parse_amount(reported):
                raise RuntimeError("合约保证金缺少分币种明细")
            if field in data:
                sample.verified.add((alias, name))
            elif not data["assets"]:
                sample.missing.add((alias, name))
        elif funded == {unit} and field in data:
            # Mixed collateral can have a different reporting basis.
            if _summary_differs(total, data[field], sample.price(unit)):
                sample.inconsistent = True
            else:
                sample.verified.add((alias, name))
        values[name] = total
    return values


def _status(client):
    status = {}
    rows = client.get("/sapi/v1/sub-account/status", signed=True)
    if not isinstance(rows, list):
        raise RuntimeError("子账户列表不完整")
    for row in rows:
        email = _email(row)
        if email in status:
            raise RuntimeError("子账户列表重复")
        status[email] = row
    return status


def selected_accounts(client, accounts: dict[str, str]) -> dict[str, str]:
    if not accounts:
        status = client.status if isinstance(client, Sample) else _status(client)
        accounts = {f"Sub {sha256(email.encode()).hexdigest()[:8]}": email for email in sorted(status)}
        if len(accounts) != len(status):
            raise RuntimeError("自动别名重复，请配置子账户")
        return accounts

    roster = {alias: email.strip().lower() for alias, email in accounts.items()}
    if any("@" not in email for email in roster.values()):
        raise RuntimeError("子账户邮箱无效")
    if any(not name.strip() or "@" in name or name.casefold() == MASTER.casefold() for name in roster):
        raise RuntimeError("请使用非邮箱别名")
    if len(set(roster.values())) != len(roster):
        raise RuntimeError("子账户邮箱重复")
    return roster


def _collect(sample, accounts):
    equities = {}
    wallet_values = {}
    sample.wallet_values = {}
    sample.inconsistent = False
    sample.verified.clear()
    sample.missing.clear()
    spot = _spot(sample)
    # Master flows depend on all sub-accounts, even when reporting a subset.
    if spot.keys() != sample.status.keys():
        raise RuntimeError("子账户列表与现货汇总不一致")
    for alias, email, margin, futures in sample.wallets(accounts):
        if email is None:
            rows = sample.get("/sapi/v1/asset/wallet/balance", {"quoteAsset": "USDT"}, signed=True)
            (balance,) = [parse_amount(row["balance"]) for row in rows if row["walletName"] == "Spot"]
        else:
            balance = spot[email] * sample.price("BTC")
        values = {"spot": balance}
        if email is None and sample.unified:
            # Portfolio Margin reports combined cross-margin and derivatives equity in USD.
            values["portfolio"] = parse_amount(
                sample.get("/papi/v1/account", base="papi", signed=True)["actualEquity"]
            )
        else:
            if margin:
                net = sample.margin(email)["totalNetAssetOfBtc"]
                values["margin"] = parse_amount(net) * sample.price("BTC")
            if futures:
                values.update(_futures(sample, email, alias))
        equities[alias] = float(sum(values.values()))
        wallet_values[alias] = {name: float(value) for name, value in values.items()}
        if not isfinite(equities[alias]) or not all(map(isfinite, wallet_values[alias].values())):
            raise RuntimeError("账户权益超出有效范围")
    sample.wallet_values = wallet_values
    return equities


def fetch_equities(client, accounts: dict[str, str]) -> dict[str, float]:
    """A missing account or wallet invalidates the whole observation."""
    try:
        return _collect(client if isinstance(client, Sample) else Sample(client), accounts)
    except DATA_ERRORS:
        raise RuntimeError("账户数据缺失或格式无效，本次不记录") from None
