import type {
  ActiveTransferStatus,
  TransferPaneRefresh,
} from "../types/workspace";

const STORAGE_VERSION = 1;
const TRANSFER_QUEUE_KEY = "opsdeck.transfer-queue";

type TransferStorage = Pick<Storage, "getItem" | "setItem">;

interface PersistedTransferQueue {
  version: number;
  owner: string;
  transfers: ActiveTransferStatus[];
}

const actions = new Set<ActiveTransferStatus["action"]>([
  "upload",
  "download",
  "copy",
  "move",
  "compress",
  "extract",
]);

const statuses = new Set<ActiveTransferStatus["status"]>([
  "uploading",
  "retrying",
  "pausing",
  "paused",
  "cancelling",
  "success",
  "failed",
  "cancelled",
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function finiteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function optionalString(value: unknown): string | undefined {
  return typeof value === "string" && value ? value : undefined;
}

function readRefreshPanes(value: unknown): TransferPaneRefresh[] | undefined {
  if (!Array.isArray(value)) {
    return undefined;
  }
  const panes = value.flatMap((item): TransferPaneRefresh[] => {
    if (
      !isRecord(item) ||
      (item.pane !== "left" && item.pane !== "right") ||
      typeof item.source !== "string" ||
      !item.source ||
      typeof item.path !== "string"
    ) {
      return [];
    }
    return [{ pane: item.pane, source: item.source, path: item.path }];
  });
  return panes.length ? panes : undefined;
}

function readTransfer(value: unknown): ActiveTransferStatus | null {
  if (
    !isRecord(value) ||
    typeof value.runId !== "string" ||
    !value.runId ||
    typeof value.label !== "string" ||
    !value.label ||
    !actions.has(value.action as ActiveTransferStatus["action"]) ||
    !statuses.has(value.status as ActiveTransferStatus["status"]) ||
    !finiteNumber(value.doneBytes) ||
    value.doneBytes < 0 ||
    !finiteNumber(value.totalBytes) ||
    value.totalBytes < 0 ||
    !finiteNumber(value.startedAt) ||
    typeof value.message !== "string"
  ) {
    return null;
  }

  const refreshPanes = readRefreshPanes(value.refreshPanes);
  const route =
    value.route === "direct" || value.route === "relay"
      ? value.route
      : undefined;
  const stage =
    value.stage === "packing" ||
    value.stage === "transferring" ||
    value.stage === "unpacking"
      ? value.stage
      : undefined;

  return {
    runId: value.runId,
    action: value.action as ActiveTransferStatus["action"],
    label: value.label,
    doneBytes: value.doneBytes,
    totalBytes: value.totalBytes,
    startedAt: value.startedAt,
    status: value.status as ActiveTransferStatus["status"],
    message: value.message,
    uploadId: optionalString(value.uploadId),
    downloadId: optionalString(value.downloadId),
    taskId: optionalString(value.taskId),
    source: optionalString(value.source),
    remoteLocation: optionalString(value.remoteLocation),
    filename: optionalString(value.filename),
    refreshPanes,
    route,
    routeReason: optionalString(value.routeReason),
    stage,
    progress: finiteNumber(value.progress) ? value.progress : undefined,
    finishedAt: finiteNumber(value.finishedAt) ? value.finishedAt : undefined,
  };
}

function isActiveStatus(status: ActiveTransferStatus["status"]): boolean {
  return (
    status === "uploading" ||
    status === "retrying" ||
    status === "pausing" ||
    status === "paused" ||
    status === "cancelling"
  );
}

function prepareRestoredTransfer(
  transfer: ActiveTransferStatus,
  now: number,
): ActiveTransferStatus {
  if (!isActiveStatus(transfer.status)) {
    return transfer;
  }
  if (transfer.action === "upload") {
    if (!transfer.uploadId || !transfer.source) {
      return {
        ...transfer,
        status: "failed",
        message: "页面刷新导致上传中断，请重新选择文件上传",
        finishedAt: now,
      };
    }
    return {
      ...transfer,
      status: "cancelling",
      message: "页面刷新，正在清理未完成上传…",
    };
  }
  if (
    transfer.action === "download" &&
    (!transfer.downloadId || !transfer.source)
  ) {
    return {
      ...transfer,
      status: "failed",
      message: "页面刷新时下载尚未开始，请重新下载",
      finishedAt: now,
    };
  }
  if (
    (transfer.action === "copy" ||
      transfer.action === "move" ||
      transfer.action === "compress" ||
      transfer.action === "extract") &&
    !transfer.taskId
  ) {
    return {
      ...transfer,
      status: "failed",
      message: "页面刷新时任务尚未建立，无法恢复进度",
      finishedAt: now,
    };
  }
  return transfer;
}

export function restoreTransferQueue(
  storage: TransferStorage,
  owner: string,
  now = Date.now(),
): ActiveTransferStatus[] {
  try {
    const raw = storage.getItem(TRANSFER_QUEUE_KEY);
    if (!raw) {
      return [];
    }
    const parsed = JSON.parse(raw) as unknown;
    if (
      !isRecord(parsed) ||
      parsed.version !== STORAGE_VERSION ||
      parsed.owner !== owner ||
      !Array.isArray(parsed.transfers)
    ) {
      return [];
    }
    return parsed.transfers
      .map(readTransfer)
      .filter((item): item is ActiveTransferStatus => item !== null)
      .map((item) => prepareRestoredTransfer(item, now));
  } catch {
    return [];
  }
}

export function persistTransferQueue(
  storage: TransferStorage,
  owner: string,
  transfers: ActiveTransferStatus[],
): void {
  const payload: PersistedTransferQueue = {
    version: STORAGE_VERSION,
    owner,
    transfers,
  };
  try {
    storage.setItem(TRANSFER_QUEUE_KEY, JSON.stringify(payload));
  } catch {
    // Storage can be unavailable or full; the in-memory queue still works.
  }
}

export function nextTransferSequence(
  transfers: ActiveTransferStatus[],
): number {
  return transfers.reduce((maximum, task) => {
    const match = /-(\d+)$/.exec(task.runId);
    return match ? Math.max(maximum, Number(match[1])) : maximum;
  }, 0);
}
