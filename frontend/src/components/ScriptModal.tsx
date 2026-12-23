import { useState, type ChangeEvent } from "react";
import type { ServerItem } from "../types/api";
import type { BatchRequest, BatchScript } from "../types/ui";
import { formatServerLabel } from "../utils/serverLabel";
import { Modal } from "./Modal";

interface ScriptModalProps {
  servers: ServerItem[];
  onClose: () => void;
  onRun: (request: BatchRequest) => void;
}

const MAX_SCRIPT_BYTES = 512_000;
const MAX_SCRIPT_COUNT = 20;

function scriptId(file: File): string {
  return `${file.name}-${file.size}-${file.lastModified}-${Math.random()
    .toString(36)
    .slice(2, 8)}`;
}

function formatBytes(size: number): string {
  if (size < 1024) {
    return `${size} B`;
  }
  return `${(size / 1024).toFixed(1)} KB`;
}

export function ScriptModal({
  servers,
  onClose,
  onRun,
}: ScriptModalProps) {
  const connected = servers.filter((server) => server.status === "connected");
  const [targets, setTargets] = useState<string[]>(
    connected.map((server) => server.id),
  );
  const [mode, setMode] = useState<"cmd" | "script">("script");
  const [command, setCommand] = useState("df -h");
  const [scripts, setScripts] = useState<BatchScript[]>([]);
  const [timeoutSec, setTimeoutSec] = useState(30);
  const [error, setError] = useState("");
  const [readingFiles, setReadingFiles] = useState(false);

  const toggleTarget = (serverId: string) => {
    setTargets((current) =>
      current.includes(serverId)
        ? current.filter((id) => id !== serverId)
        : [...current, serverId],
    );
  };

  const execute = () => {
    if (!targets.length) {
      setError("请至少选择一台已连接服务器");
      return;
    }
    const value = command.trim();
    if (mode === "cmd" && !value) {
      setError("命令不能为空");
      return;
    }
    if (mode === "script" && !scripts.length) {
      setError("请先添加至少一个 Bash 文件");
      return;
    }

    onRun({
      id: `batch-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
      targets,
      mode,
      command: mode === "cmd" ? value : "",
      scripts: mode === "script" ? scripts : [],
      timeoutSec,
    });
    onClose();
  };

  const addScripts = async (event: ChangeEvent<HTMLInputElement>) => {
    const picked = Array.from(event.target.files ?? []);
    event.target.value = "";
    if (!picked.length) {
      return;
    }

    setReadingFiles(true);
    setError("");
    try {
      const loaded: BatchScript[] = [];
      const rejected: string[] = [];
      for (const file of picked) {
        const lowerName = file.name.toLowerCase();
        if (!lowerName.endsWith(".sh") && !lowerName.endsWith(".bash")) {
          rejected.push(`${file.name} 不是 Bash 文件`);
          continue;
        }
        if (file.size > MAX_SCRIPT_BYTES) {
          rejected.push(`${file.name} 超过 500 KB`);
          continue;
        }
        const content = await file.text();
        if (!content.trim()) {
          rejected.push(`${file.name} 是空文件`);
          continue;
        }
        loaded.push({
          id: scriptId(file),
          name: file.name,
          content,
          size: file.size,
        });
      }
      setScripts((current) => {
        const available = Math.max(0, MAX_SCRIPT_COUNT - current.length);
        return [...current, ...loaded.slice(0, available)];
      });
      if (loaded.length + scripts.length > MAX_SCRIPT_COUNT) {
        rejected.push(`最多添加 ${MAX_SCRIPT_COUNT} 个 Bash 文件`);
      }
      if (rejected.length) {
        setError(rejected.join("；"));
      }
    } finally {
      setReadingFiles(false);
    }
  };

  const moveScript = (index: number, offset: number) => {
    setScripts((current) => {
      const targetIndex = index + offset;
      if (targetIndex < 0 || targetIndex >= current.length) {
        return current;
      }
      const next = [...current];
      [next[index], next[targetIndex]] = [next[targetIndex], next[index]];
      return next;
    });
  };

  const removeScript = (id: string) => {
    setScripts((current) => current.filter((script) => script.id !== id));
  };

  const canExecute =
    targets.length > 0 &&
    (mode === "script" ? scripts.length > 0 : command.trim().length > 0);

  return (
    <Modal
      title="执行脚本"
      width={500}
      onClose={onClose}
      footer={
        <>
          <button className="btn" type="button" onClick={onClose}>
            取消
          </button>
          <button
            className="btn primary"
            type="button"
            onClick={execute}
            disabled={!canExecute || readingFiles}
          >
            执行
          </button>
        </>
      }
    >
      <div className="row">
        <label>目标服务器</label>
        <div className="checks">
          {servers.map((server) => {
            const disabled = server.status !== "connected";
            return (
              <label className={disabled ? "disabled-option" : ""} key={server.id}>
                <input
                  type="checkbox"
                  checked={targets.includes(server.id)}
                  disabled={disabled}
                  onChange={() => toggleTarget(server.id)}
                />
                {formatServerLabel(server)}
                {disabled ? " · 未连接" : ""}
              </label>
            );
          })}
        </div>
      </div>

      <div className="row">
        <label>执行方式</label>
        <div className="radio-line">
          <label>
            <input
              type="radio"
              name="exec-mode"
              checked={mode === "cmd"}
              onChange={() => setMode("cmd")}
            />
            命令
          </label>
          <label>
            <input
              type="radio"
              name="exec-mode"
              checked={mode === "script"}
              onChange={() => setMode("script")}
            />
            Bash 文件
          </label>
        </div>
      </div>

      {mode === "cmd" ? (
        <div className="row">
          <label htmlFor="script-command">命令</label>
          <input
            id="script-command"
            value={command}
            onChange={(event) => setCommand(event.target.value)}
          />
        </div>
      ) : (
        <div className="row">
          <label>Bash 文件</label>
          <div className="script-list">
            {scripts.length ? (
              scripts.map((script, index) => (
                <div className="script-row" key={script.id}>
                  <span className="script-order">{index + 1}</span>
                  <span className="script-name" title={script.name}>
                    {script.name}
                  </span>
                  <span className="script-size">
                    {formatBytes(script.size)}
                  </span>
                  <button
                    className="icon-btn"
                    type="button"
                    title="上移"
                    disabled={index === 0}
                    onClick={() => moveScript(index, -1)}
                  >
                    ↑
                  </button>
                  <button
                    className="icon-btn"
                    type="button"
                    title="下移"
                    disabled={index === scripts.length - 1}
                    onClick={() => moveScript(index, 1)}
                  >
                    ↓
                  </button>
                  <button
                    className="icon-btn"
                    type="button"
                    title="删除"
                    onClick={() => removeScript(script.id)}
                  >
                    ×
                  </button>
                </div>
              ))
            ) : (
              <div className="empty">尚未添加 Bash 文件</div>
            )}
          </div>
          <label className="btn script-add">
            {readingFiles ? "读取中…" : "添加 Bash 文件"}
            <input
              type="file"
              accept=".sh,.bash,text/x-shellscript"
              multiple
              disabled={readingFiles}
              onChange={(event) => void addScripts(event)}
            />
          </label>
          <div className="tip">文件将按列表中的顺序依次执行。</div>
        </div>
      )}

      <div className="row">
        <label htmlFor="script-timeout">超时</label>
        <select
          id="script-timeout"
          value={timeoutSec}
          onChange={(event) => setTimeoutSec(Number(event.target.value))}
        >
          <option value={10}>10 秒</option>
          <option value={30}>30 秒</option>
          <option value={60}>60 秒</option>
        </select>
      </div>

      <div className="form-feedback">
        {error && <span className="err">× {error}</span>}
      </div>
    </Modal>
  );
}
