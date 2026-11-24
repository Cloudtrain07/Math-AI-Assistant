"""登录流程：密码校验 + 访问日志 + 成功登录计数 + 会话创建的唯一副作用点。

保证：
- 访问日志每次校验（无论成败）恰好记录一条；
- 登录计数只在成功后记一次，计数失败不影响密码校验结果；
- 数据库模式下三者与登录会话的创建在同一事务提交（见
  core.db.sessions_store.login_and_create_session）；
- 本模块不导入 api.py 或任何界面模块。
"""

from __future__ import annotations

import datetime

from core.accounts import check_login

# 登录会话有效期与 api.SESSION_TTL_SECONDS 保持一致（api 导入本模块，
# 避免反向导入在此重复定义）
SESSION_TTL_SECONDS = 7 * 24 * 3600


def verify_login(runtime, username: str, password: str) -> bool:
    """按 runtime 的账号清单校验登录（JSON 模式），并记录访问日志与成功登录计数。"""
    ok = check_login(username, password, path=runtime.accounts_path)
    runtime.event_logger.log_access_event(
        "登录", f"账号={username}", f"结果={'成功' if ok else '失败'}"
    )
    if ok:
        try:
            runtime.daily_usage_store.add_login(datetime.date.today().isoformat())
        except Exception:
            # 登录次数记录失败不影响密码校验结果，留下失败信息即可
            runtime.event_logger.log_access_event("登录次数记录失败", f"账号={username}")
    return ok


def login_db(runtime, username: str, password: str) -> dict | None:
    """数据库模式登录：凭据校验 + 会话创建 + 登录计数在同一事务。

    成功返回 {"token", "username", "display_name", "level"}；凭据错误或
    账号停用返回 None（事务内未写入任何数据）。数据库不可用时抛脱敏
    DatabaseError，由 API 层转成 503。
    """
    # 延迟导入：JSON 模式（未配置数据库）不依赖 PyMySQL
    from core.db.errors import DatabaseError
    from core.db.sessions_store import login_and_create_session

    db = runtime.database
    try:
        result = login_and_create_session(
            db, username, password, ttl_seconds=SESSION_TTL_SECONDS
        )
    except DatabaseError:
        runtime.event_logger.log_access_event(
            "登录服务不可用", f"账号={username}"
        )
        raise
    runtime.event_logger.log_access_event(
        "登录", f"账号={username}", f"结果={'成功' if result else '失败'}"
    )
    return result
