"""MySQL provider preferences scoped to the authenticated account."""

from core.db.connection import Database

_SELECT = "SELECT provider_id, updated_at FROM account_preferences WHERE username = %s"


def _preference(row: dict | None) -> dict:
    if row is None:
        return {"provider_id": None, "revision": None}
    return {
        "provider_id": row["provider_id"],
        "revision": row["updated_at"].isoformat(timespec="microseconds") + "Z",
    }


def read_provider(db: Database, username: str) -> dict:
    return _preference(db.query_one(_SELECT, (username,)))


def write_provider(
    db: Database, username: str, provider_id: str, expected_revision: str | None,
) -> tuple[bool, dict]:
    with db.transaction() as cursor:
        # Lock the existing account even when there is no preference row yet.
        cursor.execute("SELECT username FROM accounts WHERE username = %s FOR UPDATE", (username,))
        if cursor.fetchone() is None:
            return False, _preference(None)
        cursor.execute(_SELECT + " FOR UPDATE", (username,))
        row = cursor.fetchone()
        current = _preference(row)
        if current["revision"] != expected_revision:
            return False, current
        if row is None:
            cursor.execute(
                "INSERT INTO account_preferences (username, provider_id, updated_at)"
                " VALUES (%s, %s, UTC_TIMESTAMP(6))",
                (username, provider_id),
            )
        else:
            cursor.execute(
                "UPDATE account_preferences SET provider_id = %s,"
                " updated_at = GREATEST(UTC_TIMESTAMP(6), TIMESTAMPADD(MICROSECOND, 1, updated_at))"
                " WHERE username = %s",
                (provider_id, username),
            )
        cursor.execute(_SELECT, (username,))
        return True, _preference(cursor.fetchone())
