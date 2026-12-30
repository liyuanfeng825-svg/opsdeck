import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_hex
from threading import Lock, Thread

from cryptography.fernet import Fernet, InvalidToken

from app.core.errors import ApiError, ErrorCode
from app.schemas import ServerInfo
from app.services.direct_agent_config import (
    DirectAgentProvisioner,
    direct_agent_provisioner,
)
from app.services.direct_mesh import DirectMeshService, direct_mesh_service
from app.services.hardware import HardwareService, hardware_service
from app.services.sessions import AuthSession
from app.services.ssh import (
    SSHCredentials,
    connect_ssh_credentials,
)


DEFAULT_DATA_DIR = Path(__file__).resolve().parents[2] / "data"


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ConfiguredServer:
    id: str
    name: str
    host: str
    port: int
    user: str
    auth_mode: str
    note: str | None
    encrypted_password: str | None
    encrypted_private_key: str | None


class ConfiguredServerStore:
    """Persistent server definitions with encrypted independent credentials."""

    def __init__(self) -> None:
        self._key_lock = Lock()

    @property
    def data_dir(self) -> Path:
        configured = os.getenv("OPSDECK_DATA_DIR")
        return Path(configured) if configured else DEFAULT_DATA_DIR

    @property
    def database_path(self) -> Path:
        return self.data_dir / "servers.db"

    @property
    def key_path(self) -> Path:
        return self.data_dir / "credential.key"

    @contextmanager
    def _connection(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS server_configs (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    host TEXT NOT NULL,
                    host_key TEXT NOT NULL,
                    port INTEGER NOT NULL,
                    user TEXT NOT NULL,
                    auth_mode TEXT NOT NULL,
                    note TEXT,
                    encrypted_password TEXT,
                    encrypted_private_key TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(host_key, port, user)
                )
                """
            )
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _fernet(self) -> Fernet:
        with self._key_lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            if not self.key_path.exists():
                key = Fernet.generate_key()
                try:
                    descriptor = os.open(
                        self.key_path,
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                        0o600,
                    )
                except FileExistsError:
                    pass
                else:
                    with os.fdopen(descriptor, "wb") as handle:
                        handle.write(key)
                    try:
                        os.chmod(self.key_path, 0o600)
                    except OSError:
                        pass
            return Fernet(self.key_path.read_bytes().strip())

    def _encrypt(self, value: str | None) -> str | None:
        if not value:
            return None
        return self._fernet().encrypt(value.encode("utf-8")).decode("ascii")

    def _decrypt(self, value: str | None) -> str | None:
        if not value:
            return None
        try:
            return self._fernet().decrypt(value.encode("ascii")).decode("utf-8")
        except InvalidToken:
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                "固定服务器凭据无法解密",
            ) from None

    @staticmethod
    def _host_key(host: str) -> str:
        return host.strip().casefold()

    def create(
        self,
        *,
        name: str,
        host: str,
        port: int,
        user: str,
        auth_mode: str,
        credentials: SSHCredentials,
        note: str | None,
    ) -> ConfiguredServer:
        config_id = f"srv-{token_hex(8)}"
        now = utcnow()
        encrypted_password = (
            self._encrypt(credentials.password)
            if auth_mode == "own"
            else None
        )
        encrypted_private_key = (
            self._encrypt(credentials.private_key)
            if auth_mode == "own"
            else None
        )
        with self._connection() as connection:
            try:
                connection.execute(
                    """
                    INSERT INTO server_configs (
                        id, name, host, host_key, port, user, auth_mode,
                        note, encrypted_password, encrypted_private_key,
                        enabled, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        config_id,
                        name,
                        host,
                        self._host_key(host),
                        port,
                        user,
                        auth_mode,
                        note,
                        encrypted_password,
                        encrypted_private_key,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError:
                raise ApiError(
                    ErrorCode.SERVER_ALREADY_EXISTS,
                    "服务器已存在",
                ) from None
        return ConfiguredServer(
            id=config_id,
            name=name,
            host=host,
            port=port,
            user=user,
            auth_mode=auth_mode,
            note=note,
            encrypted_password=encrypted_password,
            encrypted_private_key=encrypted_private_key,
        )

    def find_by_endpoint(
        self,
        host: str,
        port: int,
        user: str,
    ) -> ConfiguredServer | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM server_configs
                WHERE host_key = ? AND port = ? AND user = ?
                """,
                (self._host_key(host), port, user.strip()),
            ).fetchone()
        return self._from_row(row) if row is not None else None

    def list_enabled(self) -> list[ConfiguredServer]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM server_configs WHERE enabled = 1 ORDER BY created_at"
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def delete(self, config_id: str) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM server_configs WHERE id = ?",
                (config_id,),
            )
        return cursor.rowcount > 0

    def credentials_for(
        self,
        configured: ConfiguredServer,
        main_credentials: SSHCredentials,
    ) -> SSHCredentials:
        if configured.auth_mode == "reuse":
            return main_credentials
        return SSHCredentials.from_values(
            self._decrypt(configured.encrypted_password),
            self._decrypt(configured.encrypted_private_key),
        )

    @staticmethod
    def _from_row(row: sqlite3.Row) -> ConfiguredServer:
        return ConfiguredServer(
            id=row["id"],
            name=row["name"],
            host=row["host"],
            port=row["port"],
            user=row["user"],
            auth_mode=row["auth_mode"],
            note=row["note"],
            encrypted_password=row["encrypted_password"],
            encrypted_private_key=row["encrypted_private_key"],
        )


def ensure_direct_connectivity(
    session: AuthSession,
    server_ids: list[str] | None = None,
    *,
    mesh: DirectMeshService | None = None,
    agent: DirectAgentProvisioner | None = None,
) -> None:
    """Idempotently repair inter-server rsync mesh and per-server upload agents."""
    if session.is_closed:
        return
    if server_ids is None:
        selected = [
            record.server.id
            for record in session.records_snapshot()
            if record.is_connected()
        ]
    else:
        selected = [
            server_id
            for server_id in dict.fromkeys(server_ids)
            if session.get_record(server_id).is_connected()
        ]
    if not selected:
        return
    mesh_service = mesh or direct_mesh_service
    agent_provisioner = agent or direct_agent_provisioner
    with session.mesh_lock:
        mesh_error: str | None = None
        try:
            mesh_service.ensure_session(session)
        except Exception as exc:
            mesh_error = str(exc) or "服务器互传关系仍未恢复"
        for server_id in selected:
            agent_error: str | None = None
            try:
                agent_provisioner.ensure_server(
                    session,
                    server_id,
                    page_origin=session.page_origin,
                )
            except Exception as exc:
                agent_error = str(exc) or "浏览器直传端配置仍未恢复"
            errors = [
                message
                for message in (mesh_error, agent_error)
                if message
            ]
            session.note_error(
                server_id,
                "；".join(errors) if errors else None,
            )


class AutoConnectService:
    def __init__(
        self,
        store: ConfiguredServerStore,
        *,
        mesh: DirectMeshService | None = None,
        agent_provisioner: DirectAgentProvisioner | None = None,
        hardware: HardwareService | None = None,
        reconnect_interval: float = 15.0,
    ) -> None:
        self._store = store
        self._mesh = mesh or direct_mesh_service
        self._agent = agent_provisioner or direct_agent_provisioner
        self._hardware = hardware or hardware_service
        self._reconnect_interval = reconnect_interval
        self._watchers: dict[str, Thread] = {}
        self._watcher_lock = Lock()
        self._executor = ThreadPoolExecutor(
            max_workers=6,
            thread_name_prefix="opsdeck-auto-connect",
        )

    def start(self, session: AuthSession) -> None:
        self._executor.submit(self._prepare_direct, session)
        self._executor.submit(self._ensure_hardware, session, "srv-main")
        for configured in self._store.list_enabled():
            if session.find_by_endpoint(
                configured.host,
                configured.port,
                configured.user,
            ):
                continue
            try:
                credentials = self._store.credentials_for(
                    configured,
                    session.main_credentials,
                )
            except (ApiError, ValueError):
                continue
            server = ServerInfo(
                id=configured.id,
                name=configured.name,
                host=configured.host,
                port=configured.port,
                user=configured.user,
                status="connecting",
                is_fixed=True,
            )
            try:
                session.add_server(
                    server,
                    None,
                    credentials,
                    is_fixed=True,
                )
            except ApiError:
                continue
            self._executor.submit(
                self._connect,
                session,
                configured,
                credentials,
            )
        self._start_watcher(session)

    def _start_watcher(self, session: AuthSession) -> None:
        with self._watcher_lock:
            previous = self._watchers.get(session.session_id)
            if previous is not None and previous.is_alive():
                return

            def watch() -> None:
                while not session.closed_event.wait(
                    self._reconnect_interval
                ):
                    for record in session.records_snapshot():
                        if (
                            not (record.is_fixed or record.is_main)
                            or session.is_closed
                        ):
                            continue
                        if record.is_connected():
                            if record.error:
                                self._executor.submit(
                                    self._repair_direct,
                                    session,
                                    record.server.id,
                                )
                            continue
                        self._executor.submit(
                            self._connect,
                            session,
                            ConfiguredServer(
                                id=record.server.id,
                                name=record.server.name,
                                host=record.server.host,
                                port=record.server.port,
                                user=record.server.user,
                                auth_mode="session",
                                note=None,
                                encrypted_password=None,
                                encrypted_private_key=None,
                            ),
                            record.credentials,
                        )
                with self._watcher_lock:
                    current = self._watchers.get(session.session_id)
                    if current is current_thread:
                        self._watchers.pop(session.session_id, None)

            current_thread = Thread(
                target=watch,
                name=f"opsdeck-reconnect-{session.session_id[:8]}",
                daemon=True,
            )
            self._watchers[session.session_id] = current_thread
            current_thread.start()

    def _ensure_direct(
        self,
        session: AuthSession,
        server_ids: list[str],
    ) -> None:
        ensure_direct_connectivity(
            session,
            server_ids,
            mesh=self._mesh,
            agent=self._agent,
        )

    def _repair_direct(
        self,
        session: AuthSession,
        server_id: str,
    ) -> None:
        self._ensure_direct(session, [server_id])

    def _prepare_direct(self, session: AuthSession) -> None:
        self._ensure_direct(session, ["srv-main"])

    def _ensure_hardware(
        self,
        session: AuthSession,
        server_id: str,
    ) -> None:
        self._hardware.ensure_drivers(session, server_id)

    def ensure_drivers(
        self,
        session: AuthSession,
        server_id: str,
    ) -> None:
        self._executor.submit(self._ensure_hardware, session, server_id)

    def _connect(
        self,
        session: AuthSession,
        configured: ConfiguredServer,
        credentials: SSHCredentials,
    ) -> None:
        try:
            connection = connect_ssh_credentials(
                configured.host,
                configured.port,
                configured.user,
                credentials,
            )
        except Exception as exc:
            try:
                session.mark_failed(
                    configured.id,
                    str(exc) or "固定服务器自动连接失败",
                )
            except ApiError:
                pass
            return
        try:
            session.replace_connection(configured.id, connection)
        except ApiError:
            connection.close()
            return
        self._ensure_direct(session, [configured.id])
        self._ensure_hardware(session, configured.id)


configured_server_store = ConfiguredServerStore()
auto_connect_service = AutoConnectService(configured_server_store)
