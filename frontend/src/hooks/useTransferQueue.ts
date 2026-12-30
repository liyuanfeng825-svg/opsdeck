import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import {
  ApiClientError,
  type ChunkUploadHooks,
  cancelArchiveTask,
  cancelDirectDownload,
  cancelDirectUpload,
  cancelTransfer,
  createTransfer,
  downloadFiles,
  getArchiveTask,
  getDirectDownloadStatus,
  getTransfer,
  initDirectUpload,
  startCompressTask,
  startExtractTask,
  uploadDirectFiles,
  UploadPauseController,
} from "../api/client";
import type {
  ArchiveTask,
  DirectDownloadStatus,
  TransferOperation,
  TransferReq,
  TransferTask,
} from "../types/api";
import type {
  ActiveDownloadRun,
  ActiveTransferStatus,
  ActiveUploadRun,
  AddLogFn,
  FilePanel,
  Notice,
  PaneKey,
} from "../types/workspace";
import { errorText } from "../utils/format";
import {
  nextTransferSequence,
  persistTransferQueue,
  restoreTransferQueue,
} from "../utils/transferPersistence";

export function isTransferActive(task: ActiveTransferStatus): boolean {
  return (
    task.status === "uploading" ||
    task.status === "retrying" ||
    task.status === "pausing" ||
    task.status === "paused" ||
    task.status === "cancelling"
  );
}

export function isTransferTerminal(task: ActiveTransferStatus): boolean {
  return (
    task.status === "success" ||
    task.status === "failed" ||
    task.status === "cancelled"
  );
}

interface UseTransferQueueOptions {
  sessionId: string;
  panelsRef: RefObject<Record<PaneKey, FilePanel>>;
  loadPane: (key: PaneKey, source: string, path: string) => Promise<void>;
  serverName: (source: string) => string;
  addLog: AddLogFn;
  setNotice: (notice: Notice | null) => void;
}

async function pollUntilTerminal<T extends { status: string }>(
  fetchTask: () => Promise<T>,
  onUpdate: (task: T) => void,
): Promise<T> {
  while (true) {
    const task = await fetchTask();
    onUpdate(task);
    if (
      task.status === "success" ||
      task.status === "failed" ||
      task.status === "cancelled"
    ) {
      return task;
    }
    await new Promise((resolve) => window.setTimeout(resolve, 200));
  }
}

function transferActionLabel(task: TransferTask): string {
  if (task.operation === "move") {
    return "移动";
  }
  if (task.type === "upload") {
    return "上传";
  }
  if (task.type === "download") {
    return "下载";
  }
  return "复制";
}

function serverTransferUpdate(
  task: TransferTask,
  operation: TransferOperation,
  stopping: boolean,
): Partial<ActiveTransferStatus> {
  const actionLabel = operation === "move" ? "移动" : "复制";
  const terminal =
    task.status === "success" ||
    task.status === "failed" ||
    task.status === "cancelled";
  return {
    status:
      task.status === "cancelled"
        ? "cancelled"
        : stopping && !terminal
          ? "cancelling"
          : task.status === "failed"
            ? "failed"
            : task.status === "success"
              ? "success"
              : "uploading",
    doneBytes: task.doneBytes,
    totalBytes: task.totalBytes,
    route: task.route,
    routeReason: task.routeReason,
    stage: task.stage,
    message:
      task.status === "queued"
        ? "正在准备传输"
        : task.status === "transferring"
          ? stopping
            ? "正在停止传输…"
            : task.stage === "packing"
              ? "正在源服务器打包压缩…"
              : task.stage === "transferring"
                ? task.route === "direct"
                  ? "正在直连传输压缩包…"
                  : ""
                : task.stage === "unpacking"
                  ? "正在目标服务器解压…"
                  : ""
          : task.status === "cancelled"
            ? "传输已停止"
            : `${actionLabel}${task.status === "success" ? "完成" : "失败"}`,
  };
}

function archiveTaskUpdate(
  task: ArchiveTask,
): Partial<ActiveTransferStatus> {
  return {
    status:
      task.status === "queued" || task.status === "running"
        ? "uploading"
        : task.status,
    progress: task.progress,
    doneBytes: task.doneBytes,
    totalBytes: task.totalBytes,
    message: task.message,
  };
}

export function useTransferQueue({
  sessionId,
  panelsRef,
  loadPane,
  serverName,
  addLog,
  setNotice,
}: UseTransferQueueOptions) {
  const [initialTransfers] = useState<ActiveTransferStatus[]>(() =>
    restoreTransferQueue(window.sessionStorage, sessionId),
  );
  const [activeTransfers, setActiveTransfers] = useState<
    ActiveTransferStatus[]
  >(initialTransfers);
  const [transferClock, setTransferClock] = useState(() => Date.now());
  const transferSequence = useRef(nextTransferSequence(initialTransfers));
  const stoppingTransferIds = useRef(new Set<string>());
  const activeUploadRuns = useRef(new Map<string, ActiveUploadRun>());
  const activeDownloadRuns = useRef(new Map<string, ActiveDownloadRun>());
  const restoreStarted = useRef(false);

  const hasActiveTransfers = activeTransfers.some(isTransferActive);
  useEffect(() => {
    persistTransferQueue(
      window.sessionStorage,
      sessionId,
      activeTransfers,
    );
  }, [activeTransfers, sessionId]);

  useEffect(() => {
    if (!hasActiveTransfers) {
      return;
    }
    const timer = window.setInterval(() => {
      setTransferClock(Date.now());
    }, 1000);
    return () => window.clearInterval(timer);
  }, [hasActiveTransfers]);

  const updateTransferStatus = useCallback(
    (runId: string, next: Partial<ActiveTransferStatus>) => {
      setActiveTransfers((current) =>
        current.map((task) => {
          if (task.runId !== runId) {
            return task;
          }
          const updated: ActiveTransferStatus = { ...task, ...next };
          if (isTransferTerminal(updated) && !isTransferTerminal(task)) {
            updated.finishedAt = Date.now();
          }
          return updated;
        }),
      );
    },
    [],
  );

  const addTransferStatus = useCallback((status: ActiveTransferStatus) => {
    setActiveTransfers((current) => {
      const next = [...current, status];
      const finished = next.filter(isTransferTerminal);
      if (finished.length <= 20) {
        return next;
      }
      const removeIds = new Set(
        finished.slice(0, finished.length - 20).map((task) => task.runId),
      );
      return next.filter((task) => !removeIds.has(task.runId));
    });
  }, []);

  const clearHistory = useCallback(() => {
    setActiveTransfers((current) =>
      current.filter((task) => !isTransferTerminal(task)),
    );
  }, []);

  const finalizeDownloadRun = (
    run: ActiveDownloadRun,
    progress: DirectDownloadStatus,
  ) => {
    if (run.finalized) {
      return;
    }
    if (
      progress.status !== "success" &&
      progress.status !== "cancelled" &&
      progress.status !== "expired"
    ) {
      return;
    }
    run.finalized = true;
    activeDownloadRuns.current.delete(run.runId);
    const totalBytes = progress.totalBytes || progress.doneBytes;
    if (progress.status === "success") {
      updateTransferStatus(run.runId, {
        status: "success",
        doneBytes: totalBytes,
        totalBytes,
        message: "下载完成",
      });
      addLog(
        "下载",
        run.label,
        "success",
        `${run.remoteLocation} → 浏览器下载`,
      );
      setNotice({
        kind: "success",
        text: `下载完成：${progress.filename || run.filename}`,
      });
      return;
    }
    if (progress.status === "cancelled") {
      updateTransferStatus(run.runId, {
        status: "cancelled",
        doneBytes: progress.doneBytes,
        totalBytes: progress.totalBytes,
        message: "下载已停止",
      });
      addLog(
        "停止下载",
        run.label,
        "info",
        `${run.remoteLocation} → 浏览器下载；下载已停止`,
      );
      setNotice({
        kind: "info",
        text: `已停止下载：${progress.filename || run.filename}`,
      });
      return;
    }
    const message = "下载会话已过期，请重新下载";
    updateTransferStatus(run.runId, {
      status: "failed",
      doneBytes: progress.doneBytes,
      totalBytes: progress.totalBytes,
      message,
    });
    addLog(
      "下载",
      run.label,
      "failed",
      `${run.remoteLocation}；${message}`,
    );
    setNotice({ kind: "error", text: message });
  };

  const monitorDownload = async (run: ActiveDownloadRun) => {
    let failures = 0;
    try {
      while (!run.finalized) {
        let progress: DirectDownloadStatus;
        try {
          progress = await getDirectDownloadStatus(
            run.source,
            run.downloadId,
          );
          failures = 0;
        } catch (error) {
          if (
            error instanceof ApiClientError &&
            (error.code === 1001 || error.code === 1002)
          ) {
            throw error;
          }
          failures += 1;
          if (run.finalized) {
            return;
          }
          const reason = errorText(error, "无法读取下载状态");
          updateTransferStatus(run.runId, {
            message: run.stopping
              ? `正在停止下载；状态刷新失败：${reason}`
              : `状态刷新失败，浏览器下载仍在继续：${reason}`,
          });
          const delay = Math.min(
            3_000,
            500 * 2 ** Math.min(failures - 1, 3),
          );
          await new Promise((resolve) =>
            window.setTimeout(resolve, delay),
          );
          continue;
        }
        if (run.finalized) {
          return;
        }
        if (
          progress.status === "success" ||
          progress.status === "cancelled" ||
          progress.status === "expired"
        ) {
          finalizeDownloadRun(run, progress);
          return;
        }
        updateTransferStatus(run.runId, {
          status: run.stopping ? "cancelling" : "uploading",
          doneBytes: progress.doneBytes,
          totalBytes: progress.totalBytes,
          message: run.stopping
            ? "正在停止下载…"
            : progress.status === "ready"
              ? "等待浏览器开始下载"
              : "",
        });
        await new Promise((resolve) => window.setTimeout(resolve, 500));
      }
    } catch (error) {
      if (run.finalized) {
        return;
      }
      run.finalized = true;
      activeDownloadRuns.current.delete(run.runId);
      const message = errorText(error, "读取下载状态失败");
      updateTransferStatus(run.runId, {
        status: "failed",
        message,
      });
      addLog(
        "下载",
        run.label,
        "failed",
        `${run.remoteLocation}；${message}`,
      );
      setNotice({ kind: "error", text: message });
    }
  };

  const enqueueTransfer = async (
    req: TransferReq,
    names: string[],
    sourcePane: PaneKey,
    targetPane: PaneKey,
    targetSource: string,
    targetPath: string,
  ) => {
    const action = req.operation === "move" ? "移动" : "复制";
    const actionKey = req.operation === "move" ? "move" : "copy";
    const from = panelsRef.current[sourcePane];
    const destination = `${serverName(targetSource)}:${targetPath}`;
    const itemLabel =
      names.length === 1 ? names[0] : `${names[0]} 等 ${names.length} 项`;
    const label = `${itemLabel} · ${serverName(from.source)} → ${serverName(targetSource)}`;
    const runId = `transfer-${++transferSequence.current}`;
    addTransferStatus({
      runId,
      action: actionKey,
      label,
      doneBytes: 0,
      totalBytes: 0,
      startedAt: Date.now(),
      status: "uploading",
      message: "正在准备传输",
      refreshPanes: [
        { pane: sourcePane, source: from.source, path: from.path },
        { pane: targetPane, source: targetSource, path: targetPath },
      ],
    });
    const updateStatus = (next: Partial<ActiveTransferStatus>) => {
      updateTransferStatus(runId, next);
    };
    let logged = false;
    try {
      const created = await createTransfer(req);
      updateStatus({ taskId: created.taskId });
      const task = await pollUntilTerminal(
        () => getTransfer(created.taskId),
        (nextTask) => {
          updateStatus(
            serverTransferUpdate(
              nextTask,
              req.operation,
              stoppingTransferIds.current.has(created.taskId),
            ),
          );
        },
      );
      const failedItems = task.items.filter(
        (item) => item.status !== "success",
      );
      const success = task.status === "success";
      const cancelled = task.status === "cancelled";
      stoppingTransferIds.current.delete(created.taskId);
      if (cancelled) {
        updateStatus({
          status: "cancelled",
          doneBytes: task.doneBytes,
          totalBytes: task.totalBytes,
          route: task.route,
          routeReason: task.routeReason,
          message: "传输已停止",
        });
        addLog(
          `停止${action}`,
          names.join("、"),
          "info",
          `${serverName(from.source)}:${from.path} → ${destination}；传输已停止`,
        );
        logged = true;
        void loadPane(sourcePane, from.source, from.path);
        void loadPane(targetPane, targetSource, targetPath);
        setNotice({
          kind: "info",
          text: `已停止${action}：${names.join("、")}`,
        });
        return;
      }
      updateStatus({
        status: success ? "success" : "failed",
        doneBytes: task.doneBytes,
        totalBytes: task.totalBytes,
        route: task.route,
        routeReason: task.routeReason,
        message: success
          ? `${action}完成`
          : `${action}失败：${failedItems[0]?.error ?? "请查看操作日志"}`,
      });
      addLog(
        action,
        names.join("、"),
        success ? "success" : "failed",
        `${serverName(from.source)}:${from.path} → ${destination}${
          failedItems.length
            ? `；${failedItems
                .map((item) => `${item.name}：${item.error ?? "失败"}`)
                .join("；")}`
            : ""
        }`,
      );
      logged = true;
      if (success && req.operation === "move") {
        void loadPane(sourcePane, from.source, from.path);
      }
      void loadPane(targetPane, targetSource, targetPath);
      setNotice({
        kind: success ? "success" : "error",
        text: success
          ? `${action}完成：${names.join("、")}`
          : `${action}失败：${failedItems[0]?.error ?? "请查看操作日志"}`,
      });
      if (!success) {
        throw new Error(failedItems[0]?.error ?? "传输任务未成功完成");
      }
    } catch (error) {
      const message = errorText(error, "传输失败");
      updateStatus({ status: "failed", message });
      if (!logged) {
        addLog(
          action,
          names.join("、"),
          "failed",
          `${serverName(from.source)}:${from.path} → ${destination}；${message}`,
        );
      }
      setNotice({ kind: "error", text: message });
      throw error;
    }
  };

  const confirmDownload = async (
    sourcePane: PaneKey,
    onStarted?: () => void,
  ) => {
    const source = panelsRef.current[sourcePane];
    const names = [...source.selected];
    const itemLabel =
      names.length === 1 ? names[0] : `${names[0]} 等 ${names.length} 项`;
    const remoteLocation = `${serverName(source.source)}:${source.path}`;
    const label = `${itemLabel} · ${remoteLocation} → 浏览器`;
    const runId = `transfer-${++transferSequence.current}`;
    addTransferStatus({
      runId,
      action: "download",
      label,
      doneBytes: 0,
      totalBytes: 0,
      startedAt: Date.now(),
      status: "uploading",
      message: "正在准备下载",
      source: source.source,
      remoteLocation,
      filename: names[0],
    });
    try {
      onStarted?.();
      const downloaded = await downloadFiles({
        source: source.source,
        path: source.path,
        names,
        onProgress: (doneBytes, totalBytes) => {
          updateTransferStatus(runId, {
            status: "uploading",
            doneBytes,
            totalBytes,
            message: "正在启动浏览器下载",
          });
        },
      });
      const run: ActiveDownloadRun = {
        runId,
        source: source.source,
        downloadId: downloaded.downloadId,
        filename: downloaded.filename,
        label,
        remoteLocation,
        stopping: false,
        finalized: false,
      };
      activeDownloadRuns.current.set(runId, run);
      updateTransferStatus(runId, {
        status: "uploading",
        downloadId: downloaded.downloadId,
        filename: downloaded.filename,
        totalBytes: downloaded.size,
        message: "等待浏览器开始下载",
      });
      void monitorDownload(run);
    } catch (error) {
      const message = errorText(error, "下载失败");
      updateTransferStatus(runId, {
        status: "failed",
        message,
      });
      addLog(
        "下载",
        label,
        "failed",
        `${remoteLocation}；${message}`,
      );
      setNotice({ kind: "error", text: message });
      throw error;
    }
  };

  const confirmUpload = async (
    targetSource: string,
    targetPath: string,
    files: File[],
    onStarted?: () => void,
  ) => {
    const runId = `transfer-${++transferSequence.current}`;
    const initialTotal = files.reduce((total, file) => total + file.size, 0);
    const firstRelativePath =
      files[0]?.webkitRelativePath || files[0]?.name || "上传文件";
    const folderName = firstRelativePath.includes("/")
      ? `${firstRelativePath.split("/")[0]}/`
      : "";
    const label = folderName
      ? `${folderName}（${files.length} 个文件）`
      : files.length === 1
        ? files[0].name
        : `${files[0].name} 等 ${files.length} 个文件`;
    const targetPane = (
      Object.entries(panelsRef.current) as [PaneKey, FilePanel][]
    ).find(([, panel]) => panel.source === targetSource)?.[0];
    addTransferStatus({
      runId,
      action: "upload",
      label,
      doneBytes: 0,
      totalBytes: initialTotal,
      startedAt: Date.now(),
      status: "uploading",
      message: "正在准备上传",
      source: targetSource,
      refreshPanes: targetPane
        ? [
            {
              pane: targetPane,
              source: targetSource,
              path: targetPath,
            },
          ]
        : undefined,
    });
    const updateStatus = (next: Partial<ActiveTransferStatus>) => {
      updateTransferStatus(runId, next);
    };
    const pause = new UploadPauseController(() => {
      updateStatus({
        status: "paused",
        message: "上传已暂停，可随时继续",
      });
    });

    const controller = new AbortController();
    let uploadId = "";
    let logged = false;
    try {
      onStarted?.();
      const initialized = await initDirectUpload(
        files,
        targetSource,
        targetPath,
      );
      uploadId = initialized.uploadId;
      if (!initialized.direct) {
        throw new ApiClientError(
          5001,
          "服务器没有返回直传授权；已停止上传，不会回退到旧 SFTP 中转",
        );
      }
      activeUploadRuns.current.set(runId, {
        runId,
        uploadId,
        controller,
        source: targetSource,
        direct: true,
        pause,
      });
      updateStatus({
        totalBytes: initialized.totalBytes,
        message: "",
        uploadId,
      });
      const uploadHooks: ChunkUploadHooks = {
        signal: controller.signal,
        pause,
        onProgress: (doneBytes, totalBytes) => {
          updateStatus(
            pause.isPaused
              ? { doneBytes, totalBytes }
              : {
                  status: "uploading",
                  doneBytes,
                  totalBytes,
                  message: "",
                },
          );
        },
        onRetry: (attempt, maxAttempts) => {
          if (!pause.isPaused) {
            updateStatus({
              status: "retrying",
              message: `连接中断，正在重试 ${attempt}/${maxAttempts}`,
            });
          }
        },
        onTask: (nextTask) => {
          updateStatus({
            doneBytes: nextTask.doneBytes,
            totalBytes: nextTask.totalBytes || initialized.totalBytes,
          });
        },
      };
      const task = await uploadDirectFiles(
        initialized.direct,
        uploadId,
        targetSource,
        files,
        initialized.taskId,
        uploadHooks,
      );
      const failures = task.items.filter((item) => item.status !== "success");
      const success = task.status === "success";
      addLog(
        transferActionLabel(task),
        label,
        success ? "success" : "failed",
        `浏览器文件 → ${serverName(targetSource)}:${targetPath}${
          failures.length
            ? `；${failures
                .map((item) => `${item.name}：${item.error ?? "失败"}`)
                .join("；")}`
            : ""
        }`,
      );
      logged = true;
      if (targetPane) {
        void loadPane(targetPane, targetSource, targetPath);
      }
      if (!success) {
        throw new Error(failures[0]?.error ?? "上传未成功完成");
      }
      updateStatus({
        status: "success",
        doneBytes: task.totalBytes || initialized.totalBytes,
        totalBytes: task.totalBytes || initialized.totalBytes,
        message: "上传完成",
      });
      setNotice({ kind: "success", text: `上传完成：${label}` });
    } catch (error) {
      if (
        controller.signal.aborted ||
        (error instanceof ApiClientError && error.code === 4001)
      ) {
        updateStatus({ status: "cancelled", message: "上传已停止" });
        if (!logged) {
          addLog(
            "停止上传",
            label,
            "info",
            `浏览器文件 → ${serverName(targetSource)}:${targetPath}；上传已停止`,
          );
        }
        setNotice({ kind: "info", text: `已停止上传：${label}` });
        return;
      }
      const message = errorText(error, "上传失败");
      updateStatus({ status: "failed", message });
      if (!logged) {
        addLog(
          "上传",
          label,
          "failed",
          `浏览器文件 → ${serverName(targetSource)}:${targetPath}；${message}`,
        );
      }
      setNotice({ kind: "error", text: message });
      throw error;
    } finally {
      if (
        uploadId &&
        activeUploadRuns.current.get(runId)?.uploadId === uploadId
      ) {
        activeUploadRuns.current.delete(runId);
      }
    }
  };

  const toggleUploadPause = (runId: string) => {
    const run = activeUploadRuns.current.get(runId);
    if (!run) {
      return;
    }
    if (run.pause.isPaused) {
      run.pause.resume();
      updateTransferStatus(runId, {
        status: "uploading",
        message: "正在继续上传…",
      });
      setNotice({ kind: "info", text: "已继续上传" });
      return;
    }
    run.pause.pause();
    updateTransferStatus(runId, {
      status: "pausing",
      message: "当前分片完成后暂停",
    });
    setNotice({ kind: "info", text: "正在暂停上传" });
  };

  const stopUpload = async (runId: string) => {
    const run = activeUploadRuns.current.get(runId);
    if (!run) {
      return;
    }
    const label =
      activeTransfers.find((task) => task.runId === runId)?.label ?? "上传文件";
    run.controller.abort();
    updateTransferStatus(runId, {
      status: "cancelled",
      message: "正在停止上传…",
    });

    try {
      const task = (await cancelDirectUpload(run.uploadId, run.source)).task;
      if (task.status === "success") {
        updateTransferStatus(runId, {
          status: "success",
          doneBytes: task.totalBytes,
          totalBytes: task.totalBytes,
          message: "上传完成",
        });
        setNotice({ kind: "success", text: `上传完成：${label}` });
        return;
      }
      updateTransferStatus(runId, {
        status: "cancelled",
        doneBytes: task.doneBytes,
        totalBytes: task.totalBytes,
        message: "上传已停止，未完成文件已清理",
      });
    } catch (error) {
      const message = errorText(error, "停止上传失败");
      updateTransferStatus(runId, {
        status: "cancelled",
        message: `上传已停止；服务器清理失败：${message}`,
      });
      addLog("停止上传", label, "failed", message);
    } finally {
      activeUploadRuns.current.delete(runId);
    }
  };

  const stopDownload = async (runId: string) => {
    const run = activeDownloadRuns.current.get(runId);
    if (!run || run.finalized || run.stopping) {
      return;
    }
    run.stopping = true;
    updateTransferStatus(runId, {
      status: "cancelling",
      message: "正在停止下载…",
    });
    try {
      const progress = await cancelDirectDownload(
        run.source,
        run.downloadId,
      );
      if (
        progress.status === "success" ||
        progress.status === "cancelled" ||
        progress.status === "expired"
      ) {
        finalizeDownloadRun(run, progress);
        return;
      }
      if (!run.finalized) {
        updateTransferStatus(runId, {
          status: "cancelling",
          doneBytes: progress.doneBytes,
          totalBytes: progress.totalBytes,
          message: "正在停止下载…",
        });
      }
    } catch (error) {
      if (run.finalized) {
        return;
      }
      run.stopping = false;
      const message = errorText(error, "停止下载失败");
      updateTransferStatus(runId, {
        status: "uploading",
        message: `停止下载失败：${message}`,
      });
      addLog("停止下载", run.label, "failed", message);
      setNotice({ kind: "error", text: message });
    }
  };

  const stopServerTransfer = async (runId: string, taskId?: string) => {
    if (!taskId) {
      return;
    }
    stoppingTransferIds.current.add(taskId);
    updateTransferStatus(runId, {
      status: "cancelling",
      message: "正在停止传输…",
    });
    try {
      await cancelTransfer(taskId);
    } catch (error) {
      stoppingTransferIds.current.delete(taskId);
      const message = errorText(error, "停止传输失败");
      updateTransferStatus(runId, { status: "uploading", message: "" });
      setNotice({ kind: "error", text: message });
    }
  };

  const stopArchiveTask = async (runId: string, taskId?: string) => {
    if (!taskId) {
      return;
    }
    updateTransferStatus(runId, {
      status: "cancelling",
      message: "正在停止，当前数据块写完后保留半成品",
    });
    try {
      const task = await cancelArchiveTask(taskId);
      updateTransferStatus(runId, {
        status: task.status === "cancelled" ? "cancelled" : "cancelling",
        progress: task.progress,
        doneBytes: task.doneBytes,
        totalBytes: task.totalBytes,
        message: task.message,
      });
    } catch (error) {
      const message = errorText(error, "停止归档任务失败");
      updateTransferStatus(runId, { status: "uploading", message: "" });
      setNotice({ kind: "error", text: message });
    }
  };

  const runArchiveJob = (options: {
    action: "compress" | "extract";
    pane: PaneKey;
    panel: FilePanel;
    label: string;
    objectName: string;
    initialMessage: string;
    progress?: number;
    targetDisplay: string;
    start: () => Promise<ArchiveTask>;
    successNotice: (task: ArchiveTask) => string;
  }) => {
    const runId = `${options.action}-${++transferSequence.current}`;
    const actionLabel = options.action === "compress" ? "压缩" : "解压";
    addTransferStatus({
      runId,
      action: options.action,
      label: options.label,
      doneBytes: 0,
      totalBytes: 0,
      progress: options.progress,
      startedAt: Date.now(),
      status: "uploading",
      message: options.initialMessage,
      refreshPanes: [
        {
          pane: options.pane,
          source: options.panel.source,
          path: options.panel.path,
        },
      ],
    });

    void (async () => {
      try {
        const created = await options.start();
        updateTransferStatus(runId, {
          taskId: created.taskId,
          progress: created.progress,
          doneBytes: created.doneBytes,
          totalBytes: created.totalBytes,
          message: created.message,
        });
        const task = await pollUntilTerminal(
          () => getArchiveTask(created.taskId),
          (nextTask) => {
            updateTransferStatus(runId, archiveTaskUpdate(nextTask));
          },
        );
        if (task.status === "success" || task.status === "cancelled") {
          const visiblePanel = panelsRef.current[options.pane];
          if (
            visiblePanel.source === options.panel.source &&
            visiblePanel.path === options.panel.path
          ) {
            await loadPane(
              options.pane,
              options.panel.source,
              options.panel.path,
            );
          }
        }
        const logPrefix = `${serverName(options.panel.source)}:${
          options.action === "compress"
            ? options.panel.path
            : options.objectName
        }`;
        if (task.status === "success") {
          setNotice({ kind: "success", text: options.successNotice(task) });
          addLog(
            actionLabel,
            options.objectName,
            "success",
            `${logPrefix} → ${task.outputPath ?? options.targetDisplay}`,
          );
        } else if (task.status === "cancelled") {
          setNotice({
            kind: "info",
            text: task.outputPath
              ? `${task.message}：${task.outputPath}`
              : task.message,
          });
          addLog(
            `停止${actionLabel}`,
            options.objectName,
            "info",
            `${logPrefix}；${task.message}${
              task.outputPath ? ` ${task.outputPath}` : ""
            }`,
          );
        } else {
          setNotice({ kind: "error", text: task.message });
          addLog(
            actionLabel,
            options.objectName,
            "failed",
            `${logPrefix} → ${task.outputPath ?? options.targetDisplay}；${task.message}`,
          );
        }
      } catch (error) {
        const message = errorText(error, `${actionLabel}失败`);
        updateTransferStatus(runId, { status: "failed", message });
        setNotice({ kind: "error", text: message });
        const logPrefix = `${serverName(options.panel.source)}:${
          options.action === "compress"
            ? options.panel.path
            : options.objectName
        }`;
        addLog(
          actionLabel,
          options.objectName,
          "failed",
          `${logPrefix} → ${options.targetDisplay}；${message}`,
        );
      }
    })();
  };

  const compressSelected = (
    pane: PaneKey,
    names: string[],
    archiveName: string,
  ) => {
    const panel = panelsRef.current[pane];
    const itemLabel =
      names.length === 1 ? names[0] : `${names[0]} 等 ${names.length} 项`;
    runArchiveJob({
      action: "compress",
      pane,
      panel,
      label: `${itemLabel} → ${archiveName}`,
      objectName: names.join("、"),
      initialMessage: "正在准备压缩，可继续操作页面",
      targetDisplay: archiveName,
      start: () =>
        startCompressTask({
          source: panel.source,
          path: panel.path,
          names,
          archiveName,
        }),
      successNotice: (task) =>
        `已创建压缩包 ${task.outputPath ?? archiveName}`,
    });
  };

  const extractSelected = (
    pane: PaneKey,
    archiveName: string,
    outputName: string,
    destination: string,
  ) => {
    const panel = panelsRef.current[pane];
    const outputPath =
      destination === "/"
        ? `/${outputName}`
        : `${destination.replace(/\/+$/, "")}/${outputName}`;
    runArchiveJob({
      action: "extract",
      pane,
      panel,
      label: `${archiveName} → ${outputPath}`,
      objectName: archiveName,
      initialMessage: "正在准备解压，可继续操作页面",
      progress: 0,
      targetDisplay: outputPath,
      start: () =>
        startExtractTask({
          source: panel.source,
          path: panel.path,
          name: archiveName,
          destination,
          outputName,
        }),
      successNotice: (task) =>
        `已将 ${archiveName} 解压到 ${task.outputPath ?? outputPath}`,
    });
  };

  const refreshStoredPanes = async (
    refreshPanes: ActiveTransferStatus["refreshPanes"],
  ) => {
    for (const target of refreshPanes ?? []) {
      const current = panelsRef.current[target.pane];
      if (
        current.source === target.source &&
        current.path === target.path
      ) {
        await loadPane(target.pane, target.source, target.path);
      }
    }
  };

  const recoverDownload = (task: ActiveTransferStatus) => {
    if (!task.downloadId || !task.source) {
      return;
    }
    const run: ActiveDownloadRun = {
      runId: task.runId,
      source: task.source,
      downloadId: task.downloadId,
      filename: task.filename ?? task.label,
      label: task.label,
      remoteLocation: task.remoteLocation ?? "",
      stopping: false,
      finalized: false,
    };
    activeDownloadRuns.current.set(task.runId, run);
    if (task.status === "cancelling") {
      void stopDownload(task.runId);
    }
    void monitorDownload(run);
  };

  const recoverUpload = async (task: ActiveTransferStatus) => {
    if (!task.uploadId || !task.source) {
      updateTransferStatus(task.runId, {
        status: "failed",
        message: "页面刷新导致上传中断，请重新选择文件上传",
      });
      return;
    }
    try {
      const cleaned = await cancelDirectUpload(task.uploadId, task.source);
      const serverTask = cleaned.task;
      if (serverTask.status === "success") {
        updateTransferStatus(task.runId, {
          status: "success",
          doneBytes: serverTask.totalBytes,
          totalBytes: serverTask.totalBytes,
          message: "页面刷新前上传已完成",
        });
        await refreshStoredPanes(task.refreshPanes);
        addLog("上传", task.label, "success", "页面刷新前上传已完成");
        setNotice({
          kind: "success",
          text: `上传完成：${task.label}`,
        });
        return;
      }
      if (serverTask.status === "failed") {
        updateTransferStatus(task.runId, {
          status: "failed",
          doneBytes: serverTask.doneBytes,
          totalBytes: serverTask.totalBytes,
          message: "页面刷新导致上传中断，请重新选择文件上传",
        });
      } else {
        updateTransferStatus(task.runId, {
          status: "cancelled",
          doneBytes: serverTask.doneBytes,
          totalBytes: serverTask.totalBytes,
          message: "页面刷新已中断上传，未完成文件已清理，请重新上传",
        });
      }
      await refreshStoredPanes(task.refreshPanes);
      addLog(
        "上传中断",
        task.label,
        serverTask.status === "failed" ? "failed" : "info",
        serverTask.status === "failed"
          ? "页面刷新导致上传中断"
          : "页面刷新已中断上传，未完成文件已清理",
      );
      setNotice({
        kind: serverTask.status === "failed" ? "error" : "info",
        text: `上传已中断：${task.label}，请重新上传`,
      });
    } catch (error) {
      const reason = errorText(error, "服务器清理失败");
      const message = `页面刷新导致上传中断，服务器清理失败：${reason}`;
      updateTransferStatus(task.runId, {
        status: "failed",
        message,
      });
      addLog("上传中断", task.label, "failed", message);
      setNotice({ kind: "error", text: message });
    }
  };

  const recoverServerTransfer = async (task: ActiveTransferStatus) => {
    if (!task.taskId) {
      return;
    }
    const taskId = task.taskId;
    const operation: TransferOperation =
      task.action === "move" ? "move" : "copy";
    const actionLabel = operation === "move" ? "移动" : "复制";
    if (task.status === "cancelling") {
      stoppingTransferIds.current.add(taskId);
      try {
        const next = await cancelTransfer(taskId);
        updateTransferStatus(
          task.runId,
          serverTransferUpdate(next, operation, true),
        );
      } catch {
        stoppingTransferIds.current.delete(taskId);
      }
    }
    try {
      const result = await pollUntilTerminal(
        () => getTransfer(taskId),
        (next) => {
          updateTransferStatus(
            task.runId,
            serverTransferUpdate(
              next,
              operation,
              stoppingTransferIds.current.has(taskId),
            ),
          );
        },
      );
      stoppingTransferIds.current.delete(taskId);
      const terminalUpdate = serverTransferUpdate(
        result,
        operation,
        false,
      );
      if (result.status === "failed") {
        const failed = result.items.find((item) => item.status !== "success");
        terminalUpdate.message = `${actionLabel}失败：${
          failed?.error ?? "请查看操作日志"
        }`;
      }
      updateTransferStatus(task.runId, terminalUpdate);
      await refreshStoredPanes(task.refreshPanes);
      if (result.status === "success") {
        addLog(actionLabel, task.label, "success", `${actionLabel}完成`);
        setNotice({
          kind: "success",
          text: `${actionLabel}完成：${task.label}`,
        });
      } else if (result.status === "cancelled") {
        addLog(`停止${actionLabel}`, task.label, "info", "传输已停止");
        setNotice({
          kind: "info",
          text: `已停止${actionLabel}：${task.label}`,
        });
      } else {
        const message = terminalUpdate.message ?? `${actionLabel}失败`;
        addLog(actionLabel, task.label, "failed", message);
        setNotice({ kind: "error", text: message });
      }
    } catch (error) {
      stoppingTransferIds.current.delete(taskId);
      const message = errorText(error, "恢复传输状态失败");
      updateTransferStatus(task.runId, { status: "failed", message });
      addLog(actionLabel, task.label, "failed", message);
      setNotice({ kind: "error", text: message });
    }
  };

  const recoverArchiveTask = async (task: ActiveTransferStatus) => {
    if (!task.taskId) {
      return;
    }
    const taskId = task.taskId;
    const actionLabel = task.action === "compress" ? "压缩" : "解压";
    if (task.status === "cancelling") {
      try {
        const next = await cancelArchiveTask(taskId);
        updateTransferStatus(task.runId, archiveTaskUpdate(next));
      } catch {
        // The polling loop below still observes the authoritative terminal state.
      }
    }
    try {
      const result = await pollUntilTerminal(
        () => getArchiveTask(taskId),
        (next) => {
          updateTransferStatus(task.runId, archiveTaskUpdate(next));
        },
      );
      updateTransferStatus(task.runId, archiveTaskUpdate(result));
      if (result.status === "success" || result.status === "cancelled") {
        await refreshStoredPanes(task.refreshPanes);
      }
      if (result.status === "success") {
        addLog(actionLabel, task.label, "success", result.message);
        setNotice({
          kind: "success",
          text: result.outputPath
            ? `${actionLabel}完成：${result.outputPath}`
            : `${actionLabel}完成：${task.label}`,
        });
      } else if (result.status === "cancelled") {
        addLog(
          `停止${actionLabel}`,
          task.label,
          "info",
          result.message,
        );
        setNotice({ kind: "info", text: result.message });
      } else {
        addLog(actionLabel, task.label, "failed", result.message);
        setNotice({ kind: "error", text: result.message });
      }
    } catch (error) {
      const message = errorText(error, `恢复${actionLabel}状态失败`);
      updateTransferStatus(task.runId, { status: "failed", message });
      addLog(actionLabel, task.label, "failed", message);
      setNotice({ kind: "error", text: message });
    }
  };

  useEffect(() => {
    if (restoreStarted.current) {
      return;
    }
    restoreStarted.current = true;
    for (const task of initialTransfers) {
      if (!isTransferActive(task)) {
        continue;
      }
      if (task.action === "download") {
        recoverDownload(task);
      } else if (task.action === "upload") {
        void recoverUpload(task);
      } else if (task.action === "copy" || task.action === "move") {
        void recoverServerTransfer(task);
      } else {
        void recoverArchiveTask(task);
      }
    }
    // Recovery runs once for the queue restored at mount.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialTransfers]);

  return {
    activeTransfers,
    transferClock,
    clearHistory,
    enqueueTransfer,
    confirmDownload,
    confirmUpload,
    toggleUploadPause,
    stopUpload,
    stopDownload,
    stopServerTransfer,
    stopArchiveTask,
    compressSelected,
    extractSelected,
  };
}
