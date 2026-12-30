"""SDK 客户端 exec 的 rift 传输适配。

与 docker-rt 共用同一个 :class:`RiftWsClient`（``/v1/exec`` WS 隧道 +
per-sandbox 密码），只负责把 ``ExecFrame`` 翻译成
:class:`SandboxExecStreamChunk`。这里严格区分两类失败：

* **exec 请求发出前**（DNS/TCP/TLS/WS 握手/鉴权）：抛
  :class:`RiftExecUnavailable`，调用方可以安全回退 middleware —— 命令一定
  没跑过。
* **exec 请求发出后**：一律抛 :class:`SandboxExecStreamError`，绝不回退，
  避免同一条命令在 middleware 上再跑一遍。
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
from typing import Any, AsyncIterator, Iterator, Optional, Sequence, Union

import aiohttp

from ..client.models import SandboxExecStreamChunk
from ..exec_stream import SandboxExecStreamError
from ..log_redaction import redact_text
from .config import RiftConfig
from .errors import (
    RiftError,
    RiftPermissionDenied,
    RiftUnauthenticated,
)
from .ws_client import RiftWsClient

logger = logging.getLogger("pyromind_sdk.rift.exec")

#: 默认建连超时（DNS/TCP/TLS/WS 握手 + auth_ok + open 帧）；可由调用方覆盖。
#: 命令执行阶段不设超时。
_OPEN_TIMEOUT_S = 15.0

_SYNC_QUEUE_SIZE = 64

#: _rift_exec_target 的内部 reason 标记 → 可读说明。
_RIFT_TARGET_REASON_TEXT = {
    "gateway_not_configured": "rift-gateway is not configured for this cluster",
    "legacy_sandbox": "this is a legacy sandbox without rift enabled",
    "no_rift_credential": "this sandbox has no rift credential",
}


def describe_rift_target_failure(
    reason: str, *, operation: str = "exec"
) -> str:
    """把 _rift_exec_target 的内部 reason 翻译成可读的失败消息。"""
    text = str(reason or "").strip()
    detail = _RIFT_TARGET_REASON_TEXT.get(text)
    if detail:
        return (
            f"cannot route this {operation} through rift-gateway: "
            f"{detail} ({text})"
        )
    if text.startswith("credential_lookup_failed"):
        return (
            f"cannot route this {operation} through rift-gateway: "
            f"failed to look up the sandbox rift credential ({text})"
        )
    if text.startswith("sandbox_not_running"):
        status = text.split(":", 1)[1].strip() if ":" in text else ""
        suffix = f" (status={status})" if status else ""
        return (
            f"cannot route this {operation} through rift-gateway: "
            f"sandbox is not running{suffix}"
        )
    return (
        f"cannot route this {operation} through rift-gateway: "
        f"{text or 'unknown reason'}"
    )


class RiftExecUnavailable(RuntimeError):
    """exec 请求尚未发出就失败；调用方可以安全回退 middleware。"""

    def __init__(self, reason: str) -> None:
        self.reason = redact_text(reason)
        super().__init__(self.reason)


class RiftExecAuthRejected(RiftExecUnavailable):
    """per-sandbox 密码被网关拒绝；调用方可以重取一次凭据后重试。"""


def _normalize_argv(command: Union[str, Sequence[str], list]) -> list[str]:
    """字符串按 middleware 同口径走 ``/bin/sh -c``，列表原样保留。"""
    if isinstance(command, str):
        return ["/bin/sh", "-c", command]
    if isinstance(command, (list, tuple)):
        return [str(part) for part in command]
    raise SandboxExecStreamError(
        f"unsupported command type: {type(command).__name__}"
    )


async def async_iter_rift_exec(
    *,
    cfg: RiftConfig,
    credential: str,
    sandbox_id: str,
    command: Union[str, Sequence[str], list],
    cwd: str = "",
    connect_timeout: Optional[float] = None,
    tty: bool = False,
) -> AsyncIterator[SandboxExecStreamChunk]:
    """通过 rift-gateway 跑一条命令，按块产出 stdout/stderr/exit。

    ``connect_timeout`` 只限制建连/握手阶段（含 auth_ok 与 open 帧），
    命令开始执行后不再设执行超时。
    """
    argv = _normalize_argv(command)
    open_timeout = (
        _OPEN_TIMEOUT_S if connect_timeout is None else float(connect_timeout)
    )
    client = RiftWsClient(cfg, credential, sandbox_id)
    try:
        try:
            session = await asyncio.wait_for(
                client.open_exec(
                    argv,
                    cwd=cwd or "",
                    tty=bool(tty),
                    stdin=False,
                    # 外层 wait_for 给总预算；内层用默认单步超时，避免
                    # ws_connect 与 auth_ok 各拿一份总预算。
                    handshake_timeout=None,
                ),
                timeout=open_timeout,
            )
        except asyncio.TimeoutError as exc:
            raise RiftExecUnavailable("rift gateway handshake timed out") from exc
        except (RiftUnauthenticated, RiftPermissionDenied) as exc:
            raise RiftExecAuthRejected(
                f"rift gateway rejected the sandbox credential: {exc}"
            ) from exc
        except RiftError as exc:
            raise RiftExecUnavailable(f"rift gateway unreachable: {exc}") from exc
        except (aiohttp.ClientError, OSError) as exc:
            raise RiftExecUnavailable(
                f"rift gateway unreachable: {type(exc).__name__}: {exc}"
            ) from exc

        # 到这里 open 帧已经发出，命令可能已经开始执行：失败只能报错。
        incoming: "asyncio.Queue[tuple[str, Any]]" = asyncio.Queue()

        async def _pump() -> None:
            try:
                async for frame in session.frames():
                    await incoming.put(("frame", frame))
            except BaseException as exc:  # noqa: BLE001 - 原样交给消费方
                await incoming.put(("error", exc))
            finally:
                await incoming.put(("end", None))

        pump = asyncio.create_task(_pump())
        saw_exit = False
        try:
            while True:
                kind, payload = await incoming.get()
                if kind == "end":
                    break
                if kind == "error":
                    exc = payload
                    if isinstance(exc, (RiftUnauthenticated, RiftPermissionDenied)):
                        raise SandboxExecStreamError(
                            f"rift exec stream rejected: {exc}"
                        ) from exc
                    if isinstance(exc, RiftError):
                        raise SandboxExecStreamError(
                            f"rift exec stream lost: {exc}"
                        ) from exc
                    raise SandboxExecStreamError(
                        f"rift exec stream failed: {type(exc).__name__}: {exc}"
                    ) from exc
                frame = payload
                body = frame.WhichOneof("body")
                if body == "stdout":
                    yield SandboxExecStreamChunk(
                        type="stdout", data=frame.stdout, channel="rift"
                    )
                elif body == "stderr":
                    yield SandboxExecStreamChunk(
                        type="stderr", data=frame.stderr, channel="rift"
                    )
                elif body == "exit":
                    saw_exit = True
                    yield SandboxExecStreamChunk(
                        type="exit",
                        data="",
                        returncode=int(frame.exit.code),
                        channel="rift",
                    )
                    return
            if not saw_exit:
                raise SandboxExecStreamError(
                    "rift exec stream ended without an exit frame"
                )
        finally:
            pump.cancel()
            try:
                await session.cancel()
            except Exception:  # noqa: BLE001
                pass
    finally:
        try:
            await client.close()
        except Exception:  # noqa: BLE001
            pass


def iter_rift_exec(
    *,
    cfg: RiftConfig,
    credential: str,
    sandbox_id: str,
    command: Union[str, Sequence[str], list],
    cwd: str = "",
    connect_timeout: Optional[float] = None,
    tty: bool = False,
    stop_event: Optional[threading.Event] = None,
) -> Iterator[SandboxExecStreamChunk]:
    """同步版本：在后台线程里跑 async 实现，按序产出块。"""
    events: "queue.Queue[tuple[str, Any]]" = queue.Queue(
        maxsize=_SYNC_QUEUE_SIZE
    )
    stop_event = stop_event or threading.Event()

    def _put(kind: str, payload: Any, *, terminal: bool = False) -> None:
        if terminal:
            try:
                events.put((kind, payload), timeout=0.5)
            except queue.Full:
                pass
            return
        while not stop_event.is_set():
            try:
                events.put((kind, payload), timeout=0.2)
                return
            except queue.Full:
                continue

    def runner() -> None:
        async def run() -> None:
            async for chunk in async_iter_rift_exec(
                cfg=cfg,
                credential=credential,
                sandbox_id=sandbox_id,
                command=command,
                cwd=cwd,
                connect_timeout=connect_timeout,
                tty=tty,
            ):
                _put("chunk", chunk)

        try:
            asyncio.run(run())
        except BaseException as exc:  # noqa: BLE001 - 由消费方重新抛出
            _put("error", exc)
        finally:
            _put("end", None, terminal=True)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    try:
        while True:
            try:
                kind, payload = events.get(timeout=0.2)
            except queue.Empty:
                if not thread.is_alive():
                    break
                continue
            if kind == "end":
                break
            if kind == "error":
                raise payload
            yield payload
    finally:
        stop_event.set()
