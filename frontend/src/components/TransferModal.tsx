import { useState } from "react";
import { Modal } from "./Modal";

interface TransferModalProps {
  sourceLabel: string;
  sourcePath: string;
  names: string[];
  onClose: () => void;
  onConfirm: (
    onStarted?: () => void,
  ) => Promise<void>;
}

export function TransferModal({
  sourceLabel,
  sourcePath,
  names,
  onClose,
  onConfirm,
}: TransferModalProps) {
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const submit = async () => {
    setSubmitting(true);
    setError("");
    let started = false;
    try {
      await onConfirm(() => {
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
          reason instanceof Error ? reason.message : "创建下载任务失败",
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
      title="下载"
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
            {submitting ? "创建任务中…" : "下载"}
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
        <input value="浏览器下载" disabled />
      </div>
      <div className="row">
        <label htmlFor="transfer-target-path">保存位置</label>
        <input
          id="transfer-target-path"
          value="浏览器默认下载目录"
          disabled
        />
      </div>
      <div className="form-feedback">
        {error && <span className="err">× {error}</span>}
      </div>
    </Modal>
  );
}
