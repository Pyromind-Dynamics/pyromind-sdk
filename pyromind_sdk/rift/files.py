"""Agent sandbox file operations over the rift-gateway archive tunnel.

Custom sandboxes keep using the middleware file APIs; agent sandboxes have no
per-sandbox Pod, so their files are read/written through rift-gateway archive
(``/v1/archive``) and deleted through a rift exec ``rm``.
"""

from __future__ import annotations

import asyncio
import io
import posixpath
import tarfile
import threading
from typing import Any, Dict

from ..log_redaction import redact_text
from .config import RiftConfig
from .exec_stream import async_iter_rift_exec
from .ws_client import RiftWsClient

#: Mirrors the middleware file API's 1 GiB cap.
MAX_FILE_BYTES = 1024 * 1024 * 1024


def normalize_remote_path(path: str) -> str:
    """Normalize a sandbox path; the archive tunnel expects absolute paths."""
    target = str(path or "").strip()
    if not target:
        raise ValueError("path is required")
    return target if target.startswith("/") else f"/{target}"


def _split_target(path: str) -> tuple[str, str]:
    target = normalize_remote_path(path)
    parent = posixpath.dirname(target) or "/"
    name = posixpath.basename(target)
    if not name or name in {".", ".."}:
        raise ValueError(f"Invalid target path: {path}")
    return parent, name


def _extract_single_file(tar_bytes: bytes, target: str) -> bytes:
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as archive:
            members = [m for m in archive.getmembers() if m.isfile()]
            if not members:
                raise FileNotFoundError(f"file not found: {target}")
            member = members[0]
            reader = archive.extractfile(member)
            if reader is None:
                raise FileNotFoundError(f"file not found: {target}")
            return reader.read()
    except tarfile.TarError as exc:
        raise RuntimeError(f"invalid archive for {target}: {exc}") from exc


def _build_single_file_tar(path: str, body: Any, size: int) -> tuple[str, bytes]:
    parent, name = _split_target(path)
    if size < 0:
        raise ValueError("file size must be >= 0")
    if size > MAX_FILE_BYTES:
        raise ValueError(f"File too large: {size} bytes (max {MAX_FILE_BYTES})")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo(name=name)
        info.size = size
        info.mode = 0o644
        if isinstance(body, (bytes, bytearray, memoryview)):
            source = io.BytesIO(bytes(body))
        else:
            source = body
        archive.addfile(info, source)
    return parent, buffer.getvalue()


def _safe_size(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


async def async_read_file_via_rift(
    *,
    cfg: RiftConfig,
    credential: str,
    sandbox_id: str,
    path: str,
) -> bytes:
    """Read one file from an agent sandbox through the rift archive tunnel."""
    target = normalize_remote_path(path)
    client = RiftWsClient(cfg, credential, sandbox_id)
    try:
        chunks = [chunk async for chunk in client.get_archive(target)]
    finally:
        await client.close()
    return _extract_single_file(b"".join(chunks), target)


async def async_write_file_via_rift(
    *,
    cfg: RiftConfig,
    credential: str,
    sandbox_id: str,
    path: str,
    body: Any,
    size: int,
) -> Dict[str, Any]:
    """Write one file to an agent sandbox through the rift archive tunnel."""
    parent, payload = _build_single_file_tar(path, body, size)
    client = RiftWsClient(cfg, credential, sandbox_id)
    try:
        acknowledged = await client.put_archive(parent, payload)
    finally:
        await client.close()
    transport_bytes = max(len(payload), _safe_size(acknowledged))
    return {
        "path": path,
        "size": _safe_size(size),
        "transport_bytes": transport_bytes,
    }


async def async_delete_file_via_rift(
    *,
    cfg: RiftConfig,
    credential: str,
    sandbox_id: str,
    path: str,
    recursive: bool = False,
) -> Dict[str, Any]:
    """Delete a file/directory in an agent sandbox using rift exec ``rm``."""
    target = normalize_remote_path(path)
    argv = ["rm", "-rf" if recursive else "-f", target]
    stderr = bytearray()
    code = None
    async for chunk in async_iter_rift_exec(
        cfg=cfg,
        credential=credential,
        sandbox_id=sandbox_id,
        command=argv,
    ):
        if chunk.type == "stderr":
            stderr += (
                chunk.data
                if isinstance(chunk.data, bytes)
                else str(chunk.data).encode("utf-8", "replace")
            )
        elif chunk.type == "exit":
            code = int(chunk.returncode or 0)
    if code is None:
        raise RuntimeError(f"rm in sandbox ended without an exit code: {path}")
    if code != 0:
        detail = bytes(stderr).decode("utf-8", "replace").strip()
        raise RuntimeError(f"Failed to delete '{path}': {detail or f'exit code {code}'}")
    return {"success": True, "path": path}


def _run_sync(coro_factory):
    """Run an async rift operation on a dedicated event loop thread."""
    result: list[Any] = []
    error: list[BaseException] = []

    def runner() -> None:
        try:
            result.append(asyncio.run(coro_factory()))
        except BaseException as exc:  # noqa: BLE001 - surface to the caller
            error.append(exc)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join()
    if error:
        raise error[0]
    return result[0] if result else None


def read_file_via_rift(
    *,
    cfg: RiftConfig,
    credential: str,
    sandbox_id: str,
    path: str,
) -> bytes:
    """Synchronous wrapper for :func:`async_read_file_via_rift`."""
    return _run_sync(
        lambda: async_read_file_via_rift(
            cfg=cfg,
            credential=credential,
            sandbox_id=sandbox_id,
            path=path,
        )
    )


def write_file_via_rift(
    *,
    cfg: RiftConfig,
    credential: str,
    sandbox_id: str,
    path: str,
    body: Any,
    size: int,
) -> Dict[str, Any]:
    """Synchronous wrapper for :func:`async_write_file_via_rift`."""
    return _run_sync(
        lambda: async_write_file_via_rift(
            cfg=cfg,
            credential=credential,
            sandbox_id=sandbox_id,
            path=path,
            body=body,
            size=size,
        )
    )


def delete_file_via_rift(
    *,
    cfg: RiftConfig,
    credential: str,
    sandbox_id: str,
    path: str,
    recursive: bool = False,
) -> Dict[str, Any]:
    """Synchronous wrapper for :func:`async_delete_file_via_rift`."""
    return _run_sync(
        lambda: async_delete_file_via_rift(
            cfg=cfg,
            credential=credential,
            sandbox_id=sandbox_id,
            path=path,
            recursive=recursive,
        )
    )


def format_rift_file_error(operation: str, exc: BaseException) -> str:
    """Build a redacted file-operation error message."""
    return redact_text(f"{operation} failed: {type(exc).__name__}: {exc}")
