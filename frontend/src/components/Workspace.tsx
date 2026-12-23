import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type DragEvent,
  type KeyboardEvent as ReactKeyboardEvent,
  type MouseEvent,
} from "react";
import {
  ApiClientError,
  type ChunkUploadHooks,
  cancelArchiveTask,
  cancelDirectUpload,
  cancelTransfer,
  createTransfer,
  downloadFiles,
  getArchiveTask,
  getTransfer,
  initChunkedUpload,
  listFiles,
  makeDirectory,
  moveFilesToTrash,
  renameFile,
  startCompressTask,
  startExtractTask,
  uploadDirectFiles,
  UploadPauseController,
} from "../api/client";
import type {
  ArchiveTask,
  Entry,
  LoginResp,
  ServerInfo,
  ServerItem,
  TransferOperation,
  TransferReq,
  TransferTask,
} from "../types/api";
import type {
  BatchRequest,
  OperationLog,
  TerminalServerRequest,
} from "../types/ui";
import { formatServerLabel } from "../utils/serverLabel";
import { AddServerModal } from "./AddServerModal";
import {
  FileContextMenu,
  type ContextMenuItem,
} from "./FileContextMenu";
import { ExtractZipModal } from "./ExtractZipModal";
import { MkdirModal } from "./MkdirModal";
import { Modal } from "./Modal";
import { ScriptModal } from "./ScriptModal";
import { TerminalDock } from "./TerminalDock";
import { TextActionModal } from "./TextActionModal";
import { TransferModal } from "./TransferModal";
import { TrashModal } from "./TrashModal";
import { UploadModal } from "./UploadModal";

interface WorkspaceProps {
  session: LoginResp;
  servers: ServerItem[];
  loading: boolean;
  loadError: string;
  onRefresh: () => Promise<void>;
  onLogout: () => Promise<void>;
  onServerAdded: (server: ServerInfo) => void;
  onReconnect: (serverId: string) => void;
}

type PaneKey = "left" | "right";
type PaneStatus = "idle" | "loading" | "ready" | "error";
type FileViewMode = "list" | "grid";

interface FilePanel {
  source: string;
  path: string;
  entries: Entry[];
  selected: Set<string>;
  status: PaneStatus;
  error: string;
}

interface TransferDialog {
  type: "upload" | "download";
  sourcePane: PaneKey;
  targetSource: string;
  targetPath: string;
}

interface DropTarget {
  pane: PaneKey;
  operation: TransferOperation;
}

interface UploadDefaults {
  source: string;
  path: string;
}

interface Notice {
  kind: "success" | "error" | "info";
  text: string;
}

interface FileMenuState {
  pane: PaneKey;
  x: number;
  y: number;
  names: string[];
  blank: boolean;
}

interface TextFileAction {
  kind: "rename" | "compress";
  pane: PaneKey;
  names: string[];
}

interface ExtractDialog {
  pane: PaneKey;
  name: string;
}

interface ActiveUploadStatus {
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
  taskId?: string;
  route?: "direct" | "relay";
  routeReason?: string;
  stage?: "packing" | "transferring" | "unpacking";
  progress?: number;
}

interface ActiveUploadRun {
  runId: string;
  uploadId: string;
  controller: AbortController;
  source: string;
  direct: boolean;
  pause: UploadPauseController;
}

function isTransferActive(task: ActiveUploadStatus): boolean {
  return (
    task.status === "uploading" ||
    task.status === "retrying" ||
    task.status === "pausing" ||
    task.status === "paused" ||
    task.status === "cancelling"
  );
}

function isTransferTerminal(task: ActiveUploadStatus): boolean {
  return (
    task.status === "success" ||
    task.status === "failed" ||
    task.status === "cancelled"
  );
}

function transferPercent(task: ActiveUploadStatus): number {
  if (typeof task.progress === "number") {
    return Math.min(100, Math.max(0, Math.round(task.progress)));
  }
  if (task.totalBytes > 0) {
    return Math.min(
      100,
      Math.max(0, Math.round(task.doneBytes / task.totalBytes * 100)),
    );
  }
  return task.status === "success" ? 100 : 0;
}

function formatDuration(milliseconds: number, roundUp = false): string {
  const totalSeconds = Math.max(
    0,
    roundUp
      ? Math.ceil(milliseconds / 1000)
      : Math.floor(milliseconds / 1000),
  );
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const twoDigits = (value: number) => String(value).padStart(2, "0");
  return hours > 0
    ? `${hours}:${twoDigits(minutes)}:${twoDigits(seconds)}`
    : `${twoDigits(minutes)}:${twoDigits(seconds)}`;
}

function transferElapsedMilliseconds(
  task: ActiveUploadStatus,
  now: number,
): number {
  return Math.max(0, (task.finishedAt ?? now) - task.startedAt);
}

function transferElapsedText(task: ActiveUploadStatus, now: number): string {
  return formatDuration(transferElapsedMilliseconds(task, now));
}

function transferRemainingText(
  task: ActiveUploadStatus,
  now: number,
): string {
  const remainingMilliseconds = transferRemainingMilliseconds(task, now);
  return remainingMilliseconds === null
    ? transferRemainingPlaceholder(task)
    : formatDuration(remainingMilliseconds, true);
}

function transferRemainingMilliseconds(
  task: ActiveUploadStatus,
  now: number,
): number | null {
  if (isTransferTerminal(task)) {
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
  const elapsedMilliseconds = Math.max(
    1000,
    transferElapsedMilliseconds(task, now),
  );
  return elapsedMilliseconds * remainingBytes / task.doneBytes;
}

function transferRemainingPlaceholder(task: ActiveUploadStatus): string {
  if (isTransferTerminal(task)) {
    return task.status === "success" ? "00:00" : "--:--";
  }
  if (task.status === "paused") {
    return "--:--";
  }
  return "计算中";
}

function transferStatusText(task: ActiveUploadStatus): string {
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
  return {
    uploading: task.action === "move" ? "正在移动" : "正在复制",
    retrying: task.action === "move" ? "正在移动" : "正在复制",
    pausing: task.action === "move" ? "正在移动" : "正在复制",
    paused: task.action === "move" ? "正在移动" : "正在复制",
    cancelling: task.action === "move" ? "正在停止移动" : "正在停止复制",
    success: task.action === "move" ? "移动完成" : "复制完成",
    failed: task.action === "move" ? "移动失败" : "复制失败",
    cancelled: task.action === "move" ? "移动已停止" : "复制已停止",
  }[task.status];
}

function transferRouteText(task: ActiveUploadStatus): string {
  if (!task.route) {
    return "";
  }
  if (task.route === "direct") {
    return "直连 rsync";
  }
  return `中转 SFTP${
    task.routeReason ? `（${task.routeReason}）` : ""
  }`;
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

interface DraggedFiles {
  pane: PaneKey;
  source: string;
  path: string;
  names: string[];
}

interface StoredLayout {
  activePane: PaneKey;
  bottomCollapsed: boolean;
}

const SERVER_DRAG_TYPE = "application/x-opsdeck-server";
const FILES_DRAG_TYPE = "application/x-opsdeck-files";
const LAYOUT_KEY = "opsdeck-layout";
const FILE_VIEW_KEY = "opsdeck-file-view";

const statusText = {
  connected: "● 已连接",
  connecting: "⟳ 连接中",
  failed: "× 连接失败",
  disconnected: "○ 已断开",
} as const;

const statusClass = {
  connected: "ok",
  connecting: "warn",
  failed: "err",
  disconnected: "warn",
} as const;

function createPanel(source: string, path = "/"): FilePanel {
  return {
    source,
    path,
    entries: [],
    selected: new Set(),
    status: "idle",
    error: "",
  };
}

function readFileViews(): Record<PaneKey, FileViewMode> {
  try {
    const raw = window.localStorage.getItem(FILE_VIEW_KEY);
    if (!raw) {
      return { left: "list", right: "list" };
    }
    const value = JSON.parse(raw) as Partial<
      Record<PaneKey, FileViewMode>
    >;
    return {
      left: value.left === "grid" ? "grid" : "list",
      right: value.right === "grid" ? "grid" : "list",
    };
  } catch {
    return { left: "list", right: "list" };
  }
}

function EntryIcon({ type }: { type: Entry["type"] }) {
  if (type === "dir") {
    return (
      <svg
        aria-hidden="true"
        className="entry-icon folder"
        viewBox="0 0 48 48"
      >
        <path d="M4 11.5A4.5 4.5 0 0 1 8.5 7h11l4.7 5H39.5A4.5 4.5 0 0 1 44 16.5v20a4.5 4.5 0 0 1-4.5 4.5h-31A4.5 4.5 0 0 1 4 36.5z" />
        <path className="entry-icon-highlight" d="M4 17h40v19.5a4.5 4.5 0 0 1-4.5 4.5h-31A4.5 4.5 0 0 1 4 36.5z" />
      </svg>
    );
  }
  return (
    <svg
      aria-hidden="true"
      className="entry-icon file"
      viewBox="0 0 48 48"
    >
      <path d="M10 5h19l11 11v27H10z" />
      <path className="entry-icon-fold" d="M29 5v11h11" />
      <path className="entry-icon-line" d="M17 25h16M17 31h16M17 37h10" />
    </svg>
  );
}

function ListViewIcon() {
  return (
    <svg aria-hidden="true" viewBox="0 0 16 16">
      <path d="M2.5 3.5h1M6 3.5h7.5M2.5 8h1M6 8h7.5M2.5 12.5h1M6 12.5h7.5" />
    </svg>
  );
}

function GridViewIcon() {
  return (
    <svg aria-hidden="true" viewBox="0 0 16 16">
      <rect x="2" y="2" width="4.5" height="4.5" rx=".5" />
      <rect x="9.5" y="2" width="4.5" height="4.5" rx=".5" />
      <rect x="2" y="9.5" width="4.5" height="4.5" rx=".5" />
      <rect x="9.5" y="9.5" width="4.5" height="4.5" rx=".5" />
    </svg>
  );
}

function joinPath(base: string, name: string): string {
  return base === "/" ? `/${name}` : `${base.replace(/\/$/, "")}/${name}`;
}

function parentPath(path: string): string {
  if (path === "/") {
    return "/";
  }
  const parts = path.split("/").filter(Boolean);
  parts.pop();
  return parts.length ? `/${parts.join("/")}` : "/";
}

function formatSize(size?: number): string {
  if (size == null) {
    return "";
  }
  if (size < 1024) {
    return `${size} B`;
  }
  if (size < 1024 * 1024) {
    return `${(size / 1024).toFixed(1)} KB`;
  }
  if (size < 1024 * 1024 * 1024) {
    return `${(size / 1024 / 1024).toFixed(1)} MB`;
  }
  return `${(size / 1024 / 1024 / 1024).toFixed(1)} GB`;
}

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

function currentTime(): string {
  return new Date().toTimeString().slice(0, 8);
}

function readLayout(): StoredLayout {
  try {
    const raw = window.localStorage.getItem(LAYOUT_KEY);
    if (!raw) {
      throw new Error("no saved layout");
    }
    const value = JSON.parse(raw) as Partial<StoredLayout>;
    return {
      activePane: value.activePane === "left" ? "left" : "right",
      bottomCollapsed:
        typeof value.bottomCollapsed === "boolean"
          ? value.bottomCollapsed
          : true,
    };
  } catch {
    return { activePane: "right", bottomCollapsed: true };
  }
}

export function Workspace({
  session,
  servers,
  loading,
  loadError,
  onRefresh,
  onLogout,
  onServerAdded,
  onReconnect,
}: WorkspaceProps) {
  const [initialLayout] = useState(readLayout);
  const [panels, setPanels] = useState<Record<PaneKey, FilePanel>>({
    left: createPanel(session.server.id),
    right: createPanel(session.server.id),
  });
  const [activePane, setActivePane] = useState<PaneKey>(
    initialLayout.activePane,
  );
  const [bottomCollapsed, setBottomCollapsed] = useState(
    initialLayout.bottomCollapsed,
  );
  const [fileViews, setFileViews] = useState(readFileViews);
  const [dropTarget, setDropTarget] = useState<DropTarget | null>(null);
  const [addOpen, setAddOpen] = useState(false);
  const [logoutOpen, setLogoutOpen] = useState(false);
  const [logoutError, setLogoutError] = useState("");
  const [mkdirPane, setMkdirPane] = useState<PaneKey | null>(null);
  const [fileMenu, setFileMenu] = useState<FileMenuState | null>(null);
  const [textFileAction, setTextFileAction] =
    useState<TextFileAction | null>(null);
  const [extractDialog, setExtractDialog] =
    useState<ExtractDialog | null>(null);
  const [trashOpen, setTrashOpen] = useState(false);
  const [transferDialog, setTransferDialog] =
    useState<TransferDialog | null>(null);
  const [uploadDefaults, setUploadDefaults] =
    useState<UploadDefaults | null>(null);
  const [activeTransfers, setActiveTransfers] = useState<ActiveUploadStatus[]>(
    [],
  );
  const [transferClock, setTransferClock] = useState(() => Date.now());
  const hasActiveTransfers = activeTransfers.some(isTransferActive);
  useEffect(() => {
    if (!hasActiveTransfers) {
      return;
    }
    const timer = window.setInterval(() => {
      setTransferClock(Date.now());
    }, 1000);
    return () => window.clearInterval(timer);
  }, [hasActiveTransfers]);
  useEffect(() => {
    window.localStorage.setItem(FILE_VIEW_KEY, JSON.stringify(fileViews));
  }, [fileViews]);
  const [transferHistoryOpen, setTransferHistoryOpen] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [scriptOpen, setScriptOpen] = useState(false);
  const [batchRequest, setBatchRequest] = useState<BatchRequest | null>(null);
  const [terminalServerRequest, setTerminalServerRequest] =
    useState<TerminalServerRequest | null>(null);
  const [logs, setLogs] = useState<OperationLog[]>([
    {
      id: "initial-connection",
      time: currentTime(),
      action: "连接",
      object: session.server.name,
      from: `${session.server.user}@${session.server.host}:${session.server.port}`,
      result: "success",
      message: "主服务器连接成功",
    },
  ]);
  const loadSequence = useRef<Record<PaneKey, number>>({
    left: 0,
    right: 0,
  });
  const transferSequence = useRef(0);
  const stoppingTransferIds = useRef(new Set<string>());
  const activeUploadRuns = useRef(new Map<string, ActiveUploadRun>());
  const panelsRef = useRef(panels);

  useEffect(() => {
    panelsRef.current = panels;
  }, [panels]);

  const updateTransferStatus = useCallback(
    (runId: string, next: Partial<ActiveUploadStatus>) => {
      setActiveTransfers((current) =>
        current.map((task) =>
          task.runId === runId
            ? (() => {
                const updated: ActiveUploadStatus = { ...task, ...next };
                if (
                  isTransferTerminal(updated) &&
                  !isTransferTerminal(task)
                ) {
                  updated.finishedAt = Date.now();
                }
                return updated;
              })()
            : task,
        ),
      );
    },
    [],
  );

  const addTransferStatus = useCallback((status: ActiveUploadStatus) => {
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

  const addLog = useCallback(
    (
      action: string,
      object: string,
      result: OperationLog["result"],
      message: string,
    ) => {
      setLogs((current) =>
        [
          {
            id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
            time: currentTime(),
            action,
            object,
            result,
            message,
          },
          ...current,
        ].slice(0, 120),
      );
    },
    [],
  );

  const connectedServers = useMemo(
    () => servers.filter((server) => server.status === "connected"),
    [servers],
  );

  const serverName = useCallback(
    (source: string) => {
      return (
        servers.find((server) => server.id === source)?.name ??
        (session.server.id === source ? session.server.name : source)
      );
    },
    [servers, session.server.id, session.server.name],
  );

  const loadPane = useCallback(
    async (key: PaneKey, source: string, path: string) => {
      const sequence = ++loadSequence.current[key];
      setFileMenu(null);
      setPanels((current) => ({
        ...current,
        [key]: {
          ...current[key],
          source,
          path,
          status: "loading",
          error: "",
        },
      }));

      try {
        const result = await listFiles(source, path);
        if (loadSequence.current[key] !== sequence) {
          return;
        }
        setPanels((current) => ({
          ...current,
          [key]: {
            ...current[key],
            source,
            path: result.path,
            entries: result.entries,
            selected: new Set(),
            status: "ready",
            error: "",
          },
        }));
      } catch (error) {
        if (loadSequence.current[key] !== sequence) {
          return;
        }
        setPanels((current) => ({
          ...current,
          [key]: {
            ...current[key],
            source,
            path,
            status: "error",
            error: errorText(error, "目录加载失败"),
          },
        }));
      }
    },
    [],
  );

  useEffect(() => {
    void loadPane("left", session.server.id, "/");
    void loadPane("right", session.server.id, "/");
  }, [loadPane, session.server.id]);

  const changeSource = (key: PaneKey, source: string) => {
    setActivePane(key);
    setTerminalServerRequest({ serverId: source, nonce: Date.now() });
    setPanels((current) => ({
      ...current,
      [key]: createPanel(source),
    }));
    void loadPane(key, source, "/");
  };

  const navigate = (key: PaneKey, path: string) => {
    const panel = panels[key];
    void loadPane(key, panel.source, path);
  };

  const refreshPane = (key: PaneKey) => {
    const panel = panels[key];
    void loadPane(key, panel.source, panel.path);
  };

  const toggleSelection = (
    key: PaneKey,
    name: string,
    additive: boolean,
  ) => {
    setPanels((current) => {
      const panel = current[key];
      const selected = additive ? new Set(panel.selected) : new Set<string>();
      if (additive && selected.has(name)) {
        selected.delete(name);
      } else {
        selected.add(name);
      }
      return {
        ...current,
        [key]: { ...panel, selected },
      };
    });
  };

  const handleFileClick = (
    event: MouseEvent<HTMLDivElement>,
    key: PaneKey,
    entry: Entry,
  ) => {
    setActivePane(key);
    toggleSelection(key, entry.name, event.ctrlKey || event.metaKey);
  };

  const handleFileDoubleClick = (key: PaneKey, entry: Entry) => {
    if (entry.type === "dir") {
      navigate(key, joinPath(panels[key].path, entry.name));
    }
  };

  const showFileMenu = (
    key: PaneKey,
    entry: Entry,
    x: number,
    y: number,
  ) => {
    const panel = panels[key];
    const names =
      panel.selected.has(entry.name) && panel.selected.size > 0
        ? [...panel.selected]
        : [entry.name];
    if (!panel.selected.has(entry.name)) {
      toggleSelection(key, entry.name, false);
    }
    setActivePane(key);
    setFileMenu({
      pane: key,
      x,
      y,
      names,
      blank: false,
    });
  };

  const openFileMenu = (
    event: MouseEvent<HTMLDivElement>,
    key: PaneKey,
    entry: Entry,
  ) => {
    event.preventDefault();
    event.stopPropagation();
    const bounds = event.currentTarget.getBoundingClientRect();
    showFileMenu(
      key,
      entry,
      event.clientX || bounds.left + 18,
      event.clientY || bounds.top + 18,
    );
  };

  const openPaneMenu = (
    event: MouseEvent<HTMLDivElement>,
    key: PaneKey,
  ) => {
    if ((event.target as Element).closest(".file-row")) {
      return;
    }
    event.preventDefault();
    setActivePane(key);
    setPanels((current) => ({
      ...current,
      [key]: { ...current[key], selected: new Set() },
    }));
    setFileMenu({
      pane: key,
      x: event.clientX,
      y: event.clientY,
      names: [],
      blank: true,
    });
  };

  const openFileMenuFromKeyboard = (
    event: ReactKeyboardEvent<HTMLDivElement>,
    key: PaneKey,
    entry: Entry,
  ) => {
    if (
      event.key !== "ContextMenu" &&
      !(event.shiftKey && event.key === "F10")
    ) {
      return;
    }
    event.preventDefault();
    const bounds = event.currentTarget.getBoundingClientRect();
    showFileMenu(
      key,
      entry,
      bounds.left + 22,
      bounds.top + 18,
    );
  };

  const handleFileDragStart = (
    event: DragEvent<HTMLDivElement>,
    key: PaneKey,
    name: string,
  ) => {
    const panel = panels[key];
    const names =
      panel.selected.has(name) && panel.selected.size > 0
        ? [...panel.selected]
        : [name];
    const payload: DraggedFiles = {
      pane: key,
      source: panel.source,
      path: panel.path,
      names,
    };
    event.dataTransfer.effectAllowed = "copyMove";
    event.dataTransfer.setData(FILES_DRAG_TYPE, JSON.stringify(payload));
    event.dataTransfer.setData("text/plain", names.join(", "));
  };

  const handleServerClick = (server: ServerItem) => {
    if (server.status !== "connected") {
      setNotice({ kind: "error", text: `${server.name} 当前未连接` });
      return;
    }
    changeSource(activePane, server.id);
  };

  const waitForTask = async (
    taskId: string,
    onTask?: (task: TransferTask) => void,
  ): Promise<TransferTask> => {
    while (true) {
      const task = await getTransfer(taskId);
      onTask?.(task);
      if (
        task.status === "success" ||
        task.status === "failed" ||
        task.status === "cancelled"
      ) {
        return task;
      }
      await new Promise((resolve) => window.setTimeout(resolve, 200));
    }
  };

  const waitForArchiveTask = async (
    taskId: string,
    onTask?: (task: ArchiveTask) => void,
  ): Promise<ArchiveTask> => {
    while (true) {
      const task = await getArchiveTask(taskId);
      onTask?.(task);
      if (
        task.status === "success" ||
        task.status === "failed" ||
        task.status === "cancelled"
      ) {
        return task;
      }
      await new Promise((resolve) => window.setTimeout(resolve, 200));
    }
  };

  const transferAction = (task: TransferTask): string => {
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
    const from = panels[sourcePane];
    const destination = `${serverName(targetSource)}:${targetPath}`;
    const itemLabel =
      names.length === 1
        ? names[0]
        : `${names[0]} 等 ${names.length} 项`;
    const label = `${itemLabel} · ${serverName(from.source)} → ${serverName(targetSource)}`;
    const runId = `transfer-${++transferSequence.current}`;
    const baseStatus: ActiveUploadStatus = {
      runId,
      action: actionKey,
      label,
      doneBytes: 0,
      totalBytes: 0,
      startedAt: Date.now(),
      status: "uploading",
      message: "正在准备传输",
    };
    addTransferStatus(baseStatus);
    const updateStatus = (next: Partial<ActiveUploadStatus>) => {
      updateTransferStatus(runId, next);
    };
    let logged = false;
    try {
      const created = await createTransfer(req);
      updateStatus({ taskId: created.taskId });
      const task = await waitForTask(created.taskId, (nextTask) => {
        const terminal =
          nextTask.status === "success" ||
          nextTask.status === "failed" ||
          nextTask.status === "cancelled";
        updateStatus({
          status:
            nextTask.status === "cancelled"
              ? "cancelled"
              : stoppingTransferIds.current.has(created.taskId) &&
                  !terminal
                ? "cancelling"
                : nextTask.status === "failed"
              ? "failed"
              : nextTask.status === "success"
                ? "success"
                : "uploading",
          doneBytes: nextTask.doneBytes,
          totalBytes: nextTask.totalBytes,
          route: nextTask.route,
          routeReason: nextTask.routeReason,
          stage: nextTask.stage,
          message:
            nextTask.status === "queued"
              ? "正在准备传输"
              : nextTask.status === "transferring"
                ? stoppingTransferIds.current.has(created.taskId)
                  ? "正在停止传输…"
                  : nextTask.stage === "packing"
                    ? "正在源服务器打包压缩…"
                    : nextTask.stage === "transferring"
                      ? nextTask.route === "direct"
                        ? "正在直连传输压缩包…"
                        : ""
                      : nextTask.stage === "unpacking"
                        ? "正在目标服务器解压…"
                        : ""
                : nextTask.status === "cancelled"
                  ? "传输已停止"
                  : `${action}${nextTask.status === "success" ? "完成" : "失败"}`,
        });
      });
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
        throw new Error(
          failedItems[0]?.error ?? "传输任务未成功完成",
        );
      }
    } catch (error) {
      const message = errorText(error, "传输失败");
      updateStatus({
        status: "failed",
        message,
      });
      if (!logged) {
        addLog(
          action,
          names.join("、"),
          "failed",
          `${serverName(from.source)}:${from.path} → ${destination}；${message}`,
        );
      }
      setNotice({
        kind: "error",
        text: message,
      });
      throw error;
    }
  };

  const transferBetweenPanels = async (
    fromPane: PaneKey,
    targetPane: PaneKey,
    names: string[],
    operation: TransferOperation,
  ) => {
    if (fromPane === targetPane || names.length === 0) {
      return;
    }
    const from = panels[fromPane];
    const target = panels[targetPane];

    const req: TransferReq = {
      type: "server_copy",
      from: {
        source: from.source,
        path: from.path,
        paths: names,
      },
      to: { source: target.source, path: target.path },
      operation,
      overwrite: false,
    };

    try {
      await enqueueTransfer(
        req,
        names,
        fromPane,
        targetPane,
        target.source,
        target.path,
      );
    } catch (error) {
      setNotice({
        kind: "error",
        text: errorText(error, "创建传输任务失败"),
      });
    }
  };

  const handlePaneDrop = (
    event: DragEvent<HTMLDivElement>,
    targetPane: PaneKey,
  ) => {
    event.preventDefault();
    setDropTarget(null);

    const serverId = event.dataTransfer.getData(SERVER_DRAG_TYPE);
    if (serverId) {
      const server = servers.find((item) => item.id === serverId);
      if (server?.status === "connected") {
        changeSource(targetPane, server.id);
      } else {
        setNotice({ kind: "error", text: "目标服务器未连接" });
      }
      return;
    }

    const raw = event.dataTransfer.getData(FILES_DRAG_TYPE);
    if (!raw) {
      return;
    }
    try {
      const dragged = JSON.parse(raw) as DraggedFiles;
      const operation: TransferOperation = event.shiftKey ? "move" : "copy";
      void transferBetweenPanels(
        dragged.pane,
        targetPane,
        dragged.names,
        operation,
      );
    } catch {
      setNotice({ kind: "error", text: "无法识别拖拽内容" });
    }
  };

  const openUpload = () => {
    const active = panels[activePane];
    const otherKey: PaneKey = activePane === "left" ? "right" : "left";
    const other = panels[otherKey];
    const targetPanel =
      connectedServers.some((server) => server.id === active.source)
        ? active
        : connectedServers.some((server) => server.id === other.source)
          ? other
          : null;
    const targetServer =
      connectedServers.find((server) => server.id === targetPanel?.source) ??
      connectedServers[0];
    if (!targetServer) {
      setNotice({ kind: "error", text: "没有已连接的服务器" });
      return;
    }
    setUploadDefaults({
      source: targetServer.id,
      path: targetPanel?.source === targetServer.id ? targetPanel.path : "/",
    });
  };

  const openDownload = () => {
    const candidateKeys: PaneKey[] = [
      activePane,
      activePane === "left" ? "right" : "left",
    ];
    const sourceKey = candidateKeys.find(
      (key) => panels[key].selected.size > 0,
    );
    if (!sourceKey) {
      setNotice({ kind: "error", text: "请先在服务器面板选中要下载的文件" });
      return;
    }
    setTransferDialog({
      type: "download",
      sourcePane: sourceKey,
      targetSource: "local",
      targetPath: "/",
    });
  };

  const confirmTransfer = async (
    targetSource: string,
    targetPath: string,
    onProgress?: (doneBytes: number, totalBytes: number) => void,
  ) => {
    if (!transferDialog) {
      return;
    }
    const sourcePane = transferDialog.sourcePane;
    const source = panels[sourcePane];
    const names = [...source.selected];
    const itemLabel =
      names.length === 1 ? names[0] : `${names[0]} 等 ${names.length} 项`;
    const label = `${itemLabel} · ${serverName(source.source)} → 浏览器`;
    const runId = `transfer-${++transferSequence.current}`;
    const baseStatus: ActiveUploadStatus = {
      runId,
      action: "download",
      label,
      doneBytes: 0,
      totalBytes: 0,
      startedAt: Date.now(),
      status: "uploading",
      message: "正在准备下载",
    };
    addTransferStatus(baseStatus);
    const updateStatus = (next: Partial<ActiveUploadStatus>) => {
      updateTransferStatus(runId, next);
    };
    let lastDoneBytes = 0;
    let lastTotalBytes = 0;
    void targetSource;
    void targetPath;
    try {
      const downloaded = await downloadFiles({
        source: source.source,
        path: source.path,
        names,
        onProgress: (doneBytes, totalBytes) => {
          lastDoneBytes = doneBytes;
          lastTotalBytes = totalBytes;
          updateStatus({
            status: "uploading",
            doneBytes,
            totalBytes,
            message: "",
          });
          onProgress?.(doneBytes, totalBytes);
        },
      });
      const url = URL.createObjectURL(downloaded.blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = downloaded.filename;
      anchor.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      updateStatus({
        status: "success",
        doneBytes: downloaded.blob.size,
        totalBytes: lastTotalBytes || downloaded.blob.size,
        message: "下载完成",
      });
      addLog(
        "下载",
        label,
        "success",
        `${serverName(source.source)}:${source.path} → 浏览器下载`,
      );
      setNotice({ kind: "success", text: `下载完成：${downloaded.filename}` });
    } catch (error) {
      const message = errorText(error, "下载失败");
      updateStatus({
        status: "failed",
        doneBytes: lastDoneBytes,
        totalBytes: lastTotalBytes,
        message,
      });
      addLog(
        "下载",
        label,
        "failed",
        `${serverName(source.source)}:${source.path}；${message}`,
      );
      setNotice({ kind: "error", text: message });
      throw error;
    }
  };

  const confirmUpload = async (
    targetSource: string,
    targetPath: string,
    files: File[],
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
    const baseStatus: ActiveUploadStatus = {
      runId,
      action: "upload",
      label,
      doneBytes: 0,
      totalBytes: initialTotal,
      startedAt: Date.now(),
      status: "uploading",
      message: "正在准备上传",
    };
    addTransferStatus(baseStatus);
    const updateStatus = (next: Partial<ActiveUploadStatus>) => {
      updateTransferStatus(runId, next);
    };
    const pause = new UploadPauseController(() => {
      updateStatus({
        status: "paused",
        message: "上传已暂停，可随时继续",
      });
    });
    const targetPane = (
      Object.entries(panels) as [PaneKey, FilePanel][]
    ).find(([, panel]) => panel.source === targetSource)?.[0];

    const controller = new AbortController();
    let uploadId = "";
    let logged = false;
    try {
      const initialized = await initChunkedUpload(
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
      const failures = task.items.filter(
        (item) => item.status !== "success",
      );
      const success = task.status === "success";
      addLog(
        transferAction(task),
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
      setNotice({
        kind: "success",
        text: `上传完成：${label}`,
      });
    } catch (error) {
      if (
        controller.signal.aborted ||
        (error instanceof ApiClientError && error.code === 4001)
      ) {
        updateStatus({
          status: "cancelled",
          message: "上传已停止",
        });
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
      updateStatus({
        status: "failed",
        message,
      });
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
      activeTransfers.find((task) => task.runId === runId)?.label ??
      "上传文件";
    run.controller.abort();
    updateTransferStatus(runId, {
      status: "cancelled",
      message: "正在停止上传…",
    });

    try {
      const task = (
        await cancelDirectUpload(run.uploadId, run.source)
      ).task;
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
      updateTransferStatus(runId, {
        status: "uploading",
        message: "",
      });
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
      updateTransferStatus(runId, {
        status: "uploading",
        message: "",
      });
      setNotice({ kind: "error", text: message });
    }
  };

  const createDirectory = async (pane: PaneKey, name: string) => {
    const panel = panels[pane];
    await makeDirectory({
      source: panel.source,
      path: panel.path,
      name,
    });
    await loadPane(pane, panel.source, panel.path);
    setNotice({ kind: "success", text: `目录 ${name} 创建成功` });
    addLog(
      "新建目录",
      name,
      "success",
      `${serverName(panel.source)}:${panel.path}`,
    );
  };

  const moveToRecycleBin = async (pane: PaneKey, names: string[]) => {
    const panel = panels[pane];
    const result = await moveFilesToTrash({
      source: panel.source,
      path: panel.path,
      names,
    });
    await loadPane(pane, panel.source, panel.path);
    const failedText = result.failed.length
      ? `，${result.failed.map((item) => `${item.name}：${item.error}`).join("；")}`
      : "";
    setNotice({
      kind: result.failed.length ? "error" : "success",
      text: `已移到回收站 ${result.trashed.length} 项${failedText}`,
    });
    addLog(
      "删除",
      names.join("、"),
      result.failed.length ? "failed" : "success",
      `已移到 ${serverName(panel.source)} 回收站 · ${panel.path}${failedText}`,
    );
  };

  const renameSelected = async (action: TextFileAction, newName: string) => {
    const panel = panels[action.pane];
    const name = action.names[0];
    await renameFile({
      source: panel.source,
      path: panel.path,
      name,
      newName,
    });
    await loadPane(action.pane, panel.source, panel.path);
    setNotice({ kind: "success", text: `已将 ${name} 重命名为 ${newName}` });
    addLog(
      "重命名",
      name,
      "success",
      `${serverName(panel.source)}:${panel.path} → ${newName}`,
    );
  };

  const compressSelected = async (
    action: TextFileAction,
    archiveName: string,
  ) => {
    const panel = panels[action.pane];
    const itemLabel =
      action.names.length === 1
        ? action.names[0]
        : `${action.names[0]} 等 ${action.names.length} 项`;
    const runId = `compress-${++transferSequence.current}`;
    addTransferStatus({
      runId,
      action: "compress",
      label: `${itemLabel} → ${archiveName}`,
      doneBytes: 0,
      totalBytes: 0,
      startedAt: Date.now(),
      status: "uploading",
      message: "正在准备压缩，可继续操作页面",
    });

    void (async () => {
      try {
        const created = await startCompressTask({
          source: panel.source,
          path: panel.path,
          names: action.names,
          archiveName,
        });
        updateTransferStatus(runId, {
          taskId: created.taskId,
          progress: created.progress,
          doneBytes: created.doneBytes,
          totalBytes: created.totalBytes,
          message: created.message,
        });
        const task = await waitForArchiveTask(created.taskId, (nextTask) => {
          updateTransferStatus(runId, {
            status:
              nextTask.status === "queued" || nextTask.status === "running"
                ? "uploading"
                : nextTask.status,
            progress: nextTask.progress,
            doneBytes: nextTask.doneBytes,
            totalBytes: nextTask.totalBytes,
            message: nextTask.message,
          });
        });
        if (task.status === "success" || task.status === "cancelled") {
          const visiblePanel = panelsRef.current[action.pane];
          if (
            visiblePanel.source === panel.source &&
            visiblePanel.path === panel.path
          ) {
            await loadPane(action.pane, panel.source, panel.path);
          }
        }
        if (task.status === "success") {
          setNotice({
            kind: "success",
            text: `已创建压缩包 ${task.outputPath ?? archiveName}`,
          });
          addLog(
            "压缩",
            action.names.join("、"),
            "success",
            `${serverName(panel.source)}:${panel.path} → ${
              task.outputPath ?? archiveName
            }`,
          );
        } else if (task.status === "cancelled") {
          setNotice({
            kind: "info",
            text: task.outputPath
              ? `${task.message}：${task.outputPath}`
              : task.message,
          });
          addLog(
            "停止压缩",
            action.names.join("、"),
            "info",
            `${serverName(panel.source)}:${panel.path}；${task.message}${
              task.outputPath ? ` ${task.outputPath}` : ""
            }`,
          );
        } else {
          setNotice({ kind: "error", text: task.message });
          addLog(
            "压缩",
            action.names.join("、"),
            "failed",
            `${serverName(panel.source)}:${panel.path} → ${archiveName}；${task.message}`,
          );
        }
      } catch (error) {
        const message = errorText(error, "压缩失败");
        updateTransferStatus(runId, {
          status: "failed",
          message,
        });
        setNotice({ kind: "error", text: message });
        addLog(
          "压缩",
          action.names.join("、"),
          "failed",
          `${serverName(panel.source)}:${panel.path} → ${archiveName}；${message}`,
        );
      }
    })();
  };

  const extractSelected = async (
    outputName: string,
    destination: string,
  ) => {
    if (!extractDialog) {
      return;
    }
    const panel = panels[extractDialog.pane];
    const archiveName = extractDialog.name;
    const outputPath =
      destination === "/"
        ? `/${outputName}`
        : `${destination.replace(/\/+$/, "")}/${outputName}`;
    const runId = `extract-${++transferSequence.current}`;
    addTransferStatus({
      runId,
      action: "extract",
      label: `${archiveName} → ${outputPath}`,
      doneBytes: 0,
      totalBytes: 0,
      progress: 0,
      startedAt: Date.now(),
      status: "uploading",
      message: "正在准备解压，可继续操作页面",
    });

    void (async () => {
      try {
        const created = await startExtractTask({
          source: panel.source,
          path: panel.path,
          name: archiveName,
          destination,
          outputName,
        });
        updateTransferStatus(runId, {
          taskId: created.taskId,
          progress: created.progress,
          doneBytes: created.doneBytes,
          totalBytes: created.totalBytes,
          message: created.message,
        });
        const task = await waitForArchiveTask(created.taskId, (nextTask) => {
          updateTransferStatus(runId, {
            status:
              nextTask.status === "queued" || nextTask.status === "running"
                ? "uploading"
                : nextTask.status,
            progress: nextTask.progress,
            doneBytes: nextTask.doneBytes,
            totalBytes: nextTask.totalBytes,
            message: nextTask.message,
          });
        });
        if (task.status === "success" || task.status === "cancelled") {
          const visiblePanel = panelsRef.current[extractDialog.pane];
          if (
            visiblePanel.source === panel.source &&
            visiblePanel.path === panel.path
          ) {
            await loadPane(
              extractDialog.pane,
              panel.source,
              panel.path,
            );
          }
        }
        if (task.status === "success") {
          setNotice({
            kind: "success",
            text: `已将 ${archiveName} 解压到 ${
              task.outputPath ?? outputPath
            }`,
          });
          addLog(
            "解压",
            archiveName,
            "success",
            `${serverName(panel.source)}:${archiveName} → ${
              task.outputPath ?? outputPath
            }`,
          );
        } else if (task.status === "cancelled") {
          setNotice({
            kind: "info",
            text: task.outputPath
              ? `${task.message}：${task.outputPath}`
              : task.message,
          });
          addLog(
            "停止解压",
            archiveName,
            "info",
            `${serverName(panel.source)}:${archiveName}；${task.message}${
              task.outputPath ? ` ${task.outputPath}` : ""
            }`,
          );
        } else {
          setNotice({ kind: "error", text: task.message });
          addLog(
            "解压",
            archiveName,
            "failed",
            `${serverName(panel.source)}:${archiveName} → ${
              task.outputPath ?? outputPath
            }；${task.message}`,
          );
        }
      } catch (error) {
        const message = errorText(error, "解压失败");
        updateTransferStatus(runId, {
          status: "failed",
          message,
        });
        setNotice({ kind: "error", text: message });
        addLog(
          "解压",
          archiveName,
          "failed",
          `${serverName(panel.source)}:${archiveName} → ${outputPath}；${message}`,
        );
      }
    })();
  };

  const handleLogout = async () => {
    setLogoutError("");
    try {
      await onLogout();
    } catch (error) {
      setLogoutError(errorText(error, "注销失败"));
    }
  };

  const refreshAllServerStates = async () => {
    await onRefresh();
    addLog("刷新", "服务器列表", "success", "已重新获取服务器状态");
  };

  const saveLayout = () => {
    const layout: StoredLayout = {
      activePane,
      bottomCollapsed,
    };
    window.localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout));
    setNotice({ kind: "success", text: "当前布局已保存到本机" });
    addLog("保存布局", "面板与终端布局", "success", "已保存到本地");
  };

  const runBatch = (request: BatchRequest) => {
    setBottomCollapsed(false);
    setBatchRequest(request);
  };

  const activePanel = panels[activePane];
  const selectedNames = [...activePanel.selected];
  const transferSource = transferDialog
    ? panels[transferDialog.sourcePane]
    : null;
  const runningTransfers = activeTransfers.filter(isTransferActive);
  const transferHistory = activeTransfers
    .filter(isTransferTerminal)
    .sort((left, right) => (right.finishedAt ?? 0) - (left.finishedAt ?? 0));
  const failedTransferCount = transferHistory.filter(
    (task) => task.status === "failed",
  ).length;
  const fileMenuItems: ContextMenuItem[] = fileMenu
    ? (() => {
        const menuPanel = panels[fileMenu.pane];
        if (fileMenu.blank) {
          return [
            {
              id: "mkdir",
              label: "新建目录…",
              onSelect: () => setMkdirPane(fileMenu.pane),
            },
            {
              id: "refresh",
              label: "刷新",
              onSelect: () => refreshPane(fileMenu.pane),
            },
          ];
        }
        const selectedEntries = menuPanel.entries.filter((entry) =>
          fileMenu.names.includes(entry.name),
        );
        const onlyEntry =
          selectedEntries.length === 1 ? selectedEntries[0] : null;
        const items: ContextMenuItem[] = [];
        if (onlyEntry?.type === "dir") {
          items.push({
            id: "open",
            label: "打开",
            onSelect: () =>
              navigate(
                fileMenu.pane,
                joinPath(menuPanel.path, onlyEntry.name),
              ),
          });
        }
        if (onlyEntry) {
          items.push({
            id: "rename",
            label: "重命名…",
            onSelect: () =>
              setTextFileAction({
                kind: "rename",
                pane: fileMenu.pane,
                names: [onlyEntry.name],
              }),
          });
        }
        if (onlyEntry?.type === "file" && /\.zip$/i.test(onlyEntry.name)) {
          items.push({
            id: "extract",
            label: "解压…",
            onSelect: () =>
              setExtractDialog({
                pane: fileMenu.pane,
                name: onlyEntry.name,
              }),
          });
        }
        if (selectedEntries.length) {
          items.push({
            id: "compress",
            label: "压缩为 ZIP…",
            separatorBefore: Boolean(onlyEntry),
            onSelect: () =>
              setTextFileAction({
                kind: "compress",
                pane: fileMenu.pane,
                names: selectedEntries.map((entry) => entry.name),
              }),
          });
        }
        items.push({
          id: "delete",
          label: "删除",
          separatorBefore: true,
          onSelect: () =>
            void moveToRecycleBin(fileMenu.pane, fileMenu.names),
        });
        return items;
      })()
    : [];
  const mkdirPanel = mkdirPane ? panels[mkdirPane] : null;
  const textActionPanel = textFileAction
    ? panels[textFileAction.pane]
    : null;
  const extractPanel = extractDialog ? panels[extractDialog.pane] : null;
  const textActionEntry =
    textFileAction?.kind === "compress"
      ? textActionPanel?.entries.find(
          (entry) => entry.name === textFileAction.names[0],
        )
      : undefined;
  const compressDefaultName =
    textFileAction?.kind === "compress"
      ? textFileAction.names.length === 1
        ? `${
            textActionEntry?.type === "dir"
              ? textFileAction.names[0]
              : (() => {
                  const name = textFileAction.names[0];
                  const dot = name.lastIndexOf(".");
                  return dot > 0 ? name.slice(0, dot) : name;
                })()
          }.zip`
        : "archive.zip"
      : "";

  return (
    <div className="app">
      <header className="topbar">
        <div className="logo">OpsDeck · 轻量运维工作台</div>
        <div className="conn">
          <span>
            {session.server.user}@{session.server.host}:{session.server.port}
          </span>
          <span className="dot ok" />
          已连接
        </div>
        <div className="pool">
          连接池 {connectedServers.length}/{servers.length || 1}
        </div>
        <div className="spacer" />
        <button className="btn" type="button" onClick={() => setScriptOpen(true)}>
          执行脚本
        </button>
        <button className="btn" type="button" onClick={saveLayout}>
          保存布局
        </button>
        <button
          className="btn danger"
          type="button"
          onClick={() => setLogoutOpen(true)}
        >
          注销
        </button>
      </header>

      <div className="main">
        <aside className="sidebar">
          <div className="side-head">
            <span>服务器 ({servers.length})</span>
            <div className="side-actions">
              <button
                className="icon-btn"
                type="button"
                title="添加服务器"
                onClick={() => setAddOpen(true)}
              >
                ＋
              </button>
              <button
                className="icon-btn"
                type="button"
                title="刷新服务器列表"
                onClick={() => void refreshAllServerStates()}
                disabled={loading}
              >
                ⟳
              </button>
            </div>
          </div>

          <div className="server-list">
            {loadError && <div className="sidebar-error">{loadError}</div>}
            {servers.map((server) => (
              <div
                className={`server-item ${
                  activePanel.source === server.id ? "selected" : ""
                }`}
                key={server.id}
                role="button"
                tabIndex={0}
                draggable={server.status === "connected"}
                onClick={() => handleServerClick(server)}
                onKeyDown={(event) => {
                  if (event.target !== event.currentTarget) {
                    return;
                  }
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    handleServerClick(server);
                  }
                }}
                onDragStart={(event) => {
                  event.dataTransfer.effectAllowed = "copy";
                  event.dataTransfer.setData(SERVER_DRAG_TYPE, server.id);
                  event.dataTransfer.setData("text/plain", server.name);
                }}
              >
                <div className="s-name">
                  <span className={`dot ${statusClass[server.status]}`} />
                  {server.name}
                  {server.isMain && <span className="tag">主</span>}
                  {server.isFixed && (
                    <span className="tag fixed">固定</span>
                  )}
                  {!server.isMain && !server.isFixed && (
                    <span className="tag temporary">临时</span>
                  )}
                </div>
                <div className="s-meta">
                  {server.host} · {server.user}
                </div>
                <div
                  className={`s-status ${server.status}`}
                  title={server.error}
                >
                  {statusText[server.status]}
                  {server.status === "failed" && (
                    <button
                      className="server-retry"
                      type="button"
                      onClick={(event) => {
                        event.stopPropagation();
                        onReconnect(server.id);
                        addLog(
                          "重连",
                          server.name,
                          "info",
                          `${server.host}:${server.port}`,
                        );
                      }}
                    >
                      重试
                    </button>
                  )}
                </div>
              </div>
            ))}
            {!servers.length && !loading && (
              <div className="empty">服务器列表为空</div>
            )}
          </div>
        </aside>

        <section className="workspace">
          <div className="fm-head">
            <span className="fm-title">文件管理</span>
            <div className="fm-actions">
              <button
                className="btn"
                type="button"
                onClick={openUpload}
              >
                ↑ 上传
              </button>
              <button
                className="btn"
                type="button"
                onClick={openDownload}
              >
                ↓ 下载
              </button>
              <button
                className="btn"
                type="button"
                onClick={() => setMkdirPane(activePane)}
              >
                新建目录
              </button>
              <button
                className="btn"
                type="button"
                disabled={!selectedNames.length}
                title={
                  selectedNames.length
                    ? "将选中项目移到回收站"
                    : "请先在激活的文件栏中选择项目"
                }
                onClick={() =>
                  void moveToRecycleBin(activePane, selectedNames)
                }
              >
                删除
              </button>
              <button
                className="btn"
                type="button"
                disabled={selectedNames.length !== 1}
                title={
                  selectedNames.length === 1
                    ? "重命名选中的项目"
                    : selectedNames.length > 1
                      ? "重命名一次只能选择一个项目"
                      : "请先在激活的文件栏中选择一个项目"
                }
                onClick={() =>
                  setTextFileAction({
                    kind: "rename",
                    pane: activePane,
                    names: [selectedNames[0]],
                  })
                }
              >
                重命名
              </button>
              <button
                className="btn"
                type="button"
                aria-haspopup="dialog"
                onClick={() => setTrashOpen(true)}
              >
                回收站
              </button>
              <button
                className={`btn transfer-history-btn ${
                  failedTransferCount ? "has-failure" : ""
                }`}
                type="button"
                aria-haspopup="dialog"
                onClick={() => setTransferHistoryOpen(true)}
              >
                传输记录
                {transferHistory.length > 0 && (
                  <span className="transfer-history-count">
                    {transferHistory.length}
                  </span>
                )}
              </button>
            </div>
            <div className="active-hint">
              当前操作：
              <b>
                {activePane === "left" ? "左面板" : "右面板"} ·{" "}
                {selectedNames.length
                  ? `${selectedNames.length} 项已选`
                  : "未选择"}
              </b>
            </div>
          </div>

          {notice && (
            <div className={`operation-banner ${notice.kind}`}>
              <span>{notice.text}</span>
              <button
                className="icon-btn"
                type="button"
                onClick={() => setNotice(null)}
              >
                ×
              </button>
            </div>
          )}
          {fileMenu && (
            <FileContextMenu
              x={fileMenu.x}
              y={fileMenu.y}
              items={fileMenuItems}
              label={
                fileMenu.blank ? "目录操作" : `${fileMenu.names.join("、")} 操作`
              }
              onClose={() => setFileMenu(null)}
            />
          )}

          <div className="panes">
            {(["left", "right"] as const).map((key) => {
              const panel = panels[key];
              return (
                <div
                  className={[
                    "pane",
                    key,
                    activePane === key ? "active" : "",
                    dropTarget?.pane === key ? "drop-hover" : "",
                  ]
                    .filter(Boolean)
                    .join(" ")}
                  key={key}
                  onClick={() => setActivePane(key)}
                  onKeyDown={(event) => {
                    if (
                      event.altKey &&
                      event.key === "ArrowUp" &&
                      panel.path !== "/"
                    ) {
                      event.preventDefault();
                      navigate(key, parentPath(panel.path));
                    }
                  }}
                  onDragOver={(event) => {
                    event.preventDefault();
                    if (
                      !event.dataTransfer.types.includes(FILES_DRAG_TYPE)
                    ) {
                      setDropTarget(null);
                      return;
                    }
                    const operation: TransferOperation = event.shiftKey
                      ? "move"
                      : "copy";
                    event.dataTransfer.dropEffect = operation;
                    setDropTarget({ pane: key, operation });
                  }}
                  onDragLeave={(event) => {
                    const next = event.relatedTarget;
                    if (!(next instanceof Node) || !event.currentTarget.contains(next)) {
                      setDropTarget(null);
                    }
                  }}
                  onDrop={(event) => handlePaneDrop(event, key)}
                >
                  <div className="pane-head">
                    <select
                      className="src-select"
                      value={panel.source}
                      onChange={(event) =>
                        changeSource(key, event.target.value)
                      }
                      onClick={(event) => event.stopPropagation()}
                    >
                      {servers.map((server) => (
                        <option
                          key={server.id}
                          value={server.id}
                          disabled={server.status !== "connected"}
                        >
                          {formatServerLabel(server)}
                          {server.status !== "connected" ? "（未连接）" : ""}
                        </option>
                      ))}
                    </select>
                    <button
                      className="icon-btn pane-up"
                      type="button"
                      title="上级目录（Alt+↑）"
                      aria-label="上级目录"
                      disabled={panel.path === "/"}
                      onClick={() => navigate(key, parentPath(panel.path))}
                    >
                      <svg
                        aria-hidden="true"
                        className="pane-up-icon"
                        viewBox="0 0 24 24"
                      >
                        <path d="M12 20V5M5 12l7-7 7 7" />
                      </svg>
                    </button>
                    <span className="pane-path" title={panel.path}>
                      {panel.path}
                    </span>
                    <div
                      className="file-view-switch"
                      role="group"
                      aria-label={`${serverName(panel.source)} 文件查看方式`}
                    >
                      <button
                        className={`icon-btn ${
                          fileViews[key] === "list" ? "active" : ""
                        }`}
                        type="button"
                        title="列表查看"
                        aria-label="列表查看"
                        aria-pressed={fileViews[key] === "list"}
                        onClick={() =>
                          setFileViews((current) => ({
                            ...current,
                            [key]: "list",
                          }))
                        }
                      >
                        <ListViewIcon />
                      </button>
                      <button
                        className={`icon-btn ${
                          fileViews[key] === "grid" ? "active" : ""
                        }`}
                        type="button"
                        title="平铺查看"
                        aria-label="平铺查看"
                        aria-pressed={fileViews[key] === "grid"}
                        onClick={() =>
                          setFileViews((current) => ({
                            ...current,
                            [key]: "grid",
                          }))
                        }
                      >
                        <GridViewIcon />
                      </button>
                    </div>
                    <button
                      className="icon-btn pane-refresh"
                      type="button"
                      title="刷新"
                      onClick={(event) => {
                        event.stopPropagation();
                        refreshPane(key);
                      }}
                    >
                      ⟳
                    </button>
                  </div>

                  <div
                    className={`pane-body file-view-${fileViews[key]}`}
                    role={panel.status === "ready" ? "list" : undefined}
                    onContextMenu={(event) => openPaneMenu(event, key)}
                  >
                    {panel.status === "loading" && (
                      <div className="pane-state">
                        <span>⟳</span>正在读取目录…
                      </div>
                    )}
                    {panel.status === "error" && (
                      <div className="pane-state error">
                        <strong>目录加载失败</strong>
                        <span>{panel.error}</span>
                        <button
                          className="btn"
                          type="button"
                          onClick={() => refreshPane(key)}
                        >
                          重试
                        </button>
                      </div>
                    )}
                    {panel.status === "ready" && (
                      <>
                        {panel.entries.map((entry) => (
                          <div
                            className={`file-row ${
                              panel.selected.has(entry.name) ? "sel" : ""
                            }`}
                            key={entry.name}
                            title={`${entry.name}\n${entry.mode}`}
                            role="listitem"
                            tabIndex={0}
                            aria-selected={panel.selected.has(entry.name)}
                            draggable
                            onDragStart={(event) =>
                              handleFileDragStart(event, key, entry.name)
                            }
                            onClick={(event) =>
                              handleFileClick(event, key, entry)
                            }
                            onDoubleClick={() =>
                              handleFileDoubleClick(key, entry)
                            }
                            onContextMenu={(event) =>
                              openFileMenu(event, key, entry)
                            }
                            onKeyDown={(event) =>
                              openFileMenuFromKeyboard(event, key, entry)
                            }
                          >
                            <span className="ico">
                              <EntryIcon type={entry.type} />
                            </span>
                            <span className="fname">{entry.name}</span>
                            <span className="fsize">
                              {entry.type === "dir" ? "目录" : formatSize(entry.size)}
                            </span>
                          </div>
                        ))}
                        {!panel.entries.length && (
                          <div className="empty">目录为空</div>
                        )}
                      </>
                    )}
                    {panel.status === "idle" && (
                      <div className="empty">等待加载</div>
                    )}
                  </div>
                {dropTarget?.pane === key && (
                  <div className="drop-indicator">
                    {dropTarget.operation === "move" ? "移动到" : "复制到"}{" "}
                    {serverName(panel.source)}:{panel.path}
                  </div>
                )}
                </div>
              );
            })}
          </div>

          {runningTransfers.length > 0 && (
            <div className="file-tree-transfer-list">
              {runningTransfers.map((task) => {
                const percent = transferPercent(task);
                const archiveTask =
                  task.action === "compress" || task.action === "extract";
                const elapsedText = transferElapsedText(
                  task,
                  transferClock,
                );
                const remainingText = transferRemainingText(
                  task,
                  transferClock,
                );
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
                const canStopServer =
                  (task.action === "move" || task.action === "copy") &&
                  Boolean(task.taskId) &&
                  cancellable;
                const canStopArchive =
                  archiveTask &&
                  Boolean(task.taskId) &&
                  cancellable;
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
                        {formatSize(task.doneBytes)} /{" "}
                        {formatSize(task.totalBytes)} · {percent}%
                      </span>
                    )}
                    {archiveTask ? (
                      <span className="upload-status-time">
                        已耗时 {elapsedText} · 预计还需 {remainingText}
                      </span>
                    ) : (
                      <>
                        <span className="upload-status-time">
                          已耗时 {elapsedText} · 预计剩余 {remainingText}
                        </span>
                      </>
                    )}
                    {task.message && (
                      <span className="upload-status-message">
                        {task.message}
                      </span>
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
                        onClick={() => toggleUploadPause(task.runId)}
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
                        onClick={() => void stopUpload(task.runId)}
                      >
                        停止上传
                      </button>
                    )}
                    {canStopServer && (
                      <button
                        className="btn upload-stop-btn"
                        type="button"
                        onClick={() =>
                          void stopServerTransfer(task.runId, task.taskId)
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
                          void stopArchiveTask(task.runId, task.taskId)
                        }
                      >
                        {task.action === "compress"
                          ? "停止压缩"
                          : "停止解压"}
                      </button>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </section>
      </div>

      <TerminalDock
        session={session}
        servers={servers}
        logs={logs}
        bottomCollapsed={bottomCollapsed}
        onToggleCollapse={() => setBottomCollapsed((collapsed) => !collapsed)}
        onLog={addLog}
        batchRequest={batchRequest}
        serverRequest={terminalServerRequest}
      />

      {addOpen && (
        <AddServerModal
          onClose={() => setAddOpen(false)}
          onAdded={(server) => {
            onServerAdded(server);
            addLog(
              "添加服务器",
              server.name,
              "success",
              `${server.host}:${server.port} · 连接中`,
            );
            setAddOpen(false);
          }}
        />
      )}

      {scriptOpen && (
        <ScriptModal
          servers={servers}
          onClose={() => setScriptOpen(false)}
          onRun={runBatch}
        />
      )}

      {mkdirPane && mkdirPanel && (
        <MkdirModal
          location={`${serverName(mkdirPanel.source)}:${mkdirPanel.path}`}
          onClose={() => setMkdirPane(null)}
          onConfirm={(name) => createDirectory(mkdirPane, name)}
        />
      )}

      {textFileAction && textActionPanel && (
        <TextActionModal
          key={`${textFileAction.kind}-${textFileAction.pane}-${textFileAction.names.join(",")}`}
          title={
            textFileAction.kind === "rename"
              ? "重命名"
              : "压缩为 ZIP"
          }
          description={`位置：${serverName(textActionPanel.source)}:${textActionPanel.path} · 已选 ${textFileAction.names.length} 项`}
          label={
            textFileAction.kind === "rename" ? "新名称" : "压缩包名称"
          }
          initialValue={
            textFileAction.kind === "rename"
              ? textFileAction.names[0]
              : compressDefaultName
          }
          confirmLabel={
            textFileAction.kind === "rename" ? "重命名" : "开始压缩"
          }
          busyLabel={
            textFileAction.kind === "rename"
              ? "重命名中…"
              : "压缩中…"
          }
          validate={(value) => {
            if (!value || value === "." || value === "..") {
              return "名称无效";
            }
            if (/[\\/]/.test(value) || value.includes("\0")) {
              return "名称不能包含路径分隔符";
            }
            if (
              textFileAction.kind === "compress" &&
              !value.toLocaleLowerCase().endsWith(".zip")
            ) {
              return "压缩包名称需要以 .zip 结尾";
            }
            return "";
          }}
          onClose={() => setTextFileAction(null)}
          onConfirm={(value) =>
            textFileAction.kind === "rename"
              ? renameSelected(textFileAction, value)
              : compressSelected(textFileAction, value)
          }
        />
      )}

      {extractDialog && extractPanel && (
        <ExtractZipModal
          key={`${extractDialog.pane}-${extractDialog.name}`}
          outputName={extractDialog.name.replace(/\.zip$/i, "")}
          destination={extractPanel.path}
          location={`${serverName(extractPanel.source)}:${extractPanel.path}`}
          onClose={() => setExtractDialog(null)}
          onConfirm={extractSelected}
        />
      )}

      {trashOpen && (
        <TrashModal
          source={activePanel.source}
          sourceLabel={serverName(activePanel.source)}
          onClose={() => setTrashOpen(false)}
          onChanged={() => refreshPane(activePane)}
        />
      )}

      {transferDialog && transferSource && (
        <TransferModal
          type={transferDialog.type}
          sourceLabel={serverName(transferSource.source)}
          sourcePath={transferSource.path}
          names={[...transferSource.selected]}
          servers={servers}
          initialTargetSource={transferDialog.targetSource}
          initialTargetPath={transferDialog.targetPath}
          onClose={() => setTransferDialog(null)}
          onConfirm={confirmTransfer}
        />
      )}

      {uploadDefaults && (
        <UploadModal
          servers={servers}
          initialTargetSource={uploadDefaults.source}
          initialTargetPath={uploadDefaults.path}
          onClose={() => setUploadDefaults(null)}
          onConfirm={confirmUpload}
        />
      )}

      {transferHistoryOpen && (
        <Modal
          title="传输记录"
          width={720}
          onClose={() => setTransferHistoryOpen(false)}
          footer={
            <>
              <button
                className="btn"
                type="button"
                disabled={!transferHistory.length}
                onClick={() =>
                  setActiveTransfers((current) =>
                    current.filter((task) => !isTransferTerminal(task)),
                  )
                }
              >
                清空记录
              </button>
              <button
                className="btn"
                type="button"
                onClick={() => setTransferHistoryOpen(false)}
              >
                关闭
              </button>
            </>
          }
        >
          {transferHistory.length ? (
            <div className="transfer-history-list">
              {transferHistory.map((task) => {
                const percent = transferPercent(task);
                const elapsedText = transferElapsedText(
                  task,
                  transferClock,
                );
                return (
                  <article
                    className={`transfer-history-item ${task.status}`}
                    key={task.runId}
                  >
                    <div className="transfer-history-head">
                      <strong>{transferStatusText(task)}</strong>
                      <time>{transferFinishedTime(task.finishedAt)}</time>
                    </div>
                    <div className="transfer-history-label">
                      {task.label}
                    </div>
                    <div className="transfer-history-meta">
                      <span>
                        {task.action === "compress"
                          ? "ZIP 压缩"
                          : task.action === "extract"
                            ? "ZIP 解压"
                            : ""}{" "}
                        {formatSize(task.doneBytes)} /{" "}
                        {formatSize(task.totalBytes)} · {percent}%
                      </span>
                      <span>耗时 {elapsedText}</span>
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
            <div className="transfer-history-empty">
              暂无已结束的传输
            </div>
          )}
        </Modal>
      )}

      {logoutOpen && (
        <Modal
          title="确认注销"
          width={400}
          onClose={() => setLogoutOpen(false)}
          footer={
            <>
              <button
                className="btn"
                type="button"
                onClick={() => setLogoutOpen(false)}
              >
                取消
              </button>
              <button className="btn danger" type="button" onClick={handleLogout}>
                注销
              </button>
            </>
          }
        >
          <div className="tip">将断开全部服务器连接，并清除当前工作台状态。</div>
          <div className="tip">未完成的传输任务将被取消。</div>
          {logoutError && <div className="err">× {logoutError}</div>}
        </Modal>
      )}
    </div>
  );
}
