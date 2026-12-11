# 查询可用显卡（`get_gpu_info`）

本文说明如何通过 SDK 查询当前集群的显卡产品、余量状态以及当前是否可分配。

适用场景：

- 提交评测任务前，先确认当前集群有没有可用显卡；
- 读取 `display_name`，写入评测参数 `extra_params.gpu_product`；
- 在控制台或脚本中展示显卡状态。

## 1. 方法签名

同步客户端：

```python
client.get_gpu_info(available_only: bool = False) -> List[GpuInfo]
```

异步客户端：

```python
await client.get_gpu_info(available_only: bool = False)
```

底层请求：

```http
GET /api/v1/gpu/info
```

## 2. 入参

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `available_only` | `bool` | `False` | `True` 时只返回当前可用的显卡；`False` 时返回全部产品，由调用方查看 `available` 字段 |

集群不是方法参数，而是客户端配置：

```python
from pyromind_sdk import PyroMindAPIClient

client = PyroMindAPIClient(
    api_key="your-api-key",
    cluster="us-west-1",
)
```

也可以使用环境变量：

```bash
export PYROMIND_API_KEY="your-api-key"
export PYROMIND_CLUSTER="us-west-1"
```

方法本身不接收集群名；`X-Cluster` 由客户端统一发送。

## 3. 出参

返回 `List[GpuInfo]`，每项字段如下：

| 字段 | 类型 | 说明 |
|---|---|---|
| `name` | `str` | 短名称，如 `H100`、`L40S` |
| `display_name` | `str?` | 展示名，如 `NVIDIA-H100-NVL` |
| `memory` | `str?` | 显存，如 `94GB` |
| `disable` | `bool` | 当前区域是否未启用 |
| `status` | `str?` | 当前余量状态 |
| `available` | `bool` | 当前是否可分配 |

`status` 取值：

| 值 | 含义 | `available` |
|---|---|---|
| `sufficient` | 余量充足 | `True` |
| `moderate` | 余量一般 | `True` |
| `critical` | 余量紧张 | `True` |
| `exhausted` | 售罄 | `False` |
| `unknown` | 状态未知 | `False` |
| `None` | 指标服务没有返回状态 | `False` |

判定规则：

```python
available = (
    not gpu.disable
    and gpu.status in {"sufficient", "moderate", "critical"}
)
```

也就是说：

- 区域未启用 → 不可用；
- 售罄 → 不可用；
- 状态未知或缺失 → 不可用；
- 只有确认有余量 → 可用。

`available_only=True` 会过滤掉不可用项；没有可用显卡时返回 `[]`，不会抛异常。

## 4. 同步使用示例

```python
from pyromind_sdk import PyroMindAPIClient

with PyroMindAPIClient(
    api_key="your-api-key",
    cluster="us-west-1",
) as client:
    available = client.get_gpu_info(available_only=True)

    if not available:
        raise RuntimeError("当前集群没有可用显卡")

    gpu = available[0]

    extra_params = {
        "inference_mode": "local",
        "model_path": "/workspace/models/Qwen2.5-VL-7B-Instruct",
        "gpu_product": gpu.display_name,  # 例如 NVIDIA-H100-NVL
        "gpu_count": 1,
    }
```

## 5. 异步使用示例

```python
import asyncio
from pyromind_sdk import PyroMindAsyncAPIClient

async def main():
    async with PyroMindAsyncAPIClient(
        api_key="your-api-key",
        cluster="us-west-1",
    ) as client:
        gpus = await client.get_gpu_info(available_only=True)

        if not gpus:
            print("当前集群没有可用显卡")
            return

        print(gpus[0].display_name)

asyncio.run(main())
```

## 6. 按显卡类型筛选

方法本身不接收 `gpu_type`，需要调用方过滤：

```python
available = client.get_gpu_info(available_only=True)

h100 = next(
    (gpu for gpu in available if gpu.name == "H100"),
    None,
)
```

也可以按展示名筛选：

```python
h100 = next(
    (gpu for gpu in available if gpu.display_name == "NVIDIA-H100-NVL"),
    None,
)
```

## 7. 排查不可用原因

需要查看全部产品时传 `available_only=False`：

```python
for gpu in client.get_gpu_info():
    print(
        gpu.name,
        gpu.display_name,
        gpu.status,
        gpu.disable,
        gpu.available,
    )
```

这样可以区分：

- `disable=True`：当前区域未启用；
- `status="exhausted"`：售罄；
- `status=None`：指标服务没有返回状态；
- `status="unknown"`：状态未知。

## 8. 写入评测参数

评测工作流的 `extra_params.gpu_product` 使用展示名：

```python
extra_params = {
    "inference_mode": "local",
    "model_path": "/workspace/models/Qwen2.5-VL-7B-Instruct",
    "gpu_product": gpu.display_name,
    "gpu_count": 1,
}
```

不要使用短值：

```python
"gpu_product": gpu.name  # 错误，H100 不是评测节点参数值
```

## 9. 异常与降级行为

### 没有可用显卡

返回空列表：

```python
available = client.get_gpu_info(available_only=True)
if not available:
    ...
```

### API Key 缺失

初始化客户端时抛出 `ValueError`。

### 认证失败或没有集群权限

同步客户端抛出 `PyroMindAPIError`，异步客户端抛出 `PyroMindAsyncAPIError`。

### 指标服务异常

后端仍会返回产品列表，但所有产品：

```python
status = None
available = False
```

因此 `available_only=True` 会返回空列表，而不是把状态未知误报为可用。

## 10. 注意：查询是快照，不是预留

`get_gpu_info(available_only=True)` 只表示查询时刻有可用容量。

从查询到提交评测任务之间：

- 其他用户可能占用 GPU；
- 指标可能有刷新延迟；
- 调度器状态可能变化。

因此提交评测任务时仍然要处理资源不足错误，不能仅依赖查询结果。

## 11. 对应实现

- 同步方法：`pyromind_sdk/client/client.py` 的 `get_gpu_info`
- 异步方法：`pyromind_sdk/client/async_client.py` 的 `get_gpu_info`
- 返回模型：`pyromind_sdk/client/models.py` 的 `GpuInfo`
- 后端接口：`GET /api/v1/gpu/info`
