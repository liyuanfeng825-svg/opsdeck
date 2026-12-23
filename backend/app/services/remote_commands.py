import re
import shlex
from dataclasses import dataclass
from typing import Any, Protocol

import paramiko

from app.core.errors import ApiError
from app.services.sessions import AuthSession


@dataclass(frozen=True)
class RemoteCommandResult:
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""


class RemoteCommandRunner(Protocol):
    def run(
        self,
        session: AuthSession,
        server_id: str,
        command: str,
        *,
        timeout: float,
    ) -> RemoteCommandResult: ...


class SSHRemoteCommandRunner:
    """Run a short command over an SSH connection already owned by the session."""

    def run(
        self,
        session: AuthSession,
        server_id: str,
        command: str,
        *,
        timeout: float,
    ) -> RemoteCommandResult:
        try:
            connection = session.get_connection(server_id)
            stdin, stdout, stderr = connection.exec_command(
                command,
                timeout=timeout,
            )
            channel = stdout.channel
            stdin.close()
            channel.settimeout(timeout)
            output = stdout.read()
            error = stderr.read()
            exit_code = channel.recv_exit_status()
        except ApiError as exc:
            return RemoteCommandResult(None, stderr=exc.message)
        except (
            OSError,
            TimeoutError,
            paramiko.SSHException,
        ) as exc:
            return RemoteCommandResult(None, stderr=str(exc))

        return RemoteCommandResult(
            exit_code,
            stdout=output.decode("utf-8", errors="replace"),
            stderr=error.decode("utf-8", errors="replace"),
        )


def wrap_setsid_with_pid(command: str, pid_prefix: str) -> str:
    """Wrap a shell command in setsid and print its process group PID first."""
    wrapper = f"printf '{pid_prefix} %s\\n' $$; exec {command}"
    return shlex.join(("setsid", "sh", "-c", wrapper))


def extract_remote_pid(data: bytes, pid_prefix: str) -> int | None:
    match = re.search(rf"{re.escape(pid_prefix)} ([0-9]+)".encode(), data)
    return int(match.group(1)) if match is not None else None


def terminate_remote_process_group(connection: Any, pid: int) -> None:
    """Send TERM then KILL to a remote setsid process group."""
    try:
        command = shlex.join(
            (
                "sh",
                "-c",
                f"kill -TERM -- -{pid} 2>/dev/null || exit 0; "
                "sleep 0.3; "
                f"kill -KILL -- -{pid} 2>/dev/null || true",
            )
        )
        _, stdout, _ = connection.exec_command(command)
        stdout.channel.recv_exit_status()
        stdout.channel.close()
    except Exception:
        pass
