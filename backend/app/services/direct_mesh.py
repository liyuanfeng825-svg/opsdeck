import re
import shlex
from dataclasses import dataclass

import paramiko

from app.core.errors import ApiError, ErrorCode
from app.services.host_keys import get_remote_host_key, key_public_line
from app.services.remote_commands import (
    RemoteCommandResult,
    RemoteCommandRunner,
    SSHRemoteCommandRunner,
)
from app.services.sessions import AuthSession


MESH_COMMAND_TIMEOUT_SECONDS = 15
_SAFE_LABEL = re.compile(r"^[A-Za-z0-9_.-]+$")
REQUIRED_TOOLS = ("ssh-keygen", "rsync", "tar", "gzip")


@dataclass(frozen=True)
class DirectMeshIdentity:
    server_id: str
    public_key: str


def known_hosts_token(host: str, port: int) -> str:
    """Return the host token OpenSSH uses for a non-default SSH port."""

    host = host.strip()
    needs_brackets = port != 22 or ":" in host
    if needs_brackets:
        return f"[{host}]:{port}"
    return host


def _shell_append_unique(filename: str, line: str) -> str:
    if filename not in {"known_hosts", "authorized_keys"}:
        raise ValueError("unsupported SSH file")
    quoted_path = f'"$HOME/.ssh/{filename}"'
    quoted_line = shlex.quote(line)
    return (
        "set -eu; "
        "mkdir -p \"$HOME/.ssh\"; "
        "chmod 700 \"$HOME/.ssh\"; "
        f"touch {quoted_path}; "
        f"chmod 600 {quoted_path}; "
        f"if ! grep -qxF -- {quoted_line} {quoted_path}; then "
        f"printf '%s\\n' {quoted_line} >> {quoted_path}; "
        "fi"
    )


def build_identity_command(server_id: str) -> str:
    if not _SAFE_LABEL.fullmatch(server_id):
        raise ValueError("server_id contains unsafe characters")
    comment = shlex.quote(f"opsdeck-direct@{server_id}")
    return (
        "set -eu; "
        "umask 077; "
        "mkdir -p \"$HOME/.ssh\"; "
        "chmod 700 \"$HOME/.ssh\"; "
        "key=\"$HOME/.ssh/opsdeck_direct_ed25519\"; "
        "if [ ! -s \"$key\" ]; then "
        f"ssh-keygen -q -t ed25519 -N '' -C {comment} -f \"$key\"; "
        "fi; "
        "if [ -s \"$key.pub\" ]; then "
        "cat \"$key.pub\"; "
        "else "
        "ssh-keygen -y -f \"$key\"; "
        "fi"
    )


def build_tool_check_command() -> str:
    checks = " && ".join(
        f"command -v {tool} >/dev/null 2>&1"
        for tool in REQUIRED_TOOLS
    )
    return f"set -eu; {checks}"


def _parse_public_key(result: RemoteCommandResult, server_id: str) -> str:
    if result.exit_code is None or result.exit_code != 0:
        detail = (result.stderr or result.stdout).strip()
        raise ApiError(
            ErrorCode.INTERNAL_ERROR,
            f"无法准备 {server_id} 的直传密钥"
            + (f"：{detail[:300]}" if detail else ""),
        )
    for line in reversed(result.stdout.splitlines()):
        parts = line.strip().split()
        if (
            len(parts) >= 2
            and parts[0].startswith(("ssh-", "ecdsa-"))
            and parts[1]
        ):
            return f"{parts[0]} {parts[1]}"
    raise ApiError(
        ErrorCode.INTERNAL_ERROR,
        f"{server_id} 没有返回有效的直传公钥",
    )


class DirectMeshService:
    """建立受管服务器之间的免交互 rsync SSH 关系。

    每台服务器保存一枚只属于自己的自动化 Ed25519 私钥；其他服务器只
    登记它的公钥。所有写操作都做成幂等追加，不会输出私钥内容。
    """

    def __init__(
        self,
        *,
        runner: RemoteCommandRunner | None = None,
        host_key_reader=get_remote_host_key,
    ) -> None:
        self._runner = runner or SSHRemoteCommandRunner()
        self._host_key_reader = host_key_reader

    def _run(
        self,
        session: AuthSession,
        server_id: str,
        command: str,
    ) -> RemoteCommandResult:
        try:
            return self._runner.run(
                session,
                server_id,
                command,
                timeout=MESH_COMMAND_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            return RemoteCommandResult(None, stderr=str(exc))

    def ensure_session(
        self,
        session: AuthSession,
        *,
        server_ids: list[str] | None = None,
    ) -> list[DirectMeshIdentity]:
        with session.mesh_lock:
            return self._ensure_session_locked(
                session,
                server_ids=server_ids,
            )

    def _ensure_session_locked(
        self,
        session: AuthSession,
        *,
        server_ids: list[str] | None = None,
    ) -> list[DirectMeshIdentity]:
        selected = (
            list(server_ids)
            if server_ids is not None
            else [
                record.server.id
                for record in session.records_snapshot()
                if record.is_connected()
            ]
        )
        if not selected:
            return []

        identities: dict[str, DirectMeshIdentity] = {}
        for server_id in selected:
            tools = self._run(
                session,
                server_id,
                build_tool_check_command(),
            )
            if tools.exit_code is None or tools.exit_code != 0:
                detail = (tools.stderr or tools.stdout).strip()
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    f"{server_id} 缺少直传所需工具"
                    f"（需要 ssh-keygen、rsync、tar、gzip）"
                    + (f"：{detail[:200]}" if detail else ""),
                )
            result = self._run(
                session,
                server_id,
                build_identity_command(server_id),
            )
            public_key = _parse_public_key(result, server_id)
            identities[server_id] = DirectMeshIdentity(
                server_id=server_id,
                public_key=public_key,
            )

        host_keys: dict[str, str] = {}
        for server_id in selected:
            try:
                connection = session.get_connection(server_id)
                host_key: paramiko.PKey = self._host_key_reader(connection)
                host_keys[server_id] = key_public_line(host_key)
            except Exception as exc:
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    f"无法读取 {server_id} 的主机公钥：{exc}",
                ) from None

        for source_id in selected:
            source = session.get_record(source_id).server
            for target_id in selected:
                if target_id == source_id:
                    continue
                target = session.get_record(target_id).server
                host_token = known_hosts_token(
                    target.host,
                    target.port,
                )
                known_hosts_line = (
                    f"{host_token} {host_keys[target_id]} "
                    f"opsdeck@{target_id}"
                )
                result = self._run(
                    session,
                    source_id,
                    _shell_append_unique(
                        "known_hosts",
                        known_hosts_line,
                    ),
                )
                if result.exit_code is None or result.exit_code != 0:
                    detail = (result.stderr or result.stdout).strip()
                    raise ApiError(
                        ErrorCode.INTERNAL_ERROR,
                        f"{source_id} 无法登记 {target_id} 的主机指纹"
                        + (f"：{detail[:300]}" if detail else ""),
                    )

                authorized_line = (
                    f"restrict {identities[source_id].public_key} "
                    f"opsdeck-direct@{source_id}"
                )
                result = self._run(
                    session,
                    target_id,
                    _shell_append_unique(
                        "authorized_keys",
                        authorized_line,
                    ),
                )
                if result.exit_code is None or result.exit_code != 0:
                    detail = (result.stderr or result.stdout).strip()
                    raise ApiError(
                        ErrorCode.INTERNAL_ERROR,
                        f"{target_id} 无法登记 {source_id} 的直传公钥"
                        + (f"：{detail[:300]}" if detail else ""),
                    )
        return list(identities.values())


direct_mesh_service = DirectMeshService()
