# 自定义渲染模板（custom_html）SDK 参数枚举

> `script_content`、`html_template`、`sample_data` 在创建/更新时既可传全文，也可传已有存储路径；服务端会把内联内容转存到用户存储，数据库只保存路径。通过 `get_job` 读回时，这些字段是**存储路径**（历史任务可能是内联内容）；需要原文时用 `StorageClient.download_file` 按路径取回。

适用范围：`display_type` 固定为 `"custom_html"`，即控制台的“自定义渲染模板”；只覆盖**启动推理服务**和**调用已有推理服务**两种执行方式。

## 1. 默认值与固定值

| 参数 | 固定值 | 说明 |
|---|---|---|
| `display_type` | `"custom_html"` | 控制台选择自定义渲染模板 |
| `workflow_name` | `"builtin/custom_html"` | 非自定义工作流时固定；自定义工作流入口不在此文范围 |
| `script_source` | `"custom"` | 自定义渲染模板在本地/外部推理下不允许内置脚本 |
| `script_id` | `null` | 自定义脚本传 `null`。内置脚本不传时按 `local_chat` 保存 |
| `html_template` | HTML 全文 | 必填，≤2 MB |
| `html_template_name` | 纯文件名 | 可选。有值时为 `.html` / `.htm`；传空则保存为空 |
| `sample_data` | `str?` | 可空；自定义脚本自行处理 |
| `output_path_mode` | `"auto"` / `"specified"` / `"custom"` | 请求顶层可选。不传时读取 `extra_params.output_path_mode`；两者都传时以顶层为准，并写回 `extra_params`。控制台仍放在 `extra_params`，默认 `auto` |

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
output_path_mode   = "auto"            # 可省略；省略时读取 extra_params.output_path_mode
extra_params       = {
    "inference_mode": "local",
    "model_path": "/workspace/models/...",
    "inference_engine": "vllm",
    ...
}
```

`extra_params` 是**嵌套对象**，不是和 `display_type`、`script_source` 平铺的字段。`inference_mode`、`model_path` 必须放在这个对象里。`output_path_mode` 可以放在请求顶层，也可以继续放在 `extra_params`；顶层有值时覆盖同名键。

> 本节只列 `custom_html` 的必填/常用字段；完整请求字段见第 3 节。`out_id`、`atif_output_path`、`input_bindings` 按需传。结果目录不由请求传入。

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
| `output_path_mode` | `auto` / `specified` / `custom` | 否。与请求顶层二选一；顶层优先 |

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
output_path_mode   = "auto"            # 可省略；省略时读取 extra_params.output_path_mode
extra_params       = {
    "inference_mode": "external",
    "openai_endpoint": "https://...",
    "model": "...",
    ...
}
```

`extra_params` 同样是嵌套对象。外部模式必须传 `inference_mode="external"` 和 `openai_endpoint`；`model`、`api_key` 也在这里。`output_path_mode` 可放在请求顶层或 `extra_params`。

`extra_params`：

| 键 | 值 / 范围 | 必填 |
|---|---|---|
| `inference_mode` | `"external"` | 是 |
| `openai_endpoint` | `http://` 或 `https://` 地址 | 是 |
| `model` | 模型名；控制台必填，自定义脚本 SDK 可不传但通常需要 | 控制台是 |
| `temperature` | 数字，默认 0 | 否 |
| `api_key` | 端点密钥；保存后 `get_job` 返回空串 | 否 |
| `_script_bindings` | `endpoint` / `model` / `api_key` 三个键名映射 | 否 |
| `output_path_mode` | `auto` / `specified` / `custom` | 否。与请求顶层二选一；顶层优先 |

自定义脚本在 `script_source="custom"` 时不会被当作内置对话脚本，因此 `model` 不是服务端硬性必填；但控制台外部模式会要求填写，脚本通常也需要模型名。

## 3. `create_job` 参数表

| 参数 | 类型 / 枚举 | 默认 | 条件 |
|---|---|---|---|
| `name` | `str`，1–128 | — | 必填 |
| `out_id` | `str?`，≤128 | `null` | 可选。仍传 `project_id` 时会被忽略 |
| `display_type` | 固定 `"custom_html"` | `multi_turn` | 本文固定值 |
| `sample_data` | `str?` | `null` | 自定义脚本可空；`{`/`[` 开头按 JSON/JSONL，否则按存储路径 |
| `script_source` | 固定 `"custom"` | `builtin` | 自定义渲染模板本地/外部必须 |
| `script_id` | 固定 `null` | `local_chat` | 自定义脚本传 `null` |
| `script_name` | `str?` | — | 可选。有值时为纯 `.py` / `.sh`；传空则保存为空，编辑回显为空 |
| `script_content` | `str?` | — | 自定义脚本必填，全文 ≤1 MB |
| `workflow_name` | 固定 `"builtin/custom_html"` | `builtin/{display_type}` | 非自定义工作流固定值 |
| `extra_params` | `dict` | `{}` | 见第 2 节；必须是对象 |
| `input_bindings` | `dict[str,str]` | `{}` | 可选；控制台不提供，SDK 可用；键值不能为空 |
| `atif_output_path` | `str?` | — | `custom` 时是轨迹文件；`auto` 时忽略。`specified` 无 `.json`/`.jsonl` 后缀时是目录，否则只取文件名 |
| `write_mode` | `"overwrite"` / `"append"` | `overwrite` | 已从创建/更新请求中移除。仍提交时会被忽略；运行固定覆盖本次目标文件 |
| `output_path_mode` | `"auto"` / `"specified"` / `"custom"` | 不传 | 可选。不传时用 `extra_params.output_path_mode`；都传时以本字段为准，保存时写回 `extra_params` |
| `html_template_name` | `str?` | — | 可选。有值时为纯 `.html` / `.htm`；传空则保存为空，编辑回显为空 |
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

## 5. 输出路径

| `output_path_mode` | 实际路径 |
|---|---|
| `auto` | `/workspace/evaluations/output/runs/{runId}/trajectory.atif.json` |
| `specified` | 未提供目录时为 `/workspace/evaluations/{jobId}/runs/{runId}/{轨迹文件名}`。带 `.json`/`.jsonl` 的 `atif_output_path` 只提供文件名，没有则用 `trajectory.atif.json`。无这些后缀时，该路径替换默认目录，并写入 `trajectory.atif.json`。不读取 `output_path` |
| `custom` | `atif_output_path` 原样使用；无扩展名按目录并补 `trajectory.atif.json`。运行目录是该文件的父目录 |
| 不传 | `evaluations/{jobId}/runs/{runId}/{轨迹文件名}` |

每次运行固定覆盖：目标文件已存在时，脚本启动前会先删除。请求里的 `write_mode` 不再接收。

## 6. 校验与错误

- 请求字段格式错误（`custom_html` 缺 HTML 字段、HTML 超 2MB、脚本超 1MB 等）：HTTP 422，`error_code=None`。
- 服务端跨字段校验：HTTP 400，`error_code="INVALID_PARAMETER"`。
- 资源/大小/冲突：HTTP 400，`error_code` 为 `"404"` / `"409"` / `"413"` / `"422"`。

关键条件：

```text
custom_html          → html_template 必填；html_template_name 可选
script_source=custom → script_content 必填；script_name 可选
script_id            → 固定 null
local                → model_path 必填；gpu/engine/port 范围校验
external             → openai_endpoint 必填（HTTP(S)）
sample_data          → 可空；脚本自行处理
```

## 7. SDK 与控制台的差异

- SDK 直接调用 API 时，`custom_html` 也可以配内置脚本；但控制台的自定义渲染模板在本地/外部推理下会强制自定义脚本，本文按控制台固定值写。
- SDK 可以用 `input_bindings`；控制台不提供。
- SDK 可以不传 `inference_image`；控制台本地模式必选，但后端不读取。
- SDK 可以在 `extra_params` 中传自定义 key-value；控制台 `custom_html` 表单会丢弃自由 `custom_params`。
- SDK 可以把 `output_path_mode` 放在请求顶层，或继续放在 `extra_params`。控制台默认 `auto`，并且仍写在 `extra_params` 里。

## 8. 当前控制台会多传、但后端忽略的字段

在 `custom_html` + 本地推理（如 SGLang）下，控制台仍可能提交下面这些字段，它们不影响最终运行结果：

| 字段 | 为什么多余 |
|---|---|
| `inference_image` | 控制台本地模式必选，但服务端准备运行时不读取，也不会换镜像 |
| `output_path` | 已从创建/更新请求中移除。仍提交时会被忽略；运行目录由 `output_path_mode` 决定 |
| `atif_output_path` | `output_path_mode=auto` 时忽略。`specified` 未选存储目录时可不传；选了目录时这里是目录而不是 json 文件 |
| `write_mode` | 已从创建/更新请求中移除。仍提交时会被忽略；运行固定覆盖本次目标文件 |
| `workflow_name: "builtin/custom_html"` | 留空也会按 `display_type` 归一成同一值 |
| `temperature: 0` | 后端不读取；自定义脚本不需要时可不传 |
| `gpu_count` / `gpu_product` / `port` / `max_model_len` / `startup_probe_max_duration` | 等于默认值时可不传；显式提交只是把默认值写出来 |
| `out_id: null` | 可选字段，null 等价于不传 |
| `_script_bindings` | 仅当脚本需要改 endpoint/model/api_key 键名时才需要；不需要时可不传 |

注意：`script_id: null` **不是**多余参数。自定义脚本传 `null`，避免被当成内置的 `local_chat`。`output_path_mode: "auto"` 也不是多余参数，它决定后端使用自动运行目录；可以放在请求顶层，也可以放在 `extra_params`。不传和传 `"auto"` 不是同一条路径。

## 9. 结论

本文参数与当前控制台交互一致，只有以下两点需要在 SDK 中区分：

- 控制台固定提交 `script_source=custom`、`script_id=null`、`html_template*`；SDK 直接调 API 时后端还允许 `custom_html` 配内置脚本，但这不是本页面的默认行为。
- 控制台可能携带一批默认/隐藏字段；SDK 应按上表只传当前场景需要的字段。
