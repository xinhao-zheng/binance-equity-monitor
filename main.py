"""Binance portfolio reports · 币安子账户权益报告。"""

import argparse
import logging
import os
from datetime import datetime

from core import LOCAL
from core.binance import Binance
from core.runner import check, execute, run
from core.settings import DATA, load
from core.wecom import validate_webhook


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "once", "run"))
    mode = parser.parse_args().mode
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)s  %(message)s")

    settings, key, secret, webhook = load()
    client = Binance(key, secret)
    if mode == "run":
        if os.name != "posix":
            return run(client, settings, webhook)
        import fcntl

        DATA.mkdir(parents=True, exist_ok=True)
        with (DATA / ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit("当前数据目录已有运行中的报表进程") from None
            return run(client, settings, webhook)

    slot = datetime.now(LOCAL).replace(second=0, microsecond=0)
    if mode == "check":
        if webhook:
            validate_webhook(webhook)
        print("webhook=" + ("format-ok" if webhook else "missing"))
        return check(client, settings, slot)
    execute(client, settings, slot)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
    except KeyboardInterrupt:
        pass
