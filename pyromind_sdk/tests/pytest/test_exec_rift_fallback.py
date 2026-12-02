"""SDK exec 默认 rift、静默回退 middleware 的行为契约。"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from pyromind_sdk.client import async_sandbox as async_mod
from pyromind_sdk.client import sandbox as sync_mod
from pyromind_sdk.client.async_sandbox import AsyncSandboxClient
from pyromind_sdk.client.models import SandboxExecStreamChunk
from pyromind_sdk.client.sandbox import SandboxClient
from pyromind_sdk.exec_stream import SandboxExecStreamError
from pyromind_sdk.rift.exec_stream import (
    RiftExecAuthRejected,
    RiftExecUnavailable,
)


def _exit(returncode: int = 0, channel: str = "rift", reason=None):
    return SandboxExecStreamChunk(
        type="exit",
        data="",
        returncode=returncode,
        channel=channel,
        fallback_reason=reason,
    )


def _chunks():
    return [
        SandboxExecStreamChunk(type="stdout", data=b"hi\n", channel=None),
        _exit(7),
    ]


def _sync_client(**kwargs) -> SandboxClient:
    client = SandboxClient(api_key="k", base_url="http://portal.example", cluster="c1")
    client.get_sandbox = kwargs.pop(
        "get_sandbox",
        lambda sandbox_id: SimpleNamespace(
            id=sandbox_id, rift_enabled=True, rift_password="pw-1"
        ),
    )
    return client


def _stream_with(monkeypatch, client, *, rift, middleware, gateway="gw.example:443"):
    monkeypatch.setattr(
        sync_mod,
        "fetch_exec_stream_token",
        lambda *a, **k: ("tok", "http://mw.example", gateway),
    )
    monkeypatch.setattr(sync_mod, "iter_rift_exec", rift)
    monkeypatch.setattr(sync_mod, "iter_exec_stream", middleware)
    return client


def _collect(client, **kwargs):
    return list(client.exec_command_stream("sb-0123456789ab", "echo hi", **kwargs))


def test_rift_success_does_not_touch_middleware(monkeypatch):
    calls = {"middleware": 0}

    def rift(**kwargs):
        yield from _chunks()

    def middleware(**kwargs):
        calls["middleware"] += 1
        yield _exit(channel="middleware")

    client = _stream_with(
        monkeypatch, _sync_client(), rift=rift, middleware=middleware
    )
    chunks = _collect(client)
    assert [c.type for c in chunks] == ["stdout", "exit"]
    assert chunks[-1].channel == "rift"
    assert calls["middleware"] == 0


def test_transport_failure_falls_back_silently_with_warning(monkeypatch, caplog):
    seen = {"middleware": 0}

    def rift(**kwargs):
        raise RiftExecUnavailable("rift gateway unreachable: timeout")
        yield  # pragma: no cover

    def middleware(**kwargs):
        seen["middleware"] += 1
        yield from _chunks()

    client = _stream_with(
        monkeypatch, _sync_client(), rift=rift, middleware=middleware
    )
    with caplog.at_level(logging.WARNING, logger="pyromind_sdk.client.exec"):
        chunks = _collect(client)

    assert seen["middleware"] == 1
    assert chunks[-1].channel == "middleware"
    assert "timeout" in chunks[-1].fallback_reason
    assert not any(c.type not in {"stdout", "stderr", "exit"} for c in chunks)
    assert any(
        "sandbox exec fallback" in rec.message
        and "sb-0123456789ab" in rec.getMessage()
        for rec in caplog.records
    )


def test_auth_rejected_refetches_password_once_then_succeeds(monkeypatch):
    passwords: list[str] = []

    def rift(**kwargs):
        passwords.append(kwargs["credential"])
        if len(passwords) == 1:
            raise RiftExecAuthRejected("bad password")
        yield from _chunks()

    def middleware(**kwargs):
        raise AssertionError("auth retry succeeded, must not fall back")
        yield  # pragma: no cover

    state = {"pw": "pw-1"}

    def get_sandbox(sandbox_id):
        return SimpleNamespace(
            id=sandbox_id, rift_enabled=True, rift_password=state["pw"]
        )

    client = _sync_client(get_sandbox=get_sandbox)
    client._rift_detail_cache["sb-0123456789ab"] = get_sandbox("sb-0123456789ab")
    state["pw"] = "pw-2"

    _stream_with(monkeypatch, client, rift=rift, middleware=middleware)
    chunks = _collect(client)
    assert chunks[-1].channel == "rift"
    assert passwords == ["pw-1", "pw-2"]


def test_auth_rejected_twice_falls_back(monkeypatch, caplog):
    def rift(**kwargs):
        raise RiftExecAuthRejected("bad password")
        yield  # pragma: no cover

    def middleware(**kwargs):
        yield from _chunks()

    client = _stream_with(
        monkeypatch, _sync_client(), rift=rift, middleware=middleware
    )
    with caplog.at_level(logging.WARNING, logger="pyromind_sdk.client.exec"):
        chunks = _collect(client)
    assert chunks[-1].channel == "middleware"
    assert "bad password" in chunks[-1].fallback_reason


def test_legacy_sandbox_falls_back(monkeypatch):
    def rift(**kwargs):
        raise AssertionError("legacy sandbox must not try rift")
        yield  # pragma: no cover

    def middleware(**kwargs):
        yield from _chunks()

    client = _sync_client(
        get_sandbox=lambda sandbox_id: SimpleNamespace(
            id=sandbox_id, rift_enabled=False, rift_password=None
        )
    )
    _stream_with(monkeypatch, client, rift=rift, middleware=middleware)
    chunks = _collect(client)
    assert chunks[-1].channel == "middleware"
    assert chunks[-1].fallback_reason == "legacy_sandbox"


def test_missing_gateway_falls_back(monkeypatch):
    def middleware(**kwargs):
        yield from _chunks()

    client = _stream_with(
        monkeypatch,
        _sync_client(),
        rift=lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("no gateway, must not call rift")
        ),
        middleware=middleware,
        gateway="",
    )
    chunks = _collect(client)
    assert chunks[-1].fallback_reason == "gateway_not_configured"


def test_credential_lookup_failure_falls_back(monkeypatch):
    def boom(sandbox_id):
        raise RuntimeError("portal 500")

    def middleware(**kwargs):
        yield from _chunks()

    client = _stream_with(
        monkeypatch,
        _sync_client(get_sandbox=boom),
        rift=lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("no credentials, must not call rift")
        ),
        middleware=middleware,
    )
    chunks = _collect(client)
    assert chunks[-1].fallback_reason == "credential_lookup_failed: RuntimeError"


def test_post_start_failure_does_not_fall_back(monkeypatch):
    def rift(**kwargs):
        raise SandboxExecStreamError("rift exec stream lost")
        yield  # pragma: no cover

    def middleware(**kwargs):
        raise AssertionError("started exec must never be re-run on middleware")
        yield  # pragma: no cover

    client = _stream_with(
        monkeypatch, _sync_client(), rift=rift, middleware=middleware
    )
    with pytest.raises(SandboxExecStreamError):
        _collect(client)


def test_middleware_only_skips_rift_and_warning(monkeypatch, caplog):
    def middleware(**kwargs):
        yield from _chunks()

    client = _stream_with(
        monkeypatch,
        _sync_client(),
        rift=lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("use_rift=False must not call rift")
        ),
        middleware=middleware,
    )
    with caplog.at_level(logging.WARNING, logger="pyromind_sdk.client.exec"):
        chunks = _collect(client, use_rift=False)
    assert chunks[-1].channel == "middleware"
    assert chunks[-1].fallback_reason == ""
    assert not caplog.records


def test_platform_gateway_wins_over_docker_rt_env(monkeypatch):
    monkeypatch.setenv("DOCKER_RT_RIFT_GATEWAY", "localhost:18080")
    client = _sync_client()
    target, reason = client._rift_exec_target("sb-0123456789ab", "gw.example:443")
    assert reason == ""
    assert target is not None
    assert target[0].gateway == "gw.example:443"


@pytest.mark.asyncio
async def test_async_transport_failure_falls_back(monkeypatch, caplog):
    async def rift(**kwargs):
        raise RiftExecUnavailable("rift gateway unreachable: reset")
        yield  # pragma: no cover

    async def middleware(**kwargs):
        for chunk in _chunks():
            yield chunk

    async def fetch(*a, **k):
        return "tok", "http://mw.example", "gw.example:443"

    client = AsyncSandboxClient(
        api_key="k", base_url="http://portal.example", cluster="c1"
    )

    async def get_sandbox(sandbox_id):
        return SimpleNamespace(
            id=sandbox_id, rift_enabled=True, rift_password="pw-1"
        )

    client.get_sandbox = get_sandbox
    monkeypatch.setattr(async_mod, "async_fetch_exec_stream_token", fetch)
    monkeypatch.setattr(async_mod, "async_iter_rift_exec", rift)
    monkeypatch.setattr(async_mod, "iter_exec_stream_async", middleware)

    with caplog.at_level(logging.WARNING, logger="pyromind_sdk.client.exec"):
        chunks = [
            chunk
            async for chunk in client.exec_command_stream("sb-0123456789ab", "echo hi")
        ]

    assert chunks[-1].channel == "middleware"
    assert "reset" in chunks[-1].fallback_reason
    assert any("sandbox exec fallback" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_async_rift_success(monkeypatch):
    async def rift(**kwargs):
        for chunk in _chunks():
            yield chunk

    async def middleware(**kwargs):
        raise AssertionError("must not fall back")
        yield  # pragma: no cover

    async def fetch(*a, **k):
        return "tok", "http://mw.example", "gw.example:443"

    client = AsyncSandboxClient(
        api_key="k", base_url="http://portal.example", cluster="c1"
    )

    async def get_sandbox(sandbox_id):
        return SimpleNamespace(
            id=sandbox_id, rift_enabled=True, rift_password="pw-1"
        )

    client.get_sandbox = get_sandbox
    monkeypatch.setattr(async_mod, "async_fetch_exec_stream_token", fetch)
    monkeypatch.setattr(async_mod, "async_iter_rift_exec", rift)
    monkeypatch.setattr(async_mod, "iter_exec_stream_async", middleware)

    chunks = [
        chunk async for chunk in client.exec_command_stream("sb-0123456789ab", "echo hi")
    ]
    assert chunks[-1].channel == "rift"
