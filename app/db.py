from datetime import datetime
from pathlib import Path

import asyncpg

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "schema.sql"


class Database:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, dsn: str) -> "Database":
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=5)
        async with pool.acquire() as conn:
            await conn.execute(SCHEMA_PATH.read_text())
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()

    async def upsert_device(
        self, token: str, warnings: bool | None = None, sound: str | None = None,
        la_start_token: str | None = None, la_update_token: str | None = None,
        critical: bool | None = None, critical_volume: float | None = None,
        model: str | None = None, ios_version: str | None = None,
        reviewer: bool = False, muted: bool | None = None,
    ) -> None:
        await self._pool.execute(
            """INSERT INTO devices (token, updated_at, warnings, sound,
                                    la_start_token, la_update_token,
                                    critical, critical_volume, model, ios_version,
                                    reviewer, muted)
               VALUES ($1, now(), coalesce($2, true), coalesce($3, 'alert.caf'), $4, $5,
                       coalesce($6::boolean, false),
                       coalesce($7::double precision, 1), $8, $9, $10,
                       coalesce($11::boolean, false))
               ON CONFLICT (token) DO UPDATE SET
                   updated_at = now(),
                   warnings = coalesce($2, devices.warnings),
                   sound = coalesce($3, devices.sound),
                   la_start_token = coalesce($4, devices.la_start_token),
                   la_update_token = coalesce($5, devices.la_update_token),
                   critical = coalesce($6::boolean, devices.critical),
                   critical_volume = coalesce($7::double precision,
                                              devices.critical_volume),
                   model = coalesce($8, devices.model),
                   ios_version = coalesce($9, devices.ios_version),
                   reviewer = $10,
                   muted = coalesce($11::boolean, devices.muted)""",
            token, warnings, sound, la_start_token, la_update_token,
            critical, critical_volume, model, ios_version, reviewer, muted,
        )

    async def update_device_prefs(
        self, token: str, warnings: bool | None = None, sound: str | None = None,
        la_start_token: str | None = None, la_update_token: str | None = None,
        critical: bool | None = None, critical_volume: float | None = None,
        muted: bool | None = None,
    ) -> bool:
        result = await self._pool.execute(
            """UPDATE devices SET
                   warnings = coalesce($2, warnings),
                   sound = coalesce($3, sound),
                   la_start_token = coalesce($4, la_start_token),
                   la_update_token = coalesce($5, la_update_token),
                   critical = coalesce($6::boolean, critical),
                   critical_volume = coalesce($7::double precision, critical_volume),
                   muted = coalesce($8::boolean, muted),
                   updated_at = now()
               WHERE token = $1""",
            token, warnings, sound, la_start_token, la_update_token,
            critical, critical_volume, muted,
        )
        return result == "UPDATE 1"

    async def la_start_tokens(self) -> list[str]:
        rows = await self._pool.fetch(
            "SELECT DISTINCT la_start_token FROM devices "
            "WHERE la_start_token IS NOT NULL AND NOT muted"
        )
        return [row["la_start_token"] for row in rows]

    async def la_update_tokens(self) -> list[str]:
        rows = await self._pool.fetch(
            "SELECT DISTINCT la_update_token FROM devices "
            "WHERE la_update_token IS NOT NULL AND NOT muted"
        )
        return [row["la_update_token"] for row in rows]

    async def clear_la_update_tokens(self) -> None:
        await self._pool.execute("UPDATE devices SET la_update_token = NULL")

    async def delete_device(self, token: str) -> None:
        await self._pool.execute("DELETE FROM devices WHERE token = $1", token)

    async def clear_dead_la_token(self, la_token: str) -> None:
        await self._pool.execute(
            """UPDATE devices SET
                   la_start_token = CASE WHEN la_start_token = $1 THEN NULL
                                         ELSE la_start_token END,
                   la_update_token = CASE WHEN la_update_token = $1 THEN NULL
                                          ELSE la_update_token END
               WHERE la_start_token = $1 OR la_update_token = $1""",
            la_token,
        )

    async def device(self, token: str) -> dict | None:
        """One device as a sender needs it, muted or a reviewer's or neither."""
        row = await self._pool.fetchrow(
            "SELECT token, warnings, sound, critical, critical_volume "
            "FROM devices WHERE token = $1", token,
        )
        return dict(row) if row else None

    async def tokens(self) -> list[dict]:
        """The devices that get pushes: not Apple's review devices, not muted ones."""
        rows = await self._pool.fetch(
            "SELECT token, warnings, sound, critical, critical_volume, model, ios_version "
            "FROM devices WHERE NOT reviewer AND NOT muted"
        )
        return [dict(row) for row in rows]

    async def insert_push(
        self, channel: str, type_: str, severity: str, text: str, ts: datetime,
        pushed: bool = True, msg_id: int | None = None,
    ) -> None:
        await self._pool.execute(
            """INSERT INTO pushes (channel, type, severity, text, ts, pushed, msg_id)
               VALUES ($1, $2, $3, $4, $5, $6, $7)""",
            channel, type_, severity, text, ts, pushed, msg_id,
        )

    async def has_push(self, channel: str, type_: str, ts: datetime, text: str) -> bool:
        return bool(await self._pool.fetchval(
            """SELECT 1 FROM pushes
               WHERE channel = $1 AND type = $2 AND ts = $3 AND text = $4 LIMIT 1""",
            channel, type_, ts, text,
        ))

    async def recent_pushes(self, limit: int, before: int | None = None) -> list[dict]:
        rows = await self._pool.fetch(
            """SELECT id, channel, type, severity, text, ts, pushed, msg_id,
                      review_verdict FROM pushes
               WHERE $2::bigint IS NULL
                  OR (ts, id) < (SELECT ts, id FROM pushes WHERE id = $2)
               ORDER BY ts DESC, id DESC LIMIT $1""",
            limit, before,
        )
        return [dict(row) for row in rows]

    async def pushes_since(self, since: datetime) -> list[dict]:
        rows = await self._pool.fetch(
            """SELECT channel, type, severity, text, ts FROM pushes
               WHERE ts >= $1 AND pushed AND type <> 'all_clear'
               ORDER BY ts ASC""",
            since,
        )
        return [dict(row) for row in rows]

    async def last_pushed_threat(self) -> datetime | None:
        return await self._pool.fetchval(
            "SELECT max(ts) FROM pushes WHERE pushed AND type <> 'all_clear'"
        )

    async def last_pushed_clear(self) -> datetime | None:
        return await self._pool.fetchval(
            "SELECT max(ts) FROM pushes WHERE pushed AND type = 'all_clear'"
        )

    async def add_feedback(self, push_id: int, token: str, expected: str) -> str:
        """Stores a device's "wrong" mark; returns "ok", "unknown device" or "unknown alert".

        Marking again with another verdict puts the mark back in the queue."""
        async with self._pool.acquire() as conn, conn.transaction():
            device = await conn.fetchrow(
                "SELECT model, reviewer FROM devices WHERE token = $1", token,
            )
            if device is None or device["reviewer"]:
                return "unknown device"
            if not await conn.fetchval("SELECT 1 FROM pushes WHERE id = $1", push_id):
                return "unknown alert"
            await conn.execute(
                """INSERT INTO feedback (push_id, token, expected, model)
                   VALUES ($1, $2, $3, $4)
                   ON CONFLICT (push_id, token) DO UPDATE SET
                       expected = EXCLUDED.expected,
                       model = EXCLUDED.model,
                       created_at = CASE WHEN feedback.expected = EXCLUDED.expected
                                         THEN feedback.created_at ELSE now() END,
                       request = CASE WHEN feedback.expected = EXCLUDED.expected
                                      THEN feedback.request ELSE NULL END""",
                push_id, token, expected, device["model"],
            )
            return "ok"

    async def withdraw_feedback(self, push_id: int, token: str) -> str:
        """Removes a mark still waiting for review: "ok", "unknown" or "taken"."""
        async with self._pool.acquire() as conn, conn.transaction():
            request = await conn.fetchrow(
                "SELECT request FROM feedback WHERE push_id = $1 AND token = $2 FOR UPDATE",
                push_id, token,
            )
            if request is None:
                return "unknown"
            if request["request"] is not None:
                return "taken"
            await conn.execute(
                "DELETE FROM feedback WHERE push_id = $1 AND token = $2", push_id, token,
            )
            return "ok"
