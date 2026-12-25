from __future__ import annotations

import logging
import asyncio
import io
import json
import tarfile
import weakref
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest
from pyromind_sdk.client.models import (
    PortMapping,
    ResourceConfig,
    SandboxResponse,
    SandboxType,
    VolumeMount,
)
from pytest import MonkeyPatch

from pyromind_sdk.client.base import PyroMindAPIError
from ..aio_server import (
    _has_type_filter,
    _created_epoch,
    _display_status,
    _display_status_text,
    _matches_filters,
    _parse_filters,
    _to_inspect,
    _to_list_item,
)
from ..api.images import image_id
from ..backend.pyromind_sdk_env import PyromindSDK, _OneShotWs
from ..backend import pyromind_sdk_env as env_mod
from ..backend.reconcile import _container_state_from_status
from ..backend.store import ContainerRecord, ContainerState


def _adapter_with_fake_client() -> tuple[PyromindSDK, MagicMock]:
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.logger = logging.getLogger("docker_rt.test")
    adapter.rift_ready = False
    adapter.sandbox_id = "sb-0123456789ab"
    adapter.name = "old-name"
    adapter.image = "busybox:1.36"
    adapter.working_dir = "/"
    adapter._resources = ResourceConfig(cpu="4", memory="8Gi")
    client = MagicMock()
    for method_name in (
        "create",
        "get_sandbox",
        "get_internal_ip",
        "exec_command",
        "delete",
        "pause",
        "resume",
        "update",
        "read_file",
        "write_file",
    ):
        setattr(client, method_name, AsyncMock())
    adapter._client = client
    adapter._client.base_url = "https://pre-api.pyromind.ai/api/v1"
    adapter._client.api_key = "test-key"
    adapter._client.cluster = "us-west-1"

    pause_response = MagicMock()
    pause_response.status = "Stopped"
    client.pause.return_value = pause_response

    current = MagicMock()
    current.name = "old-name"
    current.image = "busybox:1.36"
    current.status = "Stopped"
    current.resources = ResourceConfig(cpu="4", memory="8Gi")
    current.volume_mounts = [
        VolumeMount(host_path="/workspace", mount_path="/data")
    ]
    current.port_mappings = [PortMapping(container_port=80, host_port=8080)]
    client.get_sandbox.return_value = current
    return adapter, adapter._client


def test_shared_async_client_uses_256_connection_pool(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYROMIND_API_KEY", "test-key")
    monkeypatch.setenv("PYROMIND_CLUSTER", "us-west-2")
    client = env_mod.new_sandbox_client()

    async def _check() -> None:
        session = await client._get_session()
        assert session.connector.limit == 256
        assert session.connector.limit_per_host == 256
        await client.close()

    asyncio.run(_check())


def test_shared_async_client_starts_at_the_portal(
    monkeypatch: MonkeyPatch,
) -> None:
    """All requests start at the portal; the exchange returns the direct base."""
    monkeypatch.setenv("PYROMIND_API_KEY", "test-key")
    monkeypatch.delenv("PYROMIND_BASE_URL", raising=False)
    monkeypatch.setenv("PYROMIND_CLUSTER", "us-west-1#pre")

    client = env_mod.new_sandbox_client()

    assert client.base_url == "https://pre-api-portal.pyromind.ai/api/v1"
    assert client.exchange_base_url == client.base_url
    # token 交换需要环境后缀（中间件按 #pre 选集群），原样保留
    assert client.cluster == "us-west-1#pre"


def test_shared_async_client_keeps_an_explicit_base_url(
    monkeypatch: MonkeyPatch,
) -> None:
    """An operator pointing the daemon at their own deployment still wins."""
    monkeypatch.setenv("PYROMIND_API_KEY", "test-key")
    monkeypatch.setenv("PYROMIND_BASE_URL", "https://self-hosted.example.com/api/v1")
    monkeypatch.setenv("PYROMIND_CLUSTER", "us-west-1")

    client = env_mod.new_sandbox_client()

    assert client.base_url == "https://self-hosted.example.com/api/v1"


def test_close_sandbox_client_clears_shared_singleton() -> None:
    client = MagicMock()
    client.close = AsyncMock()
    env_mod._client_singleton = client
    env_mod._client_singleton_closing = False

    try:
        asyncio.run(env_mod.close_sandbox_client())

        client.close.assert_awaited_once()
        assert env_mod._client_singleton is None
        with pytest.raises(RuntimeError, match="closing"):
            env_mod.get_sandbox_client()
    finally:
        env_mod._client_singleton = None
        env_mod._client_singleton_closing = False


def test_rename_keeps_other_fields_and_updates_name():
    adapter, client = _adapter_with_fake_client()
    adapter.command = ["python", "app.py"]
    adapter.entrypoint = ["/usr/bin/tini", "--"]

    asyncio.run(adapter.rename("new-name"))

    request = client.update.call_args.args[1]
    assert request.name == "new-name"
    assert request.image == "busybox:1.36"
    assert request.port_mappings[0].container_port == 80
    assert adapter.name == "new-name"
    # 平台 edit 见到 image 就重解析 argv：rename 必须带上原始 command/entrypoint，
    # 否则用户的主进程命令会被悄悄换成镜像默认值。
    assert request.command == ["python", "app.py"]
    assert request.entrypoint == ["/usr/bin/tini", "--"]


def test_rename_without_command_sends_none_not_empty_list():
    adapter, client = _adapter_with_fake_client()
    adapter.command = []
    adapter.entrypoint = None

    asyncio.run(adapter.rename("new-name"))

    request = client.update.call_args.args[1]
    assert request.command is None
    assert request.entrypoint is None


def test_restart_pauses_then_resumes():
    adapter, client = _adapter_with_fake_client()
    client.resume.return_value = MagicMock()

    asyncio.run(adapter.restart())

    client.pause.assert_called_once_with("sb-0123456789ab")
    client.resume.assert_called_once_with("sb-0123456789ab")


def test_restart_resumes_from_remembered_snapshot_tag():
    adapter, client = _adapter_with_fake_client()
    adapter.snapshot_tag = "cp-1"
    client.resume.return_value = MagicMock()

    asyncio.run(adapter.restart())

    client.pause.assert_called_once_with("sb-0123456789ab")
    client.resume.assert_called_once_with("sb-0123456789ab", snapshot_tag="cp-1")


def test_resume_binds_response():
    adapter, client = _adapter_with_fake_client()
    response = MagicMock()
    response.id = "sb-0123456789ab"
    response.status = "Running"
    response.resources = None
    response.configuration = None
    response.volume_mounts = None
    response.port_mappings = None
    response.created_at = None
    response.updated_at = None
    client.resume.return_value = response

    asyncio.run(adapter.resume())

    client.resume.assert_called_once_with("sb-0123456789ab")
    assert adapter.sandbox_status == "Running"


def test_stop_only_pauses():
    adapter, client = _adapter_with_fake_client()

    asyncio.run(adapter.stop())

    client.pause.assert_called_once_with("sb-0123456789ab")
    client.delete.assert_not_called()


def test_phase_from_status_treats_suspended_as_stopped():
    adapter, _ = _adapter_with_fake_client()

    assert adapter._phase_from_status("suspended") == "Succeeded"


def test_cleanup_pauses_before_delete(monkeypatch):
    adapter, client = _adapter_with_fake_client()
    adapter.sandbox_status = "Stopped"
    client.pause.return_value.status = "Running"
    statuses = [
        SimpleNamespace(status="Running"),
        SimpleNamespace(status="Stopped"),
    ]
    client.get_sandbox.side_effect = statuses
    monkeypatch.setattr(env_mod, "_CLEANUP_PAUSE_POLL_INTERVAL_S", 0)

    asyncio.run(adapter.cleanup())

    client.pause.assert_called_once_with(
        "sb-0123456789ab",
        timeout=env_mod._CLEANUP_PAUSE_REQUEST_TIMEOUT_S,
        retry=False,
    )
    client.delete.assert_called_once_with(
        "sb-0123456789ab",
        timeout=env_mod._CLEANUP_DELETE_TIMEOUT_S,
        retry=False,
    )


def test_cleanup_does_not_pause_when_fresh_status_is_stopped():
    adapter, client = _adapter_with_fake_client()
    adapter.sandbox_status = "Running"

    asyncio.run(adapter.cleanup())

    client.pause.assert_not_called()
    client.delete.assert_called_once_with(
        "sb-0123456789ab",
        timeout=env_mod._CLEANUP_DELETE_TIMEOUT_S,
        retry=False,
    )


@pytest.mark.parametrize(
    "status",
    ["stopped", "paused", "failed", "error", "pending", "creating"],
)
def test_cleanup_directly_deletes_non_running_status(status):
    adapter, client = _adapter_with_fake_client()
    client.get_sandbox.return_value.status = status

    asyncio.run(adapter.cleanup())

    client.pause.assert_not_called()
    client.delete.assert_called_once_with(
        "sb-0123456789ab",
        timeout=env_mod._CLEANUP_DELETE_TIMEOUT_S,
        retry=False,
    )


def test_cleanup_retries_delete_while_pause_is_transitioning(monkeypatch):
    adapter, client = _adapter_with_fake_client()
    statuses = [
        SimpleNamespace(status="Stopped"),
        SimpleNamespace(status="Running"),
        SimpleNamespace(status="Stopped"),
    ]
    client.get_sandbox.side_effect = statuses
    client.pause.return_value.status = "Stopped"
    client.delete.side_effect = [
        PyroMindAPIError(
            "delete failed: instance's status is Running, can not delete!",
            status_code=500,
        ),
        None,
    ]
    monkeypatch.setattr(env_mod, "_CLEANUP_DELETE_RETRY_DELAY_S", 0)

    asyncio.run(adapter.cleanup())

    assert client.pause.call_count == 1
    assert client.delete.call_count == 2


def test_refresh_phase_marks_404_as_not_found():
    adapter, client = _adapter_with_fake_client()
    client.get_sandbox.side_effect = PyroMindAPIError(
        "gone", status_code=404
    )

    assert asyncio.run(adapter.refresh_phase()) == "NotFound"
    assert adapter.sandbox_status == "NotFound"


def test_refresh_phase_does_not_refetch_after_not_found():
    adapter, client = _adapter_with_fake_client()
    client.get_sandbox.side_effect = PyroMindAPIError(
        "gone", status_code=404
    )

    assert asyncio.run(adapter.refresh_phase()) == "NotFound"
    assert asyncio.run(adapter.refresh_phase(force=True)) == "NotFound"

    client.get_sandbox.assert_called_once_with("sb-0123456789ab", timeout=ANY, retry=False)


def test_refresh_phase_singleflights_status_requests():
    adapter, client = _adapter_with_fake_client()
    adapter.sandbox_status = "Pending"

    async def run():
        await asyncio.gather(
            adapter.refresh_phase(),
            adapter.refresh_phase(),
            adapter.refresh_phase(),
        )

    asyncio.run(run())

    client.get_sandbox.assert_called_once_with("sb-0123456789ab", timeout=ANY, retry=False)
    assert adapter.sandbox_status == "stopped"


def test_cleanup_ignores_delete_404():
    adapter, client = _adapter_with_fake_client()
    adapter.sandbox_status = "Running"
    client.delete.side_effect = PyroMindAPIError(
        "gone", status_code=404
    )

    asyncio.run(adapter.cleanup())

    assert adapter.sandbox_id is None


def test_cleanup_when_page_already_deleted_skips_delete():
    adapter, client = _adapter_with_fake_client()
    client.get_sandbox.side_effect = PyroMindAPIError(
        "gone", status_code=404
    )

    asyncio.run(adapter.cleanup())

    client.pause.assert_not_called()
    client.delete.assert_not_called()
    assert adapter.sandbox_id is None


def test_cleanup_status_timeout_does_not_pause_unconfirmed_running():
    adapter, client = _adapter_with_fake_client()
    adapter.sandbox_status = "Running"
    client.get_sandbox.side_effect = PyroMindAPIError(
        "status lookup timed out", status_code=None
    )

    asyncio.run(adapter.cleanup())

    client.pause.assert_not_called()
    client.delete.assert_called_once_with(
        "sb-0123456789ab",
        timeout=env_mod._CLEANUP_DELETE_TIMEOUT_S,
        retry=False,
    )


def test_pause_timeout_still_attempts_delete():
    adapter, client = _adapter_with_fake_client()
    client.get_sandbox.return_value.status = "Running"
    client.pause.side_effect = PyroMindAPIError(
        "pause timed out", status_code=None
    )

    asyncio.run(adapter.cleanup())

    client.pause.assert_awaited_once_with(
        "sb-0123456789ab",
        timeout=env_mod._CLEANUP_PAUSE_REQUEST_TIMEOUT_S,
        retry=False,
    )
    client.delete.assert_awaited_once_with(
        "sb-0123456789ab",
        timeout=env_mod._CLEANUP_DELETE_TIMEOUT_S,
        retry=False,
    )
    assert adapter.sandbox_id is None


def test_cleanup_concurrency_is_bounded(monkeypatch):
    monkeypatch.setenv("DOCKER_RT_CLEANUP_CONCURRENCY", "2")
    monkeypatch.setattr(
        env_mod, "_cleanup_semaphores", weakref.WeakKeyDictionary()
    )
    adapters = []
    clients = []
    active = 0
    max_active = 0

    async def delete(_sandbox_id, **_kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1

    for index in range(5):
        adapter, client = _adapter_with_fake_client()
        adapter.sandbox_id = f"sb-cleanup-{index}"
        client.get_sandbox.return_value.status = "Stopped"
        client.delete.side_effect = delete
        adapters.append(adapter)
        clients.append(client)

    async def run_cleanup():
        await asyncio.gather(*(adapter.cleanup() for adapter in adapters))

    asyncio.run(run_cleanup())

    assert max_active == 2
    for client in clients:
        client.delete.assert_awaited_once()


def test_archive_path_stat_uses_shell_exec(monkeypatch: MonkeyPatch) -> None:
    adapter, _ = _adapter_with_fake_client()

    async def fake_execute(action, cwd=""):
        return {"returncode": 0, "output": "file|123|644|a.txt"}

    monkeypatch.setattr(adapter, "execute", fake_execute)

    stat = asyncio.run(adapter.archive_path_stat("/tmp/a.txt"))

    assert stat is not None
    assert stat["name"] == "a.txt"
    assert stat["size"] == 123


def test_running_container_is_pending_until_rift_is_ready() -> None:
    record = _record("custom")
    record.state = ContainerState.RUNNING
    record.kube_env.sandbox_status = "Running"

    record.kube_env.rift_ready = False
    assert _display_status(record) == "pending"
    assert _display_status_text(record) == "Created"

    record.kube_env.rift_ready = True
    assert _display_status(record) == "running"
    assert _display_status_text(record) == "Up"

    # A stopped container is not gated by rift readiness.
    record.kube_env.rift_ready = False
    record.state = ContainerState.EXITED
    record.kube_env.sandbox_status = "Stopped"
    assert _display_status(record) == "stopped"


def test_container_state_from_status_hides_pending_from_running_ps() -> None:
    assert _container_state_from_status("Pending") == ContainerState.CREATED
    assert _container_state_from_status("running") == ContainerState.RUNNING
    assert _container_state_from_status("Stopped") == ContainerState.EXITED


def test_refresh_record_state_queries_backend_before_lifecycle() -> None:
    from ..aio_server import _refresh_record_state

    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-pending"
    adapter.sandbox_status = "Pending"
    client = MagicMock()
    client.get_sandbox = AsyncMock()
    sandbox = MagicMock()
    sandbox.status = "Pending"
    client.get_sandbox.return_value = sandbox
    adapter._client = client

    record = ContainerRecord(
        id="local-id",
        name="demo",
        image="busybox:1.36",
        state=ContainerState.EXITED,
        kube_env=adapter,
    )
    asyncio.run(_refresh_record_state(record))

    client.get_sandbox.assert_called_once_with("sb-pending", timeout=ANY, retry=False)
    assert record.state == ContainerState.CREATED


def test_put_archive_writes_files_into_sandbox() -> None:
    adapter, client = _adapter_with_fake_client()
    adapter.rift_ready = True
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name="hello.txt")
        info.size = 5
        tar.addfile(info, io.BytesIO(b"hello"))
    payload = buf.getvalue()
    rift = SimpleNamespace(put_archive=AsyncMock(return_value=len(payload)))
    adapter._rift_client = rift

    asyncio.run(adapter.put_archive("/var", payload))

    rift.put_archive.assert_awaited_once_with("/var", payload)
    client.write_file.assert_not_called()


def _tar_with_hello() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name="hello.txt")
        info.size = 5
        tar.addfile(info, io.BytesIO(b"hello"))
    return buf.getvalue()


def test_put_archive_refuses_success_when_nothing_was_written() -> None:
    """rift 回 0 字节时 `docker cp` 不能报成功。

    2026-10-30 现场：旧的 daemon 把异步 ``put_archive`` 当同步调用（没 await），
    结果什么都没发、HTTP 却回 200，CLI 打印 "Successfully copied" 而文件不存在。
    """
    from ...rift.errors import RiftUnavailable

    adapter, _client = _adapter_with_fake_client()
    adapter.rift_ready = True
    rift = SimpleNamespace(put_archive=AsyncMock(return_value=0))
    adapter._rift_client = rift

    try:
        asyncio.run(adapter.put_archive("/var", _tar_with_hello()))
    except RiftUnavailable as exc:
        assert "0 of" in str(exc)
    else:
        raise AssertionError("expected RiftUnavailable when 0 bytes were written")


def test_put_archive_refuses_partial_transfer() -> None:
    from ...rift.errors import RiftUnavailable

    adapter, _client = _adapter_with_fake_client()
    adapter.rift_ready = True
    payload = _tar_with_hello()
    rift = SimpleNamespace(put_archive=AsyncMock(return_value=len(payload) - 1))
    adapter._rift_client = rift

    try:
        asyncio.run(adapter.put_archive("/var", payload))
    except RiftUnavailable as exc:
        assert "of" in str(exc)
    else:
        raise AssertionError("expected RiftUnavailable on a truncated transfer")


def test_put_archive_streams_and_counts_bytes() -> None:
    """流式入口也要能算出准确字节数（大 tar 不进内存）。"""
    adapter, _client = _adapter_with_fake_client()
    adapter.rift_ready = True
    payload = _tar_with_hello()
    seen: dict[str, object] = {}

    async def fake_put(dest, chunks):
        total = 0
        if hasattr(chunks, "__aiter__"):
            async for chunk in chunks:
                total += len(chunk)
        else:
            for chunk in chunks:
                total += len(chunk)
        seen["dest"] = dest
        seen["total"] = total
        return total

    adapter._rift_client = SimpleNamespace(put_archive=fake_put)

    async def source():
        yield payload[:7]
        yield payload[7:]

    asyncio.run(adapter.put_archive("/var/", source()))

    assert seen == {"dest": "/var/", "total": len(payload)}


def test_put_archive_rejects_path_traversal() -> None:
    adapter, client = _adapter_with_fake_client()
    adapter.rift_ready = True
    rift = SimpleNamespace(put_archive=AsyncMock())
    adapter._rift_client = rift
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name="../../etc/passwd")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))

    try:
        asyncio.run(adapter.put_archive("/var", buf.getvalue()))
    except ValueError as exc:
        assert "unsafe path" in str(exc)
    else:
        raise AssertionError("expected ValueError")
    rift.put_archive.assert_not_awaited()
    client.write_file.assert_not_called()


def test_create_defaults_to_1c8g_without_gpu(monkeypatch: MonkeyPatch) -> None:
    import pyromind_sdk.docker_rt.backend.pyromind_sdk_env as env_mod

    client = MagicMock()
    client.create = AsyncMock(return_value=SandboxResponse(
        id="sb-default",
        name="demo",
        type=SandboxType.CUSTOM,
        status="creating",
        resources=ResourceConfig(cpu="1", memory="8Gi"),
    ))
    monkeypatch.setattr(env_mod, "get_sandbox_client", lambda: client)

    asyncio.run(env_mod.PyromindSDK.create(
        image="python:3.11-slim",
        name="demo",
    ))

    request = client.create.call_args.args[0]
    assert request.resources.cpu == "1"
    assert request.resources.memory == "8Gi"
    assert request.resources.gpu is None
    assert request.resources.gpu_card is None


def _adapter_waiting(
    *,
    status: str = "running",
    fail_reason: str = "",
) -> tuple[PyromindSDK, MagicMock]:
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-wait"
    adapter.sandbox_status = "Pending"
    adapter._terminal_phase = None
    adapter.ready_timeout = 600
    adapter.ready_check_interval = 0
    adapter.logger = MagicMock()
    client = MagicMock()
    sandbox = MagicMock()
    sandbox.status = status
    sandbox.fail_reason = fail_reason
    client.get_sandbox = AsyncMock(return_value=sandbox)
    adapter._client = client
    return adapter, client


def test_wait_until_running_returns_when_up() -> None:
    adapter, client = _adapter_waiting(status="running")

    asyncio.run(adapter.wait_until_running())

    assert adapter.sandbox_status == "running"
    client.get_sandbox.assert_called_once_with("sb-wait", timeout=ANY, retry=False)


def test_wait_until_running_raises_on_failed_status() -> None:
    adapter, _ = _adapter_waiting(status="failed")

    try:
        asyncio.run(adapter.wait_until_running())
    except RuntimeError as exc:
        assert "failed to reach running" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


def test_wait_until_running_shows_the_platform_fail_reason() -> None:
    adapter, _ = _adapter_waiting(
        status="failed",
        fail_reason="ImagePullBackOff: Back-off pulling image",
    )

    try:
        asyncio.run(adapter.wait_until_running())
    except RuntimeError as exc:
        message = str(exc)
        assert "failed to reach running: failed" in message
        assert "ImagePullBackOff: Back-off pulling image" in message
    else:
        raise AssertionError("expected RuntimeError")


def test_sandbox_conversion_keeps_fail_reason() -> None:
    from pyromind_sdk.client.async_sandbox import AsyncSandboxClient

    adapter = AsyncSandboxClient.__new__(AsyncSandboxClient)
    data = adapter._convert_sandbox_data(
        {
            "sandbox_id": "sb-failed",
            "status": "failed",
            "fail_reason": "OOMKilled: container exceeded the limit",
        },
        "sb-failed",
    )

    assert data["fail_reason"] == "OOMKilled: container exceeded the limit"


def test_wait_until_running_times_out_within_budget() -> None:
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-tmo"
    adapter.sandbox_status = "Pending"
    adapter._terminal_phase = None
    adapter.ready_timeout = 0.05
    adapter.ready_check_interval = 0.005
    adapter.logger = MagicMock()
    client = MagicMock()
    client.get_sandbox = AsyncMock()
    sandbox = MagicMock()
    sandbox.status = "creating"
    client.get_sandbox.return_value = sandbox
    adapter._client = client

    try:
        asyncio.run(adapter.wait_until_running())
    except RuntimeError as exc:
        assert "timed out waiting" in str(exc)
    else:
        raise AssertionError("expected timeout RuntimeError")


def test_cleanup_is_deduplicated_per_sandbox() -> None:
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-cleanup"
    adapter.sandbox_status = "Stopped"
    adapter._terminal_phase = None
    adapter.logger = MagicMock()
    sandbox = MagicMock()
    sandbox.status = "stopped"
    client = MagicMock()
    client.get_sandbox = AsyncMock(return_value=sandbox)
    pause_response = MagicMock()
    pause_response.status = "Stopped"
    client.pause = AsyncMock(return_value=pause_response)

    async def delete(_sandbox_id, **_kwargs):
        await asyncio.sleep(0.01)

    client.delete = AsyncMock(side_effect=delete)
    adapter._client = client

    async def run_cleanup():
        await asyncio.gather(adapter.cleanup(), adapter.cleanup())

    asyncio.run(run_cleanup())
    client.delete.assert_awaited_once_with(
        "sb-cleanup",
        timeout=env_mod._CLEANUP_DELETE_TIMEOUT_S,
        retry=False,
    )


def test_list_item_marks_sandbox_type() -> None:
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-os-1"
    adapter.sandbox_status = "Running"
    adapter.sandbox_type = "osworld"
    adapter.resources = {"cpu": "1", "memory": "2Gi"}
    adapter.volume_mounts = []
    adapter.port_mappings = []

    record = ContainerRecord(
        id="os-1",
        name="os-1",
        image="osworld",
        state=ContainerState.RUNNING,
        kube_env=adapter,
    )
    item = _to_list_item(record)

    assert item["Labels"]["sandbox-type"] == "osworld"
    assert "docker-rt.type" not in item["Labels"]
    assert item["Labels"]["docker-rt.created"] == str(int(record.created))


def _record(type_: str) -> ContainerRecord:
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = f"sb-{type_}"
    adapter.sandbox_status = "Running"
    adapter.sandbox_type = type_
    adapter.resources = {}
    adapter.volume_mounts = []
    adapter.port_mappings = []
    # Most tests are about lifecycle/list output, not the rift gate; a fixture
    # that is exec-ready keeps `docker ps` semantics unchanged. The gate itself
    # is covered by test_running_container_is_pending_until_rift_is_ready.
    adapter.rift_ready = True

    return ContainerRecord(
        id=f"sb-{type_}",
        name=f"{type_}-1",
        image=f"{type_}:latest",
        state=ContainerState.RUNNING,
        kube_env=adapter,
    )


def test_type_filter_label_matches_container_type() -> None:
    os_record = _record("osworld")
    custom_record = _record("custom")

    os_filters = _parse_filters(json.dumps({"label.type": ["osworld"]}))
    custom_filters = _parse_filters(json.dumps({"label.type": ["custom"]}))

    assert _has_type_filter(os_filters) is True
    assert _matches_filters(os_record, os_filters) is True
    assert _matches_filters(custom_record, os_filters) is False
    assert _matches_filters(custom_record, custom_filters) is True
    assert _matches_filters(os_record, custom_filters) is False


def test_type_filter_osworld_custom_matches_both_types() -> None:
    filters = _parse_filters(json.dumps({"label.type": ["osworld/custom"]}))

    assert _has_type_filter(filters) is True
    assert _matches_filters(_record("osworld"), filters) is True
    assert _matches_filters(_record("custom"), filters) is True
    assert _matches_filters(_record("k8s"), filters) is False


def test_type_filter_all_matches_every_type() -> None:
    filters = _parse_filters(json.dumps({"label.type": ["all"]}))

    assert _has_type_filter(filters) is True
    assert _matches_filters(_record("osworld"), filters) is True
    assert _matches_filters(_record("custom"), filters) is True
    assert _matches_filters(_record("k8s"), filters) is True


def test_display_status_maps_lifecycle_states() -> None:
    running = _record("custom")
    running.state = ContainerState.RUNNING
    running.kube_env.sandbox_status = None
    pending = _record("custom")
    pending.state = ContainerState.CREATED
    pending.kube_env.sandbox_status = None
    stopped = _record("custom")
    stopped.state = ContainerState.EXITED
    stopped.kube_env.sandbox_status = None
    failed = _record("custom")
    failed.state = ContainerState.DEAD
    failed.kube_env.sandbox_status = None

    assert _display_status(running) == "running"
    assert _display_status(pending) == "pending"
    assert _display_status(stopped) == "stopped"
    assert _display_status(failed) == "failed"

    failed.kube_env.sandbox_status = "Failed"
    stopped.kube_env.sandbox_status = "Stopped"
    assert _display_status(failed) == "failed"
    assert _display_status(stopped) == "stopped"


def test_display_status_text_uses_standard_docker_wording() -> None:
    running = _record("custom")
    running.state = ContainerState.RUNNING
    running.kube_env.sandbox_status = None
    pending = _record("custom")
    pending.state = ContainerState.CREATED
    pending.kube_env.sandbox_status = None
    stopped = _record("custom")
    stopped.state = ContainerState.EXITED
    stopped.kube_env.sandbox_status = None
    failed = _record("custom")
    failed.state = ContainerState.DEAD
    failed.kube_env.sandbox_status = None

    assert _display_status_text(running) == "Up"
    assert _display_status_text(pending) == "Created"
    assert _display_status_text(stopped) == "Exited"
    assert _display_status_text(failed) == "Dead"

    assert _to_list_item(running)["Status"] == "Up"
    assert _to_list_item(running)["State"] == "running"


def test_status_filter_accepts_display_status() -> None:
    stopped = _record("custom")
    stopped.state = ContainerState.EXITED
    stopped.kube_env.sandbox_status = None

    assert _matches_filters(stopped, {"status": ["stopped"]}) is True
    assert _matches_filters(stopped, {"status": ["exited"]}) is True


def test_list_item_command_empty_when_no_cmd() -> None:
    record = _record("custom")
    record.cmd = []
    assert _to_list_item(record)["Command"] == ""

    record.cmd = ["sleep", "1h"]
    assert _to_list_item(record)["Command"] == "sleep 1h"


def test_created_epoch_prefers_kube_env_created_at() -> None:
    record = _record("custom")
    record.created = 1000
    assert _created_epoch(record) == 1000

    record.kube_env.created_at = "2020-01-01T00:00:00Z"
    assert _created_epoch(record) == 1577836800


def test_inspect_includes_sandbox_api_fields(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_RT_INSPECT_MODE", "sandbox")
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-demo"
    adapter.sandbox_status = "Running"
    adapter.sandbox_type = "custom"
    adapter.name = "demo"
    adapter.command = []
    adapter.resources = {"cpu": "1", "memory": "2", "gpu": "0"}
    adapter.configuration = None
    adapter.volume_mounts = []
    adapter.port_mappings = []
    adapter.created_at = "2026-08-14T08:09:11.582984Z"
    adapter.updated_at = "2026-08-17T08:53:32.990000Z"
    adapter.endpoint_url = "https://endpoint"
    adapter.web_vnc_url = "https://vnc"
    adapter.usage = {"cpu_usage": 0.1}
    adapter.uid = "u-1"
    adapter.system_image_path = "/sys/img"
    adapter.screen_size = {"width": 1280, "height": 720}

    record = ContainerRecord(
        id="sb-demo",
        name="demo",
        image="ubuntu:22.04",
        state=ContainerState.RUNNING,
        created=1577836800,
        started_at=1577836800,
        finished_at=0,
        kube_env=adapter,
    )
    insp = _to_inspect(record)
    assert insp["endpoint_url"] == "https://endpoint"
    assert insp["web_vnc_url"] == "https://vnc"
    assert insp["usage"]["cpu_usage"] == 0.1
    assert insp["uid"] == "u-1"
    assert insp["system_image_path"] == "/sys/img"
    assert insp["screen_size"]["width"] == 1280
def test_sandbox_type_label_filter_matches_container_type() -> None:
    filters = _parse_filters(json.dumps({"label": ["sandbox-type=agent"]}))

    assert _has_type_filter(filters) is True
    assert _matches_filters(_record("agent"), filters) is True
    assert _matches_filters(_record("custom"), filters) is False
    assert _matches_filters(_record("osworld"), filters) is False


def test_standard_filters_match_record() -> None:
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-demo"
    adapter.sandbox_status = "Running"
    adapter.sandbox_type = "custom"
    adapter.rift_ready = True
    adapter.resources = {}
    adapter.volume_mounts = []
    adapter.port_mappings = []

    record = ContainerRecord(
        id="sb-demo",
        name="demo",
        image="ubuntu:22.04",
        state=ContainerState.RUNNING,
        kube_env=adapter,
    )
    filters = _parse_filters(
        json.dumps(
            {
                "name": ["demo"],
                "status": ["running"],
                "ancestor": ["ubuntu"],
                "id": ["sb-"],
            }
        )
    )

    assert _matches_filters(record, filters) is True
    assert _matches_filters(record, {"name": ["missing"]}) is False


def test_name_filter_matches_container_name_not_sandbox_id() -> None:
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-docker-rt-debug"
    adapter.sandbox_status = "Running"
    adapter.sandbox_type = "custom"
    adapter.resources = {}
    adapter.volume_mounts = []
    adapter.port_mappings = []

    record = ContainerRecord(
        id="sb-docker-rt-debug",
        name="docker-labs-debug-tools-service",
        image="docker/desktop-docker-debug-service:0.0.47",
        state=ContainerState.RUNNING,
        kube_env=adapter,
    )

    assert _matches_filters(record, {"name": ["docker-rt"]}) is False

    record.name = "docker-rt-fbdd61e38578"
    assert _matches_filters(record, {"name": ["docker-rt"]}) is True


def test_one_shot_ws_yields_output_once():
    ws = _OneShotWs("hello\n", 0)

    # A one-shot result is complete as soon as it is built (`execute` waits for
    # the whole command), so it reports closed but still yields buffered output.
    assert not ws.is_open()
    assert ws.peek_stdout()
    assert ws.read_stdout() == "hello\n"
    assert not ws.is_open()
    assert ws.returncode == 0


def test_inspect_sandbox_mode_opt_in(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_RT_INSPECT_MODE", "sandbox")
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-1"
    adapter.sandbox_status = "Running"
    adapter.configuration = {"screen_resolution": {"width": 1920, "height": 1080}}
    adapter.resources = {"cpu": "4", "memory": "8", "gpu": "0"}
    adapter.created_at = "2026-01-01T00:00:00Z"
    adapter.updated_at = "2026-01-02T00:00:00Z"
    adapter.volume_mounts = [{"host_path": "/workspace", "mount_path": "/data"}]
    adapter.port_mappings = [{"container_port": 22, "host_port": 123}]

    record = ContainerRecord(
        id="deadbeef",
        name="demo",
        image="busybox:1.36",
        state=ContainerState.RUNNING,
        kube_env=adapter,
    )
    result = _to_inspect(record)

    assert {
        "id",
        "name",
        "type",
        "status",
        "configuration",
        "resources",
        "created_at",
        "updated_at",
        "image",
        "volume_mounts",
        "port_mappings",
        "NetworkSettings",
    } <= set(result)
    assert result["id"] == "sb-1"
    assert result["status"] == "Running"
    assert result["resources"]["cpu"] == "4"


def test_inspect_standard_mode_is_default(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.delenv("DOCKER_RT_INSPECT_MODE", raising=False)
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-different"
    adapter.sandbox_status = "Running"
    adapter.resources = {}
    adapter.configuration = None
    adapter.volume_mounts = []
    adapter.port_mappings = []
    adapter.created_at = None
    adapter.updated_at = None

    record = ContainerRecord(
        id="local-container-id",
        name="demo",
        image="busybox:1.36",
        state=ContainerState.RUNNING,
        kube_env=adapter,
    )

    result = _to_inspect(record)

    assert result["Id"] == "local-container-id"
    assert result["Name"] == "/demo"
    assert result["Config"]["Labels"]["docker-rt.sandbox-id"] == "sb-different"
    assert result["Config"]["Labels"]["sandbox-type"] == "custom"
    assert "id" not in result.keys()
    assert "name" not in result.keys()


def test_list_item_uses_docker_container_identity() -> None:
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-different"
    adapter.sandbox_status = "Running"
    adapter.sandbox_type = "custom"
    adapter.resources = {}
    adapter.volume_mounts = []

    record = ContainerRecord(
        id="local-container-id",
        name="demo",
        image="busybox:1.36",
        state=ContainerState.RUNNING,
        kube_env=adapter,
    )

    result = _to_list_item(record)

    assert result["Id"] == "local-container-id"
    assert result["Names"] == ["/demo"]
    assert result["ImageID"] == image_id("busybox:1.36")
    assert result["Labels"]["docker-rt.sandbox-id"] == "sb-different"


def test_id_filter_uses_docker_id_not_sandbox_id() -> None:
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-different"
    adapter.sandbox_status = "Running"
    adapter.sandbox_type = "custom"
    adapter.resources = {}
    adapter.volume_mounts = []

    record = ContainerRecord(
        id="local-container-id",
        name="demo",
        image="busybox:1.36",
        state=ContainerState.RUNNING,
        kube_env=adapter,
    )

    assert _matches_filters(record, {"id": ["local-container"]}) is True
    assert _matches_filters(record, {"id": ["sb-different"]}) is False








# ---------------------------------------------------------------------------
# docker inspect's internal IP. The SDK backend used to be skipped entirely,
# which left NetworkSettings.*.IPAddress empty for every container. It is now
# resolved through the batch endpoint (one request covers every sandbox asked
# about). The platform keeps this value in the batch "aux" lookup
# (`GET /api/v1/sandboxes/internal_ips`, same source as webapp list_aux).
# The IP is stable for the sandbox's lifetime, so there is deliberately no
# cache: the caller asks once and keeps the answer for its own lifetime.
# ---------------------------------------------------------------------------


class _FakeInternalIpClient:
    def __init__(self, mapping: dict[str, str], *, fail: bool = False) -> None:
        self.mapping = dict(mapping)
        self.fail = fail
        self.calls: list[list[str]] = []

    async def get_internal_ips(self, sandbox_ids):
        if self.fail:
            raise RuntimeError("lookup failed")
        batch = list(sandbox_ids)
        self.calls.append(batch)
        return {sid: self.mapping[sid] for sid in batch if sid in self.mapping}


def _adapter(sandbox_id: str = "sb-demo") -> PyromindSDK:
    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = sandbox_id
    adapter.sandbox_status = "Running"
    adapter.resources = {}
    adapter.configuration = None
    adapter.volume_mounts = []
    adapter.port_mappings = []
    adapter.created_at = None
    adapter.updated_at = None
    return adapter


@pytest.mark.asyncio
async def test_batch_pod_ips_covers_many_sandboxes_in_one_request() -> None:
    client = _FakeInternalIpClient({"sb-1": "10.0.0.1", "sb-2": "10.0.0.2"})

    resolved = await env_mod.batch_pod_ips(["sb-1", "sb-2"], client=client)

    assert resolved == {"sb-1": "10.0.0.1", "sb-2": "10.0.0.2"}
    assert client.calls == [["sb-1", "sb-2"]]


@pytest.mark.asyncio
async def test_batch_pod_ips_drops_blank_and_duplicate_ids() -> None:
    client = _FakeInternalIpClient({"sb-1": "10.0.0.1"})

    assert await env_mod.batch_pod_ips(["", "sb-1", "  "], client=client) == {
        "sb-1": "10.0.0.1"
    }
    assert client.calls == [["sb-1"]]
    assert await env_mod.batch_pod_ips([], client=client) == {}
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_batch_pod_ips_returns_nothing_for_a_starting_sandbox() -> None:
    """A sandbox with no IP yet is simply absent — and is asked again next time."""
    client = _FakeInternalIpClient({})

    assert await env_mod.batch_pod_ips(["sb-starting"], client=client) == {}
    assert await env_mod.batch_pod_ips(["sb-starting"], client=client) == {}

    # No negative caching: the IP shows up the moment the Service gets one.
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_batch_pod_ips_never_raises_on_lookup_failure() -> None:
    client = _FakeInternalIpClient({}, fail=True)

    assert await env_mod.batch_pod_ips(["sb-1"], client=client) == {}


@pytest.mark.asyncio
async def test_get_pod_ip_goes_through_the_batch_lookup() -> None:
    client = _FakeInternalIpClient({"sb-demo": "10.1.2.3"})
    adapter = _adapter()
    adapter._client = client

    assert await adapter.get_pod_ip() == "10.1.2.3"
    assert client.calls == [["sb-demo"]]


@pytest.mark.asyncio
async def test_resolve_inspect_pod_ip_works_for_the_sdk_backend(
    monkeypatch: MonkeyPatch,
) -> None:
    from ..aio_server import _resolve_inspect_pod_ip

    client = _FakeInternalIpClient({"sb-demo": "10.9.9.9"})
    monkeypatch.setattr(env_mod, "get_sandbox_client", lambda: client)

    record = ContainerRecord(
        id="local-id",
        name="demo",
        image="busybox:1.36",
        state=ContainerState.RUNNING,
        kube_env=_adapter(),
    )

    assert await _resolve_inspect_pod_ip(record) == "10.9.9.9"


def test_inspect_reports_the_resolved_pod_ip(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.delenv("DOCKER_RT_INSPECT_MODE", raising=False)
    record = ContainerRecord(
        id="local-id",
        name="demo",
        image="busybox:1.36",
        state=ContainerState.RUNNING,
        kube_env=_adapter(),
    )

    result = _to_inspect(record, pod_ip="10.0.0.7")

    assert result["NetworkSettings"]["IPAddress"] == "10.0.0.7"
    assert (
        result["NetworkSettings"]["Networks"]["bridge"]["IPAddress"] == "10.0.0.7"
    )


def test_inspect_without_a_resolved_ip_keeps_the_field_empty(
    monkeypatch: MonkeyPatch,
) -> None:
    """No IP yet must still be a valid inspect payload, not an omitted key."""
    monkeypatch.delenv("DOCKER_RT_INSPECT_MODE", raising=False)
    record = ContainerRecord(
        id="local-id",
        name="demo",
        image="busybox:1.36",
        state=ContainerState.RUNNING,
        kube_env=_adapter(),
    )

    result = _to_inspect(record, pod_ip="")

    assert result["NetworkSettings"]["IPAddress"] == ""


def test_refresh_phase_is_bounded_when_the_control_plane_stalls(monkeypatch):
    """控制面卡住不能把 exec/cp 一起拖死（客户端默认超时是 600s）。

    2026-10-30 本地实测：`pre-api` 抖动时，1 MiB 的 `docker cp` 先卡了 109.6s
    才进入传输。刷新必须有自己的上限，超时就沿用缓存状态。
    """
    import time as _time

    from ..backend import pyromind_sdk_env as envmod

    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-slow"
    adapter.sandbox_status = "running"
    adapter._terminal_phase = None
    adapter._phase_refreshed_at = 0.0

    class _SlowClient:
        # Enforce the per-request timeout like aiohttp does.
        async def get_sandbox(self, *args, **kwargs):
            timeout = kwargs.get("timeout")
            if timeout:
                await asyncio.sleep(timeout)
                raise asyncio.TimeoutError()
            await asyncio.sleep(10)

    adapter._client = _SlowClient()
    monkeypatch.setattr(envmod, "_PHASE_REFRESH_TIMEOUT_S", 0.05)

    started = _time.monotonic()
    phase = asyncio.run(adapter.refresh_phase(force=True))
    elapsed = _time.monotonic() - started

    assert elapsed < 2, f"refresh took {elapsed:.1f}s; it must be bounded"
    assert phase == "Running", "超时后应沿用缓存状态，而不是 Unknown/失败"


def _parallel_adapter(monkeypatch, *, execute_rc=0):
    """PyromindSDK 替身：记录每条 rift put_archive 与每次 exec。"""
    from ..backend import pyromind_sdk_env as envmod

    calls = {"puts": [], "execs": []}

    class _Rift:
        async def put_archive(self, dest, data):
            if isinstance(data, (bytes, bytearray, memoryview)):
                payload = bytes(data)
            elif hasattr(data, "__aiter__"):
                payload = b"".join([chunk async for chunk in data])
            else:
                payload = b"".join(list(data))
            calls["puts"].append((dest, payload))
            return len(payload)

    adapter = PyromindSDK.__new__(PyromindSDK)
    adapter.sandbox_id = "sb-par"
    adapter.rift_ready = True
    adapter._rift_client = _Rift()

    async def _execute(action, cwd="", **kwargs):
        command = action["command"]
        calls["execs"].append(command)
        # mkdir 总是成功，只有"组装"那一步受 execute_rc 控制
        rc = 0 if command.startswith("mkdir") else execute_rc
        return {"output": "", "stderr": "", "returncode": rc}

    adapter.execute = _execute  # type: ignore[method-assign]
    monkeypatch.setattr(envmod, "_CP_PARALLEL_MIN_BYTES", 1)
    monkeypatch.setattr(envmod, "_CP_PART_BYTES", 1 << 20)
    monkeypatch.setattr(envmod, "_CP_STREAMS", 2)
    return adapter, calls


def _one_file_tar(name: str, body: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name=name)
        info.size = len(body)
        info.mode = 0o640
        tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def test_big_single_file_is_split_into_parallel_parts(monkeypatch):
    import asyncio as _asyncio

    body = b"x" * (3 * 1024 * 1024 + 7)  # 1 MiB parts -> 4 parts
    frame = _one_file_tar("big.bin", body)
    adapter, calls = _parallel_adapter(monkeypatch)

    async def source():
        yield frame

    _asyncio.run(adapter.put_archive("/var", source()))

    staging = [dest for dest, _ in calls["puts"]]
    assert staging and all(d.startswith("/tmp/.drt-cp-") for d in staging), staging
    assert len(staging) == 4, "3MiB+7 with 1MiB parts is four part streams"

    # 每个分片都是单成员 tar，名字按序号；拼起来必须等于原文件
    joined = b""
    for index, (_dest, payload) in enumerate(calls["puts"]):
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as tar:
            member = tar.next()
            assert member.name == f"part-{index:05d}"
            joined += tar.extractfile(member).read()
    assert joined == body

    assert calls["execs"][0].startswith("mkdir -p /tmp/.drt-cp-")
    assemble = calls["execs"][-1]
    assert "cat part-*" in assemble
    assert "mv -f payload /var/big.bin" in assemble
    assert "chmod 640 payload" in assemble


def test_directory_archive_stays_one_stream(monkeypatch):
    import asyncio as _asyncio

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, body in (("d/a.txt", b"a"), ("d/b.txt", b"bb")):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    frame = buf.getvalue()
    adapter, calls = _parallel_adapter(monkeypatch)

    async def source():
        yield frame

    _asyncio.run(adapter.put_archive("/var", source()))

    assert [dest for dest, _ in calls["puts"]] == ["/var"]
    assert calls["puts"][0][1] == frame
    assert calls["execs"] == [], "多成员归档不能走分片/组装"


def test_assembly_failure_is_loud_and_cleans_up(monkeypatch):
    import asyncio as _asyncio

    from pyromind_sdk.rift.errors import RiftUnavailable

    body = b"y" * (2 * 1024 * 1024)
    frame = _one_file_tar("big.bin", body)
    adapter, calls = _parallel_adapter(monkeypatch, execute_rc=2)

    async def source():
        yield frame

    try:
        _asyncio.run(adapter.put_archive("/var", source()))
    except RiftUnavailable as exc:
        assert "assembling big.bin failed" in str(exc)
    else:
        raise AssertionError("组装失败必须报错，不能当成功")
    assert any(script.startswith("rm -rf /tmp/.drt-cp-") for script in calls["execs"])

def test_assembly_transport_failure_recovers_when_target_landed(monkeypatch):
    """通道抖动但 assemble 实际已执行完：按目标文件大小核对，视为成功。"""
    import asyncio as _asyncio

    from pyromind_sdk.rift.errors import RiftUnavailable

    body = b"z" * (2 * 1024 * 1024)
    frame = _one_file_tar("big.bin", body)
    adapter, calls = _parallel_adapter(monkeypatch)

    async def flaky_execute(action, cwd="", **kwargs):
        command = action["command"]
        calls["execs"].append(command)
        if command.startswith("mkdir") or command.startswith("rm -rf"):
            return {"output": "", "stderr": "", "returncode": 0}
        if "cat part-*" in command:
            raise RiftUnavailable("exec ended without an exit frame")
        # 校验 exec：目标已就位、大小一致
        return {"output": str(len(body)), "stderr": "", "returncode": 0}

    adapter.execute = flaky_execute  # type: ignore[method-assign]

    async def source():
        yield frame

    _asyncio.run(adapter.put_archive("/var", source()))
    assert any("cat part-*" in e for e in calls["execs"])
    # 已恢复，不需要第二次 assemble
    assert sum("cat part-*" in e for e in calls["execs"]) == 1


def test_assembly_transport_failure_retries_once(monkeypatch):
    """通道抖动且目标没到位：assemble 是幂等的，重试一次即可成功。"""
    import asyncio as _asyncio

    from pyromind_sdk.rift.errors import RiftUnavailable

    body = b"w" * (2 * 1024 * 1024)
    frame = _one_file_tar("big.bin", body)
    adapter, calls = _parallel_adapter(monkeypatch)
    attempts = {"assemble": 0}

    async def flaky_execute(action, cwd="", **kwargs):
        command = action["command"]
        calls["execs"].append(command)
        if command.startswith("mkdir") or command.startswith("rm -rf"):
            return {"output": "", "stderr": "", "returncode": 0}
        if "cat part-*" in command:
            attempts["assemble"] += 1
            if attempts["assemble"] == 1:
                raise RiftUnavailable("exec ended without an exit frame")
            return {"output": "", "stderr": "", "returncode": 0}
        return {"output": "", "stderr": "not there", "returncode": 1}

    adapter.execute = flaky_execute  # type: ignore[method-assign]

    async def source():
        yield frame

    _asyncio.run(adapter.put_archive("/var", source()))
    assert attempts["assemble"] == 2


@pytest.mark.asyncio
async def test_legacy_sandbox_exec_stream_uses_middleware_ws(monkeypatch):
    """老沙箱（rift_enabled=False）exec 回退 middleware exec-stream WS。"""
    from types import SimpleNamespace

    adapter, client = _adapter_with_fake_client()
    adapter.rift_enabled = False
    adapter.rift_ready = False
    seen = {}

    async def fake_fetch(base_url, sandbox_id, api_key, cluster):
        seen["sandbox_id"] = sandbox_id
        seen["base_url"] = base_url
        return "tok", "https://pre-api.pyromind.ai/api/v1", ""

    async def fake_iter(**kwargs):
        seen.update(
            command=kwargs.get("command"),
            cwd=kwargs.get("cwd"),
            tty=kwargs.get("tty"),
        )
        yield SimpleNamespace(type="stdout", data=b"ok\n")
        yield SimpleNamespace(type="exit", data="", returncode=0)

    monkeypatch.setattr(env_mod, "async_fetch_exec_stream_token", fake_fetch)
    monkeypatch.setattr(env_mod, "iter_exec_stream_async", fake_iter)

    chunks = [c async for c in adapter.iter_exec_stream(["echo", "hi"], cwd="/w")]
    assert [c.type for c in chunks] == ["stdout", "exit"]
    assert seen["sandbox_id"] == "sb-0123456789ab"
    assert seen["base_url"] == "https://pre-api.pyromind.ai/api/v1"
    assert seen["command"] == ["echo", "hi"]
    assert seen["cwd"] == "/w"


@pytest.mark.asyncio
async def test_legacy_sandbox_execute_collects_platform_output(monkeypatch):
    from types import SimpleNamespace

    adapter, client = _adapter_with_fake_client()
    adapter.rift_enabled = False
    adapter.rift_ready = False

    async def fake_fetch(base_url, sandbox_id, api_key, cluster):
        return "tok", "https://pre-api.pyromind.ai/api/v1", ""

    async def fake_iter(**kwargs):
        yield SimpleNamespace(type="stdout", data=b"hi\n")
        yield SimpleNamespace(type="stderr", data=b"warn\n")
        yield SimpleNamespace(type="exit", data="", returncode=3)

    monkeypatch.setattr(env_mod, "async_fetch_exec_stream_token", fake_fetch)
    monkeypatch.setattr(env_mod, "iter_exec_stream_async", fake_iter)

    result = await adapter.execute({"command": "echo hi"})
    assert result["returncode"] == 3
    assert result["output"] == "hi\n"
    assert result["stderr"] == "warn\n"


@pytest.mark.asyncio
async def test_legacy_sandbox_connect_rift_skips_ping_gate(monkeypatch):
    """老沙箱没有 rift-client：start 不做 Ping 门禁，也不去取密码。"""
    adapter, _client = _adapter_with_fake_client()
    adapter.rift_enabled = False

    async def _boom():
        raise AssertionError("legacy sandbox must not fetch a rift password")

    monkeypatch.setattr(adapter, "_fetch_rift_password", _boom)
    await adapter.connect_rift()
    assert adapter.rift_ready is False

@pytest.mark.asyncio
async def test_legacy_sandbox_is_not_gated_as_pending():
    """老沙箱没有 rift：ps 状态与 ready 判断都不能因 rift_ready=False 而挂 pending。"""
    from types import SimpleNamespace

    from ..aio_server import _display_status

    record = SimpleNamespace(
        state=ContainerState.RUNNING,
        container_id="cid",
        sandbox_id="sb-0123456789ab",
        kube_env=SimpleNamespace(rift_enabled=False, rift_ready=False),
        sandbox_status="Running",
    )
    from ..backend.pyromind_sdk_env import PyromindSDK

    record.kube_env = PyromindSDK.__new__(PyromindSDK)
    record.kube_env.rift_enabled = False
    record.kube_env.rift_ready = False
    assert _display_status(record) == "running"

@pytest.mark.asyncio
async def test_terminal_channel_selection_for_pyromind_sandboxes():
    """交互 exec 的通道选择：老沙箱→legacy，rift 就绪→rift，新沙箱未就绪→unavailable。"""
    from ..aio_server import _pyromind_terminal_channel
    from ..backend.pyromind_sdk_env import PyromindSDK

    # 非 PyromindSDK 适配器走 attach 路径，调用点已有 isinstance 守卫，
    # 这里不再有 native 分支。
    env = PyromindSDK.__new__(PyromindSDK)
    env.rift_enabled = False
    env.rift_ready = False
    assert _pyromind_terminal_channel(env) == "legacy"

    env.rift_enabled = True
    env.rift_ready = True
    assert _pyromind_terminal_channel(env) == "rift"

    env.rift_ready = False
    assert _pyromind_terminal_channel(env) == "unavailable"


@pytest.mark.asyncio
async def test_legacy_cp_downloads_a_single_file_as_tar():
    """老沙箱 cp 下行（单文件）：files/read 取内容后打包成 tar。"""
    import io
    import tarfile

    adapter, client = _adapter_with_fake_client()
    adapter.rift_enabled = False

    async def fake_stat(_path):
        return {"mode": 0o100644}

    async def fake_read(sandbox_id, path):
        assert (sandbox_id, path) == ("sb-0123456789ab", "/work/app.py")
        return b"print('hi')\n"

    adapter.archive_path_stat = fake_stat
    client.read_file = fake_read

    chunks = [c async for c in adapter.iter_archive_chunks("/work/app.py")]
    payload = b"".join(chunks)
    with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
        names = tar.getnames()
        assert names == ["app.py"]
        assert tar.extractfile("app.py").read() == b"print('hi')\n"


@pytest.mark.asyncio
async def test_legacy_cp_downloads_a_directory_via_execute():
    """老沙箱 cp 下行（目录）：经 execute 跑 tar，输出 base64 解码即 tar 字节。"""
    import base64
    import io
    import tarfile

    adapter, _client = _adapter_with_fake_client()
    adapter.rift_enabled = False

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("cfg")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"abc"))
    tar_bytes = buf.getvalue()

    async def fake_stat(_path):
        return {"mode": 0o040755}

    async def fake_execute(action, cwd="/"):
        assert "tar -C /work -cf - cfg | base64 -w0" in action["command"]
        return {"returncode": 0, "output": base64.b64encode(tar_bytes).decode()}

    adapter.archive_path_stat = fake_stat
    adapter.execute = fake_execute

    chunks = [c async for c in adapter.iter_archive_chunks("/work/cfg")]
    assert b"".join(chunks) == tar_bytes


@pytest.mark.asyncio
async def test_legacy_cp_extracts_into_dirs_and_files():
    """老沙箱 cp 上行：目录用 execute mkdir，普通文件用 files/write。"""
    import io
    import tarfile

    adapter, client = _adapter_with_fake_client()
    adapter.rift_enabled = False
    executed = []
    written = []

    async def fake_execute(action, cwd="/"):
        executed.append(action["command"])
        return {"returncode": 0, "output": ""}

    async def fake_write(sandbox_id, path, data):
        written.append((sandbox_id, path, data))
        return {}

    adapter.execute = fake_execute
    client.write_file = fake_write

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        d = tarfile.TarInfo("logs")
        d.type = tarfile.DIRTYPE
        tar.addfile(d)
        f = tarfile.TarInfo("logs/app.log")
        f.size = 5
        tar.addfile(f, io.BytesIO(b"hello"))

    await adapter.put_archive("/data", buf.getvalue())
    assert any("mkdir -p 'logs'" in cmd or "mkdir -p /data/logs" in cmd for cmd in executed)
    assert written == [("sb-0123456789ab", "/data/logs/app.log", b"hello")]


def test_pyromind_terminal_exchange_uses_portal_base(
    monkeypatch: MonkeyPatch,
) -> None:
    from ..aio_server import _pyromind_terminal_exchange

    monkeypatch.setenv(
        "PYROMIND_BASE_URL", "https://api-portal.pyromind.ai/api/v1"
    )
    monkeypatch.delenv("PYROMIND_API_KEY", raising=False)
    monkeypatch.setenv("PYROMIND_CLUSTER", "us-west-2")

    base, cluster, api_key = _pyromind_terminal_exchange()

    assert base == "https://api-portal.pyromind.ai/api/v1"
    assert cluster == "us-west-2"
    assert api_key == ""


def test_pyromind_terminal_url_carries_command_and_size() -> None:
    """``docker exec -it <cid> <cmd>`` must reach the PTY as an argv.

    Without this the terminal side would open its login shell and the command
    the user typed would be silently dropped.
    """
    from pyromind_sdk.terminal import build_terminal_websocket_url

    url = build_terminal_websocket_url(
        "https://api-us-west-2.pyromind.ai/api/v1",
        "sb-0123456789ab",
        cols=132,
        rows=43,
        command=["bash", "-l"],
        cwd="/workspace",
    )

    assert url.startswith(
        "wss://api-us-west-2.pyromind.ai/api/v1/sandboxes/sb-0123456789ab/terminal?"
    )
    assert "cols=132&rows=43" in url
    assert "command=bash" in url


@pytest.mark.asyncio
async def test_legacy_put_archive_rejects_escaping_members():
    """老沙箱 cp 上传：tar 里带 ../ 的成员必须在写盘前被拒绝。"""
    import io
    import tarfile

    adapter, client = _adapter_with_fake_client()

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        data = b"pwned"
        info = tarfile.TarInfo(name="../etc/cron.d/x")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))

    with pytest.raises(ValueError, match="unsafe path"):
        await adapter._put_archive_legacy("/tmp/dest", buffer.getvalue())
    client.write_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_rift_not_ready_exec_falls_back_to_middleware(caplog, monkeypatch):
    """rift 未就绪：exec 静默回退 middleware，只留一行 WARNING。"""
    adapter, client = _adapter_with_fake_client()
    adapter.rift_enabled = True
    adapter.rift_ready = False
    calls = []

    async def fake_fetch(base_url, sandbox_id, api_key, cluster):
        return "tok", "https://pre-api.pyromind.ai/api/v1", ""

    async def fake_iter(**kwargs):
        calls.append(True)
        yield SimpleNamespace(type="stdout", data=b"ok\n")
        yield SimpleNamespace(type="exit", data="", returncode=0)

    monkeypatch.setattr(env_mod, "async_fetch_exec_stream_token", fake_fetch)
    monkeypatch.setattr(env_mod, "iter_exec_stream_async", fake_iter)

    with caplog.at_level(logging.WARNING, logger="docker_rt.test"):
        chunks = [c async for c in adapter.iter_exec_stream(["echo", "hi"])]

    assert [c.type for c in chunks] == ["stdout", "exit"]
    assert chunks[-1].channel == "middleware"
    assert calls == [True]
    assert any("rift_not_ready" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_rift_open_failure_falls_back_to_middleware(caplog, monkeypatch):
    """open 阶段失败（命令一定没跑）时回退 middleware，并记录原因。"""
    from pyromind_sdk.rift.errors import RiftUnavailable

    adapter, client = _adapter_with_fake_client()
    adapter.rift_enabled = True
    adapter.rift_ready = True
    adapter._rift_client = SimpleNamespace(
        open_exec=AsyncMock(side_effect=RiftUnavailable("gateway timeout"))
    )
    seen = {"middleware": 0}

    async def fake_fetch(base_url, sandbox_id, api_key, cluster):
        return "tok", "https://pre-api.pyromind.ai/api/v1", ""

    async def fake_iter(**kwargs):
        seen["middleware"] += 1
        yield SimpleNamespace(type="exit", data="", returncode=0)

    monkeypatch.setattr(env_mod, "async_fetch_exec_stream_token", fake_fetch)
    monkeypatch.setattr(env_mod, "iter_exec_stream_async", fake_iter)

    with caplog.at_level(logging.WARNING, logger="docker_rt.test"):
        chunks = [c async for c in adapter.iter_exec_stream(["echo", "hi"])]

    assert seen["middleware"] == 1
    assert chunks[-1].type == "exit"
    assert any("gateway timeout" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_rift_stream_failure_after_open_does_not_fall_back(monkeypatch):
    """open 之后断流只报错：命令可能已经跑过，绝不回退重跑。"""
    from pyromind_sdk.rift.errors import RiftUnavailable

    adapter, client = _adapter_with_fake_client()
    adapter.rift_enabled = True
    adapter.rift_ready = True

    class _Session:
        async def frames(self):
            raise RiftUnavailable("stream lost")
            yield  # pragma: no cover

        async def close_stdin(self):
            return None

    adapter._rift_client = SimpleNamespace(
        open_exec=AsyncMock(return_value=_Session())
    )

    async def fake_fetch(*args, **kwargs):
        raise AssertionError("started exec must never be re-run on middleware")

    async def fake_iter(*args, **kwargs):
        raise AssertionError("started exec must never be re-run on middleware")
        yield  # pragma: no cover

    monkeypatch.setattr(env_mod, "async_fetch_exec_stream_token", fake_fetch)
    monkeypatch.setattr(env_mod, "iter_exec_stream_async", fake_iter)

    with pytest.raises(RiftUnavailable):
        async for _chunk in adapter.iter_exec_stream(["echo", "hi"]):
            pass
