# docker_rt rift data plane

`docker-rt` 的 exec/cp 主通道。**平台（k8s_middleware）在创建沙箱 Pod 时注入
`rift-client`**：initContainer 从 `RIFT_CLIENT_IMAGE` 镜像把二进制拷进
`/opt/rift`（emptyDir），per-sandbox rift 密码以 per-sandbox Secret 挂载到
`/opt/rift-token/token`；主容器命令被包成
`rift-client --supervise -- <用户 argv>`，rift-client 以 PID 1 先监听 7500，
再 exec 用户进程（镜像 Entrypoint/Cmd + 请求 command/entrypoint，Docker 语义），
转发信号、收割孤儿、按子进程退出码退出。

docker-rt **不上传、不启动任何东西**：`docker start` 只等 Ping 通。之后
`docker exec` / 交互式 `-it` 默认都走
`Gateway -> Service:7500 -> rift-client`；只有连不上（未就绪/传输失败）时静默回退
middleware 并打一行脱敏 WARNING。`docker cp` 仍只有 rift 一条通道。

> rift-client 的 Go 源码、Makefile、注入镜像 Dockerfile 都在独立仓库
> **`rift-client`**（`Pyromind-Dynamics/rift-client`）；本目录只有 daemon 侧的 Python
> 客户端。

## 目录结构

| 文件 | 作用 |
| --- | --- |
| `config.py` | 读取 `DOCKER_RT_RIFT_*` 环境变量（gateway 与 Ping/健康检查参数）。 |
| `errors.py` | `RiftUnavailable` / `RiftUnauthenticated` / `RiftPermissionDenied`。 |
| `ws_client.py` | WebSocket 客户端（daemon 侧）：`ping` / `exec_once` / `open_exec` / `get_archive` / `put_archive`，走网关 8082 的 `/v1/*`。 |
| `pb/` | 由 `rift-gateway/proto/rift.proto` 生成的 Python stub。 |
| `check_proto.py` | 构建期：proto 与 Python 生成物一致性检查（Go 端用 rift-client 仓库的 `tools/checkproto`）。 |

> Python 文件只运行在本机 daemon，不会进入 Pod；进 Pod 的只有平台注入的 Go 二进制。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DOCKER_RT_RIFT_GATEWAY` | 空 | **默认不用设**：网关地址由**平台下发**（portal 换票响应的 `rift_gateway`，`host[:port]`），与 Console 集群配置同一公共参数。只用于本地/测试覆盖。 |
| `DOCKER_RT_RIFT_GATEWAY_TLS` | 自动 | `:443` 或 `https://` 自动启用（用系统信任链；公司 CA 未装入系统信任库时改用 `DOCKER_RT_RIFT_GATEWAY_CA`），一般不用设。 |
| `DOCKER_RT_RIFT_GATEWAY_CA` | 空 | 私有 CA 路径（公司 CA 未装入系统信任库时设）。 |
| `DOCKER_RT_RIFT_PING_TIMEOUT` | `3` | 单次 Ping 超时（秒）。 |
| `DOCKER_RT_RIFT_PING_ATTEMPTS` | `20` | start 时等待 rift-client 就绪的 Ping 次数。 |
| `DOCKER_RT_RIFT_PING_INTERVAL` | `0.3` | Ping 间隔（秒）。 |
| `DOCKER_RT_RIFT_HEALTH_INTERVAL` | `30` | 后台健康检查周期（秒），`0` 关闭。 |

> 网关地址是**平台下发的公共参数**（换票响应 `rift_gateway`，Console 用同一个
> 字段）；SDK 不再内置 cluster→gateway 映射，平台未下发时 start 显式失败。
>
> `docker start` 会在 Pod Running 之后继续等待 rift-client Ping；只有 Ping
> 成功后才把容器标成 `Running`/`Up`。次数用尽仍失败则 start 返回 503、容器置为
> `Dead`。rift 是强制通道，**没有关闭开关**；缺少 gateway 配置同样会让 start 失败。
>
> Gateway 用 **per-sandbox 密码**（`get_sandbox` 返回的 `rift_password`）与 sandbox
> Pipe 比对，再把同一个密码作为 `x-rift-token` 转发；Pod 内从挂载的 Secret 文件
> `/opt/rift-token/token` 读取（`0444`，非 root 镜像用户也能读），rift-client
> 常量时间比较。密码由平台按 sandbox 生成，**不是用户的长期 access key**；拿不到
> 密码直接失败，不回落 access key。不再有公钥/KV/签名。

## 就绪门禁与健康检查

1. 平台创建 Pod：initContainer 拷二进制、Secret 挂 token、主容器以
   `--supervise` 启动；readinessProbe 探 7500。
2. docker-rt `connect_rift()`：先从平台 detail 取该 sandbox 的 `rift_password`，
   再经 Gateway `Ping` 直到就绪
   （`DOCKER_RT_RIFT_PING_ATTEMPTS` × `DOCKER_RT_RIFT_PING_INTERVAL`）。
   凭据/授权错误（`RiftUnauthenticated` / `RiftPermissionDenied`）会重新拉取一次
   密码并重建连接（resume/edit 可能已轮换），仍失败则立即失败。
3. 后台健康检查每 `DOCKER_RT_RIFT_HEALTH_INTERVAL` Ping 一次：连续 2 次失败先核对
   平台 phase（不在 running/up/ready 就按沙箱状态处理），仍异常则置
   `rift_ready=False` 并重新走 `connect_rift()`，退避上限 300s。

start 阶段失败：`docker start` 返回 503，容器不进入 Running（置 `Dead`），不会
对外表现为可用。已经 Running 之后 rift-client 挂掉：健康检查期间 `exec/cp` 返回
`[RIFT_UNAVAILABLE]`；**飞书告警由 Gateway 负责**（连续失败阈值），本模块不发通知。

**平台注入上线之前创建的沙箱没有 rift-client，无法自愈，必须重建**
（`docker rm` + `docker run`）。

## Pause / resume

k8s_middleware 的 pause 是把 StatefulSet 缩到 0，resume 会**新建 Pod**：容器
rootfs 与旧进程全部丢失，但注入结构（initContainer/emptyDir/Secret）在 STS 模板里，
新 Pod 自动重新注入。因此：

- resume 是**新的 Pod**：旧 rift 连接随 Pod 一起消失，`resume()` 会主动关闭旧
  channel（密码可能已轮换），`_start_record` 在 Running 后重新取密码并
  `connect_rift()`。
- 平台在 resume 时会用库里的 per-sandbox 密码重写 token Secret 与 Pipe（老沙箱
  首次 resume 时补发密码），不是按用户 access key 轮换。

## 版本与升级

rift-client 的版本由**平台固定的注入镜像**（`RIFT_CLIENT_IMAGE`）决定，不再随 SDK
升级。`Ping` 返回版本串（`<git describe>`，构建时注入），daemon
日志 `rift ready … version=…` 同源，可用于核对 Pod 里跑的是哪一版。升级 rift-client
= 平台换镜像 tag + 沙箱重建/resume；SDK 侧不做版本比对，也不会自动重注入。

构建与发布在独立的 `rift-client` 仓库：

```bash
cd rift-client
make test               # Go 单测（supervise、密码常量时间比较、exec 帧、tar 校验）
make build-linux        # 双架构二进制 + sha256（调试用）
# 注入镜像（多平台 buildx）
docker buildx build --platform linux/amd64,linux/arm64 \
  --build-arg VERSION="$(git describe --tags --always --dirty)" \
  -t pyrominddynamics/rift-client:<version> --push .
```

`pb/` 与 `rift-gateway` 仓库的 `proto/rift.proto` 是同一份协议；改协议时
SDK（Python stub）、rift-client（Go）、rift-gateway 三处一起更新，并各自跑一致性
校验（SDK 用 `check_proto.py`，rift-client 用 `tools/checkproto`）。

## 请求路由

**exec 只走 Gateway，不再回退 middleware**（所有 sandbox 类型一致）；rift 未就绪/建连
失败直接返回可重试的 `RIFT_UNAVAILABLE`。`docker cp` 同样只有 rift 一条通道。
Pod Running 只是前置条件；`docker start` 会继续等 rift-client Ping 成功，之后容器
才被标记为 Running/Up：

| 方法 | rift 行为 |
| --- | --- |
| `execute` | `/bin/sh -c <cmd>` 走 `exec_once`（非交互、带退出码）；open 前失败返回 `RiftUnavailable`。 |
| `iter_exec_stream` | bidi `Exec` 帧转成 `stdout/stderr/exit` chunk；open 前失败返回 `RiftUnavailable`。 |
| `put_archive` / `iter_archive_chunks` | 走 `PutArchive` / `GetArchive` 的 tar 流（先校验 tar 成员路径），不回退。 |
| 交互式 `exec -it` / `attach` | aio_server `_hijack_rift_terminal`：PTY + resize + stdin；rift 未就绪返回 `RIFT_UNAVAILABLE`，不回退 middleware 终端。 |

### 未就绪时的行为

`docker ps` 只有在 rift-client Ping 通之后才显示 `Up`；在此之前容器是 `Created`
（列表/检查里的 `State` 也是 `created`，不是 `running`）。这时：

- **exec**（一次性 / `-d` / `-it` / attach）不再回退 middleware，直接返回可重试的
  `RIFT_UNAVAILABLE` 并打一行脱敏 WARNING（`reason=rift_not_ready`）；
- **cp** 仍只有 rift 一条通道，直接返回 409：

```
Container <id> is not running: rift-client is not ready. rift-client is injected
by the platform when the sandbox is created; sandboxes created before that
change must be recreated (docker rm + docker run). If it was just created, wait
for the Pod to become Ready.
```

### `docker cp` 大文件：并行分片

单条 rift 流的上传速度由**前门代理的 HTTP/2 流控窗口 × RTT** 决定：集群内 RTT 亚毫秒，
500MB 只要 7s；公网 RTT 200–400ms 时单流只有 **0.1–0.3 MiB/s**（同一份 32MiB 文件
实测 164s）。窗口是"每条流"的，所以多开几条流就能叠加（同条件下 4 条流 26.4s，**6.2x**）。

因此 `PyromindSDK.put_archive` 对大文件走分片：

- 条件：tar 里**恰好一个普通文件**且整体 ≥ `DOCKER_RT_CP_PARALLEL_MIN_BYTES`（默认 8 MiB）；
- 做法：daemon 把 tar 落到临时文件并先做成员校验，再按 `DOCKER_RT_CP_PART_BYTES`
  （默认 8 MiB）切片，每条切片包成单成员 tar（`part-00000`…）用
  `DOCKER_RT_CP_STREAMS`（默认 4）条 `PutArchive` 并发写进 Pod 的
  `/tmp/.drt-cp-<uuid>/`；
- 组装：Pod 内 `cat part-* > payload && chmod/ touch && mv -f payload <dest>/<name>`，
  `mv` 是重命名，不跟随目标符号链接；随后删除暂存目录；
- 其余形态（目录、符号链接、小文件）仍走**单流 + rift-client 逐成员校验**，行为不变；
- 失败（mkdir / 分片 / 组装任一步）都会清理暂存目录并报错，不会静默成功。

下载方向不需要分片：窗口在客户端侧随 RTT 自适应，实测 20 MiB/11.2s（≈1.8 MiB/s）。

### 长连接 / 交互式会话

`docker exec -it bash`、`docker attach` 走 bidi `Exec` 流，可以持续数小时。access
key 只在 Gateway **建流时**校验一次，会话期间不再检查；断线重连是新 stream，会重新
校验。

**应用层心跳**：gRPC 的 30s keepalive 是 HTTP/2 PING 帧，中间的 nginx/ALB 自己就回
ACK，**不会**重置它们的 per-stream 空闲计时（`grpc_read_timeout` /
`grpc_send_timeout` / `client_body_timeout` 默认 60s），所以一条安静的 shell 会在
60s 后被 RST_STREAM 掐掉（gateway 日志是 `rift request canceled … context canceled`）。
两端因此各自在流上静置 20s 后补一帧 `ExecFrame.ping`（真 DATA 帧）：

| 方向 | 发送方 | 位置 |
| --- | --- | --- |
| 上游 → 下游（响应） | `rift-client` | rift-client 仓库 `server.go` 的 `execWriter`（tty / pipe 两条路径都覆盖） |
| 下游 → 上游（请求） | daemon | `aio_server._hijack_rift_terminal`（仅 stdin 空闲时发） |

`ExecFrame.ping` 只是心跳，接收方**必须忽略**；它不是数据，也不重置空闲计时。

**空闲回收**：交互式会话由 daemon 自己按 **30 分钟无真实流量**（stdin / PTY 输出 /
resize；心跳不算）收掉，与平台终端 `WS_IDLE_TIMEOUT_S` 一致。tty 会话会先写一句
`docker-rt: session closed after 30m idle (no keystrokes)` 再关流。

### `docker exec -d`

`docker exec -d` 由一个后台 asyncio 任务读取 rift 流（`aio_server._run_detached`），
**进程寿命绑定在这条流上**：daemon 退出/重启会断开流，进程可能继续运行但输出丢失
（PTY 模式下会被 SIGHUP 终止）。所以：

- `exec -d` 只适合“起了就不管”的短任务，不适合守护进程；
- 需要跨 daemon 重启存活的长驻服务，请在命令里自行 `setsid nohup ... &`（输出重定向
  到容器内文件）。长驻进程的正确位置是 `docker run -d` 的主进程（由 rift-client
  监管，随 Pod 存活）。

若 `rift_ready` 为假（启动中、恢复中、已挂），所有 exec（一次性 / `-it` / attach）
都返回可重试的 `RIFT_UNAVAILABLE` 并打一行 WARNING（`reason=rift_not_ready`），
`docker cp` 直接 403/409；`docker ps` 对未就绪的 PyromindSDK 容器显示 Created 而不是 Up。

## 安全边界

* k8s_middleware 在 create/edit/resume 时为每个 sandbox 写一个 Pipe
  （`username=sandbox_id`、`authorized_keys_data=base64(per-sandbox 密码)`、
  `to.host=<service>:7500`），并维护同名 token Secret。密码按 sandbox 生成并落库
  （instance feature `rift_password`），detail 接口返回给 docker-rt。Gateway watch
  Pipe 后按 sandbox id 命中，并常量时间比对密码；客户端不能指定上游地址。Pipe/Secret
  是集群内对象，读某条 Pipe 只影响对应沙箱，但仍需用 RBAC 保护。
* 两道校验，使用同一个 per-sandbox 密码：
  * Gateway：调用方的密码必须与 Pipe 里的 `authorized_keys_data` 匹配，且
    `username == sandbox_id`；
  * rift-client：校验 `x-rift-token` 与 `/opt/rift-token/token`（Secret 挂载，0444）。
* 密码同时存在于请求头（TLS）、Pipe 和 Pod 内 token 文件；它**不是**用户的长期
  access key，泄漏影响面限于该 sandbox。`rift-client` 与 token 都不打进
  用户镜像（kaniko `--ignore-path=/opt/rift` 覆盖二进制与 token 目录）。

## 排障

| 现象 | 排查 |
| --- | --- |
| `docker start` 503 / `[RIFT_UNAVAILABLE]` | 确认 Pod Ready（readinessProbe 探 7500）、initContainer 成功、`DOCKER_RT_RIFT_GATEWAY` 可达、Pipe 已创建、Secret token 与 Pipe 一致；看 rift-client 容器日志。 |
| 旧沙箱恒为 Created | 平台注入上线之前创建的沙箱没有 rift-client，`docker rm` + `docker run` 重建。 |
| `RiftUnauthenticated` | 没有携带 access key；不是 rift-client 的问题。 |
| `RiftPermissionDenied` | access key 与 Pipe 不一致（例如用户重置过 key）；对该 sandbox 执行一次 edit/resume 刷新路由与 Secret。 |
| `RiftUnavailable` + `sandbox is not running` | Pod 未运行或 rift-client 未启动；Gateway 通过 `7500` 连接结果判定，不查 middleware 状态。 |
| 创建报 `RIFT_IMAGE_CONFIG_FAILED` | 平台从 registry 读镜像 Entrypoint/Cmd 失败（网络/凭据）；create 直接失败，不会静默换命令。 |
| 创建报 `RIFT_NO_COMMAND` | 镜像没有 Entrypoint/Cmd 且请求没给 command/entrypoint（等价 docker "No command specified"）。 |
| 网络不通 | 确认 Gateway 可达、Service 有 `rift:7500`。 |
| `docker cp` 报 "Successfully copied" 但容器里没有文件 | 这句是 docker CLI 无条件先打的，**不能当结果**（见 `aio_server.put_container_archive` 注释）。现在抽取后 `rift-client` 会逐个成员校验存在性与 size、daemon 会比对 sent/written，任一不符就返回 5xx 并在 daemon 日志留 `archive put done/dst …` 行；老 daemon（2026-10-30 之前）存在"异步 put_archive 被同步调用 → 没写却回 200"的静默失败，需升级。 |
| `exec -it` 静置约 60s 被断（`RST_STREAM`） | 心跳没生效：确认 Pod 里的 `rift-client` 是本版本（`Ping` 返回版本），以及 daemon 的 `_RIFT_KEEPALIVE_S` 没被调到 ≥ 60s；再看 ingress/LB 的 per-stream 空闲阈值。 |