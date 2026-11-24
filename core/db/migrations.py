"""版本化结构迁移：schema_migrations 记录版本与 SHA256 校验值。

- 空库初始化：按版本顺序执行全部步骤，然后记录版本行；
- 重复执行：已应用版本先核对校验值（脚本被改动即报错，防止结构漂移），
  全部一致时本次不做任何变更，返回空列表；
- 中断后恢复：DDL 在 MySQL 中隐式提交，无法与版本记录同事务；因此步骤
  全部带幂等谓词（列已存在/排序规则已转换则跳过），进程在"语句已执行、
  版本未记录"窗口内中断后，重新运行 migrate 会补齐剩余步骤并记录版本；
- 校验值是对迁移 SQL 文本（以 \x1f 连接）计算的 SHA256，与版本行一起
  保存在 schema_migrations 中；
- check_schema 是只读检查：不建表、不写任何数据，仅读取版本与校验值。
"""

from __future__ import annotations

import hashlib
from typing import Callable

from core.db.errors import SchemaVersionError

_MIGRATIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
  version INT NOT NULL PRIMARY KEY,
  name VARCHAR(100) NOT NULL,
  checksum CHAR(64) NOT NULL,
  applied_at DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

# 迁移 1（第一阶段）：账号、登录会话、调用明细、提问事件与每日用量。
# 历史基数（*_base，来自旧 JSON 导入）与新业务增量（*_inc）分列保存，
# 统计时合并；用量表的 account 列不加外键：只存在用量的历史账号名也
# 必须能保留在日账中。
# 说明：v1 建表脚本与校验口径保持原样（已部署库按此校验记录核对）。
_MIGRATION_1_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS accounts (
      username VARCHAR(32) NOT NULL PRIMARY KEY,
      display_name VARCHAR(100) NOT NULL,
      level VARCHAR(10) NOT NULL DEFAULT '高中',
      enabled TINYINT(1) NOT NULL DEFAULT 1,
      password_hash VARCHAR(255) NOT NULL,
      created_at DATETIME NOT NULL,
      updated_at DATETIME NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS login_sessions (
      token_hash CHAR(64) NOT NULL PRIMARY KEY,
      username VARCHAR(32) NOT NULL,
      created_at DATETIME NOT NULL,
      expires_at DATETIME NOT NULL,
      revoked_at DATETIME NULL,
      CONSTRAINT fk_login_sessions_account
        FOREIGN KEY (username) REFERENCES accounts(username) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS model_calls (
      id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
      call_id CHAR(36) NOT NULL,
      account VARCHAR(32) NOT NULL,
      call_type VARCHAR(20) NOT NULL,
      provider VARCHAR(100) NULL,
      model VARCHAR(100) NULL,
      prompt_tokens INT NULL,
      completion_tokens INT NULL,
      total_tokens INT NULL,
      usage_source VARCHAR(20) NOT NULL,
      status VARCHAR(20) NOT NULL,
      event_date DATE NOT NULL,
      created_at DATETIME NOT NULL,
      UNIQUE KEY uq_model_calls_call_id (call_id),
      INDEX idx_model_calls_date (event_date),
      INDEX idx_model_calls_account (account, event_date)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS question_events (
      id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
      account VARCHAR(32) NOT NULL,
      event_date DATE NOT NULL,
      created_at DATETIME NOT NULL,
      INDEX idx_question_events_date (event_date),
      INDEX idx_question_events_account (account, event_date)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS account_usage_daily (
      event_date DATE NOT NULL,
      account VARCHAR(32) NOT NULL,
      tokens_base BIGINT NOT NULL DEFAULT 0,
      tokens_inc BIGINT NOT NULL DEFAULT 0,
      PRIMARY KEY (event_date, account)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS global_usage_daily (
      event_date DATE NOT NULL PRIMARY KEY,
      tokens_base BIGINT NOT NULL DEFAULT 0,
      tokens_inc BIGINT NOT NULL DEFAULT 0,
      logins_base INT NOT NULL DEFAULT 0,
      logins_inc INT NOT NULL DEFAULT 0,
      questions_base INT NOT NULL DEFAULT 0,
      questions_inc INT NOT NULL DEFAULT 0
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
]

# 精确匹配的账号标识排序规则（与旧 JSON 系统的大小写敏感语义一致）
_EXACT_ID_COLLATION = "utf8mb4_bin"


def _column_exists(db, table: str, column: str) -> bool:
    row = db.query_one(
        "SELECT COLUMN_NAME FROM information_schema.columns"
        " WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s",
        (table, column),
    )
    return row is not None


def _column_collation(db, table: str, column: str) -> str | None:
    row = db.query_one(
        "SELECT COLLATION_NAME FROM information_schema.columns"
        " WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s",
        (table, column),
    )
    return row["COLLATION_NAME"] if row else None


# 迁移 2（验收修订）：历史基数“已导入”标记列 + 账号标识改精确匹配排序。
# 每个步骤 = (SQL 文本, 幂等谓词)：谓词为 None 表示始终执行，否则在谓词
# 为真时执行——DDL 隐式提交无法与版本记录同事务，靠谓词保证中断重跑安全。
_MIGRATION_2_STEPS: list[tuple[str, Callable[[object], bool] | None]] = [
    (
        "ALTER TABLE account_usage_daily"
        " ADD COLUMN tokens_base_imported TINYINT(1) NOT NULL DEFAULT 0",
        lambda db: not _column_exists(db, "account_usage_daily", "tokens_base_imported"),
    ),
    (
        "ALTER TABLE global_usage_daily"
        " ADD COLUMN tokens_base_imported TINYINT(1) NOT NULL DEFAULT 0",
        lambda db: not _column_exists(db, "global_usage_daily", "tokens_base_imported"),
    ),
    (
        "ALTER TABLE global_usage_daily"
        " ADD COLUMN logins_base_imported TINYINT(1) NOT NULL DEFAULT 0",
        lambda db: not _column_exists(db, "global_usage_daily", "logins_base_imported"),
    ),
    (
        "ALTER TABLE global_usage_daily"
        " ADD COLUMN questions_base_imported TINYINT(1) NOT NULL DEFAULT 0",
        lambda db: not _column_exists(db, "global_usage_daily", "questions_base_imported"),
    ),
    (
        "ALTER TABLE login_sessions"
        " MODIFY username VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL",
        lambda db: _column_collation(db, "login_sessions", "username") != _EXACT_ID_COLLATION,
    ),
    (
        "ALTER TABLE accounts"
        " MODIFY username VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL",
        lambda db: _column_collation(db, "accounts", "username") != _EXACT_ID_COLLATION,
    ),
    (
        "ALTER TABLE model_calls"
        " MODIFY account VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL",
        lambda db: _column_collation(db, "model_calls", "account") != _EXACT_ID_COLLATION,
    ),
    (
        "ALTER TABLE question_events"
        " MODIFY account VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL",
        lambda db: _column_collation(db, "question_events", "account") != _EXACT_ID_COLLATION,
    ),
    (
        "ALTER TABLE account_usage_daily"
        " MODIFY account VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL",
        lambda db: _column_collation(db, "account_usage_daily", "account") != _EXACT_ID_COLLATION,
    ),
]


def _run_migration_2(db) -> None:
    """执行迁移 2：登录会话与账号表的排序规则转换涉及外键，需在同一连接
    上临时关闭外键检查（先子表后父表），结束时必须恢复。"""
    with db.transaction() as cursor:
        cursor.execute("SET SESSION foreign_key_checks = 0")
        try:
            for sql, predicate in _MIGRATION_2_STEPS:
                if predicate is None or predicate(db):
                    cursor.execute(sql)
        finally:
            cursor.execute("SET SESSION foreign_key_checks = 1")


# 迁移 3（第二轮验收修订）：回填“已导入”标记。
# v1 时代只有旧 JSON 导入器会写 *_base（业务增量只写 *_inc，新业务绝不
# 触碰基数列），因此升级时 base > 0 可确证来自导入 → 置已导入标记；
# base = 0 无法区分“v1 导入了 0”与“从未导入”（v1 导入器跳过零值、
# 增量写入的行基数默认 0），如实保留未导入状态，不猜测意图。
# WHERE 双守卫保证幂等：重跑不重复回填，也不触碰导入器已置的标记。
_MIGRATION_3_STATEMENTS = [
    """
    UPDATE account_usage_daily
    SET tokens_base_imported = 1
    WHERE tokens_base > 0 AND tokens_base_imported = 0
    """,
    """
    UPDATE global_usage_daily
    SET tokens_base_imported = 1
    WHERE tokens_base > 0 AND tokens_base_imported = 0
    """,
    """
    UPDATE global_usage_daily
    SET logins_base_imported = 1
    WHERE logins_base > 0 AND logins_base_imported = 0
    """,
    """
    UPDATE global_usage_daily
    SET questions_base_imported = 1
    WHERE questions_base > 0 AND questions_base_imported = 0
    """,
]

# (版本, 名称, 执行函数, 校验输入)。校验输入是对该迁移全部 SQL 文本的
# 规范化列表，保证同一迁移在任何环境校验值一致。
MIGRATIONS: list[tuple[int, str, Callable, list[str]]] = [
    (1, "base_tables", lambda db: _run_statements(db, _MIGRATION_1_STATEMENTS), _MIGRATION_1_STATEMENTS),
    (2, "imported_flags_and_exact_ids", _run_migration_2, [sql for sql, _ in _MIGRATION_2_STEPS]),
    (3, "backfill_imported_flags", lambda db: _run_statements(db, _MIGRATION_3_STATEMENTS), _MIGRATION_3_STATEMENTS),
]

MAX_SCHEMA_VERSION = MIGRATIONS[-1][0]


def _run_statements(db, statements: list[str]) -> None:
    for statement in statements:
        db.execute(statement)


def _checksum(sql_texts: list[str]) -> str:
    joined = "\x1f".join(text.strip() for text in sql_texts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def _ensure_registry(db) -> None:
    db.execute(_MIGRATIONS_TABLE_SQL)


def _load_applied(db) -> dict[int, dict]:
    rows = db.query_all(
        "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
    )
    return {int(row["version"]): dict(row) for row in rows}


def run_migrations(db) -> list[int]:
    """执行迁移：返回本次新应用的版本列表（无新迁移时为空）。"""
    _ensure_registry(db)
    applied = _load_applied(db)
    newly: list[int] = []

    for version, name, apply, sql_texts in MIGRATIONS:
        if version in applied:
            recorded = applied[version]
            expected = _checksum(sql_texts)
            if recorded["checksum"] != expected:
                raise SchemaVersionError(
                    f"迁移脚本校验值不一致（版本 {version}），数据库结构可能被"
                    "手工修改，请先人工核对再处理"
                )
            continue
        if applied and max(applied) > version:
            raise SchemaVersionError(
                f"数据库已存在更高版本 {max(applied)}，无法回退应用版本 {version}"
            )
        apply(db)
        db.execute(
            "INSERT INTO schema_migrations (version, name, checksum, applied_at)"
            " VALUES (%s, %s, %s, UTC_TIMESTAMP())",
            (version, name, _checksum(sql_texts)),
        )
        applied[version] = {"name": name, "checksum": _checksum(sql_texts)}
        newly.append(version)

    return newly


def check_schema(db) -> int:
    """启动检查（只读）：返回当前结构版本；未初始化或版本不符时报错。

    不创建任何表、不写任何数据：schema_migrations 表不存在视为未初始化。
    """
    table = db.query_one(
        "SELECT TABLE_NAME FROM information_schema.tables"
        " WHERE table_schema = DATABASE() AND table_name = 'schema_migrations'"
    )
    if table is None:
        raise SchemaVersionError(
            "数据库结构尚未初始化，请先运行：python -m core.db_cli migrate"
        )
    applied = _load_applied(db)
    if not applied:
        raise SchemaVersionError(
            "数据库结构尚未初始化，请先运行：python -m core.db_cli migrate"
        )
    for version, _, _, sql_texts in MIGRATIONS:
        row = applied.get(version)
        if row is None:
            continue
        if row["checksum"] != _checksum(sql_texts):
            raise SchemaVersionError(
                f"迁移脚本校验值不一致（版本 {version}），请先人工核对数据库结构"
            )
    current = max(applied)
    if current != MAX_SCHEMA_VERSION:
        raise SchemaVersionError(
            f"数据库结构版本（{current}）与代码要求（{MAX_SCHEMA_VERSION}）不一致，"
            "请运行：python -m core.db_cli migrate"
        )
    return current
