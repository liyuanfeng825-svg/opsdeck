import { useState, type FormEvent } from "react";
import { validateEntryName } from "../utils/pathValidation";
import { Modal } from "./Modal";

interface MkdirModalProps {
  location: string;
  onClose: () => void;
  onConfirm: (name: string) => Promise<void>;
}

export function MkdirModal({
  location,
  onClose,
  onConfirm,
}: MkdirModalProps) {
  const [name, setName] = useState("");
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const value = name.trim();
    const nameError = validateEntryName(value, "目录名称");
    if (nameError) {
      setError(nameError);
      return;
    }

    setSubmitting(true);
    setError("");
    try {
      await onConfirm(value);
      onClose();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "新建目录失败");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      title="新建目录"
      width={380}
      onClose={onClose}
      footer={
        <>
          <button className="btn" type="button" onClick={onClose}>
            取消
          </button>
          <button
            className="btn primary"
            type="submit"
            form="mkdir-form"
            disabled={submitting}
          >
            {submitting ? "创建中…" : "创建"}
          </button>
        </>
      }
    >
      <form id="mkdir-form" className="modal-form" onSubmit={handleSubmit}>
        <div className="row">
          <label htmlFor="mkdir-location">位置</label>
          <input id="mkdir-location" value={location} disabled />
        </div>
        <div className="row">
          <label htmlFor="mkdir-name">名称</label>
          <input
            id="mkdir-name"
            value={name}
            placeholder="new_folder"
            autoFocus
            onChange={(event) => setName(event.target.value)}
          />
        </div>
        <div className="form-feedback">
          {error && <span className="err">× {error}</span>}
        </div>
      </form>
    </Modal>
  );
}
