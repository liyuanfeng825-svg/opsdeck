#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
用法：
  install-upload-agent.sh \
    --public-url https://upload.example.com \
    --origin https://opsdeck.example.com \
    --cert /path/to/fullchain.pem \
    --key /path/to/privkey.pem

由目标服务器的日常 SSH 用户运行。脚本把提供直传上传和直传下载的
Python 程序安装到该用户目录，并尝试启动 systemd 用户服务。

若由 Nginx 终止 HTTPS，使用：
  --proxy-mode --public-url https://... --origin https://...
此时上传端只监听 127.0.0.1:18443，按 nginx 示例转发，必须关闭请求缓冲。

仅用于隔离局域网速度测试时可显式传入 --insecure-http。此时允许
明文 HTTP 上传、下载和跨域来源；生产环境不要启用。

本机开发页面 http://127.0.0.1:5173 和 http://localhost:5173 可以作为
origin；它们只用于浏览器位于本机回环地址的情况。其他 origin 必须
使用 https://。不要用 root 安装。
EOF
}

public_url=""
origin=""
cert=""
key=""
host="0.0.0.0"
port="18443"
proxy_mode="no"
insecure_http="no"
allow_root="no"
part_bytes=$((16 * 1024 * 1024))
lease_seconds=120
ticket_seconds=60

while [[ $# -gt 0 ]]; do
  case "$1" in
    --public-url) public_url="${2:-}"; shift 2 ;;
    --origin) origin="${2:-}"; shift 2 ;;
    --cert) cert="${2:-}"; shift 2 ;;
    --key) key="${2:-}"; shift 2 ;;
    --listen-host) host="${2:-}"; shift 2 ;;
    --listen-port) port="${2:-}"; shift 2 ;;
    --part-bytes) part_bytes="${2:-}"; shift 2 ;;
    --lease-seconds) lease_seconds="${2:-}"; shift 2 ;;
    --ticket-seconds) ticket_seconds="${2:-}"; shift 2 ;;
    --proxy-mode) proxy_mode="yes"; host="127.0.0.1"; shift ;;
    --insecure-http) insecure_http="yes"; shift ;;
    --allow-root) allow_root="yes"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数：$1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ "${EUID}" -eq 0 && "${allow_root}" != "yes" ]]; then
  echo "拒绝以 root 安装。请使用日常 SSH 用户，或明确传入 --allow-root。" >&2
  exit 1
fi
if [[ -z "${public_url}" || -z "${origin}" ]]; then
  echo "必须提供 --public-url 和 --origin。" >&2
  usage >&2
  exit 2
fi
if [[ "${insecure_http}" == "no" && "${public_url}" != https://* ]]; then
  echo "public-url 必须使用 https://；临时测试请显式传 --insecure-http。" >&2
  exit 2
fi
if [[ "${insecure_http}" == "yes" && "${public_url}" != http://* && "${public_url}" != https://* ]]; then
  echo "public-url 必须是 http:// 或 https://。" >&2
  exit 2
fi
if [[ "${insecure_http}" == "no" && "${origin}" != https://* && ! "${origin}" =~ ^http://(127\.0\.0\.1|localhost)(:[0-9]+)?$ ]]; then
  echo "origin 必须是 https://，或本机回环开发地址。" >&2
  exit 2
fi
if [[ "${insecure_http}" == "yes" && "${origin}" != http://* && "${origin}" != https://* ]]; then
  echo "insecure-http 模式下 origin 必须是 http:// 或 https://。" >&2
  exit 2
fi
if [[ "${proxy_mode}" == "no" && "${insecure_http}" == "no" && ( -z "${cert}" || -z "${key}" ) ]]; then
  echo "直接提供 HTTPS 时必须传入 --cert 和 --key。" >&2
  exit 2
fi

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source_file="${script_dir}/opsdeck_upload_agent.py"
binary_dir="${HOME}/.local/bin"
config_dir="${HOME}/.config/opsdeck-upload-agent"
state_dir="${HOME}/.local/share/opsdeck-upload-agent"
target="${binary_dir}/opsdeck-upload-agent"
config="${config_dir}/config.json"
unit_dir="${HOME}/.config/systemd/user"
unit="${unit_dir}/opsdeck-upload-agent.service"

command -v python3 >/dev/null || { echo "目标服务器需要 python3。" >&2; exit 1; }
mkdir -p "${binary_dir}" "${config_dir}" "${state_dir}" "${unit_dir}"
chmod 700 "${config_dir}" "${state_dir}"
install -m 755 "${source_file}" "${target}"

OPSDECK_PUBLIC_URL="${public_url%/}" \
OPSDECK_ORIGIN="${origin%/}" \
OPSDECK_CERT="${cert}" \
OPSDECK_KEY="${key}" \
OPSDECK_HOST="${host}" \
OPSDECK_PORT="${port}" \
OPSDECK_PROXY_MODE="${proxy_mode}" \
OPSDECK_INSECURE_HTTP="${insecure_http}" \
OPSDECK_PART_BYTES="${part_bytes}" \
OPSDECK_LEASE_SECONDS="${lease_seconds}" \
OPSDECK_TICKET_SECONDS="${ticket_seconds}" \
OPSDECK_STATE_DIR="${state_dir}" \
python3 - <<'PY'
import json
import os
from pathlib import Path

config_path = Path.home() / ".config/opsdeck-upload-agent/config.json"
config = {
    "publicUrl": os.environ["OPSDECK_PUBLIC_URL"],
    "allowedOrigins": [os.environ["OPSDECK_ORIGIN"]],
    "listenHost": os.environ["OPSDECK_HOST"],
    "listenPort": int(os.environ["OPSDECK_PORT"]),
    "tlsCert": os.environ["OPSDECK_CERT"],
    "tlsKey": os.environ["OPSDECK_KEY"],
    "proxyMode": os.environ["OPSDECK_PROXY_MODE"] == "yes",
    "allowInsecureHttp": os.environ["OPSDECK_INSECURE_HTTP"] == "yes",
    "partBytes": int(os.environ["OPSDECK_PART_BYTES"]),
    "leaseSeconds": int(os.environ["OPSDECK_LEASE_SECONDS"]),
    "ticketSeconds": int(os.environ["OPSDECK_TICKET_SECONDS"]),
    "checkpointBytes": 32 * 1024 * 1024,
    "retentionSeconds": 24 * 60 * 60,
    "stateDir": os.environ["OPSDECK_STATE_DIR"],
}
config_path.write_text(
    json.dumps(config, ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
)
config_path.chmod(0o600)
PY

cat > "${unit}" <<EOF
[Unit]
Description=OpsDeck direct transfer agent
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/env python3 %h/.local/bin/opsdeck-upload-agent serve
Restart=on-failure
RestartSec=2
NoNewPrivileges=true
UMask=0077

[Install]
WantedBy=default.target
EOF

echo "已安装：${target}"
echo "配置：${config}"
if command -v systemctl >/dev/null && systemctl --user daemon-reload 2>/dev/null; then
  systemctl --user enable --now opsdeck-upload-agent.service
  systemctl --user --no-pager --full status opsdeck-upload-agent.service || true
else
  echo "未检测到可用的 systemd 用户实例。可前台启动："
  echo "  ${target} serve"
fi
echo "请确认登录用户已启用 lingering，或让现有反向代理启动/守护该进程。"
