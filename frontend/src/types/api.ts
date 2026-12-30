// 与 backend/app/schemas/*.py 一一对应，改动须同步

export type ServerStatus = "connected" | "connecting" | "failed" | "disconnected";
export type EntryType = "file" | "dir";
export type AuthType = "password" | "key";
export type AuthMode = "reuse" | "own";
export type TransferType =
  | "upload"
  | "download"
  | "server_copy"
  | "local_copy";
export type TransferOperation = "copy" | "move";
export type TransferStatus =
  | "queued"
  | "transferring"
  | "paused"
  | "success"
  | "failed"
  | "cancelled";

export interface ApiResponse<T> {
  code: number;
  message: string;
  data: T | null;
}

export interface FailedItem {
  name: string;
  error: string;
}

// ===================== 认证 =====================
export interface LoginReq {
  name: string;
  host: string;
  port: number;
  user: string;
  authType: AuthType;
  password?: string;
  privateKey?: string;
}

export interface ServerInfo {
  id: string;
  name: string;
  host: string;
  port: number;
  user: string;
  status: ServerStatus;
  isFixed: boolean;
}

export interface LoginResp {
  sessionId: string;
  server: ServerInfo;
}

// ===================== 服务器管理 =====================
export interface AddServerReq {
  name: string;
  host: string;
  port: number;
  user: string;
  authMode: AuthMode;
  password?: string;
  privateKey?: string;
  note?: string;
  saveAsFixed: boolean;
}

export interface AddServerResp {
  server: ServerInfo;
}

export interface TestServerReq {
  host: string;
  port: number;
  user: string;
  authMode: AuthMode;
  password?: string;
  privateKey?: string;
}

export interface TestServerResp {
  ok: boolean;
  durationMs: number;
  message: string;
}

export interface ServerItem {
  id: string;
  name: string;
  host: string;
  port: number;
  user: string;
  status: ServerStatus;
  isMain: boolean;
  isFixed: boolean;
  error?: string;
}

export interface ServerListResp {
  servers: ServerItem[];
}

export type HardwareSnapshotStatus =
  | "ok"
  | "partial"
  | "unsupported"
  | "error"
  | "disconnected";

export interface HardwareCpuInfo {
  model?: string;
  architecture?: string;
  physicalCores?: number;
  logicalCores?: number;
  usagePercent?: number;
}

export interface HardwareMemoryInfo {
  totalBytes: number;
  usedBytes: number;
  availableBytes: number;
}

export interface HardwareDiskSummary {
  totalBytes: number;
  usedBytes: number;
  availableBytes: number;
  usagePercent?: number;
}

export interface HardwareGpuInfo {
  index: number;
  name?: string;
  kind?: "integrated" | "discrete" | "unknown";
  pciAddress?: string;
  vendorId?: string;
  deviceId?: string;
  driver?: string;
  metricsStatus?: "live" | "needs_driver" | "unsupported" | "error";
  metricsSource?: string;
  metricsReason?: string;
  usagePercent?: number;
  memoryUsedBytes?: number;
  memoryTotalBytes?: number;
}

export interface HardwareDriverProvisioning {
  state:
    | "checking"
    | "installing"
    | "installed"
    | "restart_required"
    | "unsupported"
    | "error";
  message: string;
  packages: string[];
  updatedAt: number;
}

export interface ServerHardwareSnapshot {
  serverId: string;
  serverName: string;
  host: string;
  status: HardwareSnapshotStatus;
  collectedAt?: number;
  latencyMs: number;
  stale: boolean;
  cpu: HardwareCpuInfo;
  memory: HardwareMemoryInfo;
  diskSummary: HardwareDiskSummary;
  gpus: HardwareGpuInfo[];
  driverProvisioning?: HardwareDriverProvisioning;
  warnings: string[];
  error?: string;
}

// ===================== 文件 =====================
export interface Entry {
  name: string;
  type: EntryType;
  size?: number;
  mtime?: number;
  mode?: string;
}

export interface ListResp {
  path: string;
  entries: Entry[];
}

export interface MkdirReq {
  source: string;
  path: string;
  name: string;
}

export interface MkdirResp {
  path: string;
}

export interface DeleteReq {
  source: string;
  path: string;
  names: string[];
  recursive: boolean;
}

export interface DeleteResp {
  deleted: string[];
  failed: FailedItem[];
}

export interface RenameReq {
  source: string;
  path: string;
  name: string;
  newName: string;
}

export interface RenameResp {
  path: string;
}

export interface CompressReq {
  source: string;
  path: string;
  names: string[];
  archiveName: string;
}

export interface CompressResp {
  path: string;
}

export interface ExtractReq {
  source: string;
  path: string;
  name: string;
  destination: string;
  outputName?: string;
}

export interface ExtractResp {
  destination: string;
}

export type ArchiveTaskStatus =
  | "queued"
  | "running"
  | "cancelling"
  | "success"
  | "failed"
  | "cancelled";

export interface ArchiveTask {
  taskId: string;
  kind: "compress" | "extract";
  status: ArchiveTaskStatus;
  stage:
    | "queued"
    | "scanning"
    | "compressing"
    | "extracting"
    | "finalizing"
    | "finished";
  progress: number;
  doneBytes: number;
  totalBytes: number;
  outputPath?: string;
  message: string;
  startedAt: number;
  finishedAt?: number;
}

export interface TrashReq {
  source: string;
  path: string;
  names: string[];
}

export interface TrashResp {
  trashed: string[];
  failed: FailedItem[];
}

export interface TrashEntry {
  id: string;
  name: string;
  originalPath: string;
  deletedAt: number;
  type: EntryType;
}

export interface TrashListResp {
  entries: TrashEntry[];
}

export interface RestoreResp {
  path: string;
}

export interface TrashClearResp {
  deleted: number;
}

export interface CopyReq {
  source: string;
  fromPath: string;
  toPath: string;
  names: string[];
  overwrite: boolean;
}

export interface CopyResp {
  copied: string[];
  failed: FailedItem[];
}

// ===================== 传输 =====================
export interface TransferEndpoint {
  source: string;
  path?: string;
  paths?: string[];
  files?: string[];
  dir?: string;
}

export interface TransferReq {
  type: TransferType;
  from: TransferEndpoint;
  to: TransferEndpoint;
  operation: TransferOperation;
  overwrite: boolean;
}

export interface TransferCreateResp {
  taskId: string;
}

export interface UploadInitFile {
  relativePath: string;
  size: number;
}

export interface UploadInitReq {
  toSource: string;
  toPath: string;
  files: UploadInitFile[];
  overwrite: boolean;
  allowDirect?: boolean;
}

export interface UploadInitResp {
  uploadId: string;
  taskId: string;
  totalBytes: number;
  direct?: DirectUploadGrant;
}

export interface DirectUploadGrant {
  agentUrl: string;
  ticket: string;
  fileIndex: number;
  offset: number;
  length: number;
  expiresAt: number;
  leaseSeconds: number;
  ticketSeconds: number;
  partBytes: number;
  segments?: DirectUploadSegment[];
}

export interface DirectUploadSegment {
  fileIndex: number;
  offset: number;
  length: number;
}

export interface DirectDownloadGrant {
  agentUrl: string;
  ticket: string;
  filename: string;
  size: number;
  expiresAt: number;
  downloadId: string;
}

export type DirectDownloadStateName =
  | "ready"
  | "transferring"
  | "success"
  | "cancelled"
  | "expired";

export interface DirectDownloadStatus {
  downloadId: string;
  filename: string;
  status: DirectDownloadStateName;
  doneBytes: number;
  totalBytes: number;
  expiresAt: number;
}

export interface DirectUploadTicket {
  value: string;
  fileIndex: number;
  offset: number;
  length: number;
  expiresAt: number;
  segments?: DirectUploadSegment[];
}

export interface DirectUploadControlResp {
  task: TransferTask;
  ticket?: {
    value: string;
    expiresAt: number;
    fileIndex: number;
    offset: number;
    length: number;
    segments?: DirectUploadSegment[];
  };
  receipt?: {
    fileIndex: number;
    offset: number;
    length: number;
    sha256: string;
    segments?: DirectUploadSegment[];
  };
}

export interface TransferItem {
  name: string;
  status: TransferStatus;
  error?: string;
}

export interface TransferTask {
  taskId: string;
  type: TransferType;
  operation: TransferOperation;
  status: TransferStatus;
  route?: "direct" | "relay";
  routeReason?: string;
  stage?: "packing" | "transferring" | "unpacking";
  progress: number;
  totalBytes: number;
  doneBytes: number;
  speed: number;
  items: TransferItem[];
  startedAt: string;
  finishedAt?: string;
}

// ===================== 批量执行 =====================
export type ExecMode = "cmd" | "script";
export type ExecBatchStatus = "pending" | "running" | "finished" | "cancelled";
export type ExecServerStatus =
  | "pending"
  | "running"
  | "success"
  | "failed"
  | "timeout"
  | "cancelled";
export type ExecScriptStatus = ExecServerStatus;

export interface ExecTargetReq {
  serverId: string;
  terminalId: string;
}

export interface ExecScriptReq {
  name: string;
  content: string;
}

export interface ExecBatchReq {
  targets: ExecTargetReq[];
  mode: ExecMode;
  cmd?: string;
  scripts?: ExecScriptReq[];
  timeoutSec: number;
}

export interface ExecCreateResp {
  batchId: string;
}

export interface ExecScriptResult {
  index: number;
  name: string;
  status: ExecScriptStatus;
  exitCode?: number;
  startedAt?: string;
  finishedAt?: string;
}

export interface ExecServerResult {
  serverId: string;
  terminalId: string;
  status: ExecServerStatus;
  exitCode?: number;
  scripts: ExecScriptResult[];
  error?: string;
  startedAt?: string;
  finishedAt?: string;
}

export interface ExecBatchTask {
  batchId: string;
  status: ExecBatchStatus;
  results: ExecServerResult[];
  startedAt: string;
  finishedAt?: string;
}

// ===================== 错误码 =====================
export const ErrorCode = {
  OK: 0,
  AUTH_FAILED: 1001,
  SESSION_EXPIRED: 1002,
  SSH_TIMEOUT: 2001,
  SSH_REFUSED: 2002,
  SERVER_NOT_CONNECTED: 2003,
  SERVER_ALREADY_EXISTS: 2004,
  PATH_NOT_FOUND: 3001,
  PATH_INVALID: 3002,
  PERMISSION_DENIED: 3003,
  DIR_NOT_EMPTY: 3004,
  TASK_CANCELLED: 4001,
  TASK_TIMEOUT: 4002,
  INTERNAL_ERROR: 5001,
  SERVICE_BUSY: 5002,
} as const;

export const ERROR_MESSAGES: Record<number, string> = {
  [ErrorCode.AUTH_FAILED]: "认证失败",
  [ErrorCode.SESSION_EXPIRED]: "会话已过期",
  [ErrorCode.SSH_TIMEOUT]: "连接超时",
  [ErrorCode.SSH_REFUSED]: "连接被拒绝",
  [ErrorCode.SERVER_NOT_CONNECTED]: "目标服务器未连接",
  [ErrorCode.SERVER_ALREADY_EXISTS]: "服务器已存在",
  [ErrorCode.PATH_NOT_FOUND]: "路径不存在",
  [ErrorCode.PATH_INVALID]: "路径非法",
  [ErrorCode.PERMISSION_DENIED]: "权限不足",
  [ErrorCode.DIR_NOT_EMPTY]: "目录非空",
  [ErrorCode.TASK_CANCELLED]: "任务已取消",
  [ErrorCode.TASK_TIMEOUT]: "任务超时",
  [ErrorCode.INTERNAL_ERROR]: "服务器内部错误",
  [ErrorCode.SERVICE_BUSY]: "服务繁忙",
};
