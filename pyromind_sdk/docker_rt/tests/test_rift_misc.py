"""rift 数据面杂项：gateway 配置、trace id、Ping 探针。

注入逻辑（上传二进制/启动脚本/版本比对）已移到平台侧（k8s_middleware），
对应测试随之删除；connect_rift 的门禁行为在 test_rift_gate.py。
"""

import asyncio

from pyromind_sdk.rift.config import load_rift_config


def test_gateway_tls_flags(monkeypatch):
    monkeypatch.delenv("DOCKER_RT_RIFT_GATEWAY_CA", raising=False)
    monkeypatch.setenv("DOCKER_RT_RIFT_GATEWAY_TLS", "true")
    cfg = load_rift_config()
    assert cfg.gateway_tls is True
    assert cfg.gateway_ca is None


def test_ping_rift_version_reports_none_when_channel_is_down():
    from ..backend.pyromind_sdk_env import PyromindSDK

    env = PyromindSDK.__new__(PyromindSDK)
    env._rift_client = None
    assert asyncio.run(env.ping_rift_version()) is None
    assert asyncio.run(env.ping_rift()) is False

    class _Client:
        async def ping(self):
            return "v9+abc"

    env._rift_client = _Client()
    assert asyncio.run(env.ping_rift_version()) == "v9+abc"
    assert asyncio.run(env.ping_rift()) is True