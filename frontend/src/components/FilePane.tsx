import type {
  DragEvent,
  KeyboardEvent as ReactKeyboardEvent,
  MouseEvent,
} from "react";
import type { Entry, ServerItem, TransferOperation } from "../types/api";
import {
  FILES_DRAG_TYPE,
  type DraggedFiles,
  type DropTarget,
  type FilePanel,
  type FileViewMode,
  type PaneKey,
} from "../types/workspace";
import { formatBytes, parentPath } from "../utils/format";
import { formatServerLabel } from "../utils/serverLabel";

function EntryIcon({ type }: { type: Entry["type"] }) {
  if (type === "dir") {
    return (
      <svg
        aria-hidden="true"
        className="entry-icon folder"
        viewBox="0 0 48 48"
      >
        <path d="M4 11.5A4.5 4.5 0 0 1 8.5 7h11l4.7 5H39.5A4.5 4.5 0 0 1 44 16.5v20a4.5 4.5 0 0 1-4.5 4.5h-31A4.5 4.5 0 0 1 4 36.5z" />
        <path
          className="entry-icon-highlight"
          d="M4 17h40v19.5a4.5 4.5 0 0 1-4.5 4.5h-31A4.5 4.5 0 0 1 4 36.5z"
        />
      </svg>
    );
  }
  return (
    <svg aria-hidden="true" className="entry-icon file" viewBox="0 0 48 48">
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

interface FilePaneProps {
  paneKey: PaneKey;
  panel: FilePanel;
  active: boolean;
  viewMode: FileViewMode;
  servers: ServerItem[];
  dropTarget: DropTarget | null;
  serverName: (source: string) => string;
  onActivate: () => void;
  onChangeSource: (source: string) => void;
  onNavigate: (path: string) => void;
  onRefresh: () => void;
  onChangeView: (mode: FileViewMode) => void;
  onFileClick: (event: MouseEvent<HTMLDivElement>, entry: Entry) => void;
  onFileDoubleClick: (entry: Entry) => void;
  onOpenFileMenu: (event: MouseEvent<HTMLDivElement>, entry: Entry) => void;
  onOpenPaneMenu: (event: MouseEvent<HTMLDivElement>) => void;
  onOpenFileMenuFromKeyboard: (
    event: ReactKeyboardEvent<HTMLDivElement>,
    entry: Entry,
  ) => void;
  onSelectAll: () => void;
  onClearSelection: () => void;
  onSetDropTarget: (target: DropTarget | null) => void;
  onDrop: (event: DragEvent<HTMLDivElement>) => void;
}

export function FilePane({
  paneKey,
  panel,
  active,
  viewMode,
  servers,
  dropTarget,
  serverName,
  onActivate,
  onChangeSource,
  onNavigate,
  onRefresh,
  onChangeView,
  onFileClick,
  onFileDoubleClick,
  onOpenFileMenu,
  onOpenPaneMenu,
  onOpenFileMenuFromKeyboard,
  onSelectAll,
  onClearSelection,
  onSetDropTarget,
  onDrop,
}: FilePaneProps) {
  const handleFileDragStart = (
    event: DragEvent<HTMLDivElement>,
    name: string,
  ) => {
    const names =
      panel.selected.has(name) && panel.selected.size > 0
        ? [...panel.selected]
        : [name];
    const payload: DraggedFiles = {
      pane: paneKey,
      source: panel.source,
      path: panel.path,
      names,
    };
    event.dataTransfer.effectAllowed = "copyMove";
    event.dataTransfer.setData(FILES_DRAG_TYPE, JSON.stringify(payload));
    event.dataTransfer.setData("text/plain", names.join(", "));
  };

  return (
    <div
      className={[
        "pane",
        paneKey,
        active ? "active" : "",
        dropTarget?.pane === paneKey ? "drop-hover" : "",
      ]
        .filter(Boolean)
        .join(" ")}
      onClick={onActivate}
      onKeyDown={(event) => {
        const target = event.target;
        const editing =
          target instanceof HTMLElement &&
          (target.isContentEditable ||
            target.matches("input, textarea, select"));
        if (
          !editing &&
          (event.ctrlKey || event.metaKey) &&
          event.key.toLowerCase() === "a"
        ) {
          event.preventDefault();
          onSelectAll();
          return;
        }
        if (event.altKey && event.key === "ArrowUp" && panel.path !== "/") {
          event.preventDefault();
          onNavigate(parentPath(panel.path));
        }
      }}
      onDragOver={(event) => {
        event.preventDefault();
        if (!event.dataTransfer.types.includes(FILES_DRAG_TYPE)) {
          onSetDropTarget(null);
          return;
        }
        const operation: TransferOperation = event.shiftKey ? "move" : "copy";
        event.dataTransfer.dropEffect = operation;
        onSetDropTarget({ pane: paneKey, operation });
      }}
      onDragLeave={(event) => {
        const next = event.relatedTarget;
        if (!(next instanceof Node) || !event.currentTarget.contains(next)) {
          onSetDropTarget(null);
        }
      }}
      onDrop={onDrop}
    >
      <div className="pane-head">
        <select
          className="src-select"
          value={panel.source}
          onChange={(event) => onChangeSource(event.target.value)}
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
          onClick={() => onNavigate(parentPath(panel.path))}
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
            className={`icon-btn ${viewMode === "list" ? "active" : ""}`}
            type="button"
            title="列表查看"
            aria-label="列表查看"
            aria-pressed={viewMode === "list"}
            onClick={() => onChangeView("list")}
          >
            <ListViewIcon />
          </button>
          <button
            className={`icon-btn ${viewMode === "grid" ? "active" : ""}`}
            type="button"
            title="平铺查看"
            aria-label="平铺查看"
            aria-pressed={viewMode === "grid"}
            onClick={() => onChangeView("grid")}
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
            onRefresh();
          }}
        >
          ⟳
        </button>
      </div>

      <div
        className={`pane-body file-view-${viewMode}`}
        role={panel.status === "ready" ? "list" : undefined}
        onClick={(event) => {
          if (event.button !== 0) {
            return;
          }
          const target = event.target;
          if (
            target instanceof Element &&
            target.closest(
              ".file-row, button, input, select, textarea, a",
            )
          ) {
            return;
          }
          onClearSelection();
        }}
        onContextMenu={onOpenPaneMenu}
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
            <button className="btn" type="button" onClick={onRefresh}>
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
                  handleFileDragStart(event, entry.name)
                }
                onClick={(event) => onFileClick(event, entry)}
                onDoubleClick={() => onFileDoubleClick(entry)}
                onContextMenu={(event) => onOpenFileMenu(event, entry)}
                onKeyDown={(event) =>
                  onOpenFileMenuFromKeyboard(event, entry)
                }
              >
                <span className="ico">
                  <EntryIcon type={entry.type} />
                </span>
                <span className="fname">{entry.name}</span>
                <span className="fsize">
                  {entry.type === "dir" ? "目录" : formatBytes(entry.size)}
                </span>
              </div>
            ))}
            {!panel.entries.length && (
              <div className="empty">目录为空</div>
            )}
          </>
        )}
        {panel.status === "idle" && <div className="empty">等待加载</div>}
      </div>

      {dropTarget?.pane === paneKey && (
        <div className="drop-indicator">
          {dropTarget.operation === "move" ? "移动到" : "复制到"}{" "}
          {serverName(panel.source)}:{panel.path}
        </div>
      )}
    </div>
  );
}
