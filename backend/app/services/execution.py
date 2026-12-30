import shlex
from dataclasses import dataclass, field
from datetime import datetime, timezone
from secrets import token_hex
from threading import RLock

from app.core.errors import ApiError, ErrorCode
from app.schemas import (
    ExecBatchReq,
    ExecBatchTask,
    ExecScript,
    ExecScriptResult,
    ExecServerResult,
)
from app.services.sessions import AuthSession
from app.services.terminals import (
    TerminalMarker,
    terminal_session_store,
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


FINAL_SERVER_STATUSES = {"success", "failed", "timeout", "cancelled"}


@dataclass
class ScriptRun:
    index: int
    name: str
    status: str = "pending"
    exit_code: int | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


@dataclass
class ServerRun:
    server_id: str
    terminal_id: str
    scripts: list[ScriptRun]
    status: str = "pending"
    exit_code: int | None = None
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


@dataclass
class BatchRun:
    batch_id: str
    session_id: str
    nonce: str
    status: str
    results: list[ServerRun]
    started_at: datetime = field(default_factory=utcnow)
    finished_at: datetime | None = None


class ExecutionService:
    def __init__(self) -> None:
        self._tasks: dict[str, BatchRun] = {}
        self._lock = RLock()

    @staticmethod
    def _normalize_line_endings(content: str) -> str:
        return content.replace("\r\n", "\n").replace("\r", "\n")

    @staticmethod
    def _normalize_scripts(req: ExecBatchReq) -> list[ExecScript]:
        if req.mode == "cmd":
            command = (req.cmd or "").strip()
            if not command:
                raise ApiError(ErrorCode.PATH_INVALID, "命令不能为空")
            return [
                ExecScript(
                    name="command.sh",
                    content=(
                        ExecutionService._normalize_line_endings(command).rstrip(
                            "\n"
                        )
                        + "\n"
                    ),
                )
            ]

        if not req.scripts:
            raise ApiError(ErrorCode.PATH_INVALID, "请至少选择一个 Bash 文件")
        normalized: list[ExecScript] = []
        for script in req.scripts:
            lowered = script.name.lower()
            if not lowered.endswith((".sh", ".bash")):
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    f"{script.name} 不是 Bash 文件",
                )
            if "\x00" in script.content:
                raise ApiError(
                    ErrorCode.PATH_INVALID,
                    f"{script.name} 包含非法字符",
                )
            normalized.append(
                script.model_copy(
                    update={
                        "content": ExecutionService._normalize_line_endings(
                            script.content
                        )
                    }
                )
            )
        return normalized

    def create(
        self,
        session: AuthSession,
        req: ExecBatchReq,
    ) -> str:
        scripts = self._normalize_scripts(req)
        server_ids = [target.server_id for target in req.targets]
        if len(set(server_ids)) != len(server_ids):
            raise ApiError(ErrorCode.PATH_INVALID, "服务器不能重复选择")

        for target in req.targets:
            session.get_connection(target.server_id)
            terminal = terminal_session_store.get(target.terminal_id)
            if (
                terminal.auth_session_id != session.session_id
                or terminal.server_id != target.server_id
            ):
                raise ApiError(
                    ErrorCode.SERVER_NOT_CONNECTED,
                    "目标终端与服务器不匹配",
                )

        batch_id = f"batch-{token_hex(10)}"
        task = BatchRun(
            batch_id=batch_id,
            session_id=session.session_id,
            nonce=token_hex(16),
            status="running",
            results=[
                ServerRun(
                    server_id=target.server_id,
                    terminal_id=target.terminal_id,
                    scripts=[
                        ScriptRun(index=index, name=script.name)
                        for index, script in enumerate(scripts, start=1)
                    ],
                )
                for target in req.targets
            ],
        )
        with self._lock:
            self._tasks[batch_id] = task
            while len(self._tasks) > 100:
                oldest_id = next(iter(self._tasks))
                if oldest_id == batch_id:
                    break
                self._tasks.pop(oldest_id, None)

        for server_run, target in zip(task.results, req.targets):
            try:
                connection = session.get_connection(target.server_id)
                self._start_server(
                    task,
                    server_run,
                    connection,
                    scripts,
                    req.timeout_sec,
                )
            except Exception as exc:
                self._fail_server(
                    task,
                    server_run,
                    str(exc) or "启动脚本失败",
                )

        self._finish_if_complete(task)
        return batch_id

    def _start_server(
        self,
        task: BatchRun,
        server_run: ServerRun,
        connection: object,
        scripts: list[ExecScript],
        timeout_sec: int,
    ) -> None:
        terminal = terminal_session_store.get(server_run.terminal_id)
        base_path = (
            f"/tmp/opsdeck-exec-{task.batch_id}-{server_run.scripts[0].index}"
        )
        sftp = connection.open_sftp()  # type: ignore[attr-defined]
        try:
            try:
                sftp.mkdir(base_path)
            except OSError:
                pass

            paths: list[str] = []
            for index, script in enumerate(scripts, start=1):
                remote_path = f"{base_path}/{index:02d}.sh"
                with sftp.file(remote_path, "wb") as handle:
                    handle.write(script.content.encode("utf-8"))
                paths.append(remote_path)

            runner_path = f"{base_path}/runner.sh"
            runner = self._build_runner(
                task=task,
                scripts=scripts,
                paths=paths,
                base_path=base_path,
                timeout_sec=timeout_sec,
            )
            with sftp.file(runner_path, "wb") as handle:
                handle.write(runner.encode("utf-8"))
        finally:
            sftp.close()

        server_run.status = "running"
        server_run.started_at = utcnow()
        terminal.send(f"bash {shlex.quote(runner_path)}\n")

    @staticmethod
    def _build_runner(
        task: BatchRun,
        scripts: list[ExecScript],
        paths: list[str],
        base_path: str,
        timeout_sec: int,
    ) -> str:
        lines = [
            "#!/usr/bin/env bash",
            f"cleanup() {{ rm -rf -- {shlex.quote(base_path)}; }}",
            "trap cleanup EXIT",
            "final_rc=0",
            (
                f"marker() {{ printf '\\036OPSDK:{task.nonce}|{task.batch_id}|"
                f"%s|%s|%s\\037\\n' \"$1\" \"$2\" \"$3\"; }}"
            ),
            "script_indices=("
            + " ".join(str(index) for index in range(1, len(scripts) + 1))
            + ")",
            "script_paths=(",
        ]
        lines.extend(f"  {shlex.quote(path)}" for path in paths)
        lines.extend(
            [
                ")",
                'for slot in "${!script_indices[@]}"; do',
                '  index="${script_indices[$slot]}"',
                '  remote_path="${script_paths[$slot]}"',
                '  marker script_start "$index" 0',
                (
                    "  timeout --signal=TERM --kill-after=3s "
                    f"{timeout_sec}s bash \"$remote_path\""
                ),
                "  rc=$?",
                '  marker script_result "$index" "$rc"',
                '  if [ "$rc" -ne 0 ]; then',
                '    final_rc="$rc"',
                "    break",
                "  fi",
                "done",
            ]
        )
        lines.extend(
            [
                "marker server_done 0 \"$final_rc\"",
                "exit \"$final_rc\"",
                "",
            ]
        )
        return "\n".join(lines)

    def handle_marker(
        self,
        terminal_id: str,
        marker: TerminalMarker,
    ) -> None:
        with self._lock:
            task = self._tasks.get(marker.batch_id)
            if task is None or marker.nonce != task.nonce:
                return
            server_run = next(
                (
                    item
                    for item in task.results
                    if item.terminal_id == terminal_id
                ),
                None,
            )
            if server_run is None:
                return

            script_run = next(
                (
                    item
                    for item in server_run.scripts
                    if item.index == marker.index
                ),
                None,
            )
            if marker.event == "script_start" and script_run is not None:
                script_run.status = "running"
                script_run.started_at = utcnow()
            elif marker.event == "script_result" and script_run is not None:
                script_run.exit_code = marker.exit_code
                script_run.finished_at = utcnow()
                if marker.exit_code == 0:
                    script_run.status = "success"
                elif marker.exit_code in (124, 137):
                    script_run.status = "timeout"
                else:
                    script_run.status = "failed"
            elif marker.event == "server_done":
                self._complete_server(server_run, marker.exit_code)
                self._finish_if_complete(task)

    @staticmethod
    def _complete_server(server_run: ServerRun, exit_code: int) -> None:
        server_run.exit_code = exit_code
        server_run.finished_at = utcnow()
        if exit_code == 0:
            server_run.status = "success"
        elif any(script.status == "timeout" for script in server_run.scripts):
            server_run.status = "timeout"
        else:
            server_run.status = "failed"
        for script in server_run.scripts:
            if script.status == "pending":
                script.status = "cancelled"
                script.finished_at = server_run.finished_at

    @staticmethod
    def _fail_server(
        task: BatchRun,
        server_run: ServerRun,
        message: str,
    ) -> None:
        server_run.status = "failed"
        server_run.error = message
        server_run.finished_at = utcnow()
        for script in server_run.scripts:
            if script.status in ("pending", "running"):
                script.status = "cancelled"
                script.finished_at = server_run.finished_at

    def _finish_if_complete(self, task: BatchRun) -> None:
        with self._lock:
            if task.status == "cancelled":
                return
            if all(
                result.status in FINAL_SERVER_STATUSES
                for result in task.results
            ):
                task.status = "finished"
                task.finished_at = utcnow()

    def get(self, session_id: str, batch_id: str) -> ExecBatchTask:
        with self._lock:
            task = self._tasks.get(batch_id)
            if task is None or task.session_id != session_id:
                raise ApiError(ErrorCode.PATH_NOT_FOUND, "执行任务不存在")
            return self._to_schema(task)

    def cancel(self, session_id: str, batch_id: str) -> ExecBatchTask:
        with self._lock:
            task = self._tasks.get(batch_id)
            if task is None or task.session_id != session_id:
                raise ApiError(ErrorCode.PATH_NOT_FOUND, "执行任务不存在")
            if task.status in ("finished", "cancelled"):
                return self._to_schema(task)
            task.status = "cancelled"
            task.finished_at = utcnow()
            terminal_ids: list[str] = []
            for result in task.results:
                if result.status not in FINAL_SERVER_STATUSES:
                    result.status = "cancelled"
                    result.finished_at = task.finished_at
                    terminal_ids.append(result.terminal_id)
                for script in result.scripts:
                    if script.status in ("pending", "running"):
                        script.status = "cancelled"
                        script.finished_at = task.finished_at
        for terminal_id in terminal_ids:
            try:
                terminal_session_store.get(terminal_id).send("\x03")
            except ApiError:
                continue
        return self._to_schema(task)

    @staticmethod
    def _to_schema(task: BatchRun) -> ExecBatchTask:
        return ExecBatchTask(
            batch_id=task.batch_id,
            status=task.status,
            started_at=task.started_at,
            finished_at=task.finished_at,
            results=[
                ExecServerResult(
                    server_id=result.server_id,
                    terminal_id=result.terminal_id,
                    status=result.status,
                    exit_code=result.exit_code,
                    error=result.error,
                    started_at=result.started_at,
                    finished_at=result.finished_at,
                    scripts=[
                        ExecScriptResult(
                            index=script.index,
                            name=script.name,
                            status=script.status,
                            exit_code=script.exit_code,
                            started_at=script.started_at,
                            finished_at=script.finished_at,
                        )
                        for script in result.scripts
                    ],
                )
                for result in task.results
            ],
        )


execution_service = ExecutionService()
