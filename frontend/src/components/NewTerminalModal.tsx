import { useState } from "react";
import type { ServerItem } from "../types/api";
import { formatServerLabel } from "../utils/serverLabel";
import { Modal } from "./Modal";

interface NewTerminalModalProps {
  servers: ServerItem[];
  onClose: () => void;
  onOpen: (serverId: string, path: string) => void;
}

export function NewTerminalModal({
  servers,
  onClose,
  onOpen,
}: NewTerminalModalProps) {
  const connected = servers.filter((server) => server.status === "connected");
  const [serverId, setServerId] = useState(connected[0]?.id ?? "");
  const [path, setPath] = useState("/root");
  const [error, setError] = useState("");

  const open = () => {
    if (!serverId) {
      setError("没有已连接的服务器");
      return;
    }
    if (!path.startsWith("/")) {
      setError("目录必须是以 / 开头的绝对路径");
      return;
    }
    onOpen(serverId, path);
    onClose();
  };

  return (
    <Modal
      title="新开终端"
      width={390}
      onClose={onClose}
      footer={
        <>
          <button className="btn" type="button" onClick={onClose}>
            取消
          </button>
          <button className="btn primary" type="button" onClick={open}>
            打开
          </button>
        </>
      }
    >
      <div className="row">
        <label htmlFor="new-terminal-server">服务器</label>
        <select
          id="new-terminal-server"
          value={serverId}
          onChange={(event) => setServerId(event.target.value)}
        >
          {connected.map((server) => (
            <option key={server.id} value={server.id}>
              {formatServerLabel(server)}
            </option>
          ))}
        </select>
      </div>
      <div className="row">
        <label htmlFor="new-terminal-path">目录</label>
        <input
          id="new-terminal-path"
          value={path}
          onChange={(event) => setPath(event.target.value)}
        />
      </div>
      <div className="form-feedback">
        {error && <span className="err">× {error}</span>}
      </div>
    </Modal>
  );
}
