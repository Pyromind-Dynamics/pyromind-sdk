"""
Data models for PyroMind API Client SDK

This module defines Pydantic models for request and response data structures.
"""

import json
from collections.abc import Mapping
from typing import Optional, List, Dict, Any, Literal, Union
from datetime import datetime, timedelta
from enum import Enum
from math import isfinite
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


#: Maximum serialized size of ``SandboxRequest.command`` / ``entrypoint``
#: (JSON bytes, 60KB by default; the server uses the same limit).
SANDBOX_COMMAND_MAX_BYTES = 60 * 1024


# Common Models
class APIResponse(BaseModel):
    """Base API response model"""
    success: bool
    data: Optional[Any] = None
    metadata: Optional[Dict[str, Any]] = None


class InternalIPResponse(BaseModel):
    """Normalized internal Pod IP response model."""
    id: str
    internal_ip: str


class GpuInfo(BaseModel):
    """GPU product and its availability in the current cluster."""

    name: str
    display_name: Optional[str] = None
    memory: Optional[str] = None
    disable: bool = False
    status: Optional[str] = None
    available: bool = False


class ResourceConfig(BaseModel):
    """Resource configuration model"""
    cpu: Optional[str] = None
    memory: Optional[str] = None
    gpu: Optional[str] = None  # GPU count as string (e.g., "1" for 1 GPU)
    gpu_card: Optional[str] = None  # GPU card type (e.g., "L40S", "H100")

    @field_validator('cpu', mode='before')
    @classmethod
    def validate_cpu(cls, v: Optional[Union[int, float, str]]) -> Optional[str]:
        if v is None:
            return None
        if type(v) in (int, float):
            if isinstance(v, float) and not isfinite(v):
                raise ValueError("cpu must be finite")
            return str(v)
        if isinstance(v, str):
            return v.strip() or None
        raise ValueError(f"cpu must be a number or string, got {type(v).__name__}")

    @field_validator('memory', mode='before')
    @classmethod
    def validate_memory(cls, v: Optional[Union[int, float, str]]) -> Optional[str]:
        if v is None:
            return None
        if type(v) in (int, float):
            if isinstance(v, float) and not isfinite(v):
                raise ValueError("memory must be finite")
            return f"{v}Gi"
        if isinstance(v, str):
            return v.strip() or None
        raise ValueError(f"memory must be a number or string, got {type(v).__name__}")

    @field_validator('gpu', mode='before')
    @classmethod
    def validate_gpu(cls, v: Optional[Union[int, str]]) -> Optional[str]:
        """Validate and convert gpu field, accept integer or string, convert to string"""
        if v is None:
            return None
        # If integer, convert to string
        if isinstance(v, int):
            return str(v)
        # If string, return as is
        if isinstance(v, str):
            return v.strip() if v.strip() else None
        # Other types raise error
        raise ValueError(f"gpu must be an integer or string, got {type(v).__name__}")


# Sandbox Models
class SandboxType(str, Enum):
    """Sandbox type enumeration.

    Attributes:
        OSWORLD: OSWorld sandbox with GUI desktop environment (VNC), supports
            custom system images via ``system_image_path``.
        CUSTOM: Custom sandbox (headless container). Supports file operations
            via ``read_file`` / ``write_file`` /
            ``delete_file`` endpoints; requires a user-provided container
            image via the ``image`` field.
        AGENT: Agent sandbox running on Substrate (ActorTemplate + Actor).
            Supports ``start_type`` = image / snapshot and ``snapshot_tag``.
    """
    OSWORLD = "osworld"
    CUSTOM = "custom"
    AGENT = "agent"

    @classmethod
    def from_api(cls, value: str) -> 'SandboxType':
        """Convert API value to SandboxType enum"""
        mapping = {
            'osworld': 'osworld',
            'custom': 'custom',
            'agent': 'agent',
        }
        normalized = mapping.get(value, value)
        return cls(normalized)


class SandboxStartType(str, Enum):
    """How an agent sandbox starts.

    Attributes:
        IMAGE: Start from the container image / ActorTemplate golden snapshot.
        SNAPSHOT: Start from the given ``snapshot_tag`` (the tag's template is
            reused; ``image`` is not required).
    """
    IMAGE = "image"
    SNAPSHOT = "snapshot"


class SandboxStatus(str, Enum):
    """Sandbox status enumeration"""
    CREATING = "creating"
    STARTING = "starting"
    PENDING = "pending"
    RUNNING = "running"
    STOPPED = "stopped"
    SUSPENDED = "suspended"
    ERROR = "error"


class SandboxSnapshot(BaseModel):
    """A snapshot tag of an agent sandbox.

    The middleware returns the agent tag as returned by Substrate; this model
    exposes the fields the SDK needs and keeps the rest out of the way.
    """
    name: str
    status: Optional[str] = Field(
        default=None,
        description="Durable snapshot status, e.g. SNAPSHOT_STORAGE_STATUS_COMPLETED.",
    )
    scope: Optional[str] = Field(
        default=None,
        description="Tag scope: atespace (default) or published.",
    )
    source_actor: Optional[str] = Field(
        default=None,
        description="Actor whose snapshot this tag copies.",
    )
    actor_template_uid: Optional[str] = Field(
        default=None,
        description="ActorTemplate UID the snapshot was taken under.",
    )
    created_at: Optional[datetime] = None

    @classmethod
    def from_api(cls, payload: Dict[str, Any]) -> "SandboxSnapshot":
        """Normalize a Substrate tag payload into the SDK model."""
        payload = payload or {}
        metadata = payload.get("metadata") or {}
        status = payload.get("status") or {}
        snapshot = status.get("snapshot") or {}
        durable = (
            snapshot.get("durableSnapshot")
            or snapshot.get("durable_snapshot")
            or {}
        )
        source = payload.get("sourceActor") or payload.get("source_actor") or {}
        return cls(
            name=str(metadata.get("name") or payload.get("name") or ""),
            status=durable.get("status") or None,
            scope=payload.get("scope") or None,
            source_actor=source.get("name") or None,
            actor_template_uid=(
                status.get("actorTemplateUid")
                or status.get("actor_template_uid")
                or None
            ),
            created_at=(
                metadata.get("createdAt") or metadata.get("created_at") or None
            ),
        )


class ScreenResolution(BaseModel):
    """Screen resolution model"""
    width: int
    height: int


class SandboxConfiguration(BaseModel):
    """Sandbox configuration model"""
    screen_resolution: Optional[ScreenResolution] = None
    auto_destroy: Optional[bool] = True
    vnc_password: Optional[str] = None


class VolumeMount(BaseModel):
    """Host-to-container path mount (similar to ``docker -v host:container``).

    Attributes:
        name: Optional K8s volume name (auto-generated when omitted).
        host_path: Path on the node (e.g. ``"/workspace"``).
        mount_path: Mount point inside the container (e.g. ``"/data"``).
        read_only: Mount as read-only inside the container.
    """
    name: Optional[str] = Field(
        default=None,
        min_length=1, max_length=63,
        description="K8s volume name; auto-generated if omitted.",
    )
    host_path: str = Field(
        ..., min_length=1, max_length=512,
        description="Host (node) path, e.g. '/workspace'.",
    )
    mount_path: str = Field(
        ..., min_length=1, max_length=512,
        description="Container mount path, e.g. '/data'.",
    )
    read_only: bool = Field(
        default=False,
        description="Mount as read-only inside the container.",
    )


class PortMapping(BaseModel):
    """Container port exposed via a node-port (similar to ``docker -p host:container``).

    Attributes:
        container_port: Port the container listens on (1–65535).
        host_port: Optional port exposed on the node. Defaults to
            ``container_port`` when omitted.
        name: Optional port name (used to build access URLs / K8s Service
            port name). ``None`` = auto-generated.
        protocol: ``"TCP"`` or ``"UDP"`` (default ``TCP``).
    """
    container_port: int = Field(
        ..., ge=1, le=65535,
        description="Container port to listen on.",
    )
    host_port: Optional[int] = Field(
        default=None, ge=1, le=65535,
        description="Node port exposed externally. Defaults to container_port.",
    )
    name: Optional[str] = Field(
        default=None, max_length=63,
        description="Optional port name; used to build access URLs.",
    )
    protocol: Optional[str] = Field(
        default="TCP",
        description="Protocol: 'TCP' or 'UDP'.",
    )


class SandboxRequest(BaseModel):
    """Request model for creating a sandbox.

    Attributes:
        sandbox_type: The type of sandbox to create (``OSWORLD`` or ``CUSTOM``).
        resources: CPU / memory / GPU resource limits for the sandbox pod.
        configuration: Optional GUI configuration (screen resolution, VNC password, etc.).
            Ignored for headless sandbox types (``CUSTOM``).
        name: **Required when creating.** Human-readable name shown in the
            console (up to 200 chars). ``create()`` fails fast with
            ``ValueError`` when it is missing or blank; the server would
            otherwise answer HTTP 422 (request validation). On update,
            omit it (or leave ``None``) to keep the current name — the server
            backfills it.
        system_image_path: **OSWorld only.** JuiceFS sub-path to a custom system
            image (e.g. ``"template/Ubuntu.qcow2"``). Ignored for other sandbox types;
            the server falls back to its built-in default image when ``None``.
        image: **CUSTOM (required).** Docker/OCI container image reference.
        volume_mounts: Optional hostPath mounts. Typical CUSTOM usage is
            ``VolumeMount(host_path="/workspace", mount_path="/data")`` to
            expose a node directory inside the container. When creating a
            sandbox for file operations, mount the working directory here and
            use ``mount_path`` in every ``write_file`` / ``read_file`` /
            ``delete_file`` call. The server caps the list (20 entries by
            default, configurable per deployment) and rejects more with
            HTTP 400.
        port_mappings: Optional port exposures (docker ``-p`` style). Each
            ``PortMapping(container_port=8080)`` opens that port on the node.
            Useful for CUSTOM sandboxes running HTTP / gRPC servers. The server
            caps the list (5 entries by default, configurable per deployment)
            and rejects more with HTTP 400.
        mount_public_dir: **CUSTOM only.** Set ``True`` to mount the platform's
            shared read-only directories inside the container. The directory
            list is registered by the platform (not by the client) and every
            mount is read-only under ``/public/<dir>``. ``None`` leaves the
            setting untouched, which is what you want on update calls that
            should not change it.
        env: **CUSTOM only.** Container environment variables (docker ``-e``
            style). Applied when the sandbox is created; ignored on update.
        command: **CUSTOM / AGENT.** Container command (``docker run IMG cmd``),
            overrides the image Cmd. Applied when the sandbox is created.
        entrypoint: **CUSTOM / AGENT.** Entrypoint override (``docker
            --entrypoint``); an explicit value voids the image Cmd.
    """
    sandbox_type: SandboxType
    start_type: Optional[SandboxStartType] = Field(
        default=None,
        description=(
            "AGENT only: IMAGE starts from the image / template golden "
            "snapshot; SNAPSHOT starts from ``snapshot_tag``. Omitted means "
            "IMAGE unless ``snapshot_tag`` is provided."
        ),
    )
    snapshot_tag: Optional[str] = Field(
        default=None,
        description=(
            "AGENT only: snapshot tag to clone the Actor from. Requires "
            "start_type=SNAPSHOT; command / entrypoint / env / volume_mounts "
            "cannot be combined with it."
        ),
    )
    resources: Optional[ResourceConfig] = None
    configuration: Optional[SandboxConfiguration] = None
    name: Optional[str] = Field(
        default=None,
        max_length=200,
        description=(
            "Human-readable name shown in the console (≤200 chars). "
            "**Required when creating** — ``create()`` raises ``ValueError`` if it "
            "is missing or blank, and the server rejects a missing/blank name "
            "with HTTP **422** (request validation). "
            "On update, omit it (or leave ``None``) to keep the current name."
        ),
    )
    system_image_path: Optional[str] = Field(
        default=None,
        description=(
            "OSWorld only: JuiceFS sub-path of a custom system image "
            "(e.g. 'template/Ubuntu.qcow2'). Ignored for other sandbox types."
        ),
    )
    image: Optional[str] = Field(
        default=None,
        description=(
            "CUSTOM (required): Docker/OCI container image reference. "
            "Ignored for OSWorld."
        ),
    )
    volume_mounts: Optional[List[VolumeMount]] = Field(
        default=None,
        description=(
            "Optional hostPath mounts (docker -v style). Each entry needs a "
            "host_path and a mount_path. The server caps the list — currently "
            "20 entries by default, configurable per deployment — and rejects "
            "more with HTTP 400."
        ),
    )
    port_mappings: Optional[List[PortMapping]] = Field(
        default=None,
        description=(
            "Optional port mappings (docker -p style). Each entry needs at "
            "least a container_port. The server caps the list — currently "
            "5 entries by default, configurable per deployment — and rejects "
            "more with HTTP 400."
        ),
    )
    mount_public_dir: Optional[bool] = Field(
        default=None,
        description=(
            "CUSTOM only: mount the platform's shared read-only directories "
            "under /public/<dir>. The list is platform-registered and always "
            "read-only. None leaves the current setting unchanged."
        ),
    )
    env: Optional[Dict[str, str]] = Field(
        default=None,
        description=(
            "CUSTOM only: container environment variables (docker -e style). "
            "Applied when the sandbox is created; ignored on update."
        ),
    )
    command: Optional[List[str]] = Field(
        default=None,
        description=(
            "CUSTOM / AGENT: container command (docker run IMG cmd), overrides "
            "the image Cmd. Serialized size is limited to 60KB."
        ),
    )
    entrypoint: Optional[List[str]] = Field(
        default=None,
        description=(
            "CUSTOM / AGENT: entrypoint override (docker --entrypoint). An "
            "explicit value (even an empty list) replaces the image "
            "Entrypoint and voids the image Cmd. Serialized size is limited "
            "to 60KB."
        ),
    )

    @field_validator("command", "entrypoint", mode="before")
    @classmethod
    def _validate_argv_size(cls, value, info):
        """Reject argv whose serialized form exceeds SANDBOX_COMMAND_MAX_BYTES."""
        if value is None or not isinstance(value, (list, tuple)):
            return value
        # 与真实请求体口径一致：requests/aiohttp 的 json= 序列化都用
        # ensure_ascii=True（非 ASCII 会转义成 \uXXXX），用 False 会低估报文大小。
        payload = json.dumps(
            [str(item) for item in value],
            ensure_ascii=True,
            separators=(",", ":"),
        )
        size = len(payload.encode("utf-8"))
        if size > SANDBOX_COMMAND_MAX_BYTES:
            label = info.field_name
            raise ValueError(
                f"sandbox {label} exceeds "
                f"{SANDBOX_COMMAND_MAX_BYTES // 1024}KB limit "
                f"({size} bytes; max {SANDBOX_COMMAND_MAX_BYTES})"
            )
        return value

    @field_validator("name", mode="before")
    @classmethod
    def _reject_blank_name(cls, value):
        """空白名等价于没传：与 middleware 模型层同一口径（先 strip，再判空白/长度）。"""
        if value is None or not isinstance(value, str):
            return value  # 交给类型校验报错
        text = value.strip()
        if not text:
            raise ValueError("name cannot be blank")
        return text

    def require_name_for_create(self) -> None:
        """创建路径的 ``name`` 必填校验。

        模型被 ``update()`` 复用（更新时省略 name 表示"不改名"），所以字段不能
        声明成 ``Field(...)``；必填性放在**创建入口**，提前失败，而不是让请求
        打到服务端再收 422。
        """
        if not self.name:
            raise ValueError(
                "SandboxRequest.name is required when creating a sandbox "
                "(the server rejects a missing name with HTTP 422)"
            )



class SandboxUsage(BaseModel):
    """Sandbox usage statistics"""
    cpu_percent: Optional[float] = None
    memory_used: Optional[str] = None
    storage_used: Optional[str] = None
    # Legacy fields for backward compatibility
    cpu_usage: Optional[float] = None
    memory_usage: Optional[float] = None
    gpu_usage: Optional[float] = None


class SandboxResponse(BaseModel):
    """Sandbox response model returned by the API.

    Attributes:
        id: Unique sandbox identifier (UUID).
        name: Human-readable sandbox name.
        type: Sandbox type (``OSWORLD`` or ``CUSTOM``).
        status: Current lifecycle status (e.g. ``"creating"``, ``"running"``, ``"stopped"``).
        configuration: GUI / screen configuration (``None`` for headless sandboxes).
        usage: Real-time resource usage statistics.
        created_at: ISO-8601 creation timestamp.
        updated_at: ISO-8601 last-activity timestamp.
        endpoint_url: Public API endpoint URL of the sandbox (``None`` for types without Ingress).
        web_vnc_url: Web-based VNC URL (``None`` for ``CUSTOM`` type).
        uid: Owner UID.
        endpoint: Legacy alias for ``endpoint_url``.
        screen_size: Legacy alias for ``configuration.screen_resolution``.
        last_activity: Legacy alias for ``updated_at``.
        system_image_path: **OSWorld only.** JuiceFS sub-path of the system image in use.
        image: **CUSTOM.** Docker/OCI container image reference in use.
        volume_mounts: **CUSTOM.** Active hostPath mounts (docker ``-v`` style).
        port_mappings: **CUSTOM.** Active port mappings (docker ``-p`` style).
        mount_public_dir: **CUSTOM.** Whether the platform's shared read-only
            directories are mounted under ``/public/<dir>``. ``None`` when the
            server does not report it.
    """
    id: str
    name: str
    type: SandboxType
    start_type: Optional[SandboxStartType] = Field(
        default=None,
        description="AGENT only: image start or snapshot start.",
    )
    status: str
    configuration: Optional[SandboxConfiguration] = None
    usage: Optional[SandboxUsage] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    endpoint_url: Optional[str] = None
    web_vnc_url: Optional[str] = None
    resources: Optional[ResourceConfig] = None
    uid: Optional[str] = None
    endpoint: Optional[str] = None
    screen_size: Optional[ScreenResolution] = None
    last_activity: Optional[datetime] = None
    system_image_path: Optional[str] = Field(
        default=None,
        description="OSWorld only: storage sub-path of the system image in use.",
    )
    image: Optional[str] = Field(
        default=None,
        description="CUSTOM: Docker image reference in use.",
    )
    volume_mounts: Optional[List[VolumeMount]] = Field(
        default=None,
        description="Active hostPath mounts (docker -v style).",
    )
    port_mappings: Optional[List[PortMapping]] = Field(
        default=None,
        description="Active port mappings (docker -p style).",
    )
    mount_public_dir: Optional[bool] = Field(
        default=None,
        description=(
            "CUSTOM: whether the platform's shared read-only directories are "
            "mounted under /public/<dir>."
        ),
    )
    rift_password: Optional[str] = Field(
        default=None,
        description=(
            "Per-sandbox rift data-plane password used by docker-rt to "
            "authenticate against rift-gateway. Sandbox-scoped; never the "
            "account access key."
        ),
    )
    rift_enabled: Optional[bool] = Field(
        default=None,
        description=(
            "Whether the sandbox template injects rift-client. False means a "
            "legacy sandbox: docker-rt falls back to the middleware "
            "terminal/exec-stream WebSockets for exec and cp."
        ),
    )
    fail_reason: Optional[str] = Field(
        default=None,
        description=(
            "Why the sandbox failed to start, from the platform's "
            "last_event_reason feature."
        ),
    )



class SandboxListAPIResponse(BaseModel):
    """List sandboxes API response"""
    sandboxes: List[SandboxResponse]


class SandboxPage(BaseModel):
    """Paginated sandbox list with total count."""

    sandboxes: List[SandboxResponse] = []
    total: int = 0
    page_size: int = 200
    page_num: int = 1


class ListQuery(BaseModel):
    """Common filters and pagination options for list APIs."""

    page_size: Optional[int] = Field(default=None, ge=1)
    page_num: Optional[int] = Field(default=None, ge=1)
    name: Optional[str] = None
    instance_id: Optional[str] = None
    status: Optional[str] = None

    def to_params(
        self,
        default_page_size: int = 20,
        default_page_num: int = 1,
    ) -> dict:
        params = {
            "page_size": self.page_size or default_page_size,
            "page_num": self.page_num or default_page_num,
        }
        if self.name:
            params["name"] = self.name
        if self.instance_id:
            params["instance_id"] = self.instance_id
        if self.status:
            params["status"] = self.status
        return params


def parse_pagination(
    pagination, default_page_size: int = 20, default_page_num: int = 1
):
    """Parse list pagination from the API (limit/offset) with a legacy fallback."""
    pagination = pagination or {}
    limit = pagination.get("limit") or pagination.get("pageSize")
    offset = pagination.get("offset")
    legacy_num = pagination.get("pageNum")
    page_size = int(limit) if limit else default_page_size
    if legacy_num is not None:
        page_num = int(legacy_num)
    elif limit is not None and offset is not None:
        page_num = int(offset) // page_size + 1
    else:
        page_num = default_page_num
    return page_size, page_num


class SandboxAPIResponse(BaseModel):
    """Single sandbox API response"""
    sandbox: SandboxResponse


# Action Models
class ActionStatus(str, Enum):
    """Action status enumeration"""
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class ActionParameters(BaseModel):
    """Action parameters model"""
    # Legacy fields for command execution
    command: Optional[str] = None
    working_directory: Optional[str] = None
    environment_variables: Optional[Dict[str, str]] = None
    timeout: Optional[int] = None
    # New fields for sandbox automation
    coordinates: Optional[List[int]] = None
    text: Optional[str] = None
    time: Optional[float] = None
    options: Optional[Dict[str, Any]] = None


class ActionRequest(BaseModel):
    """Action request model"""
    action: str
    parameters: Optional[ActionParameters] = None


class ActionResult(BaseModel):
    """Action result model"""
    success: bool
    message: Optional[str] = None
    screenshot: Optional[str] = None  # base64 encoded image
    coordinates: Optional[List[int]] = None
    execution_time: Optional[float] = None
    output: Optional[str] = None


class ActionResponse(BaseModel):
    """Action response model"""
    action_id: str
    action: str
    status: ActionStatus
    parameters: Optional[ActionParameters] = None
    result: Optional[ActionResult] = None
    current_state: Optional[str] = None
    timestamp: datetime

class ActionAPIResponse(BaseModel):
    """Action API response"""
    action: ActionResponse


# Exec Models
class SandboxExecRequest(BaseModel):
    """Request model for executing a shell command in a sandbox.

    The command is executed inside the sandbox's running container via the
    Kubernetes exec API.

    Attributes:
        command: Shell command to execute.  Either a ``str`` (run via
            ``/bin/sh -c``) or a ``List[str]`` argv array (e.g.
            ``["ls", "-la"]``).
        cwd: Working directory inside the container (e.g. ``"/workspace"``).
            Defaults to ``""`` which means the container's default workdir.
            Leading/trailing whitespace is stripped by the SDK before sending.
        timeout: Maximum execution time in seconds (1–600).  When ``None``
            the server applies its own default (currently 30 s).  If the
            command exceeds the timeout it is killed and ``exception_info``
            will contain a timeout message.
    """
    command: Union[str, List[str]] = Field(..., description="Shell command to execute")
    cwd: str = Field(default="", description="Working directory for command execution")
    timeout: Optional[int] = Field(default=None, ge=1, le=600, description="Execution timeout in seconds (max 600)")


class SandboxExecResponse(BaseModel):
    """Response model for shell command execution in a sandbox.

    Attributes:
        output: stdout of the command.  Empty string when
            the command produced no output or could not start.
        stderr: stderr of the command.  Empty string when
            the command produced no error output or could not start.
        returncode: Process exit code (``0`` = success).  ``-1`` means the
            server ran the command but could not determine its exit code.
            A stream that ends *without* the server reporting an exit
            (rejection, cross-account access, connection lost) raises
            :class:`~pyromind_sdk.exec_stream.SandboxExecStreamError`
            instead of returning a fabricated return code.
        exception_info: Human-readable error description when the execution
            failed at the infrastructure level (pod not found, timeout, etc.).
            Empty string on normal command execution (even when returncode ≠ 0).
        extra: Optional server-side metadata (e.g. timing information).
    """
    output: str = Field(default="", description="stdout of the command")
    stderr: str = Field(default="", description="stderr of the command")
    returncode: int = Field(default=-1, description="Process exit code (0 = success, -1 = unknown)")
    exception_info: str = Field(default="", description="Infrastructure-level error message (empty on normal exec)")
    extra: Optional[Dict[str, Any]] = Field(default=None, description="Optional server-side metadata")
    channel: Literal["rift", "middleware"] = Field(
        default="middleware",
        description=(
            "数据面通道：rift 表示经 rift-gateway；middleware 表示回退到了"
            "middleware 的 exec-stream。"
        ),
    )
    fallback_reason: str = Field(
        default="",
        description=(
            "channel=middleware 且确实发生过回退时的脱敏原因；正常路径为空。"
        ),
    )


class SandboxExecStreamChunk(BaseModel):
    """One event from a streaming sandbox command execution."""

    type: Literal["stdout", "stderr", "exit"] = Field(
        ...,
        description="Chunk type: stdout, stderr, or exit",
    )
    data: Union[str, bytes] = Field(
        default="",
        description="Output data for stdout/stderr chunks",
    )
    returncode: Optional[int] = Field(
        default=None,
        description="Process exit code on the final exit chunk",
    )
    channel: Optional[Literal["rift", "middleware"]] = Field(
        default=None,
        description="数据面通道，只在 exit 块上给出。",
    )
    fallback_reason: Optional[str] = Field(
        default=None,
        description="回退到 middleware 的脱敏原因，只在 exit 块上给出。",
    )


class BatchActionRequest(BaseModel):
    """Batch action request model"""
    actions: List[ActionRequest]


class BatchActionAPIResponse(BaseModel):
    """Batch action API response"""
    actions: List[ActionResponse]


# VNC Models
class VNCConnectionInfo(BaseModel):
    """VNC connection information"""
    host: str
    port: int
    encryption: str
    auth_type: str
    # Legacy fields for backward compatibility
    password: Optional[str] = None
    websocket_url: Optional[str] = None


class VNCResponse(BaseModel):
    """VNC response model"""
    password: Optional[str] = None
    web_vnc_url: str
    connection_info: VNCConnectionInfo
    # Legacy field for backward compatibility
    connection: Optional[VNCConnectionInfo] = None


class VncAPIResponse(BaseModel):
    """VNC API response"""
    vnc: VNCResponse


# Instance (Jupyter) Models
class JupyterRequest(BaseModel):
    """Request model for creating/updating a Jupyter instance"""
    name: Optional[str] = None
    resources: Optional[ResourceConfig] = None


class JupyterResponse(BaseModel):
    """Jupyter instance response model"""
    id: str
    name: str
    status: str
    password: Optional[str] = None
    resources: Optional[ResourceConfig] = None
    url: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    ssh_user: Optional[str] = None
    ssh_port: Optional[int] = None
    ssh_ip: Optional[str] = None
    namespace: Optional[str] = None
    uid: Optional[str] = None


class JupyterListAPIResponse(BaseModel):
    """List Jupyter instances API response"""
    instances: List[JupyterResponse]


class JupyterPage(BaseModel):
    """Paginated Jupyter list with total count."""

    instances: List[JupyterResponse] = []
    total: int = 0
    page_size: int = 20
    page_num: int = 1


class JupyterAPIResponse(BaseModel):
    """Single Jupyter instance API response"""
    instance: JupyterResponse


# Inference Models
def _normalize_startup_arg_key(key: Any) -> str:
    return str(key or "").strip()


def _normalize_startup_arg_value(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _normalize_startup_args(value: Any) -> Optional[List[str]]:
    if value is None:
        return None
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("startup_args must be a list")

    args: List[str] = []
    for item in value:
        if item is None:
            continue
        if isinstance(item, str):
            text = item.strip()
            if text:
                args.append(text)
            continue
        if isinstance(item, dict):
            if any(key in item for key in ("key", "name", "arg", "value")):
                key = _normalize_startup_arg_key(item.get("key") or item.get("name") or item.get("arg"))
                arg_value = _normalize_startup_arg_value(item.get("value"))
                if not key:
                    continue
                args.append(key)
                if arg_value is not None:
                    args.append(arg_value)
                continue
            for raw_key, raw_value in item.items():
                key = _normalize_startup_arg_key(raw_key)
                arg_value = _normalize_startup_arg_value(raw_value)
                if not key:
                    continue
                args.append(key)
                if arg_value is not None:
                    args.append(arg_value)
            continue
        raise ValueError("startup_args items must be strings or dictionaries")
    return args


class InferenceJobRequest(BaseModel):
    """
    Request model for creating an inference job
        @inf_image 从get_inf_image 获取
        @inference_framework 从get_framework获取
    """
    model_path: str
    inference_framework: Optional[str] = None
    resources: Optional[ResourceConfig] = None
    name: Optional[str] = None
    inf_image: Optional[str] = None
    model_name: Optional[str] = None
    model_length: Optional[int] = None
    startup_args: Optional[List[Union[str, Dict[str, Any]]]] = None

    @field_validator("startup_args", mode="before")
    @classmethod
    def validate_startup_args(cls, value: Any) -> Optional[List[str]]:
        return _normalize_startup_args(value)




class InferenceJobResponse(BaseModel):
    """Inference job response model"""
    id: str = Field(alias="job_id")
    name: str
    model_path: str
    inference_framework: Optional[str] = None
    image: Optional[str] = None
    status: str
    uid: Optional[str] = None
    resources: Optional[ResourceConfig] = None
    endpoint_url: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    model_name: Optional[str] = None
    model_length: Optional[int] = None
    inf_image: Optional[str] = None
    startup_args: Optional[List[str]] = None
    inf_sk: Optional[str] = None  # API key for calling the inference endpoint_url


class InferenceJobListAPIResponse(BaseModel):
    """List inference jobs API response"""
    inference_jobs: List[InferenceJobResponse] = Field(default_factory=list)
    page: Optional[int] = None
    page_size: Optional[int] = None
    total: Optional[int] = None
    has_more: Optional[bool] = None


class InferencePage(BaseModel):
    """Paginated inference list with total count."""

    jobs: List[InferenceJobResponse] = []
    total: int = 0
    page_size: int = 20
    page_num: int = 1


class InferenceJobAPIResponse(BaseModel):
    """Single inference job API response"""
    job: InferenceJobResponse


class InferenceJobCreateAPIResponse(BaseModel):
    """Create inference job API response"""
    job_id: str


# Training Models
class TrainingFramework(str, Enum):
    """Training framework enumeration"""
    verl = "verl"
    slime = "slime"


class TrainingTaskCreateRequest(BaseModel):
    """Create a task with optional out_id and metadata in workflow.execution_argos."""
    name: str
    workflow: Dict[str, Any]  # Workflow JSON structure similar to convert_workflow_to_prompt's workflow field

    @model_validator(mode="before")
    @classmethod
    def reject_top_level_out_id(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and "out_id" in data:
            raise ValueError("Pass out_id inside workflow.execution_argos.")
        return data


class WorkflowRunRequest(BaseModel):
    """Request model for running a workflow with injected primitive node values"""
    workflow_name: str
    primitive_node_map: Dict[str, Any] = {}
    execution_argos: Optional[List[Optional[Dict[str, Any]]]] = Field(
        default=None, description="Execution arguments, including optional out_id and metadata."
    )


class CreateTrainingNodeRequest(BaseModel):
    """Request model for creating a custom training node"""
    yaml_path: Optional[str] = Field(None, description="Path to YAML file (mutually exclusive with yaml_content)")
    yaml_content: Optional[str] = Field(None, description="YAML config content (mutually exclusive with yaml_path)")
    source_file_path: Optional[str] = Field(None, description="Source Python file path (required for direct mode)")
    function_name: Optional[str] = Field(None, description="Function name in source file (required for direct mode)")
    category: str = Field(default="", description="Node category")
    cover: bool = Field(default=False, description="Overwrite existing node if name conflicts")


class MoveNodeRequest(BaseModel):
    """Request model for moving a node to a new source file path"""
    node_name: str = Field(..., description="Node name to move")
    source_file_path: str = Field(..., description="New source file path")


def _parse_studio_datetime(value: Any) -> Optional[datetime]:
    """Parse Studio timestamps and treat invalid values as absent."""
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        for date_format in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
        ):
            try:
                return datetime.strptime(value, date_format)
            except ValueError:
                continue
    return None


class TrainingTaskResultError(BaseModel):
    """Historical structured error from a workflow or one of its nodes."""

    code: str
    message: Optional[str] = None
    source: Optional[str] = None
    node_code: Optional[str] = None
    reason: Optional[str] = None
    exit_code: Optional[int] = None
    occurred_at: Optional[datetime] = None

    @field_validator("occurred_at", mode="before")
    @classmethod
    def parse_occurred_at(cls, value: Any) -> Optional[datetime]:
        return _parse_studio_datetime(value)


class TrainingTaskResultErrorEntry(BaseModel):
    """Error entry shared by workflow and node results."""

    message: str
    truncated: bool


_TrainingTaskResultErrorValue = Union[
    List[TrainingTaskResultErrorEntry], TrainingTaskResultError
]


class TrainingTaskNodeParameter(BaseModel):
    """Persisted input or output with an optional size from historical responses."""

    name: str
    value: Any
    truncated: bool
    size_bytes: Optional[int] = None


class TrainingTaskNodeResult(BaseModel):
    """Persisted node result shared by task detail and single-node queries."""

    name: Optional[str] = None
    status: Optional[str] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    input: Optional[List[TrainingTaskNodeParameter]] = None
    outputs: Optional[List[TrainingTaskNodeParameter]] = None
    error: Optional[_TrainingTaskResultErrorValue] = None
    feature: Optional[Dict[str, Any]] = None

    @field_validator("started_at", "finished_at", mode="before")
    @classmethod
    def parse_result_datetime(cls, value: Any) -> Optional[datetime]:
        return _parse_studio_datetime(value)


class TrainingTaskNodeResponse(BaseModel):
    """Detail of a node addressed by its public code within a task."""

    node_code: str
    node: TrainingTaskNodeResult


class TrainingTaskNodeInfo(TrainingTaskNodeResult):
    """Task detail node result with legacy display and resource fields."""

    node_code: Optional[str] = None
    node_id: int
    task_id: int
    node_name: str
    start_at: Optional[Union[str, datetime]] = None
    end_at: Optional[Union[str, datetime]] = None
    duration: Optional[Union[str, timedelta]] = None  # Duration as string or timedelta object
    resources: Optional[ResourceConfig] = None  # Resource configuration (CPU, memory, GPU)
    amount: Optional[float] = None  # Cost amount in float
    url: Optional[str] = None
    wand_flag: Optional[str] = None
    
    @model_validator(mode='before')
    @classmethod
    def convert_resources(cls, data: Any) -> Any:
        """Convert cpu_num, cpu_memory, gpu_num fields to ResourceConfig object
        
        This validator converts the legacy resource fields (cpu_num, cpu_memory, gpu_num)
        from the API response to a ResourceConfig object in the resources field.
        """
        if not isinstance(data, dict):
            return data
        
        cpu_num = data.get("cpu_num")
        cpu_memory = data.get("cpu_memory")
        gpu_num = data.get("gpu_num")
        
        # If resources field already exists, use it
        if "resources" in data and data["resources"] is not None:
            return data
        
        # Parse GPU information: format may be "H100*4" or "4"
        gpu_count = None
        gpu_card = None
        if gpu_num and gpu_num != "-":
            gpu_str = str(gpu_num).strip()
            if "*" in gpu_str:
                parts = gpu_str.split("*")
                if len(parts) == 2:
                    gpu_card = parts[0].strip()
                    try:
                        gpu_count = int(parts[1].strip())
                    except (ValueError, IndexError):
                        gpu_count = None
            else:
                try:
                    gpu_count = int(gpu_str)
                except (ValueError, TypeError):
                    gpu_count = None
        
        # Process CPU: convert from "4c" format to string
        cpu_str = None
        if cpu_num and cpu_num != "-":
            cpu_str = str(cpu_num).replace("c", "") if "c" in str(cpu_num) else str(cpu_num)
        
        # Process memory: already in "80Gi" format
        memory_str = None
        if cpu_memory and cpu_memory != "-":
            memory_str = str(cpu_memory)
        
        # Create ResourceConfig - always create it, even if all fields are None
        # This ensures consistent behavior: resources will be an empty ResourceConfig
        # if no resource information is available, rather than None
        resources_dict = {}
        if cpu_str:
            resources_dict["cpu"] = cpu_str
        if memory_str:
            resources_dict["memory"] = memory_str
        if gpu_count is not None:
            resources_dict["gpu"] = str(gpu_count)
        if gpu_card:
            resources_dict["gpu_card"] = gpu_card
        
        # Only set resources if we have at least one valid field
        # If all fields are None or "-", set resources to None
        if cpu_str or memory_str or gpu_count is not None:
            data["resources"] = resources_dict
        # else: resources remains None (default value)
        
        return data
    
    @field_validator('amount', mode='before')
    @classmethod
    def parse_amount(cls, v):
        """Parse amount from string or number to float"""
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str):
            v = v.strip()
            if v == "" or v == "-":
                return None
            try:
                return float(v)
            except (ValueError, TypeError):
                return None
        return None
    
    @field_validator('duration', mode='before')
    @classmethod
    def parse_duration(cls, v):
        """Parse duration from string to timedelta
        
        Handles formats like:
        - "00:22:16" -> timedelta(hours=0, minutes=22, seconds=16)
        - "1day 02:30:45" -> timedelta(days=1, hours=2, minutes=30, seconds=45)
        - "2days 05:10:20" -> timedelta(days=2, hours=5, minutes=10, seconds=20)
        """
        if v is None:
            return None
        if isinstance(v, timedelta):
            return v
        if isinstance(v, str):
            v = v.strip()
            if v == "" or v == "-":
                return None
            try:
                # Parse format like "1day 02:30:45" or "2days 05:10:20"
                if "day" in v.lower():
                    # Format: "Nd HH:MM:SS" or "Ndays HH:MM:SS"
                    parts = v.split()
                    days = 0
                    time_str = ""
                    
                    for part in parts:
                        part_lower = part.lower()
                        if "day" in part_lower:
                            # Extract number from "1day" or "2days"
                            import re
                            match = re.search(r'(\d+)', part)
                            if match:
                                days = int(match.group(1))
                        elif ":" in part:
                            time_str = part
                    
                    if time_str:
                        # Parse HH:MM:SS
                        time_parts = time_str.split(":")
                        if len(time_parts) == 3:
                            hours = int(time_parts[0])
                            minutes = int(time_parts[1])
                            seconds = int(time_parts[2])
                            return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
                    elif days > 0:
                        return timedelta(days=days)
                
                # Parse format like "HH:MM:SS" or "MM:SS"
                elif ":" in v:
                    time_parts = v.split(":")
                    if len(time_parts) == 3:
                        # HH:MM:SS
                        hours = int(time_parts[0])
                        minutes = int(time_parts[1])
                        seconds = int(time_parts[2])
                        return timedelta(hours=hours, minutes=minutes, seconds=seconds)
                    elif len(time_parts) == 2:
                        # MM:SS
                        minutes = int(time_parts[0])
                        seconds = int(time_parts[1])
                        return timedelta(minutes=minutes, seconds=seconds)
                
                # Try to parse as seconds (integer string)
                try:
                    seconds = float(v)
                    return timedelta(seconds=seconds)
                except ValueError:
                    return None
            except (ValueError, TypeError, IndexError):
                return None
        return None
    
    @field_validator('start_at', 'end_at', mode='before')
    @classmethod
    def parse_datetime(cls, value: Any) -> Optional[datetime]:
        return _parse_studio_datetime(value)
    


class TrainingTaskCreateResponse(BaseModel):
    """Training task create response model"""
    task_id: str
    name: str
    status: str  # Using task status from backend
    metrics: Optional[Dict[str, Any]] = None  # Training metrics
    nodes: Optional[List[TrainingTaskNodeInfo]] = None  # List of nodes in this task
    created_at: Optional[Union[str, datetime]] = None
    started_at: Optional[Union[str, datetime]] = None


class TrainingTaskResponse(BaseModel):
    """Training task response model"""
    task_id: str
    name: str
    status: str  # Using task status from backend
    metrics: Optional[Dict[str, Any]] = None  # Training metrics
    nodes: Optional[List[TrainingTaskNodeInfo]] = None  # List of nodes in this task
    created_at: Optional[Union[str, datetime]] = None
    started_at: Optional[Union[str, datetime]] = None
    completed_at: Optional[Union[str, datetime]] = None
    finished_at: Optional[datetime] = None
    expires_at: Optional[Union[str, datetime]] = None
    error_message: Optional[str] = None
    user_id: Optional[str] = None
    workflow_name: Optional[str] = None
    execution_mode: Optional[str] = None
    out_id: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    error: Optional[_TrainingTaskResultErrorValue] = None
    
    @field_validator(
        "created_at", "started_at", "completed_at", "finished_at", "expires_at",
        mode="before",
    )
    @classmethod
    def parse_datetime(cls, value: Any) -> Optional[datetime]:
        return _parse_studio_datetime(value)


class TrainingTaskSummary(BaseModel):
    """Task returned by an external-ID lookup."""

    task_id: str
    out_id: str
    name: Optional[str]
    status: Optional[str]


class TrainingTaskPage(BaseModel):
    """One page of tasks ordered by descending task ID."""

    items: List[TrainingTaskSummary]
    next_cursor: Optional[str] = None


class TrainingTaskListAPIResponse(BaseModel):
    """List training jobs API response"""
    tasks: List[TrainingTaskResponse]


class TrainingTaskAPIResponse(BaseModel):
    """Single training job API response"""
    job: TrainingTaskResponse


# EchoMind Models
class ApiMode(str, Enum):
    """API mode enumeration for EchoMind"""
    OPENAI = "openai"
    GEMINI = "gemini"
    ANTHROPIC = "anthropic"


class ExecutionMode(str, Enum):
    """Execution mode enumeration for EchoMind"""
    MANUAL = "manual"
    AUTOMATIC = "automatic"


class EchoMindJobRequest(BaseModel):
    """Request model for creating/updating an EchoMind instance"""
    name: str
    api_url: str
    api_mode: str = Field(
        default="openai",
        description=f"API mode, must be one of: {', '.join(m.value for m in ApiMode)}"
    )
    origin_model: str
    access_key: str
    training_model: str
    training_batch_size: int
    trajectory_buffer_size: int
    time_per_round: float
    training_round: int
    training_save_path: str
    resources: Optional[ResourceConfig] = None
    execution_mode: str = Field(
        default="manual",
        description=f"Execution mode, must be one of: {', '.join(m.value for m in ExecutionMode)}"
    )
    custom_runtime_script_path: Optional[str] = None   ## 自定义脚本地址

    @field_validator('api_mode', mode='before')
    @classmethod
    def validate_api_mode(cls, v: str) -> str:
        """Validate and normalize api_mode field"""
        if v is None:
            raise ValueError("api_mode is required")
        
        # Normalize to lowercase
        v_lower = v.lower().strip() if isinstance(v, str) else str(v).lower().strip()
        
        # Map common variations to valid values
        mode_mapping = {
            'openai': 'openai',
            'gemini': 'gemini',
            'anthropic': 'anthropic',
        }
        
        normalized = mode_mapping.get(v_lower, v_lower)
        
        valid_modes = ['openai', 'gemini', 'anthropic']
        if normalized not in valid_modes:
            raise ValueError(f"api_mode must be one of {valid_modes}, got: {v}")
        
        return normalized


class EchoMindJobResponse(BaseModel):
    """EchoMind instance response model"""
    job_id: str
    name: Optional[str] = None
    status: str
    api_url: Optional[str] = None
    api_mode: Optional[str] = None
    origin_model: Optional[str] = None
    access_key: Optional[str] = None
    training_model: Optional[str] = None
    training_batch_size: Optional[str] = None
    trajectory_buffer_size: Optional[str] = None
    time_per_round: Optional[str] = None
    training_round: Optional[str] = None
    training_save_path: Optional[str] = None
    secret_key: Optional[str] = None
    resources: Optional[ResourceConfig] = None
    created_at: Optional[Union[str, datetime]] = None
    execution_mode: str = None
    custom_runtime_script_path: Optional[str] = None   ## 自定义脚本地址


class EchoMindJobListAPIResponse(BaseModel):
    """List EchoMind instances API response"""
    echomind_jobs: List[EchoMindJobResponse] = Field(default_factory=list)
    pagination: Optional[Dict[str, Any]] = None


class EchoMindPage(BaseModel):
    """Paginated EchoMind list with total count."""

    jobs: List[EchoMindJobResponse] = []
    total: int = 0
    page_size: int = 20
    page_num: int = 1


class EchoMindJobAPIResponse(BaseModel):
    """Single EchoMind instance API response"""
    job: EchoMindJobResponse


class EchoMindJobCreateAPIResponse(BaseModel):
    """Create EchoMind instance API response"""
    job_id: str


class AvatarInfo(BaseModel):
    """Avatar information model"""
    filename: Optional[str] = None
    object_path: Optional[str] = None
    size_mb: Optional[float] = None
    etag: Optional[str] = None
    version_id: Optional[str] = None
    url: Optional[str] = None


class ProfileUserInfo(BaseModel):
    """Profile user information model"""
    avatar_info: Optional[AvatarInfo] = None
    avatar_url: Optional[str] = None
    email: Optional[str] = None
    full_phone_num: Optional[str] = None
    username: Optional[str] = None
    uid: Optional[Union[str, int]] = None
    group_id: Optional[int] = None
    user_tier: Optional[str] = None
    credit_amount: Optional[Union[int, float, str]] = None
    cash_balance: Optional[str] = None
    available_credit: Optional[str] = None
    currency: Optional[str] = None
    account_restricted: Optional[bool] = None


class ProfileUserInfoResponse(BaseModel):
    """Profile user info response model"""
    model_config = ConfigDict(populate_by_name=True)

    is_logged_in: bool = Field(alias="isLoggedIn")
    user: ProfileUserInfo


class ProfileAccessKeyResponse(BaseModel):
    """Profile access key response model"""
    access_key: str = Field(alias="accessKey")


class ProfileStorageInfoResponse(BaseModel):
    """Profile storage info response model.

    Newer deployments mask the credential fields (``credentials_masked``) and
    report the workspace bucket as ``bucket_name`` instead of ``uid``. Both are
    modelled: the bucket is what the build needs, and a masked credential is not
    a credential — callers must fall back to the environment.
    """
    access_key: str
    secret_key: Optional[str] = None
    url: Optional[str] = None
    uid: Optional[Union[str, int]] = None
    bucket_name: Optional[str] = None
    credentials_masked: bool = False


class ProfileUserClustersResponse(BaseModel):
    """Cluster codes enabled for the authenticated user."""

    clusters: List[str] = Field(default_factory=list)


class UserPubKeyRequest(BaseModel):
    """User public key request model"""
    name: Optional[str] = None
    key: Optional[str] = None
    id: Optional[int] = None


class UserPubKey(BaseModel):
    """User public key model"""
    id: Optional[int] = None
    user_id: Optional[int] = None
    pub_key: Optional[str] = None
    name: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    feature: Optional[Union[str, Dict[str, Any]]] = None
    is_deleted: Optional[int] = None
    version: Optional[int] = None
    key_type: Optional[str] = None


class UserPubKeyListResponse(BaseModel):
    """User public key list response model"""
    keys: List[UserPubKey] = Field(default_factory=list)





class TransferRequest(BaseModel):
    """Request model for a cross-cluster file transfer."""

    source_path: str = Field(
        ...,
        description="File or directory path under /workspace on the source cluster.",
    )
    target_cluster: str = Field(..., description="Destination cluster code.")
    target_path: str = Field(
        ...,
        description=(
            "Destination directory under /workspace; for a single file, a full "
            "target file path without a trailing slash is accepted when its "
            "basename matches the source."
        ),
    )
    overwrite: Literal["skip", "overwrite"] = Field(
        default="skip",
        description="Conflict policy for same-name files.",
    )


class TransferLocation(BaseModel):
    """Source or destination location returned for a transfer task."""

    cluster: Optional[str] = None
    path: Optional[str] = None


class TransferTask(BaseModel):
    """Cross-cluster transfer task returned by the API."""

    transfer_task_id: Optional[str] = None
    id: Optional[int] = None
    path: Optional[str] = None
    size: int = 0
    ui_status: Optional[str] = None
    ui_status_key: Optional[str] = None
    status: Optional[str] = None
    stage: Optional[str] = None
    progress: Optional[int] = None
    source: Optional[TransferLocation] = None
    target: Optional[TransferLocation] = None
    error: Optional[str] = None
    created_at: Optional[str] = None
    finished_at: Optional[str] = None


class TransferCreateResponse(BaseModel):
    """Response returned after a transfer task is queued."""

    transfer_task_id: str
    id: int
    status: str


class TransferActionResponse(BaseModel):
    """Response returned after cancelling or deleting a transfer task."""

    transfer_task_id: str
    status: Optional[str] = None
    deleted: Optional[bool] = None


class TransferPage(BaseModel):
    """One page of cross-cluster transfer tasks."""

    tasks: List[TransferTask] = Field(default_factory=list)
    total: int = 0
    page_number: int = 1
    page_size: int = 20


class TransferListQuery(BaseModel):
    """Filters for the cross-cluster transfer list endpoint."""

    page_number: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)
    status: Optional[str] = None

    def to_params(self) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "page_number": self.page_number,
            "page_size": self.page_size,
        }
        if self.status:
            params["status"] = self.status
        return params


class TransferClearResponse(BaseModel):
    """Response returned after clearing finished transfer tasks."""

    deleted: int = 0


class FileShareRequest(BaseModel):
    """Request model for sharing a workspace file or directory with a user."""

    source_path: str = Field(
        ...,
        min_length=1,
        max_length=1024,
        description="File or directory path under /workspace on the selected cluster.",
    )
    target_user_input: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=320,
        description="Recipient UID or email address.",
    )
    target_user_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Recipient user ID (alternative to target_user_input).",
    )

    @model_validator(mode="after")
    def validate_recipient(self) -> "FileShareRequest":
        if bool(self.target_user_input) == (self.target_user_id is not None):
            raise ValueError(
                "provide exactly one of target_user_input or target_user_id"
            )
        return self


class FileShareLocation(BaseModel):
    """Source or destination location for a same-cluster share."""

    cluster: Optional[str] = None
    path: Optional[str] = None


class FileShareStatus(str, Enum):
    """Raw lifecycle status returned by the file-share API."""

    PENDING_CONFIRMATION = "pending_confirmation"
    QUEUED = "queued"
    ACCEPTED = "accepted"
    CLONING = "cloning"
    SUCCESS = "success"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    FAILED = "failed"


_FILE_SHARE_STATUS_PRESENTATION = {
    "sent": {
        "pending_confirmation": ("pending", "Pending", "待接受"),
        "queued": ("sharing", "Sharing", "分享中"),
        "accepted": ("sharing", "Sharing", "分享中"),
        "cloning": ("sharing", "Sharing", "分享中"),
        "success": ("completed", "Completed", "分享完成"),
        "rejected": ("rejected", "Rejected", "对方已拒绝"),
        "cancelled": ("cancelled", "Cancelled", "已取消"),
        "expired": ("failed", "Failed", "分享失败"),
        "failed": ("failed", "Failed", "分享失败"),
    },
    "received": {
        "queued": ("accepted", "Accepted", "已接受"),
        "accepted": ("sharing", "Sharing", "分享中"),
        "cloning": ("sharing", "Sharing", "分享中"),
        "success": ("completed", "Completed", "分享完成"),
        "failed": ("failed", "Failed", "分享失败"),
    },
}
_FILE_SHARE_TERMINAL_STATUSES = frozenset(
    {"success", "rejected", "expired", "cancelled", "failed"}
)


def _normalize_workspace_display_path(path: Optional[str]) -> str:
    """Format a share path the same way the Console task table does."""
    parts = [part for part in str(path or "").replace("\\", "/").split("/") if part]
    if not parts:
        return "-"
    if parts[0] == "workspace":
        return "/" + "/".join(parts)
    return "/workspace/" + "/".join(parts)


def _format_file_share_size(size_bytes: Optional[int]) -> str:
    """Format bytes like the Console storage task table."""
    if size_bytes is None:
        return "-"
    if size_bytes == 0:
        return "0 Bytes"
    units = ("Bytes", "KB", "MB", "GB", "TB", "PB")
    unit_index = 0
    value = float(size_bytes)
    while value >= 1024 and unit_index < len(units) - 1:
        value /= 1024
        unit_index += 1
    rounded = round(value, 2)
    text = str(int(rounded)) if rounded.is_integer() else str(rounded)
    return f"{text} {units[unit_index]}"


class FileShareTaskDisplay(BaseModel):
    """Presentation-ready values matching the Console Shared/Accepted tables.

    The raw :class:`FileShareTask` remains unchanged; this view only normalizes
    the values and labels that the Console derives for display.
    """

    biz_no: Optional[str] = None
    direction: Optional[Literal["sent", "received"]] = None
    source_kind: Optional[Literal["file", "directory"]] = None
    shared_path: str = "-"
    item_name: str = "-"
    save_location: str = "-"
    counterparty_primary: str = "-"
    counterparty_secondary: Optional[str] = None
    size_bytes: Optional[int] = None
    size_display: str = "-"
    status: Optional[str] = None
    status_key: str = "unknown"
    status_label: str = "-"
    created_at: Optional[str] = None
    accepted_at: Optional[str] = None
    finished_at: Optional[str] = None
    can_cancel: bool = False
    can_delete: bool = False


class FileShareTask(BaseModel):
    """Same-cluster file-share task; status is the raw backend lifecycle value."""

    biz_no: Optional[str] = None
    direction: Optional[Literal["sent", "received"]] = None
    counterparty_user_id: Optional[int] = None
    counterparty_uid: Optional[str] = None
    counterparty_email: Optional[str] = None
    source_kind: Optional[Literal["file", "directory"]] = None
    source: Optional[FileShareLocation] = None
    target: Optional[FileShareLocation] = None
    status: Optional[str] = None
    transfer_env: Optional[str] = None
    result_code: Optional[str] = None
    error_code: Optional[str] = None
    target_user_input: Optional[str] = None
    confirmation_required: bool = False
    can_cancel: bool = False
    accepted_at: Optional[str] = None
    file_count: Optional[int] = None
    dir_count: Optional[int] = None
    size_bytes: Optional[int] = None
    error: Optional[str] = None
    created_at: Optional[str] = None
    finished_at: Optional[str] = None

    def to_display(self, locale: str = "en") -> FileShareTaskDisplay:
        """Return a table view aligned with the Console file-share task list.

        ``status`` and all source fields on this model retain their raw backend
        values. Use this adapter when rendering the Shared or Accepted task
        table; ``locale`` accepts Chinese (``zh``/``zh-CN``) or English.
        """
        direction = self.direction or "sent"
        raw_status = str(self.status or "")
        status_values = _FILE_SHARE_STATUS_PRESENTATION.get(direction, {})
        status_info = status_values.get(raw_status)
        if status_info is None:
            status_key, status_label = "unknown", raw_status or "-"
        else:
            status_key, english_label, chinese_label = status_info
            status_label = (
                chinese_label if locale.lower().replace("_", "-").startswith("zh")
                else english_label
            )

        source_path = self.source.path if self.source else None
        normalized_source = _normalize_workspace_display_path(source_path)
        source_parts = [
            part
            for part in str(source_path or "").replace("\\", "/").split("/")
            if part
        ]
        item_name = source_parts[-1] if source_parts else "-"

        target_path = self.target.path if self.target else None
        normalized_target = _normalize_workspace_display_path(target_path)
        if normalized_target == "-":
            save_location = "-"
        elif normalized_target == "/workspace":
            save_location = "/workspace"
        else:
            save_location = normalized_target.rsplit("/", 1)[0] or "/workspace"

        email = self.counterparty_email
        entered_value = str(self.target_user_input or "")
        if self.direction == "sent" and "@" in entered_value:
            email = email or entered_value
        uid = self.counterparty_uid
        if (
            not uid
            and self.direction == "sent"
            and entered_value
            and "@" not in entered_value
        ):
            uid = entered_value
        primary = f"UID {uid}" if uid else (email or "-")
        secondary = email if uid and email else None

        return FileShareTaskDisplay(
            biz_no=self.biz_no,
            direction=self.direction,
            source_kind=self.source_kind,
            shared_path=normalized_source,
            item_name=item_name,
            save_location=save_location,
            counterparty_primary=primary,
            counterparty_secondary=secondary,
            size_bytes=self.size_bytes,
            size_display=_format_file_share_size(self.size_bytes),
            status=self.status,
            status_key=status_key,
            status_label=status_label,
            created_at=self.created_at,
            accepted_at=self.accepted_at,
            finished_at=self.finished_at,
            can_cancel=self.can_cancel,
            can_delete=raw_status in _FILE_SHARE_TERMINAL_STATUSES,
        )


class FileShareCreateResponse(BaseModel):
    """Response returned after a share invitation is created."""

    biz_no: str
    status: str
    notification_sent: Optional[bool] = None
    task: Optional[FileShareTask] = None


class FileShareListQuery(BaseModel):
    """Filters and pagination for sent or received share tasks."""

    direction: Literal["sent", "received"] = "sent"
    page_number: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)
    transfer_env: Optional[str] = None

    def to_params(self) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "direction": self.direction,
            "page_number": self.page_number,
            "page_size": self.page_size,
        }
        if self.transfer_env:
            params["transfer_env"] = self.transfer_env
        return params


class FileSharePage(BaseModel):
    """One page of file share tasks."""

    tasks: List[FileShareTask] = Field(default_factory=list)
    total: int = 0
    page_number: int = 1
    page_size: int = 20


class FileShareDeleteFailure(BaseModel):
    """One share task that could not be hidden from the current user's list."""

    biz_no: str
    error_code: Optional[str] = None


class FileShareDeleteResponse(BaseModel):
    """Result of hiding terminal share tasks from the current user's list."""

    deleted: int = 0
    failed: List[FileShareDeleteFailure] = Field(default_factory=list)


class TrainingTaskEventType(str, Enum):
    """Training task event type enumeration"""
    TRAINING_TASK_STATUS_CHANGED = "training_task_status_changed"
    TRAINING_NODE_STATUS_CHANGED = "training_node_status_changed"



class StudioTaskStatus(str, Enum):
    NEW = ("new", 1)
    PENDING = ("Pending", 10)                   ## Pending 表示提交成功待启动
    RUNNING = ("Running", 100)
    FAILED = ("Failed", 1000, True)
    SUCCEEDED = ("Succeeded", 1000, True)
    ERROR = ("Error", 1000, True)
    TERMINATED = ("Terminated", 1000, True)     ## 手工终止

    def __new__(cls, value: str, level: int, is_end: bool = False):
        obj = str.__new__(cls, value)  # 因为继承了 str，要这样构造
        obj._value_ = value
        obj.is_end = is_end
        obj.level = level   ## level只能从小的值更新到大的值
        return obj
