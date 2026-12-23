# OpsDeck 直传端

安装后，浏览器会把文件直接发送到目标服务器，文件内容不再经过
OpsDeck；下载时也由浏览器凭一次性票据直接从目标服务器读取。没有
安装或配置不正确的服务器会明确报错，不会悄悄退回后端中转。

默认只允许可信 HTTPS。仅做隔离局域网的速度验证时，可以显式传入
`--insecure-http`，或配置 `"allowInsecureHttp": true`，让 agent 以
明文 HTTP 提供服务。该模式会明文传输文件、票据和登录后的任务控制
结果，禁止用于生产；关闭该选项后仍恢复原来的 HTTPS 强制检查。

## 前置条件

- 目标服务器有 `python3`，上传端本身没有第三方 Python 依赖。
- 浏览器能通过可信 HTTPS 访问上传端。证书域名必须与 `publicUrl`
  一致；不能用会出现在浏览器中的自签名证书。
- 上传端已升级到同时具备 `downloadsSupported` 与
  `resumableDownloadsSupported` 的版本；目录和多个文件先在目标服务器
  的私有状态目录 `stateDir/downloads/` 打包为 `.tar.gz`，再直接下载。
- 建议由目标服务器上的普通 SSH 账户安装和运行。不要为了安装方便
  使用 root。
- 该账户必须能写目标目录。需要写入其他账户的目录时，应由管理员
  配置 ACL 或由已有文件服务设置正确的目录权限。

## 直接提供 HTTPS

在目标服务器上解压或复制本目录后执行：

```bash
bash install-upload-agent.sh \
  --public-url https://upload.example.com \
  --origin https://opsdeck.example.com \
  --cert /etc/ssl/upload.fullchain.pem \
  --key /etc/ssl/upload.key
```

## 临时 HTTP 速度验证

客户端的 OpsDeck 页面和 agent 都使用 HTTP 时，页面不是浏览器安全
上下文，前端会改用内置的纯脚本 SHA-256 计算分片摘要。正式 HTTPS
页面仍优先使用浏览器原生 WebCrypto。

```bash
bash install-upload-agent.sh \
  --insecure-http \
  --public-url http://192.168.10.167:18443 \
  --origin http://192.168.10.167
```

多个测试页面来源需要在配置文件的 `allowedOrigins` 中逐项加入。
此模式不提供传输加密和服务器身份认证，不能把票据或文件暴露给
不可信网络。

`--origin` 是用户在浏览器中打开 OpsDeck 时的准确来源，包括可能非标准
的端口，不包含路径，例如 `https://ops.example.com:8443`。必须与 OpsDeck
地址完全一致。仅在本机开发时，安装脚本也接受
`http://127.0.0.1:5173` / `http://localhost:5173`；数据仍然通过 HTTPS
发往目标服务器，只是允许本机开发页面发起跨域请求。

默认监听 `0.0.0.0:18443`，可传 `--listen-port` 修改。防火墙只应向
用户网络开放这个端口。浏览器必须能够直接解析域名并连接端口；如果
只有 OpsDeck 能访问目标服务器，就无法直传。

安装脚本会把程序放到 `~/.local/bin/opsdeck-upload-agent`，配置放到
`~/.config/opsdeck-upload-agent/config.json`，并尝试启动同名的
systemd 用户服务。若用户服务未启用，请让运维平台配置守护进程或
启用该账户的 lingering。

## 由 Nginx 终止 HTTPS

上传端也可以只监听回环地址，由目标服务器已有 Nginx 提供证书：

```bash
bash install-upload-agent.sh \
  --proxy-mode \
  --public-url https://upload.example.com \
  --origin https://opsdeck.example.com
```

参考 [opsdeck-upload-agent.nginx.conf](opsdeck-upload-agent.nginx.conf)。
反向代理必须将请求直接流式转给上传端，关闭 `proxy_request_buffering`；
否则代理会先接收整份请求再转发，增加一次磁盘写入并破坏速度收益。
代理只开放 `/v1/parts`（上传）、`POST /v1/download/session`（票据换
会话）和 `/v1/download/*`（下载）。下载响应必须流式转发，不能缓存
到临时文件后再返回。

## 自动启用

OpsDeck 登录成功、固定服务器自动连接或断线重连、手动重连、添加服务器
以及点击刷新服务器状态时，会通过对应服务器已有的 SSH 连接检查直传端
程序、配置、用户服务和监听端口。检查是幂等的：已经正确的服务器不会
重复上传文件或重启服务；缺失或损坏时会自动安装当前版本的直传端并启动。

当前页面是 HTTP 时，自动配置会显式启用局域网 HTTP 模式；当前页面是
HTTPS 时，自动配置不会伪造证书，也不会把已有的 HTTPS 直传端改成 HTTP。
有效 HTTPS 配置会被保留，只补充页面来源和启动服务。无法自动修复时，
错误会显示在对应服务器上，但不会断开 SSH 或影响普通文件管理。

服务启动后，OpsDeck 还会执行 `control status` 并验证监听端口。只有配置
有效、协议匹配且具备合批上传和直传下载能力时，才会签发直传授权；
否则任务明确失败并显示缺少的条件。浏览器随后仍必须能验证 HTTPS
证书并直接访问目标地址。

## 凭证和文件状态

- 每个上传任务有短租约，默认 120 秒。浏览器在上传期间约每 40 秒
  请 OpsDeck 通过 SSH 续租；续租不参与数据传输，也不阻塞分片。
- 分片凭证默认 60 秒有效，只能使用一次，绑定任务、文件、偏移和
  长度。凭证在 `Authorization` 请求头中传输，不出现在 URL 或日志中。
- 新后端创建任务时会请求小文件合批。agent 会把连续的小文件装入同
  一个不超过 `partBytes` 的分片；最后一个大文件可以只占该分片的
  一段，下一张票据从它的剩余偏移继续。单张票据最多包含
  `maxTicketSegments` 个文件区间，默认 256。每个区间仍分别写入暂存
  文件、计算摘要和记录偏移，不会先压缩整批数据。
- 正常上传时，下一份凭证放在当前分片的响应中。网络中断或凭证过期
  后，浏览器通过 OpsDeck 重新认证并取得新凭证，不从头重传。
- 服务器先写目标目录中的隐藏 `.part` 暂存文件，正式文件只在完整
  接收后出现。默认每 32 MiB 合并一次落盘检查点，最终提交前再次同步。
  进程崩溃时，未达到已同步检查点的尾部需要重传。
- 每段上传端都计算并返回 SHA-256，浏览器比较自己发送内容的摘要。
  内容不一致时客户端停止并取消任务，不会提交正式文件。
- 租约失效只停止签发后续凭证，已经开始的有限分片可以完成。任务
  和暂存数据默认保留 24 小时；重新登录 OpsDeck 后可继续同一任务。
  取消会立即撤销所有未使用凭证并删除尚未发布的暂存文件。

配置中的 `partBytes`、`leaseSeconds`、`ticketSeconds`、
`checkpointBytes` 和 `retentionSeconds` 可调整。分片默认 16 MiB；
凭证到达请求开始处即完成授权检查，慢速传输不会因为凭证时钟到期
而被截断，真正卡死的读取连接由空闲超时关闭。
- 直传下载的一次性票据只放在表单请求体中提交到
  `POST /v1/download/session`，不出现在 URL 或访问日志。目标端将票据
  消费一次，换成路径受限的 `HttpOnly; SameSite=Lax` Cookie，303
  跳转到 `GET /v1/download/{downloadId}`。
- 下载管理器直接接收响应流，不在 OpsDeck 页面中拼接整文件内存或
  Blob。下载地址支持单段 `Range`、`206`、`416`、`If-Range` 和 ETag；
  Cookie 会话在有效请求上滑动续期，中断后由浏览器从已有字节继续。
- 下载会话绑定文件大小与修改时间。源文件在准备后发生变化时返回
  `409/source_changed`，避免把修改前后的内容拼成损坏文件。只有完整
  文件响应写完才立即删除目标端临时压缩包；仅下载到 EOF 的一个尾段
  不会误删压缩包，剩余归档按保留期清理。后端在打包后、登记下载前
  异常退出留下的未引用归档，也会在超过保留期后按文件名清理。
- 下载发送循环按文件偏移高水位记录 `sentBytes`，并约每 0.25 秒写入
  SQLite，供 OpsDeck 页面显示百分比、平均速度、已耗时与剩余时间。
  控制命令 `get_download` 返回 `ready/transferring/success/cancelled/
  expired` 状态；`cancel_download` 会写 `cancelled_at`、撤销下载 Cookie
  会话并使发送循环在下一个检查点退出。目录或多文件打包生成的临时归档
  在取消后立即删除；直接下载的单文件源不会被删除。
- 页面“停止下载”通过 OpsDeck 后端下发目标端取消命令。浏览器下载管理器
  自身的取消按钮属于浏览器本地行为，不会向页面脚本发出事件；此时期望
  停止任务时应使用 OpsDeck 的“停止下载”按钮。终态下载记录按
  `retentionSeconds` 保留，供页面完成最后一次进度查询。
- `downloadSessionSeconds` 可调整下载 Cookie/服务端会话时长，默认
  24 小时；`stateDir` 必须可写，下载打包文件位于其下的 `downloads/`，
  不会写入 `/tmp`。
