"""SDK-side 60KB limit for ``SandboxRequest.command``."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from pyromind_sdk.client.models import (
    SANDBOX_COMMAND_MAX_BYTES,
    SandboxRequest,
    SandboxType,
)


def test_command_at_or_below_the_limit_is_accepted() -> None:
    # JSON adds brackets/quotes (4 bytes), so this stays just under 60KB.
    command = ["x" * (SANDBOX_COMMAND_MAX_BYTES - 4)]
    request = SandboxRequest(sandbox_type=SandboxType.CUSTOM, command=command)
    assert request.command == command


def test_command_over_the_limit_is_rejected_with_a_clear_prompt() -> None:
    with pytest.raises(ValidationError) as caught:
        SandboxRequest(
            sandbox_type=SandboxType.CUSTOM,
            command=["x" * SANDBOX_COMMAND_MAX_BYTES],
        )

    message = str(caught.value)
    assert "60KB" in message
    assert str(SANDBOX_COMMAND_MAX_BYTES) in message


def test_entrypoint_over_the_limit_is_rejected_too() -> None:
    with pytest.raises(ValidationError) as caught:
        SandboxRequest(
            sandbox_type=SandboxType.CUSTOM,
            entrypoint=["x" * SANDBOX_COMMAND_MAX_BYTES],
        )

    message = str(caught.value)
    assert "entrypoint" in message
    assert "60KB" in message


def test_omitted_command_is_still_optional() -> None:
    request = SandboxRequest(sandbox_type=SandboxType.CUSTOM)
    assert request.command is None
