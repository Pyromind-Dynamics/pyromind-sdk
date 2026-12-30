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
    client._rift_detail_cache = {}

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
    client._rift_detail_cache = {}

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


def test_sync_create_snapshot_sends_tag_scope_and_resume_after():
    client = SandboxClient.__new__(SandboxClient)
    client._rift_detail_cache = {}
    captured = {}

    def fake_post(endpoint, **kwargs):
        captured.update(endpoint=endpoint, **kwargs)
        return {
            "success": True,
            "data": {"sandbox_id": "sb-1", "sandbox_type": "agent", "status": "Suspended"},
        }

    client.post = fake_post  # type: ignore[method-assign]
    client.create_snapshot("sb-1", tag_name="cp-1", scope="atespace", resume_after=False)

    assert captured["endpoint"] == "/sandboxes/sb-1/snapshots"
    assert captured["retry"] is False
    assert captured["json_data"] == {
        "tag_name": "cp-1",
        "scope": "atespace",
        "resume_after_snapshot": False,
    }


def test_sync_resume_with_snapshot_tag_and_user_scope_list_and_delete():
    client = SandboxClient.__new__(SandboxClient)
    client._rift_detail_cache = {"sb-1": object()}
    calls = []

    def fake_post(endpoint, **kwargs):
        calls.append(("POST", endpoint, kwargs))
        return {
            "success": True,
            "data": {
                "sandbox_id": "sb-1",
                "sandbox_type": "agent",
                "status": "Pending",
            },
        }

    def fake_get(endpoint, **kwargs):
        assert endpoint == "/sandboxes/snapshots"
        return {"success": True, "data": {"snapshots": [_TAG]}}

    def fake_request(method, endpoint, **kwargs):
        calls.append((method, endpoint, kwargs))
        return {"success": True}

    client.post = fake_post  # type: ignore[method-assign]
    client.get = fake_get  # type: ignore[method-assign]
    client._request = fake_request  # type: ignore[method-assign]

    resumed = client.resume("sb-1", snapshot_tag="cp-1")
    assert resumed.status == "Pending"
    assert "sb-1" not in client._rift_detail_cache
    assert calls[0][0] == "POST"
    assert calls[0][1] == "/sandboxes/sb-1/resume"
    assert calls[0][2]["json_data"] == {"snapshot_tag": "cp-1"}

    snaps = client.list_snapshots()
    assert [s.name for s in snaps] == ["snap-1"]

    assert client.delete_snapshot("cp-1") is True
    assert calls[-1][0] == "DELETE"
    assert calls[-1][1] == "/sandboxes/snapshots/cp-1"


@pytest.mark.asyncio
async def test_async_snapshot_payload_resume_and_delete():
    client = AsyncSandboxClient.__new__(AsyncSandboxClient)
    client._rift_detail_cache = {}
    calls = []

    async def fake_post(endpoint, **kwargs):
        calls.append(("POST", endpoint, kwargs))
        return {
            "success": True,
            "data": {
                "sandbox_id": "sb-1",
                "sandbox_type": "agent",
                "status": "Pending",
            },
        }

    async def fake_get(endpoint, **kwargs):
        assert endpoint == "/sandboxes/snapshots"
        return {"success": True, "data": {"snapshots": [_TAG]}}

    async def fake_request(method, endpoint, **kwargs):
        calls.append((method, endpoint, kwargs))
        return {"success": True}

    client.post = fake_post  # type: ignore[method-assign]
    client.get = fake_get  # type: ignore[method-assign]
    client._request = fake_request  # type: ignore[method-assign]

    await client.create_snapshot("sb-1", tag_name="cp-1", resume_after=False)
    assert calls[0][1] == "/sandboxes/sb-1/snapshots"
    assert calls[0][2]["json_data"]["tag_name"] == "cp-1"
    assert calls[0][2]["json_data"]["resume_after_snapshot"] is False

    await client.resume("sb-1", snapshot_tag="cp-1")
    assert calls[1][1] == "/sandboxes/sb-1/resume"
    assert calls[1][2]["json_data"] == {"snapshot_tag": "cp-1"}

    listed = await client.list_snapshots()
    assert [s.name for s in listed] == ["snap-1"]

    assert await client.delete_snapshot("cp-1") is True
    assert calls[-1][0] == "DELETE"
    assert calls[-1][1] == "/sandboxes/snapshots/cp-1"


def test_sync_resume_blank_snapshot_tag_is_not_sent():
    client = SandboxClient.__new__(SandboxClient)
    client._rift_detail_cache = {}
    calls = []

    def fake_post(endpoint, **kwargs):
        calls.append((endpoint, kwargs))
        return {
            "success": True,
            "data": {
                "sandbox_id": "sb-1",
                "sandbox_type": "agent",
                "status": "Pending",
            },
        }

    client.post = fake_post  # type: ignore[method-assign]
    client.resume("sb-1", snapshot_tag="  ")

    assert calls[0][0] == "/sandboxes/sb-1/resume"
    assert "json_data" not in calls[0][1]


@pytest.mark.asyncio
async def test_async_resume_blank_snapshot_tag_is_not_sent():
    client = AsyncSandboxClient.__new__(AsyncSandboxClient)
    client._rift_detail_cache = {}
    calls = []

    async def fake_post(endpoint, **kwargs):
        calls.append((endpoint, kwargs))
        return {
            "success": True,
            "data": {
                "sandbox_id": "sb-1",
                "sandbox_type": "agent",
                "status": "Pending",
            },
        }

    client.post = fake_post  # type: ignore[method-assign]
    await client.resume("sb-1", snapshot_tag="  ")

    assert calls[0][0] == "/sandboxes/sb-1/resume"
    assert "json_data" not in calls[0][1]
