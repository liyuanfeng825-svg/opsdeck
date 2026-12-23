#!/usr/bin/env python3
"""OpsDeck upload agent.

This file intentionally has no third-party dependencies.  It contains a
small HTTPS receiver and a local control command.  OpsDeck invokes the
control command through the already authenticated SSH connection; browsers
can only consume single-use tickets issued for one byte range.
"""

from __future__ import annotations

import argparse
import hashlib
from http.cookies import SimpleCookie
import json
import os
import secrets
import shutil
import signal
import sqlite3
import ssl
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any, Iterator
from urllib.parse import parse_qs, quote


PROTOCOL = 1
BUFFER_BYTES = 1024 * 1024
DOWNLOAD_CANCEL_CHECK_BYTES = 4 * BUFFER_BYTES
DOWNLOAD_CANCEL_CHECK_SECONDS = 0.5
DOWNLOAD_PROGRESS_INTERVAL_SECONDS = 0.25
DEFAULT_CONFIG = Path.home() / ".config" / "opsdeck-upload-agent" / "config.json"


def _sync_file(handle: Any) -> None:
    sync = getattr(os, "fdatasync", os.fsync)
    sync(handle.fileno())


class AgentError(Exception):
    def __init__(self, message: str, code: str = "upload_error") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class Config:
    def __init__(self, path: Path) -> None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AgentError(f"无法读取配置：{exc}") from None
        self.public_url = str(raw.get("publicUrl", "")).rstrip("/")
        # 仅用于显式启用的局域网速度验证。默认仍强制可信 HTTPS；
        # 开启后 agent 会以明文 HTTP 提供上传和下载接口。
        self.insecure_http = bool(raw.get("allowInsecureHttp", False))
        self.listen_host = str(raw.get("listenHost", "127.0.0.1"))
        self.listen_port = int(raw.get("listenPort", 18443))
        self.cert = str(raw.get("tlsCert", ""))
        self.key = str(raw.get("tlsKey", ""))
        self.proxy_mode = bool(raw.get("proxyMode", False))
        self.allowed_origins = {
            str(origin).rstrip("/") for origin in raw.get("allowedOrigins", [])
        }
        self.lease_seconds = max(15, int(raw.get("leaseSeconds", 120)))
        self.ticket_seconds = max(10, int(raw.get("ticketSeconds", 60)))
        self.part_bytes = max(1024, int(raw.get("partBytes", 16 * 1024 * 1024)))
        self.max_ticket_segments = max(
            1,
            int(raw.get("maxTicketSegments", 256)),
        )
        self.max_upload_bytes = max(
            1, int(raw.get("maxUploadBytes", 500 * 1024 * 1024 * 1024))
        )
        self.checkpoint_bytes = max(
            1024 * 1024, int(raw.get("checkpointBytes", 32 * 1024 * 1024))
        )
        self.max_pending_bytes = max(
            self.max_upload_bytes,
            int(raw.get("maxPendingBytes", 2 * 1024 * 1024 * 1024 * 1024)),
        )
        self.retention_seconds = max(
            60, int(raw.get("retentionSeconds", 24 * 3600))
        )
        self.download_session_seconds = max(
            300,
            int(raw.get("downloadSessionSeconds", 24 * 3600)),
        )
        self.socket_timeout_seconds = max(
            15, int(raw.get("socketTimeoutSeconds", 300))
        )
        state_dir = Path(
            os.path.expanduser(
                str(
                    raw.get(
                        "stateDir",
                        "~/.local/share/opsdeck-upload-agent",
                    )
                )
            )
        ).resolve(strict=False)
        self.db_path = state_dir / "state.sqlite3"
        self.state_dir = state_dir
        self.download_staging_dir = state_dir / "downloads"

        secure_url = self.public_url.startswith("https://")
        insecure_url = self.public_url.startswith("http://")
        if not secure_url and not (self.insecure_http and insecure_url):
            raise AgentError(
                "publicUrl 必须使用 https://；只有显式设置 "
                "allowInsecureHttp 时才允许 http://"
            )
        if not self.allowed_origins:
            raise AgentError("必须配置 allowedOrigins")
        if (
            not self.proxy_mode
            and not self.insecure_http
            and (not self.cert or not self.key)
        ):
            raise AgentError("直接提供 HTTPS 时必须配置 tlsCert 和 tlsKey")
        if self.proxy_mode and self.listen_host not in {"127.0.0.1", "::1", "localhost"}:
            raise AgentError("proxyMode 只能监听回环地址")


@contextmanager
def _transaction(db: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    else:
        db.commit()


class State:
    def __init__(self, config: Config) -> None:
        self.config = config
        config.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        config.download_staging_dir.mkdir(
            parents=True,
            exist_ok=True,
            mode=0o700,
        )
        self.initialize()

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(
            self.config.db_path,
            timeout=30,
            isolation_level=None,
        )
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def initialize(self) -> None:
        db = self.connect()
        try:
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS uploads (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    target_base TEXT NOT NULL,
                    overwrite INTEGER NOT NULL,
                    lease_seconds INTEGER NOT NULL,
                    lease_until REAL NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    finished_at REAL,
                    error TEXT,
                    batch_uploads INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS files (
                    upload_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    relative_path TEXT NOT NULL,
                    target_path TEXT NOT NULL,
                    parent_path TEXT NOT NULL,
                    parent_dev INTEGER NOT NULL,
                    parent_ino INTEGER NOT NULL,
                    staging_path TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    offset INTEGER NOT NULL DEFAULT 0,
                    durable_offset INTEGER NOT NULL DEFAULT 0,
                    published INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    PRIMARY KEY (upload_id, idx),
                    FOREIGN KEY (upload_id) REFERENCES uploads(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS parts (
                    upload_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    offset INTEGER NOT NULL,
                    length INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    PRIMARY KEY (upload_id, idx, offset)
                );
                CREATE TABLE IF NOT EXISTS tickets (
                    digest TEXT PRIMARY KEY,
                    upload_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    idx INTEGER,
                    offset INTEGER,
                    length INTEGER,
                    expires_at REAL NOT NULL,
                    used_at REAL,
                    revoked_at REAL,
                    FOREIGN KEY (upload_id) REFERENCES uploads(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS tickets_upload
                    ON tickets(upload_id, used_at, revoked_at);
                CREATE TABLE IF NOT EXISTS ticket_segments (
                    digest TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    idx INTEGER NOT NULL,
                    offset INTEGER NOT NULL,
                    length INTEGER NOT NULL,
                    PRIMARY KEY (digest, seq),
                    FOREIGN KEY (digest) REFERENCES tickets(digest) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS part_receipts (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    upload_id TEXT NOT NULL,
                    segments TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    FOREIGN KEY (upload_id) REFERENCES uploads(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS downloads (
                    id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    source_mtime_ns INTEGER NOT NULL DEFAULT 0,
                    delete_after INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    used_at REAL,
                    session_digest TEXT,
                    session_expires_at REAL,
                    completed_at REAL,
                    cancelled_at REAL,
                    sent_bytes INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS download_tickets (
                    digest TEXT PRIMARY KEY,
                    download_id TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    used_at REAL,
                    FOREIGN KEY (download_id) REFERENCES downloads(id) ON DELETE CASCADE
                );
                """
            )
            upload_columns = {
                row["name"]
                for row in db.execute("PRAGMA table_info(uploads)").fetchall()
            }
            if "batch_uploads" not in upload_columns:
                db.execute(
                    "ALTER TABLE uploads "
                    "ADD COLUMN batch_uploads INTEGER NOT NULL DEFAULT 0"
                )
            download_columns = {
                row["name"]
                for row in db.execute(
                    "PRAGMA table_info(downloads)"
                ).fetchall()
            }
            if "session_digest" not in download_columns:
                db.execute(
                    "ALTER TABLE downloads ADD COLUMN session_digest TEXT"
                )
            if "session_expires_at" not in download_columns:
                db.execute(
                    "ALTER TABLE downloads "
                    "ADD COLUMN session_expires_at REAL"
                )
            if "source_mtime_ns" not in download_columns:
                db.execute(
                    "ALTER TABLE downloads "
                    "ADD COLUMN source_mtime_ns INTEGER NOT NULL DEFAULT 0"
                )
            if "cancelled_at" not in download_columns:
                db.execute(
                    "ALTER TABLE downloads ADD COLUMN cancelled_at REAL"
                )
            if "sent_bytes" not in download_columns:
                db.execute(
                    "ALTER TABLE downloads "
                    "ADD COLUMN sent_bytes INTEGER NOT NULL DEFAULT 0"
                )
        finally:
            db.close()

    def recover_after_restart(self) -> None:
        """舍弃已经确认但尚未完成落盘检查点的尾部区间。"""

        db = self.connect()
        try:
            self._cleanup(db)
            with _transaction(db):
                rows = db.execute(
                    "SELECT upload_id, idx, durable_offset FROM files"
                ).fetchall()
                for row in rows:
                    db.execute(
                        "UPDATE files SET offset=durable_offset WHERE upload_id=? AND idx=?",
                        (row["upload_id"], row["idx"]),
                    )
                    db.execute(
                        "DELETE FROM parts WHERE upload_id=? AND idx=? AND offset>=?",
                        (row["upload_id"], row["idx"], row["durable_offset"]),
                    )
                db.execute(
                    "UPDATE uploads SET status='uploading', updated_at=? WHERE status='finalizing'",
                    (time.time(),),
                )
                # 回执只用于识别最近一次请求是否在断线前提交；重启后
                # 由正式偏移和 parts 记录重新判断，不能沿用旧回执。
                db.execute("DELETE FROM part_receipts")
        finally:
            db.close()

    def _cleanup(self, db: sqlite3.Connection) -> None:
        cutoff = time.time() - self.config.retention_seconds
        rows = db.execute(
            "SELECT id FROM uploads WHERE (status IN ('completed','completed_with_error','cancelled','failed') "
            "AND updated_at < ?) OR (status='uploading' AND updated_at < ?)",
            (cutoff, cutoff),
        ).fetchall()
        for row in rows:
            try:
                self._remove_upload_files(db, row["id"])
                with _transaction(db):
                    db.execute("DELETE FROM uploads WHERE id=?", (row["id"],))
            except OSError:
                continue
        self._cleanup_downloads(db)

    def _cleanup_downloads(self, db: sqlite3.Connection) -> None:
        cutoff = time.time() - self.config.retention_seconds
        rows = db.execute(
            "SELECT id, source_path, delete_after FROM downloads "
            "WHERE (completed_at IS NOT NULL AND completed_at < ?) "
            "OR (cancelled_at IS NOT NULL AND cancelled_at < ?) "
            "OR (completed_at IS NULL AND cancelled_at IS NULL AND "
            "COALESCE(session_expires_at, expires_at) < ?)",
            (cutoff, cutoff, cutoff),
        ).fetchall()
        for row in rows:
            if row["delete_after"]:
                try:
                    Path(row["source_path"]).unlink(missing_ok=True)
                except OSError:
                    continue
            with _transaction(db):
                db.execute("DELETE FROM downloads WHERE id=?", (row["id"],))
        referenced = {
            str(Path(row["source_path"]))
            for row in db.execute(
                "SELECT source_path FROM downloads"
            ).fetchall()
        }
        for candidate in self.config.download_staging_dir.glob(
            "opsdeck-download-*.tar.gz"
        ):
            if str(candidate) in referenced:
                continue
            try:
                if candidate.stat().st_mtime < cutoff:
                    candidate.unlink(missing_ok=True)
            except OSError:
                continue

    def create_download(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(payload.get("sourcePath", ""))
        filename = str(payload.get("filename", "")).strip()
        delete_after = bool(payload.get("deleteAfter", False))
        if (
            not Path(raw_path).is_absolute()
            or "\x00" in raw_path
            or ".." in PurePosixPath(raw_path.replace("\\", "/")).parts
        ):
            raise AgentError("下载源路径无效", "path_invalid")
        if (
            not filename
            or filename in {".", ".."}
            or "/" in filename
            or "\\" in filename
            or "\x00" in filename
            or any(char in filename for char in "\r\n")
        ):
            raise AgentError("下载文件名无效", "path_invalid")
        try:
            resolved = Path(raw_path).resolve(strict=True)
            stat = resolved.stat()
        except OSError:
            raise AgentError("下载源文件不存在", "path_not_found") from None
        if not resolved.is_file():
            raise AgentError("下载源路径不是普通文件", "path_invalid")

        now = time.time()
        download_id = f"dd-{secrets.token_urlsafe(18)}"
        ticket = secrets.token_urlsafe(32)
        expires_at = now + self.config.lease_seconds
        db = self.connect()
        try:
            self._cleanup(db)
            with _transaction(db):
                db.execute(
                    "INSERT INTO downloads("
                    "id,filename,source_path,size,source_mtime_ns,"
                    "delete_after,created_at,expires_at"
                    ") VALUES(?,?,?,?,?,?,?,?)",
                    (
                        download_id,
                        filename,
                        str(resolved),
                        int(stat.st_size),
                        int(stat.st_mtime_ns),
                        int(delete_after),
                        now,
                        expires_at,
                    ),
                )
                db.execute(
                    "INSERT INTO download_tickets(digest,download_id,expires_at) VALUES(?,?,?)",
                    (
                        hashlib.sha256(ticket.encode()).hexdigest(),
                        download_id,
                        expires_at,
                    ),
                )
            return {
                "ok": True,
                "downloadId": download_id,
                "ticket": ticket,
                "filename": filename,
                "size": int(stat.st_size),
                "expiresAt": expires_at,
                "sessionSeconds": self.config.download_session_seconds,
            }
        finally:
            db.close()

    def exchange_download(
        self,
        value: str,
        download_id: str,
    ) -> dict[str, Any]:
        """Trade the one-time form ticket for a resumable cookie session."""

        now = time.time()
        digest = hashlib.sha256(value.encode()).hexdigest()
        session_value = secrets.token_urlsafe(32)
        session_digest = hashlib.sha256(session_value.encode()).hexdigest()
        db = self.connect()
        try:
            with _transaction(db):
                row = db.execute(
                    "SELECT d.* FROM download_tickets t "
                    "JOIN downloads d ON d.id=t.download_id "
                    "WHERE t.digest=? AND t.download_id=? "
                    "AND t.used_at IS NULL AND t.expires_at>? "
                    "AND d.cancelled_at IS NULL",
                    (digest, download_id, now),
                ).fetchone()
                if row is None:
                    raise AgentError("下载凭证已失效，请重新准备下载", "ticket_invalid")
                changed = db.execute(
                    "UPDATE download_tickets SET used_at=? "
                    "WHERE digest=? AND used_at IS NULL",
                    (now, digest),
                ).rowcount
                if changed != 1:
                    raise AgentError("下载凭证已使用", "ticket_invalid")
                db.execute(
                    "UPDATE downloads SET used_at=?,session_digest=?,"
                    "session_expires_at=? WHERE id=?",
                    (
                        now,
                        session_digest,
                        now + self.config.download_session_seconds,
                        row["id"],
                    ),
                )
                result = dict(row)
                result["session_value"] = session_value
                result["session_expires_at"] = (
                    now + self.config.download_session_seconds
                )
                return result
        finally:
            db.close()

    def authorize_download(
        self,
        download_id: str,
        session_value: str,
    ) -> dict[str, Any]:
        now = time.time()
        renewed_until = (
            now + self.config.download_session_seconds
        )
        digest = hashlib.sha256(session_value.encode()).hexdigest()
        db = self.connect()
        try:
            with _transaction(db):
                row = db.execute(
                    "SELECT * FROM downloads WHERE id=? "
                    "AND session_digest=? AND session_expires_at>? "
                    "AND cancelled_at IS NULL",
                    (download_id, digest, now),
                ).fetchone()
                if row is None:
                    raise AgentError(
                        "下载会话已失效，请重新开始下载",
                        "ticket_invalid",
                    )
                db.execute(
                    "UPDATE downloads SET session_expires_at=? "
                    "WHERE id=?",
                    (renewed_until, download_id),
                )
                result = dict(row)
                result["session_expires_at"] = renewed_until
                return result
        finally:
            db.close()

    def download_status(self, download_id: str) -> dict[str, Any]:
        if not download_id or len(download_id) > 160:
            raise AgentError("下载任务不存在", "download_not_found")
        now = time.time()
        db = self.connect()
        try:
            row = db.execute(
                "SELECT * FROM downloads WHERE id=?",
                (download_id,),
            ).fetchone()
        finally:
            db.close()
        if row is None:
            raise AgentError("下载任务不存在", "download_not_found")

        size = max(0, int(row["size"]))
        done_bytes = min(
            size,
            max(0, int(row["sent_bytes"] or 0)),
        )
        expires_at = float(row["expires_at"])
        if row["used_at"] is not None:
            session_expires_at = row["session_expires_at"]
            if session_expires_at is not None:
                expires_at = float(session_expires_at)
        if row["completed_at"] is not None:
            status = "success"
            done_bytes = size
        elif row["cancelled_at"] is not None:
            status = "cancelled"
        elif now > expires_at:
            status = "expired"
        elif row["used_at"] is not None:
            status = "transferring"
        else:
            status = "ready"
        return {
            "ok": True,
            "downloadId": download_id,
            "filename": str(row["filename"]),
            "status": status,
            "doneBytes": done_bytes,
            "totalBytes": size,
            "expiresAt": expires_at,
        }

    def download_cancelled(self, download_id: str) -> bool:
        db = self.connect()
        try:
            row = db.execute(
                "SELECT cancelled_at FROM downloads WHERE id=?",
                (download_id,),
            ).fetchone()
        finally:
            db.close()
        return row is not None and row["cancelled_at"] is not None

    def record_download_progress(
        self,
        download_id: str,
        sent_bytes: int,
    ) -> None:
        db = self.connect()
        try:
            with _transaction(db):
                db.execute(
                    "UPDATE downloads SET sent_bytes=MAX(sent_bytes, ?),"
                    "session_expires_at=MAX("
                    "COALESCE(session_expires_at, 0), ?) "
                    "WHERE id=? AND completed_at IS NULL",
                    (
                        max(0, int(sent_bytes)),
                        time.time() + self.config.download_session_seconds,
                        download_id,
                    ),
                )
        finally:
            db.close()

    def cancel_download(self, download_id: str) -> dict[str, Any]:
        now = time.time()
        db = self.connect()
        try:
            row = db.execute(
                "SELECT source_path,delete_after,completed_at "
                "FROM downloads WHERE id=?",
                (download_id,),
            ).fetchone()
            if row is None:
                raise AgentError("下载任务不存在", "download_not_found")
            with _transaction(db):
                db.execute(
                    "UPDATE downloads SET cancelled_at=COALESCE(cancelled_at, ?),"
                    "session_digest=NULL,session_expires_at=0 "
                    "WHERE id=? AND completed_at IS NULL",
                    (now, download_id),
                )
            if row["delete_after"]:
                try:
                    Path(row["source_path"]).unlink(missing_ok=True)
                except OSError:
                    pass
        finally:
            db.close()
        return self.download_status(download_id)

    def finish_download(
        self,
        download_id: str,
        *,
        completed: bool,
    ) -> None:
        db = self.connect()
        try:
            row = db.execute(
                "SELECT source_path,delete_after,cancelled_at "
                "FROM downloads WHERE id=?",
                (download_id,),
            ).fetchone()
            if row is None:
                return
            if completed:
                with _transaction(db):
                    db.execute(
                        "UPDATE downloads SET completed_at=?,sent_bytes=size "
                        "WHERE id=?",
                        (time.time(), download_id),
                    )
            if row["delete_after"] and (
                completed or row["cancelled_at"] is not None
            ):
                Path(row["source_path"]).unlink(missing_ok=True)
        except OSError:
            return
        finally:
            db.close()

    def _remove_upload_files(self, db: sqlite3.Connection, upload_id: str) -> None:
        for row in db.execute(
            "SELECT staging_path, published FROM files WHERE upload_id=?",
            (upload_id,),
        ).fetchall():
            if not row["published"]:
                try:
                    Path(row["staging_path"]).unlink(missing_ok=True)
                except OSError:
                    pass

    def _row(self, db: sqlite3.Connection, upload_id: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT * FROM uploads WHERE id=?", (upload_id,)
        ).fetchone()
        if row is None:
            raise AgentError("上传任务不存在", "upload_not_found")
        return row

    def _files(
        self, db: sqlite3.Connection, upload_id: str
    ) -> list[sqlite3.Row]:
        return db.execute(
            "SELECT * FROM files WHERE upload_id=? ORDER BY idx",
            (upload_id,),
        ).fetchall()

    def public_state(
        self,
        db: sqlite3.Connection,
        upload_id: str,
        *,
        ticket: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        upload = self._row(db, upload_id)
        files = self._files(db, upload_id)
        total = sum(row["size"] for row in files)
        done = sum(min(row["offset"], row["size"]) for row in files)
        elapsed = max(0.001, time.time() - upload["created_at"])
        status = {
            "uploading": "transferring",
            "finalizing": "transferring",
            "completed": "success",
            "completed_with_error": "failed",
            "cancelled": "cancelled",
            "failed": "failed",
        }.get(upload["status"], "failed")
        result: dict[str, Any] = {
            "ok": True,
            "uploadId": upload_id,
            "taskId": upload["task_id"],
            "status": status,
            "totalBytes": total,
            "doneBytes": done,
            "progress": 100.0 if status == "success" else round(done * 100 / total, 2) if total else 0,
            "speed": round(done / elapsed, 2),
            "startedAt": upload["created_at"],
            "files": [
                {
                    "index": row["idx"],
                    "relativePath": row["relative_path"],
                    "size": row["size"],
                    "offset": row["offset"],
                    "error": row["error"],
                }
                for row in files
            ],
            "leaseUntil": upload["lease_until"],
        }
        if upload["finished_at"] is not None:
            result["finishedAt"] = upload["finished_at"]
        receipt = db.execute(
            "SELECT segments,sha256 FROM part_receipts "
            "WHERE upload_id=? ORDER BY seq DESC LIMIT 1",
            (upload_id,),
        ).fetchone()
        if receipt is not None:
            segments = json.loads(receipt["segments"])
            first = segments[0]
            result["receipt"] = {
                "fileIndex": first["fileIndex"],
                "offset": first["offset"],
                "length": sum(item["length"] for item in segments),
                "sha256": receipt["sha256"],
                "segments": segments,
            }
        if ticket is not None:
            result["ticket"] = ticket
        return result

    def _mint(self, db: sqlite3.Connection, upload_id: str, now: float) -> dict[str, Any] | None:
        upload = self._row(db, upload_id)
        if upload["status"] != "uploading" or upload["lease_until"] <= now:
            raise AgentError("上传授权租约已失效，请重新认证后续传", "lease_expired")
        # 同一任务只保留最新一份可写的分片凭证。
        db.execute(
            "UPDATE tickets SET revoked_at=? WHERE upload_id=? AND kind='part' AND used_at IS NULL AND revoked_at IS NULL",
            (now, upload_id),
        )
        limit = "" if upload["batch_uploads"] else " LIMIT 1"
        rows = db.execute(
            "SELECT * FROM files WHERE upload_id=? AND offset < size "
            f"ORDER BY idx{limit}",
            (upload_id,),
        ).fetchall()
        segments: list[dict[str, int]] = []
        remaining = self.config.part_bytes
        for row in rows:
            if remaining <= 0 or len(segments) >= self.config.max_ticket_segments:
                break
            length = min(remaining, row["size"] - row["offset"])
            if length <= 0:
                continue
            segments.append(
                {
                    "fileIndex": int(row["idx"]),
                    "offset": int(row["offset"]),
                    "length": int(length),
                }
            )
            remaining -= length
        if not segments:
            return None

        total_length = sum(item["length"] for item in segments)
        first = segments[0]
        value = secrets.token_urlsafe(32)
        digest = hashlib.sha256(value.encode()).hexdigest()
        expires = now + self.config.ticket_seconds
        db.execute(
            "INSERT INTO tickets(digest,upload_id,kind,idx,offset,length,expires_at) VALUES(?,?,?,?,?,?,?)",
            (
                digest,
                upload_id,
                "part",
                first["fileIndex"],
                first["offset"],
                total_length,
                expires,
            ),
        )
        db.executemany(
            "INSERT INTO ticket_segments(digest,seq,idx,offset,length) "
            "VALUES(?,?,?,?,?)",
            [
                (
                    digest,
                    seq,
                    item["fileIndex"],
                    item["offset"],
                    item["length"],
                )
                for seq, item in enumerate(segments)
            ],
        )
        return {
            "value": value,
            "fileIndex": first["fileIndex"],
            "offset": first["offset"],
            "length": total_length,
            "segments": segments,
            "expiresAt": expires,
        }

    def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        target = str(payload.get("targetPath", ""))
        raw_files = payload.get("files")
        overwrite = bool(payload.get("overwrite", False))
        batch_uploads = bool(payload.get("batchUploads", False))
        if not Path(target).is_absolute() or ".." in PurePosixPath(target.replace("\\", "/")).parts or "\x00" in target:
            raise AgentError("目标目录无效", "path_invalid")
        if not isinstance(raw_files, list) or not raw_files:
            raise AgentError("没有待上传文件", "path_invalid")
        try:
            base = Path(target).resolve(strict=True)
        except OSError:
            raise AgentError("目标目录不存在", "path_not_found") from None
        if not base.is_dir():
            raise AgentError("目标路径不是目录", "path_invalid")

        normalized: list[tuple[str, int]] = []
        seen: set[str] = set()
        total_size = 0
        for item in raw_files:
            if not isinstance(item, dict):
                raise AgentError("文件列表无效", "path_invalid")
            relative = str(item.get("relativePath", "")).replace("\\", "/")
            parts = relative.split("/")
            if (
                not relative
                or relative.startswith("/")
                or any(part in {"", ".", ".."} or "\x00" in part for part in parts)
            ):
                raise AgentError("相对上传路径无效", "path_invalid")
            if relative in seen:
                raise AgentError("上传路径重复", "path_invalid")
            seen.add(relative)
            try:
                size = int(item.get("size", -1))
            except (TypeError, ValueError):
                size = -1
            if size < 0:
                raise AgentError("文件大小无效", "path_invalid")
            total_size += size
            if total_size > self.config.max_upload_bytes:
                raise AgentError("上传任务超过大小限制", "too_large")
            normalized.append((relative, size))

        now = time.time()
        upload_id = f"du-{secrets.token_urlsafe(18)}"
        task_id = f"task-{secrets.token_urlsafe(12)}"
        created: list[Path] = []
        rows: list[tuple[Any, ...]] = []
        try:
            for idx, (relative, size) in enumerate(normalized):
                parts = PurePosixPath(relative).parts
                parent = self._safe_parent(base, parts[:-1])
                final_path = parent / parts[-1]
                if os.path.lexists(final_path) and not overwrite:
                    raise AgentError("目标文件已存在", "path_exists")
                stat = parent.stat()
                staging = parent / (
                    f".{parts[-1][:80]}.opsdeck-{upload_id}-{idx}.part"
                )
                with staging.open("xb") as handle:
                    os.chmod(handle.fileno(), 0o600)
                    handle.truncate(size)
                created.append(staging)
                rows.append(
                    (
                        upload_id,
                        idx,
                        relative,
                        str(final_path),
                        str(parent),
                        int(stat.st_dev),
                        int(stat.st_ino),
                        str(staging),
                        size,
                    )
                )

            db = self.connect()
            try:
                self._cleanup(db)
                with _transaction(db):
                    active = db.execute(
                        "SELECT COALESCE(SUM(size),0) FROM files f JOIN uploads u ON u.id=f.upload_id "
                        "WHERE u.status IN ('uploading','finalizing')"
                    ).fetchone()[0]
                    if int(active) + total_size > self.config.max_pending_bytes:
                        raise AgentError("上传端暂存空间不足", "capacity")
                    db.execute(
                        "INSERT INTO uploads(id,task_id,status,target_base,overwrite,lease_seconds,lease_until,created_at,updated_at,batch_uploads) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (
                            upload_id,
                            task_id,
                            "uploading",
                            str(base),
                            int(overwrite),
                            self.config.lease_seconds,
                            now + self.config.lease_seconds,
                            now,
                            now,
                            int(batch_uploads),
                        ),
                    )
                    db.executemany(
                        "INSERT INTO files(upload_id,idx,relative_path,target_path,parent_path,parent_dev,parent_ino,staging_path,size) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        rows,
                    )
                    ticket = self._mint(db, upload_id, now)
                    result = self.public_state(db, upload_id, ticket=ticket)
                    return result
            finally:
                db.close()
        except Exception:
            for path in created:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    def _safe_parent(self, base: Path, parts: tuple[str, ...]) -> Path:
        current = base
        for part in parts:
            next_path = current / part
            if os.path.lexists(next_path) and next_path.is_symlink():
                raise AgentError("上传目录不能包含符号链接", "path_invalid")
            try:
                next_path.mkdir()
            except FileExistsError:
                pass
            except OSError as exc:
                raise AgentError(f"无法创建目标目录：{exc}", "permission_denied") from None
            if not next_path.is_dir():
                raise AgentError("目标父路径不是目录", "path_invalid")
            current = next_path
        resolved = current.resolve(strict=True)
        try:
            if os.path.commonpath((str(base), str(resolved))) != str(base):
                raise AgentError("目标目录越界", "path_invalid")
        except ValueError:
            raise AgentError("目标目录越界", "path_invalid") from None
        return resolved

    def renew(self, upload_id: str) -> dict[str, Any]:
        db = self.connect()
        try:
            with _transaction(db):
                upload = self._row(db, upload_id)
                if upload["status"] == "uploading":
                    now = time.time()
                    db.execute(
                        "UPDATE uploads SET lease_until=?, updated_at=? WHERE id=?",
                        (now + upload["lease_seconds"], now, upload_id),
                    )
                return self.public_state(db, upload_id)
        finally:
            db.close()

    def recover(self, upload_id: str) -> dict[str, Any]:
        db = self.connect()
        try:
            with _transaction(db):
                now = time.time()
                upload = self._row(db, upload_id)
                if upload["status"] == "uploading":
                    db.execute(
                        "UPDATE uploads SET lease_until=?, updated_at=? WHERE id=?",
                        (now + upload["lease_seconds"], now, upload_id),
                    )
                    ticket = self._mint(db, upload_id, now)
                else:
                    ticket = None
                return self.public_state(db, upload_id, ticket=ticket)
        finally:
            db.close()

    def cancel(self, upload_id: str) -> dict[str, Any]:
        db = self.connect()
        try:
            with _transaction(db):
                upload = self._row(db, upload_id)
                if upload["status"] != "completed" and upload["status"] != "completed_with_error":
                    db.execute(
                        "UPDATE uploads SET status='cancelled',updated_at=?,finished_at=? WHERE id=?",
                        (time.time(), time.time(), upload_id),
                    )
                    db.execute(
                        "UPDATE tickets SET revoked_at=? WHERE upload_id=? AND used_at IS NULL AND revoked_at IS NULL",
                        (time.time(), upload_id),
                    )
                    self._remove_upload_files(db, upload_id)
                return self.public_state(db, upload_id)
        finally:
            db.close()

    def consume(self, value: str) -> dict[str, Any]:
        now = time.time()
        digest = hashlib.sha256(value.encode()).hexdigest()
        db = self.connect()
        try:
            with _transaction(db):
                row = db.execute(
                    "SELECT t.* FROM tickets t JOIN uploads u ON u.id=t.upload_id "
                    "WHERE t.digest=? AND t.kind='part' AND t.used_at IS NULL AND t.revoked_at IS NULL "
                    "AND t.expires_at>? AND u.status='uploading' AND u.lease_until>?",
                    (digest, now, now),
                ).fetchone()
                if row is None:
                    raise AgentError("分片凭证已失效，请重新获取", "ticket_invalid")
                ticket = dict(row)
                segments = [
                    {
                        "fileIndex": int(segment["idx"]),
                        "offset": int(segment["offset"]),
                        "length": int(segment["length"]),
                    }
                    for segment in db.execute(
                        "SELECT idx,offset,length FROM ticket_segments "
                        "WHERE digest=? ORDER BY seq",
                        (digest,),
                    ).fetchall()
                ]
                if not segments:
                    # 兼容升级前已经签发但尚未完成的分片票据。
                    segments = [
                        {
                            "fileIndex": int(row["idx"]),
                            "offset": int(row["offset"]),
                            "length": int(row["length"]),
                        }
                    ]
                for segment in segments:
                    current = db.execute(
                        "SELECT offset FROM files WHERE upload_id=? AND idx=?",
                        (row["upload_id"], segment["fileIndex"]),
                    ).fetchone()
                    if (
                        current is None
                        or current["offset"] != segment["offset"]
                    ):
                        raise AgentError(
                            "分片区间已变化，请重新获取",
                            "ticket_invalid",
                        )
                if sum(item["length"] for item in segments) != row["length"]:
                    raise AgentError("分片票据内容无效", "ticket_invalid")
                ticket["segments"] = segments
                changed = db.execute(
                    "UPDATE tickets SET used_at=? WHERE digest=? AND used_at IS NULL AND revoked_at IS NULL",
                    (now, digest),
                ).rowcount
                if changed != 1:
                    raise AgentError("分片凭证已使用", "ticket_invalid")
                return ticket
        finally:
            db.close()

    def accept_part(
        self,
        ticket: dict[str, Any],
        digest: str,
        segment_digests: list[str] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        segments = ticket["segments"]
        digests = segment_digests or [digest] * len(segments)
        if len(digests) != len(segments):
            raise AgentError("分片摘要数量无效", "conflict")
        db = self.connect()
        try:
            with _transaction(db):
                upload = self._row(db, ticket["upload_id"])
                if upload["status"] != "uploading":
                    raise AgentError("上传任务已停止", "cancelled")
                for segment, segment_digest in zip(segments, digests):
                    end = segment["offset"] + segment["length"]
                    changed = db.execute(
                        "UPDATE files SET offset=? "
                        "WHERE upload_id=? AND idx=? AND offset=?",
                        (
                            end,
                            ticket["upload_id"],
                            segment["fileIndex"],
                            segment["offset"],
                        ),
                    ).rowcount
                    if changed != 1:
                        raise AgentError(
                            "分片进度冲突，请重新获取",
                            "conflict",
                        )
                    db.execute(
                        "INSERT OR REPLACE INTO parts"
                        "(upload_id,idx,offset,length,sha256) "
                        "VALUES(?,?,?,?,?)",
                        (
                            ticket["upload_id"],
                            segment["fileIndex"],
                            segment["offset"],
                            segment["length"],
                            segment_digest,
                        ),
                    )
                db.execute(
                    "INSERT INTO part_receipts(upload_id,segments,sha256) "
                    "VALUES(?,?,?)",
                    (
                        ticket["upload_id"],
                        json.dumps(segments, separators=(",", ":")),
                        digest,
                    ),
                )
                db.execute(
                    "UPDATE uploads SET updated_at=? WHERE id=?",
                    (now, ticket["upload_id"]),
                )
                # 凭证在请求开始时已经通过租约检查。即使租约在这个
                # 有限分片的读取期间到期，也要确认已经完整收到的数据；
                # 只是不再顺便签发下一份凭证。
                next_ticket = (
                    self._mint(db, ticket["upload_id"], now)
                    if upload["lease_until"] > now
                    else None
                )
                return self.public_state(
                    db, ticket["upload_id"], ticket=next_ticket
                )
        finally:
            db.close()

    def checkpoint(self, upload_id: str, file_index: int) -> None:
        db = self.connect()
        try:
            row = db.execute(
                "SELECT staging_path,offset,durable_offset FROM files WHERE upload_id=? AND idx=?",
                (upload_id, file_index),
            ).fetchone()
            if row is None or row["offset"] - row["durable_offset"] < self.config.checkpoint_bytes:
                return
            with open(row["staging_path"], "r+b", buffering=0) as handle:
                _sync_file(handle)
            with _transaction(db):
                db.execute(
                    "UPDATE files SET durable_offset=MAX(durable_offset,?) WHERE upload_id=? AND idx=?",
                    (row["offset"], upload_id, file_index),
                )
        except OSError:
            # 已收到但未同步的数据仍可继续传；进程重启会回到上一个
            # 已同步检查点，而不是错误地声称该区间已持久化。
            return
        finally:
            db.close()

    def finalize(self, upload_id: str) -> dict[str, Any]:
        db = self.connect()
        claimed = False
        try:
            now = time.time()
            with _transaction(db):
                upload = self._row(db, upload_id)
                if upload["status"] == "completed":
                    return self.public_state(db, upload_id)
                if upload["status"] != "uploading" or upload["lease_until"] <= now:
                    raise AgentError("上传授权已失效，请重新登录后完成上传", "lease_expired")
                files = self._files(db, upload_id)
                if any(row["offset"] != row["size"] for row in files):
                    raise AgentError("文件尚未完整接收", "incomplete")
                for row in files:
                    self._verify_part_chain(db, row)
                db.execute(
                    "UPDATE uploads SET status='finalizing',updated_at=? WHERE id=?",
                    (now, upload_id),
                )
                claimed = True

            for row in self._files(db, upload_id):
                if row["published"]:
                    continue
                target = Path(row["target_path"])
                staging = Path(row["staging_path"])
                if not staging.exists():
                    # 上次进程恰好在改名后、记录发布状态前退出。只在这个
                    # 恢复分支读取正式文件，确认它与分段摘要完全一致。
                    if not self._published_file_matches(db, row, target):
                        raise AgentError("暂存文件丢失，无法完成提交", "staging_missing")
                    self._mark_published(db, upload_id, row["idx"])
                    continue
                parent_stat = Path(row["parent_path"]).stat()
                if (
                    parent_stat.st_dev != row["parent_dev"]
                    or parent_stat.st_ino != row["parent_ino"]
                ):
                    raise AgentError("目标目录已被替换，拒绝提交", "path_changed")
                with open(staging, "r+b", buffering=0) as handle:
                    _sync_file(handle)
                if self._row(db, upload_id)["overwrite"]:
                    os.replace(staging, target)
                else:
                    try:
                        os.link(staging, target)
                    except FileExistsError:
                        raise AgentError("目标文件已存在", "path_exists") from None
                    staging.unlink()
                self._sync_directory(target.parent)
                self._mark_published(db, upload_id, row["idx"])

            with _transaction(db):
                finished = time.time()
                db.execute(
                    "UPDATE uploads SET status='completed',updated_at=?,finished_at=? WHERE id=?",
                    (finished, finished, upload_id),
                )
                db.execute("DELETE FROM tickets WHERE upload_id=?", (upload_id,))
                return self.public_state(db, upload_id)
        except AgentError:
            if claimed:
                self._release_finalizing(db, upload_id)
            raise
        except OSError as exc:
            if claimed:
                self._release_finalizing(db, upload_id, str(exc))
            raise AgentError(f"提交文件失败：{exc}", "commit_failed") from None
        finally:
            db.close()

    def _release_finalizing(
        self, db: sqlite3.Connection, upload_id: str, error: str | None = None
    ) -> None:
        try:
            with _transaction(db):
                db.execute(
                    "UPDATE uploads SET status='uploading',updated_at=?,error=? WHERE id=? AND status='finalizing'",
                    (time.time(), error, upload_id),
                )
        except sqlite3.Error:
            pass

    def _mark_published(
        self, db: sqlite3.Connection, upload_id: str, idx: int
    ) -> None:
        with _transaction(db):
            db.execute(
                "UPDATE files SET published=1,durable_offset=size WHERE upload_id=? AND idx=?",
                (upload_id, idx),
            )

    def _verify_part_chain(
        self, db: sqlite3.Connection, row: sqlite3.Row
    ) -> None:
        position = 0
        parts = db.execute(
            "SELECT offset,length FROM parts WHERE upload_id=? AND idx=? ORDER BY offset",
            (row["upload_id"], row["idx"]),
        ).fetchall()
        for part in parts:
            if part["offset"] != position or part["length"] <= 0:
                raise AgentError("分片记录不连续", "corrupt")
            position += part["length"]
        if position != row["size"]:
            raise AgentError("已接收范围不完整", "incomplete")

    def _published_file_matches(
        self, db: sqlite3.Connection, row: sqlite3.Row, target: Path
    ) -> bool:
        try:
            if target.stat().st_size != row["size"]:
                return False
            parts = db.execute(
                "SELECT offset,length,sha256 FROM parts WHERE upload_id=? AND idx=? ORDER BY offset",
                (row["upload_id"], row["idx"]),
            ).fetchall()
            with target.open("rb", buffering=0) as handle:
                for part in parts:
                    remaining = part["length"]
                    digest = hashlib.sha256()
                    while remaining:
                        block = handle.read(min(BUFFER_BYTES, remaining))
                        if not block:
                            return False
                        digest.update(block)
                        remaining -= len(block)
                    if digest.hexdigest() != part["sha256"]:
                        return False
            return True
        except OSError:
            return False

    def _sync_directory(self, path: Path) -> None:
        try:
            descriptor = os.open(path, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(descriptor)
        except OSError:
            pass
        finally:
            os.close(descriptor)


class UploadHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], config: Config, state: State) -> None:
        self.config = config
        self.state = state
        super().__init__(address, UploadHandler)


class UploadHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OpsDeckUpload/1"
    sys_version = ""

    def log_message(self, _format: str, *_args: Any) -> None:
        return

    @property
    def agent(self) -> UploadHTTPServer:
        return self.server  # type: ignore[return-value]

    def setup(self) -> None:
        self.request.settimeout(self.agent.config.socket_timeout_seconds)
        if isinstance(self.request, ssl.SSLSocket):
            self.request.do_handshake()
        super().setup()

    def _cors(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        normalized = origin.rstrip("/")
        if normalized not in self.agent.config.allowed_origins:
            return False
        self.send_header("Access-Control-Allow-Origin", normalized)
        self.send_header("Vary", "Origin")
        return True

    def _json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        keep_alive: bool = True,
    ) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        origin = self.headers.get("Origin")
        normalized = origin.rstrip("/") if origin is not None else None
        if normalized is not None and normalized not in self.agent.config.allowed_origins:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if normalized is not None:
            self.send_header("Access-Control-Allow-Origin", normalized)
            self.send_header("Vary", "Origin")
        if not keep_alive:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, code: str, message: str) -> None:
        self._json(
            status,
            {"ok": False, "code": code, "message": message},
            keep_alive=False,
        )

    def do_OPTIONS(self) -> None:
        origin = self.headers.get("Origin")
        normalized = origin.rstrip("/") if origin is not None else None
        if (
            normalized is not None
            and normalized not in self.agent.config.allowed_origins
        ):
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, PUT, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Authorization, Content-Type",
        )
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    @staticmethod
    def _download_cookie_name(download_id: str) -> str:
        return f"opsdeck_download_{download_id}"

    def _download_session_value(self, download_id: str) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        cookies = SimpleCookie()
        try:
            cookies.load(raw)
        except Exception:
            return None
        morsel = cookies.get(self._download_cookie_name(download_id))
        return morsel.value if morsel is not None else None

    def _download_cookie_header(
        self,
        download_id: str,
        session_value: str,
    ) -> str:
        parts = [
            f"{self._download_cookie_name(download_id)}={session_value}",
            f"Path=/v1/download/{download_id}",
            "HttpOnly",
            "SameSite=Lax",
            (
                "Max-Age="
                f"{self.agent.config.download_session_seconds}"
            ),
        ]
        if self.agent.config.public_url.startswith("https://"):
            parts.append("Secure")
        return "; ".join(parts)

    @staticmethod
    def _byte_range(
        header: str | None,
        size: int,
    ) -> tuple[int, int] | None:
        if not header:
            return None
        unit, separator, value = header.partition("=")
        if (
            unit.strip().lower() != "bytes"
            or not separator
            or "," in value
        ):
            raise ValueError("只支持单个 bytes 范围")
        first, dash, last = value.strip().partition("-")
        if not dash:
            raise ValueError("范围格式无效")
        try:
            if not first:
                suffix = int(last)
                if suffix <= 0 or size <= 0:
                    raise ValueError("范围无效")
                start = max(0, size - suffix)
                end = size - 1
            else:
                start = int(first)
                end = int(last) if last else size - 1
        except ValueError:
            raise ValueError("范围格式无效") from None
        if start < 0 or end < start or start >= size:
            raise ValueError("范围超出文件大小")
        return start, min(end, size - 1)

    def _download_error(
        self,
        status: int,
        code: str,
        message: str,
        *,
        content_range: str | None = None,
    ) -> None:
        body = json.dumps(
            {"ok": False, "code": code, "message": message},
            separators=(",", ":"),
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if content_range is not None:
            self.send_header("Content-Range", content_range)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path != "/v1/download/session":
            self._error(404, "not_found", "接口不存在")
            return
        origin = self.headers.get("Origin")
        normalized_origin = origin.rstrip("/") if origin is not None else None
        if (
            normalized_origin is not None
            and normalized_origin not in self.agent.config.allowed_origins
        ):
            self._error(403, "origin_denied", "请求来源不在允许列表中")
            return
        try:
            content_length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            content_length = -1
        if content_length <= 0 or content_length > 16 * 1024:
            self._error(400, "request_invalid", "下载表单无效")
            return
        try:
            fields = parse_qs(
                self.rfile.read(content_length).decode("utf-8"),
                keep_blank_values=True,
                max_num_fields=4,
            )
            ticket = (fields.get("ticket") or [""])[0]
            download_id = (fields.get("downloadId") or [""])[0]
            if not ticket or not download_id:
                raise ValueError
            download = self.agent.state.exchange_download(
                ticket,
                download_id,
            )
        except AgentError as exc:
            self._error(401, exc.code, exc.message)
            return
        except (UnicodeDecodeError, ValueError):
            self._error(400, "request_invalid", "下载表单无效")
            return

        self.send_response(303)
        self.send_header(
            "Set-Cookie",
            self._download_cookie_header(
                download_id,
                str(download["session_value"]),
            ),
        )
        self.send_header(
            "Location",
            f"/v1/download/{quote(download_id, safe='')}",
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        prefix = "/v1/download/"
        if not path.startswith(prefix) or len(path) == len(prefix):
            self._error(404, "not_found", "接口不存在")
            return
        download_id = path[len(prefix):]
        if "/" in download_id:
            self._error(404, "not_found", "接口不存在")
            return
        origin = self.headers.get("Origin")
        normalized_origin = origin.rstrip("/") if origin is not None else None
        if (
            normalized_origin is not None
            and normalized_origin not in self.agent.config.allowed_origins
        ):
            self._error(403, "origin_denied", "请求来源不在允许列表中")
            return
        session_value = self._download_session_value(download_id)
        if not session_value:
            self._download_error(
                401,
                "ticket_invalid",
                "缺少下载会话",
            )
            return
        try:
            download = self.agent.state.authorize_download(
                download_id,
                session_value,
            )
        except AgentError as exc:
            self._download_error(401, exc.code, exc.message)
            return
        source = Path(download["source_path"])
        try:
            source_stat = source.stat()
        except OSError:
            self._download_error(404, "not_found", "下载源文件不存在")
            return
        current_size = int(source_stat.st_size)
        expected_mtime_ns = int(
            download["source_mtime_ns"] or 0
        )
        if (
            current_size != int(download["size"])
            or (
                expected_mtime_ns
                and int(source_stat.st_mtime_ns) != expected_mtime_ns
            )
        ):
            self._download_error(
                409,
                "source_changed",
                "下载源文件在准备后发生了变化，请重新开始下载",
            )
            return

        etag = '"' + hashlib.sha256(
            (
                f"{download_id}:{current_size}:"
                f"{source_stat.st_mtime_ns}:"
                f"{download['filename']}"
            ).encode("utf-8")
        ).hexdigest()[:32] + '"'
        range_header = self.headers.get("Range")
        if_range = self.headers.get("If-Range")
        if if_range is not None and if_range != etag:
            range_header = None
        try:
            byte_range = self._byte_range(range_header, current_size)
        except ValueError as exc:
            self._download_error(
                416,
                "range_invalid",
                str(exc),
                content_range=f"bytes */{current_size}",
            )
            return

        if byte_range is None:
            start = 0
            end = current_size - 1
            status = 200
        else:
            start, end = byte_range
            status = 206
        length = max(0, end - start + 1)
        filename = str(download["filename"])
        ascii_name = "".join(
            char
            if 32 <= ord(char) < 127 and char not in {'"', "\\", ";"}
            else "_"
            for char in filename
        ) or "download"
        completed = False
        sent = 0
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header(
                    "Content-Range",
                    f"bytes {start}-{end}/{current_size}",
                )
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", etag)
            self.send_header(
                "Content-Disposition",
                f"attachment; filename=\"{ascii_name}\"; "
                f"filename*=UTF-8''{quote(filename, safe='')}",
            )
            self.send_header(
                "Set-Cookie",
                self._download_cookie_header(
                    download_id,
                    session_value,
                ),
            )
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if normalized_origin is not None:
                self.send_header(
                    "Access-Control-Allow-Origin",
                    normalized_origin,
                )
                self.send_header("Vary", "Origin")
            self.send_header(
                "Access-Control-Expose-Headers",
                "Accept-Ranges, Content-Disposition, "
                "Content-Length, Content-Range, ETag",
            )
            self.end_headers()
            if self.command == "HEAD":
                return
            remaining = length
            cancelled = False
            sent_since_cancel_check = 0
            next_cancel_check = 0.0
            next_progress_write = 0.0
            with source.open("rb", buffering=0) as handle:
                handle.seek(start)
                while remaining:
                    now_monotonic = time.monotonic()
                    if (
                        now_monotonic >= next_cancel_check
                        or sent_since_cancel_check
                        >= DOWNLOAD_CANCEL_CHECK_BYTES
                    ):
                        if self.agent.state.download_cancelled(download_id):
                            cancelled = True
                            self.close_connection = True
                            break
                        sent_since_cancel_check = 0
                        next_cancel_check = (
                            now_monotonic + DOWNLOAD_CANCEL_CHECK_SECONDS
                        )
                    block = handle.read(min(BUFFER_BYTES, remaining))
                    if not block:
                        raise ConnectionError("下载源文件提前结束")
                    self.wfile.write(block)
                    sent += len(block)
                    remaining -= len(block)
                    sent_since_cancel_check += len(block)
                    now_monotonic = time.monotonic()
                    if now_monotonic >= next_progress_write:
                        self.agent.state.record_download_progress(
                            download_id,
                            start + sent,
                        )
                        next_progress_write = (
                            now_monotonic + DOWNLOAD_PROGRESS_INTERVAL_SECONDS
                        )
            if not cancelled:
                self.wfile.flush()
                completed = (
                    current_size == 0
                    or (start == 0 and end == current_size - 1)
                )
        except (BrokenPipeError, ConnectionError, ConnectionResetError):
            self.close_connection = True
        except OSError:
            self.close_connection = True
        finally:
            if self.command != "HEAD":
                if sent:
                    self.agent.state.record_download_progress(
                        download_id,
                        start + sent,
                    )
                self.agent.state.finish_download(
                    download_id,
                    completed=completed,
                )

    def do_PUT(self) -> None:
        path = self.path.split("?", 1)[0]
        if path != "/v1/parts":
            self._error(404, "not_found", "接口不存在")
            return
        origin = self.headers.get("Origin")
        if (
            origin is not None
            and origin.rstrip("/") not in self.agent.config.allowed_origins
        ):
            self._error(403, "origin_denied", "请求来源不在允许列表中")
            return
        authorization = self.headers.get("Authorization", "")
        scheme, _, value = authorization.partition(" ")
        if scheme != "OpsDeck-Upload" or not value:
            self._error(401, "ticket_invalid", "缺少分片凭证")
            return
        try:
            ticket = self.agent.state.consume(value)
        except AgentError as exc:
            self._error(401, exc.code, exc.message)
            return
        length_header = self.headers.get("Content-Length")
        try:
            content_length = int(length_header) if length_header is not None else -1
        except ValueError:
            content_length = -1
        if content_length != ticket["length"]:
            self._error(400, "length_invalid", "分片长度与凭证不符")
            return

        try:
            db = self.agent.state.connect()
            try:
                files = {
                    int(row["idx"]): row["staging_path"]
                    for row in db.execute(
                        "SELECT idx,staging_path FROM files "
                        "WHERE upload_id=?",
                        (ticket["upload_id"],),
                    ).fetchall()
                }
            finally:
                db.close()

            digest = hashlib.sha256()
            segment_digests: list[str] = []
            received_total = 0
            for segment in ticket["segments"]:
                staging_path = files.get(segment["fileIndex"])
                if staging_path is None:
                    raise AgentError(
                        "上传文件不存在",
                        "upload_not_found",
                    )
                segment_digest = hashlib.sha256()
                remaining = segment["length"]
                with open(staging_path, "r+b", buffering=0) as handle:
                    handle.seek(segment["offset"])
                    while remaining:
                        block = self.rfile.read(
                            min(BUFFER_BYTES, remaining)
                        )
                        if not block:
                            raise ConnectionError("请求正文提前结束")
                        handle.write(block)
                        digest.update(block)
                        segment_digest.update(block)
                        received_total += len(block)
                        remaining -= len(block)
                        if received_total % (4 * BUFFER_BYTES) == 0:
                            self._ensure_active(ticket["upload_id"])
                segment_digests.append(segment_digest.hexdigest())
            self._ensure_active(ticket["upload_id"])
            state = self.agent.state.accept_part(
                ticket,
                digest.hexdigest(),
                segment_digests,
            )
            for segment in ticket["segments"]:
                self.agent.state.checkpoint(
                    ticket["upload_id"],
                    segment["fileIndex"],
                )
            self._json(200, {**state, "partSha256": digest.hexdigest()})
        except ConnectionError:
            return
        except OSError as exc:
            self._error(500, "write_failed", f"写入暂存文件失败：{exc}")
        except AgentError as exc:
            self._error(409, exc.code, exc.message)

    def _ensure_active(self, upload_id: str) -> None:
        db = self.agent.state.connect()
        try:
            row = db.execute(
                "SELECT status FROM uploads WHERE id=?", (upload_id,)
            ).fetchone()
        finally:
            db.close()
        if row is None or row["status"] != "uploading":
            raise AgentError("上传任务已停止", "cancelled")

def _config_path(value: str | None) -> Path:
    return Path(os.path.expanduser(value)) if value else Path(
        os.path.expanduser(os.environ.get("OPSDECK_UPLOAD_AGENT_CONFIG", str(DEFAULT_CONFIG)))
    )


def control_main(config: Config, action: str, payload: dict[str, Any]) -> dict[str, Any]:
    state = State(config)
    if action == "status":
        return {
            "ok": True,
            "protocol": PROTOCOL,
            "publicUrl": config.public_url,
            "insecureHttp": config.insecure_http,
            "leaseSeconds": config.lease_seconds,
            "ticketSeconds": config.ticket_seconds,
            "partBytes": config.part_bytes,
            "batchUploadsSupported": True,
            "downloadsSupported": True,
            "resumableDownloadsSupported": True,
            "downloadProgressSupported": True,
            "downloadCancellationSupported": True,
            "downloadStagingDirectory": str(
                config.download_staging_dir
            ),
        }
    if action == "create_download":
        return state.create_download(payload)
    if action == "get_download":
        return state.download_status(
            str(payload.get("downloadId", ""))
        )
    if action == "cancel_download":
        return state.cancel_download(
            str(payload.get("downloadId", ""))
        )
    upload_id = str(payload.get("uploadId", ""))
    if action == "create":
        return state.create(payload)
    if action == "renew":
        return state.renew(upload_id)
    if action == "recover":
        return state.recover(upload_id)
    if action == "cancel":
        return state.cancel(upload_id)
    if action == "finalize":
        return state.finalize(upload_id)
    raise AgentError("未知控制动作")


def serve_main(config: Config) -> None:
    state = State(config)
    state.recover_after_restart()
    server = UploadHTTPServer(
        (config.listen_host, config.listen_port),
        config,
        state,
    )
    if not config.proxy_mode and not config.insecure_http:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(config.cert, config.key)
        server.socket = context.wrap_socket(
            server.socket,
            server_side=True,
            do_handshake_on_connect=False,
        )

    def stop(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config")
    parser.add_argument("command", choices=("serve", "control"))
    args = parser.parse_args()
    try:
        config = Config(_config_path(args.config))
        if args.command == "serve":
            serve_main(config)
            return 0
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise AgentError("控制协议版本无效")
        result = control_main(config, str(payload.get("action", "")), payload)
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 0
    except Exception as exc:
        message = exc.message if isinstance(exc, AgentError) else str(exc)
        print(
            json.dumps(
                {"ok": False, "message": message},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
