import { useEffect, useRef, useState, type FormEvent } from "react";
import { Modal } from "./Modal";

interface ExtractZipModalProps {
  outputName: string;
  destination: string;
  location: string;
  onClose: () => void;
  onConfirm: (outputName: string, destination: string) => Promise<void>;
}

export function ExtractZipModal({
  outputName: initialOutputName,
  destination: initialDestination,
  location,
  onClose,
  onConfirm,
}: ExtractZipModalProps) {
  const nameInputRef = useRef<HTMLInputElement>(null);
  const [outputName, setOutputName] = useState(initialOutputName);
  const [destination, setDestination] = useState(initialDestination);
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    const frame = window.requestAnimationFrame(() => {
      const input = nameInputRef.current;
      if (!input) {
        return;
      }
      input.focus();
      input.select();
    });
    return () => window.cancelAnimationFrame(frame);
  }, [initialOutputName]);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const nextName = outputName.trim();
    const nextDestination = destination.trim();
    if (
      !nextName ||
      nextName === "." ||
      nextName === ".." ||
      /[\\/]/.test(nextName) ||
      nextName.includes("\0")
    ) {
      setError("名称无效，不能包含路径分隔符");
      return;
    }
    if (!nextDestination.startsWith("/")) {
      setError("目标目录必须使用绝对路径");
      return;
    }
    if (
      nextDestination.split("/").includes("..") ||
      nextDestination.includes("\0")
    ) {
      setError("目标目录路径无效");
      return;
    }

    setSubmitting(true);
    setError("");
    try {
      await onConfirm(nextName, nextDestination);
      onClose();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "解压失败");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      title="解压 ZIP 压缩包"
      width={480}
      onClose={onClose}
      footer={
        <>
          <button className="btn" type="button" onClick={onClose}>
            取消
          </button>
          <button
            className="btn primary"
            type="submit"
            form="extract-zip-form"
            disabled={submitting}
          >
            {submitting ? "解压中…" : "解压"}
          </button>
        </>
      }
    >
      <form id="extract-zip-form" className="modal-form" onSubmit={submit}>
        <div className="tip">位置：{location}</div>
        <div className="row">
          <label htmlFor="extract-zip-output-name">解压后名称</label>
          <input
            ref={nameInputRef}
            id="extract-zip-output-name"
            value={outputName}
            onChange={(event) => setOutputName(event.target.value)}
          />
        </div>
        <div className="row">
          <label htmlFor="extract-zip-destination">解压到目录</label>
          <input
            id="extract-zip-destination"
            value={destination}
            placeholder="/path/to/destination"
            onChange={(event) => setDestination(event.target.value)}
          />
        </div>
        <div className="form-feedback">
          {error && <span className="err">× {error}</span>}
        </div>
      </form>
    </Modal>
  );
}
