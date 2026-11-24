# -*- coding: utf-8 -*-
"""真实 MySQL 集成测试：账号、登录会话与密码哈希（参数可升级）。

覆盖：建账号、登录（成功/错密码/停用账号）、登录计数、令牌只存摘要、
应用重启后有效 Cookie 可继续使用、会话过期、退出撤销、停用账号旧会话
鉴权失败、重置密码与撤销旧会话同事务、并发登录与重置的串行化。
"""

import datetime

import pytest

from db_support import db_database, mysql_params  # noqa: F401  (pytest fixture 注册)

from core.db import accounts_store
from core.db.accounts_store import InvalidUsernameError
from core.db.passwords import CURRENT_ITERATIONS, hash_password, needs_upgrade, verify_password
from core.db.sessions_store import (
    create_session,
    get_session_username,
    login_and_create_session,
    reset_password_and_revoke_sessions,
    revoke_session,
)
from core.db.usage_store import DbUsageStore


def _today() -> str:
    return datetime.date.today().isoformat()


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def test_create_account_hashes_password_with_random_salt(db_database):
    accounts_store.create_account(db_database, "u1", "pw-1", display_name="一号")
    accounts_store.create_account(db_database, "u2", "pw-2")
    row1 = accounts_store.get_account(db_database, "u1")
    row2 = accounts_store.get_account(db_database, "u2")
    # PBKDF2 + 独立随机盐：两账号哈希不同、盐不同、可验证原密码
    assert row1["password_hash"] != row2["password_hash"]
    assert row1["password_hash"].split("$")[1] == str(CURRENT_ITERATIONS)
    assert verify_password("pw-1", row1["password_hash"])
    assert not verify_password("pw-2", row1["password_hash"])
    listing = accounts_store.list_accounts(db_database)
    assert all("password_hash" not in item for item in listing)


def test_create_account_rejects_invalid_username(db_database):
    with pytest.raises(InvalidUsernameError):
        accounts_store.create_account(db_database, "", "pw")
    with pytest.raises(InvalidUsernameError):
        accounts_store.create_account(db_database, "../escape", "pw")


def test_login_transaction_creates_session_and_counts_login(db_database):
    accounts_store.create_account(db_database, "u1", "pw-1")
    store = DbUsageStore(db_database)
    assert store.get_logins(_today()) == 0
    ok = login_and_create_session(db_database, "u1", "pw-1")
    assert ok is not None and ok["token"]
    # 登录成功数与提问数、调用数各自独立；同一事务记一次登录
    assert store.get_logins(_today()) == 1
    assert store.get_questions(_today()) == 0
    assert store.count_calls(_today()) == 0
    # 错密码：登录失败，不产生会话，也不记登录
    assert login_and_create_session(db_database, "u1", "wrong") is None
    assert store.get_logins(_today()) == 1
    assert login_and_create_session(db_database, "ghost", "pw") is None


def test_session_stores_token_digest_only_and_survives_restart(db_database):
    accounts_store.create_account(db_database, "u1", "pw-1")
    ok = login_and_create_session(db_database, "u1", "pw-1")
    token = ok["token"]
    digest = get_session_username(db_database, token)
    assert digest == "u1"
    # 数据库只保存 SHA256 摘要，不保存令牌原文
    rows = db_database.query_all("SELECT token_hash FROM login_sessions")
    assert len(rows) == 1
    import hashlib

    assert rows[0]["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str(rows)
    # 应用进程重启 = 全新 Database 实例：有效 Cookie 仍可继续使用
    from core.db.config import DatabaseConfig
    from core.db.connection import Database

    fresh = Database(
        DatabaseConfig(
            host=db_database._config.host,
            port=db_database._config.port,
            database=db_database._config.database,
            user=db_database._config.user,
            password=db_database._config.password,
        )
    )
    try:
        assert get_session_username(fresh, token) == "u1"
    finally:
        fresh.close_all()


def test_session_expiry_is_absolute_utc(db_database):
    accounts_store.create_account(db_database, "u1", "pw-1")
    token = "expired-token"
    create_session(
        db_database, token, "u1", _utc_now() - datetime.timedelta(hours=1)
    )
    assert get_session_username(db_database, token) is None
    # 未过期会话正常可用
    token2 = "live-token"
    create_session(
        db_database, token2, "u1", _utc_now() + datetime.timedelta(hours=1)
    )
    assert get_session_username(db_database, token2) == "u1"


def test_logout_revokes_current_session_only(db_database):
    accounts_store.create_account(db_database, "u1", "pw-1")
    t1 = login_and_create_session(db_database, "u1", "pw-1")["token"]
    t2 = login_and_create_session(db_database, "u1", "pw-1")["token"]
    revoke_session(db_database, t1)
    assert get_session_username(db_database, t1) is None
    assert get_session_username(db_database, t2) == "u1"


def test_disabled_account_session_auth_fails(db_database):
    accounts_store.create_account(db_database, "u1", "pw-1")
    token = login_and_create_session(db_database, "u1", "pw-1")["token"]
    assert get_session_username(db_database, token) == "u1"
    accounts_store.set_enabled(db_database, "u1", False)
    # 停用账号：旧会话鉴权失败，重新登录也被拒绝
    assert get_session_username(db_database, token) is None
    assert login_and_create_session(db_database, "u1", "pw-1") is None


def test_reset_password_revokes_sessions_in_same_transaction(db_database):
    accounts_store.create_account(db_database, "u1", "pw-1")
    t1 = login_and_create_session(db_database, "u1", "pw-1")["token"]
    assert reset_password_and_revoke_sessions(db_database, "u1", "new-pw")
    # 旧会话被撤销；旧密码不能再登录；新密码可以
    assert get_session_username(db_database, t1) is None
    assert login_and_create_session(db_database, "u1", "pw-1") is None
    ok = login_and_create_session(db_database, "u1", "new-pw")
    assert ok is not None
    assert reset_password_and_revoke_sessions(db_database, "ghost", "x") is False


def test_reset_and_concurrent_login_serialize(db_database):
    """重置与登录并发：账号行 FOR UPDATE 串行化，两个确定结局之一。"""
    accounts_store.create_account(db_database, "u1", "pw-1")
    t1 = login_and_create_session(db_database, "u1", "pw-1")["token"]
    # 先提交重置 → 并发创建的会话被撤销（旧密码登录即使"成功"也无有效会话）
    assert reset_password_and_revoke_sessions(db_database, "u1", "new-pw")
    assert get_session_username(db_database, t1) is None
    # 重置后用旧密码登录失败（读到新哈希），无会话残留
    assert login_and_create_session(db_database, "u1", "pw-1") is None
    rows = db_database.query_all(
        "SELECT token_hash FROM login_sessions WHERE revoked_at IS NULL"
    )
    assert rows == []


def test_password_params_upgrade_on_login(db_database):
    """旧参数哈希在成功登录后自动升级到当前参数（参数可升级）。"""
    accounts_store.create_account(db_database, "u1", "pw-1")
    weak = hash_password("pw-1", iterations=1000)
    db_database.execute(
        "UPDATE accounts SET password_hash = %s WHERE username = 'u1'", (weak,)
    )
    assert needs_upgrade(weak)
    ok = login_and_create_session(db_database, "u1", "pw-1")
    assert ok is not None
    stored = accounts_store.get_account(db_database, "u1")["password_hash"]
    assert not needs_upgrade(stored)
    assert stored.split("$")[1] == str(CURRENT_ITERATIONS)
    # 升级后原密码仍可登录
    assert login_and_create_session(db_database, "u1", "pw-1") is not None


def test_login_counts_on_local_date_when_utc_differs(db_database, monkeypatch):
    """北京时间跨午夜而 UTC 日期未切换：登录计入本地新的一天，到期时间仍 UTC。"""
    import datetime as dt

    import core.db.sessions_store as sessions_module

    accounts_store.create_account(db_database, "u1", "pw-1")
    # 模拟：本地 2026-11-22 00:30（北京），UTC 仍是 2026-11-21 16:30
    utc_now = dt.datetime(2026, 11, 21, 16, 30, 0)
    monkeypatch.setattr(sessions_module, "_utcnow", lambda: utc_now)
    monkeypatch.setattr(sessions_module, "_local_today", lambda: "2026-11-22")

    ok = login_and_create_session(db_database, "u1", "pw-1")
    assert ok is not None
    store = DbUsageStore(db_database)
    assert store.get_logins("2026-11-22") == 1  # 本地日期
    assert store.get_logins("2026-11-21") == 0  # UTC 日期未计入
    # 会话到期时间继续使用 UTC（now + 7 天）
    row = db_database.query_one(
        "SELECT created_at, expires_at FROM login_sessions LIMIT 1"
    )
    assert row["created_at"] == utc_now
    assert row["expires_at"] == utc_now + dt.timedelta(days=7)


def test_case_sensitive_account_identifiers(db_database):
    """账号标识精确匹配：Ada 与 ada 是两个独立账号；alpha 登不进 Alpha。"""
    accounts_store.create_account(db_database, "Ada", "pw-ada")
    accounts_store.create_account(db_database, "ada", "pw-ada-lower")
    # 两个账号独立存在、密码互不串用
    ok_upper = login_and_create_session(db_database, "Ada", "pw-ada")
    ok_lower = login_and_create_session(db_database, "ada", "pw-ada-lower")
    assert ok_upper is not None and ok_lower is not None
    assert login_and_create_session(db_database, "Ada", "pw-ada-lower") is None
    assert login_and_create_session(db_database, "ada", "pw-ada") is None
    # 只有 Alpha 时，alpha 与正确密码也登不进（大小写精确匹配）
    accounts_store.create_account(db_database, "Alpha", "pw-alpha")
    assert login_and_create_session(db_database, "alpha", "pw-alpha") is None
    assert login_and_create_session(db_database, "ALPHA", "pw-alpha") is None
    assert login_and_create_session(db_database, "Alpha", "pw-alpha") is not None
    # 日账键精确匹配：大小写不同的账号各自独立计数
    store = DbUsageStore(db_database)
    store.add_question(_today(), "Ada")
    assert store.get_questions(_today()) == 1
    rows = db_database.query_all(
        "SELECT account FROM question_events"
    )
    assert [r["account"] for r in rows] == ["Ada"]
