"""Binance market data and account reads · 币安行情与只读账户查询。"""

import hashlib
import hmac
import json
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

HOSTS = {
    "spot": "https://api.binance.com",
    "fapi": "https://fapi.binance.com",
    "dapi": "https://dapi.binance.com",
    "papi": "https://papi.binance.com",
}
SIGNED = {
    "spot": {
        "/api/v3/account",
        "/sapi/v1/account/info",
        "/sapi/v1/asset/wallet/balance",
        "/sapi/v1/asset/transfer",
        "/sapi/v1/margin/account",
        "/sapi/v1/capital/deposit/hisrec",
        "/sapi/v1/capital/deposit/subHisrec",
        "/sapi/v1/capital/withdraw/history",
        "/sapi/v1/sub-account/status",
        "/sapi/v1/sub-account/spotSummary",
        "/sapi/v1/sub-account/margin/account",
        "/sapi/v2/sub-account/futures/account",
        "/sapi/v4/sub-account/assets",
        "/sapi/v2/sub-account/futures/positionRisk",
        "/sapi/v1/sub-account/universalTransfer",
        "/sapi/v1/sub-account/sub/transfer/history",
    },
    "fapi": {"/fapi/v3/account", "/fapi/v3/positionRisk"},
    "dapi": {"/dapi/v1/account", "/dapi/v1/positionRisk"},
    "papi": {
        "/papi/v1/account",
        "/papi/v1/balance",
        "/papi/v1/um/positionRisk",
        "/papi/v1/cm/positionRisk",
    },
}


class NoRedirect(HTTPRedirectHandler):
    """Keep signed requests on the original host."""

    def redirect_request(self, *args):
        return None


class BinanceError(RuntimeError):
    def __init__(self, path, code):
        code = code if isinstance(code, int) or code == "network/response" else "response"
        self.code = code
        super().__init__(f"Binance {path} [{code}]")


class Binance:
    def __init__(self, key="", secret=""):
        self._key = key
        self._secret = secret.encode()
        self._offset = None
        self._http = build_opener(NoRedirect())

    def _sync(self):
        before = time.time() * 1000
        stamp = self.get("/api/v3/time")["serverTime"]
        self._offset = stamp - (before + time.time() * 1000) / 2

    def get(self, path, params=None, *, signed=False, base="spot"):
        if signed and (path not in SIGNED.get(base, ()) or not self._key or not self._secret):
            raise RuntimeError("账户查询未配置或不在只读列表内")
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("币安接口路径无效")
        for attempt in range(3):
            query = dict(params or {})
            headers = {}
            if signed:
                if self._offset is None:
                    self._sync()
                query.update(timestamp=int(time.time() * 1000 + self._offset), recvWindow=5000)
                query["signature"] = hmac.new(
                    self._secret, urlencode(query).encode(), hashlib.sha256
                ).hexdigest()
                headers["X-MBX-APIKEY"] = self._key

            url = HOSTS[base] + path + ("?" + urlencode(query) if query else "")
            try:
                with self._http.open(Request(url, headers=headers), timeout=12) as response:
                    payload = json.load(response)
                if isinstance(payload, dict) and str(payload.get("code", "")).startswith("-"):
                    raise BinanceError(path, payload["code"])
                return payload
            except HTTPError as exc:
                try:
                    error = json.load(exc)
                    code = error.get("code", exc.code) if isinstance(error, dict) else exc.code
                except (OSError, ValueError):
                    code = exc.code
                if signed and code == -1021 and not attempt:
                    self._offset = None
                    continue
                if exc.code < 500 or attempt == 2:
                    raise BinanceError(path, code) from None
            except (HTTPException, URLError, OSError, ValueError):
                if attempt == 2:
                    raise BinanceError(path, "network/response") from None
            time.sleep(0.6 * (attempt + 1))
