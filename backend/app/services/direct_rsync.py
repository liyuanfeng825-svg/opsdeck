import re
import shlex
import time
from threading import Event
from typing import Callable, Literal

import paramiko

from app.core.errors import ApiError
from app.services.remote_commands import RemoteCommandResult
from app.services.sessions import AuthSession


RSYNC_SSH_CONNECT_TIMEOUT_SECONDS = 10
DIRECT_IDENTITY_FILE = ".ssh/opsdeck_direct_ed25519"
PACK_PROGRESS_MARKER = "OPSDECK_PACK"
UNPACK_PROGRESS_MARKER = "OPSDECK_UNPACK"
PROGRESS_CHECKPOINT_RECORDS = 1024
_PACK_PROGRESS_ACTION = (
    "exec={ read label value < /proc/$PPID/io "
    f"&& echo {PACK_PROGRESS_MARKER} $value; }} 2>/dev/null || :"
)
_UNPACK_PROGRESS_ACTION = (
    "exec={ while read label value; do "
    f'if [ "$label" = "wchar:" ]; then echo {UNPACK_PROGRESS_MARKER} '
    "$value; break; fi; "
    "done < /proc/$PPID/io; } 2>/dev/null || :"
)
_REMOTE_PID_PREFIX = "__OPSDECK_REMOTE_PID__"


def _validate_absolute_path(name: str, value: str) -> None:
    if "\x00" in value:
        raise ValueError(f"{name} cannot contain a null character")
    if not value.startswith("/"):
        raise ValueError(f"{name} must be an absolute path")


def build_direct_copy_command(
    source_path: str,
    target_path: str,
    target_host: str,
    target_port: int,
    target_user: str,
    *,
    overwrite: bool = False,
) -> str:
    _validate_absolute_path("source_path", source_path)
    _validate_absolute_path("target_path", target_path)
    if "\x00" in target_host or "\x00" in target_user:
        raise ValueError("target connection values cannot contain null characters")

    ssh_command = shlex.join(
        (
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"ConnectTimeout={RSYNC_SSH_CONNECT_TIMEOUT_SECONDS}",
            "-o",
            "IdentitiesOnly=yes",
            "-i",
            DIRECT_IDENTITY_FILE,
            "-p",
            str(target_port),
        )
    )
    destination = f"{target_user}@{target_host}:{target_path}"
    arguments: tuple[str, ...] = (
        "rsync",
        "--archive",
        "--protect-args",
        "--info=progress2",
    )
    if not overwrite:
        arguments += ("--ignore-existing",)
    arguments += (
        f"--rsh={ssh_command}",
        "--",
        source_path,
        destination,
    )
    return shlex.join(arguments)


def build_pack_directory_command(
    source_parent: str,
    directory_name: str,
    archive_path: str,
    *,
    progress: bool = False,
) -> str:
    return build_pack_items_command(
        source_parent,
        [directory_name],
        archive_path,
        progress=progress,
    )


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

    _validate_absolute_path("staging_directory", staging_directory)
    if not source_paths:
        raise ValueError("at least one source path is required")
    for path in source_paths:
        _validate_absolute_path("source_path", path)
    return shlex.join(
        (
            "rsync",
            "--archive",
            "--info=progress2",
            "--",
            *source_paths,
            staging_directory.rstrip("/") + "/",
        )
    )


def build_extract_directory_command(
    archive_path: str,
    destination_directory: str,
    *,
    progress: bool = False,
) -> str:
    _validate_absolute_path("archive_path", archive_path)
    _validate_absolute_path("destination_directory", destination_directory)
    arguments: tuple[str, ...] = (
        "tar",
        "--extract",
        "--gzip",
    )
    if progress:
        arguments += (
            f"--checkpoint={PROGRESS_CHECKPOINT_RECORDS}",
            f"--checkpoint-action={_UNPACK_PROGRESS_ACTION}",
        )
    arguments += (
        "--file",
        archive_path,
        "--directory",
        destination_directory,
    )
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
        progress_kind: Literal["rsync", "pack", "unpack"] = "rsync",
    ) -> RemoteCommandResult:
        remote_pid: int | None = None
        try:
            connection = session.get_connection(source_id)
            remote_command = command
            if cancel_event is not None:
                wrapper = (
                    f"printf '{_REMOTE_PID_PREFIX} %s\\n' $$; "
                    f"exec {command}"
                )
                remote_command = shlex.join(
                    ("setsid", "sh", "-c", wrapper)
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
                chunks: list[bytes] = []
                parser = None
                if on_progress is not None:
                    if progress_kind == "rsync":
                        parser = _RsyncProgressParser(on_progress)
                    elif progress_kind == "pack":
                        parser = _MarkerProgressParser(
                            PACK_PROGRESS_MARKER,
                            on_progress,
                        )
                    else:
                        parser = _MarkerProgressParser(
                            UNPACK_PROGRESS_MARKER,
                            on_progress,
                        )
                pid_probe = b""

                def collect_output() -> None:
                    nonlocal remote_pid, pid_probe
                    chunk = channel.recv(65536)
                    chunks.append(chunk)
                    if remote_pid is None and len(pid_probe) < 4096:
                        pid_probe += chunk
                        pid_match = re.search(
                            rf"{_REMOTE_PID_PREFIX} ([0-9]+)".encode(),
                            pid_probe,
                        )
                        if pid_match is not None:
                            remote_pid = int(pid_match.group(1))
                    if parser is not None:
                        parser.feed(chunk.decode("utf-8", errors="ignore"))

                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        if remote_pid is not None:
                            self._terminate_remote_process(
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
                output = b"".join(chunks)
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

    @staticmethod
    def _terminate_remote_process(connection, pid: int) -> None:
        try:
            command = shlex.join(
                (
                    "sh",
                    "-c",
                    f"kill -TERM -- -{pid} 2>/dev/null || exit 0; "
                    f"sleep 0.3; "
                    f"kill -KILL -- -{pid} 2>/dev/null || true",
                )
            )
            _, stdout, _ = connection.exec_command(command)
            stdout.channel.recv_exit_status()
            stdout.channel.close()
        except Exception:
            pass
