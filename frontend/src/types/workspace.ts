import type { UploadPauseController } from "../api/client";
import type { Entry, TransferOperation } from "./api";
import type { OperationLog } from "./ui";

export type PaneKey = "left" | "right";
export type PaneStatus = "idle" | "loading" | "ready" | "error";
export type FileViewMode = "list" | "grid";

export interface FilePanel {
  source: string;
  path: string;
  entries: Entry[];
  selected: Set<string>;
  status: PaneStatus;
  error: string;
}

export interface DropTarget {
  pane: PaneKey;
  operation: TransferOperation;
}

export interface Notice {
  kind: "success" | "error" | "info";
  text: string;
}

export interface ActiveTransferStatus {
  runId: string;
  action:
    | "upload"
    | "download"
    | "copy"
    | "move"
    | "compress"
    | "extract";
  label: string;
  doneBytes: number;
  totalBytes: number;
  startedAt: number;
  finishedAt?: number;
  status:
    | "uploading"
    | "retrying"
    | "pausing"
    | "paused"
    | "cancelling"
    | "success"
    | "failed"
    | "cancelled";
  message: string;
  uploadId?: string;
  downloadId?: string;
  taskId?: string;
  source?: string;
  remoteLocation?: string;
  filename?: string;
  refreshPanes?: TransferPaneRefresh[];
  route?: "direct" | "relay";
  routeReason?: string;
  stage?: "packing" | "transferring" | "unpacking";
  progress?: number;
}

export interface TransferPaneRefresh {
  pane: PaneKey;
  source: string;
  path: string;
}

export interface ActiveUploadRun {
  runId: string;
  uploadId: string;
  controller: AbortController;
  source: string;
  direct: boolean;
  pause: UploadPauseController;
}

export interface ActiveDownloadRun {
  runId: string;
  source: string;
  downloadId: string;
  filename: string;
  label: string;
  remoteLocation: string;
  stopping: boolean;
  finalized: boolean;
}

export interface DraggedFiles {
  pane: PaneKey;
  source: string;
  path: string;
  names: string[];
}

export type AddLogFn = (
  action: string,
  object: string,
  result: OperationLog["result"],
  message: string,
) => void;

export const SERVER_DRAG_TYPE = "application/x-opsdeck-server";
export const FILES_DRAG_TYPE = "application/x-opsdeck-files";
