"""子账号资源分配 client（SDK，设计 §8.5）。

**与 `SubAccountClient` 分成两个类的原因是 `base_url` 归属不同**：

| client | `KEEP_PORTAL_BASE` | 实际地址 |
|---|---|---|
| `SubAccountClient` | `True` | Portal |
| `SubAccountAssignmentClient` | `False` | 集群直连 |

**不按方法临时改 `base_url`**：`_sync_api_base_url` 改的是实例级状态，
逐方法切换会让 token 缓存与并发互相踩踏——一个线程刚切到集群地址，
另一个线程的请求就发到了错误的集群。

## 路径必须用集群的形状（2026-12-11 修）

**旧实现用的是 Portal 的 `/account/sub_accounts/{id}/assignments`**，但
`KEEP_PORTAL_BASE = False` 意味着请求根本不到 Portal——打到的是集群，
而集群只挂 `/resource` 前缀（`k8s_middleware/app/main.py:323`），
三条调用**全部 404**。

原提交（`786564d`）的说明里已留了这条遗留：「`/assignments` 三条路由是
Task 27 的交付物，当前调用返回 404」。Task 27 实际交付的是
`/resource/{sub_user_id}/assignments` 一族，路径形状与当初预期不同。

现在的映射：

| 方法 | 集群端点 |
|---|---|
| `list_assignments` | `GET /resource/{sub_id}/assignments` |
| `assign` | `POST /resource/{sub_id}/assignments/bulk` |
| `revoke` | `DELETE /resource/{sub_id}/assignments/bulk` |

**`assign` / `revoke` 走 `/bulk` 而不是单条端点**：两个方法本来就收
`resource_ids` 列表，对应的是批量契约；集群的单条端点
（`POST /resource/{id}/assignments`）只收一个实例。

**`cluster_code` 形参保留但不再参与路由**：目标集群在构造
`PyroMindAPIClient` 时就已由 `cluster=` 决定，换票后 `base_url` 指向
该集群直连地址（见 `base.py` 的 `_sync_api_base_url`）。保留形参是为了
不破坏已发布的调用签名；它只用于错误信息与日志。
"""

from typing import Any, Dict, List

from .base import PyroMindClient


class SubAccountAssignmentClient(PyroMindClient):
    """管理某个子账号的资源分配关系。

    **集群直连**：`base_url` 在换票后指向该集群，路径用集群的 `/resource` 形状。
    """

    USE_TICKET_AUTH = True
    #: 分配关系属于某个集群的实例，必须切到集群直连地址。
    KEEP_PORTAL_BASE = False

    def list_assignments(self, sub_id: int) -> Dict[str, Any]:
        """列出该子账号的全部已分配资源。

        集群返回 `{"items": [...]}`；部分 `desired_state` 的行可能不出现在
        默认响应里（取决于集群侧 `list_assignments` 的过滤口径）。
        """
        response = self.get(f"/resource/{sub_id}/assignments")
        return self._extract_data(response)

    def assign(self, sub_id: int, cluster_code: str,
               resource_ids: List[int]) -> Dict[str, Any]:
        """批量分配。**用一条 bulk 请求而不是逐条**，部分失败逐条返回。

        Args:
            sub_id: 子账号 id，拼进路径 `/resource/{sub_id}/assignments/bulk`。
            cluster_code: **不参与路由**（目标集群已由构造时的 `cluster=`
                决定）。保留是为了不破坏签名，仅用于日志。
            resource_ids: 要分配的实例 id 列表，集群侧上限 50。

        Returns:
            集群的 `{"results": [...]}`，每条含 `ok` / `resource_id` /
            `error_code`，**部分失败不回滚整批**。
        """
        response = self.post(
            f"/resource/{sub_id}/assignments/bulk",
            json_data={"resource_ids": list(resource_ids)},
        )
        return self._extract_data(response)

    def revoke(self, sub_id: int, cluster_code: str,
               resource_ids: List[int]) -> Dict[str, Any]:
        """批量撤销。**用 DELETE 带 body**：批量入参要放 body。

        **撤销是回收类动作**：`disabled` 的子账号也允许被撤销（设计 §6.4.1.3），
        因此本方法不判功能开关。

        Args:
            sub_id: 子账号 id。
            cluster_code: **不参与路由**，同 `assign`。
            resource_ids: 要撤销的实例 id 列表。
        """
        response = self.delete(
            f"/resource/{sub_id}/assignments/bulk",
            json_data={"resource_ids": list(resource_ids)},
        )
        return self._extract_data(response)
