interface ServerLabelSource {
  name: string;
  host: string;
}

export function formatServerLabel({ name, host }: ServerLabelSource): string {
  const trimmedName = name.trim();
  const trimmedHost = host.trim();
  if (!trimmedHost) {
    return trimmedName;
  }
  if (!trimmedName) {
    return trimmedHost;
  }

  const normalizedName = trimmedName.toLocaleLowerCase();
  const normalizedHost = trimmedHost.toLocaleLowerCase();
  const suffixes = [
    `（${trimmedHost}）`,
    `(${trimmedHost})`,
    trimmedHost,
  ];
  const matchedSuffix = suffixes.find((suffix) =>
    normalizedName.endsWith(suffix.toLocaleLowerCase()),
  );
  if (!matchedSuffix) {
    return `${trimmedName}（${trimmedHost}）`;
  }

  const baseName = trimmedName
    .slice(0, -matchedSuffix.length)
    .replace(/[\s·\-—]+$/u, "")
    .trim();
  if (!baseName || baseName.toLocaleLowerCase() === normalizedHost) {
    return trimmedHost;
  }
  return `${baseName}（${trimmedHost}）`;
}
