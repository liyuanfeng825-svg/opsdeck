import { useEffect, useState } from "react";
import {
  ApiClientError,
  deleteServer,
  getServers,
  login,
  logout,
  reconnectServer,
  refreshServers,
  setSessionId,
} from "./api/client";
import { LoginPage } from "./components/LoginPage";
import { Workspace } from "./components/Workspace";
import type {
  LoginReq,
  LoginResp,
  ServerInfo,
  ServerItem,
} from "./types/api";

const SESSION_STORAGE_KEY = "opsdeck.session";

function toServerItem(server: ServerInfo, isMain = false): ServerItem {
  return { ...server, isMain };
}

function readStoredSession(): LoginResp | null {
  const raw = window.sessionStorage.getItem(SESSION_STORAGE_KEY);
  if (!raw) {
    return null;
  }
  try {
    const value = JSON.parse(raw) as Partial<LoginResp>;
    if (
      typeof value.sessionId === "string" &&
      value.sessionId &&
      value.server &&
      typeof value.server.id === "string"
    ) {
      return value as LoginResp;
    }
  } catch {
    // Invalid or outdated local state is cleared below.
  }
  window.sessionStorage.removeItem(SESSION_STORAGE_KEY);
  return null;
}

function storeSession(session: LoginResp): void {
  window.sessionStorage.setItem(
    SESSION_STORAGE_KEY,
    JSON.stringify(session),
  );
}

function clearStoredSession(): void {
  window.sessionStorage.removeItem(SESSION_STORAGE_KEY);
}

export default function App() {
  const [session, setSession] = useState<LoginResp | null>(() => {
    const restored = readStoredSession();
    setSessionId(restored?.sessionId ?? null);
    return restored;
  });
  const [servers, setServers] = useState<ServerItem[]>([]);
  const [loadingServers, setLoadingServers] = useState(false);
  const [serverLoadError, setServerLoadError] = useState("");

  const loadServers = async (probe = false) => {
    setLoadingServers(true);
    setServerLoadError("");
    try {
      const result = probe ? await refreshServers() : await getServers();
      setServers(result.servers);
    } catch (error) {
      if (error instanceof ApiClientError && error.code === 1002) {
        clearStoredSession();
        setSessionId(null);
        setSession(null);
        setServers([]);
        window.location.reload();
        return;
      }
      setServerLoadError(
        error instanceof Error ? error.message : "加载服务器列表失败",
      );
    } finally {
      setLoadingServers(false);
    }
  };

  const handleLogin = async (req: LoginReq) => {
    const result = await login(req);
    setSessionId(result.sessionId);
    storeSession(result);
    // A successful login is also a clean document boundary. Reloading here
    // guarantees that the workspace uses the code currently served by the
    // frontend instead of a bundle left in memory by an earlier login.
    window.location.reload();
  };

  const handleLogout = async () => {
    try {
      await logout();
    } finally {
      clearStoredSession();
      setSessionId(null);
      setSession(null);
      setServers([]);
      setServerLoadError("");
      window.location.reload();
    }
  };

  useEffect(() => {
    if (session) {
      void loadServers();
    }
    // The restored session is loaded only when this component first mounts.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!session || !servers.some((server) => server.status === "connecting")) {
      return;
    }
    const timer = window.setTimeout(() => {
      void loadServers();
    }, 700);
    return () => window.clearTimeout(timer);
    // Poll only while fixed servers are still being connected.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session, servers]);

  const handleServerAdded = async (server: ServerInfo) => {
    setServers((current) => {
      const next = toServerItem(server);
      return [...current.filter((item) => item.id !== next.id), next];
    });
    await loadServers();
  };

  const handleRefresh = async () => {
    await loadServers(true);
  };

  const handleReconnect = async (serverId: string) => {
    setServerLoadError("");
    setServers((current) =>
      current.map((item) =>
        item.id === serverId ? { ...item, status: "connecting" } : item,
      ),
    );
    try {
      await reconnectServer(serverId);
      await loadServers();
    } catch (error) {
      setServers((current) =>
        current.map((item) =>
          item.id === serverId ? { ...item, status: "failed" } : item,
        ),
      );
      setServerLoadError(
        error instanceof Error ? error.message : "服务器重连失败",
      );
    }
  };

  const handleDeleteServer = async (serverId: string) => {
    await deleteServer(serverId);
    setServers((current) =>
      current.filter((server) => server.id !== serverId),
    );
  };

  if (!session) {
    return <LoginPage onSubmit={handleLogin} />;
  }

  return (
    <Workspace
      session={session}
      servers={servers}
      loading={loadingServers}
      loadError={serverLoadError}
      onRefresh={handleRefresh}
      onLogout={handleLogout}
      onServerAdded={handleServerAdded}
      onReconnect={handleReconnect}
      onDeleteServer={handleDeleteServer}
    />
  );
}
