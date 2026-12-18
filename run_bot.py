"""Watchdog: chạy bot.py và tự khởi động lại sau 5 giây nếu bot thoát vì lỗi."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LOG_PATH = BASE_DIR / "bot.log"


def main() -> None:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    while True:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with LOG_PATH.open("a", encoding="utf-8") as log:
            log.write(f"{stamp} [watchdog] starting bot.py\n")
            log.flush()
            proc = subprocess.Popen(
                [sys.executable, str(BASE_DIR / "bot.py")],
                cwd=str(BASE_DIR),
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
            )
            code = proc.wait()
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            log.write(f"{stamp} [watchdog] bot exited code {code}; restart in 5s\n")
            log.flush()
        time.sleep(5)


if __name__ == "__main__":
    main()
