import assert from "node:assert/strict";
import test from "node:test";

import type { ActiveTransferStatus } from "../src/types/workspace.ts";
import {
  nextTransferSequence,
  persistTransferQueue,
  restoreTransferQueue,
} from "../src/utils/transferPersistence.ts";

class MemoryStorage {
  private readonly values = new Map<string, string>();

  get length(): number {
    return this.values.size;
  }

  clear(): void {
    this.values.clear();
  }

  getItem(key: string): string | null {
    return this.values.get(key) ?? null;
  }

  key(index: number): string | null {
    return [...this.values.keys()][index] ?? null;
  }

  removeItem(key: string): void {
    this.values.delete(key);
  }

  setItem(key: string, value: string): void {
    this.values.set(key, value);
  }
}

function transfer(
  overrides: Partial<ActiveTransferStatus> = {},
): ActiveTransferStatus {
  return {
    runId: "transfer-3",
    action: "copy",
    label: "report.zip · source → target",
    doneBytes: 40,
    totalBytes: 100,
    startedAt: 1_000,
    status: "uploading",
    message: "正在直连传输压缩包…",
    taskId: "task-1",
    route: "direct",
    stage: "transferring",
    refreshPanes: [
      { pane: "left", source: "source", path: "/data" },
      { pane: "right", source: "target", path: "/backup" },
    ],
    ...overrides,
  };
}

function plain(value: unknown): unknown {
  return JSON.parse(JSON.stringify(value));
}

test("transfer queue round-trips active metadata and completed history", () => {
  const storage = new MemoryStorage();
  const active = transfer();
  const history = transfer({
    runId: "compress-8",
    action: "compress",
    label: "logs → logs.zip",
    taskId: "archive-1",
    status: "success",
    doneBytes: 100,
    totalBytes: 100,
    finishedAt: 2_000,
    route: undefined,
  });

  persistTransferQueue(storage, "session-a", [active, history]);

  assert.deepEqual(
    plain(restoreTransferQueue(storage, "session-a")),
    plain([active, history]),
  );
  assert.deepEqual(restoreTransferQueue(storage, "session-b"), []);
});

test("restored server task keeps its position in the global run sequence", () => {
  const transfers = [
    transfer({ runId: "transfer-12", taskId: "task-1" }),
    transfer({ runId: "compress-7", action: "compress", taskId: "task-2" }),
    transfer({ runId: "manual" }),
  ];
  assert.equal(nextTransferSequence(transfers), 12);
});

test("invalid or stale persisted queue data is ignored", () => {
  const storage = new MemoryStorage();
  storage.setItem("opsdeck.transfer-queue", "{broken");
  assert.deepEqual(restoreTransferQueue(storage, "session-a"), []);

  storage.setItem(
    "opsdeck.transfer-queue",
    JSON.stringify({
      version: 2,
      owner: "session-a",
      transfers: [transfer()],
    }),
  );
  assert.deepEqual(restoreTransferQueue(storage, "session-a"), []);

  storage.setItem(
    "opsdeck.transfer-queue",
    JSON.stringify({
      version: 1,
      owner: "session-a",
      transfers: [
        transfer(),
        { runId: "bad", action: "unknown", status: "uploading" },
      ],
    }),
  );
  assert.deepEqual(
    plain(restoreTransferQueue(storage, "session-a")),
    plain([transfer()]),
  );
});

test("browser uploads are never presented as resumable after refresh", () => {
  const storage = new MemoryStorage();
  const now = 9_000;
  const cleanup = transfer({
    runId: "transfer-10",
    action: "upload",
    taskId: undefined,
    uploadId: "upload-1",
    source: "target",
    remoteLocation: undefined,
    refreshPanes: [
      { pane: "right", source: "target", path: "/uploads" },
    ],
  });
  const notStarted = transfer({
    runId: "transfer-11",
    action: "upload",
    taskId: undefined,
  });
  persistTransferQueue(storage, "session-a", [cleanup, notStarted]);

  const restored = restoreTransferQueue(storage, "session-a", now);
  assert.equal(restored[0].status, "cancelling");
  assert.equal(restored[0].message, "页面刷新，正在清理未完成上传…");
  assert.equal(restored[0].uploadId, "upload-1");

  assert.equal(restored[1].status, "failed");
  assert.equal(restored[1].finishedAt, now);
  assert.match(restored[1].message, /重新选择文件上传/);
});

test("unrecoverable active identifiers become explicit failures", () => {
  const storage = new MemoryStorage();
  const now = 5_000;
  persistTransferQueue(storage, "session-a", [
    transfer({
      runId: "transfer-20",
      action: "download",
      taskId: undefined,
      downloadId: undefined,
      source: "source",
    }),
    transfer({
      runId: "move-21",
      action: "move",
      taskId: undefined,
    }),
  ]);

  const restored = restoreTransferQueue(storage, "session-a", now);
  assert.deepEqual(
    restored.map((task) => task.status),
    ["failed", "failed"],
  );
  assert.ok(restored.every((task) => task.finishedAt === now));
  assert.match(restored[0].message, /重新下载/);
  assert.match(restored[1].message, /无法恢复进度/);
});
