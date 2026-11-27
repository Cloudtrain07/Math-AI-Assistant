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
                "SELECT m.id,m.turn_id,m.role,m.content,m.reasoning,m.status,m.image_id,m.image_source "
                "FROM chat_messages m JOIN chat_messages u ON "
                "u.conversation_id=m.conversation_id AND u.turn_id=m.turn_id "
                "AND u.role='user' WHERE m.conversation_id=%s "
                "ORDER BY u.id, CASE WHEN m.role='user' THEN 0 ELSE 1 END"
            ),
            (cid,),
        )
        history, previews = [], []
        for msg in cur.fetchall():
            item = {"id": msg["id"], "turn_id": msg["turn_id"], "role": msg["role"], "content": msg["content"], "status": msg["status"]}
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
                "SELECT m.epoch,m.turn_id, (SELECT a.status FROM chat_messages a WHERE "
                "a.conversation_id=m.conversation_id AND a.turn_id=m.turn_id AND "
                "a.role='assistant') AS assistant_status FROM chat_messages m JOIN "
                "chat_conversations c ON c.id=m.conversation_id WHERE c.username=%s AND "
                "c.slot='default' AND m.turn_id=%s AND m.role='user'"
            ),
            (username, turn_id),
        )
        if row:
            row["has_assistant"] = row["assistant_status"] not in (None, "running")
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
                "INSERT INTO chat_messages (conversation_id,turn_id,epoch,role,content,reasoning,status) "
                "VALUES (%s,%s,%s,'assistant','','','running')",
                (cid, turn_id, epoch),
            )
            cur.execute(
                "UPDATE chat_conversations SET preset=%s,stage_state=%s WHERE id=%s",
                (_json(preset), _json(stage_state), cid),
            )
            cur.execute(
                "INSERT INTO question_events (account,event_date,created_at,turn_id) VALUES (%s,%s,UTC_TIMESTAMP(),%s)",
                (username, event_date or datetime.date.today(), turn_id),
            )
            row["preset"], row["stage_state"] = _json(preset), _json(stage_state)
            return self._snapshot(cur, row)

    def checkpoint_turn(self, username, *, epoch, turn_id, content, reasoning=""):
        """Persist a growing prefix only while this accepted turn is running."""
        with self._db.transaction() as cur:
            row = self._lock(cur, username)
            if row["epoch"] != epoch:
                return False
            cur.execute(
                "SELECT content,reasoning,status FROM chat_messages WHERE conversation_id=%s "
                "AND turn_id=%s AND epoch=%s AND role='assistant' FOR UPDATE",
                (row["id"], turn_id, epoch),
            )
            current = cur.fetchone()
            if not current or current["status"] != "running":
                return False
            # Ignore stale out-of-order checkpoints rather than shortening a committed prefix.
            if not content.startswith(current["content"]) or not reasoning.startswith(current["reasoning"]):
                return False
            cur.execute(
                "UPDATE chat_messages SET content=%s,reasoning=%s WHERE conversation_id=%s "
                "AND turn_id=%s AND epoch=%s AND role='assistant' AND status='running'",
                (content, reasoning, row["id"], turn_id, epoch),
            )
            return True

    def finish_turn(self, username, *, epoch, turn_id, content, reasoning="", status="completed"):
        if status not in ("completed", "interrupted", "error"):
            raise ValueError("invalid terminal status")
        with self._db.transaction() as cur:
            row = self._lock(cur, username)
            if row["epoch"] != epoch:
                return False
            cur.execute(
                "SELECT content,reasoning,status FROM chat_messages WHERE conversation_id=%s "
                "AND turn_id=%s AND epoch=%s AND role='assistant' FOR UPDATE",
                (row["id"], turn_id, epoch),
            )
            current = cur.fetchone()
            if not current:
                # Compatibility for turns accepted before upgrading from v4.
                cur.execute("SELECT id FROM chat_messages WHERE conversation_id=%s AND turn_id=%s AND epoch=%s AND role='user'", (row["id"], turn_id, epoch))
                if not cur.fetchone():
                    return False
                cur.execute("INSERT INTO chat_messages (conversation_id,turn_id,epoch,role,content,reasoning,status) VALUES (%s,%s,%s,'assistant',%s,%s,%s)", (row["id"], turn_id, epoch, content, reasoning, status))
                return True
            if current["status"] != "running":
                return current["status"] == status and current["content"] == content and current["reasoning"] == reasoning
            # The core final formatter may normalize math. It is authoritative for terminal content.
            cur.execute(
                "UPDATE chat_messages SET content=%s,reasoning=%s,status=%s WHERE conversation_id=%s "
                "AND turn_id=%s AND epoch=%s AND role='assistant' AND status='running'",
                (content, reasoning, status, row["id"], turn_id, epoch),
            )
            return True

    def recover_interrupted(self):
        """Single-worker startup: no in-process producer survived the restart."""
        with self._db.transaction() as cur:
            cur.execute("UPDATE chat_messages SET status='interrupted' WHERE role='assistant' AND status='running'")
            # v4 could leave an accepted user without an assistant after a crash.
            cur.execute(
                "INSERT INTO chat_messages (conversation_id,turn_id,epoch,role,content,reasoning,status) "
                "SELECT u.conversation_id,u.turn_id,u.epoch,'assistant','','','interrupted' "
                "FROM chat_messages u LEFT JOIN chat_messages a ON a.conversation_id=u.conversation_id "
                "AND a.turn_id=u.turn_id AND a.role='assistant' WHERE u.role='user' AND a.id IS NULL"
            )

    def turn(self, username, turn_id):
        snap = self.snapshot(username)
        history = snap["history"]
        for index, item in enumerate(history):
            if item["role"] == "user" and item["turn_id"] == turn_id:
                messages = [item]
                if index + 1 < len(history) and history[index + 1].get("turn_id") == turn_id:
                    messages.append(history[index + 1])
                status = messages[-1]["status"] if len(messages) > 1 else "interrupted"
                result = {"turn_id": turn_id, "status": status, "messages": messages, "history_length": index,
                          "active_preview_id": snap["active_image_id"]}
                preview = next((entry["id"] for entry in snap["image_previews"] if entry["index"] == index), None)
                if preview:
                    result["preview_id"] = preview
                return result
        return None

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
