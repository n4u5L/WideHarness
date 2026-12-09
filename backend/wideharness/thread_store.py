"""SQLite storage for thread metadata, turn context and ordered conversation items."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname
from uuid import UUID, uuid4

from .conversation_codec import decode_item, encode_item
from .model_client import AssistantMessage, ConversationItem, TurnInterrupted, UserMessage


_SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL DEFAULT '',
    pinned INTEGER NOT NULL DEFAULT 0,
    reasoning_level TEXT,
    model_selection TEXT,
    cwd TEXT,
    session_id TEXT,
    shell_tools INTEGER,
    tool_policy TEXT,
    forked_from TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspaces (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL CHECK (length(trim(name)) > 0)
);
CREATE TABLE IF NOT EXISTS thread_workspaces (
    thread_id TEXT PRIMARY KEY REFERENCES threads(id) ON DELETE CASCADE,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS workspace_threads ON thread_workspaces(workspace_id, thread_id);
CREATE TABLE IF NOT EXISTS turns (
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    id TEXT NOT NULL,
    context TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    outcome TEXT,
    PRIMARY KEY (thread_id, id)
);
CREATE INDEX IF NOT EXISTS open_turns ON turns(thread_id, id) WHERE finished_at IS NULL;
CREATE TABLE IF NOT EXISTS pending_inputs (
    seq INTEGER PRIMARY KEY,
    thread_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    text TEXT NOT NULL,
    display TEXT,
    UNIQUE (thread_id, message_id),
    FOREIGN KEY (thread_id, turn_id) REFERENCES turns(thread_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS turn_pending_inputs ON pending_inputs(thread_id, turn_id, seq);
CREATE TABLE IF NOT EXISTS follow_up_inputs (
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    target_turn_id TEXT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT,
    text TEXT,
    display TEXT,
    PRIMARY KEY (thread_id, id),
    UNIQUE (thread_id, message_id)
);
CREATE INDEX IF NOT EXISTS active_follow_up_inputs ON follow_up_inputs(thread_id, target_turn_id)
    WHERE state = 'appended';
CREATE TABLE IF NOT EXISTS sampling_steps (
    seq INTEGER PRIMARY KEY,
    thread_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    context TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (thread_id, turn_id) REFERENCES turns(thread_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS turn_steps ON sampling_steps(thread_id, turn_id, seq);
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    id TEXT NOT NULL,
    turn_id TEXT,
    role TEXT NOT NULL,
    display TEXT,
    search_text TEXT NOT NULL DEFAULT '',
    favorite INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (thread_id, id),
    FOREIGN KEY (thread_id, turn_id) REFERENCES turns(thread_id, id)
);
CREATE INDEX IF NOT EXISTS thread_messages ON messages(thread_id, seq);
CREATE INDEX IF NOT EXISTS favorite_messages ON messages(thread_id, seq) WHERE favorite = 1;
CREATE TABLE IF NOT EXISTS items (
    seq INTEGER PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    message_seq INTEGER NOT NULL REFERENCES messages(seq) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS thread_items ON items(thread_id, seq);
CREATE INDEX IF NOT EXISTS message_items ON items(message_seq, seq);
CREATE TABLE IF NOT EXISTS terminal_ids (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    last_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS native_replay_key (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    secret BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS context_compactions (
    thread_id TEXT PRIMARY KEY REFERENCES threads(id) ON DELETE CASCADE,
    through_seq INTEGER NOT NULL REFERENCES items(seq) ON DELETE CASCADE,
    retained_user_seq INTEGER REFERENCES items(seq) ON DELETE CASCADE,
    summary TEXT NOT NULL
);
"""


def _timestamp() -> str:
    return datetime.now().isoformat(timespec="microseconds")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


class ThreadStore:
    """Own the database connection on the backend event loop."""

    def __init__(self, path: Path, *, image_directory: Path | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        self._image_directory = image_directory.resolve() if image_directory is not None else None
        self._db = sqlite3.connect(path)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.create_function("casefold", 1, str.casefold, deterministic=True)
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = FULL")
            self._db.executescript(_SCHEMA)
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(threads)")}
            if "tool_policy" not in columns:
                self._db.execute("ALTER TABLE threads ADD COLUMN tool_policy TEXT")
            if "model_selection" not in columns:
                with self._db:
                    self._db.execute("BEGIN IMMEDIATE")
                    self._db.execute("ALTER TABLE threads ADD COLUMN model_selection TEXT")
                    self._db.execute(
                        """UPDATE threads SET model_selection = (
                               SELECT json_extract(context, '$.model_selection') FROM turns
                               WHERE thread_id = threads.id ORDER BY started_at DESC, rowid DESC LIMIT 1
                           )""",
                    )
        except BaseException:
            self._db.close()
            raise

    def close(self) -> None:
        self._db.close()

    def user_message(self, text: str, message_id: str | None, display: dict | None) -> UserMessage:
        paths: list[str] = []
        if self._image_directory is not None and display is not None:
            for part in display.get("parts", ()):
                if not isinstance(part, dict) or part.get("type") != "image":
                    continue
                url = part.get("url")
                if not isinstance(url, str):
                    raise ValueError("无效的聊天图片地址")
                uri = urlsplit(url)
                path = Path(url2pathname(uri.path))
                if uri.scheme != "file" or uri.netloc or path.parent != self._image_directory:
                    raise ValueError("图片必须通过聊天附件选择器导入")
                try:
                    if str(UUID(path.name)) != path.name:
                        raise ValueError
                except ValueError:
                    raise ValueError("无效的聊天图片文件名") from None
                paths.append(str(path))
        return UserMessage(text, message_id, display, tuple(paths))

    @contextmanager
    def read_snapshot(self) -> Iterator["ThreadStore"]:
        # The owner connection is the only writer. A bounded-lifetime streaming
        # reader must pin its own snapshot while commands mutate the live store.
        reader = object.__new__(ThreadStore)
        reader._path = self._path
        reader._db = sqlite3.connect(self._path.as_uri() + "?mode=ro", uri=True)
        try:
            reader._db.row_factory = sqlite3.Row
            reader._db.create_function("casefold", 1, str.casefold, deterministic=True)
            reader._db.execute("BEGIN")
            yield reader
        finally:
            reader.close()

    def native_replay_secret(self) -> bytes:
        with self._db:
            self._db.execute("INSERT OR IGNORE INTO native_replay_key VALUES (1, randomblob(32))")
            return self._db.execute("SELECT secret FROM native_replay_key WHERE singleton = 1").fetchone()[0]

    def allocate_terminal_id(self) -> int:
        with self._db:
            row = self._db.execute(
                """INSERT INTO terminal_ids (singleton, last_id) VALUES (1, 100000)
                   ON CONFLICT (singleton) DO UPDATE SET last_id = last_id + 1
                   WHERE last_id < 2147483647 RETURNING last_id""",
            ).fetchone()
            if row is None:
                raise OverflowError("terminal session ID space exhausted")
            return row[0]

    def thread(self, thread_id: str) -> dict[str, Any] | None:
        row = self._db.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
        return dict(row) if row is not None else None

    def threads(self) -> Iterator[dict[str, Any]]:
        for row in self._db.execute(
            """SELECT threads.id, title, pinned, reasoning_level, model_selection, membership.workspace_id, (
                   SELECT substr(search_text, 1, 72) FROM messages WHERE thread_id = threads.id
                   AND search_text <> '' ORDER BY seq DESC LIMIT 1
               ) AS preview FROM threads LEFT JOIN thread_workspaces AS membership ON membership.thread_id = threads.id
               ORDER BY threads.seq DESC""",
        ):
            thread = dict(row)
            if thread["model_selection"] is not None:
                thread["model_selection"] = json.loads(thread["model_selection"])
            yield thread

    def workspaces(self) -> Iterator[dict[str, Any]]:
        for row in self._db.execute("SELECT id, name FROM workspaces ORDER BY seq"):
            yield dict(row)

    def save_workspace(self, workspace_id: str, name: str) -> None:
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise ValueError("工作区 ID 不能为空")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("工作区名称不能为空")
        with self._db:
            self._db.execute(
                """INSERT INTO workspaces (id, name) VALUES (?, ?)
                   ON CONFLICT(id) DO UPDATE SET name = excluded.name""",
                (workspace_id, name.strip()),
            )

    def delete_workspace(self, workspace_id: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM workspaces WHERE id = ?", (workspace_id,))

    def move_thread(self, thread_id: str, workspace_id: str | None) -> None:
        with self._db:
            if self._db.execute("SELECT 1 FROM threads WHERE id = ?", (thread_id,)).fetchone() is None:
                raise ValueError("对话不存在")
            if workspace_id is None:
                self._db.execute("DELETE FROM thread_workspaces WHERE thread_id = ?", (thread_id,))
            else:
                self._assign_workspace(thread_id, workspace_id)

    def _assign_workspace(self, thread_id: str, workspace_id: str) -> None:
        if self._db.execute("SELECT 1 FROM workspaces WHERE id = ?", (workspace_id,)).fetchone() is None:
            raise ValueError("工作区不存在")
        self._db.execute(
            """INSERT INTO thread_workspaces (thread_id, workspace_id) VALUES (?, ?)
               ON CONFLICT(thread_id) DO UPDATE SET workspace_id = excluded.workspace_id""",
            (thread_id, workspace_id),
        )

    def find_messages(self, query: str | None) -> Iterator[dict[str, Any]]:
        if query is None:
            condition, params = "favorite = 1", ()
        else:
            condition, params = "instr(casefold(search_text), ?) > 0", (query.casefold(),)
        sql = f"""SELECT thread_id, id, substr(search_text, 1, 110) AS preview
                  FROM messages WHERE {condition} ORDER BY thread_id, seq"""
        for row in self._db.execute(sql, params):
            yield dict(row)

    def _ensure_thread(self, thread_id: str, workspace_id: str | None) -> None:
        inserted = self._db.execute(
            "INSERT INTO threads (id, created_at) VALUES (?, ?) ON CONFLICT(id) DO NOTHING",
            (thread_id, _timestamp()),
        )
        if inserted.rowcount and workspace_id is not None:
            self._assign_workspace(thread_id, workspace_id)

    def _ensure_message(self, thread_id: str, message_id: str, turn_id: str | None, role: str) -> int:
        self._db.execute(
            """INSERT INTO messages (thread_id, id, turn_id, role, created_at) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(thread_id, id) DO NOTHING""",
            (thread_id, message_id, turn_id, role, _timestamp()),
        )
        row = self._db.execute(
            "SELECT seq, role FROM messages WHERE thread_id = ? AND id = ?", (thread_id, message_id),
        ).fetchone()
        if row["role"] != role:
            raise ValueError("message ID belongs to a different role")
        return row["seq"]

    def _insert_item(self, thread_id: str, message_seq: int, item: ConversationItem) -> int:
        kind, data = encode_item(item)
        cursor = self._db.execute(
            "INSERT INTO items (thread_id, message_seq, kind, data, created_at) VALUES (?, ?, ?, ?, ?)",
            (thread_id, message_seq, kind, _json(data), _timestamp()),
        )
        return cursor.lastrowid

    def begin_turn(
        self, thread_id: str, turn_id: str, *, context: dict[str, Any], user_input: UserMessage,
        display: dict[str, Any] | None = None, title: str = "", reasoning_level: str | None = None,
        workspace_id: str | None = None, chat_model_selection: dict[str, str] | None = None,
        follow_up: bool = False,
    ) -> None:
        with self._db:
            self._ensure_thread(thread_id, workspace_id)
            self._recover_pending_inputs(thread_id)
            if self._db.execute(
                """SELECT 1 FROM messages WHERE thread_id = ? AND id IN (?, ?)
                   UNION ALL SELECT 1 FROM pending_inputs WHERE thread_id = ? AND message_id IN (?, ?)""",
                (thread_id, turn_id, user_input.message_id, thread_id, turn_id, user_input.message_id),
            ).fetchone() is not None:
                raise ValueError("turn or user message ID already identifies a message")
            if not follow_up:
                self._require_unreserved_input(thread_id, turn_id, user_input.message_id)
            self._db.execute(
                """UPDATE threads SET title = CASE WHEN title = '' THEN ? ELSE title END,
                   reasoning_level = coalesce(?, reasoning_level), model_selection = coalesce(model_selection, ?),
                   cwd = ?, session_id = ?, shell_tools = ?, tool_policy = ?
                   WHERE id = ?""",
                (title, reasoning_level, _json(chat_model_selection) if chat_model_selection is not None else None,
                 context["cwd"], context["session_id"], context["shell_tools"],
                 _json(context["tool_policy"]), thread_id),
            )
            self._db.execute(
                "INSERT INTO turns (thread_id, id, context, started_at) VALUES (?, ?, ?, ?)",
                (thread_id, turn_id, _json(context), _timestamp()),
            )
            self._insert_user_message(thread_id, turn_id, user_input, _json(display) if display is not None else None)
            if follow_up:
                self._db.execute(
                    "UPDATE follow_up_inputs SET state = 'started', text = NULL, display = NULL WHERE thread_id = ? AND id = ?",
                    (thread_id, turn_id),
                )

    def _insert_user_message(
        self, thread_id: str, turn_id: str, message: UserMessage, display: str | None,
    ) -> None:
        row = self._db.execute(
            """INSERT INTO messages (thread_id, id, turn_id, role, display, search_text, created_at)
               VALUES (?, ?, ?, 'user', ?, ?, ?)""",
            (thread_id, message.message_id or uuid4().hex, turn_id, display, message.text, _timestamp()),
        )
        self._insert_item(thread_id, row.lastrowid, message)

    def follow_up(self, thread_id: str, submission_id: str, message_id: str | None = None) -> sqlite3.Row | None:
        return self._db.execute(
            "SELECT * FROM follow_up_inputs WHERE thread_id = ? AND (id = ? OR message_id = ?)",
            (thread_id, submission_id, message_id),
        ).fetchone()

    def _require_unreserved_input(self, thread_id: str, turn_id: str | None, message_id: str | None) -> None:
        if self._db.execute(
            "SELECT 1 FROM follow_up_inputs WHERE thread_id = ? AND (id IN (?, ?) OR message_id IN (?, ?))",
            (thread_id, turn_id, message_id, turn_id, message_id),
        ).fetchone() is not None:
            raise ValueError("turn or message ID already identifies a follow-up")

    def queue_follow_up(self, thread_id: str, submission_id: str, message: UserMessage, fingerprint: str) -> None:
        message_id = message.message_id
        with self._db:
            self._require_unreserved_input(thread_id, submission_id, message_id)
            self._require_new_follow_up_input(thread_id, submission_id, message_id)
            self._record_follow_up(thread_id, submission_id, message, fingerprint, submission_id, "queued")

    def _require_new_follow_up_input(self, thread_id: str, submission_id: str, message_id: str | None) -> None:
        if self._db.execute(
            """SELECT 1 FROM messages WHERE thread_id = ? AND id IN (?, ?)
               UNION ALL SELECT 1 FROM pending_inputs WHERE thread_id = ? AND message_id IN (?, ?)
               UNION ALL SELECT 1 FROM turns WHERE thread_id = ? AND id IN (?, ?)""",
            (thread_id, submission_id, message_id, thread_id, submission_id, message_id,
             thread_id, submission_id, message_id),
        ).fetchone() is not None:
            raise ValueError("turn or user message ID already identifies work")

    def _record_follow_up(
        self, thread_id: str, submission_id: str, message: UserMessage, fingerprint: str,
        target_turn_id: str, state: str,
    ) -> None:
        self._db.execute(
            """INSERT INTO follow_up_inputs (thread_id, id, message_id, fingerprint, target_turn_id, state, text, display)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (thread_id, submission_id, message.message_id, fingerprint, target_turn_id, state,
             message.text, _json(message.display) if message.display is not None else None),
        )

    def finish_queued_input(self, thread_id: str, submission_id: str, *, state: str, reason: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE follow_up_inputs SET state = ?, reason = ? WHERE thread_id = ? AND id = ? AND state = 'queued'",
                (state, reason, thread_id, submission_id),
            )

    def interrupt_queued_follow_ups(self, *, reason: str = "worker_exit") -> None:
        with self._db:
            self._db.execute(
                "UPDATE follow_up_inputs SET state = 'failed', reason = ? WHERE state = 'queued'", (reason,),
            )

    def queue_input(self, thread_id: str, turn_id: str, message: UserMessage, *,
                    follow_up: tuple[str, str] | None = None) -> bool:
        display = _json(message.display) if message.display is not None else None
        with self._db:
            if follow_up is not None:
                submission_id, fingerprint = follow_up
                self._require_unreserved_input(thread_id, submission_id, message.message_id)
                self._require_new_follow_up_input(thread_id, submission_id, message.message_id)
                self._record_follow_up(thread_id, submission_id, message, fingerprint, turn_id, "appended")
            else:
                existing = self._db.execute(
                    """SELECT role, turn_id, search_text, display FROM messages WHERE thread_id = ? AND id = ?
                       UNION ALL SELECT 'user', turn_id, text, display FROM pending_inputs
                       WHERE thread_id = ? AND message_id = ?""",
                    (thread_id, message.message_id, thread_id, message.message_id),
                ).fetchall()
                if existing:
                    if any(
                        (role, owner, text) != ("user", turn_id, message.text)
                        or (saved != display and (json.loads(saved) if saved is not None else None) != message.display)
                        for role, owner, text, saved in existing
                    ):
                        raise ValueError("message ID was reused with different input")
                    return False
                self._require_unreserved_input(thread_id, None, message.message_id)
            self._db.execute(
                """INSERT INTO pending_inputs (thread_id, turn_id, message_id, text, display)
                   VALUES (?, ?, ?, ?, ?)""",
                (thread_id, turn_id, message.message_id, message.text, display),
            )
        return True

    def append(
        self, thread_id: str, turn_id: str, items: Iterable[ConversationItem], *, assistant_id: str | None = None,
    ) -> list[int | None]:
        sequences: list[int | None] = []
        with self._db:
            for item in items:
                if isinstance(item, UserMessage):
                    sequences.append(None)
                    if item.message_id is not None:
                        pending = self._db.execute(
                            "DELETE FROM pending_inputs WHERE thread_id = ? AND turn_id = ? AND message_id = ? RETURNING display",
                            (thread_id, turn_id, item.message_id),
                        ).fetchone()
                        if pending is not None:
                            self._insert_user_message(thread_id, turn_id, item, pending[0])
                            self._db.execute(
                                """UPDATE follow_up_inputs SET state = 'applied', text = NULL, display = NULL
                                   WHERE thread_id = ? AND message_id = ? AND state = 'appended'""",
                                (thread_id, item.message_id),
                            )
                    else:
                        self._insert_user_message(thread_id, turn_id, item, None)
                    continue
                message_seq = self._ensure_message(thread_id, assistant_id or turn_id, turn_id, "assistant")
                sequences.append(self._insert_item(thread_id, message_seq, item))
                if isinstance(item, AssistantMessage) and item.text:
                    self._db.execute(
                        """UPDATE messages SET search_text = CASE WHEN search_text = '' THEN ?
                           ELSE search_text || char(10) || ? END WHERE seq = ?""", (item.text, item.text, message_seq),
                    )
        return sequences

    def record_sampling_step(self, thread_id: str, turn_id: str, context: dict[str, Any]) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO sampling_steps (thread_id, turn_id, context, created_at) VALUES (?, ?, ?, ?)",
                (thread_id, turn_id, _json(context), _timestamp()),
            )

    def turn(self, thread_id: str, turn_id: str) -> tuple[str | None, dict[str, Any] | None] | None:
        row = self._db.execute(
            "SELECT context, outcome FROM turns WHERE thread_id = ? AND id = ?", (thread_id, turn_id),
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["context"]).get("submission"), (
            json.loads(row["outcome"]) if row["outcome"] is not None else None
        )

    def turn_input_message(self, thread_id: str, turn_id: str) -> str | None:
        row = self._db.execute(
            "SELECT json_extract(context, '$.input_message_id') FROM turns WHERE thread_id = ? AND id = ?",
            (thread_id, turn_id),
        ).fetchone()
        return row[0] if row is not None else None

    def input_delivery(self, thread_id: str, message_id: str) -> str | None:
        row = self._db.execute(
            """SELECT 'queued' FROM pending_inputs WHERE thread_id = ? AND message_id = ?
               UNION ALL SELECT 'committed' FROM messages WHERE thread_id = ? AND id = ? AND role = 'user'
               UNION ALL SELECT state FROM follow_up_inputs WHERE thread_id = ? AND message_id = ?
               LIMIT 1""",
            (thread_id, message_id, thread_id, message_id, thread_id, message_id),
        ).fetchone()
        return row[0] if row is not None else None

    def finish_turn(self, thread_id: str, turn_id: str, outcome: dict[str, Any]) -> bool:
        with self._db:
            updated = self._db.execute(
                """UPDATE turns SET finished_at = ?, outcome = ?
                   WHERE thread_id = ? AND id = ? AND finished_at IS NULL""",
                (_timestamp(), _json(outcome), thread_id, turn_id),
            )
            if updated.rowcount != 1:
                return False
            if outcome["event"] == "turn_cancelled":
                self._record_interruption(thread_id, turn_id)
            return True

    def _record_interruption(self, thread_id: str, turn_id: str) -> None:
        if self._db.execute(
            """SELECT 1 FROM items JOIN messages ON items.message_seq = messages.seq
               WHERE messages.thread_id = ? AND messages.turn_id = ? AND items.kind = 'interrupted' LIMIT 1""",
            (thread_id, turn_id),
        ).fetchone() is None:
            message_seq = self._ensure_message(thread_id, turn_id, turn_id, "assistant")
            self._insert_item(thread_id, message_seq, TurnInterrupted())

    def recover_thread(self, thread_id: str) -> list[str]:
        """Settle cold turns and return IDs of retained, conflicting inputs."""
        with self._db:
            self._close_unfinished_turns(thread_id, "worker_exit")
            return self._recover_pending_inputs(thread_id)

    def _recover_pending_inputs(self, thread_id: str) -> list[str]:
        self._discard_unapplied_follow_ups(thread_id)
        conflicts = []
        for seq, turn_id, message_id, text, display, existing in self._db.execute(
            """SELECT pending.seq, pending.turn_id, pending.message_id, pending.text, pending.display, messages.seq
               FROM pending_inputs AS pending LEFT JOIN messages
               ON messages.thread_id = pending.thread_id AND messages.id = pending.message_id
               WHERE pending.thread_id = ? ORDER BY pending.seq""", (thread_id,),
        ).fetchall():
            if existing is not None:
                conflicts.append(message_id)
                continue
            message = self.user_message(text, message_id, json.loads(display) if display else None)
            self._insert_user_message(thread_id, turn_id, message, display)
            self._db.execute("DELETE FROM pending_inputs WHERE seq = ?", (seq,))
        return conflicts

    def discard_unapplied_follow_ups(self, thread_id: str, turn_id: str) -> set[str]:
        with self._db:
            return self._discard_unapplied_follow_ups(thread_id, turn_id)

    def _discard_unapplied_follow_ups(self, thread_id: str, turn_id: str | None = None) -> set[str]:
        where = "thread_id = ? AND state = 'appended'"
        args = (thread_id,)
        if turn_id is not None:
            where += " AND target_turn_id = ?"
            args += (turn_id,)
        discarded = self._db.execute(
            f"""UPDATE follow_up_inputs SET state = 'not_applied' WHERE {where} AND EXISTS (
                SELECT 1 FROM pending_inputs AS pending WHERE pending.thread_id = follow_up_inputs.thread_id
                AND pending.message_id = follow_up_inputs.message_id
            ) RETURNING message_id""", args,
        ).fetchall()
        self._db.executemany(
            "DELETE FROM pending_inputs WHERE thread_id = ? AND message_id = ?",
            ((thread_id, row[0]) for row in discarded),
        )
        return {row[0] for row in discarded}

    def _close_unfinished_turns(self, thread_id: str, reason: str) -> None:
        turns = self._db.execute(
            "SELECT id FROM turns WHERE thread_id = ? AND finished_at IS NULL ORDER BY rowid", (thread_id,),
        ).fetchall()
        for (turn_id,) in turns:
            self._record_interruption(thread_id, turn_id)
            self._db.execute(
                "UPDATE turns SET finished_at = ?, outcome = ? WHERE thread_id = ? AND id = ?",
                (_timestamp(), _json({"event": "turn_cancelled", "reason": reason}), thread_id, turn_id),
            )

    def history_since(self, thread_id: str, after: int) -> Iterator[tuple[int, ConversationItem]]:
        for seq, kind, data in self._db.execute(
            "SELECT seq, kind, data FROM items WHERE thread_id = ? AND seq > ? ORDER BY seq", (thread_id, after),
        ):
            yield seq, decode_item(kind, json.loads(data))

    def latest_compaction(self, thread_id: str) -> tuple[int, int | None, str] | None:
        row = self._db.execute(
            "SELECT through_seq, retained_user_seq, summary FROM context_compactions WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        return None if row is None else (row[0], row[1], row[2])

    def save_compaction(
        self, thread_id: str, through_seq: int, retained_user_seq: int | None, summary: str,
    ) -> None:
        with self._db:
            saved = self._db.execute(
                """INSERT INTO context_compactions (thread_id, through_seq, retained_user_seq, summary)
                   VALUES (?, ?, ?, ?) ON CONFLICT (thread_id) DO UPDATE SET
                   through_seq = excluded.through_seq, retained_user_seq = excluded.retained_user_seq,
                   summary = excluded.summary WHERE context_compactions.through_seq < excluded.through_seq""",
                (thread_id, through_seq, retained_user_seq, summary),
            )
            if saved.rowcount != 1:
                raise ValueError("compaction must advance the conversation boundary")

    def messages(self, thread_id: str) -> Iterator[dict[str, Any]]:
        for row in self._db.execute(
            """SELECT messages.seq, messages.id, role, display, favorite, messages.created_at,
                      json_extract(turns.context, '$.model_selection') AS model_selection,
                      json_extract(turns.context, '$.model_display_name') AS model_display_name
               FROM messages LEFT JOIN turns ON turns.thread_id = messages.thread_id
                   AND turns.id = messages.turn_id AND messages.role = 'assistant'
               WHERE messages.thread_id = ? ORDER BY messages.seq""",
            (thread_id,),
        ):
            message = dict(row)
            if row["display"] is not None:
                message["display"] = json.loads(row["display"])
            if row["model_selection"] is not None:
                message["model_selection"] = json.loads(row["model_selection"])
            yield message

    def display_items(self, message_seq: int, *, display_saved: bool = False) -> Iterator[tuple[int, ConversationItem]]:
        for seq, kind, data in self._db.execute(
            """SELECT seq, kind, data FROM items WHERE message_seq = ? AND
               (kind = 'response_end' OR (NOT ? AND kind IN ('user', 'assistant', 'tool_call', 'tool_output')))
               ORDER BY seq""", (message_seq, display_saved),
        ):
            yield seq, decode_item(kind, json.loads(data))

    def save_message(
        self, thread_id: str, display: dict[str, Any], text: str, *, title: str = "", workspace_id: str | None = None,
    ) -> None:
        role = display["role"]
        if role not in ("user", "assistant"):
            raise ValueError("unsupported conversation message role")
        with self._db:
            self._ensure_thread(thread_id, workspace_id)
            self._db.execute("UPDATE threads SET title = ? WHERE id = ? AND title = ''", (title, thread_id))
            message_seq = self._ensure_message(thread_id, display["id"], None, role)
            self._db.execute("UPDATE messages SET display = ?, search_text = ? WHERE seq = ?",
                             (_json(display), text, message_seq))
            item = self.user_message(text, None, display) if role == "user" else AssistantMessage(text)
            first = self._db.execute(
                "SELECT seq FROM items WHERE message_seq = ? ORDER BY seq LIMIT 1", (message_seq,),
            ).fetchone()
            if first is None:
                self._insert_item(thread_id, message_seq, item)
            else:
                self._db.execute(
                    "DELETE FROM context_compactions WHERE thread_id = ? AND through_seq >= ?",
                    (thread_id, first[0]),
                )
                kind, data = encode_item(item)
                self._db.execute("UPDATE items SET kind = ?, data = ? WHERE seq = ?", (kind, _json(data), first[0]))
                self._db.execute("DELETE FROM items WHERE message_seq = ? AND seq > ?", (message_seq, first[0]))

    def update_thread(
        self, thread_id: str, title: str, pinned: bool, reasoning_level: str | None,
        model_selection: dict[str, str] | None = None,
    ) -> None:
        with self._db:
            self._db.execute(
                """UPDATE threads SET title = ?, pinned = ?, reasoning_level = ?,
                   model_selection = coalesce(?, model_selection) WHERE id = ?""",
                (title, pinned, reasoning_level, _json(model_selection) if model_selection is not None else None,
                 thread_id),
            )

    def set_favorite(self, thread_id: str, message_id: str, favorite: bool) -> None:
        with self._db:
            updated = self._db.execute(
                "UPDATE messages SET favorite = ? WHERE thread_id = ? AND id = ?", (favorite, thread_id, message_id),
            )
            if updated.rowcount == 0:
                raise ValueError("消息尚未保存")

    def delete_message(self, thread_id: str, message_id: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM context_compactions WHERE thread_id = ?", (thread_id,))
            self._db.execute("DELETE FROM messages WHERE thread_id = ? AND id = ?", (thread_id, message_id))

    def delete_thread(self, thread_id: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM threads WHERE id = ?", (thread_id,))

    def fork(self, source: str, target: str, message_id: str) -> None:
        with self._db:
            boundary = self._db.execute(
                "SELECT seq FROM messages WHERE thread_id = ? AND id = ?", (source, message_id),
            ).fetchone()
            if boundary is None:
                raise ValueError("unknown fork message")
            self._db.execute(
                """INSERT INTO threads (id, title, pinned, reasoning_level, model_selection, cwd, session_id, shell_tools,
                   tool_policy, forked_from, created_at)
                   SELECT ?, title, pinned, reasoning_level, model_selection, cwd, ?, shell_tools, tool_policy, id, ?
                   FROM threads WHERE id = ?""",
                (target, target, _timestamp(), source),
            )
            self._db.execute(
                """INSERT INTO thread_workspaces (thread_id, workspace_id)
                   SELECT ?, workspace_id FROM thread_workspaces WHERE thread_id = ?""",
                (target, source),
            )
            self._db.execute(
                """INSERT INTO turns (thread_id, id, context, started_at, finished_at, outcome)
                   SELECT ?, id, context, started_at, finished_at, outcome FROM turns WHERE thread_id = ?
                   AND id IN (SELECT turn_id FROM messages WHERE thread_id = ? AND seq <= ?)""",
                (target, source, source, boundary[0]),
            )
            self._db.execute(
                """INSERT INTO messages (thread_id, id, turn_id, role, display, search_text, favorite, created_at)
                   SELECT ?, id, turn_id, role, display, search_text, favorite, created_at FROM messages
                   WHERE thread_id = ? AND seq <= ? ORDER BY seq""", (target, source, boundary[0]),
            )
            self._db.execute(
                """INSERT INTO items (thread_id, message_seq, kind, data, created_at)
                   SELECT ?, dest.seq, item.kind, item.data, item.created_at FROM items item
                   JOIN messages origin ON origin.seq = item.message_seq
                   JOIN messages dest ON dest.thread_id = ? AND dest.id = origin.id
                   WHERE item.thread_id = ? AND origin.seq <= ? ORDER BY item.seq""",
                (target, target, source, boundary[0]),
            )
            self._db.execute(
                """INSERT INTO sampling_steps (thread_id, turn_id, context, created_at)
                   SELECT ?, step.turn_id, step.context, step.created_at FROM sampling_steps step
                   JOIN (
                       SELECT message.turn_id, max(item.created_at) AS last_item FROM messages message
                       JOIN items item ON item.message_seq = message.seq
                       WHERE message.thread_id = ? AND message.role = 'assistant' GROUP BY message.turn_id
                   ) AS cutoff ON cutoff.turn_id = step.turn_id AND step.created_at <= cutoff.last_item
                   WHERE step.thread_id = ? ORDER BY step.seq""",
                (target, target, source),
            )
            self._db.execute(
                """UPDATE turns SET finished_at = NULL, outcome = NULL WHERE thread_id = ?
                   AND EXISTS (SELECT 1 FROM messages WHERE thread_id = ? AND turn_id = turns.id AND seq > ?)""",
                (target, source, boundary[0]),
            )
            self._close_unfinished_turns(target, "fork_boundary")
