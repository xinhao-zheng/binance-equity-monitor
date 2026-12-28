"""Portfolio reports · 母子账户权益报告。"""

from datetime import timedelta, timezone

LOCAL = timezone(timedelta(hours=8))
MASTER = "Master"

# All snapshot and market timestamps use milliseconds.
MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
