# -*- coding: utf-8 -*-
"""真实 MySQL 集成测试：旧 JSON 数据导入与逐日对账。

覆盖：有/无 __total__、显式全局值与账号合计不同、__logins__/__questions__
全局次数、历史账号名保留在日账、旧密码哈希后原密码可登录、二次导入幂等
（不重复加账、保留 MySQL 密码资料与新业务增量）、基数冲突整体回滚；
“已导入 0”与“尚未导入”可区分：0→非零、非零→0 均为冲突回滚；库中已有
实时增量但尚未导入历史时正常补写基数并保留增量。
"""

import datetime
import json
from pathlib import Path

import pytest

from core.db import accounts_store
from core.db.importer import (
    ACTION_CONFLICT,
    ACTION_MATCH,
    ACTION_WRITE,
    ImportConflictError,
    ImportSourceError,
    apply_import,
    reconcile_readonly,
)
from core.db.passwords import verify_password
from core.db.sessions_store import login_and_create_session
from core.db.usage_store import DbUsageStore
from db_support import db_database, mysql_params  # noqa: F401  (pytest fixture 注册)

TODAY = datetime.date.today().isoformat()


def _write_source(tmp_path, accounts, usage) -> str:
    source = Path(tmp_path) / "source"
    source.mkdir(parents=True, exist_ok=True)
    if accounts == "not-a-list":
        (source / "accounts.json").write_text('"not-a-list"', encoding="utf-8")
    else:
        (source / "accounts.json").write_text(
            json.dumps(accounts, ensure_ascii=False), encoding="utf-8"
        )
    (source / "usage_daily.json").write_text(
        json.dumps(usage, ensure_ascii=False), encoding="utf-8"
    )
    return str(source)


def _store(db) -> DbUsageStore:
    return DbUsageStore(db)


def _day_actions(report, date: str) -> dict[str, str]:
    """按 label 取该日各核对项的动作（含 key 的账号项带账号名）。"""
    for day in report.day_details:
        if day["date"] == date:
            return {item["label"]: item["action"] for item in day["items"]}
    return {}


def _item(report, date: str, label: str) -> dict | None:
    for day in report.day_details:
        if day["date"] == date:
            for item in day["items"]:
                if item["label"] == label:
                    return item
    return None


def test_import_reconciles_four_stats_with_and_without_total(db_database, tmp_path):
    """逐日对账四项历史统计：有/无 __total__、全局次数；报告含一致日期。"""
    source = _write_source(
        tmp_path,
        [{"username": "hist1", "password": "old-pw-1", "display_name": "历史一", "level": "高中", "enabled": True}],
        {
            "2026-01-10": {"hist1": 100, "hist2": 50, "__total__": 150, "__logins__": 3, "__questions__": 2},
            "2026-01-11": {"hist1": 80, "__logins__": 1},
        },
    )
    report = apply_import(db_database, source)
    assert report.ok
    assert _day_actions(report, "2026-01-10") == {
        "账号用量 hist1": ACTION_WRITE,
        "账号用量 hist2": ACTION_WRITE,
        "全局用量": ACTION_WRITE,
        "登录": ACTION_WRITE,
        "提问": ACTION_WRITE,
    }
    assert _day_actions(report, "2026-01-11")["提问"] == "absent"  # 未提供：不核对不写入
    store = _store(db_database)
    # 有 __total__：显式值；无 __total__：按旧逻辑用账号合计
    assert store.get_total("2026-01-10") == 150
    assert store.get_total("2026-01-11") == 80
    assert store.get_used("2026-01-10", "hist1") == 100
    assert store.get_used("2026-01-10", "hist2") == 50
    assert store.get_logins("2026-01-10") == 3
    assert store.get_questions("2026-01-10") == 2
    assert store.get_logins("2026-01-11") == 1
    assert store.get_questions("2026-01-11") == 0
    # 旧密码转换为哈希后原密码可登录
    row = accounts_store.get_account(db_database, "hist1")
    assert verify_password("old-pw-1", row["password_hash"])
    assert login_and_create_session(db_database, "hist1", "old-pw-1") is not None


def test_import_explicit_total_differs_from_account_sum(db_database, tmp_path):
    """显式全局值与账号合计不同：保留原值并列出差异，不分摊给账号。"""
    source = _write_source(
        tmp_path,
        [],
        {"2026-02-01": {"hist1": 200, "__total__": 500, "__logins__": 2, "__questions__": 1}},
    )
    report = reconcile_readonly(db_database, source)
    assert report.ok and report.global_diffs == [
        {"date": "2026-02-01", "explicit": 500, "account_sum": 200, "diff": 300}
    ]
    item = _item(report, "2026-02-01", "全局用量")
    assert item["source"] == 500 and item["target_imported"] is False
    assert item["action"] == ACTION_WRITE  # 预览标明预计写入项
    report = apply_import(db_database, source)
    assert report.ok
    store = _store(db_database)
    assert store.get_total("2026-02-01") == 500  # 保留显式值
    assert store.get_used("2026-02-01", "hist1") == 200  # 账号原值，不分摊


def test_import_keeps_usage_only_history_names(db_database, tmp_path):
    """只存在用量的历史账号名也保留在日账中（不再有对应账号资料）。"""
    source = _write_source(tmp_path, [], {"2026-03-01": {"gone-user": 77, "__total__": 77}})
    report = apply_import(db_database, source)
    assert report.ok
    store = _store(db_database)
    assert store.get_used("2026-03-01", "gone-user") == 77
    assert store.get_total("2026-03-01") == 77
    assert accounts_store.get_account(db_database, "gone-user") is None


def test_second_import_is_idempotent_and_preserves_new_business(db_database, tmp_path):
    """二次导入不重复加账：保留首次导入后的新业务记录与 MySQL 密码。"""
    accounts = [{"username": "hist1", "password": "old-pw-1", "display_name": "历史一", "level": "高中", "enabled": True}]
    usage = {"2026-01-10": {"hist1": 100, "__total__": 100, "__logins__": 3, "__questions__": 2}}
    source = _write_source(tmp_path, accounts, usage)

    first = apply_import(db_database, source)
    assert first.ok and _item(first, "2026-01-10", "账号用量 hist1")["action"] == ACTION_WRITE

    # 首次导入后：修改密码 + 产生新业务（登录/提问/调用各一次）
    assert reset_and_login(db_database, "hist1")
    store = _store(db_database)
    store.add_question(TODAY, "hist1")
    from core.call_accounting import CallRecord, STATUS_COMPLETED, USAGE_SOURCE_API

    record = CallRecord(
        call_id="11111111-1111-1111-1111-111111111111",
        call_type="answer",
        account="hist1",
        event_date=TODAY,
        total_tokens=380,
        usage_source=USAGE_SOURCE_API,
        status=STATUS_COMPLETED,
    )
    store.settle_turn(TODAY, "hist1", [record])

    # 二次导入同一份数据：逐项一致命中、不重复加账、新业务保留、密码保持 MySQL 现值
    second = apply_import(db_database, source)
    assert second.ok
    assert second.accounts_created == []
    assert second.accounts_kept == ["hist1"]
    assert _day_actions(second, "2026-01-10") == {
        "账号用量 hist1": ACTION_MATCH,
        "全局用量": ACTION_MATCH,
        "登录": ACTION_MATCH,
        "提问": ACTION_MATCH,
    }
    assert store.get_total("2026-01-10") == 100
    assert store.get_used("2026-01-10", "hist1") == 100
    assert store.get_logins("2026-01-10") == 3
    assert store.get_questions("2026-01-10") == 2
    # 新业务（今天）完整保留
    assert store.get_used(TODAY, "hist1") == 380
    assert store.count_calls(TODAY) == 1
    assert store.get_questions(TODAY) == 1
    assert login_and_create_session(db_database, "hist1", "new-pw") is not None
    assert login_and_create_session(db_database, "hist1", "old-pw-1") is None


def reset_and_login(db, username: str) -> bool:
    from core.db.sessions_store import reset_password_and_revoke_sessions

    return reset_password_and_revoke_sessions(db, username, "new-pw")


def test_imported_zero_then_nonzero_is_conflict_and_rolls_back(db_database, tmp_path):
    """已导入显式 0 后再导入 25：基数冲突，整次导入回滚（区分 0 与未导入）。"""
    zero_source = _write_source(tmp_path, [], {"2026-05-01": {"hist1": 0, "__total__": 0}})
    first = apply_import(db_database, zero_source)
    assert first.ok
    row = db_database.query_one(
        "SELECT tokens_base, tokens_base_imported FROM account_usage_daily"
        " WHERE event_date = '2026-05-01' AND account = 'hist1'"
    )
    assert int(row["tokens_base"]) == 0 and int(row["tokens_base_imported"]) == 1

    # 库中先有实时增量（导入后真实使用），确保回滚后增量保留
    store = _store(db_database)
    from core.call_accounting import CallRecord, STATUS_COMPLETED, USAGE_SOURCE_API

    record = CallRecord(
        call_id="33333333-3333-3333-3333-333333333333",
        call_type="answer",
        account="hist1",
        event_date="2026-05-01",
        total_tokens=30,
        usage_source=USAGE_SOURCE_API,
        status=STATUS_COMPLETED,
    )
    store.settle_turn("2026-05-01", "hist1", [record])
    assert store.get_used("2026-05-01", "hist1") == 30

    nonzero_source = _write_source(tmp_path, [], {"2026-05-01": {"hist1": 25, "__total__": 25}})
    with pytest.raises(ImportConflictError) as excinfo:
        apply_import(db_database, nonzero_source)
    report = excinfo.value.report
    assert _item(report, "2026-05-01", "账号用量 hist1")["action"] == ACTION_CONFLICT
    assert _item(report, "2026-05-01", "全局用量")["action"] == ACTION_CONFLICT
    # 整体回滚：基数保持 0（未被 25 改写）、实时增量 30 保留
    row = db_database.query_one(
        "SELECT tokens_base, tokens_base_imported FROM account_usage_daily"
        " WHERE event_date = '2026-05-01' AND account = 'hist1'"
    )
    assert int(row["tokens_base"]) == 0 and int(row["tokens_base_imported"]) == 1
    assert store.get_used("2026-05-01", "hist1") == 30
    assert store.get_total("2026-05-01") == 30


def test_imported_nonzero_then_zero_is_conflict(db_database, tmp_path):
    """已导入非零后再导入 0：同样冲突回滚（双向都不允许改写历史基数）。"""
    source_100 = _write_source(tmp_path, [], {"2026-06-01": {"hist1": 100, "__total__": 100}})
    assert apply_import(db_database, source_100).ok
    source_0 = _write_source(tmp_path, [], {"2026-06-01": {"hist1": 0, "__total__": 0}})
    with pytest.raises(ImportConflictError):
        apply_import(db_database, source_0)
    assert _store(db_database).get_total("2026-06-01") == 100


def test_import_fills_base_when_realtime_inc_exists_without_import(db_database, tmp_path):
    """库中已有实时增量但历史尚未导入：补写基数并置标记，增量原样保留。"""
    store = _store(db_database)
    from core.call_accounting import CallRecord, STATUS_COMPLETED, USAGE_SOURCE_API

    record = CallRecord(
        call_id="44444444-4444-4444-4444-444444444444",
        call_type="answer",
        account="hist1",
        event_date="2026-07-01",
        total_tokens=60,
        usage_source=USAGE_SOURCE_API,
        status=STATUS_COMPLETED,
    )
    store.settle_turn("2026-07-01", "hist1", [record])
    assert store.get_total("2026-07-01") == 60  # 仅增量

    source = _write_source(
        tmp_path, [], {"2026-07-01": {"hist1": 40, "__total__": 40, "__logins__": 5}}
    )
    report = apply_import(db_database, source)
    assert report.ok
    item = _item(report, "2026-07-01", "账号用量 hist1")
    assert item["action"] == ACTION_WRITE and item["target"] == 0  # 原基数为 0（未导入）
    row = db_database.query_one(
        "SELECT tokens_base, tokens_base_imported FROM account_usage_daily"
        " WHERE event_date = '2026-07-01' AND account = 'hist1'"
    )
    assert int(row["tokens_base"]) == 40 and int(row["tokens_base_imported"]) == 1
    g_row = db_database.query_one(
        "SELECT tokens_base, logins_base, logins_base_imported FROM global_usage_daily"
        " WHERE event_date = '2026-07-01'"
    )
    assert int(g_row["tokens_base"]) == 40 and int(g_row["logins_base"]) == 5
    assert int(g_row["logins_base_imported"]) == 1
    # 合并统计：基数 40 + 增量 60
    assert store.get_used("2026-07-01", "hist1") == 100
    assert store.get_total("2026-07-01") == 100
    assert store.get_logins("2026-07-01") == 5

    # 重复导入同一份数据：全部一致命中
    again = apply_import(db_database, source)
    assert again.ok
    assert _day_actions(again, "2026-07-01") == {
        "账号用量 hist1": ACTION_MATCH,
        "全局用量": ACTION_MATCH,
        "登录": ACTION_MATCH,
        "提问": "absent",
    }
    assert store.get_total("2026-07-01") == 100  # 不重复加账


def test_import_conflict_rolls_back_entirely(db_database, tmp_path):
    """历史基数冲突：明确报告并整体回滚（含本批账号创建）。"""
    source_a = _write_source(tmp_path, [], {"2026-04-01": {"hist1": 100, "__total__": 100}})
    assert apply_import(db_database, source_a).ok
    # 产生新业务增量（模拟首次导入后真实使用）
    store = _store(db_database)
    from core.call_accounting import CallRecord, STATUS_COMPLETED, USAGE_SOURCE_API

    record = CallRecord(
        call_id="22222222-2222-2222-2222-222222222222",
        call_type="answer",
        account="hist1",
        event_date="2026-04-01",
        total_tokens=30,
        usage_source=USAGE_SOURCE_API,
        status=STATUS_COMPLETED,
    )
    store.settle_turn("2026-04-01", "hist1", [record])
    assert store.get_total("2026-04-01") == 130

    # 冲突导入：同日同账号给了不同基数，还夹带一个新账号
    source_b = _write_source(
        tmp_path,
        [{"username": "newcomer", "password": "pw-x", "display_name": "新人", "level": "高中", "enabled": True}],
        {"2026-04-01": {"hist1": 999, "__total__": 999}},
    )
    with pytest.raises(ImportConflictError) as excinfo:
        apply_import(db_database, source_b)
    report = excinfo.value.report
    assert not report.ok
    assert any(
        c["kind"] == "账号用量 hist1" and c["source"] == 999 and c["target"] == 100
        for c in report.conflicts
    )
    # 整体回滚：基数回到 100（未被 999 覆盖）、新业务增量 30 保留、新账号未创建
    base_row = db_database.query_one(
        "SELECT tokens_base FROM account_usage_daily"
        " WHERE event_date = '2026-04-01' AND account = 'hist1'"
    )
    assert int(base_row["tokens_base"]) == 100
    assert store.get_used("2026-04-01", "hist1") == 130  # 基数 100 + 增量 30
    assert store.get_total("2026-04-01") == 130
    assert accounts_store.get_account(db_database, "newcomer") is None


def test_dry_run_writes_nothing(db_database, tmp_path):
    source = _write_source(
        tmp_path,
        [{"username": "hist1", "password": "pw", "display_name": "x", "level": "高中", "enabled": True}],
        {"2026-05-01": {"hist1": 10, "__logins__": 1}},
    )
    report = reconcile_readonly(db_database, source)
    assert report.ok and report.dry_run
    assert accounts_store.get_account(db_database, "hist1") is None
    assert _store(db_database).get_total("2026-05-01") == 0
    # 预览标明预计写入项
    assert _item(report, "2026-05-01", "账号用量 hist1")["action"] == ACTION_WRITE
    assert "预计写入基数日期 1 天" in report.render()


def test_report_lists_consistent_dates_with_source_and_target(db_database, tmp_path):
    """对账报告逐日列出源值、目标历史基数和差异，包含一致的日期。"""
    source_first = _write_source(tmp_path, [], {"2026-08-01": {"hist1": 100, "__total__": 100, "__logins__": 2}})
    assert apply_import(db_database, source_first).ok
    report = apply_import(db_database, source_first)
    rendered = report.render()
    # 一致日期也在报告中逐项列出（源值→目标基数 [一致]）
    assert "2026-08-01" in rendered
    assert "账号用量 hist1 100→100 [一致]" in rendered
    assert "全局用量 100→100 [一致]" in rendered
    assert "登录 2→2 [一致]" in rendered


def test_import_source_errors_are_explicit(db_database, tmp_path):
    missing = tmp_path / "empty"
    missing.mkdir()
    with pytest.raises(ImportSourceError, match="accounts.json"):
        reconcile_readonly(db_database, str(missing))
    bad = _write_source(tmp_path, "not-a-list", {})
    with pytest.raises(ImportSourceError, match="数组"):
        reconcile_readonly(db_database, str(bad))


def test_concurrent_imports_conflict_exactly_one_commits(db_database):
    """并发导入同日不同基数：只有一个事务提交，另一个报告冲突整体回滚。"""
    import threading

    from core.call_accounting import CallRecord, STATUS_COMPLETED, USAGE_SOURCE_API
    from core.db.importer import ImportConflictError, apply_import

    store = _store(db_database)
    # 同日先有实时增量 30（两个导入源都未包含它，验证回滚后保留）
    record = CallRecord(
        call_id="55555555-5555-5555-5555-555555555555",
        call_type="answer",
        account="hist1",
        event_date="2026-09-01",
        total_tokens=30,
        usage_source=USAGE_SOURCE_API,
        status=STATUS_COMPLETED,
    )
    store.settle_turn("2026-09-01", "hist1", [record])

    source_70 = _write_source(_scratch_dir(), [], {"2026-09-01": {"hist1": 70, "__total__": 70}})
    source_90 = _write_source(_scratch_dir(), [], {"2026-09-01": {"hist1": 90, "__total__": 90}})

    outcomes: dict[str, str] = {}
    errors: list[str] = []

    def _run(name: str, source: str) -> None:
        try:
            apply_import(db_database, source)
            outcomes[name] = "committed"
        except ImportConflictError:
            outcomes[name] = "conflict"
        except Exception as exc:  # pragma: no cover
            errors.append(f"{name}: {type(exc).__name__}: {exc}")

    threads = [
        threading.Thread(target=_run, args=("t70", source_70)),
        threading.Thread(target=_run, args=("t90", source_90)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == [], f"并发导入出现意外异常：{errors}"
    # 恰好一个提交、一个冲突
    assert sorted(outcomes.values()) == ["committed", "conflict"], outcomes
    winner = "t70" if outcomes["t70"] == "committed" else "t90"
    expected_base = 70 if winner == "t70" else 90
    # 最终基数是提交方的源值，且不得覆盖实时增量
    assert store.get_used("2026-09-01", "hist1") == expected_base + 30
    assert store.get_total("2026-09-01") == expected_base + 30
    row = db_database.query_one(
        "SELECT tokens_base, tokens_base_imported FROM account_usage_daily"
        " WHERE event_date = '2026-09-01' AND account = 'hist1'"
    )
    assert int(row["tokens_base"]) == expected_base
    assert int(row["tokens_base_imported"]) == 1


_SCRATCH_ROOT: str | None = None


def _scratch_dir() -> str:
    """并发测试共用的临时源目录根（每次调用一个独立子目录）。"""
    import os
    import tempfile
    import uuid

    global _SCRATCH_ROOT
    if _SCRATCH_ROOT is None:
        _SCRATCH_ROOT = tempfile.mkdtemp(prefix="maa-concurrent-")
    subdir = os.path.join(_SCRATCH_ROOT, uuid.uuid4().hex[:8])
    os.makedirs(subdir, exist_ok=True)
    return subdir
