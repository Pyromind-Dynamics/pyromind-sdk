"""Docker image listing / inspect payloads (templates / known images).

只负责「名字 ↔ Docker 资源」的转换；路由在 ``aio_server`` 里。
"""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timezone
from typing import Any, Iterable

from ..backend.buildkit import looks_fully_qualified, normalize_for_registry


def image_id(name: str, config_digest: str = "") -> str:
    """The image ID: the config digest when known, else the legacy tag hash."""
    if config_digest:
        # Docker Id 统一带 sha256: 前缀；sidecar/索引里偶有裸 hex。
        return (
            config_digest
            if config_digest.startswith("sha256:")
            else f"sha256:{config_digest}"
        )
    return f"sha256:{hashlib.sha256(name.encode()).hexdigest()}"


def _strip_sha256(value: str) -> str:
    prefix = "sha256:"
    return value[len(prefix):] if value.startswith(prefix) else value


# Docker 的 distribution/reference 规则（只实现 docker tag 目标需要的部分）。
_TARGET_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_DOMAIN_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*"
    r"(?::[0-9]+)?$"
)
_PATH_COMPONENT_RE = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*$")
_REF_MAX = 255


def parse_target_reference(repo: str, tag: str) -> tuple[str | None, str | None]:
    """把 ``docker tag`` 的 ``repo`` / ``tag`` query 解析成规范目标引用。

    返回 ``(target, error)``。repo 里可能已经带了 tag（直接调用 API 时），
    显式 ``tag`` 参数优先；两者都没有时补 ``latest``（与 Docker CLI 一致）。
    target 不做 ACR 静默改名：名字是用户要的东西，改名只会让 push 对不上。
    """
    raw = (repo or "").strip()
    if not raw:
        return None, "repository name must have at least one component"
    if "@" in raw:
        # docker tag 的目标只能是 repo[:tag]，digest 不是可写的引用。
        return None, "invalid reference format"

    last = raw.rsplit("/", 1)[-1]
    embedded = ""
    if ":" in last:
        raw, _, embedded = raw.rpartition(":")

    chosen = (tag or "").strip() or embedded or "latest"
    if not _TARGET_TAG_RE.match(chosen):
        return None, "invalid reference format"
    if not raw:
        return None, "repository name must have at least one component"
    if len(raw) > _REF_MAX:
        return None, "repository name must not be more than 255 characters"

    rest = raw
    first = raw.split("/", 1)[0]
    if first.startswith("[") and "]" in first:
        # IPv6 主机（[::1]:5000/app）：looks_fully_qualified 只认点/单冒号，
        # 不先识别方括号会把整段当成仓库路径。push 侧已支持这种写法。
        host, _, rest = raw.partition("/")
        if not re.match(r"^\[[0-9A-Fa-f:.]+\](?::[0-9]+)?$", host):
            return None, "invalid reference format"
    elif looks_fully_qualified(raw):
        host, _, rest = raw.partition("/")
        if not _DOMAIN_RE.match(host):
            return None, "invalid reference format"
    if not rest:
        return None, "repository name must have at least one component"

    for component in rest.split("/"):
        if component != component.lower():
            return None, "invalid reference format: repository name must be lowercase"
        if not _PATH_COMPONENT_RE.match(component):
            return None, "invalid reference format"
    return f"{raw}:{chosen}", None


def _repo_tag(name: str) -> str:
    if ":" in name.rsplit("/", 1)[-1]:
        return name
    return f"{name}:latest"


def to_image_summary(
    name: str,
    *,
    created: int | None = None,
    size: int = 0,
    config_digest: str = "",
    repo_digests: Iterable[str] | None = None,
) -> dict[str, Any]:
    return {
        "Containers": -1,
        "Created": created or int(time.time()),
        "Id": image_id(name, config_digest),
        "Labels": None,
        "ParentId": "",
        "RepoDigests": list(repo_digests or []),
        "RepoTags": [_repo_tag(name)],
        "SharedSize": -1,
        "Size": int(size or 0),
    }


def to_image_inspect(
    name: str,
    *,
    created: float | None = None,
    size: int = 0,
    config_digest: str = "",
    repo_digests: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Stub ImageInspect used by docker-py ``images.list()`` → ``inspect_image``."""
    ts = created if created is not None else time.time()
    created_iso = datetime.fromtimestamp(ts, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    iid = image_id(name, config_digest)
    tag = _repo_tag(name)
    return {
        "Id": iid,
        "RepoTags": [tag],
        "RepoDigests": list(repo_digests or []),
        "Parent": "",
        "Comment": "",
        "Created": created_iso,
        "DockerVersion": "24.0.0-docker-rt",
        "Author": "",
        "Architecture": "amd64",
        "Os": "linux",
        "Size": int(size or 0),
        "VirtualSize": int(size or 0),
        "GraphDriver": {"Name": "docker-rt", "Data": None},
        "RootFS": {"Type": "layers", "Layers": []},
        "Metadata": {"LastTagTime": "0001-01-01T00:00:00Z"},
        "Config": {
            "Hostname": "",
            "Domainname": "",
            "User": "",
            "AttachStdin": False,
            "AttachStdout": False,
            "AttachStderr": False,
            "Tty": False,
            "OpenStdin": False,
            "StdinOnce": False,
            "Env": ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"],
            "Cmd": None,
            "Image": tag,
            "Volumes": None,
            "WorkingDir": "",
            "Entrypoint": None,
            "OnBuild": None,
            "Labels": None,
        },
    }


def _ref_variants(ref: str) -> set[str]:
    """Every spelling of a reference after Docker Hub normalization.

    The CLI sends the name the user typed (``alpine:3.19``), while builds and
    pulls are stored under the canonical form (``docker.io/library/alpine:3.19``);
    the reverse also happens for archived images. Resolution must accept both.
    """
    raw = (ref or "").strip()
    if not raw or raw.startswith("sha256:"):
        return {raw} if raw else set()
    last = raw.rsplit("/", 1)[-1]
    if ":" not in last:
        raw = f"{raw}:latest"
    repo, _, tag = raw.rpartition(":")
    out = {raw}
    if repo.startswith("docker.io/"):
        rest = repo[len("docker.io/"):]
        out.add(f"{rest}:{tag}")
        out.add(f"{rest.rsplit('/', 1)[-1]}:{tag}")
        if "/" not in rest:
            out.add(f"docker.io/library/{rest}:{tag}")
    else:
        first = repo.split("/", 1)[0]
        explicit_registry = "/" in repo and (
            "." in first or ":" in first or first == "localhost"
        )
        if not explicit_registry:
            if "/" in repo:
                out.add(f"docker.io/{repo}:{tag}")
            else:
                out.add(f"docker.io/library/{repo}:{tag}")
    return out


def resolve_image_name(
    ref: str, names: Iterable[str], *, config_digests: dict[str, str] | None = None
) -> str | None:
    """Resolve a name, tag, or ``sha256:…`` id against known image names.

    ``config_digests`` 是 tag → config digest；列表接口报出的 ``Id`` 就是
    config digest，只按 tag 哈希匹配会让 ``docker inspect <Id>`` 落到 404。
    """
    known = list(names)
    if not ref:
        return None
    # Exact name / tag, accepting Docker Hub's short and canonical spellings.
    for candidate in _ref_variants(ref):
        for n in known:
            if candidate == n or candidate == _repo_tag(n):
                return n
    # 名字可能被 registry 规范化过（ACR 不接受连续分隔符等，见
    # buildkit.normalize_for_registry）—— 拿规范化后的形式再比一次，否则
    # `docker inspect <用户写的原名>` 会在 404 和 200 之间飘。
    normalized = normalize_for_registry(ref)
    if normalized != ref:
        for n in known:
            if normalized == n or normalized == _repo_tag(n):
                return n
    # Full or bare content digest. 每个 tag 可能有两个 Id：旧版 tag 哈希与
    # config digest（列表接口下发的是后者），两种都要能解析回来。
    bare = _strip_sha256(ref)
    digests = config_digests or {}
    ids_by_tag: dict[str, set[str]] = {}
    for n in known:
        candidates = {image_id(n)}
        digest = ""
        for spelling in _ref_variants(n) | {n}:
            digest = digests.get(spelling, "")
            if digest:
                break
        if digest:
            candidates.add(image_id(n, digest))
        ids_by_tag[n] = candidates
    for n, ids in ids_by_tag.items():
        if ref in ids or any(bare == _strip_sha256(i) for i in ids):
            return n
    # Short id prefix (docker CLI often uses 12 hex chars)
    if len(bare) >= 12 and all(c in "0123456789abcdef" for c in bare.lower()):
        hits = [
            n
            for n, ids in ids_by_tag.items()
            if any(_strip_sha256(i).startswith(bare.lower()) for i in ids)
        ]
        if len(hits) == 1:
            return hits[0]
    # Untagged ref → :latest
    last = ref.rsplit("/", 1)[-1]
    if ":" not in last:
        candidate = f"{ref}:latest"
        for n in known:
            if n == candidate or _repo_tag(n) == candidate:
                return n
    return None
