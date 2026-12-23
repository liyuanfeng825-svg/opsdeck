export function formatBytes(size?: number): string {
  if (size == null) {
    return "";
  }
  if (size < 1024) {
    return `${size} B`;
  }
  if (size < 1024 * 1024) {
    return `${(size / 1024).toFixed(1)} KB`;
  }
  if (size < 1024 * 1024 * 1024) {
    return `${(size / 1024 / 1024).toFixed(1)} MB`;
  }
  return `${(size / 1024 / 1024 / 1024).toFixed(1)} GB`;
}

export function formatDuration(milliseconds: number, roundUp = false): string {
  const totalSeconds = Math.max(
    0,
    roundUp
      ? Math.ceil(milliseconds / 1000)
      : Math.floor(milliseconds / 1000),
  );
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const twoDigits = (value: number) => String(value).padStart(2, "0");
  return hours > 0
    ? `${hours}:${twoDigits(minutes)}:${twoDigits(seconds)}`
    : `${twoDigits(minutes)}:${twoDigits(seconds)}`;
}

export function averageTransferSpeed(
  doneBytes: number,
  elapsedMilliseconds: number,
): number | null {
  if (
    !Number.isFinite(doneBytes) ||
    !Number.isFinite(elapsedMilliseconds) ||
    doneBytes <= 0 ||
    elapsedMilliseconds <= 0
  ) {
    return null;
  }
  return doneBytes / (elapsedMilliseconds / 1000);
}

export function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

export function currentTime(): string {
  return new Date().toTimeString().slice(0, 8);
}

export function joinPath(base: string, name: string): string {
  return base === "/" ? `/${name}` : `${base.replace(/\/$/, "")}/${name}`;
}

export function parentPath(path: string): string {
  if (path === "/") {
    return "/";
  }
  const parts = path.split("/").filter(Boolean);
  parts.pop();
  return parts.length ? `/${parts.join("/")}` : "/";
}
