# PyroMind SDK

面向 [PyroMind AI](https://pyromind.ai/) 平台的 Python SDK，提供同步与异步 API 客户端、自定义工作流节点工具，以及可在 Kubernetes 上运行容器的 Docker 兼容接口 **docker-rt**。

[English](README.md)

## 功能特性

- 通过统一客户端管理沙箱、Studio 工作流、JupyterLab 实例、推理任务和 EchoMind 服务。
- 支持同步与异步调用，并提供基于 Pydantic 的请求和响应模型。
- 使用 Python 或 YAML 定义、校验和转换自定义工作流节点。
- 通过 `docker-rt` 在 Kubernetes 上运行常用 Docker CLI 工作流。

## 项目结构

```text
pyromind_sdk/
├── __init__.py                       # 包的公开导出
├── client/                           # 同步与异步 PyroMind API 客户端
│   ├── base.py / async_base.py       # HTTP 客户端、认证和异常
│   ├── client.py / async_client.py   # 统一客户端入口
│   ├── sandbox.py / async_sandbox.py # 沙箱生命周期、文件和命令执行
│   ├── studio.py / async_studio.py   # Studio 工作流和自定义节点
│   ├── jupyterLab.py / async_jupyterlab.py # JupyterLab 实例
│   ├── inference.py / async_inference.py   # 推理任务
│   ├── echomind.py / async_echomind.py     # EchoMind 任务
│   ├── storage.py                    # 对象存储客户端
│   ├── profile.py                    # 用户信息与 SSH 密钥
│   ├── models.py                     # Pydantic 请求与响应模型
│   └── workflow/                     # 工作流校验与转换
├── nodes/                            # Python 与 YAML 自定义节点工具
│   ├── yaml_loader.py / node_validator.py # YAML 加载和校验
│   ├── python_to_yaml.py             # 静态分析 Python 函数并生成 YAML
│   ├── function_call_wrapper.py       # Python 函数节点包装器
│   ├── python_function_executor.py    # Python 节点执行辅助工具
│   └── command_executor.py            # 命令模板渲染和执行
├── common/                           # 公共常量与辅助函数
├── docker_rt/                        # 面向 Kubernetes 的 Docker Engine API 兼容层
│   ├── aio_server.py                 # 支持的 Docker Engine API 守护进程
│   ├── api/                          # FastAPI 兼容端点
│   ├── backend/                      # 沙箱、构建、存储和网络适配器
│   ├── builder-image/                # Kaniko 构建镜像资源
│   ├── server.py / daemon.py         # CLI 入口和守护进程管理
│   ├── register_context.py            # Docker context 切换和恢复
│   ├── install_wrapper.py             # 用户级 Docker wrapper 安装
│   ├── watcher.py                    # context 恢复和残留暂存清理
│   ├── tests/                        # docker-rt 单元和 API 测试
│   └── README.md                     # 安装、配置和限制说明
├── examples/
│   ├── nodes/                        # YAML 节点和辅助脚本
│   └── openapi/                      # 同步、异步、存储和工作流示例
├── tests/
│   ├── pytest/                       # SDK 单元和集成测试
│   └── test_yaml_nodes.py            # YAML 节点校验辅助工具
├── cli.py                            # 统一 `pyromind` CLI
├── python_function_to_yaml_cli.py    # Python 转 YAML 命令行工具
├── test_run_workflow_cli.py          # 工作流提交命令行工具
├── exec_stream.py                    # 沙箱流式执行辅助工具
```

## 环境要求

- Python 3.8 或更高版本
- 使用平台 API 时需要 PyroMind API Key
- 使用 `docker-rt` 时需要 Docker CLI 和目标 PyroMind 集群的访问权限

## 安装

```bash
pip install pyromind-sdk
```

如需从源码安装当前开发版本：

```bash
git clone https://github.com/pyromind/pyromind-sdk.git
cd pyromind-sdk
pip install -e .
```

## 快速开始

先设置 API Key：

```bash
export PYROMIND_API_KEY="your-api-key"
```

初始化客户端并提交 Studio 工作流：

```python
from pyromind_sdk import PyroMindAPIClient
from pyromind_sdk.client.models import TrainingTaskCreateRequest

with PyroMindAPIClient() as client:
    task = client.studio.create(
        TrainingTaskCreateRequest(
            name="my-workflow",
            workflow={
                "nodes": [...],
                "execution_argos": [{"out_id": "external-task-001"}],
            },
        )
    )
    print(task.task_id)
```

可选环境变量 `PYROMIND_BASE_URL` 用于指定 API 地址，默认值为 `https://api-portal.pyromind.ai/api/v1`。也可以通过 `PyroMindAPIClient(api_key="...")` 显式传入 API Key。

## API 客户端

同步客户端提供以下服务入口：

| 属性 | 服务 |
| --- | --- |
| `client.sandboxes` | 沙箱生命周期、命令执行和文件操作 |
| `client.studio` | 训练工作流和自定义节点 |
| `client.jupyter` | JupyterLab 实例 |
| `client.inference` | 推理任务 |
| `client.echomind` | EchoMind 实例 |
| `client.evaluations` | 评测任务、运行、ATIF 结果和资源文件 |
| `client.profile` | 用户信息和 SSH 密钥 |
| `client.storage` | 跨集群文件共享任务 |

异步应用可使用 `PyroMindAsyncAPIClient`：

```python
import asyncio
from pyromind_sdk import PyroMindAsyncAPIClient

async def main():
    async with PyroMindAsyncAPIClient() as client:
        tasks = await client.studio.list()
        print(f"任务数量：{len(tasks)}")

asyncio.run(main())
```

异步客户端中的 Jupyter 服务属性为 `client.instances`。同步和异步用法中的存储功能都通过单独创建的 `StorageClient` 提供。服务方法、数据模型、异常处理及异步 API 的详细说明见 [API 客户端指南](pyromind_sdk/client/README_CN.md)。

### Client 配置

客户端默认从 `PYROMIND_API_KEY` 读取 API Key。可通过 `PYROMIND_BASE_URL` 指定 API 地址，通过 `PYROMIND_CLUSTER` 指定目标集群；也可以将这些值作为参数传给客户端。同步客户端支持上下文管理器，在代码块结束时关闭底层资源。

```python
from pyromind_sdk import PyroMindAPIClient

with PyroMindAPIClient(
    api_key="your-api-key",
    base_url="https://api-portal.pyromind.ai/api/v1",
    cluster="us-west-1",
) as client:
    sandboxes = client.sandboxes.list()
```

### 集群显卡

`get_gpu_info()` 返回当前集群的显卡产品及可用状态，包括 `name`、`display_name`、`memory`、`disable`、`status` 和 `available`。`status="exhausted"` 表示售罄；`disable=true` 表示该产品在当前区域未启用。
只有 `sufficient` / `moderate` / `critical` 且未禁用时 `available` 才为 `true`；指标服务没有返回状态或返回 `unknown` 时，`available` 为 `false`，避免把状态未知误判为可分配。

将显卡传给评测工作流时，`extra_params.gpu_product` 应使用 `display_name`（例如 `NVIDIA-H100-NVL`）；`name` 是资源接口使用的短值（例如 `H100`）。

```python
gpus = client.get_gpu_info()
available = client.get_gpu_info(available_only=True)
for gpu in available:
    print(gpu.name, gpu.display_name, gpu.memory, gpu.status)
```

异步客户端用法相同：

```python
gpus = await client.get_gpu_info(available_only=True)
```

### 集群模型

`get_models()` 返回当前集群可用的模型标识。返回值与 Studio **Clone Model** 节点的下拉选项一致（例如 `Qwen/Qwen3-0.6B`），由集群中间件从该集群的模板存储目录解析得到；和其他接口一样，结果由客户端的 `cluster` / `X-Cluster` 决定。

完整契约、数据来源和排查步骤见 [查询集群模型](docs/sdk-models.md)。

```python
models = client.get_models()
for model in models:
    print(model)
```

异步客户端用法相同：

```python
models = await client.get_models()
```

### 存储客户端

`StorageClient` 需独立于 `PyroMindAPIClient` 创建，提供文件和对象存储操作，例如列出、上传、下载文件及检查文件是否存在。配置方式和示例见 [API 客户端指南](pyromind_sdk/client/README_CN.md)。

### 服务 API 索引

下表完整列出各服务客户端的公开方法。请求和响应模型定义在 `pyromind_sdk.client.models`；参数级说明和更多示例见 [API 客户端指南](pyromind_sdk/client/README_CN.md)。

### 沙箱 (`client.sandboxes`)

| 方法 | 用途 |
| --- | --- |
| `list()` / `list_page()` | 列出沙箱，支持筛选和分页。 |
| `create()` / `create_and_wait()` | 创建沙箱，并可等待其到达目标状态。 |
| `get_sandbox()` | 按 ID 获取沙箱详情。 |
| `get_internal_ip()` / `get_internal_ips()` | 获取一个或多个集群内网 IP。 |
| `wait_for_sandbox_status()` | 等待沙箱到达指定状态。 |
| `update()` / `pause()` / `resume()` / `delete()` | 更新配置或管理沙箱生命周期。 |
| `create_snapshot()` / `list_snapshots()` / `get_snapshot()` | 仅 agent：打快照（返回 `Suspended`）、列出快照 tag、查询单个 tag。 |
| `exec_command()` / `exec_command_stream()` | 一次性执行命令，或消费 stdout、stderr 和退出事件流。默认走 rift 数据面；不可达时静默回退 middleware exec-stream 并打一行 WARNING，响应/exit 块带 `channel` 与 `fallback_reason`。 |
| `read_file()` / `write_file()` / `delete_file()` | 读取、上传或删除沙箱内文件。 |
| `execute_action()` / `execute_batch_actions()` / `get_vnc()` | 仅异步客户端：执行桌面动作、批量动作和获取 VNC 连接信息。 |

### 只读诊断 (`client.agent`)

需连接已开放 Agent 功能的平台。使用平台凭证并选择集群，模型密钥由 Agent 服务保管。提交后先拿到诊断编号。同步和异步客户端都支持以下操作，异步调用时加上 `await`。

| 方法 | 用途 |
| --- | --- |
| `diagnose_studio()` | 按任务编号查进度，增加节点编码可查该节点的失败原因。 |
| `diagnose_instance()` | 解释 JupyterLab、Sandbox 或 Inference 实例的启动问题。 |
| `diagnose_chat()` | 结合本次请求的脱敏报错解释失败原因。请勿传入聊天正文或密钥。 |
| `get_run()` / `wait_run()` | 查询一次，或等待分析完成或失败。 |
| `subscribe_recheck()` / `list_reminders()` / `cancel_recheck()` | 订阅、查看或取消 Studio 复查。进度恢复和原评测任务的复测结果会更新同一条提醒。后台检查不调用模型，也不会提交任务。 |
| `follow_up()` / `recheck()` | 在同一对话里追问已有结论，或重新查询当前情况。 |
| `list_messages()` | 查看历史记录，不会再次调用模型。 |

同一次推理失败的错误摘要应保持一致。出现明确参数错误时，只传受支持的参数名称与错误类型，不传参数原值或完整报错。网络失败或响应流中断时，先核实服务端处理结果和用量，再决定是否重试。重新发送消息后使用新的请求标识。

提交后连接中断，可用原来的 `request_id` 和相同内容重试。等待超时会抛出 `AgentRunTimeout`，可用 `get_run(error.run_id)` 继续查询。每次网络请求单独使用客户端设置的超时。追问和复查会发起新一轮分析，可能消耗模型用量。

```python
from pyromind_sdk import PyroMindAPIClient

with PyroMindAPIClient() as client:
    job = client.agent.diagnose_studio("42", node_code="10")
    result = client.agent.wait_run(job)
    if result["status"] == "completed":
        print(result["message"]["text"])
    else:
        print(result["failure_code"])
```

### Studio (`client.studio`)

| 方法 | 用途 |
| --- | --- |
| `list()` / `create()` / `get_job()` / `get_task()` | 列出、创建和查询训练任务。 |
| `submit_dsl(dsl, *, name, out_id=None)` | 在内存中转换 Python DSL 源码并提交 Studio 任务。 |
| `list_tasks_by_out_id(out_id, limit=20, cursor=None)` | 按外部标识查询当前用户的任务，按任务 ID 降序返回。 |
| `stop()` / `delete()` | 停止或删除任务。 |
| `get_node(task_id, node_code)` | 按公开节点编码查询已保存的输入、输出、状态和异常。 |
| `get_node_output()` / `get_node_logs()` / `scroll_node_logs()` / `get_node_info()` / `reload_nodes()` | 查询节点日志、任务输出和可用节点定义。 |
| `create_node()` / `delete_node_by_name()` / `move_node()` | 管理自定义节点定义。 |
| `run_with_params()` | 为已保存工作流注入原始节点参数并运行。 |
| `export_node_outputs()` | 导出指定工作流节点的输出。 |
| `wait_for_task_completion()` / `create_and_wait()` | 等待任务完成，或从创建后开始等待。 |

`get_task()` 和 `get_job()` 返回工作流输出、节点结果、`out_id` 和工作流元数据。异步客户端使用相同方法，通过 `await` 调用。

工作流的 `OutputNode` 成功后，`task.outputs` 直接返回该节点已保存的输出参数列表，即使其他分支仍在运行或已失败。显式空数组保留为 `[]`。没有输出节点、节点未成功、没有保存输出参数或集群未返回该字段时，`task.outputs` 为 `None`。

任务和节点详情使用与 Kafka 解码结果相同的字段。`input` 和 `outputs` 每项包含 `name`、`value` 和 `truncated`，`error` 数组每项包含 `message` 和 `truncated`。HTTP 接口直接返回 JSON。SDK 仍可读取旧响应中的错误对象和 `size_bytes`。使用 `model_dump(exclude_unset=True)` 可只导出接口实际返回的字段。

```python
task = client.studio.get_task(task_id)
for output in task.outputs or []:
    print(output.name, output.value, output.truncated)

result = client.studio.get_node(task_id, node_code="Raw/Code")
for output in result.node.outputs or []:
    print(output.name, output.value)
if isinstance(result.node.error, list):
    for error in result.node.error:
        print(error.message)
```

`list_tasks_by_out_id()` 返回 `items` 和 `next_cursor`。查询下一页时传入返回的游标，游标为空表示已到最后一页。每页支持 1–100 条，同一外部标识可匹配多条任务。

`create()` 从 `workflow.execution_argos` 接收 `out_id` 和 `metadata`，`run_with_params()` 从请求顶层的 `execution_argos` 接收这两个字段。同步和异步客户端使用相同的请求模型。

```python
from pyromind_sdk.client.models import TrainingTaskCreateRequest, WorkflowRunRequest

submission = {"out_id": "agent#run", "metadata": {"run": "r42"}}
create_request = TrainingTaskCreateRequest(
    name="train",
    workflow={
        **workflow,
        "execution_argos": [submission, *(workflow.get("execution_argos") or [])],
    },
)
run_request = WorkflowRunRequest(workflow_name="train", execution_argos=[submission])
```

每个工作流最多包含一个 `InputNode` 和一个 `OutputNode`。两者均可省略，已禁用的节点也计入各自的数量限制。输出参数名（`endSlots[].name`）去掉首尾空白后必须唯一，长度为 1–64 个字符，只允许英文字母、数字、下划线和中划线。

提交工作流时，服务端会检查提交用户是否已在 Studio 节点库激活系统节点 `OutputNode`，即使该节点没有连线也需要激活。`InputNode` 和 `PrimitiveNode` 只提供本地值，无需激活。

DSL 直接使用槽位 ID（`primitiveSlots[].id`、`endSlots[].id`）。ID 在节点内须唯一，且符合 ASCII 标识符规则 `^[A-Za-z_][A-Za-z0-9_]*$`。不能使用 Python 关键字以及 `id`、`disabled`、`primitiveSlots`、`endSlots`、`origin`、`__debug__`。将输出槽位 ID 从 `e-1` 改为 `e_1` 时，需同步修改对应的 `targetHandle` 或 DSL 参数。输入槽位则同步修改 `sourceHandle` 或 DSL 属性引用。输出参数名仍可使用 `model-path`。

每个输出槽位必须恰好连接一个可执行上游节点，`OutputNode` 不能有出边。若槽位带有 `sourceNodeId` 或 `sourceHandle`，它们须与连线一致。没有槽位时允许空执行。DSL 导出和提交会同时规范化带前导零的节点 ID 和槽位来源 ID。

同步和异步客户端都会在提交前检查节点数量、槽位 ID、输出参数名和输出连线。校验失败时，`create()` 抛出 `ValueError`，`submit_dsl()` 抛出 `DslSubmissionValidationError`。重复声明的错误码为 `DUPLICATE_INPUT_NODE` 或 `DUPLICATE_OUTPUT_NODE`，报告会标出前两个冲突节点的代码行。输入和输出槽位不合法的错误码分别为 `INVALID_INPUT_SLOT` 和 `INVALID_OUTPUT_SLOT`。

将 Python DSL 源码直接传给 `submit_dsl()`，返回与 `create()` 相同的 `TrainingTaskCreateResponse`。异步客户端使用相同参数，通过 `await` 调用。源码位置仅保留在本次调用的内存中，供提交校验报告使用。

SDK 原样提交 1–255 个字符的自定义业务号 `out_id`。省略、传 `None` 或空字符串时，SDK 为每次提交生成新的 `sdk-dsl:<UUIDv4>`。

```python
from pyromind_sdk import DslSubmissionUnknownError, DslSubmissionValidationError

try:
    task = client.studio.submit_dsl(dsl_source, name="train", out_id="agent#run")
except DslSubmissionValidationError as exc:
    validation = exc.report.model_dump()
except DslSubmissionUnknownError as exc:
    candidates = client.studio.list_tasks_by_out_id(exc.out_id)
```

校验报告通过 `stage` 区分本地 DSL 错误与平台校验错误。平台在校验失败时返回已创建的任务 ID，SDK 将其保存在 `exc.report.task_id`，可用 `client.studio.get_task(exc.report.task_id)` 查看失败记录。本地校验失败或平台未提供 ID 时，该字段为 `None`。

平台结构化校验项命中本次提交的节点时，SDK 返回 `node_code`、`dsl_variable` 和 `dsl_line`，并保留平台提供的校验项错误码、消息和参数名。旧平台只返回摘要时，SDK 以工作流级错误报告。受理结果未知时，用原客户端和集群按游标查找并核对原任务，再判断能否重提。

将 Kafka 消息值传给本地解码函数，可接收 JSON 字节串、JSON 字符串或字典。

```python
from pyromind_sdk import decode_workflow_event

event = decode_workflow_event(record.value)
```

函数解码 `gzip+base64` 结果字段。工作流和节点的 `error` 解压后是数组，每项包含 `message` 和 `truncated`。历史消息中的错误对象和使用 zlib 与 Base64 编码的 `data.error_msg` 仍可解码。Kafka 的 `input` 和 `outputs` 每项包含 `name`、`value` 和 `truncated`。历史 Kafka 消息带有 `size_bytes` 时，解码会保留该字段。

工作流终态消息超过 512 KiB 时，平台先按压缩后的大小从大到小省略 `data.nodes[]` 中的 `input` 和 `outputs`。仍超限时才省略 `data.outputs`。解码保留 `null` 和 `"[Omit]"`。若 `data.outputs` 为 `"[Omit]"`，可用 `client.studio.get_task(task_id).outputs` 查询已保存的工作流输出。单个节点的参数可用 `get_node()` 查询。入库时已裁剪的值仍显示为 `"[Omit]"`。

压缩数据格式错误时抛出带字段路径的 `ValueError`。解压总量默认上限为 16 MiB，可通过 `max_decoded_bytes` 调整。

### JupyterLab (`client.jupyter`)

| 方法 | 用途 |
| --- | --- |
| `list()` / `list_page()` | 列出 JupyterLab 实例。 |
| `create()` / `get_instance()` / `update()` / `delete()` | 创建和管理实例。 |
| `get_internal_ip()` | 获取实例的集群内网 IP。 |
| `pause()` / `resume()` | 暂停或恢复实例。 |

异步客户端中该服务的属性名为 `client.instances`。

### 推理 (`client.inference`)

| 方法 | 用途 |
| --- | --- |
| `list()` / `list_page()` | 列出推理任务。 |
| `create()` / `get_job()` / `update()` / `delete()` | 创建和管理任务。 |
| `get_internal_ip()` | 获取任务的集群内网 IP。 |
| `pause()` / `resume()` | 暂停或恢复任务；`resume()` 当前仅同步客户端提供。 |
| `get_framework()` / `get_inf_image()` | 查询可用推理框架及对应镜像。 |

### EchoMind (`client.echomind`)

| 方法 | 用途 |
| --- | --- |
| `list()` / `list_page()` | 列出 EchoMind 任务。 |
| `create()` / `get_job()` / `update()` / `delete()` | 创建和管理任务。 |
| `get_internal_ip()` | 获取任务的集群内网 IP。 |
| `pause()` / `resume()` | 暂停或恢复任务。 |

### 评测 (`client.evaluations`)

| 方法 | 用途 |
| --- | --- |
| `list_scripts()` / `list_workflows()` / `list_workflow_nodes()` | 查询内置脚本、已保存的工作流，以及某个工作流里的可执行节点。 |
| `list_jobs()` / `create_job()` / `get_job()` / `update_job()` / `delete_job()` | 创建和管理评测任务。 |
| `create_run()` / `list_runs()` / `get_run()` / `wait_run()` / `stop_run()` / `delete_run()` | 提交运行、轮询、等待完成、停止和删除运行。 |
| `read_atif()` / `read_atifs()` | 读取一份 ATIF（一份运行产出多份时取第一份），或读取本次运行的全部 ATIF。 |
| `read_asset()` | 读取与运行 ATIF 同目录的文件，或 `/workspace/...` 绝对路径下的文件，例如轨迹里引用的图片。 |

同步和异步客户端都通过 `client.evaluations` 暴露该服务。`wait_run()` 在到达超时时间后运行仍未结束时抛出 `EvaluationRunTimeout`（可从 `pyromind_sdk` 导入）。业务错误统一以 HTTP 400 返回，请根据 `PyroMindAPIError.error_code`（`"404"`、`"409"`、`"413"` 等）分支，而不是 `status_code`。

### 文件共享 API (`client.storage`)

| 方法 | 用途 |
| --- | --- |
| `list()` / `list_page()` | 列出文件共享任务，支持分页。 |
| `submit()` | 提交跨集群文件共享任务。 |
| `cancel()` | 取消待执行的共享任务。 |
| `clear_finished()` | 清理已完成的任务记录。 |
| `delete()` | 从当前用户的列表里隐藏终态任务。 |

同步和异步客户端都通过 `client.storage` 暴露该服务。

### 用户信息 (`client.profile`)

| 方法 | 用途 |
| --- | --- |
| `get_user_info()` | 获取账户信息，可选择包含积分信息。 |
| `get_user_clusters()` | 列出账户已开通的集群编码。 |
| `get_access_key()` / `get_storage_info()` | 获取访问密钥或存储凭据。 |
| `add_key()` / `list_keys()` | 添加和列出 SSH 公钥。 |
| `get_user_clusters()` | 列出当前账户已开通的集群编码。 |

### 存储 API (`client.storage_api`)

| 方法 | 用途 |
| --- | --- |
| `file_shares` / `shares` | 访问同集群文件分享任务。 |
| `transfers` / `transfer` | 访问跨集群文件传输任务。 |
| `submit()` / `list_page()` / `list()` | 提交和列出跨集群传输任务。 |
| `cancel()` / `delete()` / `clear_finished()` | 取消、删除或清理已结束的传输任务。 |

`ProfileClient` 仅在同步顶层客户端中提供。

### 存储 API (`client.storage_api`)

| 方法 | 用途 |
| --- | --- |
| `file_shares` / `shares` | 访问同集群文件分享任务。 |
| `transfers` / `transfer` | 访问跨集群文件传输任务。 |
| `submit()` / `list_page()` / `list()` | 提交和列出跨集群传输任务。 |
| `cancel()` / `delete()` / `clear_finished()` | 取消、删除或清理已结束的传输任务。 |

### 存储 (`StorageClient`)

| 方法 | 用途 |
| --- | --- |
| `list_files()` / `file_exists()` | 列出对象并检查对象是否存在。 |
| `upload_file()` / `upload_folder()` | 上传单个文件或目录树。 |
| `download_file()` / `download_folder()` | 下载单个文件或目录树。 |
| `delete_file()` / `delete_folder()` | 删除单个对象或目录前缀。 |
| `close()` | 释放底层存储客户端。 |

## 在 Kubernetes 上使用 Docker CLI（`docker-rt`）

SDK 还包含 `docker-rt`：一个兼容 Docker Engine API 的服务，会把支持的 Docker CLI 请求转换为由 Kubernetes 支持的 PyroMind 沙箱操作。已有工具可以继续调用 `docker` 命令，而实际工作负载运行在 Kubernetes 集群上。

安装 `pyromind-sdk` 后，配置平台凭据和目标集群，再启动守护进程：

```bash
export PYROMIND_API_KEY="your-api-key"
export PYROMIND_CLUSTER="us-west-1"

docker-rt
```

在另一个终端注册本地 Docker context，然后使用 Docker CLI：

```bash
docker-rt-context
docker version
docker run -d --name demo busybox:1.36 sleep 300
docker ps
docker exec demo echo hello
docker rm -f demo
```

`docker-rt-context` 会将 Docker CLI 切换到 `docker-rt` 端点。守护进程需要 Docker CLI，并且必须能访问配置的集群。常见容器生命周期和 exec 命令均可使用；镜像构建和端口转发有额外行为与限制。`docker logs`、`docker events`、`docker compose`、`docker buildx`、`docker network` 这些命令在 docker-rt 下会直接被 CLI 包装器拦截并给出提示，BuildKit 也不可用。完整清单与每项不可用的原因请参阅专门的 [`docker-rt` 文档](pyromind_sdk/docker_rt/README.md)。

### 命令通道（rift）

`docker exec`、交互式 `docker exec -it` 与 `docker attach` **默认走** rift 数据面；
`docker cp` 只有 rift 一条通道。Pod Running 只是前置条件：**平台在创建沙箱 Pod 时
注入 `rift-client`**（initContainer 拷二进制 + per-sandbox token Secret），它以
PID 1（`--supervise`）运行并 exec 用户进程。`docker-rt` 不上传任何东西，只等
rift-client Ping 通之后才把容器标成 Running/Up。exec 经 **rift gateway**（8082 的
WebSocket 隧道）转发到沙箱 Service 的 `7500` 端口——不是运行时开关：

```text
docker exec              -> docker-rt -> rift gateway（鉴权）-> Service:7500 -> rift-client
docker exec  （连不上）   -> docker-rt -> middleware exec-stream / 终端（静默，记 WARNING）
docker cp                -> docker-rt -> rift gateway（鉴权）-> Service:7500 -> rift-client
```

要求与行为：

- 设置 `DOCKER_RT_RIFT_GATEWAY` 指向可达的 gateway（或设 `PYROMIND_CLUSTER`，由
  SDK 集群表解析）：公网 CA 用 `DOCKER_RT_RIFT_GATEWAY_TLS=true`，自签/私有 CA 用
  `DOCKER_RT_RIFT_GATEWAY_CA=/path/ca.pem`。gateway 侧用 `RIFT_AUTH_URL` 指向平台
  鉴权接口。没有 gateway 时，exec 回退 middleware，cp 以 `[RIFT_UNAVAILABLE]` 失败。
- rift-client 的 Go 源码与注入镜像在独立仓库 `rift-client`；SDK 只带 Python gRPC
  stubs 与 proto。
- `docker start` 在 rift-client Ping 通之前不会返回
  （`DOCKER_RT_RIFT_PING_ATTEMPTS` × `DOCKER_RT_RIFT_PING_INTERVAL`），始终不通则
  start 失败、容器不会显示为 Running；已就绪的通道按
  `DOCKER_RT_RIFT_HEALTH_INTERVAL` 周期复检。
- 回退对调用方静默，且绝不重跑：exec 请求已经发出后再断流只报错、不换传输。
  每次回退都打一行脱敏 WARNING（`reason=rift_not_ready` / `legacy_sandbox` /
  `rift_unavailable: ...`）。
- **平台注入上线之前**创建的沙箱没有 rift-client，走 middleware 通道（legacy 回退）；
  `docker stop` + `docker start` 恢复 Pod，平台会在 resume 时刷新 token Secret。
- Gateway 用该 sandbox 自己的 rift 密码（取自平台 `get_sandbox` 的 `rift_password`，
  不是用户 access key）与沙箱 `Pipe` 里的值比对，并把同一个密码作为
  `x-rift-token` 转发；Pod 内从挂载的 Secret 文件读取（`0444`，非 root 镜像用户也能
  读）并做常量时间比较。不涉及公钥、KV 或签名。
- `rift-client` 不可达的飞书告警由 **gateway** 发出（按 sandbox 统计连续失败），本机
  daemon 不发通知。

完整环境变量表见
[`pyromind_sdk/rift/README.md`](pyromind_sdk/rift/README.md)。

## 自定义工作流节点

SDK 支持从 YAML 加载节点定义，也可以将 Python 函数转换为节点配置。例如：

```python
from pyromind_sdk.nodes.python_to_yaml import python_function_to_yaml_config

def uppercase(text: str) -> str:
    return text.upper()

node_config = python_function_to_yaml_config(uppercase)
```

YAML 格式、节点校验及更多用法见[节点 SDK 文档](pyromind_sdk/README_CN.md)和[示例目录说明](pyromind_sdk/examples/README.md)。

## 工作流工具和 CLI

客户端的工作流包可校验工作流载荷，并在标准格式与轻量格式之间转换。公开工具包括 `validate_workflow`、`validate_standard_format`、`to_workflow_lite`、`to_workflow_standard`、`WorkflowLiteConverter` 和 `LayoutGenerator`。

`pyromind` 命令提供以下面向使用者的工具：

| 命令 | 用途 |
| --- | --- |
| `pyromind python-to-yaml <file> <function> --node-name <name>` | 静态分析 Python 函数，并输出或写入 YAML 节点定义。 |
| `pyromind docker-rt` | 启动下文所述的 Docker 兼容运行时。 |

例如，将节点定义写入文件：

```bash
pyromind python-to-yaml examples.py uppercase \
  --node-name UppercaseNode \
  --output uppercase_node.yaml
```

## 示例

- [API 客户端示例](pyromind_sdk/examples/openapi/API_CLIENT_EXAMPLES.md)
- [示例目录说明](pyromind_sdk/examples/README.md)
- [`docker-rt` 指南](pyromind_sdk/docker_rt/README.md)

## 开发

本地运行单测时，按 [CI 单测配置](.github/workflows/unit-tests.yml) 选择 Python 版本并安装依赖。分别使用其中的 SDK 和 `docker-rt` 单测命令，保留 SDK 单测的排除项。

运行集成测试前，选择具体用例并核对 Portal 地址、目标集群和凭据。部分用例默认访问生产环境，可能创建或删除集群资源。

## 许可证

本项目基于 MIT License 发布，详见 [LICENSE](LICENSE)。
