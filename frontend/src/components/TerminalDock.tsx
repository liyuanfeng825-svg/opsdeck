import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type PointerEvent,
} from "react";
import {
  createExecBatch,
  createTerminalSocket,
  getExecBatch,
} from "../api/client";
import type {
  ExecBatchTask,
  LoginResp,
  ServerItem,
} from "../types/api";
import type {
  BatchRequest,
  OperationLog,
  TerminalServerRequest,
} from "../types/ui";
import { NewTerminalModal } from "./NewTerminalModal";
import {
  TerminalSurface,
  type TerminalDimensions,
  type TerminalViewHandle,
} from "./TerminalSurface";

const TEXT_ENCODER = new TextEncoder();
const TERMINAL_HEIGHT_KEY = "opsdeck.terminalHeight";
const DEFAULT_TERMINAL_HEIGHT = 260;
const MIN_TERMINAL_HEIGHT = 132;

interface TerminalTab {
  id: string;
  name: string;
  serverId: string;
  cwd: string;
  status: "connecting" | "open" | "closed";
  busy: boolean;
}

interface TerminalDockProps {
  session: LoginResp;
  servers: ServerItem[];
  logs: OperationLog[];
  bottomCollapsed: boolean;
  onToggleCollapse: () => void;
  onLog: (
    action: string,
    object: string,
    result: OperationLog["result"],
    message: string,
  ) => void;
  batchRequest: BatchRequest | null;
  serverRequest: TerminalServerRequest | null;
}

interface SocketWaiter {
  resolve: (socket: WebSocket) => void;
  reject: (error: Error) => void;
}

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

function wait(milliseconds: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, milliseconds));
}

export function TerminalDock({
  session,
  servers,
  logs,
  bottomCollapsed,
  onToggleCollapse,
  onLog,
  batchRequest,
  serverRequest,
}: TerminalDockProps) {
  const mainServer =
    servers.find((server) => server.id === session.server.id) ?? null;
  const initialTab: TerminalTab = {
    id: "main",
    name: mainServer?.name ?? session.server.name,
    serverId: session.server.id,
    cwd: "/root",
    status: "connecting",
    busy: false,
  };
  const [tabs, setTabs] = useState<TerminalTab[]>([initialTab]);
  const [activeTabId, setActiveTabId] = useState("main");
  const [newTerminalOpen, setNewTerminalOpen] = useState(false);
  const [logCollapsed, setLogCollapsed] = useState(false);
  const [dockHeight, setDockHeight] = useState(() => {
    const stored = Number(window.localStorage.getItem(TERMINAL_HEIGHT_KEY));
    return Number.isFinite(stored) && stored >= MIN_TERMINAL_HEIGHT
      ? stored
      : DEFAULT_TERMINAL_HEIGHT;
  });
  const [maximized, setMaximized] = useState(false);
  const [nativeFullscreen, setNativeFullscreen] = useState(false);
  const [resizing, setResizing] = useState(false);
  const resizeStartRef = useRef<{ y: number; height: number } | null>(null);
  const dockRef = useRef<HTMLElement>(null);
  const tabsRef = useRef<TerminalTab[]>([initialTab]);
  const socketsRef = useRef(new Map<string, WebSocket>());
  const waitersRef = useRef(new Map<string, SocketWaiter[]>());
  const terminalHandlesRef = useRef(
    new Map<string, TerminalViewHandle>(),
  );
  const pendingOutputRef = useRef(new Map<string, ArrayBuffer[]>());
  const pendingSizeRef = useRef(new Map<string, TerminalDimensions>());

  const activeTab =
    tabs.find((tab) => tab.id === activeTabId) ?? tabs[0] ?? null;

  const updateTabs = useCallback(
    (updater: (current: TerminalTab[]) => TerminalTab[]) => {
      setTabs((current) => {
        const next = updater(current);
        tabsRef.current = next;
        return next;
      });
    },
    [],
  );

  const setTabStatus = useCallback(
    (tabId: string, status: TerminalTab["status"]) => {
      updateTabs((current) =>
        current.map((tab) =>
          tab.id === tabId ? { ...tab, status } : tab,
        ),
      );
    },
    [updateTabs],
  );

  const writeTerminal = useCallback((tabId: string, data: ArrayBuffer) => {
    const handle = terminalHandlesRef.current.get(tabId);
    if (handle) {
      handle.write(data);
      return;
    }
    const pending = pendingOutputRef.current.get(tabId) ?? [];
    pending.push(data);
    pendingOutputRef.current.set(tabId, pending);
  }, []);

  const writeNotice = useCallback(
    (tabId: string, message: string, isError = false) => {
      terminalHandlesRef.current
        .get(tabId)
        ?.writeNotice(message, isError);
    },
    [],
  );

  const registerTerminal = useCallback(
    (tabId: string, handle: TerminalViewHandle | null) => {
      if (!handle) {
        terminalHandlesRef.current.delete(tabId);
        return;
      }
      terminalHandlesRef.current.set(tabId, handle);
      const pending = pendingOutputRef.current.get(tabId);
      pendingOutputRef.current.delete(tabId);
      pending?.forEach((chunk) => handle.write(chunk));
      const socket = socketsRef.current.get(tabId);
      const dimensions = pendingSizeRef.current.get(tabId);
      if (socket?.readyState === WebSocket.OPEN && dimensions) {
        socket.send(JSON.stringify({ type: "resize", ...dimensions }));
      }
    },
    [],
  );

  const sendInput = useCallback((tabId: string, data: string) => {
    const socket = socketsRef.current.get(tabId);
    if (socket?.readyState === WebSocket.OPEN) {
      socket.send(TEXT_ENCODER.encode(data));
    }
  }, []);

  const sendResize = useCallback(
    (tabId: string, dimensions: TerminalDimensions) => {
      if (dimensions.cols < 1 || dimensions.rows < 1) {
        return;
      }
      pendingSizeRef.current.set(tabId, dimensions);
      const socket = socketsRef.current.get(tabId);
      if (socket?.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "resize", ...dimensions }));
      }
    },
    [],
  );

  const connectTerminal = useCallback(
    (tab: TerminalTab): Promise<WebSocket> => {
      const existing = socketsRef.current.get(tab.id);
      if (existing?.readyState === WebSocket.OPEN) {
        return Promise.resolve(existing);
      }
      if (existing?.readyState === WebSocket.CONNECTING) {
        return new Promise((resolve, reject) => {
          const waiters = waitersRef.current.get(tab.id) ?? [];
          waiters.push({ resolve, reject });
          waitersRef.current.set(tab.id, waiters);
        });
      }

      let socket: WebSocket;
      try {
        const dimensions =
          terminalHandlesRef.current.get(tab.id)?.dimensions() ??
          pendingSizeRef.current.get(tab.id);
        socket = createTerminalSocket({
          terminalId: tab.id,
          serverId: tab.serverId,
          cwd: tab.cwd,
          cols: dimensions?.cols,
          rows: dimensions?.rows,
        });
      } catch (error) {
        setTabStatus(tab.id, "closed");
        return Promise.reject(error);
      }

      socketsRef.current.set(tab.id, socket);
      setTabStatus(tab.id, "connecting");

      const settleWaiters = (error?: Error) => {
        const waiters = waitersRef.current.get(tab.id) ?? [];
        waitersRef.current.delete(tab.id);
        waiters.forEach((waiter) =>
          error ? waiter.reject(error) : waiter.resolve(socket),
        );
      };

      socket.onopen = () => {
        if (socketsRef.current.get(tab.id) !== socket) {
          socket.close();
          return;
        }
      };
      socket.onmessage = (event) => {
        if (socketsRef.current.get(tab.id) !== socket) {
          return;
        }
        if (event.data instanceof ArrayBuffer) {
          writeTerminal(tab.id, event.data);
          return;
        }
        if (typeof event.data !== "string") {
          return;
        }
        try {
          const message = JSON.parse(String(event.data)) as {
            type?: string;
            message?: string;
          };
          if (message.type === "ready") {
            setTabStatus(tab.id, "open");
            terminalHandlesRef.current
              .get(tab.id)
              ?.setInputEnabled(true);
            const dimensions =
              terminalHandlesRef.current.get(tab.id)?.dimensions() ??
              pendingSizeRef.current.get(tab.id);
            if (dimensions) {
              pendingSizeRef.current.set(tab.id, dimensions);
              socket.send(
                JSON.stringify({ type: "resize", ...dimensions }),
              );
            }
            settleWaiters();
          } else if (message.type === "error") {
            const reason = message.message ?? "终端连接失败";
            writeNotice(tab.id, reason, true);
            settleWaiters(new Error(reason));
          }
        } catch {
          writeNotice(tab.id, "无法解析终端控制消息", true);
        }
      };
      socket.onerror = () => {
        if (socketsRef.current.get(tab.id) !== socket) {
          return;
        }
        setTabStatus(tab.id, "closed");
        settleWaiters(new Error("终端连接失败"));
      };
      socket.onclose = () => {
        if (socketsRef.current.get(tab.id) !== socket) {
          return;
        }
        socketsRef.current.delete(tab.id);
        setTabStatus(tab.id, "closed");
        terminalHandlesRef.current
          .get(tab.id)
          ?.setInputEnabled(false);
        writeNotice(tab.id, "终端连接已关闭", true);
        settleWaiters(new Error("终端连接已关闭"));
      };

      return new Promise((resolve, reject) => {
        const waiters = waitersRef.current.get(tab.id) ?? [];
        waiters.push({ resolve, reject });
        waitersRef.current.set(tab.id, waiters);
      });
    },
    [setTabStatus, writeNotice, writeTerminal],
  );

  const createTab = useCallback(
    (serverId: string, cwd: string, id?: string): TerminalTab => {
      const server = servers.find((item) => item.id === serverId);
      return {
        id: id ?? `${serverId}-${Date.now()}`,
        name: server?.name ?? serverId,
        serverId,
        cwd,
        status: "connecting",
        busy: false,
      };
    },
    [servers],
  );

  const openTerminal = (serverId: string, path: string) => {
    const server = servers.find((item) => item.id === serverId);
    const tab = createTab(serverId, path);
    if (bottomCollapsed) {
      onToggleCollapse();
    }
    updateTabs((current) => [...current, tab]);
    setActiveTabId(tab.id);
    void connectTerminal(tab).catch((error) => {
      writeNotice(tab.id, errorText(error, "终端连接失败"), true);
    });
    onLog(
      "新开终端",
      `${server?.name ?? serverId}:${path}`,
      "info",
      "正在建立 SSH 终端",
    );
  };

  const closeTerminal = useCallback(
    (tabId: string) => {
      const current = tabsRef.current;
      const index = current.findIndex((tab) => tab.id === tabId);
      const target = current[index];
      if (!target || target.busy) {
        return;
      }

      const socket = socketsRef.current.get(tabId);
      socketsRef.current.delete(tabId);

      const waiters = waitersRef.current.get(tabId) ?? [];
      waitersRef.current.delete(tabId);
      waiters.forEach((waiter) =>
        waiter.reject(new Error("终端已关闭")),
      );
      if (socket) {
        socket.close(1000, "terminal tab closed");
      }
      pendingOutputRef.current.delete(tabId);
      pendingSizeRef.current.delete(tabId);

      const remaining = current.filter((tab) => tab.id !== tabId);
      updateTabs(() => remaining);
      setActiveTabId((activeId) => {
        if (activeId !== tabId) {
          return activeId;
        }
        return (
          remaining[Math.min(index, remaining.length - 1)]?.id ?? ""
        );
      });
      onLog(
        "关闭终端",
        `${target.name}:${target.cwd}`,
        "success",
        "终端会话已关闭，服务器连接保持",
      );
    },
    [onLog, updateTabs],
  );

  useEffect(() => {
    void connectTerminal(initialTab).catch((error) => {
      writeNotice(initialTab.id, errorText(error, "终端连接失败"), true);
    });
    const sockets = socketsRef.current;
    return () => {
      sockets.forEach((socket) => socket.close());
      sockets.clear();
    };
    // The initial tab is bound to one component mount.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!serverRequest) {
      return;
    }
    const existing = tabsRef.current.find(
      (tab) => tab.serverId === serverRequest.serverId,
    );
    if (existing) {
      setActiveTabId(existing.id);
      void connectTerminal(existing).catch((error) => {
        writeNotice(existing.id, errorText(error, "终端连接失败"), true);
      });
      return;
    }
    openTerminal(serverRequest.serverId, "/root");
    // serverRequest.nonce intentionally triggers this effect.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serverRequest]);

  useEffect(() => {
    if (!batchRequest) {
      return;
    }

    const run = async () => {
      const current = [...tabsRef.current];
      const targetTabs = batchRequest.targets.map((serverId, index) => {
        const preferred =
          current.find(
            (tab) =>
              tab.id === activeTabId && tab.serverId === serverId,
          ) ??
          current.find((tab) => tab.serverId === serverId);
        if (preferred) {
          return preferred;
        }
        const tab = createTab(
          serverId,
          "/root",
          `${serverId}-${batchRequest.id}-${index}`,
        );
        current.push(tab);
        return tab;
      });

      updateTabs((existing) => {
        const ids = new Set(existing.map((tab) => tab.id));
        return [
          ...existing,
          ...targetTabs.filter((tab) => !ids.has(tab.id)),
        ];
      });
      const targetIds = new Set(targetTabs.map((tab) => tab.id));
      updateTabs((existing) =>
        existing.map((tab) =>
          targetIds.has(tab.id) ? { ...tab, busy: true } : tab,
        ),
      );
      setActiveTabId((active) =>
        targetTabs.some((tab) => tab.id === active)
          ? active
          : (targetTabs[0]?.id ?? active),
      );

      const names = targetTabs.map((tab) => tab.name);
      const object =
        batchRequest.mode === "cmd"
          ? batchRequest.command
          : batchRequest.scripts.map((script) => script.name).join("、");
      try {
        await Promise.all(targetTabs.map((tab) => connectTerminal(tab)));
        const created = await createExecBatch({
          targets: targetTabs.map((tab) => ({
            serverId: tab.serverId,
            terminalId: tab.id,
          })),
          mode: batchRequest.mode,
          cmd:
            batchRequest.mode === "cmd"
              ? batchRequest.command
              : undefined,
          scripts:
            batchRequest.mode === "script"
              ? batchRequest.scripts.map((script) => ({
                  name: script.name,
                  content: script.content,
                }))
              : undefined,
          timeoutSec: batchRequest.timeoutSec,
        });

        onLog(
          "执行脚本",
          object,
          "info",
          `目标：${names.join(" / ")}`,
        );

        let task: ExecBatchTask;
        let attempts = 0;
        do {
          await wait(300);
          task = await getExecBatch(created.batchId);
          attempts += 1;
        } while (
          (task.status === "pending" || task.status === "running") &&
          attempts < 2400
        );

        const successes = task.results.filter(
          (result) => result.status === "success",
        ).length;
        const failures = task.results.filter(
          (result) => result.status !== "success",
        );
        onLog(
          "执行脚本",
          object,
          failures.length ? "failed" : "success",
          failures.length
            ? `${successes}/${task.results.length} 台成功；${failures
                .map(
                  (result) =>
                    `${servers.find(
                      (server) => server.id === result.serverId,
                    )?.name ?? result.serverId}：${
                      result.error ?? result.status
                    }`,
                )
                .join("；")}`
            : `${task.results.length} 台服务器执行完成`,
        );
      } catch (error) {
        const message = errorText(error, "执行脚本失败");
        targetTabs.forEach((tab) => writeNotice(tab.id, message, true));
        onLog("执行脚本", object, "failed", message);
      } finally {
        updateTabs((existing) =>
          existing.map((tab) =>
            targetIds.has(tab.id) ? { ...tab, busy: false } : tab,
          ),
        );
      }
    };

    void run();
    // A batch request is one execution event.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [batchRequest]);

  useEffect(() => {
    window.localStorage.setItem(TERMINAL_HEIGHT_KEY, String(dockHeight));
  }, [dockHeight]);

  useEffect(() => {
    const onFullscreenChange = () => {
      setNativeFullscreen(document.fullscreenElement === dockRef.current);
    };
    document.addEventListener("fullscreenchange", onFullscreenChange);
    return () =>
      document.removeEventListener("fullscreenchange", onFullscreenChange);
  }, []);

  useEffect(() => {
    const keepInsideViewport = () => {
      const maximum = Math.max(
        MIN_TERMINAL_HEIGHT,
        Math.min(window.innerHeight - 96, window.innerHeight * 0.78),
      );
      setDockHeight((current) => Math.min(current, maximum));
    };
    window.addEventListener("resize", keepInsideViewport);
    return () => window.removeEventListener("resize", keepInsideViewport);
  }, []);

  const startResize = (event: PointerEvent<HTMLDivElement>) => {
    if (bottomCollapsed || maximized || nativeFullscreen) {
      return;
    }
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    resizeStartRef.current = {
      y: event.clientY,
      height: dockRef.current?.getBoundingClientRect().height ??
        dockHeight,
    };
    setResizing(true);
  };

  const resizeDock = (event: PointerEvent<HTMLDivElement>) => {
    const start = resizeStartRef.current;
    if (!start) {
      return;
    }
    const maximum = Math.max(
      MIN_TERMINAL_HEIGHT,
      Math.min(window.innerHeight - 96, window.innerHeight * 0.78),
    );
    const next = Math.round(
      Math.max(
        MIN_TERMINAL_HEIGHT,
        Math.min(maximum, start.height + start.y - event.clientY),
      ),
    );
    setDockHeight(next);
  };

  const stopResize = (event: PointerEvent<HTMLDivElement>) => {
    if (!resizeStartRef.current) {
      return;
    }
    resizeStartRef.current = null;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    setResizing(false);
  };

  const toggleFullscreen = async () => {
    const dock = dockRef.current;
    if (!dock) {
      return;
    }
    if (document.fullscreenElement === dock) {
      await document.exitFullscreen();
      return;
    }
    try {
      await dock.requestFullscreen();
    } catch {
      // Embedded browsers can deny the Fullscreen API. The workspace-sized
      // overlay provides the same uninterrupted terminal state.
      setMaximized(true);
    }
  };

  const dockStyle = {
    "--terminal-height": `${dockHeight}px`,
  } as CSSProperties;
  const focusMode = maximized || nativeFullscreen;

  return (
    <section
      className={`bottom ${bottomCollapsed && !focusMode ? "collapsed" : ""} ${
        maximized && !nativeFullscreen ? "maximized" : ""
      } ${resizing ? "resizing" : ""}`}
      ref={dockRef}
      style={dockStyle}
    >
      {!bottomCollapsed && !focusMode && (
        <div
          className="terminal-resize-handle"
          role="separator"
          aria-label="调整终端高度"
          aria-orientation="horizontal"
          aria-valuemin={MIN_TERMINAL_HEIGHT}
          aria-valuenow={dockHeight}
          title="上下拖动调整终端高度，双击恢复默认高度"
          onPointerDown={startResize}
          onPointerMove={resizeDock}
          onPointerUp={stopResize}
          onPointerCancel={stopResize}
          onDoubleClick={() => setDockHeight(DEFAULT_TERMINAL_HEIGHT)}
        />
      )}
      <div className="bottom-tabs">
        <div className="tabs">
          {tabs.map((tab) => (
            <div
              className={`tab ${activeTabId === tab.id ? "active" : ""}`}
              key={tab.id}
            >
              <button
                className="tab-label"
                type="button"
                onClick={() => {
                  setActiveTabId(tab.id);
                  if (bottomCollapsed && !focusMode) {
                    onToggleCollapse();
                  }
                }}
              >
                {tab.name}
                <span
                  className={`dot ${
                    tab.status === "open" ? "ok" : "err"
                  }`}
                />
              </button>
              <button
                className="tab-close"
                type="button"
                disabled={tab.busy}
                title={
                  tab.busy
                    ? "任务执行中，暂不能关闭该终端"
                    : `关闭 ${tab.name} 终端`
                }
                aria-label={`关闭 ${tab.name} 终端`}
                onClick={() => closeTerminal(tab.id)}
              >
                ×
              </button>
            </div>
          ))}
          <button
            className="tab add"
            type="button"
            title="新开终端"
            onClick={() => setNewTerminalOpen(true)}
          >
            ＋
          </button>
        </div>
        <div className="spacer" />
        {!nativeFullscreen && (
          <button
            className="btn ghost terminal-window-button"
            type="button"
            title={maximized ? "还原终端面板" : "最大化到当前工作区"}
            onClick={() => setMaximized((current) => !current)}
          >
            {maximized ? "还原" : "最大化"}
          </button>
        )}
        <button
          className="btn ghost terminal-window-button"
          type="button"
          title={nativeFullscreen ? "退出浏览器全屏" : "一键全屏终端"}
          onClick={() => void toggleFullscreen()}
        >
          {nativeFullscreen ? "退出全屏" : "全屏"}
        </button>
        {!focusMode && (
          <button
            className="btn ghost terminal-window-button"
            type="button"
            onClick={onToggleCollapse}
          >
            {bottomCollapsed ? "⌃ 展开" : "⌄ 隐藏"}
          </button>
        )}
      </div>

      <div className="bottom-body">
        <div className="terminal-shell">
          <div className="terminal-viewport">
            {tabs.map((tab) => (
              <TerminalSurface
                active={tab.id === activeTabId}
                key={tab.id}
                register={registerTerminal}
                sendInput={sendInput}
                sendResize={sendResize}
                tabId={tab.id}
              />
            ))}
            {!activeTab && (
              <div className="terminal-empty">
                暂无终端，点击上方 ＋ 新开终端
              </div>
            )}
          </div>
        </div>

        <aside className={`logpane ${logCollapsed ? "collapsed" : ""}`}>
          {logCollapsed ? (
            <button
              className="log-rail"
              type="button"
              title="展开操作日志"
              onClick={() => setLogCollapsed(false)}
            >
              <span>操作日志</span>
              <span className="log-rail-arrow">‹</span>
            </button>
          ) : (
            <>
              <div className="log-head">
                <span>操作日志</span>
                <button
                  className="log-toggle"
                  type="button"
                  title="收起操作日志"
                  onClick={() => setLogCollapsed(true)}
                >
                  收起 ›
                </button>
              </div>
              <div className="log-list">
                {logs.length ? (
                  logs.map((log) => (
                    <div className="log-item" key={log.id}>
                      <div className="log-time">{log.time}</div>
                      <div className="log-act">
                        {log.action}{" "}
                        <span
                          className={
                            log.result === "success"
                              ? "log-ok"
                              : log.result === "failed"
                                ? "log-fail"
                                : "log-info"
                          }
                        >
                          {log.result === "success"
                            ? "成功"
                            : log.result === "failed"
                              ? "失败"
                              : "执行中"}
                        </span>
                      </div>
                      <div className="log-detail">{log.object}</div>
                      <div className="log-detail">
                        {[log.from, log.to, log.message]
                          .filter(Boolean)
                          .join(" · ")}
                      </div>
                    </div>
                  ))
                ) : (
                  <div className="empty">暂无记录</div>
                )}
              </div>
            </>
          )}
        </aside>
      </div>

      {newTerminalOpen && (
        <NewTerminalModal
          servers={servers}
          onClose={() => setNewTerminalOpen(false)}
          onOpen={openTerminal}
        />
      )}
    </section>
  );
}
