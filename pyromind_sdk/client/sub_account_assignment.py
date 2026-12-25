"""子账号资源分配 client（SDK）。

**与 `SubAccountClient` 一样走 Portal**（`KEEP_PORTAL_BASE = True`）：

| client | `KEEP_PORTAL_BASE` | 实际地址 |
|---|---|---|
| `SubAccountClient` | `True` | Portal `/api/v1/account/*` |
| `SubAccountAssignmentClient` | `True` | Portal `/api/v1/account/*` |

**不按方法临时改 `base_url`**：`_sync_api_base_url` 改的是实例级状态，
逐方法切换会让 token 缓存与并发互相踩踏——一个线程刚切到集群地址，
另一个线程的请求就发到了错误的集群。

## 为什么走 Portal 而不是直连集群（2026-12-16）

早期设计（§7.3）让本 client 直连集群 `/resource/*`，实测有两处走不通：

1. **鉴权模型不匹配**：SDK 带 `Authorization: Bearer`，而集群侧
   `/resource/{id}/assignments/bulk` **只认 `X-Sync-Token`**——那是
   Portal 与集群之间的服务间签名密钥，SDK 拿不到 → 401。

2. **URL 前缀不一致**：换票返回的 `api_base_url` 含 `/api/v1`，而集群侧
   `/resource` 挂在**根级**（`k8s_middleware/app/main.py:372`）→ 404。

改走 Portal 后两个问题同时消失：Portal 用 Bearer 鉴权、由它持有集群签名
密钥并完成转发。**代价是多一跳**，但分配是低频操作。

**业务逻辑不分叉**：Portal 的 SDK 面（`app/api/sub_accounts.py`）与 Web 面
（`app/webapp/sub_accounts.py`）调用同一组 `sub_account_service` 函数，
不会出现「浏览器能分配、SDK 不能分配」。

## `resource_ids` 传什么

**推荐传 `instance_code`**（`jp-546a87d74559`）：页面上呈现的就是它，
`t_instance.id` 用户拿不到。

集群侧同时接受 id 与 code 两种形态，**入库一律归一成 `t_instance.id`**，
所以「一次传 code、一次传 id」是同一个分配，不会产生两条记录。

## `cluster_code`

**决定 Portal 把请求转发到哪个集群**，是方法级路由依据。构造时的 `cluster=`
只影响 `X-Cluster` 头与换票鉴权（以及默认门户环境选择），**不决定本方法的目标
集群**；二者不一致时以 `cluster_code` 为准。

> 2026-12-11 至 2026-12-16 期间这个形参「不参与路由」（目标集群由构造时的
> `cluster=` 决定）。改走 Portal 后它恢复实际作用。
"""

from collections.abc import Mapping as MappingABC
from collections.abc import Sequence as SequenceABC
from typing import Any, Dict, List, Sequence, Union

from .base import PyroMindClient

_MAX_BULK_SIZE = 50


def _require_cluster_code(cluster_code: str) -> str:
    """方法级 `cluster_code` 非空校验；空值本地抛 ValueError。"""
    if not isinstance(cluster_code, str) or not cluster_code.strip():
        raise ValueError("cluster_code must not be blank")
    return cluster_code.strip()


def _normalize_resource_ids(
    resource_ids: Union[str, int, Sequence[Union[str, int]]],
) -> List[str]:
    """把单个 str/int 或 Sequence 统一成字符串列表，避免被逐字符/逐字节拆开。

    空列表或超过 50 条在本地抛 `ValueError`；dict、float、None、bool、bytes
    等非法类型在本地抛 `TypeError`，不把错误拖到服务端。
    """
    if isinstance(resource_ids, bool) or isinstance(
        resource_ids, (bytes, bytearray)
    ):
        raise TypeError(
            "resource_ids must be str, int, or a sequence of str/int"
        )
    if isinstance(resource_ids, (str, int)):
        items = [resource_ids]
    elif isinstance(resource_ids, MappingABC):
        raise TypeError(
            "resource_ids must be str, int, or a sequence of str/int"
        )
    elif isinstance(resource_ids, SequenceABC):
        items = list(resource_ids)
    else:
        raise TypeError(
            "resource_ids must be str, int, or a sequence of str/int"
        )
    if not items:
        raise ValueError("resource_ids must not be empty")
    if len(items) > _MAX_BULK_SIZE:
        raise ValueError(
            f"resource_ids must contain at most {_MAX_BULK_SIZE} items"
        )

    normalized: List[str] = []
    for rid in items:
        if isinstance(rid, bool) or not isinstance(rid, (str, int)):
            raise TypeError(
                "resource_ids must be str, int, or a sequence of str/int"
            )
        normalized.append(str(rid))
    return normalized


class SubAccountAssignmentClient(PyroMindClient):
    """管理某个子账号的资源分配关系。

    **走 Portal**：请求打到 `/api/v1/account/sub_accounts/{id}/assignments`，
    由 Portal 转发到 `cluster_code` 指定的集群。
    """

    USE_TICKET_AUTH = True
    #: 分配接口由 Portal 处理并转发，换票后仍用 Portal 地址。
    KEEP_PORTAL_BASE = True

    def list_assignments(self, sub_id: int) -> Dict[str, Any]:
        """列出该子账号在各集群的已分配资源（由 Portal 聚合）。

        返回 `{"assignments": [...], "total_clusters": n, "reported_clusters": m}`。

        **`reported_clusters < total_clusters` 表示有集群没上报**，
        结果不完整——不要把空列表当成「没有分配」。
        """
        response = self.get(f"/account/sub_accounts/{sub_id}/assignments")
        return self._extract_data(response)

    def assign(self, sub_id: int, cluster_code: str,
               resource_ids: Union[str, int, Sequence[Union[str, int]]]) -> Dict[str, Any]:
        """批量分配。**一次请求带多个标识**，部分失败逐条返回。

        Args:
            sub_id: 子账号 id。
            cluster_code: **要分配到的集群**（形如 `us-west-2`），唯一路由依据，
                由 Portal 用它决定转发目标；不能为空，空值本地抛 `ValueError`。
                构造参数 `cluster=` 只影响鉴权/`X-Cluster` 头，不决定目标集群。
            resource_ids: 要分配的资源标识列表（可传单个字符串或整数，或
                `str` / `int` 序列），最多 50 条；空列表或超限本地抛
                `ValueError`，非法类型本地抛 `TypeError`。

                **推荐传 `instance_code`**（`jp-546a87d74559`）——页面上
                呈现的就是它。也接受 `t_instance.id`（如 `3450` /
                `"3450"`），集群侧会归一成 id 入库。

        Returns:
            `{"results": [...]}`，每条含 `ok` / `resource_id` /
            `error_code`，**部分失败不回滚整批**。

            `results[].resource_id` 回显的是**你传进来的原值**（可能是
            code），不是归一后的 id——便于按入参对账。

        Raises:
            PyroMindAPIError: `RESOURCE_NOT_FOUND`（标识不存在或不属于该
                主账号）、`RESOURCE_TYPE_NOT_ASSIGNABLE`（非实例类标识）、
                `INSTANCE_TYPE_NOT_ASSIGNABLE`（类型不在白名单）、
                `RESOURCE_ID_AMBIGUOUS`（`instance_code` 命中多行，属脏数据）、
                `SUB_ACCOUNT_FEATURE_NOT_ENABLED`（功能未开通，409）。
        """
        cluster_code = _require_cluster_code(cluster_code)
        response = self.post(
            f"/account/sub_accounts/{sub_id}/assignments",
            json_data={
                "cluster_code": cluster_code,
                "resource_ids": _normalize_resource_ids(resource_ids),
            },
        )
        return self._extract_data(response)

    def revoke(self, sub_id: int, cluster_code: str,
               resource_ids: Union[str, int, Sequence[Union[str, int]]]) -> Dict[str, Any]:
        """批量撤销。**用 POST 不用 DELETE**：批量入参要放 body。

        **撤销是回收类动作**：`disabled` 的子账号也允许被撤销（设计 §6.4.1.3），
        因此本方法不判功能开关。

        Args:
            sub_id: 子账号 id。
            cluster_code: 要撤销的集群，唯一路由依据，同 `assign`；
                不能为空，空值本地抛 `ValueError`。构造参数 `cluster=` 只影响
                鉴权/`X-Cluster` 头，不决定目标集群。
            resource_ids: 要撤销的资源标识列表（可传单个字符串或整数，或
                `str` / `int` 序列），最多 50 条；空列表或超限本地抛
                `ValueError`，非法类型本地抛 `TypeError`。**与 `assign` 同一口径**：
                推荐传 `instance_code`，集群侧会先归一成 id 再查分配行。
        """
        cluster_code = _require_cluster_code(cluster_code)
        response = self.post(
            f"/account/sub_accounts/{sub_id}/assignments/revoke",
            json_data={
                "cluster_code": cluster_code,
                "resource_ids": _normalize_resource_ids(resource_ids),
            },
        )
        return self._extract_data(response)
