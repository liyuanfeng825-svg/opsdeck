import { useState } from "react";
import type { ServerItem, TransferType } from "../types/api";
import { formatServerLabel } from "../utils/serverLabel";
import { Modal } from "./Modal";

interface TransferTarget {
  source: string;
  label: string;
}

interface TransferModalProps {
  type: Extract<TransferType, "upload" | "download">;
  sourceLabel: string;
  sourcePath: string;
  names: string[];
  servers: ServerItem[];
  initialTargetSource: string;
  initialTargetPath: string;
  onClose: () => void;
  onConfirm: (
    targetSource: string,
    targetPath: string,
    onProgress?: (doneBytes: number, totalBytes: number) => void,
  ) => Promise<void>;
}

export function TransferModal({
  type,
  sourceLabel,
  sourcePath,
  names,
  servers,
  initialTargetSource,
  initialTargetPath,
  onClose,
  onConfirm,
}: TransferModalProps) {
  const [targetSource, setTargetSource] = useState(initialTargetSource);
  const [targetPath, setTargetPath] = useState(initialTargetPath);
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const targets: TransferTarget[] =
    type === "upload"
      ? servers
          .filter((server) => server.status === "connected")
          .map((server) => ({
            source: server.id,
            label: formatServerLabel(server),
          }))
      : [{ source: "local", label: "浏览器下载" }];

  const submit = async () => {
    const path = targetPath.trim();
    if (type === "upload" && !path.startsWith("/")) {
      setError("目标路径必须是以 / 开头的绝对路径");
      return;
    }
    if (!targetSource) {
      setError("没有可用的目标位置");
      return;
    }

    setSubmitting(true);
    setError("");
    let started = false;
    try {
      await onConfirm(targetSource, path, () => {
        if (!started) {
          started = true;
          onClose();
        }
      });
      if (!started) {
        onClose();
      }
    } catch (reason) {
      if (!started) {
        setError(
          reason instanceof Error ? reason.message : "创建传输任务失败",
        );
      }
    } finally {
      if (!started) {
        setSubmitting(false);
      }
    }
  };

  return (
    <Modal
      title={type === "upload" ? "上传" : "下载"}
      onClose={onClose}
      footer={
        <>
          <button className="btn" type="button" onClick={onClose}>
            取消
          </button>
          <button
            className="btn primary"
            type="button"
            onClick={submit}
            disabled={submitting}
          >
            {submitting
              ? "创建任务中…"
              : type === "upload"
                ? "上传"
                : "下载"}
          </button>
        </>
      }
    >
      <div className="row">
        <label>来源</label>
        <input value={`${sourceLabel}:${sourcePath}`} disabled />
      </div>
      <div className="row">
        <label>文件</label>
        <div className="sel-list">
          {names.map((name) => (
            <div key={name}>▤ {name}</div>
          ))}
        </div>
      </div>
      <div className="row">
        <label>目标位置</label>
        <select
          value={targetSource}
          disabled={type === "download"}
          onChange={(event) => setTargetSource(event.target.value)}
        >
          {targets.map((target) => (
            <option key={target.source} value={target.source}>
              {target.label}
            </option>
          ))}
        </select>
      </div>
      <div className="row">
        <label htmlFor="transfer-target-path">
          {type === "download" ? "保存位置" : "目标目录"}
        </label>
        {type === "download" ? (
          <input
            id="transfer-target-path"
            value="浏览器默认下载目录"
            disabled
          />
        ) : (
          <input
            id="transfer-target-path"
            value={targetPath}
            onChange={(event) => setTargetPath(event.target.value)}
          />
        )}
      </div>
      <div className="form-feedback">
        {error && <span className="err">× {error}</span>}
      </div>
    </Modal>
  );
}
