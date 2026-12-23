from __future__ import annotations

from dataclasses import dataclass
from secrets import token_urlsafe
from threading import Event, RLock

from paramiko import SSHClient

from app.core.origins import http_origin_for_host, normalize_origin
from app.core.errors import ApiError, ErrorCode
from app.schemas import LoginReq, ServerInfo, ServerItem
from app.services.ssh import SSHCredentials, connect_ssh_credentials


MAIN_SERVER_ID = "srv-main"


@dataclass
class ServerRecord:
    server: ServerInfo
    connection: SSHClient | None
    credentials: SSHCredentials
    is_main: bool = False
    is_fixed: bool = False
    error: str | None = None

    def is_connected(self) -> bool:
        if self.connection is None:
            return False
        get_transport = getattr(self.connection, "get_transport", None)
        if get_transport is None:
            return not bool(getattr(self.connection, "closed", False))
        try:
            transport = get_transport()
        except Exception:
            return False
        return bool(transport and transport.is_active())

    def to_item(self) -> ServerItem:
        if self.server.status == "connecting":
            status = "connecting"
        else:
            status = "connected" if self.is_connected() else "failed"
        return ServerItem(
            id=self.server.id,
            name=self.server.name,
            host=self.server.host,
            port=self.server.port,
            user=self.server.user,
            status=status,
            is_main=self.is_main,
            is_fixed=self.is_fixed,
            error=self.error,
        )


class AuthSession:
    def __init__(
        self,
        session_id: str,
        main_record: ServerRecord,
        page_origin: str | None = None,
    ) -> None:
        self.session_id = session_id
        self._records = {main_record.server.id: main_record}
        self._lock = RLock()
        self._closed = Event()
        self._mesh_lock = RLock()
        self.page_origin = (
            normalize_origin(page_origin)
            or http_origin_for_host(main_record.server.host)
        )

    @property
    def server(self) -> ServerInfo:
        return self.get_record(MAIN_SERVER_ID).server

    @property
    def connection(self) -> SSHClient:
        return self.get_connection(MAIN_SERVER_ID)

    @property
    def main_credentials(self) -> SSHCredentials:
        return self.get_record(MAIN_SERVER_ID).credentials

    def credentials_for(
        self,
        auth_mode: str,
        password: str | None,
        private_key: str | None,
    ) -> SSHCredentials:
        if auth_mode == "reuse":
            return self.main_credentials
        return SSHCredentials.from_values(password, private_key)

    def list_servers(self) -> list[ServerItem]:
        with self._lock:
            records = list(self._records.values())
        return [record.to_item() for record in records]

    def records_snapshot(self) -> list[ServerRecord]:
        with self._lock:
            return list(self._records.values())

    @property
    def closed_event(self) -> Event:
        return self._closed

    @property
    def is_closed(self) -> bool:
        return self._closed.is_set()

    @property
    def mesh_lock(self) -> RLock:
        return self._mesh_lock

    def add_server(
        self,
        server: ServerInfo,
        connection: SSHClient | None,
        credentials: SSHCredentials,
        *,
        is_fixed: bool = False,
    ) -> ServerRecord:
        record = ServerRecord(
            server=server,
            connection=connection,
            credentials=credentials,
            is_fixed=is_fixed,
        )
        with self._lock:
            if self._find_by_endpoint_locked(
                server.host,
                server.port,
                server.user,
            ):
                raise ApiError(
                    ErrorCode.SERVER_ALREADY_EXISTS,
                    "服务器已存在",
                )
            self._records[server.id] = record
        return record

    def find_by_endpoint(
        self,
        host: str,
        port: int,
        user: str,
    ) -> ServerRecord | None:
        with self._lock:
            return self._find_by_endpoint_locked(host, port, user)

    def _find_by_endpoint_locked(
        self,
        host: str,
        port: int,
        user: str,
    ) -> ServerRecord | None:
        normalized_host = host.strip().casefold()
        normalized_user = user.strip()
        return next(
            (
                record
                for record in self._records.values()
                if record.server.host.strip().casefold() == normalized_host
                and record.server.port == port
                and record.server.user.strip() == normalized_user
            ),
            None,
        )

    def get_record(self, server_id: str) -> ServerRecord:
        with self._lock:
            record = self._records.get(server_id)
        if record is None:
            raise ApiError(ErrorCode.SERVER_NOT_CONNECTED)
        return record

    def get_connection(self, server_id: str) -> SSHClient:
        record = self.get_record(server_id)
        if record.connection is None or not record.is_connected():
            raise ApiError(ErrorCode.SERVER_NOT_CONNECTED)
        return record.connection

    def replace_connection(
        self,
        server_id: str,
        connection: SSHClient,
    ) -> ServerRecord:
        with self._lock:
            record = self._records.get(server_id)
            if record is None:
                connection.close()
                raise ApiError(ErrorCode.SERVER_NOT_CONNECTED)
            previous = record.connection
            record.connection = connection
            record.error = None
            record.server = record.server.model_copy(
                update={"status": "connected"}
            )
        if previous is not None and previous is not connection:
            previous.close()
        return record

    def detached_for_transfer(
        self,
        server_ids: list[str],
    ) -> AuthSession:
        """Create task-owned SSH connections that survive page logout."""

        records = {
            record.server.id: record
            for record in self.records_snapshot()
        }
        main = records.get(MAIN_SERVER_ID)
        if main is None:
            raise ApiError(ErrorCode.SERVER_NOT_CONNECTED)

        def clone(record: ServerRecord, *, is_main: bool = False) -> ServerRecord:
            if not record.is_connected():
                raise ApiError(ErrorCode.SERVER_NOT_CONNECTED)
            server = record.server
            connection = connect_ssh_credentials(
                server.host,
                server.port,
                server.user,
                record.credentials,
            )
            cloned = ServerRecord(
                server=server.model_copy(
                    update={"status": "connected"}
                ),
                connection=connection,
                credentials=record.credentials,
                is_main=is_main,
                is_fixed=record.is_fixed,
            )
            return cloned

        detached = AuthSession(
            self.session_id,
            clone(main, is_main=True),
            page_origin=self.page_origin,
        )
        try:
            for server_id in dict.fromkeys(server_ids):
                if server_id == MAIN_SERVER_ID:
                    continue
                record = records.get(server_id)
                if record is None:
                    raise ApiError(ErrorCode.SERVER_NOT_CONNECTED)
                cloned = clone(record)
                try:
                    detached.add_server(
                        record.server,
                        cloned.connection,
                        record.credentials,
                        is_fixed=record.is_fixed,
                    )
                except Exception:
                    if cloned.connection is not None:
                        cloned.connection.close()
                    raise
        except Exception:
            detached.close()
            raise
        return detached

    def mark_failed(self, server_id: str, error: str | None = None) -> None:
        with self._lock:
            record = self._records.get(server_id)
            if record is None:
                raise ApiError(ErrorCode.SERVER_NOT_CONNECTED)
            record.error = error
            record.server = record.server.model_copy(
                update={"status": "failed"}
            )

    def note_error(
        self,
        server_id: str,
        error: str | None,
    ) -> None:
        """记录附加错误，但不把仍然活跃的 SSH 连接误报为断开。"""

        with self._lock:
            record = self._records.get(server_id)
            if record is not None:
                record.error = error

    def remove_server(self, server_id: str) -> None:
        with self._lock:
            record = self._records.get(server_id)
            if record is None:
                raise ApiError(ErrorCode.SERVER_NOT_CONNECTED)
            if record.is_main:
                raise ApiError(ErrorCode.SERVICE_BUSY, "主服务器不能删除")
            del self._records[server_id]
        if record.connection is not None:
            record.connection.close()

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            records = list(self._records.values())
            self._records.clear()
        for record in records:
            if record.connection is not None:
                record.connection.close()


class AuthSessionStore:
    """In-memory login sessions and their server connections."""

    def __init__(self) -> None:
        self._sessions: dict[str, AuthSession] = {}
        self._lock = RLock()

    def create(
        self,
        req: LoginReq,
        connection: SSHClient,
        *,
        page_origin: str | None = None,
    ) -> AuthSession:
        main_server = ServerInfo(
            id=MAIN_SERVER_ID,
            name=req.name,
            host=req.host,
            port=req.port,
            user=req.user,
            status="connected",
        )
        main_record = ServerRecord(
            server=main_server,
            connection=connection,
            credentials=SSHCredentials.from_login(req),
            is_main=True,
        )
        session = AuthSession(
            session_id=token_urlsafe(32),
            main_record=main_record,
            page_origin=page_origin,
        )
        with self._lock:
            self._sessions[session.session_id] = session
        return session

    def get(self, session_id: str) -> AuthSession:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise ApiError(ErrorCode.SESSION_EXPIRED)
        return session

    def remove(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is None:
            raise ApiError(ErrorCode.SESSION_EXPIRED)
        session.close()

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.close()


session_store = AuthSessionStore()
