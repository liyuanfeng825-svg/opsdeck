import { type CSSProperties, useEffect, useState } from "react";
import { getServerHardware } from "../api/client";
import type {
  HardwareSnapshotStatus,
  ServerHardwareSnapshot,
  ServerItem,
} from "../types/api";
import { errorText } from "../utils/format";

const REFRESH_INTERVAL_MS = 5000;

const statusLabels: Record<HardwareSnapshotStatus, string> = {
  ok: "正常",
  partial: "部分不可用",
  unsupported: "暂不支持",
  error: "采集失败",
  disconnected: "未连接",
};

const gpuKindLabels = {
  integrated: "集成显卡",
  discrete: "独立显卡",
  unknown: "显卡",
} as const;

const gpuKindShortLabels = {
  integrated: "核显",
  discrete: "独显",
  unknown: "显卡",
} as const;

const gpuMetricsLabels = {
  needs_driver: "需要驱动",
  unsupported: "仅识别硬件",
  error: "采集异常",
} as const;

const statusClasses: Record<HardwareSnapshotStatus, string> = {
  ok: "ok",
  partial: "warn",
  unsupported: "warn",
  error: "err",
  disconnected: "warn",
};

function formatCapacity(bytes?: number): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes < 0) {
    return "--";
  }
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  let value = bytes;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  const digits = value >= 100 || index === 0 ? 0 : value >= 10 ? 1 : 2;
  return `${value.toFixed(digits)} ${units[index]}`;
}

function formatPercent(value?: number | null): string {
  return value == null || !Number.isFinite(value)
    ? "--"
    : `${Math.round(value)}%`;
}

function percentTone(value?: number | null): string {
  if (value == null) {
    return "";
  }
  return value >= 95 ? "critical" : value >= 85 ? "warning" : "";
}

function formatUpdatedAt(timestamp?: number): string {
  if (!timestamp) {
    return "";
  }
  return new Date(timestamp).toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function withAvailability(
  previous: ServerHardwareSnapshot | null,
  next: ServerHardwareSnapshot,
): ServerHardwareSnapshot {
  if (
    previous?.collectedAt &&
    (next.status === "error" || next.status === "disconnected")
  ) {
    return {
      ...previous,
      status: next.status,
      stale: true,
      error: next.error,
    };
  }
  return next;
}

function compactGpuName(name?: string): string {
  if (!name?.trim()) {
    return "GPU";
  }
  return name
    .trim()
    .replace(/^NVIDIA GeForce\s+/i, "")
    .replace(/^NVIDIA\s+/i, "")
    .replace(/^Intel\(R\)\s+/i, "")
    .replace(/^Intel\s+/i, "");
}

function MetricRing({
  label,
  value,
}: {
  label: string;
  value?: number | null;
}) {
  const normalized = Math.min(100, Math.max(0, value ?? 0));
  return (
    <span
      className={`hardware-ring ${percentTone(value)}`}
      style={
        {
          "--hardware-ring-value": `${normalized}%`,
        } as CSSProperties
      }
      role="img"
      aria-label={`${label} ${formatPercent(value)}`}
    >
      <span>{formatPercent(value)}</span>
    </span>
  );
}

interface ServerHardwareCardProps {
  server: ServerItem;
  onClose: () => void;
}

export function ServerHardwareCard({
  server,
  onClose,
}: ServerHardwareCardProps) {
  const [snapshot, setSnapshot] = useState<ServerHardwareSnapshot | null>(null);
  const [initialLoading, setInitialLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [refreshToken, setRefreshToken] = useState(0);
  const [detailsOpen, setDetailsOpen] = useState(false);

  useEffect(() => {
    setSnapshot(null);
    setLoadError("");
    setInitialLoading(true);
    setDetailsOpen(false);
  }, [server.id]);

  useEffect(() => {
    let disposed = false;
    let busy = false;

    const load = async () => {
      if (busy) {
        return;
      }
      busy = true;
      try {
        const next = await getServerHardware(server.id);
        if (!disposed) {
          setSnapshot((previous) => withAvailability(previous, next));
          setLoadError("");
        }
      } catch (error) {
        if (!disposed) {
          setLoadError(errorText(error, "硬件信息加载失败"));
        }
      } finally {
        busy = false;
        if (!disposed) {
          setInitialLoading(false);
        }
      }
    };

    void load();
    const interval = window.setInterval(() => {
      if (document.visibilityState === "visible") {
        void load();
      }
    }, REFRESH_INTERVAL_MS);
    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        void load();
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      disposed = true;
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [refreshToken, server.id]);

  const cpu = snapshot?.cpu;
  const memory = snapshot?.memory;
  const disk = snapshot?.diskSummary;
  const status = snapshot?.status;
  const provisioning = snapshot?.driverProvisioning;
  const provisioningBusy =
    provisioning?.state === "checking" ||
    provisioning?.state === "installing";
  const displayedStatus = loadError ? "error" : status;
  const memoryTotal =
    memory && memory.totalBytes > 0 ? memory.totalBytes : undefined;
  const diskTotal = disk && disk.totalBytes > 0 ? disk.totalBytes : undefined;
  const memoryPercent =
    memory && memoryTotal
      ? (memory.usedBytes / memoryTotal) * 100
      : null;
  const metrics = [
    {
      label: "CPU",
      value: cpu?.usagePercent,
      detail: cpu?.logicalCores ? `${cpu.logicalCores} 线程` : "--",
      title: "CPU 使用率",
    },
    {
      label: "内存",
      value: memoryPercent,
      detail: `余 ${formatCapacity(
        memoryTotal ? memory?.availableBytes : undefined,
      )}`,
      title: `内存已用 ${formatPercent(memoryPercent)}，共 ${formatCapacity(
        memoryTotal,
      )}`,
    },
    {
      label: "存储",
      value: disk?.usagePercent,
      detail: `余 ${formatCapacity(
        diskTotal ? disk?.availableBytes : undefined,
      )}`,
      title: `本地存储已用 ${formatPercent(
        disk?.usagePercent,
      )}，共 ${formatCapacity(diskTotal)}`,
    },
  ];

  let notice: { tone: string; message: string } | null = null;
  if (loadError) {
    notice = { tone: "err", message: loadError };
  } else if (
    provisioning &&
    provisioning.state !== "installed"
  ) {
    notice = {
      tone:
        provisioning.state === "error"
          ? "err"
          : provisioningBusy
            ? "info"
            : "warn",
      message: provisioning.message,
    };
  } else if (
    snapshot &&
    (snapshot.status === "partial" ||
      snapshot.status === "error" ||
      snapshot.status === "disconnected")
  ) {
    notice = {
      tone: statusClasses[snapshot.status],
      message:
        snapshot.error ||
        snapshot.warnings[0] ||
        "部分指标当前无法读取",
    };
  }

  return (
    <article
      className="hardware-card"
      role="region"
      aria-label={`${server.name} 硬件信息`}
    >
      <header className="hardware-card-head">
        <div className="hardware-card-identity">
          <strong title={server.name}>{server.name}</strong>
          <span title={server.host}>
            {server.host}
            {cpu?.architecture ? ` · ${cpu.architecture}` : ""}
          </span>
        </div>
        <div className="hardware-card-controls">
          {displayedStatus && (
            <span
              className={`hardware-state ${
                provisioningBusy ? "info" : statusClasses[displayedStatus]
              }`}
            >
              <i />
              {provisioningBusy
                ? "配置驱动"
                : statusLabels[displayedStatus]}
              {snapshot?.stale || loadError ? " · 缓存" : ""}
            </span>
          )}
          <button
            className="hardware-close"
            type="button"
            aria-label={`关闭 ${server.name} 硬件信息`}
            title="关闭"
            onClick={onClose}
          >
            ×
          </button>
        </div>
      </header>

      <div className="hardware-card-body">
        {notice && (
          <div className={`hardware-notice ${notice.tone}`}>
            <span>{notice.message}</span>
          </div>
        )}

        {initialLoading && !snapshot ? (
          <div className="hardware-loading" role="status">
            <span className="hardware-spinner" />
            正在读取硬件信息…
          </div>
        ) : !snapshot ? (
          <div className="hardware-empty">
            <strong>暂时无法读取</strong>
            <span>{loadError || "目标服务器没有返回数据"}</span>
            <button
              className="btn"
              type="button"
              onClick={() => setRefreshToken((value) => value + 1)}
            >
              重试
            </button>
          </div>
        ) : (
          <>
            <section
              className="hardware-live"
              aria-label="动态信息"
            >
              <div className="hardware-metrics">
                {metrics.map((metric) => (
                  <div
                    className="hardware-metric"
                    key={metric.label}
                    title={metric.title}
                  >
                    <MetricRing
                      label={metric.label}
                      value={metric.value}
                    />
                    <div className="hardware-metric-copy">
                      <strong>{metric.label}</strong>
                      <span>{metric.detail}</span>
                    </div>
                  </div>
                ))}
              </div>

              <div className="hardware-gpu-list">
                {snapshot.gpus.length === 0 ? (
                  <div className="hardware-gpu-line hardware-gpu-muted">
                    <span>GPU</span>
                    <strong>未检测到</strong>
                  </div>
                ) : (
                  snapshot.gpus.map((gpu) => (
                    <div
                      className="hardware-gpu-line"
                      key={`${gpu.pciAddress || gpu.index}-live`}
                      title={
                        gpu.usagePercent != null
                          ? `${gpu.name || "GPU"}：使用率 ${formatPercent(
                              gpu.usagePercent,
                            )}，显存 ${formatCapacity(
                              gpu.memoryUsedBytes,
                            )} / ${formatCapacity(gpu.memoryTotalBytes)}`
                          : gpu.metricsReason ||
                            gpu.name ||
                            "实时指标不可用"
                      }
                    >
                      <span className="hardware-gpu-name">
                        <i className={gpu.usagePercent != null ? "live" : ""} />
                        {gpuKindShortLabels[gpu.kind || "unknown"]}
                        <b>{compactGpuName(gpu.name)}</b>
                      </span>
                      {gpu.usagePercent != null ? (
                        <span className="hardware-gpu-reading">
                          <strong>{formatPercent(gpu.usagePercent)}</strong>
                          <small>
                            {formatCapacity(gpu.memoryUsedBytes)} /{" "}
                            {formatCapacity(gpu.memoryTotalBytes)}
                          </small>
                        </span>
                      ) : (
                        <span
                          className={`hardware-gpu-unavailable ${
                            gpu.metricsStatus || ""
                          }`}
                        >
                          {gpu.metricsStatus &&
                          gpu.metricsStatus in gpuMetricsLabels
                            ? gpuMetricsLabels[
                                gpu.metricsStatus as keyof typeof gpuMetricsLabels
                              ]
                            : "不可用"}
                        </span>
                      )}
                    </div>
                  ))
                )}
              </div>
            </section>

            <div className="hardware-card-foot">
              <span>
                {snapshot.collectedAt
                  ? `${formatUpdatedAt(snapshot.collectedAt)} 更新`
                  : "等待采集"}
                <em>5 秒刷新</em>
              </span>
              <button
                className="hardware-static-toggle"
                type="button"
                aria-expanded={detailsOpen}
                aria-controls={`hardware-static-${server.id}`}
                onClick={() => setDetailsOpen((value) => !value)}
              >
                固定信息
                <i aria-hidden="true">{detailsOpen ? "▴" : "▾"}</i>
              </button>
            </div>

            {detailsOpen && (
              <section
                className="hardware-static"
                id={`hardware-static-${server.id}`}
                aria-label="固定硬件信息"
              >
                <dl>
                  <div className="wide">
                    <dt>CPU</dt>
                    <dd title={cpu?.model}>{cpu?.model || "--"}</dd>
                  </div>
                  <div>
                    <dt>核心</dt>
                    <dd>
                      {cpu?.physicalCores && cpu.logicalCores
                        ? `${cpu.physicalCores} 核 ${cpu.logicalCores} 线程`
                        : cpu?.logicalCores
                          ? `${cpu.logicalCores} 线程`
                          : "--"}
                    </dd>
                  </div>
                  <div>
                    <dt>内存总容量</dt>
                    <dd>{formatCapacity(memoryTotal)}</dd>
                  </div>
                  <div>
                    <dt>硬盘总容量</dt>
                    <dd>{formatCapacity(diskTotal)}</dd>
                  </div>
                  {snapshot.gpus.map((gpu) => (
                    <div
                      className="wide"
                      key={`${gpu.pciAddress || gpu.index}-static`}
                    >
                      <dt>{gpuKindLabels[gpu.kind || "unknown"]}</dt>
                      <dd title={gpu.name}>
                        {gpu.name || `GPU ${gpu.index}`}
                      </dd>
                    </div>
                  ))}
                </dl>
              </section>
            )}
          </>
        )}
      </div>
    </article>
  );
}
