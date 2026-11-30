"""SQLite implementations of the repository ports. Transactions belong to the unit of work."""

import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from learn_german.domain.errors import DuplicateSourceError
from learn_german.domain.models import (
    Candidate,
    ChunkError,
    ChunkKey,
    ChunkKind,
    ChunkState,
    NoteKind,
    PendingChunk,
    RunId,
    Source,
    SourceId,
    SourceKind,
)


def _to_text(at: datetime) -> str:
    # astimezone() would read a naive time as local time and shift it silently.
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError(f"time {at.isoformat()} must be timezone-aware; use the injected Clock")
    return at.astimezone(UTC).isoformat()


def _from_text(value: str) -> datetime:
    return datetime.fromisoformat(value)


class SqliteSourceRepository:
    """Sources in the `sources` table, unique by ref and by content hash."""

    _COLUMNS = "ref, kind, title, fetched_at, content_hash, text"

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def add(self, source: Source) -> SourceId:
        """Raises `DuplicateSourceError` if a source with the same ref or hash is stored."""
        try:
            cursor = self._connection.execute(
                f"INSERT INTO sources ({self._COLUMNS}) VALUES (?, ?, ?, ?, ?, ?)",  # noqa: S608
                self._values(source),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateSourceError(
                f"{source.ref} is already stored (same address or same text), "
                "so its chunks are already in the database. Nothing to do."
            ) from exc
        return SourceId(_last_row_id(cursor))

    def get(self, source_id: SourceId) -> Source | None:
        row = self._connection.execute(
            f"SELECT {self._COLUMNS} FROM sources WHERE id = ?",  # noqa: S608
            (source_id,),
        ).fetchone()
        return None if row is None else self._source(row)

    def find_id(
        self, *, ref: str | None = None, content_hash: str | None = None
    ) -> SourceId | None:
        # A NULL parameter matches no row, so a missing argument drops out of the OR.
        row = self._connection.execute(
            "SELECT id FROM sources WHERE ref = ? OR content_hash = ? ORDER BY id LIMIT 1",
            (ref, content_hash),
        ).fetchone()
        return None if row is None else SourceId(int(row[0]))

    def replace(self, source_id: SourceId, source: Source) -> None:
        """Raises `DuplicateSourceError` if another source has the new ref or hash."""
        try:
            self._connection.execute(
                """
                UPDATE sources
                SET ref = ?, kind = ?, title = ?, fetched_at = ?, content_hash = ?, text = ?
                WHERE id = ?
                """,
                (*self._values(source), source_id),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateSourceError(
                f"{source.ref} now has the same address or text as another stored source, "
                "so it was not replaced. Nothing to do."
            ) from exc

    def all(self) -> list[tuple[SourceId, Source]]:
        rows = self._connection.execute(
            f"SELECT id, {self._COLUMNS} FROM sources ORDER BY id"  # noqa: S608
        )
        return [(SourceId(int(row[0])), self._source(row[1:])) for row in rows]

    @staticmethod
    def _values(source: Source) -> tuple[str | None, ...]:
        return (
            source.ref,
            source.kind.value,
            source.title,
            _to_text(source.fetched_at),
            source.content_hash,
            source.text,
        )

    @staticmethod
    def _source(row: tuple[Any, ...]) -> Source:
        ref, kind, title, fetched_at, content_hash, text = row
        return Source(
            ref=str(ref),
            kind=SourceKind(kind),
            title=None if title is None else str(title),
            fetched_at=_from_text(fetched_at),
            content_hash=str(content_hash),
            text=str(text),
        )


class SqliteCandidateRepository:
    """Chunk occurrences in the `candidates` table, unique by source, key and sentence."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def add_all(self, source_id: SourceId, candidates: Iterable[Candidate]) -> None:
        self._connection.executemany(
            """
            INSERT INTO candidates (source_id, chunk_key, kind, sentence, context)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (source_id, chunk_key, sentence)
            DO UPDATE SET kind = excluded.kind, context = excluded.context
            """,
            ((source_id, c.key.value, c.kind.value, c.sentence, c.context) for c in candidates),
        )

    def remove(self, source_id: SourceId, candidates: Iterable[Candidate]) -> None:
        self._connection.executemany(
            "DELETE FROM candidates WHERE source_id = ? AND chunk_key = ? AND sentence = ?",
            ((source_id, c.key.value, c.sentence) for c in candidates),
        )

    def for_source(self, source_id: SourceId) -> list[Candidate]:
        return self._select("source_id = ?", source_id)

    def for_key(self, key: ChunkKey) -> list[Candidate]:
        return self._select("chunk_key = ?", key.value)

    def pending_chunks(self) -> list[PendingChunk]:
        """Keys not yet done locally, with occurrence counts from `candidates` (R13, 0025)."""
        rows = self._connection.execute(
            """
            WITH counts AS (
                SELECT chunk_key, COUNT(*) AS occurrences, MIN(id) AS oldest_id
                FROM candidates
                GROUP BY chunk_key
            )
            SELECT
                counts.chunk_key,
                oldest.kind,
                counts.occurrences,
                (SELECT group_concat(note_kind, ',') FROM pushed_notes
                 WHERE pushed_notes.chunk_key = counts.chunk_key),
                COALESCE(chunk_errors.failed_generations, 0)
            FROM counts
            JOIN candidates AS oldest ON oldest.id = counts.oldest_id
            LEFT JOIN chunk_errors ON chunk_errors.chunk_key = counts.chunk_key
            ORDER BY counts.chunk_key
            """
        )
        chunks = []
        for key, kind, occurrences, pushed, failed_generations in rows:
            state = ChunkState(
                key=ChunkKey(str(key)),
                pushed=frozenset(NoteKind(value) for value in (pushed or "").split(",") if value),
            )
            if state.missing:
                chunks.append(
                    PendingChunk(
                        state.key,
                        ChunkKind(kind),
                        int(occurrences),
                        state.missing,
                        int(failed_generations),
                    )
                )
        return chunks

    def _select(self, where: str, value: object) -> list[Candidate]:
        rows = self._connection.execute(
            f"SELECT chunk_key, kind, sentence, context FROM candidates WHERE {where} ORDER BY id",  # noqa: S608
            (value,),
        )
        return [
            Candidate(
                key=ChunkKey(str(key)),
                kind=ChunkKind(kind),
                sentence=str(sentence),
                context=str(context),
            )
            for key, kind, sentence, context in rows
        ]


class SqliteChunkStateRepository:
    """Per-chunk progress in `pushed_notes` and `chunk_errors`."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def get(self, key: ChunkKey) -> ChunkState:
        pushed = frozenset(
            NoteKind(row[0])
            for row in self._connection.execute(
                "SELECT note_kind FROM pushed_notes WHERE chunk_key = ?", (key.value,)
            )
        )
        row = self._connection.execute(
            "SELECT message, failed_at, failed_generations FROM chunk_errors WHERE chunk_key = ?",
            (key.value,),
        ).fetchone()
        error = None if row is None else ChunkError(str(row[0]), _from_text(row[1]), int(row[2]))
        return ChunkState(key=key, pushed=pushed, last_error=error)

    def record_pushed(
        self, key: ChunkKey, note_kind: NoteKind, *, run_id: RunId, at: datetime
    ) -> None:
        self._connection.execute(
            """
            INSERT INTO pushed_notes (chunk_key, note_kind, run_id, pushed_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (chunk_key, note_kind)
            DO UPDATE SET run_id = excluded.run_id, pushed_at = excluded.pushed_at
            """,
            (key.value, note_kind.value, run_id.value, _to_text(at)),
        )

    def record_error(
        self, key: ChunkKey, message: str, *, at: datetime, failed_generation: bool = False
    ) -> int:
        row = self._connection.execute(
            """
            INSERT INTO chunk_errors (chunk_key, message, failed_at, failed_generations)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (chunk_key)
            DO UPDATE SET
                message = excluded.message,
                failed_at = excluded.failed_at,
                failed_generations = failed_generations + excluded.failed_generations
            RETURNING failed_generations
            """,
            (key.value, message, _to_text(at), int(failed_generation)),
        ).fetchone()
        return int(row[0])

    def clear_error(self, key: ChunkKey) -> None:
        self._connection.execute("DELETE FROM chunk_errors WHERE chunk_key = ?", (key.value,))


class SqliteLLMCacheRepository:
    """Raw LLM responses in `llm_cache`, keyed by the caching decorator's hash."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def get(self, cache_key: str) -> str | None:
        row = self._connection.execute(
            "SELECT response FROM llm_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()
        return None if row is None else str(row[0])

    def put(
        self,
        cache_key: str,
        response: str,
        *,
        provider: str,
        model: str,
        prompt_version: str,
        created_at: datetime,
    ) -> None:
        self._connection.execute(
            """
            INSERT OR REPLACE INTO llm_cache
                (cache_key, provider, model, prompt_version, response, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (cache_key, provider, model, prompt_version, response, _to_text(created_at)),
        )


def _last_row_id(cursor: sqlite3.Cursor) -> int:
    if cursor.lastrowid is None:  # pragma: no cover - sqlite always sets it after an INSERT
        raise RuntimeError("INSERT did not report a row id")
    return cursor.lastrowid
