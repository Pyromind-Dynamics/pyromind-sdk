"""rift exec 适配层：only pre-start failures are fallback-eligible."""

from __future__ import annotations

import asyncio
import json

import pytest

from pyromind_sdk.exec_stream import SandboxExecStreamError
from pyromind_sdk.rift import exec_stream as mod
from pyromind_sdk.rift.config import load_rift_config
from pyromind_sdk.rift.errors import (
    RiftPermissionDenied,
    RiftUnauthenticated,
    RiftUnavailable,
)
from pyromind_sdk.rift.pb import rift_pb2
from pyromind_sdk.rift.exec_stream import (
    RiftExecAuthRejected,
    RiftExecUnavailable,
    async_iter_rift_exec,
)


class _Session:
    def __init__(self, frames):
        self._frames = frames
        self.canceled = False

    async def frames(self):
        for item in self._frames:
            if isinstance(item, BaseException):
                raise item
            yield item

    async def cancel(self):
        self.canceled = True


class _Client:
    def __init__(self, *, open_error=None, frames=()):
        self._open_error = open_error
        self._frames = frames
        self.closed = False
        self.opened_with = None

    async def open_exec(self, argv, **kwargs):
        self.opened_with = (list(argv), kwargs)
        if self._open_error is not None:
            raise self._open_error
        return _Session(self._frames)

    async def close(self):
        self.closed = True


def _run(monkeypatch, client):
    monkeypatch.setattr(mod, "RiftWsClient", lambda *a, **k: client)

    async def collect():
        return [
            chunk
            async for chunk in async_iter_rift_exec(
                cfg=load_rift_config("gw.example:443"),
                credential="pw",
                sandbox_id="sb-0123456789ab",
                command="echo hi",
            )
        ]

    return collect


@pytest.mark.asyncio
async def test_auth_rejection_is_fallback_eligible(monkeypatch):
    client = _Client(open_error=RiftUnauthenticated("bad password"))
    with pytest.raises(RiftExecAuthRejected):
        await _run(monkeypatch, client)()
    assert client.closed


@pytest.mark.asyncio
async def test_permission_denied_is_fallback_eligible(monkeypatch):
    client = _Client(open_error=RiftPermissionDenied("not your sandbox"))
    with pytest.raises(RiftExecAuthRejected):
        await _run(monkeypatch, client)()


@pytest.mark.asyncio
async def test_transport_error_is_fallback_eligible(monkeypatch):
    client = _Client(open_error=RiftUnavailable("gateway timeout"))
    with pytest.raises(RiftExecUnavailable):
        await _run(monkeypatch, client)()


@pytest.mark.asyncio
async def test_stream_frames_map_to_chunks(monkeypatch):
    frames = [
        rift_pb2.ExecFrame(stdout=b"out\n"),
        rift_pb2.ExecFrame(stderr=b"err\n"),
        rift_pb2.ExecFrame(exit=rift_pb2.ExecExit(code=5)),
    ]
    client = _Client(frames=frames)
    chunks = await _run(monkeypatch, client)()

    assert [c.type for c in chunks] == ["stdout", "stderr", "exit"]
    assert chunks[0].data == b"out\n"
    assert chunks[1].data == b"err\n"
    assert chunks[2].returncode == 5
    assert all(c.channel == "rift" for c in chunks)
    argv, kwargs = client.opened_with
    assert argv == ["/bin/sh", "-c", "echo hi"]
    assert kwargs["stdin"] is False


@pytest.mark.asyncio
async def test_stream_failure_after_open_is_not_fallback_eligible(monkeypatch):
    client = _Client(frames=[RiftUnavailable("stream lost")])
    with pytest.raises(SandboxExecStreamError):
        await _run(monkeypatch, client)()


@pytest.mark.asyncio
async def test_missing_exit_frame_is_an_error(monkeypatch):
    client = _Client(frames=[rift_pb2.ExecFrame(stdout=b"partial")])
    with pytest.raises(SandboxExecStreamError):
        await _run(monkeypatch, client)()


@pytest.mark.asyncio
async def test_connect_timeout_limits_open_phase(monkeypatch):
    recorded = {}

    class _HangingClient:
        async def open_exec(self, argv, **kwargs):
            recorded.update(kwargs)
            raise RiftUnavailable("the gateway did not answer the tunnel handshake")

        async def close(self):
            pass

    monkeypatch.setattr(mod, "RiftWsClient", lambda *a, **k: _HangingClient())
    with pytest.raises(RiftExecUnavailable, match="handshake"):
        [
            chunk
            async for chunk in async_iter_rift_exec(
                cfg=load_rift_config("gw.example:443"),
                credential="pw",
                sandbox_id="sb-0123456789ab",
                command="echo hi",
                connect_timeout=0.05,
            )
        ]
    assert recorded["handshake_timeout"] == 0.05


@pytest.mark.asyncio
async def test_connect_timeout_does_not_limit_command_runtime(monkeypatch):
    class _SlowSession:
        async def frames(self):
            await asyncio.sleep(0.15)
            yield rift_pb2.ExecFrame(exit=rift_pb2.ExecExit(code=0))

        async def cancel(self):
            pass

    class _FastOpenClient:
        async def open_exec(self, argv, **kwargs):
            return _SlowSession()

        async def close(self):
            pass

    monkeypatch.setattr(mod, "RiftWsClient", lambda *a, **k: _FastOpenClient())
    chunks = [
        chunk
        async for chunk in async_iter_rift_exec(
            cfg=load_rift_config("gw.example:443"),
            credential="pw",
            sandbox_id="sb-0123456789ab",
            command="echo hi",
            connect_timeout=0.03,
        )
    ]
    assert [c.type for c in chunks] == ["exit"]
