"""
SandBoxes API Client

This module provides a client for managing sandboxes via the PyroMind API.
"""

import os
import time
from urllib.parse import quote
import traceback
from typing import (
    Any,
    Dict,
    IO,
    Iterator,
    List,
    Optional,
    Sequence,
    Union,
)

from .base import PyroMindAPIError, PyroMindClient
from .models import (
    SandboxRequest,
    SandboxResponse,
    SandboxPage,
    SandboxSnapshot,
    ListQuery,
    parse_pagination,
    InternalIPResponse,
    SandboxExecResponse,
    SandboxExecStreamChunk,
)
from ..rift.config import load_rift_config
from ..rift.exec_stream import (
    RiftExecAuthRejected,
    RiftExecUnavailable,
    describe_rift_target_failure,
    iter_rift_exec,
)
from ..rift.files import (
    delete_file_via_rift,
    format_rift_file_error,
    read_file_via_rift,
    write_file_via_rift,
)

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



class SandboxClient(PyroMindClient):
    """
    Client for managing sandboxes
    
    Provides methods for creating, listing, getting, deleting sandboxes,
    executing actions, and managing VNC connections.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # sandbox_id -> SandboxResponse；只为取 rift_enabled/rift_password，
        # 鉴权失败时作废重取。
        self._rift_detail_cache: Dict[str, SandboxResponse] = {}

    def _rift_exec_target(
        self, sandbox_id: str, rift_gateway: str
    ) -> tuple[Optional[tuple[Any, str]], str]:
        """解析 rift 执行目标；返回 ``((cfg, password), "")`` 或 ``(None, reason)``。

        任何拿不到凭据/网关的情况都不报错，由调用方统一转成
        :class:`RiftExecUnavailable`。
        """
        if not rift_gateway:
            return None, "gateway_not_configured"
        try:
            detail = self._rift_detail_cache.get(sandbox_id)
            if detail is None:
                detail = self.get_sandbox(sandbox_id)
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

    def _convert_sandbox_data(self, sandbox_data: dict, default_id: str = "") -> dict:
        """
        Convert API response format to SDK format.
        
        API uses: sandbox_id, sandbox_type, screen_size, endpoint, web_vnc_url
        SDK expects: id, type, screen_resolution, endpoint_url
        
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
        
        # Convert screen_size to screen_resolution if present
        if "screen_size" in sandbox_data and sandbox_data["screen_size"]:
            if converted_sandbox.get("configuration") is None:
                converted_sandbox["configuration"] = {}
            converted_sandbox["configuration"]["screen_resolution"] = sandbox_data["screen_size"]
        
        # Remove None values for optional fields, but keep required fields
        converted_sandbox = {
            k: v for k, v in converted_sandbox.items() 
            if v is not None or k in ["id", "name", "type", "status"]
        }
        return converted_sandbox
    
    def list(
        self,
        query: Optional[ListQuery] = None,
    ) -> List[SandboxResponse]:
        """
        List sandboxes.

        Automatically pages through all results matching ``query``.
        
        Returns:
            List of SandboxResponse objects
        """
        query = query or ListQuery()
        sandboxes: List[SandboxResponse] = []
        current_page = 1
        page_size = query.page_size or 200
        while True:
            page = self.list_page(
                query.model_copy(update={"page_size": page_size, "page_num": current_page})
            )
            sandboxes.extend(page.sandboxes)
            if not page.sandboxes or current_page * page_size >= page.total:
                break
            current_page += 1
        return sandboxes

    def list_page(
        self,
        query: Optional[ListQuery] = None,
    ) -> SandboxPage:
        """
        Fetch one page of sandboxes with the total count.

        Args:
            query: Filters and pagination options.

        Returns:
            :class:`SandboxPage` with ``sandboxes`` and ``total``.
        """
        query = query or ListQuery()
        params = query.to_params(default_page_size=200)
        response = self.get("/sandboxes", params=params)
        # API returns {success: True, data: {...}} format
        data = self._extract_data(response)
        
        # Handle different response formats
        if isinstance(data, dict) and "sandboxes" in data:
            sandboxes_data = data["sandboxes"]
        elif isinstance(data, dict) and "pagination" in data:
            # Response format: {sandboxes: [...], pagination: {...}}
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
    
    def create(self, request: SandboxRequest) -> SandboxResponse:
        """
        Create a new sandbox
        
        Args:
            request: SandboxCreateRequest with sandbox configuration
            
        Returns:
            SandboxResponse object

        Raises:
            ValueError: When ``request.name`` is missing or blank — the server
                requires a name on create (HTTP 422 request validation).
                Failing here avoids a pointless round-trip.
        """
        request.require_name_for_create()
        response = self.post("/sandboxes", json_data=request.model_dump(exclude_none=True))
        # API returns {success: True, data: {...}} format
        data = self._extract_data(response)
        
        # Convert API response format to SDK format
        if isinstance(data, dict):
            data = self._convert_sandbox_data(data)
        
        return SandboxResponse(**data)
    
    def get_sandbox(self, sandbox_id: str) -> SandboxResponse:
        """
        Get a specific sandbox by ID
        
        Args:
            sandbox_id: ID of the sandbox to retrieve
            
        Returns:
            SandboxResponse object
        """
        response = self.get(f"/sandboxes/{sandbox_id}")
        # API returns {success: True, data: {...}} format
        data = self._extract_data(response)
        
        # Convert API response format to SDK format
        if isinstance(data, dict):
            data = self._convert_sandbox_data(data, sandbox_id)
        
        return SandboxResponse(**data)

    def get_internal_ip(self, sandbox_id: str) -> InternalIPResponse:
        """
        Get the internal Pod IP of a sandbox.

        Agent sandboxes have no Pod IP; the server answers
        ``SANDBOX_IP_NOT_FOUND``.

        Args:
            sandbox_id: ID of the sandbox to inspect

        Returns:
            InternalIPResponse containing the normalized resource ID and IP
        """
        response = self.get(f"/sandboxes/{sandbox_id}/internal_ip")
        data = self._extract_data(response)
        normalized = {
            "id": data.get("sandbox_id") or data.get("id") or sandbox_id,
            "internal_ip": data.get("internal_ip"),
        }
        return InternalIPResponse(**normalized)

    def get_internal_ips(self, sandbox_ids: Sequence[str]) -> Dict[str, str]:
        """
        Batch internal IP lookup for several sandboxes.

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
            response = self.get(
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

    def wait_for_sandbox_status(
        self,
        sandbox_id: str,
        target_status: str,
        timeout: int = 300,
        check_interval: int = 3,
        intermediate_statuses: Optional[List[str]] = None,
    ) -> bool:
        """
        Poll sandbox status until it reaches `target_status`.

        Returns:
            True if `target_status` is reached within timeout; otherwise False.
        """
        if intermediate_statuses is None:
            intermediate_statuses = ["creating", "pending", "starting", "suspended"]

        target_lower = target_status.lower()
        waited = 0

        while waited < timeout:
            try:
                sandbox = self.get_sandbox(sandbox_id)
                current_status = (sandbox.status or "").lower()

                if current_status in ["failed", "error"]:
                    return False
                if current_status == target_lower:
                    return True
                if current_status not in intermediate_statuses:
                    return False
            except Exception as e:
                traceback.print_exc()

            time.sleep(check_interval)
            waited += check_interval

        return False

    def create_and_wait(
        self,
        request: SandboxRequest,
        target_status: str,
        timeout: int = 300,
        check_interval: int = 3,
        intermediate_statuses: Optional[List[str]] = None,
    ) -> SandboxResponse:
        """
        Create a sandbox and poll until it reaches `target_status`.

        Even if polling fails, this method returns the best-effort latest
        sandbox object for diagnostics.
        """
        sandbox = self.create(request)
        self.wait_for_sandbox_status(
            sandbox.id,
            target_status=target_status,
            timeout=timeout,
            check_interval=check_interval,
            intermediate_statuses=intermediate_statuses,
        )

        try:
            return self.get_sandbox(sandbox.id)
        except Exception as e:
            traceback.print_exc()
            return sandbox
    
    def update(self, sandbox_id: str, request: SandboxRequest) -> SandboxResponse:
        """
        Update a sandbox
        
        Args:
            sandbox_id: ID of the sandbox to update
            request: SandboxRequest with updated configuration
            
        Returns:
            SandboxResponse object
        """
        if not isinstance(request, SandboxRequest):
            request = SandboxRequest(**request)
        
        request_dict = request.model_dump(exclude_none=True)
        
        response = self.put(f"/sandboxes/{sandbox_id}", json_data=request_dict)
        # API returns {success: True, data: {...}} format
        data = self._extract_data(response)
        
        # Convert API response format to SDK format
        if isinstance(data, dict):
            data = self._convert_sandbox_data(data, sandbox_id)

        self._rift_detail_cache.pop(sandbox_id, None)
        return SandboxResponse(**data)
    
    def delete(self, sandbox_id: str) -> None:
        """
        Delete a sandbox
        
        Args:
            sandbox_id: ID of the sandbox to delete
        """
        self._request("DELETE", f"/sandboxes/{sandbox_id}")
        self._rift_detail_cache.pop(sandbox_id, None)
    
    def pause(self, sandbox_id: str) -> SandboxResponse:
        """
        Pause a running sandbox
        
        Args:
            sandbox_id: ID of the sandbox to pause
            
        Returns:
            SandboxResponse object
        """
        response = self.post(f"/sandboxes/{sandbox_id}/pause")
        # API returns {success: True, data: {...}} format
        data = self._extract_data(response)
        
        # Convert API response format to SDK format
        if isinstance(data, dict):
            data = self._convert_sandbox_data(data, sandbox_id)
        
        return SandboxResponse(**data)
    
    def resume(
        self,
        sandbox_id: str,
        snapshot_tag: Optional[str] = None,
    ) -> SandboxResponse:
        """
        Resume a paused sandbox.

        Args:
            sandbox_id: ID of the sandbox to resume
            snapshot_tag: AGENT only: restore from this snapshot tag instead of
                the original template golden snapshot.

        Returns:
            SandboxResponse object
        """
        tag = str(snapshot_tag).strip() if snapshot_tag is not None else ""
        if tag:
            response = self.post(
                f"/sandboxes/{sandbox_id}/resume",
                json_data={"snapshot_tag": tag},
            )
        else:
            response = self.post(f"/sandboxes/{sandbox_id}/resume")
        # resume 会轮换 per-sandbox 密码：作废缓存，避免下一次 exec 用到旧密码。
        self._rift_detail_cache.pop(sandbox_id, None)
        # API returns {success: True, data: {...}} format
        data = self._extract_data(response)
        
        # Convert API response format to SDK format
        if isinstance(data, dict):
            data = self._convert_sandbox_data(data, sandbox_id)
        
        return SandboxResponse(**data)

    def create_snapshot(
        self,
        sandbox_id: str,
        tag_name: Optional[str] = None,
        scope: Optional[str] = "atespace",
        resume_after: bool = True,
    ) -> SandboxResponse:
        """Trigger a snapshot for an agent sandbox.

        Args:
            sandbox_id: ID of the agent sandbox.
            tag_name: Optional tag name; omitted lets the server generate one.
            scope: Tag scope, ``atespace`` (default) or ``published``.
            resume_after: Resume the sandbox after the snapshot completes.
                ``False`` leaves it stopped (used by docker checkpoint create
                without ``--leave-running``).

        Returns:
            SandboxResponse with the current (suspended) status.
        """
        payload: Dict[str, Any] = {"resume_after_snapshot": bool(resume_after)}
        if tag_name is not None and str(tag_name).strip():
            payload["tag_name"] = str(tag_name).strip()
        if scope:
            payload["scope"] = str(scope)
        response = self.post(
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

    def list_snapshots(self, sandbox_id: Optional[str] = None) -> List[SandboxSnapshot]:
        """List snapshot tags.

        With ``sandbox_id`` queries that sandbox; without it lists all tags of
        the current user's atespace (``GET /sandboxes/snapshots``).
        """
        endpoint = (
            f"/sandboxes/{sandbox_id}/snapshots"
            if sandbox_id
            else "/sandboxes/snapshots"
        )
        response = self.get(endpoint)
        data = self._extract_data(response) or {}
        items = data.get("snapshots", []) if isinstance(data, dict) else data
        return [
            SandboxSnapshot.from_api(item)
            for item in (items or [])
            if isinstance(item, dict)
        ]

    def get_snapshot(self, sandbox_id: str, tag_name: str) -> SandboxSnapshot:
        """Get one snapshot tag of an agent sandbox."""
        response = self.get(f"/sandboxes/{sandbox_id}/snapshots/{quote(str(tag_name), safe='')}")
        data = self._extract_data(response) or {}
        return SandboxSnapshot.from_api(data if isinstance(data, dict) else {})

    def delete_snapshot(self, tag_name: str) -> bool:
        """Delete a snapshot tag (OSS snapshot + volume snapshot)."""
        name = str(tag_name or "").strip()
        if not name:
            raise ValueError("tag_name is required")
        response = self._request("DELETE", f"/sandboxes/snapshots/{quote(name, safe='')}")
        if isinstance(response, dict) and "success" in response:
            return bool(response.get("success"))
        return True


    def exec_command(
        self,
        sandbox_id: str,
        command: Union[str, List[str]],
        cwd: str = "",
        timeout: Optional[float] = None,
    ) -> SandboxExecResponse:
        """
        Execute a shell command in a sandbox.

        This method sends a command to the sandbox's running container and
        returns stdout/stderr output, the exit code, and any exception info.

        Args:
            sandbox_id: ID of the sandbox
            command: Shell command to execute.  Either a ``str``
                (e.g. ``"uname -a"``, run via ``/bin/sh -c``) or a
                ``List[str]`` argv array (e.g. ``["ls", "-la", "/workspace"]``).
            cwd: Working directory for command execution (default: "")
            timeout: Connection/handshake timeout in seconds. The command
                itself has no execution timeout.

        Returns:
            SandboxExecResponse with output, returncode, and exception_info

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
        for chunk in self.exec_command_stream(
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

    def exec_command_stream(
        self,
        sandbox_id: str,
        command: Union[str, List[str]],
        cwd: str = "",
        timeout: Optional[float] = None,
        tty: bool = False,
    ) -> Iterator[SandboxExecStreamChunk]:
        """Execute a command over rift-gateway and yield stdout/stderr chunks.

        只走 rift-gateway；建连或执行异常直接抛出，不再回退 middleware。

        Unlike :meth:`exec_command`, this method does not wait for the command
        to finish before returning output. The final yielded chunk has
        ``type="exit"`` and carries ``returncode``. stdout/stderr chunks carry
        raw ``bytes`` so non-UTF-8 output is preserved.

        Args:
            sandbox_id: ID of the sandbox
            command: Shell command string or argv list
            cwd: Working directory inside the container
            timeout: Connection/handshake timeout in seconds (``None`` uses
                the SDK default). Command execution itself has no timeout.
            tty: Allocate a pseudo-terminal for the command.

        Yields:
            :class:`SandboxExecStreamChunk` events
        """
        if isinstance(command, str):
            command = command.strip()
        cwd = cwd.strip() if cwd else ""
        for attempt in range(2):
            yielded = False
            try:
                try:
                    gateway = self.fetch_rift_gateway()
                except RuntimeError as exc:
                    raise RiftExecUnavailable(str(exc)) from exc
                target, reason = self._rift_exec_target(sandbox_id, gateway)
                if target is None:
                    raise RiftExecUnavailable(
                        describe_rift_target_failure(reason)
                    )
                cfg, password = target
                for chunk in iter_rift_exec(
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
        """Normalize upload source to (body, size).

        Accepted source types:
          - ``str`` / ``os.PathLike``: local file path, opened as binary.
          - ``bytes`` / ``bytearray`` / ``memoryview``: in-memory buffer.
          - file-like object with ``.read()``: used as-is; ``seek(0, 2)`` to compute size.

        Returns:
            (body, size): ``body`` is either bytes (small case) or a file-like
            object streamable by ``requests``; ``size`` is the exact byte count
            (used as ``Content-Length`` so the server can build a valid tar
            archive for docker-rt style streaming write).
        """
        if isinstance(source, (str, os.PathLike)):
            stat = os.stat(source)
            return open(source, "rb"), stat.st_size
        if isinstance(source, (bytes, bytearray, memoryview)):
            buf = bytes(source)
            return buf, len(buf)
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
            return source, size
        raise TypeError(
            f"Unsupported write_file source type: {type(source).__name__}"
        )

    def _is_agent_sandbox(self, sandbox_id: str) -> bool:
        """判断是否为 agent 沙箱：agent 文件操作走 rift-gateway。"""
        detail = self._rift_detail_cache.get(sandbox_id)
        if detail is None:
            try:
                detail = self.get_sandbox(sandbox_id)
            except Exception:  # noqa: BLE001 - 交给原文件 API 报错
                return False
            self._rift_detail_cache[sandbox_id] = detail
        sandbox_type = getattr(detail, "type", None)
        value = getattr(sandbox_type, "value", sandbox_type)
        return str(value or "").strip().lower() == "agent"

    def _rift_file_target(self, sandbox_id: str):
        """解析 agent 文件操作的 rift 网关与 per-sandbox 凭据。"""
        try:
            gateway = self.fetch_rift_gateway()
        except Exception as exc:  # noqa: BLE001
            raise RiftExecUnavailable(str(exc)) from exc
        target, reason = self._rift_exec_target(sandbox_id, gateway)
        if target is None:
            raise RiftExecUnavailable(
                describe_rift_target_failure(reason, operation="file operation")
            )
        return target

    def _rift_file_operation(self, operation: str, sandbox_id: str, fn):
        """执行 agent 文件操作，并把 rift 异常收敛为 PyroMindAPIError。"""
        try:
            cfg, password = self._rift_file_target(sandbox_id)
            return fn(cfg, password)
        except PyroMindAPIError:
            raise
        except Exception as exc:  # noqa: BLE001
            error_code = {
                "read_file": "FILE_READ_FAILED",
                "write_file": "FILE_WRITE_FAILED",
                "delete_file": "FILE_DELETE_FAILED",
            }.get(operation, "SANDBOX_FILE_ERROR")
            raise PyroMindAPIError(
                format_rift_file_error(operation, exc),
                error_code=error_code,
            ) from exc

    def read_file(self, sandbox_id: str, path: str) -> bytes:
        """
        Read a file from a sandbox as raw bytes.

        Custom sandboxes use the middleware file API; agent sandboxes use the
        rift-gateway archive tunnel. Max 1 GB.

        Args:
            sandbox_id: ID of the sandbox
            path: Absolute path of the file inside the container

        Returns:
            File content as bytes

        Raises:
            PyroMindAPIError: On non-2xx response or a rift file failure.
        """
        if self._is_agent_sandbox(sandbox_id):
            return self._rift_file_operation(
                "read_file",
                sandbox_id,
                lambda cfg, password: read_file_via_rift(
                    cfg=cfg,
                    credential=password,
                    sandbox_id=sandbox_id,
                    path=path,
                ),
            )
        self._sync_api_base_url()
        url = self._build_url(f"/sandboxes/{sandbox_id}/files/read")
        # Bypass _request() because the response body is raw bytes, not JSON.
        response = self._raw_request(
            method="GET",
            url=url,
            params={"path": path},
            timeout=self.timeout,
        )
        if not response.ok:
            # Best-effort: parse error JSON if the server returned it, else fall back
            # to _handle_error_response which raises PyroMindAPIError.
            try:
                err_ctx = f"GET {url}"
            except Exception:
                err_ctx = f"GET /sandboxes/{sandbox_id}/files/read"
            self._handle_error_response(response, err_ctx)
        return response.content

    # 分块大小：每块 2 MB（避免单次请求超时）
    _CHUNK_SIZE = 2 * 1024 * 1024

    def write_file(
        self,
        sandbox_id: str,
        path: str,
        source: Union[str, os.PathLike, bytes, bytearray, IO[bytes]],
    ) -> Dict[str, Any]:
        """
        Write a file into a sandbox.

        Custom sandboxes use the chunked middleware upload API; agent sandboxes
        use the rift-gateway archive tunnel. Max 1 GB. Parent directories are
        created automatically.

        Accepted ``source``:

        - ``str`` / ``os.PathLike``: local file path; opened binary, size from stat.
        - ``bytes`` / ``bytearray`` / ``memoryview``: in-memory buffer.
        - file-like object with ``read()``: must be seekable so we can measure.

        Args:
            sandbox_id: ID of the sandbox.
            path: Absolute destination path inside the container.
            source: See above.

        Returns:
            dict with ``path`` (str) and ``size`` (int, logical file size), and
            ``transport_bytes`` for the uploaded payload.

        Raises:
            PyroMindAPIError: On non-2xx response or a rift file failure.
        """
        body, size = self._resolve_upload_source(source)
        try:
            if self._is_agent_sandbox(sandbox_id):
                return self._rift_file_operation(
                    "write_file",
                    sandbox_id,
                    lambda cfg, password: write_file_via_rift(
                        cfg=cfg,
                        credential=password,
                        sandbox_id=sandbox_id,
                        path=path,
                        body=body,
                        size=size,
                    ),
                )
            return self._chunked_write_file(
                sandbox_id, path, body, size)
        finally:
            if isinstance(source, (str, os.PathLike)) and hasattr(body, "close"):
                try:
                    body.close()
                except Exception as exc:
                    traceback.print_exc()

    def _chunked_write_file(
        self, sandbox_id: str, path: str, body, size: int
    ) -> Dict[str, Any]:
        """Internal: chunked upload (init → part × N → complete)."""
        import math

        chunk_size = self._CHUNK_SIZE
        total_chunks = math.ceil(size / chunk_size)
        self._sync_api_base_url()
        base_url = self._build_url(f"/sandboxes/{sandbox_id}/files/chunks")
        request_context = f"write_file /sandboxes/{sandbox_id}"

        # Step 1: init
        init_resp = self._raw_request(
            method="POST",
            url=f"{base_url}/init",
            params={
                "total_size": size,
                "total_chunks": total_chunks,
            },
            timeout=self.timeout,
        )
        if not init_resp.ok:
            self._handle_error_response(init_resp, f"{request_context} (init)")
        upload_id = self._extract_data(init_resp.json())["upload_id"]

        # Step 2: upload each chunk
        uploaded_bytes = 0
        try:
            for i in range(total_chunks):
                chunk_data = body.read(chunk_size) if hasattr(body, "read") else body[i * chunk_size:(i + 1) * chunk_size]
                if not chunk_data:
                    break
                uploaded_bytes += len(chunk_data)

                part_resp = self._raw_request(
                    method="PUT",
                    url=f"{base_url}/{upload_id}/part",
                    params={"chunk_index": i},
                    data=chunk_data,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(len(chunk_data)),
                    },
                    timeout=self.timeout,
                )
                if not part_resp.ok:
                    self._handle_error_response(
                        part_resp, f"{request_context} (part {i}/{total_chunks})"
                    )

            # Step 3: complete
            complete_resp = self._raw_request(
                method="POST",
                url=f"{base_url}/{upload_id}/complete",
                params={"path": path, "total_chunks": total_chunks},
                timeout=self.timeout,
            )
            if not complete_resp.ok:
                self._handle_error_response(complete_resp, f"{request_context} (complete)")
            return self._extract_data(complete_resp.json())

        except Exception as e:
            # Best-effort abort on failure（清掉残片）。
            # 沙箱已经没了就跳过：残片随沙箱消失，再去 abort 只会又打一个 404/500。
            # 也不再用 traceback.print_exc() 往 stderr 喷栈 —— 调用方已经拿到异常了。
            if not _sandbox_is_gone(e):
                try:
                    self._raw_request(
                        method="DELETE",
                        url=f"{base_url}/{upload_id}",
                        timeout=self.timeout,
                    )
                except Exception:
                    pass
            raise e



    def delete_file(self, sandbox_id: str, path: str, recursive: bool = False) -> Dict[str, Any]:
        """
        Delete a file or directory inside a sandbox.

        Set recursive=True to remove a directory (equivalent to rm -rf).
        Custom sandboxes use the middleware file API; agent sandboxes use a
        rift-gateway exec ``rm``.

        Args:
            sandbox_id: ID of the sandbox
            path: Absolute path of the file/directory inside the container
            recursive: Whether to delete directories recursively

        Returns:
            dict returned by the backend (typically includes path / recursive / result).
        """
        if self._is_agent_sandbox(sandbox_id):
            return self._rift_file_operation(
                "delete_file",
                sandbox_id,
                lambda cfg, password: delete_file_via_rift(
                    cfg=cfg,
                    credential=password,
                    sandbox_id=sandbox_id,
                    path=path,
                    recursive=recursive,
                ),
            )
        response = self._request(
            "DELETE",
            f"/sandboxes/{sandbox_id}/files/delete",
            params={"path": path, "recursive": str(recursive).lower()},
        )
        return self._extract_data(response) or {}
