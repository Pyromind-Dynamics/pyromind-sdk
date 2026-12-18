# 用 SDK 调用 Evaluation 评测

本文讲清楚三件事：用 `client.evaluations` 创建评测任务、提交运行、读取结果；自定义脚本怎么写、怎么拿参数；自定义 HTML/JS 结果页怎么对接。控制台的 Evaluation 页面走同一套服务，SDK 走 `/api/v1/evaluations`，页面登录走 `/evaluation_api`。

方法定义在 `pyromind_sdk/client/evaluation.py`。同步、异步客户端都通过 `client.evaluations` 暴露这些方法，异步用法见 [第 9 节](#9-异步客户端)。

## 1. 创建客户端

```python
from pyromind_sdk import PyroMindAPIClient

client = PyroMindAPIClient(api_key="你的 API Key", cluster="目标集群")
```

| 参数 | 作用 | 不传时 |
|---|---|---|
| `api_key` | 每个请求的 `Authorization: Bearer ...` | 读取 `PYROMIND_API_KEY`；都没有时构造失败 |
| `base_url` | 接口基址，末尾包含 `/api/v1` | 读取 `PYROMIND_BASE_URL`，默认 `https://api-portal.pyromind.ai/api/v1` |
| `cluster` | 每个请求的 `X-Cluster`；任务、工作流、存储都在这个集群 | 读取 `PYROMIND_CLUSTER`；都没有时为空，不会自动选集群，**建议显式传入** |
| `timeout` | 单次 HTTP 超时（秒） | `30` |
| `max_retries` | 失败重试次数 | `3` |

用完后 `client.close()`，或写成上下文管理器。异步客户端把 `PyroMindAPIClient` 换成 `PyroMindAsyncAPIClient`，方法名前加 `await`。

`cluster` 带 `#环境` 后缀（例如 `xxx#dev`）时，必须同时配置 `base_url`（参数或 `PYROMIND_BASE_URL`）指向该环境，否则构造时直接报错。

## 2. API 方法索引

成功响应是 `{success, data}`，SDK 只返回 `data`。非 2xx 抛 `PyroMindAPIError`，错误处理见 [第 8 节](#8-错误处理)。

| 方法 | 接口 | 返回 / 说明 |
|---|---|---|
| `list_scripts()` | `GET /evaluations/scripts` | `items`、`display_types`（内置脚本目录） |
| `list_workflows()` | `GET /workflow/workflows` | `items`；只列当前用户保存的工作流，Studio 未开通时失败 |
| `list_workflow_nodes(workflow_name)` | `GET /workflow/workflow_nodes` | `items`，每项 `{value, label}`；只列可执行节点 |
| `list_jobs(out_id=None, search_key=None, page_number=1, page_size=20)` | `GET /evaluations/jobs` | `items`、`total`、`page_number`、`page_size`；每项带 `latest_run`、`run_count`，不含脚本和 HTML 正文；`page_size` 最大 100 |
| `create_job(payload)` | `POST /evaluations/jobs` | 任务，含服务端分配的 `id` |
| `get_job(job_id)` | `GET /evaluations/jobs/{job_id}` | 任务全文；`script_content`、`html_template` 返回存储路径（历史任务可能仍是内联全文）；已保存过 `api_key` 时返回空字符串 |
| `update_job(job_id, payload)` | `PUT /evaluations/jobs/{job_id}` | 更新后的任务；顶层字段只传要改的，`extra_params` 传了就整体替换，但没传或传空 `api_key` 时会保留已保存的密钥 |
| `delete_job(job_id, force=False)` | `DELETE /evaluations/jobs/{job_id}` | `{"deleted": true}`；仍有活动运行且 `force` 为假时 `error_code="409"` |
| `create_run(job_id)` | `POST /evaluations/jobs/{job_id}/runs` | 新运行；普通评测请求立即返回、`live` 通常为真；仅回放任务直接返回已完成记录 |
| `list_runs(job_id, page_number=1, page_size=100)` | `GET /evaluations/jobs/{job_id}/runs` | 运行分页；`page_size` 最大 200 |
| `get_run(run_id)` | `GET /evaluations/runs/{run_id}` | 运行加任务摘要，含 `task_status`、`live`、`result_available`、`result_atif_source`、`result_display_source` |
| `wait_run(run_id, timeout=3600, interval=5)` | 反复 `GET /evaluations/runs/{run_id}` | `live` 为假后的运行；超时抛 `EvaluationRunTimeout` |
| `stop_run(run_id)` | `POST /evaluations/runs/{run_id}/stop` | 停止后的运行；已结束时 `error_code="409"` |
| `delete_run(run_id, force=False)` | `DELETE /evaluations/runs/{run_id}` | `{"deleted": true}`；挂了 Studio 任务的活动运行且 `force` 为假时 `error_code="409"`，没有任务的回放记录直接删除 |
| `read_atif(run_id)` | `GET /evaluations/runs/{run_id}/atif` | `{"run", "atif", "atif_count"}`；清单型多 ATIF 时只返回第一份（回放的多份样本是数组，见 5.3） |
| `read_atifs(run_id)` | `GET /evaluations/runs/{run_id}/atifs` | `{"run", "atifs", "total"}`；`atifs` 每项 `{index, name, path, atif}` |
| `read_asset(run_id, path)` | `GET /evaluations/runs/{run_id}/asset` | `EvaluationAsset`（`content`、`media_type`、`filename`），文件字节而非 JSON |

`job_id`/`run_id` 用整数；`create_job` 返回的 `job["id"]` 原样传入即可，纯数字字符串也接受，字符串 `"id"` 会在发请求前被拒绝。

## 3. 一次评测的最短路径

```python
import json
from pyromind_sdk import PyroMindAPIError, PyroMindAPIClient

with PyroMindAPIClient(api_key="你的 API Key", cluster="目标集群") as client:
    job = client.evaluations.create_job({
        "name": "chat-single",
        "display_type": "multi_turn",
        "script_source": "builtin",
        "script_id": "external_chat",
        "sample_data": json.dumps({
            "messages": [{"role": "user", "content": "1+1 等于几"}],
            "expected": "2",
        }, ensure_ascii=False),
        "extra_params": {
            "openai_endpoint": "https://example.com/v1",
            "model": "gpt-4o-mini",
            "api_key": "sk-...",
        },
    })

    run = client.evaluations.create_run(job["id"])
    done = client.evaluations.wait_run(run["id"])

    if done["task_status"] != "Succeeded":
        raise RuntimeError(done.get("error_message") or done["task_status"])
    try:
        atif = client.evaluations.read_atif(done["id"])["atif"]
    except PyroMindAPIError as exc:
        raise RuntimeError(done.get("error_message") or exc.message) from exc
```

同一个任务可以多次 `create_run`：每次得到新的运行编号，任务编号不变。

`result_available` 为真表示运行记录已有 ATIF 路径，并且运行已经关联到 Studio 任务（回放运行则要求已完成）；它不保证文件已经写好、内容可读。判断成功要看 `task_status`，同时保留 `read_atif` 的 `error_code="404"` 分支，并用 `error_message` 说明原因。

## 4. 创建任务的字段

参数枚举速查见 [evaluation-sdk-parameters.md](evaluation-sdk-parameters.md)。

`create_job` 的字典就是服务端的 `EvaluationJobCreateRequest`。

`script_content`、`html_template` 在**创建/更新时传文件全文**，不是本地路径：本机文件用 `Path("score.py").read_text(encoding="utf-8")` 读成字符串；文件已在对象存储时，先用 `StorageClient.download_file` 取出字节并解码，再放进同一个参数。服务端会把内联内容转存到用户存储，数据库只保存路径，因此 `get_job` 返回的是**存储路径**；需要原文时用 `StorageClient.download_file` 按该路径取回（它接收对象键；若路径以 `/workspace/` 或 `workspace/` 开头，先去掉前缀）。历史任务的这两个字段可能仍是内联全文。修改已有任务的脚本/模板时，先下载原文、改完再以全文提交 `update_job`；直接修改 `get_job` 返回的路径字符串不会改到源码。

| 字段 | 说明 |
|---|---|
| `name` | 必填，1–128 字符 |
| `out_id` | 可选，用来筛选任务（≤128 字符）。请求里的 `project_id` 会被忽略 |
| `display_type` | 接口接受 7 种之一，默认 `multi_turn`；控制台只新建 `multi_turn` 或 `custom_html`（另有自定义工作流入口），PCB、Web Agent 用 `custom_html`。普通入口的 `workflow_name` 会写成 `builtin/{display_type}`，所以展示类型同时决定结果页和内置工作流；自定义工作流例外。别名由服务端归一 |
| `sample_data` | 一个字符串。去掉前导空白后以 `{`/`[` 开头时按 JSON/JSONL 解析并转存到用户存储，否则当作已有存储路径；数据库只保存路径，运行时改写成 Pod 内路径。`get_job` 返回路径；历史任务可能仍是内联内容 |
| `script_source` | `builtin`（默认）或 `custom` |
| `script_id` | 内置脚本编号：`local_chat`、`external_chat`、`atif_replay`。不传时内置脚本按 `local_chat` 保存。自定义脚本传 `null`。控制台按用户选择的推理策略发送这三个编号 |
| `script_name` / `script_content` | 自定义脚本必填。`script_content` 传脚本全文（≤1 MB），服务端转存后数据库保存路径；也可直接传已有存储路径。`script_name` 可选，有值时必须是纯 `.py`/`.sh`；传全文时服务端会生成文件名，传路径且不传文件名时编辑回显为空 |
| `workflow_name` | 留空使用 `builtin/{display_type}`；自定义工作流必须是当前用户存储里的 Xyflow JSON |
| `extra_params` | 对象，不是 JSON 字符串。放模型参数、`output_node_id`、`_workflow_group_values`、`_script_bindings` 等。仍可放 `output_path_mode`，请求没单独传该字段时使用这里的值 |
| `input_bindings` | 把参数名绑定到工作流节点编号；内置工作流可以不传。控制台表单不提供，只能通过 SDK/API 传 |
| `atif_output_path` | `custom` 时是轨迹文件。`specified` 不带 `.json`/`.jsonl` 时是结果目录，否则只取文件名。`auto` 忽略。见 5.5 节 |
| `output_path_mode` | 可选，`auto` / `specified` / `custom`。单独字段优先；不传、传空或传 `null` 时仍读取 `extra_params.output_path_mode`。保存后写回 `extra_params`，运行时从那里读取。查询结果也会带上这个字段 |
| `html_template_name` / `html_template` | `custom_html` 必须提供模板内容（≤2 MB）。`html_template` 可传完整 HTML 全文（服务端转存为路径），也可直接传已有存储路径。`html_template_name` 可选，有值时必须是纯 `.html`/`.htm`；传全文时服务端会生成文件名。自定义工作流上传 HTML 后按 `custom_html` 保存 |

`custom_html` 必须提供 `html_template`。`html_template_name` 可以不传。其它展示类型不保存 HTML。

### 4.1 控制台与直接调用 API 的差异

控制台表单是 SDK 用法的一种预设，以下行为只在控制台成立：

| 交互 | 控制台行为 |
|---|---|
| 展示类型 | 只提供多轮对话、自定义渲染模板、自定义工作流。普通入口提交 `workflow_name=builtin/{display_type}`；自定义工作流必须上传 HTML，并按 `custom_html` 保存 |
| 推理策略与脚本 | 多轮对话固定使用内置脚本，三种策略分别对应 `local_chat`/`external_chat`/`atif_replay`；`custom_html` 只有仅回放时可用内置 `atif_replay`，启动/调用推理服务时必须上传自定义脚本（`script_id=null`）；自定义工作流不显示这一步，固定保存 `inference_mode="local"`、`script_id="local_chat"`（仅元数据） |
| 样本 | 除“自定义脚本 + 非回放”外必填；自定义工作流也要求填写。`atif_replay` 的样本必须是带 `steps` 的 ATIF，`messages` 对话样本会被拒绝。API 允许内置对话脚本建任务时留空，但运行时仍会因缺样本失败 |
| 输出 | 只有两种：从 output 自动读取，或指定路径。指定路径默认不提交目录，服务端使用 `/workspace/evaluations/{jobId}/runs/{runId}/`。点“从存储选择”仍属于指定路径，用选中的目录替换默认地址，保存去掉 `/workspace/` 前缀的目录，不附带 json 文件名 |
| 仅 SDK/API | `input_bindings`、可省略的 `output_node_id`、自定义脚本（非回放）可省略的 `sample_data`（内置脚本运行时仍需样本） |

本地模式的模型目录在控制台也会先转成去掉 `/workspace/` 前缀的存储相对路径，运行时服务端再映射回 Pod 内路径；控制台要求选择推理镜像，但服务端准备运行时不读取它，也不会据此换镜像。

## 5. 执行方式与自定义脚本

`local_chat`、`external_chat`、`atif_replay` 会锁定执行方式，请求里的 `inference_mode` 会被覆盖。执行方式由 `script_id` 决定，不再根据有没有 `openai_endpoint` 选择。库里仍保存着旧编号 `openai_chat` 的任务，读取和运行时会按当时有没有端点映射成 `external_chat` 或 `local_chat`。自定义脚本没有这三个编号，仍按是否传 `openai_endpoint` 决定：有端点走外部调用，没有按本地推理处理；`inference_mode` 只额外影响 `"replay"`——自定义脚本传 `replay` 会被拒绝（回放不执行脚本），传 `local` 但同时带端点仍按外部运行。

### 5.1 外部模型：`external_chat`

不启动平台推理服务。

```python
"script_source": "builtin",
"script_id": "external_chat",
"extra_params": {
    "openai_endpoint": "https://example.com/v1",
    "model": "gpt-4o-mini",
    "api_key": "sk-...",
    "temperature": 0,
}
```

`openai_endpoint` 必填，且必须是 `http://` 或 `https://` 地址；不以 `/chat/completions` 结尾时会自动补上。`model` 必填，外部调用不会去 `/models` 自动发现模型。`api_key` 会放进运行环境的 `EVAL_API_KEY`，保存后 `get_job` 不再返回明文。

### 5.2 本地模型：`local_chat`

不要传 `openai_endpoint` 和 `model`。本地推理必须使用内置工作流 `builtin/{display_type}`。

```python
"script_source": "builtin",
"script_id": "local_chat",
"extra_params": {
    "model_path": "models/Qwen2.5-VL-7B-Instruct",
    "inference_engine": "vllm",   # vllm | sglang
    "gpu_count": 1,               # 1–8
    "gpu_product": "NVIDIA-H100-NVL",
    "port": 3000,
    "max_model_len": 8192,
    "startup_probe_max_duration": 1200,
}
```

`model_path` 必填，按当前用户存储解析：可以写成 `models/...` 这类相对路径或 `/workspace/...`，运行时统一改写成 Pod 内 `/workspace/...` 路径，不能指向用户存储之外，也不能含 `..`，否则建运行时报错。本地对话脚本在 `model` 为空时会从推理服务的 `/models` 发现模型，并要求恰好有一个。`gpu_count` 为 1–8，`port` 为 1–8000，`max_model_len` 为 1–1048576，`startup_probe_max_duration` 为 30–86400 秒；`inference_engine` 只能是 `vllm` 或 `sglang`。控制台本地模式要求选择推理镜像（SDK 可以不传）；服务端准备运行时不读取它，也不会据此更换镜像。模型启动可能超过单次 HTTP 的 30 秒——提交请求不受影响，等待完成要靠 `wait_run`，把它的 `timeout` 设得大于启动探针时间。

选择可用显卡时，使用 `client.get_gpu_info(available_only=True)`；完整入参、出参、状态语义和同步/异步示例见 [查询可用显卡](evaluation-sdk-gpu.md)。写入 `extra_params.gpu_product` 时取 `display_name`（如 `NVIDIA-H100-NVL`），不要取短值 `name`。

以上参数校验只在 `workflow_name` 是内置工作流时执行。自定义工作流不会启动平台推理节点；需要本地模型时，由模板自己提供推理服务。

### 5.3 已有轨迹：`atif_replay`

不调用模型，样本必须是带 `steps` 的 ATIF。`extra_params.strict_schema`、`max_samples` 是脚本参数；仅回放不执行 `atif_replay.py`，而是由服务端直接读取样本，所以这两个参数不生效。直接回放只校验样本能解析为 JSON/JSONL，且每份文档含 `steps` 数组；`messages` 样本返回 400。控制台的“仅回放 ATIF”不显示输出路径，也不经过运行器：存储里是合法 ATIF 文档时直接读取，粘贴的 JSON 会先整理成文档，JSONL 或需要整理的样本会写一份副本；`output_path`/`atif_output_path` 不参与。

多份轨迹可以写成 `{"samples": [atif, atif]}` 或 JSONL；整理后是一个 ATIF 数组，`read_atif` 原样返回这个数组，`read_atifs` 也只有一项、其 `atif` 是这个数组，控制台按所选展示类型渲染。自定义脚本自己产出多份 ATIF 时则走 5.6 的 `result_atif_paths` 和清单规则。

### 5.4 自定义脚本

脚本单独上传，运行目录里没有 `common.py`。脚本和后端约定的配置由运行器写入 `--config` 指向的 JSON：

| 配置字段 | 内容 |
|---|---|
| `job_id` | 恒为 `null`，预留给运行器 |
| `sample_data` | 样本的 Pod 内路径（新任务）；历史任务可能仍是内联字符串 |
| `openai_endpoint` | 外部模式是保存的地址；本地模式在保存时为空，运行时由推理节点写入 |
| `display_type` | 任务的展示类型 |
| `extra_params` | 任务参数；不含 `api_key`、`output_path_mode`、`output_node_id`、`_script_bindings` |
| `output_path` / `atif_output_path` | 本次运行的结果目录 / 轨迹文件 |
| `write_mode` | 固定 `overwrite`。目标文件已存在时，脚本启动前删除 |
| `run_id` | 本次运行编号 |
| `runner_result_path` | 可选的结果说明文件；不写时运行器用 `atif_output_path` 和任务展示类型 |

密钥不进入命令字符串：运行器把它放进环境变量 `EVAL_API_KEY`，也放进脚本目录旁的 `runner_api_key`。

脚本必须自己写出 ATIF。可选地在 `runner_result_path` 写：

```json
{"result_atif_path": "...", "result_display_type": "custom_html"}
```

`result_atif_path` 省略时使用 `atif_output_path`；整个文件不写也可以，只要 ATIF 已经落盘。没有轨迹文件时运行失败。

调用已有推理服务，并用 `_script_bindings` 把三个运行时值抄到脚本自己的键名下：

```python
"script_source": "custom",
"script_id": None,
"script_name": "score.py",
"script_content": open("score.py", encoding="utf-8").read(),
"extra_params": {
    "inference_mode": "external",
    "openai_endpoint": "https://example.com/v1",
    "model": "vision-model",
    "api_key": "sk-...",
    "_script_bindings": {
        "endpoint": "my_endpoint",
        "model": "my_model",
        "api_key": "my_key",
    },
}
```

`endpoint` 抄的是本次 `openai_endpoint`（本地推理是服务启动后的地址）；`model` 抄 `extra_params.model`，控制台本地模式会先删掉 `model`，所以是空字符串；`api_key` 抄 `runner_api_key` 文件里的密钥。脚本看到的 `extra_params` 通常仍保留 `model` 键（直接调 API 且本地自定义脚本时），但 `api_key` 原键不会留下，只有改名后的键。不需要改名就不要传 `_script_bindings`。

自定义工作流不会注入评测运行器命令，结果从模板节点输出里找：优先读一行 `PYROMIND_EVAL_RESULT {"result_atif_path": "...", "result_display_type": "..."}`，或者读名为 `result_atif_path`、`atif_output_path`、`display_type` 等的参数；找不到时回退到本次运行预先算好的路径。回退路径的文件不存在时，运行状态仍可能是 `Succeeded`、`result_available` 也可能为真，但 `read_atif` 返回 `error_code="404"`，可查看 `error_message`。

控制台的自定义工作流会固定保存 `inference_mode="local"`、`script_id="local_chat"`，仅作元数据，不会据此启动平台推理节点；需要模型时由模板自己提供。

`output_path_mode=auto` 且使用自定义工作流时，可以指定从哪个节点读结果：

| 字段 | 说明 |
|---|---|
| `extra_params.output_node_id` | 模板节点编号，必须是可执行节点；`PrimitiveNode`、`StartNode`、`PrimitiveGroupNode`、`EndNode` 会被拒绝。直接用 `list_workflow_nodes()` 的 `value`。不指定时按查询返回顺序扫描所有节点，后者覆盖前者；其他 `output_path_mode` 下这个字段不生效。控制台在 auto + 自定义工作流时要求必须选择 |
| `extra_params._workflow_group_values` | StartNode/PrimitiveGroupNode 的 `primitiveSlots` 覆盖值，键是 `"{节点编号}:{slot.id}"`（无 id 的旧数据用索引兜底），只在建运行那次生效，不改已保存的工作流；连线属性给空值时提交阶段失败 |

### 5.5 结果路径

每次运行前，服务端按已保存的 `extra_params.output_path_mode` 算出本次目录，并写成 Pod 内 `/workspace/...` 路径。创建或更新时可以在请求顶层传 `output_path_mode`；没传时才用 `extra_params` 里的值，两个都传时以顶层为准，然后写回 `extra_params`。服务端没有默认值：最终仍没有这个键时走上表最后一行；控制台默认 `auto`，并放在 `extra_params` 里提交。脚本看到的 `extra_params` 里没有 `output_path_mode` 和 `output_node_id`（其余被去掉的键见 5.4）。

| `output_path_mode` | 运行时目录 |
|---|---|
| `auto`（控制台「从output自动读取」） | 内置脚本写到 `/workspace/evaluations/output/runs/{运行编号}/trajectory.atif.json`；自定义工作流从 `output_node_id` 指定节点的输出读结果，这个目录只是兜底。忽略 `atif_output_path` |
| `specified`（控制台「指定output路径」，含从存储选择） | 未提供目录时固定 `/workspace/evaluations/{任务编号}/runs/{运行编号}/`。`atif_output_path` 以 `.json`/`.jsonl` 结尾时只取文件名；没有文件名时用 `trajectory.atif.json`。没有这些后缀时，该值就是结果目录，替换默认目录，运行时写入 `trajectory.atif.json`，不把文件名存进路径。不读取 `output_path` |
| `custom`（仅 API；控制台已并入指定路径） | `atif_output_path` 原样使用，不追加运行编号；无扩展名时当目录并补 `trajectory.atif.json`；多次运行写同一个文件。为空时退回「不传」规则 |
| 不传 | `evaluations/{任务编号}/runs/{运行编号}/{轨迹文件名}` |

文件名规则：`auto` 固定用 `trajectory.atif.json`。`specified` 在目录替换时也固定用这个文件名；只有 `atif_output_path` 本身是轨迹文件时才沿用它的文件名。`custom` 取该路径的文件名，没有扩展名时用 `trajectory.atif.json`。结果路径可以写成 `/workspace/...`，也可以写成用户存储内的相对路径；服务端按当前用户目录解析。

每次运行固定覆盖本次目标文件：文件已存在时，脚本启动前删除。创建和更新不再接收 `write_mode`。

### 5.6 一次运行产出多份 ATIF

自定义脚本把每份 ATIF 写到运行目录，再在 `runner_result_path` 用 `result_atif_paths` 列出（相对路径以 `output_path` 为基准）：

```json
{"result_atif_paths": ["a.atif.json", "b.atif.json"], "result_display_type": "custom_html"}
```

运行器逐个检查文件存在；有缺失则本次运行失败。只有一份时 `result_atif_path` 直接指向该文件；多于一份时在 `output_path` 写出 `atif_manifest.json`（`{"atif_files": [...]}`），运行记录指向清单。`result_atif_paths` 与 `result_atif_path` 同时出现时以前者为准。这是自定义脚本的规则；`atif_replay` 的多份样本是数组，见 5.3。

读取时检查清单：最多 50 项，路径不能含 `..`，不能嵌套另一份清单，违反时 `error_code="422"`；单个 ATIF 超过 20 MB、合计超过 50 MB 时 `error_code="413"`。

对清单型多 ATIF，`read_atif` 返回第一份，`read_atifs` 返回全部；页面注入的 `atifs` 内容与顺序相同，但只保留 `index`、`name`、`path`、`atif` 四个字段。只关心单份轨迹时用 `read_atif`；自定义 HTML 或需要展示全部轨迹时用 `read_atifs`。

## 6. 展示模板

`display_type` 决定控制台用哪个页面；页面有没有内容取决于 ATIF 结构。控制台新建任务只提供三种入口：

| 控制台选项 | 保存的内容 | 说明 |
|---|---|---|
| 多轮对话 | `display_type="multi_turn"` | 对话页读 ATIF 的对话步骤；单轮、多模态样本也用这个入口；`extra.turn_rewards`/`extra.turn_adv` 有值时画轮次条 |
| 自定义渲染模板 | `display_type="custom_html"` + `html_template`/`html_template_name` | PCB、Web Agent 等专用展示都用这种方式：上传对应 HTML 模板，模板从 `window.__PYROMIND_EVALUATION__.atifs` 读 ATIF 后自行渲染 |
| 自定义工作流 | `workflow_name` 指向用户工作流；默认 `display_type="multi_turn"`，上传 HTML 模板（可选）后按 `custom_html` 保存 | 结果页按 `result_display_type` 渲染，缺省用保存的 `display_type` |

自定义工作流的结果页以本次运行的 `result_display_type` 为准；它可由节点出参覆盖，与任务保存的 `display_type` 不一致时按节点上报值渲染，任务上的 HTML 模板可能不生效。

接口仍接受 `single_turn`、`multi_turn`、`multimodal`、`pcb`、`defect`、`web_agent`、`custom_html` 七种 `display_type`，历史任务也继续按内置视图渲染；但控制台不再新建 `single_turn`、`multimodal`、`pcb`、`defect`、`web_agent`。编辑历史任务时会保留并提交原来的 `display_type`。新任务需要这些专用页面时，用 `custom_html` 上传模板实现。

`list_scripts` 返回的内置脚本仍然列出全部七种 `supported_display_types`（兼容直接调用 API 的任务）；控制台会按上面的入口过滤。

### 6.1 自定义 HTML（自定义渲染模板）

PCB、Web Agent 等专用展示按这个入口创建（控制台里的选项叫“自定义渲染模板”）：`display_type="custom_html"`，上传对应 HTML 模板。推理策略是启动推理服务或调用已有推理服务时，还要上传自定义脚本（内置脚本选项会被禁用）；仅回放时使用内置 `atif_replay`。结果页把 HTML 放进 `sandbox="allow-scripts"` 的 iframe，并在模板**任何脚本之前**注入：

```js
window.__PYROMIND_EVALUATION__ = {
  atifs: [                      // 本次运行的全部 ATIF，按脚本上报顺序
    { index: 0, name: "a.atif.json", path: "/workspace/.../a.atif.json", atif: { ... } },
  ],
  atif: { ... },                // 等于 atifs[0].atif；没有 ATIF 时为 null
  runId: 12,
  displayType: "custom_html",
};
```

模板约定：

- 直接读 `window.__PYROMIND_EVALUATION__.atifs`，不要自己请求接口（iframe 是隔离源，拿不到登录态）。数据在模板脚本执行前已就绪，可同步读取；需要等 DOM 时在 `window` 上监听 `pyromind-evaluation-ready`（`DOMContentLoaded` 之后触发）。
- 运行目录里的图片用 `await pyromindAsset("assets/相对路径")` 取回，得到可直接给 `<img src>` 的 blob URL；相对路径以**结果文件所在目录**为基准，不能含 `..`。也可以传用户存储内的绝对路径，例如 `await pyromindAsset("/workspace/evaluations/output/runs/12/assets/a.png")`；绝对路径只接受 `/workspace/...`。
- 单次读取 60 秒超时；页面卸载时只回收已创建的 blob URL，未完成请求由超时兜底。需要提前释放 `pyromindAsset` 返回的 URL 时调用 `pyromindReleaseAsset(url)`。
- HTML 必须是文档：开头 8192 个字符内要有 `<!doctype html>` 或 `<html`（服务端去掉 BOM/前导空白并转小写后比较），最大 2 MB。`<head>` 可以省略，结果页会把数据注入到 `<html>` 后面。

```html
<!DOCTYPE html>
<html>
<body>
<div id="app"></div>
<script>
  var data = window.__PYROMIND_EVALUATION__;
  document.getElementById("app").textContent =
    data.atifs.map(function (item) { return item.name + ": " + (item.atif.steps || []).length + " steps"; }).join("\n");
</script>
</body>
</html>
```

脚本也要自定义时，保留 `display_type="custom_html"` 和 `html_template`/`html_template_name`，把 `script_source`、`script_id`、`script_name`、`script_content` 换成 5.4 的值即可。

## 7. 等待、读结果与资源

`wait_run` 的 `timeout` 是总等待时间（默认 3600 秒），`interval` 是轮询间隔（默认 5 秒）；单次查询仍受客户端 `timeout` 限制。超时抛 `EvaluationRunTimeout`（从 `pyromind_sdk` 导入），异常上的 `run` 是最后一次查到的运行。

```python
from pyromind_sdk import EvaluationRunTimeout

try:
    done = client.evaluations.wait_run(run["id"], timeout=7200, interval=10)
except EvaluationRunTimeout as exc:
    print(exc.run["task_status"])
```

终态是 `Succeeded`、`Failed`、`Error`、`Terminated`；返回里有 `live` 时优先按它判断，没有时按 `task_status`（空状态视为仍在运行）。运行已关联 Studio 任务、仍在进行且文件尚未出现时，`read_atif` 的 `atif` 是 `None`，`read_atifs` 的 `atifs` 是空列表；更早（任务尚未关联）或运行结束后文件仍不存在，都是 `error_code="404"`。

轨迹里的图片用 `read_asset`：

```python
asset = client.evaluations.read_asset(done["id"], "assets/asset_0001_image.png")
# 或者使用用户存储内的绝对路径：
asset = client.evaluations.read_asset(done["id"], "/workspace/evaluations/.../assets/asset_0001_image.png")
open(asset.filename, "wb").write(asset.content)
```

`path` 可以相对轨迹文件所在目录，也可以是以 `/workspace/` 开头、位于当前用户存储内的绝对路径；不能含 `..`，不能是 `https://`。`EvaluationAsset` 有 `content`、`media_type`、`filename` 三个字段；文件元数据超过 50 MB 预览上限时 `error_code="413"`。轨迹里的 `https://` 图片由调用方自己下载，不经过这个接口。

## 8. 错误处理

评测接口有两类失败要分开看：

- **请求体结构校验**（名称长度、`display_type` 枚举、HTML 结构/大小、脚本超过 1 MB 等）由 FastAPI 在进入服务前完成，返回 **HTTP 422**，响应体是 `{"detail": "<校验错误字符串>"}`，没有语义错误码。
- **服务端业务校验**（脚本字段缺失、回放样本不合法、推理参数不合法、资源不存在/冲突等）统一返回 **HTTP 400**，语义错误码在 `detail.error.code`，SDK 已解析到 `PyroMindAPIError.error_code`。请按 `error_code` 分支，而不是 `status_code`。

| 情况 | 结果 |
|---|---|
| API Key 无效 | HTTP 401，`PyroMindAPIError` |
| 请求体字段格式不合法 | HTTP 422，`error_code=None`，看 `message` 里的校验原因 |
| 服务端业务校验不通过 | HTTP 400，`error_code="INVALID_PARAMETER"` |
| 任务或运行不存在 | HTTP 400，`error_code="404"` |
| 删除/停止仍有活动运行的记录，且 `force` 为假 | HTTP 400，`error_code="409"` |
| 单个 ATIF >20 MB，或合计 >50 MB | HTTP 400，`error_code="413"` |
| ATIF 不是 UTF-8 JSON，或清单/路径不合法 | HTTP 400，`error_code="422"` |
| `wait_run` 超过总等待时间 | `EvaluationRunTimeout`，运行可能仍在进行 |
| 运行结束但没写出轨迹 | `task_status` 可能是 `Succeeded`，`result_available` 也可能为真，但 `read_atif` 返回 `error_code="404"`；看 `error_message` |

未提供语义错误码时（例如 HTTP 422 的结构校验、FastAPI 本地校验），`error_code` 为 `None`，用 `message` 展示原因。

## 9. 异步客户端

方法名、参数、返回结构与同步版相同，挂在 `PyroMindAsyncAPIClient.evaluations` 上。异步客户端的 `create_job` 和 `create_run` 是非幂等请求，SDK 对它们显式关闭自动重试；同步客户端仍沿用全局 urllib3 重试策略（`max_retries`，502/503/504），可能自动重试 POST，调用方需要自行做幂等或去重。

```python
import asyncio
from pyromind_sdk import PyroMindAsyncAPIClient

async def main():
    async with PyroMindAsyncAPIClient(api_key="你的 API Key", cluster="目标集群") as client:
        job = await client.evaluations.create_job({...})
        run = await client.evaluations.create_run(job["id"])
        done = await client.evaluations.wait_run(run["id"])
        return (await client.evaluations.read_atif(done["id"]))["atif"]

atif = asyncio.run(main())
```

## 10. 控制台与运行记录

- 控制台「从output自动读取」保存 `output_path_mode=auto`。「指定output路径」默认不提交目录，服务端使用 `/workspace/evaluations/{jobId}/runs/{runId}/`。同一项里点「从存储选择」后，选中目录替换该地址，仍保存 `specified`，`atif_output_path` 只写目录，不附带 json 文件名。
- 运行历史里的「任务名称」来自 Studio 任务名。提交时工作流名称是 `{任务名称}-{运行编号}`，随后规范成 Kubernetes 名称；中文会被去掉，所以这一列可能只剩运行编号。`create_job` 返回值仍使用原始 `name`。
