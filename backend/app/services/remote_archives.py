from __future__ import annotations

import base64
import json
import re
import shlex
import time
from dataclasses import dataclass
from secrets import token_hex
from typing import Callable

import paramiko

from app.core.errors import ApiError, ErrorCode
from app.services.sessions import AuthSession


EVENT_PREFIX = "__OPSDECK_ARCHIVE__ "
REMOTE_PID_PREFIX = "__OPSDECK_ARCHIVE_PID__"
REMOTE_CHUNK_BYTES = 1024 * 1024
_BOOTSTRAP = (
    "import base64,sys;"
    "exec(compile(base64.b64decode(sys.argv[1]),"
    "'<opsdeck-archive-runner>','exec'))"
)

_REMOTE_RUNNER = r'''
import base64
import json
import os
import posixpath
import stat
import sys
import time
import zipfile

EVENT_PREFIX = "__OPSDECK_ARCHIVE__ "
CHUNK_SIZE = 1024 * 1024


class UserError(Exception):
    def __init__(self, message, code="PATH_INVALID"):
        super().__init__(message)
        self.message = message
        self.code = code


class ScanCancelled(Exception):
    pass


def emit(payload):
    print(
        EVENT_PREFIX + json.dumps(
            payload,
            ensure_ascii=True,
            separators=(",", ":"),
        ),
        flush=True,
    )


def main():
    config = json.loads(
        base64.b64decode(sys.argv[2]).decode("utf-8")
    )
    cancel_path = config["cancelPath"]
    last_progress = [0.0]
    last_done = [0]

    def is_cancelled():
        return os.path.exists(cancel_path)

    def report(stage, done, total, force=False):
        now = time.monotonic()
        if (
            force
            or (done > 0 and last_done[0] == 0)
            or now - last_progress[0] >= 0.1
            or (total > 0 and done >= total)
        ):
            last_progress[0] = now
            last_done[0] = int(done)
            emit({
                "type": "progress",
                "stage": stage,
                "done": int(done),
                "total": int(total),
            })

    def validate_component(name):
        if (
            not name
            or name in (".", "..")
            or "/" in name
            or "\\" in name
            or "\x00" in name
        ):
            raise UserError("路径非法")

    def zip_time(mtime):
        value = time.localtime(mtime if mtime else time.time())[:6]
        if value[0] < 1980:
            return (1980, 1, 1, 0, 0, 0)
        return value

    def zip_info(path, archive_name, info, directory=False):
        attributes = info.st_mode & 0xFFFF
        if directory:
            attributes |= 0x10
            result = zipfile.ZipInfo(
                archive_name.rstrip("/") + "/",
                zip_time(info.st_mtime),
            )
            result.external_attr = attributes
            result.compress_type = zipfile.ZIP_STORED
            return result
        result = zipfile.ZipInfo(
            archive_name,
            zip_time(info.st_mtime),
        )
        result.external_attr = attributes
        result.file_size = info.st_size
        result.compress_type = zipfile.ZIP_DEFLATED
        return result

    def finish_success(path):
        emit({"type": "result", "status": "success", "path": path})
        return 0

    def finish_cancelled(path):
        emit({
            "type": "result",
            "status": "cancelled",
            "path": path,
            "message": "任务已停止，已保留半成品",
        })
        return 130

    def compress(config):
        base = config["path"]
        target = posixpath.join(base, config["archiveName"])
        names = list(dict.fromkeys(config["names"]))
        if not names:
            raise UserError("请选择要压缩的项目")
        if os.path.lexists(target):
            raise UserError("压缩包名称已存在")

        entries = []

        def scan(path, archive_name):
            if is_cancelled():
                raise ScanCancelled()
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                raise UserError("暂不支持压缩符号链接")
            if stat.S_ISDIR(info.st_mode):
                entries.append((path, archive_name, True, 0, info))
                for name in sorted(os.listdir(path)):
                    scan(
                        posixpath.join(path, name),
                        archive_name.rstrip("/") + "/" + name,
                    )
                return
            if not stat.S_ISREG(info.st_mode):
                raise UserError("只能压缩普通文件或目录")
            entries.append((path, archive_name, False, info.st_size, info))

        scan_cancelled = False
        try:
            for name in names:
                validate_component(name)
                scan(posixpath.join(base, name), name)
        except ScanCancelled:
            scan_cancelled = True

        total = sum(size for _, _, directory, size, _ in entries if not directory)
        stop = scan_cancelled
        done = 0
        created = False
        try:
            with open(target, "xb") as archive_file:
                created = True
                with zipfile.ZipFile(
                    archive_file,
                    "w",
                    compression=zipfile.ZIP_DEFLATED,
                    allowZip64=True,
                ) as archive:
                    if not stop:
                        report("compressing", done, total, True)
                    for path, archive_name, directory, size, info in entries:
                        if stop or is_cancelled():
                            stop = True
                            break
                        member = zip_info(
                            path,
                            archive_name,
                            info,
                            directory=directory,
                        )
                        if directory:
                            archive.writestr(member, b"")
                            continue
                        with open(path, "rb") as source_file:
                            with archive.open(member, "w") as output_file:
                                while True:
                                    if is_cancelled():
                                        stop = True
                                        break
                                    chunk = source_file.read(CHUNK_SIZE)
                                    if not chunk:
                                        break
                                    output_file.write(chunk)
                                    done += len(chunk)
                                    report("compressing", done, total)
                                if stop:
                                    break
                        if stop:
                            break
        except OSError as exc:
            if created:
                try:
                    os.unlink(target)
                except OSError:
                    pass
            raise UserError(
                "压缩失败：%s" % exc,
                "INTERNAL_ERROR",
            )
        if stop or is_cancelled():
            return finish_cancelled(target)
        report("compressing", done, total, True)
        return finish_success(target)

    def extract(config):
        archive_path = posixpath.join(config["path"], config["name"])
        destination = config["destination"]
        output_name = (
            config.get("outputName") or config["name"][:-4]
        ).strip()
        validate_component(output_name)
        output_path = posixpath.join(destination, output_name)
        if not config["name"].lower().endswith(".zip"):
            raise UserError("目前仅支持解压 ZIP 压缩包")
        if os.path.exists(destination) and not os.path.isdir(destination):
            raise UserError("解压目标不是目录")
        try:
            archive = zipfile.ZipFile(archive_path)
        except zipfile.BadZipFile:
            raise UserError("压缩包损坏或不是有效的 ZIP 文件")
        with archive:
            members = archive.infolist()
            normalized = []
            for member in members:
                name = member.filename
                if (
                    not name
                    or "\x00" in name
                    or "\\" in name
                    or name.startswith("/")
                    or ".." in name.rstrip("/").split("/")
                ):
                    raise UserError("压缩包包含不安全的路径")
                file_type = stat.S_IFMT(member.external_attr >> 16)
                if file_type and file_type not in (
                    stat.S_IFREG,
                    stat.S_IFDIR,
                ):
                    raise UserError(
                        "压缩包包含不支持的符号链接或特殊文件"
                    )
                parts = tuple(
                    part for part in name.rstrip("/").split("/") if part
                )
                if not parts:
                    raise UserError("压缩包包含不安全的路径")
                normalized.append((member, parts))

            roots = set(parts[0] for _, parts in normalized)
            single_root = len(roots) == 1 and all(
                len(parts) > 1 or member.is_dir()
                for member, parts in normalized
            )
            targets = []
            for member, parts in normalized:
                relative = parts[1:] if single_root else parts
                targets.append(
                    (member, (output_name,) + tuple(relative))
                )

            for member, relative in targets:
                target = posixpath.join(destination, *relative)
                if member.is_dir():
                    if os.path.exists(target) and not os.path.isdir(target):
                        raise UserError(
                            "解压目标已存在同名文件：%s" % member.filename
                        )
                elif os.path.lexists(target):
                    raise UserError(
                        "解压目标已存在同名文件：%s" % member.filename
                    )

            os.makedirs(destination, exist_ok=True)
            os.makedirs(output_path, exist_ok=True)
            total = sum(
                member.file_size
                for member, _ in targets
                if not member.is_dir()
            )
            done = 0
            stop = False
            report("extracting", done, total, True)
            for member, relative in targets:
                if is_cancelled():
                    stop = True
                    break
                target = posixpath.join(destination, *relative)
                if member.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(posixpath.dirname(target), exist_ok=True)
                try:
                    with archive.open(member) as source_file:
                        with open(target, "xb") as output_file:
                            while True:
                                if is_cancelled():
                                    stop = True
                                    break
                                chunk = source_file.read(CHUNK_SIZE)
                                if not chunk:
                                    break
                                output_file.write(chunk)
                                done += len(chunk)
                                report("extracting", done, total)
                            if stop:
                                break
                except zipfile.BadZipFile:
                    raise UserError("压缩包损坏或不是有效的 ZIP 文件")
                if stop:
                    break
        if stop or is_cancelled():
            return finish_cancelled(output_path)
        report("extracting", done, total, True)
        return finish_success(output_path)

    try:
        if config["operation"] == "compress":
            return compress(config)
        return extract(config)
    except UserError as exc:
        emit({
            "type": "error",
            "code": exc.code,
            "message": exc.message,
        })
        return 2
    except Exception as exc:
        emit({
            "type": "error",
            "code": "INTERNAL_ERROR",
            "message": "归档操作失败：%s" % exc,
        })
        return 3


if __name__ == "__main__":
    sys.exit(main())
'''


@dataclass(frozen=True)
class RemoteArchiveOutcome:
    status: str
    output_path: str | None = None
    message: str | None = None
    error_code: str | None = None
    exit_code: int | None = None
    runner_unavailable: bool = False


class _EventParser:
    def __init__(
        self,
        on_progress: Callable[[str, int, int], None],
    ) -> None:
        self._on_progress = on_progress
        self._buffer = ""
        self.result: RemoteArchiveOutcome | None = None
        self.other_output: list[str] = []

    def feed(self, text: str) -> None:
        self._buffer += text
        lines = re.split(r"[\r\n]", self._buffer)
        self._buffer = lines.pop()
        for line in lines:
            self._consume(line)

    def finish(self) -> None:
        if self._buffer:
            self._consume(self._buffer)
            self._buffer = ""

    def _consume(self, line: str) -> None:
        if REMOTE_PID_PREFIX in line:
            line = line.split(REMOTE_PID_PREFIX, 1)[1].strip()
        if not line.startswith(EVENT_PREFIX):
            if line.strip():
                self.other_output.append(line)
            return
        try:
            event = json.loads(line[len(EVENT_PREFIX):])
        except (TypeError, ValueError, json.JSONDecodeError):
            return
        event_type = event.get("type")
        if event_type == "progress":
            stage = str(event.get("stage") or "compressing")
            self._on_progress(
                stage,
                int(event.get("done") or 0),
                int(event.get("total") or 0),
            )
        elif event_type == "result":
            self.result = RemoteArchiveOutcome(
                status=str(event.get("status") or "failed"),
                output_path=(
                    str(event["path"]) if event.get("path") else None
                ),
                message=(
                    str(event["message"]) if event.get("message") else None
                ),
            )
        elif event_type == "error":
            self.result = RemoteArchiveOutcome(
                status="failed",
                message=str(event.get("message") or "归档操作失败"),
                error_code=str(event.get("code") or "INTERNAL_ERROR"),
            )


def build_remote_archive_command(config: dict) -> str:
    script = base64.b64encode(_REMOTE_RUNNER.encode("utf-8")).decode("ascii")
    payload = base64.b64encode(
        json.dumps(config, ensure_ascii=True).encode("utf-8"),
    ).decode("ascii")
    return shlex.join(
        ("python3", "-c", _BOOTSTRAP, script, payload)
    )


def run_remote_archive(
    session: AuthSession,
    server_id: str,
    config: dict,
    on_progress: Callable[[str, int, int], None],
    is_cancelled: Callable[[], bool],
) -> RemoteArchiveOutcome:
    cancel_path = f"/tmp/.opsdeck-archive-{token_hex(10)}.cancel"
    remote_config = dict(config)
    remote_config["cancelPath"] = cancel_path
    command = build_remote_archive_command(remote_config)
    wrapped = shlex.join(
        (
            "setsid",
            "sh",
            "-c",
            (
                f"printf '{REMOTE_PID_PREFIX} %s\\n' $$; "
                f"exec {command}"
            ),
        )
    )
    parser = _EventParser(on_progress)
    remote_pid: int | None = None
    cancel_sent = False
    cancel_deadline: float | None = None
    exit_code: int | None = None
    server_connection = session.get_connection(server_id)
    try:
        stdin, stdout, _ = server_connection.exec_command(
            f"{wrapped} 2>&1"
        )
        stdin.close()
        channel = stdout.channel
        while True:
            if channel.recv_ready():
                chunk = channel.recv(65536)
                text = chunk.decode("utf-8", errors="replace")
                if remote_pid is None:
                    match = re.search(
                        rf"{REMOTE_PID_PREFIX} ([0-9]+)",
                        text,
                    )
                    if match is not None:
                        remote_pid = int(match.group(1))
                parser.feed(text)
                continue
            if is_cancelled() and not cancel_sent:
                cancel_sent = True
                cancel_deadline = time.monotonic() + 8
                _create_cancel_marker(server_connection, cancel_path)
            if channel.exit_status_ready():
                while channel.recv_ready():
                    parser.feed(
                        channel.recv(65536).decode(
                            "utf-8",
                            errors="replace",
                        )
                    )
                parser.finish()
                exit_code = channel.recv_exit_status()
                break
            if channel.closed:
                parser.finish()
                break
            if (
                cancel_deadline is not None
                and time.monotonic() >= cancel_deadline
            ):
                if remote_pid is not None:
                    _terminate_remote_process(
                        server_connection,
                        remote_pid,
                    )
                parser.finish()
                return RemoteArchiveOutcome(
                    status="cancelled",
                    message="任务已停止，已保留半成品",
                )
            time.sleep(0.04)
    except ApiError:
        raise
    except (EOFError, OSError, paramiko.SSHException) as exc:
        raise ApiError(
            ErrorCode.SERVER_NOT_CONNECTED,
            f"服务器归档进程异常：{exc}",
        ) from None
    finally:
        _remove_cancel_marker(server_connection, cancel_path)

    if parser.result is not None:
        outcome = parser.result
        return RemoteArchiveOutcome(
            status=outcome.status,
            output_path=outcome.output_path,
            message=outcome.message,
            error_code=outcome.error_code,
            exit_code=exit_code,
        )
    output = "\n".join(parser.other_output)
    unavailable = exit_code in {126, 127} or "python3" in output
    return RemoteArchiveOutcome(
        status="failed",
        message=output or "服务器归档进程未返回结果",
        exit_code=exit_code,
        runner_unavailable=unavailable,
    )


def _create_cancel_marker(connection, path: str) -> None:
    try:
        _, stdout, _ = connection.exec_command(
            shlex.join(("touch", "--", path)),
        )
        stdout.channel.recv_exit_status()
        stdout.channel.close()
    except Exception:
        pass


def _remove_cancel_marker(connection, path: str) -> None:
    try:
        _, stdout, _ = connection.exec_command(
            shlex.join(("rm", "-f", "--", path)),
        )
        stdout.channel.recv_exit_status()
        stdout.channel.close()
    except Exception:
        pass


def _terminate_remote_process(connection, pid: int) -> None:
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
