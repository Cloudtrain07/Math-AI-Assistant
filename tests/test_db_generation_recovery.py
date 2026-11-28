"""End-to-end generation recovery against isolated MySQL and a fake HTTP model."""

import datetime
import json
import multiprocessing
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
from db_support import ConversationClient
import uvicorn

from api import create_api_app
from core.db.connection import Database
from core.db.usage_store import DbUsageStore
from db_support import (
    DBFakeUpstream, build_db_runtime, db_database, free_port, mysql_params, seed_accounts,
)
from test_db_chat_restart import _sign_in


TODAY = datetime.date.today().isoformat()
KNOWN_USAGE = {"prompt_tokens": 5, "completion_tokens": 12, "total_tokens": 17}


def _serve(config, data_dir, upstream_url, port, stop):
    db = Database(config)
    runtime = build_db_runtime(db, data_dir, SimpleNamespace(base_url=upstream_url), max_history_messages=100)
    server = uvicorn.Server(uvicorn.Config(
        create_api_app(runtime), host="127.0.0.1", port=port, log_level="error",
    ))

    def request_stop():
        stop.wait()
        server.should_exit = True

    threading.Thread(target=request_stop, daemon=True).start()
    try:
        server.run()
    finally:
        db.close_all()


@contextmanager
def _app_process(db, data_dir, upstream):
    ctx = multiprocessing.get_context("spawn")
    port = free_port()
    stop = ctx.Event()
    process = ctx.Process(target=_serve, args=(db._config, data_dir, upstream.base_url, port, stop))
    process.start()
    try:
        with ConversationClient(base_url=f"http://127.0.0.1:{port}", timeout=15) as client:
            deadline = time.monotonic() + 15
            while process.is_alive() and time.monotonic() < deadline:
                try:
                    if client.get("/api/me").status_code == 401:
                        break
                except httpx.ConnectError:
                    pass
                time.sleep(0.05)
            else:
                raise AssertionError("Isolated application did not start")
            yield client, process
    finally:
        if process.is_alive():
            stop.set()
        process.join(timeout=10)
        if process.is_alive():
            process.terminate()
            process.join(timeout=10)
            raise AssertionError("Application did not stop")


@contextmanager
def _upstream(pieces, gates):
    upstream = DBFakeUpstream({"pieces": pieces, "stream_gates": gates, "answer_usage": KNOWN_USAGE})
    upstream.start()
    try:
        yield upstream
    finally:
        for gate in gates.values():
            gate.set()
        upstream.stop()


def _events(client, path, payload, stop_at_text=None):
    events = []
    current = []
    with client.stream("POST", path, json=payload) as response:
        assert response.status_code == 200, response.read()
        for line in response.iter_lines():
            if line:
                current.append(line)
                continue
            name = next((value[7:].strip() for value in current if value.startswith("event: ")), None)
            data = "\n".join(value[6:] for value in current if value.startswith("data: "))
            current.clear()
            if not name or not data:
                continue
            payload = json.loads(data)
            events.append((name, payload))
            if name == "delta" and stop_at_text and stop_at_text in payload.get("answer", ""):
                break
    return events


def _create(turn_id):
    return {"generation_id": turn_id, "background": True, "message": "请推导这个方程"}


def _attach(turn_id):
    return {"generation_id": turn_id, "action": "attach"}


def _deltas(events):
    return "".join(payload.get("answer", "") for event, payload in events if event == "delta")


def _wait_for_checkpoint(db, turn_id, prefix):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        row = db.query_one(
            "SELECT content FROM chat_messages WHERE turn_id=%s AND role='assistant'", (turn_id,),
        )
        if row and row["content"] == prefix:
            return
        time.sleep(0.05)
    raise AssertionError("The answer prefix was not committed before the process was killed")


def test_same_generation_reconnects_twice_without_repeating_output_or_charges(db_database, tmp_path):
    seed_accounts(db_database)
    first, second, last = "第一段。", "第二段。", "第三段。"
    turn_id = "two-subscriber-disconnects"
    next_piece = threading.Event()
    final_piece = threading.Event()
    pieces = [(first, 0), (second, 0), (last, 0)]
    gates = {(1, 1): next_piece, (1, 2): final_piece}
    with _upstream(pieces, gates) as upstream:
        with _app_process(db_database, tmp_path, upstream) as (client, _):
            _sign_in(client)
            cookies = dict(client.cookies)
            first_read = _events(client, "/api/chat", _create(turn_id), stop_at_text=first)
            assert _deltas(first_read) == first
            next_piece.set()
            first_reconnect = _events(client, "/api/chat", _attach(turn_id), stop_at_text=second)
            assert _deltas(first_reconnect) == first + second
            final_piece.set()
            second_reconnect = _events(client, "/api/chat", _attach(turn_id))
            assert _deltas(second_reconnect) == first + second + last
            assert dict(second_reconnect)["done"]["answer"] == first + second + last
        with _app_process(db_database, tmp_path, upstream) as (client, _):
            client.cookies.update(cookies)
            recovered = client.get(f"/api/chat/turn/{turn_id}")
            assert recovered.status_code == 200
            result = recovered.json()
            assert result["status"] == "completed"
            assert result["messages"][-1]["content"] == first + second + last
            _sign_in(client, 1)
            assert client.get(f"/api/chat/turn/{turn_id}").status_code == 404
        assert len(upstream.requests()) == 1
        assert db_database.query_one(
            "SELECT COUNT(*) AS n FROM question_events WHERE turn_id=%s", (turn_id,),
        )["n"] == 1
        calls = db_database.query_all("SELECT total_tokens FROM model_calls WHERE turn_id=%s", (turn_id,))
        assert calls == [{"total_tokens": KNOWN_USAGE["total_tokens"]}]
        usage = DbUsageStore(db_database)
        assert usage.get_used(TODAY, "user1") == usage.get_total(TODAY) == KNOWN_USAGE["total_tokens"]


def test_killed_generation_restores_only_saved_prefix_until_student_followup(db_database, tmp_path):
    seed_accounts(db_database)
    prefix, tail = "已保存前缀。", "正常结束。"
    turn_id, followup_id = "hard-restart-original", "student-requested-followup"
    gate = threading.Event()
    with _upstream([(prefix, 0), (tail, 0)], {(1, 1): gate}) as upstream:
        with _app_process(db_database, tmp_path, upstream) as (client, process):
            _sign_in(client)
            cookies = dict(client.cookies)
            events = _events(client, "/api/chat", _create(turn_id), stop_at_text=prefix)
            assert _deltas(events) == prefix
            _wait_for_checkpoint(db_database, turn_id, prefix)
            process.terminate()
            process.join(timeout=10)
            assert not process.is_alive()
        gate.set()
        with _app_process(db_database, tmp_path, upstream) as (client, _):
            client.cookies.update(cookies)
            for _ in range(2):
                history = client.get("/api/history").json()
                assert not history.get("generation")
                assert [(message["role"], message["turn_id"]) for message in history["history"]] == [
                    ("user", turn_id), ("assistant", turn_id),
                ]
                assert history["history"][-1]["status"] == "interrupted"
                assert history["history"][-1]["content"] == prefix
            assert len(upstream.requests()) == 1
            replay = _events(client, "/api/chat", _attach(turn_id))
            assert dict(replay)["done"]["generation_status"] == "interrupted"
            assert dict(replay)["done"]["answer"] == prefix
            assert len(upstream.requests()) == 1
            call = db_database.query_one("SELECT total_tokens FROM model_calls WHERE turn_id=%s", (turn_id,))
            assert call == {"total_tokens": None}
            usage = DbUsageStore(db_database)
            assert usage.get_questions(TODAY) == 1
            assert usage.get_used(TODAY, "user1") == usage.get_total(TODAY) == 0
            followup = _events(client, "/api/chat", {**_create(followup_id), "message": "把上一步讲完"})
            assert dict(followup)["start"]["message"] == "把上一步讲完"
            assert dict(followup)["done"]["answer"] == prefix + tail
            assert client.get(f"/api/chat/turn/{turn_id}").json()["messages"][-1]["content"] == prefix
            assert client.get(f"/api/chat/turn/{followup_id}").json()["messages"][0]["content"] == "把上一步讲完"
            assert len(upstream.requests()) == 2
            assert usage.get_questions(TODAY) == 2
            assert usage.get_used(TODAY, "user1") == usage.get_total(TODAY) == KNOWN_USAGE["total_tokens"]


def test_killed_generation_settles_reported_usage_once_on_restart(db_database, tmp_path):
    seed_accounts(db_database)
    answer = "报告用量后断开。"
    turn_id = "reported-usage-before-hard-restart"
    gate = threading.Event()
    with _upstream([(answer, 0)], {(1, "usage"): gate}) as upstream:
        with _app_process(db_database, tmp_path, upstream) as (client, process):
            _sign_in(client)
            assert _deltas(_events(client, "/api/chat", _create(turn_id), stop_at_text=answer)) == answer
            cutoff = time.monotonic() + 10
            while time.monotonic() < cutoff:
                pending = db_database.query_one(
                    "SELECT state,total_tokens FROM model_call_journal WHERE turn_id=%s", (turn_id,),
                )
                if pending == {"state": "pending", "total_tokens": KNOWN_USAGE["total_tokens"]}:
                    break
                time.sleep(0.05)
            else:
                raise AssertionError("Reported usage was not journaled before stream completion")
            assert DbUsageStore(db_database).get_total(TODAY) == 0
            process.terminate()
            process.join(timeout=10)
            assert not process.is_alive()
        gate.set()
        for _ in range(2):
            with _app_process(db_database, tmp_path, upstream):
                usage = DbUsageStore(db_database)
                assert usage.count_calls(TODAY) == 1
                assert usage.get_questions(TODAY) == 1
                assert usage.get_used(TODAY, "user1") == usage.get_total(TODAY) == KNOWN_USAGE["total_tokens"]
        assert len(upstream.requests()) == 1
