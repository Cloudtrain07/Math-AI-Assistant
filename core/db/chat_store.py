"""Per-account default conversation persisted transactionally in MySQL."""

from __future__ import annotations

import datetime
import json
import uuid


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _uuid():
    return str(uuid.uuid4())


class DbChatStore:
    def __init__(self, db):
        self._db = db

    def _lock(self, cur, username):
        cur.execute(
            (
                "INSERT INTO chat_conversations (id,username,epoch,slot,preset,stage_state) "
                "VALUES (%s,%s,%s,'default',%s,%s) ON DUPLICATE KEY UPDATE username=username"
            ),
            (_uuid(), username, _uuid(), _json(None), _json({})),
        )
        cur.execute(
            (
                "SELECT id,epoch,preset,stage_state FROM chat_conversations WHERE "
                "username=%s AND slot='default' FOR UPDATE"
            ),
            (username,),
        )
        return cur.fetchone()

    def _snapshot(self, cur, row):
        cid = row["id"]
        cur.execute(
            (
                "SELECT m.role,m.content,m.reasoning,m.status,m.image_id,m.image_source "
                "FROM chat_messages m JOIN chat_messages u ON "
                "u.conversation_id=m.conversation_id AND u.turn_id=m.turn_id "
                "AND u.role='user' WHERE m.conversation_id=%s "
                "ORDER BY u.id, CASE WHEN m.role='user' THEN 0 ELSE 1 END"
            ),
            (cid,),
        )
        history, previews = [], []
        for msg in cur.fetchall():
            item = {"role": msg["role"], "content": msg["content"]}
            if msg["role"] == "assistant":
                item.update(reasoning_text=msg["reasoning"], status=msg["status"])
            if msg["image_id"] and msg["image_source"] == "uploaded":
                previews.append({"index": len(history), "id": msg["image_id"]})
            history.append(item)
        cur.execute(
            "SELECT image_id FROM chat_active_images WHERE conversation_id=%s", (cid,)
        )
        active = cur.fetchone()
        return {
            "conversation_id": cid,
            "epoch": row["epoch"],
            "history": history,
            "preset": json.loads(row["preset"]),
            "stage_state": json.loads(row["stage_state"]),
            "active_image_id": active["image_id"] if active else None,
            "image_previews": previews,
        }

    def snapshot(self, username):
        with self._db.transaction() as cur:
            row = self._lock(cur, username)
            return self._snapshot(cur, row)

    def lookup_turn(self, username, turn_id):
        row = self._db.query_one(
            (
                "SELECT m.epoch,m.turn_id, EXISTS(SELECT 1 FROM chat_messages a WHERE "
                "a.conversation_id=m.conversation_id AND a.turn_id=m.turn_id AND "
                "a.role='assistant') AS has_assistant FROM chat_messages m JOIN "
                "chat_conversations c ON c.id=m.conversation_id WHERE c.username=%s AND "
                "c.slot='default' AND m.turn_id=%s AND m.role='user'"
            ),
            (username, turn_id),
        )
        if row:
            row["has_assistant"] = bool(row["has_assistant"])
        return row

    def accept_turn(
        self,
        username,
        *,
        epoch,
        turn_id,
        content,
        preset,
        stage_state,
        image=None,
        inherit_image=True,
        detach_image=False,
        event_date=None,
    ):
        with self._db.transaction() as cur:
            row = self._lock(cur, username)
            if row["epoch"] != epoch:
                return None
            cid = row["id"]
            cur.execute(
                "SELECT epoch FROM chat_messages WHERE conversation_id=%s AND turn_id=%s AND role='user'",
                (cid, turn_id),
            )
            existing = cur.fetchone()
            if existing:
                return self._snapshot(cur, row) if existing["epoch"] == epoch else None
            image_id, source = None, None
            if detach_image:
                cur.execute(
                    "DELETE FROM chat_active_images WHERE conversation_id=%s", (cid,)
                )
            if image:
                image_id, source = image["id"], "uploaded"
                cur.execute(
                    (
                        "INSERT INTO chat_images "
                        "(conversation_id,id,mime_type,width,height,byte_length,data) VALUES "
                        "(%s,%s,%s,%s,%s,%s,_binary %s)"
                    ),
                    (
                        cid,
                        image_id,
                        image["mime_type"],
                        image.get("width"),
                        image.get("height"),
                        len(image["data"]),
                        image["data"],
                    ),
                )
                cur.execute(
                    (
                        "INSERT INTO chat_active_images (conversation_id,image_id) VALUES (%s,%s) ON "
                        "DUPLICATE KEY UPDATE image_id=VALUES(image_id)"
                    ),
                    (cid, image_id),
                )
            elif inherit_image:
                cur.execute(
                    "SELECT image_id FROM chat_active_images WHERE conversation_id=%s",
                    (cid,),
                )
                active = cur.fetchone()
                if active:
                    image_id, source = active["image_id"], "inherited"
            cur.execute(
                (
                    "INSERT INTO chat_messages "
                    "(conversation_id,turn_id,epoch,role,content,reasoning,status,image_id,image_source) "
                    "VALUES (%s,%s,%s,'user',%s,'','accepted',%s,%s)"
                ),
                (cid, turn_id, epoch, content, image_id, source),
            )
            cur.execute(
                "UPDATE chat_conversations SET preset=%s,stage_state=%s WHERE id=%s",
                (_json(preset), _json(stage_state), cid),
            )
            cur.execute(
                "INSERT INTO question_events (account,event_date,created_at) VALUES (%s,%s,UTC_TIMESTAMP())",
                (username, event_date or datetime.date.today()),
            )
            row["preset"], row["stage_state"] = _json(preset), _json(stage_state)
            return self._snapshot(cur, row)

    def finish_turn(
        self, username, *, epoch, turn_id, content, reasoning="", status="completed"
    ):
        with self._db.transaction() as cur:
            row = self._lock(cur, username)
            if row["epoch"] != epoch:
                return False
            cid = row["id"]
            cur.execute(
                "SELECT id FROM chat_messages WHERE conversation_id=%s AND "
                "turn_id=%s AND epoch=%s AND role='user'",
                (cid, turn_id, epoch),
            )
            if not cur.fetchone():
                return False
            cur.execute(
                "SELECT id FROM chat_messages WHERE conversation_id=%s AND turn_id=%s AND role='assistant'",
                (cid, turn_id),
            )
            if not cur.fetchone():
                cur.execute(
                    (
                        "INSERT INTO chat_messages "
                        "(conversation_id,turn_id,epoch,role,content,reasoning,status) VALUES "
                        "(%s,%s,%s,'assistant',%s,%s,%s)"
                    ),
                    (cid, turn_id, epoch, content, reasoning, status),
                )
            return True

    def clear(self, username):
        with self._db.transaction() as cur:
            row = self._lock(cur, username)
            cid = row["id"]
            cur.execute("DELETE FROM chat_messages WHERE conversation_id=%s", (cid,))
            cur.execute(
                "DELETE FROM chat_active_images WHERE conversation_id=%s", (cid,)
            )
            cur.execute("DELETE FROM chat_images WHERE conversation_id=%s", (cid,))
            row["epoch"] = _uuid()
            row["preset"], row["stage_state"] = _json(None), _json({})
            cur.execute(
                "UPDATE chat_conversations SET epoch=%s,preset=%s,stage_state=%s WHERE id=%s",
                (row["epoch"], row["preset"], row["stage_state"], cid),
            )
            return self._snapshot(cur, row)

    def remove_image(self, username):
        with self._db.transaction() as cur:
            row = self._lock(cur, username)
            cur.execute(
                "DELETE FROM chat_active_images WHERE conversation_id=%s", (row["id"],)
            )
            return self._snapshot(cur, row)

    def get_image(self, username, image_id):
        return self._db.query_one(
            (
                "SELECT i.id,i.mime_type,i.width,i.height,i.byte_length,i.data FROM "
                "chat_images i JOIN chat_conversations c ON c.id=i.conversation_id WHERE "
                "c.username=%s AND c.slot='default' AND i.id=%s"
            ),
            (username, image_id),
        )
