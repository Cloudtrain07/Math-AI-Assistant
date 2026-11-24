"""登录会话与登录事务：令牌只存 SHA256 摘要，过期按 UTC 判断。

- 成功登录在同一事务里完成三件事：校验凭据（含参数升级）、创建会话、
  记一次全局登录计数——失败（密码错/账号停用）则整笔回滚不落任何数据；
- 会话令牌是 secrets.token_urlsafe 随机串：数据库只保存其 SHA256 摘要，
  原文只出现在登录响应的 HttpOnly Cookie 中；
- 鉴权（get_session_username）同时校验未撤销、未过期、账号未停用；
- 管理员重置密码与撤销该账号全部现行会话在同一事务提交：事务以账号行
  FOR UPDATE 开头，与并发登录串行化——先提交的重置会撤销并发创建的
  会话，后提交的重置之下新登录读到的是新密码哈希，旧密码登录失败。
"""

from __future__ import annotations

import datetime
import hashlib
import secrets

from core.db.connection import Database
from core.db.passwords import hash_password, needs_upgrade, verify_password

SESSION_TTL_SECONDS = 7 * 24 * 3600


def hash_token(token: str) -> str:
    """会话令牌的 SHA256 摘要（十六进制）：数据库不保存令牌原文。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _local_today() -> str:
    """登录计数使用的业务日期：与统计页面一致的本地自然日（server 本地时区）。

    会话到期时间按 UTC 计算，登录成功数按本地日期累计——北京时间跨午夜
    而 UTC 日期未切换时，登录计入本地新的一天。
    """
    return datetime.date.today().isoformat()


def create_session(
    db: Database, token: str, username: str, expires_at: datetime.datetime
) -> None:
    """登记一条会话（登录事务之外的直接创建入口，测试用）。"""
    db.execute(
        "INSERT INTO login_sessions (token_hash, username, created_at, expires_at)"
        " VALUES (%s, %s, %s, %s)",
        (hash_token(token), username, _utcnow(), expires_at),
    )


def get_session_username(db: Database, token: str | None) -> str | None:
    """按令牌摘要取未撤销、未过期且账号未停用的会话所属用户名。"""
    if not token:
        return None
    now = _utcnow()
    row = db.query_one(
        "SELECT s.username FROM login_sessions s"
        " JOIN accounts a ON a.username = s.username"
        " WHERE s.token_hash = %s AND s.revoked_at IS NULL"
        " AND s.expires_at > %s AND a.enabled = 1",
        (hash_token(token), now),
    )
    return row["username"] if row else None


def revoke_session(db: Database, token: str | None) -> None:
    """撤销单个会话（退出登录）。"""
    if not token:
        return
    db.execute(
        "UPDATE login_sessions SET revoked_at = %s"
        " WHERE token_hash = %s AND revoked_at IS NULL",
        (_utcnow(), hash_token(token)),
    )


def revoke_account_sessions(db: Database, username: str) -> None:
    """撤销指定账号全部现行会话（与重置密码同事务调用）。"""
    db.execute(
        "UPDATE login_sessions SET revoked_at = %s"
        " WHERE username = %s AND revoked_at IS NULL",
        (_utcnow(), username),
    )


def login_and_create_session(
    db: Database,
    username: str,
    password: str,
    *,
    ttl_seconds: int = SESSION_TTL_SECONDS,
) -> dict | None:
    """登录事务：校验凭据 + 创建会话 + 记一次登录，同一事务提交。

    成功返回 {"token", "username", "display_name", "level"}；凭据错误、
    账号停用或用户名不存在返回 None（事务内未写入任何数据）。
    """
    token = secrets.token_urlsafe(32)
    now = _utcnow()
    with db.transaction() as cursor:
        # FOR UPDATE 与重置密码事务串行化：并发时要么先读到新哈希（旧密码
        # 登录失败），要么会话在重置事务内被撤销，不会出现“旧密码登录成功
        # 且会话幸存”的窗口
        cursor.execute(
            "SELECT username, display_name, level, enabled, password_hash"
            " FROM accounts WHERE username = %s FOR UPDATE",
            (username,),
        )
        account = cursor.fetchone()
        if account is None or not account["enabled"]:
            return None
        stored_hash = account["password_hash"]
        if not verify_password(password or "", stored_hash):
            return None
        if needs_upgrade(stored_hash):
            cursor.execute(
                "UPDATE accounts SET password_hash = %s, updated_at = %s"
                " WHERE username = %s",
                (hash_password(password or ""), now, username),
            )
        cursor.execute(
            "INSERT INTO login_sessions (token_hash, username, created_at, expires_at)"
            " VALUES (%s, %s, %s, %s)",
            (hash_token(token), username, now, now + datetime.timedelta(seconds=ttl_seconds)),
        )
        cursor.execute(
            "INSERT INTO global_usage_daily (event_date, logins_inc) VALUES (%s, 1)"
            " ON DUPLICATE KEY UPDATE logins_inc = logins_inc + 1",
            (_local_today(),),
        )
    return {
        "token": token,
        "username": account["username"],
        "display_name": account["display_name"],
        "level": account["level"],
    }


def reset_password_and_revoke_sessions(
    db: Database, username: str, new_password: str
) -> bool:
    """管理员重置密码并撤销该账号全部现行会话（同一事务提交）。

    账号不存在返回 False；新密码为空由调用方先行校验。
    """
    new_password = (new_password or "").strip()
    if not new_password:
        raise ValueError("新密码不能为空")
    with db.transaction() as cursor:
        cursor.execute(
            "SELECT username FROM accounts WHERE username = %s FOR UPDATE",
            (username,),
        )
        row = cursor.fetchone()
        if row is None:
            return False
        cursor.execute(
            "UPDATE accounts SET password_hash = %s, updated_at = UTC_TIMESTAMP()"
            " WHERE username = %s",
            (hash_password(new_password), username),
        )
        cursor.execute(
            "UPDATE login_sessions SET revoked_at = %s"
            " WHERE username = %s AND revoked_at IS NULL",
            (_utcnow(), username),
        )
    return True
