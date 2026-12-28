"""agent sandbox 的启动方式（image / snapshot）在 SDK 请求模型中的序列化。"""

from __future__ import annotations

from pyromind_sdk.client.models import (
    SandboxRequest,
    SandboxStartType,
    SandboxType,
)


def test_sandbox_type_from_api_accepts_agent():
    assert SandboxType.from_api("agent") is SandboxType.AGENT


def test_agent_snapshot_start_serializes():
    request = SandboxRequest(
        sandbox_type="agent",
        name="agent-1",
        start_type="snapshot",
        snapshot_tag="snap-1",
    )
    payload = request.model_dump(mode="json", exclude_none=True)

    assert payload["sandbox_type"] == "agent"
    assert payload["start_type"] == "snapshot"
    assert payload["snapshot_tag"] == "snap-1"


def test_agent_image_start_serializes():
    request = SandboxRequest(
        sandbox_type=SandboxType.AGENT,
        name="agent-1",
        image="registry.example.com/app:1",
        start_type=SandboxStartType.IMAGE,
    )
    payload = request.model_dump(mode="json", exclude_none=True)

    assert payload["start_type"] == "image"
    assert "snapshot_tag" not in payload
