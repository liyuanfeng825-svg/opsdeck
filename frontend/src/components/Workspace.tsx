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
  listFiles,
  makeDirectory,
  moveFilesToTrash,
  renameFile,
} from "../api/client";
import {
  isTransferActive,
  isTransferTerminal,
  useTransferQueue,
} from "../hooks/useTransferQueue";
import type {
  Entry,
  LoginResp,
  ServerInfo,
  ServerItem,
  TransferOperation,
  TransferReq,
} from "../types/api";
import type {
  BatchRequest,
  OperationLog,
  TerminalServerRequest,
} from "../types/ui";
import {
  FILES_DRAG_TYPE,
  SERVER_DRAG_TYPE,
  type DraggedFiles,
  type DropTarget,
  type FilePanel,
  type FileViewMode,
  type Notice,
  type PaneKey,
} from "../types/workspace";
import {
  selectAllFileEntries,
  updateFileSelection,
} from "../utils/fileSelection";
import { currentTime, errorText, joinPath } from "../utils/format";
import { resolveDefaultRightPaneSource } from "../utils/paneDefaults";
import { validateEntryName } from "../utils/pathValidation";
import { AddServerModal } from "./AddServerModal";
import { ExtractZipModal } from "./ExtractZipModal";
import {
  FileContextMenu,
  type ContextMenuItem,
} from "./FileContextMenu";
import { FilePane } from "./FilePane";
import { MkdirModal } from "./MkdirModal";
import { Modal } from "./Modal";
import { ScriptModal } from "./ScriptModal";
import { ServerHardwareCard } from "./ServerHardwareCard";
import { TerminalDock } from "./TerminalDock";
import { TextActionModal } from "./TextActionModal";
import { TransferDrawer } from "./TransferDrawer";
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
  onDeleteServer: (serverId: string) => Promise<void>;
}

interface TransferDialog {
  sourcePane: PaneKey;
}

interface UploadDefaults {
  source: string;
  path: string;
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

interface StoredLayout {
  activePane: PaneKey;
  bottomCollapsed: boolean;
}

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
  onDeleteServer,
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
  const [transferHistoryOpen, setTransferHistoryOpen] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [scriptOpen, setScriptOpen] = useState(false);
  const [hardwareServerIds, setHardwareServerIds] = useState<string[]>([]);
  const [serverToDelete, setServerToDelete] = useState<ServerItem | null>(null);
  const [deletingServer, setDeletingServer] = useState(false);
  const [deleteServerError, setDeleteServerError] = useState("");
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

  const loadSequence = useRef<Record<PaneKey, number>>({ left: 0, right: 0 });
  const selectionAnchors = useRef<Record<PaneKey, string | null>>({
    left: null,
    right: null,
  });
  const panelsRef = useRef(panels);
  const manualPaneSelection = useRef(false);
  const defaultRightSelectionDone = useRef(false);

  useEffect(() => {
    panelsRef.current = panels;
  }, [panels]);

  useEffect(() => {
    window.localStorage.setItem(FILE_VIEW_KEY, JSON.stringify(fileViews));
  }, [fileViews]);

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
  const hardwareServers = servers.filter((server) =>
    hardwareServerIds.includes(server.id),
  );

  const serverName = useCallback(
    (source: string) =>
      servers.find((server) => server.id === source)?.name ??
      (session.server.id === source ? session.server.name : source),
    [servers, session.server.id, session.server.name],
  );

  const loadPane = useCallback(
    async (key: PaneKey, source: string, path: string) => {
      const sequence = ++loadSequence.current[key];
      selectionAnchors.current[key] = null;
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

  useEffect(() => {
    if (defaultRightSelectionDone.current || manualPaneSelection.current) {
      return;
    }
    const resolution = resolveDefaultRightPaneSource(
      session.server.id,
      servers,
      loading,
    );
    if (!resolution.settled) {
      return;
    }
    defaultRightSelectionDone.current = true;
    const secondarySource = resolution.source;
    if (!secondarySource) {
      return;
    }
    if (panelsRef.current.right.source !== session.server.id) {
      return;
    }
    setPanels((current) =>
      current.right.source === session.server.id
        ? {
            ...current,
            right: createPanel(secondarySource),
          }
        : current,
    );
    void loadPane("right", secondarySource, "/");
  }, [loadPane, loading, servers, session.server.id]);

  const {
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
  } = useTransferQueue({
    sessionId: session.sessionId,
    panelsRef,
    loadPane,
    serverName,
    addLog,
    setNotice,
  });

  const changeSource = (key: PaneKey, source: string) => {
    manualPaneSelection.current = true;
    setActivePane(key);
    setTerminalServerRequest({ serverId: source, nonce: Date.now() });
    setPanels((current) => ({
      ...current,
      [key]: createPanel(source),
    }));
    void loadPane(key, source, "/");
  };

  const navigate = (key: PaneKey, path: string) => {
    void loadPane(key, panels[key].source, path);
  };

  const refreshPane = (key: PaneKey) => {
    void loadPane(key, panels[key].source, panels[key].path);
  };

  const applyFileSelection = (
    key: PaneKey,
    name: string,
    modifiers: { toggle: boolean; range: boolean },
  ) => {
    const panel = panelsRef.current[key];
    const result = updateFileSelection(
      panel.selected,
      panel.entries.map((entry) => entry.name),
      name,
      selectionAnchors.current[key],
      modifiers,
    );
    selectionAnchors.current[key] = result.anchor;
    setPanels((current) => ({
      ...current,
      [key]: { ...current[key], selected: result.selected },
    }));
  };

  const selectAllFiles = (key: PaneKey) => {
    const panel = panelsRef.current[key];
    const selected = selectAllFileEntries(
      panel.entries.map((entry) => entry.name),
    );
    selectionAnchors.current[key] = panel.entries[0]?.name ?? null;
    setPanels((current) => ({
      ...current,
      [key]: { ...current[key], selected },
    }));
  };

  const clearPaneSelection = (key: PaneKey) => {
    const panel = panelsRef.current[key];
    selectionAnchors.current[key] = null;
    if (!panel.selected.size) {
      return;
    }
    setPanels((current) => ({
      ...current,
      [key]: { ...current[key], selected: new Set() },
    }));
  };

  const handleFileClick = (
    event: MouseEvent<HTMLDivElement>,
    key: PaneKey,
    entry: Entry,
  ) => {
    setActivePane(key);
    applyFileSelection(key, entry.name, {
      toggle: event.ctrlKey || event.metaKey,
      range: event.shiftKey,
    });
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
      applyFileSelection(key, entry.name, {
        toggle: false,
        range: false,
      });
    }
    setActivePane(key);
    setFileMenu({ pane: key, x, y, names, blank: false });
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
    clearPaneSelection(key);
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
    showFileMenu(key, entry, bounds.left + 22, bounds.top + 18);
  };

  const handleServerClick = (server: ServerItem) => {
    if (server.status !== "connected") {
      setNotice({ kind: "error", text: `${server.name} 当前未连接` });
      return;
    }
    changeSource(activePane, server.id);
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
      from: { source: from.source, path: from.path, paths: names },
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
    const targetPanel = connectedServers.some(
      (server) => server.id === active.source,
    )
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

  const openDownload = (preferredPane?: PaneKey) => {
    const candidateKeys: PaneKey[] = preferredPane
      ? [preferredPane]
      : [activePane, activePane === "left" ? "right" : "left"];
    const sourceKey = candidateKeys.find(
      (key) => panels[key].selected.size > 0,
    );
    if (!sourceKey) {
      setNotice({ kind: "error", text: "请先在服务器面板选中要下载的文件" });
      return;
    }
    setTransferDialog({ sourcePane: sourceKey });
  };

  const createDirectory = async (pane: PaneKey, name: string) => {
    const panel = panels[pane];
    await makeDirectory({ source: panel.source, path: panel.path, name });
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

  const closeDeleteServerDialog = () => {
    if (deletingServer) {
      return;
    }
    setServerToDelete(null);
    setDeleteServerError("");
  };

  const confirmDeleteServer = async () => {
    const target = serverToDelete;
    if (!target || deletingServer) {
      return;
    }
    setDeletingServer(true);
    setDeleteServerError("");
    try {
      await onDeleteServer(target.id);
      setHardwareServerIds((current) =>
        current.filter((id) => id !== target.id),
      );
      for (const key of ["left", "right"] as const) {
        if (panelsRef.current[key].source !== target.id) {
          continue;
        }
        setPanels((current) => ({
          ...current,
          [key]: createPanel(session.server.id),
        }));
        void loadPane(key, session.server.id, "/");
      }
      setServerToDelete(null);
      setNotice({
        kind: "success",
        text: `已删除固定服务器 ${target.name}`,
      });
      addLog(
        "删除服务器",
        target.name,
        "success",
        `${target.user}@${target.host}:${target.port}`,
      );
    } catch (error) {
      const message = errorText(error, "删除服务器失败");
      setDeleteServerError(message);
      addLog(
        "删除服务器",
        target.name,
        "failed",
        `${target.user}@${target.host}:${target.port}；${message}`,
      );
    } finally {
      setDeletingServer(false);
    }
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
    const layout: StoredLayout = { activePane, bottomCollapsed };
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
        if (selectedEntries.length) {
          items.push({
            id: "download",
            label: "下载…",
            onSelect: () => openDownload(fileMenu.pane),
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
          onSelect: () => void moveToRecycleBin(fileMenu.pane, fileMenu.names),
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
                  <span>{statusText[server.status]}</span>
                  <span className="server-card-actions">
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
                    <button
                      className="server-hardware-trigger"
                      type="button"
                      title={`${server.name} 硬件信息`}
                      aria-label={`查看 ${server.name} 的硬件信息`}
                      onClick={(event) => {
                        event.stopPropagation();
                        setHardwareServerIds((current) =>
                          current.includes(server.id)
                            ? current.filter((id) => id !== server.id)
                            : [...current, server.id],
                        );
                      }}
                    >
                      <svg viewBox="0 0 16 16" aria-hidden="true">
                        <path d="M5 2h6v2h2v2h1v4h-1v2h-2v2H5v-2H3v-2H2V6h1V4h2V2Zm1 4v4h4V6H6Z" />
                      </svg>
                    </button>
                    {server.isFixed && !server.isMain && (
                      <button
                        className="server-delete-trigger"
                        type="button"
                        title={`删除固定服务器 ${server.name}`}
                        aria-label={`删除固定服务器 ${server.name}`}
                        onClick={(event) => {
                          event.stopPropagation();
                          setDeleteServerError("");
                          setServerToDelete(server);
                        }}
                      >
                        <svg viewBox="0 0 16 16" aria-hidden="true">
                          <path d="M5.5 2.5h5l.5 1.5h2.5v1.5h-12V4H4l.5-1.5Zm-2 4h9l-.7 7H4.2l-.7-7Zm3 1.5v4h1.2v-4H6.5Zm2.3 0v4h1.2v-4H8.8Z" />
                        </svg>
                      </button>
                    )}
                  </span>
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
              <button className="btn" type="button" onClick={openUpload}>
                ↑ 上传
              </button>
              <button
                className="btn"
                type="button"
                onClick={() => openDownload()}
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
            {(["left", "right"] as const).map((key) => (
              <FilePane
                key={key}
                paneKey={key}
                panel={panels[key]}
                active={activePane === key}
                viewMode={fileViews[key]}
                servers={servers}
                dropTarget={dropTarget}
                serverName={serverName}
                onActivate={() => setActivePane(key)}
                onChangeSource={(source) => changeSource(key, source)}
                onNavigate={(path) => navigate(key, path)}
                onRefresh={() => refreshPane(key)}
                onChangeView={(mode) =>
                  setFileViews((current) => ({ ...current, [key]: mode }))
                }
                onFileClick={(event, entry) =>
                  handleFileClick(event, key, entry)
                }
                onFileDoubleClick={(entry) =>
                  handleFileDoubleClick(key, entry)
                }
                onOpenFileMenu={(event, entry) =>
                  openFileMenu(event, key, entry)
                }
                onOpenPaneMenu={(event) => openPaneMenu(event, key)}
                onOpenFileMenuFromKeyboard={(event, entry) =>
                  openFileMenuFromKeyboard(event, key, entry)
                }
                onSelectAll={() => selectAllFiles(key)}
                onClearSelection={() => clearPaneSelection(key)}
                onSetDropTarget={setDropTarget}
                onDrop={(event) => handlePaneDrop(event, key)}
              />
            ))}
          </div>

          <TransferDrawer
            runningTransfers={runningTransfers}
            transferHistory={transferHistory}
            transferClock={transferClock}
            historyOpen={transferHistoryOpen}
            onCloseHistory={() => setTransferHistoryOpen(false)}
            onClearHistory={clearHistory}
            onToggleUploadPause={toggleUploadPause}
            onStopUpload={stopUpload}
            onStopDownload={stopDownload}
            onStopServerTransfer={stopServerTransfer}
            onStopArchiveTask={stopArchiveTask}
          />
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
            textFileAction.kind === "rename" ? "重命名" : "压缩为 ZIP"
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
            textFileAction.kind === "rename" ? "重命名中…" : "压缩中…"
          }
          validate={(value) => {
            const baseError = validateEntryName(value, "名称");
            if (baseError) {
              return baseError;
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
              : Promise.resolve(
                  compressSelected(
                    textFileAction.pane,
                    textFileAction.names,
                    value,
                  ),
                )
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
          onConfirm={(outputName, destination) =>
            Promise.resolve(
              extractSelected(
                extractDialog.pane,
                extractDialog.name,
                outputName,
                destination,
              ),
            )
          }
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
          sourceLabel={serverName(transferSource.source)}
          sourcePath={transferSource.path}
          names={[...transferSource.selected]}
          onClose={() => setTransferDialog(null)}
          onConfirm={(onStarted) =>
            confirmDownload(transferDialog.sourcePane, onStarted)
          }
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

      {hardwareServers.length > 0 && (
        <div className="hardware-floating-layer">
          {hardwareServers.map((server) => (
            <ServerHardwareCard
              key={server.id}
              server={server}
              onClose={() =>
                setHardwareServerIds((current) =>
                  current.filter((id) => id !== server.id),
                )
              }
            />
          ))}
        </div>
      )}

      {serverToDelete && (
        <Modal
          title="删除固定服务器"
          width={420}
          onClose={closeDeleteServerDialog}
          footer={
            <>
              <button
                className="btn"
                type="button"
                disabled={deletingServer}
                onClick={closeDeleteServerDialog}
              >
                取消
              </button>
              <button
                className="btn danger"
                type="button"
                disabled={deletingServer}
                onClick={() => void confirmDeleteServer()}
              >
                {deletingServer ? "删除中…" : "确认删除"}
              </button>
            </>
          }
        >
          <div className="tip">将永久删除以下固定服务器配置：</div>
          <div className="row">
            <label>服务器</label>
            <input
              value={`${serverToDelete.name} · ${serverToDelete.user}@${serverToDelete.host}:${serverToDelete.port}`}
              disabled
            />
          </div>
          <div className="tip">
            删除后会断开当前连接，后续登录不再自动连接；正在使用该服务器的文件面板会切回主服务器。
          </div>
          <div className="form-feedback" role="alert">
            {deleteServerError && (
              <span className="err">× {deleteServerError}</span>
            )}
          </div>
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
              <button
                className="btn danger"
                type="button"
                onClick={handleLogout}
              >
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
