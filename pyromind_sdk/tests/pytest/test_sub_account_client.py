"""子账号 SDK client（Task 21 / 设计 §8.5、§5.7）。

**两个 client 都留在 Portal（`KEEP_PORTAL_BASE = True`）**：

| client | `KEEP_PORTAL_BASE` | 地址 | 为什么 |
|---|---|---|---|
| `SubAccountClient` | `True` | Portal | 账号 CRUD 由 Portal 本地处理 |
| `SubAccountAssignmentClient` | `True` | Portal | 分配接口由 Portal 用 Bearer 鉴权后转发到 `cluster_code` 指定的集群 |

不按方法临时改 `base_url`：`_sync_api_base_url` 是实例级状态，逐方法切换
会让缓存与并发互相踩踏。

**相对路径不写 `/api/v1`、不写 `sub_accounts` 段**——`DEFAULT_API_BASE_URL`
已含 `/api/v1`，集合根就是 `/account`。
"""

from unittest.mock import MagicMock
import hashlib

import pytest

from pyromind_sdk.client.sub_account import SubAccountClient
from pyromind_sdk.client.sub_account_assignment import SubAccountAssignmentClient

PORTAL = "https://api-portal.pyromind.ai/api/v1"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _portal_client() -> SubAccountClient:
    return SubAccountClient(api_key="test-key", base_url=PORTAL)


def _assignment_client() -> SubAccountAssignmentClient:
    return SubAccountAssignmentClient(api_key="test-key", base_url=PORTAL)


class TestBaseUrlGrouping:
    """两个类的地址归属必须写死在类上，不能靠调用方记得切换。"""

    def test_account_client_keeps_portal_base(self):
        assert SubAccountClient.KEEP_PORTAL_BASE is True

    def test_assignment_client_also_keeps_portal_base(self):
        """**两个类都留在 Portal**（2026-12-16）。

        曾经 `SubAccountAssignmentClient` 是 `False`（直连集群），
        但集群侧的批量端点只认服务间签名、且 `/resource` 不在 `/api/v1`
        下，SDK 的 Bearer 请求两头都过不去。改由 Portal 转发后两个问题
        同时消失。
        """
        assert SubAccountAssignmentClient.KEEP_PORTAL_BASE is True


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
                password_sha256=_sha256("p"), password_plain="p",
            )
        finally:
            client.close()
        assert client.post.call_args.args[0] == "/account"
        assert client.post.call_args.kwargs["retry"] is False

    def test_detail_path_includes_sub_accounts_segment(self):
        path = self._calls("get_sub_account", sub_id=42)
        assert path == "/account/sub_accounts/42"


class TestPasswordHashValidation:
    def test_create_rejects_mismatched_sha256_without_sending_request(self):
        client = _portal_client()
        client.post = MagicMock()
        try:
            with pytest.raises(ValueError, match="password_sha256 does not match"):
                client.create_sub_account(
                    email="a@x.com", display_name="A", ssh_username="alice",
                    password_sha256="0" * 64, password_plain="p",
                )
            assert not client.post.called
        finally:
            client.close()

    def test_reset_password_rejects_mismatched_sha256_without_sending_request(self):
        client = _portal_client()
        client.post = MagicMock()
        try:
            with pytest.raises(
                ValueError, match="new_password_sha256 does not match"
            ):
                client.reset_password(
                    sub_id=42,
                    new_password_sha256="0" * 64,
                    password_plain="new-password",
                )
            assert not client.post.called
        finally:
            client.close()

    def test_reset_password_sends_matching_values(self):
        client = _portal_client()
        client.post = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.reset_password(
                sub_id=42,
                new_password_sha256="  " + _sha256("new-password").upper() + "  ",
                password_plain="new-password",
            )
        finally:
            client.close()
        assert client.post.call_args.args[0] == "/account/sub_accounts/42/reset_password"
        assert client.post.call_args.kwargs["json_data"] == {
            "new_password_sha256": _sha256("new-password").upper(),
            "password_plain": "new-password",
        }

    def test_create_trims_matching_sha256_before_send(self):
        client = _portal_client()
        client.post = MagicMock(return_value={"success": True, "data": {"id": 1}})
        try:
            client.create_sub_account(
                email="a@x.com",
                display_name="A",
                ssh_username="alice",
                password_sha256="  " + _sha256("p") + "\n",
                password_plain="p",
            )
        finally:
            client.close()
        assert client.post.call_args.kwargs["json_data"]["password_sha256"] == _sha256("p")


class TestResetAccessKey:
    """`reset_access_key` 是**写操作**，用 POST 且只走 Portal。

    与 `read_initial_password` 的关键区别：后者在 `disabled` 下允许
    （POST 但语义只读），前者一律 409——所以两者不能共用一个「写/读」
    假设，路径与动词都必须与 Portal 端点逐字一致。
    """

    def test_posts_to_credential_path(self):
        client = _portal_client()
        client.post = MagicMock(
            return_value={"success": True, "data": {"accessKey": "NEWKEY"}}
        )
        try:
            out = client.reset_access_key(sub_id=42)
        finally:
            client.close()
        assert (
            client.post.call_args.args[0]
            == "/account/sub_accounts/42/reset_access_key"
        )
        # 新 key 只在本次响应里出现，必须原样交给调用方，不能被包装吞掉
        assert out == {"accessKey": "NEWKEY"}
        assert client.post.call_args.kwargs["retry"] is False

    def test_uses_post_not_delete(self):
        """换凭据不是删除资源：动词写错会打到 `DELETE /sub_accounts/{id}`。"""
        client = _portal_client()
        client.post = MagicMock(return_value={"success": True, "data": {}})
        client.delete = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.reset_access_key(sub_id=7)
        finally:
            client.close()
        assert client.post.called
        assert not client.delete.called


class TestSshKeyClient:
    def test_add_ssh_key_defaults_title_when_none(self):
        """`title=None` 时用公钥类型兜底，服务端要求必填非空 title。"""
        client = _portal_client()
        client.post = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.add_ssh_key(sub_id=42, ssh_public_key="ssh-ed25519 AAAA")
        finally:
            client.close()
        assert client.post.call_args.args[0] == "/account/sub_accounts/42/ssh_keys"
        assert client.post.call_args.kwargs["json_data"] == {
            "ssh_public_key": "ssh-ed25519 AAAA",
            "title": "ssh-ed25519",
        }
        assert client.post.call_args.kwargs["retry"] is False

    def test_add_ssh_key_includes_title_when_set(self):
        client = _portal_client()
        client.post = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.add_ssh_key(
                sub_id=42, ssh_public_key="ssh-ed25519 AAAA", title="laptop",
            )
        finally:
            client.close()
        assert client.post.call_args.kwargs["json_data"] == {
            "ssh_public_key": "ssh-ed25519 AAAA",
            "title": "laptop",
        }


class TestDeleteSubAccount:
    def test_defaults_to_false_and_preserves_data(self):
        client = _portal_client()
        client.delete = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.delete_sub_account(sub_id=42)
        finally:
            client.close()
        assert client.delete.call_args.args[0] == "/account/sub_accounts/42"
        assert client.delete.call_args.kwargs["params"] == {"delete_files": "false"}
        assert client.delete.call_args.kwargs["retry"] is False

    def test_true_is_serialized_as_true(self):
        client = _portal_client()
        client.delete = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.delete_sub_account(sub_id=42, delete_files=True)
        finally:
            client.close()
        assert client.delete.call_args.kwargs["params"] == {"delete_files": "true"}
        assert client.delete.call_args.kwargs["retry"] is False

    @pytest.mark.parametrize("bad", ["false", 0, 1, None, [], object()])
    def test_rejects_non_bool_values_without_sending_request(self, bad):
        client = _portal_client()
        client.delete = MagicMock()
        try:
            with pytest.raises(TypeError, match="delete_files must be a bool"):
                client.delete_sub_account(sub_id=42, delete_files=bad)
            assert not client.delete.called
        finally:
            client.close()


class TestAssignmentClientPaths:
    """分配走 **Portal**（2026-12-16），路径用 Portal 的形状。

    ## 为什么从「集群直连」改回来

    2026-12-11 曾改成集群的 `/resource/*`，理由是「分配属于集群数据面」。
    实测两处走不通：

    1. **鉴权不匹配**：SDK 带 `Authorization: Bearer`，而集群侧
       `/resource/{id}/assignments/bulk` 只认 `X-Sync-Token`
       （Portal ↔ 集群的服务间签名，SDK 拿不到）→ 401。
    2. **前缀不匹配**：换票返回的 `api_base_url` 含 `/api/v1`，
       而集群侧 `/resource` 挂在根级 → 404。

    改走 Portal 后，鉴权与转发都由 Portal 处理，两个问题同时消失。
    """

    def test_keeps_portal_base(self):
        """分配接口由 Portal 处理，换票后**不能**切到集群直连地址。"""
        client = _assignment_client()
        try:
            assert SubAccountAssignmentClient.KEEP_PORTAL_BASE is True
        finally:
            client.close()

    def test_list_assignment_path_targets_account_router(self):
        client = _assignment_client()
        client.get = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.list_assignments(sub_id=42)
        finally:
            client.close()
        assert client.get.call_args.args[0] == "/account/sub_accounts/42/assignments"

    def test_assign_posts_to_account_router(self):
        client = _assignment_client()
        client.post = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.assign(sub_id=42, cluster_code="us-west-2", resource_ids=[1, 2])
        finally:
            client.close()
        assert client.post.call_args.args[0] == "/account/sub_accounts/42/assignments"
        # **归一成字符串**：Portal 的 `AssignReq.resource_ids` 是 `list[str]`
        assert client.post.call_args.kwargs["json_data"] == {
            "cluster_code": "us-west-2",
            "resource_ids": ["1", "2"],
        }

    def test_assign_accepts_instance_code(self):
        """**`resource_ids` 可以传 `instance_code`**。

        页面上呈现的是 code（`jp-546a87d74559`），`t_instance.id` 用户
        拿不到。集群侧两种形态都接受，入库统一归一成 id。
        """
        client = _assignment_client()
        client.post = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.assign(
                sub_id=42,
                cluster_code="us-west-2",
                resource_ids=["jp-546a87d74559"],
            )
        finally:
            client.close()
        assert client.post.call_args.kwargs["json_data"] == {
            "cluster_code": "us-west-2",
            "resource_ids": ["jp-546a87d74559"],
        }

    def test_assign_accepts_single_instance_code_string(self):
        """单个字符串不得被逐字符拆成 `['j', 'p', ...]`。"""
        client = _assignment_client()
        client.post = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.assign(
                sub_id=42,
                cluster_code="us-west-2",
                resource_ids="jp-546a87d74559",
            )
        finally:
            client.close()
        assert client.post.call_args.kwargs["json_data"] == {
            "cluster_code": "us-west-2",
            "resource_ids": ["jp-546a87d74559"],
        }

    def test_assign_accepts_single_int(self):
        """单个整数 `t_instance.id` 也必须按单元素列表发送。"""
        client = _assignment_client()
        client.post = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.assign(sub_id=42, cluster_code="us-west-2", resource_ids=3450)
        finally:
            client.close()
        assert client.post.call_args.kwargs["json_data"] == {
            "cluster_code": "us-west-2",
            "resource_ids": ["3450"],
        }

    @pytest.mark.parametrize("bad", ["", "   ", None])
    def test_assign_rejects_blank_cluster_code(self, bad):
        client = _assignment_client()
        client.post = MagicMock()
        try:
            with pytest.raises(ValueError, match="cluster_code must not be blank"):
                client.assign(sub_id=42, cluster_code=bad, resource_ids=[1])
            assert not client.post.called
        finally:
            client.close()

    @pytest.mark.parametrize("bad", ["", "   ", None])
    def test_revoke_rejects_blank_cluster_code(self, bad):
        client = _assignment_client()
        client.post = MagicMock()
        try:
            with pytest.raises(ValueError, match="cluster_code must not be blank"):
                client.revoke(sub_id=42, cluster_code=bad, resource_ids=[1])
            assert not client.post.called
        finally:
            client.close()

    def test_assign_rejects_bool_and_bytes(self):
        client = _assignment_client()
        try:
            for bad in (True, b"3450"):
                with pytest.raises(TypeError):
                    client.assign(sub_id=42, cluster_code="us-west-2", resource_ids=bad)
        finally:
            client.close()

    def test_assign_rejects_non_sequence_types(self):
        client = _assignment_client()
        try:
            for bad in ({"instance_code": "x"}, 3.14, None):
                with pytest.raises(TypeError):
                    client.assign(sub_id=42, cluster_code="us-west-2", resource_ids=bad)
        finally:
            client.close()

    def test_assign_rejects_empty_and_oversized_resource_ids(self):
        client = _assignment_client()
        try:
            with pytest.raises(ValueError):
                client.assign(sub_id=42, cluster_code="us-west-2", resource_ids=[])
            with pytest.raises(ValueError):
                client.assign(
                    sub_id=42,
                    cluster_code="us-west-2",
                    resource_ids=list(range(51)),
                )
        finally:
            client.close()

    def test_revoke_rejects_empty_and_oversized_resource_ids(self):
        client = _assignment_client()
        try:
            with pytest.raises(ValueError):
                client.revoke(sub_id=42, cluster_code="us-west-2", resource_ids=[])
            with pytest.raises(ValueError):
                client.revoke(
                    sub_id=42,
                    cluster_code="us-west-2",
                    resource_ids=list(range(51)),
                )
        finally:
            client.close()

    def test_revoke_posts_with_body(self):
        """`revoke` 用 **POST**（与 Portal 的批量语义一致），不是 DELETE。

        Portal 的撤销端点是 `POST .../assignments/revoke`——批量入参放
        body，且与「分配」共用同一个请求模型。
        """
        client = _assignment_client()
        client.post = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.revoke(sub_id=42, cluster_code="us-west-2", resource_ids=[3])
        finally:
            client.close()
        assert client.post.call_args.args[0] == "/account/sub_accounts/42/assignments/revoke"
        assert client.post.call_args.kwargs["json_data"] == {
            "cluster_code": "us-west-2",
            "resource_ids": ["3"],
        }

    def test_revoke_accepts_single_instance_code_string(self):
        client = _assignment_client()
        client.post = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.revoke(
                sub_id=42,
                cluster_code="us-west-2",
                resource_ids="jp-546a87d74559",
            )
        finally:
            client.close()
        assert client.post.call_args.kwargs["json_data"] == {
            "cluster_code": "us-west-2",
            "resource_ids": ["jp-546a87d74559"],
        }

    def test_revoke_accepts_single_int(self):
        client = _assignment_client()
        client.post = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.revoke(sub_id=42, cluster_code="us-west-2", resource_ids=3450)
        finally:
            client.close()
        assert client.post.call_args.kwargs["json_data"] == {
            "cluster_code": "us-west-2",
            "resource_ids": ["3450"],
        }

    def test_body_includes_cluster_code(self):
        """**body 必须带 `cluster_code`**：Portal 用它决定转发到哪个集群。

        > 2026-12-11 至 2026-12-16 期间它「不参与路由」（目标集群由构造时的
        > `cluster=` 决定）。改走 Portal 后恢复实际作用——同一个子账号在
        > 不同集群各有一份分配，不传就无法定位。
        """
        client = _assignment_client()
        client.post = MagicMock(return_value={"success": True, "data": {}})
        try:
            client.assign(sub_id=42, cluster_code="us-west-2", resource_ids=[1])
        finally:
            client.close()
        body = client.post.call_args.kwargs["json_data"]
        assert body.get("cluster_code") == "us-west-2"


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
