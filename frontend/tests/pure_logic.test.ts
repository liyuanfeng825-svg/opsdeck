import assert from "node:assert/strict";
import crypto from "node:crypto";
import test from "node:test";

import { fallbackSha256Hex, sha256Hex } from "../src/api/sha256.ts";
import {
  averageTransferSpeed,
  formatBytes,
  formatDuration,
  joinPath,
  parentPath,
} from "../src/utils/format.ts";
import {
  validateAbsolutePath,
  validateEntryName,
} from "../src/utils/pathValidation.ts";
import {
  selectAllFileEntries,
  updateFileSelection,
} from "../src/utils/fileSelection.ts";
import { resolveDefaultRightPaneSource } from "../src/utils/paneDefaults.ts";
import { formatServerLabel } from "../src/utils/serverLabel.ts";

test("fallbackSha256Hex and sha256Hex match Node crypto SHA-256", async () => {
  const samples = [
    "",
    "hello opsdeck",
    "a".repeat(64),
    "中文路径与分片校验内容-1234567890",
  ];
  for (const sample of samples) {
    const expected = crypto.createHash("sha256").update(sample, "utf8").digest("hex");
    assert.equal(
      fallbackSha256Hex(new TextEncoder().encode(sample)),
      expected,
    );
    assert.equal(await sha256Hex(new Blob([sample])), expected);
  }
});

test("format helpers format bytes, durations, and posix paths", () => {
  assert.equal(formatBytes(undefined), "");
  assert.equal(formatBytes(512), "512 B");
  assert.equal(formatBytes(2048), "2.0 KB");
  assert.equal(formatBytes(5 * 1024 * 1024), "5.0 MB");

  assert.equal(formatDuration(5900), "00:05");
  assert.equal(formatDuration(5100, true), "00:06");
  assert.equal(formatDuration(3661_000), "1:01:01");
  assert.equal(averageTransferSpeed(0, 1000), null);
  assert.equal(averageTransferSpeed(1024, 0), null);
  assert.equal(averageTransferSpeed(10 * 1024 * 1024, 2000), 5 * 1024 * 1024);

  assert.equal(joinPath("/", "etc"), "/etc");
  assert.equal(joinPath("/var/log/", "nginx"), "/var/log/nginx");
  assert.equal(parentPath("/"), "/");
  assert.equal(parentPath("/var/log/nginx"), "/var/log");
  assert.equal(parentPath("/var"), "/");
});

test("pathValidation rejects traversal and invalid entry names", () => {
  assert.equal(validateEntryName("report.zip"), "");
  assert.notEqual(validateEntryName(""), "");
  assert.notEqual(validateEntryName(".."), "");
  assert.notEqual(validateEntryName("a/b"), "");
  assert.notEqual(validateEntryName("a\\b"), "");

  assert.equal(validateAbsolutePath("/var/log"), "");
  assert.notEqual(validateAbsolutePath("relative/path"), "");
  assert.notEqual(validateAbsolutePath("/safe/../escape"), "");
});

test("file selection supports single, ctrl toggle, shift range, and select all", () => {
  const names = ["a.txt", "b.txt", "c.txt", "d.txt"];
  const single = updateFileSelection(
    new Set(),
    names,
    "b.txt",
    null,
    { toggle: false, range: false },
  );
  assert.deepEqual([...single.selected], ["b.txt"]);
  assert.equal(single.anchor, "b.txt");

  const toggled = updateFileSelection(
    single.selected,
    names,
    "d.txt",
    single.anchor,
    { toggle: true, range: false },
  );
  assert.deepEqual([...toggled.selected], ["b.txt", "d.txt"]);

  const removed = updateFileSelection(
    toggled.selected,
    names,
    "b.txt",
    toggled.anchor,
    { toggle: true, range: false },
  );
  assert.deepEqual([...removed.selected], ["d.txt"]);

  const range = updateFileSelection(
    new Set(["d.txt"]),
    names,
    "c.txt",
    "b.txt",
    { toggle: false, range: true },
  );
  assert.deepEqual([...range.selected], ["b.txt", "c.txt"]);
  assert.equal(range.anchor, "b.txt");

  const additiveRange = updateFileSelection(
    new Set(["d.txt"]),
    names,
    "c.txt",
    "b.txt",
    { toggle: true, range: true },
  );
  assert.deepEqual([...additiveRange.selected], ["d.txt", "b.txt", "c.txt"]);
  assert.deepEqual([...selectAllFileEntries(names)], names);
});

test("formatServerLabel avoids duplicating host suffixes", () => {
  assert.equal(
    formatServerLabel({ name: "web-01", host: "10.0.0.1" }),
    "web-01（10.0.0.1）",
  );
  assert.equal(
    formatServerLabel({ name: "web-01（10.0.0.1）", host: "10.0.0.1" }),
    "web-01（10.0.0.1）",
  );
  assert.equal(
    formatServerLabel({ name: "10.0.0.1", host: "10.0.0.1" }),
    "10.0.0.1",
  );
});

test("default file pane picks the first connected secondary server", () => {
  const servers = [
    { id: "main", status: "connected" as const },
    { id: "secondary-pending", status: "connecting" as const },
    { id: "secondary", status: "connected" as const },
    { id: "third", status: "connected" as const },
  ];

  assert.deepEqual(resolveDefaultRightPaneSource("main", servers, false), {
    settled: true,
    source: "secondary",
  });
  assert.deepEqual(
    resolveDefaultRightPaneSource("main", servers, true),
    { settled: false, source: null },
  );
  assert.deepEqual(
    resolveDefaultRightPaneSource("main", [
      { id: "main", status: "connected" },
      { id: "secondary-pending", status: "connecting" },
      { id: "secondary-failed", status: "failed" },
    ]),
    { settled: false, source: null },
  );
  assert.deepEqual(
    resolveDefaultRightPaneSource(
      "main",
      [
        { id: "main", status: "connected" },
        { id: "secondary-failed", status: "failed" },
      ],
      false,
    ),
    { settled: true, source: null },
  );
});
