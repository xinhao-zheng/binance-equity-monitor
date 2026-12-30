"""Configuration and wall-clock slots · 配置与调度。"""

import os
import re
import tomllib
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import LOCAL, MASTER
from .markets import validate_markets

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"


@dataclass(frozen=True)
class Settings:
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    send_text: bool
    accounts: dict[str, str]
    markets: dict[str, str]
    leverage_limit: float = 1.0
    send_minutes: tuple[int, ...] = ()
    portfolio_accounts: tuple[str, ...] = ()

    def should_send(self, slot: datetime) -> bool:
        return (not self.hours or slot.hour in self.hours) and (
            not self.send_minutes or slot.minute in self.send_minutes
        )


def _schedule(config):
    legacy = "enabled_hour_offsets" in config
    if legacy:
        offsets = config["enabled_hour_offsets"]
        if (
            "sample_minutes" in config
            or not isinstance(offsets, list)
            or not offsets
            or any(not re.fullmatch(r"(?:[0-9]|[1-5][0-9])m", str(v)) for v in offsets)
        ):
            raise ValueError("旧版 enabled_hour_offsets 须为 0m 到 59m，不能与 sample_minutes 并用")
        minutes = tuple(sorted({int(m[:-1]) for m in offsets}))
    else:
        step = config.get("sample_minutes", 5)
        if type(step) is not int or step <= 0 or 60 % step:
            raise ValueError("sample_minutes 须为能整除 60 的正整数")
        minutes = tuple(range(0, 60, step))
    sends = config.get("send_minutes", [] if legacy else [10])
    if not isinstance(sends, list) or any(type(m) is not int or m not in minutes for m in sends):
        raise ValueError("send_minutes 须为采样分钟列表，留空每次采样均报送")
    return minutes, tuple(sorted(set(sends)))


def load(root=ROOT):
    path = root / "config.toml"
    try:
        config = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        hours = config["send_hours"]
        send_text = config["send_text"]
        leverage_limit = config.get("leverage_limit", 1.0)
        portfolio = config.get("portfolio_accounts", [])
        accounts, markets = config["accounts"], config["markets"]
        secrets = config.get("credentials", {})
    except (OSError, KeyError, ValueError):
        raise ValueError("无法读取 config.toml，请检查文件、字段和格式") from None
    minutes, sends = _schedule(config)
    if not isinstance(hours, list) or any(type(h) is not int or not 0 <= h <= 23 for h in hours):
        raise ValueError("send_hours 需填写 0 到 23 的整点")
    if type(send_text) is not bool:
        raise ValueError("send_text 为布尔值")
    if type(leverage_limit) not in (int, float) or not 0 < leverage_limit < float("inf"):
        raise ValueError("leverage_limit 须为正数")
    if not all(isinstance(t, dict) for t in (accounts, markets, secrets)) or not markets:
        raise ValueError("请核对账户、行情及凭据配置")
    if any(name.strip().casefold() == MASTER.casefold() for name in (*accounts, *markets)):
        raise ValueError("Master 为母账户保留名称")
    if not isinstance(portfolio, list) or not all(isinstance(name, str) for name in portfolio):
        raise ValueError("portfolio_accounts 须为账户别名列表")
    if len(set(portfolio)) != len(portfolio):
        raise ValueError("组合账户重复")
    if accounts and set(portfolio) - {MASTER, *accounts}:
        raise ValueError("请核对 portfolio_accounts 与 accounts 的别名")
    for label in [*accounts, *markets, *portfolio]:
        if not label.strip() or not label.isprintable() or "@" in label or len(label) > 16:
            raise ValueError("请使用 1 至 16 字的非邮箱别名")
    if not all(isinstance(v, str) and "@" in v for v in accounts.values()):
        raise ValueError("子账户需填写完整邮箱")
    accounts = {name: email.strip().lower() for name, email in accounts.items()}
    if len(set(accounts.values())) != len(accounts):
        raise ValueError("子账户邮箱重复")
    validate_markets(markets)
    if not all(isinstance(v, str) for v in secrets.values()):
        raise ValueError("凭据必须是字符串")
    if os.name == "posix" and any(secrets.values()) and path.stat().st_mode & 0o077:
        raise ValueError("请限制配置文件权限，执行 chmod 600 config.toml")
    settings = Settings(
        minutes, tuple(hours), send_text, accounts, markets, leverage_limit, sends, tuple(portfolio)
    )
    if "BINANCE_API_KEY" in os.environ or "BINANCE_API_SECRET" in os.environ:
        key, secret = os.getenv("BINANCE_API_KEY", ""), os.getenv("BINANCE_API_SECRET", "")
    else:
        key, secret = secrets.get("api_key", ""), secrets.get("api_secret", "")
    if not key.strip() or not secret.strip():
        raise ValueError("请在 config.toml 或环境变量中成对设置币安只读密钥")
    webhook = os.getenv("WECOM_WEBHOOK", secrets.get("wecom_webhook", "")).strip()
    return settings, key.strip(), secret.strip(), webhook


def next_slot(now: datetime, minutes: tuple[int, ...]) -> datetime:
    """Include the current minute if scheduled. Never replay a missed slot."""
    minute = now.astimezone(LOCAL).replace(second=0, microsecond=0)
    delta = min((m - minute.minute) % 60 for m in minutes)
    return minute + timedelta(minutes=delta)
