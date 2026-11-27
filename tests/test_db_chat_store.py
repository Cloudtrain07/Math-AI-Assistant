import uuid

from core.db.chat_store import DbChatStore
from db_support import db_database, mysql_params, seed_accounts  # noqa: F401


def test_persist_clear_and_account_isolation(db_database):
    seed_accounts(db_database)
    store = DbChatStore(db_database)
    start = store.snapshot("user1")
    turn = str(uuid.uuid4())
    image_id = str(uuid.uuid4())
    args = dict(
        epoch=start["epoch"],
        turn_id=turn,
        content="问题",
        preset={"mode": "hint"},
        stage_state={"step": 1},
        image={"id": image_id, "mime_type": "image/png", "data": b"\x89PNG\x00\xff"},
    )
    accepted = store.accept_turn("user1", **args)
    assert [
        (message["role"], message["turn_id"], message["status"], message["content"])
        for message in accepted["history"]
    ] == [("user", turn, "accepted", "问题"), ("assistant", turn, "running", "")]
    assert accepted["image_previews"] == [{"index": 0, "id": image_id}]
    assert store.accept_turn("user1", **args) == accepted
    assert db_database.query_one("SELECT COUNT(*) AS n FROM question_events")["n"] == 1
    assert store.get_image("user2", image_id) is None
    assert store.get_image("user1", image_id)["data"] == b"\x89PNG\x00\xff"
    assert store.lookup_turn("user1", turn)["has_assistant"] is False
    assert store.finish_turn(
        "user1", epoch=start["epoch"], turn_id=turn, content="答案", reasoning="思考"
    )
    assert store.finish_turn(
        "user1", epoch=start["epoch"], turn_id=turn, content="答案", reasoning="思考"
    )
    assert not store.finish_turn(
        "user1", epoch=start["epoch"], turn_id=turn, content="重复"
    )
    assert store.snapshot("user1")["history"][-1]["content"] == "答案"
    assert store.lookup_turn("user1", turn)["has_assistant"] is True
    store.remove_image("user1")
    assert store.snapshot("user1")["image_previews"] == [{"index": 0, "id": image_id}]
    second = store.clear("user1")
    assert second["epoch"] != start["epoch"] and second["history"] == []
    assert store.get_image("user1", image_id) is None
    assert not store.finish_turn(
        "user1", epoch=start["epoch"], turn_id=turn, content="迟到"
    )
    assert store.accept_turn("user1", **args) is None
    assert not store.checkpoint_turn("user1", epoch=start["epoch"], turn_id=turn, content="迟到")


def test_inherited_image_is_immutable_and_remove_detaches(db_database):
    seed_accounts(db_database)
    store = DbChatStore(db_database)
    epoch = store.snapshot("user1")["epoch"]
    image_id = str(uuid.uuid4())
    common = dict(epoch=epoch, preset=None, stage_state={})
    store.accept_turn(
        "user1",
        turn_id=str(uuid.uuid4()),
        content="一",
        image={"id": image_id, "mime_type": "image/png", "data": b"x"},
        **common,
    )
    store.accept_turn("user1", turn_id=str(uuid.uuid4()), content="二", **common)
    store.remove_image("user1")
    store.accept_turn("user1", turn_id=str(uuid.uuid4()), content="三", **common)
    assert store.snapshot("user1")["image_previews"] == [{"index": 0, "id": image_id}]
    rows = db_database.query_all("SELECT image_source FROM chat_messages WHERE role='user' ORDER BY id")
    assert [r["image_source"] for r in rows] == ["uploaded", "inherited", None]


def test_large_binary_roundtrip_and_long_turn_id(db_database):
    import os

    seed_accounts(db_database)
    store = DbChatStore(db_database)
    epoch = store.snapshot("user1")["epoch"]
    data = os.urandom(10 * 1024 * 1024)
    image_id = str(uuid.uuid4())
    turn = "x" * 100
    store.accept_turn(
        "user1",
        epoch=epoch,
        turn_id=turn,
        content="图",
        preset=None,
        stage_state={},
        image={
            "id": image_id,
            "mime_type": "image/png",
            "width": 23,
            "height": 42,
            "data": data,
        },
    )
    image = store.get_image("user1", image_id)
    assert image["data"] == data
    assert (image["width"], image["height"], image["byte_length"]) == (
        23,
        42,
        len(data),
    )
    assert store.lookup_turn("user1", turn)["turn_id"] == turn


def test_accept_failure_rolls_back_image_and_state(db_database):
    import pytest

    seed_accounts(db_database)
    store = DbChatStore(db_database)
    before = store.snapshot("user1")
    image_id = str(uuid.uuid4())
    # Missing required question event fields forces a failure after writes.
    db_database.execute(
        "ALTER TABLE question_events ADD COLUMN required_test INT NOT NULL"
    )
    with pytest.raises(Exception):
        store.accept_turn(
            "user1",
            epoch=before["epoch"],
            turn_id=str(uuid.uuid4()),
            content="x",
            preset={"x": 1},
            stage_state={"x": 2},
            image={"id": image_id, "mime_type": "image/png", "data": b"x"},
        )
    assert store.snapshot("user1") == before
    assert store.get_image("user1", image_id) is None


def test_late_answer_keeps_original_turn_order(db_database):
    seed_accounts(db_database)
    store = DbChatStore(db_database)
    epoch = store.snapshot("user1")["epoch"]
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    for turn in (first, second):
        store.accept_turn(
            "user1",
            epoch=epoch,
            turn_id=turn,
            content=turn,
            preset=None,
            stage_state={},
        )
    assert store.finish_turn(
        "user1", epoch=epoch, turn_id=second, content="second answer"
    )
    assert store.finish_turn(
        "user1", epoch=epoch, turn_id=first, content="first answer"
    )
    assert [m["content"] for m in store.snapshot("user1")["history"]] == [
        first,
        "first answer",
        second,
        "second answer",
    ]
