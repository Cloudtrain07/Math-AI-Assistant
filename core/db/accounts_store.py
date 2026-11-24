"""账号存储：资料读写与密码哈希落库（不含任何明文密码返回路径）。

用户名匹配规则沿用 core.accounts 的正则（字母数字下划线、中文、连字符，
长度 1~32），保证 JSON 时代与数据库时代的合法用户名集合一致。
"""

from __future__ import annotations

from core.db.connection import Database
from core.db.errors import DatabaseError
from core.db.passwords import hash_password

# 与 core.accounts 相同的用户名规则：字母数字下划线、中文、连字符，1~32 位
_SAFE_USERNAME_RE_TEXT = r"^[\w\u4e00-\u9fff-]{1,32}$"

_LEVELS = ("小学", "初中", "高中", "大学")


class InvalidUsernameError(DatabaseError):
    """用户名不符合既有匹配规则。"""


def validate_username(username: str) -> str:
    """校验并返回用户名；非法时抛 InvalidUsernameError（消息不含密码类信息）。"""
    import re

    username = (username or "").strip()
    if not re.match(_SAFE_USERNAME_RE_TEXT, username):
        raise InvalidUsernameError(
            "用户名只能包含字母、数字、下划线、中文或连字符，长度 1~32"
        )
    return username


def _validate_level(level: str) -> str:
    level = (level or "").strip() or "高中"
    if level not in _LEVELS:
        raise DatabaseError(f"学段必须是 {'、'.join(_LEVELS)} 之一")
    return level


def get_account(db: Database, username: str) -> dict | None:
    """按用户名取账号（含 password_hash，仅供本模块与登录流程内部使用）。"""
    return db.query_one(
        "SELECT username, display_name, level, enabled, password_hash"
        " FROM accounts WHERE username = %s",
        (username,),
    )


def list_accounts(db: Database) -> list[dict]:
    """账号资料清单（不含密码哈希）：与 JSON 模式 runtime.accounts 字段对齐。"""
    rows = db.query_all(
        "SELECT username, display_name, level, enabled FROM accounts ORDER BY username"
    )
    return [
        {
            "username": row["username"],
            "display_name": row["display_name"],
            "level": row["level"],
            "enabled": bool(row["enabled"]),
        }
        for row in rows
    ]


def create_account(
    db: Database,
    username: str,
    password: str,
    *,
    display_name: str | None = None,
    level: str = "高中",
    enabled: bool = True,
) -> dict:
    """新建账号：密码以 PBKDF2 哈希落库；用户名重复或非法时报错。"""
    username = validate_username(username)
    if not (password or "").strip():
        raise DatabaseError("密码不能为空")
    level = _validate_level(level)
    display_name = (display_name or "").strip() or username
    encoded = hash_password(password)
    db.execute(
        "INSERT INTO accounts (username, display_name, level, enabled, password_hash,"
        " created_at, updated_at) VALUES (%s, %s, %s, %s, %s, UTC_TIMESTAMP(), UTC_TIMESTAMP())",
        (username, display_name, level, 1 if enabled else 0, encoded),
    )
    return {
        "username": username,
        "display_name": display_name,
        "level": level,
        "enabled": enabled,
    }


def set_enabled(db: Database, username: str, enabled: bool) -> None:
    """启用/停用账号（导入与测试使用）。"""
    db.execute(
        "UPDATE accounts SET enabled = %s, updated_at = UTC_TIMESTAMP() WHERE username = %s",
        (1 if enabled else 0, username),
    )


def get_public_account(db: Database, username: str) -> dict | None:
    """实时读取单个账号资料（不含密码哈希）：登录/当前用户/默认学段用。

    数据库模式下资料以当前 MySQL 数据为准，不依赖启动时的内存快照。
    """
    row = db.query_one(
        "SELECT username, display_name, level, enabled FROM accounts WHERE username = %s",
        (username,),
    )
    if row is None:
        return None
    return {
        "username": row["username"],
        "display_name": row["display_name"],
        "level": row["level"],
        "enabled": bool(row["enabled"]),
    }


def update_profile(
    db: Database,
    username: str,
    *,
    display_name: str | None = None,
    level: str | None = None,
) -> bool:
    """在线更新显示名/学段；账号不存在返回 False。"""
    row = get_public_account(db, username)
    if row is None:
        return False
    new_display = (display_name or "").strip() or row["display_name"]
    new_level = _validate_level(level) if level is not None else row["level"]
    db.execute(
        "UPDATE accounts SET display_name = %s, level = %s, updated_at = UTC_TIMESTAMP()"
        " WHERE username = %s",
        (new_display, new_level, username),
    )
    return True
