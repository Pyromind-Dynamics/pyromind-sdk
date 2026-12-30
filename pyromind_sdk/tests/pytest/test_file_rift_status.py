"""文件操作与快照/暂停的状态校验：Suspended 时必须在开 rift 前拒绝。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pyromind_sdk.client import async_sandbox as async_mod
from pyromind_sdk.client import sandbox as sync_mod
from pyromind_sdk.client.async_base import PyroMindAsyncAPIError
from pyromind_sdk.client.async_sandbox import AsyncSandboxClient
from pyromind_sdk.client.base import PyroMindAPIError
from pyromind_sdk.client.sandbox import SandboxClient


def _running_detail(sandbox_id: str = "sb-0123456789ab") -> SimpleNamespace:
    return SimpleNamespace(
        id=sandbox_id,
        status="Running",
        rift_enabled=True,
        rift_password="pw-1",
    )


def _sync_client(get_sandbox) -> SandboxClient:
    client = SandboxClient(
        api_key="k", base_url="http://portal.example", cluster="c1"
    )
    client.fetch_rift_gateway = lambda: "gw.example:443"
    client.get_sandbox = get_sandbox
    return client


async def _async_client(get_sandbox) -> AsyncSandboxClient:
    client = AsyncSandboxClient(
        api_key="k", base_url="http://portal.example", cluster="c1"
    )

    async def gateway():
        return "gw.example:443"

    client.fetch_rift_gateway = gateway
    client.get_sandbox = get_sandbox
    return client


def test_sync_file_ops_refresh_status_and_reject_suspended(monkeypatch):
    calls = {"detail": 0}

    def get_sandbox(sandbox_id):
        calls["detail"] += 1
        return SimpleNamespace(
            id=sandbox_id,
            status="Suspended",
            rift_enabled=True,
            rift_password="pw-1",
        )

    def no_rift(**kwargs):
        raise AssertionError("Suspended sandbox must not open rift file stream")

    monkeypatch.setattr(sync_mod, "read_file_via_rift", no_rift)
    monkeypatch.setattr(sync_mod, "write_file_via_rift", no_rift)
    monkeypatch.setattr(sync_mod, "delete_file_via_rift", no_rift)
    client = _sync_client(get_sandbox)
    client._rift_detail_cache["sb-0123456789ab"] = _running_detail()

    with pytest.raises(PyroMindAPIError, match="not running.*Suspended"):
        client.read_file("sb-0123456789ab", "/root/sdk022.txt")
    with pytest.raises(PyroMindAPIError, match="not running.*Suspended"):
        client.write_file("sb-0123456789ab", "/root/sdk022-window.txt", b"x")
    with pytest.raises(PyroMindAPIError, match="not running.*Suspended"):
        client.delete_file("sb-0123456789ab", "/root/sdk022.txt")

    assert calls["detail"] == 3
    assert "sb-0123456789ab" not in client._rift_detail_cache


@pytest.mark.asyncio
async def test_async_file_ops_refresh_status_and_reject_suspended(monkeypatch):
    calls = {"detail": 0}

    async def get_sandbox(sandbox_id):
        calls["detail"] += 1
        return SimpleNamespace(
            id=sandbox_id,
            status="Suspended",
            rift_enabled=True,
            rift_password="pw-1",
        )

    async def no_rift(**kwargs):
        raise AssertionError("Suspended sandbox must not open rift file stream")

    monkeypatch.setattr(async_mod, "async_read_file_via_rift", no_rift)
    monkeypatch.setattr(async_mod, "async_write_file_via_rift", no_rift)
    monkeypatch.setattr(async_mod, "async_delete_file_via_rift", no_rift)
    client = await _async_client(get_sandbox)
    client._rift_detail_cache["sb-0123456789ab"] = _running_detail()

    with pytest.raises(PyroMindAsyncAPIError, match="not running.*Suspended"):
        await client.read_file("sb-0123456789ab", "/root/sdk022.txt")
    with pytest.raises(PyroMindAsyncAPIError, match="not running.*Suspended"):
        await client.write_file(
            "sb-0123456789ab", "/root/sdk022-window.txt", b"x"
        )
    with pytest.raises(PyroMindAsyncAPIError, match="not running.*Suspended"):
        await client.delete_file("sb-0123456789ab", "/root/sdk022.txt")

    assert calls["detail"] == 3
    assert "sb-0123456789ab" not in client._rift_detail_cache


def test_sync_pause_and_snapshot_clear_rift_detail_cache():
    client = SandboxClient.__new__(SandboxClient)
    client._rift_detail_cache = {"sb-1": object()}

    def fake_post(endpoint, **kwargs):
        return {
            "success": True,
            "data": {
                "sandbox_id": "sb-1",
                "sandbox_type": "agent",
                "status": "Suspended",
            },
        }

    client.post = fake_post  # type: ignore[method-assign]

    client.create_snapshot("sb-1", tag_name="cp-1", resume_after=False)
    assert client._rift_detail_cache == {}

    client._rift_detail_cache = {"sb-1": object()}
    client.pause("sb-1")
    assert client._rift_detail_cache == {}


@pytest.mark.asyncio
async def test_async_pause_and_snapshot_clear_rift_detail_cache():
    client = AsyncSandboxClient.__new__(AsyncSandboxClient)
    client._rift_detail_cache = {"sb-1": object()}

    async def fake_post(endpoint, **kwargs):
        return {
            "success": True,
            "data": {
                "sandbox_id": "sb-1",
                "sandbox_type": "agent",
                "status": "Suspended",
            },
        }

    client.post = fake_post  # type: ignore[method-assign]

    await client.create_snapshot("sb-1", tag_name="cp-1", resume_after=False)
    assert client._rift_detail_cache == {}

    client._rift_detail_cache = {"sb-1": object()}
    await client.pause("sb-1")
    assert client._rift_detail_cache == {}
