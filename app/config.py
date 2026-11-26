"""运行期配置。

数据库路径通过环境变量 ``REMINDER_DB_PATH`` 注入，便于测试时使用独立的临时库。
"""
from __future__ import annotations

import os
from pathlib import Path

# 提醒与签到的归因窗口：签到前 7 天（含整 7 天前那一秒）
ATTRIBUTION_WINDOW_SECONDS = 7 * 24 * 60 * 60

# 渠道取值（站内信 / 短信）
CHANNELS = ("in_app", "sms")

DB_PATH = Path(os.environ.get("REMINDER_DB_PATH", "/data/reminders.db"))
