"""Sandbox 流式命令执行的异常定义。

exec / exec-stream 只走 rift-gateway；本模块只保留公共异常类型，
旧的 k8s_middleware exec-stream WebSocket 客户端已移除。
"""

from __future__ import annotations

from typing import Optional

from .log_redaction import redact_text


class SandboxExecStreamError(RuntimeError):
    """Raised when the streaming exec endpoint reports a terminal error.

    The message is redacted here, because aiohttp's connection errors quote the
    request back and this text is shown to the user by ``docker build`` /
    ``docker exec`` without going through logging.
    """

    def __init__(self, message: str, code: Optional[str] = None) -> None:
        super().__init__(redact_text(message))
        self.code = code
