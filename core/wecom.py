"""WeCom messages and receipts · 企业微信群消息与回执。"""

import base64
import hashlib
import json
import re
from contextlib import closing
from http.client import HTTPException, HTTPSConnection

HOST = "qyapi.weixin.qq.com"
ORIGIN = f"https://{HOST}"
PREFIX = ORIGIN + "/cgi-bin/webhook/send?key="


class RetryableError(RuntimeError):
    """No POST was attempted, or WeCom requested backoff."""


class RejectedError(RuntimeError):
    """The service explicitly refused this message."""


def validate_webhook(webhook: str) -> None:
    if not isinstance(webhook, str) or not re.fullmatch(re.escape(PREFIX) + r"[A-Za-z0-9_-]+", webhook):
        raise ValueError("请填写完整的企业微信群机器人 Webhook 地址")


def _send(webhook: str, kind: str, payload: dict) -> None:
    validate_webhook(webhook)
    body = json.dumps({"msgtype": kind, kind: payload}, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json; charset=utf-8"}
    connected = False
    try:
        with closing(HTTPSConnection(HOST, timeout=10)) as conn:
            # Once connected, a lost response cannot prove that delivery failed.
            conn.connect()
            connected = True
            conn.request("POST", webhook.removeprefix(ORIGIN), body, headers)
            with conn.getresponse() as response:
                if response.status == 429:
                    raise RetryableError("企业微信 HTTP 429")
                if response.status != 200:
                    raise RuntimeError(f"企业微信 HTTP {response.status}")
                result = json.load(response)
    except (HTTPException, OSError, ValueError):
        if not connected:
            raise RetryableError("未能建立企业微信连接") from None
        raise RuntimeError("未收到企业微信的有效回执") from None
    code = result.get("errcode") if isinstance(result, dict) else None
    if type(code) is not int:
        raise RuntimeError("企业微信回执缺少有效的 errcode")
    if code:
        error = RetryableError if code == 45009 else RejectedError
        raise error(f"企业微信拒收消息（errcode {code}）")


def validate_image(png: bytes) -> None:
    if not png or len(png) > 2 * 1024 * 1024:
        raise ValueError("企业微信图片不能为空或超过 2 MiB")


def send_image(webhook: str, png: bytes) -> None:
    validate_image(png)
    _send(
        webhook,
        "image",
        {
            "base64": base64.b64encode(png).decode("ascii"),
            "md5": hashlib.md5(png, usedforsecurity=False).hexdigest(),
        },
    )


def validate_text(text: str) -> None:
    if not text.strip() or len(text.encode()) > 2048:
        raise ValueError("企业微信文本不能为空或超过 2048 字节")


def send_text(webhook: str, text: str) -> None:
    validate_text(text)
    _send(webhook, "text", {"content": text})
