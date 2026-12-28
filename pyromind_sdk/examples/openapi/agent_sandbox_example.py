
from __future__ import annotations

import logging
import os
import sys
import time
from typing import Optional

import pytest

from pyromind_sdk.client.base import PyroMindAPIError
from pyromind_sdk.client.models import (
    ResourceConfig,
    SandboxRequest,
    SandboxResponse,
    SandboxStartType,
    SandboxStatus,
    SandboxType,
)
from pyromind_sdk.client.sandbox import SandboxClient

logger = logging.getLogger("pyromind_sdk.examples.agent_sandbox_smoke_test")

pytestmark = pytest.mark.skipif(
    not os.getenv("PYROMIND_API_KEY"),
    reason="requires PYROMIND_API_KEY and a live cluster",
)


# ---------------------------------------------------------------- helpers
def _new_client() -> SandboxClient:
    return SandboxClient()


def _agent_request(*, name: str, cpu: str = "1", memory: str = "2Gi") -> SandboxRequest:
    return SandboxRequest(
        sandbox_type=SandboxType.AGENT,
        name=name,
        image=os.getenv("PYROMIND_AGENT_IMAGE", "pyromind-registry-vpc.cn-shanghai.cr.aliyuncs.com/pyromind/ubuntu:24.04"),
        command=["sleep", "infinity"],
        resources=ResourceConfig(cpu=cpu, memory=memory),
    )

def _agent_request_tag(
    *, name: str, snapshot_tag: str, cpu: str = "1", memory: str = "2Gi"
) -> SandboxRequest:
    # 快照启动沿用 tag 所属模板的命令/镜像/挂载，不能再传 command/env/mounts
    return SandboxRequest(
        sandbox_type=SandboxType.AGENT,
        name=name,
        start_type=SandboxStartType.SNAPSHOT,
        snapshot_tag=snapshot_tag,
        resources=ResourceConfig(cpu=cpu, memory=memory),
    )


def _wait_running(
    client: SandboxClient, sandbox_id: str, timeout: int = 600, interval: int = 3
) -> SandboxResponse:
    """轮询到 Running；failed/error 或超时直接抛错。"""
    deadline = time.monotonic() + timeout
    last: Optional[SandboxResponse] = None
    while time.monotonic() < deadline:
        last = client.get_sandbox(sandbox_id)
        status = (last.status or "").lower()
        if status == SandboxStatus.RUNNING.value:
            return last
        if status in {SandboxStatus.ERROR.value, "failed"}:
            raise RuntimeError(
                f"agent sandbox {sandbox_id} went {status}: {last.fail_reason or '-'}"
            )
        time.sleep(interval)
    raise TimeoutError(
        f"agent sandbox {sandbox_id} not running after {timeout}s "
        f"(last={last.status if last else '?'})"
    )


def _cleanup(client: SandboxClient, sandbox_id: str) -> None:
    """失败清理：Running 先 pause（平台只允许删非 Running），再 delete。"""
    try:
        sandbox = client.get_sandbox(sandbox_id)
        if (sandbox.status or "").lower() == SandboxStatus.RUNNING.value:
            client.pause(sandbox_id)
        client.delete(sandbox_id)
        logger.info(f"cleanup deleted agent id={sandbox_id}")
    except Exception:
        logger.warning(f"cleanup failed for {sandbox_id}", exc_info=True)


@pytest.fixture
def running_agent() -> tuple[SandboxClient, str]:
    """建一个 Running 的 agent 沙箱，用例结束（或失败）自动删除。"""
    client = _new_client()
    sandbox = client.create(_agent_request(name=f"agent-smoke-{int(time.time())}"))
    try:
        _wait_running(client, sandbox.id)
        yield client, sandbox.id
    finally:
        _cleanup(client, sandbox.id)


# ---------------------------------------------------------------- tests
class TestAgentSandbox:
    def test_create_agent(self) -> None:
        """1. 创建 agent 类型沙箱并等到 Running。"""
        client = _new_client()
        sandbox = client.create(_agent_request(name=f"agent-smoke-{int(time.time())}"))
        try:
            ready = _wait_running(client, sandbox.id)
            assert ready.type == SandboxType.AGENT
            assert (ready.status or "").lower() == SandboxStatus.RUNNING.value
            logger.info(f"agent running id={ready.id} name={ready.name}")
        finally:
            _cleanup(client, sandbox.id)
            # pass

    def test_create_agent_tag(self) -> None:
        """1. 创建源 agent → 打快照 → 用新快照创建 agent 并等到 Running。"""
        client = _new_client()
        source_id: Optional[str] = None
        clone_id: Optional[str] = None
        try:
            source = client.create(_agent_request(name=f"agent-smoke-src-{int(time.time())}"))
            source_id = source.id
            _wait_running(client, source.id)

            before_tags = {item.name for item in client.list_snapshots(source.id)}
            client.create_snapshot(source.id)
            _wait_running(client, source.id)
            new_tags = [
                item.name
                for item in client.list_snapshots(source.id)
                if item.name and item.name not in before_tags
            ]
            assert new_tags, f"no new snapshot tag created for {source.id}"
            tag = sorted(new_tags)[-1]
            logger.info(f"agent snapshot ready id={source.id} tag={tag}")

            sandbox = client.create(
                _agent_request_tag(
                    name=f"agent-smoke-tag-{int(time.time())}",
                    snapshot_tag=tag,
                )
            )
            clone_id = sandbox.id
            ready = _wait_running(client, sandbox.id)
            assert ready.type == SandboxType.AGENT
            assert (ready.status or "").lower() == SandboxStatus.RUNNING.value
            assert ready.start_type == SandboxStartType.SNAPSHOT
            logger.info(
                f"agent running from snapshot id={ready.id} tag={tag} name={ready.name}"
            )
        finally:
            for sandbox_id in (clone_id, source_id):
                if sandbox_id:
                    _cleanup(client, sandbox_id)

    def test_update_agent(self, running_agent: tuple[SandboxClient, str]) -> None:
        """2. 修改 agent 类型（改名 + 2C4G），agent 会重建模板/Actor。"""
        client, sandbox_id = running_agent
        new_name = f"agent-smoke-edit-{int(time.time())}"
        updated = client.update(
            sandbox_id,
            SandboxRequest(
                sandbox_type=SandboxType.AGENT,
                name=new_name,
                resources=ResourceConfig(cpu="2", memory="4Gi"),
            ),
        )
        assert updated.name == new_name

    def test_exec_command(self, running_agent: tuple[SandboxClient, str]) -> None:
        """5. exec_command：字符串命令走 /bin/sh -c，返回 stdout 与退出码。"""
        client, sandbox_id = running_agent
        result = client.exec_command(sandbox_id, "printf 'hello-agent'")
        assert result.returncode == 0, (
            f"exec failed returncode={result.returncode} "
            f"stderr={result.stderr!r} exception_info={result.exception_info!r}"
        )
        assert "hello-agent" in result.output
        logger.info(
            f"agent exec_command id={sandbox_id} returncode={result.returncode} "
            f"channel={result.channel}"
        )

    def test_exec_command_stream(self, running_agent: tuple[SandboxClient, str]) -> None:
        """6. exec_command_stream：分别收到 stdout/stderr 与最终 exit 帧。"""
        client, sandbox_id = running_agent
        chunks = list(
            client.exec_command_stream(
                sandbox_id,
                "printf 'out-1'; printf 'err-1' >&2; exit 7",
                timeout=30,
            )
        )
        stdout = "".join(
            chunk.data.decode("utf-8", "replace")
            if isinstance(chunk.data, bytes)
            else str(chunk.data)
            for chunk in chunks
            if chunk.type == "stdout"
        )
        stderr = "".join(
            chunk.data.decode("utf-8", "replace")
            if isinstance(chunk.data, bytes)
            else str(chunk.data)
            for chunk in chunks
            if chunk.type == "stderr"
        )
        exits = [chunk for chunk in chunks if chunk.type == "exit"]
        assert "out-1" in stdout
        assert "err-1" in stderr
        assert len(exits) == 1
        assert exits[0].returncode == 7
        logger.info(
            f"agent exec_command_stream id={sandbox_id} "
            f"returncode={exits[0].returncode} channel={exits[0].channel}"
        )

    def test_pause(self, running_agent: tuple[SandboxClient, str]) -> None:
        """3. 暂停：agent 暂停 = 删除 Actor，返回 Stopped。"""
        client, sandbox_id = running_agent
        response = client.pause(sandbox_id)
        assert (response.status or "").lower() == SandboxStatus.STOPPED.value
        logger.info(f"agent paused id={sandbox_id} status={response.status}")

    def test_delete(self, running_agent: tuple[SandboxClient, str]) -> None:
        """4. 删除：平台只允许删非 Running，先 pause 再 delete 并确认 404。"""
        client, sandbox_id = running_agent
        paused = client.pause(sandbox_id)
        assert (paused.status or "").lower() == SandboxStatus.STOPPED.value
        client.delete(sandbox_id)
        with pytest.raises(PyroMindAPIError):
            client.get_sandbox(sandbox_id)
        logger.info(f"agent deleted id={sandbox_id}")


# ---------------------------------------------------------------- 整条冒烟
def run_smoke() -> bool:
    """不走 pytest 的顺序冒烟；返回是否全部通过。"""
    client = _new_client()
    sandbox: Optional[SandboxResponse] = None
    try:
        sandbox = client.create(_agent_request(name=f"agent-smoke-{int(time.time())}"))
        _wait_running(client, sandbox.id)
        logger.info(f"agent created id={sandbox.id}")

        exec_result = client.exec_command(sandbox.id, "printf 'hello-agent'")
        assert exec_result.returncode == 0, (
            f"exec_command failed returncode={exec_result.returncode} "
            f"stderr={exec_result.stderr!r} exception_info={exec_result.exception_info!r}"
        )
        assert "hello-agent" in exec_result.output
        logger.info(
            f"agent exec_command id={sandbox.id} returncode={exec_result.returncode} "
            f"channel={exec_result.channel}"
        )

        chunks = list(
            client.exec_command_stream(
                sandbox.id,
                "printf 'out-1'; printf 'err-1' >&2; exit 7",
                timeout=30,
            )
        )
        stdout = "".join(
            chunk.data.decode("utf-8", "replace")
            if isinstance(chunk.data, bytes)
            else str(chunk.data)
            for chunk in chunks
            if chunk.type == "stdout"
        )
        stderr = "".join(
            chunk.data.decode("utf-8", "replace")
            if isinstance(chunk.data, bytes)
            else str(chunk.data)
            for chunk in chunks
            if chunk.type == "stderr"
        )
        exits = [chunk for chunk in chunks if chunk.type == "exit"]
        assert "out-1" in stdout and "err-1" in stderr
        assert len(exits) == 1 and exits[0].returncode == 7
        logger.info(
            f"agent exec_command_stream id={sandbox.id} "
            f"returncode={exits[0].returncode} channel={exits[0].channel}"
        )

        new_name = f"{sandbox.name}-edit"
        updated = client.update(
            sandbox.id,
            SandboxRequest(
                sandbox_type=SandboxType.AGENT,
                name=new_name,
                resources=ResourceConfig(cpu="2", memory="4Gi"),
            ),
        )
        assert updated.name == new_name, f"name not applied: {updated.name!r}"
        _wait_running(client, sandbox.id)
        logger.info(f"agent updated id={sandbox.id}")

        paused = client.pause(sandbox.id)
        assert (paused.status or "").lower() == SandboxStatus.STOPPED.value
        logger.info(f"agent paused id={sandbox.id}")

        client.delete(sandbox.id)
        logger.info(f"agent deleted id={sandbox.id}")
        sandbox = None
    except Exception:
        logger.error("agent sandbox smoke test FAILED", exc_info=True)
        if sandbox is not None:
            _cleanup(client, sandbox.id)
        return False
    logger.info("agent sandbox smoke test PASSED")
    return True


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    sys.exit(0 if run_smoke() else 1)
