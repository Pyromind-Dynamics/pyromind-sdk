from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from .helpers import FakeKubeEnv


def _agent_env(pod_name: str = "sb-agent") -> FakeKubeEnv:
    env = FakeKubeEnv(pod_name=pod_name)
    env.sandbox_type = "agent"
    env.sandbox_id = pod_name
    env.sandbox_status = "Running"
    env._client = MagicMock()
    env._client.create_snapshot = AsyncMock(
        return_value=SimpleNamespace(status="Suspended")
    )
    env._client.list_snapshots = AsyncMock(
        return_value=[SimpleNamespace(name="cp-1"), SimpleNamespace(name="cp-2")]
    )
    env._client.delete_snapshot = AsyncMock(return_value=True)
    return env


@pytest.fixture(autouse=True)
def _stub_workspace(monkeypatch):
    from ..backend import context_staging

    monkeypatch.setattr(
        context_staging, "list_workspace_images", lambda *args, **kwargs: []
    )


async def _create_and_start_agent(client, monkeypatch, *, name: str, env: FakeKubeEnv):
    from .. import aio_server as mod

    monkeypatch.setattr(mod, "start_kube_environment", lambda **kw: env)

    resp = await client.post(
        f"/containers/create?name={name}",
        json={
            "Image": "ubuntu:22.04",
            "Cmd": ["sleep", "2h"],
            "Labels": {"sandbox-type": "agent"},
        },
    )
    assert resp.status == 201, await resp.text()
    cid = (await resp.json())["Id"]
    start = await client.post(f"/containers/{cid}/start")
    assert start.status == 204, await start.text()
    return cid


@pytest.mark.asyncio
async def test_ping_and_version_advertise_experimental(aiohttp_client):
    from ..aio_server import create_aio_app

    app = create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)

    ping = await client.get("/_ping")
    assert ping.headers["Docker-Experimental"] == "true"

    version = await client.get("/version")
    assert version.headers["Docker-Experimental"] == "true"
    payload = await version.json()
    assert payload["Components"][0]["Details"]["Experimental"] == "true"


@pytest.mark.asyncio
async def test_checkpoint_create_exit_true_stops_container(
    aiohttp_client, monkeypatch
):
    from .. import aio_server as mod
    from ..backend.store import ContainerState

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    env = _agent_env()

    async def resume_after_stop(sandbox_id, **kwargs):
        env._phase = "Succeeded"
        env.sandbox_status = "Stopped"
        return SimpleNamespace(status="Suspended")

    env._client.create_snapshot.side_effect = resume_after_stop
    cid = await _create_and_start_agent(client, monkeypatch, name="agent-cp1", env=env)

    resp = await client.post(
        f"/containers/{cid}/checkpoints",
        json={"CheckpointID": "cp-1", "CheckpointDir": "", "Exit": True},
    )

    assert resp.status == 201, await resp.text()
    env._client.create_snapshot.assert_awaited_once_with(
        "sb-agent", tag_name="cp-1", resume_after=False
    )
    record = app["store"].get(cid)
    assert record.state == ContainerState.EXITED
    assert record.finished_at is not None


@pytest.mark.asyncio
async def test_checkpoint_create_exit_false_keeps_running(
    aiohttp_client, monkeypatch
):
    from .. import aio_server as mod
    from ..backend.store import ContainerState

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    env = _agent_env()
    cid = await _create_and_start_agent(client, monkeypatch, name="agent-cp2", env=env)

    resp = await client.post(
        f"/containers/{cid}/checkpoints",
        json={"CheckpointID": "cp-2", "CheckpointDir": "", "Exit": False},
    )

    assert resp.status == 201, await resp.text()
    env._client.create_snapshot.assert_awaited_once_with(
        "sb-agent", tag_name="cp-2", resume_after=True
    )
    record = app["store"].get(cid)
    assert record.state == ContainerState.RUNNING


@pytest.mark.asyncio
async def test_checkpoint_rejects_non_agent_and_invalid_inputs(
    aiohttp_client, monkeypatch
):
    from .. import aio_server as mod

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    custom = FakeKubeEnv(pod_name="sb-custom")
    monkeypatch.setattr(mod, "start_kube_environment", lambda **kw: custom)
    created = await client.post(
        "/containers/create?name=custom-cp",
        json={"Image": "ubuntu:22.04", "Cmd": ["sleep", "2h"]},
    )
    custom_cid = (await created.json())["Id"]
    assert (await client.post(f"/containers/{custom_cid}/start")).status == 204

    assert (
        await client.post(
            f"/containers/{custom_cid}/checkpoints",
            json={"CheckpointID": "cp", "Exit": True},
        )
    ).status == 400
    assert (await client.get(f"/containers/{custom_cid}/checkpoints")).status == 400
    assert (
        await client.delete(f"/containers/{custom_cid}/checkpoints/cp")
    ).status == 400
    assert (
        await client.post(f"/containers/{custom_cid}/start?checkpoint=cp")
    ).status == 400

    env = _agent_env(pod_name="sb-agent-bad")
    agent_cid = await _create_and_start_agent(
        client, monkeypatch, name="agent-bad", env=env
    )
    assert (
        await client.post(
            f"/containers/{agent_cid}/checkpoints",
            json={"CheckpointID": "cp", "CheckpointDir": "/tmp/ckpt", "Exit": True},
        )
    ).status == 400
    assert (
        await client.post(
            f"/containers/{agent_cid}/checkpoints",
            json={"CheckpointDir": "", "Exit": True},
        )
    ).status == 400
    assert (
        await client.post(f"/containers/{agent_cid}/start?checkpoint=cp")
    ).status == 409


@pytest.mark.asyncio
async def test_checkpoint_dir_query_rejected_on_start_list_delete(
    aiohttp_client, monkeypatch
):
    """start/ls/rm 带目录参数一律 400，且不得作用到平台快照。"""
    from .. import aio_server as mod

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    env = _agent_env(pod_name="sb-agent-dir")
    cid = await _create_and_start_agent(
        client, monkeypatch, name="agent-dir", env=env
    )

    for method, path in (
        ("post", f"/containers/{cid}/start?checkpoint=cp-1&checkpoint-dir=%2Ftmp%2Fckpt"),
        ("post", f"/containers/{cid}/start?checkpoint=cp-1&dir=%2Ftmp%2Fckpt"),
        ("get", f"/containers/{cid}/checkpoints?dir=%2Ftmp%2Fckpt"),
        ("get", f"/containers/{cid}/checkpoints?checkpoint-dir=%2Ftmp%2Fckpt"),
        ("delete", f"/containers/{cid}/checkpoints/cp-1?dir=%2Ftmp%2Fckpt"),
        ("delete", f"/containers/{cid}/checkpoints/cp-1?checkpoint-dir=%2Ftmp%2Fckpt"),
    ):
        resp = await getattr(client, method)(path)
        assert resp.status == 400, f"{method} {path}: {await resp.text()}"
        assert "CheckpointDir" in (await resp.json())["message"]

    env._client.create_snapshot.assert_not_awaited()
    env._client.list_snapshots.assert_not_awaited()
    env._client.delete_snapshot.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkpoint_list_and_delete(aiohttp_client, monkeypatch):
    from .. import aio_server as mod

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    env = _agent_env(pod_name="sb-agent-list")
    cid = await _create_and_start_agent(
        client, monkeypatch, name="agent-list", env=env
    )

    listed = await client.get(f"/containers/{cid}/checkpoints")
    assert listed.status == 200
    assert await listed.json() == [{"Name": "cp-1"}, {"Name": "cp-2"}]
    env._client.list_snapshots.assert_awaited_once_with("sb-agent-list")

    record = app["store"].get(cid)
    record.snapshot_tag = "cp-1"
    env.snapshot_tag = "cp-1"
    deleted = await client.delete(f"/containers/{cid}/checkpoints/cp-1")
    assert deleted.status == 204
    env._client.delete_snapshot.assert_awaited_once_with("cp-1")
    assert record.snapshot_tag is None
    assert env.snapshot_tag is None

    env._client.delete_snapshot.return_value = False
    missing = await client.delete(f"/containers/{cid}/checkpoints/cp-x")
    assert missing.status == 404


@pytest.mark.asyncio
async def test_ps_lists_both_types_and_exec_works_for_each(
    aiohttp_client, monkeypatch
):
    from .. import aio_server as mod

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    custom_env = FakeKubeEnv(pod_name="sb-custom-ps")
    agent_env = _agent_env(pod_name="sb-agent-ps")
    envs = [custom_env, agent_env]
    monkeypatch.setattr(mod, "start_kube_environment", lambda **kw: envs.pop(0))

    custom_create = await client.post(
        "/containers/create?name=custom-ps",
        json={"Image": "ubuntu:22.04", "Cmd": ["sleep", "2h"]},
    )
    custom_cid = (await custom_create.json())["Id"]
    agent_create = await client.post(
        "/containers/create?name=agent-ps",
        json={
            "Image": "ubuntu:22.04",
            "Cmd": ["sleep", "2h"],
            "Labels": {"sandbox-type": "agent"},
        },
    )
    agent_cid = (await agent_create.json())["Id"]
    assert (await client.post(f"/containers/{custom_cid}/start")).status == 204
    assert (await client.post(f"/containers/{agent_cid}/start")).status == 204

    items = await (await client.get("/containers/json")).json()
    by_name = {item["Names"][0]: item for item in items}
    assert by_name["/custom-ps"]["Labels"]["sandbox-type"] == "custom"
    assert by_name["/agent-ps"]["Labels"]["sandbox-type"] == "agent"

    for cid, env in ((custom_cid, custom_env), (agent_cid, agent_env)):
        created = await client.post(
            f"/containers/{cid}/exec",
            json={"Cmd": ["echo", "hi"], "AttachStdout": False},
        )
        assert created.status == 200, await created.text()
        eid = (await created.json())["Id"]
        started = await client.post(
            f"/exec/{eid}/start", json={"Detach": True, "Tty": False}
        )
        assert started.status == 200, await started.text()
        for _ in range(100):
            if getattr(env, "last_execute", None) is not None:
                break
            await asyncio.sleep(0.02)
        assert env.last_execute["action"]["command"] == ["echo", "hi"]


@pytest.mark.asyncio
async def test_start_with_checkpoint_created_and_exited(aiohttp_client, monkeypatch):
    from .. import aio_server as mod
    from ..backend.store import ContainerState

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    env = _agent_env(pod_name="sb-agent-start")
    captured = {}

    def fake_start_env(**kwargs):
        captured.update(kwargs)
        return env

    monkeypatch.setattr(mod, "start_kube_environment", fake_start_env)
    created = await client.post(
        "/containers/create?name=agent-start",
        json={
            "Image": "ubuntu:22.04",
            "Labels": {"sandbox-type": "agent"},
        },
    )
    cid = (await created.json())["Id"]

    started = await client.post(f"/containers/{cid}/start?checkpoint=cp-1")
    assert started.status == 204, await started.text()
    assert captured["snapshot_tag"] == "cp-1"
    assert captured["sandbox_type"] == "agent"

    # Stop → EXITED with adapter kept, then start --checkpoint resumes from tag.
    def fake_stop():
        env.sandbox_status = "Stopped"
        env._phase = "Succeeded"

    env.stop = fake_stop
    stopped = await client.post(f"/containers/{cid}/stop")
    assert stopped.status == 204
    record = app["store"].get(cid)
    assert record.state == ContainerState.EXITED
    record.kube_env = env

    resumed = await client.post(f"/containers/{cid}/start?checkpoint=cp-2")
    assert resumed.status == 204, await resumed.text()
    assert env.resumed is True
    assert env.snapshot_tag == "cp-2"


def test_adapter_create_snapshot_start_and_type_resolution():
    from pyromind_sdk.client.models import (
        SandboxResponse,
        SandboxStartType,
        SandboxType,
    )
    from ..backend.pyromind_sdk_env import (
        PyromindSDK,
        resolve_docker_rt_sandbox_type,
    )

    assert resolve_docker_rt_sandbox_type({"sandbox-type": "agent"}) == "agent"
    assert resolve_docker_rt_sandbox_type({"sandbox-type": "custom"}) == "custom"
    assert resolve_docker_rt_sandbox_type({}) == "custom"
    with pytest.raises(ValueError):
        resolve_docker_rt_sandbox_type({"sandbox-type": "substrate"})

    fake_client = MagicMock()
    fake_client.create = AsyncMock(
        return_value=SandboxResponse(
            id="sb-new",
            name="from-snap",
            type=SandboxType.AGENT,
            status="Pending",
            image="ubuntu:22.04",
        )
    )
    with pytest.raises(ValueError, match="-v/--volume"):
        asyncio.run(
            PyromindSDK.create(
                image="ubuntu:22.04",
                name="from-snap",
                sandbox_type="agent",
                snapshot_tag="cp-1",
                binds=["/workspace:/data"],
                client=fake_client,
            )
        )
    adapter = asyncio.run(
        PyromindSDK.create(
            image="ubuntu:22.04",
            name="from-snap",
            sandbox_type="agent",
            snapshot_tag="cp-1",
            client=fake_client,
        )
    )
    request = fake_client.create.call_args.args[0]
    assert request.sandbox_type is SandboxType.AGENT
    assert request.start_type is SandboxStartType.SNAPSHOT
    assert request.snapshot_tag == "cp-1"
    assert request.volume_mounts is None
    assert request.port_mappings is None
    assert adapter.sandbox_id == "sb-new"


@pytest.mark.asyncio
async def test_checkpoint_start_rejects_conflicting_create_options(
    aiohttp_client, monkeypatch
):
    from .. import aio_server as mod

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    env = _agent_env(pod_name="sb-agent-conflict")

    def fail_start(**kwargs):
        raise AssertionError("conflicting create options must not start a sandbox")

    monkeypatch.setattr(mod, "start_kube_environment", fail_start)
    created = await client.post(
        "/containers/create?name=agent-conflict",
        json={
            "Image": "ubuntu:22.04",
            "Env": ["A=1"],
            "Cmd": ["sleep", "2h"],
            "Entrypoint": ["/bin/sh"],
            "HostConfig": {"Binds": ["/workspace:/data"]},
            "Labels": {"sandbox-type": "agent"},
        },
    )
    assert created.status == 201, await created.text()
    cid = (await created.json())["Id"]

    started = await client.post(f"/containers/{cid}/start?checkpoint=cp-1")
    assert started.status == 400, await started.text()
    message = (await started.json())["message"]
    for flag in ("-e/--env", "command", "--entrypoint", "-v/--volume"):
        assert flag in message
    assert env._client.create_snapshot.await_count == 0


def test_snapshot_start_conflicts_cover_all_options():
    from ..aio_server import _snapshot_start_conflicts

    record = SimpleNamespace(
        env={"A": "1"},
        cmd=["true"],
        entrypoint=["/bin/sh"],
        binds=["/a:/b"],
        mounts=[],
        port_bindings={"80/tcp": []},
        exposed_ports={},
        publish_all_ports=True,
    )
    assert _snapshot_start_conflicts(record) == [
        "-e/--env",
        "command",
        "--entrypoint",
        "-v/--volume",
        "-p/--publish",
    ]


def test_adapter_create_snapshot_updates_snapshot_tag():
    from ..backend.pyromind_sdk_env import PyromindSDK
    from pyromind_sdk.client.models import SandboxResponse, SandboxType

    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-1"
    adapter.sandbox_status = "Running"
    adapter.snapshot_tag = None
    fake_client = MagicMock()
    fake_client.create_snapshot = AsyncMock(
        return_value=SandboxResponse(
            id="sb-1",
            name="n",
            type=SandboxType.AGENT,
            status="Suspended",
        )
    )
    adapter._client = fake_client

    asyncio.run(adapter.create_snapshot("cp-9", resume_after=False))

    assert adapter.snapshot_tag == "cp-9"


def test_adapter_resume_passes_snapshot_tag():
    from ..backend.pyromind_sdk_env import PyromindSDK
    from pyromind_sdk.client.models import SandboxResponse, SandboxType

    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-1"
    adapter.name = "n"
    adapter.image = "img:1"
    adapter.logger = MagicMock()
    adapter.rift_ready = True
    adapter._rift_client = None
    adapter._terminal_phase = None
    adapter.sandbox_type = "agent"
    fake_client = MagicMock()
    fake_client.resume = AsyncMock(
        return_value=SandboxResponse(
            id="sb-1",
            name="n",
            type=SandboxType.AGENT,
            status="Pending",
        )
    )
    adapter._client = fake_client

    asyncio.run(adapter.resume(snapshot_tag="cp-1"))

    fake_client.resume.assert_awaited_once_with("sb-1", snapshot_tag="cp-1")


@pytest.mark.asyncio
async def test_wait_transition_treats_succeeded_as_intermediate_when_resuming():
    from .. import aio_server as mod

    phases = iter(["Succeeded", "Running"])

    def refresh_phase(*, force=False):
        return next(phases)

    record = SimpleNamespace(
        kube_env=SimpleNamespace(refresh_phase=refresh_phase),
        ready_timeout=5,
    )
    assert await mod._wait_checkpoint_transition(record, resume_after=True) == "running"


def test_parse_checkpoint_exit_defaults_to_keep_running():
    from ..aio_server import _parse_checkpoint_exit

    assert _parse_checkpoint_exit({}) is False
    assert _parse_checkpoint_exit({"Exit": True}) is True


@pytest.mark.asyncio
async def test_wait_transition_supports_refresh_without_force():
    from .. import aio_server as mod

    called: list[str] = []

    def refresh_phase():
        called.append("poll")
        return "Running"

    record = SimpleNamespace(
        kube_env=SimpleNamespace(refresh_phase=refresh_phase),
        ready_timeout=5,
    )
    assert await mod._wait_checkpoint_transition(record, resume_after=True) == "running"
    assert called == ["poll"]


@pytest.mark.asyncio
async def test_exit_checkpoint_is_not_auto_restored_by_plain_start(
    aiohttp_client, monkeypatch
):
    from .. import aio_server as mod
    from ..backend.store import ContainerState

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    env = _agent_env(pod_name="sb-agent-remember")

    async def stop_after_snapshot(sandbox_id, **kwargs):
        env._phase = "Succeeded"
        env.sandbox_status = "Stopped"
        return SimpleNamespace(status="Stopped")

    env._client.create_snapshot.side_effect = stop_after_snapshot
    cid = await _create_and_start_agent(
        client, monkeypatch, name="agent-remember", env=env
    )

    resp = await client.post(
        f"/containers/{cid}/checkpoints",
        json={"CheckpointID": "cp-1", "Exit": True},
    )
    assert resp.status == 201, await resp.text()
    record = app["store"].get(cid)
    assert record.state == ContainerState.EXITED
    assert record.snapshot_tag == "cp-1"

    started = await client.post(f"/containers/{cid}/start")
    assert started.status == 204, await started.text()
    assert env.resumed is True
    assert env.snapshot_tag is None


@pytest.mark.asyncio
async def test_unknown_sandbox_type_label_falls_back_to_custom(
    aiohttp_client, monkeypatch
):
    from .. import aio_server as mod

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    env = FakeKubeEnv(pod_name="sb-weird")
    monkeypatch.setattr(mod, "start_kube_environment", lambda **kw: env)

    created = await client.post(
        "/containers/create?name=weird-type",
        json={
            "Image": "ubuntu:22.04",
            "Cmd": ["sleep", "2h"],
            "Labels": {"sandbox-type": "whatever"},
        },
    )
    assert created.status == 201, await created.text()
    cid = (await created.json())["Id"]
    started = await client.post(f"/containers/{cid}/start")
    assert started.status == 204, await started.text()
    items = await (await client.get("/containers/json")).json()
    item = next(i for i in items if i["Id"] == cid)
    assert item["Labels"]["sandbox-type"] == "custom"


def test_adapter_snapshot_tag_management():
    from ..backend.pyromind_sdk_env import PyromindSDK
    from pyromind_sdk.client.models import SandboxResponse, SandboxType

    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-1"
    adapter.sandbox_status = "Running"
    adapter.snapshot_tag = "old"
    fake_client = MagicMock()
    fake_client.create_snapshot = AsyncMock(
        return_value=SandboxResponse(
            id="sb-1",
            name="n",
            type=SandboxType.AGENT,
            status="Suspended",
        )
    )
    fake_client.list_snapshots = AsyncMock(return_value=[])
    fake_client.delete_snapshot = AsyncMock(return_value=True)
    adapter._client = fake_client

    asyncio.run(adapter.create_snapshot("  ", resume_after=False))
    assert adapter.snapshot_tag == "old"

    asyncio.run(adapter.create_snapshot("cp-7", resume_after=False))
    assert adapter.snapshot_tag == "cp-7"

    asyncio.run(adapter.list_snapshots())
    fake_client.list_snapshots.assert_awaited_once_with("sb-1")
    asyncio.run(adapter.list_snapshots(sandbox_id="sb-2"))
    fake_client.list_snapshots.assert_awaited_with("sb-2")

    assert asyncio.run(adapter.delete_snapshot(" cp-7 ")) is True
    fake_client.delete_snapshot.assert_awaited_once_with("cp-7")
    assert adapter.snapshot_tag is None
    with pytest.raises(ValueError, match="tag_name is required"):
        asyncio.run(adapter.delete_snapshot("   "))


def test_adapter_rejects_snapshot_tag_for_non_agent_and_ports_for_agent():
    from ..backend.pyromind_sdk_env import PyromindSDK

    fake_client = MagicMock()
    fake_client.create = AsyncMock()
    with pytest.raises(
        ValueError, match="snapshot_tag is only supported for agent sandboxes"
    ):
        asyncio.run(
            PyromindSDK.create(
                image="ubuntu:22.04",
                sandbox_type="custom",
                snapshot_tag="cp-1",
                client=fake_client,
            )
        )
    with pytest.raises(ValueError, match="port publishing"):
        asyncio.run(
            PyromindSDK.create(
                image="ubuntu:22.04",
                sandbox_type="agent",
                port_bindings={"80/tcp": [{"HostPort": "8080"}]},
                client=fake_client,
            )
        )
    fake_client.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_wait_transition_exit_true_does_not_treat_suspended_as_stopped():
    from .. import aio_server as mod

    record = SimpleNamespace(
        kube_env=SimpleNamespace(
            refresh_phase=lambda **kwargs: "Unknown",
            sandbox_status="suspended",
        ),
        ready_timeout=0.05,
    )
    assert (
        await mod._wait_checkpoint_transition(record, resume_after=False)
        == "timeout"
    )


@pytest.mark.asyncio
async def test_wait_transition_exit_true_requires_snapshot_visible():
    from .. import aio_server as mod

    snapshots = []

    async def fake_list(sandbox_id):
        return list(snapshots)

    env = SimpleNamespace(
        refresh_phase=lambda **kwargs: "Succeeded",
        sandbox_status="stopped",
        sandbox_id="sb-agent-w",
        fail_reason="",
        _client=SimpleNamespace(list_snapshots=fake_list),
    )
    record = SimpleNamespace(
        id="a" * 64,
        kube_env=env,
        sandbox_id="sb-agent-w",
        ready_timeout=0.05,
    )
    # Stopped 但快照还查不到：不能提前返回 stopped
    assert (
        await mod._wait_checkpoint_transition(
            record, resume_after=False, checkpoint_id="cp-1"
        )
        == "timeout"
    )
    snapshots.append(SimpleNamespace(name="cp-1"))
    assert (
        await mod._wait_checkpoint_transition(
            record, resume_after=False, checkpoint_id="cp-1"
        )
        == "stopped"
    )


@pytest.mark.asyncio
async def test_wait_transition_exit_true_stopped_with_reason_fails():
    from .. import aio_server as mod

    env = SimpleNamespace(
        refresh_phase=lambda **kwargs: "Succeeded",
        sandbox_status="stopped",
        fail_reason="snapshot tag duplicate",
        sandbox_id="sb-agent-f",
    )
    record = SimpleNamespace(
        id="b" * 64,
        kube_env=env,
        sandbox_id="sb-agent-f",
        ready_timeout=5,
    )
    assert (
        await mod._wait_checkpoint_transition(
            record, resume_after=False, checkpoint_id="cp-1"
        )
        == "failed"
    )


@pytest.mark.asyncio
async def test_wait_transition_leave_running_stopped_fails_immediately():
    from .. import aio_server as mod

    env = SimpleNamespace(
        refresh_phase=lambda **kwargs: "Succeeded",
        sandbox_status="stopped",
        fail_reason="",
        sandbox_id="sb-agent-lr",
    )
    record = SimpleNamespace(
        id="c" * 64,
        kube_env=env,
        sandbox_id="sb-agent-lr",
        ready_timeout=600,
    )
    started = asyncio.get_running_loop().time()
    result = await mod._wait_checkpoint_transition(record, resume_after=True)
    elapsed = asyncio.get_running_loop().time() - started
    assert result == "failed"
    assert elapsed < 2.0


@pytest.mark.asyncio
async def test_wait_transition_leave_running_requires_snapshot_visible():
    """--leave-running：平台 Running 但快照不在列表时不能提前返回成功。"""
    from .. import aio_server as mod

    snapshots: list[SimpleNamespace] = []

    async def fake_list(sandbox_id):
        return list(snapshots)

    env = SimpleNamespace(
        refresh_phase=lambda **kwargs: "Running",
        sandbox_status="running",
        fail_reason="",
        sandbox_id="sb-agent-lr-snap",
        _client=SimpleNamespace(list_snapshots=fake_list),
    )
    record = SimpleNamespace(
        id="d" * 64,
        kube_env=env,
        sandbox_id="sb-agent-lr-snap",
        ready_timeout=0.05,
    )
    assert (
        await mod._wait_checkpoint_transition(
            record, resume_after=True, checkpoint_id="cp-1"
        )
        == "timeout"
    )
    snapshots.append(SimpleNamespace(name="cp-1"))
    assert (
        await mod._wait_checkpoint_transition(
            record, resume_after=True, checkpoint_id="cp-1"
        )
        == "running"
    )


@pytest.mark.asyncio
async def test_failed_checkpoint_does_not_store_snapshot_tag(
    aiohttp_client, monkeypatch
):
    """打点失败时返回 500，且不把失败 tag 写到容器上。"""
    from .. import aio_server as mod

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    env = _agent_env(pod_name="sb-agent-fail")

    async def fail_snapshot(sandbox_id, **kwargs):
        env._phase = "Succeeded"
        env.sandbox_status = "Stopped"
        env.fail_reason = "snapshot tag already exists"
        return SimpleNamespace(status="Suspended")

    env._client.create_snapshot.side_effect = fail_snapshot
    cid = await _create_and_start_agent(
        client, monkeypatch, name="agent-fail", env=env
    )
    resp = await client.post(
        f"/containers/{cid}/checkpoints",
        json={"CheckpointID": "cp-fail", "Exit": True},
    )
    assert resp.status == 500
    record = app["store"].get(cid)
    assert record.snapshot_tag is None


@pytest.mark.asyncio
async def test_restart_agent_cold_starts_without_snapshot_tag(
    aiohttp_client, monkeypatch
):
    from .. import aio_server as mod

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    env = _agent_env(pod_name="sb-agent-restart")
    calls = []

    def fake_start(**kwargs):
        calls.append(dict(kwargs))
        return env

    monkeypatch.setattr(mod, "start_kube_environment", fake_start)
    created = await client.post(
        "/containers/create?name=agent-restart",
        json={
            "Image": "ubuntu:22.04",
            "Cmd": ["sleep", "2h"],
            "Labels": {"sandbox-type": "agent"},
        },
    )
    cid = (await created.json())["Id"]
    assert (await client.post(f"/containers/{cid}/start")).status == 204

    record = app["store"].get(cid)
    record.snapshot_tag = "cp-1"
    resp = await client.post(f"/containers/{cid}/restart")

    assert resp.status == 204, await resp.text()
    assert len(calls) == 2
    assert calls[-1]["snapshot_tag"] is None
    assert calls[-1]["command"] == ["sleep", "2h"]
    assert calls[-1]["env"] == {}


def _pyromind_restart_env(pod_name: str, statuses: list[str]):
    """真实 PyromindSDK 实例（mock 掉网络方法），用于覆盖 restart_container 的 PyromindSDK 分支。"""
    import logging

    from ..backend.pyromind_sdk_env import PyromindSDK

    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.logger = logging.getLogger("docker_rt.test.restart")
    adapter.sandbox_id = pod_name
    adapter.pod_name = pod_name
    adapter.name = "agent-restart"
    adapter.sandbox_status = "Running"
    adapter.sandbox_type = "agent"
    adapter.rift_enabled = True
    adapter.rift_ready = False
    adapter._rift_client = None
    adapter._terminal_phase = None
    adapter._exit_code = 0
    adapter._phase_refreshed_at = 0.0
    adapter.fail_reason = ""
    remaining = list(statuses)

    async def _get_sandbox(*args, **kwargs):
        status = remaining.pop(0) if remaining else "Running"
        return SimpleNamespace(
            status=status,
            fail_reason="",
            rift_enabled=True,
            rift_password="pwd",
        )

    client = MagicMock()
    client.get_sandbox = AsyncMock(side_effect=_get_sandbox)
    adapter._client = client

    async def _restart():
        adapter.sandbox_status = "Suspended"
        adapter.rift_ready = False
        adapter._terminal_phase = None

    adapter.restart = AsyncMock(side_effect=_restart)
    adapter.cleanup = AsyncMock()
    adapter.connect_rift = AsyncMock(side_effect=lambda: setattr(adapter, "rift_ready", True))
    return adapter, client


async def _seed_pyromind_record(app, adapter):
    from ..backend.store import ContainerRecord, ContainerState

    record = ContainerRecord(
        id="r" * 64,
        name="agent-restart",
        image="ubuntu:22.04",
        state=ContainerState.RUNNING,
        kube_env=adapter,
        sandbox_id=adapter.sandbox_id,
        sandbox_status="Running",
        ready_timeout=5,
    )
    app["store"]._containers[record.id] = record
    app["store"]._names[record.name] = record.id
    return record


@pytest.mark.asyncio
async def test_restart_waits_through_suspended_until_running_and_rift_ready(
    aiohttp_client, monkeypatch
):
    """restart 必须等 Running 并连上 rift 后才返回 204，中间态 suspended 不能提前返回。"""
    from .. import aio_server as mod
    from ..backend.store import ContainerState

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    monkeypatch.setattr(mod, "_container_ready_poll_interval", lambda: 0.01)
    # 首次刷新 + 首次等待都看到 Suspended，随后才 Running
    adapter, backend_client = _pyromind_restart_env(
        "sb-agent-restart", ["Suspended", "Suspended", "Running"]
    )
    record = await _seed_pyromind_record(app, adapter)

    resp = await client.post(f"/containers/{record.id}/restart")

    assert resp.status == 204, await resp.text()
    adapter.restart.assert_awaited_once()
    assert adapter.connect_rift.await_count == 1
    assert backend_client.get_sandbox.await_count >= 3
    assert record.state == ContainerState.RUNNING
    assert adapter.sandbox_status == "running"


@pytest.mark.asyncio
async def test_start_waits_through_suspended_until_running_and_rift_ready(
    aiohttp_client, monkeypatch
):
    """start/resume 必须穿过 suspended 中间态，Running 后再做 rift Ping 门禁。"""
    from .. import aio_server as mod
    from ..backend.store import ContainerState

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    monkeypatch.setattr(mod, "_container_ready_poll_interval", lambda: 0.01)
    adapter, backend_client = _pyromind_restart_env(
        "sb-agent-start", ["Suspended", "Suspended", "Running"]
    )

    async def _resume(*args, **kwargs):
        adapter.sandbox_status = "Suspended"
        adapter.rift_ready = False
        adapter._terminal_phase = None

    adapter.resume = AsyncMock(side_effect=_resume)
    record = await _seed_pyromind_record(app, adapter)
    record.state = ContainerState.EXITED

    resp = await client.post(f"/containers/{record.id}/start")

    assert resp.status == 204, await resp.text()
    adapter.resume.assert_awaited_once()
    assert adapter.connect_rift.await_count == 1
    assert backend_client.get_sandbox.await_count >= 3
    assert record.state == ContainerState.RUNNING
    assert adapter.sandbox_status == "running"


@pytest.mark.asyncio
async def test_restart_returns_503_when_rift_not_ready(aiohttp_client, monkeypatch):
    """start/restart 成功前必须通过 rift Ping 门禁：连不上直接 503，不能报 204。"""
    from pyromind_sdk.rift.errors import RiftUnavailable

    from .. import aio_server as mod
    from ..backend.store import ContainerState

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    monkeypatch.setattr(mod, "_container_ready_poll_interval", lambda: 0.01)
    adapter, _ = _pyromind_restart_env(
        "sb-agent-restart", ["Running", "Suspended", "Running"]
    )
    adapter.connect_rift = AsyncMock(side_effect=RiftUnavailable("rift not ready"))
    record = await _seed_pyromind_record(app, adapter)

    resp = await client.post(f"/containers/{record.id}/restart")

    assert resp.status == 503
    body = await resp.json()
    assert "RIFT_UNAVAILABLE" in body["message"]
    assert record.state == ContainerState.DEAD


@pytest.mark.asyncio
async def test_kill_then_plain_start_cold_starts_agent(
    aiohttp_client, monkeypatch
):
    from .. import aio_server as mod

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    env = _agent_env(pod_name="sb-agent-kill")
    calls = []

    def fake_start(**kwargs):
        calls.append(dict(kwargs))
        return env

    monkeypatch.setattr(mod, "start_kube_environment", fake_start)
    created = await client.post(
        "/containers/create?name=agent-kill",
        json={
            "Image": "ubuntu:22.04",
            "Cmd": ["sleep", "2h"],
            "Labels": {"sandbox-type": "agent"},
        },
    )
    cid = (await created.json())["Id"]
    assert (await client.post(f"/containers/{cid}/start")).status == 204
    record = app["store"].get(cid)
    record.snapshot_tag = "cp-1"

    killed = await client.post(f"/containers/{cid}/kill")
    assert killed.status == 204
    assert record.sandbox_id is None
    assert record.kube_env is None

    restarted = await client.post(f"/containers/{cid}/start")
    assert restarted.status == 204, await restarted.text()
    assert calls[-1]["snapshot_tag"] is None
    assert calls[-1]["command"] == ["sleep", "2h"]


@pytest.mark.asyncio
async def test_start_from_snapshot_when_old_sandbox_is_gone(
    aiohttp_client, monkeypatch
):
    from .. import aio_server as mod
    from ..backend.store import ContainerState

    class NotFound(Exception):
        status_code = 404

    app = mod.create_aio_app(run_reconcile=False)
    client = await aiohttp_client(app)
    env = _agent_env(pod_name="sb-new")
    created = await client.post(
        "/containers/create?name=agent-gone",
        json={"Image": "ubuntu:22.04", "Labels": {"sandbox-type": "agent"}},
    )
    cid = (await created.json())["Id"]
    record = app["store"].get(cid)
    record.state = ContainerState.EXITED
    record.kube_env = None
    record.sandbox_id = "sb-gone"
    record.snapshot_tag = "cp-1"

    fake_client = SimpleNamespace(
        get_sandbox=AsyncMock(side_effect=NotFound()),
    )
    calls = []
    monkeypatch.setattr(mod, "get_sandbox_client", lambda: fake_client)
    monkeypatch.setattr(
        mod, "start_kube_environment", lambda **kwargs: calls.append(kwargs) or env
    )

    resp = await client.post(f"/containers/{cid}/start?checkpoint=cp-1")

    assert resp.status == 204, await resp.text()
    fake_client.get_sandbox.assert_awaited_once_with("sb-gone")
    assert calls[-1]["snapshot_tag"] == "cp-1"
