import { useState } from "react";
import type { ServerItem } from "../types/api";
import { formatServerLabel } from "../utils/serverLabel";
import { Modal } from "./Modal";

interface UploadModalProps {
  servers: ServerItem[];
  initialTargetSource: string;
  initialTargetPath: string;
  onClose: () => void;
  onConfirm: (
    targetSource: string,
    targetPath: string,
    files: File[],
  ) => Promise<void>;
}

function formatBytes(size: number): string {
  if (size < 1024) {
    return `${size} B`;
  }
  if (size < 1024 * 1024) {
    return `${(size / 1024).toFixed(1)} KB`;
  }
  return `${(size / 1024 / 1024).toFixed(1)} MB`;
}

function relativePath(file: File): string {
  return file.webkitRelativePath || file.name;
}

export function UploadModal({
  servers,
  initialTargetSource,
  initialTargetPath,
  onClose,
  onConfirm,
}: UploadModalProps) {
  const connected = servers.filter(
    (server) => server.status === "connected",
  );
  const [targetSource, setTargetSource] = useState(
    connected.some((server) => server.id === initialTargetSource)
      ? initialTargetSource
      : (connected[0]?.id ?? ""),
  );
  const [targetPath, setTargetPath] = useState(initialTargetPath);
  const [files, setFiles] = useState<File[]>([]);
  const [error, setError] = useState("");

  const submit = () => {
    const path = targetPath.trim();
    if (!targetSource) {
      setError("没有可用的目标服务器");
      return;
    }
    if (!path.startsWith("/")) {
      setError("目标路径必须是以 / 开头的绝对路径");
      return;
    }
    if (!files.length) {
      setError("请先选择要上传的文件");
      return;
    }

    setError("");
    try {
      const pendingUpload = onConfirm(targetSource, path, files);
      onClose();
      // 上传失败已在工作区写入进度状态、日志和全局提示。
      void pendingUpload.catch(() => undefined);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "上传失败");
    }
  };

  const totalBytes = files.reduce((total, file) => total + file.size, 0);
  const visibleFiles = files.slice(0, 20);

  return (
    <Modal
      title="上传文件或文件夹"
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
          >
            上传
          </button>
        </>
      }
    >
      <div className="row">
        <label htmlFor="upload-files">选择文件</label>
        <input
          id="upload-files"
          type="file"
          multiple
          onChange={(event) => {
            setFiles(Array.from(event.target.files ?? []));
            event.currentTarget.value = "";
          }}
        />
      </div>
      <div className="row">
        <label htmlFor="upload-folder">选择文件夹</label>
        <input
          id="upload-folder"
          type="file"
          multiple
          webkitdirectory=""
          onChange={(event) => {
            setFiles(Array.from(event.target.files ?? []));
            event.currentTarget.value = "";
          }}
        />
      </div>
      <div className="row">
        <label>
          已选内容
          {files.length > 0
            ? `（${files.length} 个文件，${formatBytes(totalBytes)}）`
            : ""}
        </label>
        <div className="sel-list">
          {files.length ? (
            visibleFiles.map((file) => (
              <div
                key={`${relativePath(file)}-${file.lastModified}-${file.size}`}
              >
                {relativePath(file).includes("/") ? "▸" : "▤"}{" "}
                {relativePath(file)} · {formatBytes(file.size)}
              </div>
            ))
          ) : (
            <span className="tip">尚未选择文件或文件夹</span>
          )}
          {files.length > visibleFiles.length && (
            <div className="tip">
              … 其余 {files.length - visibleFiles.length} 个文件
            </div>
          )}
        </div>
      </div>
      <div className="tip">
        上传开始后可以关闭此窗口，进度会持续显示在文件树下边框。
      </div>
      <div className="row">
        <label htmlFor="upload-target-server">目标服务器</label>
        <select
          id="upload-target-server"
          value={targetSource}
          onChange={(event) => setTargetSource(event.target.value)}
        >
          {connected.map((server) => (
            <option key={server.id} value={server.id}>
              {formatServerLabel(server)}
            </option>
          ))}
        </select>
      </div>
      <div className="row">
        <label htmlFor="upload-target-path">目标目录</label>
        <input
          id="upload-target-path"
          value={targetPath}
          onChange={(event) => setTargetPath(event.target.value)}
        />
      </div>
      <div className="form-feedback">
        {error && <span className="err">× {error}</span>}
      </div>
    </Modal>
  );
}
