import type {
  AddServerReq,
  AddServerResp,
  ArchiveTask,
  ApiResponse,
  CopyReq,
  CopyResp,
  CompressReq,
  DeleteReq,
  DeleteResp,
  ExtractReq,
  ExecBatchReq,
  ExecBatchTask,
  ExecCreateResp,
  ListResp,
  LoginReq,
  LoginResp,
  MkdirReq,
  MkdirResp,
  RenameReq,
  RenameResp,
  RestoreResp,
  ServerListResp,
  ServerHardwareSnapshot,
  TestServerReq,
  TestServerResp,
  TransferCreateResp,
  DirectDownloadGrant,
  DirectDownloadStatus,
  DirectUploadControlResp,
  DirectUploadGrant,
  DirectUploadSegment,
  DirectUploadTicket,
  TransferReq,
  TransferTask,
  TrashListResp,
  TrashClearResp,
  TrashReq,
  TrashResp,
  UploadInitResp,
} from "../types/api";
import { ERROR_MESSAGES } from "../types/api";
import { sha256Hex } from "./sha256";

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "";
let sessionId: string | null = null;

interface ErrorPayload {
  code?: number;
  message?: string;
  data?: unknown;
}

export class ApiClientError extends Error {
  readonly code: number;

  constructor(code: number, message: string) {
    super(message);
    this.name = "ApiClientError";
    this.code = code;
  }
}

export function setSessionId(value: string | null): void {
  sessionId = value;
}

async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers);
  if (
    options.body &&
    !(options.body instanceof FormData) &&
    !headers.has("Content-Type")
  ) {
    headers.set("Content-Type", "application/json");
  }
  if (sessionId) {
    headers.set("Authorization", `Bearer ${sessionId}`);
  }

  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, { ...options, headers });
  } catch {
    throw new ApiClientError(0, "无法连接后端服务，请确认服务已启动");
  }

  let payload: ApiResponse<T> | ErrorPayload;
  try {
    payload = (await response.json()) as ApiResponse<T> | ErrorPayload;
  } catch {
    throw new ApiClientError(0, `请求失败（HTTP ${response.status}）`);
  }

  const code = typeof payload.code === "number" ? payload.code : 0;
  if (!response.ok || code !== 0) {
    const message =
      (typeof payload.message === "string" ? payload.message : "") ||
      ERROR_MESSAGES[code] ||
      `请求失败（HTTP ${response.status}）`;
    throw new ApiClientError(code, message);
  }

  return (payload as ApiResponse<T>).data as T;
}

export function login(req: LoginReq): Promise<LoginResp> {
  return request<LoginResp>("/api/login", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function logout(): Promise<{ status: string }> {
  return request<{ status: string }>("/api/logout", { method: "POST" });
}

export async function getServers(): Promise<ServerListResp> {
  return request<ServerListResp>("/api/servers");
}

export async function refreshServers(): Promise<ServerListResp> {
  return request<ServerListResp>("/api/servers/refresh", {
    method: "POST",
  });
}

export function getServerHardware(
  serverId: string,
): Promise<ServerHardwareSnapshot> {
  return request<ServerHardwareSnapshot>(
    `/api/servers/${encodeURIComponent(serverId)}/hardware`,
  );
}

export function addServer(req: AddServerReq): Promise<AddServerResp> {
  return request<AddServerResp>("/api/servers", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function reconnectServer(serverId: string): Promise<AddServerResp> {
  return request<AddServerResp>(
    `/api/servers/${encodeURIComponent(serverId)}/reconnect`,
    { method: "POST" },
  );
}

export function deleteServer(
  serverId: string,
): Promise<{ id: string; status: string }> {
  return request<{ id: string; status: string }>(
    `/api/servers/${encodeURIComponent(serverId)}`,
    { method: "DELETE" },
  );
}

export function testServer(req: TestServerReq): Promise<TestServerResp> {
  return request<TestServerResp>("/api/servers/test", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function listFiles(source: string, path: string): Promise<ListResp> {
  const query = new URLSearchParams({ source, path });
  return request<ListResp>(`/api/fs/list?${query.toString()}`);
}

export function makeDirectory(req: MkdirReq): Promise<MkdirResp> {
  return request<MkdirResp>("/api/fs/mkdir", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function deleteFiles(req: DeleteReq): Promise<DeleteResp> {
  return request<DeleteResp>("/api/fs/delete", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function renameFile(req: RenameReq): Promise<RenameResp> {
  return request<RenameResp>("/api/fs/rename", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function startCompressTask(req: CompressReq): Promise<ArchiveTask> {
  return request<ArchiveTask>("/api/fs/compress/tasks", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function startExtractTask(req: ExtractReq): Promise<ArchiveTask> {
  return request<ArchiveTask>("/api/fs/extract/tasks", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function getArchiveTask(taskId: string): Promise<ArchiveTask> {
  return request<ArchiveTask>(
    `/api/fs/archive-tasks/${encodeURIComponent(taskId)}`,
  );
}

export function cancelArchiveTask(taskId: string): Promise<ArchiveTask> {
  return request<ArchiveTask>(
    `/api/fs/archive-tasks/${encodeURIComponent(taskId)}/cancel`,
    { method: "POST" },
  );
}

export function moveFilesToTrash(req: TrashReq): Promise<TrashResp> {
  return request<TrashResp>("/api/fs/trash", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function listTrash(source: string): Promise<TrashListResp> {
  const query = new URLSearchParams({ source });
  return request<TrashListResp>(`/api/fs/trash?${query.toString()}`);
}

export function restoreTrashItem(
  source: string,
  id: string,
): Promise<RestoreResp> {
  return request<RestoreResp>("/api/fs/trash/restore", {
    method: "POST",
    body: JSON.stringify({ source, id }),
  });
}

export function deleteTrashItem(source: string, id: string): Promise<null> {
  return request<null>("/api/fs/trash/delete", {
    method: "POST",
    body: JSON.stringify({ source, id }),
  });
}

export function clearTrash(source: string): Promise<TrashClearResp> {
  return request<TrashClearResp>("/api/fs/trash/clear", {
    method: "POST",
    body: JSON.stringify({ source }),
  });
}

export function copyFiles(req: CopyReq): Promise<CopyResp> {
  return request<CopyResp>("/api/fs/copy", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function createTransfer(req: TransferReq): Promise<TransferCreateResp> {
  return request<TransferCreateResp>("/api/transfer", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function initDirectUpload(
  files: File[],
  targetSource: string,
  targetPath: string,
): Promise<UploadInitResp> {
  return request<UploadInitResp>("/api/transfer/upload/init", {
    method: "POST",
    body: JSON.stringify({
      toSource: targetSource,
      toPath: targetPath,
      overwrite: false,
      allowDirect: true,
      files: files.map((file) => ({
        relativePath: file.webkitRelativePath || file.name,
        size: file.size,
      })),
    }),
  });
}

function wait(milliseconds: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new ApiClientError(4001, "上传已取消"));
      return;
    }
    const timeout = window.setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, milliseconds);
    const onAbort = () => {
      window.clearTimeout(timeout);
      reject(new ApiClientError(4001, "上传已取消"));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

export class UploadPauseController {
  private paused = false;
  private waiters: (() => void)[] = [];
  private readonly onPaused?: () => void;

  constructor(onPaused?: () => void) {
    this.onPaused = onPaused;
  }

  get isPaused(): boolean {
    return this.paused;
  }

  pause(): void {
    this.paused = true;
  }

  resume(): void {
    this.paused = false;
    const waiters = this.waiters.splice(0);
    for (const wake of waiters) {
      wake();
    }
  }

  async waitIfPaused(signal?: AbortSignal): Promise<boolean> {
    if (!this.paused) {
      return false;
    }
    if (signal?.aborted) {
      throw new ApiClientError(4001, "上传已取消");
    }
    this.onPaused?.();
    return new Promise<boolean>((resolve, reject) => {
      const wake = () => {
        signal?.removeEventListener("abort", onAbort);
        resolve(true);
      };
      const onAbort = () => {
        const index = this.waiters.indexOf(wake);
        if (index >= 0) {
          this.waiters.splice(index, 1);
        }
        reject(new ApiClientError(4001, "上传已取消"));
      };
      this.waiters.push(wake);
      signal?.addEventListener("abort", onAbort, { once: true });
    });
  }
}

export interface ChunkUploadHooks {
  onProgress?: (doneBytes: number, totalBytes: number) => void;
  onRetry?: (attempt: number, maxAttempts: number, error: unknown) => void;
  onTask?: (task: TransferTask) => void;
  signal?: AbortSignal;
  pause?: UploadPauseController;
}

function directControl(
  uploadId: string,
  action: "renew" | "recover" | "cancel" | "complete",
  source: string,
): Promise<DirectUploadControlResp> {
  return request<DirectUploadControlResp>(
    `/api/transfer/direct/${encodeURIComponent(uploadId)}/${action}`,
    {
      method: "POST",
      body: JSON.stringify({ source }),
    },
  );
}

export function renewDirectUpload(
  uploadId: string,
  source: string,
): Promise<DirectUploadControlResp> {
  return directControl(uploadId, "renew", source);
}

export function recoverDirectUpload(
  uploadId: string,
  source: string,
): Promise<DirectUploadControlResp> {
  return directControl(uploadId, "recover", source);
}

export function cancelDirectUpload(
  uploadId: string,
  source: string,
): Promise<DirectUploadControlResp> {
  return directControl(uploadId, "cancel", source);
}

function completeDirectUpload(
  uploadId: string,
  source: string,
): Promise<DirectUploadControlResp> {
  return directControl(uploadId, "complete", source);
}

async function completeDirectUploadWithRetry(
  uploadId: string,
  source: string,
  signal?: AbortSignal,
): Promise<DirectUploadControlResp> {
  let lastError: unknown;
  for (let attempt = 0; attempt <= DIRECT_RETRY_DELAYS.length; attempt += 1) {
    if (signal?.aborted) {
      throw new ApiClientError(4001, "上传已取消");
    }
    try {
      return await completeDirectUpload(uploadId, source);
    } catch (error) {
      lastError = error;
      if (attempt >= DIRECT_RETRY_DELAYS.length) {
        break;
      }
      await wait(DIRECT_RETRY_DELAYS[attempt], signal);
    }
  }
  throw lastError;
}

function directTaskFromState(
  state: {
    taskId: string;
    status: TransferTask["status"];
    progress: number;
    totalBytes: number;
    doneBytes: number;
    speed: number;
    files: {
      relativePath: string;
      size: number;
      offset: number;
      error?: string;
    }[];
    startedAt: number | string;
    finishedAt?: number | string;
  },
): TransferTask {
  return {
    taskId: state.taskId,
    type: "upload",
    operation: "copy",
    status: state.status,
    progress: state.progress,
    totalBytes: state.totalBytes,
    doneBytes: state.doneBytes,
    speed: state.speed,
    items: state.files.map((file) => ({
      name: file.relativePath,
      status:
        state.status === "success" || file.offset >= file.size
          ? "success"
          : state.status === "failed"
            ? "failed"
            : "transferring",
      error: file.error,
    })),
    startedAt:
      typeof state.startedAt === "number"
        ? new Date(state.startedAt * 1000).toISOString()
        : state.startedAt,
    finishedAt:
      state.finishedAt == null
        ? undefined
        : typeof state.finishedAt === "number"
          ? new Date(state.finishedAt * 1000).toISOString()
          : state.finishedAt,
  };
}

function uploadSegments(item: {
  fileIndex: number;
  offset: number;
  length: number;
  segments?: DirectUploadSegment[];
}): DirectUploadSegment[] {
  return item.segments?.length
    ? item.segments
    : [
        {
          fileIndex: item.fileIndex,
          offset: item.offset,
          length: item.length,
        },
      ];
}

function sameSegments(
  left: DirectUploadSegment[],
  right: DirectUploadSegment[],
): boolean {
  return (
    left.length === right.length &&
    left.every(
      (segment, index) =>
        segment.fileIndex === right[index].fileIndex &&
        segment.offset === right[index].offset &&
        segment.length === right[index].length,
    )
  );
}

interface DirectPartState {
  taskId: string;
  status: TransferTask["status"];
  progress: number;
  totalBytes: number;
  doneBytes: number;
  speed: number;
  startedAt: number;
  finishedAt?: number;
  files: {
    relativePath: string;
    size: number;
    offset: number;
    error?: string;
  }[];
  partSha256?: string;
  ticket?: DirectUploadTicket | null;
}

function putDirectPart(
  agentUrl: string,
  ticket: DirectUploadTicket,
  chunk: Blob,
  confirmedBytes: number,
  onProgress?: (loadedBytes: number) => void,
  signal?: AbortSignal,
): Promise<DirectPartState> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new ApiClientError(4001, "上传已取消"));
      return;
    }
    const xhr = new XMLHttpRequest();
    const abort = () => xhr.abort();
    signal?.addEventListener("abort", abort, { once: true });
    const cleanup = () => signal?.removeEventListener("abort", abort);
    xhr.open("PUT", `${agentUrl}/v1/parts`);
    xhr.setRequestHeader("Authorization", `OpsDeck-Upload ${ticket.value}`);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (event) => {
      onProgress?.(Math.min(ticket.length, event.loaded));
    };
    xhr.onload = () => {
      cleanup();
      let payload: Partial<DirectPartState> & {
        ok?: boolean;
        message?: string;
        code?: string;
      };
      try {
        payload = JSON.parse(xhr.responseText) as typeof payload;
      } catch {
        reject(new ApiClientError(0, `直传失败（HTTP ${xhr.status}）`));
        return;
      }
      if (
        xhr.status < 200 ||
        xhr.status >= 300 ||
        payload.ok === false
      ) {
        reject(
          new ApiClientError(
            xhr.status === 401 || xhr.status === 409 ? 2003 : 0,
            payload.message || `直传失败（HTTP ${xhr.status}）`,
          ),
        );
        return;
      }
      resolve(payload as DirectPartState);
    };
    xhr.onerror = () => {
      cleanup();
      reject(new ApiClientError(0, "无法连接目标服务器上传端"));
    };
    xhr.onabort = () => {
      cleanup();
      reject(
        new ApiClientError(
          signal?.aborted ? 4001 : 0,
          signal?.aborted ? "上传已取消" : "目标上传连接已中断",
        ),
      );
    };
    xhr.send(chunk);
  });
}

const DIRECT_RETRY_DELAYS = [500, 1000, 2000, 4000, 8000];

export async function uploadDirectFiles(
  grant: DirectUploadGrant,
  uploadId: string,
  source: string,
  files: File[],
  taskId: string,
  hooks: ChunkUploadHooks = {},
): Promise<TransferTask> {
  let ticket: DirectUploadTicket | null = {
    value: grant.ticket,
    fileIndex: grant.fileIndex,
    offset: grant.offset,
    length: grant.length,
    expiresAt: grant.expiresAt,
    segments: uploadSegments(grant),
  };
  let doneBytes = 0;
  const totalBytes = files.reduce((total, item) => total + item.size, 0);
  const renewal = window.setInterval(
    () => {
      if (!hooks.signal?.aborted) {
        if (!hooks.pause?.isPaused) {
          void renewDirectUpload(uploadId, source).catch(() => undefined);
        }
      }
    },
    Math.max(5_000, Math.floor((grant.leaseSeconds * 1000) / 3)),
  );
  try {
    while (ticket) {
      if (hooks.signal?.aborted) {
        throw new ApiClientError(4001, "上传已取消");
      }
      const resumedAfterPause =
        (await hooks.pause?.waitIfPaused(hooks.signal)) ?? false;
      if (resumedAfterPause && ticket.expiresAt <= Date.now() / 1000) {
        const recovered = await recoverDirectUpload(uploadId, source);
        doneBytes = recovered.task.doneBytes;
        hooks.onTask?.(recovered.task);
        ticket = recovered.ticket ?? null;
        if (!ticket) {
          if (doneBytes < totalBytes) {
            throw new ApiClientError(0, "续租成功但未取得下一份分片凭证");
          }
          continue;
        }
      }
      const currentTicket = ticket;
      const ticketSegments = uploadSegments(currentTicket);
      const chunkParts = ticketSegments.map((segment) => {
        const file = files[segment.fileIndex];
        if (
          !file ||
          segment.length <= 0 ||
          segment.offset < 0 ||
          segment.offset + segment.length > file.size
        ) {
          throw new ApiClientError(0, "上传端返回了无效的文件分片");
        }
        return file.slice(
          segment.offset,
          segment.offset + segment.length,
        );
      });
      const chunk = new Blob(chunkParts);
      if (chunk.size !== currentTicket.length) {
        throw new ApiClientError(0, "上传端返回的分片长度不一致");
      }
      const digest = await sha256Hex(chunk);
      let finished = false;
      let recoveredToNextTicket = false;
      let attempt = 0;
      let state: DirectPartState | null = null;
      while (!finished) {
        try {
          state = await putDirectPart(
            grant.agentUrl,
            currentTicket,
            chunk,
            doneBytes,
            (loaded) =>
              hooks.onProgress?.(
                Math.min(totalBytes, doneBytes + loaded),
                totalBytes,
              ),
            hooks.signal,
          );
          if (state.partSha256 !== digest) {
            throw new ApiClientError(
              0,
              "服务器确认的分片摘要不一致，正在重新校验",
            );
          }
          finished = true;
        } catch (error) {
          if (
            hooks.signal?.aborted ||
            (error instanceof ApiClientError && error.code === 4001)
          ) {
            throw error;
          }
          if (attempt >= DIRECT_RETRY_DELAYS.length) {
            throw error;
          }
          hooks.onRetry?.(
            attempt + 1,
            DIRECT_RETRY_DELAYS.length,
            error,
          );
          await wait(DIRECT_RETRY_DELAYS[attempt], hooks.signal);
          await hooks.pause?.waitIfPaused(hooks.signal);
          attempt += 1;
          const recovered = await recoverDirectUpload(uploadId, source);
          const receipt = recovered.receipt;
          if (
            receipt &&
            sameSegments(
              uploadSegments(receipt),
              ticketSegments,
            ) &&
            receipt.sha256 !== digest
          ) {
            await cancelDirectUpload(uploadId, source).catch(
              () => undefined,
            );
            throw new ApiClientError(
              0,
              "服务器收到内容与浏览器发送内容不一致，上传已停止",
            );
          }
          doneBytes = recovered.task.doneBytes;
          hooks.onTask?.(recovered.task);
          const next = recovered.ticket;
          if (!next) {
            if (recovered.task.status === "failed") {
              throw new ApiClientError(0, "目标上传端已终止上传");
            }
            ticket = null;
            finished = true;
            recoveredToNextTicket = true;
            continue;
          }
          ticket = next;
          recoveredToNextTicket = true;
          break;
        }
      }
      if (recoveredToNextTicket) {
        continue;
      }
      if (!state) {
        continue;
      }
      doneBytes = state.doneBytes;
      const task = directTaskFromState(state);
      hooks.onTask?.(task);
      hooks.onProgress?.(doneBytes, state.totalBytes);
      ticket = state.ticket ?? null;
      if (!ticket && doneBytes < state.totalBytes) {
        const recovered = await recoverDirectUpload(uploadId, source);
        const receipt = recovered.receipt;
        if (
          receipt &&
            sameSegments(
              uploadSegments(receipt),
              ticketSegments,
            ) &&
          receipt.sha256 !== digest
        ) {
          await cancelDirectUpload(uploadId, source).catch(
            () => undefined,
          );
          throw new ApiClientError(
            0,
            "服务器收到内容与浏览器发送内容不一致，上传已停止",
          );
        }
        doneBytes = recovered.task.doneBytes;
        hooks.onTask?.(recovered.task);
        ticket = recovered.ticket ?? null;
        if (!ticket && doneBytes < state.totalBytes) {
          throw new ApiClientError(0, "续租成功但未取得下一份分片凭证");
        }
      }
    }
    const completed = await completeDirectUploadWithRetry(
      uploadId,
      source,
      hooks.signal,
    );
    return completed.task;
  } finally {
    window.clearInterval(renewal);
  }
}

export interface BrowserDownloadHandoff {
  filename: string;
  size: number;
  downloadId: string;
}

export async function downloadFiles(req: {
  source: string;
  path: string;
  names: string[];
  onProgress?: (doneBytes: number, totalBytes: number) => void;
}): Promise<BrowserDownloadHandoff> {
  const { onProgress, ...payload } = req;
  const grant = await request<DirectDownloadGrant>(
    "/api/transfer/download/init",
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
  );
  onProgress?.(0, grant.size);

  // A top-level form submission lets the browser stream the response
  // directly to its download manager. The one-time ticket stays in the
  // request body; the Agent exchanges it for a resumable HttpOnly cookie.
  const form = document.createElement("form");
  form.method = "POST";
  form.action = `${grant.agentUrl}/v1/download/session`;
  form.acceptCharset = "UTF-8";
  form.style.display = "none";
  for (const [name, value] of [
    ["ticket", grant.ticket],
    ["downloadId", grant.downloadId],
  ] as const) {
    const input = document.createElement("input");
    input.type = "hidden";
    input.name = name;
    input.value = value;
    form.append(input);
  }
  document.body.append(form);
  form.submit();
  window.setTimeout(() => form.remove(), 5_000);

  return {
    filename: grant.filename,
    size: grant.size,
    downloadId: grant.downloadId,
  };
}

export async function getDirectDownloadStatus(
  source: string,
  downloadId: string,
): Promise<DirectDownloadStatus> {
  const query = new URLSearchParams({ source });
  return request<DirectDownloadStatus>(
    `/api/transfer/download/${encodeURIComponent(downloadId)}?${query}`,
  );
}

export async function cancelDirectDownload(
  source: string,
  downloadId: string,
): Promise<DirectDownloadStatus> {
  return request<DirectDownloadStatus>(
    `/api/transfer/download/${encodeURIComponent(downloadId)}/cancel`,
    {
      method: "POST",
      body: JSON.stringify({ source }),
    },
  );
}

export function getTransfer(taskId: string): Promise<TransferTask> {
  return request<TransferTask>(
    `/api/transfer/${encodeURIComponent(taskId)}`,
  );
}

export function cancelTransfer(taskId: string): Promise<TransferTask> {
  return request<TransferTask>(
    `/api/transfer/${encodeURIComponent(taskId)}/cancel`,
    { method: "POST" },
  );
}

export function createExecBatch(req: ExecBatchReq): Promise<ExecCreateResp> {
  return request<ExecCreateResp>("/api/exec/batch", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export function getExecBatch(batchId: string): Promise<ExecBatchTask> {
  return request<ExecBatchTask>(
    `/api/exec/batch/${encodeURIComponent(batchId)}`,
  );
}

export function cancelExecBatch(batchId: string): Promise<ExecBatchTask> {
  return request<ExecBatchTask>(
    `/api/exec/batch/${encodeURIComponent(batchId)}/cancel`,
    { method: "POST" },
  );
}

export async function streamExecBatch(
  batchId: string,
  onUpdate?: (task: ExecBatchTask) => void,
  signal?: AbortSignal,
): Promise<ExecBatchTask> {
  const headers = new Headers();
  if (sessionId) {
    headers.set("Authorization", `Bearer ${sessionId}`);
  }
  const response = await fetch(
    `${API_BASE}/api/exec/batch/${encodeURIComponent(batchId)}/stream`,
    { headers, signal },
  );
  if (!response.ok) {
    let payload: ErrorPayload | null = null;
    try {
      payload = (await response.json()) as ErrorPayload;
    } catch {
      // Non-JSON error response falls through to status message.
    }
    const code = typeof payload?.code === "number" ? payload.code : 0;
    const message =
      (typeof payload?.message === "string" ? payload.message : "") ||
      ERROR_MESSAGES[code] ||
      `请求失败（HTTP ${response.status}）`;
    throw new ApiClientError(code, message);
  }
  if (!response.body) {
    let latest = await getExecBatch(batchId);
    onUpdate?.(latest);
    while (latest.status === "pending" || latest.status === "running") {
      await wait(300, signal);
      latest = await getExecBatch(batchId);
      onUpdate?.(latest);
    }
    return latest;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let latestTask: ExecBatchTask | null = null;

  const consumeBlock = (block: string) => {
    const dataLines = block
      .split(/\r?\n/)
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).trimStart());
    if (!dataLines.length) {
      return;
    }
    const parsed = JSON.parse(dataLines.join("\n")) as ExecBatchTask;
    latestTask = parsed;
    onUpdate?.(parsed);
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) {
      break;
    }
    buffer += decoder.decode(value, { stream: true });
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop() ?? "";
    for (const block of blocks) {
      consumeBlock(block);
    }
    if (
      latestTask &&
      (latestTask as ExecBatchTask).status !== "pending" &&
      (latestTask as ExecBatchTask).status !== "running"
    ) {
      await reader.cancel().catch(() => undefined);
      return latestTask;
    }
  }
  if (buffer.trim()) {
    consumeBlock(buffer);
  }
  return latestTask ?? getExecBatch(batchId);
}

export function createTerminalSocket(params: {
  terminalId: string;
  serverId: string;
  cwd: string;
  cols?: number;
  rows?: number;
}): WebSocket {
  if (!sessionId) {
    throw new ApiClientError(1002, "会话已过期");
  }
  const token = sessionId;
  const base = API_BASE
    ? new URL(API_BASE, window.location.href)
    : new URL(window.location.href);
  const protocol = base.protocol === "https:" ? "wss:" : "ws:";
  const query = new URLSearchParams({
    serverId: params.serverId,
    sessionId: params.terminalId,
    cwd: params.cwd,
    cols: String(params.cols ?? 100),
    rows: String(params.rows ?? 24),
  });
  const socket = new WebSocket(`${protocol}//${base.host}/ws/terminal?${query}`);
  socket.binaryType = "arraybuffer";
  socket.addEventListener(
    "open",
    () => {
      socket.send(JSON.stringify({ type: "auth", token }));
    },
    { once: true },
  );
  return socket;
}
