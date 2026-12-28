"""Exposure by underlying and side · 同标的同向合并，反向分列。"""

from collections import defaultdict
from decimal import Decimal
from math import isfinite

from .accounts import DATA_ERRORS, Sample, parse_amount

CASH = {"USD", "USDT", "USDC", "BUSD", "FDUSD", "TUSD", "DAI", "USDP", "USD1", "USDE"}
# The mark price already includes the multiplier. Only the grouping key changes.
UNDERLYING = {
    f"1000{asset}": asset
    for asset in ("BONK", "BTTC", "FLOKI", "LUNC", "PEPE", "RATS", "SATS", "SHIB", "XEC")
}


def _balances(rows, margin=False):
    if not isinstance(rows, list):
        raise RuntimeError("资产明细不完整")
    seen = set()
    for row in rows:
        asset = row["asset"]
        if not asset or asset in seen:
            raise RuntimeError("资产标识缺失或重复")
        seen.add(asset)
        if asset in CASH:
            continue
        if margin and "netAsset" in row:
            quantity = parse_amount(row["netAsset"])
        else:
            quantity = parse_amount(row["free"]) + parse_amount(row["locked"])
            if margin:
                quantity -= parse_amount(row["borrowed"]) + parse_amount(row["interest"])
            else:
                quantity += parse_amount(row.get("freeze", 0)) + parse_amount(row.get("withdrawing", 0))
        if quantity:
            yield asset, quantity


def _linear(client, symbol, row):
    pair = symbol.partition("_")[0]
    for quote in ("USDT", "USDC", "FDUSD", "BUSD", "USD1"):
        if pair.endswith(quote):
            return pair.removesuffix(quote), parse_amount(row["markPrice"]) * client.price(quote)
    raise RuntimeError("U 本位合约的报价币种未知")


def _inverse(client, symbol):
    specs = client.get("/dapi/v1/exchangeInfo", base="dapi")["symbols"]
    for item in specs:
        if item["symbol"] == symbol and item["quoteAsset"] == "USD":
            # COIN-M reports contracts, each with a fixed USD face value.
            return item["baseAsset"], parse_amount(item["contractSize"])
    raise RuntimeError("币本位合约面值未知")


def _risks(client, email, kind):
    if email is not None:
        payload = client.get(
            "/sapi/v2/sub-account/futures/positionRisk",
            {"email": email, "futuresType": kind},
            signed=True,
        )
        prefix = "future" if kind == 1 else "delivery"
        return payload.get(prefix + "PositionRiskVos", payload.get(prefix + "PositionRiskVOS"))
    if client.unified:
        market = "um" if kind == 1 else "cm"
        return client.get(f"/papi/v1/{market}/positionRisk", base="papi", signed=True)
    base, path = ("fapi", "/fapi/v3/positionRisk") if kind == 1 else ("dapi", "/dapi/v1/positionRisk")
    return client.get(path, base=base, signed=True)


def _contracts(client, email):
    for kind in (1, 2):
        rows = _risks(client, email, kind)
        if not isinstance(rows, list):
            raise RuntimeError("合约仓位数据缺失")
        seen = set()
        for row in rows:
            quantity = parse_amount(row.get("positionAmount", row.get("positionAmt")))
            if not quantity:
                continue
            symbol = row["symbol"]
            side = row.get("positionSide", "BOTH")
            if side in ("LONG", "SHORT"):
                quantity = abs(quantity) if side == "LONG" else -abs(quantity)
            elif side != "BOTH":
                raise RuntimeError("合约持仓方向未知")
            key = symbol, quantity > 0
            if key in seen:
                raise RuntimeError("合约仓位重复")
            seen.add(key)
            asset, unit = _linear(client, symbol, row) if kind == 1 else _inverse(client, symbol)
            if not asset or unit <= 0:
                raise RuntimeError("合约估值无效")
            yield asset, quantity * unit


def _positions(client, email, margin, futures):
    for asset, quantity in _balances(client.balances(email)):
        yield asset, quantity * client.price(asset)
    unified = email is None and client.unified
    if unified:
        for row in client.get("/papi/v1/balance", base="papi", signed=True):
            asset = row["asset"]
            quantity = (
                parse_amount(row["crossMarginAsset"])
                - parse_amount(row["crossMarginBorrowed"])
                - parse_amount(row["crossMarginInterest"])
            )
            if quantity and asset not in CASH:
                yield asset, quantity * client.price(asset)
    elif margin:
        wallet = client.margin(email)
        rows = wallet.get("marginUserAssetVoList", wallet.get("userAssets"))
        for asset, quantity in _balances(rows, margin=True):
            yield asset, quantity * client.price(asset)
    if futures or unified:
        yield from _contracts(client, email)


def fetch_exposure(client, accounts: dict[str, str]) -> dict[str, dict[str, float]]:
    """Return positive USDT notionals. Only a confirmed flat account maps to {}."""
    sample = client if isinstance(client, Sample) else Sample(client)
    positions = {}
    try:
        for alias, email, margin, futures in sample.wallets(accounts):
            values = defaultdict(Decimal)
            for asset, amount in _positions(sample, email, margin, futures):
                side = "long" if amount > 0 else "short"
                asset = UNDERLYING.get(asset, asset)
                values[f"{side}:{asset}"] += abs(amount)
            positions[alias] = {key: float(value) for key, value in values.items()}
            if any(not isfinite(v) or v <= 0 for v in positions[alias].values()):
                raise RuntimeError("持仓名义价值无效")
    except DATA_ERRORS:
        raise RuntimeError("持仓明细缺失或格式无效") from None
    return positions
