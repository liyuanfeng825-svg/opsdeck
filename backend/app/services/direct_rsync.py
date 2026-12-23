import re
import shlex
import time
from threading import Event
from typing import Callable, Literal

import paramiko

from app.core.errors import ApiError
from app.services.remote_commands import (
    RemoteCommandResult,
    extract_remote_pid,
    terminate_remote_process_group,
    wrap_setsid_with_pid,
)
from app.services.sessions import AuthSession


RSYNC_SSH_CONNECT_TIMEOUT_SECONDS = 10
RSYNC_SSH_ALIVE_INTERVAL_SECONDS = 15
RSYNC_SSH_ALIVE_COUNT_MAX = 4
RSYNC_IO_TIMEOUT_SECONDS = 120
COMMAND_OUTPUT_TAIL_BYTES = 256 * 1024
DIRECT_IDENTITY_FILE = ".ssh/opsdeck_direct_ed25519"
PACK_PROGRESS_MARKER = "OPSDECK_PACK"
PROGRESS_CHECKPOINT_RECORDS = 1024
_PACK_PROGRESS_ACTION = (
    "exec={ read label value < /proc/$PPID/io "
    f"&& echo {PACK_PROGRESS_MARKER} $value; }} 2>/dev/null || :"
)
_REMOTE_PID_PREFIX = "__OPSDECK_REMOTE_PID__"


def _validate_absolute_path(name: str, value: str) -> None:
    if "\x00" in value:
        raise ValueError(f"{name} cannot contain a null character")
    if not value.startswith("/"):
        raise ValueError(f"{name} must be an absolute path")


def build_pack_items_command(
    source_parent: str,
    names: list[str],
    archive_path: str,
    *,
    progress: bool = False,
) -> str:
    """Pack one or more selected top-level items into one gzip tar archive."""

    _validate_absolute_path("source_parent", source_parent)
    _validate_absolute_path("archive_path", archive_path)
    if not names:
        raise ValueError("at least one item is required")
    for name in names:
        if (
            not name
            or name in {".", ".."}
            or "/" in name
            or "\x00" in name
        ):
            raise ValueError("item names must be single path components")
    arguments: tuple[str, ...] = (
        "tar",
        "--use-compress-program=gzip -1",
    )
    if progress:
        arguments += (
            f"--checkpoint={PROGRESS_CHECKPOINT_RECORDS}",
            f"--checkpoint-action={_PACK_PROGRESS_ACTION}",
        )
    arguments += (
        "-C",
        source_parent,
        "-cf",
        archive_path,
        "--",
        *names,
    )
    return shlex.join(arguments)


def build_local_stage_copy_command(
    source_paths: list[str],
    staging_directory: str,
) -> str:
    """Copy several server-local items into a staging directory with rsync."""

    return build_stage_copy_command(
        source_paths,
        staging_directory,
    )


def build_stage_copy_command(
    source_paths: list[str],
    staging_directory: str,
    *,
    target_host: str | None = None,
    target_port: int | None = None,
    target_user: str | None = None,
) -> str:
    """Copy source items into a target-local staging directory."""

    _validate_absolute_path("staging_directory", staging_directory)
    if not source_paths:
        raise ValueError("at least one source path is required")
    for path in source_paths:
        _validate_absolute_path("source_path", path)
    destination = staging_directory.rstrip("/") + "/"
    arguments: list[str] = [
        "rsync",
        "--archive",
        "--protect-args",
        "--append-verify",
        "--partial",
        f"--timeout={RSYNC_IO_TIMEOUT_SECONDS}",
        "--info=progress2",
    ]
    if target_host is not None:
        if target_port is None or target_user is None:
            raise ValueError(
                "target port and user are required for a remote copy"
            )
        if "\x00" in target_host or "\x00" in target_user:
            raise ValueError(
                "target connection values cannot contain null characters"
            )
        ssh_command = shlex.join(
            (
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                (
                    "ConnectTimeout="
                    f"{RSYNC_SSH_CONNECT_TIMEOUT_SECONDS}"
                ),
                "-o",
                (
                    "ServerAliveInterval="
                    f"{RSYNC_SSH_ALIVE_INTERVAL_SECONDS}"
                ),
                "-o",
                (
                    "ServerAliveCountMax="
                    f"{RSYNC_SSH_ALIVE_COUNT_MAX}"
                ),
                "-o",
                "IdentitiesOnly=yes",
                "-i",
                DIRECT_IDENTITY_FILE,
                "-p",
                str(target_port),
            )
        )
        arguments.append(f"--rsh={ssh_command}")
        destination = f"{target_user}@{target_host}:{destination}"
    arguments += [
        "--",
        *source_paths,
        destination,
    ]
    return shlex.join(arguments)


class _RsyncProgressParser:
    _RECORD = re.compile(r"^\s*([0-9][0-9,.\s]*?)\s+\d{1,3}%")

    def __init__(self, on_progress: Callable[[int], None]) -> None:
        self._on_progress = on_progress
        self._buffer = ""

    def feed(self, text: str) -> None:
        self._buffer += text
        records = re.split(r"[\r\n]", self._buffer)
        self._buffer = records.pop()
        for record in records:
            self._emit(record)

    def finish(self) -> None:
        self._emit(self._buffer)
        self._buffer = ""

    def _emit(self, record: str) -> None:
        match = self._RECORD.match(record)
        if match is None:
            return
        digits = re.sub(r"[,.\s]", "", match.group(1))
        if digits:
            self._on_progress(int(digits))


class _MarkerProgressParser(_RsyncProgressParser):
    def __init__(
        self,
        marker: str,
        on_progress: Callable[[int], None],
    ) -> None:
        super().__init__(on_progress)
        self._record = re.compile(
            rf"^\s*{re.escape(marker)}\s+([0-9]+)\s*$"
        )

    def _emit(self, record: str) -> None:
        match = self._record.match(record)
        if match is not None:
            self._on_progress(int(match.group(1)))


class DirectRsyncExecutor:
    """Run a direct transfer command and wait for its exit code."""

    def run(
        self,
        session: AuthSession,
        source_id: str,
        command: str,
        *,
        cancel_event: Event | None = None,
        on_progress: Callable[[int], None] | None = None,
        progress_kind: Literal["rsync", "pack"] = "rsync",
    ) -> RemoteCommandResult:
        remote_pid: int | None = None
        try:
            connection = session.get_connection(source_id)
            remote_command = (
                wrap_setsid_with_pid(command, _REMOTE_PID_PREFIX)
                if cancel_event is not None
                else command
            )
            stdin, stdout, _ = connection.exec_command(
                f"{remote_command} 2>&1"
            )
            stdin.close()
            channel = stdout.channel
            if cancel_event is None and on_progress is None:
                output = stdout.read()
                exit_code = channel.recv_exit_status()
            else:
                output_tail = bytearray()
                parser = None
                if on_progress is not None:
                    if progress_kind == "rsync":
                        parser = _RsyncProgressParser(on_progress)
                    else:
                        parser = _MarkerProgressParser(
                            PACK_PROGRESS_MARKER,
                            on_progress,
                        )
                pid_probe = b""

                def collect_output() -> None:
                    nonlocal remote_pid, pid_probe
                    chunk = channel.recv(65536)
                    output_tail.extend(chunk)
                    if len(output_tail) > COMMAND_OUTPUT_TAIL_BYTES:
                        del output_tail[
                            :-COMMAND_OUTPUT_TAIL_BYTES
                        ]
                    if remote_pid is None and len(pid_probe) < 4096:
                        pid_probe += chunk
                        remote_pid = extract_remote_pid(
                            pid_probe,
                            _REMOTE_PID_PREFIX,
                        )
                    if parser is not None:
                        parser.feed(chunk.decode("utf-8", errors="ignore"))

                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        if remote_pid is not None:
                            terminate_remote_process_group(
                                connection,
                                remote_pid,
                            )
                        channel.close()
                        return RemoteCommandResult(
                            None,
                            stderr="传输已取消",
                        )
                    if channel.recv_ready():
                        collect_output()
                        continue
                    if channel.exit_status_ready():
                        while channel.recv_ready():
                            collect_output()
                        if parser is not None:
                            parser.finish()
                        break
                    if channel.closed:
                        return RemoteCommandResult(
                            None,
                            stderr="SSH 执行通道已关闭",
                        )
                    if cancel_event is not None:
                        cancel_event.wait(0.05)
                    else:
                        time.sleep(0.05)
                output = bytes(output_tail)
                exit_code = channel.recv_exit_status()
        except ApiError as exc:
            return RemoteCommandResult(None, stderr=exc.message)
        except (
            EOFError,
            OSError,
            TimeoutError,
            paramiko.SSHException,
        ) as exc:
            return RemoteCommandResult(None, stderr=str(exc))

        cleaned_output = re.sub(
            rf"{_REMOTE_PID_PREFIX} [0-9]+\r?\n".encode(),
            b"",
            output,
            count=1,
        )
        return RemoteCommandResult(
            exit_code,
            stdout=cleaned_output.decode("utf-8", errors="replace"),
        )
