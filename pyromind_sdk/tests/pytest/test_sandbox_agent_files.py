"""Agent 沙箱文件操作（rift archive / exec rm）的单元测试。"""

from __future__ import annotations

import asyncio
import tarfile
from types import SimpleNamespace

import pytest

from pyromind_sdk.client import async_sandbox as async_mod
from pyromind_sdk.client import sandbox as sync_mod
from pyromind_sdk.client.async_base import PyroMindAsyncAPIError
from pyromind_sdk.client.base import PyroMindAPIError
from pyromind_sdk.client.models import SandboxType
from pyromind_sdk.rift import files as rift_files
from pyromind_sdk.rift.errors import RiftUnavailable


def test_agent_archive_tar_roundtrip_and_validation():
    parent, payload = rift_files._build_single_file_tar(
        "/tmp/nested/hello.txt", b"hello-agent", 11
    )
    assert parent == "/tmp/nested"
    with tarfile.open(fileobj=__import__("io").BytesIO(payload), mode="r:") as archive:
        names = [m.name for m in archive.getmembers()]
        assert names == ["hello.txt"]
    assert rift_files._extract_single_file(payload, "/tmp/nested/hello.txt") == b"hello-agent"
    with pytest.raises(ValueError):
        rift_files._build_single_file_tar("/", b"x", 1)


def test_agent_delete_file_runs_rm_over_rift(monkeypatch):
    seen = {}

    async def fake_exec(**kwargs):
        seen.update(kwargs)
        yield SimpleNamespace(type="stderr", data=b"")
        yield SimpleNamespace(type="exit", data="", returncode=0)

    monkeypatch.setattr(rift_files, "async_iter_rift_exec", fake_exec)
    result = asyncio.run(
        rift_files.async_delete_file_via_rift(
            cfg=SimpleNamespace(gateway="gw.example:443"),
            credential="pw",
            sandbox_id="sb-1",
            path="/tmp/a.txt",
            recursive=True,
        )
    )
    assert result == {"success": True, "path": "/tmp/a.txt"}
    assert seen["command"] == ["rm", "-rf", "/tmp/a.txt"]

    async def failed_exec(**kwargs):
        yield SimpleNamespace(type="stderr", data=b"permission denied")
        yield SimpleNamespace(type="exit", data="", returncode=1)

    monkeypatch.setattr(rift_files, "async_iter_rift_exec", failed_exec)
    with pytest.raises(RuntimeError, match="permission denied"):
        asyncio.run(
            rift_files.async_delete_file_via_rift(
                cfg=SimpleNamespace(gateway="gw.example:443"),
                credential="pw",
                sandbox_id="sb-1",
                path="/tmp/a.txt",
            )
        )


def _sync_agent_client(monkeypatch, calls: dict):
    client = sync_mod.SandboxClient(
        api_key="k", base_url="http://portal.example", cluster="c1"
    )
    client.fetch_rift_gateway = lambda: "gw.example:443"

    def fake_get(sandbox_id):
        calls.setdefault("get_sandbox", []).append(sandbox_id)
        return SimpleNamespace(
            id=sandbox_id,
            type=SandboxType.AGENT,
            status="Running",
            rift_enabled=True,
            rift_password="pw-1",
        )

    client.get_sandbox = fake_get
    return client


def test_sync_agent_file_methods_route_to_rift(monkeypatch):
    calls: dict = {}
    client = _sync_agent_client(monkeypatch, calls)

    def fake_read(**kwargs):
        calls["read"] = kwargs
        return b"data"

    def fake_write(**kwargs):
        calls["write"] = kwargs
        return {"path": kwargs["path"], "size": kwargs["size"], "transport_bytes": 20}

    def fake_delete(**kwargs):
        calls["delete"] = kwargs
        return {"success": True, "path": kwargs["path"]}

    monkeypatch.setattr(sync_mod, "read_file_via_rift", fake_read)
    monkeypatch.setattr(sync_mod, "write_file_via_rift", fake_write)
    monkeypatch.setattr(sync_mod, "delete_file_via_rift", fake_delete)

    assert client.read_file("sb-1", "/tmp/a.bin") == b"data"
    assert calls["read"]["credential"] == "pw-1"
    assert calls["read"]["path"] == "/tmp/a.bin"

    written = client.write_file("sb-1", "/tmp/a.bin", b"hello")
    assert written["size"] == 5
    assert calls["write"]["body"] == b"hello"
    assert calls["write"]["size"] == 5

    deleted = client.delete_file("sb-1", "/tmp/a.bin", recursive=True)
    assert deleted == {"success": True, "path": "/tmp/a.bin"}
    assert calls["delete"]["recursive"] is True
    assert calls["get_sandbox"] == ["sb-1"], "同一沙箱的类型应缓存复用"


def test_sync_agent_file_errors_map_to_api_error(monkeypatch):
    calls: dict = {}
    client = _sync_agent_client(monkeypatch, calls)

    def boom(**kwargs):
        raise RiftUnavailable("gateway down")

    monkeypatch.setattr(sync_mod, "read_file_via_rift", boom)

    with pytest.raises(PyroMindAPIError) as exc_info:
        client.read_file("sb-1", "/tmp/a.bin")
    assert exc_info.value.error_code == "FILE_READ_FAILED"
    assert "gateway down" in str(exc_info.value)


@pytest.mark.asyncio
async def test_async_agent_file_methods_route_to_rift(monkeypatch):
    calls: dict = {}
    client = async_mod.AsyncSandboxClient(
        api_key="k", base_url="http://portal.example", cluster="c1"
    )

    async def gateway():
        return "gw.example:443"

    async def get_sandbox(sandbox_id):
        calls.setdefault("get_sandbox", []).append(sandbox_id)
        return SimpleNamespace(
            id=sandbox_id,
            type=SandboxType.AGENT,
            status="Running",
            rift_enabled=True,
            rift_password="pw-1",
        )

    async def fake_read(**kwargs):
        calls["read"] = kwargs
        return b"data"

    async def fake_write(**kwargs):
        calls["write"] = kwargs
        return {"path": kwargs["path"], "size": kwargs["size"], "transport_bytes": 20}

    async def fake_delete(**kwargs):
        calls["delete"] = kwargs
        return {"success": True, "path": kwargs["path"]}

    client.fetch_rift_gateway = gateway
    client.get_sandbox = get_sandbox
    monkeypatch.setattr(async_mod, "async_read_file_via_rift", fake_read)
    monkeypatch.setattr(async_mod, "async_write_file_via_rift", fake_write)
    monkeypatch.setattr(async_mod, "async_delete_file_via_rift", fake_delete)

    assert await client.read_file("sb-1", "/tmp/a.bin") == b"data"
    assert calls["read"]["credential"] == "pw-1"

    written = await client.write_file("sb-1", "/tmp/a.bin", b"hello")
    assert written["size"] == 5
    assert calls["write"]["body"] == b"hello"

    deleted = await client.delete_file("sb-1", "/tmp/a.bin", recursive=True)
    assert deleted == {"success": True, "path": "/tmp/a.bin"}
    assert calls["delete"]["recursive"] is True
    assert calls["get_sandbox"] == ["sb-1"]
    await client.close()


@pytest.mark.asyncio
async def test_async_agent_file_errors_map_to_api_error(monkeypatch):
    client = async_mod.AsyncSandboxClient(
        api_key="k", base_url="http://portal.example", cluster="c1"
    )

    async def gateway():
        return "gw.example:443"

    async def get_sandbox(sandbox_id):
        return SimpleNamespace(
            id=sandbox_id,
            type=SandboxType.AGENT,
            status="Running",
            rift_enabled=True,
            rift_password="pw-1",
        )

    async def boom(**kwargs):
        raise RiftUnavailable("gateway down")

    client.fetch_rift_gateway = gateway
    client.get_sandbox = get_sandbox
    monkeypatch.setattr(async_mod, "async_read_file_via_rift", boom)

    with pytest.raises(PyroMindAsyncAPIError) as exc_info:
        await client.read_file("sb-1", "/tmp/a.bin")
    assert exc_info.value.error_code == "FILE_READ_FAILED"
    assert "gateway down" in str(exc_info.value)
    await client.close()
