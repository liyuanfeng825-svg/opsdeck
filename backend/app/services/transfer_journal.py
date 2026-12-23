from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Any


@dataclass(frozen=True)
class JournaledTransfer:
    task_id: str
    session_id: str
    owner_key: str
    request_json: str
    from_path: str
    to_path: str
    names_json: str
    task_json: str
    status: str
    updated_at: float


def _journaled_from_row(row: sqlite3.Row) -> JournaledTransfer:
    return JournaledTransfer(
        task_id=row["task_id"],
        session_id=row["session_id"],
        owner_key=row["owner_key"],
        request_json=row["request_json"],
        from_path=row["from_path"],
        to_path=row["to_path"],
        names_json=row["names_json"],
        task_json=row["task_json"],
        status=row["status"],
        updated_at=float(row["updated_at"]),
    )


def transfer_owner_key(server: Any) -> str:
    identity = "\0".join(
        (
            str(server.host).strip().casefold(),
            str(server.port),
            str(server.user).strip(),
        )
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


class TransferJournal:
    """Small durable journal for resumable server-to-server transfers."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=30,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA synchronous=NORMAL")
        return connection

    def _initialize(self) -> None:
        with self._lock:
            connection = self._connect()
            try:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS transfer_jobs (
                        task_id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        owner_key TEXT NOT NULL,
                        request_json TEXT NOT NULL,
                        from_path TEXT NOT NULL,
                        to_path TEXT NOT NULL,
                        names_json TEXT NOT NULL,
                        task_json TEXT NOT NULL,
                        status TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS transfer_jobs_owner "
                    "ON transfer_jobs(owner_key, status)"
                )
            finally:
                connection.close()

    def save(self, item: JournaledTransfer) -> None:
        with self._lock:
            connection = self._connect()
            try:
                connection.execute(
                    """
                    INSERT INTO transfer_jobs(
                        task_id,session_id,owner_key,request_json,
                        from_path,to_path,names_json,task_json,status,
                        updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(task_id) DO UPDATE SET
                        session_id=excluded.session_id,
                        request_json=excluded.request_json,
                        from_path=excluded.from_path,
                        to_path=excluded.to_path,
                        names_json=excluded.names_json,
                        task_json=excluded.task_json,
                        status=excluded.status,
                        updated_at=excluded.updated_at
                    """,
                    (
                        item.task_id,
                        item.session_id,
                        item.owner_key,
                        item.request_json,
                        item.from_path,
                        item.to_path,
                        item.names_json,
                        item.task_json,
                        item.status,
                        item.updated_at,
                    ),
                )
            finally:
                connection.close()

    def incomplete_for_owner(
        self,
        owner_key: str,
    ) -> list[JournaledTransfer]:
        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    "SELECT * FROM transfer_jobs "
                    "WHERE owner_key=? AND status IN "
                    "('queued','transferring','paused') "
                    "ORDER BY updated_at",
                    (owner_key,),
                ).fetchall()
            finally:
                connection.close()
        return [_journaled_from_row(row) for row in rows]

    def get(self, task_id: str) -> JournaledTransfer | None:
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    "SELECT * FROM transfer_jobs WHERE task_id=?",
                    (task_id,),
                ).fetchone()
            finally:
                connection.close()
        if row is None:
            return None
        return _journaled_from_row(row)


def encode_transfer_names(names: list[str]) -> str:
    return json.dumps(names, ensure_ascii=False, separators=(",", ":"))


def decode_transfer_names(value: str) -> list[str]:
    parsed = json.loads(value)
    if not isinstance(parsed, list) or not all(
        isinstance(item, str) for item in parsed
    ):
        raise ValueError("invalid transfer names")
    return parsed
