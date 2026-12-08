"""Where a build pushes to — per cluster.

The prod clusters do **not** share a registry, and they do not even share how a
repository comes to exist:

================  ======================================  ==================================
cluster           target                                  repository creation
================  ======================================  ==================================
us-west-1/2/3     Docker Hub ``docker.io/<ns>``           created by the registry on push
cn-east-1         阿里云 ACR 企业版（上海）                **must already exist in ACR**
================  ======================================  ==================================

docker-rt never creates ACR repositories or namespaces and never reads registry
credentials from the environment: push credentials come from the Docker CLI
config (``~/.docker/config.json``). If the target repository does not exist, the
push fails and the registry's error is surfaced to the CLI — create it in ACR
first.

Everything is resolved from environment variables at call time (never at import
time) so the same wheel can be deployed to every cluster with a different env.
A cluster that is not listed falls back to :data:`GENERIC_PROFILE`, whose
behaviour is identical to the pre-profile code path: it only honours
``DOCKER_RT_BUILD_REGISTRY``.
"""

from __future__ import annotations

import difflib
import logging
import os
from dataclasses import dataclass
from typing import Mapping

logger = logging.getLogger("docker_rt.registry_push")

DOCKER_HUB_HOST = "docker.io"
# Docker Hub resolves credentials through any of these spellings; buildctl and
# kaniko disagree about which one they look up, so write all of them.
DOCKER_HUB_AUTH_KEYS = (
    "index.docker.io",
    "docker.io",
    "registry-1.docker.io",
    "https://index.docker.io/v1/",
)


class RegistryConfigError(RuntimeError):
    """Raised when the cluster's registry cannot be resolved unambiguously."""


@dataclass(frozen=True)
class RegistryProfile:
    """Per-cluster registry facts."""

    kind: str
    host: str = ""
    public_host: str = ""
    default_namespace: str = ""


CLUSTER_REGISTRY_PROFILES: dict[str, RegistryProfile] = {
    "us-west-1": RegistryProfile(kind="dockerhub", host=DOCKER_HUB_HOST),
    "us-west-2": RegistryProfile(kind="dockerhub", host=DOCKER_HUB_HOST),
    # TODO(us-west-3): assumed Docker Hub, same as us-west-1/2. Replace kind/host
    # if this cluster pushes somewhere else.
    "us-west-3": RegistryProfile(kind="dockerhub", host=DOCKER_HUB_HOST),
    "cn-east-1": RegistryProfile(
        kind="acr",
        host="pyromind-registry-vpc.cn-shanghai.cr.aliyuncs.com",
        public_host="pyromind-registry.cn-shanghai.cr.aliyuncs.com",
        default_namespace="pyromind",
    ),
}

GENERIC_PROFILE = RegistryProfile(kind="generic")


# --------------------------------------------------------------------------
# cluster / prefix resolution
# --------------------------------------------------------------------------


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def normalise_cluster(value: str) -> str:
    """Map a deployment's cluster string onto a profile key.

    The daemon is launched with things like ``PYROMIND_CLUSTER=us-west-1``
    (the ``#…`` suffix marks the environment/stage), while the profile table is
    keyed by the bare cluster id. Also tolerates a full kube context such as
    ``arn:aws:eks:us-west-2:123:cluster/prod``.
    """
    cleaned = (value or "").strip()
    if not cleaned:
        return ""
    cleaned = cleaned.split("#", 1)[0].strip()
    if cleaned in CLUSTER_REGISTRY_PROFILES:
        return cleaned
    for known in CLUSTER_REGISTRY_PROFILES:
        if known and known in cleaned:
            return known
    return cleaned


def current_cluster() -> str:
    """Best-effort cluster identity for profile lookup.

    ``PYROMIND_CLUSTER`` is included deliberately: it is the variable the daemon
    already has (see ``bootstrap.py``) and the user has usually just exported it.
    Ignoring it meant the profile table never matched on a real deployment, so
    every cluster silently fell back to ``GENERIC_PROFILE`` and the push prefix
    had to be hand-set even though the cluster was known.
    """
    for name in ("DOCKER_RT_REGISTRY_CLUSTER", "DOCKER_RT_CLUSTER", "PYROMIND_CLUSTER"):
        value = _env(name)
        if value:
            return normalise_cluster(value)
    context = _env("DOCKER_RT_KUBE_CONTEXT")
    for known in CLUSTER_REGISTRY_PROFILES:
        if known and known in context:
            return known
    return ""


def registry_profile(cluster: str | None = None) -> RegistryProfile:
    key = normalise_cluster(cluster if cluster is not None else current_cluster())
    return CLUSTER_REGISTRY_PROFILES.get(key, GENERIC_PROFILE)


def registry_namespace(profile: RegistryProfile, cluster: str | None = None) -> str:
    """Namespace inside the registry host."""
    explicit = _env("DOCKER_RT_REGISTRY_NAMESPACE")
    if explicit:
        return explicit.strip("/")
    return profile.default_namespace.strip("/")


def build_registry(cluster: str | None = None) -> str:
    """Registry prefix short tags are pushed under.

    Explicit ``DOCKER_RT_BUILD_REGISTRY`` always wins (that path is unchanged
    from before profiles existed). Otherwise the cluster profile supplies
    ``host + namespace``; a profile with a host but no namespace is a
    **configuration error**, never a guess.
    """
    explicit = _env("DOCKER_RT_BUILD_REGISTRY").rstrip("/")
    if explicit:
        return explicit
    profile = registry_profile(cluster)
    if not profile.host:
        return ""
    namespace = registry_namespace(profile, cluster)
    if not namespace:
        raise RegistryConfigError(
            "DOCKER_RT_REGISTRY_NAMESPACE is required to resolve the push prefix "
            f"for cluster {current_cluster() or '<unknown>'!r} "
            f"(host {profile.host!r})"
        )
    return f"{profile.host.rstrip('/')}/{namespace}"


def registry_hosts_for(prefix: str, cluster: str | None = None) -> list[str]:
    """All host spellings that may need a credential entry for ``prefix``."""
    profile = registry_profile(cluster)
    host = (prefix or "").split("/", 1)[0].strip()
    hosts: list[str] = []
    if profile.kind == "dockerhub" or host == DOCKER_HUB_HOST:
        hosts.extend(DOCKER_HUB_AUTH_KEYS)
    if host:
        hosts.append(host)
    if profile.public_host and profile.public_host != host:
        hosts.append(profile.public_host)
    seen: set[str] = set()
    out: list[str] = []
    for item in hosts:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def acr_namespace_of(prefix: str, cluster: str | None = None) -> str:
    """The ``<namespace>`` segment of ``prefix``, or ``""`` if there is none."""
    if "/" not in (prefix or ""):
        return ""
    return prefix.split("/", 1)[1].strip().strip("/")


def registry_prefix_error(prefix: str, cluster: str | None = None) -> str | None:
    """Reject a **host-only** prefix when the cluster's registry is ACR.

    ACR 企业版 requires ``<host>/<namespace>/<repo>``. With only the host the
    reference becomes ``<host>/<repo>``, and ACR reads that single segment as a
    *namespace* — which does not exist — and answers a push with a bare
    ``401 Unauthorized``, **after the whole build**.

    实测（2026-10-09）：用户设 ``DOCKER_RT_BUILD_REGISTRY=pyromind-registry.cn-shanghai.cr.aliyuncs.com``，
    于是推 ``…cn-shanghai.cr.aliyuncs.com/my-console:dev-5``（少了 ``/my-team``）——
    kaniko 跑了 91 秒、构建全成功，最后一行才 401；而同一个 host
    ``docker login`` 是成功的（登录成功说明不了任何关于**仓库路径**的事）。

    所以这里在**构建之前**就拒绝，并给出该写什么。只在 prefix 的 host 确实是这个
    集群自己那台 ACR 时生效：推别的 registry（自有 Harbor 等）不按 ACR 的规矩评判。
    """
    key = normalise_cluster(cluster if cluster is not None else current_cluster())
    profile = registry_profile(key)
    if profile.kind != "acr":
        return None
    host = (prefix or "").split("/", 1)[0].strip()
    own_hosts = {h for h in (profile.host, profile.public_host) if h}
    if host not in own_hosts:
        return None
    if acr_namespace_of(prefix):
        return None
    namespace = registry_namespace(profile, key)
    if not namespace:
        return None
    return (
        f"DOCKER_RT_BUILD_REGISTRY={prefix!r} carries no namespace, and cluster "
        f"{key!r} pushes to ACR — whose paths are <host>/<namespace>/<repo>. "
        "Without the namespace ACR reads the repo name as a namespace, finds "
        "nothing, and rejects the push with a bare '401 Unauthorized' after the "
        "whole build (a successful `docker login` to that host says nothing about "
        "the repo path). "
        "The namespace is entirely yours to choose — put it in the parameter, "
        f"e.g. DOCKER_RT_BUILD_REGISTRY={host}/<your-namespace> "
        f"(this cluster's profile default is {namespace!r}; DOCKER_RT_REGISTRY_NAMESPACE "
        "overrides it when you let the profile supply the prefix). "
        "Nothing is appended for you. The repository itself must already exist "
        "in ACR: docker-rt never creates repositories."
    )


# --------------------------------------------------------------------------
# environment typos
# --------------------------------------------------------------------------

#: Variables this module actually reads. Registry push credentials are **not**
#: here: they come from the Docker CLI config, so ``DOCKER_RT_REGISTRY_USERNAME``
#: / ``_PASSWORD`` and every ``DOCKER_RT_ACR_*`` name are no longer read at all.
KNOWN_REGISTRY_ENV = (
    "DOCKER_RT_REGISTRY_CLUSTER",
    "DOCKER_RT_REGISTRY_NAMESPACE",
    "DOCKER_RT_REGISTRY_AUTH_HOSTS",  # registry_client._AUTH_HOSTS_ENV
)
#: Other variables this subsystem reads (not part of the registry group).
KNOWN_MISC_ENV = (
    "DOCKER_RT_CLUSTER",
    "DOCKER_RT_KUBE_CONTEXT",
    "DOCKER_RT_BUILD_REGISTRY",
    "DOCKER_RT_BUILD_REGISTRY_INSECURE",
)
KNOWN_ENV = KNOWN_REGISTRY_ENV + KNOWN_MISC_ENV

#: 只对这几个前缀做"拼错了"的体检。ACR / ALIBABA_CLOUD 两组已经不再被读取，
#: 设置它们会被如实报成 "docker-rt never reads it"。
_TRACKED_ENV_PREFIXES = ("DOCKER_RT_ACR_", "DOCKER_RT_REGISTRY_", "ALIBABA_CLOUD_")


def unknown_env_warnings(environ: Mapping[str, str] | None = None) -> list[str]:
    """拼错的 registry 环境变量 —— 它们会被静默忽略，所以要点出来。

    环境变量没有"未定义"这回事：写错一个字母就等于没设，而失败会出现在很远的地方。
    这里在**构建前**把可疑的名字连同 did-you-mean 一起打出来。
    """
    env = os.environ if environ is None else environ
    out: list[str] = []
    for name in sorted(env):
        if name in KNOWN_ENV or not name.startswith(_TRACKED_ENV_PREFIXES):
            continue
        close = difflib.get_close_matches(name, KNOWN_ENV, n=1, cutoff=0.6)
        hint = f"did you mean {close[0]}?" if close else "docker-rt never reads it"
        out.append(
            f"unrecognised environment variable {name} is set and ignored — {hint}"
        )
    return out
