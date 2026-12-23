<div align="center">

# OpsDeck

**轻量级浏览器 SSH 运维工作台**

多服务器连接、双栏文件管理、Web 终端与批量 Bash 执行

![React](https://img.shields.io/badge/React-19.2-61DAFB?logo=react&logoColor=20232A)
![Vite](https://img.shields.io/badge/Vite-7.2-646CFF?logo=vite&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.165-009688?logo=fastapi&logoColor=white)
![Paramiko](https://img.shields.io/badge/Paramiko-4.0-2F4F4F)

</div>

---

OpsDeck 是一个运行在浏览器中的轻量运维工作台。登录主服务器后，可以在同一页面管理临时与固定服务器、浏览后端本机和远端服务器文件、完成文件传输、打开多个终端，并向多台服务器批量执行 Bash 脚本。

> “本机”指运行 FastAPI 后端的那台机器，不是打开浏览器的电脑。

## 功能特性

| 能力 | 当前实现 |
| --- | --- |
| 登录与会话 | SSH 密码或私钥登录，首次信任固定主机公钥（TOFU，`host_keys.db`），后端维护会话与连接池 |
| 服务器管理 | 添加、测试、刷新、重连和删除服务器，连接时自动配置服务器互传网格与直传端 |
| 固定服务器 | SQLite 持久化，独立凭据使用 Fernet 加密，登录后自动连接并在断线后每 15 秒巡检恢复 |
| 文件管理 | 双栏浏览后端本机与远端 SFTP（列表/平铺视图）、新建目录、重命名、回收站、后台异步 ZIP 压缩/解压 |
| 文件传输 | 浏览器直传上传（分片、SHA-256 校验、暂停/恢复）、浏览器原生可续传下载（进度/速度/耗时/剩余时间/停止）、服务器内/跨服 `rsync` 同盘暂存发布与本地复制/移动 |
| Web 终端 | 基于 WebSocket 与 SSH PTY，多终端共享服务器连接 |
| 批量执行 | 选择多台服务器与命令/多 Bash 文件，通过标记协议与 SSE 流式获取执行状态 |

## 系统架构

```mermaid
flowchart LR
    Browser["React 工作台"] --> API["FastAPI / REST API + SSE"]
    Browser <--> WS["WebSocket /ws/terminal"]
    Browser -- "HTTPS 分片直传 / 下载" --> Agent["目标端 opsdeck-upload-agent"]
    API --> Pool["Paramiko SSH 连接池 (TOFU 校验)"]
    WS --> Pool
    Pool --> Servers["目标 Linux 服务器 / Agent 控制面"]
    API --> Config["SQLite + Fernet"]
```

控制指令、目录操作和终端通道由后端经 Paramiko SSH/SFTP 承载；浏览器大文件上传/下载直接连接目标服务器的 `opsdeck-upload-agent`，跨服务器传输通过目标端之间的 `rsync over SSH` 网格直连，不再经由后端中转。浏览器下载使用一次性表单票据换取 `HttpOnly` Cookie，并交给下载管理器流式落盘；页面通过后端控制通道读取目标端发送进度并支持停止下载，不把文件内容重新聚合进页面内存。服务器复制先写入目标目录内的同文件系统隐藏暂存区，完成校验后再重命名发布。

## 技术栈

| 层级 | 技术 |
| --- | --- |
| 前端 | React 19、TypeScript、Vite |
| 后端 | Python、FastAPI、Uvicorn |
| SSH / SFTP | Paramiko |
| 数据存储 | SQLite |
| 凭据加密 | Cryptography / Fernet |
| 终端通道 | WebSocket + SSH PTY |

## 快速开始

### 1. 启动后端

```bash
cd backend
python -m venv .venv
```

Windows PowerShell：

```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

macOS / Linux：

```bash
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

接口文档：<http://127.0.0.1:8000/docs>

### 2. 启动前端

```bash
cd frontend
npm install
npm run dev
```

打开 <http://localhost:5173>，输入目标服务器地址、端口、用户名和认证信息完成登录。

开发模式下，Vite 会把 `/api` 和 `/ws` 代理到 `127.0.0.1:8000`。

## 配置

浏览器直传需要在目标服务器安装独立直传端，部署方法和安全要求见
[`deploy/upload-agent/README.md`](../deploy/upload-agent/README.md)。
未安装或 HTTPS 不可用时任务会明确失败，不会退回后端中转。服务器之间
的互传由服务器加入时自动准备的指纹和密钥网格直连；旧中转实现仅为
兼容保留，生产入口不再调用。

| 环境变量 | 作用 | 默认值 |
| --- | --- | --- |
| `OPSDECK_DATA_DIR` | 后端 SQLite 数据库与凭据密钥目录 | `backend/data` |
| `OPSDECK_BACKEND_URL` | 前端开发服务器代理 `/api` 与 `/ws` 的后端地址 | `http://127.0.0.1:8000` |
| `VITE_API_BASE_URL` | 前端 API 地址；为空时使用当前站点或 Vite 代理 | 空 |

固定服务器数据保存在：

```text
backend/data/
├── host_keys.db
├── servers.db
├── transfer_jobs.db
└── credential.key
```

## 目录结构

```text
server_manage/
├── backend/
│   ├── app/
│   │   ├── core/          # 鉴权与错误码
│   │   ├── routers/       # REST 与 WebSocket 路由
│   │   ├── schemas/       # Pydantic 数据模型
│   │   └── services/      # SSH、文件、传输、终端与执行逻辑
│   ├── data/              # SQLite 与凭据密钥
│   ├── tests/             # 后端自动化测试
│   └── requirements.txt
├── frontend/
│   ├── src/
│   │   ├── api/           # 后端 REST/SSE/直传请求封装与 SHA-256
│   │   ├── components/    # 登录页、工作台、文件面板、传输抽屉、终端与弹窗组件
│   │   ├── hooks/         # 传输队列与异步任务状态 Hook
│   │   ├── types/         # TypeScript 类型定义
│   │   └── utils/         # 格式化、路径校验与服务器标签工具
│   └── package.json
├── deploy/                # Nginx、systemd 与目标端 opsdeck-upload-agent
└── docs/                  # 契约、架构分析与交付资料
```

## 接口概览

| 模块 | 主要接口 |
| --- | --- |
| 认证 | `POST /api/login`、`POST /api/logout` |
| 服务器 | `GET/POST /api/servers`、`POST /api/servers/test`、重连与删除接口 |
| 文件 | `GET /api/fs/list`、`POST /api/fs/mkdir`、`POST /api/fs/delete` |
| 传输 | `POST /api/transfer`、上传、下载与任务查询接口 |
| 批量执行 | `POST /api/exec/batch`、任务查询、取消与 SSE |
| 终端 | `WS /ws/terminal` |

完整请求与响应模型以后端 OpenAPI 页面为准。

## 验证情况

当前自动化验证结果：

```text
后端：118 项 unittest 全部通过
前端：TypeScript 静态检查、4 项工具测试与生产构建通过
```

复现命令：

```bash
cd backend
python -m unittest discover -s tests -v
```

```bash
cd frontend
npx tsc --noEmit
```

测试使用回环 Paramiko SSH 服务、模拟 SFTP/终端和临时目录，可覆盖后端协议与业务主链路。真实 SSH 环境下的浏览器端到端操作与界面截图仍需补充。

## 已知限制

- 登录会话与批量执行记录保存在进程内存。已开始的浏览器上传持久化在目标端 `state.sqlite3`；服务器复制的恢复记录保存在后端 `transfer_jobs.db`，后端重启后需以同一主服务器端点重新登录才能恢复未完成任务。普通 `local_copy` 不进入恢复队列。
- 递归硬删除目录需显式开启 `recursive`，常规删除操作默认将文件移入 `.opsdeck-trash` 回收站。
- 操作日志目前保存在前端内存，刷新页面后不会保留。

## 安全说明

固定服务器凭据使用 Fernet 加密保存，但 `servers.db` 和 `credential.key` 默认位于同一数据目录，请限制后端与数据目录的访问权限，且切勿提交到公开仓库。主机公钥采用首次信任（TOFU）固定在 `host_keys.db` 中，防止后续中间人密钥变更。

当前版本适合演示、内部验证和受控环境使用。浏览器下载和服务端复制已覆盖中断续取，但真实公网抖动、代理超时与超长下载仍应按 [测试分解](测试分解.md) 做 L3 真机验收；正式部署前还应补服务端操作审计。

<!--
## 界面预览

截图补充后可放在这里。建议使用 docs/images/ 保存图片：

| 登录页 | 工作台 |
| --- | --- |
| ![登录页](images/login.png) | ![工作台](images/workspace.png) |

| 文件传输 | 批量执行 |
| --- | --- |
| ![文件传输](images/transfer.png) | ![批量执行](images/execution.png) |
-->

<!--
## 设计链路拆解

由维护者在此补充。建议按以下顺序展开：

1. 登录与会话
2. 文件与传输
3. 终端与批量执行
-->
