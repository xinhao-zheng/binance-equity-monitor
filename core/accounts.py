"""Sub-account valuation in USDT · 子账户权益估值。"""

from decimal import Decimal, DecimalException
from functools import cached_property
from hashlib import sha256
from math import isfinite

DATA_ERRORS = (KeyError, TypeError, ValueError, AttributeError, DecimalException, OverflowError)


class Sample:
    """Cache successful reads for one observation."""

    def __init__(self, client):
        self.client = client
        self._reads = {}

    def get(self, path, params=None, *, signed=False, base="spot"):
        key = (base, path, signed, tuple(sorted((params or {}).items())))
        if key not in self._reads:
            self._reads[key] = self.client.get(path, params, signed=signed, base=base)
        return self._reads[key]

    @cached_property
    def status(self):
        return _status(self)

    def wallets(self, accounts):
        status = self.status
        for alias, email in selected_accounts(self, accounts).items():
            if email not in status:
                raise RuntimeError("所选子账户缺少钱包状态")
            margin = status[email]["isMarginEnabled"]
            futures = status[email]["isFutureEnabled"]
            if not isinstance(margin, bool) or not isinstance(futures, bool):
                raise RuntimeError("子账户钱包状态无效")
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
        wallet = self.get("/sapi/v1/sub-account/margin/account", {"email": email}, signed=True)
        if _email(wallet) != email:
            raise RuntimeError("杠杆账户标识不一致")
        return wallet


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


def _futures(sample, email):
    total = Decimal(0)
    for kind, key in ((1, "futureAccountResp"), (2, "deliveryAccountResp")):
        data = sample.get(
            "/sapi/v2/sub-account/futures/account",
            {"email": email, "futuresType": kind},
            signed=True,
        )[key]
        if _email(data) != email or not isinstance(data["assets"], list):
            raise RuntimeError("合约账户返回不完整")
        seen = set()
        funded = False
        for row in data["assets"]:
            asset = row["asset"]
            if not asset or asset in seen:
                raise RuntimeError("合约保证金币种缺失或重复")
            seen.add(asset)
            # Margin balance already includes unrealized P&L.
            balance = parse_amount(row["marginBalance"])
            if balance:
                funded = True
                total += balance * sample.price(asset)
        if not funded:
            reported = (
                data["totalMarginBalance"] if kind == 1 else data.get("totalMarginBalanceOfBTC", 0)
            )
            if parse_amount(reported):
                raise RuntimeError("合约保证金缺少分币种明细")
    return total


def _status(client):
    status = {}
    for row in client.get("/sapi/v1/sub-account/status", signed=True):
        email = _email(row)
        if email in status:
            raise RuntimeError("子账户列表重复")
        status[email] = row
    if not status:
        raise RuntimeError("未发现子账户，请确认母账户只读权限")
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
    if any(not name.strip() or "@" in name for name in roster):
        raise RuntimeError("请使用非邮箱别名")
    if len(set(roster.values())) != len(roster):
        raise RuntimeError("子账户邮箱重复")
    return roster


def _collect(sample, accounts):
    equities = {}
    spot = _spot(sample)
    if not accounts and spot.keys() != sample.status.keys():
        raise RuntimeError("子账户列表与现货汇总不一致")
    for alias, email, margin, futures in sample.wallets(accounts):
        if email not in spot:
            raise RuntimeError("所选子账户缺少现货汇总")
        btc = spot[email]
        if margin:
            btc += parse_amount(sample.margin(email)["totalNetAssetOfBtc"])
        value = btc * sample.price("BTC")
        if futures:
            value += _futures(sample, email)
        equities[alias] = float(value)
        if not isfinite(equities[alias]):
            raise RuntimeError("子账户权益超出有效范围")
    return equities


def fetch_equities(client, accounts: dict[str, str]) -> dict[str, float]:
    """Exclude master funds. A missing wallet invalidates the whole observation."""
    try:
        return _collect(client if isinstance(client, Sample) else Sample(client), accounts)
    except DATA_ERRORS:
        raise RuntimeError("账户数据缺失或格式无效，本次不记录") from None
