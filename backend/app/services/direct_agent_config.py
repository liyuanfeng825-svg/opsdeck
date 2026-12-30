from __future__ import annotations

import errno
import json
import posixpath
import shlex
from dataclasses import dataclass
from pathlib import Path
from secrets import token_hex
from typing import Any
from urllib.parse import urlsplit

from app.core.origins import (
    http_origin_for_host,
    normalize_origin,
    required_agent_origins,
)
from app.services.remote_commands import (
    RemoteCommandResult,
    RemoteCommandRunner,
    SSHRemoteCommandRunner,
)
from app.services.sessions import AuthSession


DEFAULT_AGENT_PORT = 18443
AGENT_RELATIVE_PATH = ".local/bin/opsdeck-upload-agent"
CONFIG_RELATIVE_PATH = ".config/opsdeck-upload-agent/config.json"
STATE_RELATIVE_PATH = ".local/share/opsdeck-upload-agent"
UNIT_RELATIVE_PATH = (
    ".config/systemd/user/opsdeck-upload-agent.service"
)
REMOTE_TIMEOUT_SECONDS = 20
SERVICE_TIMEOUT_SECONDS = 35

UNIT_CONTENT = """[Unit]
Description=OpsDeck direct transfer agent
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/env python3 %h/.local/bin/opsdeck-upload-agent serve
Restart=on-failure
RestartSec=2
NoNewPrivileges=true
UMask=0077

[Install]
WantedBy=default.target
"""


class DirectAgentConfigError(RuntimeError):
    """The direct-transfer agent could not be checked or repaired."""


@dataclass(frozen=True)
class DirectAgentResult:
    server_id: str
    public_url: str
    changed: bool
    restarted: bool
    service_mode: str | None = None


def agent_source_path() -> Path:
    """Locate the single source used by HTTP and release installs."""

    module = Path(__file__).resolve()
    candidates = [
        module.parents[2]
        / "deploy"
        / "upload-agent"
        / "opsdeck_upload_agent.py",
    ]
    if len(module.parents) >= 4:
        candidates.append(
            module.parents[3]
            / "deploy"
            / "upload-agent"
            / "opsdeck_upload_agent.py"
        )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise DirectAgentConfigError(
        "OpsDeck 后端部署包缺少直传端程序 "
        "deploy/upload-agent/opsdeck_upload_agent.py，无法自动配置"
    )


def _canonical_public_url(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip().rstrip("/")
    try:
        parsed = urlsplit(normalized)
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _is_loopback(host: str) -> bool:
    value = host.strip().casefold().strip("[]")
    return (
        value in {"localhost", "::1", "0:0:0:0:0:0:0:1"}
        or value.startswith("127.")
    )


def _visible_host(server_host: str, page_origin: str) -> str:
    host = server_host.strip()
    if _is_loopback(host):
        page_host = urlsplit(page_origin).hostname
        if page_host:
            return page_host
    return host


def _bounded_int(
    value: Any,
    default: int,
    minimum: int,
) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, parsed)


def build_desired_agent_config(
    existing: dict[str, Any] | None,
    *,
    server_host: str,
    page_origin: str,
    main_host: str,
    home: str,
) -> dict[str, Any]:
    """Return a complete config while preserving an existing HTTPS setup."""

    current = dict(existing or {})
    normalized_page = normalize_origin(page_origin)
    if normalized_page is None:
        raise DirectAgentConfigError("无法识别当前 OpsDeck 页面来源")
    page_scheme = urlsplit(normalized_page).scheme

    configured_url = _canonical_public_url(current.get("publicUrl"))
    auto_created = configured_url is None
    if configured_url is not None:
        public_url = configured_url
    else:
        if page_scheme != "http":
            raise DirectAgentConfigError(
                "当前页面使用 HTTPS，但目标服务器没有有效的直传配置；"
                "自动配置不会伪造 HTTPS 证书，请先提供可信证书或反向代理"
            )
        public_url = http_origin_for_host(
            _visible_host(server_host, normalized_page),
            DEFAULT_AGENT_PORT,
        )

    public_scheme = urlsplit(public_url).scheme
    if page_scheme == "https" and public_scheme == "http":
        raise DirectAgentConfigError(
            "当前页面使用 HTTPS，但目标直传端仍是显式 HTTP；"
            "浏览器会阻止混合内容，请先为直传端配置 HTTPS"
        )

    listen_port = _bounded_int(
        current.get("listenPort"),
        DEFAULT_AGENT_PORT,
        1,
    )
    if listen_port > 65535:
        listen_port = DEFAULT_AGENT_PORT

    if public_scheme == "http":
        allow_insecure_http = True
        proxy_mode = False
    else:
        allow_insecure_http = bool(
            current.get("allowInsecureHttp", False)
        )
        proxy_mode = bool(current.get("proxyMode", False))

    if auto_created:
        listen_host = "0.0.0.0"
        listen_port = DEFAULT_AGENT_PORT
    else:
        raw_listen_host = current.get("listenHost")
        listen_host = (
            str(raw_listen_host).strip()
            if isinstance(raw_listen_host, str)
            and raw_listen_host.strip()
            else "127.0.0.1" if proxy_mode else "0.0.0.0"
        )
        if proxy_mode:
            listen_host = "127.0.0.1"
        elif _is_loopback(listen_host):
            listen_host = "0.0.0.0"

    origins: list[str] = []
    raw_origins = current.get("allowedOrigins")
    if isinstance(raw_origins, list):
        for raw_origin in raw_origins:
            origin = normalize_origin(
                str(raw_origin) if raw_origin is not None else None
            )
            if origin is not None and origin not in origins:
                origins.append(origin)
    for origin in sorted(
        required_agent_origins(normalized_page, main_host)
    ):
        if origin not in origins:
            origins.append(origin)

    state_dir = posixpath.join(home, STATE_RELATIVE_PATH)
    desired = current
    desired.update(
        {
            "publicUrl": public_url,
            "allowedOrigins": origins,
            "listenHost": listen_host,
            "listenPort": listen_port,
            "allowInsecureHttp": allow_insecure_http,
            "proxyMode": proxy_mode,
            "partBytes": _bounded_int(
                current.get("partBytes"),
                16 * 1024 * 1024,
                1024,
            ),
            "leaseSeconds": _bounded_int(
                current.get("leaseSeconds"),
                120,
                15,
            ),
            "ticketSeconds": _bounded_int(
                current.get("ticketSeconds"),
                60,
                10,
            ),
            "maxTicketSegments": _bounded_int(
                current.get("maxTicketSegments"),
                256,
                1,
            ),
            "checkpointBytes": _bounded_int(
                current.get("checkpointBytes"),
                32 * 1024 * 1024,
                1024 * 1024,
            ),
            "retentionSeconds": _bounded_int(
                current.get("retentionSeconds"),
                24 * 3600,
                60,
            ),
            "stateDir": (
                current["stateDir"].strip()
                if isinstance(current.get("stateDir"), str)
                and current["stateDir"].strip()
                else state_dir
            ),
        }
    )
    if public_scheme == "http" and auto_created:
        desired.pop("tlsCert", None)
        desired.pop("tlsKey", None)
    return desired


def _serialize_config(config: dict[str, Any]) -> bytes:
    return (
        json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")


def _missing_file(exc: BaseException) -> bool:
    return isinstance(exc, FileNotFoundError) or (
        getattr(exc, "errno", None) == errno.ENOENT
    )


class DirectAgentProvisioner:
    """Check and idempotently install the browser direct-transfer agent."""

    def __init__(
        self,
        *,
        runner: RemoteCommandRunner | None = None,
        source_path: Path | None = None,
    ) -> None:
        self._runner = runner or SSHRemoteCommandRunner()
        self._source_path = source_path

    def _source_bytes(self) -> bytes:
        path = self._source_path or agent_source_path()
        try:
            return path.read_bytes()
        except OSError as exc:
            raise DirectAgentConfigError(
                f"无法读取直传端程序：{exc}"
            ) from None

    def _run(
        self,
        session: AuthSession,
        server_id: str,
        command: str,
        *,
        timeout: float = REMOTE_TIMEOUT_SECONDS,
    ) -> RemoteCommandResult:
        try:
            return self._runner.run(
                session,
                server_id,
                command,
                timeout=timeout,
            )
        except Exception as exc:
            return RemoteCommandResult(None, stderr=str(exc))

    @staticmethod
    def _require_success(
        result: RemoteCommandResult,
        message: str,
    ) -> str:
        if result.exit_code != 0:
            detail = (result.stderr or result.stdout).strip()
            raise DirectAgentConfigError(
                message + (f"：{detail[-400:]}" if detail else "")
            )
        return result.stdout.strip()

    def _required_run(
        self,
        session: AuthSession,
        server_id: str,
        command: str,
        message: str,
        *,
        timeout: float = REMOTE_TIMEOUT_SECONDS,
    ) -> str:
        result = self._run(
            session,
            server_id,
            command,
            timeout=timeout,
        )
        return self._require_success(result, message)

    @staticmethod
    def _read_optional(sftp: Any, path: str) -> bytes | None:
        try:
            with sftp.open(path, "rb") as handle:
                return bytes(handle.read())
        except OSError as exc:
            if _missing_file(exc):
                return None
            raise DirectAgentConfigError(
                f"无法读取远端文件 {path}：{exc}"
            ) from None

    @staticmethod
    def _write_atomic(
        sftp: Any,
        path: str,
        content: bytes,
        mode: int,
    ) -> None:
        temporary = f"{path}.opsdeck-{token_hex(5)}"
        try:
            with sftp.open(temporary, "wb") as handle:
                handle.write(content)
                try:
                    handle.flush()
                except Exception:
                    pass
            sftp.chmod(temporary, mode)
            try:
                if hasattr(sftp, "posix_rename"):
                    sftp.posix_rename(temporary, path)
                else:
                    sftp.rename(temporary, path)
            except OSError:
                try:
                    sftp.rename(temporary, path)
                except OSError:
                    try:
                        sftp.remove(path)
                    except OSError as exc:
                        if not _missing_file(exc):
                            raise
                    sftp.rename(temporary, path)
        finally:
            try:
                sftp.remove(temporary)
            except OSError:
                pass

    def _prepare_directories(
        self,
        session: AuthSession,
        server_id: str,
        *,
        binary_dir: str,
        config_dir: str,
        state_dir: str,
        unit_dir: str,
    ) -> None:
        paths = " ".join(
            shlex.quote(path)
            for path in (binary_dir, config_dir, state_dir, unit_dir)
        )
        command = (
            "set -eu; "
            f"mkdir -p {paths}; "
            f"chmod 755 {shlex.quote(binary_dir)}; "
            f"chmod 700 {shlex.quote(config_dir)}; "
            f"chmod 700 {shlex.quote(state_dir)}"
        )
        self._required_run(
            session,
            server_id,
            command,
            "无法创建直传端用户目录",
        )

    def _control_status(
        self,
        session: AuthSession,
        server_id: str,
        binary_path: str,
    ) -> dict[str, Any]:
        payload = json.dumps(
            {"version": 1, "action": "status"},
            separators=(",", ":"),
        )
        command = (
            f"printf '%s' {shlex.quote(payload)} | "
            f"python3 {shlex.quote(binary_path)} control"
        )
        output = self._required_run(
            session,
            server_id,
            command,
            "目标服务器直传端状态检查失败",
        )
        try:
            result = json.loads(output)
        except (TypeError, ValueError):
            raise DirectAgentConfigError(
                "目标服务器直传端返回了无效状态"
            ) from None
        if not isinstance(result, dict) or result.get("ok") is not True:
            message = (
                result.get("message")
                if isinstance(result, dict)
                else None
            )
            raise DirectAgentConfigError(
                str(message or "目标服务器直传端状态无效")
            )
        return result

    @staticmethod
    def _validate_status(
        status: dict[str, Any],
        *,
        public_url: str,
    ) -> None:
        if status.get("protocol") != 1:
            raise DirectAgentConfigError(
                "目标服务器直传端协议版本不匹配"
            )
        if (
            status.get("batchUploadsSupported") is not True
            or status.get("downloadsSupported") is not True
            or status.get("resumableDownloadsSupported") is not True
            or status.get("downloadProgressSupported") is not True
            or status.get("downloadCancellationSupported") is not True
        ):
            raise DirectAgentConfigError(
                "目标服务器直传端版本过旧，"
                "缺少合批上传、可续传下载或进度控制能力"
            )
        staging_directory = status.get("downloadStagingDirectory")
        if (
            not isinstance(staging_directory, str)
            or not staging_directory.startswith("/")
        ):
            raise DirectAgentConfigError(
                "目标服务器直传端未提供有效的下载暂存目录"
            )
        configured = _canonical_public_url(status.get("publicUrl"))
        if configured != public_url:
            raise DirectAgentConfigError(
                "目标服务器直传端启动后的地址与配置不一致"
            )
        if (
            public_url.startswith("http://")
            and status.get("insecureHttp") is not True
        ):
            raise DirectAgentConfigError(
                "目标服务器直传端没有启用显式 HTTP 模式"
            )

    def _listener_target(self, listen_host: str, listen_port: int) -> str:
        if listen_host in {"0.0.0.0", ""}:
            return "127.0.0.1"
        if listen_host == "::":
            return "::1"
        return listen_host

    def _is_listening(
        self,
        session: AuthSession,
        server_id: str,
        *,
        listen_host: str,
        listen_port: int,
    ) -> bool:
        target = self._listener_target(listen_host, listen_port)
        probe = (
            "import socket,sys; "
            "s=socket.create_connection((sys.argv[1],int(sys.argv[2])),1); "
            "s.close()"
        )
        command = (
            f"python3 -c {shlex.quote(probe)} "
            f"{shlex.quote(target)} {listen_port}"
        )
        result = self._run(session, server_id, command, timeout=8)
        return result.exit_code == 0

    def _service_action(
        self,
        session: AuthSession,
        server_id: str,
        *,
        binary_path: str,
        state_dir: str,
    ) -> str:
        pid_path = posixpath.join(state_dir, "agent.pid")
        command = f"""
set -eu
uid="$(id -u)"
runtime="${{XDG_RUNTIME_DIR:-/run/user/$uid}}"
bus="${{DBUS_SESSION_BUS_ADDRESS:-unix:path=$runtime/bus}}"
export XDG_RUNTIME_DIR="$runtime"
export DBUS_SESSION_BUS_ADDRESS="$bus"
pid_file={shlex.quote(pid_path)}
if [ -s "$pid_file" ]; then
  pid="$(cat "$pid_file" 2>/dev/null || true)"
  case "$pid" in
    *[!0-9]*|"") ;;
    *)
      if [ -r "/proc/$pid/cmdline" ] &&
         tr '\\0' ' ' < "/proc/$pid/cmdline" | grep -q 'opsdeck-upload-agent serve'; then
        kill "$pid" 2>/dev/null || true
        i=0
        while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 30 ]; do
          sleep 0.1
          i=$((i + 1))
        done
      fi
      ;;
  esac
  rm -f "$pid_file"
fi
if command -v systemctl >/dev/null 2>&1 &&
   systemctl --user daemon-reload >/dev/null 2>&1; then
  systemctl --user enable opsdeck-upload-agent.service >/dev/null 2>&1
  systemctl --user restart opsdeck-upload-agent.service
  if command -v loginctl >/dev/null 2>&1; then
    linger="$(loginctl show-user "$USER" --property=Linger --value 2>/dev/null || true)"
    if [ "$linger" != "yes" ] && command -v sudo >/dev/null 2>&1; then
      sudo -n loginctl enable-linger "$USER" >/dev/null 2>&1 || true
    fi
  fi
  echo systemd
  exit 0
fi
if command -v setsid >/dev/null 2>&1; then
  nohup setsid python3 {shlex.quote(binary_path)} serve </dev/null >/dev/null 2>&1 &
else
  nohup python3 {shlex.quote(binary_path)} serve </dev/null >/dev/null 2>&1 &
fi
pid=$!
printf '%s\\n' "$pid" > "$pid_file"
echo "standalone:$pid"
"""
        output = self._required_run(
            session,
            server_id,
            command,
            "目标服务器直传端启动失败",
            timeout=SERVICE_TIMEOUT_SECONDS,
        )
        return output.splitlines()[-1].strip() if output else "unknown"

    def _wait_for_listener(
        self,
        session: AuthSession,
        server_id: str,
        *,
        listen_host: str,
        listen_port: int,
    ) -> None:
        target = self._listener_target(listen_host, listen_port)
        probe = (
            "import socket,sys,time\n"
            "for _ in range(60):\n"
            " try:\n"
            "  s=socket.create_connection((sys.argv[1],int(sys.argv[2])),0.25)\n"
            "  s.close(); raise SystemExit(0)\n"
            " except OSError:\n"
            "  time.sleep(0.15)\n"
            "raise SystemExit(1)\n"
        )
        command = (
            f"python3 -c {shlex.quote(probe)} "
            f"{shlex.quote(target)} {listen_port}"
        )
        result = self._run(
            session,
            server_id,
            command,
            timeout=15,
        )
        if result.exit_code != 0:
            detail = (result.stderr or result.stdout).strip()
            raise DirectAgentConfigError(
                f"直传端启动后未监听端口 {listen_port}"
                + (f"：{detail[-300:]}" if detail else "")
            )

    def ensure_server(
        self,
        session: AuthSession,
        server_id: str,
        *,
        page_origin: str | None = None,
    ) -> DirectAgentResult:
        source = self._source_bytes()
        record = session.get_record(server_id)
        connection = session.get_connection(server_id)
        origin = normalize_origin(
            page_origin or session.page_origin
        )
        if origin is None:
            raise DirectAgentConfigError(
                "无法识别当前 OpsDeck 页面来源"
            )
        try:
            sftp = connection.open_sftp()
        except Exception as exc:
            raise DirectAgentConfigError(
                f"无法通过 SSH 检查目标服务器配置：{exc}"
            ) from None

        try:
            try:
                home = sftp.normalize(".").rstrip("/")
            except Exception:
                home = ""
            if not home.startswith("/"):
                home = self._required_run(
                    session,
                    server_id,
                    'printf "%s" "$HOME"',
                    "无法确定目标服务器用户目录",
                ).rstrip("/")
            if not home.startswith("/"):
                raise DirectAgentConfigError(
                    "目标服务器用户目录无效"
                )

            binary_path = posixpath.join(home, AGENT_RELATIVE_PATH)
            config_path = posixpath.join(home, CONFIG_RELATIVE_PATH)
            state_dir = posixpath.join(home, STATE_RELATIVE_PATH)
            unit_path = posixpath.join(home, UNIT_RELATIVE_PATH)

            remote_binary = self._read_optional(sftp, binary_path)
            remote_config = self._read_optional(sftp, config_path)
            remote_unit = self._read_optional(sftp, unit_path)
            existing: dict[str, Any] = {}
            if remote_config is not None:
                try:
                    parsed = json.loads(
                        remote_config.decode("utf-8")
                    )
                    if isinstance(parsed, dict):
                        existing = parsed
                except (UnicodeDecodeError, ValueError):
                    existing = {}

            desired = build_desired_agent_config(
                existing,
                server_host=record.server.host,
                page_origin=origin,
                main_host=session.server.host,
                home=home,
            )
            config_bytes = _serialize_config(desired)
            unit_bytes = UNIT_CONTENT.encode("utf-8")
            binary_changed = remote_binary != source
            config_changed = remote_config != config_bytes
            unit_changed = remote_unit != unit_bytes
            public_url = str(desired["publicUrl"])
            listen_host = str(desired["listenHost"])
            listen_port = int(desired["listenPort"])

            status_was_valid = False
            invalid_status = False
            if (
                remote_binary is not None
                and not binary_changed
                and not config_changed
            ):
                try:
                    current_status = self._control_status(
                        session,
                        server_id,
                        binary_path,
                    )
                    self._validate_status(
                        current_status,
                        public_url=public_url,
                    )
                    status_was_valid = True
                except DirectAgentConfigError:
                    invalid_status = True

            if invalid_status:
                config_changed = True

            changed = (
                binary_changed or config_changed or unit_changed
            )
            if changed:
                self._prepare_directories(
                    session,
                    server_id,
                    binary_dir=posixpath.dirname(binary_path),
                    config_dir=posixpath.dirname(config_path),
                    state_dir=state_dir,
                    unit_dir=posixpath.dirname(unit_path),
                )
                if binary_changed:
                    self._write_atomic(
                        sftp,
                        binary_path,
                        source,
                        0o755,
                    )
                if config_changed:
                    self._write_atomic(
                        sftp,
                        config_path,
                        config_bytes,
                        0o600,
                    )
                if unit_changed:
                    self._write_atomic(
                        sftp,
                        unit_path,
                        unit_bytes,
                        0o644,
                    )
        finally:
            try:
                sftp.close()
            except Exception:
                pass

        service_mode: str | None = None
        needs_start = changed
        if not needs_start:
            needs_start = not self._is_listening(
                session,
                server_id,
                listen_host=listen_host,
                listen_port=listen_port,
            )
        if needs_start:
            service_mode = self._service_action(
                session,
                server_id,
                binary_path=binary_path,
                state_dir=state_dir,
            )
            self._wait_for_listener(
                session,
                server_id,
                listen_host=listen_host,
                listen_port=listen_port,
            )

        if not status_was_valid or needs_start:
            final_status = self._control_status(
                session,
                server_id,
                binary_path,
            )
            self._validate_status(
                final_status,
                public_url=public_url,
            )
        return DirectAgentResult(
            server_id=server_id,
            public_url=public_url,
            changed=changed,
            restarted=needs_start,
            service_mode=service_mode,
        )


direct_agent_provisioner = DirectAgentProvisioner()
