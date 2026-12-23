from dataclasses import dataclass
import shlex

from app.services.direct_rsync import DIRECT_IDENTITY_FILE
from app.services.remote_commands import (
    RemoteCommandRunner,
    SSHRemoteCommandRunner,
)
from app.services.sessions import AuthSession


@dataclass(frozen=True)
class DirectTransferReadiness:
    source_has_rsync: bool
    target_has_rsync: bool
    source_can_reach_target: bool
    credentials_ready: bool


CHECK_RSYNC_COMMAND = "command -v rsync >/dev/null 2>&1"
PROBE_TIMEOUT_SECONDS = 10
SSH_CONNECT_TIMEOUT_SECONDS = 5


def _direct_ssh_command(target_host: str, target_port: int, target_user: str) -> str:
    destination = shlex.quote(f"{target_user}@{target_host}")
    return " ".join(
        (
            "ssh",
            "-o BatchMode=yes",
            "-o StrictHostKeyChecking=yes",
            f"-o ConnectTimeout={SSH_CONNECT_TIMEOUT_SECONDS}",
            "-o IdentitiesOnly=yes",
            "-i",
            DIRECT_IDENTITY_FILE,
            "-p",
            str(target_port),
            "--",
            destination,
            "true",
        )
    )


def probe_direct_transfer_readiness(
    session: AuthSession,
    source_id: str,
    target_id: str,
    *,
    runner: RemoteCommandRunner | None = None,
) -> DirectTransferReadiness:
    command_runner = runner or SSHRemoteCommandRunner()
    target = session.get_record(target_id).server

    source_rsync = command_runner.run(
        session,
        source_id,
        CHECK_RSYNC_COMMAND,
        timeout=PROBE_TIMEOUT_SECONDS,
    )
    target_rsync = command_runner.run(
        session,
        target_id,
        CHECK_RSYNC_COMMAND,
        timeout=PROBE_TIMEOUT_SECONDS,
    )
    direct_ssh = command_runner.run(
        session,
        source_id,
        _direct_ssh_command(target.host, target.port, target.user),
        timeout=PROBE_TIMEOUT_SECONDS,
    )

    connection_ready = direct_ssh.exit_code == 0
    return DirectTransferReadiness(
        source_has_rsync=source_rsync.exit_code == 0,
        target_has_rsync=target_rsync.exit_code == 0,
        source_can_reach_target=connection_ready,
        credentials_ready=connection_ready,
    )
