import { useState, type FormEvent } from "react";
import { Modal } from "./Modal";

interface TextActionModalProps {
  title: string;
  description: string;
  label: string;
  initialValue: string;
  confirmLabel: string;
  busyLabel: string;
  placeholder?: string;
  onClose: () => void;
  validate?: (value: string) => string;
  onConfirm: (value: string) => Promise<void>;
}

export function TextActionModal({
  title,
  description,
  label,
  initialValue,
  confirmLabel,
  busyLabel,
  placeholder,
  onClose,
  validate,
  onConfirm,
}: TextActionModalProps) {
  const [value, setValue] = useState(initialValue);
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const normalized = value.trim();
    const validationError =
      validate?.(normalized) ??
      (normalized ? "" : `${label}不能为空`);
    if (validationError) {
      setError(validationError);
      return;
    }
    setSubmitting(true);
    setError("");
    try {
      await onConfirm(normalized);
      onClose();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : `${confirmLabel}失败`);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      title={title}
      width={430}
      onClose={onClose}
      footer={
        <>
          <button className="btn" type="button" onClick={onClose}>
            取消
          </button>
          <button
            className="btn primary"
            type="submit"
            form="text-action-form"
            disabled={submitting}
          >
            {submitting ? busyLabel : confirmLabel}
          </button>
        </>
      }
    >
      <form
        id="text-action-form"
        className="modal-form"
        onSubmit={submit}
      >
        <div className="tip">{description}</div>
        <div className="row">
          <label htmlFor="text-action-value">{label}</label>
          <input
            id="text-action-value"
            value={value}
            placeholder={placeholder}
            autoFocus
            onChange={(event) => setValue(event.target.value)}
          />
        </div>
        <div className="form-feedback">
          {error && <span className="err">× {error}</span>}
        </div>
      </form>
    </Modal>
  );
}
