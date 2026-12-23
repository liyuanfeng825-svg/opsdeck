import { useCallback, useEffect, useState } from "react";
import {
  clearTrash,
  deleteTrashItem,
  listTrash,
  restoreTrashItem,
} from "../api/client";
import type { TrashEntry } from "../types/api";
import { FileContextMenu } from "./FileContextMenu";
import { Modal } from "./Modal";

interface TrashModalProps {
  source: string;
  sourceLabel: string;
  onClose: () => void;
  onChanged: () => void;
}

interface TrashMenu {
  x: number;
  y: number;
  item: TrashEntry;
}

export function TrashModal({
  source,
  sourceLabel,
  onClose,
  onChanged,
}: TrashModalProps) {
  const [entries, setEntries] = useState<TrashEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [workingId, setWorkingId] = useState("");
  const [clearing, setClearing] = useState(false);
  const [confirmingClear, setConfirmingClear] = useState(false);
  const [pendingDelete, setPendingDelete] = useState<TrashEntry | null>(null);
  const [menu, setMenu] = useState<TrashMenu | null>(null);
  const [feedback, setFeedback] = useState<{
    kind: "success" | "error";
    text: string;
  } | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const result = await listTrash(source);
      setEntries(result.entries);
    } catch (reason) {
      setFeedback({
        kind: "error",
        text: reason instanceof Error ? reason.message : "回收站加载失败",
      });
    } finally {
      setLoading(false);
    }
  }, [source]);

  useEffect(() => {
    void load();
  }, [load]);

  const restore = async (item: TrashEntry) => {
    setWorkingId(item.id);
    setFeedback(null);
    try {
      await restoreTrashItem(source, item.id);
      setEntries((current) => current.filter((entry) => entry.id !== item.id));
      setFeedback({ kind: "success", text: `${item.name} 已恢复到原位置` });
      onChanged();
    } catch (reason) {
      setFeedback({
        kind: "error",
        text: reason instanceof Error ? reason.message : "恢复失败",
      });
    } finally {
      setWorkingId("");
    }
  };

  const remove = async () => {
    if (!pendingDelete) {
      return;
    }
    const item = pendingDelete;
    setWorkingId(item.id);
    setFeedback(null);
    try {
      await deleteTrashItem(source, item.id);
      setEntries((current) => current.filter((entry) => entry.id !== item.id));
      setPendingDelete(null);
      setFeedback({ kind: "success", text: `${item.name} 已永久删除` });
      onChanged();
    } catch (reason) {
      setFeedback({
        kind: "error",
        text: reason instanceof Error ? reason.message : "永久删除失败",
      });
    } finally {
      setWorkingId("");
    }
  };

  const clearAll = async () => {
    if (!entries.length || clearing) {
      return;
    }
    setClearing(true);
    setFeedback(null);
    try {
      const result = await clearTrash(source);
      setEntries([]);
      setConfirmingClear(false);
      setFeedback({
        kind: "success",
        text: `已永久删除回收站中的 ${result.deleted} 项`,
      });
      onChanged();
    } catch (reason) {
      setFeedback({
        kind: "error",
        text: reason instanceof Error ? reason.message : "清空回收站失败",
      });
    } finally {
      setClearing(false);
    }
  };

  return (
    <>
      <Modal
        title={`回收站 · ${sourceLabel}`}
        width={620}
        onClose={onClose}
        footer={
          pendingDelete ? (
            <>
              <span className="trash-confirm-hint">
                永久删除后无法恢复
              </span>
              <button
                className="btn"
                type="button"
                disabled={Boolean(workingId)}
                onClick={() => setPendingDelete(null)}
              >
                取消
              </button>
              <button
                className="btn danger"
                type="button"
                disabled={Boolean(workingId)}
                onClick={() => void remove()}
              >
                {workingId ? "删除中…" : "永久删除"}
              </button>
            </>
          ) : confirmingClear ? (
            <>
              <span className="trash-confirm-hint">
                将永久删除全部 {entries.length} 项，且无法恢复
              </span>
              <button
                className="btn"
                type="button"
                disabled={clearing}
                onClick={() => setConfirmingClear(false)}
              >
                取消
              </button>
              <button
                className="btn danger"
                type="button"
                disabled={clearing}
                onClick={() => void clearAll()}
              >
                {clearing ? "清空中…" : "全部永久删除"}
              </button>
            </>
          ) : (
            <button className="btn" type="button" onClick={onClose}>
              关闭
            </button>
          )
        }
      >
        <div className="trash-toolbar">
          <span>这里只显示当前服务器的已删除项目。</span>
          <div className="trash-toolbar-actions">
            <button
              className="btn danger"
              type="button"
              disabled={
                loading ||
                clearing ||
                Boolean(workingId) ||
                entries.length === 0
              }
              onClick={() => {
                setPendingDelete(null);
                setConfirmingClear(true);
              }}
            >
              清空回收站
            </button>
            <button
              className="btn"
              type="button"
              disabled={loading || clearing}
              onClick={() => void load()}
            >
              刷新
            </button>
          </div>
        </div>
        {feedback && (
          <div className={`trash-feedback ${feedback.kind}`}>
            {feedback.text}
          </div>
        )}
        {loading ? (
          <div className="trash-empty">正在读取回收站…</div>
        ) : entries.length ? (
          <div className="trash-list" role="list">
            {entries.map((item) => (
              <div
                className="trash-row"
                key={item.id}
                role="listitem"
                onContextMenu={(event) => {
                  event.preventDefault();
                  setMenu({ x: event.clientX, y: event.clientY, item });
                }}
              >
                <div className="trash-main">
                  <strong>{item.name}</strong>
                  <span>原位置：{item.originalPath}</span>
                  <small>
                    {item.type === "dir" ? "目录" : "文件"} · 删除于{" "}
                    {new Date(item.deletedAt * 1000).toLocaleString()}
                  </small>
                </div>
                <div className="trash-row-actions">
                  <button
                    className="btn"
                    type="button"
                    disabled={Boolean(workingId)}
                    onClick={() => void restore(item)}
                  >
                    {workingId === item.id ? "处理中…" : "恢复"}
                  </button>
                  <button
                    className="btn danger"
                    type="button"
                    disabled={Boolean(workingId)}
                    onClick={() => setPendingDelete(item)}
                  >
                    永久删除
                  </button>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <div className="trash-empty">
            <strong>回收站是空的</strong>
            <span>删除的文件或目录会暂存在这里。</span>
          </div>
        )}
        {pendingDelete && (
          <div className="trash-pending">
            将永久删除 <b>{pendingDelete.name}</b>，原位置：
            {pendingDelete.originalPath}
          </div>
        )}
      </Modal>
      {menu && (
        <FileContextMenu
          x={menu.x}
          y={menu.y}
          label={`${menu.item.name} 回收站操作`}
          onClose={() => setMenu(null)}
          items={[
            {
              id: "restore",
              label: "恢复到原位置",
              disabled: Boolean(workingId),
              onSelect: () => void restore(menu.item),
            },
            {
              id: "purge",
              label: "永久删除…",
              danger: true,
              separatorBefore: true,
              disabled: Boolean(workingId),
              onSelect: () => setPendingDelete(menu.item),
            },
          ]}
        />
      )}
    </>
  );
}
