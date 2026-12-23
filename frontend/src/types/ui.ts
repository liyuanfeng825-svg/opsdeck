export interface OperationLog {
  id: string;
  time: string;
  action: string;
  object: string;
  from?: string;
  to?: string;
  result: "success" | "failed" | "info";
  message: string;
}

export interface BatchRequest {
  id: string;
  targets: string[];
  mode: "cmd" | "script";
  command: string;
  scripts: BatchScript[];
  timeoutSec: number;
}

export interface BatchScript {
  id: string;
  name: string;
  content: string;
  size: number;
}

export interface TerminalServerRequest {
  serverId: string;
  nonce: number;
}
