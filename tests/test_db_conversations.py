"""Conversation identity fences for the real MySQL store."""

from core.db import migrations
from core.db.chat_store import DbChatStore, ProjectPinConflict
import pytest
from core.compressor import PersistedHistoryCompressor
from db_support import db_database, mysql_params, seed_accounts


def test_scoped_history_summary_and_deletion(db_database):
    seed_accounts(db_database)
    store = DbChatStore(db_database)
    first, second = (store.scoped(store.create("user1")["id"]) for _ in range(2))
    assert len(store.list("user1")) == 2
    assert store.list("user2") == []
    assert first.get("user2") is None
    assert first.rename("user1", "几何")["title"] == "几何"
    assert second.rename("user1", "代数")["title"] == "代数"

    def accept(chat, label):
        epoch = chat.snapshot("user1")["epoch"]
        image = {"id": label, "mime_type": "image/png", "data": label.encode()}
        assert chat.accept_turn("user1", epoch=epoch, turn_id=label, content=label,
                                preset={"test": label}, stage_state={}, image=image)
        assert chat.finish_turn("user1", epoch=epoch, turn_id=label, content=label + "答")
        return epoch

    first_epoch, second_epoch = accept(first, "geo"), accept(second, "alg")
    assert first.get_image("user1", "geo")["data"] == b"geo"
    assert second.get_image("user1", "geo") is None
    assert second.get_image("user2", "alg") is None
    assert second.turn("user1", "geo") is None
    assert first.snapshot("user1")["preset"] != second.snapshot("user1")["preset"]

    class Summarizer:
        calls = 0

        def complete(self, messages, **_):
            self.calls += 1
            return messages[-1]["content"]

    client = Summarizer()
    for chat, epoch, label in ((first, first_epoch, "geo"), (second, second_epoch, "alg")):
        history = chat.snapshot("user1")["history"] + [{"role": "user", "content": "再问"}]
        builder = PersistedHistoryCompressor(chat, "user1", epoch)
        summary = builder.get_summary("user1", history, 1, client)
        assert label in summary
        assert builder.covered_count == 2
        recovered = PersistedHistoryCompressor(chat, "user1", epoch)
        assert recovered.get_summary("user1", history, 1, client) == summary
    assert client.calls == 2

    before = db_database.query_all("SELECT username,id FROM chat_conversations")
    questions = db_database.query_all("SELECT * FROM question_events")
    assert first.delete("user1") and first.get("user1") is None
    assert not first.save_summary("user1", first_epoch, 2, 3, "迟到摘要")
    assert not first.finish_turn("user1", epoch=first_epoch, turn_id="geo", content="迟到回答")
    assert second.load_summary("user1", second_epoch)["count"] == 2
    assert second.get_image("user1", "alg")["data"] == b"alg"
    assert len(before) == 2 and len(store.list("user1")) == 1
    assert db_database.query_all("SELECT * FROM question_events") == questions


def test_conversation_migrations_resume_after_ddl(db_database):
    db_database.execute("DELETE FROM schema_migrations WHERE version >= 7")
    assert migrations.run_migrations(db_database) == [7]
    assert migrations.run_migrations(db_database) == []


def test_conversation_metadata_is_account_scoped_and_title_is_written_once(db_database):
    seed_accounts(db_database)
    store = DbChatStore(db_database)
    first, second, manual = (store.scoped(store.create("user1")["id"]) for _ in range(3))
    original = first.get("user1")
    assert first.set_pinned("user2", True) is None
    pinned = first.set_pinned("user1", True)
    assert pinned["pinned_at"] and pinned["updated_at"] == original["updated_at"]
    assert first.set_pinned("user1", True)["pinned_at"] == pinned["pinned_at"]
    second.set_pinned("user1", True)
    assert [row["id"] for row in store.list("user1")][:2] == [second.conversation_id, first.conversation_id]
    assert first.set_pinned("user1", False)["updated_at"] == original["updated_at"]
    assert first.get("user1")["pinned_at"] is None

    def accept(chat, turn_id, title, epoch=None):
        return chat.accept_turn(
            "user1", epoch=epoch or chat.snapshot("user1")["epoch"], turn_id=turn_id,
            content="题目", preset={}, stage_state={}, title_candidate=title,
        )

    assert accept(first, "bad-epoch", "错误", epoch="stale") is None
    assert first.get("user1")["title"] == "新对话"
    assert accept(first, "accepted", "第一道题")
    assert accept(first, "accepted", "重试改名")
    assert first.get("user1")["title"] == "第一道题"
    first.rename("user1", "人工标题")
    assert accept(first, "followup", "追问改名")
    assert first.get("user1")["title"] == "人工标题"
    manual.rename("user1", "新对话")
    assert accept(manual, "manual", "仍不覆盖")
    assert manual.get("user1")["title"] == "新对话"


def test_project_membership_preserves_conversation_and_is_account_scoped(db_database):
    seed_accounts(db_database)
    store = DbChatStore(db_database)
    project = store.create_project("user1", "高考复习")
    pid = project["id"]
    assert store.list_with_projects("user2") == ([], [])
    assert store.create("user2", pid) is None
    assert store.delete_project("user2", pid) is False
    assert store.rename_project("user2", pid, "其他账号") is None
    assert store.rename_project("user1", pid, "几何复习")["name"] == "几何复习"

    own = store.scoped(store.create("user1")["id"])
    other = store.scoped(store.create("user2")["id"])
    assert other.move("user2", pid) is None
    assert store.create("user1", pid)["project_id"] == pid
    pinned = own.set_pinned("user1", True)
    moved = own.move("user1", pid)
    assert moved["updated_at"] == pinned["updated_at"] and moved["pinned_at"] is None
    with pytest.raises(ProjectPinConflict):
        own.set_pinned("user1", True)
    assert own.move("user1", None)["pinned_at"] is None
    own.move("user1", pid)
    epoch = own.snapshot("user1")["epoch"]
    own.accept_turn("user1", epoch=epoch, turn_id="project-turn", content="题目",
                    preset={}, stage_state={}, image={"id": "figure", "mime_type": "image/png", "data": b"figure"})
    current = own.get("user1")
    assert store.delete_project("user1", pid)
    assert own.get("user1") == {**current, "project_id": None}
    assert own.get_image("user1", "figure")["data"] == b"figure"
    assert own.finish_turn("user1", epoch=epoch, turn_id="project-turn", content="回答")
    assert len(own.snapshot("user1")["history"]) == 2


def test_v7_cleanup_preserves_dates_and_pins_outside_projects(db_database):
    seed_accounts(db_database)
    store = DbChatStore(db_database)
    project = store.create_project("user1", "历史项目")
    legacy = store.scoped(store.create("user1", project["id"])["id"])
    recent = store.scoped(store.create("user1")["id"])
    pinned = recent.set_pinned("user1", True)
    db_database.execute("UPDATE chat_conversations SET pinned_at=UTC_TIMESTAMP(6) WHERE id=%s", (legacy.conversation_id,))
    before = legacy.get("user1")
    assert before["pinned_at"]
    db_database.execute("DELETE FROM schema_migrations WHERE version=7")
    assert migrations.run_migrations(db_database) == [7]
    assert legacy.get("user1") == {**before, "pinned_at": None}
    assert recent.get("user1") == pinned
    db_database.execute("DELETE FROM schema_migrations WHERE version=7")
    assert migrations.run_migrations(db_database) == [7]
    assert legacy.get("user1") == {**before, "pinned_at": None}
