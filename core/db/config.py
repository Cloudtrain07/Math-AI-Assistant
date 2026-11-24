"""数据库连接配置：从环境变量（或 Git 已忽略的 .env）读取 MAA_DB_*。

约定（示例见 .env.example，真实凭据只放本机 .env）：
- MAA_DB_HOST（默认 127.0.0.1）、MAA_DB_PORT（默认 3306）
- MAA_DB_NAME：业务库名，出现该变量即表示启用数据库模式；
- MAA_DB_USER / MAA_DB_PASSWORD：登录凭据，缺失或为空视为配置不完整。
本模块只做配置解析，不导入 PyMySQL。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from core.db.errors import DatabaseError

# 正常启动必须提供的数据库配置；缺失任何一项都按缺项名脱敏报错，
# 不静默退回 JSON（临时 JSON 仅由 --isolated 或测试显式选择）
REQUIRED_VARS = ("MAA_DB_NAME", "MAA_DB_USER", "MAA_DB_PASSWORD")


@dataclass(frozen=True)
class DatabaseConfig:
    host: str
    port: int
    database: str
    user: str
    password: str
    charset: str = "utf8mb4"
    pool_size: int = 8
    connect_timeout: int = 5


def db_config_from_env() -> DatabaseConfig:
    """读取并校验 MAA_DB_* 配置；缺项时报出具体变量名（不含值）。"""
    host = os.getenv("MAA_DB_HOST", "").strip() or "127.0.0.1"
    port_raw = os.getenv("MAA_DB_PORT", "").strip() or "3306"
    try:
        port = int(port_raw)
    except ValueError:
        raise DatabaseError(
            f"数据库配置不完整：MAA_DB_PORT={port_raw!r} 不是合法端口号"
        ) from None

    missing = [name for name in REQUIRED_VARS if not os.getenv(name, "").strip()]
    if missing:
        raise DatabaseError(
            f"数据库配置不完整：缺少 {'、'.join(missing)}"
            "（请在 Git 已忽略的 .env 或系统环境变量中设置 MAA_DB_*）"
        )

    return DatabaseConfig(
        host=host,
        port=port,
        database=os.getenv("MAA_DB_NAME", "").strip(),
        user=os.getenv("MAA_DB_USER", "").strip(),
        password=os.getenv("MAA_DB_PASSWORD", ""),
    )
