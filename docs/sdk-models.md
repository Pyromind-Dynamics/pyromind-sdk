# 查询当前集群可用模型（`get_models`）

本文说明如何通过 PyroMind SDK 查询当前集群的模型目录。

适用场景：

- 提交 SFT / DPO / GRPO 等训练工作流前，确认当前集群有哪些模板模型可克隆；
- 在脚本或控制台里展示与 Studio **Clone Model** 节点一致的下拉选项；
- 校验用户传入的 `model` 是否属于当前集群的模板模型。

> 重要：`get_models()` 返回的是当前集群的**模板模型目录**，也就是 Studio `Clone Model` 节点的候选值；它不是用户 `/workspace/models` 下的文件列表，也不是推理服务中正在运行的模型列表。

## 1. 方法签名

同步客户端：

```python
client.get_models() -> List[str]
```

异步客户端：

```python
await client.get_models()
```

底层请求：

```http
GET /api/v1/nodes?names=CloneAndCacheModel
```

SDK 从该接口返回的 `CloneAndCacheModel` 节点定义中读取 `input.required.model.enum`，转换为 `List[str]`。

## 2. 集群选择

集群不是方法参数，而是客户端配置。SDK 会先到门户换票，然后直连所选集群的 middleware：

```python
from pyromind_sdk import PyroMindAPIClient

client = PyroMindAPIClient(
    api_key="your-api-key",
    cluster="cn-east-1",
)
```

也可以使用环境变量：

```bash
export PYROMIND_API_KEY="your-api-key"
export PYROMIND_CLUSTER="cn-east-1"
```

预发集群使用 `code#env` 形式：

```python
PyroMindAPIClient(api_key="...", cluster="us-west-2#pre")
```

`get_models()` 本身不接收集群名；集群由客户端的 `cluster` / `X-Cluster` 决定。

## 3. 返回值

返回 `List[str]`，每项是 `Clone Model` 节点接受的模型标识，例如：

```python
[
    "Qwen/Qwen3-0.6B",
    "Qwen/Qwen3-VL-4B-Instruct",
]
```

约定：

- 顺序与后端返回顺序一致（后端已排序）；
- SDK 会去重、去掉空字符串；
- 没有模型或接口结构异常时返回 `[]`，不抛异常；
- 模型标识通常是 `厂商/模型` 两层，例如 `Qwen/Qwen3-0.6B`。

## 4. 同步使用示例

```python
from pyromind_sdk import PyroMindAPIClient

with PyroMindAPIClient(
    api_key="your-api-key",
    cluster="cn-east-1",
) as client:
    models = client.get_models()

    if not models:
        raise RuntimeError("当前集群没有可用的模板模型")

    print("可用模型：")
    for model in models:
        print(f"  - {model}")
```

结合工作流配置时，可以直接把返回值写入 `CloneAndCacheModel` 节点的 `data.config.model`：

```python
from pyromind_sdk import PyroMindAPIClient

with PyroMindAPIClient(api_key="your-api-key", cluster="cn-east-1") as client:
    models = client.get_models()
    selected = models[0]

    # 写入 Clone Model 节点的 data.config；
    # 完整工作流还需要 nodes/edges/position 等字段，见
    # pyromind_sdk/examples/openapi/workflows/clone-xyflow.json
    node_config = {
        "model": selected,
        "target_path": "/workspace/models/",
    }
```

## 5. 异步使用示例

```python
import asyncio

from pyromind_sdk import PyroMindAsyncAPIClient


async def main():
    async with PyroMindAsyncAPIClient(
        api_key="your-api-key",
        cluster="cn-east-1",
    ) as client:
        models = await client.get_models()
        print(models)


asyncio.run(main())
```

## 6. 模型列表来自哪里

模型列表不是数据库表，也不是 SDK 里的常量。它由当前集群 middleware 扫描 JuiceFS 模板目录得到；首次扫描后会在进程内缓存。

### 6.1 代码链路

```text
SDK get_models()
  -> GET /api/v1/nodes?names=CloneAndCacheModel
  -> UserNodeService.get_all_nodes_with_status()
  -> CloneAndCacheModel.get_node_info()
  -> 替换 {{template_model_path}}
  -> get_file_path("/mnt/juicefs/template", "models_", 1, 2)
  -> 返回 List[str]
```

关键源码：

| 位置 | 作用 |
|---|---|
| `pyromind_sdk/client/client.py` | 同步 `get_models()` |
| `pyromind_sdk/client/async_client.py` | 异步 `get_models()` |
| `pyromind_sdk/client/_model_catalog.py` | 从节点定义中解析模型枚举 |
| `app/api/v1/studio.py` | `/api/v1/nodes` 路由 |
| `app/core/node/UserNodeService.py` | `get_all_nodes_with_status()` |
| `app/models/nodes/builtin_nodes/model_nodes.py` | `CloneAndCacheModel` 的 `model` 枚举声明 |
| `app/common/file_util.py` | `get_file_path()` 目录扫描 |

### 6.2 目录结构

模型应按 `models_*/厂商/模型/` 组织；扫描返回的是 `models_*` 下第二层的路径：

```text
/mnt/juicefs/template/
├── models_v1/
│   └── Qwen/
│       ├── Qwen3-0.6B/
│       └── Qwen3-VL-4B-Instruct/
└── models_v2/
    └── ...
```

扫描规则：

- 遍历 `/mnt/juicefs/template` 下所有以 `models_` 开头的目录；
- `min_depth=1, max_depth=2`，实际返回的是 `models_*/厂商/模型` 这一层；
- 去重后排序。

> 注意：匹配条件是 `startswith("models_")`，所以 `models_backup`、`models_tmp` 之类的目录也会被扫描。运维应避免在 `template/` 下放临时或备份目录。

因此：

- `models_v1/Qwen/Qwen3-0.6B/` 会被返回为 `Qwen/Qwen3-0.6B`；
- 直接放在 `models_v1/modelA/` 的一层目录不会被收集；
- 更深的 `models_v1/org/model/subdir/` 只会返回 `org/model`。

### 6.3 基础设施

当前集群的 middleware Pod 挂载自己的 JuiceFS：

```yaml
volumeMounts:
  - name: juicefs-storage
    mountPath: /mnt/juicefs
volumes:
  - name: juicefs-storage
    persistentVolumeClaim:
      claimName: middleware-juicefs-pvc
```

不同环境/集群使用不同 PVC，例如 `middleware-juicefs-pvc`、`middleware-juicefs-pvc-pre`、`middleware-juicefs-pvc-pre2`。因此“当前集群有哪些模型”取决于该集群的 JuiceFS 模板卷内容，而不是应用配置。

模型目录通常由运维通过 OSS 备份/恢复脚本灌入，例如 `miscs/oss-backup/restore_mode.sh` 会恢复 `template/models_v1/Qwen/`。

## 7. 与 `/instance/models` 的区别

后端还存在一个 `/instance/models` 接口，但它**不是**本方法的数据源：

| 对比项 | `get_models()`（本方法） | `/instance/models` |
|---|---|---|
| 底层接口 | `/api/v1/nodes?names=CloneAndCacheModel` | `/instance/models` |
| 路径 | `/api/v1` 下，SDK 可直接调用 | 根路径，不在 `/api/v1` 下 |
| 数据来源 | 当前集群 JuiceFS 模板目录扫描 | 代码中写死的集合 |
| 返回值示例 | `Qwen/Qwen3-0.6B` | `Qwen3-0.6B` |
| 是否随集群变化 | 是 | 否（当前实现固定） |

## 8. 错误与边界

### 8.1 返回空列表

以下情况 `get_models()` 返回 `[]`：

- 当前集群的 `/mnt/juicefs/template` 不存在或不可读；
- 没有任何 `models_*` 目录，或目录为空；
- 模型目录不是 `models_*/厂商/模型` 两层结构；
- 当前 middleware 版本没有 `CloneAndCacheModel` 节点；
- 接口返回结构异常。

### 8.2 抛出异常

换票阶段失败会抛 `TokenError`（可从 `pyromind_sdk.token` 导入）：

- API key 无效或过期；
- 账号没有当前集群权限（门户返回 403）；
- 门户不可用或返回 5xx。

换票成功后的接口请求失败会抛 `PyroMindAPIError`：

- `401`：集群 middleware 拒绝 token；
- `403`：集群侧拒绝访问；
- `404`：目标集群 middleware 版本过旧，没有 `/api/v1/nodes`；
- 网络错误、超时、5xx。

### 8.3 后端缓存

后端对扫描结果有进程内缓存（按用户 + 占位符 key）。新增模型目录后，可能需要：

- 重启 middleware 进程；
- 或由平台侧显式调用 `CachedFunctionRegistry.clear_cache()`（当前没有对外接口）。

仅仅在 JuiceFS 里放入新目录，不保证下一次 `get_models()` 立刻可见。

### 8.4 节点名依赖

当前实现依赖内置节点名 `CloneAndCacheModel`。如果未来节点重命名，`get_models()` 会返回 `[]`。需要更稳定的契约时，建议后端新增 `GET /api/v1/models`，SDK 改为调用该接口。

## 9. 排查清单

1. 确认客户端 `cluster` 是否正确。
2. 确认账号对目标集群有权限。
3. 直接调用底层接口，确认节点存在：

   ```bash
   curl -H "Authorization: Bearer <token>" \
        -H "X-Cluster: <cluster>" \
        "https://<cluster-api>/api/v1/nodes?names=CloneAndCacheModel"
   ```

4. 检查返回中是否存在：

   ```json
   {
     "name": "CloneAndCacheModel",
     "node_type": "system",
     "input": {
       "required": {
         "model": ["STRING", {"enum": ["Qwen/Qwen3-0.6B"]}]
       }
     }
   }
   ```

5. 如果 `enum` 为空，检查该集群 middleware Pod 的 `/mnt/juicefs/template/models_*`。
6. 如果刚新增模型，确认后端缓存是否已刷新。

## 10. 相关源码

- 同步方法：`pyromind_sdk/client/client.py` 的 `get_models`
- 异步方法：`pyromind_sdk/client/async_client.py` 的 `get_models`
- 解析逻辑：`pyromind_sdk/client/_model_catalog.py`
- 测试：`pyromind_sdk/tests/pytest/test_model_catalog.py`
