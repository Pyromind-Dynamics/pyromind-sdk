"""SDK exec 只允许 rift：异常直接抛出，不回退 middleware。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pyromind_sdk.client import async_sandbox as async_mod
from pyromind_sdk.client import sandbox as sync_mod
from pyromind_sdk.client.async_sandbox import AsyncSandboxClient
from pyromind_sdk.client.models import SandboxExecStreamChunk
from pyromind_sdk.client.sandbox import SandboxClient
from pyromind_sdk.rift.exec_stream import (
    RiftExecAuthRejected,
    RiftExecUnavailable,
)


def _chunks():
    return [
        SandboxExecStreamChunk(type="stdout", data=b"hi\n", channel=None),
        SandboxExecStreamChunk(
            type="exit", data="", returncode=7, channel="rift"
        ),
    ]


def _sync_client(**kwargs) -> SandboxClient:
    client = SandboxClient(api_key="k", base_url="http://portal.example", cluster="c1")
    gateway = kwargs.pop("gateway", "gw.example:443")
    client.fetch_rift_gateway = lambda: gateway
    client.get_sandbox = kwargs.pop(
        "get_sandbox",
        lambda sandbox_id: SimpleNamespace(
            id=sandbox_id, status="Running", rift_enabled=True, rift_password="pw-1"
        ),
    )
    return client


def _collect(client, **kwargs):
    return list(client.exec_command_stream("sb-0123456789ab", "echo hi", **kwargs))


def test_rift_success_yields_chunks(monkeypatch):
    seen = {}

    def rift(**kwargs):
        seen.update(kwargs)
        yield from _chunks()

    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    chunks = _collect(_sync_client())

    assert [c.type for c in chunks] == ["stdout", "exit"]
    assert chunks[-1].channel == "rift"
    assert seen["connect_timeout"] is None
    assert "timeout" not in seen


def test_stream_timeout_is_connect_timeout_for_rift(monkeypatch):
    seen = {}

    def rift(**kwargs):
        seen.update(kwargs)
        yield from _chunks()

    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    _collect(_sync_client(), timeout=42)

    assert seen["connect_timeout"] == 42
    assert "timeout" not in seen


def test_rift_failure_is_raised_without_fallback(monkeypatch):
    def rift(**kwargs):
        raise RiftExecUnavailable("rift gateway handshake timed out")
        yield  # pragma: no cover

    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    with pytest.raises(RiftExecUnavailable, match="handshake timed out"):
        _collect(_sync_client())


def test_auth_rejected_is_raised_and_cache_cleared(monkeypatch):
    def rift(**kwargs):
        raise RiftExecAuthRejected("bad password")
        yield  # pragma: no cover

    client = _sync_client()
    client._rift_detail_cache["sb-0123456789ab"] = SimpleNamespace(
        id="sb-0123456789ab",
        status="Running",
        rift_enabled=True,
        rift_password="pw-1",
    )
    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    with pytest.raises(RiftExecAuthRejected, match="bad password"):
        _collect(client)
    assert "sb-0123456789ab" not in client._rift_detail_cache


def test_legacy_sandbox_raises_without_calling_rift(monkeypatch):
    def rift(**kwargs):
        raise AssertionError("legacy sandbox must not call rift")
        yield  # pragma: no cover

    client = _sync_client(
        get_sandbox=lambda sandbox_id: SimpleNamespace(
            id=sandbox_id, status="Running", rift_enabled=False, rift_password=None
        )
    )
    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    with pytest.raises(RiftExecUnavailable, match="legacy_sandbox"):
        _collect(client)


def test_missing_gateway_raises(monkeypatch):
    def rift(**kwargs):
        raise AssertionError("no gateway must not call rift")
        yield  # pragma: no cover

    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    with pytest.raises(RiftExecUnavailable, match="gateway_not_configured"):
        _collect(_sync_client(gateway=""))


def test_credential_lookup_failure_raises(monkeypatch):
    def boom(sandbox_id):
        raise RuntimeError("portal 500")

    def rift(**kwargs):
        raise AssertionError("no credentials must not call rift")
        yield  # pragma: no cover

    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    with pytest.raises(
        RiftExecUnavailable, match="credential_lookup_failed"
    ):
        _collect(_sync_client(get_sandbox=boom))


def _async_client() -> AsyncSandboxClient:
    client = AsyncSandboxClient(
        api_key="k", base_url="http://portal.example", cluster="c1"
    )

    async def gateway():
        return "gw.example:443"

    async def get_sandbox(sandbox_id):
        return SimpleNamespace(
            id=sandbox_id, status="Running", rift_enabled=True, rift_password="pw-1"
        )

    client.fetch_rift_gateway = gateway
    client.get_sandbox = get_sandbox
    return client


@pytest.mark.asyncio
async def test_async_rift_success_and_connect_timeout(monkeypatch):
    seen = {}

    async def rift(**kwargs):
        seen.update(kwargs)
        for chunk in _chunks():
            yield chunk

    monkeypatch.setattr(async_mod, "async_iter_rift_exec", rift)
    chunks = [
        chunk
        async for chunk in _async_client().exec_command_stream(
            "sb-0123456789ab", "echo hi", timeout=42
        )
    ]

    assert [c.type for c in chunks] == ["stdout", "exit"]
    assert chunks[-1].channel == "rift"
    assert seen["connect_timeout"] == 42
    assert "timeout" not in seen


@pytest.mark.asyncio
async def test_async_rift_failure_is_raised_without_fallback(monkeypatch):
    async def rift(**kwargs):
        raise RiftExecUnavailable("rift gateway unreachable: reset")
        yield  # pragma: no cover

    monkeypatch.setattr(async_mod, "async_iter_rift_exec", rift)
    with pytest.raises(RiftExecUnavailable, match="reset"):
        [
            chunk
            async for chunk in _async_client().exec_command_stream(
                "sb-0123456789ab", "echo hi"
            )
        ]


@pytest.mark.asyncio
async def test_async_auth_rejected_raises_and_cache_cleared(monkeypatch):
    async def rift(**kwargs):
        raise RiftExecAuthRejected("bad password")
        yield  # pragma: no cover

    client = _async_client()
    client._rift_detail_cache["sb-0123456789ab"] = SimpleNamespace(
        id="sb-0123456789ab",
        status="Running",
        rift_enabled=True,
        rift_password="pw-1",
    )
    monkeypatch.setattr(async_mod, "async_iter_rift_exec", rift)
    with pytest.raises(RiftExecAuthRejected, match="bad password"):
        [
            chunk
            async for chunk in client.exec_command_stream(
                "sb-0123456789ab", "echo hi"
            )
        ]
    assert "sb-0123456789ab" not in client._rift_detail_cache


def test_auth_rejected_retries_once_with_fresh_credentials(monkeypatch):
    calls = {"rift": 0, "detail": 0}

    def rift(**kwargs):
        calls["rift"] += 1
        if calls["rift"] == 1:
            raise RiftExecAuthRejected("rotated")
        yield from _chunks()

    def get_sandbox(sandbox_id):
        calls["detail"] += 1
        return SimpleNamespace(
            id=sandbox_id,
            status="Running",
            rift_enabled=True,
            rift_password=f"pw-{calls['detail']}",
        )

    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    chunks = _collect(_sync_client(get_sandbox=get_sandbox))

    assert [c.type for c in chunks] == ["stdout", "exit"]
    assert calls == {"rift": 2, "detail": 2}


def test_missing_password_detail_is_not_cached_so_recovery_refetches(monkeypatch):
    """非 Running 时 middleware 不下发密码：失败一次后不缓存，恢复后重新取到密码。"""
    calls = {"detail": 0}

    def get_sandbox(sandbox_id):
        calls["detail"] += 1
        password = None if calls["detail"] == 1 else "pw-ready"
        return SimpleNamespace(
            id=sandbox_id,
            status="Running",
            rift_enabled=True,
            rift_password=password,
        )

    def rift(**kwargs):
        assert kwargs["credential"] == "pw-ready"
        yield from _chunks()

    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    client = _sync_client(get_sandbox=get_sandbox)
    with pytest.raises(RiftExecUnavailable, match="no_rift_credential"):
        _collect(client)
    assert "sb-0123456789ab" not in client._rift_detail_cache

    chunks = _collect(client)
    assert [c.type for c in chunks] == ["stdout", "exit"]
    assert calls["detail"] == 2


@pytest.mark.asyncio
async def test_async_auth_rejected_retries_once(monkeypatch):
    calls = {"rift": 0}

    async def rift(**kwargs):
        calls["rift"] += 1
        if calls["rift"] == 1:
            raise RiftExecAuthRejected("rotated")
        for chunk in _chunks():
            yield chunk

    monkeypatch.setattr(async_mod, "async_iter_rift_exec", rift)
    chunks = [
        chunk
        async for chunk in _async_client().exec_command_stream(
            "sb-0123456789ab", "echo hi"
        )
    ]

    assert [c.type for c in chunks] == ["stdout", "exit"]
    assert calls["rift"] == 2


@pytest.mark.asyncio
async def test_async_missing_password_detail_is_not_cached(monkeypatch):
    """异步客户端同样不缓存无密码 detail，恢复 Running 后能重新取到密码。"""
    calls = {"detail": 0}

    async def get_sandbox(sandbox_id):
        calls["detail"] += 1
        password = None if calls["detail"] == 1 else "pw-ready"
        return SimpleNamespace(
            id=sandbox_id,
            status="Running",
            rift_enabled=True,
            rift_password=password,
        )

    async def rift(**kwargs):
        assert kwargs["credential"] == "pw-ready"
        for chunk in _chunks():
            yield chunk

    monkeypatch.setattr(async_mod, "async_iter_rift_exec", rift)
    client = _async_client()
    client.get_sandbox = get_sandbox
    with pytest.raises(RiftExecUnavailable, match="no_rift_credential"):
        [
            chunk
            async for chunk in client.exec_command_stream(
                "sb-0123456789ab", "echo hi"
            )
        ]
    assert "sb-0123456789ab" not in client._rift_detail_cache

    chunks = [
        chunk
        async for chunk in client.exec_command_stream(
            "sb-0123456789ab", "echo hi"
        )
    ]
    assert [c.type for c in chunks] == ["stdout", "exit"]
    assert calls["detail"] == 2


def test_missing_rift_gateway_is_reported_as_exec_unavailable(monkeypatch):
    def boom():
        raise RuntimeError("the platform returned no rift_gateway for this cluster")

    def rift(**kwargs):
        raise AssertionError("no gateway must not call rift")
        yield  # pragma: no cover

    client = _sync_client()
    client.fetch_rift_gateway = boom
    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    with pytest.raises(RiftExecUnavailable, match="no rift_gateway"):
        _collect(client)


def test_suspended_status_rejected_before_opening_rift(monkeypatch):
    """开流前按 detail.status 拦截：Suspended 不建连、不进 rift。"""
    def rift(**kwargs):
        raise AssertionError("non-running sandbox must not call rift")
        yield  # pragma: no cover

    client = _sync_client(
        get_sandbox=lambda sandbox_id: SimpleNamespace(
            id=sandbox_id,
            status="Suspended",
            rift_enabled=True,
            rift_password="pw-1",
        )
    )
    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    with pytest.raises(RiftExecUnavailable, match="not running.*Suspended"):
        _collect(client)
    assert "sb-0123456789ab" not in client._rift_detail_cache


def test_exec_refreshes_status_without_trusting_cached_running_detail(monkeypatch):
    """每次开流前重新取状态：缓存过 Running detail 也要能发现已 Suspended。"""
    calls = {"detail": 0}

    def get_sandbox(sandbox_id):
        calls["detail"] += 1
        return SimpleNamespace(
            id=sandbox_id,
            status="Running" if calls["detail"] == 1 else "Suspended",
            rift_enabled=True,
            rift_password="pw-1",
        )

    def rift(**kwargs):
        yield from _chunks()

    client = _sync_client(get_sandbox=get_sandbox)
    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    assert [c.type for c in _collect(client)] == ["stdout", "exit"]
    with pytest.raises(RiftExecUnavailable, match="not running.*Suspended"):
        _collect(client)
    assert calls["detail"] == 2


def test_suspended_then_running_recovers_for_next_exec(monkeypatch):
    """快照恢复 Running 后下一次 exec 重新查询状态并成功。"""
    calls = {"detail": 0}

    def get_sandbox(sandbox_id):
        calls["detail"] += 1
        return SimpleNamespace(
            id=sandbox_id,
            status="Suspended" if calls["detail"] == 1 else "Running",
            rift_enabled=True,
            rift_password="pw-1",
        )

    def rift(**kwargs):
        yield from _chunks()

    client = _sync_client(get_sandbox=get_sandbox)
    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    with pytest.raises(RiftExecUnavailable, match="not running.*Suspended"):
        _collect(client)
    assert [c.type for c in _collect(client)] == ["stdout", "exit"]
    assert calls["detail"] == 2


@pytest.mark.asyncio
async def test_async_suspended_status_rejected_before_opening_rift(monkeypatch):
    async def get_sandbox(sandbox_id):
        return SimpleNamespace(
            id=sandbox_id,
            status="Suspended",
            rift_enabled=True,
            rift_password="pw-1",
        )

    async def rift(**kwargs):
        raise AssertionError("non-running sandbox must not call rift")
        yield  # pragma: no cover

    client = _async_client()
    client.get_sandbox = get_sandbox
    monkeypatch.setattr(async_mod, "async_iter_rift_exec", rift)
    with pytest.raises(RiftExecUnavailable, match="not running.*Suspended"):
        [
            chunk
            async for chunk in client.exec_command_stream(
                "sb-0123456789ab", "echo hi"
            )
        ]
