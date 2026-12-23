import shlex
from dataclasses import dataclass, field
from threading import Lock, RLock
from typing import Any

from app.core.errors import ApiError, ErrorCode
from app.services.sessions import AuthSession


MARKER_START = b"\x1eOPSDK:"
MARKER_END = b"\x1f"


@dataclass(frozen=True)
class TerminalMarker:
    nonce: str
    batch_id: str
    event: str
    index: int
    exit_code: int


@dataclass
class TerminalSession:
    terminal_id: str
    auth_session_id: str
    server_id: str
    channel: Any
    _write_lock: Lock = field(default_factory=Lock)
    _marker_buffer: bytes = b""

    def send(self, data: bytes | str) -> None:
        with self._write_lock:
            try:
                self.channel.sendall(data)
            except Exception:
                raise ApiError(ErrorCode.SERVER_NOT_CONNECTED) from None

    def recv(self, size: int = 8192) -> bytes:
        return self.channel.recv(size)

    def resize(self, cols: int, rows: int) -> None:
        try:
            self.channel.resize_pty(width=cols, height=rows)
        except Exception:
            return

    def filter_output(
        self,
        data: bytes,
    ) -> tuple[bytes, list[TerminalMarker]]:
        """Remove batch markers without altering terminal bytes.

        Markers and ordinary output can be split at any byte boundary. Keeping
        the parser at byte level also preserves UTF-8 sequences and ANSI escape
        sequences until the terminal emulator receives them.
        """
        buffered = self._marker_buffer + data
        self._marker_buffer = b""
        visible = bytearray()
        markers: list[TerminalMarker] = []

        while buffered:
            start = buffered.find(MARKER_START)
            if start < 0:
                held = self._partial_marker_prefix_length(buffered)
                if held:
                    visible.extend(buffered[:-held])
                    self._marker_buffer = buffered[-held:]
                else:
                    visible.extend(buffered)
                break
            visible.extend(buffered[:start])
            end = buffered.find(MARKER_END, start + len(MARKER_START))
            if end < 0:
                self._marker_buffer = buffered[start:]
                break
            payload = buffered[start + len(MARKER_START):end]
            marker = self._parse_marker(payload)
            if marker is not None:
                markers.append(marker)
            buffered = buffered[end + len(MARKER_END):].lstrip(b"\r\n")

        if len(self._marker_buffer) > 8192:
            visible.extend(self._marker_buffer)
            self._marker_buffer = ""
        return bytes(visible), markers

    @staticmethod
    def _partial_marker_prefix_length(data: bytes) -> int:
        limit = min(len(data), len(MARKER_START) - 1)
        for length in range(limit, 0, -1):
            if data.endswith(MARKER_START[:length]):
                return length
        return 0

    @staticmethod
    def _parse_marker(payload: bytes) -> TerminalMarker | None:
        parts = payload.decode("ascii", errors="replace").split("|")
        if len(parts) != 5:
            return None
        nonce, batch_id, event, raw_index, raw_exit = parts
        if not nonce or not batch_id or not event:
            return None
        try:
            return TerminalMarker(
                nonce=nonce,
                batch_id=batch_id,
                event=event,
                index=int(raw_index),
                exit_code=int(raw_exit),
            )
        except ValueError:
            return None

    def close(self) -> None:
        try:
            self.channel.close()
        except Exception:
            return


class TerminalSessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, TerminalSession] = {}
        self._lock = RLock()

    def register(self, session: TerminalSession) -> TerminalSession:
        with self._lock:
            previous = self._sessions.get(session.terminal_id)
            self._sessions[session.terminal_id] = session
        if previous is not None and previous is not session:
            previous.close()
        return session

    def get(self, terminal_id: str) -> TerminalSession:
        with self._lock:
            session = self._sessions.get(terminal_id)
        if session is None:
            raise ApiError(
                ErrorCode.SERVER_NOT_CONNECTED,
                "目标终端未连接",
            )
        return session

    def remove(self, terminal_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(terminal_id, None)
        if session is not None:
            session.close()

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.close()


terminal_session_store = TerminalSessionStore()


def open_terminal_session(
    auth_session: AuthSession,
    terminal_id: str,
    server_id: str,
    cwd: str,
    cols: int,
    rows: int,
) -> TerminalSession:
    if not cwd.startswith("/") or ".." in cwd.split("/"):
        raise ApiError(ErrorCode.PATH_INVALID)
    connection = auth_session.get_connection(server_id)
    try:
        channel = connection.invoke_shell(
            term="xterm-256color",
            width=max(20, cols),
            height=max(5, rows),
        )
    except Exception:
        raise ApiError(ErrorCode.SERVER_NOT_CONNECTED) from None
    terminal = TerminalSession(
        terminal_id=terminal_id,
        auth_session_id=auth_session.session_id,
        server_id=server_id,
        channel=channel,
    )
    # Keep the server's real prompt and shell environment intact. The terminal
    # emulator renders the PTY output instead of synthesizing a prompt.
    terminal.send(f"cd -- {shlex.quote(cwd)} 2>/dev/null || true\n".encode())
    return terminal_session_store.register(terminal)
