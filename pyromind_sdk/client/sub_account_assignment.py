"""子账号资源分配 client（SDK，设计 §8.5）。

**与 `SubAccountClient` 分成两个类的原因是 `base_url` 归属不同**：

| client | `KEEP_PORTAL_BASE` | 实际地址 |
|---|---|---|
| `SubAccountClient` | `True` | Portal |
| `SubAccountAssignmentClient` | `False` | 集群直连 |

**不按方法临时改 `base_url`**：`_sync_api_base_url` 改的是实例级状态，
逐方法切换会让 token 缓存与并发互相踩踏——一个线程刚切到集群地址，
另一个线程的请求就发到了错误的集群。

**本文件的路由目前由 Portal 转发**（Task 27 的 `/account/sub_accounts/{id}/assignments`），
因此路径写在 `/account` 下；集群直连的差别体现在 `base_url` 归集群后
请求会打到该集群的同名路径。
"""

from typing import Any, Dict, List

from .base import PyroMindClient


class SubAccountAssignmentClient(PyroMindClient):
    """管理某个子账号的资源分配关系。"""

    USE_TICKET_AUTH = True
    #: 分配关系属于某个集群的实例，必须切到集群直连地址。
    KEEP_PORTAL_BASE = False

    def list_assignments(self, sub_id: int) -> Dict[str, Any]:
        """列出该子账号的全部已分配资源。"""
        response = self.get(f"/account/sub_accounts/{sub_id}/assignments")
        return self._extract_data(response)

    def assign(self, sub_id: int, cluster_code: str,
               resource_ids: List[int]) -> Dict[str, Any]:
        """批量分配。**用一条 bulk 请求而不是逐条**，部分失败逐条返回。

        Args:
            sub_id: 子账号 id。
            cluster_code: 目标集群；由分配路由按集群分组转发。
            resource_ids: 要分配的实例 id 列表。
        """
        response = self.post(
            f"/account/sub_accounts/{sub_id}/assignments",
            json_data={"cluster_code": cluster_code, "resource_ids": list(resource_ids)},
        )
        return self._extract_data(response)

    def revoke(self, sub_id: int, cluster_code: str,
               resource_ids: List[int]) -> Dict[str, Any]:
        """批量撤销。**用 POST 不用 DELETE**：批量入参要放 body。

        **撤销是回收类动作**：`disabled` 的子账号也允许被撤销（设计 §6.4.1.3）。
        """
        response = self.post(
            f"/account/sub_accounts/{sub_id}/assignments/revoke",
            json_data={"cluster_code": cluster_code, "resource_ids": list(resource_ids)},
        )
        return self._extract_data(response)
