# -*- coding: utf-8 -*-
"""真实 MySQL 集成测试共享设施：按测试建库、迁移、可控假上游与 DB runtime。

环境要求（显式测试连接，不回退业务 .env 的 MAA_DB_*）：
- MAA_TEST_DB_USER 与 MAA_TEST_DB_PASSWORD 必须通过环境变量显式提供；
- MAA_TEST_DB_HOST（默认 127.0.0.1）、MAA_TEST_DB_PORT（默认 3306）；
- 缺失或连不上时相关测试显式跳过（skip），并注明缺项。

隔离口径：每个测试函数使用“每次生成的唯一测试库名”（maa_test_p1_<随机
后缀>），测试结束只回收自己创建的那个库；绝不 DROP 固定库名，正式库
maa_dev 与任何真实数据目录都不被触碰。
"""

from __future__ import annotations

import json
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pymysql
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_DB_NAME = "maa_test_p1"

# 与 test_llm_silent_upstream 相同的最小流式形状（自含，不共享可变脚本）
STREAM_MODEL = "fake-db-model"


def _server_params() -> tuple[dict, str | None]:
    """显式测试连接参数；缺项返回 (空参数, 缺项说明)。不回退业务 .env。"""
    import os

    host = os.getenv("MAA_TEST_DB_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port_raw = os.getenv("MAA_TEST_DB_PORT", "3306").strip() or "3306"
    user = os.getenv("MAA_TEST_DB_USER", "").strip()
    password = os.getenv("MAA_TEST_DB_PASSWORD", "")
    missing = [
        name
        for name, value in (
            ("MAA_TEST_DB_USER", user),
            ("MAA_TEST_DB_PASSWORD", password),
        )
        if not value
    ]
    if missing:
        return {}, "、".join(missing)
    try:
        port = int(port_raw)
    except ValueError:
        return {}, f"MAA_TEST_DB_PORT={port_raw!r} 不是合法端口号"
    return (
        {"host": host, "port": port, "user": user, "password": password},
        None,
    )


def _try_connect(params: dict, *, database: str | None = None):
    try:
        return pymysql.connect(
            host=params["host"],
            port=params["port"],
            user=params["user"],
            password=params["password"],
            database=database,
            charset="utf8mb4",
            connect_timeout=4,
            autocommit=True,
        )
    except Exception:
        return None


@pytest.fixture(scope="session")
def mysql_params():
    """会话级连接参数：凭据缺失或服务器不可达时跳过全部数据库测试。"""
    params, missing = _server_params()
    if missing:
        pytest.skip(
            f"真实 MySQL 不可用：缺少 {missing}（集成测试要求显式设置"
            " MAA_TEST_DB_* 测试连接，不回退业务 .env）"
        )
    conn = _try_connect(params)
    if conn is None:
        pytest.skip(
            f"真实 MySQL 不可用：无法连接 {params['host']}:{params['port']}"
            "（请确认服务器已启动）"
        )
    conn.close()
    return params


def recreate_database(params: dict, name: str) -> None:
    """整库重建：DROP + CREATE（utf8mb4），保证每个用例从空库开始。"""
    conn = _try_connect(params)
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name}")
            cur.execute(
                f"CREATE DATABASE {name} CHARACTER SET utf8mb4"
                " COLLATE utf8mb4_unicode_ci"
            )
    finally:
        conn.close()


def drop_database(params: dict, name: str) -> None:
    conn = _try_connect(params)
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {name}")
    finally:
        conn.close()


@pytest.fixture()
def db_database(mysql_params):
    """每个测试独立的空测试库（唯一随机库名）+ 已迁移的 Database。

    测试结束只回收本次创建的库：不 DROP 固定库名，不触碰其他数据库。
    """
    import uuid

    from core.db import migrations
    from core.db.config import DatabaseConfig
    from core.db.connection import Database

    db_name = f"{TEST_DB_NAME}_{uuid.uuid4().hex[:10]}"
    recreate_database(mysql_params, db_name)
    config = DatabaseConfig(
        host=mysql_params["host"],
        port=mysql_params["port"],
        database=db_name,
        user=mysql_params["user"],
        password=mysql_params["password"],
    )
    db = Database(config)
    migrations.run_migrations(db)
    yield db
    db.close_all()
    try:
        drop_database(mysql_params, db_name)
    except Exception:
        pass


# ===================== 可控假上游（OpenAI 兼容，可脚本化） =====================


class _DBFakeState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict] = []  # {"stream", "model", "at"}


def _make_db_fake_handler(state: _DBFakeState, plan: dict):
    """构造假上游处理器。

    plan 字段：
    - pieces：[(文本, 前置静默秒), ...] 流式回答内容；
    - answer_usage / summary_usage：流式末尾 usage 分片与非流式响应的用量；
    - fail_stream_times / fail_stream_status：前 N 次流式请求直接返回该
      状态码（真实 OpenAI SDK 会对其重试，触发"上游真的发出第二次请求"）；
    - summary_content：非流式响应文本（摘要）。
    - stream_gates：按（第几次流式请求，第几个片段）控制假上游暂停位置。
    """

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args) -> None:
            pass

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                body = {}
            is_stream = body.get("stream") is True
            with state.lock:
                state.requests.append(
                    {
                        "stream": is_stream,
                        "model": body.get("model"),
                        "at": time.monotonic(),
                    }
                )
                stream_index = sum(1 for r in state.requests if r["stream"])

            if not is_stream:
                usage = plan.get("summary_usage") or {
                    "prompt_tokens": 3,
                    "completion_tokens": 2,
                    "total_tokens": 5,
                }
                payload = {
                    "id": "s1",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body.get("model") or STREAM_MODEL,
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": plan.get("summary_content", "合并后的对话摘要"),
                                "finish_reason": "stop",
                            },
                        }
                    ],
                    "usage": usage,
                }
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()
                return

            fail_times = int(plan.get("fail_stream_times") or 0)
            if fail_times:
                if stream_index <= fail_times:
                    status = int(plan.get("fail_stream_status") or 500)
                    error = json.dumps(
                        {"error": {"message": "假上游模拟失败", "type": "api_error"}},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(error)))
                    self.end_headers()
                    self.wfile.write(error)
                    self.wfile.flush()
                    return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            for piece_index, (text, delay) in enumerate(plan.get("pieces") or [], 1):
                if delay:
                    time.sleep(delay)
                chunk = {
                    "id": "c1",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": body.get("model") or STREAM_MODEL,
                    "choices": [
                        {"index": 0, "delta": {"content": text}, "finish_reason": None}
                    ],
                }
                self._write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n")
                gate = plan.get("stream_gates", {}).get((stream_index, piece_index))
                if gate is not None and not gate.wait(timeout=30):
                    return
            finish = {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": body.get("model") or STREAM_MODEL,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            self._write(f"data: {json.dumps(finish, ensure_ascii=False)}\n\n")
            usage = plan.get("answer_usage") or {
                "prompt_tokens": 4,
                "completion_tokens": 7,
                "total_tokens": 11,
            }
            usage_chunk = {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": body.get("model") or STREAM_MODEL,
                "choices": [],
                "usage": usage,
            }
            self._write(f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n")
            usage_gate = plan.get("stream_gates", {}).get((stream_index, "usage"))
            if usage_gate is not None and not usage_gate.wait(timeout=30):
                return
            self._write("data: [DONE]\n\n")

        def _write(self, data: str) -> None:
            try:
                self.wfile.write(data.encode("utf-8"))
                self.wfile.flush()
            except OSError:
                pass

    return Handler


class DBFakeUpstream:
    """数据库集成测试的可控假上游：用量可配、可脚本化失败、可观测请求。"""

    def __init__(self, plan: dict) -> None:
        self.plan = plan
        self.state = _DBFakeState()
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), _make_db_fake_handler(self.state, self.plan)
        )
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(
            target=self.server.serve_forever, daemon=True, name="maa-db-fake-upstream"
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def requests(self) -> list[dict]:
        with self.state.lock:
            return list(self.state.requests)


# ===================== DB runtime 组装与真实 uvicorn =====================

DB_TEST_KEY_ENV = "TEST_DB_FAKE_KEY"
SEED_ACCOUNTS = [
    {"username": "user1", "password": "db-pw-1", "display_name": "一号", "level": "高中"},
    {"username": "user2", "password": "db-pw-2", "display_name": "二号", "level": "初中"},
]


def build_db_runtime(db, tmp_path: Path, upstream: DBFakeUpstream, *, max_history_messages: int = 2):
    """组装数据库模式 runtime：账号来自测试库，模型客户端指向假上游。

    max_history_messages 缺省取 2：预置 4 条历史后一次提问即可触发摘要，
    用于"摘要加回答"记账验收。
    """
    import os

    from core.runtime import build_runtime

    providers = [
        {
            "id": "fake-db-provider",
            "name": "假上游",
            "base_url": upstream.base_url,
            "api_key_env": DB_TEST_KEY_ENV,
            "models": [STREAM_MODEL],
            "default_model": STREAM_MODEL,
            "thinking_param": "none",
        }
    ]
    providers_path = tmp_path / "providers.json"
    providers_path.write_text(json.dumps(providers, ensure_ascii=False), encoding="utf-8")

    os.environ[DB_TEST_KEY_ENV] = "dummy-key"
    os.environ["MAX_HISTORY_MESSAGES"] = str(max_history_messages)
    try:
        runtime = build_runtime(
            env_file=tmp_path / "missing.env",
            providers_file=providers_path,
            accounts_path=tmp_path / "unused-accounts.json",
            data_dir=tmp_path / "data",
            database=db,
        )
    finally:
        os.environ.pop(DB_TEST_KEY_ENV, None)
        os.environ.pop("MAX_HISTORY_MESSAGES", None)
    return runtime


def seed_accounts(db) -> list[dict]:
    """在测试库创建固定账号（与 API_TEST_ACCOUNTS 语义一致）。"""
    from core.db import accounts_store

    created = []
    for item in SEED_ACCOUNTS:
        created.append(
            accounts_store.create_account(
                db,
                item["username"],
                item["password"],
                display_name=item["display_name"],
                level=item["level"],
            )
        )
    return created


def seed_chat_history(runtime, username: str, messages: list[dict]) -> None:
    """预置 MySQL 历史以触发摘要，测试当天的提问计数不含种子数据。"""
    from uuid import uuid4

    from core.dialogue_state import new_stage_state
    from core.prompts import MODE_ANSWER, build_system_prompt

    store = runtime.chat_store
    epoch = store.snapshot(username)["epoch"]
    preset = {"level": "高中", "mode": MODE_ANSWER, "system_prompt": build_system_prompt("高中", MODE_ANSWER)}
    for user, assistant in zip(messages[::2], messages[1::2], strict=True):
        turn_id = str(uuid4())
        assert store.accept_turn(
            username, epoch=epoch, turn_id=turn_id, content=user["content"],
            preset=preset, stage_state=new_stage_state(), event_date="2000-01-01",
        )
        assert store.finish_turn(username, epoch=epoch, turn_id=turn_id, content=assistant["content"])


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@contextmanager
def running_db_api(runtime, app):
    """真实 uvicorn（随机端口）承载 DB 模式应用；结束确定性收尾。"""
    import uvicorn

    port = free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True, name="maa-db-test-api")
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn 未能在时限内启动"
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


class ConversationClient(httpx.Client):
    """Keep the existing single-view regression tests on a real scoped route."""

    def send(self, request, *args, **kwargs):
        routes = {"/api/chat", "/api/history", "/api/images", "/api/chat/retry-save"}
        if (request.url.path in routes or request.url.path.startswith("/api/chat/turn/")) and (
            "conversation_id" not in request.url.params and "maa_session=" in request.headers.get("cookie", "")
        ):
            endpoint = request.url.copy_with(path="/api/conversations", query=None)
            listed = self.get(endpoint)
            if listed.is_success:
                rows = listed.json()["conversations"]
                selected = rows[0] if rows else self.post(endpoint).raise_for_status().json()
                request.url = request.url.copy_merge_params({"conversation_id": selected["id"]})
        return super().send(request, *args, **kwargs)
