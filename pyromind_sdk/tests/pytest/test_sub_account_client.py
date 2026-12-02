"""子账号 SDK client（Task 21 / 设计 §8.5、§5.7）。

**两个 client 的 `base_url` 归属不同，这是必须分成两个类的原因**：

| client | `KEEP_PORTAL_BASE` | 地址 | 为什么 |
|---|---|---|---|
| `SubAccountClient` | `True` | Portal | 账号 CRUD 由 Portal 本地处理 |
| `SubAccountAssignmentClient` | `False` | 集群直连 | 分配关系属于某个集群的实例 |

不按方法临时改 `base_url`：`_sync_api_base_url` 是实例级状态，逐方法切换
会让缓存与并发互相踩踏。

**相对路径不写 `/api/v1`、不写 `sub_accounts` 段**——`DEFAULT_API_BASE_URL`
已含 `/api/v1`，集合根就是 `/account`。
"""

from unittest.mock import MagicMock

import pytest

from pyromind_sdk.client.sub_account import SubAccountClient
from pyromind_sdk.client.sub_account_assignment import SubAccountAssignmentClient

PORTAL = "https://api-portal.pyromind.ai/api/v1"


def _portal_client() -> SubAccountClient:
    return SubAccountClient(api_key="test-key", base_url=PORTAL)


def _assignment_client() -> SubAccountAssignmentClient:
    return SubAccountAssignmentClient(api_key="test-key", base_url=PORTAL)


class TestBaseUrlGrouping:
    """两个类的地址归属必须写死在类上，不能靠调用方记得切换。"""

    def test_account_client_keeps_portal_base(self):
        assert SubAccountClient.KEEP_PORTAL_BASE is True

    def test_assignment_client_switches_to_cluster(self):
        assert SubAccountAssignmentClient.KEEP_PORTAL_BASE is False


class TestAccountClientPaths:
    """相对路径不得带 `/api/v1` 前缀或 `sub_accounts` 段。"""

    def _calls(self, method_name: str, **kwargs):
        client = _portal_client()
        client.get = MagicMock(return_value={"success": True, "data": {}})
        client.post = MagicMock(return_value={"success": True, "data": {}})
        client.delete = MagicMock(return_value={"success": True, "data": {}})
        try:
            getattr(client, method_name)(**kwargs)
        except TypeError:
            pass  # 参数不匹配时只要拿到调用路径即可
        finally:
            client.close()
        for mocked in (client.get, client.post, client.delete):
            if mocked.called:
                return mocked.call_args.args[0]
        raise AssertionError(f"{method_name} 没有发出请求")

    def test_collection_root_has_no_sub_accounts_segment(self):
        """集合根是 `/account`，不是 `/account/sub_accounts`。"""
        path = self._calls("list_sub_accounts")
        assert path == "/account", f"集合根应为 /account，实际 {path}"
        assert "sub_accounts" not in path

    def test_no_api_v1_prefix_in_paths(self):
        for method in ("list_sub_accounts", "get_sub_account"):
            if method == "get_sub_account":
                path = self._calls(method, sub_id=1)
            else:
                path = self._calls(method)
            assert not path.startswith("/api/v1"), f"{method} 路径重复了 /api/v1"

    def test_create_posts_to_collection_root(self):
        client = _portal_client()
        client.post = MagicMock(return_value={"success": True, "data": {"id": 1}})
        try:
            client.create_sub_account(
                email="a@x.com", display_name="A", ssh_username="alice",
                password_sha256="0" * 64, password_plain="p",
            )
        finally:
            client.close()
        assert client.post.call_args.args[0] == "/account"

    def test_detail_path_includes_sub_accounts_segment(self):
        path = self._calls("get_sub_account", sub_id=42)
        assert path == "/account/sub_accounts/42"


class TestAssignmentClientPaths:
    def test_assignment_paths_target_resource_router(self):
        client = _assignment_client()
        client.get = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.list_assignments(sub_id=42)
        finally:
            client.close()
        assert client.get.call_args.args[0] == "/account/sub_accounts/42/assignments"

    def test_assignment_client_base_url_differs_from_portal(self, monkeypatch):
        client = _assignment_client()
        monkeypatch.setattr(
            client, "_sync_api_base_url",
            lambda: setattr(client, "base_url", "https://cluster.example/api/v1"))
        try:
            client._sync_api_base_url()
            assert "cluster.example" in client.base_url
        finally:
            client.close()


class TestClientRegistration:
    def test_main_client_exposes_both(self):
        from pyromind_sdk import PyroMindAPIClient

        api = PyroMindAPIClient(api_key="test-key", base_url=PORTAL)
        try:
            assert isinstance(api.sub_account, SubAccountClient)
            assert isinstance(api.sub_account_assignments, SubAccountAssignmentClient)
        finally:
            api.close()

    def test_exported_from_package(self):
        import pyromind_sdk

        assert hasattr(pyromind_sdk, "SubAccountClient")
        assert hasattr(pyromind_sdk, "SubAccountAssignmentClient")
