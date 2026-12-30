import type { ServerItem } from "../types/api";

export interface DefaultRightPaneResolution {
  settled: boolean;
  source: string | null;
}

export function resolveDefaultRightPaneSource(
  mainSource: string,
  servers: Pick<ServerItem, "id" | "status">[],
  loading: boolean,
): DefaultRightPaneResolution {
  if (
    loading ||
    !servers.some((server) => server.id === mainSource)
  ) {
    return { settled: false, source: null };
  }
  const source =
    servers.find(
      (server) =>
        server.id !== mainSource && server.status === "connected",
    )?.id ?? null;
  if (source) {
    return { settled: true, source };
  }
  return {
    settled: !servers.some((server) => server.status === "connecting"),
    source: null,
  };
}
