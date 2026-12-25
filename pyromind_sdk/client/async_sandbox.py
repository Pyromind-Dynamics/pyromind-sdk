"""
Async SandBoxes API Client

This module provides an async client for managing sandboxes via the PyroMind API.
"""

import asyncio
import os
from urllib.parse import quote
from contextlib import asynccontextmanager
from typing import (
    AsyncIterator,
    Dict,
    IO,
    List,
    Optional,
    Sequence,
    Union,
    Any,
)
import aiohttp

from .async_base import PyroMindAsyncAPIError, PyroMindAsyncClient
from .models import (
    SandboxRequest,
    SandboxResponse,
    SandboxPage,
    SandboxSnapshot,
    ListQuery,
    parse_pagination,
    InternalIPResponse,
    ActionRequest,
    ActionResponse,
    BatchActionRequest,
    VNCResponse,
    SandboxExecResponse,
    SandboxExecStreamChunk,
)
from ..rift.config import load_rift_config
from ..rift.exec_stream import (
    RiftExecAuthRejected,
    RiftExecUnavailable,
    async_iter_rift_exec,
    describe_rift_target_failure,
)
from ..rift.files import (
    async_delete_file_via_rift,
    async_read_file_via_rift,
    async_write_file_via_rift,
    format_rift_file_error,
)

_DEFAULT_CREATE_TIMEOUT_S = 300
_DEFAULT_CREATE_CONCURRENCY_LIMIT = 128
# Server-side cap of GET /sandboxes/internal_ips (see list_aux's[:200] rule).
_INTERNAL_IPS_BATCH_SIZE = 200


def _decode_exec_stream_data(data: Union[str, bytes]) -> str:
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)

def _sandbox_is_gone(exc: BaseException) -> bool:
    """上传失败时判断"是不是沙箱/ Pod 已经不在了"。

    沙箱没了的时候**不要**再去调 abort —— 残片随沙箱一起消失，abort 只会再打一次
    404/500 到服务端日志（2026-10-14 线上就是这种噪音）。
    """
    text = str(exc).lower()
    return any(
        s in text
        for s in (
            "no running pod",
            "sandbox is gone",
            "sandbox not found",
            "gone away",
            "invalid response status",
            "404",
        )
    )



class AsyncSandboxClient(PyroMindAsyncClient):
    """
    Async client for managing sandboxes

    Provides async methods for creating, listing, getting, deleting sandboxes,
    executing actions, and managing VNC connections.
    """

    def __init__(
        self,
        *args: Any,
        create_timeout: Optional[int] = None,
        create_concurrency_limit: Optional[int] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.create_timeout = (
            _DEFAULT_CREATE_TIMEOUT_S
            if create_timeout is None
            else max(1, int(create_timeout))
        )
        self.create_concurrency_limit = (
            _DEFAULT_CREATE_CONCURRENCY_LIMIT
            if create_concurrency_limit is None
            else max(0, int(create_concurrency_limit))
        )
        self._create_semaphore: Optional[asyncio.Semaphore] = None
        # sandbox_id -> SandboxResponse；只为取 rift_enabled/rift_password，
        # 鉴权失败时作废重取。
        self._rift_detail_cache: Dict[str, SandboxResponse] = {}

    async def _rift_exec_target(
        self, sandbox_id: str, rift_gateway: str
    ) -> tuple[Optional[tuple[Any, str]], str]:
        """解析 rift 执行目标；返回 ``((cfg, password), "")`` 或 ``(None, reason)``。"""
        if not rift_gateway:
            return None, "gateway_not_configured"
        try:
            detail = self._rift_detail_cache.get(sandbox_id)
            if detail is None:
                detail = await self.get_sandbox(sandbox_id)
                self._rift_detail_cache[sandbox_id] = detail
        except Exception as exc:  # noqa: BLE001 - 交回上层统一报错
            return (
                None,
                f"credential_lookup_failed: {type(exc).__name__}: {exc}",
            )
        if getattr(detail, "rift_enabled", None) is False:
            return None, "legacy_sandbox"
        password = str(getattr(detail, "rift_password", "") or "").strip()
        if not password:
            return None, "no_rift_credential"
        cfg = load_rift_config(rift_gateway, use_env_override=False)
        if not cfg.gateway:
            return None, "gateway_not_configured"
        return (cfg, password), ""

    @asynccontextmanager
    async def _create_slot(self):
        """Bound concurrent create requests when a positive limit is configured."""
        if self.create_concurrency_limit <= 0:
            yield
            return
        if self._create_semaphore is None:
            self._create_semaphore = asyncio.Semaphore(
                self.create_concurrency_limit
            )
        async with self._create_semaphore:
            yield

    def _convert_sandbox_data(self, sandbox_data: dict, default_id: str = "") -> dict:
        """
        Convert API response format to SDK format.

        Args:
            sandbox_data: Sandbox data from API
            default_id: Default ID to use if not found in sandbox_data

        Returns:
            Converted sandbox data dict
        """
        if not isinstance(sandbox_data, dict):
            return sandbox_data

        sandbox_id_value = sandbox_data.get("sandbox_id") or sandbox_data.get("id") or default_id
        converted_sandbox = {
            "id": sandbox_id_value,
            "name": sandbox_data.get("name") or sandbox_id_value,
            "type": (
                sandbox_data.get("sandbox_type")
                or sandbox_data.get("type")
                or "custom"
            ),
            "status": sandbox_data.get("status") or "",
            "configuration": sandbox_data.get("configuration"),
            "usage": sandbox_data.get("usage"),
            "created_at": sandbox_data.get("created_at"),
            "updated_at": sandbox_data.get("updated_at") or sandbox_data.get("last_activity"),
            "endpoint_url": sandbox_data.get("endpoint") or sandbox_data.get("endpoint_url"),
            "web_vnc_url": sandbox_data.get("web_vnc_url"),
            "system_image_path": sandbox_data.get("system_image_path"),
            "image": sandbox_data.get("image"),
            "resources": sandbox_data.get("resources"),
            "volume_mounts": sandbox_data.get("volume_mounts"),
            "port_mappings": sandbox_data.get("port_mappings"),
            "uid": sandbox_data.get("uid"),
            "mount_public_dir": sandbox_data.get("mount_public_dir"),
            "start_type": sandbox_data.get("start_type"),
            "rift_password": sandbox_data.get("rift_password"),
            "rift_enabled": sandbox_data.get("rift_enabled"),
            "fail_reason": sandbox_data.get("fail_reason")
            or sandbox_data.get("failure_reason"),
        }

        if "screen_size" in sandbox_data and sandbox_data["screen_size"]:
            if converted_sandbox.get("configuration") is None:
                converted_sandbox["configuration"] = {}
            converted_sandbox["configuration"]["screen_resolution"] = sandbox_data["screen_size"]

        converted_sandbox = {
            k: v for k, v in converted_sandbox.items()
            if v is not None or k in ["id", "name", "type", "status"]
        }
        return converted_sandbox

    async def list(
        self,
        query: Optional[ListQuery] = None,
    ) -> List[SandboxResponse]:
        """
        List sandboxes (async).

        Without arguments, this method pages through all results automatically.
        Pass ``page_size`` / ``page_num`` to fetch one page only.

        Returns:
            List of SandboxResponse objects
        """
        query = query or ListQuery()
        sandboxes: List[SandboxResponse] = []
        current_page = 1
        page_size = query.page_size or 200
        while True:
            page = await self.list_page(
                query.model_copy(update={"page_size": page_size, "page_num": current_page})
            )
            sandboxes.extend(page.sandboxes)
            if not page.sandboxes or current_page * page_size >= page.total:
                break
            current_page += 1
        return sandboxes

    async def list_page(
        self,
        query: Optional[ListQuery] = None,
    ) -> SandboxPage:
        """Fetch one page of sandboxes with the total count (async)."""
        query = query or ListQuery()
        params = query.to_params(default_page_size=200)
        response = await self.get("/sandboxes", params=params)
        data = self._extract_data(response)

        if isinstance(data, dict) and "sandboxes" in data:
            sandboxes_data = data["sandboxes"]
        elif isinstance(data, dict) and "pagination" in data:
            sandboxes_data = data.get("sandboxes", [])
        elif isinstance(data, list):
            sandboxes_data = data
        else:
            sandboxes_data = []

        pagination = data.get("pagination") if isinstance(data, dict) else {}
        pagination = pagination if isinstance(pagination, dict) else {}
        total = int(pagination.get("total") or len(sandboxes_data) or 0)

        converted_sandboxes = []
        for sandbox in sandboxes_data if isinstance(sandboxes_data, list) else []:
            if isinstance(sandbox, dict):
                converted_sandbox = self._convert_sandbox_data(sandbox)
                converted_sandboxes.append(SandboxResponse(**converted_sandbox))

        page_size, page_num = parse_pagination(
            pagination, query.page_size or 200, query.page_num or 1
        )
        return SandboxPage(
            sandboxes=converted_sandboxes,
            total=total,
            page_size=page_size,
            page_num=page_num,
        )

    async def create(
        self,
        request: SandboxRequest,
        *,
        timeout: Optional[int] = None,
    ) -> SandboxResponse:
        """
        Create a new sandbox (async)

        Args:
            request: SandboxCreateRequest with sandbox configuration
            timeout: Optional create-specific timeout in seconds. The server
                may commit the create before a response is sent, so POST create
                requests are deliberately never retried automatically.

        Returns:
            SandboxResponse object

        Raises:
            ValueError: When ``request.name`` is missing or blank — the server
                requires a name on create (HTTP 422 request validation).
                Failing here avoids a pointless round-trip.
        """
        request.require_name_for_create()
        effective_timeout = self.create_timeout if timeout is None else timeout
        async with self._create_slot():
            response = await self.post(
                "/sandboxes",
                json_data=request.model_dump(exclude_none=True),
                retry=False,
                timeout=effective_timeout,
            )
        data = self._extract_data(response)

        if isinstance(data, dict):
            data = self._convert_sandbox_data(data)

        return SandboxResponse(**data)

    async def get_sandbox(
        self,
        sandbox_id: str,
        *,
        timeout: Optional[float] = None,
        retry: bool = True,
    ) -> SandboxResponse:
        """
        Get a specific sandbox by ID (async)

        Args:
            sandbox_id: ID of the sandbox to retrieve
            timeout: Optional per-request timeout in seconds.
            retry: Whether transient transport failures may be retried.

        Returns:
            SandboxResponse object
        """
        kwargs = {"retry": retry}
        if timeout is not None:
            kwargs["timeout"] = timeout
        response = await self.get(f"/sandboxes/{sandbox_id}", **kwargs)
        data = self._extract_data(response)

        if isinstance(data, dict):
            data = self._convert_sandbox_data(data, sandbox_id)

        return SandboxResponse(**data)

    async def get_internal_ip(self, sandbox_id: str) -> InternalIPResponse:
        """
        Get the internal Pod IP of a sandbox (async).

        Agent sandboxes have no Pod IP; the server answers
        ``SANDBOX_IP_NOT_FOUND``.

        Args:
            sandbox_id: ID of the sandbox to inspect

        Returns:
            InternalIPResponse containing the normalized resource ID and IP
        """
        response = await self.get(f"/sandboxes/{sandbox_id}/internal_ip")
        data = self._extract_data(response)
        normalized = {
            "id": data.get("sandbox_id") or data.get("id") or sandbox_id,
            "internal_ip": data.get("internal_ip"),
        }
        return InternalIPResponse(**normalized)

    async def get_internal_ips(self, sandbox_ids: Sequence[str]) -> Dict[str, str]:
        """
        Batch internal IP lookup for several sandboxes (async).

        One request per 200 sandboxes instead of one request per sandbox. Only
        sandboxes the caller owns and that are currently running are returned,
        so a missing key means "not yours", "not running", "no IP yet", or an
        agent sandbox (agent type has no Pod IP).

        Args:
            sandbox_ids: sandbox IDs to look up

        Returns:
            Mapping of ``sandbox_id -> internal_ip``; unresolved IDs are absent.
        """
        wanted = [str(sid).strip() for sid in sandbox_ids]
        wanted = [sid for sid in wanted if sid]
        if not wanted:
            return {}

        resolved: Dict[str, str] = {}
        for start in range(0, len(wanted), _INTERNAL_IPS_BATCH_SIZE):
            batch = wanted[start:start + _INTERNAL_IPS_BATCH_SIZE]
            response = await self.get(
                "/sandboxes/internal_ips", params={"codes": ",".join(batch)}
            )
            data = self._extract_data(response)
            mapping = data.get("internal_ips") if isinstance(data, dict) else None
            if not isinstance(mapping, dict):
                continue
            for sandbox_id, internal_ip in mapping.items():
                if internal_ip:
                    resolved[str(sandbox_id)] = str(internal_ip)
        return resolved

    async def wait_for_sandbox_status(
        self,
        sandbox_id: str,
        target_status: str,
        timeout: int = 300,
        check_interval: int = 3,
        intermediate_statuses: Optional[List[str]] = None,
    ) -> bool:
        """
        Poll sandbox status until it reaches `target_status` (async).

        Returns:
            True if `target_status` is reached within timeout; otherwise False.
        """
        if intermediate_statuses is None:
            intermediate_statuses = ["creating", "pending", "starting", "suspended"]

        target_lower = target_status.lower()
        intermediate = {status.lower() for status in intermediate_statuses}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        interval = max(0.1, float(check_interval))
        while loop.time() < deadline:
            try:
                sandbox = await self.get_sandbox(sandbox_id)
                current_status = (sandbox.status or "").lower()

                if current_status in ["failed", "error"]:
                    return False
                if current_status == target_lower:
                    return True
                if current_status not in intermediate:
                    return False
            except (asyncio.TimeoutError, aiohttp.ClientError, PyroMindAsyncAPIError):
                pass

            await asyncio.sleep(min(interval, max(0.0, deadline - loop.time())))

        return False

    async def create_and_wait(
        self,
        request: SandboxRequest,
        target_status: str,
        timeout: int = 300,
        check_interval: int = 3,
        intermediate_statuses: Optional[List[str]] = None,
    ) -> SandboxResponse:
        """
        Create a sandbox and wait until it reaches `target_status` (async).
        """
        sandbox = await self.create(request)
        await self.wait_for_sandbox_status(
            sandbox.id,
            target_status=target_status,
            timeout=timeout,
            check_interval=check_interval,
            intermediate_statuses=intermediate_statuses,
        )

        try:
            return await self.get_sandbox(sandbox.id)
        except Exception:
            return sandbox

    async def update(self, sandbox_id: str, request: SandboxRequest) -> SandboxResponse:
        """
        Update a sandbox (async)

        Args:
            sandbox_id: ID of the sandbox to update
            request: SandboxRequest with updated configuration

        Returns:
            SandboxResponse object
        """
        if not isinstance(request, SandboxRequest):
            request = SandboxRequest(**request)

        request_dict = request.model_dump(exclude_none=True)

        response = await self.put(f"/sandboxes/{sandbox_id}", json_data=request_dict)
        data = self._extract_data(response)

        if isinstance(data, dict):
            data = self._convert_sandbox_data(data, sandbox_id)

        self._rift_detail_cache.pop(sandbox_id, None)
        return SandboxResponse(**data)

    async def delete(
        self,
        sandbox_id: str,
        *,
        timeout: Optional[float] = None,
        retry: bool = True,
    ) -> None:
        """
        Delete a sandbox (async)

        Args:
            sandbox_id: ID of the sandbox to delete
            timeout: Optional per-request timeout in seconds.
            retry: Whether transient transport failures may be retried.
        """
        kwargs = {"retry": retry}
        if timeout is not None:
            kwargs["timeout"] = timeout
        await self._request("DELETE", f"/sandboxes/{sandbox_id}", **kwargs)
        self._rift_detail_cache.pop(sandbox_id, None)

    async def pause(
        self,
        sandbox_id: str,
        *,
        timeout: Optional[float] = None,
        retry: bool = True,
    ) -> SandboxResponse:
        """
        Pause a running sandbox (async)

        Args:
            sandbox_id: ID of the sandbox to pause
            timeout: Optional per-request timeout in seconds.
            retry: Whether transient transport failures may be retried.

        Returns:
            SandboxResponse object
        """
        kwargs = {"retry": retry}
        if timeout is not None:
            kwargs["timeout"] = timeout
        response = await self.post(
            f"/sandboxes/{sandbox_id}/pause",
            **kwargs,
        )
        data = self._extract_data(response)

        if isinstance(data, dict):
            data = self._convert_sandbox_data(data, sandbox_id)

        return SandboxResponse(**data)

    async def resume(
        self,
        sandbox_id: str,
        snapshot_tag: Optional[str] = None,
    ) -> SandboxResponse:
        """
        Resume a paused sandbox (async).

        Args:
            sandbox_id: ID of the sandbox to resume
            snapshot_tag: AGENT only: restore from this snapshot tag instead of
                the original template golden snapshot.

        Returns:
            SandboxResponse object
        """
        tag = str(snapshot_tag).strip() if snapshot_tag is not None else ""
        if tag:
            response = await self.post(
                f"/sandboxes/{sandbox_id}/resume",
                json_data={"snapshot_tag": tag},
            )
        else:
            response = await self.post(f"/sandboxes/{sandbox_id}/resume")
        # resume 会轮换 per-sandbox 密码：作废缓存，避免下一次 exec 用到旧密码。
        self._rift_detail_cache.pop(sandbox_id, None)
        data = self._extract_data(response)

        if isinstance(data, dict):
            data = self._convert_sandbox_data(data, sandbox_id)

        return SandboxResponse(**data)

    async def create_snapshot(
        self,
        sandbox_id: str,
        tag_name: Optional[str] = None,
        scope: Optional[str] = "atespace",
        resume_after: bool = True,
    ) -> SandboxResponse:
        """Trigger a snapshot for an agent sandbox (async).

        Args:
            sandbox_id: ID of the agent sandbox.
            tag_name: Optional tag name; omitted lets the server generate one.
            scope: Tag scope, ``atespace`` (default) or ``published``.
            resume_after: Resume the sandbox after the snapshot completes.
                ``False`` leaves it stopped (docker checkpoint create without
                ``--leave-running``).
        """
        payload: Dict[str, Any] = {"resume_after_snapshot": bool(resume_after)}
        if tag_name is not None and str(tag_name).strip():
            payload["tag_name"] = str(tag_name).strip()
        if scope:
            payload["scope"] = str(scope)
        response = await self.post(
            f"/sandboxes/{sandbox_id}/snapshots",
            json_data=payload,
            retry=False,
        )
        if resume_after:
            # 服务端会 suspend→resume 轮换 per-sandbox 密码；先作废缓存兜底。
            self._rift_detail_cache.pop(sandbox_id, None)
        data = self._extract_data(response)
        if isinstance(data, dict):
            data = self._convert_sandbox_data(data, sandbox_id)
        return SandboxResponse(**data)

    async def list_snapshots(self, sandbox_id: Optional[str] = None) -> List[SandboxSnapshot]:
        """List snapshot tags (async).

        With ``sandbox_id`` queries that sandbox; without it lists all tags of
        the current user's atespace (``GET /sandboxes/snapshots``).
        """
        endpoint = (
            f"/sandboxes/{sandbox_id}/snapshots"
            if sandbox_id
            else "/sandboxes/snapshots"
        )
        response = await self.get(endpoint)
        data = self._extract_data(response) or {}
        items = data.get("snapshots", []) if isinstance(data, dict) else data
        return [
            SandboxSnapshot.from_api(item)
            for item in (items or [])
            if isinstance(item, dict)
        ]

    async def get_snapshot(self, sandbox_id: str, tag_name: str) -> SandboxSnapshot:
        """Get one snapshot tag of an agent sandbox (async)."""
        response = await self.get(
            f"/sandboxes/{sandbox_id}/snapshots/{quote(str(tag_name), safe='')}"
        )
        data = self._extract_data(response) or {}
        return SandboxSnapshot.from_api(data if isinstance(data, dict) else {})

    async def delete_snapshot(self, tag_name: str) -> bool:
        """Delete a snapshot tag (OSS snapshot + volume snapshot, async)."""
        name = str(tag_name or "").strip()
        if not name:
            raise ValueError("tag_name is required")
        response = await self._request(
            "DELETE", f"/sandboxes/snapshots/{quote(name, safe='')}"
        )
        if isinstance(response, dict) and "success" in response:
            return bool(response.get("success"))
        return True

    async def execute_action(self, sandbox_id: str, request: ActionRequest) -> ActionResponse:
        """
        Execute an action in a sandbox (async)

        Args:
            sandbox_id: ID of the sandbox
            request: ActionRequest with action details

        Returns:
            ActionResponse object
        """
        response = await self.post(
            f"/sandboxes/{sandbox_id}/actions",
            json_data=request.model_dump()
        )
        data = self._extract_data(response)

        return ActionResponse(**data)

    async def execute_batch_actions(self, sandbox_id: str, request: BatchActionRequest) -> List[ActionResponse]:
        """
        Execute multiple actions in a sandbox (async)

        Args:
            sandbox_id: ID of the sandbox
            request: BatchActionRequest with list of actions

        Returns:
            List of ActionResponse objects
        """
        response = await self.post(
            f"/sandboxes/{sandbox_id}/actions/batch",
            json_data=request.model_dump()
        )
        data = self._extract_data(response)

        if isinstance(data, dict) and "results" in data:
            results = data["results"]
        elif isinstance(data, list):
            results = data
        else:
            results = []

        return [ActionResponse(**result) if isinstance(result, dict) else result for result in results]

    async def get_vnc(self, sandbox_id: str) -> Dict[str, Any]:
        """
        Get VNC connection information for a sandbox (async)

        Args:
            sandbox_id: ID of the sandbox

        Returns:
            Dictionary with VNC connection information
        """
        response = await self.get(f"/sandboxes/{sandbox_id}/vnc")
        data = self._extract_data(response)

        vnc_response = VNCResponse(**data)

        result = {
            "host": vnc_response.connection_info.host,
            "port": vnc_response.connection_info.port,
            "password": vnc_response.password,
            "web_vnc_url": vnc_response.web_vnc_url,
            "encryption": vnc_response.connection_info.encryption,
            "auth_type": vnc_response.connection_info.auth_type,
        }
        return result

    async def exec_command(
        self,
        sandbox_id: str,
        command: Union[str, List[str]],
        cwd: str = "",
        timeout: Optional[float] = None,
    ) -> SandboxExecResponse:
        """
        Execute a shell command in a sandbox (async).

        Args:
            sandbox_id: ID of the sandbox
            command: Shell command to execute.  Either a ``str``
                (e.g. ``"uname -a"``, run via ``/bin/sh -c``) or a
                ``List[str]`` argv array (e.g. ``["ls", "-la", "/workspace"]``).
            cwd: Working directory for command execution (default: "")
            timeout: Connection/handshake timeout in seconds. The command
                itself has no execution timeout.

        Returns:
            SandboxExecResponse with output, stderr, returncode, and exception_info

        Raises:
            RiftExecUnavailable: When rift-gateway is unreachable or the sandbox
                cannot be routed; no middleware fallback is attempted.
            RiftExecAuthRejected: When the sandbox credential is rejected.
            SandboxExecStreamError: When the command could not run to
                completion — the stream was rejected or closed before the
                server reported an exit (e.g. the sandbox belongs to another
                account, the token is invalid, or the connection dropped
                mid-command). A normal command failure (exit code ≠ 0) is
                *not* an error and does not raise.
        """
        if isinstance(command, str):
            command = command.strip()
        cwd = cwd.strip() if cwd else ""
        stdout_chunks: List[str] = []
        stderr_chunks: List[str] = []
        returncode = -1
        channel = "rift"
        async for chunk in self.exec_command_stream(
            sandbox_id=sandbox_id,
            command=command,
            cwd=cwd,
            timeout=timeout,
        ):
            text = _decode_exec_stream_data(chunk.data)
            if chunk.type == "stdout":
                stdout_chunks.append(text)
            elif chunk.type == "stderr":
                stderr_chunks.append(text)
            elif chunk.type == "exit":
                returncode = (
                    int(chunk.returncode)
                    if chunk.returncode is not None
                    else -1
                )
                channel = chunk.channel or "rift"

        return SandboxExecResponse(
            output="".join(stdout_chunks),
            stderr="".join(stderr_chunks),
            returncode=returncode,
            exception_info="",
            channel=channel,
        )

    async def exec_command_stream(
        self,
        sandbox_id: str,
        command: Union[str, List[str]],
        cwd: str = "",
        timeout: Optional[float] = None,
        tty: bool = False,
    ) -> AsyncIterator[SandboxExecStreamChunk]:
        """Execute a command over rift-gateway and yield stdout/stderr chunks.

        只走 rift-gateway；建连或执行异常直接抛出，不再回退 middleware。
        ``timeout`` 仅作为建连/握手超时，命令执行阶段不设超时。
        """
        if isinstance(command, str):
            command = command.strip()
        cwd = cwd.strip() if cwd else ""
        for attempt in range(2):
            yielded = False
            try:
                try:
                    gateway = await self.fetch_rift_gateway()
                except RuntimeError as exc:
                    raise RiftExecUnavailable(str(exc)) from exc
                target, reason = await self._rift_exec_target(
                    sandbox_id, gateway
                )
                if target is None:
                    raise RiftExecUnavailable(
                        describe_rift_target_failure(reason)
                    )
                cfg, password = target
                async for chunk in async_iter_rift_exec(
                    cfg=cfg,
                    credential=password,
                    sandbox_id=sandbox_id,
                    command=command,
                    cwd=cwd,
                    connect_timeout=timeout,
                    tty=tty,
                ):
                    yielded = True
                    yield chunk
                return
            except RiftExecAuthRejected:
                # 凭据可能被 resume/快照轮换：清缓存、重取凭据后重试一次
                # （鉴权在建连阶段失败，命令尚未执行，重试安全）。
                self._rift_detail_cache.pop(sandbox_id, None)
                if attempt == 0 and not yielded:
                    continue
                raise

    # ===================== File Operations (custom / agent sandbox) =====================

    @staticmethod
    def _resolve_upload_source(source):
        """Normalize upload source to (body, size, owns_handle).

        See :class:`SandboxClient._resolve_upload_source` for accepted types.
        Returns a 3-tuple: ``(body, size, owns_handle)`` where ``owns_handle``
        is True when this helper opened a file and the caller must close it.
        """
        if isinstance(source, (str, os.PathLike)):
            stat = os.stat(source)
            return open(source, "rb"), stat.st_size, True
        if isinstance(source, (bytes, bytearray, memoryview)):
            buf = bytes(source)
            return buf, len(buf), False
        if hasattr(source, "read"):
            try:
                start = source.tell()
                source.seek(0, 2)
                size = source.tell() - start
                source.seek(start)
            except (OSError, AttributeError) as exc:
                raise ValueError(
                    "File-like source must be seekable so we can compute Content-Length"
                ) from exc
            return source, size, False
        raise TypeError(
            f"Unsupported write_file source type: {type(source).__name__}"
        )

    async def _is_agent_sandbox(self, sandbox_id: str) -> bool:
        """判断是否为 agent 沙箱：agent 文件操作走 rift-gateway。"""
        detail = self._rift_detail_cache.get(sandbox_id)
        if detail is None:
            try:
                detail = await self.get_sandbox(sandbox_id)
            except Exception:  # noqa: BLE001 - 交给原文件 API 报错
                return False
            self._rift_detail_cache[sandbox_id] = detail
        sandbox_type = getattr(detail, "type", None)
        value = getattr(sandbox_type, "value", sandbox_type)
        return str(value or "").strip().lower() == "agent"

    async def _rift_file_target(self, sandbox_id: str):
        """解析 agent 文件操作的 rift 网关与 per-sandbox 凭据。"""
        try:
            gateway = await self.fetch_rift_gateway()
        except Exception as exc:  # noqa: BLE001
            raise RiftExecUnavailable(str(exc)) from exc
        target, reason = await self._rift_exec_target(sandbox_id, gateway)
        if target is None:
            raise RiftExecUnavailable(
                describe_rift_target_failure(reason, operation="file operation")
            )
        return target

    async def _rift_file_operation(self, operation: str, sandbox_id: str, fn):
        """执行 agent 文件操作，并把 rift 异常收敛为 PyroMindAsyncAPIError。"""
        try:
            cfg, password = await self._rift_file_target(sandbox_id)
            return await fn(cfg, password)
        except PyroMindAsyncAPIError:
            raise
        except Exception as exc:  # noqa: BLE001
            error_code = {
                "read_file": "FILE_READ_FAILED",
                "write_file": "FILE_WRITE_FAILED",
                "delete_file": "FILE_DELETE_FAILED",
            }.get(operation, "SANDBOX_FILE_ERROR")
            raise PyroMindAsyncAPIError(
                format_rift_file_error(operation, exc),
                error_code=error_code,
            ) from exc

    async def read_file(self, sandbox_id: str, path: str) -> bytes:
        """
        Read a file from a sandbox as raw bytes (async).

        Custom sandboxes use the middleware file API; agent sandboxes use the
        rift-gateway archive tunnel. Max 1 GB.

        Args:
            sandbox_id: ID of the sandbox
            path: Absolute path of the file inside the container

        Returns:
            File content as bytes
        """
        if await self._is_agent_sandbox(sandbox_id):
            return await self._rift_file_operation(
                "read_file",
                sandbox_id,
                lambda cfg, password: async_read_file_via_rift(
                    cfg=cfg,
                    credential=password,
                    sandbox_id=sandbox_id,
                    path=path,
                ),
            )
        import aiohttp as _aiohttp
        await self._ensure_api_base_url()
        url = self._build_url(f"/sandboxes/{sandbox_id}/files/read")
        session = await self._get_session()
        request_context = f"GET {url}"
        async with self._raw_request(session, "GET", url, params={"path": path}) as response:
            if not response.ok:
                await self._handle_error_response(response, request_context)
            return await response.read()

    async def _stream_file_to(
        self,
        sandbox_id: str,
        path: str,
        target: IO[bytes],
        *,
        chunk_size: int = 1024 * 1024,
    ) -> int:
        """Stream a sandbox file into an open binary handle; returns bytes written.

        ``read_file`` buffers the whole response in memory. Image archives are
        routinely hundreds of megabytes, so callers that only need the bytes on
        disk use this instead; writes are pushed to a worker thread so the
        event loop is not blocked.
        """
        await self._ensure_api_base_url()
        url = self._build_url(f"/sandboxes/{sandbox_id}/files/read")
        session = await self._get_session()
        request_context = f"GET {url}"
        written = 0
        async with self._raw_request(
            session, "GET", url, params={"path": path}
        ) as response:
            if not response.ok:
                await self._handle_error_response(response, request_context)
            async for chunk in response.content.iter_chunked(chunk_size):
                if not chunk:
                    continue
                await asyncio.to_thread(target.write, chunk)
                written += len(chunk)
        return written

    # 分块大小：每块 2 MB（避免单次请求超时）
    _CHUNK_SIZE = 2 * 1024 * 1024
    #: 同时在途的分块数。整条链路是"每块一次往返"的延迟瓶颈，不是带宽瓶颈：
    #: 实测 11 MiB 串行 3.7s，8 路并行 1.2s（2026-10-30，pre 环境）。
    #: 只影响一批的大小（内存上限 = 并发 × 2 MiB），分块顺序不变。
    _CHUNK_CONCURRENCY = 8

    async def write_file(
        self,
        sandbox_id: str,
        path: str,
        source: Union[str, os.PathLike, bytes, bytearray, IO[bytes]],
    ) -> Dict[str, Any]:
        """
        Write a file into a sandbox (async).

        Custom sandboxes use the chunked middleware upload API; agent sandboxes
        use the rift-gateway archive tunnel. Max 1 GB. Parent directories are
        created automatically.

        Accepted ``source``:

        - ``str`` / ``os.PathLike``: local file path; opened binary.
        - ``bytes`` / ``bytearray`` / ``memoryview``: in-memory buffer.
        - file-like object with ``read()``: must be seekable.

        Args:
            sandbox_id: ID of the sandbox.
            path: Absolute destination path inside the container.
            source: See above.

        Returns:
            dict with ``path`` (str), ``size`` (int), and ``transport_bytes``.

        Raises:
            PyroMindAsyncAPIError: On non-2xx response or a rift file failure.
        """
        body, size, owns_handle = self._resolve_upload_source(source)
        try:
            if await self._is_agent_sandbox(sandbox_id):
                return await self._rift_file_operation(
                    "write_file",
                    sandbox_id,
                    lambda cfg, password: async_write_file_via_rift(
                        cfg=cfg,
                        credential=password,
                        sandbox_id=sandbox_id,
                        path=path,
                        body=body,
                        size=size,
                    ),
                )
            return await self._chunked_write_file(
                sandbox_id, path, body, size)
        finally:
            if owns_handle and hasattr(body, "close"):
                try:
                    body.close()
                except Exception:
                    pass

    async def _chunked_write_file(
        self, sandbox_id: str, path: str, body, size: int
    ) -> Dict[str, Any]:
        """Internal: chunked upload (init → part × N → complete)."""
        import math

        chunk_size = self._CHUNK_SIZE
        total_chunks = math.ceil(size / chunk_size)
        await self._ensure_api_base_url()
        base_url = self._build_url(f"/sandboxes/{sandbox_id}/files/chunks")
        session = await self._get_session()
        request_context = f"chunked PUT /sandboxes/{sandbox_id}/files/write"

        # Step 1: init
        async with self._raw_request(session, 
            "POST",
            f"{base_url}/init",
            params={
                "total_size": size,
                "total_chunks": total_chunks,
            },
        ) as init_resp:
            if not init_resp.ok:
                await self._handle_error_response(init_resp, f"{request_context} (init)")
            init_data = self._extract_data(await init_resp.json())
            upload_id = init_data["upload_id"]

        # Step 2: upload chunks in bounded batches.
        # Each part is one round trip and the chain is latency-bound (11 MiB
        # serial 3.7s vs 8-way 1.2s), so a batch of `_CHUNK_CONCURRENCY` runs
        # concurrently while the next batch is only read after the previous one
        # is done — memory stays at concurrency × chunk_size, and chunk indices
        # still describe the same byte ranges.
        async def put_part(index: int, chunk_data: bytes) -> None:
            async with self._raw_request(
                session,
                "PUT",
                f"{base_url}/{upload_id}/part",
                params={"chunk_index": index},
                data=chunk_data,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(chunk_data)),
                },
            ) as part_resp:
                if not part_resp.ok:
                    await self._handle_error_response(
                        part_resp, f"{request_context} (part {index}/{total_chunks})"
                    )

        try:
            index = 0
            while index < total_chunks:
                batch: list[tuple[int, bytes]] = []
                for _ in range(min(self._CHUNK_CONCURRENCY, total_chunks - index)):
                    chunk_data = (
                        body.read(chunk_size)
                        if hasattr(body, "read")
                        else body[index * chunk_size:(index + 1) * chunk_size]
                    )
                    if not chunk_data:
                        break
                    batch.append((index, chunk_data))
                    index += 1
                if not batch:
                    break
                tasks = [
                    asyncio.create_task(put_part(i, data)) for i, data in batch
                ]
                try:
                    await asyncio.gather(*tasks)
                except Exception:
                    for task in tasks:
                        task.cancel()
                    raise

            # Step 3: complete
            async with self._raw_request(session, 
                "POST",
                f"{base_url}/{upload_id}/complete",
                params={"path": path, "total_chunks": total_chunks},
            ) as complete_resp:
                if not complete_resp.ok:
                    await self._handle_error_response(
                        complete_resp, f"{request_context} (complete)"
                    )
                return self._extract_data(await complete_resp.json())

        except Exception as exc:
            # Best-effort abort on failure（清掉残片）。
            # 沙箱已经没了就**跳过** —— 残片随沙箱消失，再去 abort 只会又打一个
            # 404/500 到服务端日志。
            if not _sandbox_is_gone(exc):
                try:
                    async with self._raw_request(session, 
                        "DELETE", f"{base_url}/{upload_id}"
                    ):
                        pass
                except Exception:
                    pass
            raise



    async def delete_file(self, sandbox_id: str, path: str, recursive: bool = False) -> Dict[str, Any]:
        """
        Delete a file or directory inside a sandbox (async).

        Set recursive=True to remove a directory (equivalent to rm -rf).
        Custom sandboxes use the middleware file API; agent sandboxes use a
        rift-gateway exec ``rm``.

        Args:
            sandbox_id: ID of the sandbox
            path: Absolute path of the file/directory inside the container
            recursive: Whether to delete directories recursively

        Returns:
            dict returned by the backend.
        """
        if await self._is_agent_sandbox(sandbox_id):
            return await self._rift_file_operation(
                "delete_file",
                sandbox_id,
                lambda cfg, password: async_delete_file_via_rift(
                    cfg=cfg,
                    credential=password,
                    sandbox_id=sandbox_id,
                    path=path,
                    recursive=recursive,
                ),
            )
        response = await self._request(
            "DELETE",
            f"/sandboxes/{sandbox_id}/files/delete",
            params={"path": path, "recursive": str(recursive).lower()},
        )
        return self._extract_data(response) if response else {}
