from dataclasses import dataclass
from typing import Protocol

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
