"""子账号管理 client（SDK，设计 §8.5）。

**地址保持在 Portal**（`KEEP_PORTAL_BASE = True`）：这些接口全部由 Portal
本地处理，换成集群直连地址会 404。

**相对路径不带 `/api/v1`、不带 `sub_accounts` 集合根段**：
`DEFAULT_API_BASE_URL` 已含 `/api/v1`，集合根就是 `/account`。
"""

import hashlib
from typing import Any, Dict, Optional

from .base import PyroMindClient


def _assert_password_sha256_matches(
    password_sha256: str,
    password_plain: str,
    field_name: str,
) -> str:
    """本地校验摘要并返回去除首尾空白的值，供发送前统一归一化。

    比较时不区分十六进制大小写；返回值保留原大小写，但去掉首尾空白，
    避免校验通过后仍把带空白的摘要发给服务端。
    """
    expected = hashlib.sha256(password_plain.encode("utf-8")).hexdigest()
    normalized = (
        password_sha256.strip()
        if isinstance(password_sha256, str)
        else ""
    )
    if normalized.lower() != expected:
        raise ValueError(
            f"{field_name} does not match sha256(password_plain)"
        )
    return normalized


class SubAccountClient(PyroMindClient):
    """主账号管理子账号（创建 / 列表 / 详情 / 密码 / Access Key / 公钥 / 停用启用 / 删除）。"""

    USE_TICKET_AUTH = True
    #: Portal 本地接口，换票后仍用 Portal 地址。
    KEEP_PORTAL_BASE = True

    # ------------------------------------------------------------------
    # 集合根：`/account`
    # ------------------------------------------------------------------

    def create_sub_account(
        self,
        email: str,
        display_name: str,
        ssh_username: str,
        password_sha256: str,
        password_plain: str,
    ) -> Dict[str, Any]:
        """创建子账号。**发到集合根 `/account`，没有 `sub_accounts` 段。**

        `password_sha256` 必须等于 `sha256(password_plain)`；SDK 在发送前本地
        校验，不匹配抛 `ValueError`，避免到服务端才收到难以定位的 400。

        创建是非幂等写操作，关闭传输层 POST 重放（`retry=False`），避免网关
        在服务端已创建后返回 5xx/超时导致重复提交及明文密码被重发。
        """
        password_sha256 = _assert_password_sha256_matches(
            password_sha256, password_plain, "password_sha256"
        )
        response = self.post("/account", json_data={
            "email": email,
            "display_name": display_name,
            "ssh_username": ssh_username,
            "password_sha256": password_sha256,
            "password_plain": password_plain,
        }, retry=False)
        return self._extract_data(response)

    def list_sub_accounts(self, page: int = 1, page_size: int = 20) -> Dict[str, Any]:
        """分页列出当前主账号名下的子账号。"""
        response = self.get("/account", params={"page": page, "page_size": page_size})
        return self._extract_data(response)

    # ------------------------------------------------------------------
    # 单个子账号
    # ------------------------------------------------------------------

    def get_sub_account(self, sub_id: int) -> Dict[str, Any]:
        response = self.get(f"/account/sub_accounts/{sub_id}")
        return self._extract_data(response)

    def list_assignable_types(self) -> Dict[str, Any]:
        """当前允许分配的资源类型（读常量，不查库）。"""
        response = self.get("/account/sub_accounts/assignable_types")
        return self._extract_data(response)

    # ------------------------------------------------------------------
    # 密码
    # ------------------------------------------------------------------

    def reset_password(
        self,
        sub_id: int,
        new_password_sha256: str,
        password_plain: str,
    ) -> Dict[str, Any]:
        """重置密码。`disabled` 下会被拒（扩张类写操作，设计 §6.4.1.3）。

        `new_password_sha256` 必须等于 `sha256(password_plain)`；SDK 在发送前
        本地校验，不匹配抛 `ValueError`。
        """
        new_password_sha256 = _assert_password_sha256_matches(
            new_password_sha256, password_plain, "new_password_sha256"
        )
        response = self.post(
            f"/account/sub_accounts/{sub_id}/reset_password",
            json_data={
                "new_password_sha256": new_password_sha256,
                "password_plain": password_plain,
            },
        )
        return self._extract_data(response)

    def read_initial_password(self, sub_id: int) -> Dict[str, Any]:
        """回看初始密码。**POST 但语义只读**，`disabled` 下也允许。"""
        response = self.post(f"/account/sub_accounts/{sub_id}/initial_password")
        return self._extract_data(response)

    def reset_access_key(self, sub_id: int) -> Dict[str, Any]:
        """重置子账号的 Access Key，**新值只在本次响应返回一次**。

        与 Web 面（`POST /account/sub_accounts/{id}/reset_access_key`）调
        同一个 `sub_account_service.reset_access_key`，判定逻辑不分叉。

        **这是写操作**：停用 / 回收中的子账号返回 `409`
        （`SUB_ACCOUNT_DISABLED` / `SUB_ACCOUNT_DELETING`）。与
        `read_initial_password` 不同——后者在停用态仍允许。

        Returns:
            `{"accessKey": "..."}`。平台不提供第二次查看，之后只能看到掩码，
            调用方需自行安全保存或交给子账号。

        Note:
            旧 key 在同步到达各集群后失效，**不是「下一次请求立即失效」**
            （设计 §6.3.5）。

            这是非幂等写操作：每次调用都会签发新 key，因此关闭传输层 POST 重放
            （`retry=False`）。超时后是否重试由调用方显式决定。
        """
        response = self.post(
            f"/account/sub_accounts/{sub_id}/reset_access_key",
            retry=False,
        )
        return self._extract_data(response)

    # ------------------------------------------------------------------
    # SSH 公钥（主账号代管）
    # ------------------------------------------------------------------

    def list_ssh_keys(self, sub_id: int) -> Dict[str, Any]:
        response = self.get(f"/account/sub_accounts/{sub_id}/ssh_keys")
        return self._extract_data(response)

    def add_ssh_key(
        self,
        sub_id: int,
        ssh_public_key: str,
        title: Optional[str] = None,
    ) -> Dict[str, Any]:
        """代管添加公钥。**不接受 `parent_user_id`**——它由登录态决定。

        服务端要求 `title` 必填且非空；`title=None` 时用公钥类型（如
        `ssh-ed25519`）作为默认标签，保持调用方无需强制传标题。

        添加公钥不是幂等操作，关闭传输层 POST 重放（`retry=False`），
        避免同一次提交被重放成多枚公钥。
        """
        resolved_title = title
        if resolved_title is None:
            parts = ssh_public_key.split() if isinstance(ssh_public_key, str) else []
            resolved_title = parts[0] if parts else "SSH Key"
        response = self.post(
            f"/account/sub_accounts/{sub_id}/ssh_keys",
            json_data={
                "ssh_public_key": ssh_public_key,
                "title": resolved_title,
            },
            retry=False,
        )
        return self._extract_data(response)

    def delete_ssh_key(self, sub_id: int, key_id: int) -> Dict[str, Any]:
        """删除公钥。**最后一枚也可以删**（2026-12-14 口径变更）。

        原先「仍有有效分配时删最后一枚返回 `409 LAST_SSH_KEY_REQUIRED`」的守卫
        已删除：公钥数量与可分配性解耦。删光公钥后集群重建 Pipe 时该子账号
        不再有登录项，SSH 进不去——**这正是正确结果**，没有公钥本来就不该
        能访问实例。
        """
        response = self.delete(f"/account/sub_accounts/{sub_id}/ssh_keys/{key_id}")
        return self._extract_data(response)

    # ------------------------------------------------------------------
    # 停用 / 启用 / 删除 / 回收进度
    # ------------------------------------------------------------------

    def disable_sub_account(self, sub_id: int) -> Dict[str, Any]:
        response = self.post(f"/account/sub_accounts/{sub_id}/disable")
        return self._extract_data(response)

    def enable_sub_account(self, sub_id: int) -> Dict[str, Any]:
        response = self.post(f"/account/sub_accounts/{sub_id}/enable")
        return self._extract_data(response)

    def delete_sub_account(self, sub_id: int, delete_files: bool = False) -> Dict[str, Any]:
        """发起回收。**`delete_files` 默认 `false`**——数据保留，可找回。

        `delete_files` 是不可逆删除开关，必须严格传 `bool`；字符串 `"false"`、
        数字或任意真值都会在本地抛 `TypeError`，避免被隐式真值转换放大成
        删除数据。

        回收是不可逆写操作，关闭传输层 DELETE 重放（`retry=False`），
        避免首次已生效但响应丢失时被重放成状态冲突。
        """
        if not isinstance(delete_files, bool):
            raise TypeError("delete_files must be a bool")
        response = self.delete(
            f"/account/sub_accounts/{sub_id}",
            params={"delete_files": "true" if delete_files else "false"},
            retry=False,
        )
        return self._extract_data(response)

    def get_revocation(self, sub_id: int) -> Dict[str, Any]:
        """回收进度。终态是 `deleted` 或 `revocation_failed`。"""
        response = self.get(f"/account/sub_accounts/{sub_id}/revocation")
        return self._extract_data(response)
