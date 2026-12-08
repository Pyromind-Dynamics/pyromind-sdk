"""Environment-driven rift configuration.

docker-rt 只连数据面：rift-client 由平台在创建 Pod 时注入（PID 1），这里不再
有任何二进制/注入目录/上传重试的配置。
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off", "disabled"}


def _int(raw: str | None, default: int) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _float(raw: str | None, default: float) -> float:
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class RiftConfig:
    gateway: str
    gateway_tls: bool
    gateway_ca: str | None
    ping_timeout: float
    ping_attempts: int
    ping_interval: float
    health_interval: float


def _resolve_gateway(
    platform_gateway: str | None,
    *,
    use_env_override: bool = True,
) -> tuple[str, bool, str | None]:
    """Resolve the public gateway endpoint (host[:port] for both WS and HTTP).

    The address is **published by the platform** (portal token exchange returns
    ``rift_gateway`` as ``host[:port]``); the SDK keeps no hardcoded
    cluster→gateway table. ``DOCKER_RT_RIFT_GATEWAY`` remains an explicit
    override for local/dev. TLS is inferred from ``:443``/``https``; a private
    CA comes from ``DOCKER_RT_RIFT_GATEWAY_CA``.

    ``use_env_override=False`` 给 SDK 客户端用：只认平台下发的地址，避免本机
    残留的 docker-rt 环境变量把用户请求改道。
    """
    explicit = ""
    if use_env_override:
        explicit = (os.getenv("DOCKER_RT_RIFT_GATEWAY") or "").strip()
    ca_env = (os.getenv("DOCKER_RT_RIFT_GATEWAY_CA") or "").strip() or None
    tls_raw = os.getenv("DOCKER_RT_RIFT_GATEWAY_TLS")
    gateway = explicit or (platform_gateway or "").strip()
    if not gateway:
        return "", _bool(tls_raw, False), ca_env
    scheme_tls = gateway.startswith("https://")
    # 平台/环境变量可能下发带 scheme 的地址；统一剥成 host[:port]，否则
    # _host_url/_ws_host 会拼出 https://https://... 的非法 URL。
    if "://" in gateway:
        gateway = gateway.split("://", 1)[1].rstrip("/")
        if not gateway:
            return "", _bool(tls_raw, False), ca_env
    tls = _bool(tls_raw, scheme_tls or gateway.endswith(":443"))
    return gateway, tls, ca_env


def load_rift_config(
    gateway: str | None = None,
    *,
    use_env_override: bool = True,
) -> RiftConfig:
    gateway, gateway_tls, gateway_ca = _resolve_gateway(
        gateway, use_env_override=use_env_override
    )
    return RiftConfig(
        gateway=gateway,
        gateway_tls=gateway_tls,
        gateway_ca=gateway_ca,
        ping_timeout=max(0.5, _float(os.getenv("DOCKER_RT_RIFT_PING_TIMEOUT"), 3.0)),
        ping_attempts=max(1, _int(os.getenv("DOCKER_RT_RIFT_PING_ATTEMPTS"), 20)),
        ping_interval=max(0.05, _float(os.getenv("DOCKER_RT_RIFT_PING_INTERVAL"), 0.3)),
        health_interval=max(0.0, _float(os.getenv("DOCKER_RT_RIFT_HEALTH_INTERVAL"), 30.0)),
    )
