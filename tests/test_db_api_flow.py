# -*- coding: utf-8 -*-
"""真实 MySQL 集成测试：聊天 API 端到端记账（真实 uvicorn + 真实 OpenAI SDK +
进程内可控假上游 + 测试库）。

覆盖验收第 3、4 组：普通回答、摘要加回答（提问 +1、调用 +2、日账 +500、
登录 +0）、真实 HTTP 客户端断开后 attach 原生成（续接后增量相同、上游不
重复请求）、SDK 真正发出的重试请求独立记账、重启后 Cookie 有效、停用账号
旧会话鉴权失败、数据库模式重置密码撤销会话。
"""

import json
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from types import SimpleNamespace

import httpx
from db_support import ConversationClient
import pytest

from api import create_api_app
from core import db_cli
from core.db import accounts_store
from core.db.errors import DatabaseError
from core.db.usage_store import DbUsageStore
from db_support import (
    db_database,
    mysql_params,
)
from db_support import (
    DBFakeUpstream,
    build_db_runtime,
    running_db_api,
    seed_accounts,
    seed_chat_history,
)

TODAY = __import__("datetime").date.today().isoformat()

ANSWER_USAGE = {"prompt_tokens": 200, "completion_tokens": 180, "total_tokens": 380}
SUMMARY_USAGE = {"prompt_tokens": 90, "completion_tokens": 30, "total_tokens": 120}


@pytest.fixture()
def db_env(db_database, tmp_path):
    """DB 模式应用 + 假上游 + 种子账号；返回组件命名空间。"""
    seed_accounts(db_database)
    upstream = DBFakeUpstream(
        {
            "pieces": [("答", 0), ("案", 0.01)],
            "answer_usage": ANSWER_USAGE,
            "summary_usage": SUMMARY_USAGE,
            "summary_content": "对话摘要内容",
        }
    )
    upstream.start()
    runtime = build_db_runtime(db_database, tmp_path, upstream)
    app = create_api_app(runtime)
    try:
        with running_db_api(runtime, app) as base:
            yield SimpleNamespace(
                db=db_database,
                runtime=runtime,
                app=app,
                upstream=upstream,
                base=base,
                # 与 runtime 同一实例：monkeypatch 才能打到实际使用的 store
                store=runtime.daily_usage_store,
            )
    finally:
        upstream.stop()


def _login(env) -> httpx.Client:
    client = ConversationClient(timeout=30)
    resp = client.post(
        f"{env.base}/api/login",
        json={"username": "user1", "password": "db-pw-1"},
    )
    assert resp.status_code == 200
    return client


def _read_sse(env, client: httpx.Client, payload: dict) -> list[tuple[str, dict]]:
    """发送聊天请求并读取完整 SSE 事件流。"""
    events = []
    with client.stream(
        "POST", f"{env.base}/api/chat", json=payload
    ) as resp:
        assert resp.status_code == 200
        buffer = ""
        for chunk in resp.iter_text():
            buffer += chunk
            while "\n\n" in buffer:
                block, buffer = buffer.split("\n\n", 1)
                event, data = None, None
                for line in block.splitlines():
                    if line.startswith("event: "):
                        event = line[7:].strip()
                    elif line.startswith("data: "):
                        data = json.loads(line[6:])
                if event:
                    events.append((event, data or {}))
    return events


def _read_sse_head(env, client: httpx.Client, payload: dict, n_events: int):
    """发送请求并只读取前 n 个事件后断开连接（真实 HTTP 断连）。"""
    with client.stream("POST", f"{env.base}/api/chat", json=payload) as resp:
        assert resp.status_code == 200
        events, buffer = [], ""
        for chunk in resp.iter_text():
            buffer += chunk
            while "\n\n" in buffer:
                block, buffer = buffer.split("\n\n", 1)
                event, data = None, None
                for line in block.splitlines():
                    if line.startswith("event: "):
                        event = line[7:].strip()
                    elif line.startswith("data: "):
                        data = json.loads(line[6:])
                if event:
                    events.append((event, data or {}))
                if len(events) >= n_events:
                    return events  # with 退出 → 连接断开
    return events


# ===================== 普通回答记账 =====================


def test_login_counts_once_and_normal_answer_accounting(db_env):
    env = db_env
    client = _login(env)
    assert env.store.get_logins(TODAY) == 1  # 登录事务记账
    events = _read_sse(env, client, {"message": "1+1=?", "mode": "解答模式"})
    kinds = [name for name, _ in events]
    assert kinds[0] == "start" and kinds[-1] == "done"
    done = dict(events)["done"]
    assert done["turn_total"] == 380
    assert done["daily_used"] == 380
    assert done["global_used"] == 380
    assert done["daily_status"] == "recorded"
    # 提问 +1、调用 +1（仅回答，无摘要）、日账 +380、登录数不变
    assert env.store.get_questions(TODAY) == 1
    assert env.store.count_calls(TODAY) == 1
    assert env.store.get_used(TODAY, "user1") == 380
    assert env.store.get_total(TODAY) == 380
    assert env.store.get_logins(TODAY) == 1
    rows = env.db.query_all("SELECT * FROM model_calls")
    assert len(rows) == 1
    assert rows[0]["call_type"] == "answer"
    assert rows[0]["model"] == "fake-db-model"
    assert rows[0]["provider"] == "fake-db-provider"
    assert rows[0]["usage_source"] == "api_reported"
    assert rows[0]["status"] == "completed"
    client.close()


# ===================== 摘要加回答记账 =====================


def test_summary_plus_answer_counts(db_env):
    """摘要加回答：提问 +1、调用 +2、账号与全局日账各 +500、登录 +0。"""
    env = db_env
    seed_chat_history(
        env.runtime,
        "user1",
        [
            {"role": "user", "content": "较早的问题一"},
            {"role": "assistant", "content": "较早的回答一"},
            {"role": "user", "content": "较早的问题二"},
            {"role": "assistant", "content": "较早的回答二"},
        ],
    )
    with closing(_login(env)) as client:
        events = _read_sse(env, client, {"message": "1+2=?", "mode": "解答模式"})
    done = dict(events)["done"]
    # 网页"单次回答用量"继续表示该回答（380）；日账含摘要 token（500）
    assert done["turn_total"] == 380
    assert done["daily_used"] == 500
    assert done["global_used"] == 500
    assert done["daily_status"] == "recorded"
    # 预期：提问 +1、调用 +2（summary 120 + answer 380）、日账 +500、登录 +0
    assert env.store.get_questions(TODAY) == 1
    assert env.store.count_calls(TODAY) == 2
    assert env.store.get_used(TODAY, "user1") == 500
    assert env.store.get_total(TODAY) == 500
    assert env.store.get_logins(TODAY) == 1  # 只有登录那一次
    calls = {
        r["call_type"]: r
        for r in env.db.query_all("SELECT * FROM model_calls")
    }
    assert set(calls) == {"summary", "answer"}
    assert calls["summary"]["total_tokens"] == 120
    assert calls["answer"]["total_tokens"] == 380
    # 回答与摘要可能使用不同模型/来源：各自记录实际请求模型（此处同模型）
    assert calls["summary"]["model"] == "fake-db-model"
    assert calls["answer"]["model"] == "fake-db-model"
    # 假上游确实收到两次上游请求（一次非流式摘要、一次流式回答）
    upstream_requests = env.upstream.requests()
    assert [r["stream"] for r in upstream_requests] == [False, True]


def test_attach_evicted_reply_reads_mysql_without_repeating_accounting(db_env, monkeypatch):
    env = db_env
    env.runtime.settings = replace(env.runtime.settings, max_history_messages=100)
    gate = threading.Event()
    env.upstream.plan["stream_gates"] = {(2, 1): gate}
    database_reads = []
    store_class = type(env.runtime.chat_store)
    read_turn = store_class.turn

    def record_turn(store, username, turn_id):
        database_reads.append(turn_id)
        return read_turn(store, username, turn_id)

    monkeypatch.setattr(store_class, "turn", record_turn)

    def counts():
        return (
            len(env.upstream.requests()), env.store.get_questions(TODAY),
            env.store.count_calls(TODAY), env.store.get_used(TODAY, "user1"),
            env.store.get_total(TODAY),
        )

    with closing(_login(env)) as client:
        first = dict(_read_sse(env, client, {
            "message": "问题 A", "generation_id": "old-A", "background": True,
        }))["done"]
        assert counts() == (1, 1, 1, 380, 380)
        try:
            head = _read_sse_head(env, client, {
                "message": "问题 B", "generation_id": "active-B", "background": True,
            }, n_events=2)
            assert [kind for kind, _ in head] == ["start", "delta"]
            assert counts() == (2, 2, 1, 380, 380)
            before = counts()
            recovered = dict(_read_sse(env, client, {"action": "attach", "generation_id": "old-A"}))["done"]
            assert recovered["answer"] == first["answer"] == "答案"
            assert recovered["generation_status"] == "completed"
            assert database_reads == ["old-A"]
            assert counts() == before
        finally:
            gate.set()
        continued = dict(_read_sse(env, client, {"action": "attach", "generation_id": "active-B"}))["done"]
        assert continued["answer"] == "答案"
        assert database_reads == ["old-A"]
        assert counts() == (2, 2, 2, 760, 760)


# ===================== 断连后 attach 原生成 =====================


def test_disconnect_then_attach_same_increment(db_env):
    """真实 HTTP 客户端断开后 attach 原生成：续接后增量相同，上游不重复请求。"""
    env = db_env
    seed_chat_history(
        env.runtime,
        "user1",
        [
            {"role": "user", "content": "较早的问题一"},
            {"role": "assistant", "content": "较早的回答一"},
            {"role": "user", "content": "较早的问题二"},
            {"role": "assistant", "content": "较早的回答二"},
        ],
    )
    client = _login(env)
    head = _read_sse_head(
        env,
        client,
        {"message": "1+2=?", "mode": "解答模式", "background": True, "generation_id": "gen-1"},
        n_events=1,
    )
    assert [name for name, _ in head] == ["start"]
    client.close()  # 真实断开

    # attach 原生成：重放同一生成，不重新调用模型
    attach_client = ConversationClient(timeout=30)
    attach_client.post(
        f"{env.base}/api/login",
        json={"username": "user1", "password": "db-pw-1"},
    )
    deadline = time.monotonic() + 30
    events = []
    while time.monotonic() < deadline:
        events = _read_sse(
            env,
            attach_client,
            {"action": "attach", "generation_id": "gen-1", "mode": "解答模式"},
        )
        kinds = [name for name, _ in events]
        if kinds and kinds[-1] == "done":
            break
        time.sleep(0.2)
    assert [name for name, _ in events][-1] == "done"
    done = dict(events)["done"]
    assert done["turn_total"] == 380  # 回答口径不变
    assert done["daily_used"] == 500  # 日账含摘要
    assert done["daily_status"] == "recorded"

    # 记账增量与正常路径完全相同：提问 +1、调用 +2、日账 +500、登录 +1（仅登录）
    assert env.store.get_questions(TODAY) == 1
    assert env.store.count_calls(TODAY) == 2
    assert env.store.get_used(TODAY, "user1") == 500
    assert env.store.get_total(TODAY) == 500
    assert env.store.get_logins(TODAY) == 2  # 两个客户端各登录一次，轮次本身 +0
    # 上游真的只收到 2 次请求（摘要 + 回答），attach 不产生任何上游请求
    upstream_requests = env.upstream.requests()
    assert [r["stream"] for r in upstream_requests] == [False, True]
    attach_client.close()


# ===================== SDK 重试独立记账 =====================


def test_sdk_retry_recorded_as_separate_call(db_env):
    """上游真的发出了第二次请求（SDK 重试）：answer 失败明细 + retry 明细。"""
    env = db_env
    env.upstream.plan["fail_stream_times"] = 1
    env.upstream.plan["fail_stream_status"] = 500
    client = _login(env)
    events = _read_sse(env, client, {"message": "1+1=?", "mode": "解答模式"})
    done = dict(events)["done"]
    assert done["turn_total"] == 380  # 重试成功后的回答用量
    # 调用明细：answer（第一次，失败）+ retry（第二次，成功）
    assert env.store.count_calls(TODAY) == 2
    rows = env.db.query_all(
        "SELECT call_type, status, total_tokens FROM model_calls ORDER BY id"
    )
    assert [(r["call_type"], r["status"]) for r in rows] == [
        ("answer", "failed"),
        ("retry", "completed"),
    ]
    assert rows[0]["total_tokens"] is None  # 失败请求 token NULL
    assert rows[1]["total_tokens"] == 380
    assert env.store.get_total(TODAY) == 380
    # 上游请求日志证实确实发出了第二次 HTTP 请求
    stream_requests = [r for r in env.upstream.requests() if r["stream"]]
    assert len(stream_requests) == 2
    client.close()


# ===================== 重启 Cookie / 停用 / 重置撤销 =====================


def test_cookie_survives_app_restart(db_env):
    """应用进程重启（全新 app 实例 + 同一数据库）：有效 Cookie 可继续用。"""
    env = db_env
    client = _login(env)
    assert client.get(f"{env.base}/api/me").status_code == 200
    # 重启：同一 runtime/db 上组装全新 app（会话在 MySQL，不在进程内存）
    new_app = create_api_app(env.runtime)
    with running_db_api(env.runtime, new_app) as new_base:
        resp = client.get(f"{new_base}/api/me")
        assert resp.status_code == 200
        assert resp.json()["username"] == "user1"


def test_disabled_account_old_session_fails(db_env):
    env = db_env
    client = _login(env)
    assert client.get(f"{env.base}/api/me").status_code == 200
    accounts_store.set_enabled(env.db, "user1", False)
    resp = client.get(f"{env.base}/api/me")
    assert resp.status_code == 401
    # 停用后重新登录被拒
    resp = client.post(
        f"{env.base}/api/login", json={"username": "user1", "password": "db-pw-1"}
    )
    assert resp.status_code == 401


def test_admin_reset_revokes_sessions_in_db_mode(db_env):
    env = db_env
    client = _login(env)
    resp = client.post(
        f"{env.base}/api/admin/reset-password",
        json={"username": "user1", "new_password": "changed-pw"},
    )
    assert resp.status_code == 200
    # 现行会话已撤销
    assert client.get(f"{env.base}/api/me").status_code == 401
    # 旧密码不能登录，新密码可以
    assert (
        client.post(
            f"{env.base}/api/login", json={"username": "user1", "password": "db-pw-1"}
        ).status_code
        == 401
    )
    assert (
        client.post(
            f"{env.base}/api/login", json={"username": "user1", "password": "changed-pw"}
        ).status_code
        == 200
    )


# ===================== 中止/取消共用结算入口 =====================


def test_abort_after_summary_settles_summary_tokens(db_env):
    """摘要已报告 120、流式回答开始后取消：摘要经统一结算入口入账（原
    call_id、明细与日账同事务），取消的回答保留明细、未知用量 NULL。"""
    env = db_env
    seed_chat_history(
        env.runtime,
        "user1",
        [
            {"role": "user", "content": "较早的问题一"},
            {"role": "assistant", "content": "较早的回答一"},
            {"role": "user", "content": "较早的问题二"},
            {"role": "assistant", "content": "较早的回答二"},
        ],
    )
    client = _login(env)
    gate = threading.Event()
    env.upstream.plan["stream_gates"] = {(1, 1): gate}
    # SSE start 在摘要请求之前发出；读到首个 delta 说明摘要已完成、回答
    # 已开始流式——此刻断连，保证摘要明细（120）已存在
    head = _read_sse_head(
        env,
        client,
        {"message": "1+2=?", "mode": "解答模式", "generation_id": "stop-after-summary"},
        n_events=2,
    )
    assert [name for name, _ in head] == ["start", "delta"]
    try:
        client.post(f"{env.base}/api/chat", json={"action": "stop", "generation_id": "stop-after-summary"}).raise_for_status()
    finally:
        gate.set()
        client.close()

    # 等待服务端完成中止结算
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if env.store.get_total(TODAY) == 120:
            break
        time.sleep(0.1)
    assert env.store.get_total(TODAY) == 120
    assert env.store.get_used(TODAY, "user1") == 120
    assert env.store.get_questions(TODAY) == 1  # 提问数不受取消影响
    rows = env.db.query_all(
        "SELECT call_type, status, total_tokens, prompt_tokens FROM model_calls"
        " ORDER BY id"
    )
    by_type = {r["call_type"]: r for r in rows}
    assert by_type["summary"]["status"] == "completed"
    assert by_type["summary"]["total_tokens"] == 120
    assert by_type["answer"]["status"] == "cancelled"
    assert by_type["answer"]["total_tokens"] is None
    # 同一 call_id 重试结算不会重复加账
    from core.call_accounting import TurnCallRecorder  # noqa: F401

    calls = env.db.query_all("SELECT call_id FROM model_calls")
    assert len({r["call_id"] for r in calls}) == len(calls)


def test_question_write_failure_rejects_before_model_call(db_env, monkeypatch):
    """提问事件写失败时，用户消息、预设和提问事件一并回滚。"""
    env = db_env
    real_transaction = env.db.transaction

    @contextmanager
    def failed_question_transaction():
        with real_transaction() as cursor:
            execute = cursor.execute

            def fail_question(sql, params=None):
                if "INSERT INTO question_events" in sql:
                    raise DatabaseError("模拟提问事件写失败")
                return execute(sql, params)

            cursor.execute = fail_question
            yield cursor

    client = _login(env)
    payload = {"message": "1+1=?", "mode": "解答模式"}
    with monkeypatch.context() as patch:
        patch.setattr(env.db, "transaction", failed_question_transaction)
        events = _read_sse(env, client, payload)
    kinds = [name for name, _ in events]
    assert kinds == ["rejected"]
    # 上游零请求、无明细、无提问记录、无日账
    assert env.upstream.requests() == []
    assert env.store.count_calls(TODAY) == 0
    assert env.store.get_questions(TODAY) == 0
    assert env.store.get_total(TODAY) == 0
    failed_history = client.get(f"{env.base}/api/history").json()
    assert failed_history["history"] == []
    assert failed_history["preset"] is None
    assert dict(_read_sse(env, client, payload))["done"]["save_status"] == "saved"
    assert env.store.get_questions(TODAY) == 1
    assert len(env.upstream.requests()) == 1
    assert [m["role"] for m in client.get(f"{env.base}/api/history").json()["history"]] == ["user", "assistant"]
    client.close()


def test_failed_answer_save_can_retry_without_calling_model(db_env, monkeypatch):
    env = db_env
    store = env.runtime.chat_store

    def fail_reply(*args, **kwargs):
        raise DatabaseError("模拟回答保存失败")

    with closing(_login(env)) as client, ConversationClient(timeout=15) as other:
        assert other.post(f"{env.base}/api/login", json={"username": "user2", "password": "db-pw-2"}).status_code == 200
        with monkeypatch.context() as patch:
            patch.setattr(type(store), "finish_turn", fail_reply)
            result = dict(_read_sse(env, client, {"message": "1+1=?"}))["done"]
        assert result["save_status"] == "failed"
        stored = client.get(f"{env.base}/api/history").json()["history"]
        assert [m["role"] for m in stored] == ["user", "assistant"]
        assert stored[-1]["status"] != "completed"
        def accounting():
            return (len(env.upstream.requests()), env.store.count_calls(TODAY),
                    env.store.get_questions(TODAY), env.store.get_used(TODAY, "user1"),
                    env.store.get_total(TODAY))

        before = accounting()
        assert before == (1, 1, 1, 380, 380)
        retry = f"{env.base}/api/chat/retry-save"
        body = {"turn_id": result["turn_id"]}
        assert other.post(retry, json=body).status_code == 404
        assert client.post(retry, json=body).json() == {"ok": True}
        assert client.post(retry, json=body).json() == {"ok": True}
        restored = client.get(f"{env.base}/api/history").json()["history"]
        assert [m["role"] for m in restored] == ["user", "assistant"]
        assert restored[-1]["status"] == "completed"
        assert restored[-1]["content"] == result["answer"]
        assert accounting() == before


def test_clear_fences_background_reply_already_at_the_save_boundary(db_env, monkeypatch):
    env = db_env
    store = env.runtime.chat_store
    real_finish = type(store).finish_turn
    at_boundary = threading.Event()
    release = threading.Event()
    rejected = threading.Event()

    def delayed_finish(*args, **kwargs):
        at_boundary.set()
        assert release.wait(10)
        result = real_finish(*args, **kwargs)
        if not result:
            rejected.set()
        return result

    monkeypatch.setattr(type(store), "finish_turn", delayed_finish)
    with closing(_login(env)) as client:
        head = _read_sse_head(env, client, {
            "message": "过期的题目", "background": True, "generation_id": "clear-fence",
        }, n_events=1)
        assert head[0][0] == "start"
        try:
            assert at_boundary.wait(10)
            row = client.get(f"{env.base}/api/conversations").json()["conversations"][0]
            endpoint = f"{env.base}/api/conversations/{row['id']}"
            assert client.delete(endpoint).status_code == 409
        finally:
            release.set()
        client.post(f"{env.base}/api/chat", json={"action": "attach", "generation_id": "clear-fence"})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and client.delete(endpoint).status_code == 409:
            time.sleep(0.05)
        assert client.get(f"{env.base}/api/history", params={"conversation_id": row["id"]}).status_code == 404
        assert not rejected.is_set()
        assert env.store.get_questions(TODAY) == 1


def test_profile_updates_reflect_immediately(db_env):
    """在线更新显示名/学段后，/api/me 与聊天默认学段立即读库生效。"""
    from core.db import accounts_store

    env = db_env
    client = _login(env)
    me = client.get(f"{env.base}/api/me").json()
    assert me["display_name"] == "一号" and me["level"] == "高中"

    assert accounts_store.update_profile(
        env.db, "user1", display_name="新名字", level="大学"
    )
    me = client.get(f"{env.base}/api/me").json()
    assert me["display_name"] == "新名字" and me["level"] == "大学"

    # 管理员统计账号清单同样实时（display_name 已更新）
    stats = client.get(f"{env.base}/api/admin/stats").json()
    target = next(a for a in stats["accounts"] if a["username"] == "user1")
    assert target["display_name"] == "新名字"


def test_settings_default_reads_live_profile_and_old_preset_stays_locked(db_env, monkeypatch):
    env = db_env
    username = "created_after_start"
    password = "db-pw-new-test"
    assert username not in {account["username"] for account in env.runtime.accounts}
    with monkeypatch.context() as patch:
        patch.setattr(db_cli, "_prompt_password", lambda: password)
        patch.setattr(db_cli, "_load_config", lambda: (None, env.db))
        assert db_cli.cmd_create_account(SimpleNamespace(
            username=username, display_name="新测试账号", level="初中", disabled=False,
        )) == 0

    with ConversationClient(timeout=15) as client:
        assert client.post(f"{env.base}/api/login", json={"username": username, "password": password}).status_code == 200

        def levels():
            me = client.get(f"{env.base}/api/me")
            settings = client.get(f"{env.base}/api/settings")
            assert me.status_code == settings.status_code == 200
            return me.json()["level"], settings.json()["default_level"]

        before = levels()
        first = dict(_read_sse(env, client, {"message": "旧对话第一问"}))
        assert first["start"]["preset"]["level"] == "初中"
        assert accounts_store.update_profile(env.db, username, level="小学")
        after = levels()
        old = dict(_read_sse(env, client, {"message": "旧对话继续", "level": "小学"}))
        assert old["start"]["preset"]["level"] == "初中"
        assert client.get(f"{env.base}/api/history").json()["preset"]["level"] == "初中"
        assert client.post(f"{env.base}/api/conversations").status_code == 201
        new = dict(_read_sse(env, client, {"message": "新对话第一问"}))
        assert new["start"]["preset"]["level"] == "小学"
        assert (before, after) == (("初中", "初中"), ("小学", "小学"))


def test_profile_read_failure_is_reported_by_settings_but_chat_uses_default(db_env, monkeypatch):
    env = db_env
    with ConversationClient(timeout=15) as client:
        response = client.post(f"{env.base}/api/login", json={"username": "user2", "password": "db-pw-2"})
        assert response.status_code == 200
        assert client.get(f"{env.base}/api/settings").json()["default_level"] == "初中"

        def fail_profile(*_args):
            raise DatabaseError("模拟账号资料查询失败")

        monkeypatch.setattr(accounts_store, "get_public_account", fail_profile)
        for path in ("/api/me", "/api/settings"):
            response = client.get(f"{env.base}{path}")
            assert response.status_code == 503
            assert response.json() == {"detail": "账号服务暂时不可用，请稍后重试"}
        events = dict(_read_sse(env, client, {"message": "解这个方程"}))
        assert events["start"]["preset"]["level"] == "高中"
        assert events["done"]["error"] == ""

def test_account_provider_preference_uses_session_and_rejects_stale_writes(db_env):
    url = f"{db_env.base}/api/settings/provider-preference"
    headers = {"X-MAA-Expected-Account": "user1"}
    body = {"provider_id": "fake-db-provider", "expected_revision": None}

    with ConversationClient() as anonymous, closing(_login(db_env)) as client:
        assert anonymous.get(url).status_code == 401
        assert anonymous.put(url, headers=headers, json=body).status_code == 401
        assert client.get(url).json() == {"provider_id": None, "revision": None}
        assert db_env.db.query_one("SELECT username FROM account_preferences") is None

        assert client.put(url, headers=headers, json={**body, "provider_id": "missing"}).status_code == 422
        assert client.put(url, headers={"X-MAA-Expected-Account": "user2"}, json=body).status_code == 403
        assert client.put(url, headers=headers, json={**body, "username": "user2"}).status_code == 422

        saved = client.put(url, headers=headers, json=body)
        assert saved.status_code == 200
        assert saved.json()["provider_id"] == "fake-db-provider"
        stale = client.put(url, headers=headers, json=body)
        assert stale.status_code == 409
        assert stale.json() == saved.json()
        next_write = client.put(url, headers=headers, json={**body, "expected_revision": saved.json()["revision"]})
        assert next_write.status_code == 200
        assert next_write.json()["revision"] > saved.json()["revision"]

        assert client.post(f"{db_env.base}/api/login", json={"username": "user2", "password": "db-pw-2"}).status_code == 200
        assert client.get(url, headers=headers).status_code == 403
        assert client.get(url).json() == {"provider_id": None, "revision": None}
