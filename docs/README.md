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
| 登录与会话 | SSH 密码或私钥登录，后端维护会话及服务器连接池 |
| 服务器管理 | 添加、测试、刷新、重连和删除服务器 |
| 固定服务器 | SQLite 持久化，独立凭据使用 Fernet 加密，登录后自动连接 |
| 文件管理 | 双栏浏览后端本机与远端 SFTP，支持新建目录和删除文件 |
| 文件传输 | 上传、下载、本地复制、跨服务器复制与移动 |
| Web 终端 | 基于 WebSocket 与 SSH PTY，多终端共享服务器连接 |
| 批量执行 | 选择多台服务器和多个 Bash 文件，任务异步执行并轮询结果 |

## 系统架构

```mermaid
flowchart LR
    Browser["React 工作台"] --> API["FastAPI / REST API"]
    Browser <--> WS["WebSocket /ws/terminal"]
    API --> Pool["Paramiko SSH 连接池"]
    WS --> Pool
    Pool --> Servers["目标 Linux 服务器"]
    API --> Config["SQLite + Fernet"]
```

浏览器不直接连接目标服务器。所有 SSH、SFTP 和终端通道均由后端建立，前端只携带 `sessionId` 和 `serverId` 调用接口。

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
│   │   ├── api/           # 后端请求封装
│   │   ├── components/    # 登录页、工作台、终端等界面
│   │   └── types/         # TypeScript 类型
│   └── package.json
└── docs/                  # 契约与交付资料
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
后端：36 项 unittest 全部通过
前端：TypeScript 静态检查通过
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

- 登录会话、传输任务和批量执行记录主要保存在进程内存，后端重启后会丢失。
- 传输接口在复制完成后才返回，进度按文件完成数计算，不是按字节实时更新。
- 大文件上传不支持分块、断点续传、暂停或取消，也没有最终哈希校验。
- 批量执行是异步任务，但前端当前使用 300 ms 轮询；后端 SSE 尚未接入界面。
- 递归目录删除尚未实现，界面的 `recursive` 参数不能完成该能力。
- 操作日志目前保存在前端内存，刷新页面后不会保留。
- SSH 主机密钥使用自动接受策略；WebSocket 会话令牌位于查询参数中。

## 安全说明

固定服务器凭据会加密保存，但 `servers.db` 和 `credential.key` 默认位于同一数据目录。请限制后端与数据目录的访问权限，不要把这两个文件提交到公开仓库。

当前版本适合演示、内部验证和受控环境使用。正式部署前，应补充会话持久化、大文件恢复、文件完整性校验、SSH 主机身份校验和服务端操作审计。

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
