import { isTransferActive } from "../hooks/useTransferQueue";
import type { ActiveTransferStatus } from "../types/workspace";
import {
  averageTransferSpeed,
  formatBytes,
  formatDuration,
} from "../utils/format";
import { Modal } from "./Modal";

function transferPercent(task: ActiveTransferStatus): number {
  if (typeof task.progress === "number") {
    return Math.min(100, Math.max(0, Math.round(task.progress)));
  }
  if (task.totalBytes > 0) {
    return Math.min(
      100,
      Math.max(0, Math.round((task.doneBytes / task.totalBytes) * 100)),
    );
  }
  return task.status === "success" ? 100 : 0;
}

function transferElapsedMilliseconds(
  task: ActiveTransferStatus,
  now: number,
): number {
  return Math.max(0, (task.finishedAt ?? now) - task.startedAt);
}

function transferElapsedText(task: ActiveTransferStatus, now: number): string {
  return formatDuration(transferElapsedMilliseconds(task, now));
}

function transferSpeedBytesPerSecond(
  task: ActiveTransferStatus,
  now: number,
): number | null {
  if (task.status === "paused" || task.status === "pausing") {
    return null;
  }
  if (task.doneBytes <= 0) {
    return isTransferActive(task) ? 0 : null;
  }
  return averageTransferSpeed(
    task.doneBytes,
    transferElapsedMilliseconds(task, now),
  );
}

function transferSpeedText(task: ActiveTransferStatus, now: number): string {
  const speed = transferSpeedBytesPerSecond(task, now);
  return speed === null
    ? "--"
    : `${formatBytes(Math.round(speed))}/s`;
}

function transferRemainingMilliseconds(
  task: ActiveTransferStatus,
  now: number,
): number | null {
  if (!isTransferActive(task)) {
    return task.status === "success" ? 0 : null;
  }
  if (task.status === "paused") {
    return null;
  }
  if (task.totalBytes <= 0 || task.doneBytes <= 0) {
    return null;
  }
  const remainingBytes = Math.max(0, task.totalBytes - task.doneBytes);
  if (remainingBytes === 0) {
    return 0;
  }
  const speed = transferSpeedBytesPerSecond(task, now);
  if (speed === null || speed <= 0) {
    return null;
  }
  return (remainingBytes / speed) * 1000;
}

function transferRemainingText(
  task: ActiveTransferStatus,
  now: number,
): string {
  const remaining = transferRemainingMilliseconds(task, now);
  if (remaining === null) {
    if (!isTransferActive(task)) {
      return task.status === "success" ? "00:00" : "--:--";
    }
    return task.status === "paused" ? "--:--" : "计算中";
  }
  return formatDuration(remaining, true);
}

function transferStatusText(task: ActiveTransferStatus): string {
  if (task.action === "compress") {
    return {
      uploading: "正在压缩",
      retrying: "正在压缩",
      pausing: "正在压缩",
      paused: "正在压缩",
      cancelling: "正在停止压缩",
      success: "压缩完成",
      failed: "压缩失败",
      cancelled: "压缩已停止",
    }[task.status];
  }
  if (task.action === "extract") {
    return {
      uploading: "正在解压",
      retrying: "正在解压",
      pausing: "正在解压",
      paused: "正在解压",
      cancelling: "正在停止解压",
      success: "解压完成",
      failed: "解压失败",
      cancelled: "解压已停止",
    }[task.status];
  }
  if (task.action === "upload") {
    return {
      uploading: "正在上传",
      retrying: "连接重试中",
      pausing: "正在暂停",
      paused: "上传已暂停",
      cancelling: "正在停止上传",
      success: "上传完成",
      failed: "上传失败",
      cancelled: "上传已停止",
    }[task.status];
  }
  if (task.action === "download") {
    return {
      uploading: "正在下载",
      retrying: "正在下载",
      pausing: "正在下载",
      paused: "正在下载",
      cancelling: "正在停止下载",
      success: "下载完成",
      failed: "下载失败",
      cancelled: "下载已停止",
    }[task.status];
  }
  const verb = task.action === "move" ? "移动" : "复制";
  return {
    uploading: `正在${verb}`,
    retrying: `正在${verb}`,
    pausing: `正在${verb}`,
    paused: `正在${verb}`,
    cancelling: `正在停止${verb}`,
    success: `${verb}完成`,
    failed: `${verb}失败`,
    cancelled: `${verb}已停止`,
  }[task.status];
}

function transferRouteText(task: ActiveTransferStatus): string {
  if (!task.route) {
    return "";
  }
  if (task.route === "direct") {
    return "直连 rsync";
  }
  return `中转 SFTP${task.routeReason ? `（${task.routeReason}）` : ""}`;
}

function transferFinishedTime(timestamp?: number): string {
  if (!timestamp) {
    return "";
  }
  return new Date(timestamp).toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

interface TransferDrawerProps {
  runningTransfers: ActiveTransferStatus[];
  transferHistory: ActiveTransferStatus[];
  transferClock: number;
  historyOpen: boolean;
  onCloseHistory: () => void;
  onClearHistory: () => void;
  onToggleUploadPause: (runId: string) => void;
  onStopUpload: (runId: string) => Promise<void>;
  onStopDownload: (runId: string) => Promise<void>;
  onStopServerTransfer: (runId: string, taskId?: string) => Promise<void>;
  onStopArchiveTask: (runId: string, taskId?: string) => Promise<void>;
}

export function TransferDrawer({
  runningTransfers,
  transferHistory,
  transferClock,
  historyOpen,
  onCloseHistory,
  onClearHistory,
  onToggleUploadPause,
  onStopUpload,
  onStopDownload,
  onStopServerTransfer,
  onStopArchiveTask,
}: TransferDrawerProps) {
  return (
    <>
      {runningTransfers.length > 0 && (
        <div className="file-tree-transfer-list">
          {runningTransfers.map((task) => {
            const percent = transferPercent(task);
            const archiveTask =
              task.action === "compress" || task.action === "extract";
            const elapsedText = transferElapsedText(task, transferClock);
            const remainingText = transferRemainingText(task, transferClock);
            const speedText = transferSpeedText(task, transferClock);
            const active = isTransferActive(task);
            const cancellable = active && task.status !== "cancelling";
            const canPause =
              task.action === "upload" &&
              Boolean(task.uploadId) &&
              cancellable;
            const canStopUpload =
              task.action === "upload" &&
              Boolean(task.uploadId) &&
              cancellable;
            const canStopDownload =
              task.action === "download" &&
              Boolean(task.downloadId) &&
              cancellable;
            const canStopServer =
              (task.action === "move" || task.action === "copy") &&
              Boolean(task.taskId) &&
              cancellable;
            const canStopArchive =
              archiveTask && Boolean(task.taskId) && cancellable;
            const paused =
              task.status === "paused" || task.status === "pausing";
            return (
              <div
                className={`file-tree-upload-status ${task.status} ${
                  archiveTask ? "compress" : ""
                }`}
                key={task.runId}
              >
                <span className="upload-status-name">
                  {transferStatusText(task)}：{task.label}
                </span>
                <div className="bar">
                  <i style={{ width: `${percent}%` }} />
                </div>
                {archiveTask && task.totalBytes <= 0 ? (
                  <span className="upload-status-bytes">
                    正在统计大小 · {percent}%
                  </span>
                ) : (
                  <span className="upload-status-bytes">
                    {formatBytes(task.doneBytes)} /{" "}
                    {formatBytes(task.totalBytes)} · {percent}%
                  </span>
                )}
                <span className="upload-status-time">
                  已耗时 {elapsedText} ·{" "}
                  {archiveTask ? "预计还需" : "预计剩余"} {remainingText} ·{" "}
                  {task.action === "download" ? "下载速度" : "速度"}{" "}
                  {speedText}
                </span>
                {task.message && (
                  <span className="upload-status-message">{task.message}</span>
                )}
                {task.route && (
                  <span className="upload-status-message">
                    路线：{transferRouteText(task)}
                  </span>
                )}
                {canPause && (
                  <button
                    className="btn upload-pause-btn"
                    type="button"
                    title={paused ? "继续上传" : "暂停上传"}
                    aria-label={paused ? "继续上传" : "暂停上传"}
                    onClick={() => onToggleUploadPause(task.runId)}
                  >
                    {paused ? (
                      <svg viewBox="0 0 12 12" aria-hidden="true">
                        <path d="M3 1.8v8.4L10 6 3 1.8Z" />
                      </svg>
                    ) : (
                      <svg viewBox="0 0 12 12" aria-hidden="true">
                        <path d="M2.5 2h2.6v8H2.5zM6.9 2h2.6v8H6.9z" />
                      </svg>
                    )}
                  </button>
                )}
                {canStopUpload && (
                  <button
                    className="btn upload-stop-btn"
                    type="button"
                    onClick={() => void onStopUpload(task.runId)}
                  >
                    停止上传
                  </button>
                )}
                {canStopDownload && (
                  <button
                    className="btn upload-stop-btn"
                    type="button"
                    onClick={() => void onStopDownload(task.runId)}
                  >
                    停止下载
                  </button>
                )}
                {canStopServer && (
                  <button
                    className="btn upload-stop-btn"
                    type="button"
                    onClick={() =>
                      void onStopServerTransfer(task.runId, task.taskId)
                    }
                  >
                    {task.action === "move" ? "停止移动" : "停止复制"}
                  </button>
                )}
                {canStopArchive && (
                  <button
                    className="btn upload-stop-btn"
                    type="button"
                    onClick={() =>
                      void onStopArchiveTask(task.runId, task.taskId)
                    }
                  >
                    {task.action === "compress" ? "停止压缩" : "停止解压"}
                  </button>
                )}
              </div>
            );
          })}
        </div>
      )}

      {historyOpen && (
        <Modal
          title="传输记录"
          width={720}
          onClose={onCloseHistory}
          footer={
            <>
              <button
                className="btn"
                type="button"
                disabled={!transferHistory.length}
                onClick={onClearHistory}
              >
                清空记录
              </button>
              <button className="btn" type="button" onClick={onCloseHistory}>
                关闭
              </button>
            </>
          }
        >
          {transferHistory.length ? (
            <div className="transfer-history-list">
              {transferHistory.map((task) => {
                const percent = transferPercent(task);
                const elapsedText = transferElapsedText(task, transferClock);
                const speedText = transferSpeedText(task, transferClock);
                return (
                  <article
                    className={`transfer-history-item ${task.status}`}
                    key={task.runId}
                  >
                    <div className="transfer-history-head">
                      <strong>{transferStatusText(task)}</strong>
                      <time>{transferFinishedTime(task.finishedAt)}</time>
                    </div>
                    <div className="transfer-history-label">{task.label}</div>
                    <div className="transfer-history-meta">
                      <span>
                        {task.action === "compress"
                          ? "ZIP 压缩"
                          : task.action === "extract"
                            ? "ZIP 解压"
                            : ""}{" "}
                        {formatBytes(task.doneBytes)} /{" "}
                        {formatBytes(task.totalBytes)} · {percent}%
                      </span>
                      <span>耗时 {elapsedText}</span>
                      <span>平均速度 {speedText}</span>
                      {task.route && (
                        <span>路线：{transferRouteText(task)}</span>
                      )}
                    </div>
                    {task.message && (
                      <div className="transfer-history-message">
                        {task.message}
                      </div>
                    )}
                  </article>
                );
              })}
            </div>
          ) : (
            <div className="transfer-history-empty">暂无已结束的传输</div>
          )}
        </Modal>
      )}
    </>
  );
}
