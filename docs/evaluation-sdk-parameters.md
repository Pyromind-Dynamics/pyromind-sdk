# 自定义渲染模板（custom_html）SDK 参数枚举

适用范围：`display_type` 固定为 `"custom_html"`，即控制台的“自定义渲染模板”；只覆盖**启动推理服务**和**调用已有推理服务**两种执行方式。

## 1. 默认值与固定值

| 参数 | 固定值 | 说明 |
|---|---|---|
| `display_type` | `"custom_html"` | 控制台选择自定义渲染模板 |
| `workflow_name` | `"builtin/custom_html"` | 非自定义工作流时固定；自定义工作流入口不在此文范围 |
| `script_source` | `"custom"` | 自定义渲染模板在本地/外部推理下不允许内置脚本 |
| `script_id` | `null` | 必须显式传 `null`，避免服务端默认 `openai_chat` |
| `html_template` | HTML 全文 | 必填，≤2 MB |
| `html_template_name` | 纯文件名 | 必填，`.html` / `.htm` |
| `sample_data` | `str?` | 可空；自定义脚本自行处理 |
| `write_mode` | `"overwrite"` | 控制台固定；SDK 可用 `append` |
| `output_path_mode` | `"auto"` / `"specified"` / `"custom"` | 控制台默认 `auto`，可切换；本文示例用 `auto` |

`display_type` 的别名 `custom-html`、`custom_template`、`custom-template` 会被服务端归一为 `custom_html`；建议直接传 `custom_html`。



## 2. 两种执行方式

### 2.1 启动推理服务（local）

```text
name               = "评测任务名"
display_type       = "custom_html"
workflow_name      = "builtin/custom_html"
script_source      = "custom"
script_id          = null
script_name        = "score.py"        # 或 .sh
script_content     = 脚本全文
sample_data        = 可空
html_template      = HTML 全文
html_template_name = "report.html"
write_mode         = "overwrite"       # 可省略，默认 overwrite
extra_params       = {
    "inference_mode": "local",
    "model_path": "/workspace/models/...",
    "inference_engine": "vllm",
    ...
}
```

`extra_params` 是**嵌套对象**，不是和 `display_type`、`script_source` 平铺的字段。`inference_mode`、`model_path`、`output_path_mode` 等都必须放在这个对象里。

> 本节只列 `custom_html` 的必填/常用字段；完整请求字段见第 3 节。`project_id`、`output_path`、`atif_output_path`、`input_bindings` 按需传；`render_script_name` / `render_script` 对 `custom_html` 不适用，服务端会清空。

`extra_params`：

| 键 | 值 / 范围 | 必填 |
|---|---|---|
| `inference_mode` | `"local"` | 是 |
| `model_path` | 用户存储相对路径或 `/workspace/...`；不能含 `..` | 是 |
| `inference_engine` | `"vllm"` / `"sglang"`，默认 `vllm` | 否 |
| `inference_image` | 镜像名；控制台必选，后端准备运行时不读取 | 控制台是，SDK 否 |
| `gpu_count` | 1–8，默认 1 | 否 |
| `gpu_product` | 默认 `NVIDIA-H100-NVL` | 否 |
| `port` | 1–8000，默认 3000 | 否 |
| `max_model_len` | 1–1048576，默认 8192 | 否 |
| `startup_probe_max_duration` | 30–86400 秒，默认 1200 | 否 |
| `temperature` | 数字，默认 0 | 否 |
| `_script_bindings` | `endpoint` / `model` / `api_key` 三个键名映射 | 否 |
| `output_path_mode` | `auto` / `specified` / `custom` | 否 |

本地模式不要传 `openai_endpoint` 和 `model`；服务端会清掉端点，控制台提交前会删掉 `model`。

选择本地 GPU 时可用 `client.get_gpu_info(available_only=True)`；返回的 `status="exhausted"` 表示售罄，`disable=true` 表示当前区域未启用。只有 `sufficient` / `moderate` / `critical` 且未禁用才算可用；状态缺失或为 `unknown` 时不会出现在 `available_only=True` 结果中。写入 `extra_params.gpu_product` 时应取 `display_name`（如 `NVIDIA-H100-NVL`），不要取短值 `name`（如 `H100`）。

### 2.2 调用已有推理服务（external）

```text
name               = "评测任务名"
display_type       = "custom_html"
workflow_name      = "builtin/custom_html"
script_source      = "custom"
script_id          = null
script_name        = "score.py"        # 或 .sh
script_content     = 脚本全文
sample_data        = 可空
html_template      = HTML 全文
html_template_name = "report.html"
write_mode         = "overwrite"       # 可省略，默认 overwrite
extra_params       = {
    "inference_mode": "external",
    "openai_endpoint": "https://...",
    "model": "...",
    ...
}
```

`extra_params` 同样是嵌套对象。外部模式必须传 `inference_mode="external"` 和 `openai_endpoint`；`model`、`api_key`、`output_path_mode` 等也在这里。

`extra_params`：

| 键 | 值 / 范围 | 必填 |
|---|---|---|
| `inference_mode` | `"external"` | 是 |
| `openai_endpoint` | `http://` 或 `https://` 地址 | 是 |
| `model` | 模型名；控制台必填，自定义脚本 SDK 可不传但通常需要 | 控制台是 |
| `temperature` | 数字，默认 0 | 否 |
| `api_key` | 端点密钥；保存后 `get_job` 返回空串 | 否 |
| `_script_bindings` | `endpoint` / `model` / `api_key` 三个键名映射 | 否 |
| `output_path_mode` | `auto` / `specified` / `custom` | 否 |

自定义脚本在 `script_source="custom"` 时不会被当作内置对话脚本，因此 `model` 不是服务端硬性必填；但控制台外部模式会要求填写，脚本通常也需要模型名。

## 3. `create_job` 参数表

| 参数 | 类型 / 枚举 | 默认 | 条件 |
|---|---|---|---|
| `name` | `str`，1–128 | — | 必填 |
| `project_id` | `str?`，≤128 | `null` | 可选 |
| `display_type` | 固定 `"custom_html"` | `multi_turn` | 本文固定值 |
| `sample_data` | `str?` | `null` | 自定义脚本可空；`{`/`[` 开头按 JSON/JSONL，否则按存储路径 |
| `script_source` | 固定 `"custom"` | `builtin` | 自定义渲染模板本地/外部必须 |
| `script_id` | 固定 `null` | `openai_chat` | 显式传 `null` |
| `script_name` | `str?` | — | 自定义脚本必填，`.py` / `.sh` |
| `script_content` | `str?` | — | 自定义脚本必填，全文 ≤1 MB |
| `workflow_name` | 固定 `"builtin/custom_html"` | `builtin/{display_type}` | 非自定义工作流固定值 |
| `extra_params` | `dict` | `{}` | 见第 2 节；必须是对象 |
| `input_bindings` | `dict[str,str]` | `{}` | 可选；控制台不提供，SDK 可用；键值不能为空 |
| `output_path` | `str?` | — | 实际路径由 `output_path_mode` 计算；`auto` 时忽略 |
| `atif_output_path` | `str?` | — | 同上；`auto` 时忽略 |
| `write_mode` | `"overwrite"` / `"append"` | `overwrite` | 控制台固定 `overwrite` |
| `html_template_name` | `str?` | — | 必填；纯文件名，`.html` / `.htm` |
| `html_template` | `str?` | — | 必填；全文 ≤2 MB；开头 8192 字符内要有 `<!doctype html>` 或 `<html` |

## 4. `_script_bindings`

自定义脚本 + local/external 时可以传：

```json
{
  "_script_bindings": {
    "endpoint": "my_endpoint",
    "model": "my_model",
    "api_key": "my_key"
  }
}
```

含义：

- `endpoint`：把本次 `openai_endpoint` 抄到脚本看到的 `my_endpoint` 键；
- `model`：把 `extra_params.model` 抄到 `my_model`；
- `api_key`：把运行目录里的 `runner_api_key` 抄到 `my_key`。

脚本看到的 `extra_params` 不含原 `api_key`、`output_path_mode`、`output_node_id`、`_script_bindings`。控制台当前会丢弃 `custom_html` 表单里的自由 `custom_params`；SDK 可通过 `extra_params` 直接传。

## 5. 输出路径与写入方式

| `output_path_mode` | 实际路径 |
|---|---|
| `auto` | `/workspace/evaluations/output/runs/{runId}/trajectory.atif.json` |
| `specified`，含 `{runId}`/`{run_id}`/`$run_id` | 替换后作为目录，不再追加 `/runs/{runId}` |
| `specified`，不含运行占位符 | `{output_path}/runs/{runId}/{轨迹文件名}` |
| `custom` | `atif_output_path` 原样使用；无扩展名按目录并补 `trajectory.atif.json` |
| 不传 | `{output_path 或 evaluations/{jobId}}/runs/{runId}/{轨迹文件名}` |

`{jobId}`/`{job_id}`/`$job_id` 只替换，不影响是否追加运行目录。

`write_mode`：

- `overwrite`：脚本启动前删除本次目标文件；
- `append`：目标不存在时先复制上一次成功运行的 ATIF 和 `assets/`；
- 控制台固定 `overwrite`，`append` 仅 SDK/API 使用。

## 6. 校验与错误

- 请求字段格式错误（`custom_html` 缺 HTML 字段、HTML 超 2MB、脚本超 1MB 等）：HTTP 422，`error_code=None`。
- 服务端跨字段校验：HTTP 400，`error_code="INVALID_PARAMETER"`。
- 资源/大小/冲突：HTTP 400，`error_code` 为 `"404"` / `"409"` / `"413"` / `"422"`。

关键条件：

```text
custom_html          → html_template + html_template_name 必填
script_source=custom → script_name + script_content 必填
script_id            → 固定 null
local                → model_path 必填；gpu/engine/port 范围校验
external             → openai_endpoint 必填（HTTP(S)）
sample_data          → 可空；脚本自行处理
```

## 7. SDK 与控制台的差异

- SDK 直接调用 API 时，`custom_html` 也可以配内置脚本；但控制台的自定义渲染模板在本地/外部推理下会强制自定义脚本，本文按控制台固定值写。
- SDK 可以用 `write_mode="append"`、`input_bindings`；控制台不提供。
- SDK 可以不传 `inference_image`；控制台本地模式必选，但后端不读取。
- SDK 可以在 `extra_params` 中传自定义 key-value；控制台 `custom_html` 表单会丢弃自由 `custom_params`。
- SDK 可以传 `output_path_mode=specified/custom`；控制台默认 `auto`。

## 8. 当前控制台会多传、但后端忽略的字段

在 `custom_html` + 本地推理（如 SGLang）下，控制台仍可能提交下面这些字段，它们不影响最终运行结果：

| 字段 | 为什么多余 |
|---|---|
| `inference_image` | 控制台本地模式必选，但服务端准备运行时不读取，也不会换镜像 |
| `output_path` / `atif_output_path` | `output_path_mode=auto` 时后端重新计算，提交值被忽略 |
| `write_mode: "overwrite"` | 默认值，显式提交但无额外效果 |
| `workflow_name: "builtin/custom_html"` | 留空也会按 `display_type` 归一成同一值 |
| `temperature: 0` | 后端不读取；自定义脚本不需要时可不传 |
| `gpu_count` / `gpu_product` / `port` / `max_model_len` / `startup_probe_max_duration` | 等于默认值时可不传；显式提交只是把默认值写出来 |
| `project_id: null` | 可选字段，null 等价于不传 |
| `_script_bindings` | 仅当脚本需要改 endpoint/model/api_key 键名时才需要；不需要时可不传 |

注意：`script_id: null` **不是**多余参数，它用于避免服务端把自定义脚本默认当成 `openai_chat`；`output_path_mode: "auto"` 也不是多余参数，它决定后端使用自动运行目录。

## 9. 结论

本文参数与当前控制台交互一致，只有以下两点需要在 SDK 中区分：

- 控制台固定提交 `script_source=custom`、`script_id=null`、`html_template*`；SDK 直接调 API 时后端还允许 `custom_html` 配内置脚本，但这不是本页面的默认行为。
- 控制台可能携带一批默认/隐藏字段；SDK 应按上表只传当前场景需要的字段。
