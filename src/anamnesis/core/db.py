"""Async SQLite store for threads and messages (with FTS5 keyword search)."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import TracebackType
from typing import Any

import aiosqlite

from anamnesis.core.models import ImportedConversation, Message, Role, SearchHit, Thread

SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    id            TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    model         TEXT NOT NULL DEFAULT '',  -- unused; kept for old databases
    system_prompt TEXT,                      -- unused; kept for old databases
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id  TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    role       TEXT NOT NULL CHECK (role IN ('system', 'user', 'assistant')),
    content    TEXT NOT NULL,
    provider   TEXT,
    model      TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id, id);
CREATE INDEX IF NOT EXISTS idx_threads_updated ON threads(updated_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts
    USING fts5(content, content='messages', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content) VALUES ('delete', old.id, old.content);
END;
CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content) VALUES ('delete', old.id, old.content);
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;
-- Each time an agent used the memory over MCP (shown in `anam status`).
CREATE TABLE IF NOT EXISTS lookups (
    ts     REAL NOT NULL,
    tool   TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_lookups_ts ON lookups(ts);
CREATE TABLE IF NOT EXISTS ingest_state (
    path       TEXT PRIMARY KEY,
    signature  TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""

# Columns added after the first release; added in place on open (old databases keep working).
_MIGRATIONS: dict[str, list[tuple[str, str]]] = {
    "threads": [
        ("source", "TEXT NOT NULL DEFAULT 'anamnesis'"),
        ("project", "TEXT"),
        ("external_id", "TEXT"),
    ],
    # origin: id of the device a message was synced from (NULL = created on this device).
    "messages": [("external_id", "TEXT"), ("origin", "TEXT")],
}
_POST_MIGRATION = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_threads_external ON threads(source, external_id)
    WHERE external_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_external ON messages(thread_id, external_id)
    WHERE external_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_threads_source ON threads(source, updated_at DESC);
UPDATE threads SET source = 'anamnesis' WHERE source = 'nexus';  -- pre-rename native chats
"""

_THREAD_COLS = "id, title, created_at, updated_at, source, project, external_id"
_MSG_COLS = "id, thread_id, role, content, provider, model, created_at"


class ThreadNotFoundError(LookupError):
    pass


_STOPWORDS = frozenset(
    """a an and are as at be but by can could did do does for from had has have how i if in is
    it its me my of on or our so than that the their them then there these this to was we were
    what when where which who why will with would you your about into just also not no yes
    der die das und ist ich wir""".split()
)


def _fts_query(text: str, all_words: bool = False) -> str | None:
    """Turn free text into a safe FTS5 query: quoted tokens, OR-ed (or AND-ed), prefix-matched.

    Filler words are dropped (they match everything and drown out the real terms) unless the
    query consists only of them.
    """
    tokens = re.findall(r"\w+", text)
    meaningful = [t for t in tokens if t.lower() not in _STOPWORDS and len(t) > 1]
    tokens = meaningful or tokens
    if not tokens:
        return None
    return (" AND " if all_words else " OR ").join(f'"{t}"*' for t in tokens)


class Database:
    """Thin async repository over SQLite. Use as `async with Database(path) as db:`."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None

    async def open(self) -> Database:
        if self._conn is None:
            if str(self.path) != ":memory:":
                self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = await aiosqlite.connect(self.path)
            self._conn.row_factory = aiosqlite.Row
            await self._conn.execute("PRAGMA journal_mode=WAL")
            await self._conn.execute("PRAGMA foreign_keys=ON")
            await self._conn.execute("PRAGMA busy_timeout=5000")
            await self._conn.executescript(SCHEMA)
            await self._migrate()
            await self._conn.commit()
        return self

    async def _migrate(self) -> None:
        conn = self.conn
        for table, columns in _MIGRATIONS.items():
            async with conn.execute(f"PRAGMA table_info({table})") as cur:
                existing = {row[1] for row in await cur.fetchall()}
            for name, decl in columns:
                if name not in existing:
                    await conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        await conn.executescript(_POST_MIGRATION)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def __aenter__(self) -> Database:
        return await self.open()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not open")
        return self._conn

    @contextlib.asynccontextmanager
    async def _write(self) -> AsyncIterator[aiosqlite.Connection]:
        """One write transaction: commit on success, ALWAYS roll back on failure/cancellation.

        Without the rollback a failed statement leaves sqlite3's implicit transaction open,
        holding the WAL write lock and blocking every other process (TUI <-> web server).
        """
        conn = self.conn
        try:
            yield conn
            await conn.commit()
        except BaseException:
            await asyncio.shield(conn.rollback())
            raise

    async def _fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[aiosqlite.Row]:
        async with self.conn.execute(sql, params) as cur:
            return list(await cur.fetchall())

    # ---------- threads ----------

    async def create_thread(self, title: str, source: str = "anamnesis") -> Thread:
        """A thread with no external id (the old in-app chats were stored like this)."""
        now = time.time()
        thread = Thread(
            id=uuid.uuid4().hex, title=title, created_at=now, updated_at=now, source=source
        )
        async with self._write() as conn:
            await conn.execute(
                "INSERT INTO threads(id, title, model, created_at, updated_at, source) "
                "VALUES (?, ?, '', ?, ?, ?)",
                (thread.id, thread.title, now, now, source),
            )
        return thread

    async def get_thread(self, thread_id: str) -> Thread:
        rows = await self._fetchall(
            f"SELECT {_THREAD_COLS} FROM threads WHERE id = ?", (thread_id,)
        )
        if not rows:
            raise ThreadNotFoundError(thread_id)
        return Thread(**dict(rows[0]))

    async def list_threads(
        self, limit: int = 200, source: str | None = None, project: str | None = None
    ) -> list[Thread]:
        where, params = _thread_filter(source, project)
        rows = await self._fetchall(
            f"SELECT {_THREAD_COLS} FROM threads t {where} ORDER BY updated_at DESC LIMIT ?",
            (*params, limit),
        )
        return [Thread(**dict(r)) for r in rows]

    async def source_counts(self) -> dict[str, int]:
        rows = await self._fetchall(
            "SELECT source, COUNT(*) AS n FROM threads GROUP BY source ORDER BY n DESC"
        )
        return {r["source"]: int(r["n"]) for r in rows}

    async def archive_summary(self, since: float) -> dict[str, Any]:
        """Conversations holding messages, per source, and how many were active since `since`."""
        rows = await self._fetchall(
            """SELECT t.source AS source, COUNT(*) AS n,
                      SUM(CASE WHEN m.last >= ? THEN 1 ELSE 0 END) AS recent
               FROM threads t
               JOIN (SELECT thread_id, MAX(created_at) AS last FROM messages GROUP BY thread_id) m
                 ON m.thread_id = t.id
               GROUP BY t.source ORDER BY n DESC""",
            (since,),
        )
        first = await self._fetchall("SELECT MIN(created_at) AS first, COUNT(*) AS n FROM messages")
        return {
            "sources": {r["source"]: (int(r["n"]), int(r["recent"] or 0)) for r in rows},
            "first": first[0]["first"],
            "messages": int(first[0]["n"]),
        }

    async def indexable_count(self, min_chars: int) -> int:
        """Messages semantic search embeds: not system, at least `min_chars` of text."""
        rows = await self._fetchall(
            "SELECT COUNT(*) AS n FROM messages WHERE role != 'system' "
            "AND LENGTH(TRIM(content, ' ' || char(9, 10, 13))) >= ?",
            (min_chars,),
        )
        return int(rows[0]["n"])

    async def ingested_paths(self) -> list[str]:
        """Keys of imported files: "<source>:<path>"."""
        rows = await self._fetchall("SELECT path FROM ingest_state")
        return [r["path"] for r in rows]

    async def record_lookup(self, tool: str, detail: str = "") -> None:
        async with self._write() as conn:
            await conn.execute(
                "INSERT INTO lookups (ts, tool, detail) VALUES (?, ?, ?)",
                (time.time(), tool, detail[:200]),
            )

    async def lookup_count(self, since: float) -> int:
        rows = await self._fetchall("SELECT COUNT(*) AS n FROM lookups WHERE ts >= ?", (since,))
        return int(rows[0]["n"])

    async def update_thread(self, thread_id: str, *, title: str | None = None) -> Thread:
        thread = await self.get_thread(thread_id)
        async with self._write() as conn:
            await conn.execute(
                "UPDATE threads SET title = ?, updated_at = ? WHERE id = ?",
                (title or thread.title, time.time(), thread_id),
            )
        return await self.get_thread(thread_id)

    async def delete_thread(self, thread_id: str) -> None:
        async with self._write() as conn:
            cur = await conn.execute("DELETE FROM threads WHERE id = ?", (thread_id,))
        if cur.rowcount == 0:
            raise ThreadNotFoundError(thread_id)

    async def threads_signature(self) -> tuple[int, float, int]:
        """Cheap change-detector for the thread list: (count, max updated_at, total changes)."""
        rows = await self._fetchall(
            "SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), 0) AS u, "
            "COALESCE(SUM(LENGTH(title)), 0) AS t FROM threads"
        )
        r = rows[0]
        return int(r["n"]), float(r["u"]), int(r["t"])

    # ---------- messages ----------

    async def add_message(
        self,
        thread_id: str,
        role: Role,
        content: str,
        provider: str | None = None,
        model: str | None = None,
    ) -> Message:
        now = time.time()
        try:
            async with self._write() as conn:
                cur = await conn.execute(
                    "INSERT INTO messages(thread_id, role, content, provider, model, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (thread_id, role, content, provider, model, now),
                )
                await conn.execute(
                    "UPDATE threads SET updated_at = ? WHERE id = ?", (now, thread_id)
                )
        except aiosqlite.IntegrityError as e:
            raise ThreadNotFoundError(thread_id) from e
        assert cur.lastrowid is not None
        return Message(
            id=cur.lastrowid,
            thread_id=thread_id,
            role=role,
            content=content,
            provider=provider,
            model=model,
            created_at=now,
        )

    async def get_messages(
        self, thread_id: str, limit: int | None = None, before: int | None = None
    ) -> list[Message]:
        """Messages in chronological order; with `limit`, only the most recent `limit`.

        `before` (a message id) pages backwards: only messages older than it.
        """
        where = "thread_id = ?"
        params: list[object] = [thread_id]
        if before is not None:
            where += " AND id < ?"
            params.append(before)
        if limit is None:
            rows = await self._fetchall(
                f"SELECT {_MSG_COLS} FROM messages WHERE {where} ORDER BY id", tuple(params)
            )
        else:
            rows = await self._fetchall(
                f"SELECT * FROM (SELECT {_MSG_COLS} FROM messages WHERE {where} "
                "ORDER BY id DESC LIMIT ?) ORDER BY id",
                (*params, limit),
            )
        return [Message(**dict(r)) for r in rows]

    async def get_messages_by_ids(self, ids: list[int]) -> list[Message]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = await self._fetchall(
            f"SELECT {_MSG_COLS} FROM messages WHERE id IN ({marks}) ORDER BY id", tuple(ids)
        )
        return [Message(**dict(r)) for r in rows]

    async def messages_after(self, after_id: int, limit: int = 500) -> list[Message]:
        rows = await self._fetchall(
            f"SELECT {_MSG_COLS} FROM messages WHERE id > ? ORDER BY id LIMIT ?", (after_id, limit)
        )
        return [Message(**dict(r)) for r in rows]

    async def max_message_id(self) -> int:
        rows = await self._fetchall("SELECT COALESCE(MAX(id), 0) AS m FROM messages")
        return int(rows[0]["m"])

    async def all_messages(self) -> list[Message]:
        rows = await self._fetchall(f"SELECT {_MSG_COLS} FROM messages ORDER BY id")
        return [Message(**dict(r)) for r in rows]

    async def search_messages(
        self,
        query: str,
        limit: int = 10,
        source: str | None = None,
        project: str | None = None,
    ) -> list[SearchHit]:
        """Keyword search via FTS5 (bm25-ranked), optionally limited to one source/project.

        Messages with every word come first; the rest is filled with messages that have only some
        of them, marked `match="partial"` so a reader can tell a coincidence from a real hit.
        """
        every, some = _fts_query(query, all_words=True), _fts_query(query)
        if some is None:
            return []
        where, params = _thread_filter(source, project)
        extra = where.replace("WHERE", "AND", 1)
        sql = (
            "SELECT m.id, m.thread_id, m.role, m.content, m.created_at, t.title, t.source, "
            "t.project, bm25(messages_fts) AS rank "
            "FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid "
            "JOIN threads t ON t.id = m.thread_id "
            f"WHERE messages_fts MATCH ? {extra} ORDER BY rank LIMIT ?"
        )
        rows = list(await self._fetchall(sql, (every, *params, limit)))
        partial: set[int] = set()
        if len(rows) < limit and some != every:
            seen = {r["id"] for r in rows}
            extra_rows = await self._fetchall(sql, (some, *params, limit))
            more = [r for r in extra_rows if r["id"] not in seen]
            partial = {r["id"] for r in more}
            rows += more[: limit - len(rows)]
        return [
            SearchHit(
                message_id=r["id"],
                thread_id=r["thread_id"],
                role=r["role"],
                content=r["content"],
                score=-float(r["rank"]),
                thread_title=r["title"],
                source=r["source"],
                match="partial" if r["id"] in partial else None,
                project=r["project"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    async def thread_meta(self, thread_ids: list[str]) -> dict[str, Thread]:
        if not thread_ids:
            return {}
        marks = ",".join("?" * len(thread_ids))
        rows = await self._fetchall(
            f"SELECT {_THREAD_COLS} FROM threads WHERE id IN ({marks})", tuple(thread_ids)
        )
        return {r["id"]: Thread(**dict(r)) for r in rows}

    # ---------- imports from other tools ----------

    async def import_conversation(
        self, conv: ImportedConversation, origin: str | None = None
    ) -> tuple[Thread, list[Message]]:
        """Upsert a conversation from another tool; returns the thread and only NEW messages.

        Idempotent: threads are keyed by (source, external_id) and messages by
        (thread, external_id), so re-importing a grown transcript only adds the new tail.
        """
        msgs = [m for m in conv.messages if m.content.strip()]
        first = min((m.created_at for m in msgs), default=time.time())
        last = max((m.created_at for m in msgs), default=first)
        title = (conv.title or "").strip()[:200] or None
        added: list[Message] = []
        async with self._write() as conn:
            async with conn.execute(
                "SELECT id FROM threads WHERE source = ? AND external_id = ?",
                (conv.source, conv.external_id),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                thread_id = uuid.uuid4().hex
                await conn.execute(
                    "INSERT INTO threads(id, title, model, created_at, updated_at, source, "
                    "project, external_id) VALUES (?, ?, '', ?, ?, ?, ?, ?)",
                    (
                        thread_id,
                        title or _fallback_title(msgs),
                        first,
                        last,
                        conv.source,
                        conv.project,
                        conv.external_id,
                    ),
                )
            else:
                thread_id = row[0]
            for m in msgs:
                cur = await conn.execute(
                    "INSERT OR IGNORE INTO messages(thread_id, role, content, provider, model, "
                    "created_at, external_id, origin) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        thread_id,
                        m.role,
                        m.content,
                        conv.source,
                        m.model,
                        m.created_at,
                        m.external_id,
                        origin,
                    ),
                )
                if cur.rowcount and cur.lastrowid is not None:
                    added.append(
                        Message(
                            id=cur.lastrowid,
                            thread_id=thread_id,
                            role=m.role,
                            content=m.content,
                            provider=conv.source,
                            model=m.model,
                            created_at=m.created_at,
                        )
                    )
            if row is not None and (added or title):
                await conn.execute(
                    "UPDATE threads SET title = COALESCE(?, title), "
                    "project = COALESCE(?, project), updated_at = MAX(updated_at, ?) WHERE id = ?",
                    (title, conv.project, last, thread_id),
                )
        return await self.get_thread(thread_id), added

    async def local_changes_after(
        self, after_id: int, limit: int = 1000
    ) -> list[tuple[Thread, Message, str | None]]:
        """Messages created on THIS device after `after_id` (for cross-device sync export).

        Returns (thread, message, message_external_id). Messages that arrived from other
        devices (origin set) are excluded so they are never echoed back.
        """
        rows = await self._fetchall(
            f"SELECT m.id AS mid, m.role, m.content, m.provider, m.model AS mmodel, "
            f"m.created_at AS mcreated, m.external_id AS mext, "
            f"{', '.join('t.' + c.strip() for c in _THREAD_COLS.split(','))} "
            "FROM messages m JOIN threads t ON t.id = m.thread_id "
            "WHERE m.id > ? AND m.origin IS NULL ORDER BY m.id LIMIT ?",
            (after_id, limit),
        )
        out: list[tuple[Thread, Message, str | None]] = []
        for r in rows:
            thread = Thread(**{c.strip(): r[c.strip()] for c in _THREAD_COLS.split(",")})
            msg = Message(
                id=r["mid"],
                thread_id=thread.id,
                role=r["role"],
                content=r["content"],
                provider=r["provider"],
                model=r["mmodel"],
                created_at=r["mcreated"],
            )
            out.append((thread, msg, r["mext"]))
        return out

    async def ensure_external_id(self, thread_id: str, external_id: str) -> str:
        """Give a native thread a stable cross-device key (kept if it already has one)."""
        async with self._write() as conn:
            await conn.execute(
                "UPDATE threads SET external_id = ? WHERE id = ? AND external_id IS NULL",
                (external_id, thread_id),
            )
        return (await self.get_thread(thread_id)).external_id or external_id

    async def get_ingest_signature(self, path: str) -> str | None:
        rows = await self._fetchall("SELECT signature FROM ingest_state WHERE path = ?", (path,))
        return str(rows[0]["signature"]) if rows else None

    async def set_ingest_signature(self, path: str, signature: str) -> None:
        async with self._write() as conn:
            await conn.execute(
                "INSERT INTO ingest_state(path, signature, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(path) DO UPDATE SET signature=excluded.signature, "
                "updated_at=excluded.updated_at",
                (path, signature, time.time()),
            )

    async def wipe(self) -> None:
        """Delete every conversation and all import/sync progress (used by `anam node wipe`)."""
        async with self._write() as conn:
            await conn.execute("DELETE FROM messages")
            await conn.execute("DELETE FROM threads")
            await conn.execute("DELETE FROM ingest_state")
            await conn.execute("DELETE FROM lookups")


def _thread_filter(source: str | None, project: str | None) -> tuple[str, tuple[str, ...]]:
    clauses: list[str] = []
    params: list[str] = []
    if source:
        clauses.append("t.source = ?")
        params.append(source)
    if project:
        clauses.append("t.project = ?")
        params.append(project)
    return ("WHERE " + " AND ".join(clauses) if clauses else ""), tuple(params)


def _fallback_title(msgs: list[Any]) -> str:
    for m in msgs:
        if m.role == "user":
            line = " ".join(m.content.split())
            return line[:60] + ("…" if len(line) > 60 else "")
    return "Imported conversation"
