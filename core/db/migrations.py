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

# v4 uses separate active pointer to enforce same-conversation image references.
_MIGRATION_4_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS chat_conversations (
      id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY,
      username VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
      epoch CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      slot VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      preset LONGTEXT NOT NULL, stage_state LONGTEXT NOT NULL,
      UNIQUE KEY uq_chat_username (username, slot),
      CONSTRAINT fk_chat_account FOREIGN KEY (username) REFERENCES accounts(username) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS chat_images (
      conversation_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      mime_type VARCHAR(100) NOT NULL, width INT NULL, height INT NULL, byte_length INT NOT NULL, data MEDIUMBLOB NOT NULL,
      PRIMARY KEY (conversation_id, id),
      CONSTRAINT fk_chat_image_conversation FOREIGN KEY (conversation_id) REFERENCES chat_conversations(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS chat_active_images (
      conversation_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY,
      image_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      CONSTRAINT fk_chat_active_image FOREIGN KEY (conversation_id, image_id) REFERENCES chat_images(conversation_id, id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS chat_messages (
      id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
      conversation_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      turn_id VARCHAR(100) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      epoch CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      role VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      content LONGTEXT NOT NULL, reasoning LONGTEXT NOT NULL, status VARCHAR(20) NOT NULL,
      image_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL,
      image_source VARCHAR(16) NULL,
      UNIQUE KEY uq_chat_turn_role (conversation_id, turn_id, role),
      CONSTRAINT fk_chat_message_conversation FOREIGN KEY (conversation_id) REFERENCES chat_conversations(id) ON DELETE CASCADE,
      CONSTRAINT fk_chat_message_image FOREIGN KEY (conversation_id, image_id) REFERENCES chat_images(conversation_id, id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
]


def _run_migration_4(db) -> None:
    # CREATE IF NOT EXISTS resumes interrupted DDL; validate pre-existing objects
    # before recording success, including types, engines, unique and foreign keys.
    for sql in _MIGRATION_4_STATEMENTS:
        db.execute(sql)
    expected = {
        "chat_conversations": (
            {"id", "username", "slot", "epoch", "preset", "stage_state"},
            {"PRIMARY", "uq_chat_username"},
            {"fk_chat_account"},
        ),
        "chat_images": (
            {
                "conversation_id",
                "id",
                "mime_type",
                "width",
                "height",
                "byte_length",
                "data",
            },
            {"PRIMARY"},
            {"fk_chat_image_conversation"},
        ),
        "chat_active_images": (
            {"conversation_id", "image_id"},
            {"PRIMARY"},
            {"fk_chat_active_image"},
        ),
        "chat_messages": (
            {
                "id",
                "conversation_id",
                "turn_id",
                "epoch",
                "role",
                "content",
                "reasoning",
                "status",
                "image_id",
                "image_source",
            },
            {"PRIMARY", "uq_chat_turn_role"},
            {"fk_chat_message_conversation", "fk_chat_message_image"},
        ),
    }
    for table, (columns, indexes, fks) in expected.items():
        meta = db.query_one(
            "SELECT ENGINE FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name=%s",
            (table,),
        )
        actual_columns = db.query_all(
            (
                "SELECT COLUMN_NAME, DATA_TYPE FROM information_schema.columns WHERE "
                "table_schema=DATABASE() AND table_name=%s"
            ),
            (table,),
        )
        actual_indexes = db.query_all(
            (
                "SELECT DISTINCT INDEX_NAME FROM information_schema.statistics WHERE "
                "table_schema=DATABASE() AND table_name=%s AND NON_UNIQUE=0"
            ),
            (table,),
        )
        actual_fks = db.query_all(
            (
                "SELECT CONSTRAINT_NAME FROM information_schema.table_constraints WHERE "
                "constraint_schema=DATABASE() AND table_name=%s AND constraint_type='FOREIGN "
                "KEY'"
            ),
            (table,),
        )
        if (
            not meta
            or meta["ENGINE"].lower() != "innodb"
            or {r["COLUMN_NAME"] for r in actual_columns} != columns
            or not indexes <= {r["INDEX_NAME"] for r in actual_indexes}
            or {r["CONSTRAINT_NAME"] for r in actual_fks} != fks
            or (
                table == "chat_images"
                and next(
                    r["DATA_TYPE"] for r in actual_columns if r["COLUMN_NAME"] == "data"
                ).lower()
                != "mediumblob"
            )
        ):
            raise SchemaVersionError(f"迁移 4 表结构不一致：{table}，请先人工核对")
    column_specs = {
        "chat_conversations": {
            "id": ("char(36)", "NO", "ascii_bin"),
            "username": ("varchar(32)", "NO", "utf8mb4_bin"),
            "slot": ("varchar(32)", "NO", "ascii_bin"),
            "epoch": ("char(36)", "NO", "ascii_bin"),
            "preset": ("longtext", "NO", "utf8mb4_unicode_ci"),
            "stage_state": ("longtext", "NO", "utf8mb4_unicode_ci"),
        },
        "chat_images": {
            "conversation_id": ("char(36)", "NO", "ascii_bin"),
            "id": ("char(36)", "NO", "ascii_bin"),
            "mime_type": ("varchar(100)", "NO", "utf8mb4_unicode_ci"),
            "width": ("int", "YES", None),
            "height": ("int", "YES", None),
            "byte_length": ("int", "NO", None),
            "data": ("mediumblob", "NO", None),
        },
        "chat_active_images": {
            "conversation_id": ("char(36)", "NO", "ascii_bin"),
            "image_id": ("char(36)", "NO", "ascii_bin"),
        },
        "chat_messages": {
            "id": ("bigint", "NO", None),
            "conversation_id": ("char(36)", "NO", "ascii_bin"),
            "turn_id": ("varchar(100)", "NO", "ascii_bin"),
            "epoch": ("char(36)", "NO", "ascii_bin"),
            "role": ("varchar(16)", "NO", "ascii_bin"),
            "content": ("longtext", "NO", "utf8mb4_unicode_ci"),
            "reasoning": ("longtext", "NO", "utf8mb4_unicode_ci"),
            "status": ("varchar(20)", "NO", "utf8mb4_unicode_ci"),
            "image_id": ("char(36)", "YES", "ascii_bin"),
            "image_source": ("varchar(16)", "YES", "utf8mb4_unicode_ci"),
        },
    }
    for table, specs in column_specs.items():
        rows = db.query_all(
            (
                "SELECT COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLLATION_NAME,EXTRA FROM "
                "information_schema.columns WHERE table_schema=DATABASE() AND table_name=%s"
            ),
            (table,),
        )
        actual = {
            r["COLUMN_NAME"]: (
                r["COLUMN_TYPE"].lower(),
                r["IS_NULLABLE"],
                r["COLLATION_NAME"],
            )
            for r in rows
        }
        if actual != specs or (
            table == "chat_messages"
            and next(r["EXTRA"] for r in rows if r["COLUMN_NAME"] == "id").lower()
            != "auto_increment"
        ):
            raise SchemaVersionError(f"迁移 4 列结构不一致：{table}")
    # Check index and foreign-key column order/targets, not just names.
    expected_keys = {
        ("chat_conversations", "PRIMARY"): "id",
        ("chat_conversations", "uq_chat_username"): "username,slot",
        ("chat_images", "PRIMARY"): "conversation_id,id",
        ("chat_active_images", "PRIMARY"): "conversation_id",
        ("chat_messages", "PRIMARY"): "id",
        ("chat_messages", "uq_chat_turn_role"): "conversation_id,turn_id,role",
    }
    for (table, index), columns in expected_keys.items():
        rows = db.query_all(
            (
                "SELECT COLUMN_NAME FROM information_schema.statistics WHERE "
                "table_schema=DATABASE() AND table_name=%s AND index_name=%s ORDER BY "
                "SEQ_IN_INDEX"
            ),
            (table, index),
        )
        if ",".join(r["COLUMN_NAME"] for r in rows) != columns:
            raise SchemaVersionError(f"迁移 4 索引结构不一致：{table}.{index}")
    expected_fks = {
        "fk_chat_account": [("username", "accounts", "username")],
        "fk_chat_image_conversation": [("conversation_id", "chat_conversations", "id")],
        "fk_chat_active_image": [
            ("conversation_id", "chat_images", "conversation_id"),
            ("image_id", "chat_images", "id"),
        ],
        "fk_chat_message_conversation": [
            ("conversation_id", "chat_conversations", "id")
        ],
        "fk_chat_message_image": [
            ("conversation_id", "chat_images", "conversation_id"),
            ("image_id", "chat_images", "id"),
        ],
    }
    for name, expected_fk in expected_fks.items():
        rows = db.query_all(
            (
                "SELECT COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME FROM "
                "information_schema.key_column_usage WHERE constraint_schema=DATABASE() AND "
                "constraint_name=%s ORDER BY ORDINAL_POSITION"
            ),
            (name,),
        )
        if [
            (r["COLUMN_NAME"], r["REFERENCED_TABLE_NAME"], r["REFERENCED_COLUMN_NAME"])
            for r in rows
        ] != expected_fk:
            raise SchemaVersionError(f"迁移 4 外键结构不一致：{name}")


# v5 preserves all existing usage rows and journals call observations independently
# from their settlement, because MySQL DDL and a running request can be interrupted.
_MIGRATION_5_STATEMENTS = [
    "ALTER TABLE question_events ADD COLUMN turn_id VARCHAR(100) CHARACTER SET ascii COLLATE ascii_bin NULL",
    "ALTER TABLE model_calls ADD COLUMN turn_id VARCHAR(100) CHARACTER SET ascii COLLATE ascii_bin NULL",
    """CREATE TABLE IF NOT EXISTS model_call_journal (
      call_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY,
      turn_id VARCHAR(100) CHARACTER SET ascii COLLATE ascii_bin NULL,
      account VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
      event_date DATE NOT NULL, call_type VARCHAR(20) NOT NULL,
      provider VARCHAR(100) NULL, model VARCHAR(100) NULL,
      prompt_tokens INT NULL, completion_tokens INT NULL, total_tokens INT NULL,
      usage_source VARCHAR(20) NOT NULL, status VARCHAR(20) NOT NULL,
      state VARCHAR(20) NOT NULL, created_at DATETIME NOT NULL,
      INDEX idx_journal_pending (state)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
]


def _run_migration_5(db) -> None:
    for table, sql in zip(("question_events", "model_calls"), _MIGRATION_5_STATEMENTS[:2]):
        if not _column_exists(db, table, "turn_id"):
            db.execute(sql)
        column = db.query_one(
            "SELECT COLUMN_TYPE, IS_NULLABLE, COLLATION_NAME FROM information_schema.columns"
            " WHERE table_schema=DATABASE() AND table_name=%s AND column_name='turn_id'", (table,)
        )
        if (column["COLUMN_TYPE"].lower(), column["IS_NULLABLE"], column["COLLATION_NAME"]) != ("varchar(100)", "YES", "ascii_bin"):
            raise SchemaVersionError(f"迁移 5 列结构不一致：{table}.turn_id")
    db.execute(_MIGRATION_5_STATEMENTS[2])
    cols = db.query_all("SELECT COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLLATION_NAME FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='model_call_journal'")
    expected = {
        "call_id": ("char(36)", "NO", "ascii_bin"), "turn_id": ("varchar(100)", "YES", "ascii_bin"),
        "account": ("varchar(32)", "NO", "utf8mb4_bin"), "event_date": ("date", "NO", None),
        "call_type": ("varchar(20)", "NO", "utf8mb4_unicode_ci"), "provider": ("varchar(100)", "YES", "utf8mb4_unicode_ci"),
        "model": ("varchar(100)", "YES", "utf8mb4_unicode_ci"), "prompt_tokens": ("int", "YES", None),
        "completion_tokens": ("int", "YES", None), "total_tokens": ("int", "YES", None),
        "usage_source": ("varchar(20)", "NO", "utf8mb4_unicode_ci"), "status": ("varchar(20)", "NO", "utf8mb4_unicode_ci"),
        "state": ("varchar(20)", "NO", "utf8mb4_unicode_ci"), "created_at": ("datetime", "NO", None),
    }
    actual = {r["COLUMN_NAME"]: (r["COLUMN_TYPE"].lower(), r["IS_NULLABLE"], r["COLLATION_NAME"]) for r in cols}
    table = db.query_one("SELECT ENGINE FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='model_call_journal'")
    indexes = db.query_all("SELECT INDEX_NAME, NON_UNIQUE, COLUMN_NAME, SEQ_IN_INDEX FROM information_schema.statistics WHERE table_schema=DATABASE() AND table_name='model_call_journal'")
    if actual != expected or not table or table['ENGINE'].lower() != 'innodb' or not any(r['INDEX_NAME']=='PRIMARY' and r['NON_UNIQUE']==0 and r['COLUMN_NAME']=='call_id' for r in indexes) or not any(r['INDEX_NAME']=='idx_journal_pending' and r['COLUMN_NAME']=='state' for r in indexes):
        raise SchemaVersionError("迁移 5 日志表结构不一致")


_MIGRATION_6_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS account_preferences (
      username VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL PRIMARY KEY,
      provider_id LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
      updated_at DATETIME(6) NOT NULL,
      CONSTRAINT fk_account_preferences_account
        FOREIGN KEY (username) REFERENCES accounts(username) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin"""
]


def _run_migration_6(db) -> None:
    _run_statements(db, _MIGRATION_6_STATEMENTS)
    columns = db.query_all(
        "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLLATION_NAME"
        " FROM information_schema.columns WHERE table_schema=DATABASE()"
        " AND table_name='account_preferences'"
    )
    actual = {
        row["COLUMN_NAME"]: (row["COLUMN_TYPE"].lower(), row["IS_NULLABLE"], row["COLLATION_NAME"])
        for row in columns
    }
    expected = {
        "username": ("varchar(32)", "NO", _EXACT_ID_COLLATION),
        "provider_id": ("longtext", "NO", _EXACT_ID_COLLATION),
        "updated_at": ("datetime(6)", "NO", None),
    }
    table = db.query_one(
        "SELECT ENGINE FROM information_schema.tables WHERE table_schema=DATABASE()"
        " AND table_name='account_preferences'"
    )
    primary = db.query_all(
        "SELECT COLUMN_NAME FROM information_schema.statistics WHERE table_schema=DATABASE()"
        " AND table_name='account_preferences' AND index_name='PRIMARY' ORDER BY SEQ_IN_INDEX"
    )
    foreign = db.query_all(
        "SELECT k.COLUMN_NAME, k.REFERENCED_TABLE_NAME, k.REFERENCED_COLUMN_NAME, r.DELETE_RULE"
        " FROM information_schema.key_column_usage k"
        " JOIN information_schema.referential_constraints r USING (CONSTRAINT_SCHEMA, CONSTRAINT_NAME)"
        " WHERE k.table_schema=DATABASE() AND k.table_name='account_preferences'"
    )
    if (
        actual != expected or not table or table["ENGINE"].lower() != "innodb"
        or [row["COLUMN_NAME"] for row in primary] != ["username"]
        or foreign != [{"COLUMN_NAME": "username", "REFERENCED_TABLE_NAME": "accounts",
                        "REFERENCED_COLUMN_NAME": "username", "DELETE_RULE": "CASCADE"}]
    ):
        raise SchemaVersionError("迁移 6 账号偏好表结构不一致")


_MIGRATION_7_COLUMNS = {
    "title": ("VARCHAR(100) NOT NULL DEFAULT '原有对话'", "varchar(100)", "NO"),
    "updated_at": ("DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)", "datetime(6)", "NO"),
    "summary_text": ("LONGTEXT NULL", "longtext", "YES"),
    "summary_covered_count": ("INT UNSIGNED NOT NULL DEFAULT 0", "int unsigned", "NO"),
    "pinned_at": ("DATETIME(6) NULL", "datetime(6)", "YES"),
    "auto_title_pending": ("TINYINT(1) NOT NULL DEFAULT 0", "tinyint(1)", "NO"),
    "project_id": ("CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NULL", "char(36)", "YES"),
}
_CONVERSATION_COLUMN_SQL = [
    f"ALTER TABLE chat_conversations ADD COLUMN {column} {definition}"
    for column, (definition, _, _) in _MIGRATION_7_COLUMNS.items()
]


_PROJECT_TABLE_SQL = """CREATE TABLE IF NOT EXISTS chat_projects (
      id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY,
      username VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
      name VARCHAR(100) NOT NULL,
      created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
      CONSTRAINT fk_chat_project_account FOREIGN KEY (username) REFERENCES accounts(username) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"""
_PROJECT_FOREIGN_KEY_SQL = (
    "ALTER TABLE chat_conversations ADD CONSTRAINT fk_chat_project"
    " FOREIGN KEY (project_id) REFERENCES chat_projects(id) ON DELETE SET NULL"
)
_CLEAR_PROJECT_PINS_SQL = "UPDATE chat_conversations SET pinned_at=NULL WHERE project_id IS NOT NULL AND pinned_at IS NOT NULL"
_MIGRATION_7_STATEMENTS = [_PROJECT_TABLE_SQL, *_CONVERSATION_COLUMN_SQL, _PROJECT_FOREIGN_KEY_SQL, _CLEAR_PROJECT_PINS_SQL]


def _run_migration_7(db) -> None:
    db.execute(_PROJECT_TABLE_SQL)
    for (column, (_, column_type, nullable)), sql in zip(_MIGRATION_7_COLUMNS.items(), _CONVERSATION_COLUMN_SQL):
        if not _column_exists(db, "chat_conversations", column):
            db.execute(sql)
        actual = db.query_one(
            "SELECT COLUMN_TYPE, IS_NULLABLE FROM information_schema.columns WHERE table_schema=DATABASE()"
            " AND table_name='chat_conversations' AND column_name=%s",
            (column,),
        )
        if not actual or (actual["COLUMN_TYPE"].lower(), actual["IS_NULLABLE"]) != (column_type, nullable):
            raise SchemaVersionError(f"迁移 7 会话列结构不一致：{column}")
    foreign = db.query_one(
        "SELECT DELETE_RULE, REFERENCED_TABLE_NAME FROM information_schema.referential_constraints"
        " WHERE constraint_schema=DATABASE() AND table_name='chat_conversations' AND constraint_name='fk_chat_project'"
    )
    if not foreign:
        db.execute(_PROJECT_FOREIGN_KEY_SQL)
    elif foreign != {"DELETE_RULE": "SET NULL", "REFERENCED_TABLE_NAME": "chat_projects"}:
        raise SchemaVersionError("迁移 7 会话项目外键结构不一致")
    db.execute(_CLEAR_PROJECT_PINS_SQL)


# (版本, 名称, 执行函数, 校验输入)。校验输入是对该迁移全部 SQL 文本的
# 规范化列表，保证同一迁移在任何环境校验值一致。
MIGRATIONS: list[tuple[int, str, Callable, list[str]]] = [
    (1, "base_tables", lambda db: _run_statements(db, _MIGRATION_1_STATEMENTS), _MIGRATION_1_STATEMENTS),
    (2, "imported_flags_and_exact_ids", _run_migration_2, [sql for sql, _ in _MIGRATION_2_STEPS]),
    (3, "backfill_imported_flags", lambda db: _run_statements(db, _MIGRATION_3_STATEMENTS), _MIGRATION_3_STATEMENTS),
    (4, "chat_persistence", _run_migration_4, _MIGRATION_4_STATEMENTS),
    (5, "durable_call_accounting", _run_migration_5, _MIGRATION_5_STATEMENTS),
    (6, "account_preferences", _run_migration_6, _MIGRATION_6_STATEMENTS),
    (7, "multiple_conversations", _run_migration_7, _MIGRATION_7_STATEMENTS),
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
    if current != MAX_SCHEMA_VERSION or set(applied) != {entry[0] for entry in MIGRATIONS}:
        raise SchemaVersionError(
            f"数据库结构版本（{current}）与代码要求（{MAX_SCHEMA_VERSION}）不一致，"
            "请运行：python -m core.db_cli migrate"
        )
    return current
