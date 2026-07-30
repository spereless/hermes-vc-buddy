from __future__ import annotations

import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class ResearchTask:
    task_id: str
    guild_id: int
    user_id: int
    query: str


class VoiceHistoryStore:
    """Durable local VC transcript metadata and background research queue."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS voice_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'conversation',
                    task_id TEXT,
                    content TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_voice_entries_guild_time
                    ON voice_entries(guild_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS research_tasks (
                    task_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    query TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_research_tasks_status
                    ON research_tasks(status, created_at);
                """
            )

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def record(
        self,
        *,
        guild_id: int,
        user_id: int,
        role: str,
        content: str,
        kind: str = "conversation",
        task_id: str | None = None,
    ) -> None:
        content = re.sub(r"\s+", " ", str(content or "")).strip()[:12_000]
        if not content:
            return
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO voice_entries(created_at,guild_id,user_id,role,kind,task_id,content) VALUES(?,?,?,?,?,?,?)",
                (self._now(), guild_id, user_id, role[:20], kind[:30], task_id, content),
            )

    def search(self, *, guild_id: int, query: str, limit: int = 8) -> str:
        query = re.sub(r"\s+", " ", str(query or "")).strip()
        limit = max(1, min(int(limit), 20))
        stop = {"the", "that", "this", "what", "was", "about", "asked", "other", "day", "regarding", "hermes"}
        tokens = [token for token in re.findall(r"[a-z0-9$]{2,}", query.lower()) if token not in stop][:8]
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT created_at,role,kind,content FROM voice_entries WHERE guild_id=? ORDER BY id DESC LIMIT 250",
                (guild_id,),
            ).fetchall()
        ranked = []
        for row in rows:
            content_lower = row["content"].lower()
            score = sum(1 for token in tokens if token in content_lower)
            if tokens and score == 0:
                continue
            ranked.append((score, row))
        ranked.sort(key=lambda item: item[0], reverse=True)
        selected = [row for _, row in ranked[:limit]]
        if not selected:
            return "No matching prior VC conversation or completed research was found."
        lines = ["Relevant prior VC history, newest matches preferred:"]
        for row in selected:
            timestamp = str(row["created_at"]).replace("T", " ").replace("+00:00", " UTC")
            lines.append(f"- {timestamp} | {row['role']} | {row['kind']} | {row['content'][:1200]}")
        return "\n".join(lines)[:10_000]

    def enqueue_research(self, *, guild_id: int, user_id: int, query: str) -> ResearchTask:
        task = ResearchTask(uuid.uuid4().hex[:12], guild_id, user_id, re.sub(r"\s+", " ", query).strip()[:4000])
        now = self._now()
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO research_tasks(task_id,created_at,updated_at,guild_id,user_id,query,status) VALUES(?,?,?,?,?,?,?)",
                (task.task_id, now, now, task.guild_id, task.user_id, task.query, "queued"),
            )
        self.record(
            guild_id=guild_id,
            user_id=user_id,
            role="user",
            kind="research_request",
            task_id=task.task_id,
            content=query,
        )
        return task

    def set_task_status(self, task_id: str, status: str, result: str = "") -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE research_tasks SET status=?,result=?,updated_at=? WHERE task_id=?",
                (status, str(result or "")[:20_000], self._now(), task_id),
            )

    def recover_pending(self, *, guild_id: int) -> list[ResearchTask]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT task_id,guild_id,user_id,query FROM research_tasks WHERE guild_id=? AND status IN ('queued','running') ORDER BY created_at",
                (guild_id,),
            ).fetchall()
            connection.execute(
                "UPDATE research_tasks SET status='queued',updated_at=? WHERE guild_id=? AND status='running'",
                (self._now(), guild_id),
            )
        return [ResearchTask(row["task_id"], row["guild_id"], row["user_id"], row["query"]) for row in rows]
