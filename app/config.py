"""全局配置：全部可通过环境变量覆盖，便于容器与本地验证共用同一套代码。"""
from __future__ import annotations

import os
from pathlib import Path


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


# SQLite 数据库文件路径。容器内默认 /app/data/toy_exchange.db（compose 挂载卷）。
DB_PATH = os.environ.get("TOY_DB_PATH", str(Path(__file__).resolve().parent.parent / "data" / "toy_exchange.db"))

# 社区换物站最多登记的户数（题目要求至多 12 户）。
MAX_HOUSEHOLDS = int(os.environ.get("MAX_HOUSEHOLDS", "12"))

# 启动时若库为空，是否自动写入题目剧情的 12 户演示数据。
SEED_ON_START = _truthy(os.environ.get("SEED_ON_START", "1"))

# 柜台领件时段总数：启动时确保 counter_slots 中有这么多时段（S01…）。
COUNTER_SLOT_COUNT = int(os.environ.get("COUNTER_SLOT_COUNT", "8"))

# 服务监听地址/端口（仅用于文档与脚本提示，uvicorn 命令行也会显式指定）。
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))
