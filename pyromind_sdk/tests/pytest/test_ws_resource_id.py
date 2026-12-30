"""WS/资源 id：SDK 侧的「格式 + 长度」校验。

形态不对时不该发出请求，也不该改变 URL 结构。校验口径与生成方（middleware
``generate_sandbox_id``：``sb-`` + 12 位小写 hex，总长 15）严格一致。
"""

from __future__ import annotations

import pytest

from pyromind_sdk.common.utils import (
    SANDBOX_ID_MAX_LENGTH,
    ensure_valid_sandbox_id,
    is_valid_sandbox_id,
)

#: 实测被塞进 URL 的 HTML 片段（URL 解码后）
HTML_PAYLOAD = '<a href="www.baidu.com">sb-4fa696b7586a</a>'

VALID_IDS = ["sb-0123456789ab", "sb-4fa696b7586a", "sb-ffffffffffff"]

INVALID_IDS = [
    HTML_PAYLOAD,
    "",
    "sb_0123456789ab",
    "sb-custom-1",
    "sb-1",
    "sb-0123456789abc",
    "SB-0123456789AB",
    "sb-0123456789ABC",
    "sandbox-0123456789ab",
    "sb-1/../../sb-2",
    "sb-*",
    "sb-" + "a" * SANDBOX_ID_MAX_LENGTH,
    None,
    42,
]


@pytest.mark.parametrize("value", VALID_IDS)
def test_accepts_platform_generated_ids(value) -> None:
    assert is_valid_sandbox_id(value)


@pytest.mark.parametrize("value", INVALID_IDS)
def test_rejects_anything_else(value) -> None:
    assert not is_valid_sandbox_id(value)


def test_length_spec_matches_the_generator() -> None:
    """长度与生成规格一致（sb- + 12 位 hex = 15），过长/过短都拒。"""
    assert SANDBOX_ID_MAX_LENGTH == 15
    assert is_valid_sandbox_id("sb-" + "a" * 12)
    assert not is_valid_sandbox_id("sb-" + "a" * 11)
    assert not is_valid_sandbox_id("sb-" + "a" * 13)


def test_error_message_does_not_echo_control_chars() -> None:
    """错误信息会进日志/终端，回显前必须去掉控制字符。"""
    with pytest.raises(ValueError) as exc:
        ensure_valid_sandbox_id("sb-1\n\x00evil", action="exec")

    message = str(exc.value)
    assert "\n" not in message and "\x00" not in message
