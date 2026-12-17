"""The review queue for "wrong" marks from the feed, run inside the API container by
the review worker's dispatcher and wrappers (ops/review-worker):

    python -m app.review pending                 marks waiting for review, grouped by night
    python -m app.review take <request> <id>...  hands marks to a review request
    python -m app.review marks <request>         the marks of a request
    python -m app.review feed <from> <to>        feed rows between two ISO timestamps
    python -m app.review set <push id> <nothing|warning|siren|clear|right> [note]

"set" records what a review settled a feed entry should have been ("right" clears it).
It never touches what was sent or the detector.
"""
import asyncio
import json
import os
import re
import sys
from datetime import datetime, timedelta

import asyncpg

VERDICTS = ("nothing", "warning", "siren", "clear")
REQUEST = re.compile(r"^[0-9]{8}-[0-9]{6}-[a-z0-9-]{1,40}$")
NIGHT_GAP = timedelta(hours=6)


def group_marks(marks: list[dict], gap: timedelta = NIGHT_GAP) -> list[list[dict]]:
    """Marks on decisions close in time (one attack night) go to one review."""
    groups: list[list[dict]] = []
    for mark in sorted(marks, key=lambda m: m["ts"]):
        if groups and mark["ts"] - groups[-1][-1]["ts"] <= gap:
            groups[-1].append(mark)
        else:
            groups.append([mark])
    return groups


def _plain(row) -> dict:
    out = {}
    for key, value in dict(row).items():
        out[key] = value.isoformat() if isinstance(value, datetime) else value
    return out


MARKS_SQL = """
    SELECT f.id, f.push_id, f.expected, f.model, left(f.token, 8) AS device,
           f.created_at, f.request, p.channel, p.msg_id, p.ts, p.type, p.severity,
           p.pushed, p.text
    FROM feedback f JOIN pushes p ON p.id = f.push_id
"""


async def run(conn: asyncpg.Connection, cmd: str, args: list[str]) -> object:
    if cmd == "pending":
        rows = await conn.fetch(MARKS_SQL + " WHERE f.request IS NULL ORDER BY p.ts")
        return [[_plain(m) for m in group] for group in group_marks([dict(r) for r in rows])]
    if cmd == "take" and len(args) >= 2 and REQUEST.match(args[0]):
        ids = [int(a) for a in args[1:]]
        result = await conn.execute(
            "UPDATE feedback SET request = $1 WHERE id = ANY($2::bigint[]) AND request IS NULL",
            args[0], ids,
        )
        return {"taken": int(result.split()[-1])}
    if cmd == "marks" and len(args) == 1 and REQUEST.match(args[0]):
        rows = await conn.fetch(MARKS_SQL + " WHERE f.request = $1 ORDER BY p.ts", args[0])
        return [_plain(r) for r in rows]
    if cmd == "feed" and len(args) == 2:
        start, end = (datetime.fromisoformat(a) for a in args)
        rows = await conn.fetch(
            """SELECT id, channel, msg_id, ts, type, severity, pushed, review_verdict, text
               FROM pushes WHERE ts >= $1 AND ts <= $2 ORDER BY ts, id""",
            start, end,
        )
        return [_plain(r) for r in rows]
    if cmd == "set" and len(args) in (2, 3) and args[1] in (*VERDICTS, "right"):
        verdict = None if args[1] == "right" else args[1]
        note = args[2][:500] if len(args) == 3 else None
        result = await conn.execute(
            """UPDATE pushes SET review_verdict = $2, review_note = $3, reviewed_at = now()
               WHERE id = $1""",
            int(args[0]), verdict, note,
        )
        return {"updated": int(result.split()[-1])}
    raise SystemExit(__doc__)


async def main(argv: list[str]) -> None:
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        result = await run(conn, argv[0] if argv else "", argv[1:])
    finally:
        await conn.close()
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
