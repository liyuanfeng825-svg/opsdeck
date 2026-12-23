import base64
import hashlib
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

import paramiko


DEFAULT_DATA_DIR = Path(__file__).resolve().parents[2] / "data"


def normalized_host(host: str) -> str:
    return host.strip().casefold()


def key_fingerprint(key: paramiko.PKey) -> str:
    digest = hashlib.sha256(key.asbytes()).digest()
    encoded = base64.b64encode(digest).decode("ascii").rstrip("=")
    return f"SHA256:{encoded}"


def key_public_line(key: paramiko.PKey) -> str:
    return f"{key.get_name()} {key.get_base64()}"


class HostKeyMismatchError(paramiko.SSHException):
    def __init__(
        self,
        host: str,
        expected: str,
        received: str,
    ) -> None:
        self.host = host
        self.expected = expected
        self.received = received
        super().__init__(
            f"{host} 的主机指纹已变化："
            f"已固定 {expected}，本次收到 {received}"
        )


class HostKeyStore:
    """固定并校验 OpsDeck 管理连接看到的主机公钥。

    首次连接采用首次信任（TOFU）并立即持久化；后续连接必须与已固定
    的公钥逐字节一致。这里不修改用户系统级 known_hosts，避免不同
    OpsDeck 数据目录互相影响。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()

    @property
    def data_dir(self) -> Path:
        configured = os.getenv("OPSDECK_DATA_DIR")
        return Path(configured) if configured else DEFAULT_DATA_DIR

    @property
    def database_path(self) -> Path:
        return self.data_dir / "host_keys.db"

    def _connect(self) -> sqlite3.Connection:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS pinned_host_keys (
                host_key TEXT NOT NULL,
                port INTEGER NOT NULL,
                algorithm TEXT NOT NULL,
                public_key BLOB NOT NULL,
                fingerprint TEXT NOT NULL,
                added_at TEXT NOT NULL,
                PRIMARY KEY (host_key, port)
            )
            """
        )
        return connection

    def verify_or_pin(
        self,
        host: str,
        port: int,
        key: paramiko.PKey,
    ) -> str:
        host_key = normalized_host(host)
        fingerprint = key_fingerprint(key)
        public_key = key.asbytes()
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    """
                    SELECT algorithm, public_key, fingerprint
                    FROM pinned_host_keys
                    WHERE host_key = ? AND port = ?
                    """,
                    (host_key, port),
                ).fetchone()
                if row is None:
                    connection.execute(
                        """
                        INSERT INTO pinned_host_keys (
                            host_key, port, algorithm, public_key,
                            fingerprint, added_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            host_key,
                            port,
                            key.get_name(),
                            public_key,
                            fingerprint,
                            datetime.now(timezone.utc).isoformat(),
                        ),
                    )
                    connection.commit()
                    return fingerprint
                if (
                    row["algorithm"] != key.get_name()
                    or bytes(row["public_key"]) != public_key
                ):
                    raise HostKeyMismatchError(
                        host,
                        str(row["fingerprint"]),
                        fingerprint,
                    )
                return fingerprint
            finally:
                connection.close()

    def get_fingerprint(self, host: str, port: int) -> str | None:
        connection = self._connect()
        try:
            row = connection.execute(
                """
                SELECT fingerprint FROM pinned_host_keys
                WHERE host_key = ? AND port = ?
                """,
                (normalized_host(host), port),
            ).fetchone()
            return str(row["fingerprint"]) if row is not None else None
        finally:
            connection.close()


class PinnedHostKeyPolicy(paramiko.MissingHostKeyPolicy):
    def __init__(
        self,
        store: HostKeyStore,
        host: str,
        port: int,
    ) -> None:
        self._store = store
        self._host = host
        self._port = port

    def missing_host_key(
        self,
        client: paramiko.SSHClient,
        hostname: str,
        key: paramiko.PKey,
    ) -> None:
        stored = self._store.verify_or_pin(
            self._host,
            self._port,
            key,
        )
        if stored != key_fingerprint(key):
            raise HostKeyMismatchError(
                self._host,
                stored,
                key_fingerprint(key),
            )
        client.get_host_keys().add(hostname, key.get_name(), key)


host_key_store = HostKeyStore()


def get_remote_host_key(connection: object) -> paramiko.PKey:
    """读取当前管理连接协商出的服务器主机公钥。"""

    transport = connection.get_transport()  # type: ignore[attr-defined]
    if transport is None:
        raise paramiko.SSHException("SSH 连接没有传输层")
    key = transport.get_remote_server_key()
    if key is None:
        raise paramiko.SSHException("SSH 连接没有服务器主机公钥")
    return key
