# -*- coding: utf-8 -*-
"""真实 MySQL 集成测试：模型调用明细与每日记账口径。

覆盖：明细+账号/全局日账同一事务、call_id 幂等（重复提交只记一笔）、
失败/取消请求保留明细（token NULL）、明细写入后汇总失败整笔回滚、
两账号并发记账、提问事件、中止补记不动日账。
"""

import datetime
import threading

import pytest

from core.call_accounting import (
    CallRecord,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    USAGE_SOURCE_API,
    USAGE_SOURCE_ESTIMATED,
    USAGE_SOURCE_UNKNOWN,
)
from db_support import db_database, mysql_params  # noqa: F401  (pytest fixture 注册)
from core.db.usage_store import DbUsageStore

TODAY = datetime.date.today().isoformat()


def _record(call_type="answer", total=None, prompt=None, completion=None,
            status=STATUS_COMPLETED, source=USAGE_SOURCE_API, account="user1"):
    import uuid

    record = CallRecord(
        call_id=str(uuid.uuid4()),
        call_type=call_type,
        account=account,
        event_date=TODAY,
        provider="fake-db-provider",
        model="fake-db-model",
        status=status,
        usage_source=source if total is not None else USAGE_SOURCE_UNKNOWN,
    )
    if total is not None:
        record.total_tokens = total
        record.prompt_tokens = prompt
        record.completion_tokens = completion
        record.usage_source = source
    return record


def test_settle_turn_commits_calls_and_daily_in_one_transaction(db_database):
    store = DbUsageStore(db_database)
    records = [
        _record("summary", total=120, prompt=90, completion=30),
        _record("answer", total=380, prompt=200, completion=180),
    ]
    result = store.settle_turn(TODAY, "user1", records)
    assert result == {
        "daily_used": 500,
        "global_used": 500,
        "added_tokens": 500,
        "status": "recorded",
    }
    rows = db_database.query_all("SELECT * FROM model_calls ORDER BY id")
    assert len(rows) == 2
    by_type = {r["call_type"]: r for r in rows}
    assert by_type["summary"]["total_tokens"] == 120
    assert by_type["answer"]["prompt_tokens"] == 200
    assert all(r["account"] == "user1" for r in rows)
    assert all(r["provider"] == "fake-db-provider" for r in rows)
    assert all(r["model"] == "fake-db-model" for r in rows)
    assert all(str(r["event_date"]) == TODAY for r in rows)
    assert store.get_used(TODAY, "user1") == 500
    assert store.get_total(TODAY) == 500


def test_settle_turn_reports_zero_when_api_reports_zero(db_database):
    """接口明确报 0 才按接口报告的 0 保存。"""
    store = DbUsageStore(db_database)
    result = store.settle_turn(TODAY, "user1", [_record(total=0)])
    assert result["daily_used"] == 0
    row = db_database.query_one("SELECT total_tokens, usage_source FROM model_calls")
    assert row["total_tokens"] == 0
    assert row["usage_source"] == USAGE_SOURCE_API


def test_missing_usage_fields_stay_null_and_unknown(db_database):
    store = DbUsageStore(db_database)
    record = CallRecord(
        call_id="00000000-0000-0000-0000-000000000001",
        call_type="answer",
        account="user1",
        event_date=TODAY,
        status=STATUS_COMPLETED,
        usage_source=USAGE_SOURCE_UNKNOWN,
    )
    store.settle_turn(TODAY, "user1", [record])
    row = db_database.query_one(
        "SELECT prompt_tokens, completion_tokens, total_tokens, usage_source"
        " FROM model_calls"
    )
    assert row["prompt_tokens"] is None
    assert row["completion_tokens"] is None
    assert row["total_tokens"] is None
    assert row["usage_source"] == USAGE_SOURCE_UNKNOWN
    assert store.get_total(TODAY) == 0


def test_duplicate_call_id_submissions_record_once(db_database):
    """结算重试沿用原 call_id：同一 call_id 重复提交只记一笔、只加一次日账。"""
    store = DbUsageStore(db_database)
    records = [_record("answer", total=380, prompt=200, completion=180)]
    first = store.settle_turn(TODAY, "user1", records)
    second = store.settle_turn(TODAY, "user1", records)  # 原样重提（相同 call_id）
    assert first == {
        "daily_used": 380,
        "global_used": 380,
        "added_tokens": 380,
        "status": "recorded",
    }
    # 重提命中唯一键：明细不重复、日账不再加账（added_tokens=0）
    assert second["daily_used"] == first["daily_used"]
    assert second["global_used"] == first["global_used"]
    assert second["added_tokens"] == 0
    assert store.count_calls(TODAY) == 1
    assert store.get_total(TODAY) == 380
    assert store.get_used(TODAY, "user1") == 380


def test_failed_and_cancelled_requests_keep_details(db_database):
    """已发出但失败或取消的请求保留明细：未知 token NULL、不计入日账。"""
    store = DbUsageStore(db_database)
    records = [
        _record(status=STATUS_FAILED, source=USAGE_SOURCE_UNKNOWN),
        _record("retry", status=STATUS_CANCELLED, source=USAGE_SOURCE_UNKNOWN),
    ]
    result = store.settle_turn(TODAY, "user1", records)  # 统一结算入口
    assert result["added_tokens"] == 0
    rows = db_database.query_all(
        "SELECT call_type, status, total_tokens FROM model_calls ORDER BY id"
    )
    assert [(r["call_type"], r["status"], r["total_tokens"]) for r in rows] == [
        ("answer", "failed", None),
        ("retry", "cancelled", None),
    ]
    assert store.get_total(TODAY) == 0


def test_cancelled_answer_keeps_reported_summary_tokens(db_database):
    """取消回答时，已报告的摘要仍经统一结算入口入账（原 call_id，同事务）。"""
    store = DbUsageStore(db_database)
    summary = _record("summary", total=120, prompt=90, completion=30)
    answer = _record(status=STATUS_CANCELLED, source=USAGE_SOURCE_UNKNOWN)
    result = store.settle_turn(TODAY, "user1", [summary, answer])
    assert result["added_tokens"] == 120
    assert result["daily_used"] == 120
    assert result["global_used"] == 120
    rows = db_database.query_all(
        "SELECT call_type, status, total_tokens FROM model_calls ORDER BY id"
    )
    assert [(r["call_type"], r["status"], r["total_tokens"]) for r in rows] == [
        ("summary", "completed", 120),
        ("answer", "cancelled", None),
    ]
    assert store.get_used(TODAY, "user1") == 120


def test_partial_usage_derives_daily_from_known_parts(db_database):
    """总量未知而输入/输出已知：明细保留 NULL 总量，日账按已知部分推导。"""
    store = DbUsageStore(db_database)
    record = _record()  # completed
    record.total_tokens = None
    record.prompt_tokens = 200
    record.completion_tokens = 180
    record.usage_source = USAGE_SOURCE_API
    result = store.settle_turn(TODAY, "user1", [record])
    assert result["added_tokens"] == 380
    assert result["daily_used"] == 380
    row = db_database.query_one("SELECT total_tokens, prompt_tokens FROM model_calls")
    assert row["total_tokens"] is None  # 明细按接口原样：总量 NULL
    assert row["prompt_tokens"] == 200
    assert store.get_total(TODAY) == 380


def test_estimated_interrupted_answer_marked_estimated(db_database):
    """中断回答估算口径：来源 estimated，进入日账。"""
    store = DbUsageStore(db_database)
    record = _record(status=STATUS_FAILED, source=USAGE_SOURCE_UNKNOWN)
    record.set_estimated_total(57)
    store.settle_turn(TODAY, "user1", [record])
    row = db_database.query_one("SELECT total_tokens, usage_source FROM model_calls")
    assert row["total_tokens"] == 57
    assert row["usage_source"] == USAGE_SOURCE_ESTIMATED
    assert store.get_total(TODAY) == 57


def test_settlement_rolls_back_when_summary_write_fails(db_database, monkeypatch):
    """模拟明细写入后、汇总完成前失败：整笔事务回滚，不留半套数据。"""
    store = DbUsageStore(db_database)

    def _boom(cursor, date, account, tokens):
        raise RuntimeError("模拟汇总写入失败")

    monkeypatch.setattr(store, "_upsert_daily", _boom)
    records = [_record("summary", total=120), _record("answer", total=380)]
    with pytest.raises(RuntimeError, match="模拟汇总写入失败"):
        store.settle_turn(TODAY, "user1", records)
    # 明细与日账都回滚为空
    assert store.count_calls(TODAY) == 0
    assert store.get_total(TODAY) == 0
    assert store.get_used(TODAY, "user1") == 0


def test_two_accounts_concurrent_settlement(db_database):
    """两账号并发记账：各自日账正确，全局为两者合计；明细按账号独立。"""
    store = DbUsageStore(db_database)
    results = {}
    errors = []

    def _worker(name: str, tokens: int) -> None:
        try:
            for _ in range(5):
                results[name] = store.settle_turn(
                    TODAY, name, [_record("answer", total=tokens, account=name)]
                )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        threading.Thread(target=_worker, args=("user1", 100)),
        threading.Thread(target=_worker, args=("user2", 250)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    assert results["user1"]["daily_used"] == 500
    assert results["user2"]["daily_used"] == 1250
    assert store.get_total(TODAY) == 1750
    assert store.get_used(TODAY, "user1") == 500
    assert store.get_used(TODAY, "user2") == 1250
    rows = db_database.query_all(
        "SELECT account, COUNT(*) AS n FROM model_calls GROUP BY account"
    )
    counts = {r["account"]: r["n"] for r in rows}
    assert counts == {"user1": 5, "user2": 5}


def test_question_events_counted_independently(db_database):
    store = DbUsageStore(db_database)
    store.add_question(TODAY, "user1")
    store.add_question(TODAY, "user1")
    store.add_question(TODAY, "user2")
    rows = db_database.query_all(
        "SELECT account, event_date FROM question_events ORDER BY id"
    )
    assert len(rows) == 3
    assert store.get_questions(TODAY) == 3
    # 提问数与登录数、调用数相互独立
    assert store.get_logins(TODAY) == 0
    assert store.count_calls(TODAY) == 0


def test_imported_question_base_merges_with_new_events(db_database):
    """历史基数与新业务增量分别保存、统计合并。"""
    db_database.execute(
        "INSERT INTO global_usage_daily (event_date, questions_base, logins_base,"
        " tokens_base) VALUES (%s, 5, 2, 700)",
        (TODAY,),
    )
    db_database.execute(
        "INSERT INTO account_usage_daily (event_date, account, tokens_base)"
        " VALUES (%s, 'user1', 400)",
        (TODAY,),
    )
    store = DbUsageStore(db_database)
    store.add_question(TODAY, "user1")
    store.add_question(TODAY, "user1")
    store.settle_turn(TODAY, "user1", [_record("answer", total=380)])
    assert store.get_questions(TODAY) == 7
    assert store.get_logins(TODAY) == 2
    assert store.get_used(TODAY, "user1") == 780  # 400 基数 + 380 增量
    assert store.get_total(TODAY) == 1080  # 700 基数 + 380 增量
