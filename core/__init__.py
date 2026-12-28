"""Hourly portfolio reports · 子账户权益小时报。"""

from datetime import timedelta, timezone

LOCAL = timezone(timedelta(hours=8))

# All snapshot and market timestamps use milliseconds.
MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
