"""PyromindSDK-backed environment adapter for docker-rt.

docker-rt 建沙箱的**唯一**路径。它把 Docker 语义（create/start/exec/cp/pause）
翻译成 ``k8s_middleware`` 的 OpenAPI 调用
（``pyromind_sdk.client.async_sandbox.AsyncSandboxClient``）。
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import io
import logging
import os
import posixpath
import shlex
import tarfile
import tempfile
import time
import uuid
import threading
import weakref
from typing import Any, AsyncIterator

from pyromind_sdk.client.async_base import (
    DEFAULT_CONNECTOR_LIMIT,
    PyroMindAsyncAPIError,
)
from pyromind_sdk.client.async_sandbox import AsyncSandboxClient
from pyromind_sdk.client.base import (
    ENV_BASE_URL,
    ENV_CLUSTER,
    PyroMindAPIError,
)
from pyromind_sdk.client.models import (
    PortMapping,
    ResourceConfig,
    SandboxExecStreamChunk,
    SandboxRequest,
    SandboxStartType,
    SandboxType,
    VolumeMount,
)
from .archive import validate_tar_file, validate_tar_members
from pyromind_sdk.common.utils import api_base_url_for_cluster
from pyromind_sdk.exec_stream import (
    async_fetch_exec_stream_token,
    build_exec_stream_websocket_url,
    iter_exec_stream_async,
)
from ...log_redaction import redact_text
from .portforward import parse_publish_spec
from ...rift.config import load_rift_config
from ...rift.errors import (
    RiftMisconfigured,
    RiftPermissionDenied,
    RiftUnauthenticated,
    RiftUnavailable,
)
from ...rift.ws_client import RiftWsClient
from .runtime import parse_binds

logger = logging.getLogger("docker_rt.pyromind_sdk")


_client_singleton: AsyncSandboxClient | None = None
_client_singleton_lock = threading.Lock()
_client_singleton_closing = False
_cleanup_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)
_cleanup_semaphores: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()
_cleanup_locks_guard = threading.Lock()
_SDK_API_ERRORS = (PyroMindAPIError, PyroMindAsyncAPIError)

DEFAULT_CPU = "1"
DEFAULT_MEMORY = "8Gi"
_CLEANUP_RUNNING_STATUS = "running"
_CLEANUP_RETRY_ATTEMPTS = 60
_CLEANUP_DELETE_RETRY_DELAY_S = 1.0
_CLEANUP_PAUSE_TIMEOUT_S = 60.0
_CLEANUP_PAUSE_POLL_INTERVAL_S = 1.0
_CLEANUP_STATUS_TIMEOUT_S = 10.0
#: 单条 rift 流的上传速度被前门代理的 HTTP/2 流控窗口限住（窗口 × RTT）。
#: 公网 RTT 200–400ms 时单流约 0.1–0.3 MiB/s，4 条并发测得约 12 倍聚合带宽
#: （2026-10-30，Mac → pre 网关）。大于阈值且是单个普通文件的 tar 走并行分片。
def _cp_int(name: str, default: int, *, floor: int = 0) -> int:
    raw = os.getenv(name)
    try:
        return max(floor, int(str(raw).strip())) if raw and raw.strip() else default
    except ValueError:
        logger.warning("%s=%r is not an integer; using %d", name, raw, default)
        return default


_CP_PARALLEL_MIN_BYTES = _cp_int("DOCKER_RT_CP_PARALLEL_MIN_BYTES", 8 << 20)
_CP_PART_BYTES = _cp_int("DOCKER_RT_CP_PART_BYTES", 8 << 20, floor=1 << 20)
_CP_STREAMS = _cp_int("DOCKER_RT_CP_STREAMS", 4, floor=1)

#: 刷 Pod 状态的硬上限（秒）。数据面请求（exec/cp/start）进来都会先强制刷新一次
#: 状态，而客户端默认 600s 超时 —— 控制面（pre-api）抖一下就把数据面拖死：
#: 2026-10-30 本地实测 1 MiB 的 `docker cp` 卡了 109.6s，一个字节都还没传。
#: 超时就沿用缓存状态，让 exec/cp 自己用网关的结果说话。
_PHASE_REFRESH_TIMEOUT_S = 5.0
_CLEANUP_PAUSE_REQUEST_TIMEOUT_S = 30.0
_CLEANUP_DELETE_TIMEOUT_S = 30.0
DEFAULT_CLEANUP_CONCURRENCY = 4
DEFAULT_POD_STATUS_RUNNING_CACHE_TTL_S = 15.0
DEFAULT_POD_STATUS_PENDING_CACHE_TTL_S = 5.0


def _pod_status_cache_ttl(status: str) -> float:
    if status in {"running", "stopped", "paused", "failed", "error"}:
        name = "DOCKER_RT_POD_STATUS_RUNNING_CACHE_TTL"
        default = DEFAULT_POD_STATUS_RUNNING_CACHE_TTL_S
    else:
        name = "DOCKER_RT_POD_STATUS_PENDING_CACHE_TTL"
        default = DEFAULT_POD_STATUS_PENDING_CACHE_TTL_S
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


async def batch_pod_ips(
    sandbox_ids: "list[str] | tuple[str, ...]",
    *,
    client: AsyncSandboxClient | None = None,
) -> dict[str, str]:
    """Internal IPs for many sandboxes in one round trip.

    ``docker inspect`` wants the sandbox's internal IP, and asking per
    container turns into one HTTP request plus one K8s Service read each. The
    platform moved that value out of the instance list (webapp
    ``/instance/list_aux``) into a batch, access-key authenticated endpoint
    (``GET /api/v1/sandboxes/internal_ips``), so one call covers every sandbox
    the caller asks about.

    The IP is the sandbox's Service ClusterIP, assigned when the sandbox is
    created and stable for its whole life, so there is nothing worth caching:
    the one place that needs it (``docker inspect``) just asks once per call.

    If the batch endpoint itself is unavailable — an older k8s_middleware that
    predates ``GET /sandboxes/internal_ips`` answers 404 — it degrades to the
    singular ``GET /sandboxes/{sandbox_id}/internal_ip`` rather than returning
    nothing, so ``docker inspect`` still shows an IP, just at N round trips
    instead of one. That failure is logged at ``warning``: silently yielding
    ``{}`` is indistinguishable from "the sandbox has no IP" and was how a
    missing endpoint used to go unnoticed.

    A key missing from a *successful* batch response is left alone — that
    means "not yours / not running / no IP yet", not "endpoint missing".

    Never raises: an unreachable or failing lookup returns only what is already
    known, and callers treat a missing key as "no IP".
    """
    wanted = [str(sid).strip() for sid in sandbox_ids]
    unique = list(dict.fromkeys(sid for sid in wanted if sid))
    if not unique:
        return {}
    if client is None:
        client = get_sandbox_client()

    resolved: dict[str, str] = {}
    try:
        mapping = await client.get_internal_ips(unique) or {}
        resolved = {sid: str(mapping[sid]) for sid in unique if mapping.get(sid)}
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "batch inner ip lookup failed (%s: %s); falling back to per-sandbox "
            "lookup for %d sandbox(es) — is the deployed k8s_middleware missing "
            "GET /sandboxes/internal_ips?",
            type(exc).__name__,
            exc,
            len(unique),
        )
        resolved = await _per_sandbox_pod_ips(unique, client)
    return resolved


async def _per_sandbox_pod_ips(
    sandbox_ids: "list[str] | tuple[str, ...]",
    client: AsyncSandboxClient,
) -> dict[str, str]:
    """One request per sandbox. Only used when the batch endpoint is missing.

    Sequential on purpose: the only caller (``get_pod_ip``) passes a single id,
    and this is a degraded path — a few round trips beat a cache.
    """
    resolved: dict[str, str] = {}
    for sandbox_id in sandbox_ids:
        try:
            ip = await client.get_internal_ip(sandbox_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("inner ip lookup failed for %s: %s", sandbox_id, exc)
            continue
        value = getattr(ip, "internal_ip", None)
        if value:
            resolved[sandbox_id] = str(value)
    return resolved


def new_sandbox_client() -> AsyncSandboxClient:
    """Create the daemon's shared sandbox client.

    Every request starts at the portal: the client exchanges the long-lived
    key for a token **and** the cluster-direct address, then targets that
    address for the rest of the session. Only profile/storage lookups stay on
    the portal with the long-lived key.
    """
    cluster = (os.getenv(ENV_CLUSTER) or "").strip()
    return AsyncSandboxClient(
        cluster=cluster,
        base_url=api_base_url_for_cluster(cluster, os.getenv(ENV_BASE_URL)),
        connector_limit=DEFAULT_CONNECTOR_LIMIT,
        connector_limit_per_host=DEFAULT_CONNECTOR_LIMIT,
    )


def _member_tar(name: str, data: bytes, mode: int = 0o600) -> bytes:
    """One-member tar: what a part stream ships to rift-client."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name=name)
        info.size = len(data)
        info.mode = mode
        info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _spool_reader(fileobj: Any, chunk: int = 1 << 20):
    """Sync chunk reader over the spooled body (``put_archive`` wants iterables)."""
    while True:
        data = fileobj.read(chunk)
        if not data:
            return
        yield data


def get_sandbox_client() -> AsyncSandboxClient:
    global _client_singleton
    with _client_singleton_lock:
        if _client_singleton_closing:
            raise RuntimeError("shared sandbox client is closing")
        if _client_singleton is None or _client_singleton.closed:
            _client_singleton = new_sandbox_client()
        return _client_singleton


async def close_sandbox_client(
    client: AsyncSandboxClient | None = None,
) -> None:
    """Close an async SDK client and clear the process-wide fallback."""
    global _client_singleton, _client_singleton_closing
    with _client_singleton_lock:
        _client_singleton_closing = True
        target = client or _client_singleton
        if target is _client_singleton:
            _client_singleton = None
    if target is not None:
        await target.close()


def _get_cleanup_lock(sandbox_id: str) -> asyncio.Lock:
    with _cleanup_locks_guard:
        lock = _cleanup_locks.get(sandbox_id)
        if lock is None:
            lock = asyncio.Lock()
            _cleanup_locks[sandbox_id] = lock
        return lock


def _cleanup_concurrency_limit() -> int:
    raw = os.getenv("DOCKER_RT_CLEANUP_CONCURRENCY")
    if raw is None:
        return DEFAULT_CLEANUP_CONCURRENCY
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_CLEANUP_CONCURRENCY


def _get_cleanup_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    with _cleanup_locks_guard:
        semaphore = _cleanup_semaphores.get(loop)
        if semaphore is None:
            semaphore = asyncio.Semaphore(_cleanup_concurrency_limit())
            _cleanup_semaphores[loop] = semaphore
        return semaphore


async def call_environment_method(
    kube_env: Any,
    method_name: str,
    /,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Call SDK methods on the loop and keep other sync backends off-loop."""
    method = getattr(kube_env, method_name)
    if isinstance(kube_env, PyromindSDK):
        result = method(*args, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result
    return await asyncio.to_thread(method, *args, **kwargs)


async def call_maybe_async(
    func: Any,
    /,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Await a function result when needed, supporting sync test doubles."""
    result = func(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


class _OneShotWs:
    """Minimal exec stream stand-in for non-interactive commands."""

    def __init__(self, output: str = "", returncode: int = 0) -> None:
        self._output = output
        self._returncode = returncode
        self._started = False

    def is_open(self) -> bool:
        # The exec already completed (one-shot, fully buffered: ``execute`` waits
        # for the whole command). Treat it as closed so the reader finishes even
        # for silent commands that produce no stdout/stderr (e.g. ``test -d ...``).
        return False

    def update(self, timeout: float = 0.2) -> None:
        return None

    def peek_stdout(self) -> bool:
        return not self._started and bool(self._output)

    def read_stdout(self) -> str:
        self._started = True
        return self._output

    def peek_stderr(self) -> bool:
        return False

    def read_stderr(self) -> str:
        return ""

    @property
    def returncode(self) -> int:
        return self._returncode

    def close(self) -> None:
        self._started = True


SANDBOX_TYPE_LABEL = "sandbox-type"


def normalize_sandbox_type(value: Any, *, default: str = "custom") -> str:
    """Normalize a sandbox type token.

    Accepts ``agent``, ``custom`` and ``osworld``. Empty values fall back to
    ``default``.
    """
    raw = getattr(value, "value", value)
    token = str(raw or "").strip().lower()
    if not token:
        return default
    if token in {"agent", "custom", "osworld"}:
        return token
    raise ValueError(
        f"unsupported sandbox type {raw!r}; expected agent, custom or osworld"
    )


def resolve_docker_rt_sandbox_type(labels: dict[str, Any] | None = None) -> str:
    """Resolve docker-rt sandbox type from the container label (default custom)."""
    return normalize_sandbox_type((labels or {}).get(SANDBOX_TYPE_LABEL))


class PyromindSDK:
    """Docker-rt environment adapter backed by the PyroMind sandbox OpenAPI."""

    @staticmethod
    def _json_ready(value: Any) -> Any:
        if value is None:
            return None
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        if hasattr(value, "isoformat"):
            return value.isoformat()
        if isinstance(value, list):
            return [PyromindSDK._json_ready(item) for item in value]
        return value

    @classmethod
    def attach_existing(
        cls,
        sandbox_id: str,
        *,
        name: str | None = None,
        image: str | None = None,
        sandbox_type: Any = None,
        snapshot_tag: str | None = None,
        resources: ResourceConfig | None = None,
        status: str | None = None,
        configuration: Any | None = None,
        volume_mounts: list[Any] | None = None,
        port_mappings: list[Any] | None = None,
        created_at: Any | None = None,
        updated_at: Any | None = None,
        endpoint_url: str | None = None,
        web_vnc_url: str | None = None,
        usage: Any | None = None,
        uid: str | None = None,
        system_image_path: str | None = None,
        screen_size: Any | None = None,
        logger: logging.Logger | None = None,
        client: AsyncSandboxClient | None = None,
    ) -> "PyromindSDK":
        obj = cls.__new__(cls)
        obj.logger = logger or logging.getLogger("docker_rt.pyromind_sdk")
        obj.sandbox_id = sandbox_id
        obj.pod_name = sandbox_id
        obj.name = name
        obj.image = image or ""
        obj.sandbox_type = normalize_sandbox_type(sandbox_type, default="custom")
        obj.snapshot_tag = snapshot_tag
        obj.namespace = None
        obj.env = {}
        obj.working_dir = "/"
        obj.command = []
        obj.entrypoint = None
        obj.rift_enabled = True  # 详情接口未带该字段时按新沙箱处理
        obj.sandbox_status = status or "Unknown"
        obj._terminal_phase = None
        obj._exit_code = 0
        obj._resources = resources or ResourceConfig(
            cpu=DEFAULT_CPU,
            memory=DEFAULT_MEMORY,
        )
        obj.resources = obj._json_ready(obj._resources)
        obj.configuration = obj._json_ready(configuration)
        obj.volume_mounts = obj._json_ready(volume_mounts)
        obj.port_mappings = obj._json_ready(port_mappings)
        obj.created_at = obj._json_ready(created_at)
        obj.updated_at = obj._json_ready(updated_at)
        obj.endpoint_url = endpoint_url
        obj.web_vnc_url = web_vnc_url
        obj.usage = obj._json_ready(usage)
        obj.uid = uid
        obj.system_image_path = system_image_path
        obj.screen_size = obj._json_ready(screen_size)
        obj._client = client or get_sandbox_client()
        obj.rift_ready = False
        obj.rift_last_error = ""
        obj._rift_client = None
        return obj

    def __init__(
        self,
        *,
        image: str,
        name: str | None = None,
        namespace: str | None = None,
        env: dict[str, str] | None = None,
        working_dir: str = "/",
        command: list[str] | None = None,
        entrypoint: list[str] | None = None,
        binds: list[str] | None = None,
        mounts: list[dict[str, Any]] | None = None,
        tmpfs: dict[str, str] | None = None,
        port_bindings: dict[str, Any] | None = None,
        exposed_ports: dict[str, Any] | None = None,
        publish_all_ports: bool = False,
        memory_limit: str | None = None,
        cpu_limit: str | None = None,
        gpu: str | None = None,
        gpu_card: str | None = None,
        ready_timeout: int = 600,
        ready_check_interval: int = 3,
        sandbox_type: Any = None,
        snapshot_tag: str | None = None,
        logger: logging.Logger | None = None,
        client: AsyncSandboxClient | None = None,
        **kwargs: Any,
    ) -> None:
        self.logger = logger or logging.getLogger("docker_rt.pyromind_sdk")
        self.image = image
        self.name = name
        self.namespace = namespace
        self.sandbox_type = normalize_sandbox_type(sandbox_type)
        self.snapshot_tag = snapshot_tag
        self.env = dict(env or {})
        self.working_dir = working_dir
        self.command = list(command or [])
        self.entrypoint = list(entrypoint) if entrypoint is not None else None
        self.rift_enabled = True  # 详情接口未带该字段时按新沙箱处理
        self.sandbox_id: str | None = None
        self.sandbox_status = "Pending"
        self.fail_reason = ""
        self.resources: ResourceConfig | None = None
        self.configuration: Any | None = None
        self.volume_mounts: list[Any] | None = None
        self.port_mappings: list[Any] | None = None
        self.created_at: Any | None = None
        self.updated_at: Any | None = None
        self.endpoint_url: str | None = None
        self.web_vnc_url: str | None = None
        self.usage: Any | None = None
        self.uid: str | None = None
        self.system_image_path: str | None = None
        self.screen_size: Any | None = None
        self._terminal_phase: str | None = None
        self._exit_code = 0
        self._phase_refresh_lock: asyncio.Lock | None = None
        self._phase_refreshed_at = 0.0
        self.ready_timeout = ready_timeout
        self.ready_check_interval = ready_check_interval
        self._resources = ResourceConfig(
            cpu=cpu_limit or DEFAULT_CPU,
            memory=memory_limit or DEFAULT_MEMORY,
            gpu=gpu,
            gpu_card=gpu_card,
        )
        self._client = client or get_sandbox_client()
        self.rift_ready = False
        self.rift_last_error = ""
        self._rift_client = None

    @classmethod
    async def create(
        cls,
        *,
        client: AsyncSandboxClient | None = None,
        **kwargs: Any,
    ) -> "PyromindSDK":
        """Create a sandbox and return an initialized async adapter."""
        obj = cls(client=client, **kwargs)
        await obj._create_sandbox(
            image=obj.image,
            name=obj.name,
            binds=kwargs.get("binds"),
            mounts=kwargs.get("mounts"),
            tmpfs=kwargs.get("tmpfs"),
            port_bindings=kwargs.get("port_bindings"),
            exposed_ports=kwargs.get("exposed_ports"),
            publish_all_ports=bool(kwargs.get("publish_all_ports", False)),
            memory_limit=kwargs.get("memory_limit"),
            cpu_limit=kwargs.get("cpu_limit"),
            gpu=kwargs.get("gpu"),
            # `docker run -e` 的容器环境变量（create 时注入 Pod）
            env=kwargs.get("env"),
            gpu_card=kwargs.get("gpu_card"),
            command=obj.command,
            entrypoint=obj.entrypoint,
            snapshot_tag=kwargs.get("snapshot_tag"),
        )
        return obj

    def _sandbox_type_enum(self) -> SandboxType:
        token = normalize_sandbox_type(getattr(self, "sandbox_type", None))
        if token == "agent":
            return SandboxType.AGENT
        if token == "osworld":
            return SandboxType.OSWORLD
        return SandboxType.CUSTOM

    # ---- construction helpers -------------------------------------------

    def _bind_response(self, response: Any) -> None:
        self.sandbox_id = response.id
        self.sandbox_status = response.status or "Pending"
        self.resources = self._json_ready(response.resources)
        self.configuration = self._json_ready(response.configuration)
        self.volume_mounts = self._json_ready(response.volume_mounts)
        self.port_mappings = self._json_ready(response.port_mappings)
        self.created_at = self._json_ready(response.created_at)
        self.updated_at = self._json_ready(response.updated_at)
        self.endpoint_url = response.endpoint_url or getattr(response, "endpoint", None)
        self.web_vnc_url = response.web_vnc_url
        self.usage = self._json_ready(response.usage)
        self.uid = response.uid
        self.system_image_path = response.system_image_path
        self.screen_size = self._json_ready(response.screen_size)
        self.pod_name = response.id
        self.name = response.name or self.name
        self._apply_fail_reason(response)
        self._apply_rift_flags(response)

    def _apply_fail_reason(self, response: Any) -> None:
        """Keep the platform's start-failure reason; ignore non-string mocks."""
        reason = getattr(response, "fail_reason", None)
        if isinstance(reason, str) and reason.strip():
            self.fail_reason = reason.strip()

    async def _create_sandbox(
        self,
        *,
        image: str,
        name: str | None,
        binds: list[str] | None,
        mounts: list[dict[str, Any]] | None,
        tmpfs: dict[str, str] | None,
        port_bindings: dict[str, Any] | None,
        exposed_ports: dict[str, Any] | None,
        publish_all_ports: bool,
        memory_limit: str | None,
        cpu_limit: str | None,
        gpu: str | None,
        gpu_card: str | None,
        env: dict[str, str] | None = None,
        command: list[str] | None = None,
        entrypoint: list[str] | None = None,
        snapshot_tag: str | None = None,
    ) -> None:
        sandbox_type = self._sandbox_type_enum()
        snapshot_tag = str(snapshot_tag or "").strip() or None
        if sandbox_type is SandboxType.AGENT and not snapshot_tag and not image:
            raise ValueError("image is required for agent sandboxes")
        if sandbox_type is not SandboxType.AGENT and snapshot_tag:
            raise ValueError(
                "snapshot_tag is only supported for agent sandboxes"
            )
        if sandbox_type is SandboxType.AGENT and not snapshot_tag and (
            port_bindings or exposed_ports or publish_all_ports
        ):
            raise ValueError(
                "agent sandboxes do not support port publishing "
                "(-p / --publish / --publish-all)"
            )
        if sandbox_type is SandboxType.AGENT and snapshot_tag:
            # 快照启动：Agent 模板/配置以 tag 为准，不能与 command/env/mount 混用。
            rejected = [
                flag
                for flag, value in (
                    ("-e/--env", env),
                    ("command", command),
                    ("--entrypoint", entrypoint),
                    ("-v/--volume", binds or mounts),
                    ("-p/--publish", port_bindings or exposed_ports or publish_all_ports),
                )
                if value
            ]
            if rejected:
                raise ValueError(
                    "agent snapshot start cannot be combined with "
                    + ", ".join(rejected)
                )
            request = SandboxRequest(
                sandbox_type=sandbox_type,
                start_type=SandboxStartType.SNAPSHOT,
                snapshot_tag=snapshot_tag,
                name=name,
                image=image or None,
                resources=ResourceConfig(
                    cpu=cpu_limit or DEFAULT_CPU,
                    memory=memory_limit or DEFAULT_MEMORY,
                    gpu=gpu,
                    gpu_card=gpu_card,
                ),
            )
        else:
            request = SandboxRequest(
                sandbox_type=sandbox_type,
                start_type=(
                    SandboxStartType.IMAGE
                    if sandbox_type is SandboxType.AGENT
                    else None
                ),
                name=name,
                image=image or None,
                resources=ResourceConfig(
                    cpu=cpu_limit or DEFAULT_CPU,
                    memory=memory_limit or DEFAULT_MEMORY,
                    gpu=gpu,
                    gpu_card=gpu_card,
                ),
                volume_mounts=self._to_volume_mounts(binds, mounts),
                port_mappings=(
                    None
                    if sandbox_type is SandboxType.AGENT
                    else self._to_port_mappings(
                        port_bindings,
                        exposed_ports,
                        publish_all_ports,
                    )
                ),
                # `docker run -e`：容器环境变量。以前这里没有这个字段 ⇒ docker-rt 的
                # `docker inspect` 里有 Config.Env、容器里却读不到（`<unset>`）。
                env=dict(env) if env else None,
                # `docker run IMG cmd` / `--entrypoint`：平台用它们和镜像 config
                # 解析出最终 argv，交给 rift-client --supervise 当 PID1 执行。
                command=list(command) if command else None,
                entrypoint=list(entrypoint) if entrypoint is not None else None,
            )
        try:
            response = await self._client.create(request)
        except _SDK_API_ERRORS as exc:
            msg = f"{getattr(exc, 'message', '')} {getattr(exc, 'response', '')}"
            if "INSTANCE_EXIST" not in msg and "already exists" not in msg.lower():
                raise
            trace_id = getattr(exc, "trace_id", None)
            detail = f" (trace_id={trace_id})" if trace_id else ""
            raise RuntimeError(f"Sandbox {name!r} already exists{detail}") from exc
        self._bind_response(response)

    async def wait_until_running(self) -> None:
        """Poll the sandbox status until Running; raise on failure/timeout."""
        if not self.sandbox_id:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.ready_timeout
        await self._wait_until_running_polling(deadline)

    async def _wait_until_running_polling(self, deadline: float) -> None:
        loop = asyncio.get_running_loop()
        status = ""
        last_poll_error = ""
        while True:
            try:
                await self.refresh_phase()
                status = str(self.sandbox_status or "").lower()
            except Exception as exc:
                last_poll_error = f"{type(exc).__name__}: {exc}"
                self.logger.debug(
                    "status poll failed id=%s: %s", self.sandbox_id, exc,
                )
            if status in {"running", "up", "ready"}:
                self.sandbox_status = status
                self._terminal_phase = None
                return
            if status in {"failed", "error", "dead", "notfound"}:
                # ``notfound`` matters most here: a sandbox that answers 404 is
                # never going to run, and waiting out the full timeout only
                # turns an immediate, diagnosable failure into a silent hang.
                detail = getattr(self, "fail_reason", "") or last_poll_error
                reason = f" ({detail})" if detail else ""
                raise RuntimeError(
                    f"sandbox {self.sandbox_id} failed to reach running: "
                    f"{status}{reason}"
                )
            if loop.time() >= deadline:
                parts = [f"last status={status!r}"]
                if getattr(self, "fail_reason", ""):
                    parts.append(f"reason={self.fail_reason!r}")
                if last_poll_error:
                    parts.append(f"last poll error={last_poll_error!r}")
                raise RuntimeError(
                    f"timed out waiting for sandbox {self.sandbox_id} to be running "
                    f"after {self.ready_timeout}s ({', '.join(parts)})"
                )
            await asyncio.sleep(
                min(
                    max(0.1, float(self.ready_check_interval)),
                    max(0.0, deadline - loop.time()),
                )
            )

    @staticmethod
    def _to_volume_mounts(
        binds: list[str] | None,
        mounts: list[dict[str, Any]] | None,
    ) -> list[VolumeMount] | None:
        out: list[VolumeMount] = []
        for bind in parse_binds(binds):
            out.append(
                VolumeMount(
                    host_path=bind["host_path"],
                    mount_path=bind["mount_path"],
                    read_only=bind["read_only"],
                )
            )
        for mount in mounts or []:
            host_path = str(mount.get("Source") or mount.get("source") or "")
            mount_path = str(mount.get("Target") or mount.get("target") or "")
            if not host_path or not mount_path:
                continue
            out.append(
                VolumeMount(
                    host_path=host_path,
                    mount_path=mount_path,
                    read_only=bool(mount.get("ReadOnly") or mount.get("read_only")),
                )
            )
        return out or None

    @staticmethod
    def _to_port_mappings(
        port_bindings: dict[str, Any] | None,
        exposed_ports: dict[str, Any] | None,
        publish_all_ports: bool,
    ) -> list[PortMapping] | None:
        mappings = parse_publish_spec(
            port_bindings=port_bindings,
            exposed_ports=exposed_ports,
            publish_all_ports=publish_all_ports,
        )
        return [
            PortMapping(
                container_port=m.container_port,
                host_port=m.host_port,
                protocol=m.protocol.upper(),
            )
            for m in mappings
        ] or None

    # ---- interface used by docker-rt -------------------------------------

    @property
    def is_terminal(self) -> bool:
        return self._terminal_phase in {"Succeeded", "Failed", "NotFound"}

    @property
    def exit_code(self) -> int:
        return self._exit_code

    async def execute(
        self,
        action: dict[str, Any],
        cwd: str = "",
        *,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        """跑一条命令并收集输出；通道选择与 :meth:`iter_exec_stream` 一致。"""
        if not self.sandbox_id:
            raise RuntimeError("sandbox is not started")
        command = action.get("command", "")
        if isinstance(command, str):
            argv: list[str] = ["/bin/sh", "-c", command]
        elif isinstance(command, (list, tuple)):
            argv = [str(part) for part in command]
        else:
            raise RuntimeError(
                f"unsupported command type: {type(command).__name__}"
            )
        stdout = bytearray()
        stderr = bytearray()
        code = -1
        async for chunk in self.iter_exec_stream(
            argv, cwd=cwd or self.working_dir, timeout=timeout
        ):
            if chunk.type == "stdout":
                stdout += (
                    chunk.data
                    if isinstance(chunk.data, bytes)
                    else str(chunk.data).encode()
                )
            elif chunk.type == "stderr":
                stderr += (
                    chunk.data
                    if isinstance(chunk.data, bytes)
                    else str(chunk.data).encode()
                )
            elif chunk.type == "exit":
                code = int(chunk.returncode or 0)
        return {
            "output": stdout.decode("utf-8", "replace"),
            "stderr": stderr.decode("utf-8", "replace"),
            "returncode": code,
            "exception_info": "",
        }

    async def _exec_via_middleware(
        self,
        argv: list[str],
        *,
        tty: bool,
        cwd: str,
        timeout: int | None,
    ) -> AsyncIterator[SandboxExecStreamChunk]:
        """middleware exec-stream 通道（docker-rt 已知 rift 不可达时的回退）。

        直接调用 middleware exec-stream 传输，不经过 SandboxClient.exec_command_stream
        （后者已只允许 rift）。
        """
        exchange_base = getattr(self._client, "exchange_base_url", None)
        if not isinstance(exchange_base, str) or not exchange_base:
            exchange_base = self._client.base_url

        async def _exchange() -> tuple[str, str]:
            token, api_base_url, _ = await async_fetch_exec_stream_token(
                exchange_base,
                self.sandbox_id,
                self._client.api_key,
                self._client.cluster,
            )
            return token, api_base_url

        token, api_base_url = await _exchange()
        url = build_exec_stream_websocket_url(api_base_url, self.sandbox_id)

        async def _refresh_token() -> str:
            refreshed, _, _ = await async_fetch_exec_stream_token(
                exchange_base,
                self.sandbox_id,
                self._client.api_key,
                self._client.cluster,
            )
            return refreshed

        async for chunk in iter_exec_stream_async(
            url=url,
            token=token,
            command=argv,
            cwd=cwd or self.working_dir,
            timeout=timeout,
            tty=tty,
            refresh_token=_refresh_token,
        ):
            if getattr(chunk, "type", None) == "exit":
                yield SandboxExecStreamChunk(
                    type="exit",
                    data=getattr(chunk, "data", ""),
                    returncode=getattr(chunk, "returncode", None),
                    channel="middleware",
                )
            else:
                yield chunk

    async def ping_rift_version(self) -> str | None:
        """Build string reported by the injected rift-client (None when down).

        ``<git describe>+<source sha12>`` — two builds of the same commit differ
        here, which is the only way to tell a stale Pod apart.
        """
        if self._rift_client is None:
            return None
        try:
            return await self._rift_client.ping()
        except Exception:  # noqa: BLE001
            return None

    async def ping_rift(self) -> bool:
        return bool(await self.ping_rift_version())

    def _rift_disabled(self) -> bool:
        """老沙箱（STS 未注入 rift-client）：exec/cp 走 middleware 旧通道。"""
        return getattr(self, "rift_enabled", True) is False

    def _apply_rift_flags(self, sandbox: Any) -> None:
        """用平台详情里的 rift_enabled 覆盖本地判断（老中间件不带该字段则不动）。"""
        enabled = getattr(sandbox, "rift_enabled", None)
        if enabled is not None:
            self.rift_enabled = bool(enabled)

    async def _fetch_rift_password(self) -> str:
        """从平台 detail 取该 sandbox 的 rift 密码；没有就把这条 sandbox 判成 legacy。

        密码是 k8s_middleware 建 Pod 时跟 rift-client 一起注入的 per-sandbox
        Secret。拿不到只有两种可能：引入 rift 之前创建的老沙箱，或凭据丢了 ——
        两者都说明这个 Pod **没有可用的数据面**。这时回落 middleware 通道
        （老沙箱本来就走它），而不是把沙箱卡死在 "rift-client is not ready"。

        2026-11-23 用户要求兼容：7 天前创建的沙箱必须还能 exec / 开 terminal。
        """
        sandbox = await self._client.get_sandbox(
            self.sandbox_id, timeout=10, retry=False
        )
        self._apply_rift_flags(sandbox)
        password = str(getattr(sandbox, "rift_password", "") or "").strip()
        if password:
            return password
        self.rift_enabled = False
        self.logger.warning(
            "sandbox=%s has no rift_password; using the middleware channel "
            "(resume it to get a per-sandbox credential)",
            self.sandbox_id,
        )
        return ""

    async def _ping_rift_until_ready(self, cfg) -> None:
        last_error: BaseException | None = None
        for _ in range(cfg.ping_attempts):
            try:
                version = await self._rift_client.ping()
            except (RiftUnauthenticated, RiftPermissionDenied):
                # 凭据/路由授权问题不会因重试变好，交给调用方决定是否换密码
                self.rift_ready = False
                raise
            except RiftMisconfigured:
                # 到网关的路本身不通（边缘裸 HTTP 拒绝 / 入口体积限制）：
                # 重试只是把同一个失败再等一遍，立即报错。
                self.rift_ready = False
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                await asyncio.sleep(cfg.ping_interval)
                continue
            self.rift_ready = True
            self.rift_last_error = ""
            self.logger.info(
                "rift ready sandbox=%s version=%s gateway=%s",
                self.sandbox_id,
                version,
                cfg.gateway,
            )
            return
        self.rift_ready = False
        self.rift_last_error = str(last_error or "unknown")
        raise RiftUnavailable(
            f"rift-client did not answer Ping: {self.rift_last_error}"
        )

    async def connect_rift(self) -> None:
        """Ping 校验平台注入的 rift-client；不可达就硬失败。

        二进制与 token 由 k8s_middleware 在建 Pod 时注入（initContainer +
        per-sandbox Secret），rift-client 以 --supervise 当 PID1。docker-rt
        不再上传/启动任何东西：这里只建立网关连接并用 Ping 确认数据面可用。
        网关认证用 get_sandbox 返回的 per-sandbox 密码；鉴权失败时重新拉取
        一次密码再试（resume/edit 可能换了密码），仍失败直接抛。
        失败抛 RiftUnavailable，调用方不得回退平台 exec 通道。
        """
        if not self.sandbox_id:
            raise RiftUnavailable("sandbox is not started")
        if self._rift_disabled():
            self.logger.info(
                "rift not injected for sandbox=%s (legacy); exec/cp use middleware WS",
                self.sandbox_id,
            )
            return
        # 健康检查/恢复会反复调进来，而每次都会 new 一个客户端接管 _rift_client。
        # 先关掉上一个：WS 客户端的 aiohttp session 不随对象回收关闭，漏一次就是
        # 一条 "Unclosed client session"（2026-11-23 实测：3 分钟内刷了 4 条）。
        await self._close_rift()
        gateway = await self._client.fetch_rift_gateway()
        cfg = load_rift_config(gateway)
        if not cfg.gateway:
            raise RiftUnavailable(
                "rift gateway is not configured (platform rift_gateway / "
                "DOCKER_RT_RIFT_GATEWAY)"
            )
        password = await self._fetch_rift_password()
        if self._rift_disabled():
            self.logger.info(
                "rift not injected for sandbox=%s (legacy); exec/cp use middleware WS",
                self.sandbox_id,
            )
            return
        self._rift_client = RiftWsClient(cfg, password, self.sandbox_id)
        try:
            await self._ping_rift_until_ready(cfg)
            return
        except (RiftUnauthenticated, RiftPermissionDenied):
            await self._close_rift()
        password = await self._fetch_rift_password()
        if self._rift_disabled():
            return
        self._rift_client = RiftWsClient(cfg, password, self.sandbox_id)
        await self._ping_rift_until_ready(cfg)

    async def _close_rift(self) -> None:
        client = getattr(self, "_rift_client", None)
        self._rift_client = None
        self.rift_ready = False
        if client is not None:
            try:
                await client.close()
            except Exception:  # noqa: BLE001
                self.logger.debug("closing rift client failed", exc_info=True)

    async def iter_exec_stream(
        self,
        cmd: list[str],
        *,
        tty: bool = False,
        cwd: str = "",
        timeout: int | None = None,
        stdin_close: Any | None = None,
    ) -> AsyncIterator[SandboxExecStreamChunk]:
        """Stream one exec command；默认 rift，请求发出前失败静默回退 middleware。

        失败分类是硬约束：``open_exec`` 返回前失败 = 命令一定没跑，可以安全
        回退；一旦请求发出，后续断流只报错，绝不回退（避免同一条命令双跑）。
        """
        if not self.sandbox_id:
            raise RuntimeError("sandbox is not started")
        workdir = cwd or self.working_dir
        argv = (
            list(cmd)
            if isinstance(cmd, (list, tuple))
            else ["/bin/sh", "-c", str(cmd)]
        )
        reason = ""
        if self._rift_disabled():
            reason = "legacy_sandbox"
        elif not self.rift_ready or self._rift_client is None:
            reason = "rift_not_ready"
        else:
            session = None
            try:
                session = await self._rift_client.open_exec(
                    argv,
                    cwd=workdir,
                    tty=tty,
                    # Non-tty exec is output-only: Opening with stdin=True made
                    # rift-client wait for `stdin_close` before sending the exit
                    # frame, while this path only closes stdin *after* the frames
                    # loop ends — a 60s deadlock that ended in RST_STREAM. The PTY
                    # path (_hijack_rift_terminal) keeps stdin=True.
                    stdin=bool(tty),
                )
            except asyncio.CancelledError:
                raise
            except (RiftUnauthenticated, RiftPermissionDenied) as exc:
                reason = f"rift_auth_rejected: {exc}"
                # 凭据可能被 resume/edit 轮换：重连一次（connect_rift 内部会重取
                # 密码），仍失败就回退。
                try:
                    await self.connect_rift()
                except Exception:  # noqa: BLE001
                    pass
                if self.rift_ready and self._rift_client is not None:
                    try:
                        session = await self._rift_client.open_exec(
                            argv,
                            cwd=workdir,
                            tty=tty,
                            stdin=bool(tty),
                        )
                    except Exception as exc2:  # noqa: BLE001
                        reason = f"rift_unavailable: {exc2}"
            except Exception as exc:  # noqa: BLE001 - 传输层失败
                reason = f"rift_unavailable: {exc}"

            if session is not None:
                saw_exit = False
                try:
                    async for frame in session.frames():
                        body = frame.WhichOneof("body")
                        if body == "stdout":
                            yield SandboxExecStreamChunk(
                                type="stdout", data=frame.stdout
                            )
                        elif body == "stderr":
                            yield SandboxExecStreamChunk(
                                type="stderr", data=frame.stderr
                            )
                        elif body == "exit":
                            saw_exit = True
                            yield SandboxExecStreamChunk(
                                type="exit",
                                data="",
                                returncode=int(frame.exit.code),
                            )
                            break
                except Exception:
                    # Once the exit frame is in, a following RST_STREAM is just
                    # the gateway tearing down a bidi stream the client is no
                    # longer sending on. Report success, not RIFT_UNAVAILABLE.
                    if not saw_exit:
                        raise
                finally:
                    try:
                        await session.close_stdin()
                    except Exception:  # noqa: BLE001
                        pass
                return

        # 静默回退：不往输出里塞提示，只留一行脱敏 WARNING。
        self.logger.warning(
            "exec fallback to middleware: sandbox=%s reason=%s",
            self.sandbox_id,
            redact_text(reason or "unknown"),
        )
        async for chunk in self._exec_via_middleware(
            argv, tty=tty, cwd=workdir, timeout=timeout
        ):
            yield chunk

    def attach_main(
        self,
        *,
        stdin: bool = True,
        tty: bool = True,
    ) -> _OneShotWs:
        if stdin or tty:
            raise NotImplementedError(
                "interactive attach through k8s_middleware requires the terminal websocket adapter"
            )
        return _OneShotWs("")

    def stream_logs(self, **kwargs: Any):
        raise NotImplementedError(
            "k8s_middleware does not expose a sandbox logs endpoint yet"
        )

    async def get_pod_ip(self) -> str | None:
        if not self.sandbox_id:
            return None
        try:
            resolved = await batch_pod_ips(
                [self.sandbox_id], client=getattr(self, "_client", None)
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("get_pod_ip failed id=%s: %s", self.sandbox_id, exc)
            return None
        return resolved.get(self.sandbox_id) or None

    def _phase_lock(self) -> asyncio.Lock:
        if getattr(self, "_phase_refresh_lock", None) is None:
            self._phase_refresh_lock = asyncio.Lock()
        return self._phase_refresh_lock

    def _phase_from_status(self, status: str) -> str:
        if status == "running":
            return "Running"
        if status == "notfound":
            return "NotFound"
        if status in {"stopped", "paused", "suspended"}:
            self._terminal_phase = "Succeeded"
            return "Succeeded"
        if status in {"failed", "error"}:
            self._terminal_phase = "Failed"
            self._exit_code = 1
            return "Failed"
        return "Unknown"

    async def refresh_phase(self, *, force: bool = False) -> str:
        if (
            not self.sandbox_id
            or getattr(self, "_terminal_phase", None) == "NotFound"
            or (getattr(self, "sandbox_status", None) or "").lower()
            == "notfound"
        ):
            return "NotFound"
        loop = asyncio.get_running_loop()

        def _cached_phase() -> str | None:
            cached_status = (
                getattr(self, "sandbox_status", None) or ""
            ).lower()
            ttl = _pod_status_cache_ttl(cached_status)
            refreshed_at = getattr(self, "_phase_refreshed_at", 0.0)
            if (
                cached_status
                and loop.time() - refreshed_at < ttl
            ):
                return self._phase_from_status(cached_status)
            return None

        if not force:
            cached = _cached_phase()
            if cached is not None:
                return cached

        async with self._phase_lock():
            if not force:
                cached = _cached_phase()
                if cached is not None:
                    return cached
            try:
                sandbox = await self._client.get_sandbox(
                    self.sandbox_id,
                    timeout=_PHASE_REFRESH_TIMEOUT_S,
                    # A status probe with retries would multiply the bound.
                    retry=False,
                )
            except (asyncio.TimeoutError, TimeoutError):
                # Control plane is slow, the data plane is what the caller is
                # here for: keep the cached view and let exec/cp answer for
                # itself instead of blocking on the client's 600s timeout.
                logger.warning(
                    "status refresh timed out after %.0fs sandbox=%s; "
                    "keeping cached phase %r",
                    _PHASE_REFRESH_TIMEOUT_S,
                    self.sandbox_id,
                    self.sandbox_status,
                )
                return (
                    self._phase_from_status(str(self.sandbox_status or ""))
                    if self.sandbox_status
                    else "Unknown"
                )
            except _SDK_API_ERRORS as exc:
                self._phase_refreshed_at = loop.time()
                if exc.status_code == 404:
                    logger.warning(
                        "sandbox %s is gone (404) while waiting for it to run — "
                        "the platform reports no such sandbox even though the "
                        "container may exist; waiting further is pointless",
                        self.sandbox_id,
                    )
                    self._terminal_phase = "NotFound"
                    self.sandbox_status = "NotFound"
                    return "NotFound"
                logger.debug("refresh_phase failed: %s", exc)
                return "Unknown"

            status = (sandbox.status or "").lower()
            self.sandbox_status = status
            self._apply_fail_reason(sandbox)
            self._phase_refreshed_at = loop.time()
            return self._phase_from_status(status)

    async def cleanup(self) -> None:
        await self._close_rift()
        if not self.sandbox_id:
            return
        sandbox_id = self.sandbox_id
        async with _get_cleanup_lock(sandbox_id):
            if self.sandbox_id != sandbox_id:
                return
            async with _get_cleanup_semaphore():
                await self._cleanup_once(sandbox_id)

    async def _cleanup_once(self, sandbox_id: str) -> None:
        for attempt in range(1, _CLEANUP_RETRY_ATTEMPTS + 1):
            exists = await self._prepare_for_cleanup(sandbox_id)
            if not exists:
                self._mark_cleanup_complete()
                return
            try:
                await self._client.delete(
                    sandbox_id,
                    timeout=_CLEANUP_DELETE_TIMEOUT_S,
                    retry=False,
                )
                self._mark_cleanup_complete()
                return
            except _SDK_API_ERRORS as exc:
                if exc.status_code == 404:
                    self._mark_cleanup_complete()
                    return
                if not self._is_running_delete_error(exc):
                    raise
                if attempt >= _CLEANUP_RETRY_ATTEMPTS:
                    raise
                logger.debug(
                    "delete raced with pause transition id=%s attempt=%s",
                    sandbox_id,
                    attempt,
                )
                await asyncio.sleep(_CLEANUP_DELETE_RETRY_DELAY_S)

    async def _prepare_for_cleanup(self, sandbox_id: str) -> bool:
        """Pause only a running sandbox; other states are directly deletable."""
        exists, status = await self._get_cleanup_status(sandbox_id)
        if not exists:
            return False
        if status != _CLEANUP_RUNNING_STATUS:
            return True

        pause_failed = False
        try:
            response = await self._client.pause(
                sandbox_id,
                timeout=_CLEANUP_PAUSE_REQUEST_TIMEOUT_S,
                retry=False,
            )
        except _SDK_API_ERRORS as exc:
            if exc.status_code == 404:
                return False
            logger.debug("pause before delete failed: %s", exc)
            pause_failed = True
        else:
            response_status = str(
                getattr(response, "status", "") or ""
            ).lower()
            if response_status:
                self.sandbox_status = response_status
                if response_status != _CLEANUP_RUNNING_STATUS:
                    return True

        if pause_failed:
            # SQLite can hold a write lock longer than the pause timeout. Try
            # delete immediately; if the backend still rejects running state,
            # _cleanup_once retries the pause/delete cycle.
            return True
        return await self._wait_until_not_running(sandbox_id)

    async def _get_cleanup_status(self, sandbox_id: str) -> tuple[bool, str]:
        """Return ``(exists, status)`` using a fresh backend lookup."""
        if (
            getattr(self, "_terminal_phase", None) == "NotFound"
            or (getattr(self, "sandbox_status", None) or "").lower()
            == "notfound"
        ):
            return False, "notfound"
        try:
            sandbox = await self._client.get_sandbox(
                sandbox_id,
                timeout=_CLEANUP_STATUS_TIMEOUT_S,
                retry=False,
            )
        except _SDK_API_ERRORS as exc:
            if exc.status_code == 404:
                return False, "notfound"
            logger.debug("cleanup status lookup failed: %s", exc)
            return True, ""

        status = str(getattr(sandbox, "status", "") or "").lower()
        if status:
            self.sandbox_status = status
        return True, status

    async def _wait_until_not_running(self, sandbox_id: str) -> bool:
        """Return False only when the sandbox no longer exists."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _CLEANUP_PAUSE_TIMEOUT_S
        last_status = (self.sandbox_status or "unknown").lower()
        while True:
            exists, last_status = await self._get_cleanup_status(sandbox_id)
            if not exists:
                return False
            if last_status and last_status != _CLEANUP_RUNNING_STATUS:
                return True

            remaining = deadline - loop.time()
            if remaining <= 0:
                raise RuntimeError(
                    f"sandbox {sandbox_id} did not leave running state after "
                    f"pause (last status={last_status!r})"
                )
            await asyncio.sleep(
                min(_CLEANUP_PAUSE_POLL_INTERVAL_S, remaining)
            )

    @staticmethod
    def _is_running_delete_error(exc: PyroMindAPIError) -> bool:
        message = str(getattr(exc, "message", exc)).lower()
        return (
            "status is running" in message
            or "can not delete" in message
            or "cannot delete" in message
        )

    def _mark_cleanup_complete(self) -> None:
        self.sandbox_id = None
        self._terminal_phase = "NotFound"

    async def stop(self) -> None:
        if not self.sandbox_id:
            return
        await self._close_rift()
        await self._client.pause(self.sandbox_id)
        self.sandbox_status = "Stopped"

    async def resume(self, snapshot_tag: str | None = None) -> None:
        if not self.sandbox_id:
            raise RuntimeError("sandbox is not started")
        # resume creates a brand-new Pod: the platform injects rift-client as
        # PID1 again, so there is nothing to upload here. The old gateway
        # channel holds a possibly rotated per-sandbox password; drop it and
        # let _start_record re-fetch credentials via connect_rift.
        await self._close_rift()
        self.rift_ready = False
        if snapshot_tag is None:
            # 从快照创建的实例默认沿用创建时的 tag，避免 docker restart 回落模板 golden。
            snapshot_tag = getattr(self, "snapshot_tag", None)
        if snapshot_tag is not None:
            response = await self._client.resume(
                self.sandbox_id, snapshot_tag=snapshot_tag
            )
        else:
            response = await self._client.resume(self.sandbox_id)
        self._bind_response(response)
        self._terminal_phase = None

    async def create_snapshot(
        self,
        tag_name: str,
        *,
        resume_after: bool = True,
    ):
        """Create a snapshot for this agent sandbox."""
        if not self.sandbox_id:
            raise RuntimeError("sandbox is not started")
        response = await self._client.create_snapshot(
            self.sandbox_id,
            tag_name=tag_name,
            resume_after=resume_after,
        )
        status = getattr(response, "status", None)
        if status:
            self.sandbox_status = str(status)
        resolved_tag = str(
            getattr(response, "tag_name", None)
            or getattr(response, "tag", None)
            or tag_name
            or ""
        ).strip()
        if resolved_tag:
            self.snapshot_tag = resolved_tag
        return response

    async def list_snapshots(self, *, sandbox_id: str | None = None):
        return await self._client.list_snapshots(sandbox_id or self.sandbox_id)

    async def delete_snapshot(self, tag_name: str) -> bool:
        name = str(tag_name or "").strip()
        if not name:
            raise ValueError("tag_name is required")
        deleted = await self._client.delete_snapshot(name)
        if deleted and getattr(self, "snapshot_tag", None) == name:
            self.snapshot_tag = None
        return deleted

    async def archive_path_stat(self, path: str) -> dict[str, Any] | None:
        """Docker-style path stat for k8s-middleware via shell exec."""
        target = path if path.startswith("/") else f"/{path}"
        script = (
            f"target={shlex.quote(target)}; "
            f'if [ ! -e "$target" ]; then exit 2; fi; '
            f'if [ -d "$target" ]; then kind=dir; else kind=file; fi; '
            f'size=$(wc -c < "$target" 2>/dev/null || echo 0); '
            f'mode=$(stat -c %a "$target" 2>/dev/null '
            f'|| stat -f %Lp "$target" 2>/dev/null || echo 644); '
            f'name=$(basename "$target"); '
            f'printf "%s|%s|%s|%s\\n" "$kind" "$size" "$mode" "$name"'
        )
        result = await self.execute({"command": script}, cwd="/")
        code = int(result.get("returncode", 0) or 0)
        if code != 0:
            return None
        text = str(result.get("output") or "").strip()
        parts = text.split("|", 3)
        if len(parts) < 4:
            return None
        kind, size_s, mode_s, name = parts[0], parts[1], parts[2], parts[3]
        try:
            size = int(str(size_s).strip() or "0")
        except ValueError:
            size = 0
        try:
            mode_num = int(str(mode_s).strip() or "644", 8)
        except ValueError:
            mode_num = 0o644
        if kind.strip() == "dir":
            mode_num |= 0o040000
        return {
            "name": name.strip() or (target.rsplit("/", 1)[-1] or "/"),
            "size": size,
            "mode": mode_num,
            "mtime": "1970-01-01T00:00:00Z",
            "linkTarget": "",
        }

    async def write_ack(self, path: str) -> None:
        """给「结束标记 + 等回执」的 exec 落一个回执文件。

        走**文件 API**（write_file）而不是再开一个 exec：回执只是一次小 HTTP，
        比开 exec 会话便宜，也不会把 exec 会话数顶上去。失败只记日志 ——
        调用方（生产者）有 60s 超时兜底，不会因为回执没落上而挂死。
        """
        # 先用**一次 exec**（touch）落回执：比走分片上传（init/chunk/complete/merge/
        # cleanup/stat 六七个来回）便宜得多 —— 回执是每个 exec 都要付的成本。
        try:
            result = await self.execute(
                {"command": f"touch {shlex.quote(path)}"}, cwd="/"
            )
            if int(result.get("returncode", 0) or 0) == 0:
                return
            logger.debug("exec ack via touch returned %s", result.get("returncode"))
        except Exception as exc:  # noqa: BLE001
            logger.debug("exec ack via touch failed for %s: %s", path, exc)
        # 兜底：文件 API（Pod 一时不可 exec 时仍能落回执）
        try:
            await self._client.write_file(self.sandbox_id, path, b"1")
        except Exception as exc:  # noqa: BLE001
            logger.debug("exec ack write failed for %s: %s", path, exc)

    async def iter_archive_chunks(self, path: str):
        """Yield tar bytes for ``docker cp`` from a k8s-middleware sandbox."""
        if self._rift_disabled():
            async for chunk in self._iter_archive_chunks_legacy(path):
                yield chunk
            return
        if not self.rift_ready:
            raise RiftUnavailable(
                "rift channel is not ready; refusing platform file API"
            )
        if self._rift_client is None:
            raise RiftUnavailable("rift client is not initialized")
        async for chunk in self._rift_client.get_archive(path):
            yield chunk
        return

    async def _iter_archive_chunks_legacy(self, path: str):
        """老沙箱：目录走 tar 命令（经 execute），单文件用 files/read 打包成 tar。"""
        target = path if path.startswith("/") else f"/{path}"
        parent = target.rsplit("/", 1)[0] or "/"
        base = target.rsplit("/", 1)[-1]
        stat = await self.archive_path_stat(target)
        if stat is None:
            raise FileNotFoundError(target)
        if stat["mode"] & 0o040000:
            script = (
                f"tar -C {shlex.quote(parent)} -cf - {shlex.quote(base)} "
                "| base64 -w0"
            )
            result = await self.execute({"command": script}, cwd="/")
            code = int(result.get("returncode", 0) or 0)
            if code != 0:
                raise RuntimeError(
                    result.get("exception_info")
                    or result.get("output")
                    or f"tar failed for {target}"
                )
            yield base64.b64decode(str(result.get("output") or ""))
            return
        data = await self._client.read_file(self.sandbox_id, target)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(name=base or "/")
            info.size = len(data)
            info.mode = stat["mode"] & 0o777
            tar.addfile(info, io.BytesIO(data))
        yield buf.getvalue()

    async def put_archive(
        self, dest_path: str, tar: bytes | AsyncIterator[bytes]
    ) -> None:
        """Extract a ``docker cp`` tar into a k8s-middleware sandbox.

        Two shapes:

        * one regular file larger than ``_CP_PARALLEL_MIN_BYTES`` — split into
          ``_CP_PART_BYTES`` parts sent over ``_CP_STREAMS`` concurrent
          ``PutArchive`` streams, then assembled in the Pod. A single stream is
          bounded by the front proxy's HTTP/2 flow-control window: from a
          high-RTT client that is ~0.1–0.3 MiB/s, while four streams measured
          ~12x the single-stream rate (2026-10-30);
        * anything else (directories, symlinks, small files) — one validated
          stream, exactly as before.

        Either way the bytes we sent must be accounted for by rift-client;
        otherwise the copy must not look successful.
        """
        if self._rift_disabled():
            await self._put_archive_legacy(dest_path, tar)
            return
        if not self.rift_ready:
            raise RiftUnavailable(
                "rift channel is not ready; refusing platform file API"
            )
        if self._rift_client is None:
            raise RiftUnavailable("rift client is not initialized")
        dest = dest_path or "/"

        if isinstance(tar, (bytes, bytearray, memoryview)):
            payload = bytes(tar)
            validate_tar_members(payload)
            await self._put_archive_single(dest, payload, len(payload))
            return

        # A live stream cannot be inspected (or replayed) in place: spool it so
        # one code path can validate the archive, decide between the parallel
        # and single-stream shapes, and still deliver every byte.
        with tempfile.TemporaryFile(prefix="drt-cp-") as spool:
            size = 0
            async for chunk in tar:
                if chunk:
                    spool.write(chunk)
                    size += len(chunk)
            if size == 0:
                raise RiftUnavailable(
                    "docker cp: the upload body was empty, nothing to extract"
                )
            await self._put_archive_spooled(dest, spool, size)

    async def _put_archive_legacy(self, dest_path: str, tar: Any) -> None:
        """老沙箱：解析 tar，用 execute 建目录、files/write 写文件。"""
        if not isinstance(tar, (bytes, bytearray, memoryview)):
            payload = bytearray()
            async for chunk in tar:
                if chunk:
                    payload += chunk
            tar = bytes(payload)
        dest = dest_path or "/"
        with tarfile.open(fileobj=io.BytesIO(bytes(tar)), mode="r") as archive:
            for member in archive.getmembers():
                name = member.name.lstrip("/")
                # 恢复旧实现的逃逸校验：normpath 后仍是 ".."/"../x" 或绝对路径
                # 的成员会在 join 后落到 dest 之外，必须拒绝。
                normalized = posixpath.normpath(name)
                if (
                    normalized == ".."
                    or normalized.startswith("../")
                    or posixpath.isabs(normalized)
                ):
                    raise ValueError(f"unsafe path in tar archive: {member.name!r}")
                target = posixpath.join(dest, name)
                if not dest.endswith("/") and name == posixpath.basename(dest):
                    target = dest
                if member.isdir():
                    await self.execute(
                        {"command": f"mkdir -p {shlex.quote(target)}"},
                        cwd="/",
                    )
                    continue
                if not member.isfile():
                    continue
                content = archive.extractfile(member)
                data = content.read() if content is not None else b""
                await self._client.write_file(self.sandbox_id, target, data)

    async def _put_archive_spooled(self, dest: str, spool: Any, size: int) -> None:
        spool.seek(0)
        members = validate_tar_file(spool)
        spool.seek(0)

        if (
            len(members) == 1
            and members[0].isreg()
            and members[0].size > 0
            and size >= _CP_PARALLEL_MIN_BYTES
            and _CP_STREAMS > 1
        ):
            if await self._put_archive_parallel(dest, spool, members[0]):
                return
            spool.seek(0)

        await self._put_archive_single(dest, _spool_reader(spool), size)

    async def _put_archive_single(
        self, dest: str, data: Any, size: int
    ) -> None:
        written = await self._rift_client.put_archive(dest, data)
        if written != size:
            raise RiftUnavailable(
                f"docker cp: rift-client received {written} of {size} bytes; "
                "refusing to report the copy as successful"
            )
        logger.info(
            "archive put done sandbox=%s dest=%s bytes=%d written=%d",
            self.sandbox_id,
            dest,
            size,
            written,
        )

    async def _put_archive_parallel(
        self, dest: str, spool: Any, member: Any
    ) -> bool:
        """Send one big regular file as N concurrent parts; assemble in the Pod.

        Returns False when the Pod cannot be prepared, so the caller can fall
        back to the single validated stream instead of failing the copy.
        """
        staging = f"/tmp/.drt-cp-{uuid.uuid4().hex}"
        prepared = await self.execute(
            {"command": f"mkdir -p {shlex.quote(staging)}"}, cwd="/"
        )
        if int(prepared.get("returncode", 0) or 0) != 0:
            logger.warning(
                "docker cp: cannot create staging dir for %s; using one stream",
                member.name,
            )
            return False

        started = time.monotonic()
        sem = asyncio.Semaphore(_CP_STREAMS)
        parts: list[tuple[int, int]] = []
        offset = int(member.offset_data)
        for index, _ in enumerate(range(0, member.size, _CP_PART_BYTES)):
            parts.append((index, offset + index * _CP_PART_BYTES))

        async def send(index: int, start: int) -> None:
            # 读取与打包放进信号量内：否则 gather 会让所有分片先在内存里读好，
            # 峰值内存≈整文件大小，失去把 body spool 到磁盘的意义。
            async with sem:
                spool.seek(start)
                data = spool.read(min(_CP_PART_BYTES, offset + member.size - start))
                if not data:
                    return
                frame = _member_tar(f"part-{index:05d}", data)
                await self._rift_client.put_archive(staging, frame)

        try:
            await asyncio.gather(*(send(i, o) for i, o in parts))
        except Exception:
            await self._remove_staging(staging)
            raise

        # 校验只做 lstrip 不改写 member.name；若成员名以 "/" 开头，
        # posixpath.join(dest, "/abs") 会丢弃 dest，必须先去绝对化再拼接。
        target = posixpath.join(dest, member.name.lstrip("/"))
        parent = posixpath.dirname(target) or "/"
        assemble = (
            f"set -e; cd {shlex.quote(staging)}; "
            f"cat part-* > payload; "
            f"chmod {member.mode & 0o777:o} payload; "
            # docker cp preserves mtime; the single-stream path gets it from tar.
            f"touch -d @{int(member.mtime)} payload 2>/dev/null || true; "
            f"mkdir -p {shlex.quote(parent)}; "
            f"mv -f payload {shlex.quote(target)}; "
            f"cd /; rm -rf {shlex.quote(staging)}"
        )
        code, result, recovered = await self._run_assemble(
            assemble,
            target=target,
            staging=staging,
            size=member.size,
            name=member.name,
        )
        if code != 0:
            await self._remove_staging(staging)
            raise RiftUnavailable(
                f"docker cp: assembling {member.name} failed: "
                f"{result.get('stderr') or result.get('output') or f'exit {code}'}"
            )
        if recovered:
            # assemble 可能已经执行完（含 rm -rf staging），只是回执丢了：补一次清理。
            await self._remove_staging(staging)
        logger.info(
            "archive put done sandbox=%s dest=%s name=%s bytes=%d parts=%d "
            "streams=%d elapsed=%.1fs",
            self.sandbox_id,
            dest,
            member.name,
            member.size,
            len(parts),
            _CP_STREAMS,
            time.monotonic() - started,
        )
        return True

    async def _run_assemble(
        self,
        script: str,
        *,
        target: str,
        staging: str,
        size: int,
        name: str,
    ) -> tuple[int, dict[str, Any], bool]:
        """执行组装脚本，容忍"执行成功但回执丢失"的通道抖动。

        assemble 是幂等的（``cat part-* > payload; mv; rm -rf``），所以：
        1. 通道异常时先核对目标文件大小——已到位就按成功处理（回执丢了而已）；
        2. 没到位就**重试一次**组装（分片仍在 staging 里）；
        3. 仍然失败才抛错。真失败（退出码非 0）不重试，直接带 stderr 报错。
        """
        try:
            result = await self.execute({"command": script}, cwd="/")
            return int(result.get("returncode", 0) or 0), result, False
        except Exception:  # noqa: BLE001
            if await self._file_size_matches(target, size):
                logger.warning(
                    "docker cp: assemble reply lost but target verified "
                    "sandbox=%s name=%s bytes=%d",
                    self.sandbox_id,
                    name,
                    size,
                )
                return 0, {"output": "", "stderr": "", "returncode": 0}, True
        try:
            result = await self.execute({"command": script}, cwd="/")
            return int(result.get("returncode", 0) or 0), result, False
        except Exception as retry_error:  # noqa: BLE001
            raise RiftUnavailable(
                f"docker cp: assembling {name} failed: {retry_error}"
            ) from retry_error

    async def _file_size_matches(self, path: str, size: int) -> bool:
        """核对沙箱内文件大小；通道异常按"没到位"处理，交给上层重试。"""
        quoted = shlex.quote(path)
        try:
            result = await self.execute(
                {"command": f"test -f {quoted} && wc -c < {quoted}"}, cwd="/"
            )
        except Exception:  # noqa: BLE001
            return False
        # 注意 0 是假值：不能用 `or` 给缺省值，否则成功(0)会被当成失败。
        try:
            code = int(result.get("returncode", 1))
        except (TypeError, ValueError):
            return False
        if code != 0:
            return False
        try:
            return int(str(result.get("output") or "").strip()) == int(size)
        except ValueError:
            return False

    async def _remove_staging(self, staging: str) -> None:
        try:
            await self.execute(
                {"command": f"rm -rf {shlex.quote(staging)}"}, cwd="/"
            )
        except Exception:  # noqa: BLE001 - best effort
            logger.debug("staging cleanup failed for %s", staging, exc_info=True)

    def patch_pod_metadata(self, **kwargs: Any) -> None:
        return None

    def close_api(self) -> None:
        return None

    # ---- k8s_middleware update helpers -----------------------------------

    async def _full_request(self) -> SandboxRequest:
        if not self.sandbox_id:
            raise RuntimeError("sandbox is not started")
        sandbox = await self._client.get_sandbox(self.sandbox_id)
        return SandboxRequest(
            sandbox_type=self._sandbox_type_enum(),
            name=sandbox.name or self.name,
            image=sandbox.image or self.image,
            resources=sandbox.resources or self._resources,
            volume_mounts=sandbox.volume_mounts,
            port_mappings=sandbox.port_mappings,
            # 必须带上：平台的 edit 见到 image 就会按请求里的 command/entrypoint
            # 重解析 argv。漏了它们，一次 rename 就会把用户的主进程命令悄悄换成
            # 镜像默认值（Docker 的 rename 绝不改配置）。
            command=list(self.command) if self.command else None,
            entrypoint=list(self.entrypoint) if self.entrypoint is not None else None,
        )

    async def rename(self, new_name: str) -> None:
        request = await self._full_request()
        request.name = new_name
        await self._client.update(self.sandbox_id, request)
        self.name = new_name

    async def restart(self) -> None:
        if not self.sandbox_id:
            raise RuntimeError("sandbox is not started")
        await self.stop()
        await self.resume()


# --------------------------------------------------------------------------
# 删掉一个沙箱的正确顺序：**先 pause，再 delete**
# --------------------------------------------------------------------------
#
# 平台只允许删**非 Running** 的实例，否则回：
#
#     INTERNAL_SERVER_ERROR: InstanceService.delete_instance-instance`s status is
#     Running, can not delete!
#
# 所以 `docker rm` 和 `docker rm -f` 是**同一套行为**（``aio_server._remove_container``
# 的 docstring 里写着两者共用一段），走的都是
# ``PyromindSDK.cleanup()`` → ``_prepare_for_cleanup()``（只有 Running 才 pause）→
# ``_cleanup_once()``（delete，并对"delete 撞上 pause 过渡"退避重试）。
#
# 但"手里只有一个 sandbox id、没有 env 对象"的地方（watcher 的构建沙箱清扫）曾经
# 自己写了一句 ``client.delete(id)`` —— 于是**一次都没成功过**：构建沙箱的常态就是
# Running（``sleep infinity``），配额一直漏，还每停一次 daemon 刷一遍 SDK 的 [ERROR]。
#
# 下面这个函数就是同一套语义的独立版本。**任何地方要删一个沙箱都走它，别再自己写
# ``client.delete()``。**
_RUNNING_DELETE_MESSAGE_TOKENS = ("status is running", "can not delete", "cannot delete")


def is_running_delete_error(exc: BaseException) -> bool:
    """Whether ``exc`` is the platform's "it is still running, cannot delete".

    与 :meth:`PyromindSDK._is_running_delete_error` 同一判据（那是个实例方法，
    这里需要能被没有 env 对象的调用方用到）。
    """
    message = str(getattr(exc, "message", exc)).lower()
    return any(token in message for token in _RUNNING_DELETE_MESSAGE_TOKENS)


def _status_code_of(exc: BaseException) -> int:
    code = getattr(exc, "status_code", None)
    try:
        return int(code) if code is not None else 0
    except (TypeError, ValueError):
        return 0


async def stop_then_delete_sandbox(
    client: Any,
    sandbox_id: str,
    *,
    attempts: int = _CLEANUP_RETRY_ATTEMPTS,
    delay_s: float = _CLEANUP_DELETE_RETRY_DELAY_S,
) -> None:
    """Pause a running sandbox, then delete it — the only order the platform accepts.

    一路上的 ``404`` 都当"已经没了"，也就是成功。真的删不掉时把 SDK 的异常抛出去，
    由调用方决定怎么报（watcher 的清扫是 warning 后继续下一个）。
    """
    status = ""
    try:
        sandbox = await client.get_sandbox(
            sandbox_id, timeout=_CLEANUP_STATUS_TIMEOUT_S
        )
    except Exception as exc:  # noqa: BLE001 - 读不到状态不等于删不掉，往下按 Running 处理
        if _status_code_of(exc) == 404:
            return
        logger.debug(
            "cannot read the status of sandbox %s before deleting it: %s", sandbox_id, exc
        )
    else:
        status = str(getattr(sandbox, "status", "") or "").lower()

    if status and status != _CLEANUP_RUNNING_STATUS:
        # 平台允许直接删非 Running 的实例，少一次 pause 往返。
        await client.delete(sandbox_id, timeout=_CLEANUP_DELETE_TIMEOUT_S, retry=False)
        return

    try:
        await client.pause(
            sandbox_id, timeout=_CLEANUP_PAUSE_REQUEST_TIMEOUT_S, retry=False
        )
    except Exception as exc:  # noqa: BLE001 - pause 失败也试着删，让 delete 说话
        if _status_code_of(exc) == 404:
            return
        logger.debug("pause before delete failed for %s: %s", sandbox_id, exc)

    for attempt in range(1, attempts + 1):
        try:
            await client.delete(
                sandbox_id, timeout=_CLEANUP_DELETE_TIMEOUT_S, retry=False
            )
            return
        except Exception as exc:  # noqa: BLE001
            if _status_code_of(exc) == 404:
                return
            if not is_running_delete_error(exc) or attempt >= attempts:
                raise
            # pause 的状态迁移要一会儿 —— delete 会先撞上"还在 Running"。
            logger.debug(
                "delete of %s raced with the pause transition (attempt %d/%d)",
                sandbox_id,
                attempt,
                attempts,
            )
            await asyncio.sleep(delay_s)


__all__ = ["PyromindSDK", "stop_then_delete_sandbox"]
