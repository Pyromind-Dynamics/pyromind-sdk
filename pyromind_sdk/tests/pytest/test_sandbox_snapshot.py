"""agent sandbox 的快照接口（SDK）。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict

import pytest

from pyromind_sdk.client.async_sandbox import AsyncSandboxClient
from pyromind_sdk.client.models import SandboxStatus, SandboxType
from pyromind_sdk.client.sandbox import SandboxClient

_TAG = {
    "metadata": {
        "name": "snap-1",
    },
    "status": {
        "snapshot": {
            "durableSnapshot": {"status": "SNAPSHOT_STORAGE_STATUS_COMPLETED"}
        },
        "actorTemplateUid": "uid-1",
    },
    "scope": "TAG_SCOPE_ATESPACE",
    "sourceActor": {"name": "actor-sb-1"},
}


def test_sandbox_status_has_suspended():
    assert SandboxStatus.SUSPENDED.value == "suspended"


def test_sync_create_snapshot_returns_suspended():
    client = SandboxClient.__new__(SandboxClient)

    def fake_post(endpoint, **kwargs):
        assert endpoint == "/sandboxes/sb-1/snapshots"
        assert kwargs.get("retry") is False
        return {
            "success": True,
            "data": {
                "sandbox_id": "sb-1",
                "sandbox_type": "agent",
                "status": "Suspended",
            },
        }

    client.post = fake_post  # type: ignore[method-assign]
    response = client.create_snapshot("sb-1")

    assert response.id == "sb-1"
    assert response.type is SandboxType.AGENT
    assert response.status == "Suspended"


def test_sync_list_and_get_snapshots():
    client = SandboxClient.__new__(SandboxClient)

    def fake_get(endpoint, **kwargs):
        if endpoint == "/sandboxes/sb-1/snapshots":
            return {"success": True, "data": {"snapshots": [_TAG]}}
        if endpoint == "/sandboxes/sb-1/snapshots/snap-1":
            return {"success": True, "data": _TAG}
        raise AssertionError(endpoint)

    client.get = fake_get  # type: ignore[method-assign]

    snapshots = client.list_snapshots("sb-1")
    assert len(snapshots) == 1
    assert snapshots[0].name == "snap-1"
    assert snapshots[0].status == "SNAPSHOT_STORAGE_STATUS_COMPLETED"
    assert snapshots[0].scope == "TAG_SCOPE_ATESPACE"
    assert snapshots[0].source_actor == "actor-sb-1"
    assert snapshots[0].actor_template_uid == "uid-1"

    snapshot = client.get_snapshot("sb-1", "snap-1")
    assert snapshot.name == "snap-1"
    assert snapshot.status == "SNAPSHOT_STORAGE_STATUS_COMPLETED"


@pytest.mark.asyncio
async def test_async_snapshot_methods():
    client = AsyncSandboxClient.__new__(AsyncSandboxClient)

    async def fake_post(endpoint, **kwargs):
        assert endpoint == "/sandboxes/sb-1/snapshots"
        assert kwargs.get("retry") is False
        return {
            "success": True,
            "data": {
                "sandbox_id": "sb-1",
                "sandbox_type": "agent",
                "status": "Suspended",
            },
        }

    async def fake_get(endpoint, **kwargs):
        if endpoint == "/sandboxes/sb-1/snapshots":
            return {"success": True, "data": {"snapshots": [_TAG]}}
        if endpoint == "/sandboxes/sb-1/snapshots/snap-1":
            return {"success": True, "data": _TAG}
        raise AssertionError(endpoint)

    client.post = fake_post  # type: ignore[method-assign]
    client.get = fake_get  # type: ignore[method-assign]

    created = await client.create_snapshot("sb-1")
    assert created.status == "Suspended"
    assert created.type is SandboxType.AGENT

    listed = await client.list_snapshots("sb-1")
    assert [s.name for s in listed] == ["snap-1"]

    one = await client.get_snapshot("sb-1", "snap-1")
    assert one.actor_template_uid == "uid-1"


def test_sync_wait_for_sandbox_status_accepts_suspended_intermediate(monkeypatch):
    client = SandboxClient.__new__(SandboxClient)
    statuses = iter(["Suspended", "Running"])
    client.get_sandbox = lambda sandbox_id: SimpleNamespace(
        status=next(statuses)
    )  # type: ignore[method-assign]
    monkeypatch.setattr("pyromind_sdk.client.sandbox.time.sleep", lambda _s: None)

    assert client.wait_for_sandbox_status("sb-1", "running", timeout=10, check_interval=1)


@pytest.mark.asyncio
async def test_async_wait_for_sandbox_status_accepts_suspended_intermediate(monkeypatch):
    client = AsyncSandboxClient.__new__(AsyncSandboxClient)
    statuses = iter(["Suspended", "Running"])

    async def fake_get(sandbox_id):
        return SimpleNamespace(status=next(statuses))

    client.get_sandbox = fake_get  # type: ignore[method-assign]
    monkeypatch.setattr(
        "pyromind_sdk.client.async_sandbox.asyncio.sleep", _noop_async
    )

    assert await client.wait_for_sandbox_status(
        "sb-1", "running", timeout=10, check_interval=1
    )


async def _noop_async(_seconds):
    return None
