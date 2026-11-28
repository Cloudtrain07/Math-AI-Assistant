# -*- coding: utf-8 -*-
"""真实 MySQL 集成测试：版本化迁移（空库初始化 / 重复执行 / 中断恢复 /
漂移检测 / v1→v2 原地升级 / 只读版本检查）。

表按职责验收：schema_migrations、accounts、login_sessions、model_calls、
question_events、account_usage_daily、global_usage_daily。
"""

from pathlib import Path

import pytest

from core.db import migrations
from core.db.errors import SchemaVersionError
from db_support import db_database, mysql_params  # noqa: F401  (pytest fixture 注册)

EXPECTED_TABLES = {
    "account_preferences",
    "model_call_journal",
    "chat_conversations",
    "chat_projects",
    "chat_images",
    "chat_active_images",
    "chat_messages",
    "schema_migrations",
    "accounts",
    "login_sessions",
    "model_calls",
    "question_events",
    "account_usage_daily",
    "global_usage_daily",
}


def _table_names(db) -> set[str]:
    rows = db.query_all(
        "SELECT table_name FROM information_schema.tables"
        " WHERE table_schema = DATABASE()"
    )
    names = set()
    for row in rows:
        value = row.get("table_name") or row.get("TABLE_NAME")
        names.add(str(value).lower())
    return names


def _columns_of(db, table: str) -> dict[str, dict]:
    rows = db.query_all(
        "SELECT COLUMN_NAME, COLLATION_NAME FROM information_schema.columns"
        " WHERE table_schema = DATABASE() AND table_name = %s",
        (table,),
    )
    return {
        str(r["COLUMN_NAME"]).lower(): {"collation": r["COLLATION_NAME"]}
        for r in rows
    }


# 固定删表顺序：子表（外键引用方）先删，父表最后——无序集合迭代曾导致
# 先删 accounts 时仍被 login_sessions 外键引用（MySQL 3730）而随机失败
_DROP_ORDER = (
    "account_preferences",
    "model_call_journal",
    "chat_messages",
    "chat_active_images",
    "chat_images",
    "chat_conversations",
    "chat_projects",
    "login_sessions",
    "model_calls",
    "question_events",
    "account_usage_daily",
    "global_usage_daily",
    "accounts",
)


def _reset_to_v1_only(db) -> None:
    """重建为“只有 v1”的库：应用 v1 语句并记录 v1 版本行（模拟历史部署）。"""
    db.execute("DELETE FROM schema_migrations")
    for table in _DROP_ORDER:
        db.execute(f"DROP TABLE IF EXISTS {table}")
    migrations._run_statements(db, migrations.MIGRATIONS[0][3])
    db.execute(
        "INSERT INTO schema_migrations (version, name, checksum, applied_at)"
        " VALUES (1, 'base_tables', %s, UTC_TIMESTAMP())",
        (migrations._checksum(migrations.MIGRATIONS[0][3]),),
    )


def test_empty_db_migration_applies_all_versions(db_database):
    """空库初始化：迁移到最新版本，v1/v2/v3 校验记录与 v2/v3 结构到位。"""
    applied = migrations._load_applied(db_database)
    assert set(applied) == {1, 2, 3, 4, 5, 6, 7}
    assert migrations.MAX_SCHEMA_VERSION == 7
    assert applied[1]["checksum"] == migrations._checksum(migrations.MIGRATIONS[0][3])
    assert applied[2]["checksum"] == migrations._checksum(migrations.MIGRATIONS[1][3])
    assert applied[3]["checksum"] == migrations._checksum(migrations.MIGRATIONS[2][3])
    assert _table_names(db_database) == EXPECTED_TABLES
    acct_cols = _columns_of(db_database, "account_usage_daily")
    assert "tokens_base_imported" in acct_cols
    assert acct_cols["account"]["collation"] == "utf8mb4_bin"
    global_cols = _columns_of(db_database, "global_usage_daily")
    assert {
        "tokens_base_imported",
        "logins_base_imported",
        "questions_base_imported",
    } <= set(global_cols)
    assert (
        _columns_of(db_database, "accounts")["username"]["collation"] == "utf8mb4_bin"
    )
    # 存储引擎为 InnoDB（事务/行锁前提）
    engine_rows = db_database.query_all(
        "SELECT table_name AS name, engine FROM information_schema.tables"
        " WHERE table_schema = DATABASE()"
    )
    engines = {}
    for row in engine_rows:
        normalized = {str(k).lower(): v for k, v in row.items()}
        engines[str(normalized["name"]).lower()] = str(normalized["engine"]).lower()
    assert all(engine == "innodb" for engine in engines.values())


def test_run_migrations_returns_newly_applied_versions(db_database):
    """迁移反馈：空库首次 migrate 返回 [1, 2, 3]；重复执行返回空列表。"""
    db_database.execute("DELETE FROM schema_migrations")
    for table in _DROP_ORDER:
        db_database.execute(f"DROP TABLE IF EXISTS {table}")
    newly = migrations.run_migrations(db_database)
    assert newly == [1, 2, 3, 4, 5, 6, 7]
    again = migrations.run_migrations(db_database)
    assert again == []


def test_repeat_migration_is_idempotent(db_database):
    before = migrations._load_applied(db_database)
    result = migrations.run_migrations(db_database)
    assert result == []
    assert migrations._load_applied(db_database) == before
    assert _table_names(db_database) == EXPECTED_TABLES


def test_migration_detects_script_drift(db_database):
    # 手工篡改已记录校验值 → 再次迁移必须报结构漂移，不猜测意图
    db_database.execute(
        "UPDATE schema_migrations SET checksum = %s WHERE version = %s",
        ("0" * 64, migrations.MAX_SCHEMA_VERSION),
    )
    with pytest.raises(SchemaVersionError, match="校验值不一致"):
        migrations.run_migrations(db_database)


def _drop_later_conversation_columns(db):
    db.execute("ALTER TABLE chat_conversations DROP FOREIGN KEY fk_chat_project, DROP COLUMN project_id")
    db.execute("DROP TABLE chat_projects")
    db.execute(
        "ALTER TABLE chat_conversations DROP COLUMN title, DROP COLUMN updated_at,"
        " DROP COLUMN summary_text, DROP COLUMN summary_covered_count, DROP COLUMN pinned_at, DROP COLUMN auto_title_pending"
    )


def test_migration_recovers_after_interrupted_version_record(db_database):
    """中断恢复：DDL 已执行、版本行丢失（隐式提交窗口）→ 重跑补齐记录。"""
    _drop_later_conversation_columns(db_database)
    db_database.execute("DELETE FROM schema_migrations")
    assert migrations._load_applied(db_database) == {}
    migrations.run_migrations(db_database)
    applied = migrations._load_applied(db_database)
    assert set(applied) == {1, 2, 3, 4, 5, 6, 7}
    assert applied[2]["checksum"] == migrations._checksum(migrations.MIGRATIONS[1][3])
    assert applied[3]["checksum"] == migrations._checksum(migrations.MIGRATIONS[2][3])
    assert _table_names(db_database) == EXPECTED_TABLES
    assert "tokens_base_imported" in _columns_of(db_database, "account_usage_daily")


def test_in_place_upgrade_from_v1(db_database):
    """从 v1 原地升级：v1 脚本与校验记录保留，v2 补标记列并转换排序规则。"""
    _reset_to_v1_only(db_database)
    # v1 形态：无标记列、账号列大小写不敏感（CI 排序）
    assert "tokens_base_imported" not in _columns_of(db_database, "account_usage_daily")
    assert (
        _columns_of(db_database, "accounts")["username"]["collation"] != "utf8mb4_bin"
    )
    # v1 下已有数据：'Ada' 在 CI 排序中占住 'ada' 的主键位置
    db_database.execute(
        "INSERT INTO accounts (username, display_name, level, enabled,"
        " password_hash, created_at, updated_at)"
        " VALUES ('Ada', '老名字', '高中', 1, 'x', UTC_TIMESTAMP(), UTC_TIMESTAMP())"
    )
    # 原地升级：应用 v2+v3，v1/v2 校验记录保持
    newly = migrations.run_migrations(db_database)
    assert newly == [2, 3, 4, 5, 6, 7]
    applied = migrations._load_applied(db_database)
    assert applied[1]["checksum"] == migrations._checksum(migrations.MIGRATIONS[0][3])
    assert applied[2]["checksum"] == migrations._checksum(migrations.MIGRATIONS[1][3])
    # 升级后：标记列与精确匹配排序到位，既有数据保留
    assert "tokens_base_imported" in _columns_of(db_database, "account_usage_daily")
    assert (
        _columns_of(db_database, "accounts")["username"]["collation"] == "utf8mb4_bin"
    )
    row = db_database.query_one(
        "SELECT display_name FROM accounts WHERE username = 'Ada'"
    )
    assert row["display_name"] == "老名字"


def test_upgrade_backfills_confirmable_v1_bases(db_database):
    """v1 基数升级：base>0 确证为已导入（回填标记），零值如实保留未导入。"""
    _reset_to_v1_only(db_database)
    db = db_database
    # v1 形态：无标记列。写入 v1 已导入基数 100（账号+全局+登录）与业务
    # 增量 30（业务只写 *_inc），另有一行从未导入的零值
    db.execute("INSERT INTO account_usage_daily (event_date, account, tokens_base)"
               " VALUES ('2026-01-10', 'hist1', 100)")
    db.execute("INSERT INTO account_usage_daily (event_date, account)"
               " VALUES ('2026-01-10', 'hist0')")
    db.execute("INSERT INTO global_usage_daily (event_date, tokens_base, logins_base)"
               " VALUES ('2026-01-10', 100, 3)")
    db.execute("UPDATE account_usage_daily SET tokens_inc = 30"
               " WHERE event_date = '2026-01-10' AND account = 'hist1'")
    newly = migrations.run_migrations(db_database)
    assert newly == [2, 3, 4, 5, 6, 7]
    # 可确认的基数：标记回填为已导入；数字与增量原样保留
    row = db.query_one(
        "SELECT tokens_base, tokens_inc, tokens_base_imported"
        " FROM account_usage_daily WHERE event_date = '2026-01-10' AND account = 'hist1'"
    )
    assert (int(row["tokens_base"]), int(row["tokens_inc"]),
            int(row["tokens_base_imported"])) == (100, 30, 1)
    g_row = db.query_one(
        "SELECT tokens_base, logins_base, tokens_base_imported, logins_base_imported"
        " FROM global_usage_daily WHERE event_date = '2026-01-10'"
    )
    assert int(g_row["tokens_base"]) == 100 and int(g_row["logins_base"]) == 3
    assert int(g_row["tokens_base_imported"]) == 1
    assert int(g_row["logins_base_imported"]) == 1
    # v1 零值无法确认来源：如实保留未导入（标记仍 0）
    zero_row = db.query_one(
        "SELECT tokens_base, tokens_base_imported"
        " FROM account_usage_daily WHERE event_date = '2026-01-10' AND account = 'hist0'"
    )
    assert int(zero_row["tokens_base"]) == 0
    assert int(zero_row["tokens_base_imported"]) == 0


def test_upgraded_v1_base_conflicting_import_rolls_back(db_database):
    """v1 已导入基数升级后再导入冲突快照：整体回滚，基数与增量不动。"""
    _reset_to_v1_only(db_database)
    db = db_database
    db.execute("INSERT INTO account_usage_daily (event_date, account, tokens_base)"
               " VALUES ('2026-01-10', 'hist1', 100)")
    db.execute("UPDATE account_usage_daily SET tokens_inc = 30"
               " WHERE event_date = '2026-01-10' AND account = 'hist1'")
    db.execute("INSERT INTO global_usage_daily (event_date, tokens_base, logins_base,"
               " questions_base) VALUES ('2026-01-10', 100, 3, 2)")
    migrations.run_migrations(db_database)  # v2 + v3（v3 回填标记）

    from core.db.importer import ImportConflictError, apply_import

    source = _write_source(
        {"2026-01-10": {"hist1": 25, "__total__": 25, "__logins__": 1, "__questions__": 1}}
    )
    with pytest.raises(ImportConflictError) as excinfo:
        apply_import(db_database, str(source))
    assert excinfo.value.report.conflicts
    # 基数与增量都不被改写
    row = db.query_one(
        "SELECT tokens_base, tokens_inc, tokens_base_imported"
        " FROM account_usage_daily WHERE event_date = '2026-01-10' AND account = 'hist1'"
    )
    assert (int(row["tokens_base"]), int(row["tokens_inc"]),
            int(row["tokens_base_imported"])) == (100, 30, 1)
    g_row = db.query_one(
        "SELECT tokens_base, logins_base, logins_base_imported,"
        " questions_base, questions_base_imported"
        " FROM global_usage_daily WHERE event_date = '2026-01-10'"
    )
    assert (int(g_row["tokens_base"]), int(g_row["logins_base"]),
            int(g_row["questions_base"])) == (100, 3, 2)
    assert (int(g_row["logins_base_imported"]),
            int(g_row["questions_base_imported"])) == (1, 1)


def _write_source(usage: dict) -> str:
    import json
    import tempfile

    source_dir = Path(tempfile.mkdtemp(prefix="maa-import-src-"))
    (source_dir / "accounts.json").write_text("[]", encoding="utf-8")
    (source_dir / "usage_daily.json").write_text(
        json.dumps(usage, ensure_ascii=False), encoding="utf-8"
    )
    return str(source_dir)


def test_check_schema_requires_migration_on_empty_db(db_database):
    _drop_later_conversation_columns(db_database)
    db_database.execute("DELETE FROM schema_migrations")
    with pytest.raises(SchemaVersionError, match="core.db_cli migrate"):
        migrations.check_schema(db_database)
    migrations.run_migrations(db_database)
    assert migrations.check_schema(db_database) == migrations.MAX_SCHEMA_VERSION


def test_check_schema_is_read_only(db_database):
    """版本检查只读：schema_migrations 表不存在时只报错，不创建任何表。"""
    db_database.execute("DROP TABLE schema_migrations")
    tables_before = _table_names(db_database)
    with pytest.raises(SchemaVersionError, match="尚未初始化"):
        migrations.check_schema(db_database)
    assert _table_names(db_database) == tables_before  # 未新建任何表


def test_check_schema_rejects_stale_version(db_database):
    """版本落后（缺最新迁移）的库连当前代码：报迁移指引。"""
    db_database.execute("DELETE FROM schema_migrations WHERE version = 3")
    with pytest.raises(SchemaVersionError, match="core.db_cli migrate"):
        migrations.check_schema(db_database)


def test_v4_interrupted_migration_rejects_incompatible_existing_table(db_database):
    db_database.execute("DELETE FROM schema_migrations WHERE version>=4")
    db_database.execute("ALTER TABLE chat_images MODIFY data LONGBLOB NOT NULL")
    with pytest.raises(SchemaVersionError, match="表结构不一致"):
        migrations.run_migrations(db_database)
    assert 4 not in migrations._load_applied(db_database)


def test_v4_interrupted_migration_rejects_wrong_foreign_key(db_database):
    db_database.execute("DELETE FROM schema_migrations WHERE version>=4")
    db_database.execute("ALTER TABLE chat_messages DROP FOREIGN KEY fk_chat_message_image")
    with pytest.raises(SchemaVersionError, match="表结构不一致"):
        migrations.run_migrations(db_database)
    assert 4 not in migrations._load_applied(db_database)


def test_v5_upgrade_preserves_existing_events_and_detects_drift(db_database, monkeypatch):
    _reset_to_v1_only(db_database)
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:4])
        assert migrations.run_migrations(db_database) == [2, 3, 4]
    assert "turn_id" not in _columns_of(db_database, "question_events")
    assert "turn_id" not in _columns_of(db_database, "model_calls")
    db_database.execute("INSERT INTO question_events (account,event_date,created_at) VALUES ('old','2026-01-01',UTC_TIMESTAMP())")
    db_database.execute(
        "INSERT INTO model_calls (call_id,account,call_type,total_tokens,usage_source,status,event_date,created_at) "
        "VALUES ('old-call','old','answer',42,'api_reported','completed','2026-01-01',UTC_TIMESTAMP())"
    )
    before = {i: migrations._load_applied(db_database)[i]['checksum'] for i in range(1, 5)}
    assert migrations.run_migrations(db_database) == [5, 6, 7]
    assert {i: migrations._load_applied(db_database)[i]['checksum'] for i in range(1, 5)} == before
    assert db_database.query_one("SELECT turn_id FROM question_events WHERE account='old'")['turn_id'] is None
    assert db_database.query_one("SELECT turn_id,total_tokens FROM model_calls WHERE call_id='old-call'") == {
        "turn_id": None, "total_tokens": 42,
    }
    assert migrations.run_migrations(db_database) == []
    db_database.execute("DELETE FROM schema_migrations WHERE version>=5")
    db_database.execute("ALTER TABLE model_call_journal MODIFY total_tokens BIGINT NULL")
    with pytest.raises(SchemaVersionError, match="日志表结构不一致"):
        migrations.run_migrations(db_database)
    assert 5 not in migrations._load_applied(db_database)

def test_v6_resumes_existing_ddl_and_rejects_incompatible_structure(db_database):
    db_database.execute("DELETE FROM schema_migrations WHERE version>=6")
    assert migrations.run_migrations(db_database) == [6, 7]
    assert migrations.run_migrations(db_database) == []

    db_database.execute("DELETE FROM schema_migrations WHERE version>=6")
    db_database.execute("ALTER TABLE account_preferences MODIFY updated_at DATETIME NOT NULL")
    with pytest.raises(SchemaVersionError, match="账号偏好表结构不一致"):
        migrations.run_migrations(db_database)
    assert 6 not in migrations._load_applied(db_database)
