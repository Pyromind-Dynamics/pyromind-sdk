# docker-rt（PyroMind 版）

[English](README.md)

`docker-rt` 随 `pyromind-sdk` 分发，它把本机 Docker CLI 发来的请求映射到所选集群中的 PyroMind Sandbox，让基于 Docker 的工具无需修改代码即可在 PyroMind 上运行。

> 本文档只描述 **PyroMind 特有**的行为与差异。Docker 官方命令的具体参数与使用请参考官方文档 [Docker CLI](https://docs.docker.com/reference/cli/docker/)。

## 快速开始

前置条件：已安装 Docker CLI 且可从 `PATH` 找到；不要求本机配置 Kubernetes 凭据。

```bash
pip install pyromind-sdk

export PYROMIND_API_KEY="your-api-key"
export PYROMIND_CLUSTER="<已开通的集群>"
```

可选集群为你账号下已开通的集群，具体以平台侧为准；首次启动时也可以交互输入 API Key 与集群。

```bash
docker-rt              # 前台运行
docker-rt --daemon     # 后台运行
```

服务启动后会自动把 Docker CLI 切换到 `docker-rt` context，退出时自动恢复。全部服务管理命令可通过 `docker-rt --help` 查看。

## 命令支持情况

docker-rt 的目标是让为 Docker 编写的工具无需改动即可运行。判断一条命令能否使用的唯一标准是：它发出的 Engine API 请求能否映射为对 Sandbox 的创建、执行或文件操作。

### 支持

| 类别 | 命令 | 说明 |
| --- | --- | --- |
| 系统信息 | `version`、`info`、`ps`、`inspect` | `inspect` 默认返回 Docker 结构；`DOCKER_RT_INSPECT_MODE=sandbox` 可改为沙箱原始结构。 |
| 生命周期 | `run`、`create`、`start`、`stop`、`kill`、`restart`、`rm`、`rename`、`wait` | `run -d` 在 Sandbox 运行后返回；前台模式连接终端（见下条 attach 语义）。`restart` 只保证重建请求已提交，不等待 Sandbox 就绪——需等 `docker ps` 显示 `Up` 后再 `docker exec`。 |
| Exec 与 attach | `exec`、`exec -i`、`exec -it`、`attach`、终端尺寸调整 | `exec` 走命令流并返回退出码；`-it` 走终端通道。 |

> **前台 run / attach 语义**：`docker run`（前台）在 attach 会话结束时按 Docker 语义收尾——退出码回给 CLI、**沙箱被停掉**（可 `docker start` 恢复），`--rm` 会删除容器。`docker attach` / `docker start -a` 连的是已在运行的容器，断开**不会**结束它。`docker run IMG` 未给命令时，容器主进程用 `sleep infinity` 占位（同 `-d` 留在后台，跑命令用 `docker exec`）。前台 run 带命令时 PID1 同样用占位，命令只由 attach 会话里的 exec 执行一次，避免短命命令把 Pod 拖进重启/失败。真正的 PID1 stdio attach 需要 rift 协议新增能力，暂未提供。
| 文件 | 双向 `cp` | 单次传输上限由 `DOCKER_RT_CP_MAX_BYTES` 控制（默认 1 GiB）。 |
| 镜像 | `images`、`inspect`、`pull`、`rmi`、`build` | `pull` / `rmi` 只操作登记记录，见下文。 |
| 登录 | `login` | `POST /auth` 让 CLI 把凭据写入 `~/.docker/config.json`；`docker push` 从该文件读取。 |
| 卷 | `volume create`、`ls`、`inspect`、`rm` | 命名卷数据持久化在 workspace 中，Sandbox 删除后仍然保留。 |
| 端口 | TCP `-p` / `--publish`、`port` | 仅 TCP；agent 沙箱不支持 `-p` / `--publish` / `--publish-all`。 |
| 快照（agent） | `checkpoint create`、`checkpoint ls`、`checkpoint rm`、`start --checkpoint` | 对齐 Docker checkpoint 语义；仅 agent 沙箱可用，底层映射平台快照接口（见下文「Agent 沙箱与快照」）。 |

### 部分支持：可用，但语义与 Docker 不同

这些命令**不会报错**，因此最容易被误判。使用前请确认其实际行为。

| 命令 / 参数 | 实际行为 |
| --- | --- |
| `docker pull` | 只登记镜像引用，不下载镜像层。启动 Sandbox 时由集群拉取。 |
| `docker rmi` | 只删除 docker-rt 的镜像登记记录，不删除集群节点或镜像仓库中的镜像。 |
| `--memory` / `-m`（不带单位） | 视为 **Gi** 而非字节：`-m 0.5` 表示 0.5 GiB。CLI 包装器会补 `g` 后缀，否则 Docker 会把 `0.23` 解析成 0 字节（等同于「不限制」）。 |
| `--cpus`、`--memory` / `-m` | 映射为沙箱的 CPU 与内存上限。CPU request 默认取 limit 的一半（向上取整到两位小数）；内存 request 默认**等于** limit。 |
| `docker volume` | 数据确实持久化，但 `inspect` 中的 `Mountpoint` 仅为展示值，不是本机路径。 |
| `-p` | 默认 `auto` 模式：本机到 Pod CIDR 可达时绑定本机端口并直连 Pod IP；不可达时只记录映射（本机无监听）。不转发 UDP。 |

### 端口发布（`-p`）的模式

`-p` 的本机监听行为由 `DOCKER_RT_PORT_FORWARD_MODE` 控制（默认 `auto`，修改后需重启服务）：

| 模式 | 行为 |
| --- | --- |
| `auto`（默认） | 先探测本机到 Pod CIDR 的可达性：可达则绑定本机端口并直连 Pod IP；不可达则只记录映射，本机不绑定监听。 |
| `direct` | 跳过探测，直接绑定本机端口连 Pod IP；取不到 Pod IP 时直接报错，容器启动回滚。 |

PyroMind 后端（默认后端）没有 Kubernetes API 端口转发端点，因此不提供隧道模式：`auto` 探测不可达时**只把映射写进 `inspect` / `ps`，本机不绑定监听**——`docker ps` 照常显示 `0.0.0.0:8635->8635/tcp`，但本机连不通，daemon 日志中有对应的 fallback warning。

### 不支持：会明确报错

以下功能未实现。docker-rt 不会静默成功，而是给出明确错误（CLI 包装器直接退出，或 API 返回 501 / 404）——**不会没有任何反应**。

| 功能 | 表现 |
| --- | --- |
| `docker logs` | CLI 包装器直接拦截并提示改用 `docker exec`；API 默认返回 501。 |
| `docker events` | CLI 包装器直接拦截；API 返回 501。 |
| `docker compose` | CLI 包装器**拦截全部子命令**（含 `up`、`ps`、`build`），提示改用 `docker` 基本命令逐容器管理。 |
| 不支持的 `docker checkpoint` 子命令 | CLI 包装器只放行 `create` / `ls` / `rm`，其余子命令直接拦截并提示；`--checkpoint-dir` 非空返回 400（快照统一存储在平台 OSS）。 |
| `docker network` | CLI 包装器**拦截全部子命令**，提示用 `-p` 或 Pod IP 互连。底层 API 仅保留给 docker-py 等直接调用方。 |
| `docker buildx` | CLI 包装器**拦截全部子命令**（含 `ls` / `create`），提示改用 `docker build`。 |
| BuildKit | `docker build` 强制 `DOCKER_BUILDKIT=0`，走经典构建器路径。 |
| 其他未实现的 Docker 命令 | `docker commit`、`docker save`、`docker load`、`docker pause`、`docker top`、`docker stats`、`docker diff`、`docker system df`、`docker swarm` 等没有对应的 Engine API 路由，返回 404。 |

此外不支持：UDP 端口映射、特权容器执行、Docker detach-key 处理，以及 `inspect` 中的进程 ID。

## 与官方 Docker CLI 的差异

1. **构建在集群 Sandbox 内执行。** `docker build` 的每一步都使用集群的出网能力。docker-rt 运行在 JupyterLab 中，daemon 与 Sandbox 共享 `/workspace`：context 直接拷贝到该目录，构建结果归档到 `/workspace/docker_images/<image-tag>.tar`。无论是否推送镜像都会写入归档，重复构建覆盖同名归档。
2. **归档不是可运行的镜像。** 仅生成归档不会让镜像可被 `docker run` 使用——集群运行镜像仍需从镜像仓库拉取。
3. **`docker compose`、`docker network`、`docker buildx` 不可用。** CLI 包装器会拦截这三个命令的全部子命令；改用 `docker run` / `exec` / `cp`，负载互联使用 `-p` 或 Pod IP。


### Agent 沙箱与快照

- 沙箱类型通过容器 label `sandbox-type`（`agent`、`custom` 或 `osworld`）选择，默认 `custom`。
- 按类型过滤容器：`docker ps --filter label=sandbox-type=agent`（也支持 `custom` / `osworld`）。
- 非 agent 容器调用 `docker checkpoint *` 或 `docker start --checkpoint` 会返回 400；agent 容器创建时带 `-p`/`--publish`/`--publish-all` 也返回 400。
- `docker checkpoint create [--leave-running] CONTAINER NAME` 创建快照：默认（`Exit=true`）创建后停止容器（本地置 `EXITED`）；带 `--leave-running`（`Exit=false`）创建后自动恢复并复检 rift 通道。
- `docker checkpoint ls CONTAINER` **不支持按容器过滤**：实际列出当前用户全部快照（可跨容器恢复，可用 `| grep` 过滤）。`CONTAINER` 参数只是 Docker CLI 语法必填，语义上仅提供全量列表。
- `docker start --checkpoint NAME CONTAINER` 从指定快照启动：未启动（CREATED）的容器用快照创建沙箱；已停止（EXITED）的容器从快照恢复；容器已在运行时返回 409。若 CREATED 容器创建时带了 `-e`/`-v`/`--entrypoint`/Cmd/端口发布，启动返回 400（快照启动以 tag 内模板为准）。
- `docker checkpoint rm CONTAINER NAME` 删除快照（OSS 快照与卷快照）。
- 快照相关操作要求 daemon 声明 `Docker-Experimental: true`（`/_ping` 与 `/version` 已开启）。

## 中国区集群（cn-east-1）使用差异

在 `cn-east-1`（上海）集群上，构建与推送有以下特殊限制（其他集群无此差异）：

1. **集群无法访问境外源**（Docker Hub、GitHub Releases、`pypi.org` 等）。Dockerfile 中所有联网步骤——`FROM` 基础镜像、apt/pip/npm 源、`curl` 下载等——都必须指向中国网络可达的地址，否则构建会卡住或超时。
2. **推送目标必须是集群可达的仓库**（例如阿里云 ACR；与集群同 VPC 时可用内网地址）。推送到 Docker Hub 会在鉴权或网络环节失败。
3. **仓库前缀必须包含命名空间**（`registry-host/namespace`）。只填写仓库域名时，构建会全部成功、最后在推送时返回 401。

## 镜像构建与推送

### 构建

docker-rt 在 **JupyterLab** 内构建：context 直接拷贝到共享 workspace（`/workspace`），最终归档也保留在那里：

```text
/workspace/docker_images/<image-tag>.tar
```

构建上下文会**自动**送达 Sandbox。docker-rt 在 **JupyterLab** 终端中构建：daemon 与 Sandbox 共享同一个 `/workspace` 文件系统，上下文直接解包到该目录，kaniko 从这里读取——不上传、Sandbox 内也不再复制（日志显示 `Unpacking the build context into … (shared workspace filesystem — no upload)`）。不存在对象存储上传路径。

`-t` 必填。缺少时立即失败——CLI wrapper 在上传 context 之前拦截，daemon 对其余客户端兜底：

```text
docker.io/namespace_1/sandbox_example:test-01
  docker.io=registry（最终推送的仓库地址）
  namespace_1=namespace（仓库命名空间）
  sandbox_example=镜像名称
  test-01=tag
```

### 给镜像打标签

`docker tag <source> <target>` 只是给已有镜像增加一个名字，不复制归档、也不推送。source 必须已存在（构建过、pull 过或能列出）；target 未写 tag 时补 `:latest`。标签会写入 workspace 镜像索引和归档侧车，daemon 重启或索引重建后仍然保留。要让新名字可被集群拉取，需要再推送：

```bash
docker tag myapp:dev docker.io/namespace_1/sandbox_example:test-01
docker push docker.io/namespace_1/sandbox_example:test-01
```

仓库名必须小写、tag 必须符合 Docker 字符规则；非法 target 返回 400，source 不存在返回 404 `No such image`。

### 推送到镜像仓库

构建**从不**自动推送。登录一次后显式推送：

```bash
docker login registry.example.com
docker build -t registry.example.com/team/myapp:dev .
docker push registry.example.com/team/myapp:dev
```

凭据**只**来自 Docker CLI 的配置文件——`~/.docker/config.json`，或设置了 `DOCKER_CONFIG` 时的 `$DOCKER_CONFIG/config.json`。`docker login` 写入该文件（daemon 提供 `POST /auth`）；`docker push` 按目标 registry 读取其中的 `auths`。`X-Registry-Auth` 会被忽略，也不再有任何凭据环境变量。

只解析明文 `auths`。如果登录凭据由 `credsStore` / `credHelpers`（Docker Desktop 常见）保存，它们不在文件里，docker-rt 读不到。

镜像 tag 需自行写成完整引用（registry/namespace/repo:tag）；docker-rt 不再自动补仓库前缀，推送由显式 `docker push` 完成。ACR 需要先手动创建仓库——docker-rt 不再预创建。

### 只构建并保留归档

```bash
docker build -t registry.example.com/team/myapp:dev .
```

产物为 `/workspace/docker_images/registry.example.com_team_myapp_dev.tar`，位于共享 workspace，不会自动下载到本机；可通过 workspace 挂载取回，再用本地 Docker Engine 导入（`docker load` 未由 docker-rt 实现）。

## 故障排查

| 现象 | 检查项 |
| --- | --- |
| Sandbox 无法拉取镜像 | 确认目标集群可访问镜像仓库，且平台有权限读取该镜像。 |
| 构建无法启动 | 检查构建器镜像是否可拉取、是否包含 shell 和 `sleep`；构建沙箱默认 32Gi/4cpu（`DOCKER_RT_BUILD_SANDBOX_MEMORY` / `_CPU`，平台要求 CPU:memory = 1:8），若它在报出退出码之前死亡，会自动把资源翻倍重试一次（`build sandbox died before reporting an exit code … Retried with 64Gi`）。**失败**的构建默认保留沙箱便于排查（`DOCKER_RT_BUILD_SANDBOX_KEEP=true`），成功的构建始终清理。 |
| 构建卡在拉取依赖、域名解析失败 | 构建使用集群网络，Dockerfile 中的联网地址必须集群可达，见「中国区集群使用差异」。 |
| 构建完成但推送失败 | 先执行 `docker login <registry-host>`；凭据从 `~/.docker/config.json` 读取。ACR 还需确认仓库已存在、前缀包含命名空间（见「中国区集群使用差异」）。镜像归档可能仍保存在 `/workspace/docker_images/`。 |
| `docker exec` 报 `[EXEC_STREAM_LOST]` / `[EXEC_STREAM_RELAY_FAILED]` | 平台已给出原因：exec 流在命令给出退出码之前中断。消息中包含诊断信息与已投递字节数：`0 stdout / 0 stderr` 基本说明命令未启动；已有字节输出说明命令已执行、仅丢失尾部——**不要盲目重试**，仅对幂等命令重试。 |
| `docker exec` 偶发报 `exec stream connection lost before any exit event` | 未获得任何原因：exec 的 WebSocket 被平台之外的因素切断（代理 / LB / 空闲超时等）。若频繁出现，检查服务环境中的 `HTTP_PROXY` / `HTTPS_PROXY`，必要时将集群域名加入 `NO_PROXY`。 |
| `docker ps` 显示 `0.0.0.0:8635` 但本机连不通 | Pod CIDR 不可达时 PyroMind 后端只记录映射、不绑监听（见「端口发布的模式」），daemon 日志有 fallback warning。确认本机能路由到 Pod IP，或用 `DOCKER_RT_PORT_FORWARD_MODE=direct` 强制直连。 |

## 附录 — PyroMind 相关环境变量

以下仅列出 PyroMind 特有、使用构建与推送功能时**必须了解**的变量（在启动 `docker-rt` 的进程环境中设置，修改后需重启服务）。

### 连接

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `PYROMIND_API_KEY` | 未设置时提示输入 | PyroMind API 凭据。 |
| `PYROMIND_CLUSTER` | 未设置时提示输入 | 目标集群（你账号下已开通的集群）。 |
| `PYROMIND_BASE_URL` | 根据集群解析 | 显式指定 API 地址。 |

### 监听方式

daemon 的 API **只靠传输层**做访问控制，没有 token、也没有 TLS：能连上 socket 或端口的人就拥有你的 `PYROMIND_API_KEY` 权限。

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `DOCKER_RT_SOCK` | `/tmp/docker-rt.sock` | Unix socket 路径。无论调用方 umask 如何，都按仅属主可访问（`0700`）创建。 |
| `DOCKER_RT_HOST` | 未设置 | TCP 监听地址。设置后在该端口上提供**无鉴权**的明文 Docker API；远程使用请优先通过 SSH 隧道连 Unix socket。 |
| `DOCKER_RT_PORT` | `2375` | 设置 `DOCKER_RT_HOST` 时使用的 TCP 端口。 |
| `DOCKER_RT_ALLOW_UNAUTHENTICATED_TCP` | `false` | 允许绑定非 loopback 地址时必须显式设置，否则 daemon 拒绝启动。每次 TCP 绑定都会打印“客户端无鉴权”的警告。 |

### 构建与推送

> 构建要求运行在 **Jupyter Pod** 内（daemon 的 hostname 符合 Jupyter pod 命名规则：`jupyter` / `jupyterlab`，可带 `-<pod 后缀>`；hostname 取内核值，`HOSTNAME` 环境变量仅在读不到内核值时兜底）且 `/workspace` 可写；context 直接拷贝到该目录。**不需要 storage 凭据**：workspace 索引和元数据侧车就是 `/workspace/docker_images` 下的普通文件，`PYROMIND_STORAGE_ACCESS_KEY` / `PYROMIND_STORAGE_SECRET_KEY` 不会被读取。

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `DOCKER_RT_BUILD_IMAGE` | 随集群选择 | 临时构建 Sandbox 使用的镜像；必须包含 shell 和 `sleep`（`-debug` 版本）。 |

### 端口

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `DOCKER_RT_PORT_FORWARD_MODE` | `auto` | `-p` 本机监听模式：`auto` / `direct`，含义见「端口发布的模式」。 |
