"""Build context and image index on the shared workspace filesystem.

docker-rt builds in a Jupyter Pod: the daemon and the build sandbox share the
``/workspace`` filesystem, so the context is unpacked there directly and the
image archive, index and metadata sidecars stay on that filesystem. There is no
object-storage client and no storage AK/SK in this path.
"""

from __future__ import annotations

import io
import itertools
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import tarfile
import threading
import time
from pathlib import Path
from typing import Any, NamedTuple

from . import jupyter_env

logger = logging.getLogger("docker_rt.context_staging")

DEFAULT_MOUNT_PATH = "/kaniko/docker-rt-stage"

DEFAULT_PREFIX = ".docker-rt-build"

DEFAULT_WORKSPACE = "/workspace"

SIZE_MARKER = "docker-rt-staged-bytes:"

DEFAULT_SWEEP_MAX_AGE_S = 24 * 3600

_NAME_SAFE = re.compile(r"[^A-Za-z0-9._-]+")

_BUILD_ID_PID = re.compile(r"^\d{8}-\d{6}-(\d+)(?:-\d+)?-[0-9A-Za-z]+$")

_BUILD_SEQ = itertools.count()

class StagingError(RuntimeError):
    """Storage staging is configured but unusable."""

def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()

def local_workspace_ready() -> bool:
    """Whether this daemon can write the context straight to the shared FS.

    Two conditions, both cheap and both re-checked per build:

    1. the daemon's ``HOSTNAME`` follows the Jupyter Pod naming rule
       (``jupyter`` / ``jupyterlab`` optionally followed by ``-<pod suffix>``;
       see :mod:`jupyter_env`);
    2. the staging workspace (``DOCKER_RT_BUILD_STAGING_WORKSPACE``, default
       ``/workspace``) exists and is writable.
    """
    if not jupyter_env.is_jupyterlab_terminal():
        return False
    workspace = staging_workspace()
    return os.path.isdir(workspace) and os.access(workspace, os.W_OK)

def staging_mount_path() -> str:
    return _env("DOCKER_RT_BUILD_STAGING_MOUNT", DEFAULT_MOUNT_PATH) or DEFAULT_MOUNT_PATH

def staging_prefix() -> str:
    """Workspace-relative directory holding staged contexts."""
    raw = _env("DOCKER_RT_BUILD_STAGING_PREFIX", DEFAULT_PREFIX) or DEFAULT_PREFIX
    return raw.strip("/")

def staging_workspace() -> str:
    """Absolute workspace path the mount is rooted at (must exist already)."""
    raw = _env("DOCKER_RT_BUILD_STAGING_WORKSPACE", DEFAULT_WORKSPACE) or DEFAULT_WORKSPACE
    return "/" + raw.strip("/")

def new_build_id() -> str:
    """A per-build directory name: unique, sortable, filesystem- and S3-safe.

    Deliberately not the sandbox id: the id has to exist *before* the sandbox is
    created (the object must be in place for the mount to see it), and it has to
    survive a retry that re-creates the sandbox.

    Uniqueness is built from three layers, because a collision here means one
    build's ``rm -rf`` or ``delete_folder`` can hit another build's context:

    ``stamp``
        second-resolution UTC, the sortable part — and what the sweeper reads.
    ``pid``
        the daemon the build belongs to. The same for *every* concurrent build
        (one daemon process serves them all), so on its own it proves nothing.
    ``seq``
        a process-wide counter. This is what actually makes concurrent builds in
        one daemon safe: with it, two ids minted by the same process cannot be
        equal, no matter how close together they are minted.
    ``salt``
        keeps two daemons that reuse a pid in the same second apart.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    pid = os.getpid()
    seq = next(_BUILD_SEQ)
    salt = secrets.token_hex(3)
    return _NAME_SAFE.sub("-", f"{stamp}-{pid}-{seq}-{salt}")

def parse_build_id_pid(build_id: str) -> int | None:
    """The pid a :func:`new_build_id` value was minted in, or ``None``.

    The sweeper uses this to decide whether a leftover directory can still
    belong to a running daemon. ``None`` means "cannot attribute it", which is
    treated as "leave it alone".
    """
    match = _BUILD_ID_PID.match((build_id or "").strip())
    return int(match.group(1)) if match else None

class StagingPlan(NamedTuple):
    """Where one build's context lives, on both sides of the mount."""

    build_id: str
    archive: str
    prefix: str
    workspace: str
    mount_path: str

    @property
    def rel_dir(self) -> str:
        """``<prefix>/<build-id>`` — relative to the user's workspace."""
        return f"{self.prefix}/{self.build_id}"

    @property
    def host_path(self) -> str:
        """Mount **source** passed to the sandbox API (``<workspace>/<prefix>``).

        The middleware turns ``/workspace/<rel>`` into the JuiceFS subPath
        ``<uid>/<rel>``; the mount is rooted at the prefix so each build can
        ``rm -rf`` its own directory (which a mount of the build dir could not).
        """
        return f"{self.workspace}/{self.prefix}"

    @property
    def object_dir(self) -> str:
        """Storage key prefix for this build (bucket-relative)."""
        return self.rel_dir

    @property
    def object_key(self) -> str:
        return f"{self.object_dir}/{self.archive}"

    @property
    def staged_path(self) -> str:
        """Where the sandbox sees the archive (``<mount>/<build-id>/<archive>``)."""
        return f"{self.mount_path}/{self.build_id}/{self.archive}"

    @property
    def staged_dir(self) -> str:
        """The per-build directory the sandbox deletes after copying."""
        return f"{self.mount_path}/{self.build_id}"

    @property
    def rel_context_dir(self) -> str:
        """``<prefix>/<build-id>/context`` — the unpacked context, workspace-relative."""
        return f"{self.rel_dir}/context"

    @property
    def host_context(self) -> str:
        """Where the local route unpacks the context, on the daemon host."""
        return f"{self.host_path}/{self.build_id}/context"

    @property
    def staged_context(self) -> str:
        """The unpacked context as the sandbox sees it through the mount."""
        return f"{self.mount_path}/{self.build_id}/context"

def plan_staging(*, archive: str) -> StagingPlan:
    return StagingPlan(
        build_id=new_build_id(),
        archive=archive or "context.tar.gz",
        prefix=staging_prefix(),
        workspace=staging_workspace(),
        mount_path=staging_mount_path(),
    )

def mount_spec(plan: StagingPlan) -> dict[str, Any]:
    """One ``HostConfig.Mounts`` entry the build sandbox is created with.

    Writability is required: the sandbox deletes its own staged directory, and
    ``read_only`` is client-controlled (``VolumeMount(..., read_only=False)``).
    """
    return {
        "Source": plan.host_path,
        "Target": plan.mount_path,
        "ReadOnly": False,
    }

def stage_in_script(plan: StagingPlan, *, workdir: str, expected_size: int) -> str:
    """Copy the staged archive into kaniko's workdir, verify it, then delete it.

    One exec does all three so there is no window where the build could start
    against a half-copied context, and no window where a multi-GB object sits in
    the user's storage after it has already been consumed.

    The size check is the point of the whole exercise: ``cp`` can silently
    produce a short file (mount not actually writable / read error), and a
    truncated ``context.tar.gz`` would surface much later as an unrelated kaniko
    error. ``wc -c <file`` is POSIX and works in the busybox shell the builder
    image ships.
    """
    q = shlex.quote
    target = f"{workdir}/{plan.archive}"
    return (
        "set -e; "
        f"mkdir -p {q(workdir)}; "
        f"cp -f {q(plan.staged_path)} {q(target)}; "
        f"n=$(wc -c < {q(target)} | tr -d ' '); "
        f'if [ "$n" != "{int(expected_size)}" ]; then '
        f'echo "staged context truncated: got $n bytes, expected '
        f'{int(expected_size)}" >&2; exit 9; fi; '
        # Stage-1 cleanup: the archive (and its directory) is consumed by now.
        f"rm -rf {q(plan.staged_dir)}; "
        f'echo "{SIZE_MARKER}$n"'
    )

def parse_staged_size(stdout: str) -> int | None:
    """Read the size the stage-in script reported (``None`` if absent)."""
    for line in reversed((stdout or "").splitlines()):
        if SIZE_MARKER in line:
            tail = line.split(SIZE_MARKER, 1)[1].strip()
            try:
                return int(tail)
            except ValueError:
                return None
    return None

# --------------------------------------------------------------------------
# workspace image archives — index and metadata sidecars (local filesystem)
# --------------------------------------------------------------------------

IMAGE_META_SUFFIX = ".meta.json"
_TAR_TAIL_WINDOW = 64 * 1024
IMAGE_INDEX_OBJECT = "docker_images/index.json"
IMAGE_INDEX_VERSION = 1

_SIZE_UNITS = ("B", "kB", "MB", "GB", "TB", "PB", "EB")


def human_size(size: int) -> str:
    """Bytes → the same readable string the Docker CLI shows (``12.3kB``)."""
    value = float(size or 0)
    for unit in _SIZE_UNITS:
        if abs(value) < 1000 or unit == _SIZE_UNITS[-1]:
            return f"{value:.3g}{unit}"
        value /= 1000


_INDEX_LOCK = threading.Lock()
_INDEX_CACHE_LOCK = threading.Lock()
_INDEX_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_INDEX_CACHE_TTL_S = 60.0


def _workspace_root() -> Path:
    return Path(staging_workspace())


def _images_prefix() -> str:
    return IMAGE_INDEX_OBJECT.rsplit("/", 1)[0]


def _images_dir() -> Path:
    return _workspace_root() / _images_prefix()


def _workspace_path(object_name: str) -> Path:
    return _workspace_root() / object_name


def normalize_archive_key(key: str) -> str:
    """把历史 archive key 还原成 workspace 相对路径。

    早期构建把 ``/workspace/docker_images/x.tar`` 去掉头斜杠写成了
    ``workspace/docker_images/x.tar``，而读取方都按 workspace 相对路径拼接，
    拼出来是 ``/workspace/workspace/...``，push 时找不到归档。绝对路径与带
    workspace 前缀的旧值统一在这里还原。
    """
    raw = (key or "").strip()
    if not raw:
        return ""
    root = _workspace_root()
    if raw.startswith("/"):
        try:
            return Path(raw).relative_to(root).as_posix()
        except ValueError:
            raw = raw.lstrip("/")
    head, sep, rest = raw.partition("/")
    if sep and rest and head in {root.name, Path(DEFAULT_WORKSPACE).name}:
        return rest
    return raw


def _index_key(cluster: str | None) -> str:
    return f"{cluster or ''}@{staging_workspace()}"


def _drop_index_cache(cluster: str | None) -> None:
    with _INDEX_CACHE_LOCK:
        _INDEX_CACHE.pop(_index_key(cluster), None)


def image_meta_object_name(tag: str) -> str:
    """``docker.io/ns/app:1`` → ``docker_images/docker.io_ns_app_1.tar.meta.json``."""
    from .kaniko import image_archive_name

    return f"{_images_prefix()}/{image_archive_name(tag)}{IMAGE_META_SUFFIX}"


def image_archive_object_name(tag: str) -> str:
    """Workspace-relative archive path a build writes for ``tag``."""
    from .kaniko import image_archive_name

    return f"{_images_prefix()}/{image_archive_name(tag)}"


def _write_json(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def write_image_meta(
    *,
    tag: str,
    digest: str = "",
    config_digest: str = "",
    size: int = 0,
    cluster: str | None = None,
) -> None:
    """Write the metadata sidecar beside the archive on the shared workspace."""
    del cluster  # the workspace filesystem is the single source
    path = _workspace_path(image_meta_object_name(tag))
    payload = {
        "tags": [tag],
        "digest": digest,
        "config_digest": config_digest,
        "size": int(size or 0),
        "created": int(time.time()),
        "archive": image_archive_object_name(tag),
    }
    if path.is_file():
        existing = _read_json(path)
        tags = [str(t) for t in existing.get("tags") or [] if t]
        if tag not in tags:
            tags.append(tag)
        payload["tags"] = tags
    _write_json(path, json.dumps(payload, ensure_ascii=False))


def append_image_meta_tags(
    *,
    archive: str,
    tags: list[str],
    entry: dict[str, Any] | None = None,
    cluster: str | None = None,
) -> bool:
    """Merge new tags into ``<archive>.meta.json`` on the shared workspace."""
    del cluster
    archive = normalize_archive_key(archive)
    if not archive:
        logger.warning("append_image_meta_tags called without an archive key")
        return False
    path = _workspace_path(f"{archive}{IMAGE_META_SUFFIX}")
    payload = _read_json(path)
    current = [str(t) for t in payload.get("tags") or [] if t]
    for tag in tags:
        if not tag:
            continue
        if any(tags_equivalent(tag, existing) for existing in current):
            continue
        current.append(tag)
    payload["tags"] = current
    if entry:
        for field in ("digest", "config_digest", "size", "created"):
            if field not in payload and entry.get(field) is not None:
                payload[field] = entry[field]
    payload.setdefault("archive", archive)
    try:
        _write_json(path, json.dumps(payload, ensure_ascii=False))
    except OSError as exc:
        logger.warning("could not write image meta %s: %s", path, exc)
        return False
    return True


def _parse_repo_tags(tail: bytes) -> list[str]:
    marker = tail.rfind(b'"RepoTags"')
    if marker < 0:
        return []
    start = tail.find(b"[", marker)
    if start < 0:
        return []
    depth = 0
    for index in range(start, len(tail)):
        char = tail[index : index + 1]
        if char == b"[":
            depth += 1
        elif char == b"]":
            depth -= 1
            if depth == 0:
                try:
                    tags = json.loads(tail[start : index + 1].decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    return []
                return [str(t) for t in tags if t]
    return []


def _tags_from_tar_tail(path: Path, size: int) -> list[str]:
    window = min(max(size, 0), _TAR_TAIL_WINDOW)
    if window <= 0:
        return []
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, size - window))
            return _parse_repo_tags(handle.read())
    except OSError as exc:
        logger.debug("tail read failed for %s: %s", path, exc)
        return []


def _inspect_archive(path: Path) -> list[dict[str, Any]]:
    """Tags/digest/size for one local archive: sidecar first, tar tail second."""
    tags: list[str] = []
    digest = ""
    config_digest = ""
    created: int | None = None
    try:
        size = path.stat().st_size
    except OSError:
        return []
    sidecar = path.with_name(path.name + IMAGE_META_SUFFIX)
    meta = _read_json(sidecar) if sidecar.is_file() else {}
    if meta:
        tags = [str(t) for t in meta.get("tags") or [] if t]
        digest = str(meta.get("digest") or "")
        config_digest = str(meta.get("config_digest") or "")
        created = int(meta.get("created") or 0) or None
        size = size or int(meta.get("size") or 0)
    if not tags:
        tags = _tags_from_tar_tail(path, size)
        created = created or int(path.stat().st_mtime)
    if not tags:
        logger.warning("cannot read tags from %s; skipping it in docker images", path)
        return []
    archive = path.relative_to(_workspace_root()).as_posix()
    return [
        {
            "tag": tag,
            "digest": digest,
            "config_digest": config_digest,
            "size": size,
            "size_human": human_size(size),
            "archive": archive,
            "created": created,
        }
        for tag in tags
    ]


def _scan_workspace_images(cluster: str | None = None) -> list[dict[str, Any]]:
    del cluster
    directory = _images_dir()
    try:
        archives = sorted(directory.glob("*.tar"))
    except OSError:
        return []
    images: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path in archives:
        try:
            found = _inspect_archive(path)
        except Exception as exc:  # noqa: BLE001 - one archive must not fail the scan
            logger.warning("cannot inspect %s: %s", path, exc)
            continue
        for entry in found:
            if entry["tag"] in seen:
                continue
            seen.add(entry["tag"])
            images.append(entry)
    images.sort(key=lambda entry: entry["tag"])
    return images


def _index_doc(images: list[dict[str, Any]], *, complete: bool) -> dict[str, Any]:
    return {
        "version": IMAGE_INDEX_VERSION,
        "generated_at": int(time.time()),
        "complete": bool(complete),
        "images": list(images),
    }


def _write_image_index(
    images: list[dict[str, Any]], *, complete: bool, cluster: str | None
) -> dict[str, Any]:
    doc = _index_doc(images, complete=complete)
    with _INDEX_CACHE_LOCK:
        _INDEX_CACHE[_index_key(cluster)] = (time.time(), doc)
    _write_json(
        _workspace_path(IMAGE_INDEX_OBJECT),
        json.dumps(doc, ensure_ascii=False),
    )
    return doc


def write_image_index(
    images: list[dict[str, Any]] | None = None,
    *,
    complete: bool = True,
    cluster: str | None = None,
) -> dict[str, Any]:
    """Write ``docker_images/index.json``; no ``images`` means scan first."""
    with _INDEX_LOCK:
        if images is None:
            images = _scan_workspace_images(cluster)
            complete = True
        return _write_image_index(images, complete=complete, cluster=cluster)


def _with_human_sizes(doc: dict[str, Any]) -> dict[str, Any]:
    for entry in doc.get("images") or []:
        if isinstance(entry, dict) and "size_human" not in entry:
            entry["size_human"] = human_size(int(entry.get("size") or 0))
    return doc


def read_image_index(cluster: str | None = None) -> dict[str, Any] | None:
    """The persisted local image index, or ``None`` when absent."""
    key = _index_key(cluster)
    with _INDEX_CACHE_LOCK:
        hit = _INDEX_CACHE.get(key)
        if hit is not None and time.time() - hit[0] <= _INDEX_CACHE_TTL_S:
            return hit[1]
    path = _workspace_path(IMAGE_INDEX_OBJECT)
    try:
        doc = json.loads(path.read_text(encoding="utf-8") or "null")
    except (OSError, ValueError):
        return None
    if not (isinstance(doc, dict) and isinstance(doc.get("images"), list)):
        return None
    doc = _with_human_sizes(doc)
    # 旧构建/旧 tag 可能把 archive 写成 ``workspace/docker_images/...``：
    # 所有消费方都按 workspace 相对路径拼，读的时候统一纠正。
    for entry in doc.get("images") or []:
        if isinstance(entry, dict) and entry.get("archive"):
            entry["archive"] = normalize_archive_key(str(entry["archive"]))
    with _INDEX_CACHE_LOCK:
        _INDEX_CACHE[key] = (time.time(), doc)
    return doc


def _tag_variants(ref: str) -> set[str]:
    """同一引用的等价写法：只折叠 Docker Hub 的 ``docker.io/`` 与 ``library/`` 前缀。

    不能按最后一段做等价：``alice/app:1``、``bob/app:1``、``app:1`` 是三个不同的
    tag。折叠成同一组会让 ``docker tag`` 静默变成 no-op，push 时又退回归档里记录的
    旧名字（例如把 ``jiangwc3439/app`` 推成 ``docker.io/library/app``）。
    """
    raw = (ref or "").strip()
    if not raw:
        return set()
    last = raw.rsplit("/", 1)[-1]
    if ":" not in last:
        raw = f"{raw}:latest"
    out = {raw}
    repo, _, tag = raw.rpartition(":")
    if repo.startswith("docker.io/"):
        rest = repo[len("docker.io/"):]
        out.add(f"{rest}:{tag}")
        if rest.startswith("library/"):
            out.add(f"{rest[len('library/'):]}:{tag}")
    elif repo.startswith("library/"):
        out.add(f"{repo[len('library/'):]}:{tag}")
        out.add(f"docker.io/{repo}:{tag}")
    elif "/" not in repo:
        # 单段短名按 Docker 规则等价于 Docker Hub 官方命名空间
        out.add(f"library/{repo}:{tag}")
        out.add(f"docker.io/library/{repo}:{tag}")
    return out


def tags_equivalent(left: str, right: str) -> bool:
    return bool(_tag_variants(left) & _tag_variants(right))


def lookup_image_archive(
    tag: str, cluster: str | None = None
) -> dict[str, Any] | None:
    doc = read_image_index(cluster)
    if not doc:
        return None
    images = [e for e in doc.get("images") or [] if e.get("tag")]
    for entry in images:
        if str(entry.get("tag")) == tag:
            return entry
    wanted = _tag_variants(tag)
    hits = [
        entry
        for entry in images
        if wanted & _tag_variants(str(entry.get("tag") or ""))
    ]
    archives = {entry.get("archive") for entry in hits}
    return hits[0] if len(archives) == 1 else None


def archive_size(archive: str, cluster: str | None = None) -> int | None:
    del cluster
    try:
        return _workspace_path(archive).stat().st_size
    except OSError:
        return None


def set_image_index_size(
    tag: str, size: int, cluster: str | None = None
) -> bool:
    wanted = _tag_variants(tag)
    with _INDEX_LOCK:
        doc = read_image_index(cluster)
        if not doc:
            return False
        changed = False
        for entry in doc.get("images") or []:
            if not isinstance(entry, dict):
                continue
            entry_tag = str(entry.get("tag") or "")
            if entry_tag != tag and not (_tag_variants(entry_tag) & wanted):
                continue
            if int(entry.get("size") or 0) != int(size):
                entry["size"] = int(size)
                entry["size_human"] = human_size(int(size))
                changed = True
        if not changed:
            return False
        _write_image_index(
            doc.get("images") or [],
            complete=bool(doc.get("complete", True)),
            cluster=cluster,
        )
        return True


def remove_image_from_index(
    *,
    tags: list[str] | None = None,
    cluster: str | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    wanted = {str(tag) for tag in (tags or []) if tag}
    if not wanted:
        return [], set()
    wanted_variants: set[str] = set()
    for tag in wanted:
        wanted_variants |= _tag_variants(tag)
    with _INDEX_LOCK:
        doc = read_image_index(cluster)
        if not doc:
            return [], set()
        kept: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []
        for item in doc.get("images") or []:
            if not isinstance(item, dict):
                continue
            item_tag = str(item.get("tag") or "")
            if item_tag in wanted or (_tag_variants(item_tag) & wanted_variants):
                removed.append(dict(item))
                continue
            kept.append(item)
        live = {
            str(item.get("archive") or "")
            for item in kept
            if item.get("archive")
        }
        if not removed:
            return [], live
        _write_image_index(
            kept, complete=bool(doc.get("complete", True)), cluster=cluster
        )
        return removed, live


def upsert_image_index(
    *,
    tags: list[str] | None = None,
    tag: str = "",
    archive: str,
    digest: str = "",
    config_digest: str = "",
    size: int = 0,
    created: int | None = None,
    cluster: str | None = None,
) -> dict[str, Any]:
    wanted = [t for t in (tags or []) if t] or ([tag] if tag else [])
    if not wanted:
        raise ValueError("upsert_image_index needs at least one tag")
    stamp = created or int(time.time())
    entries = [
        {
            "tag": name,
            "digest": digest,
            "config_digest": config_digest,
            "size": int(size or 0),
            "size_human": human_size(int(size or 0)),
            "archive": archive,
            "created": stamp,
        }
        for name in wanted
    ]
    with _INDEX_LOCK:
        doc = read_image_index(cluster)
        wanted_set = set(wanted)
        size_int = int(size or 0)
        images: list[dict[str, Any]] = []
        for item in (doc or {}).get("images") or []:
            item_tag = str(item.get("tag") or "")
            if item_tag in wanted_set:
                continue
            if str(item.get("archive")) == archive:
                refreshed = dict(item)
                refreshed.update(
                    {
                        "digest": digest or str(item.get("digest") or ""),
                        "config_digest": config_digest or str(item.get("config_digest") or ""),
                        "size": size_int or int(item.get("size") or 0),
                        "size_human": human_size(size_int or int(item.get("size") or 0)),
                        "created": stamp,
                    }
                )
                images.append(refreshed)
                continue
            images.append(item)
        images.extend(entries)
        images.sort(key=lambda item: str(item.get("tag") or ""))
        complete = bool(doc.get("complete", True)) if doc is not None else False
        return _write_image_index(images, complete=complete, cluster=cluster)


def add_image_tag(
    *,
    source_entry: dict[str, Any],
    target_tag: str,
    cluster: str | None = None,
) -> dict[str, Any]:
    entry = dict(source_entry)
    entry["tag"] = target_tag
    entry["size"] = int(entry.get("size") or 0)
    entry["size_human"] = human_size(entry["size"])
    wanted = _tag_variants(target_tag)
    with _INDEX_LOCK:
        doc = read_image_index(cluster)
        images = [
            item
            for item in (doc or {}).get("images") or []
            if not (_tag_variants(str(item.get("tag") or "")) & wanted)
        ]
        images.append(entry)
        images.sort(key=lambda item: str(item.get("tag") or ""))
        complete = bool(doc.get("complete", True)) if doc is not None else False
        _write_image_index(images, complete=complete, cluster=cluster)
    return entry


def list_workspace_images(
    cluster: str | None = None, *, refresh: bool = False
) -> list[dict[str, Any]]:
    """One entry per archive under ``/workspace/docker_images``."""
    if not refresh:
        doc = read_image_index(cluster)
        if doc is not None and doc.get("complete", True):
            return list(doc.get("images") or [])
    with _INDEX_LOCK:
        if not refresh:
            doc = read_image_index(cluster)
            if doc is not None and doc.get("complete", True):
                return list(doc.get("images") or [])
        images = _scan_workspace_images(cluster)
        doc = _write_image_index(images, complete=True, cluster=cluster)
        return list(doc.get("images") or [])


def sweep_enabled() -> bool:
    return (_env("DOCKER_RT_BUILD_STAGING_SWEEP", "true") or "").strip().lower() not in {
        "0",
        "false",
        "no",
    }


def sweep_max_age_s() -> int:
    try:
        return max(0, int(_env("DOCKER_RT_BUILD_STAGING_SWEEP_MAX_AGE_S", str(DEFAULT_SWEEP_MAX_AGE_S))))
    except ValueError:
        return DEFAULT_SWEEP_MAX_AGE_S


def _pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True

CONTEXT_MARKER = "docker-rt-context-ok:"

def _extract_safely(tar: tarfile.TarFile, dest: str) -> int:
    """Extract ``tar`` into ``dest``, refusing anything that would escape it.

    ``docker build`` members are relative by construction, but this content
    arrives over an API — treating it as trusted would be a way to write
    anywhere on the shared filesystem. Absolute names and ``..`` are rejected,
    as are links pointing outside; links that stay inside are kept, because a
    real build context may legitimately contain them.

    Returns the number of members written.
    """
    base = os.path.realpath(dest)
    written = 0
    for member in tar:
        target = os.path.realpath(os.path.join(dest, member.name))
        if target != base and not target.startswith(base + os.sep):
            raise StagingError(
                f"refusing to unpack {member.name!r} outside {dest}"
            )
        if member.issym():
            # Relative to the symlink's own directory.
            link = os.path.realpath(
                os.path.join(os.path.dirname(target), member.linkname)
            )
        elif member.islnk():
            # Hard links are relative to the archive root.
            link = os.path.realpath(os.path.join(base, member.linkname))
        else:
            link = None
        if link is not None and link != base and not link.startswith(base + os.sep):
            raise StagingError(
                f"refusing to unpack link {member.name!r} -> {member.linkname!r}"
            )
        # 与 archive.py 的 _validate_tar 对齐：构建上下文不需要设备节点/FIFO，
        # 守护进程以 root 运行时它们会被真实创建。
        if member.ischr() or member.isblk() or member.isfifo():
            raise StagingError(
                f"refusing to unpack special file {member.name!r}"
            )
        tar.extract(member, dest)
        written += 1
    return written

class LocalStager:
    """Unpack the context onto the shared workspace filesystem.

    This is the only supported build route: the daemon runs in JupyterLab (see
    :mod:`jupyter_env`), its ``/workspace`` **is** the JuiceFS the build sandbox
    mounts, so the context is unpacked *here*, once, and kaniko then builds out
    of that directory through the mount (``--context dir://…``). Nothing is
    uploaded, nothing is copied inside the sandbox, and no archive is produced.

    Why unpack rather than ship an archive: a ``context.tar.gz`` costs a gzip
    pass, a multi-gigabyte write, a second copy inside the sandbox and an
    untar by kaniko. A directory costs one unpack and is read in place. The
    layout is ``<prefix>/<build-id>/context/`` — the very path the sandbox's
    mount exposes as :attr:`StagingPlan.staged_context`.

    ``.dockerignore`` semantics are unaffected: the Docker CLI already applied
    it when it assembled the tar, so what lands here is exactly what the
    client would have built.
    """

    def __init__(self, plan: StagingPlan) -> None:
        self.plan = plan
        self._staged = False

    @property
    def build_dir(self) -> str:
        """``<workspace>/<prefix>/<build-id>`` — this build's own directory."""
        return os.path.join(self.plan.workspace, self.plan.rel_dir)

    @property
    def context_dir(self) -> str:
        """``<workspace>/<prefix>/<build-id>/context`` — the unpacked context."""
        return os.path.join(self.plan.workspace, self.plan.rel_context_dir)

    def describe(self) -> str:
        """One-line human description, safe to print before unpacking."""
        return self.context_dir

    @property
    def staged(self) -> bool:
        """Whether something of ours may still be sitting in the workspace."""
        return self._staged

    def unpack(self, raw_tar: bytes) -> None:
        """Extract an **uncompressed** context tar into :attr:`context_dir`.

        Built beside the final directory and renamed into place, so the sandbox
        can never observe a half-extracted context — the same guarantee the
        storage gateway gives by only publishing a completed object. Raises
        :class:`StagingError` / ``OSError`` on failure; the caller decides
        whether that is fatal.
        """
        os.makedirs(self.build_dir, exist_ok=True)
        partial = self.context_dir + ".part"
        shutil.rmtree(partial, ignore_errors=True)
        os.makedirs(partial)
        try:
            with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tar:
                written = _extract_safely(tar, partial)
            if written <= 0:
                raise StagingError("the build context archive was empty")
        except Exception:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        shutil.rmtree(self.context_dir, ignore_errors=True)
        os.replace(partial, self.context_dir)
        self._staged = True

    def cleanup(self) -> bool:
        """Remove this build's directory. Idempotent; never raises.

        Unconditional rather than gated on ``staged``: an unpack that failed
        halfway still leaves the directory (and its ``.part`` tree) behind, and
        the daemon's ``finally`` is the only thing that comes back for it.
        """
        try:
            shutil.rmtree(self.build_dir)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(
                "could not clean up the locally staged build context %s: %s",
                self.build_dir,
                exc,
            )
            return False
        self._staged = False
        return True

def verify_context_script(plan: StagingPlan) -> str:
    """Assert the unpacked context is visible through the mount — one short exec.

    The local route's replacement for the byte-size check, and it exists for
    the same reason: a mount that is not actually the workspace (a wrong
    ``subPath``, a sandbox that cannot see the shared filesystem) has to be
    caught **before** kaniko starts, otherwise it surfaces as a
    ``COPY …: no such file`` error that reads like a broken Dockerfile.
    """
    q = shlex.quote
    ctx = plan.staged_context
    return (
        "set -e; "
        f"test -d {q(ctx)}; "
        f"n=$(ls -A {q(ctx)} | wc -l); "
        'if [ "$n" -le 0 ]; then echo "the unpacked context is empty" >&2; exit 9; fi; '
        f'echo "{CONTEXT_MARKER}$n"'
    )

def parse_context_entries(stdout: str) -> int | None:
    """Read the entry count :func:`verify_context_script` reported."""
    for line in reversed((stdout or "").splitlines()):
        if CONTEXT_MARKER in line:
            try:
                return int(line.split(CONTEXT_MARKER, 1)[1].strip())
            except ValueError:
                return None
    return None

def sweep_local_stale_staging(
    *,
    dead_pid: int | None = None,
    workspace: str | None = None,
    prefix: str | None = None,
    max_age_s: int | None = None,
    now: float | None = None,
) -> list[str]:
    """Remove locally staged build contexts left behind by a dead daemon.

    A ``kill -9`` skips the build's ``finally`` and leaves a multi-GB directory
    in the user's workspace. The watcher runs on the same host, so a plain
    filesystem walk is enough — leftovers are attributed by the pid embedded in
    the build id:

    1. the build id names ``dead_pid`` — the process the caller watched exit;
    2. the build id names a pid that is no longer running (an older crash);
    3. the build id cannot be attributed, and the directory is older than
       ``max_age_s``.

    Rule 2 is machine-local by nature (pids only collide across *different*
    hosts, where a local route could not have written anything in the first
    place — a laptop daemon has no ``<workspace>/<prefix>`` and the walk is a
    no-op), so the risk it carries is narrower than the storage sweep's.

    Never raises. Returns the build ids removed.
    """
    if not sweep_enabled():
        logger.debug("staging sweep disabled by DOCKER_RT_BUILD_STAGING_SWEEP")
        return []

    prefix = (prefix if prefix is not None else staging_prefix()).strip("/")
    if not prefix:
        return []
    root = os.path.join(
        workspace if workspace is not None else staging_workspace(), prefix
    )
    age_limit = sweep_max_age_s() if max_age_s is None else max(0, max_age_s)
    now = time.time() if now is None else now

    try:
        entries = os.listdir(root)
    except OSError:
        # No such directory (the normal case for a daemon that never used the
        # local route) or not readable: nothing here could be ours.
        return []

    swept: list[str] = []
    for name in sorted(entries):
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            # This layout only ever creates directories. Anything else was not
            # written by us, so deleting it would be guesswork.
            logger.warning("leaving unexpected file %s alone", path)
            continue

        pid = parse_build_id_pid(name)
        if pid is not None:
            if pid != dead_pid and _pid_alive(pid):
                logger.debug("keeping %s: build id names live pid %s", path, pid)
                continue
        else:
            try:
                age = now - os.path.getmtime(path)
            except OSError:
                logger.warning("leaving %s alone: cannot read its age", path)
                continue
            if age <= age_limit:
                logger.warning(
                    "leaving unattributable staging directory %s "
                    "(age %.0fs, limit %ss)",
                    path,
                    age,
                    age_limit,
                )
                continue

        try:
            shutil.rmtree(path)
        except OSError as exc:
            logger.warning("could not remove staged context %s: %s", path, exc)
            continue
        swept.append(name)
        logger.info("removed leftover staged build context %s", path)

    if swept:
        logger.info("%d leftover staged build context(s) removed", len(swept))
    return swept
