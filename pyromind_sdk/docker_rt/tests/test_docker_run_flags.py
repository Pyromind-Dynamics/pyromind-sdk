"""`docker run -e` 与交互式 `--rm` 的回归（2026-10-18 用户实测两例）。

现场（用户）：
1. ``docker run -it --rm --name sc4-1 IMG sh`` → ``exit`` 之后
   ``docker ps -a --filter name=sc4-1`` **还能看到容器**（`--rm` 对交互式 run 失效）。
2. ``docker run -d --name sc10-2 -e SC10_FLAG=cli IMG`` →
   ``docker inspect`` 里有 ``Config.Env``，但容器里 ``printenv SC10_FLAG`` 为空
   （``pid1: SC10_FLAG absent``）—— env 在整条 SDK→中间件通路里都没有字段，被静默丢弃。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest


def _record(**kw):
    base = dict(cmd=["sh"], auto_remove=True)
    base.update(kw)
    return SimpleNamespace(**base)


def _session(stop_reason: str = ""):
    return SimpleNamespace(stop_reason=stop_reason)


@pytest.mark.parametrize(
    "foreground_cmd, stdin, tty, started_before_running, cmd, expected",
    [
        # 非交互前台 run（docker run 不带 -i/-t）：有命令 ⇒ 一定是
        (["sh"], False, False, True, ["sh"], True),
        (["sh"], False, False, False, ["sh"], True),
        # 交互前台 run：docker run 先开 attach 再 start ⇒ 早于 Running
        (None, True, True, True, ["sh"], True),
        # docker attach / start -a：attach 时容器已在 Running ⇒ 不动它
        (None, True, True, False, ["sh"], False),
        # 没有命令 ⇒ 不是可收尾的前台 run
        (None, True, True, True, [], False),
        (None, False, False, True, ["sh"], False),
    ],
)
def test_is_foreground_run(
    foreground_cmd, stdin, tty, started_before_running, cmd, expected
):
    """前台 run 判定：attach 是否早于 Running 打开（2026-11-30 docker run -it 卡死）。"""
    from ..aio_server import _is_foreground_run

    assert (
        _is_foreground_run(
            foreground_cmd=foreground_cmd,
            stdin=stdin,
            tty=tty,
            record=_record(cmd=cmd),
            started_before_running=started_before_running,
        )
        is expected
    )


@pytest.mark.parametrize(
    "raw, expected",
    [
        (0, 0),      # ⚠️ 关键：0 必须保持 0（`0 or -1` 会翻成 -1 ⇒ CLI 退出码 255）
        (1, 1),
        (137, 137),
        (None, -1),  # 未知就是未知
    ],
)
def test_session_exit_code_keeps_zero(raw, expected):
    """`docker run -it --rm` 正常退出必须给 CLI 退出码 **0**（否则终端红标）。

    2026-10-19 用户实测：容器删掉了，但 `docker run -it --rm ... sh` → `exit` 之后
    终端出现红标 —— 因为 ``int(session.exit_code or -1)`` 把 **0** 当成假值翻成 -1，
    ``/wait`` 回 ``{"StatusCode": -1}``，CLI 就以 255 退出。
    """
    from ..aio_server import _session_exit_code

    assert _session_exit_code(SimpleNamespace(exit_code=raw)) == expected


def test_create_sandbox_forwards_env_into_the_create_request():
    """``-e`` 的值必须进创建请求的 ``env`` 字段（否则后面三层都拿不到）。"""
    from ..backend.pyromind_sdk_env import PyromindSDK

    captured: dict = {}

    class _Client:
        async def create(self, request):
            captured["request"] = request
            return SimpleNamespace(id="sb-1", status="running", name="sc10-2")

    env_adapter = PyromindSDK.__new__(PyromindSDK)
    env_adapter._client = _Client()
    # 这里只验"env 有没有进请求"，绑定响应的细节与本用例无关
    env_adapter._bind_response = lambda _r: None  # type: ignore[method-assign]

    asyncio.run(
        env_adapter._create_sandbox(
            image="img:1",
            name="sc10-2",
            binds=None,
            mounts=None,
            tmpfs=None,
            port_bindings=None,
            exposed_ports=None,
            publish_all_ports=False,
            memory_limit=None,
            cpu_limit=None,
            gpu=None,
            gpu_card=None,
            env={"SC10_FLAG": "cli"},
        )
    )

    request = captured["request"]
    assert request.env == {"SC10_FLAG": "cli"}
    assert request.model_dump(exclude_none=True)["env"] == {"SC10_FLAG": "cli"}


def test_sandbox_request_omits_env_when_unset():
    """没传 ``-e`` 时不要把 ``env: null`` 塞进创建请求（保持原样）。"""
    from ...client.models import SandboxRequest

    payload = SandboxRequest(
        sandbox_type="custom", image="img:1", name="x"
    ).model_dump(exclude_none=True)
    assert "env" not in payload
