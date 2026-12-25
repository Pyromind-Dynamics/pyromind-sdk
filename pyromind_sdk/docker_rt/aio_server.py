"""aiohttp Docker Engine API daemon (Unix socket / TCP + exec Upgrade)."""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import os
import random
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, AsyncIterator

from aiohttp import WSMsgType, web
from aiohttp.client_exceptions import ClientConnectionResetError

from .api.system import API_VERSION, MIN_API_VERSION  # noqa: E402
from .backend.archive import (  # noqa: E402
    TarHead,
    iter_archive_chunks,
    path_stat,
    put_archive,
    scan_tar_head,
)
import uuid
from .backend.events import EventBus  # noqa: E402
from .backend.exec_utils import (  # noqa: E402
    argv_with_exec_cwd,
    argv_with_exec_env,
    argv_with_exec_handshake,
    argv_with_exec_user,
)
from .backend.reconcile import (  # noqa: E402
    _container_state_from_status,
    reconcile_pyromind_sandboxes,
)
from .backend.runtime import (  # noqa: E402
    DEFAULT_KUBE_CONTEXT,
    DEFAULT_IMAGE,
    DEFAULT_NAMESPACE,
    docker_rt_pod_meta,
    mount_summary,
    parse_binds,
    parse_env_list,
    port_summary,
    resolve_kubeconfig,
    resolve_namespace,
    start_kube_environment,
)
from .backend.socklock import assert_socket_available  # noqa: E402
from .backend.store import (  # noqa: E402
    ContainerState,
    ContainerStore,
    container_wait_condition_met,
)
from .backend.container_map import remove_mapping, set_mapping  # noqa: E402
from .backend.stream_framing import frame_stderr, frame_stdout  # noqa: E402
from .backend.portforward import (  # noqa: E402
    PortForwarder,
    PublishedBinding,
    parse_publish_spec,
    probe_pod_network,
    published_to_network_settings,
    resolve_port_forward_mode,
)
from .backend.volumes import (  # noqa: E402
    VolumeStore,
    to_volume_inspect,
    to_volume_list,
)
from .backend.networks import (  # noqa: E402
    NetworkStore,
    to_network_inspect,
    to_network_list_item,
)
from .backend.service_dns import (  # noqa: E402
    create_service_for_pod,
    delete_service,
    read_pod_uid,
    resolve_service_name,
)
from .backend.resources import (  # noqa: E402
    quantity_to_bytes,
    quantity_to_nano_cpus,
    resolve_cpu_resources,
    resolve_memory_resources,
)
from .backend.pyromind_sdk_env import (  # noqa: E402
    SANDBOX_TYPE_LABEL,
    PyromindSDK,
    call_environment_method,
    call_maybe_async,
    close_sandbox_client,
    get_sandbox_client,
    normalize_sandbox_type,
    resolve_docker_rt_sandbox_type,
)
from ..rift.config import load_rift_config  # noqa: E402
from ..rift.errors import (  # noqa: E402
    RiftError,
    RiftPermissionDenied,
    RiftUnauthenticated,
    RiftUnavailable,
)
from .bootstrap import check_connection, print_connected  # noqa: E402
from .register_context import (  # noqa: E402
    ensure_docker_rt_context,
    restore_main as restore_docker_context,
)
from .api import images as images_mod  # noqa: E402
from pyromind_sdk.client.base import format_exception_message  # noqa: E402
from pyromind_sdk.log_redaction import (  # noqa: E402
    RedactionFilter,
    redact,
    redact_text,
)
from pyromind_sdk.client.trace import (  # noqa: E402
    TRACE_ID_HEADER,
    ensure_trace_id,
    TraceIdFilter,
    install_console_logging,
    new_trace_id,
    reset_trace_id,
    set_trace_id,
)
from pyromind_sdk.token import TokenError  # noqa: E402

logger = logging.getLogger("docker_rt")

#: 日志里单条 body 的最大长度（超出只报字节数）
_LOG_BODY_MAX = 2000
#: How long one write to a streaming client may block before it is considered gone.
#:
#: A stalled flow — Wi-Fi dropped, or a local proxy that keeps the socket open but
#: forwards nothing — makes ``drain()`` wait forever. Without this bound the
#: build loop stops there: the sandbox is never released and the result is never
#: delivered (2026-10-23, real report: kaniko had finished, the daemon was alive
#: and answering ``_ping`` in 12 ms, yet the build never completed).
BUILD_WRITE_TIMEOUT_S = 60.0
#: How much of a one-shot exec's output is kept for the result log line.
#:
#: Only the *non-interactive* command channel is captured (``docker exec CID
#: CMD``, the terminal fallback, foreground ``docker run``): those have a
#: beginning, an end and an exit code. An interactive PTY has none of that —
#: it is one continuous byte stream — so it only ever gets "connected" and
#: "exited" lines (see ``_hijack_rift_terminal``).
_EXEC_OUTPUT_PREVIEW_MAX = 2000


def _compact(value: Any) -> Any:
    """去掉 JSON 里的空值（``""``/``null``/``[]``/``{}``/``0``/``false``）。

    ``docker run`` 的 create 体会带一长串默认值（几十个空字段），
    不压缩的话日志里一行两千字符、关键信息（Image / Binds / GPU）全被淹没。
    """
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            compact = _compact(item)
            if compact in (None, "", [], {}, 0, False):
                continue
            out[key] = compact
        return out
    if isinstance(value, list):
        return [_compact(item) for item in value]
    return value


def _log_preview(payload: Any, *, limit: int = _LOG_BODY_MAX) -> str:
    """把 JSON/字节转成一行可读预览（超长截断，敏感字段已脱敏）。

    ``POST /auth/login``（``password``）、``POST /containers/create``
    （``Env`` / ``HostConfig.Binds``）、``POST /build``（``buildargs``）都会把
    凭据放在 body 里 —— 这一层是**唯一**的出口，所以脱敏放在这里做。
    """
    if payload is None or payload == b"" or payload == {}:
        return ""
    if isinstance(payload, (bytes, bytearray)):
        size = len(payload)
        if size > limit:
            return f"<{size} bytes>"
        return redact_text(bytes(payload).decode("utf-8", "replace"))
    try:
        text = json.dumps(redact(payload), ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = redact_text(str(payload))
    return text if len(text) <= limit else f"{text[:limit]}...<truncated>"


async def _request_body_preview(request: web.Request) -> str:
    """请求体预览。

    ⚠️ 只碰「小的 JSON 体」：``docker cp`` / 镜像导入是流式上传
    （``Content-Length`` 为 chunked 或很大），这里绝不能 ``read()``，
    否则会把 handler 要读的流吃掉，或者把 GB 级文件读进内存。
    """
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return ""
    ctype = (request.headers.get("Content-Type") or "").lower()
    if "json" not in ctype:
        return ""
    length = request.content_length
    if length is None or length > 64 * 1024:
        return f"<body {length if length is not None else 'streamed'} bytes>"
    try:
        # aiohttp 会把读到的内容缓存到 request 上，handler 之后照常能 json()
        raw = await request.read()
    except Exception:  # noqa: BLE001 - 日志失败不能影响请求
        return ""
    try:
        return _log_preview(_compact(json.loads(raw)))
    except (ValueError, TypeError):
        return _log_preview(raw)


#: 返回体在日志里更短（``docker inspect`` / ``docker ps`` 的 JSON 太长了）
_LOG_RESPONSE_MAX = 800


def _response_preview(response: Any) -> str:
    if response is None:
        return ""
    body = getattr(response, "body", None)
    if body is None:
        # StreamResponse（attach / exec / 镜像导出）不读 body
        return ""
    return _log_preview(body, limit=_LOG_RESPONSE_MAX)


class _UnixKeepaliveNoiseFilter(logging.Filter):
    """丢掉 aiohttp 在 unix socket 上 ``setsockopt(SO_KEEPALIVE)`` 的假错误。

    每个新连接都会打一段 ``OSError: [Errno 22]`` 的 traceback（几十行），
    和业务无关，却把真正的日志淹掉。
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        if record.levelno < logging.ERROR:
            return True
        message = record.getMessage()
        return not (
            "connection_made" in message and "RequestHandler" in message
        )


@web.middleware
async def _api_trace_middleware(request: web.Request, handler: Any):
    """给每个 Docker API 请求分配/沿用 trace_id，并记「命令 + 入参 + 返回」。

    这一层是排查的锚点：同一个 trace_id 会跟着 SDK 的出站请求
    （``X-Trace-Id``）走到 k8s_middleware，三层日志可以串起来。

    * 客户端带了 ``X-Trace-Id`` 就沿用（docker CLI 不带，curl/SDK 可以带）；
    * 响应头把它回给调用方，方便对着 CLI 的输出查日志；
    * 入参/返回都**单行 + 截断**，流式请求只记字节数。
    """
    incoming = (request.headers.get(TRACE_ID_HEADER) or "").strip()
    trace_id = incoming or new_trace_id()
    token = set_trace_id(trace_id)
    started = time.monotonic()
    # 查询串里也可能带凭据（``?access_key_id=...``），一律过一遍脱敏
    command = redact_text(f"{request.method} {request.path_qs}")
    body_in = await _request_body_preview(request)
    logger.info("[api] --> %s%s", command, f" {body_in}" if body_in else "")

    status = 500
    response: Any = None
    try:
        response = await handler(request)
        status = response.status
        response.headers[TRACE_ID_HEADER] = trace_id
        return response
    except web.HTTPException as exc:
        status = exc.status
        exc.headers[TRACE_ID_HEADER] = trace_id
        raise
    finally:
        elapsed_ms = (time.monotonic() - started) * 1000
        body_out = _response_preview(response)
        logger.info(
            "[api] <-- %s %s %.0fms%s",
            status,
            command,
            elapsed_ms,
            f" {body_out}" if body_out else "",
        )
        reset_trace_id(token)



def _wait_watchdog_interval() -> float:
    raw = os.getenv("DOCKER_RT_WAIT_WATCHDOG_INTERVAL", "1")
    try:
        return max(0.1, float(raw))
    except ValueError:
        return 1.0


def _pod_watch_interval() -> float:
    raw = os.getenv("DOCKER_RT_POD_WATCH_INTERVAL", "10")
    try:
        return max(1.0, float(raw))
    except ValueError:
        return 10.0


def _pod_watch_sleep_interval() -> float:
    interval = _pod_watch_interval()
    raw = os.getenv("DOCKER_RT_POD_WATCH_JITTER", "0.2")
    try:
        jitter_ratio = min(1.0, max(0.0, float(raw)))
    except ValueError:
        jitter_ratio = 0.2
    if jitter_ratio <= 0:
        return interval
    return interval + random.uniform(0, interval * jitter_ratio)


def _container_ready_poll_interval() -> float:
    raw = os.getenv("DOCKER_RT_CONTAINER_READY_POLL_INTERVAL", "2")
    try:
        return max(0.01, float(raw))
    except ValueError:
        return 2.0


def _default_ready_timeout() -> int:
    raw = os.getenv("DOCKER_RT_READY_TIMEOUT", "600")
    try:
        return max(1, int(float(raw)))
    except ValueError:
        return 600


async def _write_wait_result(
    request: web.Request,
    resp: web.StreamResponse,
    payload: bytes,
) -> None:
    transport = request.transport
    if transport is None or transport.is_closing():
        return
    try:
        await resp.write(payload)
        await resp.drain()
    except (ClientConnectionResetError, ConnectionResetError):
        return


def _exec_concurrency_limit() -> int:
    raw = os.getenv("DOCKER_RT_EXEC_MAX_CONCURRENCY", "0")
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


@asynccontextmanager
async def _exec_concurrency_guard(app: web.Application):
    """Acquire an exec slot when a positive concurrency cap is configured."""
    semaphore = app.get("exec_semaphore")
    if semaphore is None:
        yield
        return
    async with semaphore:
        yield


async def _keep_docker_rt_context(app: web.Application) -> None:
    """Periodically make sure the Docker CLI still points at docker-rt."""
    interval = float(os.getenv("DOCKER_RT_CONTEXT_KEEP_INTERVAL", "5"))
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(ensure_docker_rt_context)
        except Exception:
            logger.warning(
                "docker-rt context keeper failed",
                exc_info=True,
            )


def _ws_returncode(ws: Any) -> int:
    """Read Kubernetes WSClient.returncode without crashing on empty ERROR channel."""
    try:
        code = ws.returncode
        return int(code) if code is not None else 0
    except Exception:
        return 0


async def _release_service(record: Any, app: web.Application | None = None) -> None:
    """Explicitly delete the ClusterIP Service for a container (ignore missing)."""
    svc = getattr(record, "k8s_service_name", None)
    if not svc:
        return
    record.k8s_service_name = None
    namespace = getattr(record, "namespace", None) or (
        app["namespace"] if app is not None else ""
    )
    if not namespace:
        return
    try:
        await asyncio.to_thread(
            delete_service,
            namespace=namespace,
            service_name=svc,
            kubeconfig=getattr(record, "kubeconfig", None)
            or (app.get("kubeconfig") if app else None),
            kube_context=getattr(record, "kube_context", None)
            or (app.get("kube_context") if app else None),
        )
    except Exception:
        logger.debug(
            "service release failed id=%s svc=%s",
            record.id[:12],
            svc,
            exc_info=True,
        )


async def _stop_port_forward(record: Any) -> None:
    fwd = getattr(record, "port_forwarder", None)
    record.port_forwarder = None
    record.published_ports = {}
    if fwd is None:
        return
    try:
        await fwd.stop()
    except Exception:
        logger.debug("port forward stop failed id=%s", record.id[:12], exc_info=True)


async def _start_port_forward(record: Any) -> None:
    """Bind host ports and proxy to the Pod (direct TCP or apiserver PF)."""
    await _stop_port_forward(record)
    try:
        mappings = parse_publish_spec(
            port_bindings=getattr(record, "port_bindings", None) or {},
            exposed_ports=getattr(record, "exposed_ports", None) or {},
            publish_all_ports=bool(getattr(record, "publish_all_ports", False)),
        )
    except ValueError as exc:
        raise RuntimeError(format_exception_message(exc)) from exc
    if not mappings:
        return
    kube_env = record.kube_env
    if kube_env is None:
        raise RuntimeError("cannot publish ports: pod not started")

    def _expose_mappings_only(*, reason: str) -> None:
        """Record Ports in inspect/ps without binding a local listener."""
        logger.warning("%s id=%s", reason, record.id[:12])
        record.published_ports = published_to_network_settings(
            [
                PublishedBinding(
                    container_port=m.container_port,
                    host_ip=m.host_ip,
                    host_port=m.host_port or m.container_port,
                    protocol=m.protocol,
                )
                for m in mappings
            ]
        )

    # PyromindSDK (k8s_middleware): no apiserver port-forward endpoint, but
    # local ``-p`` still works via direct TCP when the Pod CIDR is reachable.
    if isinstance(kube_env, PyromindSDK):
        mode_pref = resolve_port_forward_mode()
        pod_ip = await kube_env.get_pod_ip()
        if mode_pref == "auto":
            probe_port = mappings[0].connect_port
            if not (pod_ip and await probe_pod_network(pod_ip, probe_port)):
                _expose_mappings_only(
                    reason=(
                        "PyromindSDK backend: Pod CIDR not reachable for local -p "
                        f"(pod_ip={pod_ip or '<none>'}); exposing mappings only"
                    )
                )
                return
        if not pod_ip:
            raise RuntimeError(
                "cannot publish ports: pod has no IP yet "
                "(PyromindSDK direct -p requires a reachable Pod IP)"
            )
        fwd = PortForwarder()
        published = await fwd.start(pod_ip, mappings, mode="direct")
        record.port_forwarder = fwd
        record.published_ports = published_to_network_settings(published)
        return

    mode_pref = resolve_port_forward_mode()
    pod_ip = await asyncio.to_thread(kube_env.get_pod_ip)
    chosen = mode_pref
    if mode_pref == "auto":
        probe_port = mappings[0].connect_port
        if pod_ip and await probe_pod_network(pod_ip, probe_port):
            chosen = "direct"
        else:
            chosen = "api"
            logger.info(
                "port-forward auto→api id=%s pod_ip=%s (Pod CIDR not reachable)",
                record.id[:12],
                pod_ip or "<none>",
            )

    fwd = PortForwarder()
    if chosen == "direct":
        if not pod_ip:
            raise RuntimeError(
                "cannot publish ports: pod has no IP yet "
                "(leave DOCKER_RT_PORT_FORWARD_MODE on auto to tunnel via the apiserver)"
            )
        published = await fwd.start(pod_ip, mappings, mode="direct")
    else:
        if not getattr(kube_env, "pod_name", None):
            raise RuntimeError("cannot publish ports via api: missing pod name")
        published = await fwd.start(
            pod_ip, mappings, mode="api", kube_env=kube_env
        )
    record.port_forwarder = fwd
    record.published_ports = published_to_network_settings(published)


def _queue_put_from_thread(
    loop: asyncio.AbstractEventLoop,
    queue: asyncio.Queue[bytes | None],
    item: bytes | None,
    *,
    timeout: float = 30,
) -> None:
    """Block the worker thread until ``item`` is accepted (proper backpressure).

    ``call_soon_threadsafe(queue.put_nowait, ...)`` is unsafe with a bounded
    queue: ``QueueFull`` is raised later in the event-loop callback and cannot
    be caught by the producer thread (asyncio logs it as an unhandled error).
    """
    asyncio.run_coroutine_threadsafe(queue.put(item), loop).result(timeout=timeout)


def _exec_chunk_bytes(data: Any) -> bytes:
    if isinstance(data, bytes):
        return data
    if isinstance(data, (bytearray, memoryview)):
        return bytes(data)
    if data is None:
        return b""
    return str(data).encode("utf-8")


#: Docker 在"命令根本没启动起来"时用的退出码（`executable file not found in $PATH`）。
#: 用 127 而不是 1：脚本和 agent 判断"命令不存在"看的就是这个数，Docker 也是这样。
EXEC_CANNOT_START_CODE = 127


def _silent_exec_message(cmd: list[str]) -> str:
    """用户看到"什么都没有"时，按 Docker 的措辞把成因说出来。

    平台对这个通道**不收 argv 里的空格**：``docker exec cid "echo hello"`` 是**一个**
    argv 元素（和 Docker 一样，CLI 不拆分引号里的空格），沙箱里没有叫 ``echo hello``
    的可执行文件，于是流里一个字节都没有、退出码也拿不到 —— 和"容器默默忽略了这条
    命令"无法区分。

    真 Docker 这时说的是
    ``OCI runtime exec failed: … exec: "echo hello": executable file not found in $PATH``
    并退 127。这里保留那句**可被 grep 的原文**（工具/agent 认的是它），
    再补一条怎么改。
    """
    joined = " ".join(cmd)
    spaced = next((part for part in cmd if " " in part), "")
    if spaced:
        lines = [
            f'docker-rt: exec: "{spaced}": executable file not found in $PATH',
            "  The command is passed as argv (same as Docker), so a single argument "
            "containing spaces is NOT split — there is no executable with that name.",
            "  For shell syntax use an explicit shell: "
            f"docker exec <cid> sh -c '{joined}'",
        ]
        return "\n".join(lines)
    return "\n".join(
        [
            f"docker-rt: cannot start {joined!r} in the container: it produced no "
            "output and the platform reported no exit code",
            "  The command most likely never ran — check that the binary exists in "
            "the container and that the sandbox is still running.",
        ]
    )


async def _write_exec_error(
    resp: web.StreamResponse, message: str, *, tty: bool
) -> None:
    """Best-effort: put an exec failure on the hijacked Docker stream.

    Why this exists: by the time ``iter_exec_stream`` fails, the 101 Upgrade
    has already been sent, so a status code is no longer available — and the
    ``/exec/{id}/start`` handler cannot re-raise without tearing down the
    server. Writing the reason onto the stream is the *only* way the user
    finds out what went wrong.

    Without it, ``docker exec -it cid -- bash`` (where the platform refuses to
    exec a binary literally named ``--``) presents as the terminal returning
    instantly with no output at all — indistinguishable from the container
    silently ignoring the command. The logs showed exactly that signature:
    ``out=0 err=0 code=-1`` and nothing else.

    ``tty`` matters: under ``-t`` the CLI reads the stream as a raw terminal,
    so the bytes must NOT carry Docker's stdio framing and need CRLF to move
    the cursor. Without ``-t`` the usual stderr frame applies.
    """
    body = message.rstrip("\r\n") + ("\r\n" if tty else "\n")
    raw = body.encode("utf-8", "replace")
    if not tty:
        raw = frame_stderr(raw)
    try:
        await resp.write(raw)
        await resp.drain()
    except (ConnectionResetError, ConnectionError, OSError, RuntimeError):
        # The client is already gone; nothing left to report to.
        pass


def _marker_holdback(buf: "bytearray", marker: bytes) -> int:
    """为了防"标记被拆帧"，``buf`` 尾部**必须**留多少字节不发。

    结束标记会出现在流的任意位置，而它完全可能被切成两帧（第一帧末尾是标记的
    前半截）。所以最后一截必须先攒着，等下一帧到了再判断。

    ⚠️ 但**只能留"真的可能是标记前缀"的那几字节**。这里原来是**无条件**留
    ``len(marker)+1`` 字节（实测标记长 46 ⇒ 留 47），于是任何一次读取只要不足
    47 字节就**一个字节都发不出去**。对 PTY 通道（stdout/stderr 合并成一条流）
    这是致命的：交互式 shell 的提示符只有 ``# ``（2 字节）—— 用户 ``docker exec
    -it c sh`` 之后屏幕上**永远是一片空白**，看着就像"卡在连接"；此后每个字符的
    回显都落后 47 字节，用户狂敲 Enter / Ctrl-C 才看到一串迟到的 ``#`` 涌出来
    （2026-10-15 用户报的"卡住 + ctrl+c 也停止不了"）。这是**数据延迟**，不是
    丢数据 —— 所以症状才会是"显示得很怪"而不是"输出不全"。
    """
    if not marker:
        return 0
    # 只可能是"标记的前缀"，所以最多 len(marker)-1 字节；完整的标记由调用方的
    # ``find`` 处理掉（那一路会连它一起消费）。
    for size in range(min(len(marker) - 1, len(buf)), 0, -1):
        if bytes(buf[-size:]) == marker[:size]:
            return size
    return 0




def _unwrap_handshake_cmd(cmd: list[str] | None) -> list[str] | None:
    """The user's command, without docker-rt's own ``sh -c`` handshake wrapper.

    Everything one-shot is wrapped as ``sh -c '<cmd>; rc=$?; …__DRT_END_x__…' sh
    <cmd…>`` so the tail of the output cannot be lost (see
    ``argv_with_exec_handshake``). That wrapper is an implementation detail —
    logging it makes the result line unreadable, so it is peeled off when the
    shape and the marker both match. Anything else is returned untouched.
    """
    if not cmd:
        return cmd
    out = list(cmd)
    # Peel every layer: a ``-w`` exec can be cwd-wrapped, and the handshake wraps
    # whatever it is given.
    while (
        len(out) >= 5
        and out[0] == "sh"
        and out[1] == "-c"
        and out[3] == "sh"
        and "__DRT_END_" in out[2]
    ):
        out = out[4:]
    return out


async def _stream_pyromind_exec(
    *,
    resp: web.StreamResponse,
    kube_env: PyromindSDK,
    cmd: list[str],
    tty: bool = False,
    session_id: str = "",
    cwd: str = "",
    marker: str = "",
    ack_path: str = "",
    stdin_close: Any = None,
) -> int:
    """Stream a PyromindSDK command directly on the aiohttp event loop.

    Output-only by design: this is the exec-stream *command* channel, used for
    ``docker exec CID CMD``. Interactive ``-i``/``-t`` never lands here any
    more — it rides rift's PTY stream (see ``_hijack_rift_terminal``),
    which is the only channel that can carry keystrokes.
    """
    returncode = -1
    out_n = 0
    err_n = 0
    #: First :data:`_EXEC_OUTPUT_PREVIEW_MAX` bytes of what the command printed.
    #: Kept for the result log line only — it never enters the response stream.
    preview = bytearray()
    # 结束标记的滚动缓冲：标记可能被拆在两帧里，所以尾巴要留一截不急着发。
    # 留多少由 :func:`_marker_holdback` 按"真的可能是标记前缀"算 —— **不是**
    # 无条件 len(marker)+1（那会把不足 47 字节的输出整体扣住）。
    marker_bytes = marker.encode() if marker else b""
    err_buf = bytearray()
    ack_fired = False

    def _filter_stderr(raw: bytes) -> bytes:
        """把结束标记从 stderr 里摘掉；看到标记就立刻落回执（只发一次）。"""
        nonlocal ack_fired
        if not marker_bytes:
            return raw
        err_buf.extend(raw)
        idx = bytes(err_buf).find(marker_bytes)
        if idx >= 0:
            if not ack_fired:
                ack_fired = True
                if stdin_close is not None:
                    # 首选：半关闭容器 stdin（读端已收完）—— 零额外往返
                    stdin_close.set()
                elif ack_path:
                    # 退路（PTY 路径）：落一个回执文件，生产者轮询文件出现
                    asyncio.create_task(kube_env.write_ack(ack_path))
            payload = bytes(err_buf[:idx])
            del err_buf[: idx + len(marker_bytes)]
            # 标记后面可能还有真实输出（少见），一起去掉多余空行
            payload += bytes(err_buf).lstrip(b"\r\n")
            err_buf.clear()
            return payload
        # ⚠️ 只留"可能是标记前缀"的那几字节，**不能**无条件留 len(marker)+1：
        # 那会让任何一次不足 47 字节的 stderr 读取都发不出去（stderr 输出会整体
        # 延迟到攒够 47 字节才可见）。见 :func:`_marker_holdback`。
        hold = _marker_holdback(err_buf, marker_bytes)
        if len(err_buf) <= hold:
            return b""
        payload = bytes(err_buf[: len(err_buf) - hold])
        del err_buf[: len(err_buf) - hold]
        return payload

    try:
        async for chunk in kube_env.iter_exec_stream(
            cmd,
            tty=tty,
            cwd=cwd,
            stdin_close=stdin_close,
        ):
            if chunk.type == "exit":
                returncode = (
                    int(chunk.returncode)
                    if chunk.returncode is not None
                    else -1
                )
                continue
            if chunk.type not in {"stdout", "stderr"}:
                continue
            raw = _exec_chunk_bytes(chunk.data)
            if not raw:
                continue
            if tty:
                payload = raw
            elif chunk.type == "stderr":
                raw = _filter_stderr(raw)
                if not raw:
                    continue
                err_n += len(raw)
                payload = frame_stderr(raw)
            else:
                out_n += len(raw)
                payload = frame_stdout(raw)
            # 只留开头一小段给人看（限制在 _EXEC_OUTPUT_PREVIEW_MAX）；
            # 大输出（构建日志、dump）照旧整段流给客户端，不在这里攒。
            if len(preview) < _EXEC_OUTPUT_PREVIEW_MAX:
                preview.extend(raw[: _EXEC_OUTPUT_PREVIEW_MAX - len(preview)])
            await resp.write(payload)
            await resp.drain()
    except (ConnectionResetError, ConnectionError):
        # The docker client hung up. Nobody is left to receive a report.
        logger.debug(
            "pyromind exec stream aborted by client id=%s",
            session_id[:12] or "?",
        )
        returncode = -2
    except Exception as exc:
        # Never swallow this one. ``SandboxExecStreamError`` (a RuntimeError)
        # lands here whenever the platform rejects the command — a missing
        # binary, a bad cwd, a sandbox that is not started. Historically it
        # was logged at DEBUG and dropped, so ``docker exec`` looked like it
        # simply did nothing. Report it on the stream instead.
        #
        # 平台自己给的错误码要**一起打出来**：``EXEC_STREAM_LOST``（上游流断了、
        # 命令没给出退出码）和 ``EXEC_STREAM_RELAY_FAILED``（中继炸了）对调用方的
        # 含义完全不同 —— 前者"命令可能已经跑过"，脚本/agent 该据此决定**不要盲目
        # 重试**；只留一句人话文本的话，这个区分就丢了。
        code = getattr(exc, "code", None)
        if isinstance(exc, RiftError):
            reason = f"[RIFT_UNAVAILABLE] {redact_text(str(exc))}"
        else:
            reason = f"docker-rt: {redact_text(str(exc))}" + (
                f" [{code}]" if code else ""
            )
        logger.warning(
            "pyromind exec stream failed id=%s: %s",
            session_id[:12] or "?",
            exc,
        )
        await _write_exec_error(resp, reason, tty=tty)
        returncode = 1
    if returncode < 0:
        # 平台把退出码丢了（它自己的哨兵值 -1）。**零输出 + 零退出码**是"命令根本
        # 没跑起来"的签名，而它在客户端看起来和"容器默默无视了这条命令"一模一样 ——
        # 2026-10-10 用户就是被这个卡住的。按 Docker 的规矩：说清楚，并退 127
        # （`executable file not found` 的码），让脚本/agent 能判断"命令不存在"。
        logger.warning(
            "pyromind exec stream id=%s ended without an exit code (out=%d err=%d)",
            session_id[:12] or "?",
            out_n,
            err_n,
        )
        if out_n == 0 and err_n == 0:
            await _write_exec_error(resp, _silent_exec_message(cmd), tty=tty)
        returncode = EXEC_CANNOT_START_CODE
    # 流结束了：把为"标记可能被拆帧"而暂存的尾巴刷出去（否则短输出会整体消失）。
    if marker_bytes and err_buf:
        pending = bytes(err_buf)
        err_buf.clear()
        if pending:
            if not ack_fired:
                logger.warning(
                    "pyromind exec stream ended without the end marker; "
                    "output may be truncated id=%s (flushing %d buffered bytes)",
                    session_id[:12],
                    len(pending),
                )
            try:
                await resp.write(frame_stderr(pending))
                err_n += len(pending)
                await resp.drain()
            except (ConnectionResetError, ConnectionError):
                pass

    # 结果行：命令 + 退出码 + 两个方向的字节数 + 输出开头（``%r`` 会把换行
    # 转义成 ``\n``，所以这仍然是一行，grep 得到）。交互式 PTY 不经过这里。
    logger.info(
        "pyromind exec stream id=%s cmd=%s out=%dB err=%dB code=%s first=%r",
        session_id[:12] or "?",
        _unwrap_handshake_cmd(cmd) or "(attach)",
        out_n,
        err_n,
        returncode,
        bytes(preview).decode("utf-8", "replace"),
    )
    return returncode


async def _stream_ws_oneshot(
    *,
    resp: web.StreamResponse,
    kube_env: Any,
    cmd: list[str],
    session_id: str = "",
    queue_maxsize: int = 256,
    cwd: str = "",
    marker: str = "",
    ack_path: str = "",
    stdin_close: Any = None,
) -> int:
    """Attach exec and stream stdout/stderr to ``resp`` as Docker multiplex frames.

    Does not buffer the full output in memory — chunks are written as they arrive.
    Returns the remote exit code (best-effort).
    """
    if isinstance(kube_env, PyromindSDK):
        return await _stream_pyromind_exec(
            resp=resp,
            kube_env=kube_env,
            cmd=cmd,
            tty=False,
            session_id=session_id,
            cwd=cwd,
            marker=marker,
            ack_path=ack_path,
            stdin_close=stdin_close,
        )

    ws = await asyncio.to_thread(
        kube_env.attach_exec, cmd, stdin=False, tty=False, cwd=cwd
    )
    loop = asyncio.get_running_loop()
    out_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=queue_maxsize)
    stop = threading.Event()
    out_n = 0
    err_n = 0

    def _push(data: Any, *, err: bool = False) -> None:
        nonlocal out_n, err_n
        if not data or stop.is_set():
            return
        raw = data.encode("utf-8") if isinstance(data, str) else data
        if not raw:
            return
        if err:
            err_n += len(raw)
            payload = frame_stderr(raw)
        else:
            out_n += len(raw)
            payload = frame_stdout(raw)
        try:
            _queue_put_from_thread(loop, out_q, payload, timeout=30)
        except Exception:
            stop.set()

    def k8s_reader() -> None:
        try:
            while not stop.is_set() and ws.is_open():
                ws.update(timeout=0.2)
                if ws.peek_stdout():
                    _push(ws.read_stdout(), err=False)
                if ws.peek_stderr():
                    _push(ws.read_stderr(), err=True)
            for _ in range(5):
                if stop.is_set():
                    break
                ws.update(timeout=0.1)
                got = False
                if ws.peek_stdout():
                    _push(ws.read_stdout(), err=False)
                    got = True
                if ws.peek_stderr():
                    _push(ws.read_stderr(), err=True)
                    got = True
                if not got:
                    break
        except Exception as exc:
            logger.debug("oneshot reader end id=%s: %s", session_id[:12], exc)
        finally:
            try:
                ws.close()
            except Exception:
                pass
            try:
                _queue_put_from_thread(loop, out_q, None, timeout=5)
            except Exception:
                pass

    threading.Thread(target=k8s_reader, daemon=True).start()
    try:
        while True:
            chunk = await out_q.get()
            if chunk is None:
                break
            try:
                await resp.write(chunk)
            except (ConnectionResetError, RuntimeError, ConnectionError, OSError):
                stop.set()
                break
        try:
            await resp.drain()
        except Exception:
            pass
    finally:
        stop.set()

    code = _ws_returncode(ws)
    logger.info(
        "hijack oneshot id=%s out=%d err=%d code=%s",
        session_id[:12] or "?",
        out_n,
        err_n,
        code,
    )
    return code


def _events(request: web.Request) -> EventBus:
    return request.app["events"]


async def _emit(
    request: web.Request,
    *,
    action: str,
    record: Any,
    extra: dict[str, str] | None = None,
) -> None:
    attrs = {
        "name": record.name,
        "image": record.image,
        **(extra or {}),
    }
    await _events(request).emit(
        type="container",
        action=action,
        actor_id=record.id,
        attributes=attrs,
    )
# Match both unversioned and /v1.XX/... Engine API paths.
_VER = r"{api_version:v[0-9]+\.[0-9]+}"


def _paths(suffix: str) -> list[str]:
    """Return unversioned and versioned route paths for a Docker API suffix."""
    if not suffix.startswith("/"):
        suffix = "/" + suffix
    return [suffix, f"/{_VER}{suffix}"]


def _add_route(app: web.Application, method: str, suffix: str, handler) -> None:
    for path in _paths(suffix):
        app.router.add_route(method, path, handler)

def _iso(ts: float | None) -> str:
    if ts is None:
        return "0001-01-01T00:00:00Z"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )


def _json(data: Any, status: int = 200, headers: dict | None = None) -> web.Response:
    hdrs = {
        "Api-Version": API_VERSION,
        "Docker-Experimental": "true",
        "Ostype": "linux",
        "Cache-Control": "no-cache",
        "Content-Type": "application/json",
    }
    if headers:
        hdrs.update(headers)
    return web.Response(
        text=json.dumps(data),
        status=status,
        headers=hdrs,
    )


def _empty(status: int = 204) -> web.Response:
    return web.Response(
        status=status,
        headers={
            "Api-Version": API_VERSION,
            "Docker-Experimental": "true",
            "Ostype": "linux",
        },
    )


def _err(status: int, message: str) -> web.Response:
    return _json({"message": message}, status=status)


# ---- system ----


async def ping(request: web.Request) -> web.Response:
    return web.Response(
        text="OK",
        headers={
            "Api-Version": API_VERSION,
            "Docker-Experimental": "true",
            "Content-Type": "text/plain",
        },
    )


async def ping_head(request: web.Request) -> web.Response:
    """Docker CLI probes with HEAD /_ping before GET."""
    return web.Response(
        status=200,
        headers={
            "Api-Version": API_VERSION,
            "Docker-Experimental": "true",
            "Content-Type": "text/plain",
            "Content-Length": "2",
        },
    )


async def version(_request: web.Request) -> web.Response:
    import platform

    return _json(
        {
            "Platform": {"Name": "Docker Engine - Community (docker-rt)"},
            "Components": [
                {
                    "Name": "Engine",
                    "Version": "24.0.0-docker-rt",
                    "Details": {
                        "ApiVersion": API_VERSION,
                        "Arch": platform.machine() or "amd64",
                        "GoVersion": "go1.20",
                        "MinAPIVersion": MIN_API_VERSION,
                        "Os": "linux",
                        "Experimental": "true",
                    },
                }
            ],
            "Version": "24.0.0-docker-rt",
            "ApiVersion": API_VERSION,
            "MinAPIVersion": MIN_API_VERSION,
            "GitCommit": "docker-rt",
            "GoVersion": "go1.20",
            "Os": "linux",
            "Arch": platform.machine() or "amd64",
            "KernelVersion": platform.release(),
            "BuildTime": "2026-01-01T00:00:00.000000000+00:00",
        }
    )


async def info(request: web.Request) -> web.Response:
    import platform

    store: ContainerStore = request.app["store"]
    containers = store.list(all_containers=True)
    running = [c for c in containers if c.state == ContainerState.RUNNING]
    return _json(
        {
            "ID": "docker-rt",
            "Containers": len(containers),
            "ContainersRunning": len(running),
            "ContainersPaused": 0,
            "ContainersStopped": len(containers) - len(running),
            # 只数"真实存在"的镜像：默认镜像（未指定 Image 时才用的那个）
            # 不该出现在 docker images / 计数里（2026-10-15 用户报：没拉过镜像
            # 却能看到一条 SWE-bench 默认镜像）。
            "Images": len(store.known_images()),
            "Driver": "kube-sandbox",
            "DriverStatus": [["Backend", "Kubernetes Pod"]],
            "Plugins": {
                "Volume": [],
                "Network": ["bridge"],
                "Authorization": None,
                "Log": ["json-file"],
            },
            "MemoryLimit": True,
            "SwapLimit": False,
            "KernelMemory": False,
            "CpuCfsPeriod": False,
            "CpuCfsQuota": False,
            "CPUShares": False,
            "CPUSet": False,
            "PidsLimit": False,
            "IPv4Forwarding": True,
            "BridgeNfIptables": True,
            "BridgeNfIp6tables": True,
            "Debug": False,
            "NFd": 0,
            "OomKillDisable": False,
            "NGoroutines": 0,
            "SystemTime": _iso(time.time()),
            "LoggingDriver": "json-file",
            "CgroupDriver": "cgroupfs",
            "NEventsListener": 0,
            "KernelVersion": platform.release(),
            "OperatingSystem": "docker-rt (Kubernetes)",
            "OSVersion": "",
            "OSType": "linux",
            "Architecture": platform.machine() or "x86_64",
            "IndexServerAddress": "https://index.docker.io/v1/",
            "RegistryConfig": {
                "IndexConfigs": {
                    "docker.io": {
                        "Name": "docker.io",
                        "Mirrors": [],
                        "Secure": True,
                        "Official": True,
                    }
                }
            },
            "NCPU": 1,
            "MemTotal": 0,
            "GenericResources": None,
            "DockerRootDir": "/var/lib/docker-rt",
            "HttpProxy": "",
            "HttpsProxy": "",
            "NoProxy": "",
            "Name": "docker-rt",
            "Labels": ["provider=docker-rt"],
            "ExperimentalBuild": True,
            "ServerVersion": "24.0.0-docker-rt",
            "Runtimes": {"runc": {"path": "docker-rt"}},
            "DefaultRuntime": "runc",
            "Swarm": {"LocalNodeState": "inactive"},
            "LiveRestoreEnabled": False,
            "Isolation": "",
            "InitBinary": "docker-rt",
            "SecurityOptions": [],
        }
    )


# ---- containers helpers ----


def _display_status(c: Any) -> str:
    """Map a record to one of: running / stopped / pending / failed."""
    kube_env = getattr(c, "kube_env", None)
    if (
        isinstance(kube_env, PyromindSDK)
        and getattr(kube_env, "rift_enabled", True)
        and c.state == ContainerState.RUNNING
        and not getattr(kube_env, "rift_ready", False)
    ):
        # The Pod may be Running, but the container is not exec-ready until
        # rift-client answers Ping. Docker should not show it as Up yet.
        # Only RUNNING records are gated: a stopped/dead container keeps
        # showing Exited/Dead even though rift-client is gone with the Pod.
        # Legacy sandboxes (rift_enabled=False) have no rift-client at all
        # and use the middleware WS channel, so they are never gated here.
        return "pending"
    _, sandbox_status = _sandbox_identity(c)
    s = (sandbox_status or "").strip().lower()
    if s in {"failed", "error", "dead"}:
        return "failed"
    if s in {"running", "up", "ready"}:
        return "running"
    if s in {"stopped", "paused", "suspended", "exited", "succeeded", "success", "terminated", "notfound"}:
        return "stopped"
    if s in {"pending", "created", "unknown", "starting"}:
        return "pending"
    if c.state == ContainerState.DEAD:
        return "failed"
    if c.state == ContainerState.RUNNING:
        return "running"
    if c.state == ContainerState.EXITED:
        return "stopped"
    return "pending"


def _display_status_text(c: Any) -> str:
    """Docker-style STATUS state keyword, without the trailing duration."""
    state = _display_status(c)
    if state == "running":
        return "Up"
    if state == "stopped":
        return "Exited"
    if state == "failed":
        return "Dead"
    return "Created"


def _docker_state(c: Any) -> str:
    """``State`` for the list API, derived from the same view as ``Status``."""
    return {
        "running": "running",
        "stopped": "exited",
        "failed": "dead",
    }.get(_display_status(c), "created")


def _rift_not_ready(c: Any) -> bool:
    """True when the sandbox exists but cp cannot reach rift-client yet.

    exec 不再用它做门禁：rift 不可达时 exec 回退 middleware；cp 仍只有 rift
    一条数据通道，保持 409 拒绝。
    """
    kube_env = getattr(c, "kube_env", None)
    return (
        isinstance(kube_env, PyromindSDK)
        and getattr(kube_env, "rift_enabled", True)
        and c.state == ContainerState.RUNNING
        and not getattr(kube_env, "rift_ready", False)
    )


def _rift_gateway_missing() -> bool:
    """The data plane has no endpoint at all — a configuration error, not a Pod.

    网关地址由平台按集群在换票时下发（``rift_gateway``），所以只要选定了集群
    （``PYROMIND_CLUSTER``）或显式给了 ``DOCKER_RT_RIFT_GATEWAY``，就一定有
    入口；两者都没有才是真的没配置。只看 ``load_rift_config()`` 会把「集群已选、
    地址待换票时下发」的正常启动误报成未配置（2026-11-23 实测：每次启动都
    打一条假 WARNING，真出问题时反而没人信）。
    """
    try:
        if load_rift_config().gateway:
            return False
        return not (os.getenv("PYROMIND_CLUSTER") or "").strip()
    except Exception:  # noqa: BLE001 - configuration must never break the API
        return False


def _rift_not_ready_error(c: Any) -> web.Response:
    settled = str(getattr(c, "error", "") or "").strip()
    if settled:
        # 连接时已经拿到真实原因（凭据缺失、边缘拒绝、RBAC 未同步…）：照实说，
        # 不要退回「网关没配 / 沙箱要重建」这类泛化文案。
        return _err(409, f"Container {c.id[:12]} is not running: {settled}")
    if _rift_gateway_missing():
        return _err(
            409,
            f"Container {c.id[:12]} is not running: the rift gateway is not "
            "configured. Export PYROMIND_CLUSTER=<cluster>[#<env>] (or set "
            "DOCKER_RT_RIFT_GATEWAY) and restart docker-rt; every sandbox stays "
            "Created until then.",
        )
    return _err(
        409,
        f"Container {c.id[:12]} is not running: rift-client is not ready. "
        "rift-client is injected by the platform when the sandbox is created; "
        "sandboxes created before that change must be recreated (docker rm + "
        "docker run). If it was just created, wait for the Pod to become Ready.",
    )


def _parse_epoch(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return int(value.timestamp())
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            if s.isdigit():
                return int(s)
        except ValueError:
            pass
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            return None
    return None


def _created_epoch(c: Any) -> int:
    kube_env = getattr(c, "kube_env", None)
    created_at = getattr(kube_env, "created_at", None)
    ts = _parse_epoch(created_at)
    if ts is None:
        ts = int(c.created)
    return ts


def _sandbox_identity(c: Any) -> tuple[str | None, str | None]:
    """Return (sandbox_id, sandbox_status) for PyromindSDK-backed records."""
    kube_env = getattr(c, "kube_env", None)
    return (
        getattr(kube_env, "sandbox_id", None)
        or getattr(c, "sandbox_id", None),
        getattr(kube_env, "sandbox_status", None)
        or getattr(c, "sandbox_status", None),
    )


async def _refresh_record_state(
    record: Any,
    store: ContainerStore | None = None,
) -> None:
    """Refresh lifecycle state from the backend before an operation."""
    kube_env = getattr(record, "kube_env", None)
    if kube_env is None or not hasattr(kube_env, "refresh_phase"):
        return
    try:
        kwargs = {"force": True} if isinstance(kube_env, PyromindSDK) else {}
        await call_environment_method(kube_env, "refresh_phase", **kwargs)
    except Exception:
        logger.debug(
            "state refresh failed id=%s",
            getattr(record, "id", "")[:12],
            exc_info=True,
        )
        return
    status = getattr(kube_env, "sandbox_status", None)
    if status:
        state = _container_state_from_status(str(status))
        if store is None:
            record.state = state
        else:
            await store.set_state(record, state)


def _status_word_from_phase(phase: Any) -> str | None:
    """Map a backend phase to Docker's running/stopped/failed vocabulary."""
    value = str(phase or "").strip().lower()
    if value in {"running", "up", "ready"}:
        return "running"
    if value in {"failed", "error", "dead", "notfound"}:
        return "failed"
    if value in {
        "stopped",
        "paused",
        "suspended",
        "exited",
        "succeeded",
        "success",
        "terminated",
    }:
        return "stopped"
    return None


_MAX_FAIL_REASON_CHARS = 500


def _sandbox_fail_reason(kube_env: Any) -> str:
    """取平台记录的启动失败原因；压成单行并限长（Docker 错误只回一行）。"""
    reason = getattr(kube_env, "fail_reason", "") or ""
    if not isinstance(reason, str):
        return ""
    reason = " ".join(reason.split())
    if len(reason) > _MAX_FAIL_REASON_CHARS:
        reason = reason[:_MAX_FAIL_REASON_CHARS] + "..."
    return reason


def _sandbox_start_failure(kube_env: Any) -> str:
    """构造 ``docker start`` 失败文案，带上平台的 fail_reason。"""
    status = getattr(kube_env, "sandbox_status", None) or "failed"
    reason = _sandbox_fail_reason(kube_env)
    if reason:
        return f"sandbox failed to start: {status} ({reason})"
    return f"sandbox failed to start: {status}"


async def _wait_container_ready(record: Any, *, timeout: float) -> str:
    """Wait until the backend sandbox is running or reaches a terminal phase.

    ``POST /containers/{id}/start`` must not report success while the backing
    sandbox is merely ``starting``. Docker callers immediately issue ``exec``
    or archive operations after start, so the local record stays non-running
    until this gate succeeds.
    """
    kube_env = getattr(record, "kube_env", None)
    if kube_env is None or not hasattr(kube_env, "refresh_phase"):
        return "running"

    deadline = time.monotonic() + max(float(timeout), 0.01)
    started = time.monotonic()
    short = (getattr(record, "id", "") or "")[:12]
    # `docker run -d` / `start` 的 HTTP 响应没有 body，CLI 在 waiting 期间也不读
    # stdout ⇒ 这行提示只能进 daemon 日志（前台 run 的终端提示在 attach 里单独写）。
    logger.info(
        "waiting for the sandbox to be running... id=%s timeout=%ss", short, timeout
    )
    last_phase: Any = "Unknown"
    last_note = 0.0
    while True:
        try:
            kwargs = {"force": True} if isinstance(kube_env, PyromindSDK) else {}
            last_phase = await call_environment_method(
                kube_env, "refresh_phase", **kwargs
            )
        except Exception as exc:
            last_phase = f"error: {exc}"

        status_word = _status_word_from_phase(last_phase)
        if status_word in {"running", "stopped", "failed"}:
            logger.info("sandbox %s is %s", short, status_word)
            return status_word

        # Progress beats a silent multi-minute wait: `docker start` can sit here
        # while the platform schedules the Pod, and the API poll itself is slow.
        elapsed = time.monotonic() - started
        if elapsed - last_note >= 15.0:
            logger.info(
                "sandbox %s is still %s (%.0fs elapsed, timeout=%ss)",
                short,
                str(last_phase),
                elapsed,
                timeout,
            )
            last_note = elapsed

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"timed out waiting for container {getattr(record, 'id', '')[:12]} "
                f"to become running after {timeout}s "
                f"(last phase={last_phase!r}, status={_display_status(record)})"
            )
        await asyncio.sleep(min(_container_ready_poll_interval(), remaining))


def _resolve_gpu_resources(
    *,
    labels: dict[str, Any],
    host_config: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Parse Docker ``--gpus`` DeviceRequests into (gpu_count, gpu_card)."""
    count: str | None = None
    for device in host_config.get("DeviceRequests") or []:
        driver = str(device.get("Driver") or "").lower()
        caps = str(device.get("Capabilities") or "").lower()
        if driver not in {"nvidia", "amd", "gpu", "intel"} and "gpu" not in caps:
            continue
        raw_count = device.get("Count")
        device_ids = device.get("DeviceIDs") or []
        if raw_count in (-1, "all", "all-gpus") or raw_count is None:
            raw_count = len(device_ids) if device_ids else 1
        try:
            count = str(int(raw_count))
        except (TypeError, ValueError):
            count = "1"
        if count == "0":
            count = None
        break

    card = (
        labels.get("docker-rt.gpu-card")
        or os.getenv("DOCKER_RT_GPU_CARD")
        or ""
    ).strip() or None
    return count, card


def _to_list_item(c: Any) -> dict[str, Any]:
    published = getattr(c, "published_ports", None) or {}
    sandbox_id, sandbox_status = _sandbox_identity(c)
    labels: dict[str, Any] = {"com.docker-rt.pod": c.pod_name or ""}
    labels[SANDBOX_TYPE_LABEL] = _container_type(c)
    labels["docker-rt.created"] = str(_created_epoch(c))
    if sandbox_id:
        labels["docker-rt.sandbox-id"] = sandbox_id
    kube_env = getattr(c, "kube_env", None)
    if kube_env is not None:
        resources = getattr(kube_env, "resources", None) or {}
        gpu = str(resources.get("gpu") or "0")
        gpu_card = resources.get("gpu_card")
        gpu_text = f"{gpu}x{gpu_card}" if gpu and gpu_card else gpu
        labels["docker-rt.resources"] = (
            f"cpu={resources.get('cpu') or '0'}, "
            f"mem={resources.get('memory') or '0'}, gpu={gpu_text}"
        )
        volumes = getattr(kube_env, "volume_mounts", None) or []
        labels["docker-rt.volumes"] = ", ".join(
            f"{v.get('host_path')}:{v.get('mount_path')}"
            for v in volumes
            if isinstance(v, dict)
        )
    # Rebuild list form from dict if needed
    ports_list: list[dict[str, Any]] = []
    if published:
        for key, hosts in published.items():
            try:
                private_s, _, typ = str(key).partition("/")
                private = int(private_s)
                typ = typ or "tcp"
            except ValueError:
                continue
            for h in hosts or []:
                ports_list.append(
                    {
                        "IP": h.get("HostIp") or "0.0.0.0",
                        "PrivatePort": private,
                        "PublicPort": int(h.get("HostPort") or 0),
                        "Type": typ,
                    }
                )
    result = {
        "Id": c.id,
        "Names": [f"/{c.name}"],
        "Image": c.image,
        "ImageID": images_mod.image_id(c.image),
        "Command": " ".join(c.cmd) if c.cmd else "",
        "Created": _created_epoch(c),
        "Ports": ports_list,
        "Labels": labels,
        # Keep State consistent with Status: a sandbox whose rift-client is not
        # ready yet must not be reported as running (filters use State).
        "State": _docker_state(c),
        "Status": _display_status_text(c),
        "HostConfig": {"NetworkMode": "default"},
        "NetworkSettings": {"Networks": {}},
        "Mounts": [],
    }
    return result


def _record_sandbox_type(c: Any) -> str:
    """Resolve the sandbox type for a record (adapter > record > label)."""
    kube_env = getattr(c, "kube_env", None)
    raw = getattr(kube_env, "sandbox_type", None) or getattr(c, "sandbox_type", None)
    if raw is None or not str(raw).strip():
        labels = getattr(c, "labels", None) or {}
        raw = labels.get(SANDBOX_TYPE_LABEL)
    try:
        return normalize_sandbox_type(raw)
    except ValueError:
        return str(raw or "").strip().lower() or "custom"


def _is_agent_record(c: Any) -> bool:
    return _record_sandbox_type(c) == "agent"


def _container_type(c: Any) -> str:
    return _record_sandbox_type(c)


def _parse_filters(filters: str | None) -> dict[str, list[str]]:
    if not filters:
        return {}
    try:
        data = json.loads(filters)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    parsed: dict[str, list[str]] = {}
    for key, values in data.items():
        if isinstance(values, dict):
            parsed[str(key)] = [str(v) for v in values.keys()]
        elif isinstance(values, list):
            parsed[str(key)] = [str(v) for v in values]
    return parsed


def _has_type_filter(filters: dict[str, list[str]]) -> bool:
    for key, values in filters.items():
        if key in ("label.type", "type"):
            return True
        if key == "label":
            for item in values:
                label_key, _, _ = item.partition("=")
                if label_key == SANDBOX_TYPE_LABEL:
                    return True
    return False


def _matches_filters(c: Any, filters: dict[str, list[str]]) -> bool:
    if not filters:
        return True
    # Same view as the list payload: a not-ready sandbox is "created", not
    # "running", so `docker ps --filter status=running` stays honest.
    state = _docker_state(c)
    labels = _to_list_item(c).get("Labels", {})

    def type_matches(values: list[str]) -> bool:
        container_type = _container_type(c).lower()
        for value in values:
            for alt in value.split("/"):
                token = alt.strip().lower()
                if token == "all":
                    return True
                try:
                    token = normalize_sandbox_type(token)
                except ValueError:
                    pass
                if token == container_type:
                    return True
        return False

    for key, values in filters.items():
        if key == "name":
            if not any(
                value.lstrip("/") in c.name
                for value in values
            ):
                return False
        elif key == "id":
            if not any(c.id.startswith(value) for value in values):
                return False
        elif key == "status":
            display = _display_status(c)
            if not any(value.lower() in (state, display) for value in values):
                return False
        elif key == "ancestor":
            if not any(
                value.lower() in str(c.image or "").lower()
                for value in values
            ):
                return False
        elif key == "label":
            for item in values:
                label_key, sep, label_value = item.partition("=")
                if not sep:
                    if label_key not in labels:
                        return False
                elif label_key == SANDBOX_TYPE_LABEL:
                    if not type_matches([label_value]):
                        return False
                elif labels.get(label_key) != label_value:
                    return False
        elif key in ("label.type", "type"):
            if not type_matches(values):
                return False
    return True


async def _resolve_inspect_pod_ip(record: Any) -> str:
    """Internal IP to show in ``docker inspect``, or ``""``.

    The SDK backend used to be skipped here, which left every container's
    ``NetworkSettings.*.IPAddress`` empty. Its lookup is async and batched (one
    request covers all known sandboxes, cached briefly), so it is resolved here
    in the async path instead of inside the synchronous inspect builder.
    """
    kube_env = getattr(record, "kube_env", None)
    if kube_env is None:
        return ""
    if not isinstance(kube_env, PyromindSDK):
        try:
            return kube_env.get_pod_ip() or ""
        except Exception:
            return ""
    sandbox_id = (
        getattr(kube_env, "sandbox_id", None)
        or getattr(record, "sandbox_id", None)
        or getattr(record, "pod_name", None)
    )
    if not sandbox_id:
        return ""
    try:
        from .backend.pyromind_sdk_env import batch_pod_ips

        resolved = await batch_pod_ips([sandbox_id])
    except Exception:
        logger.debug("inspect pod ip lookup failed id=%s", str(sandbox_id)[:12])
        return ""
    return resolved.get(sandbox_id) or ""


def _to_inspect(c: Any, *, pod_ip: str | None = None) -> dict[str, Any]:
    """Build the ``docker inspect`` payload.

    ``pod_ip`` is resolved by the async caller (see
    :func:`_resolve_inspect_pod_ip`): the SDK backend needs an awaitable,
    batched lookup, so it cannot happen here. When it is ``None`` the kube
    backend keeps resolving it inline, as it always did.
    """
    sandbox_id, sandbox_status = _sandbox_identity(c)
    platform_status = sandbox_status or c.state.value
    # Docker's State follows the same view as `docker ps`: until rift-client is
    # ready the container is "created", not "running".
    state_status = _docker_state(c)
    running = state_status == "running"
    mode = os.getenv("DOCKER_RT_INSPECT_MODE", "standard").lower()
    if mode == "sandbox":
        display_id = sandbox_id or c.id
        kube_env = getattr(c, "kube_env", None)
        published = getattr(c, "published_ports", None) or {}
        exposed = {key.lower(): {} for key in published}
        return {
            "id": display_id,
            "name": c.name,
            "type": "custom",
            "status": platform_status,
            "configuration": (
                getattr(kube_env, "configuration", None) or {}
                if kube_env is not None
                else {}
            ),
            "resources": (
                getattr(kube_env, "resources", None) or {}
                if kube_env is not None
                else {}
            ),
            "created_at": (
                getattr(kube_env, "created_at", None) or ""
                if kube_env is not None
                else ""
            ),
            "updated_at": (
                getattr(kube_env, "updated_at", None) or ""
                if kube_env is not None
                else ""
            ),
            "image": c.image or "",
            "volume_mounts": (
                getattr(kube_env, "volume_mounts", None) or []
                if kube_env is not None
                else []
            ),
            "port_mappings": (
                getattr(kube_env, "port_mappings", None) or []
                if kube_env is not None
                else []
            ),
            "endpoint_url": (
                getattr(kube_env, "endpoint_url", None) or ""
                if kube_env is not None
                else ""
            ),
            "web_vnc_url": (
                getattr(kube_env, "web_vnc_url", None) or ""
                if kube_env is not None
                else ""
            ),
            "usage": (
                getattr(kube_env, "usage", None) or {}
                if kube_env is not None
                else {}
            ),
            "uid": (
                getattr(kube_env, "uid", None) or ""
                if kube_env is not None
                else ""
            ),
            "system_image_path": (
                getattr(kube_env, "system_image_path", None) or ""
                if kube_env is not None
                else ""
            ),
            "screen_size": (
                getattr(kube_env, "screen_size", None) or {}
                if kube_env is not None
                else {}
            ),
            "NetworkSettings": {"Ports": dict(published)},
            "Config": {"ExposedPorts": exposed or None},
        }
    exposed = getattr(c, "exposed_ports", None) or {}
    port_bindings = getattr(c, "port_bindings", None) or {}
    published = getattr(c, "published_ports", None) or {}
    labels = dict(getattr(c, "labels", None) or {})
    labels.setdefault("com.docker-rt.pod", c.pod_name or "")
    # 与 docker ps 的 Labels 口径一致：未显式打 label 的容器也带上解析出的类型。
    labels[SANDBOX_TYPE_LABEL] = _container_type(c)
    if sandbox_id:
        labels.setdefault("docker-rt.sandbox-id", sandbox_id)
    hostname = resolve_service_name(labels=labels, container_name=c.name)
    # Networks: stub compose endpoints + Pod IP when running
    networks: dict[str, Any] = {}
    net_cfg = getattr(c, "networking_config", None) or {}
    endpoints = net_cfg.get("EndpointsConfig") or {}
    pod_ip = pod_ip or ""
    if (
        running
        and not pod_ip
        and getattr(c, "kube_env", None) is not None
        and not isinstance(c.kube_env, PyromindSDK)
    ):
        try:
            pod_ip = c.kube_env.get_pod_ip() or ""
        except Exception:
            pod_ip = ""
    if endpoints:
        for net_name in endpoints:
            networks[net_name] = {
                "IPAMConfig": None,
                "Links": None,
                "Aliases": [hostname],
                "NetworkID": "",
                "EndpointID": c.short_id,
                "Gateway": "",
                "IPAddress": pod_ip,
                "IPPrefixLen": 0,
                "IPv6Gateway": "",
                "GlobalIPv6Address": "",
                "GlobalIPv6PrefixLen": 0,
                "MacAddress": "",
                "DriverOpts": None,
            }
    else:
        networks["bridge"] = {
            "IPAMConfig": None,
            "Links": None,
            "Aliases": [hostname],
            "NetworkID": "",
            "EndpointID": c.short_id,
            "Gateway": "",
            "IPAddress": pod_ip,
            "IPPrefixLen": 0,
            "IPv6Gateway": "",
            "GlobalIPv6Address": "",
            "GlobalIPv6PrefixLen": 0,
            "MacAddress": "",
            "DriverOpts": None,
        }
    mount_list: list[dict[str, Any]] = []
    for m in parse_binds(getattr(c, "binds", None) or []):
        mount_list.append(
            {
                "Type": "bind",
                "Source": m["host_path"],
                "Destination": m["mount_path"],
                "Mode": "ro" if m.get("read_only") else "rw",
                "RW": not bool(m.get("read_only")),
                "Propagation": "rprivate",
            }
        )
    for m in getattr(c, "mounts", None) or []:
        mount_list.append(
            {
                "Type": str(m.get("Type") or "volume"),
                "Source": str(m.get("Source") or ""),
                "Destination": str(m.get("Target") or ""),
                "Mode": "",
                "RW": not bool(m.get("ReadOnly")),
                "Propagation": "rprivate",
            }
        )
    # 主进程 argv 的真实口径：只报请求里显式给出的 entrypoint/cmd；都没给时
    # 最终 argv 由平台按镜像 Entrypoint/Cmd 解析，daemon 不知道，报空而不是编造。
    _ep = getattr(c, "entrypoint", None)
    if _ep:
        _path, _args = _ep[0], list(_ep[1:]) + list(c.cmd)
    elif c.cmd:
        _path, _args = c.cmd[0], list(c.cmd[1:])
    else:
        _path, _args = "", []
    result = {
        "Id": c.id,
        "Created": _iso(c.created),
        "Path": _path,
        "Args": _args,
        "State": {
            "Status": state_status,
            "Running": running,
            "Paused": False,
            "Restarting": False,
            "OOMKilled": False,
            "Dead": c.state == ContainerState.DEAD or state_status == "dead",
            "Pid": 0,
            "ExitCode": 0 if running else getattr(c, "exit_code", 0),
            "Error": c.error or "",
            "StartedAt": _iso(c.started_at),
            "FinishedAt": _iso(c.finished_at),
        },
        "Image": c.image,
        "Name": f"/{c.name}",
        "RestartCount": 0,
        "Driver": "kube-sandbox",
        "Platform": "linux",
        "HostConfig": {
            "NetworkMode": "default",
            "PortBindings": dict(port_bindings),
            "PublishAllPorts": bool(getattr(c, "publish_all_ports", False)),
            "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
            "AutoRemove": False,
            "Privileged": False,
            "Runtime": "runc",
            "Binds": list(getattr(c, "binds", None) or []),
            "Tmpfs": dict(getattr(c, "tmpfs", None) or {}),
            "DeviceRequests": (
                [
                    {
                        "Driver": "nvidia",
                        "Count": int(getattr(c, "gpu", None) or 0),
                        "Capabilities": [["gpu"]],
                        "Options": {
                            "gpu_card": getattr(c, "gpu_card", None) or ""
                        },
                    }
                ]
                if getattr(c, "gpu", None)
                else []
            ),
            "Memory": quantity_to_bytes(getattr(c, "memory_limit", None)),
            "MemoryReservation": quantity_to_bytes(
                getattr(c, "memory_request", None)
            ),
            "NanoCpus": quantity_to_nano_cpus(getattr(c, "cpu_limit", None)),
        },
        "GraphDriver": {"Data": None, "Name": "kube-sandbox"},
        "Mounts": mount_list,
        "Config": {
            "Hostname": hostname,
            "Env": [f"{k}={v}" for k, v in c.env.items()],
            "Cmd": list(c.cmd) if c.cmd else None,
            "Entrypoint": list(_ep) if _ep is not None else None,
            "Image": c.image,
            "WorkingDir": c.working_dir,
            "Labels": labels,
            "AttachStdin": bool(getattr(c, "attach_stdin", False)),
            "AttachStdout": bool(getattr(c, "attach_stdout", True)),
            "AttachStderr": bool(getattr(c, "attach_stderr", True)),
            "Tty": bool(getattr(c, "tty", False)),
            "OpenStdin": bool(getattr(c, "open_stdin", False)),
            "StdinOnce": bool(getattr(c, "stdin_once", False)),
            "ExposedPorts": dict(exposed) if exposed else None,
        },
        "NetworkSettings": {
            "Ports": dict(published),
            "Networks": networks,
            "IPAddress": pod_ip,
        },
    }
    return result


def _schedule_reconcile(app: web.Application, store: ContainerStore) -> None:
    """Refresh the sandbox list in the background.

    ``client.list()`` is a platform API call that can take tens of seconds when
    that API is slow or unreachable; doing it inline made every ``docker ps``
    block for the same amount of time. Local records (create/rm) are already
    authoritative, so the list can be served immediately and refreshed behind
    the request; ``reconcile_pyromind_sandboxes`` keeps its own TTL.
    """
    task = app.get("reconcile_task")
    if task is not None and not task.done():
        return

    async def _run() -> None:
        try:
            await reconcile_pyromind_sandboxes(store)
        except Exception:  # noqa: BLE001
            logger.debug("background reconcile failed", exc_info=True)

    app["reconcile_task"] = asyncio.get_running_loop().create_task(_run())


async def list_containers(request: web.Request) -> web.Response:
    store: ContainerStore = request.app["store"]
    _schedule_reconcile(request.app, store)
    all_flag = request.rel_url.query.get("all", "0") in {"1", "true", "True"}
    records = store.list(all_containers=all_flag)
    filters = _parse_filters(request.rel_url.query.get("filters"))
    if not _has_type_filter(filters):
        records = [
            c for c in records if _container_type(c) != "osworld"
        ]
    records = [c for c in records if _matches_filters(c, filters)]
    return _json([_to_list_item(c) for c in records])


def _normalize_extra_hosts(raw: Any) -> list[dict[str, str]]:
    """Normalize HostConfig.ExtraHosts (docker --add-host) to {Hostname, IP}."""
    out: list[dict[str, str]] = []
    for entry in raw or []:
        if isinstance(entry, dict):
            hostname = str(entry.get("Hostname") or "").strip()
            ip = str(entry.get("IP") or "").strip()
        elif isinstance(entry, str):
            hostname, _, ip = entry.partition(":")
            hostname = hostname.strip()
            ip = ip.strip()
        else:
            continue
        if hostname and ip:
            out.append({"Hostname": hostname, "IP": ip})
    return out



async def _apply_extra_hosts(record: Any) -> None:
    """Write HostConfig.ExtraHosts (docker --add-host) into the sandbox /etc/hosts."""
    hosts = getattr(record, "extra_hosts", None) or []
    if not hosts:
        return
    kube_env = getattr(record, "kube_env", None)
    if kube_env is None or not hasattr(kube_env, "execute"):
        return
    resolved: list[tuple[str, str]] = []
    for entry in hosts:
        hostname = str(entry.get("Hostname") or "").strip()
        ip = str(entry.get("IP") or "").strip()
        if not hostname or not ip:
            continue
        if ip == "host-gateway":
            get_pod_ip = getattr(kube_env, "get_pod_ip", None)
            ip = (
                await call_environment_method(kube_env, "get_pod_ip")
                if callable(get_pod_ip)
                else None
            )
            if not ip:
                logger.warning(
                    "docker-rt could not resolve host-gateway for %s", hostname,
                )
                continue
        resolved.append((ip, hostname))
    if not resolved:
        return
    script = "; ".join(
        f"grep -F '{host}' /etc/hosts >/dev/null 2>&1 || echo '{ip} {host}' >> /etc/hosts"
        for ip, host in resolved
    )
    await call_environment_method(
        kube_env,
        "execute",
        {"command": ["sh", "-c", script]},
        cwd="/",
    )


async def create_container(request: web.Request) -> web.Response:
    store: ContainerStore = request.app["store"]
    networks: NetworkStore = request.app["networks"]
    body = await request.json()
    name = request.rel_url.query.get("name") or body.get("Name")
    image = body.get("Image") or ""
    if not image:
        return _err(400, "Image is required")
    image = store.resolve_image(image)

    # `docker create` / `docker run`（不带 -d/-i/-t）**不再拒绝**。
    # 之前这里对"要 attach stdout/stderr 但没有 stdin/tty"直接 400，可 docker CLI
    # 的 `create` 默认就带 AttachStdout/AttachStderr ⇒ 连纯 create 都被挡掉
    # （2026-10-15 用户报：docker create 直接失败）。
    # 现在前台 run 由 attach 阶段用 **exec 跑这条 Cmd** 来服务（容器常驻 + exec 干活，
    # 业界常见做法）：输出、退出码都拿得到，`--rm` 跑完自动删。

    env = parse_env_list(body.get("Env"))
    cmd = body.get("Cmd") or []
    if isinstance(cmd, str):
        cmd = [cmd]
    # docker --entrypoint：缺省 None（用镜像 Entrypoint）；显式 [] 表示清空
    entrypoint = body.get("Entrypoint")
    if isinstance(entrypoint, str):
        entrypoint = [entrypoint]
    working_dir = body.get("WorkingDir") or "/"
    labels = dict(body.get("Labels") or {})
    namespace = (
        labels.get("docker-rt.namespace")
        or request.app["namespace"]
        or DEFAULT_NAMESPACE
    )
    pull_secrets_raw = labels.get("docker-rt.image-pull-secrets", "")
    image_pull_secrets = [s.strip() for s in pull_secrets_raw.split(",") if s.strip()]
    host_config = body.get("HostConfig") or {}
    binds = list(host_config.get("Binds") or [])
    mounts = list(host_config.get("Mounts") or [])
    tmpfs_raw = host_config.get("Tmpfs") or {}
    tmpfs = {str(k): str(v) for k, v in dict(tmpfs_raw).items()}
    port_bindings = dict(host_config.get("PortBindings") or {})
    publish_all_ports = bool(host_config.get("PublishAllPorts", False))
    exposed_ports = dict(body.get("ExposedPorts") or {})
    networking_config = dict(body.get("NetworkingConfig") or {})

    extra_hosts = _normalize_extra_hosts(host_config.get("ExtraHosts") or [])
    pod_timeout = "2h"
    if len(cmd) >= 2 and cmd[0] == "sleep":
        pod_timeout = str(cmd[1])

    try:
        try:
            sandbox_type = resolve_docker_rt_sandbox_type(labels)
        except ValueError:
            # 未知取值（可能是用户自打的同名 label）按 custom 处理，不让创建失败。
            sandbox_type = "custom"
        if sandbox_type == "agent" and (port_bindings or publish_all_ports):
            raise ValueError(
                "agent sandboxes do not support port publishing "
                "(-p / --publish / --publish-all)"
            )
        # Validate publish spec early so create fails fast.
        parse_publish_spec(
            port_bindings=port_bindings,
            exposed_ports=exposed_ports,
            publish_all_ports=publish_all_ports,
        )
        memory_limit, memory_request = resolve_memory_resources(
            labels=labels,
            host_config=host_config,
        )
        cpu_limit, cpu_request = resolve_cpu_resources(
            labels=labels,
            host_config=host_config,
        )
        gpu_count, gpu_card = _resolve_gpu_resources(
            labels=labels, host_config=host_config
        )
        default_ready_timeout = int(
            request.app.get("ready_timeout", _default_ready_timeout())
        )
        record = await store.create_container(
            name=name,
            image=image,
            env=env,
            cmd=list(cmd),
            entrypoint=entrypoint,
            working_dir=working_dir,
            # `docker run --rm`：CLI 可能把 AutoRemove 放在 HostConfig 里，
            # 也可能放在 create body 顶层 —— **两处都看**（2026-10-15 实测只查
            # HostConfig 时 --rm 不生效，容器残留）。
            auto_remove=bool(
                (host_config or {}).get("AutoRemove") or body.get("AutoRemove")
            ),
            namespace=namespace,
            kubeconfig=request.app.get("kubeconfig"),
            kube_context=request.app.get("kube_context"),
            image_pull_secrets=image_pull_secrets,
            ready_timeout=int(
                labels.get(
                    "docker-rt.ready-timeout",
                    str(default_ready_timeout),
                )
            ),
            pod_timeout=pod_timeout,
            tty=bool(body.get("Tty", False)),
            attach_stdin=bool(body.get("AttachStdin", False)),
            attach_stdout=bool(body.get("AttachStdout", True)),
            attach_stderr=bool(body.get("AttachStderr", True)),
            open_stdin=bool(body.get("OpenStdin", False)),
            stdin_once=bool(body.get("StdinOnce", False)),
            binds=binds,
            mounts=mounts,
            tmpfs=tmpfs,
            labels=labels,
            networking_config=networking_config,
            port_bindings=port_bindings,
            exposed_ports=exposed_ports,
            publish_all_ports=publish_all_ports,
            memory_limit=memory_limit,
            memory_request=memory_request,
            cpu_limit=cpu_limit,
            cpu_request=cpu_request,
            extra_hosts=extra_hosts,
            gpu=gpu_count,
            gpu_card=gpu_card,
            sandbox_type=sandbox_type,
        )
    except ValueError as exc:
        return _err(400, format_exception_message(exc))
    except KeyError as exc:
        return _err(409, format_exception_message(exc))

    # Record compose network endpoints (stub)
    endpoints = networking_config.get("EndpointsConfig") or {}
    for net_name, ep_cfg in endpoints.items():
        net = networks.get(net_name)
        if net is None:
            try:
                net = networks.create(name=net_name)
            except KeyError:
                net = networks.get(net_name)
        if net is None:
            continue
        aliases: list[str] = []
        if isinstance(ep_cfg, dict):
            aliases = list(ep_cfg.get("Aliases") or [])
        networks.connect(
            net.id,
            container_id=record.id,
            aliases=aliases,
        )

    await _emit(request, action="create", record=record)
    # 一行把「真正生效的参数」说全（2026-10-23 用户反馈：创建时看不到挂载/端口）。
    # 为什么不靠上面的通用 body 预览：它按 2000 字符截断、且 ``_compact`` 会吞掉
    # 空值，长 Env / 多 Mounts 时恰好把最要紧的部分截在中间。这里记录的是
    # **归一化之后**的值（镜像已解析、资源已合并 request/limit、label 已生效），
    # 排查时不用再去猜 CLI 传了什么、我们用了什么。
    logger.info(
        "[create] id=%s name=%s image=%s cmd=%s tty=%s workdir=%s env=%d "
        "bind=%s mount=%s tmpfs=%s ports=%s exposed=%s publish_all=%s "
        "cpu=%s(req %s) mem=%s(req %s) gpu=%s/card:%s hosts=%s timeout=%s "
        "pull_secrets=%s labels=%s",
        record.id[:12],
        name or "-",
        image,
        list(cmd) or "-",
        bool(body.get("Tty", False)),
        working_dir,
        len(env),
        binds or "-",
        [mount_summary(m) for m in mounts] or "-",
        tmpfs or "-",
        port_summary(port_bindings) or "-",
        list(exposed_ports) or "-",
        publish_all_ports,
        cpu_limit,
        cpu_request,
        memory_limit,
        memory_request,
        gpu_count,
        gpu_card or "any",
        extra_hosts or "-",
        pod_timeout,
        image_pull_secrets or "-",
        {k: v for k, v in labels.items() if k.startswith("docker-rt.")} or "-",
    )
    # 注意：create 保持**标准 Docker 语义**——只登记容器、立刻返回（不启动）。
    # 真正的启动发生在 start / run；前台 run 会在 attach 阶段
    # ``_wait_container_running`` 等 sandbox 变成 Running/Up 之后才执行命令。
    return _json({"Id": record.id, "Warnings": []}, status=201)


async def start_container(request: web.Request) -> web.Response:
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")
    checkpoint = request.rel_url.query.get("checkpoint")
    if checkpoint is not None:
        checkpoint = checkpoint.strip()
        if not checkpoint:
            return _err(400, "checkpoint name is empty")
        if not _is_agent_record(record):
            return _err(
                400,
                "docker start --checkpoint is only supported for agent sandboxes",
            )
    return await _start_record(request, store, record, checkpoint=checkpoint)


async def _auto_remove_container(app: Any, record: Any) -> None:
    """前台 run 的 `--rm` 收尾 —— **直接复用 `docker rm` 的同一段逻辑**。

    为什么服务端做：docker CLI 的 `--rm` **不发** `DELETE /containers/{id}`，
    它依赖 daemon 的 AutoRemove（实测）。
    为什么后台任务：`/wait` 一写回响应客户端就走人，同步删会被取消。
    """
    try:
        await _remove_container(app, app["store"], record)
    except Exception as exc:  # noqa: BLE001
        logger.warning("foreground --rm failed for %s: %s", record.id[:12], exc)

async def _ensure_rift_for_record(record: Any) -> web.Response | None:
    """Gate the container on the platform-injected rift-client answering Ping.

    For PyromindSDK containers rift is the only business data plane. The
    binary/token are injected by k8s_middleware at Pod creation (rift-client
    runs as PID1 with --supervise); docker-rt uploads nothing. Pod Running is
    just a prerequisite: ``docker start`` must not succeed (and the record
    must not become RUNNING) until Ping answers. Failure returns 503.
    """
    kube_env = getattr(record, "kube_env", None)
    if not isinstance(kube_env, PyromindSDK):
        return None
    try:
        await kube_env.connect_rift()
        record.error = None
        return None
    except (RiftUnauthenticated, RiftPermissionDenied) as exc:
        # per-sandbox 密码与 Pipe/Secret 不一致（未 resume 的老沙箱、凭据轮换
        # 窗口）：属于凭据侧问题，按 503 处理，不回落平台 exec。
        record.error = f"[RIFT_UNAUTHORIZED] {exc}"
        logger.error("rift auth failed id=%s: %s", record.id[:12], exc)
        return _err(503, record.error)
    except RiftUnavailable as exc:
        record.error = f"[RIFT_UNAVAILABLE] {exc}"
        logger.error("rift not ready id=%s: %s", record.id[:12], exc)
        return _err(503, record.error)


async def _rift_health_loop(app: web.Application) -> None:
    """Keep the rift channel observable: ping only, never re-inject.

    The platform owns the rift-client lifecycle (PID1 of the Pod). A failed
    ping means the Pod is gone/restarting or the route is broken; the loop
    marks the channel unready and re-verifies with Ping once the platform
    reports Running again. Repeated failures back off per sandbox (up to 5
    minutes) so a legacy sandbox without injection does not hammer the API.
    """
    interval = load_rift_config().health_interval
    if interval <= 0:
        return
    store: ContainerStore = app["store"]
    failures: dict[str, int] = {}
    ping_misses: dict[str, int] = {}
    retry_at: dict[str, float] = {}
    loop = asyncio.get_running_loop()
    while True:
        for record in list(store.list(all_containers=False)):
            if record.state != ContainerState.RUNNING:
                continue
            env = getattr(record, "kube_env", None)
            if not isinstance(env, PyromindSDK):
                continue
            if retry_at.get(record.id, 0.0) > loop.time():
                continue
            # The same mutex the start/stop paths take: a reconnect here must
            # never race the Ping gate `docker start` is already running.
            lock = record.lock
            if lock.locked():
                continue
            async with lock:
                if record.state != ContainerState.RUNNING:
                    continue
                try:
                    if env.rift_ready:
                        running = await env.ping_rift_version()
                        if running:
                            ping_misses.pop(record.id, None)
                            failures.pop(record.id, None)
                            retry_at.pop(record.id, None)
                            continue
                        # One missed ping is usually a network blip; require
                        # two in a row before flipping the channel unready.
                        misses = ping_misses.get(record.id, 0) + 1
                        ping_misses[record.id] = misses
                        if misses < 2:
                            logger.warning(
                                "rift ping failed id=%s (%s/2); checking again",
                                record.id[:12],
                                misses,
                            )
                            continue
                    # A pause/resume transition leaves the Pod Pending for a
                    # while. Only re-verify once the platform says Running.
                    phase = str(await env.refresh_phase(force=True) or "").strip().lower()
                    if phase not in {"running", "up", "ready"}:
                        # "unknown" means the control plane did not answer (the
                        # refresh is bounded). Keep the last readiness instead of
                        # flipping to "not ready": a control-plane blink must not
                        # turn every exec/cp into a 409.
                        raise RiftError(
                            f"sandbox is not running yet (phase={phase or 'unknown'})"
                        )
                    env.rift_ready = False
                    logger.warning(
                        "rift channel unhealthy id=%s; re-verifying with Ping",
                        record.id[:12],
                    )
                    await env.connect_rift()
                    ping_misses.pop(record.id, None)
                    failures.pop(record.id, None)
                    retry_at.pop(record.id, None)
                except RiftError as exc:
                    count = failures.get(record.id, 0) + 1
                    failures[record.id] = count
                    delay = min(interval * (2 ** min(count - 1, 5)), 300.0)
                    retry_at[record.id] = loop.time() + delay
                    logger.warning(
                        "rift recovery failed id=%s (%s in a row, next try in %.0fs): %s",
                        record.id[:12],
                        count,
                        delay,
                        exc,
                    )
                except Exception:  # noqa: BLE001
                    count = failures.get(record.id, 0) + 1
                    failures[record.id] = count
                    delay = min(interval * (2 ** min(count - 1, 5)), 300.0)
                    retry_at[record.id] = loop.time() + delay
                    logger.exception(
                        "rift health check failed id=%s (%s in a row, next try in %.0fs)",
                        record.id[:12],
                        count,
                        delay,
                    )
        await asyncio.sleep(interval)
        # 容器被删除/退出后不会再来 ping，三个 per-id 字典必须显式剔除，
        # 否则长期频繁创建/删除沙箱会让它们无界增长。
        live_ids = {r.id for r in store.list(all_containers=True)}
        for stale in set(failures) - live_ids:
            failures.pop(stale, None)
        for stale in set(ping_misses) - live_ids:
            ping_misses.pop(stale, None)
        for stale in set(retry_at) - live_ids:
            retry_at.pop(stale, None)


def _snapshot_start_conflicts(record: Any) -> list[str]:
    """返回快照启动与容器创建配置冲突的选项（与适配层校验同一口径）。"""
    conflicts: list[str] = []
    if getattr(record, "env", None):
        conflicts.append("-e/--env")
    if list(getattr(record, "cmd", None) or []):
        conflicts.append("command")
    if getattr(record, "entrypoint", None):
        conflicts.append("--entrypoint")
    if getattr(record, "binds", None) or getattr(record, "mounts", None):
        conflicts.append("-v/--volume")
    if (
        getattr(record, "port_bindings", None)
        or getattr(record, "exposed_ports", None)
        or getattr(record, "publish_all_ports", False)
    ):
        conflicts.append("-p/--publish")
    return conflicts


def _forget_backend_sandbox(record: Any) -> None:
    """清掉已删除的 sandbox 引用，保留 record 供 inspect/rm。"""
    record.kube_env = None
    record.sandbox_id = None
    record.sandbox_status = None
    record.pod_name = None


def _sandbox_start_options(record: Any, *, snapshot_start: bool) -> dict[str, Any]:
    """组装 start_kube_environment 的创建选项。

    快照启动以 tag 内模板为准，不传容器创建时的 Cmd/env/挂载/端口，避免
    适配层把 snapshot_tag 与这些选项判成冲突。
    """
    if snapshot_start:
        return {
            "env": {},
            "binds": [],
            "mounts": [],
            "tmpfs": {},
            "command": None,
            "entrypoint": None,
            "port_bindings": {},
            "exposed_ports": {},
            "publish_all_ports": False,
        }
    return {
        "env": getattr(record, "env", None) or {},
        "binds": getattr(record, "binds", None) or [],
        "mounts": getattr(record, "mounts", None) or [],
        "tmpfs": getattr(record, "tmpfs", None) or {},
        "command": _sandbox_command(record),
        "entrypoint": getattr(record, "entrypoint", None),
        "port_bindings": getattr(record, "port_bindings", None) or {},
        "exposed_ports": getattr(record, "exposed_ports", None) or {},
        "publish_all_ports": bool(getattr(record, "publish_all_ports", False)),
    }


async def _start_record(
    request: web.Request,
    store: ContainerStore,
    record: Any,
    *,
    checkpoint: str | None = None,
) -> web.Response:
    """启动 sandbox 并等它 Running（create 与 start 共用）。"""
    await _refresh_record_state(record, store)
    async with record.lock:
        if checkpoint is not None and not _is_agent_record(record):
            return _err(
                400,
                "docker start --checkpoint is only supported for agent sandboxes",
            )
        effective_checkpoint = checkpoint
        if effective_checkpoint is None and _is_agent_record(record):
            # 停机式 checkpoint 记录在 record 上：普通 docker start 也优先从它恢复。
            effective_checkpoint = getattr(record, "snapshot_tag", None)
        if record.state == ContainerState.RUNNING:
            if checkpoint is not None:
                return _err(409, f"Container {record.name} is already running")
            kube_env = getattr(record, "kube_env", None)
            if isinstance(kube_env, PyromindSDK) and not getattr(
                kube_env, "rift_ready", False
            ):
                # Adopted/restarted sandbox: heal the data plane before telling
                # the caller it is already running.
                rift_error = await _ensure_rift_for_record(record)
                if rift_error is not None:
                    return rift_error
            return _empty(304)
        if (
            effective_checkpoint is not None
            and record.kube_env is None
            and record.sandbox_id
            and record.state in {ContainerState.EXITED, ContainerState.DEAD}
        ):
            # 适配层丢失后要 resume 既有 sandbox：先确认它仍存在，避免对
            # 已被 kill/清理删除的 sandbox 反复 resume 失败。
            old_sandbox_id = record.sandbox_id
            client = None
            exists = True
            try:
                client = get_sandbox_client()
                await call_maybe_async(client.get_sandbox, old_sandbox_id)
            except Exception as exc:  # noqa: BLE001 - 校验失败不阻断旧路径
                if getattr(exc, "status_code", None) == 404:
                    exists = False
                    logger.warning(
                        "sandbox %s for container %s is gone; starting from snapshot",
                        old_sandbox_id,
                        record.name,
                    )
                else:
                    logger.debug(
                        "could not verify sandbox %s before resume: %s",
                        old_sandbox_id,
                        exc,
                    )
            if exists:
                record.kube_env = PyromindSDK.attach_existing(
                    old_sandbox_id,
                    name=record.name,
                    image=record.image,
                    sandbox_type=_record_sandbox_type(record),
                    snapshot_tag=effective_checkpoint,
                    client=client or get_sandbox_client(),
                )
            else:
                _forget_backend_sandbox(record)
        if record.kube_env is not None and hasattr(record.kube_env, "resume"):
            try:
                if effective_checkpoint is not None:
                    await call_environment_method(
                        record.kube_env, "resume", snapshot_tag=effective_checkpoint
                    )
                else:
                    await call_environment_method(record.kube_env, "resume")
            except Exception as exc:
                record.error = format_exception_message(exc)
                await store.set_state(record, ContainerState.DEAD)
                logger.error("resume failed: %s", record.error)
                logger.debug("resume failed detail", exc_info=True)
                return _err(500, format_exception_message(exc))
            record.error = None
            record.finished_at = None
            record.started_at = time.time()
            record.pod_name = getattr(record.kube_env, "sandbox_id", None)
            record.sandbox_id = getattr(record.kube_env, "sandbox_id", None)
            if effective_checkpoint is not None:
                record.snapshot_tag = effective_checkpoint
            record.sandbox_status = getattr(
                record.kube_env, "sandbox_status", "Running"
            )
            if record.sandbox_id:
                set_mapping(record.id, record.sandbox_id)
            ready_timeout = float(getattr(record, "ready_timeout", 600) or 600)
            try:
                ready_status = await _wait_container_ready(
                    record, timeout=ready_timeout
                )
            except Exception as exc:
                record.error = format_exception_message(exc)
                # 失败现场必须保留：删掉 sandbox 后 describe/事件/原因全都查不到。
                # 与 `docker start` 语义一致，由 `docker rm` 负责清理。
                await store.set_state(record, ContainerState.DEAD)
                logger.error(
                    "resume readiness wait failed; keeping sandbox %s for "
                    "inspection (`docker rm` to delete): %s",
                    record.sandbox_id or record.id[:12],
                    record.error,
                )
                logger.debug("resume readiness detail", exc_info=True)
                return _err(500, format_exception_message(exc))
            if ready_status == "failed":
                record.error = _sandbox_start_failure(record.kube_env)
                await store.set_state(record, ContainerState.DEAD)
                logger.error(
                    "sandbox failed to start; keeping sandbox %s for inspection "
                    "(`docker rm` to delete): %s",
                    record.sandbox_id or record.id[:12],
                    record.error,
                )
                return _err(500, record.error)
            if ready_status == "stopped":
                record.finished_at = time.time()
                await store.set_state(record, ContainerState.EXITED)
                await _emit(request, action="start", record=record)
                await _emit(request, action="die", record=record)
                return _empty(204)
            try:
                await _start_port_forward(record)
            except Exception as exc:
                try:
                    await call_environment_method(record.kube_env, "cleanup")
                except Exception:
                    logger.exception("resume cleanup failed")
                _forget_backend_sandbox(record)
                record.error = format_exception_message(exc)
                await store.set_state(record, ContainerState.DEAD)
                logger.exception("port publish failed")
                return _err(500, format_exception_message(exc))
            rift_error = await _ensure_rift_for_record(record)
            if rift_error is not None:
                try:
                    await _stop_port_forward(record)
                except Exception:
                    logger.debug("stop port forward after rift failure failed", exc_info=True)
                # 同上面新起分支：resume 出来的 sandbox 也要清理，避免孤儿 Pod。
                try:
                    await call_environment_method(record.kube_env, "cleanup")
                except Exception:
                    logger.exception("resume cleanup failed")
                _forget_backend_sandbox(record)
                record.finished_at = time.time()
                await store.set_state(record, ContainerState.DEAD)
                return rift_error
            await store.set_state(record, ContainerState.RUNNING)
            _spawn_pod_watch(request.app, record.id)
            await _emit(request, action="start", record=record)
            return _empty(204)
        pull_image = store.resolve_image(record.image)
        hostname = resolve_service_name(
            labels=getattr(record, "labels", None) or {},
            container_name=record.name,
        )
        if checkpoint is not None and effective_checkpoint is not None:
            conflicts = _snapshot_start_conflicts(record)
            if conflicts:
                return _err(
                    400,
                    "docker start --checkpoint cannot be combined with "
                    + ", ".join(conflicts)
                    + " configured on this container",
                )
        start_options = _sandbox_start_options(
            record, snapshot_start=effective_checkpoint is not None
        )
        try:
            kube_env = await call_maybe_async(
                start_kube_environment,
                image=pull_image,
                namespace=record.namespace,
                working_dir=record.working_dir,
                ready_timeout=record.ready_timeout,
                pod_timeout=record.pod_timeout,
                image_pull_secrets=record.image_pull_secrets,
                kubeconfig=record.kubeconfig,
                kube_context=record.kube_context,
                container_id=record.id,
                container_name=record.name,
                volume_store=request.app.get("volumes"),
                hostname=hostname,
                tty=bool(getattr(record, "tty", False)),
                stdin=bool(
                    getattr(record, "open_stdin", False)
                    or getattr(record, "attach_stdin", False)
                ),
                memory_limit=getattr(record, "memory_limit", None),
                memory_request=getattr(record, "memory_request", None),
                cpu_limit=getattr(record, "cpu_limit", None),
                cpu_request=getattr(record, "cpu_request", None),
                gpu=getattr(record, "gpu", None),
                gpu_card=getattr(record, "gpu_card", None),
                sandbox_type=_record_sandbox_type(record),
                snapshot_tag=effective_checkpoint,
                **start_options,
            )
        except Exception as exc:
            record.error = format_exception_message(exc)
            await store.set_state(record, ContainerState.DEAD)
            logger.error("start failed: %s", record.error)
            logger.debug("start failed detail", exc_info=True)
            return _err(500, format_exception_message(exc))

        record.kube_env = kube_env
        # 前台 run 标记只对本次 start 生效；之后的生命周期（restart 等）恢复
        # 正常的 PID1 语义。
        record.foreground_attach = False
        record.sandbox_id = getattr(kube_env, "sandbox_id", None)
        record.sandbox_status = getattr(kube_env, "sandbox_status", None)
        if record.sandbox_id:
            set_mapping(record.id, record.sandbox_id)
        record.pod_name = kube_env.pod_name
        record.started_at = time.time()
        record.error = None
        if effective_checkpoint is not None:
            record.snapshot_tag = effective_checkpoint
        if getattr(kube_env, "is_terminal", False):
            record.exit_code = int(getattr(kube_env, "exit_code", 0) or 0)
            record.finished_at = time.time()
            await store.set_state(record, ContainerState.EXITED)
        else:
            # docker run -d / docker start: block until the backing sandbox is
            # actually running. The local record remains non-running so exec
            # and archive requests cannot race ahead of the Pod.
            ready_timeout = float(getattr(record, "ready_timeout", 600) or 600)
            try:
                ready_status = await _wait_container_ready(
                    record, timeout=ready_timeout
                )
            except Exception as exc:
                record.error = format_exception_message(exc)
                # 失败现场必须保留：删掉 sandbox 后 describe/事件/原因全都查不到。
                # 与 `docker start` 语义一致，由 `docker rm` 负责清理。
                await store.set_state(record, ContainerState.DEAD)
                logger.error(
                    "start readiness wait failed; keeping sandbox %s for "
                    "inspection (`docker rm` to delete): %s",
                    record.sandbox_id or record.id[:12],
                    record.error,
                )
                logger.debug("start readiness detail", exc_info=True)
                return _err(500, format_exception_message(exc))

            if ready_status == "failed":
                record.error = _sandbox_start_failure(kube_env)
                await store.set_state(record, ContainerState.DEAD)
                logger.error(
                    "sandbox failed to start; keeping sandbox %s for inspection "
                    "(`docker rm` to delete): %s",
                    record.sandbox_id or record.id[:12],
                    record.error,
                )
                return _err(500, record.error)

            if ready_status == "stopped":
                record.exit_code = int(getattr(kube_env, "exit_code", 0) or 0)
                record.finished_at = time.time()
                await store.set_state(record, ContainerState.EXITED)
            else:
                try:
                    await _start_port_forward(record)
                except Exception as exc:
                    # Roll back pod if publish fails.
                    try:
                        await call_environment_method(kube_env, "cleanup")
                    except Exception:
                        pass
                    _forget_backend_sandbox(record)
                    record.error = format_exception_message(exc)
                    await store.set_state(record, ContainerState.DEAD)
                    logger.exception("port publish failed")
                    return _err(500, format_exception_message(exc))
                # ClusterIP Service for compose DNS (ownerRef -> Pod)
                if (
                    not isinstance(kube_env, PyromindSDK)
                    and os.getenv("DOCKER_RT_SERVICE_DNS", "true").lower() not in {
                    "0",
                    "false",
                    "no",
                    }
                ):
                    try:
                        pod_uid = await asyncio.to_thread(
                            read_pod_uid,
                            namespace=record.namespace,
                            pod_name=kube_env.pod_name,
                            kubeconfig=record.kubeconfig,
                            kube_context=record.kube_context,
                        )
                        svc_name = await asyncio.to_thread(
                            create_service_for_pod,
                            namespace=record.namespace,
                            service_name=hostname,
                            pod_name=kube_env.pod_name,
                            pod_uid=pod_uid,
                            container_id=record.id,
                            exposed_ports=getattr(record, "exposed_ports", None) or {},
                            port_bindings=getattr(record, "port_bindings", None) or {},
                            kubeconfig=record.kubeconfig,
                            kube_context=record.kube_context,
                        )
                        record.k8s_service_name = svc_name
                    except Exception as exc:
                        logger.warning(
                            "Service DNS create failed for %s: %s",
                            record.name,
                            exc,
                        )
                rift_error = await _ensure_rift_for_record(record)
                if rift_error is not None:
                    try:
                        await _stop_port_forward(record)
                    except Exception:
                        logger.debug(
                            "stop port forward after rift failure failed",
                            exc_info=True,
                        )
                    # 刚拉起的 sandbox/Pod 不会因为记录变 DEAD 而消失：
                    # 必须与其它失败分支一样清理，否则留下孤儿资源。
                    try:
                        await call_environment_method(kube_env, "cleanup")
                    except Exception:
                        logger.exception("start cleanup failed")
                    _forget_backend_sandbox(record)
                    record.finished_at = time.time()
                    await store.set_state(record, ContainerState.DEAD)
                    return rift_error
                await store.set_state(record, ContainerState.RUNNING)
                _spawn_pod_watch(request.app, record.id)

    if record.state == ContainerState.RUNNING:
        try:
            await _apply_extra_hosts(record)
        except Exception:
            logger.exception(
                "failed to apply --add-host for %s", record.name,
            )

    await _emit(request, action="start", record=record)
    if record.state == ContainerState.EXITED:
        await _emit(request, action="die", record=record)
    return _empty(204)


async def _watch_pod_exit(app: web.Application, cid: str) -> None:
    """Poll until the Pod finishes or disappears; mark container exited."""
    store: ContainerStore = app["store"]
    try:
        while True:
            record = store.get(cid)
            if record is None or record.kube_env is None:
                return
            if record.state != ContainerState.RUNNING:
                return
            try:
                phase = await call_environment_method(
                    record.kube_env, "refresh_phase"
                )
            except Exception:
                logger.debug("pod watch failed id=%s", cid[:12], exc_info=True)
                await asyncio.sleep(_pod_watch_sleep_interval())
                continue
            if phase in {"Succeeded", "Failed", "NotFound"}:
                async with record.lock:
                    if record.state == ContainerState.RUNNING:
                        await _stop_port_forward(record)
                        record.exit_code = int(
                            getattr(record.kube_env, "exit_code", 0) or 0
                        )
                        record.finished_at = time.time()
                        await store.set_state(record, ContainerState.EXITED)
                        if phase == "NotFound":
                            env = record.kube_env
                            record.kube_env = None
                            record.pod_name = None
                            record.error = "pod not found"
                            if env is not None:
                                try:
                                    env.close_api()
                                except Exception:
                                    pass
                await _release_service(record, app)
                try:
                    await app["events"].emit(
                        type="container",
                        action="die",
                        actor_id=record.id,
                        attributes={
                            "name": record.name,
                            "image": record.image,
                        },
                    )
                except Exception:
                    pass
                return
            await asyncio.sleep(_pod_watch_sleep_interval())
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("pod watch crashed id=%s", cid[:12])


def _spawn_pod_watch(app: web.Application, cid: str) -> None:
    """Start ``_watch_pod_exit`` and keep a strong ref + error log."""
    tasks: set[asyncio.Task[Any]] = app.setdefault("watch_tasks", set())
    task = asyncio.create_task(_watch_pod_exit(app, cid), name=f"watch-{cid[:12]}")
    tasks.add(task)

    def _done(t: asyncio.Task[Any]) -> None:
        tasks.discard(t)
        try:
            exc = t.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            logger.error("pod watch task failed id=%s: %s", cid[:12], exc)

    task.add_done_callback(_done)


def _parse_checkpoint_exit(body: dict[str, Any]) -> bool:
    """Parse Docker's CheckpointCreate ``Exit`` flag (default: keep running)."""
    raw = body.get("Exit", body.get("exit", False))
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    text = str(raw).strip().lower()
    if text in {"0", "false", "no", "off", ""}:
        return False
    return True


def _checkpoint_client(record: Any) -> Any:
    env = getattr(record, "kube_env", None)
    client = getattr(env, "_client", None)
    if client is not None:
        return client
    return get_sandbox_client()


async def _wait_checkpoint_transition(
    record: Any,
    *,
    resume_after: bool,
    timeout: float | None = None,
) -> str:
    """Wait until the snapshot transition reaches its final state.

    ``resume_after=True`` → waits for Running (or failed/stopped).
    ``resume_after=False`` → waits for Stopped (or failed).
    """
    ready_timeout = timeout
    if ready_timeout is None:
        ready_timeout = float(getattr(record, "ready_timeout", 600) or 600)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, float(ready_timeout))
    interval = 1.0
    env = getattr(record, "kube_env", None)
    refresh = getattr(env, "refresh_phase", None)
    accepts_force = False
    if callable(refresh):
        try:
            params = inspect.signature(refresh).parameters
            accepts_force = "force" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_force = False
    last_poll_error = ""
    while True:
        phase = "Unknown"
        if callable(refresh):
            try:
                if accepts_force:
                    phase = await call_environment_method(
                        env, "refresh_phase", force=True
                    )
                else:
                    phase = await call_environment_method(env, "refresh_phase")
                last_poll_error = ""
            except Exception as exc:  # noqa: BLE001 - transient poll failure
                phase = "Unknown"
                err_text = f"{type(exc).__name__}: {exc}"
                if err_text != last_poll_error:
                    logger.warning(
                        "checkpoint phase refresh failed id=%s: %s",
                        str(getattr(record, "id", ""))[:12],
                        err_text,
                    )
                    last_poll_error = err_text
                else:
                    logger.debug(
                        "checkpoint phase refresh still failing id=%s: %s",
                        str(getattr(record, "id", ""))[:12],
                        err_text,
                    )
        phase = str(phase or "Unknown")
        if resume_after:
            if phase == "Running":
                return "running"
            # 快照会先 suspend 沙箱：Succeeded 是 paused/stopped 中间态，
            # 属于「还在进行中」，要继续等 resume 完成。
            if phase in {"Failed", "NotFound"}:
                return "failed"
        else:
            if phase in {"Succeeded", "Suspended", "NotFound"}:
                return "stopped"
            if phase == "Unknown":
                sandbox_status = str(
                    getattr(env, "sandbox_status", "") or ""
                ).strip().lower()
                if sandbox_status in {
                    "suspended",
                    "stopped",
                    "paused",
                    "exited",
                    "succeeded",
                }:
                    return "stopped"
            if phase == "Failed":
                return "failed"
        remaining = deadline - loop.time()
        if remaining <= 0:
            return "timeout"
        await asyncio.sleep(min(interval, remaining))


async def create_container_checkpoint(request: web.Request) -> web.Response:
    """POST /containers/{id}/checkpoints — docker checkpoint create."""
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")
    if not _is_agent_record(record):
        return _err(
            400,
            "docker checkpoint is only supported for agent sandboxes",
        )
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        return _err(400, "invalid checkpoint request body")
    checkpoint_dir = (
        body.get("CheckpointDir")
        or body.get("checkpoint-dir")
        or body.get("checkpoint_dir")
        or body.get("dir")
        or ""
    )
    if str(checkpoint_dir).strip():
        return _err(
            400,
            "docker-rt stores snapshots on the platform OSS; a custom "
            "CheckpointDir is not supported",
        )
    checkpoint_id = str(
        body.get("CheckpointID")
        or body.get("CheckpointId")
        or body.get("checkpoint_id")
        or ""
    ).strip()
    if not checkpoint_id:
        return _err(400, "CheckpointID is required")

    await _refresh_record_state(record, store)
    async with record.lock:
        if record.state != ContainerState.RUNNING:
            return _err(409, f"Container {cid} is not running")
        exit_flag = _parse_checkpoint_exit(body)
        resume_after = not exit_flag
        sandbox_id, _ = _sandbox_identity(record)
        if not sandbox_id:
            return _err(500, "sandbox id is missing for this container")
    # 网络调用与轮询放到锁外：慢快照不能把同容器的 docker stop/start 一起挂住。
    client = _checkpoint_client(record)
    try:
        await client.create_snapshot(
            sandbox_id,
            tag_name=checkpoint_id,
            resume_after=resume_after,
        )
    except Exception as exc:  # noqa: BLE001
        record.error = format_exception_message(exc)
        logger.error(
            "checkpoint create failed id=%s name=%s: %s",
            cid[:12],
            checkpoint_id,
            record.error,
        )
        return _err(500, format_exception_message(exc))

    outcome = await _wait_checkpoint_transition(
        record, resume_after=resume_after
    )
    if outcome == "failed" or outcome == "timeout":
        record.error = (
            f"snapshot {checkpoint_id!r} "
            f"{'did not resume' if resume_after else 'did not stop'} "
            f"({outcome})"
        )
        logger.error(
            "checkpoint transition failed id=%s name=%s outcome=%s",
            cid[:12],
            checkpoint_id,
            outcome,
        )
        return _err(500, record.error)

    if resume_after:
        rift_error = await _ensure_rift_for_record(record)
        if rift_error is not None:
            return rift_error
        async with record.lock:
            record.sandbox_status = "Running"
            record.error = None
            record.snapshot_tag = checkpoint_id
            await store.set_state(record, ContainerState.RUNNING)
        return _json({"Id": checkpoint_id}, status=201)

    # Exit=true: sandbox stopped after checkpoint; close data plane locally.
    await _stop_port_forward(record)
    env = getattr(record, "kube_env", None)
    close_rift = getattr(env, "_close_rift", None)
    if callable(close_rift):
        try:
            await call_environment_method(env, "_close_rift")
        except Exception:  # noqa: BLE001 - best effort
            logger.debug("close rift failed id=%s", cid[:12], exc_info=True)
    async with record.lock:
        record.sandbox_status = "Stopped"
        record.finished_at = time.time()
        record.exit_code = 0
        record.error = None
        # 记住刚创建的 checkpoint：之后普通 docker start 优先从它恢复。
        record.snapshot_tag = checkpoint_id
        await store.set_state(record, ContainerState.EXITED)

    await _release_service(record, request.app)
    await _emit(request, action="die", record=record)
    return _json({"Id": checkpoint_id}, status=201)


async def list_container_checkpoints(request: web.Request) -> web.Response:
    """GET /containers/{id}/checkpoints — docker checkpoint ls."""
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")
    if not _is_agent_record(record):
        return _err(
            400,
            "docker checkpoint is only supported for agent sandboxes",
        )
    sandbox_id, _ = _sandbox_identity(record)
    if not sandbox_id:
        return _err(500, "sandbox id is missing for this container")
    client = _checkpoint_client(record)
    try:
        snapshots = await client.list_snapshots(sandbox_id)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "checkpoint list failed id=%s: %s",
            cid[:12],
            format_exception_message(exc),
        )
        return _err(500, format_exception_message(exc))
    result: list[dict[str, Any]] = []
    for item in snapshots or []:
        if isinstance(item, dict):
            name = item.get("name") or (item.get("metadata") or {}).get("name")
        else:
            name = getattr(item, "name", None)
        if name:
            result.append({"Name": str(name)})
    return _json(result, status=200)


async def delete_container_checkpoint(request: web.Request) -> web.Response:
    """DELETE /containers/{id}/checkpoints/{checkpoint} — docker checkpoint rm."""
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")
    if not _is_agent_record(record):
        return _err(
            400,
            "docker checkpoint is only supported for agent sandboxes",
        )
    checkpoint = str(request.match_info.get("checkpoint") or "").strip()
    if not checkpoint:
        return _err(400, "checkpoint name is required")
    client = _checkpoint_client(record)
    try:
        deleted = await client.delete_snapshot(checkpoint)
    except Exception as exc:  # noqa: BLE001
        status_code = getattr(exc, "status_code", None)
        message = format_exception_message(exc)
        if status_code == 404 or "not found" in message.lower():
            return _err(404, f"No such checkpoint: {checkpoint}")
        logger.error(
            "checkpoint delete failed id=%s name=%s: %s",
            cid[:12],
            checkpoint,
            message,
        )
        return _err(500, message)
    if deleted is False:
        return _err(404, f"No such checkpoint: {checkpoint}")
    async with record.lock:
        if getattr(record, "snapshot_tag", None) == checkpoint:
            # 快照已删除：清掉恢复点，否则后续普通 docker start 会拿它去 resume。
            record.snapshot_tag = None
        env = getattr(record, "kube_env", None)
        if getattr(env, "snapshot_tag", None) == checkpoint:
            env.snapshot_tag = None
    return _empty(204)


async def stop_container(request: web.Request) -> web.Response:
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")

    await _refresh_record_state(record, store)
    async with record.lock:
        if record.state != ContainerState.RUNNING:
            return _empty(304)
        await _stop_port_forward(record)
        if record.kube_env is not None:
            stop = getattr(record.kube_env, "stop", None)
            if callable(stop):
                await call_environment_method(record.kube_env, "stop")
                record.sandbox_status = getattr(
                    record.kube_env, "sandbox_status", "Stopped"
                )
            else:
                old_sandbox_id = record.sandbox_id
                await call_environment_method(record.kube_env, "cleanup")
                record.sandbox_id = None
                record.sandbox_status = None
                remove_mapping(record.id, old_sandbox_id)
        record.pod_name = (
            getattr(record.kube_env, "sandbox_id", None)
            if record.kube_env is not None
            else None
        )
        record.exit_code = 0
        record.finished_at = time.time()
        await store.set_state(record, ContainerState.EXITED)

    await _release_service(record, request.app)
    await _emit(request, action="die", record=record)
    await _emit(request, action="stop", record=record)
    return _empty(204)


async def kill_container(request: web.Request) -> web.Response:
    """POST /containers/{id}/kill — ``docker kill`` (default SIGKILL)."""
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    signal = (request.rel_url.query.get("signal") or "SIGKILL").upper()
    if signal.isdigit():
        sig_name = signal
    else:
        sig_name = signal if signal.startswith("SIG") else f"SIG{signal}"

    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")

    await _refresh_record_state(record, store)

    async with record.lock:
        if record.state != ContainerState.RUNNING:
            return _err(409, f"Container {cid} is not running")
        await _stop_port_forward(record)
        if record.kube_env is not None:
            old_sandbox_id = record.sandbox_id
            try:
                await call_environment_method(record.kube_env, "cleanup")
            except Exception as exc:
                record.error = format_exception_message(exc)
                return _err(500, format_exception_message(exc))
            _forget_backend_sandbox(record)
            remove_mapping(record.id, old_sandbox_id)
        record.pod_name = None
        # Conventional exit codes: 128 + signal number (SIGKILL=9 -> 137)
        record.exit_code = 137 if "KILL" in sig_name else 143 if "TERM" in sig_name else 1
        record.finished_at = time.time()
        await store.set_state(record, ContainerState.EXITED)

    await _release_service(record, request.app)
    await _emit(request, action="kill", record=record)
    await _emit(request, action="die", record=record)
    return _empty(204)


async def restart_container(request: web.Request) -> web.Response:
    """POST /containers/{id}/restart — stop then start a fresh Pod."""
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")

    await _refresh_record_state(record, store)
    effective_checkpoint = (
        getattr(record, "snapshot_tag", None)
        if _is_agent_record(record)
        else None
    )
    if record.kube_env is not None and hasattr(record.kube_env, "restart"):
        try:
            if effective_checkpoint is not None and hasattr(
                record.kube_env, "snapshot_tag"
            ):
                record.kube_env.snapshot_tag = effective_checkpoint
            await call_environment_method(record.kube_env, "restart")
        except Exception as exc:
            return _err(
                500,
                f"restart backend failed: {format_exception_message(exc)}",
            )
        await store.set_state(record, ContainerState.RUNNING)
        record.error = None
        record.finished_at = None
        await _emit(request, action="restart", record=record)
        return _empty(204)

    # Stop if running
    async with record.lock:
        if record.state == ContainerState.RUNNING and record.kube_env is not None:
            await _stop_port_forward(record)
            await call_environment_method(record.kube_env, "cleanup")
            old_sandbox_id = record.sandbox_id
            _forget_backend_sandbox(record)
            remove_mapping(record.id, old_sandbox_id)
            record.exit_code = 0
            record.finished_at = time.time()
            await store.set_state(record, ContainerState.EXITED)

    await _release_service(record, request.app)
    await _emit(request, action="die", record=record)

    pull_image = store.resolve_image(record.image)
    hostname = resolve_service_name(
        labels=getattr(record, "labels", None) or {},
        container_name=record.name,
    )
    start_options = _sandbox_start_options(
        record, snapshot_start=effective_checkpoint is not None
    )
    async with record.lock:
        # restart 不是前台 run：没有 attach 在执行 Cmd，PID1 恢复跑用户命令。
        record.foreground_attach = False
        try:
            kube_env = await call_maybe_async(
                start_kube_environment,
                image=pull_image,
                namespace=record.namespace,
                working_dir=record.working_dir,
                ready_timeout=record.ready_timeout,
                pod_timeout=record.pod_timeout,
                image_pull_secrets=record.image_pull_secrets,
                kubeconfig=record.kubeconfig,
                kube_context=record.kube_context,
                container_id=record.id,
                container_name=record.name,
                volume_store=request.app.get("volumes"),
                hostname=hostname,
                tty=bool(getattr(record, "tty", False)),
                stdin=bool(
                    getattr(record, "open_stdin", False)
                    or getattr(record, "attach_stdin", False)
                ),
                memory_limit=getattr(record, "memory_limit", None),
                memory_request=getattr(record, "memory_request", None),
                cpu_limit=getattr(record, "cpu_limit", None),
                cpu_request=getattr(record, "cpu_request", None),
                gpu=getattr(record, "gpu", None),
                gpu_card=getattr(record, "gpu_card", None),
                sandbox_type=_record_sandbox_type(record),
                snapshot_tag=effective_checkpoint,
                **start_options,
            )
        except Exception as exc:
            record.error = format_exception_message(exc)
            await store.set_state(record, ContainerState.DEAD)
            logger.error("restart failed: %s", record.error)
            logger.debug("restart failed detail", exc_info=True)
            return _err(500, format_exception_message(exc))
        record.kube_env = kube_env
        record.sandbox_id = getattr(kube_env, "sandbox_id", None)
        record.sandbox_status = getattr(kube_env, "sandbox_status", None)
        record.pod_name = kube_env.pod_name
        if record.sandbox_id:
            set_mapping(record.id, record.sandbox_id)
        if effective_checkpoint is not None:
            record.snapshot_tag = effective_checkpoint
        record.started_at = time.time()
        record.error = None
        if getattr(kube_env, "is_terminal", False):
            record.exit_code = int(getattr(kube_env, "exit_code", 0) or 0)
            record.finished_at = time.time()
            await store.set_state(record, ContainerState.EXITED)
        else:
            try:
                await _start_port_forward(record)
            except Exception as exc:
                try:
                    await call_environment_method(kube_env, "cleanup")
                except Exception:
                    pass
                _forget_backend_sandbox(record)
                record.error = format_exception_message(exc)
                await store.set_state(record, ContainerState.DEAD)
                logger.exception("port publish failed on restart")
                return _err(500, format_exception_message(exc))
            if (
                not isinstance(kube_env, PyromindSDK)
                and os.getenv("DOCKER_RT_SERVICE_DNS", "true").lower() not in {
                "0",
                "false",
                "no",
                }
            ):
                try:
                    pod_uid = await asyncio.to_thread(
                        read_pod_uid,
                        namespace=record.namespace,
                        pod_name=kube_env.pod_name,
                        kubeconfig=record.kubeconfig,
                        kube_context=record.kube_context,
                    )
                    svc_name = await asyncio.to_thread(
                        create_service_for_pod,
                        namespace=record.namespace,
                        service_name=hostname,
                        pod_name=kube_env.pod_name,
                        pod_uid=pod_uid,
                        container_id=record.id,
                        exposed_ports=getattr(record, "exposed_ports", None) or {},
                        port_bindings=getattr(record, "port_bindings", None) or {},
                        kubeconfig=record.kubeconfig,
                        kube_context=record.kube_context,
                    )
                    record.k8s_service_name = svc_name
                except Exception as exc:
                    logger.warning(
                        "Service DNS create failed on restart for %s: %s",
                        record.name,
                        exc,
                    )
            await store.set_state(record, ContainerState.RUNNING)
            _spawn_pod_watch(request.app, record.id)
        record.exit_code = 0

    await _emit(request, action="start", record=record)
    await _emit(request, action="restart", record=record)
    return _empty(204)


async def rename_container(request: web.Request) -> web.Response:
    """POST /containers/{id}/rename?name=..."""
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    new_name = request.rel_url.query.get("name") or ""
    if not new_name:
        return _err(400, "name query parameter is required")
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")

    await _refresh_record_state(record, store)
    old_name = record.name
    try:
        await store.rename(record, new_name)
    except KeyError as exc:
        return _err(409, format_exception_message(exc))
    if record.kube_env is not None and hasattr(record.kube_env, "rename"):
        try:
            await call_environment_method(
                record.kube_env,
                "rename",
                new_name,
            )
        except Exception as exc:
            try:
                await store.rename(record, old_name)
            except Exception:
                logger.exception("failed to rollback local rename")
            return _err(
                500,
                f"rename backend failed: {format_exception_message(exc)}",
            )

    if record.kube_env is not None and record.state == ContainerState.RUNNING:
        try:
            labels, annotations = docker_rt_pod_meta(
                container_id=record.id,
                name=record.name,
                port_bindings=getattr(record, "port_bindings", None) or {},
                exposed_ports=getattr(record, "exposed_ports", None) or {},
                publish_all_ports=bool(getattr(record, "publish_all_ports", False)),
            )
            await call_environment_method(
                record.kube_env,
                "patch_pod_metadata",
                labels=labels,
                annotations=annotations,
            )
        except Exception as exc:
            logger.warning("failed to patch pod metadata after rename: %s", exc)

    await _emit(
        request,
        action="rename",
        record=record,
        extra={"oldName": old_name, "name": record.name},
    )
    return _empty(204)


async def wait_container(request: web.Request) -> web.StreamResponse:
    """POST /containers/{id}/wait

    Critical: send HTTP response **headers** immediately, then stream the JSON
    body when the condition is met. Docker CLI's ContainerWait blocks until
    headers arrive, then proceeds to ContainerStart (next-exit handshake).
    """
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    condition = (request.rel_url.query.get("condition") or "not-running").lower()

    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")
    container_id = record.id

    resp = web.StreamResponse(
        status=200,
        headers={
            "Api-Version": API_VERSION,
            "Docker-Experimental": "true",
            "Ostype": "linux",
            "Cache-Control": "no-cache",
            "Content-Type": "application/json",
        },
    )
    try:
        # Acknowledge wait so the CLI can continue to start.
        await resp.prepare(request)
    except (ClientConnectionResetError, ConnectionResetError):
        return resp


    snapshot = store.state_snapshot(container_id)
    watchdog = _wait_watchdog_interval()
    while True:
        # 前台 run：exec 跑完就记下退出码（容器本身还 Running，当"工作台"用），
        # **每轮都要先看它** —— 它可能在 /wait 挂起之后才产生。
        fg = getattr(record, "foreground_exit_code", None)
        if fg is not None:
            await _write_wait_result(
                request,
                resp,
                json.dumps({"StatusCode": int(fg)}).encode() + b"\n",
            )
            # `docker run --rm`：**服务端负责删**（实测 docker CLI 的 --rm 不发 DELETE，
            # 它依赖 daemon 的 AutoRemove）。用**后台任务**做，避免客户端读完就走
            # 导致删除被取消；删除前先 pause（cleanup 会暂停 sandbox，running 状态删不掉）。
            if bool(getattr(record, "auto_remove", False)):
                asyncio.create_task(_auto_remove_container(request.app, record))
            return resp
        if snapshot.exists and container_wait_condition_met(snapshot, condition):
            await _write_wait_result(
                request,
                resp,
                json.dumps({"StatusCode": snapshot.exit_code}).encode() + b"\n",
            )
            return resp
        if not snapshot.exists:
            if container_wait_condition_met(snapshot, condition):
                await _write_wait_result(request, resp, b'{"StatusCode":0}\n')
            else:
                await _write_wait_result(
                    request,
                    resp,
                    json.dumps(
                        {"Error": {"Message": f"No such container: {cid}"}}
                    ).encode(),
                )
            return resp

        transport = request.transport
        if transport is None or transport.is_closing():
            return resp

        changed = await store.wait_for_state_change(
            container_id,
            snapshot.revision,
            timeout=watchdog,
        )
        snapshot = (
            changed
            if changed is not None
            else store.state_snapshot(container_id)
        )


async def _remove_container(
    app: Any,
    store: "ContainerStore",
    record: Any,
    *,
    request: web.Request | None = None,
    emit_action: str = "destroy",
) -> None:
    """**删除一个容器** —— `docker rm` 与前台 run 的 `--rm` 共用这一段。

    语义（与 docker 一致）：
    * sandbox 还在 **Running/Up** ⇒ 先 **pause**（`cleanup()` 内部会 pause 再删）；
    * 其它状态（Created / Exited / 已暂停 / 不存在）⇒ **直接删**；
    * 删的是**真 sandbox**（`client.delete`），不是只暂停 —— 见
      `pyromind_sdk_env._prepare_for_cleanup()` 与 `_cleanup_once()`。

    失败会抛异常，由调用方决定怎么报（路由 ⇒ 500；`--rm` 后台任务 ⇒ 记日志）。
    """
    await _refresh_record_state(record, store)
    async with record.lock:
        if record.kube_env is not None:
            await _stop_port_forward(record)
            try:
                await call_environment_method(record.kube_env, "cleanup")
            except Exception as exc:  # noqa: BLE001
                record.error = format_exception_message(exc)
                logger.exception("container cleanup failed")
                raise
            record.kube_env = None
            record.sandbox_id = None
            record.sandbox_status = None
            record.pod_name = None
            record.exit_code = 0
            record.finished_at = time.time()
            await store.set_state(record, ContainerState.EXITED)
        else:
            await _stop_port_forward(record)

    await _release_service(record, app)
    networks: NetworkStore = app["networks"]
    networks.disconnect_container(record.id)
    remove_mapping(record.id, record.sandbox_id)
    await store.remove(record)
    if request is not None:
        await _emit(request, action=emit_action, record=record)


async def delete_container(request: web.Request) -> web.Response:
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")

    # `docker rm` / `docker rm -f` 行为一致；**与前台 run 的 `--rm` 共用同一个删除实现**
    # （Running 先 pause 再真删，其它状态直接删 —— 见 _remove_container）。
    try:
        await _remove_container(request.app, store, record, request=request)
    except Exception as exc:  # noqa: BLE001
        return _err(500, format_exception_message(exc))
    return _empty(204)

async def inspect_container(request: web.Request) -> web.Response:
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    record = store.get(cid)
    if record is None:
        await reconcile_pyromind_sandboxes(store, force=True)
        record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")
    if record.kube_env is not None and hasattr(record.kube_env, "refresh_phase"):
        try:
            kwargs = (
                {"force": True}
                if isinstance(record.kube_env, PyromindSDK)
                else {}
            )
            phase = await call_environment_method(
                record.kube_env, "refresh_phase", **kwargs
            )
            if phase == "NotFound" and record.state == ContainerState.RUNNING:
                record.finished_at = time.time()
                record.pod_name = None
                await store.set_state(record, ContainerState.EXITED)
        except Exception:
            logger.debug("inspect refresh failed id=%s", cid[:12], exc_info=True)
    return _json(_to_inspect(record, pod_ip=await _resolve_inspect_pod_ip(record)))


async def container_logs(request: web.Request) -> web.StreamResponse:
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")
    if isinstance(record.kube_env, PyromindSDK):
        return _err(
            501,
            f"docker logs is not supported by k8s-middleware; "
            f"use 'docker exec -it {cid} bash' to view logs inside the container",
        )
    # Keep logs readable after the main process exits (pod retained until rm).
    if record.kube_env is None or record.state not in {
        ContainerState.RUNNING,
        ContainerState.EXITED,
    }:
        return _err(404, "container not running / no logs")

    q = request.rel_url.query
    follow = q.get("follow", "0") in {"1", "true", "True"}
    timestamps = q.get("timestamps", "0") in {"1", "true", "True"}
    tail = q.get("tail", "all")
    since = int(q.get("since", "0") or "0")
    tail_lines = None
    if tail not in {"all", "All", ""}:
        try:
            tail_lines = int(tail)
        except ValueError:
            pass
    since_seconds = since if since > 0 else None
    kube_env = record.kube_env

    resp = web.StreamResponse(
        status=200,
        headers={
            "Api-Version": API_VERSION,
            "Content-Type": "application/vnd.docker.raw-stream",
        },
    )
    await resp.prepare(request)

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    def producer() -> None:
        try:
            for chunk in kube_env.stream_logs(
                follow=follow,
                since_seconds=since_seconds,
                tail_lines=tail_lines,
                timestamps=timestamps,
            ):
                loop.call_soon_threadsafe(queue.put_nowait, chunk)
        except Exception as exc:
            logger.warning("log stream error: %s", exc)
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    threading.Thread(target=producer, daemon=True).start()
    while True:
        item = await queue.get()
        if item is None:
            break
        await resp.write(frame_stdout(item))
    return resp


# ---- images ----


def _local_cache_images() -> dict[str, str]:
    """Local archive-cache tags → archive file name (``image-cache/*.tar``)."""
    from .backend import build_sandbox

    out: dict[str, str] = {}
    try:
        cache = build_sandbox.image_cache_dir()
        for meta_path in sorted(cache.glob("*.tar.meta.json")):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 - one broken sidecar is not fatal
                continue
            archive = cache / meta_path.name[: -len(".meta.json")]
            if not archive.is_file():
                continue
            for tag in meta.get("tags") or []:
                if tag:
                    out[str(tag)] = archive.name
    except Exception:  # noqa: BLE001 - the cache scan must never fail a request
        pass
    return out


def _image_meta_for(tag: str) -> dict[str, Any]:
    """Size / created / config digest for one tag (local cache first).

    ``docker inspect`` must answer with the same numbers ``docker images``
    shows; the local archive cache is authoritative, the workspace index is the
    fallback for archives another machine built.
    """
    from .backend import build_sandbox, context_staging

    try:
        cache = build_sandbox.image_cache_dir()
        for meta_path in cache.glob("*.tar.meta.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if tag not in (meta.get("tags") or []):
                continue
            archive = cache / meta_path.name[: -len(".meta.json")]
            size = (
                archive.stat().st_size
                if archive.is_file()
                else int(meta.get("size") or 0)
            )
            return {
                "size": size,
                "created": meta.get("created"),
                "config_digest": str(meta.get("config_digest") or ""),
                "digest": str(meta.get("digest") or ""),
                # 老 sidecar 里可能带 ``workspace/`` 前缀，归一化后再交给
                # docker tag 复制进索引，避免把坏 key 传播出去。
                "archive": context_staging.normalize_archive_key(
                    str(meta.get("archive") or "")
                ),
            }
    except Exception:  # noqa: BLE001 - absence of a cache is not an error
        pass
    try:
        entry = context_staging.lookup_image_archive(tag)
    except Exception:  # noqa: BLE001
        entry = None
    if entry:
        return {
            "size": int(entry.get("size") or 0),
            "created": entry.get("created"),
            "config_digest": str(entry.get("config_digest") or ""),
            "digest": str(entry.get("digest") or ""),
            "archive": str(entry.get("archive") or ""),
        }
    return {}


def _image_index_tags() -> set[str]:
    """Tags in the persisted workspace index; never triggers a full scan."""
    from .backend import context_staging

    doc = context_staging.read_image_index()
    return {
        str(entry.get("tag"))
        for entry in (doc or {}).get("images") or []
        if isinstance(entry, dict) and entry.get("tag")
    }


def _looks_like_image_id(ref: str) -> bool:
    """Looks like ``sha256:…`` 或 12 位以上十六进制短 id（docker CLI 的写法）。"""
    bare = ref[7:] if ref.startswith("sha256:") else ref
    return len(bare) >= 12 and all(c in "0123456789abcdef" for c in bare.lower())


def _image_config_digests() -> dict[str, str]:
    """tag → config digest，来源与 ``docker images`` 列表一致。

    ``docker images`` 报出的 Id 是 config digest，``docker inspect <Id>`` /
    ``docker rmi <Id>`` 必须能反查到对应 tag；只按 tag 哈希匹配会 404。
    """
    out: dict[str, str] = {}
    try:
        from .backend import build_sandbox

        cache = build_sandbox.image_cache_dir()
        for meta_path in cache.glob("*.tar.meta.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 - one broken sidecar is not fatal
                continue
            digest = str(meta.get("config_digest") or "")
            if not digest:
                continue
            for tag in meta.get("tags") or []:
                if tag:
                    out[str(tag)] = digest
    except Exception:  # noqa: BLE001 - absence of a cache is not an error
        pass
    try:
        from .backend import context_staging

        doc = context_staging.read_image_index() or {}
        for entry in doc.get("images") or []:
            if (
                isinstance(entry, dict)
                and entry.get("tag")
                and entry.get("config_digest")
            ):
                out.setdefault(str(entry["tag"]), str(entry["config_digest"]))
    except Exception:  # noqa: BLE001
        pass
    return out


async def _resolve_known_image(request: web.Request, ref: str) -> str | None:
    """名字 / 短 ID / 完整 ID → 已知镜像名；找不到返回 ``None``。"""
    store: ContainerStore = request.app["store"]
    default = request.app["default_image"]
    names = {default} | store.known_images()
    lookup = store.resolve_image(ref) or ref
    digests = (
        await asyncio.to_thread(_image_config_digests)
        if _looks_like_image_id(lookup)
        else None
    )
    resolved = images_mod.resolve_image_name(lookup, names, config_digests=digests)
    if resolved is None:
        # 守护进程重启后内存 store 是空的，但归档仍在本地缓存/索引里。
        for loader in (_local_cache_images, _image_index_tags):
            try:
                names |= set(await asyncio.to_thread(loader))
            except Exception:  # noqa: BLE001 - absence of storage is not a 500
                pass
        resolved = images_mod.resolve_image_name(
            lookup, names, config_digests=digests
        )
    return resolved


def _image_entry_for_tag(tag: str) -> dict[str, Any] | None:
    """tag 对应的归档条目（本地缓存优先，workspace 索引兜底）。"""
    meta = _image_meta_for(tag)
    archive = str(meta.get("archive") or "")
    if not archive:
        # 索引可能还没有生成（daemon 刚启动、首次 listing 前），或本地缓存侧车
        # 缺 archive 字段。扫一次 workspace 再按 tag 匹配，否则 docker tag 只会
        # 登记内存名字，push 时报 tag does not exist。
        from .backend import context_staging

        try:
            entries = context_staging.list_workspace_images()
        except Exception:  # noqa: BLE001 - absence of storage is not an error
            entries = []
        for item in entries:
            item_archive = str(item.get("archive") or "")
            if not item_archive:
                continue
            if context_staging.tags_equivalent(tag, str(item.get("tag") or "")):
                meta = item
                archive = item_archive
                break
    if not archive:
        return None
    return {
        "tag": tag,
        "archive": archive,
        "digest": str(meta.get("digest") or ""),
        "config_digest": str(meta.get("config_digest") or ""),
        "size": int(meta.get("size") or 0),
        "created": meta.get("created"),
    }


def _drop_image_files(
    *, cache_names: set[str], archive_keys: set[str]
) -> None:
    """Delete a removed image from the local cache and the workspace.

    Best-effort per object: a missing file is fine, and a storage failure must
    not turn a successful local removal into an error.
    """
    from .backend import build_sandbox, context_staging

    cache = build_sandbox.image_cache_dir()
    for name in cache_names:
        for path in (cache / name, cache / (name + context_staging.IMAGE_META_SUFFIX)):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("docker rmi could not delete %s: %s", path, exc)
    if not archive_keys:
        return
    root = os.path.realpath(context_staging.staging_workspace())
    for key in archive_keys:
        key = context_staging.normalize_archive_key(key)
        if not key:
            continue
        for object_name in (key, key + context_staging.IMAGE_META_SUFFIX):
            # 索引文件在用户可写的 /workspace 下：绝对路径会丢掉 root，``../``
            # 也能跳出 root。realpath 后必须仍在 workspace 内才允许删除。
            path = os.path.realpath(os.path.join(root, object_name))
            if path == root or not path.startswith(root + os.sep):
                logger.warning(
                    "docker rmi refusing to delete %s outside %s", path, root
                )
                continue
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("docker rmi could not delete %s: %s", path, exc)


async def list_images(request: web.Request) -> web.Response:
    """`docker images` —— 只列有归档的镜像，本地缓存优先。

    1. **本地归档缓存**（`~/.docker-rt/image-cache/`）：构建完成时 daemon
       通过 middleware 文件通道把归档拉回来的本地副本 —— 最快、最可靠，
       workspace 网关的读路径（AccessDenied / 断流）完全不参与；
    2. **workspace 归档索引**（`docker_images/index.json`）：覆盖其它机器或
       更早构建的归档，一次 ranged GET 读取。

    容器（构建沙箱、集群里跑着的沙箱）引用的镜像**不算本地镜像**：它们只
    存在于集群侧，列出来会让 `docker images` 凭空多出 kaniko 构建镜像、
    osworld 等用户没构建过的名字（2026-11-06 用户报）。

    另外，``docker pull`` / ``docker push`` / ``docker build`` 显式注册过的
    镜像即使没有本地归档也要列出来（Docker 语义：pull 完 `docker images`
    能看到它）。
    """
    from .backend import context_staging, build_sandbox, image_meta

    # Storage is optional: JupyterLab builds keep the archive on the shared
    # workspace and the daemon's local cache; the workspace index is only a
    # convenience for other machines. Without it, list what this daemon knows.
    store: ContainerStore = request.app["store"]
    summaries: list[dict[str, Any]] = []
    seen: set[str] = set()

    # 1) local archive cache — written by every build of this daemon
    try:
        cache_dir = build_sandbox.image_cache_dir()
        for meta_path in sorted(cache_dir.glob("*.tar.meta.json")):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            archive = cache_dir / meta_path.name[: -len(".meta.json")]
            if not archive.is_file():
                continue
            for tag in meta.get("tags") or []:
                if tag in seen:
                    continue
                seen.add(tag)
                summaries.append(
                    images_mod.to_image_summary(
                        tag,
                        created=meta.get("created"),
                        size=archive.stat().st_size,
                        config_digest=str(meta.get("config_digest") or ""),
                        repo_digests=image_meta.repo_digests(tag),
                    )
                )
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("docker_rt").warning(
            "cannot scan the local image cache: %s", exc
        )

    # 2) the workspace archive index (built once by a scan; updated by builds)
    try:
        started = time.monotonic()
        entries = await asyncio.to_thread(context_staging.list_workspace_images)
        logging.getLogger("docker_rt").info(
            "workspace images: %d entr(y/ies) in %.1fs",
            len(entries),
            time.monotonic() - started,
        )
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("docker_rt").warning(
            "cannot list workspace image archives: %s", exc
        )
        entries = []
    for entry in entries:
        if entry["tag"] in seen:
            continue
        seen.add(entry["tag"])
        summaries.append(
            images_mod.to_image_summary(
                entry["tag"],
                created=entry.get("created"),
                size=entry.get("size") or 0,
                config_digest=str(entry.get("config_digest") or ""),
                repo_digests=image_meta.repo_digests(entry["tag"]),
            )
        )

    # 3) explicitly pulled/pushed names without an archive (pull is a stub).
    # Build aliases are skipped when their real (registry) tag is already listed:
    # the index/cache entry is the image, the alias is only a lookup shortcut.
    for name in sorted(store.registered_images()):
        if name in seen:
            continue
        target = store.resolve_image(name)
        if target != name and target in seen:
            continue
        seen.add(name)
        summaries.append(images_mod.to_image_summary(name))

    return _json(summaries)


async def inspect_image(request: web.Request) -> web.Response:
    """GET /images/{name}/json — required by docker-py ``images.list()``."""
    ref = request.match_info["name"]
    # A build alias (short tag) must resolve to the real registry tag: the
    # image id is derived from the name, so answering under the alias would
    # invent a second id for the same image.
    resolved = await _resolve_known_image(request, ref)
    if resolved is None:
        return _err(404, f"No such image: {ref}")
    from .backend import image_meta

    meta = _image_meta_for(resolved)
    return _json(
        images_mod.to_image_inspect(
            resolved,
            created=meta.get("created"),
            size=int(meta.get("size") or 0),
            config_digest=str(meta.get("config_digest") or ""),
            repo_digests=image_meta.repo_digests(resolved),
        )
    )


async def check_auth(request: web.Request) -> web.Response:
    """POST /auth — accept ``docker login``; the CLI stores the credential itself.

    Docker CLI sends the credential here and writes ``config.json`` only after a
    successful response.  Verification happens at push time, against the real
    registry, so this endpoint deliberately does not log or retain the secret.
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - malformed body is a client error
        return _err(400, "invalid auth config")
    if not isinstance(body, dict) or not (
        body.get("auth") or (body.get("username") and body.get("password"))
    ):
        return _err(400, "invalid auth config")
    return _json({"Status": "Login Succeeded"})


async def create_image(request: web.Request) -> web.StreamResponse:
    """POST /images/create — ``docker pull`` stub (records image, streams progress)."""
    store: ContainerStore = request.app["store"]
    from_image = request.rel_url.query.get("fromImage") or ""
    tag = request.rel_url.query.get("tag") or "latest"
    if not from_image:
        return _err(400, "fromImage is required")
    if ":" in from_image.rsplit("/", 1)[-1] and not request.rel_url.query.get("tag"):
        full = from_image
    else:
        full = f"{from_image}:{tag}" if tag else from_image
    store.register_image(full)

    resp = web.StreamResponse(
        status=200,
        headers={
            "Api-Version": API_VERSION,
            "Content-Type": "application/json",
        },
    )
    await resp.prepare(request)
    lines = [
        {"status": f"Pulling from {full}", "id": full},
        {"status": "Download complete", "progressDetail": {}, "id": full},
        {"status": "Pull complete", "progressDetail": {}, "id": full},
        {"status": f"Status: Image is up to date for {full}"},
    ]
    for line in lines:
        await resp.write((json.dumps(line) + "\n").encode())
        await resp.drain()
    await _events(request).emit(
        type="image",
        action="pull",
        actor_id=full,
        attributes={"name": full},
    )
    return resp


async def push_image(request: web.Request) -> web.StreamResponse:
    """POST /images/{name}/push — ``docker push``.

    Credentials come **only** from the Docker CLI config file
    (``~/.docker/config.json`` / ``$DOCKER_CONFIG/config.json``), keyed by the
    target registry host. ``docker login`` writes that file; ``X-Registry-Auth``
    is ignored, and there are no credential environment variables.

    The push itself happens here, in the daemon, against the archive the build
    left behind. Nothing is injected into a build container.
    """
    from .backend import context_staging, docker_config, kaniko, registry_client

    store: ContainerStore = request.app["store"]
    ref = request.match_info["name"]
    tag = (request.rel_url.query.get("tag") or "").strip()
    if tag and ":" not in ref.rsplit("/", 1)[-1]:
        ref = f"{ref}:{tag}"

    if registry_client.is_archive_name(ref):
        # The user copied a workspace file name instead of a tag. Docker also
        # appends ``:latest`` and may prefix ``docker.io/library/`` before the
        # request arrives, so the check has to look at the repository segment,
        # not ``ref.endswith('.tar')``.
        return _err(
            400,
            f"'{ref}' is an archive file name, not an image tag. Run `docker images` "
            "and push a listed tag, e.g. docker.io/jiangwc3439/gemini-web-to-api:dev-9",
        )

    destination = store.resolve_image(ref) or ref
    # The CLI may hand us a short name, an image id, or ``docker.io/library/…``
    # while the archive is stored under the configured registry prefix. Use the
    # tag the archive actually carries whenever the index can name it.
    try:
        entry = await asyncio.to_thread(
            context_staging.lookup_image_archive, destination
        )
    except Exception:  # noqa: BLE001 - lookup is a convenience, not a gate
        entry = None
    if entry and entry.get("tag"):
        destination = str(entry["tag"])
    try:
        _host, _repo, _tag = registry_client.parse_destination(destination)
        display = f"{_host}/{_repo}:{_tag}"
    except Exception:  # noqa: BLE001 - the display name must never fail a push
        _host = destination.split("/", 1)[0]
        display = destination
    username, password = docker_config.credentials_for_host(_host) or ("", "")
    if not (username and password):
        return _err(
            400,
            f"not logged in to {_host}: run 'docker login {_host}' so "
            "~/.docker/config.json (or $DOCKER_CONFIG/config.json) contains "
            "credentials for this registry",
        )

    resp = web.StreamResponse(
        status=200,
        headers={"Api-Version": API_VERSION, "Content-Type": "application/json"},
    )
    await resp.prepare(request)

    async def emit(payload: dict) -> None:
        await resp.write((json.dumps(payload) + "\n").encode())
        await resp.drain()

    await emit({"status": f"The push refers to repository [{display}]"})

    cleanup = lambda: None  # noqa: E731
    loop = asyncio.get_running_loop()
    progress_queue: "asyncio.Queue[str]" = asyncio.Queue()

    def report(message: str) -> None:
        # Called from the worker thread running the download / push.
        loop.call_soon_threadsafe(progress_queue.put_nowait, message)

    async def run_blocking(func, *args, **kwargs):
        """Run a blocking step here, streaming its progress into the response."""
        task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
        while True:
            if task.done():
                # Let the last ``call_soon_threadsafe`` callbacks run before
                # deciding there is no progress left to emit.
                await asyncio.sleep(0.05)
                while not progress_queue.empty():
                    await emit({"status": progress_queue.get_nowait()})
                if task.done() and progress_queue.empty():
                    break
            try:
                message = await asyncio.wait_for(progress_queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            await emit({"status": message})
        return task.result()

    try:
        path, cleanup = await run_blocking(
            registry_client.locate_archive,
            destination,
            images_dir=kaniko.DEFAULT_IMAGES_DIR,
        )
        try:
            # The archive is in hand now: repair an index entry that a failed
            # build-time cache fetch left at 0 B.
            await asyncio.to_thread(
                context_staging.set_image_index_size,
                destination,
                path.stat().st_size,
            )
        except Exception:  # noqa: BLE001 - repair must never fail the push
            pass
        digest = await run_blocking(
            registry_client.push_archive,
            path,
            destination,
            username=username,
            password=password,
            insecure=kaniko.registry_insecure(),
            progress=report,
        )
    except registry_client.ArchiveNotFound:
        # Docker's wording: a push names a repository:tag, never an image id.
        host, repo, tag = registry_client.parse_destination(destination)
        message = f"tag does not exist: {host}/{repo}:{tag}"
        await emit({"error": message, "errorDetail": {"message": message}})
        return resp
    except Exception as exc:  # noqa: BLE001 — Docker wants the error in the stream
        message = redact_text(str(exc))
        await emit({"error": message, "errorDetail": {"message": message}})
        return resp
    finally:
        cleanup()

    await emit({"status": f"{digest}: digest: {digest.split(':', 1)[-1]} size: ok"})
    await emit({"status": f"{destination}: pushed"})
    try:
        from .backend import image_meta

        await asyncio.to_thread(
            image_meta.record_push_digest, destination, digest
        )
    except Exception:  # noqa: BLE001 - metadata never fails a push
        logging.getLogger("docker_rt").debug(
            "could not record the push digest", exc_info=True
        )
    store.register_image(destination)
    await _events(request).emit(
        type="image",
        action="push",
        actor_id=destination,
        attributes={"name": destination},
    )
    return resp


async def tag_image(request: web.Request) -> web.Response:
    """POST /images/{name}/tag — ``docker tag``；只记录名字，不复制归档。"""
    from .backend import context_staging

    store: ContainerStore = request.app["store"]
    ref = request.match_info["name"]
    q = request.rel_url.query
    target, error = images_mod.parse_target_reference(
        q.get("repo") or q.get("repository") or "",
        q.get("tag") or "",
    )
    if target is None:
        return _err(400, error or "invalid reference format")

    resolved = await _resolve_known_image(request, ref)
    if resolved is None:
        return _err(404, f"No such image: {ref}")
    if context_staging.tags_equivalent(resolved, target):
        # Docker treats re-tagging to the same reference as a no-op.
        return _empty(201)

    entry = await asyncio.to_thread(_image_entry_for_tag, resolved)
    if entry is not None:
        try:
            await asyncio.to_thread(
                context_staging.add_image_tag,
                source_entry=entry,
                target_tag=target,
            )
        except Exception:  # noqa: BLE001 - 对外只给通用文案
            logger.exception(
                "docker tag could not record %s -> %s", resolved, target
            )
            return _err(500, "could not record the image tag")
        try:
            await asyncio.to_thread(
                context_staging.append_image_meta_tags,
                archive=str(entry.get("archive") or ""),
                tags=[target],
                entry=entry,
            )
        except Exception:  # noqa: BLE001 - index 已经记录成功，侧车只影响重建
            logger.warning(
                "docker tag recorded in the index but not the meta sidecar: "
                "%s -> %s",
                resolved,
                target,
                exc_info=True,
            )
        try:
            # 目标 tag 可能已指向别的归档：索引是移动语义，sidecar 也要同步摘掉，
            # 否则 _image_meta_for 仍优先命中旧归档的 sidecar。
            await asyncio.to_thread(
                context_staging.detach_tag_from_meta,
                tag=target,
                keep_archive=str(entry.get("archive") or ""),
            )
        except Exception:  # noqa: BLE001 - 索引已经正确，侧车清理只影响兜底
            logger.warning(
                "docker tag could not detach %s from old sidecars",
                target,
                exc_info=True,
            )

    store.register_image(target)
    await _events(request).emit(
        type="image",
        action="tag",
        actor_id=target,
        attributes={"name": target},
    )
    return _empty(201)


async def delete_image(request: web.Request) -> web.Response:
    """DELETE /images/{name} — stub remove for docker-py / SWE-bench cleanup."""
    store: ContainerStore = request.app["store"]
    ref = request.match_info["name"]
    # Resolve build aliases to the real registry tag first, so rmi removes the
    # archive/index entry instead of a shortcut that owns no bytes.
    resolved = await _resolve_known_image(request, ref)
    if resolved is None:
        # Idempotent: missing image is fine for cleanup (force=True callers).
        force = request.rel_url.query.get("force", "false").lower() in {
            "1",
            "true",
            "yes",
        }
        if force:
            return _json([])
        return _err(404, f"No such image: {ref}")

    local_cache = await asyncio.to_thread(_local_cache_images)
    from .backend import context_staging, kaniko

    store.unregister_image(resolved)
    # The tag may live in the workspace index (after a restart the store is
    # empty). Removing only the in-memory record made `docker rmi` a no-op:
    # the next `docker images` still listed the archive.
    removed: list[dict[str, Any]] = []
    live_archives: set[str] = set()
    try:
        removed, live_archives = await asyncio.to_thread(
            context_staging.remove_image_from_index, tags=[resolved]
        )
    except Exception as exc:  # noqa: BLE001 - local removal still proceeds
        logger.warning("docker rmi could not update the image index: %s", exc)

    dead_archives = {
        str(entry.get("archive") or "") for entry in removed
    } - live_archives
    dead_archives.discard("")
    cache_names = {key.rsplit("/", 1)[-1] for key in dead_archives}
    if resolved in local_cache:
        cache_names.add(local_cache[resolved])
    if not removed:
        # No index entry (index unavailable, or a pull/push stub): still drop
        # the cache file a build of this tag would have written.
        cache_names.add(kaniko.image_archive_name(resolved))
    if cache_names or dead_archives:
        await asyncio.to_thread(
            _drop_image_files,
            cache_names=cache_names,
            archive_keys=dead_archives,
        )
    try:
        from .backend import image_meta

        await asyncio.to_thread(image_meta.forget, [resolved])
    except Exception:  # noqa: BLE001 - local removal still proceeds
        logger.debug("docker rmi could not forget the push digest", exc_info=True)

    await _events(request).emit(
        type="image",
        action="delete",
        actor_id=resolved,
        attributes={"name": resolved},
    )
    # Docker returns a list of untagged/deleted layer records; empty is accepted.
    return _json(
        [
            {"Untagged": resolved},
            {
                "Deleted": images_mod.image_id(
                    resolved,
                    str(_image_meta_for(resolved).get("config_digest") or ""),
                )
            },
        ]
    )


async def stream_events(request: web.Request) -> web.StreamResponse:
    """GET /events — long-lived JSON event stream."""
    return _err(
        501,
        "docker events is not supported by k8s-middleware; "
        "use 'docker ps' and 'docker inspect' to check container state",
    )


# ``X-Docker-Container-Path-Stat`` carries a ``ContainerPathStat`` whose
# ``Mode`` is a Go ``os.FileMode`` -- and that is *not* a Unix mode_t. Go packs
# the type bits into the **most significant** bits of the uint32
# (``io/fs.ModeDir = 1 << 31``), while the low nine bits are re-used verbatim
# for rwxrwxrwx.
#
# The Docker CLI asks ``Mode.IsDir()``, which tests bit 31 only. Reporting the
# Unix ``S_IFDIR`` (0o040000, bit 14) instead therefore makes every directory
# look like a regular *file*: ``docker cp FILE CID:/`` then takes the
# "destination exists as a file" branch of moby's ``PrepareArchiveCopy`` and
# rewrites the upload archive (``RebaseArchiveEntries``) instead of streaming
# it through untouched -- and that rewrite is where a tar header can fail to
# encode, which crashes the CLI with
# ``panic: comparing uncomparable type tar.headerError``.
#
# Keep the internal convention (Unix bits -- what ``stat -c %a`` prints, also
# consumed by ``iter_archive_chunks``) and translate only when serialising.
_GO_FILEMODE_BITS = (
    (0o4000, 1 << 23),    # S_ISUID      -> fs.ModeSetuid
    (0o2000, 1 << 22),    # S_ISGID      -> fs.ModeSetgid
    (0o1000, 1 << 20),    # S_ISVTX      -> fs.ModeSticky
    (0o040000, 1 << 31),  # S_IFDIR      -> fs.ModeDir
)


def _to_go_filemode(unix_mode: Any) -> int:
    """Re-encode a Unix mode (e.g. ``0o040755``) as Go's ``os.FileMode``."""
    raw = int(unix_mode or 0)
    mode = raw & 0o777
    for unix_bit, go_bit in _GO_FILEMODE_BITS:
        if raw & unix_bit:
            mode |= go_bit
    return mode


def _wire_path_stat(stat: dict[str, Any]) -> dict[str, Any]:
    """The path-stat as the Docker API defines it (see ``_to_go_filemode``)."""
    return {**stat, "mode": _to_go_filemode(stat.get("mode"))}


async def _archive_path_stat(
    record: Any, path: str
) -> tuple[dict[str, Any] | None, Exception | None]:
    """Path stat shared by the GET/HEAD archive handlers.

    Returns ``(stat, error)``: ``error`` is the backend failure (a rejected
    sandbox exec, a broken k8s-middleware, a stopped pod) so the caller can
    answer 500, while a ``None`` stat with no error means "does not exist"
    (404) — the two are very different for the Docker CLI.

    The failure is logged here on purpose. The CLI blames *itself* for a
    failed stat: ``docker cp FILE CID:/`` reports the misleading
    ``no such directory`` (moby's ``ErrDirNotExists``, chosen once the dest
    stat fails), so without this line the daemon log shows a bare 500 and the
    real cause — e.g. ``SANDBOX_CREATION_FAILED: name 'instance_type' is not
    defined`` coming back from k8s-middleware — is nowhere to be found.
    """
    try:
        if isinstance(record.kube_env, PyromindSDK):
            return await record.kube_env.archive_path_stat(path), None
        return await asyncio.to_thread(path_stat, record.kube_env, path), None
    except Exception as exc:
        logger.warning(
            "archive stat failed id=%s path=%s: %s: %s",
            str(getattr(record, "id", ""))[:12],
            path,
            type(exc).__name__,
            exc,
        )
        return None, exc


async def get_container_archive(request: web.Request) -> web.StreamResponse | web.Response:
    """GET /containers/{id}/archive?path=... — docker cp FROM container (streamed)."""
    import base64

    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    path = request.rel_url.query.get("path") or ""
    if not path:
        return _err(400, "path is required")
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")
    await _refresh_record_state(record, store)
    if record.kube_env is None or record.state != ContainerState.RUNNING:
        return _err(409, "Container is not running")
    if _rift_not_ready(record):
        return _rift_not_ready_error(record)

    stat, error = await _archive_path_stat(record, path)
    if error is not None:
        return _err(500, format_exception_message(error))
    if stat is None:
        return _err(404, f"Could not find the file {path} in container {cid}")

    stat_b64 = base64.b64encode(
        json.dumps(_wire_path_stat(stat)).encode()
    ).decode()
    resp = web.StreamResponse(
        status=200,
        headers={
            "Api-Version": API_VERSION,
            "Content-Type": "application/x-tar",
            "X-Docker-Container-Path-Stat": stat_b64,
        },
    )
    await resp.prepare(request)

    if isinstance(record.kube_env, PyromindSDK):
        try:
            async for chunk in record.kube_env.iter_archive_chunks(path):
                await resp.write(chunk)
            await resp.drain()
        except (ConnectionResetError, ConnectionError):
            # The docker client went away — there is nobody left to receive
            # the result, so this is not worth raising over.
            logger.debug("archive get aborted by client id=%s", cid[:12])
        except Exception as exc:
            # ``resp.prepare()`` has already put "200 OK" on the wire, so we
            # cannot turn this into an error status any more. Letting the
            # exception propagate is the *only* way the client can learn the
            # tar is incomplete: aiohttp then tears the connection down and
            # the docker CLI fails loudly instead of writing a short file.
            #
            # Swallowing it here (the old behaviour) made aiohttp finish the
            # chunked body normally, so the CLI saw a well-formed response
            # containing a truncated tar and reported success.
            #
            # Note ``OSError`` is deliberately NOT in the tuple above: an
            # upstream socket failure must be reported, not mistaken for the
            # client hanging up.
            logger.error("archive get failed id=%s: %s", cid[:12], exc)
            raise
        return resp

    loop = asyncio.get_running_loop()
    out_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=32)
    err_box: list[BaseException] = []

    def _reader() -> None:
        try:
            for chunk in iter_archive_chunks(record.kube_env, path):
                fut = asyncio.run_coroutine_threadsafe(out_q.put(chunk), loop)
                fut.result(timeout=120)
        except BaseException as exc:  # noqa: BLE001 — ferry to async side
            err_box.append(exc)
        finally:
            try:
                asyncio.run_coroutine_threadsafe(out_q.put(None), loop).result(timeout=30)
            except Exception:
                pass

    threading.Thread(target=_reader, daemon=True).start()
    try:
        while True:
            chunk = await out_q.get()
            if chunk is None:
                break
            await resp.write(chunk)
        try:
            await resp.drain()
        except Exception:
            pass
    except (ConnectionResetError, ConnectionError):
        logger.debug("archive get aborted by client id=%s", cid[:12])
    if err_box:
        # Same reasoning as the PyromindSDK branch above: the 200 is already
        # sent, so raising is the only way the client can tell the archive is
        # incomplete. Do not fall through to a normal ``return resp``.
        logger.error("archive get failed id=%s: %s", cid[:12], err_box[0])
        raise err_box[0]
    return resp


async def head_container_archive(request: web.Request) -> web.Response:
    """HEAD /containers/{id}/archive?path=... — path probe used by ``docker cp``.

    Docker CLI stats the destination before PUT; without HEAD it gets 405 and
    hangs. Missing paths must be 404 (not 405) so the CLI can copy into the
    parent directory.
    """
    import base64

    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    path = request.rel_url.query.get("path") or ""
    if not path:
        return _err(400, "path is required")
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")
    if record.kube_env is None or record.state != ContainerState.RUNNING:
        return _err(409, "Container is not running")
    if _rift_not_ready(record):
        return _rift_not_ready_error(record)

    stat, error = await _archive_path_stat(record, path)
    if error is not None:
        return _err(500, format_exception_message(error))
    if stat is None:
        return _err(404, f"Could not find the file {path} in container {cid}")

    stat_b64 = base64.b64encode(
        json.dumps(_wire_path_stat(stat)).encode()
    ).decode()
    return web.Response(
        status=200,
        headers={
            "Api-Version": API_VERSION,
            "Content-Type": "application/x-tar",
            "Content-Length": "0",
            "X-Docker-Container-Path-Stat": stat_b64,
        },
    )


#: 解析 tar 头时一次读多少（判一个头只要 512 字节，读大点少几次唤醒）。
_CP_HEAD_READ = 64 * 1024
#: ``docker cp`` 上传的**本地预检**上限（字节）。默认与 k8s_middleware 的
#: ``_FILE_MAX_BYTES``（1 GiB）一致 —— **真正的闸门在那边**，这里只是提前、且
#: 不把文件攒进内存地把超限请求拒掉。``0`` = 不预检。
_CP_MAX_BYTES_DEFAULT = 1024 * 1024 * 1024
#: 覆盖开关（按项目约定：默认值写进代码，环境变量只做覆盖）。
_CP_MAX_ENV = "DOCKER_RT_CP_MAX_BYTES"


def _cp_max_bytes() -> int:
    """``DOCKER_RT_CP_MAX_BYTES``（空/非法 → 默认；``0`` 或负数 → 不预检）。"""
    raw = os.environ.get(_CP_MAX_ENV)
    if raw is None or not raw.strip():
        return _CP_MAX_BYTES_DEFAULT
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning(
            "%s=%r is not an integer; keeping the default %d bytes",
            _CP_MAX_ENV,
            raw,
            _CP_MAX_BYTES_DEFAULT,
        )
        return _CP_MAX_BYTES_DEFAULT
    return max(0, value)


def _human_bytes(n: float) -> str:
    """``1800754698`` → ``1.7GiB``（错误消息里给人看，别为它引依赖）。"""
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{int(value)}B" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}TiB"


async def _chained_chunks(prefix: bytes, content: Any) -> AsyncIterator[bytes]:
    """Replay the bytes already read for the tar-head precheck, then stream."""
    if prefix:
        yield prefix
    async for chunk in content.iter_chunked(_CP_HEAD_READ):
        yield chunk


async def _discard_body(content: Any) -> None:
    """把请求体剩余部分读掉**但不保存**。

    为什么必须先读掉再回错误：CLI 还在推 body 的时候如果直接甩一个响应回去，
    Go 的 http client 往往把它报成"写失败/broken pipe"，**我们要说的那句话就丢了**。
    读掉只是让字节过一遍（不驻留内存），CLI 收完 body 就会读到我们给的状态码与消息。
    """
    async for _chunk in content.iter_chunked(_CP_HEAD_READ):
        pass


async def put_container_archive(request: web.Request) -> web.Response:
    """PUT /containers/{id}/archive?path=... — ``docker cp`` INTO container.

    **先校验大小**（2026-10-16）：CLI 推上来的 body 是 tar，**头 512 字节里就写着
    Size**，所以最多读几十 KiB 就能判"这个文件是不是太大"。超限就 **413** 并停手 ——
    既不把它交给 SDK，也不在 daemon 里攒（老实现是先把整个 body 收进 ``chunks``
    列表、``b"".join``、再 ``io.BytesIO`` + 成员 ``read()``：同一个 1.8GB 文件同时
    活 4 份，**OOM 就出在这里**）。

    ⚠️ ``docker cli`` 那句 ``Successfully copied …`` **服务端消不掉**：它在
    ``cli/command/container/cp.go`` 的 ``copyToContainer`` 里是**无条件**先 ``Fprint``、
    再 ``return err``（源码里自带 ``// TODO(thaJeztah): error-handling looks odd here``）。
    只会撒谎的是它；我们能做的是让失败**早发生、且说得清**。客户端想不看那句，
    用 ``docker cp -q``（quiet 分支直接 return，不打 summary）。
    """
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    path = request.rel_url.query.get("path") or "/"
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")
    await _refresh_record_state(record, store)
    if record.kube_env is None or record.state != ContainerState.RUNNING:
        return _err(409, "Container is not running")
    if _rift_not_ready(record):
        return _rift_not_ready_error(record)

    # ---- 1) 先从 tar 头把大小读出来（最多几十 KiB，不进内存攒着）----
    content = request.content
    prefix = bytearray()
    head: TarHead | None = None
    try:
        while True:
            more = await content.read(_CP_HEAD_READ)
            if more:
                prefix.extend(more)
            head, _consumed, need = scan_tar_head(bytes(prefix))
            if head is not None:
                break
            if need == 0 or not more:
                # 不是我们认得的 tar（或连一个头都凑不齐）⇒ 不预检，原样交给下面
                head = None
                break
    except (ConnectionResetError, ConnectionError, ClientConnectionResetError):
        logger.debug("archive put client disconnected id=%s", cid[:12])
        return _empty(499)

    # ---- 2) 超限就拒，不传、不存 ----
    limit = _cp_max_bytes()
    if head is not None and head.size_known and limit and head.size > limit:
        await _discard_body(content)
        logger.warning(
            "docker cp rejected id=%s name=%s size=%d (> %d, %s)",
            cid[:12],
            head.name or "?",
            head.size,
            limit,
            _CP_MAX_ENV,
        )
        return _err(
            413,
            f"File too large: {_human_bytes(head.size)} ({head.size} bytes) exceeds "
            f"the limit {_human_bytes(limit)} ({limit} bytes). "
            f"Raise {_CP_MAX_ENV} to allow it (the k8s_middleware side caps files "
            f"at its own _FILE_MAX_BYTES too).",
        )

    # ---- 3) 未超限：老路径原样走（把先读掉的那段原样补回去，不丢字节）----
    try:
        if isinstance(record.kube_env, PyromindSDK):
            # 流式转发：镜像 tar 常有 GB 级，攒进内存再上传会翻倍占用。
            await record.kube_env.put_archive(
                path, _chained_chunks(bytes(prefix), content)
            )
        else:
            chunks: list[bytes] = [bytes(prefix)] if prefix else []
            async for chunk in content.iter_chunked(_CP_HEAD_READ):
                chunks.append(chunk)
            data = b"".join(chunks)
            await asyncio.to_thread(put_archive, record.kube_env, path, data)
    except (ConnectionResetError, ConnectionError, ClientConnectionResetError):
        logger.debug("archive put client disconnected id=%s", cid[:12])
        return _empty(499)
    except RiftError as exc:
        logger.warning("archive put rift unavailable id=%s: %s", cid[:12], exc)
        return _err(503, f"[RIFT_UNAVAILABLE] {format_exception_message(exc)}")
    except Exception as exc:
        logger.exception("archive put failed id=%s", cid[:12])
        return _err(500, format_exception_message(exc))
    return _empty(200)


# ---- exec ----


async def create_exec(request: web.Request) -> web.Response:
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")

    try:
        body = await request.json()
    except ConnectionResetError:
        logger.debug("exec create client disconnected id=%s", cid[:12])
        return _empty(499)
    except ValueError:
        return _err(400, "Invalid JSON body")

    # Container watches keep the local state current. Avoid a remote status
    # lookup for every exec in the normal running path.
    if record.state != ContainerState.RUNNING or record.kube_env is None:
        await _refresh_record_state(record, store)
        if record.state != ContainerState.RUNNING or record.kube_env is None:
            return _err(409, "Container is not running")

    # exec 默认走 rift；rift 不可达时由 start_exec 回退 middleware 终端，
    # 不在 create 阶段拒绝（否则 CLI 连回退的机会都没有）。

    cmd = body.get("Cmd") or []
    if isinstance(cmd, str):
        cmd = [cmd]
    if not cmd:
        return _err(400, "Cmd is required")

    # Docker API：``ConsoleSize`` 是 ``[rows, cols]``（和 CLI 的 ``resize`` 参数顺序不同）。
    # CLI 会另外发 ``POST /exec/{id}/resize``；只发 ConsoleSize 的客户端（SDK / compose）
    # 以前会退化成 80x24，现在两边都收，resize 之后到的话仍然以 resize 为准。
    console_rows, console_cols = 0, 0
    console = body.get("ConsoleSize")
    if isinstance(console, (list, tuple)) and len(console) == 2:
        try:
            console_rows = max(int(console[0] or 0), 0)
            console_cols = max(int(console[1] or 0), 0)
        except (TypeError, ValueError):
            console_rows = console_cols = 0

    exec_rec = store.create_exec(
        container_id=record.id,
        cmd=list(cmd),
        attach_stdin=bool(body.get("AttachStdin", False)),
        attach_stdout=bool(body.get("AttachStdout", True)),
        attach_stderr=bool(body.get("AttachStderr", True)),
        tty=bool(body.get("Tty", False)),
        detach_keys=body.get("DetachKeys") or "",
        privileged=bool(body.get("Privileged", False)),
        user=body.get("User") or "",
        working_dir=body.get("WorkingDir") or "",
        env=body.get("Env") or [],
        tty_rows=console_rows,
        tty_cols=console_cols,
    )
    return _json({"Id": exec_rec.id})


async def inspect_exec(request: web.Request) -> web.Response:
    store: ContainerStore = request.app["store"]
    eid = request.match_info["id"]
    exec_rec = store.get_exec(eid)
    if exec_rec is None:
        return _err(404, f"No such exec: {eid}")
    container = store.get(exec_rec.container_id)
    return _json(
        {
            "CanRemove": False,
            "ContainerID": exec_rec.container_id,
            "DetachKeys": exec_rec.detach_keys,
            "ExitCode": exec_rec.exit_code if exec_rec.exit_code is not None else 0,
            "ID": exec_rec.id,
            "OpenStderr": exec_rec.attach_stderr,
            "OpenStdin": exec_rec.attach_stdin,
            "OpenStdout": exec_rec.attach_stdout,
            "Running": exec_rec.running,
            "Pid": 0,
            "ProcessConfig": {
                "arguments": exec_rec.cmd[1:],
                "entrypoint": exec_rec.cmd[0] if exec_rec.cmd else "",
                "privileged": exec_rec.privileged,
                "tty": exec_rec.tty,
                "user": exec_rec.user,
            },
            "Container": {
                "State": {
                    "Running": bool(
                        container and container.state == ContainerState.RUNNING
                    )
                }
            }
            if container
            else None,
        }
    )


async def start_exec(request: web.Request) -> web.StreamResponse | web.Response:
    store: ContainerStore = request.app["store"]
    eid = request.match_info["id"]
    exec_rec = store.get_exec(eid)
    if exec_rec is None:
        return _err(404, f"No such exec: {eid}")

    container = store.get(exec_rec.container_id)
    if container is None or container.kube_env is None:
        return _err(404, "Container gone")

    try:
        body = await request.json()
    except ConnectionResetError:
        logger.debug("exec start client disconnected id=%s", eid[:12])
        return _empty(499)
    except Exception:
        body = {}

    if container.state != ContainerState.RUNNING:
        await _refresh_record_state(container, store)
        if container.state != ContainerState.RUNNING:
            return _err(409, "Container is not running")

    detach = bool(body.get("Detach", False))
    tty = bool(body.get("Tty", exec_rec.tty))
    kube_env = container.kube_env
    cmd = list(exec_rec.cmd)
    # Docker: exec WorkingDir defaults to the container's WorkingDir.
    cwd = (exec_rec.working_dir or container.working_dir or "").strip()
    # Interactive bash: ensure a login-capable interactive shell
    if tty and cmd in (["bash"], ["sh"], ["/bin/bash"], ["/bin/sh"]):
        cmd = [cmd[0], "-i"]
    cmd = argv_with_exec_user(cmd, exec_rec.user)
    cmd = argv_with_exec_env(cmd, exec_rec.env)

    if detach:
        exec_rec.running = True

        async def _run_detached() -> None:
            async with _exec_concurrency_guard(request.app):
                try:
                    if isinstance(kube_env, PyromindSDK):
                        async for _chunk in kube_env.iter_exec_stream(
                            list(cmd),
                            tty=tty,
                            cwd=cwd,
                        ):
                            pass
                    else:
                        await asyncio.to_thread(
                            kube_env.execute,
                            # Keep argv intact so ``sh -c '<script>'`` quoting is preserved.
                            {"command": list(cmd)},
                            cwd,
                        )
                finally:
                    exec_rec.running = False
                    exec_rec.exit_code = 0

        task = asyncio.create_task(_run_detached())
        exec_tasks: set[asyncio.Task[Any]] = request.app["exec_tasks"]
        exec_tasks.add(task)
        task.add_done_callback(exec_tasks.discard)
        return _empty(200)

    upgrade = request.headers.get("Upgrade", "").lower()
    connection = request.headers.get("Connection", "").lower()
    wants_hijack = upgrade == "tcp" or "upgrade" in connection
    interactive = wants_hijack or exec_rec.attach_stdin or tty

    if interactive:
        async with _exec_concurrency_guard(request.app):
            return await _exec_hijack(
                request,
                exec_rec,
                kube_env,
                cmd,
                tty,
                stdin=bool(exec_rec.attach_stdin),
                cwd=cwd,
            )

    # Non-interactive one-shot using raw argv (preserves quoting)
    async with _exec_concurrency_guard(request.app):
        exec_rec.running = True
        resp = web.StreamResponse(
            status=200,
            headers={
                "Api-Version": API_VERSION,
                "Content-Type": "application/vnd.docker.raw-stream",
            },
        )
        await resp.prepare(request)
        try:
            exec_rec.exit_code = await _stream_ws_oneshot(
                resp=resp,
                kube_env=kube_env,
                cmd=cmd,
                session_id=exec_rec.id,
                cwd=cwd,
            )
        except Exception:
            logger.exception("oneshot exec failed id=%s", exec_rec.id[:12])
            exec_rec.exit_code = 1
        finally:
            exec_rec.running = False
            try:
                store.prune_execs()
            except Exception:
                pass
        return resp


def _client_link_state(protocol: Any) -> str:
    """采样 hijack 连接此刻的状态，只用于终端会话的结束摘要。

    必须在 ``_force_close_hijack`` **之前**调用：那之后 transport 一定已经关了，
    这个字段就恒为 closing/gone，失去"谁先断"的判别能力（2026-10-16 踩过）。
    """
    if protocol is None:
        return "gone"
    transport = getattr(protocol, "transport", None)
    if transport is None:
        return "gone"
    try:
        return "closing" if transport.is_closing() else "open"
    except Exception:  # noqa: BLE001 - 只影响日志字段
        return "unknown"


def _force_close_hijack(request: web.Request, resp: web.StreamResponse) -> None:
    """Drop upgraded connection so aiohttp won't parse leftover raw bytes as HTTP."""
    protocol = request.protocol
    _mark_protocol_upgraded(protocol)
    # 会话结束了：把它从"半关闭也要保留 transport"的表里摘掉（那张表是给活跃会话
    # 用的），免得 id 被复用后误伤后来的连接。
    _client_eof_events.pop(id(protocol), None)
    try:
        protocol.force_close()
    except Exception:
        pass
    try:
        resp.force_close()
    except Exception:
        pass
    transport = request.transport
    if transport is not None and not transport.is_closing():
        try:
            transport.close()
        except Exception:
            pass


#: 每条 hijack（101 upgrade）连接的"客户端 stdin 已半关闭"事件。
#: 用 ``id(protocol)`` 做键、而不是给 protocol 挂属性 —— ``RequestHandler`` 是
#: ``__slots__`` 类（无 ``__dict__``），实例上既加不了新属性，也覆盖不了
#: ``eof_received``，所以钩子只能打在类上，靠这张表区分"这是不是我们的连接"。
#: 会话收尾时在 :func:`_force_close_hijack` 里摘掉，避免 id 复用误伤后来者。
_client_eof_events: dict[int, asyncio.Event] = {}


def _keep_transport_after_client_eof(protocol: Any) -> None:
    """客户端**半关闭**（stdin EOF，如 ``</dev/null``）时不让 asyncio 关掉连接。

    asyncio 的默认行为：协议没实现 ``eof_received``（aiohttp 的实现就是 ``pass``
    ⇒ 返回 ``None``）就关闭整个 transport ⇒ 之后我们写出去的输出**全部消失**。
    表现正好是 stderr 工单的形态：``docker exec -i c cmd </dev/null`` 一个字都不回
    （F 组实验：stdin 保持打开就有输出，半关闭就没有 —— 2026-10-14）。

    钩子必须打在**类**上 —— ``RequestHandler`` 是 ``__slots__`` 类（实例没有
    ``__dict__``），给实例赋值 ``protocol.eof_received = …`` 直接
    ``AttributeError: 'RequestHandler' object attribute 'eof_received' is read-only``
    （2026-10-15 本地实测，aiohttp 3.14）。旧写法正是给实例赋值，异常又被
    ``except Exception: pass`` 吃掉 ⇒ 那个"修复"一直是**静默失效**的。

    钩子只对登记过的 hijack 连接返回 ``True``（见 ``_client_eof_events``），
    其它连接原样交回 aiohttp 的行为，影响面限于 exec/attach 这条流。
    """
    if protocol is None:
        return
    _client_eof_events.setdefault(id(protocol), asyncio.Event())
    cls = type(protocol)
    if getattr(cls, "_drt_client_eof_hooked", False):
        return

    def eof_received(self: Any) -> Any:
        event = _client_eof_events.get(id(self))
        if event is None:
            # 不是 hijack 连接：保持 aiohttp 的原生行为（None ⇒ 关连接）
            return None
        event.set()
        # True ⇒ "FIN 我收下了，transport 保留"：命令可能还要继续吐输出。
        return True

    try:
        cls.eof_received = eof_received  # type: ignore[method-assign]
        cls._drt_client_eof_hooked = True
    except Exception:
        logger.debug("cannot hook eof_received on %s", cls, exc_info=True)


def _client_stdin_eof(protocol: Any) -> bool:
    """这个 hijack 连接上，客户端是否已经半关闭了 stdin。"""
    if protocol is None:
        return False
    event = _client_eof_events.get(id(protocol))
    return bool(event is not None and event.is_set())



def _take_client_stdin(protocol: Any) -> bytes:
    """取走 101 之后客户端发来的 stdin 字节（非阻塞；没有就是 ``b""``）。

    ⚠️ **只能**看 ``protocol._message_tail``：upgrade 之后 aiohttp 不再往 payload
    里喂数据（``web_protocol.data_received`` 的 upgraded 分支就是
    ``self._message_tail += data``），``request.content.readany()`` 读到的只有
    **请求体残留**，之后每次调用都**立刻返回 ``b""``**（2026-10-15 本地实测）。

    把那个 ``b""`` 当成"客户端 stdin 关了"，正是"``docker exec -it`` 进去就退"
    的根因：pump_in 第一轮就判定 EOF、给 PTY 发 Ctrl-D，shell 打印完提示符立刻退出。
    """
    tail = getattr(protocol, "_message_tail", None)
    if not tail:
        return b""
    try:
        protocol._message_tail = b""
    except (AttributeError, TypeError):
        # ⚠️ 清不掉就**绝不能**把 tail 返回去：调用方是"取到就转发"的循环（没有
        # 退避），返回同一份字节等于每 20ms 往 PTY 重放一次 ⇒ 终端刷屏、Ctrl-C
        # 都停不下来（比"丢这几个按键"严重得多）。宁可丢掉这一次输入。
        logger.warning(
            "cannot clear protocol._message_tail on %s; dropping %d bytes of "
            "client stdin instead of replaying them in a loop",
            type(protocol).__name__,
            len(tail),
        )
        return b""
    return bytes(tail)


def _mark_protocol_upgraded(protocol: Any) -> None:
    """Set ``protocol._upgraded`` when this aiohttp build supports it.

    Older aiohttp ``RequestHandler`` uses ``__slots__`` without ``_upgraded``;
    assigning then raises AttributeError (seen in Pod envs with older aiohttp).
    """
    try:
        protocol._upgraded = True
    except (AttributeError, TypeError):
        logger.debug(
            "aiohttp %s protocol lacks _upgraded; hijack continues without it",
            getattr(__import__("aiohttp"), "__version__", "?"),
        )


async def _wait_container_running(
    store: ContainerStore,
    cid: str,
    *,
    timeout: float,
) -> Any:
    """Wait until container is RUNNING with kube_env (docker run -it attaches first)."""
    deadline = time.monotonic() + max(timeout, 1.0)
    while time.monotonic() < deadline:
        record = store.get(cid)
        if record is None:
            raise RuntimeError(f"No such container: {cid}")
        if record.state == ContainerState.RUNNING and record.kube_env is not None:
            return record
        if record.state in {
            ContainerState.EXITED,
            ContainerState.DEAD,
            ContainerState.REMOVED,
        }:
            raise RuntimeError(
                f"Container {cid} is {record.state.value}"
                + (f": {record.error}" if record.error else "")
            )
        await asyncio.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for container {cid} to start")


def _begin_tcp_upgrade(
    request: web.Request, *, stdin: bool
) -> tuple[web.StreamResponse, Any]:
    """HTTP 101 Upgrade headers; pause reading when stdin is closed by client."""
    resp = web.StreamResponse(
        status=101,
        reason="UPGRADED",
        headers={
            "Connection": "Upgrade",
            "Upgrade": "tcp",
            "Api-Version": API_VERSION,
            "Content-Type": "application/vnd.docker.raw-stream",
        },
    )
    protocol = request.protocol
    _mark_protocol_upgraded(protocol)
    # 客户端半关闭（``</dev/null`` 的 stdin EOF）不许关掉整个 transport ——
    # 否则之后的输出全丢（见 _keep_transport_after_client_eof）。
    _keep_transport_after_client_eof(protocol)
    if not stdin:
        try:
            transport = request.transport
            if transport is not None:
                transport.pause_reading()
        except Exception:
            pass
    return resp, protocol


async def _exec_hijack(
    request: web.Request,
    exec_rec: Any,
    kube_env: Any,
    cmd: list[str],
    tty: bool,
    *,
    stdin: bool = True,
    cwd: str = "",
) -> web.StreamResponse:
    """HTTP 101 TCP Upgrade + bidirectional copy with the Docker CLI."""
    exec_rec.running = True
    resp, protocol = _begin_tcp_upgrade(request, stdin=stdin)
    await resp.prepare(request)

    logger.info(
        "exec hijack start id=%s cmd=%s tty=%s stdin=%s cwd=%s",
        exec_rec.id[:12],
        redact(cmd),
        tty,
        stdin,
        cwd or "/",
    )
    started_at = time.monotonic()
    try:
        return await _hijack_session(
            request,
            resp,
            protocol,
            exec_rec,
            kube_env,
            cmd,
            tty,
            stdin=stdin,
            cwd=cwd,
        )
    finally:
        # 命令在 start 那行已经记过，这里补的是**结果**：退出码和耗时。
        # 输出本身不能整段落盘（一次 exec 可能是几百 MB 的构建日志），
        # 交互式会话的字节数在 terminal summary 里单独记。
        logger.info(
            "exec hijack end id=%s cmd=%s tty=%s exit=%s elapsed=%.1fs",
            exec_rec.id[:12],
            cmd or "(attach)",
            tty,
            getattr(exec_rec, "exit_code", None),
            time.monotonic() - started_at,
        )
        try:
            request.app["store"].prune_execs()
        except Exception:
            pass


def _session_exit_code(session: Any) -> int:
    """把 ``session.exit_code`` 变成 ``/wait`` 能用的整数（``None`` ⇒ ``-1``）。

    ⚠️ **不能用 ``raw or -1``**：退出码 **0 是假值**，会被翻成 ``-1`` ⇒ ``/wait`` 回
    ``{"StatusCode": -1}`` ⇒ docker CLI 以 **255** 退出 —— 终端里就是一个红标
    （"命令失败"），而实际上会话是正常结束的（2026-10-19 用户实测：
    `docker run -it --rm ... sh` → `exit` → 容器删了、但退出码非 0）。
    """
    raw = getattr(session, "exit_code", None)
    return -1 if raw is None else int(raw)


def _is_foreground_run(
    *,
    foreground_cmd: Any,
    stdin: bool,
    tty: bool,
    record: Any,
    started_before_running: bool,
) -> bool:
    """attach 结束后要不要按"前台 run"收尾（退出码回写 + 停沙箱）。

    Docker 语义：`docker run`（前台）在容器结束时返回；`docker attach` /
    `docker start -a` 连的是已在跑的容器，断开不应结束它。两者在 Engine API
    上是同一个 attach 请求——唯一可靠的区分是"attach 打开时容器是否已经
    Running"：`docker run` 先 open attach 再 start（2026-11-30 现场）。

    * 非交互前台 run（``foreground_cmd`` 有值）⇒ 是；
    * 交互前台 run（``-it``，attach 早于 Running 打开）⇒ 是；
    * attach 到已运行容器 / 非流式 ⇒ 不是。
    """
    if foreground_cmd is not None:
        return True
    if not (stdin or tty) or not bool(list(getattr(record, "cmd", None) or [])):
        return False
    return started_before_running


def _is_foreground_attach(
    *,
    started_before_running: bool,
    stdin: bool,
    tty: bool,
    record: Any,
) -> bool:
    """这个 attach 是不是前台 ``docker run``（无 -d/-i/-t）。

    Docker CLI ``run`` 先 attach 再 start，所以 start 处理时能看到这条"客户端
    已在等命令输出"的会话。命中时沙箱 PID1 必须用长驻占位：Cmd 只能由这个
    attach 里的 exec 跑一次，否则主进程也跑一份、先退出就会把 Pod 拖进重启，
    平台判 ``failed``，exec 连 Running 都等不到（2026-12-01 现场）。
    """
    if not started_before_running or stdin or tty:
        return False
    return bool(list(getattr(record, "cmd", None) or []))


def _foreground_exec_command(record: Any) -> list[str] | None:
    """前台 run 实际 exec 的 argv：command 替换 Cmd，显式 entrypoint 与 command 合并。"""
    command = list(getattr(record, "cmd", None) or [])
    entrypoint = getattr(record, "entrypoint", None)
    argv = (list(entrypoint) if entrypoint else []) + command
    return argv or None


def _sandbox_command(record: Any) -> list[str] | None:
    """沙箱 Pod 的 PID1 argv：前台 run 用占位进程，其余按原生 Docker 语义传 Cmd。

    未给 Cmd 时返回 None，由平台按镜像 Entrypoint/Cmd 解析（与 docker run 一致）；
    前台 run 的 Cmd 由 attach 会话里的 exec 执行一次（见 :func:`_is_foreground_attach`）。
    """
    if getattr(record, "foreground_attach", False):
        return ["sleep", "infinity"]
    return list(getattr(record, "cmd", None) or []) or None


async def _stop_foreground_run_sandbox(
    request: web.Request,
    store: ContainerStore,
    record: Any,
    exit_code: int,
) -> None:
    """前台 run 结束：停掉沙箱（优先 pause，可 resume），容器置 EXITED。

    CLI 的 ``/wait`` 轮询 ``foreground_exit_code``；这里同时把宿主机侧状态收
    干净，避免"容器已退出、沙箱还在跑"的错位（2026-11-30：docker run -it
    exit 后容器一直 Up、CLI 挂死）。
    """
    async with record.lock:
        if record.state == ContainerState.RUNNING and record.kube_env is not None:
            try:
                await _stop_port_forward(record)
            except Exception:  # noqa: BLE001
                logger.debug(
                    "foreground stop: port-forward cleanup failed", exc_info=True
                )
            try:
                stop = getattr(record.kube_env, "stop", None)
                if callable(stop):
                    await call_environment_method(record.kube_env, "stop")
                else:
                    await call_environment_method(record.kube_env, "cleanup")
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "foreground stop failed id=%s: %s", record.id[:12], exc
                )
            record.sandbox_status = getattr(
                record.kube_env, "sandbox_status", "Stopped"
            )
        record.pod_name = (
            getattr(record.kube_env, "sandbox_id", None)
            if record.kube_env is not None
            else None
        )
        record.exit_code = int(exit_code)
        record.finished_at = time.time()
        await store.set_state(record, ContainerState.EXITED)
    await _release_service(record, request.app)
    await _emit(request, action="die", record=record)


async def attach_container(request: web.Request) -> web.StreamResponse | web.Response:
    """POST /containers/{id}/attach — TCP Upgrade for ``docker run -it`` / ``attach``.

    Sandbox Pods keep ``sleep`` as PID 1; attach is emulated by exec'ing the
    container's Cmd (e.g. bash) once the Pod is Running. ``docker run -it``
    opens attach before start, so we 101 first then wait for RUNNING.
    """
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    record = store.get(cid)
    if record is None:
        return _err(404, f"No such container: {cid}")

    await _refresh_record_state(record, store)
    # docker run 先 open attach 再 start；attach 到已有容器时这里已经 RUNNING。
    started_before_running = record.state != ContainerState.RUNNING
    q = request.rel_url.query

    def _flag(name: str, default: str = "0") -> bool:
        return q.get(name, default) in {"1", "true", "True"}

    want_logs = _flag("logs")
    want_stream = _flag("stream")
    want_stdin = _flag("stdin")
    if not want_logs and not want_stream:
        return _err(400, "Bad parameters: you must choose one of logs or stream or both")

    stdin = want_stdin or bool(record.attach_stdin) or bool(record.open_stdin)
    tty = bool(record.tty)
    upgrade = request.headers.get("Upgrade", "").lower()
    connection = request.headers.get("Connection", "").lower()
    wants_hijack = upgrade == "tcp" or "upgrade" in connection

    # Non-hijack logs-only: multiplex prior log bytes if the Pod is up.
    if want_logs and not want_stream and not wants_hijack:
        if record.state != ContainerState.RUNNING or record.kube_env is None:
            return _err(409, "Container is not running")
        resp = web.StreamResponse(
            status=200,
            headers={
                "Api-Version": API_VERSION,
                "Content-Type": "application/vnd.docker.raw-stream",
            },
        )
        await resp.prepare(request)
        try:
            for chunk in record.kube_env.stream_logs(tail_lines=1000):
                raw = chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8")
                await resp.write(raw if tty else frame_stdout(raw))
        except Exception:
            logger.exception("attach logs failed id=%s", record.short_id)
        return resp

    # 必须在发 101 之前打标记：CLI 收到 Upgrade 后才会发 start，start 处理
    # 据此决定沙箱 PID1（见 `_start_record`）。
    if _is_foreground_attach(
        started_before_running=started_before_running,
        stdin=stdin,
        tty=tty,
        record=record,
    ):
        record.foreground_attach = True

    session = type(
        "_AttachSession",
        (),
        {"id": record.id, "running": False, "exit_code": None},
    )()
    resp, protocol = _begin_tcp_upgrade(request, stdin=stdin)
    await resp.prepare(request)
    session.running = True

    logger.info(
        "attach hijack start id=%s stdin=%s tty=%s logs=%s stream=%s",
        record.short_id,
        stdin,
        tty,
        want_logs,
        want_stream,
    )
    attach_started_at = time.monotonic()
    # 下面有若干条 early return（等 Running 失败、no_command、logs-only），都会走到
    # 末尾的 finally；变量必须先初始化，否则 finally 里的日志读它会抛
    # UnboundLocalError，把真正的错误（比如 rift 403）盖成 aiohttp 500。
    foreground_cmd: list[str] | None = None
    try:
        # `docker run IMG`（没有命令、没有 -i/-t、也不要日志）：没有命令可跑，
        # 但要**等 sandbox 真的 running 再告诉用户**（2026-10-21 用户要求：
        # 返回时容器必须可用，不能给一个"看起来起来了、exec 却撞 409"的 id）。
        no_command = (
            not stdin
            and not tty
            and not want_logs
            and not list(getattr(record, "cmd", None) or [])
        )
        if record.state != ContainerState.RUNNING:
            # Pod 从 creating → running 要几十秒到几分钟；期间没有这行提示
            # 就是"终端卡住不动"（2026-10-21 实测：attach 静默挂了 3 分钟）。
            try:
                notice = b"docker-rt: waiting for the sandbox to be running...\r\n"
                await resp.write(notice if tty else frame_stdout(notice))
                await resp.drain()
            except (ConnectionResetError, RuntimeError, ConnectionError):
                logger.debug("attach waiting notice skipped", exc_info=True)
        try:
            record = await _wait_container_running(
                store,
                cid,
                timeout=float(getattr(record, "ready_timeout", 600) or 600),
            )
        except Exception as exc:
            logger.warning("attach wait failed id=%s: %s", cid[:12], exc)
            session.running = False
            session.exit_code = 1
            _force_close_hijack(request, resp)
            return resp

        if no_command:
            # 等到 running 了才告知（此时容器确实可用），并把退出码写给
            # ``wait?condition=next-exit``；不写 CLI 会一直挂到容器真退出
            # （2026-10-21 实测卡 3 分钟）。容器保持 Running 供后续 docker exec。
            short = record.short_id
            sandbox_id = getattr(record, "sandbox_id", None) or ""
            where = f" (sandbox {sandbox_id})" if sandbox_id else ""
            message = (
                "docker-rt: no command given; the image's default command runs "
                "as the container main process, but its output cannot be "
                f"attached here; container {short}{where} is running in the "
                "background (same as `docker run -d`). Run commands with: "
                f"docker exec {short} <cmd>\r\n"
            ).encode("utf-8")
            try:
                await resp.write(frame_stdout(message))
                await resp.drain()
            except (ConnectionResetError, RuntimeError, ConnectionError):
                logger.debug("attach no-command notice skipped", exc_info=True)
            record.foreground_exit_code = 0
            session.running = False
            session.exit_code = 0
            _force_close_hijack(request, resp)
            return resp
        try:
            record = await _wait_container_running(
                store,
                cid,
                timeout=float(getattr(record, "ready_timeout", 600) or 600),
            )
        except Exception as exc:
            logger.warning("attach wait failed id=%s: %s", cid[:12], exc)
            session.running = False
            session.exit_code = 1
            _force_close_hijack(request, resp)
            return resp

        kube_env = record.kube_env
        if want_logs and kube_env is not None:
            try:
                for chunk in kube_env.stream_logs(tail_lines=200):
                    raw = (
                        chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8")
                    )
                    await resp.write(raw if tty else frame_stdout(raw))
                await resp.drain()
            except Exception:
                logger.debug("attach prior logs skipped", exc_info=True)

        if not want_stream:
            session.running = False
            session.exit_code = 0
            _force_close_hijack(request, resp)
            return resp

        # 前台 `docker run`（无 -d/-i/-t）：请求给了 Cmd 就用 rift exec 跑一遍
        # （平台监管的主进程是另一份，输出无法 attach）；返回后把退出码记到
        # record（供 /wait 回给 CLI），`--rm` 则删容器。
        foreground_cmd = None
        if not stdin and not tty and list(getattr(record, "cmd", None) or []):
            foreground_cmd = _foreground_exec_command(record)
        try:
            resp_out = await _hijack_session(
                request,
                resp,
                protocol,
                session,
                kube_env,
                # 前台 run（无 -d/-i/-t）：把容器的 Cmd 作为 cmd 传下去，
                # 走**已验证的 oneshot/exec 路径**（输出、退出码都拿得到）。
                # 传 None 会落到"挂主进程"的死路（runtime 后端会永久阻塞）。
                foreground_cmd if foreground_cmd else None,
                tty,
                stdin=stdin,
                foreground_cmd=foreground_cmd,
            )
        finally:
            # Keep the Pod for ``docker logs`` after the process exits.
            latest = store.get(cid)
            if latest is not None and latest.kube_env is not None:
                try:
                    phase = await call_environment_method(
                        latest.kube_env, "refresh_phase"
                    )
                except Exception:
                    phase = ""
                if phase in {"Succeeded", "Failed", "NotFound"} or getattr(
                    record, "stdin_once", False
                ):
                    async with latest.lock:
                        if latest.state == ContainerState.RUNNING:
                            await _stop_port_forward(latest)
                            # 优先用 Pod 的真实退出码；拿不到才退回会话的。
                            # 同样**不能**用 `x or y`：0 是假值（"成功"会被当成没值）。
                            kube_code = getattr(latest.kube_env, "exit_code", None)
                            latest.exit_code = (
                                int(kube_code)
                                if kube_code is not None
                                else _session_exit_code(session)
                            )
                            latest.finished_at = time.time()
                            await store.set_state(latest, ContainerState.EXITED)
                            if phase == "NotFound":
                                env = latest.kube_env
                                latest.kube_env = None
                                latest.pod_name = None
                                latest.error = "pod not found"
                                if env is not None:
                                    try:
                                        env.close_api()
                                    except Exception:
                                        pass
                    await _emit(request, action="die", record=latest)
    finally:
        # 与 exec 一致：起点那行记的是「跑了什么」，这里记「结果」——
        # 前台 run 的退出码是用户唯一能看到的结论，日志里必须有。
        logger.info(
            "attach hijack end id=%s cmd=%s tty=%s exit=%s elapsed=%.1fs",
            record.short_id if record else cid[:12],
            foreground_cmd or "(pod main process)",
            tty,
            getattr(session, "exit_code", None),
            time.monotonic() - attach_started_at,
        )

    # 前台 run 的收尾：退出码写回 record（/wait 直接回它，CLI 立刻返回），
    # 停掉沙箱（Docker 语义：前台 run 结束 == 容器退出）；`--rm` 的删除由
    # /wait 的后台任务负责（CLI 自己不发 DELETE）。
    if _is_foreground_run(
        foreground_cmd=foreground_cmd,
        stdin=stdin,
        tty=tty,
        record=record,
        started_before_running=started_before_running,
    ):
        code = _session_exit_code(session)
        record.foreground_exit_code = code
        record.exit_code = code
        record.finished_at = time.time()
        await _stop_foreground_run_sandbox(request, store, record, code)
    elif not stdin and not tty and not foreground_cmd:
        # docker run IMG（没有命令、也没有 -i/-t）：容器按 -d 语义留在后台，
        # 但 CLI 挂在 wait?condition=next-exit 上，必须立刻给一个退出码。
        record.foreground_exit_code = 0
    return resp_out

    # 兜底：**任何路径都不许落空返回 None** —— aiohttp 会打
    # 'Missing return statement on request handler' 并回 500
    # （2026-10-15 线上 docker run --rm 的 attach 就栽在这）。
    return resp


def _exec_argv_with_cwd(cmd: list[str], cwd: str, session: Any) -> tuple[list[str], str]:
    """输出型通道用的 ``(argv, 要传给后端的 cwd)``。

    **cd 由 docker-rt 自己做**，不留给后端（见
    :func:`~docker_rt.backend.exec_utils.argv_with_exec_cwd`）：

    * 后端把 argv 拼成 ``sh -c 'cd … && exec "$@"'`` 时，**目录不存在**会让 ``cd`` 失败、
      命令**根本不执行**，只吐一句 ``sh: 1: cd: can't cd to <dir>`` ——
      与"命令什么都没做"无法区分（真 Docker 会明确报 ``chdir to cwd … failed``）；
    * 顺手让 exec 的语义不再依赖任何后端的包装习惯。

    目录是**容器的 WorkingDir**（``docker run -w /testbed``）时按 Docker runtime 的做法
    ``mkdir -p`` 出来；是 exec 自己的 ``-w`` 时**不建** —— 打错一个字母应该报错，
    而不是悄悄换到另一个目录去跑。
    """
    spec = (cwd or "").strip()
    if not spec or spec == "/":
        return list(cmd), spec
    create_missing = not str(getattr(session, "working_dir", "") or "").strip()
    return argv_with_exec_cwd(cmd, spec, create_missing=create_missing), ""


async def _hijack_session(
    request: web.Request,
    resp: web.StreamResponse,
    protocol: Any,
    session: Any,
    kube_env: Any,
    cmd: list[str] | None,
    tty: bool,
    *,
    stdin: bool = True,
    cwd: str = "",
    foreground_cmd: list[str] | None = None,
) -> web.StreamResponse:
    """Drive an upgraded Docker stream against kube exec/attach WS.

    ``cmd is None`` → attach to the Pod main process (``docker attach`` /
    ``docker run -it``). Otherwise exec ``cmd`` (``docker exec``).
    """
    # cd 由 docker-rt 自己包，**所有 exec 形态（oneshot / PTY / attach 带 cmd）统一**：
    # 一来它不该依赖后端/平台那层包装（目录不存在时那层会静默吞掉整条命令），
    # 二来三种形态的 cwd 语义才一致。
    if cmd is not None:
        cmd, cwd = _exec_argv_with_cwd(cmd, cwd, session)

    # Non-interactive oneshot: stream output (no full-buffer).
    if not stdin and not tty and cmd is not None:
        # 非交互 exec 再包一层「结束标记 + 等回执」：进程退出瞬间 k8s exec 代理会丢尾部
        # （实测 4MB 输出 4/6 截断；多活 1 秒 6/6 完好）。生产者等到读端确认后才退出，
        # 退出时管道已空 ⇒ 尾部不丢；读端看到 stderr 上的标记即落回执（文件 API），
        # 等不到则 60s 兜底。标记会被过滤掉，不进用户可见的 stderr。
        marker = ""
        ack_path = ""
        stdin_close = None
        if isinstance(kube_env, PyromindSDK):
            # rift's bidi stream delivers a real exit frame, so the platform-exec
            # end-marker handshake is unnecessary — and its marker lands in
            # stderr (46 bytes) where it pollutes the gateway's output preview.
            marker = ""
        try:
            session.exit_code = await _stream_ws_oneshot(
                resp=resp,
                kube_env=kube_env,
                cmd=cmd,
                session_id=getattr(session, "id", "") or "",
                cwd=cwd,
                marker=marker,
                ack_path=ack_path,
                stdin_close=stdin_close,
            )
        except Exception:
            logger.exception("hijack oneshot failed id=%s", session.id[:12])
            session.exit_code = 1
            # Do not re-raise after Upgrade — can tear down the server.
        finally:
            session.running = False
            _force_close_hijack(request, resp)
        return resp

    # Interactive ``docker exec`` (-i/-t) 默认走 rift 的 bidi Exec 流（网关里的
    # 真 PTY）；仅在 rift 尚未就绪或未注入时回退 middleware 终端，并留一行
    # 脱敏 WARNING —— 对调用方静默，不往会话里写提示。
    if isinstance(kube_env, PyromindSDK) and cmd is not None:
        channel = _pyromind_terminal_channel(kube_env)
        if channel in {"legacy", "unavailable"}:
            logger.warning(
                "interactive exec fallback to middleware terminal: reason=%s id=%s",
                "legacy_sandbox" if channel == "legacy" else "rift_not_ready",
                (getattr(session, "id", "") or "")[:12],
            )
            # 这个函数返回的是「有没有接管会话」（bool），不是 HTTP 响应：
            # 直接 return 会把 True 交给 aiohttp，中间件读 .status 就 500
            # （2026-11-24 实测：老沙箱 exec -it 进去就断、且不报错）。
            handled = await _hijack_pyromind_terminal(
                request, resp, protocol, session, kube_env, tty,
                cmd=cmd, cwd=cwd,
            )
            if not handled:
                session.running = False
                await _write_exec_error(
                    resp,
                    "[RIFT_UNAVAILABLE] cannot open an interactive session for "
                    f"{kube_env.sandbox_id}: both rift and the platform terminal "
                    "are unreachable",
                    tty=tty,
                )
                _force_close_hijack(request, resp)
            return resp
        if channel == "rift":
            return await _hijack_rift_terminal(
                request,
                resp,
                protocol,
                session,
                kube_env,
                tty,
                cmd=cmd,
                cwd=cwd,
            )

    # 前台 run 的收尾（退出码回写 record、`--rm` 清理）**不在这里做**：这一层
        # 拿不到 ``record`` / ``store`` / ``networks`` —— 它们属于 attach 那条路径
        # （见 ``attach_container``）。这里原来是从那里复制过来的残留，引用了三个
        # 未定义的名字（``record`` / ``store`` / ``resp_out``）：真跑到就 ``NameError``。
        # 而它本来就是死代码 —— 前台 run 一定 stdin/tty 都为假，早在上面 oneshot
        # 分支就返回了。
        return resp

    if isinstance(kube_env, PyromindSDK) and cmd is None:
        if not stdin and not tty and foreground_cmd:
            # 前台 `docker run`（无 -d/-i/-t）：k8s-middleware 没有"主进程输出流"，
            # 所以这里**用 exec 跑容器的 Cmd**（Cmd 由调用方从容器记录里取好传进来
            # —— 这一层拿不到 record）。输出与退出码都能拿回来；`--rm`（AutoRemove）
            # 由调用方在 attach 返回后删除。容器本身保持 Running（当"工作台"用）。
            token = uuid.uuid4().hex
            marker = f"__DRT_END_{token}__"
            session.running = True
            code = -1
            try:
                code = await _stream_pyromind_exec(
                    resp=resp,
                    kube_env=kube_env,
                    cmd=list(foreground_cmd),
                    tty=False,
                    session_id=getattr(session, "id", "") or "",
                    cwd=cwd,
                    marker="",
                    stdin_close=None,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("foreground run exec failed: %s", exc)
                code = 255
            finally:
                session.running = False
            session.exit_code = code
            _force_close_hijack(request, resp)
            return resp

        if not stdin and not tty:
            # `docker run IMG`（没有命令、没有 -i/-t）：
            # 平台已把镜像 Entrypoint/Cmd 作为 rift-client 监管的主进程在跑，
            # 但那个进程的输出不走 rift 通道，docker-rt 无法 attach 它，
            # 所以按 `docker run -d` 的工作台语义返回 —— 之前这里报
            # "this container has no command to run; use -d or -it"，
            # 用户会以为前台 run 根本没被支持（2026-10-21 实测）。
            short = (getattr(session, "id", "") or "")[:12]
            message = (
                "docker-rt: no command given; the image's default command runs "
                "as the container main process, but its output cannot be "
                f"attached here; container {short} is running in the background "
                "(same as `docker run -d`). Run commands with: "
                f"docker exec {short} <cmd>\r\n"
            ).encode("utf-8")
            try:
                await resp.write(frame_stdout(message))
                await resp.drain()
            except (ConnectionResetError, RuntimeError, ConnectionError):
                pass
            session.running = False
            session.exit_code = 0
            _force_close_hijack(request, resp)
            return resp
        # Attach has no command channel to fall back to: the terminal is the
        # only way in, so a failure is reported on the stream itself.
        attach_channel = _pyromind_terminal_channel(kube_env)
        if attach_channel in {"legacy", "unavailable"}:
            logger.warning(
                "attach fallback to middleware terminal: reason=%s id=%s",
                "legacy_sandbox" if attach_channel == "legacy" else "rift_not_ready",
                (getattr(session, "id", "") or "")[:12],
            )
            return await _hijack_pyromind_terminal(
                request, resp, protocol, session, kube_env, tty,
            )
        if attach_channel == "rift":
            return await _hijack_rift_terminal(
                request,
                resp,
                protocol,
                session,
                kube_env,
                tty,
            )

    try:
        if cmd is None:
            ws = await asyncio.to_thread(
                kube_env.attach_main,
                stdin=stdin,
                tty=tty,
            )
        else:
            ws = await asyncio.to_thread(
                kube_env.attach_exec,
                cmd,
                stdin=stdin,
                tty=tty,
                cwd=cwd,
            )
    except Exception:
        session.running = False
        logger.exception("attach/exec stream failed")
        raise

    loop = asyncio.get_running_loop()
    out_q: asyncio.Queue[bytes | None] = asyncio.Queue()
    stop = threading.Event()

    def _push_out(data: Any, *, err: bool = False) -> None:
        if not data:
            return
        raw = data.encode("utf-8") if isinstance(data, str) else data
        payload = raw if tty else (frame_stderr(raw) if err else frame_stdout(raw))
        loop.call_soon_threadsafe(out_q.put_nowait, payload)

    def k8s_reader() -> None:
        try:
            while not stop.is_set() and ws.is_open():
                ws.update(timeout=0.2)
                if ws.peek_stdout():
                    _push_out(ws.read_stdout(), err=False)
                if ws.peek_stderr():
                    _push_out(ws.read_stderr(), err=True)
            for _ in range(5):
                ws.update(timeout=0.1)
                got = False
                if ws.peek_stdout():
                    _push_out(ws.read_stdout(), err=False)
                    got = True
                if ws.peek_stderr():
                    _push_out(ws.read_stderr(), err=True)
                    got = True
                if not got:
                    break
        except Exception as exc:
            logger.debug("hijack reader end: %s", exc)
        finally:
            loop.call_soon_threadsafe(out_q.put_nowait, None)

    threading.Thread(target=k8s_reader, daemon=True).start()

    async def pump_out() -> None:
        while True:
            chunk = await out_q.get()
            if chunk is None:
                stop.set()
                break
            try:
                await resp.write(chunk)
                await resp.drain()
            except (ConnectionResetError, RuntimeError, ConnectionError):
                stop.set()
                break

    async def pump_in() -> None:
        """Read stdin from upgraded connection (_message_tail) or residual payload."""
        if not stdin:
            return
        try:
            while not stop.is_set():
                data = b""
                # Bytes received after Upgrade land here
                tail = getattr(protocol, "_message_tail", b"") or b""
                if tail:
                    try:
                        protocol._message_tail = b""
                    except (AttributeError, TypeError):
                        pass
                    data = tail
                else:
                    # Also try residual HTTP payload stream (pre-upgrade leftovers)
                    try:
                        more = await asyncio.wait_for(
                            request.content.readany(), timeout=0.05
                        )
                        if more:
                            data = more
                    except asyncio.TimeoutError:
                        pass
                    except Exception:
                        pass

                if data:

                    def _write(buf: bytes = data) -> None:
                        try:
                            if hasattr(ws, "write_stdin"):
                                try:
                                    ws.write_stdin(buf)
                                except TypeError:
                                    ws.write_stdin(
                                        buf.decode("utf-8", errors="replace")
                                    )
                        except Exception as exc:
                            logger.debug("stdin write failed: %s", exc)
                            stop.set()

                    await asyncio.to_thread(_write)
                else:
                    if not ws.is_open():
                        break
                    await asyncio.sleep(0.02)
        except Exception as exc:
            logger.debug("hijack stdin end: %s", exc)
        finally:
            stop.set()
            try:
                await asyncio.to_thread(ws.close)
            except Exception:
                pass

    try:
        await asyncio.gather(pump_out(), pump_in())
    finally:
        stop.set()
        session.running = False
        session.exit_code = _ws_returncode(ws)
        try:
            ws.close()
        except Exception:
            pass
        _force_close_hijack(request, resp)
    return resp


def _pty_output_for_client(data: bytes, *, tty: bool) -> bytes:
    """PTY 输出 → Docker 客户端真正期望的字节形态。

    ``docker exec`` 的客户端**按有没有 `-t` 决定怎么解析**输出：

    * ``tty=True`` —— 按"终端"读，字节要**原样**（加帧头反而会显示一堆转义乱码）；
    * ``tty=False`` —— 按 Docker 的 stdio **帧**读（8 字节头 + 载荷）。这时必须加帧头：
      不加的话客户端会把原始字节当成帧头去解析，长度字段是垃圾，整段输出**被丢掉**。

    2026-10-13 复现：``docker exec -i <ctr> bash -c 'echo hi'``（带 stdin、不带 ``-t``）
    完全静默 —— 走的是 PTY 通道，而这里原样写了 PTY 字节。eval harness 恰好常用这个形态
    （``docker exec -i`` 跑命令），于是表现为"命令跑了，但什么都没输出"。

    PTY 的 ``\\r\\n`` 顺手折成 ``\\n``：非 TTY 的 Docker exec 不会有 CR。
    """
    if tty:
        return data
    return frame_stdout(data.replace(b"\r\n", b"\n"))


#: exec 流上的应用层心跳间隔（秒）。必须远小于中间 HTTP/2 代理的空闲阈值：nginx 的
#: grpc_read_timeout / grpc_send_timeout / client_body_timeout 默认都是 60s，而且
#: **只被 DATA 帧重置** —— gRPC keepalive 是 PING 帧，代理自己就回了 ACK，救不了这条流。
#: 2026-10-29 实测：`docker exec -it bash` 静置 60s 后被 RST_STREAM(1) 掐掉，
#: gateway 侧看到的是 `context canceled`。
_RIFT_KEEPALIVE_S = 20.0

#: 交互式会话的空闲回收，对齐平台终端（WS_IDLE_TIMEOUT_S=1800）：只有真实流量
#: （stdin / PTY 输出 / resize）才重置，心跳帧不算。轮询粒度也照抄平台。
_RIFT_IDLE_TIMEOUT_S = 1800.0
_RIFT_IDLE_POLL_S = 30.0


def _rift_idle_notice_text() -> str:
    """空闲回收是**我们**关的：tty 会话必须说一句，否则 CLI 侧只看到干净的 EOF。"""
    return "\r\ndocker-rt: session closed after 30m idle (no keystrokes)\r\n"


#: 常用 close code 的人话（旧终端链路日志用）。
_WS_CLOSE_HINTS: dict[int, str] = {
    1000: "normal close by peer app",
    1001: "peer going away",
    1006: "no close frame from peer - hard drop or black-hole",
    1011: "peer keepalive ping timeout",
    1012: "peer uvicorn is shutting down - pod restart/rollout",
}

#: 等待首帧 ``auth_ok`` 的上限；超时视为握手失败，可换票重试一次。
_TERMINAL_AUTH_TIMEOUT_S = 10.0


#: 这几种消息代表"这条 WS 结束了"。必须显式列出来：`async for` 在 CLOSE 上
#: 直接 StopAsyncIteration，循环体看不到它们（见 _ws_close_note）。
_WS_END_TYPES = (
    WSMsgType.CLOSE,
    WSMsgType.CLOSING,
    WSMsgType.CLOSED,
    WSMsgType.ERROR,
)


def _ws_close_note(ws: Any, msg: Any) -> str:
    """把"这条 WS 为什么结束了"写成一句能进日志的话（2026-10-16 补）。

    **为什么必须有它**：原先这里是 ``async for msg in ws``，而 aiohttp 的
    ``ClientWebSocketResponse.__anext__`` 在 ``CLOSE``/``CLOSING``/``CLOSED`` 上
    直接 ``StopAsyncIteration`` —— **循环体一次都看不到这三个类型**。于是
    "对端发了关闭帧"和"连接无声无息地断了"在日志里长得**一模一样：什么都没有**。
    2026-10-15 那次悬案（中间件 19:41:12 已判定客户端 WS 断了，docker-rt 19:57:53
    才收场，中间 16 分钟零线索）就卡在这个盲区上。

    ``ws.close_code`` 本身就是判据（aiohttp ``client_ws.receive`` 的赋值路径）：

    * ``1006`` ABNORMAL_CLOSURE —— 连接被硬断（RST / 黑洞 / 中间设备静默丢弃）；
    * ``1000`` OK（``EofStream``）—— 对端只是把 TCP 关了，**没发**关闭帧；
    * 其它值（1000/1001/1011…）—— 对端**发了**关闭帧，code 就是它给的理由
      （1001 走了、1011 keepalive ping 超时）。

    ⚠️ **最该找的那一行**：本文件连平台用的是 aiohttp 客户端
    （``client.ws_connect(url, heartbeat=30)``，见 :func:`_hijack_pyromind_terminal`；
    ``pyromind_sdk/terminal.py`` / ``exec_stream.py`` 也是 30），它的客户端心跳是
    **ping 每 30s、等 PONG 只等 ``heartbeat/2 = 15s``**；等不到就
    ``_handle_ping_pong_exception`` → ``_close_code = ABNORMAL_CLOSURE(1006)``，
    并且往 reader 里喂一条 ``WSMessage(ERROR, ServerTimeoutError(...))``
    （aiohttp 3.14.3 ``client_ws.py:184-223``）。所以"平台那条腿半开（对端进程没了 /
    中间设备把包吞了，TCP 却还没 RST）"在这套日志里的**指纹**是：

        reason=ws-error ServerTimeoutError('No PONG received after 15.0 seconds') (code=1006)

    看到它就**不用再猜网络**了 —— 是心跳自己判的死刑，且**对端连关闭帧都没给**。

    注意这条消息只有"喂进去时正好有人在 ``receive()``"才拿得到
    （``_handle_ping_pong_exception`` 里的 ``if self._waiting``）。:func:`pump_out`
    正常情况下**一直挂着 ``receive()``**，所以能命中；万一没命中，就退化成
    ``transport-closed-without-close-frame (code=1006)`` —— **code=1006 依然足够**
    （1006 的含义就是"没有关闭帧的硬断"）。
    """
    code = getattr(ws, "close_code", None)
    reason = (getattr(ws, "close_reason", None) or "").strip()
    if not reason and msg.type is WSMsgType.CLOSE:
        # aiohttp exposes the peer's close reason on the message itself when the
        # attribute is not populated; without it a 4500 says nothing about why.
        reason = str(getattr(msg, "extra", "") or "").strip()
    bits = [f"code={code}"]
    hint = _WS_CLOSE_HINTS.get(code)
    if hint:  # 见 _WS_CLOSE_HINTS：1012 = 中间件在重启
        bits.append(hint)
    if reason:
        bits.append(f"reason={reason!r}")
    suffix = "; ".join(bits)
    if msg.type is WSMsgType.ERROR:
        return f"ws-error {msg.data!r} ({suffix})"
    if msg.type is WSMsgType.CLOSE:
        return f"peer-close-frame ({suffix})"
    return f"transport-closed-without-close-frame ({suffix})"

_IDLE_CLOSE_FALLBACK_S = 1700.0

def _terminal_close_notice(
    *,
    close_code: Any,
    close_reason: str,
    last_traffic: float,
    now: float,
) -> str:
    """准备一句"它为什么自己关了"（空串 = 没什么可说）。

    为什么要它（2026-10-16）：平台的**空闲看门狗**和 **pod 重启**都只发普通关闭帧，
    docker CLI 那边看到的是干净的 EOF —— **屏幕上一个字都不会打**，用户就永远只会
    觉得"莫名其妙自己断了"。这里把那两种情况翻成人话，写回 CLI 的输出流。

    ⚠️ 只该给 **tty** 会话写（调用方负责判断）：非 tty 的 stdout 是要被管道消费的，
    掺进去会污染数据。
    """
    reason = (close_reason or "").strip().lower()
    idle_text = "\r\ndocker-rt: session closed after 30m idle (no keystrokes)\r\n"
    if "idle" in reason:
        # 精确判据：中间件在关帧里写了 reason=idle-timeout。
        return idle_text
    if not reason and close_code == 1000 and (now - last_traffic) >= _IDLE_CLOSE_FALLBACK_S:
        # 兜底：**老镜像**不带 reason（"两条腿都安静了 28 分钟以上"就认这份）。
        # 只在 reason 为空时用，免得误伤"用户自己 exit"（那时最后有按键，时间不够）。
        return idle_text
    if close_code == 1012:
        # uvicorn 收到 SIGTERM 时对每条已握手 WS 发的 code = Service Restart。
        return "\r\ndocker-rt: session closed because k8s_middleware restarted\r\n"
    return ""

def _pyromind_terminal_channel(kube_env: Any) -> str:
    """交互 exec 的通道选择：``legacy`` / ``rift`` / ``unavailable``。

    * ``legacy``：老沙箱（未注入 rift-client），走 middleware 终端 WS；
    * ``rift``：平台注入的 rift-client 就绪，走网关 Exec PTY；
    * ``unavailable``：新沙箱但 rift 未就绪 —— exec 回退 middleware 终端，
      并打一行 WARNING（对调用方静默）。

    调用点都用 ``isinstance(kube_env, PyromindSDK)`` 守卫；非 PyromindSDK
    适配器走下面的 attach 路径，到不了这里。
    """
    if getattr(kube_env, "rift_enabled", True) is False:
        return "legacy"
    if getattr(kube_env, "rift_ready", False):
        return "rift"
    return "unavailable"


def _pyromind_terminal_exchange() -> tuple[str, str, str]:
    """Return ``(portal_base, cluster, api_key)`` for the terminal exchange.

    The key is kept out of the URL and is only sent to the portal; the token
    minted there goes in the WebSocket's first auth frame.
    """
    from pyromind_sdk.client.base import (
        ENV_API_KEY,
        ENV_BASE_URL,
        ENV_CLUSTER,
    )
    from pyromind_sdk.common.utils import api_base_url_for_cluster

    api_key = (os.getenv(ENV_API_KEY) or "").strip()
    cluster = (os.getenv(ENV_CLUSTER) or "").strip()
    if not cluster:
        raise RuntimeError(
            "PYROMIND_CLUSTER is not set; docker-rt must select a cluster "
            "from the portal's available clusters before opening a terminal."
        )
    base = api_base_url_for_cluster(cluster, os.getenv(ENV_BASE_URL))
    return base.rstrip("/"), cluster, api_key

async def _hijack_pyromind_terminal(
    request: web.Request,
    resp: web.StreamResponse,
    protocol: Any,
    session: Any,
    kube_env: PyromindSDK,
    tty: bool,
    *,
    cmd: list[str] | None = None,
    cwd: str = "",
    marker: str = "",
    ack_path: str = "",
) -> bool:
    """Bridge a Docker TCP upgrade to the platform terminal WebSocket (a PTY).

    Returns ``True`` once the session has been attempted. ``False`` means the
    terminal could not be reached *and nothing was written to the hijacked
    stream*, so the caller may still fall back to the exec-stream channel.
    """
    import aiohttp

    cols = int(getattr(session, "tty_cols", 0) or 0) or 80
    rows = int(getattr(session, "tty_rows", 0) or 0) or 24
    exchange_base, cluster, api_key = _pyromind_terminal_exchange()
    session.running = True
    logger.info(
        "pyromind terminal hijack start id=%s sandbox=%s %dx%d cmd=%s",
        getattr(session, "id", "")[:12],
        kube_env.sandbox_id,
        cols,
        rows,
        redact(cmd) if cmd else "(login shell)",
    )
    # 收尾摘要用的观测点（2026-10-16 补日志）：
    #   * ``stop``  —— 这条会话**为什么结束**（=`_ws_close_note` 的一句话）；
    #   * ``stats`` —— 两个方向各搬了多少字节 / 多少帧。
    # 放在 ``try`` **外面**，这样最外层 ``finally`` 也能读到它们并打一行摘要 ——
    # 用户要的是"谁先断"，而这件事只能靠"结束原因 + 收尾时客户端连接状态"一起看。
    started_at = time.monotonic()
    stop: list[str] = [""]
    #: 关帧的结构化信息（``_ws_close_note`` 是给别人看的字符串，这里留原始值给
    #: "该不该给用户打一行说明"的判断用）。
    stop_info: dict[str, Any] = {"close_code": None, "close_reason": ""}
    #: ``last_traffic`` 用来判断"是不是闲了很久才被平台关的"（见
    #: :func:`_terminal_close_notice`）。
    stats = {
        "pty_to_cli": 0,
        "cli_to_pty": 0,
        "frames_out": 0,
        "last_traffic": started_at,
    }
    try:
        async with aiohttp.ClientSession() as client:
            from pyromind_sdk.terminal import (
                TerminalAuthExpired,
                TerminalError,
                async_fetch_terminal_token,
                build_terminal_websocket_url,
            )

            async def _open_terminal():
                """换票 + 连接 + 鉴权握手上报，返回已 ``auth_ok`` 的 ws。

                等 ``auth_ok`` 再返回，这样 token 过期/被拒能在开始泵数据之前
                识别出来并重试一次，而不是让用户看到一次莫名的断开。
                """
                token, api_base_url = await async_fetch_terminal_token(
                    exchange_base,
                    kube_env.sandbox_id or "",
                    api_key,
                    cluster,
                )
                url = build_terminal_websocket_url(
                    api_base_url,
                    kube_env.sandbox_id or "",
                    cols=cols,
                    rows=rows,
                    command=list(cmd) if cmd else None,
                    cwd=cwd or None,
                )
                try:
                    ws_local = await client.ws_connect(
                        url,
                        heartbeat=30,
                        headers={TRACE_ID_HEADER: ensure_trace_id()},
                    )
                except aiohttp.WSServerHandshakeError as exc:
                    if exc.status == 401:
                        raise TerminalAuthExpired(
                            "terminal handshake rejected (HTTP 401)"
                        ) from exc
                    raise
                # Short-lived token in the first frame; nothing secret in the
                # handshake URL or headers.
                await ws_local.send_str(
                    json.dumps({"type": "auth", "token": token})
                )
                try:
                    first = await asyncio.wait_for(
                        ws_local.receive(),
                        timeout=_TERMINAL_AUTH_TIMEOUT_S,
                    )
                except asyncio.TimeoutError as exc:
                    await ws_local.close()
                    raise TerminalError(
                        "terminal auth handshake timed out"
                    ) from exc

                if first.type == aiohttp.WSMsgType.TEXT:
                    try:
                        obj = json.loads(first.data)
                    except (json.JSONDecodeError, TypeError):
                        obj = {}
                    if isinstance(obj, dict) and obj.get("type") == "auth_ok":
                        return ws_local
                    await ws_local.close()
                    raise TerminalError(
                        f"terminal auth handshake returned {first.data!r}"
                    )
                if first.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.ERROR,
                ):
                    close_code = ws_local.close_code or (
                        first.data if first.type == aiohttp.WSMsgType.CLOSE else None
                    )
                    await ws_local.close()
                    if close_code == 4001:
                        raise TerminalAuthExpired(
                            "terminal auth token rejected (close code 4001)"
                        )
                    raise TerminalError(
                        f"terminal closed during auth (code={close_code})"
                    )
                await ws_local.close()
                raise TerminalError(
                    "terminal auth handshake returned an unexpected frame"
                )

            try:
                try:
                    ws = await _open_terminal()
                except TerminalAuthExpired:
                    # 60s WS token 在慢链路上可能已过期；只重换一次。
                    logger.warning(
                        "terminal auth token rejected, retrying once id=%s",
                        getattr(session, "id", "")[:12],
                    )
                    ws = await _open_terminal()
                logger.info(
                    "terminal connected id=%s", getattr(session, "id", "")[:12]
                )
            except (
                aiohttp.ClientError,
                OSError,
                TokenError,
                TerminalError,
            ) as exc:
                session.running = False
                if cmd is not None:
                    # Interactive exec: the caller can still use the command
                    # channel, so leave the stream untouched.
                    logger.warning(
                        "terminal connection failed for id=%s (%s: %s)",
                        getattr(session, "id", "")[:12],
                        type(exc).__name__,
                        exc,
                    )
                    return False
                # Attach: there is no alternative transport. Say so on the
                # stream instead of leaving an empty terminal behind.
                await _write_exec_error(
                    resp,
                    f"docker-rt: cannot open an interactive session for "
                    f"{kube_env.sandbox_id}: {redact_text(str(exc))}",
                    tty=tty,
                )
                return True

            session_over = asyncio.Event()

            async def push_resize(width: int, height: int) -> None:
                await ws.send_str(
                    json.dumps(
                        {"type": "resize", "cols": width, "rows": height}
                    )
                )

            # ``docker exec -t`` sends its geometry *before* start, but a user
            # dragging the window afterwards lands here through
            # ``POST /exec/{id}/resize``.
            session.resize_hook = push_resize

            async def pump_out() -> None:
                # 结束标记的滚动缓冲（PTY 是合并流，没有 stderr 通道可分辨）：
                # 标记可能被拆在两次读取里，所以尾巴要留一截不急着发。
                #
                # ⚠️ 这一截必须由 :func:`_marker_holdback` 算（只留"真的可能是标记
                # 前缀"的字节）。原来无条件留 ``len(marker)+1`` = 47 字节，于是
                # 交互式 shell 的提示符 ``# ``（2 字节）**一个字节都发不出去** ——
                # 用户 ``docker exec -it c sh`` 看到的是**全黑屏**，像卡在建连；
                # 之后每个字符的回显都落后 47 字节，用户猛敲 Enter/Ctrl-C 只会
                # 看到一串迟到的 ``#`` 涌出来（2026-10-15 用户实测症状）。
                marker_bytes = marker.encode() if marker else b""
                filter_buf = bytearray()
                ack_fired = False

                def _strip_marker(raw: bytes) -> bytes:
                    """把结束标记摘掉；看到标记立刻落回执（生产者随后才退出）。"""
                    nonlocal ack_fired
                    if not marker_bytes:
                        return raw
                    filter_buf.extend(raw)
                    idx = bytes(filter_buf).find(marker_bytes)
                    if idx >= 0:
                        if not ack_fired:
                            ack_fired = True
                            if ack_path:
                                asyncio.create_task(kube_env.write_ack(ack_path))
                        payload = bytes(filter_buf[:idx])
                        del filter_buf[: idx + len(marker_bytes)]
                        payload += bytes(filter_buf).lstrip(b"\r\n")
                        filter_buf.clear()
                        return payload
                    hold = _marker_holdback(filter_buf, marker_bytes)
                    if len(filter_buf) <= hold:
                        return b""
                    payload = bytes(filter_buf[: len(filter_buf) - hold])
                    del filter_buf[: len(filter_buf) - hold]
                    return payload

                # ⚠️ 显式 ``receive()``，**不要** ``async for``：aiohttp 的
                # ``__anext__`` 在 CLOSE/CLOSING/CLOSED 上直接 StopAsyncIteration，
                # 循环体看不到它们 ⇒ 关帧会被静默吞掉（见 :func:`_ws_close_note`）。
                # 这里每个出口都往 ``stop`` 里写一句"为什么结束"，收尾日志才有的看。
                while True:
                    try:
                        msg = await ws.receive()
                    except Exception as exc:  # noqa: BLE001 — 记录类型就够了
                        stop[0] = f"receive-raised {type(exc).__name__}: {exc}"
                        session_over.set()
                        break
                    if session_over.is_set():
                        # 别的任务先结束了（stdin 侧出错 / 客户端断开被发现）。
                        stop[0] = stop[0] or "stopped-by-peer-task"
                        break
                    if msg.type in _WS_END_TYPES:
                        stop_info["close_code"] = getattr(ws, "close_code", None)
                        stop_info["close_reason"] = (
                            getattr(ws, "close_reason", None) or ""
                        )
                        stop[0] = _ws_close_note(ws, msg)
                        session_over.set()
                        break
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        try:
                            # 有没有 -t 决定客户端怎么解析：帧头的有无必须跟着它走
                            # （见 _pty_output_for_client）。
                            payload = _strip_marker(msg.data)
                            if not payload:
                                continue
                            stats["pty_to_cli"] += len(payload)
                            stats["last_traffic"] = time.monotonic()
                            stats["frames_out"] += 1
                            await resp.write(
                                _pty_output_for_client(payload, tty=tty)
                            )
                            await resp.drain()
                        except (
                            ConnectionResetError,
                            RuntimeError,
                            ConnectionError,
                        ) as exc:
                            # 写不进去 = **docker CLI 那边先没了**（终端被关、
                            # 进程被杀、本机网络断）。原来这里是静默 break，
                            # 于是"CLI 先断"和"平台先断"在日志里分不出来。
                            stop[0] = (
                                f"docker-client-write-failed "
                                f"{type(exc).__name__}: {exc}"
                            )
                            session_over.set()
                            break
                    elif msg.type == aiohttp.WSMsgType.TEXT:
                        try:
                            obj = json.loads(msg.data)
                            # Control frames (keep-alive pong / handshake auth_ok)
                            # must never be rendered into the user's terminal.
                            if isinstance(obj, dict) and obj.get("type") in (
                                "pong",
                                "auth_ok",
                            ):
                                continue
                        except (json.JSONDecodeError, TypeError):
                            pass
                        try:
                            payload = msg.data.encode("utf-8", errors="replace")
                            stats["pty_to_cli"] += len(payload)
                            stats["last_traffic"] = time.monotonic()
                            stats["frames_out"] += 1
                            await resp.write(
                                payload
                                if tty
                                else _pty_output_for_client(payload, tty=False)
                            )
                            await resp.drain()
                        except (
                            ConnectionResetError,
                            RuntimeError,
                            ConnectionError,
                        ) as exc:
                            stop[0] = (
                                f"docker-client-write-failed "
                                f"{type(exc).__name__}: {exc}"
                            )
                            session_over.set()
                            break

                # 流结束了：把为"标记可能被拆帧"而暂存的尾巴**刷出去**。
                # 不刷的话最后 ≤len(marker)+1 字节会被永远压在缓冲里丢掉 —— 短输出
                # （比如 `echo hi`）会整体消失（2026-10-14 本地复现暴露的就是这个）。
                if marker_bytes and filter_buf:
                    pending = bytes(filter_buf)
                    filter_buf.clear()
                    if pending:
                        if not ack_fired:
                            logger.warning(
                                "pyromind terminal stream ended without the end marker; "
                                "output may be truncated id=%s (flushing %d buffered bytes)",
                                getattr(session, "id", "")[:12],
                                len(pending),
                            )
                        try:
                            await resp.write(
                                _pty_output_for_client(pending, tty=tty)
                            )
                            await resp.drain()
                        except (
                            ConnectionResetError,
                            RuntimeError,
                            ConnectionError,
                        ):
                            session_over.set()

            async def pump_in() -> None:
                """客户端 stdin → PTY。

                ⚠️ stdin **只**能从 ``protocol._message_tail`` 取（见
                :func:`_take_client_stdin`）。旧实现在没有 tail 时读
                ``request.content.readany()`` 并把它的 ``b""`` 当"客户端 stdin 关了"
                —— 而 upgrade 之后 payload 早已 EOF，``readany()`` 每次都立刻返回
                ``b""``（2026-10-15 本地实测）：于是**每条 ``docker exec -it`` 一进
                shell 就给 PTY 发 Ctrl-D**，提示符刚打出来进程就没了 —— 用户报的
                "进去就退/根本敲不了字"就是这个（keystrokes 全部堆在
                ``_message_tail``，一个字节都没被搬走）。

                **stdin 半关闭（EOF）≠ 会话结束** —— Docker 的 ``-i`` 语义是
                「stdin 关了，命令继续跑到自然结束」。真的半关闭由
                :func:`_keep_transport_after_client_eof` 记成事件；PTY 传不了真 EOF，
                用 **Ctrl-D（0x04）** 近似（交互 shell 的行规程里它就是 EOF；对一次性
                命令是多余的无害字节），之后**继续泵输出**，直到 terminal WS 关闭。
                客户端真正断开由 ``pump_out`` 的 write 失败兜底。
                """
                eof_sent = False
                try:
                    while not session_over.is_set():
                        data = _take_client_stdin(protocol)
                        if data:
                            stats["cli_to_pty"] += len(data)
                            stats["last_traffic"] = time.monotonic()
                            await ws.send_bytes(data)
                            continue
                        if not eof_sent and _client_stdin_eof(protocol):
                            eof_sent = True
                            try:
                                await ws.send_bytes(b"\x04")
                                logger.debug(
                                    "pyromind terminal stdin EOF -> EOT, draining "
                                    "output until the command ends"
                                )
                            except Exception:
                                pass
                            continue
                        await asyncio.sleep(0.02)
                except Exception as exc:
                    logger.debug("pyromind terminal stdin end: %s", exc)
                    session_over.set()

            async def send_pings() -> None:
                """每 60 秒发一个应用层 ``{"type":"ping"}``（不是 WS 协议层 PING）。

                ⚠️ 失败**必须记一笔**（2026-10-16 补日志）：原来是
                ``except Exception: pass``，把"这条 WS 已经写不进去了"整个吞掉，
                而且它**从不** ``session_over.set()`` —— keepalive 因此完全失去
                "探活"作用，连接死了只能等内核 TCP 重传超时（Linux 默认
                ``tcp_retries2=15`` ≈ 924s ≈ 15.4 分钟）才发现。2026-10-15 那次
                "中间件 19:41:12 判定客户端 WS 已断、docker-rt 19:57:53 才收场"
                正好就是这个量级。只记**第一次**，避免每分钟刷屏。
                """
                logged = False
                while not session_over.is_set():
                    try:
                        await asyncio.sleep(60)
                        if session_over.is_set():
                            break
                        await ws.send_str(json.dumps({"type": "ping"}))
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        if not logged:
                            logged = True
                            logger.warning(
                                "pyromind terminal keepalive ping failed id=%s "
                                "(%s: %s); the platform WS is already gone",
                                getattr(session, "id", "")[:12],
                                type(exc).__name__,
                                exc,
                            )

            out_task = asyncio.create_task(pump_out())
            in_task = asyncio.create_task(pump_in())
            ping_task = asyncio.create_task(send_pings())
            try:
                # **只等 pump_out**：会话的终点是"命令输出结束"（terminal WS 关闭）。
                # 之前是 FIRST_COMPLETED —— stdin 一 EOF（``</dev/null``、或 harness
                # 提前关 stdin）pump_in 就返回，等待立刻结束，pump_out 连同还没来得及
                # 传的输出一起被取消 ⇒ ``docker exec -i`` 输出为空。
                # 客户端真断开时 pump_out 的 write 会失败并 set session_over ✓。
                await asyncio.wait((out_task,))
                # asyncio.wait 不消费任务异常：pump_out 挂掉时这里以前完全静默，
                # 摘要只剩 reason=unknown、pty->cli=0B，看起来像"平台没回数据"。
                out_error = out_task.exception()
                if out_error is not None:
                    stop[0] = stop[0] or (
                        f"pump-out-failed {type(out_error).__name__}: {out_error}"
                    )
                    logger.error(
                        "pyromind terminal pump_out failed id=%s",
                        getattr(session, "id", "")[:12],
                        exc_info=out_error,
                    )
            finally:
                session_over.set()
                for task in (out_task, in_task, ping_task):
                    task.cancel()
                await asyncio.gather(
                    out_task,
                    in_task,
                    ping_task,
                    return_exceptions=True,
                )
                try:
                    await ws.close()
                except Exception:
                    pass
    except Exception:
        # The 101 is already on the wire, so there is no status code left to
        # report with — and re-raising would tear the server down. Report and
        # close; never ask the caller to fall back here, the command may
        # already have run.
        logger.exception("pyromind terminal hijack failed")
    finally:
        session.running = False
        session.resize_hook = None
        if session.exit_code is None:
            # The terminal API has no exit status to relay (the PTY is closed
            # when the shell ends), so report success rather than a bogus
            # failure code — ``docker exec -it`` then exits 0, like a shell
            # that the user quit with ``exit``/Ctrl-D.
            session.exit_code = 0
        # 会话结束原因；前台 run 是否停沙箱由 attach 入口时的容器状态判定
        # （见 ``_is_foreground_run``），这里只做记录。
        session.stop_reason = stop[0] or "unknown"
        # 给 **tty** 会话留一句人话（见 :func:`_terminal_close_notice`）。平台侧
        # 主动关门（空闲看门狗 / pod 重启）时客户端看到的是**干净的 EOF**，屏幕上
        # 一个字都没有 —— 用户只会觉得"莫名其妙自己断了"。必须在
        # ``_force_close_hijack`` **之前**写，之后就写不出去了。
        # 非 tty 会话不写：那边 stdout 是要被管道消费的，掺字会污染数据。
        if getattr(session, "tty", False):
            notice = _terminal_close_notice(
                close_code=stop_info.get("close_code"),
                close_reason=str(stop_info.get("close_reason") or ""),
                last_traffic=stats["last_traffic"],
                now=time.monotonic(),
            )
            if notice:
                try:
                    await resp.write(notice.encode("utf-8"))
                    await resp.drain()
                    logger.info(
                        "pyromind terminal hijack notice id=%s text=%r",
                        getattr(session, "id", "")[:12],
                        notice.strip(),
                    )
                except Exception as exc:  # noqa: BLE001 — 客户端可能已经走了
                    logger.debug("terminal close notice not delivered: %s", exc)
        # ⚠️ ``client-conn`` **必须在这里取样**，不能放到下面 ``_force_close_hijack``
        # 之后：`_force_close_hijack` 会 ``protocol.force_close()`` + ``transport.close()``，
        # 采样点一挪，这个字段就恒为 "closing"/"gone"，**永远失去判别能力** ——
        # 2026-10-16 首版就踩了（线上两条摘要都印 gone，等于没记）。
        client_link = _client_link_state(protocol)
        _force_close_hijack(request, resp)
        # ⭐ 一行说清"这次会话怎么结束的"（2026-10-16 补）。
        # ``reason`` 与 ``client-conn`` 必须**一起**看，才分得出"谁先断"：
        #   reason=transport-closed-without-close-frame + client-conn=open
        #       ⇒ 平台那条 WS 先没的（网络/中间设备），CLI 侧毫发无损；
        #   reason=docker-client-write-failed + client-conn=gone
        #       ⇒ docker CLI 先没的（终端关了/进程被杀/本机网络断）。
        #   reason=peer-close-frame (code=1012) ⇒ **中间件在重启**（见 _ws_close_note）。
        # 那条 16 分钟悬案就是缺了这一行：只有事后的 ``No such exec``，无因可查。
        logger.info(
            "pyromind terminal hijack summary id=%s reason=%s "
            "elapsed=%.1fs pty->cli=%dB cli->pty=%dB frames=%d client-conn=%s",
            getattr(session, "id", "")[:12],
            stop[0] or "unknown",
            time.monotonic() - started_at,
            stats["pty_to_cli"],
            stats["cli_to_pty"],
            stats["frames_out"],
            client_link,
        )
    logger.info("pyromind terminal hijack end id=%s", getattr(session, "id", "")[:12])
    return True


async def _hijack_rift_terminal(
    request: web.Request,
    resp: web.StreamResponse,
    protocol: Any,
    session: Any,
    kube_env: PyromindSDK,
    tty: bool,
    *,
    cmd: list[str] | None = None,
    cwd: str = "",
) -> web.StreamResponse:
    """Bridge a Docker TCP upgrade to rift's bidi Exec stream (gateway -> PTY).

    Rift is the primary channel: this path deliberately has no fallback to the
    platform terminal. ``cmd is None`` (attach) opens an interactive login
    shell, matching what the platform terminal did.
    """
    cols = int(getattr(session, "tty_cols", 0) or 0) or 80
    rows = int(getattr(session, "tty_rows", 0) or 0) or 24
    argv = list(cmd) if cmd else ["/bin/sh", "-i"]
    session.running = True
    logger.info(
        "rift terminal hijack start id=%s sandbox=%s %dx%d cmd=%s",
        getattr(session, "id", "")[:12],
        kube_env.sandbox_id,
        cols,
        rows,
        argv,
    )
    if kube_env._rift_client is None:
        session.running = False
        await _write_exec_error(
            resp,
            "[RIFT_UNAVAILABLE] rift client is not initialized",
            tty=tty,
        )
        # 连接已 upgrade：只写错误字节不关闭，aiohttp 会把残留字节当 HTTP 解析。
        _force_close_hijack(request, resp)
        return resp
    try:
        exec_session = await kube_env._rift_client.open_exec(
            argv,
            cwd=cwd or kube_env.working_dir,
            tty=tty,
            rows=rows,
            cols=cols,
        )
    except RiftError as exc:
        session.running = False
        await _write_exec_error(resp, f"[RIFT_UNAVAILABLE] {exc}", tty=tty)
        _force_close_hijack(request, resp)
        return resp

    session_over = asyncio.Event()
    exit_code = [0]
    #: 有没有收到 rift 的 exit 帧。旧 rift-client 在命令启动失败时只把错误作为
    #: gRPC 流错误返回，客户端这边看起来就是"流正常结束、退出码 0"。
    got_exit = [False]
    #: 真实流量（stdin / PTY 输出 / resize）的时间戳；心跳帧不算 —— 空闲判据和平台
    #: 终端一致，否则 20s 一次的心跳会让 30 分钟永远不到期。
    last_activity = [time.monotonic()]
    #: 30 分钟空闲是我们自己收的，pump_out 不能再把 cancel 翻译成 RIFT_UNAVAILABLE。
    idle_expired = asyncio.Event()

    async def push_resize(width: int, height: int) -> None:
        try:
            await exec_session.resize(height, width)
            last_activity[0] = time.monotonic()
        except Exception:  # noqa: BLE001 — resize is best-effort
            logger.debug("rift resize failed", exc_info=True)

    session.resize_hook = push_resize

    async def pump_out() -> None:
        try:
            async for frame in exec_session.frames():
                body = frame.WhichOneof("body")
                if body == "stdout":
                    last_activity[0] = time.monotonic()
                    await resp.write(
                        _pty_output_for_client(frame.stdout, tty=tty)
                    )
                    await resp.drain()
                elif body == "stderr":
                    last_activity[0] = time.monotonic()
                    await resp.write(frame_stderr(frame.stderr))
                    await resp.drain()
                elif body == "exit":
                    got_exit[0] = True
                    exit_code[0] = int(frame.exit.code)
                    return
                # "ping": 网关/rift-client 的心跳，不是给用户的数据。
        except (ConnectionResetError, ConnectionError):
            logger.debug(
                "rift terminal client disconnected id=%s",
                getattr(session, "id", "")[:12],
            )
        except RiftError as exc:
            if not idle_expired.is_set():
                await _write_exec_error(
                    resp, f"[RIFT_UNAVAILABLE] {exc}", tty=tty
                )
        finally:
            session_over.set()

    async def pump_in() -> None:
        last_ping = time.monotonic()
        while not session_over.is_set():
            data = _take_client_stdin(protocol)
            if data:
                last_activity[0] = time.monotonic()
                last_ping = last_activity[0]
                await exec_session.write_stdin(data)
                continue
            if _client_stdin_eof(protocol):
                try:
                    await exec_session.close_stdin()
                except Exception:  # noqa: BLE001
                    pass
                return
            now = time.monotonic()
            if now - last_ping >= _RIFT_KEEPALIVE_S:
                last_ping = now
                try:
                    await exec_session.ping()
                except Exception:  # noqa: BLE001 — 断流由 pump_out 报
                    return
            await asyncio.sleep(0.02)

    async def idle_watchdog() -> None:
        while not session_over.is_set():
            # 用 session_over 当"可唤醒的 sleep"：会话一结束就立刻退，否则
            # `gather` 要等满一个轮询周期（30s）才返回 —— 用户按 Ctrl-D 之后
            # 终端会卡住半分钟（2026-11-24 实测）。
            try:
                await asyncio.wait_for(
                    session_over.wait(), timeout=_RIFT_IDLE_POLL_S
                )
                return
            except asyncio.TimeoutError:
                pass
            if time.monotonic() - last_activity[0] < _RIFT_IDLE_TIMEOUT_S:
                continue
            idle_expired.set()
            logger.info(
                "rift terminal idle timeout id=%s sandbox=%s idle=%.0fs",
                getattr(session, "id", "")[:12],
                kube_env.sandbox_id,
                time.monotonic() - last_activity[0],
            )
            await exec_session.cancel()
            return

    try:
        await asyncio.gather(pump_out(), pump_in(), idle_watchdog())
    except Exception:  # noqa: BLE001
        if not idle_expired.is_set():
            raise
    finally:
        session.running = False
        session.exit_code = exit_code[0]
        if not got_exit[0] and not idle_expired.is_set():
            logger.warning(
                "rift terminal stream ended without an exit frame id=%s sandbox=%s "
                "cmd=%s (the command may never have started)",
                getattr(session, "id", "")[:12],
                kube_env.sandbox_id,
                argv,
            )
        if idle_expired.is_set() and tty:
            # 非 tty 的 stdout 会被管道消费，掺一句人话等于污染数据。
            try:
                await resp.write(_rift_idle_notice_text().encode("utf-8"))
                await resp.drain()
            except (ConnectionResetError, ConnectionError, RuntimeError):
                pass
        await exec_session.cancel()
        _force_close_hijack(request, resp)
    return resp




async def resize_exec(request: web.Request) -> web.Response:
    """POST /exec/{id}/resize — TTY geometry for an interactive exec.

    The Docker CLI sends this immediately after ``exec create`` and *before*
    ``exec start``, so the size has to be remembered on the exec record: that
    is what opens the platform PTY with usable geometry. A later call (the user
    dragging the terminal window) is forwarded to the live session when there
    is one.
    """
    store: ContainerStore = request.app["store"]
    eid = request.match_info["id"]
    exec_rec = store.get_exec(eid)
    if exec_rec is None:
        return _err(404, f"No such exec: {eid}")

    q = request.rel_url.query

    def _dim(name: str) -> int:
        try:
            return max(int(q.get(name) or 0), 0)
        except (TypeError, ValueError):
            return 0

    rows, cols = _dim("h"), _dim("w")
    if cols:
        exec_rec.tty_cols = cols
    if rows:
        exec_rec.tty_rows = rows

    hook = getattr(exec_rec, "resize_hook", None)
    if hook is not None and cols and rows:
        try:
            await hook(cols, rows)
        except Exception as exc:  # noqa: BLE001 — resize is best-effort
            logger.debug("exec resize forward failed id=%s: %s", eid[:12], exc)
    return _empty(200)


async def resize_container(request: web.Request) -> web.Response:
    """POST /containers/{id}/resize — accept as no-op for attach -t."""
    store: ContainerStore = request.app["store"]
    cid = request.match_info["id"]
    if store.get(cid) is None:
        return _err(404, f"No such container: {cid}")
    return _empty(200)


# ---- build / volumes / networks (Compose) ----


async def build_image(request: web.Request) -> web.StreamResponse:
    """POST /build — stream Docker-style progress; build in a k8s sandbox."""
    from .backend.build_sandbox import build_in_sandbox
    from .backend.buildkit import (
        BUILD_TAG_REQUIRED_MESSAGE,
        parse_buildargs_query,
        parse_labels_query,
    )

    store: ContainerStore = request.app["store"]
    namespace = request.app.get("namespace") or DEFAULT_NAMESPACE
    q = request.rel_url.query
    tags = [t.strip() for t in q.getall("t", []) if (t or "").strip()]
    if not tags:
        # 在读取 context 之前失败：没有任何 tag 的构建必然被拒绝，没必要先收完
        # 一个可能几百 MB 的 tar。CLI 路径已由 wrapper 预检拦住，这里兜底所有客户端。
        return _err(400, BUILD_TAG_REQUIRED_MESSAGE)
    dockerfile = q.get("dockerfile") or "Dockerfile"
    buildargs = parse_buildargs_query(q.get("buildargs"))
    labels = parse_labels_query(q.get("labels"))
    target = q.get("target") or None
    quiet = q.get("q", "0") in {"1", "true", "True"}
    platform = q.get("platform") or "linux/amd64"

    tar_bytes = await request.read()
    if not tar_bytes:
        return _err(400, "build context is empty")

    resp = web.StreamResponse(
        status=200,
        headers={
            "Api-Version": API_VERSION,
            "Content-Type": "application/json",
        },
    )
    await resp.prepare(request)

    failed = False
    aliases: dict[str, str] = {}
    try:
        async for event in build_in_sandbox(
            tar_bytes=tar_bytes,
            tags=tags,
            dockerfile=dockerfile,
            buildargs=buildargs,
            labels=labels,
            target=target,
            namespace=namespace,
            platform=platform,
        ):
            if "docker_rt" in event:
                aliases = dict((event.get("docker_rt") or {}).get("aliases") or {})
                continue
            if event.get("error"):
                failed = True
            if quiet and "stream" in event and not event.get("error"):
                continue
            # 写回 CLI 也必须封顶（2026-10-23）。对端假死时 —— 网络掉了、或者
            # 代理把 socket 留着却不转发 —— ``drain()`` 会永远等下去，整个构建
            # 循环停在这里：沙箱不释放、结果也送不出去。60s 没有进展就认定客户端
            # 已经不在了，退出循环让 ``finally`` 收掉沙箱。
            try:
                await asyncio.wait_for(
                    resp.write((json.dumps(event) + "\n").encode()),
                    BUILD_WRITE_TIMEOUT_S,
                )
                await asyncio.wait_for(resp.drain(), BUILD_WRITE_TIMEOUT_S)
            except asyncio.TimeoutError:
                logger.warning(
                    "build client stopped reading for %ss; dropping the stream so "
                    "the build can be torn down",
                    BUILD_WRITE_TIMEOUT_S,
                )
                failed = True
                break
    except Exception as exc:
        failed = True
        message = format_exception_message(exc)
        await resp.write(
            (json.dumps({"error": message, "errorDetail": {"message": message}}) + "\n").encode()
        )
        await resp.drain()

    if not failed and aliases:
        for short, pullable in aliases.items():
            store.register_image_alias(short, pullable)
        await _events(request).emit(
            type="image",
            action="build",
            actor_id=next(iter(aliases.values()), ""),
            attributes={"name": next(iter(aliases.values()), "")},
        )
    return resp


async def list_volumes(request: web.Request) -> web.Response:
    volumes: VolumeStore = request.app["volumes"]
    filters = request.rel_url.query.get("filters")
    recs = volumes.list()
    if filters:
        try:
            data = json.loads(filters)
            names = set(data.get("name") or [])
            if names:
                recs = [r for r in recs if r.name in names]
        except json.JSONDecodeError:
            pass
    return _json(to_volume_list(recs))


async def create_volume(request: web.Request) -> web.Response:
    volumes: VolumeStore = request.app["volumes"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    try:
        rec = volumes.create(
            name=body.get("Name"),
            driver=body.get("Driver") or "local",
            labels=body.get("Labels") or {},
            options=body.get("DriverOpts") or {},
        )
    except KeyError as exc:
        return _err(409, format_exception_message(exc))
    await _events(request).emit(
        type="volume",
        action="create",
        actor_id=rec.name,
        attributes={"name": rec.name, "driver": rec.driver},
    )
    return _json(to_volume_inspect(rec), status=201)


async def inspect_volume(request: web.Request) -> web.Response:
    volumes: VolumeStore = request.app["volumes"]
    name = request.match_info["name"]
    rec = volumes.get(name)
    if rec is None:
        return _err(404, f"No such volume: {name}")
    return _json(to_volume_inspect(rec))


async def delete_volume(request: web.Request) -> web.Response:
    volumes: VolumeStore = request.app["volumes"]
    name = request.match_info["name"]
    force = request.rel_url.query.get("force", "0") in {"1", "true", "True"}
    try:
        rec = volumes.remove(name, force=force)
    except KeyError:
        return _err(404, f"No such volume: {name}")
    await _events(request).emit(
        type="volume",
        action="destroy",
        actor_id=rec.name,
        attributes={"name": rec.name, "driver": rec.driver},
    )
    return _empty(204)


async def list_networks(request: web.Request) -> web.Response:
    networks: NetworkStore = request.app["networks"]
    return _json([to_network_list_item(n) for n in networks.list()])


async def create_network(request: web.Request) -> web.Response:
    networks: NetworkStore = request.app["networks"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    name = body.get("Name") or ""
    try:
        rec = networks.create(
            name=name,
            driver=body.get("Driver") or "bridge",
            labels=body.get("Labels") or {},
            options=body.get("Options") or {},
            check_duplicate=bool(body.get("CheckDuplicate", True)),
        )
    except KeyError as exc:
        return _err(409, format_exception_message(exc))
    except ValueError as exc:
        return _err(400, format_exception_message(exc))
    await _events(request).emit(
        type="network",
        action="create",
        actor_id=rec.id,
        attributes={"name": rec.name},
    )
    return _json({"Id": rec.id, "Warning": ""}, status=201)


async def inspect_network(request: web.Request) -> web.Response:
    networks: NetworkStore = request.app["networks"]
    nid = request.match_info["id"]
    rec = networks.get(nid)
    if rec is None:
        return _err(404, f"network {nid} not found")
    return _json(to_network_inspect(rec))


async def delete_network(request: web.Request) -> web.Response:
    networks: NetworkStore = request.app["networks"]
    nid = request.match_info["id"]
    try:
        rec = networks.remove(nid)
    except KeyError:
        return _err(404, f"network {nid} not found")
    except ValueError as exc:
        return _err(403, format_exception_message(exc))
    await _events(request).emit(
        type="network",
        action="destroy",
        actor_id=rec.id,
        attributes={"name": rec.name},
    )
    return _empty(204)


async def connect_network(request: web.Request) -> web.Response:
    networks: NetworkStore = request.app["networks"]
    nid = request.match_info["id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    container = body.get("Container") or ""
    if not container:
        return _err(400, "Container is required")
    ep = body.get("EndpointConfig") or {}
    aliases = list(ep.get("Aliases") or [])
    try:
        networks.connect(nid, container_id=container, aliases=aliases)
    except KeyError:
        return _err(404, f"network {nid} not found")
    return _empty(200)



async def disconnect_network(request: web.Request) -> web.Response:
    networks: NetworkStore = request.app["networks"]
    nid = request.match_info["id"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    container = body.get("Container") or ""
    if not container:
        return _err(400, "Container is required")
    try:
        networks.disconnect(nid, container_id=container)
    except KeyError:
        return _err(404, f"network {nid} not found")
    return _empty(200)


def _add_routes(app: web.Application) -> None:
    _add_route(app, "GET", "/_ping", ping)
    _add_route(app, "HEAD", "/_ping", ping_head)
    _add_route(app, "GET", "/version", version)
    _add_route(app, "POST", "/auth", check_auth)
    _add_route(app, "GET", "/info", info)
    _add_route(app, "GET", "/containers/json", list_containers)
    _add_route(app, "POST", "/containers/create", create_container)
    _add_route(app, "POST", "/containers/{id}/start", start_container)
    _add_route(app, "POST", "/containers/{id}/attach", attach_container)
    _add_route(app, "POST", "/containers/{id}/stop", stop_container)
    _add_route(app, "POST", "/containers/{id}/kill", kill_container)
    _add_route(app, "POST", "/containers/{id}/restart", restart_container)
    _add_route(app, "POST", "/containers/{id}/checkpoints", create_container_checkpoint)
    _add_route(app, "GET", "/containers/{id}/checkpoints", list_container_checkpoints)
    _add_route(
        app,
        "DELETE",
        "/containers/{id}/checkpoints/{checkpoint}",
        delete_container_checkpoint,
    )
    _add_route(app, "POST", "/containers/{id}/rename", rename_container)
    _add_route(app, "POST", "/containers/{id}/wait", wait_container)
    _add_route(app, "POST", "/containers/{id}/resize", resize_container)
    _add_route(app, "DELETE", "/containers/{id}", delete_container)
    _add_route(app, "GET", "/containers/{id}/json", inspect_container)
    _add_route(app, "GET", "/containers/{id}/logs", container_logs)
    _add_route(app, "GET", "/containers/{id}/archive", get_container_archive)
    _add_route(app, "HEAD", "/containers/{id}/archive", head_container_archive)
    _add_route(app, "PUT", "/containers/{id}/archive", put_container_archive)
    _add_route(app, "GET", "/images/json", list_images)
    # `{name:.+}` so refs with `/` (e.g. docker.io/swebench/...) match.
    _add_route(app, "GET", "/images/{name:.+}/json", inspect_image)
    _add_route(app, "DELETE", "/images/{name:.+}", delete_image)
    _add_route(app, "POST", "/images/create", create_image)
    _add_route(app, "POST", "/images/{name:.+}/push", push_image)
    _add_route(app, "POST", "/images/{name:.+}/tag", tag_image)
    _add_route(app, "POST", "/build", build_image)
    _add_route(app, "GET", "/volumes", list_volumes)
    _add_route(app, "POST", "/volumes/create", create_volume)
    _add_route(app, "GET", "/volumes/{name}", inspect_volume)
    _add_route(app, "DELETE", "/volumes/{name}", delete_volume)
    _add_route(app, "GET", "/networks", list_networks)
    _add_route(app, "POST", "/networks/create", create_network)
    _add_route(app, "GET", "/networks/{id}", inspect_network)
    _add_route(app, "DELETE", "/networks/{id}", delete_network)
    _add_route(app, "POST", "/networks/{id}/connect", connect_network)
    _add_route(app, "POST", "/networks/{id}/disconnect", disconnect_network)
    _add_route(app, "GET", "/events", stream_events)
    _add_route(app, "POST", "/containers/{id}/exec", create_exec)
    _add_route(app, "GET", "/exec/{id}/json", inspect_exec)
    _add_route(app, "POST", "/exec/{id}/start", start_exec)
    _add_route(app, "POST", "/exec/{id}/resize", resize_exec)


async def on_startup(app: web.Application) -> None:
    loop = asyncio.get_running_loop()

    def _loop_exception_handler(
        _loop: asyncio.AbstractEventLoop, context: dict[str, Any]
    ) -> None:
        exc = context.get("exception")
        msg = context.get("message", "uncaught asyncio error")
        if exc is not None:
            logger.error("asyncio: %s", msg, exc_info=exc)
        else:
            logger.error("asyncio: %s context=%s", msg, context)

    loop.set_exception_handler(_loop_exception_handler)
    app["watch_tasks"] = set()

    if os.getenv("DOCKER_RT_CONTEXT_KEEP", "true").lower() not in {
        "0",
        "false",
        "no",
    }:
        task = asyncio.create_task(
            _keep_docker_rt_context(app),
            name="docker-rt-context-keeper",
        )
        app["watch_tasks"].add(task)

        def _keeper_done(done: asyncio.Task[Any]) -> None:
            app["watch_tasks"].discard(done)
            try:
                done.exception()
            except asyncio.CancelledError:
                pass

        task.add_done_callback(_keeper_done)

    # The data plane needs an explicit cluster: rift maps it to the gateway
    # domain, while the API list falls back to the portal — so a daemon started
    # without PYROMIND_CLUSTER still lists sandboxes, and every one of them sits
    # at "Created" with exec/cp refused. Say it once, loudly, at startup.
    if _rift_gateway_missing():
        logger.warning(
            "rift gateway is not configured (PYROMIND_CLUSTER unset and no "
            "DOCKER_RT_RIFT_GATEWAY): sandboxes will stay Created and exec/cp "
            "will be refused. Export PYROMIND_CLUSTER=<cluster>[#<env>] and "
            "restart docker-rt."
        )

    store: ContainerStore = app["store"]
    # Connectivity is a warning at startup, not a hard gate: the platform API is
    # sometimes unreachable for a minute, and exiting here takes the whole daemon
    # (and every adopted sandbox) down with it. Reconcile below is bounded and
    # retried in the background, and `docker run` surfaces API errors itself.
    try:
        await asyncio.wait_for(
            check_connection(
                api_key=os.getenv("PYROMIND_API_KEY"),
                cluster=os.getenv("PYROMIND_CLUSTER"),
                client=get_sandbox_client(),
            ),
            timeout=60,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "PyroMind API connectivity check timed out after 60s; starting anyway"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "PyroMind API connectivity check failed (%s); starting anyway", exc
        )
    try:
        stats = await reconcile_pyromind_sandboxes(store, force=True)
        logger.info(
            "reconcile done adopted=%s reaped=%s policy=%s",
            stats["adopted"],
            stats["reaped"],
            os.getenv("DOCKER_RT_ORPHAN_POLICY", "adopt"),
        )
        visible = store.list(all_containers=True)
        custom_count = sum(
            1 for record in visible if _container_type(record) != "osworld"
        )
        osworld_count = len(visible) - custom_count
        print_connected(
            os.getenv("PYROMIND_API_KEY") or "",
            os.getenv("PYROMIND_CLUSTER") or "",
            custom_count,
            osworld_count=osworld_count,
        )
    except Exception:
        logger.exception("reconcile failed (continuing with empty store)")

    # Adopted PyromindSDK records are RUNNING in the store but their rift-client
    # is gone. Start the health loop after reconcile so its first pass runs
    # immediately and makes them exec-ready; until then exec/cp return 503 and
    # `docker ps` shows them as Created.
    if load_rift_config().health_interval > 0:
        health_task = asyncio.create_task(
            _rift_health_loop(app), name="rift-health"
        )
        app["watch_tasks"].add(health_task)

    # Rebuild TCP publishes for adopted Running containers.
    for record in store.list(all_containers=False):
        try:
            await _start_port_forward(record)
        except Exception:
            logger.warning(
                "failed to restore port forward for %s",
                record.name,
                exc_info=True,
            )


async def on_cleanup(app: web.Application) -> None:
    store: ContainerStore = app["store"]
    for task in list(app.get("watch_tasks", set())):
        task.cancel()
    for task in list(app.get("exec_tasks", set())):
        task.cancel()
    for record in list(store.list(all_containers=True)):
        try:
            await _stop_port_forward(record)
        except Exception:
            pass
    try:
        restore_docker_context()
    except Exception:
        logger.warning("failed to restore Docker context", exc_info=True)
    cleanup = os.getenv("DOCKER_RT_CLEANUP_ON_EXIT", "false").lower() in {
        "1",
        "true",
        "yes",
    }
    if cleanup:
        for record in list(store.list(all_containers=True)):
            if record.kube_env is not None:
                try:
                    await call_environment_method(
                        record.kube_env, "cleanup"
                    )
                except Exception:
                    pass
    else:
        logger.info("DOCKER_RT_CLEANUP_ON_EXIT=false — leaving Pods for adopt")
    await close_sandbox_client(app.get("sandbox_client"))


def _keep_transports_open_after_client_eof() -> None:
    """让 aiohttp 的连接在客户端**半关闭**后保持可写（幂等，只打一次类补丁）。

    为什么必须做在**连接级**，而不是升级处理里：``docker exec -i`` / ``docker cp`` 的
    客户端在发完请求后可能**立刻** ``shutdown(WR)``（``</dev/null`` 就是这一种），
    而 FIN 可能**早于**我们处理到 start 请求。asyncio 的默认行为是"协议没实现
    ``eof_received`` ⇒ 收到 FIN 就把 transport 关掉"，于是之后写出去的 101 响应体、
    输出帧全部丢弃 —— 这正是 ``docker exec -i probe bash -c 'echo hi' </dev/null``
    输出为空、而"延迟 0.3 秒再半关闭"就正常的根因。

    2026-10-14 本地 raw socket 复现（不需要集群）：
      delay=0.0s（瞬时 EOF）→ 读到 0 字节输出；delay=0.3s → 正常读到输出帧。

    代价与边界：客户端半关闭后连接不会自动关闭，由我们写完响应后关（hijack 收尾
    ``force_close``；普通请求响应结束后照常关闭），连接最多多留到 aiohttp 的
    keep-alive 超时。
    """
    try:
        from aiohttp import web_protocol

        handler = web_protocol.RequestHandler
        if getattr(handler, "_docker_rt_keeps_half_close", False):
            return
        handler.eof_received = lambda self: True  # type: ignore[assignment]
        handler._docker_rt_keeps_half_close = True  # type: ignore[attr-defined]
        logger.info("docker-rt: keep transports writable after client half-close")
    except Exception:  # noqa: BLE001
        logger.debug("cannot patch aiohttp half-close handling", exc_info=True)


def create_aio_app(*, run_reconcile: bool = True) -> web.Application:
    _keep_transports_open_after_client_eof()
    app = web.Application(
        client_max_size=0,  # stream docker cp; no body cap
        middlewares=[_api_trace_middleware],
    )
    app["sandbox_client"] = None
    app["store"] = ContainerStore()
    app["volumes"] = VolumeStore()
    app["networks"] = NetworkStore()
    app["events"] = EventBus()
    exec_concurrency_limit = _exec_concurrency_limit()
    app["exec_semaphore"] = (
        asyncio.Semaphore(exec_concurrency_limit)
        if exec_concurrency_limit > 0
        else None
    )
    app["exec_tasks"] = set()
    kubeconfig = resolve_kubeconfig()
    kube_context = os.getenv("DOCKER_RT_KUBE_CONTEXT", DEFAULT_KUBE_CONTEXT)
    app["kubeconfig"] = kubeconfig
    app["kube_context"] = kube_context
    app["namespace"] = resolve_namespace(
        kubeconfig=kubeconfig, kube_context=kube_context
    )
    app["ready_timeout"] = _default_ready_timeout()
    app["default_image"] = os.getenv("DOCKER_RT_DEFAULT_IMAGE", DEFAULT_IMAGE)
    if kubeconfig:
        logger.info(
            "using kubeconfig=%s namespace=%s", kubeconfig, app["namespace"]
        )
    _add_routes(app)
    if run_reconcile:
        app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


_LOGGING_CONFIGURED = False

DAEMON_LOG_FORMAT = (
    "%(asctime)s %(levelname)-5s [%(trace_id)s] %(name)s: %(message)s"
)


def configure_daemon_logging() -> None:
    """装好 daemon 的日志：时间 + 级别 + [trace_id] + logger，单行。

    幂等 —— ``server.main()`` 在 setup 阶段就要用（否则 "setup failed"
    那几行是没有时间戳的裸 print），``aio_server.main()`` 还会再调一次。
    """
    global _LOGGING_CONFIGURED
    if _LOGGING_CONFIGURED:
        return
    _LOGGING_CONFIGURED = True

    level = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
    logging.basicConfig(level=level, format=DAEMON_LOG_FORMAT)
    for root_handler in logging.getLogger().handlers:
        root_handler.addFilter(TraceIdFilter())
        # ``docker_rt.*`` 没有自己的 handler，靠传播落到 root ——
        # 脱敏必须挂在 handler 上才能盖住它们。
        root_handler.addFilter(RedactionFilter())
    # SDK 的 logger propagate=False 且有自己的 handler ⇒ 级别/格式也统一成同一套
    install_console_logging(
        "pyromind_sdk", level=level, fmt=DAEMON_LOG_FORMAT
    )
    # 自己的 [api] 两行已经记全请求了，aiohttp 的 access 行只是重复
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    logging.getLogger("asyncio").addFilter(_UnixKeepaliveNoiseFilter())


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _is_loopback_host(host: str) -> bool:
    value = (host or "").strip().strip("[]")
    if not value:
        return False
    if value.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _assert_tcp_available(host: str, port: int) -> None:
    """写 pid 文件前先探测端口，避免 bind 失败时误删在跑 daemon 的 pid 文件。

    socket 分支有 ``assert_socket_available`` 保护；TCP 分支以前先写 pid 再
    bind，bind 失败会进 finally 把别人的 pid 文件删掉。
    """
    import socket

    probe = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((host, port))
    except OSError as exc:
        raise RuntimeError(
            f"cannot bind {host}:{port} ({exc}); another docker-rt may be running"
        ) from exc
    finally:
        probe.close()


def main() -> None:
    import signal

    configure_daemon_logging()

    sock = os.getenv("DOCKER_RT_SOCK", "/tmp/docker-rt.sock")
    host = os.getenv("DOCKER_RT_HOST", "")
    port = int(os.getenv("DOCKER_RT_PORT", os.getenv("PORT", "2375")))
    app = create_aio_app()

    # `--stop` 先读这个文件。前台启动以前不写，于是停一个前台 daemon 永远得到
    # "docker-rt is not running"。
    from .daemon import clear_pid_file, write_pid_file

    pid_file = None
    try:
        if host:
            # The Docker API has no authentication of its own; exposing it on a
            # non-loopback address hands every route (create/exec/push with the
            # daemon's credentials) to anyone who can reach the port. Remote
            # binding therefore needs an explicit acknowledgement.
            if not _is_loopback_host(host) and not _env_flag(
                "DOCKER_RT_ALLOW_UNAUTHENTICATED_TCP"
            ):
                logger.error(
                    "refusing to expose the unauthenticated docker-rt API on "
                    "%s:%s; bind 127.0.0.1 and use an SSH tunnel, or set "
                    "DOCKER_RT_ALLOW_UNAUTHENTICATED_TCP=1 to accept the risk",
                    host,
                    port,
                )
                raise SystemExit(2)
            logger.warning(
                "Listening on TCP %s:%s WITHOUT authentication; every client "
                "gets the PYROMIND_API_KEY's authority",
                host,
                port,
            )
            try:
                _assert_tcp_available(host, port)
            except RuntimeError as exc:
                logger.error("%s", exc)
                raise SystemExit(1) from None
            pid_file = write_pid_file(sock)
            web.run_app(app, host=host, port=port, print=lambda *a, **k: None)
        else:
            try:
                assert_socket_available(sock)
            except RuntimeError as exc:
                # 这是个**可预期**的用户错误（另一个 docker-rt 还在跑），
                # 一行说清楚就够，不必甩 20 行 traceback。
                logger.error("%s", exc)
                raise SystemExit(1) from None
            pid_file = write_pid_file(sock)
            logger.info("Listening on unix://%s (owner-only socket)", sock)
            # The API is protected only by the socket's file mode. Create it
            # under umask 077 so other local users cannot connect (asyncio/
            # aiohttp never chmod the path themselves).
            old_umask = os.umask(0o077)
            try:
                web.run_app(app, path=sock, print=lambda *a, **k: None)
            finally:
                os.umask(old_umask)
    except SystemExit:
        raise
    except BaseException:
        logger.exception("docker-rt server crashed")
        raise
    finally:
        clear_pid_file(pid_file)
        logger.info("docker-rt server stopped")


if __name__ == "__main__":
    main()
