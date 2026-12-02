"""Unit tests for the build-sandbox orchestration.

A ``_FakeBuildSandbox`` stands in for the k8s-middleware adapter. It deliberately
**refuses non-argv command shapes** — handing ``iter_exec_stream`` a bare string
makes ``list(cmd)`` explode it into one argv element per character and the
sandbox then tries to exec a program called ``s``. A permissive fake would hide
that bug entirely, which is exactly how it slipped through once before.
"""

from __future__ import annotations

import asyncio
import base64
import bz2
import gzip
import io
import json
import logging
import lzma
import re
import tarfile
from types import SimpleNamespace
from typing import Any

import pytest

from ..backend import build_sandbox, context_staging

GOOD_DIGEST = "sha256:" + "a" * 64

#: The push password every test uses. Deliberately distinctive: tests assert it
#: never reaches the sandbox argv in clear text, and "pat" is a substring of the
#: ``--tar-path`` flag name, which made that assertion a false positive.
PUSH_PASSWORD = "registry-pw-9c1f"


def _clear(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "DOCKER_RT_BUILD_IMAGE",
        "DOCKER_RT_BUILD_EXECUTOR",
        "DOCKER_RT_BUILD_REGISTRY",
        "DOCKER_RT_REGISTRY_NAMESPACE",
        "DOCKER_RT_REGISTRY_CLUSTER",
        "DOCKER_RT_CLUSTER",
        "PYROMIND_CLUSTER",
        "DOCKER_RT_KUBE_CONTEXT",
        "DOCKER_RT_REGISTRY_USERNAME",
        "DOCKER_RT_REGISTRY_PASSWORD",
        "DOCKER_RT_REGISTRY_DOCKERCONFIG",
        "DOCKER_RT_BUILD_PUSH",
        "DOCKER_RT_BUILD_SANDBOX_CPU",
        "DOCKER_RT_BUILD_SANDBOX_MEMORY",
        "DOCKER_RT_BUILD_SANDBOX_KEEP",
        "DOCKER_RT_BUILD_SANDBOX_SWEEP",
        "DOCKER_RT_BUILD_TIMEOUT",
        "DOCKER_RT_BUILD_POLL_INTERVAL_S",
        "DOCKER_RT_BUILD_CONTEXT_WARN_MB",
        "DOCKER_RT_BUILD_CACHE",
        "DOCKER_RT_KANIKO_EXTRA_FLAGS",
        "DOCKER_RT_ACR_ACCESS_KEY_ID",
        "DOCKER_RT_ACR_ACCESS_KEY_SECRET",
        "DOCKER_RT_ACR_INSTANCE_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    # Staging is deliberately *not* left unset: the module default is ``auto``,
    # which resolves storage credentials and opens a connection. The autouse
    # fixture below pins these tests to the direct-upload path; tests that
    # describe staging opt back in through ``_install_staging``.
    monkeypatch.setenv("DOCKER_RT_BUILD_CONTEXT_MODE", "upload")
    # The push-reachability probe adds an exec right after the sandbox is ready,
    # which would shift every scripted response queue. Tests that are about the
    # probe set this back to ``fail``/``warn`` themselves.
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH_CHECK", "off")
    # 构建沙箱清扫是 **opt-in**（默认关，见 sandbox_sweep_enabled）：这里显式打开，
    # 让清扫相关的测试测的是"打开之后"的行为；"默认必须是关"由
    # test_the_build_sandbox_sweep_is_off_unless_asked 单独盯着。
    monkeypatch.setenv("DOCKER_RT_BUILD_SANDBOX_SWEEP", "true")


def _set_push_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Satisfy the push-credential precondition.

    ``build_executor()`` has a default and the credential check is a hard
    pre-sandbox error, so any test that wants to reach the sandbox at all must
    call this — otherwise it aborts on "No push credentials configured" before
    the code under test ever runs.
    """
    monkeypatch.setenv("DOCKER_RT_REGISTRY_USERNAME", "my-user")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_PASSWORD", PUSH_PASSWORD)


@pytest.fixture(autouse=True)
def _direct_upload_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the storage route out of every test unless it opts in.

    Workspace staging is the production default (``auto``) and it resolves
    credentials, then opens a connection. Pinning the mode keeps the real
    accessors in play — the staging tests flip it back with
    :func:`_install_staging`. This is deliberately an environment variable and
    not a patched accessor, so ``staging_enabled`` / ``staging_required`` are
    exercised as written. ``_clear()`` has to re-pin it for the same reason: it
    deletes environment variables from inside test bodies.
    """
    monkeypatch.setenv("DOCKER_RT_BUILD_CONTEXT_MODE", "upload")


def _hide_builder_image(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the "no builder image" branch.

    ``build_executor()`` always resolves something (a per-cluster default), so the
    only way to exercise that guard is to patch the accessor itself.
    """
    from ..backend import build_sandbox

    monkeypatch.setattr(build_sandbox, "build_executor", lambda: "")


def _images_mount() -> dict[str, Any]:
    """The archive directory mount every build requests."""
    return {
        "Source": "/workspace/docker_images",
        "Target": "/workspace/docker_images",
        "ReadOnly": False,
    }


class _FakeBuildSandbox:
    """Minimal async stand-in for ``PyromindSDK`` used by the build path.

    A detached build makes **two or more** exec calls (a launch, then one poll
    per interval), so responses are consumed from a queue. Tests that only care
    about the outcome can omit ``responses`` and get the conventional pair: a
    successful launch followed by a single poll that reports
    ``done rc=<returncode>`` with ``stdout`` as the build log.

    ``staged_bytes`` inserts the storage-staging round trip in front of that
    pair: the first exec is the "copy the staged context in" call, which answers
    with the size its verification step expects.
    """

    def __init__(
        self,
        *,
        stdout: str = "",
        returncode: int = 0,
        raise_on_exec: Exception | None = None,
        raise_on_exec_once: Exception | None = None,
        hang_after_calls: int | None = None,
        raise_on_put: Exception | None = None,
        responses: list[dict[str, Any]] | None = None,
        staged_bytes: int | None = None,
        stage_in_error: str = "",
        stage_in_returncode: int | None = None,
        launch_returncode: int = 0,
        raise_on_stage_in: Exception | None = None,
        raise_on_connect: Exception | None = None,
    ) -> None:
        self.sandbox_id = "sb-build-1"
        self.staged_bytes = staged_bytes
        self.stage_in_error = stage_in_error
        #: 覆盖 stage-in 的退出帧（预发网关抖动时会偶发回错，见 2026-11-27 现场）。
        self.stage_in_returncode = stage_in_returncode
        #: 启动器 exec 的退出帧（网关抖动会错报 1，标记才是判据）。
        self.launch_returncode = launch_returncode
        self.raise_on_stage_in = raise_on_stage_in
        self.raise_on_connect = raise_on_connect
        self.stdout = stdout
        self.returncode = returncode
        self.raise_on_exec = raise_on_exec
        #: Fails the *first* exec only, then behaves normally — the shape of a
        #: transient transport hiccup on the launch (retry must recover).
        self.raise_on_exec_once = raise_on_exec_once
        #: Never returns once ``len(calls) > hang_after_calls`` — models a stream
        #: that stalls without closing (the caller must bound it).
        self.hang_after_calls = hang_after_calls
        self.raise_on_put = raise_on_put
        self.responses = list(responses) if responses is not None else None
        self.waited = False
        self.cleaned = False
        #: kwargs of the create call, filled by ``_install_fake_factory``.
        self.created_with: dict[str, Any] = {}
        #: The platform injects rift-client; the build still gates on Ping.
        self.connect_called = False
        self.archives: list[tuple[str, bytes]] = []
        self.argv: list[str] | None = None
        self.exec_timeout: int | None = None
        self.exec_output = ""
        # Every exec call, in order: the launch first, then the polls.
        self.calls: list[dict[str, Any]] = []

    @property
    def scripts(self) -> list[str]:
        return [call["script"] for call in self.calls]

    async def wait_until_running(self) -> None:
        self.waited = True

    async def connect_rift(self) -> None:
        if self.raise_on_connect is not None:
            raise self.raise_on_connect
        self.connect_called = True

    async def put_archive(self, dest_path: str, tar_bytes: bytes) -> None:
        if self.raise_on_put is not None:
            raise self.raise_on_put
        self.archives.append((dest_path, tar_bytes))

    async def iter_exec_stream(self, cmd: Any, *, tty: bool = False, cwd: str = "",
                               timeout: int | None = None):
        if not isinstance(cmd, list) or not all(isinstance(part, str) for part in cmd):
            raise AssertionError(
                f"exec command must be argv, got {type(cmd)!r}: {cmd!r}"
            )
        if len(cmd) != 3 or cmd[0] != "sh" or cmd[1] != "-c":
            raise AssertionError(f"unexpected argv shape: {cmd!r}")
        self.argv = list(cmd)
        self.exec_timeout = timeout
        self.calls.append({"script": cmd[2], "timeout": timeout})
        if self.raise_on_exec is not None:
            raise self.raise_on_exec
        if self.raise_on_exec_once is not None:
            exc, self.raise_on_exec_once = self.raise_on_exec_once, None
            raise exc
        if self.hang_after_calls is not None and len(self.calls) > self.hang_after_calls:
            await asyncio.sleep(3600)
        if self.raise_on_stage_in is not None and len(self.calls) == 1:
            # Only the stage-in call dies (a dropped websocket / the exec
            # deadline); the build itself must still be able to proceed.
            raise self.raise_on_stage_in

        if self.responses is not None:
            if not self.responses:
                raise AssertionError(
                    "the build made more exec calls than the test scripted "
                    f"({len(self.calls)} so far)"
                )
            response = self.responses.pop(0)
        elif self.staged_bytes is not None and len(self.calls) == 1:
            # The "copy the staged context in" round trip, which carries the
            # size its verification step compares against.
            response = {
                "stdout": f"{context_staging.SIZE_MARKER}{self.staged_bytes}\n",
                "returncode": (
                    self.stage_in_returncode
                    if self.stage_in_returncode is not None
                    else (9 if self.stage_in_error else 0)
                ),
                "stderr": self.stage_in_error,
            }
        elif len(self.calls) == 1:
            # ``launch_returncode`` 模拟网关抖动把"已启动"的启动器错报成非 0。
            response = {
                "stderr": "docker-rt-status: launched\n",
                "returncode": self.launch_returncode,
            }
        else:
            response = {
                "stdout": self.stdout,
                "stderr": f"docker-rt-status: done rc={self.returncode}\n",
            }

        for kind in ("stdout", "stderr"):
            payload = response.get(kind, "")
            if payload:
                yield SimpleNamespace(type=kind, data=payload, returncode=None)
        if response.get("raise") is not None:
            # A scripted transport failure *after* the output: that is the shape
            # of "the work finished, only the exit frame was lost".
            raise response["raise"]
        yield SimpleNamespace(
            type="exit", data="", returncode=response.get("returncode", 0)
        )

    async def execute(self, action: dict[str, Any], cwd: str = "", *, timeout: int | None = None):
        return {"output": self.exec_output, "returncode": 0, "exception_info": ""}

    async def cleanup(self) -> None:
        self.cleaned = True


def _launch() -> dict[str, Any]:
    """The launcher's reply: it forked the worker and is done."""
    return {"stderr": "docker-rt-status: launched\n"}


def _poll(stdout: str = "", *, state: str = "running") -> dict[str, Any]:
    """One poll's reply. State goes on stderr, log bytes on stdout."""
    return {"stdout": stdout, "stderr": f"docker-rt-status: {state}\n"}


def _worker_script(sandbox: _FakeBuildSandbox, index: int = 0) -> str:
    """Decode the worker the launcher embedded (base64, so quoting can't bite).

    The launch call carries no kaniko flags itself — it only writes this script
    and detaches it — so any assertion about the argv kaniko will see has to go
    through here. It doubles as the check that the real argv reaches the sandbox.
    """
    launch = sandbox.calls[index]["script"]
    match = re.search(r"printf '%s' ([A-Za-z0-9+/=]+) \| base64 -d", launch)
    assert match, launch
    return base64.b64decode(match.group(1)).decode()


def _install_fake(
    monkeypatch: pytest.MonkeyPatch, sandbox: _FakeBuildSandbox
) -> dict[str, Any]:
    from ..backend import build_sandbox, runtime

    captured: dict[str, Any] = {}

    async def fake_start(**kwargs: Any) -> _FakeBuildSandbox:
        captured.update(kwargs)
        return sandbox

    async def fake_push(destinations: list[str]) -> tuple[str, str]:
        """No network, no credentials: this stands in for the daemon-side push."""
        return "sha256:" + "b" * 64, ""

    monkeypatch.setattr(runtime, "start_kube_environment", fake_start)
    monkeypatch.setattr(build_sandbox, "_push_archives", fake_push)
    return captured


def _install_fake_factory(
    monkeypatch: pytest.MonkeyPatch, factory: Any
) -> list[_FakeBuildSandbox]:
    """重试会重建沙箱：每次 ``start_kube_environment`` 都拿一个新的替身。

    每次尝试都从干净状态开始（calls 计数、响应脚本、hang 阈值），否则第二次
    尝试会撞上第一次耗尽/卡死的替身，测到的就不是重试本身了。
    """
    from ..backend import runtime

    created: list[_FakeBuildSandbox] = []

    async def fake_start(**kwargs: Any) -> _FakeBuildSandbox:
        sandbox = factory()
        sandbox.created_with = kwargs
        created.append(sandbox)
        return sandbox

    monkeypatch.setattr(runtime, "start_kube_environment", fake_start)
    return created


class _FakeStager:
    """Stands in for ``StorageStager``: records calls, never touches the network."""

    def __init__(
        self,
        plan: Any,
        *,
        upload_error: Exception | None = None,
        cleanup_ok: bool = True,
    ) -> None:
        self.plan = plan
        self.upload_error = upload_error
        self.cleanup_ok = cleanup_ok
        self.payload: bytes | None = None
        self.cleanup_calls = 0

    def describe(self) -> str:
        return self.plan.object_key

    def upload(self, payload: bytes) -> None:
        if self.upload_error is not None:
            raise self.upload_error
        self.payload = payload

    def cleanup(self) -> bool:
        self.cleanup_calls += 1
        return self.cleanup_ok

    @property
    def cleaned(self) -> bool:
        return self.cleanup_calls > 0

    @property
    def cleaned_ok(self) -> bool:
        return self.cleanup_calls > 0 and self.cleanup_ok


class _StagingRecorder:
    """The stagers a build created, readable *after* the build has run.

    A value would not do: ``build_in_sandbox`` constructs the stager itself, so
    the object only exists once the generator has been driven far enough.
    """

    def __init__(self) -> None:
        self.created: list[_FakeStager] = []

    def add(self, stager: _FakeStager) -> _FakeStager:
        self.created.append(stager)
        return stager

    @property
    def stager(self) -> _FakeStager:
        assert len(self.created) == 1, (
            f"expected exactly one stager, got {len(self.created)}"
        )
        return self.created[0]

    @property
    def count(self) -> int:
        return len(self.created)


def _install_staging(
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str = "auto",
    upload_error: Exception | None = None,
    cleanup_ok: bool = True,
) -> _StagingRecorder:
    """Turn workspace staging on; records every stager the build creates.

    Also pins :func:`local_workspace_ready` to ``False``: these tests describe
    the *storage* route, and on a machine that happens to look like a
    JupyterLab terminal with a writable ``/workspace`` the auto mode would
    otherwise quietly take the local route instead. Tests for that route pin
    it the other way themselves.
    """
    from ..backend import context_staging as cs

    monkeypatch.setenv("DOCKER_RT_BUILD_CONTEXT_MODE", mode)
    monkeypatch.setattr(cs, "local_workspace_ready", lambda: False)
    recorder = _StagingRecorder()

    def factory(plan: Any, **_kwargs: Any) -> _FakeStager:
        return recorder.add(
            _FakeStager(plan, upload_error=upload_error, cleanup_ok=cleanup_ok)
        )

    monkeypatch.setattr(cs, "StorageStager", factory)
    return recorder


async def _collect(agen: Any) -> list[dict[str, Any]]:
    return [event async for event in agen]


def _context_tar() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        payload = b"FROM scratch\n"
        info = tarfile.TarInfo("Dockerfile")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


# --------------------------------------------------------------------------
# pure helpers
# --------------------------------------------------------------------------


def test_the_script_is_sent_as_argv_not_as_a_bare_string() -> None:
    from ..backend.build_sandbox import shell_argv

    argv = shell_argv("set -eu\necho hi\n")
    assert argv == ["sh", "-c", "set -eu\necho hi\n"]
    assert argv[0] != "s"


def test_pack_build_context_gzips(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend.build_sandbox import pack_build_context

    packed = pack_build_context(b"hello")
    assert gzip.decompress(packed) == b"hello"
    # mtime=0 keeps the archive byte-stable across builds.
    assert pack_build_context(b"hello") == packed


def test_context_is_uploaded_as_a_single_file(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend.build_sandbox import _single_file_tar

    blob = _single_file_tar("context.tar.gz", b"payload")
    with tarfile.open(fileobj=io.BytesIO(blob)) as tar:
        members = tar.getmembers()
    assert [m.name for m in members] == ["context.tar.gz"]
    assert members[0].isfile()


def test_build_timeout_and_poll_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """``DOCKER_RT_BUILD_TIMEOUT`` is a wall-clock budget, not an exec timeout.

    It used to be clamped down to the sandbox's 600 s single-exec cap, which
    silently capped every build at ten minutes. The budget now bounds the poll
    loop, and the calls it bounds are short by construction.
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    assert build_sandbox.build_timeout() == 3600

    monkeypatch.setenv("DOCKER_RT_BUILD_TIMEOUT", "99999")
    assert build_sandbox.build_timeout() == 99999

    monkeypatch.setenv("DOCKER_RT_BUILD_TIMEOUT", "not-a-number")
    assert build_sandbox.build_timeout() == 3600

    _clear(monkeypatch)
    assert build_sandbox.poll_interval() == 2.0
    monkeypatch.setenv("DOCKER_RT_BUILD_POLL_INTERVAL_S", "0.5")
    assert build_sandbox.poll_interval() == 0.5
    monkeypatch.setenv("DOCKER_RT_BUILD_POLL_INTERVAL_S", "0")
    assert build_sandbox.poll_interval() >= 0.1  # never a busy loop
    monkeypatch.setenv("DOCKER_RT_BUILD_POLL_INTERVAL_S", "junk")
    assert build_sandbox.poll_interval() == 2.0


def test_both_exec_calls_stay_under_the_sandbox_cap() -> None:
    """The whole point of splitting: no single call may approach 600 s."""
    from ..backend import build_sandbox

    assert build_sandbox.START_TIMEOUT_S <= build_sandbox.SANDBOX_EXEC_CAP
    assert build_sandbox.POLL_TIMEOUT_S <= build_sandbox.SANDBOX_EXEC_CAP


def test_context_size_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_CONTEXT_WARN_MB", "1")
    assert build_sandbox.context_size_warning(b"x" * 1024) == ""

    warning = build_sandbox.context_size_warning(b"x" * (2 * 1024 * 1024))
    assert warning
    assert "MiB" in warning
    assert ".dockerignore" in warning

    # 0 disables the check entirely.
    monkeypatch.setenv("DOCKER_RT_BUILD_CONTEXT_WARN_MB", "0")
    assert build_sandbox.context_size_warning(b"x" * (64 * 1024 * 1024)) == ""


def test_resolve_targets_keeps_fully_qualified_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend.build_sandbox import resolve_targets

    aliases, error = resolve_targets(
        ["myapp", "docker.io/library/other:1"], registry="reg.example.com/rt"
    )
    assert error is None
    assert aliases["myapp:latest"] == "reg.example.com/rt/myapp:latest"
    assert aliases["docker.io/library/other:1"] == "docker.io/library/other:1"


def test_resolve_targets_rejects_an_empty_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend.build_sandbox import resolve_targets

    aliases, error = resolve_targets([""], registry="reg.example.com/rt")
    assert aliases == {}
    assert error


def test_resolve_targets_does_not_re_resolve_an_empty_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``registry=""`` means "no prefix", not "go ask the environment again".

    Passing ``registry or None`` here made ``normalize_image_ref`` look the prefix
    up a second time, so the FQ-tag path blew up on a cluster whose push prefix
    cannot be resolved.
    """
    from ..backend.build_sandbox import resolve_targets

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "us-west-1")  # host, no namespace

    aliases, error = resolve_targets(["docker.io/my-user/app:1"], registry="")
    assert error is None
    assert aliases == {"docker.io/my-user/app:1": "docker.io/my-user/app:1"}

    # A short tag with no prefix stays unprefixed rather than raising.
    aliases, error = resolve_targets(["myapp"], registry="")
    assert error is None
    assert aliases["myapp:latest"] == "myapp:latest"


def test_build_executor_follows_the_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default must be per cluster, not one hard-coded registry.

    A node can only start a sandbox from an image it can pull, and the two mirrors
    are mutually unreachable: the Shanghai ACR address is VPC-internal, Docker Hub
    cannot be reached from Shanghai. One hard-coded default therefore breaks every
    build on the other cluster with an image-pull failure.

    The mapping lives in ``build_executor`` itself (one function, one place).
    """
    from ..backend import build_sandbox, registry_push

    hub = "docker.io/pyrominddynamics/kaniko-executor-pyromind:0.0.4"
    # ACR 镜像路径里的 namespace 来自 registry profile 配置，测试里不写死
    acr_profile = registry_push.registry_profile("cn-east-1")
    acr = (
        f"{acr_profile.host}/"
        f"{registry_push.registry_namespace(acr_profile, 'cn-east-1')}/"
        "kaniko-executor-pyromind:0.0.4"
    )

    for cluster, expected in (
        ("", hub),  # unknown cluster: the Docker Hub mirror
        ("us-west-1", hub),
        ("us-west-1", hub),
        ("us-west-2", hub),
        ("cn-east-1", acr),
        ("cn-east-1#pre", acr),
        ("cn-east-1#pre2", acr),
    ):
        _clear(monkeypatch)
        if cluster:
            monkeypatch.setenv("PYROMIND_CLUSTER", cluster)
        assert build_sandbox.build_executor() == expected, cluster

    # The daemon-level variable wins over the platform one, and the stage suffix
    # is dropped in both.
    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "us-west-1")
    monkeypatch.setenv("DOCKER_RT_CLUSTER", "cn-east-1#pre2")
    assert build_sandbox.build_executor() == acr


def test_the_build_executor_ignores_the_push_cluster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking the builder image is not a registry concern.

    ``DOCKER_RT_REGISTRY_CLUSTER`` exists to choose a push profile; the builder
    image answers a different question ("which registry can this cluster's nodes
    pull from"). Sharing that variable would make a push-profile tweak silently
    move every build onto an image the cluster cannot reach.
    """
    from ..backend import build_sandbox

    hub = "docker.io/pyrominddynamics/kaniko-executor-pyromind:0.0.4"

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "cn-east-1")
    assert build_sandbox.build_executor() == hub  # not the ACR mirror

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "cn-east-1")
    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1")
    assert "cn-shanghai" in build_sandbox.build_executor()  # the platform cluster decides

    # A kube context is not a cluster identity here either.
    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_KUBE_CONTEXT", "arn:aws:eks:cn-east-1:1:cluster/x")
    assert build_sandbox.build_executor() == hub


def test_build_executor_still_honours_the_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1")
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "my.registry/builders/kaniko:v9-debug")
    assert build_sandbox.build_executor() == "my.registry/builders/kaniko:v9-debug"


def test_prerequisites_error_lists_every_missing_item(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend.build_sandbox import build_prerequisites_error

    _clear(monkeypatch)
    _hide_builder_image(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH", "true")
    message = build_prerequisites_error(["myapp"])
    assert message
    assert "DOCKER_RT_BUILD_IMAGE" in message
    assert "DOCKER_RT_BUILD_REGISTRY" in message


def test_prerequisites_error_passes_with_a_fully_qualified_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ..backend.build_sandbox import build_prerequisites_error

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:v1-debug")
    assert build_prerequisites_error(["reg.example.com/rt/app:1"]) is None


def test_fully_qualified_tag_needs_no_prefix_on_a_profiled_cluster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``PYROMIND_CLUSTER=us-west-1`` + Docker Hub profile + no namespace.

    The Docker Hub profile has a host but no default namespace, so resolving the
    push prefix raises. A fully-qualified ``-t`` never consults that prefix, so it
    must not be blocked — the earlier code resolved it eagerly and rejected the
    build with a ``DOCKER_RT_REGISTRY_NAMESPACE`` error that had nothing to do
    with the command the user typed.
    """
    from ..backend.build_sandbox import build_prerequisites_error

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:v1-debug")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "us-west-1")
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH", "true")
    assert build_prerequisites_error(["docker.io/my-user/my-console:dev"]) is None


def test_short_tag_still_requires_the_prefix_on_a_profiled_cluster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The relaxation above must not leak onto short tags, which *do* need it."""
    from ..backend.build_sandbox import build_prerequisites_error

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:v1-debug")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "us-west-1")
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH", "true")
    message = build_prerequisites_error(["my-console:dev"])
    assert message
    assert "DOCKER_RT_REGISTRY_NAMESPACE" in message

    # ...and a namespace (or an explicit prefix) makes it pass.
    monkeypatch.setenv("DOCKER_RT_REGISTRY_NAMESPACE", "my-user")
    _set_push_credentials(monkeypatch)
    assert build_prerequisites_error(["my-console:dev"]) is None


def test_one_short_tag_among_fully_qualified_ones_still_requires_the_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ..backend.build_sandbox import build_prerequisites_error

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:v1-debug")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "us-west-1")
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH", "true")
    # NB: use a tag with no colon — ``shortone:1`` looks like ``host:port`` and is
    # (deliberately) classified as fully qualified.
    message = build_prerequisites_error(["docker.io/my-user/app:1", "shortone"])
    assert message
    assert "DOCKER_RT_REGISTRY_NAMESPACE" in message


def test_prerequisites_error_rejects_an_unimplemented_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ..backend.build_sandbox import build_prerequisites_error

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:v1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_EXECUTOR", "buildkit")
    message = build_prerequisites_error(["reg.example.com/rt/app:1"])
    assert message and "DOCKER_RT_BUILD_EXECUTOR" in message


def test_build_script_uses_the_tar_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import kaniko
    from ..backend.build_sandbox import build_script

    _clear(monkeypatch)
    script = build_script(
        destinations=["reg.example.com/rt/app:1"], dockerfile="Dockerfile"
    )
    assert f"--context={kaniko.context_uri()}" in script
    assert "--destination=reg.example.com/rt/app:1" in script
    assert "docker-rt-digest:" in script
    # The workdir has to survive kaniko's per-stage root-filesystem wipe, which
    # only spares /kaniko. A /tmp workdir made every multi-stage build report
    # "the launcher did not reach the fork".
    assert kaniko.build_workdir().startswith("/kaniko/")


# --------------------------------------------------------------------------
# end-to-end through the fake sandbox
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_in_sandbox_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1.24.0-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_USERNAME", "my-user")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_PASSWORD", PUSH_PASSWORD)

    sandbox = _FakeBuildSandbox(stdout=f"INFO building\ndocker-rt-digest: {GOOD_DIGEST}\n")
    captured = _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(),
            tags=["myapp"],
            namespace="custom-user-1",
        )
    )

    assert not any("error" in event for event in events)
    assert captured["image"] == "reg.example.com/rt/kaniko:1.24.0-debug"
    assert captured["namespace"] == "custom-user-1"
    assert sandbox.waited and sandbox.cleaned

    # Context landed as exactly one file, gzipped.
    from ..backend import kaniko as kaniko_mod

    assert len(sandbox.archives) == 1
    dest, blob = sandbox.archives[0]
    assert dest == kaniko_mod.build_workdir()
    with tarfile.open(fileobj=io.BytesIO(blob)) as tar:
        members = tar.getmembers()
    assert [m.name for m in members] == ["context.tar.gz"]
    payload = tarfile.open(fileobj=io.BytesIO(blob)).extractfile(members[0]).read()
    assert gzip.decompress(payload) == _context_tar()

    # The script was delivered as argv — and carries **no credential at all**.
    # This is the R2-vuln-0006 assertion: a ``config.json`` written here would be
    # readable by every Dockerfile ``RUN`` step, because kaniko runs them as root
    # in this very container.
    assert sandbox.argv is not None
    script = _worker_script(sandbox)
    assert f"--context={kaniko_mod.context_uri()}" in script
    assert f"--digest-file={kaniko_mod.digest_file_path()}" in script
    assert "config.json" not in script
    assert "DOCKER_CONFIG" not in script
    assert PUSH_PASSWORD not in script

    assert events[-1]["docker_rt"]["digest"] == GOOD_DIGEST
    assert "--destination=reg.example.com/rt/myapp:latest" in script
    # The same build also archives the image into the mounted workspace dir.
    assert (
        "--tar-path=/workspace/docker_images/reg.example.com_rt_myapp_latest.tar"
        in script
    )
    assert PUSH_PASSWORD not in script

    final = events[-1]
    assert final["docker_rt"]["aliases"]["myapp:latest"] == "reg.example.com/rt/myapp:latest"
    assert final["docker_rt"]["digest"] == GOOD_DIGEST
    assert {"aux": {"ID": GOOD_DIGEST}} in events


@pytest.mark.asyncio
async def test_build_in_sandbox_reports_failure_and_still_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)
    # 本测试断言"失败也会清理"，显式关掉默认的失败保留
    monkeypatch.setenv("DOCKER_RT_BUILD_SANDBOX_KEEP", "false")

    sandbox = _FakeBuildSandbox(stdout="error: no space left on device\n", returncode=1)
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=_context_tar(), tags=["myapp"], namespace="ns")
    )

    errors = [event for event in events if event.get("error")]
    assert errors, events
    # Both fields must be present, otherwise the classic builder prints nothing
    # and exits 0.
    assert errors[0]["errorDetail"]["message"] == errors[0]["error"]
    assert sandbox.cleaned
    assert not any("docker_rt" in event for event in events)


@pytest.mark.asyncio
async def test_build_in_sandbox_fully_qualified_tag_without_a_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full path for ``-t docker.io/my-user/app:dev`` on ``us-west-1`` (no namespace).

    Guards three places that used to re-resolve the push prefix and abort:
    ``build_prerequisites_error``, ``resolve_targets`` and the credential load.
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("PYROMIND_CLUSTER", "us-west-1")
    _set_push_credentials(monkeypatch)

    sandbox = _FakeBuildSandbox(stdout=f"INFO building\ndocker-rt-digest: {GOOD_DIGEST}\n")
    captured = _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(),
            tags=["docker.io/my-user/my-console:dev"],
            namespace="custom-user-1",
        )
    )

    assert not [event for event in events if event.get("error")], events
    assert captured["image"] == "reg.example.com/rt/kaniko:1-debug"
    assert sandbox.argv is not None
    script = _worker_script(sandbox)
    assert "--destination=docker.io/my-user/my-console:dev" in script

    # No credential is injected any more, not even keyed by the image's own host:
    # the push happens later, outside this container (R2-vuln-0006).
    assert "config.json" not in script
    assert "DOCKER_CONFIG" not in script
    assert PUSH_PASSWORD not in script

    final = events[-1]
    assert (
        final["docker_rt"]["aliases"]["docker.io/my-user/my-console:dev"]
        == "docker.io/my-user/my-console:dev"
    )
    assert sandbox.cleaned


@pytest.mark.asyncio
async def test_a_failed_push_still_reports_the_archive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A push failure must not look like "nothing was produced".

    kaniko writes the tarball before it pushes, so the image is on disk even when
    the push fails (which, with ``--skip-push-permission-check``, is now where a
    broken push target surfaces). The daemon checks and says where it is.
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)

    sandbox = _FakeBuildSandbox(
        stdout="error checking push permission for \"reg.example.com\": i/o timeout\n",
        returncode=1,
    )
    sandbox.exec_output = "yes\n"  # the archive is on disk
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream") or "" for event in events)

    assert [event for event in events if event.get("error")]
    assert (
        "was archived to /workspace/docker_images/reg.example.com_rt_myapp_latest.tar"
        in text
    )
    # The failure still fails the build: the alias must not be registered.
    assert not any(event.get("docker_rt") for event in events)


@pytest.mark.asyncio
async def test_a_failed_build_does_not_claim_an_archive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Dockerfile that failed wrote no tarball, so no archive line may appear."""
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)

    sandbox = _FakeBuildSandbox(stdout="error: no space left on device\n", returncode=1)
    sandbox.exec_output = ""  # nothing was written
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream") or "" for event in events)

    assert [event for event in events if event.get("error")]
    assert "was archived to" not in text


@pytest.mark.asyncio
async def test_build_in_sandbox_missing_builder_image_never_starts_a_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ..backend import build_sandbox
    from ..backend import runtime

    _clear(monkeypatch)
    _hide_builder_image(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")

    async def boom(**kwargs: Any):  # pragma: no cover - must not run
        raise AssertionError("must not create a sandbox")

    monkeypatch.setattr(runtime, "start_kube_environment", boom)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=_context_tar(), tags=["myapp"], namespace="ns")
    )
    assert events[0]["error"]
    assert "DOCKER_RT_BUILD_IMAGE" in events[0]["error"]


@pytest.mark.asyncio
async def test_build_in_sandbox_short_tag_without_registry_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ..backend import build_sandbox
    from ..backend import runtime

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH", "true")

    async def boom(**kwargs: Any):  # pragma: no cover - must not run
        raise AssertionError("must not create a sandbox")

    monkeypatch.setattr(runtime, "start_kube_environment", boom)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=_context_tar(), tags=["myapp"], namespace="ns")
    )
    assert events[0]["error"]
    assert "DOCKER_RT_BUILD_REGISTRY" in events[0]["error"]


@pytest.mark.asyncio
async def test_a_successful_build_always_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """KEEP 现在只管"失败后保留现场"，成功构建永远清理（否则每次构建漏一个 16Gi 沙箱）。"""
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_SANDBOX_KEEP", "true")

    sandbox = _FakeBuildSandbox(stdout=f"docker-rt-digest: {GOOD_DIGEST}\n")
    _install_fake(monkeypatch, sandbox)

    await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    assert sandbox.cleaned, "成功构建必须删沙箱"


@pytest.mark.asyncio
async def test_a_failed_build_keeps_the_sandbox_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """失败时默认保留沙箱，方便 describe 看 OOMKilled / 事件；显式 false 才清。"""
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)

    sandbox = _FakeBuildSandbox(raise_on_put=RuntimeError("kaboom"))
    _install_fake(monkeypatch, sandbox)
    await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    assert not sandbox.cleaned, "默认 KEEP=true：失败后留现场"

    sandbox2 = _FakeBuildSandbox(raise_on_put=RuntimeError("kaboom"))
    _install_fake(monkeypatch, sandbox2)
    monkeypatch.setenv("DOCKER_RT_BUILD_SANDBOX_KEEP", "false")
    await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    assert sandbox2.cleaned, "KEEP=false 时失败也要清理"


@pytest.mark.asyncio
async def test_build_in_sandbox_reports_upload_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)
    # 本测试断言"失败也会清理"，显式关掉默认的失败保留
    monkeypatch.setenv("DOCKER_RT_BUILD_SANDBOX_KEEP", "false")

    sandbox = _FakeBuildSandbox(raise_on_put=RuntimeError("kaboom"))
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=_context_tar(), tags=["myapp"], namespace="ns")
    )
    assert any("cannot upload build context" in (e.get("error") or "") for e in events)
    assert sandbox.argv is None
    assert sandbox.cleaned


@pytest.mark.asyncio
async def test_build_in_sandbox_reports_exec_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)
    # 本测试断言"失败也会清理"，显式关掉默认的失败保留
    monkeypatch.setenv("DOCKER_RT_BUILD_SANDBOX_KEEP", "false")

    sandbox = _FakeBuildSandbox(raise_on_exec=RuntimeError("stream died"))
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=_context_tar(), tags=["myapp"], namespace="ns")
    )
    assert any(
        "cannot start the build in the sandbox" in (e.get("error") or "") for e in events
    )
    assert sandbox.cleaned


@pytest.mark.asyncio
async def test_build_in_sandbox_aborts_before_the_sandbox_when_acr_repo_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ..backend import build_sandbox
    from ..backend import registry_push
    from ..backend import runtime

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "cn-east-1")
    # Repository creation is a *push* pre-step: it only runs when pushing.
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH", "true")
    _set_push_credentials(monkeypatch)

    def fake_ensure(refs: list[str], **_kwargs: Any):
        return registry_push.EnsureResult(error="cannot create ACR repository 'x': NoPrivilege")

    monkeypatch.setattr(registry_push, "ensure_repositories", fake_ensure)

    async def boom(**kwargs: Any):  # pragma: no cover - must not run
        raise AssertionError("must not create a sandbox")

    monkeypatch.setattr(runtime, "start_kube_environment", boom)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(),
            tags=["pyromind-registry-vpc.cn-shanghai.cr.aliyuncs.com/my-team/app:1"],
            namespace="ns",
        )
    )
    assert events[0]["error"] == "cannot create ACR repository 'x': NoPrivilege"


@pytest.mark.asyncio
async def test_build_without_pushing_needs_no_registry_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-vuln-0006: the default build path touches credentials nowhere.

    Pushing moved after the build, so an archive-only build must succeed with no
    registry credential configured — and nothing credential-shaped may reach the
    sandbox (that is asserted on the generated script in ``test_kaniko``).
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH_CHECK", "off")
    # Deliberately no DOCKER_RT_REGISTRY_* credentials at all.

    sandbox = _FakeBuildSandbox(stdout=f"docker-rt-digest: {GOOD_DIGEST}\n")
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    assert not [e for e in events if e.get("error")], events
    text = "".join(event.get("stream", "") for event in events)
    assert "Successfully built" in text
    assert f"==> Built {GOOD_DIGEST}" in text
    assert "Pushed" not in text


def test_build_event_payload_is_json_serialisable(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import buildkit

    event = buildkit.error_event("boom")
    assert json.loads(json.dumps(event))["errorDetail"]["message"] == "boom"


@pytest.mark.asyncio
async def test_build_in_sandbox_launches_detached_then_polls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The build is started and then polled; no single call spans the build.

    This is the contract that removes the 600 s ceiling: call #1 only forks a
    worker, and every call after it is a short status read whose output is
    incremental (each byte is streamed exactly once).
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_BUILD_POLL_INTERVAL_S", "0.01")
    _set_push_credentials(monkeypatch)

    first, second = "INFO step 1\n", "INFO step 2\n"
    sandbox = _FakeBuildSandbox(
        responses=[
            _launch(),
            _poll(stdout=first),
            _poll(stdout=second),
            _poll(
                stdout=f"INFO done\ndocker-rt-digest: {GOOD_DIGEST}\n",
                state="done rc=0",
            ),
        ]
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=_context_tar(), tags=["myapp"], namespace="ns")
    )

    assert not [event for event in events if event.get("error")], events
    assert len(sandbox.calls) == 4

    launch, *polls = sandbox.calls
    assert launch["timeout"] == build_sandbox.START_TIMEOUT_S
    assert "nohup" in launch["script"] and "setsid" in launch["script"]
    # The launcher must not run kaniko inline — that is the whole point.
    assert "--destination=" not in launch["script"]

    for poll in polls:
        assert poll["timeout"] == build_sandbox.POLL_TIMEOUT_S
        assert "docker-rt-status" in poll["script"]

    # Each poll asks only for the bytes it has not seen (tail -c is 1-based).
    assert "tail -c +1 " in polls[0]["script"]
    assert f"tail -c +{len(first.encode()) + 1} " in polls[1]["script"]
    assert f"tail -c +{len(first.encode()) + len(second.encode()) + 1} " in polls[2]["script"]

    streamed = "".join(event.get("stream") or "" for event in events)
    assert streamed.count("INFO step 1") == 1
    assert streamed.count("INFO step 2") == 1
    assert streamed.count("INFO done") == 1
    assert events[-1]["docker_rt"]["digest"] == GOOD_DIGEST


@pytest.mark.asyncio
async def test_build_in_sandbox_survives_a_failed_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dropped poll must not discard a build that is still running.

    The old design put the whole build inside one exec, so a transport error
    ended the build and threw away a kaniko run that had already done the work.
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_BUILD_POLL_INTERVAL_S", "0.01")
    _set_push_credentials(monkeypatch)

    class _FlakySandbox(_FakeBuildSandbox):
        async def iter_exec_stream(self, cmd, *, tty=False, cwd="", timeout=None):
            if len(self.calls) == 1:  # the second call: first poll
                self.calls.append({"script": cmd[2], "timeout": timeout})
                raise RuntimeError("websocket closed")
                yield  # pragma: no cover - makes this an async generator
            async for chunk in super().iter_exec_stream(
                cmd, tty=tty, cwd=cwd, timeout=timeout
            ):
                yield chunk

    sandbox = _FlakySandbox(
        responses=[
            _launch(),
            _poll(stdout=f"docker-rt-digest: {GOOD_DIGEST}\n", state="done rc=0"),
        ]
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=_context_tar(), tags=["myapp"], namespace="ns")
    )

    assert not [event for event in events if event.get("error")], events
    assert events[-1]["docker_rt"]["digest"] == GOOD_DIGEST


@pytest.mark.asyncio
async def test_build_in_sandbox_reports_a_vanished_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PID gone with no exit code = killed (OOM), not "still working"."""
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_BUILD_POLL_INTERVAL_S", "0.01")
    _set_push_credentials(monkeypatch)

    script = [_launch()] + [_poll(state="gone")] * build_sandbox.GONE_STRIKES
    made = _install_fake_factory(
        monkeypatch, lambda: _FakeBuildSandbox(responses=script)
    )

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=_context_tar(), tags=["myapp"], namespace="ns")
    )

    errors = [event for event in events if event.get("error")]
    assert errors, events
    assert "died before reporting an exit code" in errors[0]["error"]
    assert "limit 32Gi" in errors[0]["error"]
    assert "Retried with 32Gi" in "".join(e.get("stream", "") for e in events)
    # One strike is not enough: the exit-code file lands a moment after the PID goes.
    assert len(made) == 2, "死亡后应升到 32Gi 重试一次"
    assert len(made[0].calls) == build_sandbox.GONE_STRIKES + 1
    assert len(made[1].calls) == build_sandbox.GONE_STRIKES + 1
    assert made[0].cleaned, "重试前要清掉死掉的沙箱"
    # 平台强制 CPU:memory = 1:2，升内存必须同时升 CPU，否则 create 直接 PARAM_ERROR。
    assert made[0].created_with["memory_limit"] == "16Gi"
    assert made[0].created_with["cpu_limit"] == "8"
    assert made[1].created_with["memory_limit"] == "32Gi"
    assert made[1].created_with["cpu_limit"] == "16"


def test_build_sandbox_defaults_keep_the_platform_one_to_two_ratio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """平台对非管理员强制 CPU:memory = 1:2，默认值必须成对。

    2026-11-02 真机：默认 4cpu/16Gi 在 create 时被
    `PARAM_ERROR: Sandbox CPU:memory must be 1:2` 拒掉，构建根本起不来。
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    cpu = int(build_sandbox.sandbox_cpu_limit())
    memory = build_sandbox._build_memory_gib(build_sandbox.sandbox_memory_limit())
    assert memory == 2 * cpu
    assert build_sandbox._double_cpu(build_sandbox.sandbox_cpu_limit()) == str(2 * cpu)
    assert build_sandbox._double_cpu("2.5") is None
    assert build_sandbox._double_cpu("abc") is None
    # 用户可能用 k8s 的其它写法；不能因此静默失去重试。
    assert build_sandbox._double_memory("16Gi") == "32Gi"
    assert build_sandbox._double_memory("16G") == "32Gi"
    assert build_sandbox._double_memory("16384Mi") == "32Gi"
    assert build_sandbox._double_memory("64Gi") is None  # 到上限不再翻倍


@pytest.mark.asyncio
async def test_build_in_sandbox_reports_a_launcher_that_never_forked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)

    sandbox = _FakeBuildSandbox(
        responses=[_launch(), _poll(state="not-launched")],
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=_context_tar(), tags=["myapp"], namespace="ns")
    )

    errors = [event for event in events if event.get("error")]
    assert errors, events
    assert "never started" in errors[0]["error"]


@pytest.mark.asyncio
async def test_build_in_sandbox_enforces_the_wall_clock_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build that never finishes is cut off by DOCKER_RT_BUILD_TIMEOUT, not by exec."""
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_BUILD_TIMEOUT", "0")
    monkeypatch.setenv("DOCKER_RT_BUILD_POLL_INTERVAL_S", "0.01")
    _set_push_credentials(monkeypatch)

    sandbox = _FakeBuildSandbox(responses=[_launch(), _poll(state="running")])
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=_context_tar(), tags=["myapp"], namespace="ns")
    )

    errors = [event for event in events if event.get("error")]
    assert errors, events
    assert "DOCKER_RT_BUILD_TIMEOUT" in errors[0]["error"]


@pytest.mark.asyncio
async def test_build_in_sandbox_warns_about_a_large_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fat context warns before the sandbox is created (no .dockerignore hint otherwise)."""
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_BUILD_CONTEXT_WARN_MB", "1")
    _set_push_credentials(monkeypatch)

    sandbox = _FakeBuildSandbox(stdout=f"docker-rt-digest: {GOOD_DIGEST}\n")
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar() + b"\0" * (2 * 1024 * 1024),
            tags=["myapp"],
            namespace="ns",
        )
    )

    assert any(".dockerignore" in (event.get("stream") or "") for event in events), events
    assert not [event for event in events if event.get("error")], events


# --------------------------------------------------------------------------
# progress reporting and log collapsing
# --------------------------------------------------------------------------


def test_human_size() -> None:
    from ..backend.build_sandbox import human_size

    assert human_size(0) == "0 B"
    assert human_size(999) == "999 B"
    assert human_size(1024) == "1.0 KiB"
    assert human_size(1536) == "1.5 KiB"
    assert human_size(95_570_000).endswith("MiB")


def test_log_collapser_keeps_stage_lines_and_summarises_step_output() -> None:
    """kaniko's own lines are the build's skeleton; a RUN step's output is not."""
    from ..backend.build_sandbox import _LogCollapser

    collapser = _LogCollapser(head=2)
    payload = (
        "INFO[0001] RUN npm run build\n"
        "transforming...\n"
        "rendering chunks...\n"
        "dist/a.js 1kB\n"
        "dist/b.js 2kB\n"
        "dist/c.js 3kB\n"
        "\u2713 built in 12s\n"
        "INFO[0002] Pushing image to reg/app:1\n"
    )
    out = collapser.feed(payload) + collapser.drain()

    assert "INFO[0001] RUN npm run build" in out
    assert "INFO[0002] Pushing image to reg/app:1" in out
    # The opening lines of the step survive...
    assert "transforming..." in out
    assert "rendering chunks..." in out
    # ...the middle is summarised...
    assert "dist/b.js 2kB" not in out
    assert "4 line(s) of step output hidden" in out
    # ...and the verdict line is kept, because that is the one people look for.
    assert "\u2713 built in 12s" in out


def test_log_collapser_carries_a_partial_line_across_polls() -> None:
    """Polls deliver byte ranges, so a line can straddle two of them."""
    from ..backend.build_sandbox import _LogCollapser

    collapser = _LogCollapser(head=1)
    first = collapser.feed("INFO[0001] half")
    second = collapser.feed(" a line\nstep noise\n")
    assert "INFO[0001] half a line" in first + second + collapser.drain()
    assert "step noise" in first + second


def test_log_collapser_disabled_streams_everything() -> None:
    from ..backend.build_sandbox import _LogCollapser

    collapser = _LogCollapser(head=1, enabled=False)
    payload = "a\nb\nc\n"
    assert collapser.feed(payload) == payload
    assert collapser.drain() == ""


def test_full_log_mode_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend.build_sandbox import full_log_requested

    _clear(monkeypatch)
    assert full_log_requested() is False
    monkeypatch.setenv("DOCKER_RT_BUILD_LOG", "full")
    assert full_log_requested() is True


def test_raw_tail_bounds_the_slice() -> None:
    from ..backend.build_sandbox import _raw_tail

    raw = "".join(f"line {i}\n" for i in range(500))
    tail, count = _raw_tail(raw, limit=10)
    assert count == 10
    assert "line 499" in tail
    assert "line 489" not in tail
    assert _raw_tail("") == ("", 0)


class _Clock:
    """A hand-wound ``time.monotonic``, so silence can be asserted exactly."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now


class _TickingSandbox(_FakeBuildSandbox):
    """Advances the fake clock once per exec, so the poll loop sees time pass.

    The real clock cannot be used: the heartbeat and probe thresholds are tens
    of seconds apart, and a test must not wait for them.
    """

    def __init__(self, clock: _Clock, step: float, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._clock = clock
        self._step = step

    async def iter_exec_stream(self, cmd: Any, **kwargs: Any):
        async for chunk in super().iter_exec_stream(cmd, **kwargs):
            yield chunk
        self._clock.now += self._step


async def _build_with_clock(
    monkeypatch: pytest.MonkeyPatch,
    *,
    step: float,
    responses: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]], _TickingSandbox]:
    """Drive one build on a fake clock and return its emitted text."""
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_BUILD_POLL_INTERVAL_S", "0.001")
    _set_push_credentials(monkeypatch)

    clock = _Clock()
    monkeypatch.setattr(build_sandbox, "time", clock)
    sandbox = _TickingSandbox(clock, step, responses=list(responses))
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    return "".join(event.get("stream") or "" for event in events), events, sandbox


@pytest.mark.asyncio
async def test_silence_heartbeat_reports_total_silence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The heartbeat must report how long the log has really been quiet.

    Regression: the message used to re-arm its own timer on every print, so it
    always said "15-16s" — a build silent for twelve minutes read as "output is
    still trickling in". That is what got a genuine hang misdiagnosed.
    """
    from ..backend import build_sandbox

    monkeypatch.setattr(build_sandbox, "SILENCE_PROBE_AFTER_S", 1e9)  # probe off
    text, events, _ = await _build_with_clock(
        monkeypatch,
        step=20.0,
        responses=[
            _launch(),
            _poll(""),
            _poll(""),
            _poll(f"docker-rt-digest: {GOOD_DIGEST}\n", state="done rc=0"),
        ],
    )

    # First heartbeat: silence has crossed the threshold once.
    assert "no new log output for 20s" in text, text
    # Second heartbeat: a *larger* total, not the interval all over again.
    assert "no new log output for 40s" in text, text
    assert not [event for event in events if event.get("error")], events


@pytest.mark.asyncio
async def test_a_silent_build_is_sampled_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Silence alone cannot tell "busy" from "stuck" — so the daemon measures.

    kaniko writes nothing while it snapshots, so the verdict has to come from
    somewhere other than its log: a ``/proc`` sample of the executor itself.
    """
    from ..backend import build_sandbox

    monkeypatch.setattr(build_sandbox, "SILENCE_PROBE_AFTER_S", 0.0)
    sample = "pid=42 state=R wchan=0 cpu_ticks=298 rss_kb=831488 rchar=0 disk_read=0 write=0\n"
    text, events, sandbox = await _build_with_clock(
        monkeypatch,
        step=20.0,
        responses=[
            _launch(),
            _poll(""),
            {"stdout": sample},
            _poll(f"docker-rt-digest: {GOOD_DIGEST}\n", state="done rc=0"),
        ],
    )

    assert "live sample: pid=42 state=R" in text, text
    assert "kaniko has produced nothing for 20s" in text, text
    # A first sample has nothing to diff against, so it stays a plain reading...
    assert "over " not in text.split("live sample:")[-1], text
    # ...and the sample must come from the probe, not be invented by the daemon.
    assert any("cpu_ticks=" in script for script in sandbox.scripts), sandbox.scripts
    assert not [event for event in events if event.get("error")], events


def test_describe_sample_reports_rates_not_counters() -> None:
    """Two readings become a rate; the subtraction cannot live in the sandbox.

    The executor image has no ``awk`` and no ``sleep``, so the probe takes one
    instantaneous reading and the daemon does the arithmetic.
    """
    from ..backend.build_sandbox import _describe_sample

    first = {
        "pid": 42,
        "state": "R",
        "wchan": "0",
        "rss_kb": 1024,
        "cpu_ticks": 100,
        "rchar": 10,
        "disk_read": 20,
        "write": 30,
    }
    walking = dict(first, cpu_ticks=140, rchar=12, disk_read=20, write=30)
    line = _describe_sample(walking, first, seconds=60)

    assert line.startswith("pid=42 state=R wchan=0 rss=1.0 MiB over 60s:"), line
    assert "cpu_ticks=+40" in line, line
    assert "read=+2" in line, line
    assert "disk_read=+0" in line, line
    assert "write=+0" in line, line

    # A single reading still has to say something useful on its own.
    alone = _describe_sample(first, {}, seconds=0)
    assert alone == "pid=42 state=R wchan=0 rss=1.0 MiB", alone

    # And "no executor" must not look like a hung one.
    missing = _describe_sample({"pid": 0}, first, seconds=60)
    assert "not found" in missing, missing


@pytest.mark.asyncio
async def test_a_failing_probe_does_not_fail_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe runs mid-build; it must never be able to change the outcome."""
    from ..backend import build_sandbox

    monkeypatch.setattr(build_sandbox, "SILENCE_PROBE_AFTER_S", 0.0)

    class _ProbeExplodes(_TickingSandbox):
        async def iter_exec_stream(self, cmd: Any, **kwargs: Any):
            if "cpu_ticks" in cmd[2]:
                raise RuntimeError("websocket went away")
            async for chunk in super().iter_exec_stream(cmd, **kwargs):
                yield chunk

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_BUILD_POLL_INTERVAL_S", "0.001")
    _set_push_credentials(monkeypatch)

    clock = _Clock()
    monkeypatch.setattr(build_sandbox, "time", clock)
    sandbox = _ProbeExplodes(
        clock,
        20.0,
        responses=[
            _launch(),
            _poll(""),
            _poll(f"docker-rt-digest: {GOOD_DIGEST}\n", state="done rc=0"),
        ],
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream") or "" for event in events)

    assert not [event for event in events if event.get("error")], events
    # The plain heartbeat still gets through...
    assert "still building" in text, text
    # ...and the dead probe says so, instead of looking like "nothing to report".
    assert "probe ran but produced no sample" in text, text
    assert "RuntimeError" in text, text


def test_push_registry_hosts_finds_the_registry_to_dial() -> None:
    from ..backend.build_sandbox import push_registry_hosts

    # ``docker.io`` is an alias: kaniko dials the index, so the probe must too.
    assert push_registry_hosts(["docker.io/u/i:t"]) == ["index.docker.io:443"]
    # A bare ``name:tag`` has no registry at all — that colon is the tag.
    assert push_registry_hosts(["myimg:latest"]) == ["index.docker.io:443"]
    assert push_registry_hosts(["reg.example.com:5000/a/b:1"]) == ["reg.example.com:5000"]
    assert push_registry_hosts(["localhost:5000/x"]) == ["localhost:5000"]
    # De-duplicated, order preserved.
    assert push_registry_hosts(["a/r:1", "b/r:1", "a/r:2"]) == ["index.docker.io:443"]
    assert push_registry_hosts([]) == []


def test_push_probe_script_never_hardcodes_one_busybox_path() -> None:
    """``/bin`` in a build sandbox is the *target* image's, not the executor's.

    kaniko unpacks the image being built over ``/``; the executor's own busybox
    is at ``/busybox`` (upstream even declares it a ``VOLUME`` so it survives).
    At probe time ``/bin`` contains only ``sh``, so a hardcoded ``/bin/busybox``
    would silently produce nothing.
    """
    from ..backend.build_sandbox import push_probe_script

    script = push_probe_script(["index.docker.io:443"])
    assert "for c in busybox /busybox/busybox /bin/busybox" in script
    assert "run() {" in script
    # Applets go through the shim, never by bare name.
    assert "run nc -z -w " in script
    assert "run awk " in script
    assert "run nslookup " in script
    assert "BB=" not in script
    assert "index.docker.io:443" in script


def test_parse_push_probe_never_invents_a_verdict() -> None:
    from ..backend.build_sandbox import parse_push_probe

    # A probe that produced nothing must never read as "unreachable".
    assert parse_push_probe("") == {}
    assert parse_push_probe("/bin/sh: nc: not found\n") == {}

    got = parse_push_probe(
        "TARGET index.docker.io 443\n"
        "ADDR 69.171.224.36\n"
        "TCP index.docker.io 443 fail\n"
    )
    assert got["index.docker.io:443"] == {
        "host": "index.docker.io",
        "port": "443",
        "ip": "69.171.224.36",
        "tcp": "fail",
    }


def _hints_text(lines: list[str]) -> str:
    return "\n".join(lines)


def test_push_fix_hints_name_the_clusters_own_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上海集群的报错必须直接给出该设的**具体值**，而不是"换成自家 ACR 吧"。

    用户原话（2026-10-09）："上海集群，推送需要更新哪些环境变量也要提示啊"。
    集群自己的 registry 本来就在 profile 里，所以这里没有理由让用户自己去猜前缀。
    """
    from ..backend.build_sandbox import push_fix_hints
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1#pre")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "docker.io/my-user")

    text = _hints_text(push_fix_hints())
    # 建议值 = profile 配置里的 host + 默认 namespace，测试里不写死
    acr_profile = registry_push.registry_profile("cn-east-1")
    own_prefix = (
        f"{acr_profile.host}/{registry_push.registry_namespace(acr_profile, 'cn-east-1')}"
    )
    assert f"DOCKER_RT_BUILD_REGISTRY={own_prefix}" in text
    # 说清"现在是什么"，否则用户不知道自己错在哪
    assert "docker.io/my-user" in text
    assert "DOCKER_RT_REGISTRY_USERNAME" in text
    assert "DOCKER_RT_REGISTRY_PASSWORD" in text
    assert "DOCKER_RT_REGISTRY_DOCKERCONFIG" not in text
    # 两个退路 + 改完要重启
    assert "DOCKER_RT_BUILD_PUSH=false" in text
    assert "DOCKER_RT_BUILD_PUSH_CHECK=warn" in text
    assert "restart" in text


def test_push_fix_hints_do_not_re_suggest_the_registry_already_in_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已经推自家 ACR 了就别再让人"换成自家 ACR"。"""
    from ..backend.build_sandbox import push_fix_hints
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1#pre")
    # 用 profile 配置推导的"自家前缀"，测试里不写死 namespace
    acr_profile = registry_push.registry_profile("cn-east-1")
    own_prefix = (
        f"{acr_profile.host}/{registry_push.registry_namespace(acr_profile, 'cn-east-1')}"
    )
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", own_prefix)

    text = _hints_text(push_fix_hints())
    assert "DOCKER_RT_BUILD_REGISTRY=" not in text
    assert "DOCKER_RT_BUILD_PUSH=false" in text


def test_push_fix_hints_warn_that_the_credentials_may_belong_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """凭据是**按 registry** 的：账号是 Docker Hub 的，换到 ACR 就得换一份。"""
    from ..backend.build_sandbox import push_fix_hints

    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1#pre")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "docker.io/jiangwc3439")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_USERNAME", "jiangwc3439")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_PASSWORD", "hunter2")

    text = _hints_text(push_fix_hints())
    assert "belong to the current target" in text
    assert "username_password" in text  # registry_push 给的来源标识


def test_push_fix_hints_name_only_the_environment_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hint must not advertise a config-file source that no longer exists.

    ``DOCKER_RT_REGISTRY_DOCKERCONFIG`` and the ``/etc/docker-image`` default were
    removed on purpose: credentials come from the environment only.
    """
    from ..backend.build_sandbox import push_fix_hints

    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1#pre")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "docker.io/jiangwc3439")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_USERNAME", "u")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_PASSWORD", "p")

    text = _hints_text(push_fix_hints())
    assert "DOCKER_RT_REGISTRY_USERNAME" in text
    assert "DOCKER_RT_REGISTRY_PASSWORD" in text
    assert "DOCKER_RT_REGISTRY_DOCKERCONFIG" not in text
    assert "/etc/docker-image/.dockerconfigjson" not in text


def test_push_fix_hints_always_offer_the_escape_hatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """就算集群解析不出来（或推的就是自家 registry），退路也必须在。"""
    from ..backend.build_sandbox import push_fix_hints

    _clear(monkeypatch)  # 完全没有集群信息

    text = _hints_text(push_fix_hints())
    assert "DOCKER_RT_BUILD_PUSH=false" in text
    assert "DOCKER_RT_BUILD_PUSH_CHECK=warn" in text


def test_push_fix_hints_never_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    """写不出提示不能把构建带崩 —— 这只该是"多给一行信息"。"""
    from ..backend import registry_push
    from ..backend.build_sandbox import push_fix_hints

    _clear(monkeypatch)

    def boom(*args: object, **kwargs: object) -> str:
        raise RuntimeError("cluster lookup exploded")

    monkeypatch.setattr(registry_push, "current_cluster", boom)
    text = _hints_text(push_fix_hints())
    assert "DOCKER_RT_BUILD_PUSH=false" in text


@pytest.mark.asyncio
async def test_an_unreachable_push_target_stops_before_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two clusters, same image, same code — one just cannot dial the registry.

    That has to be said before the build, not by kaniko's very last line: waiting
    for it makes a *successful* build look like a hung one.
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "docker.io/jiangwc3439")
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH", "true")
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH_CHECK", "fail")
    # 上海集群这个形状：推 Docker Hub，而集群只到得了自家 ACR。
    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1#pre")
    _set_push_credentials(monkeypatch)

    sandbox = _FakeBuildSandbox(
        responses=[
            # The reachability probe execs *before* the launcher.
            {
                "stdout": (
                    "TARGET index.docker.io 443\n"
                    "ADDR 69.171.224.36\n"
                    "TCP index.docker.io 443 fail\n"
                )
            },
        ]
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    errors = [event for event in events if event.get("error")]
    text = "".join(event.get("stream") or "" for event in events)

    assert errors, events
    assert "unreachable from this build sandbox" in errors[0]["error"], errors[0]
    assert "index.docker.io" in errors[0]["error"]
    assert "69.171.224.36" in errors[0]["error"]
    # 报错里要**直接给出该改的环境变量**，不能只说"换成能通的 registry"。
    # 建议值 = profile 配置里的 host + 默认 namespace，测试里不写死
    from ..backend import registry_push

    acr_profile = registry_push.registry_profile("cn-east-1")
    own_prefix = (
        f"{acr_profile.host}/"
        f"{registry_push.registry_namespace(acr_profile, 'cn-east-1')}"
    )
    assert (
        f"DOCKER_RT_BUILD_REGISTRY={own_prefix}" in errors[0]["error"]
    ), errors[0]
    assert "DOCKER_RT_REGISTRY_USERNAME" in errors[0]["error"]
    assert "DOCKER_RT_BUILD_PUSH=false" in errors[0]["error"]
    assert "DOCKER_RT_BUILD_PUSH_CHECK=warn" in errors[0]["error"]
    # Fail *before* the expensive part: no context copy, no kaniko.
    assert "Starting kaniko" not in text, text


@pytest.mark.asyncio
async def test_a_reachable_push_target_lets_the_build_proceed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH", "true")
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH_CHECK", "fail")
    _set_push_credentials(monkeypatch)

    sandbox = _FakeBuildSandbox(
        responses=[
            # probe (before the launcher), then launch, then one poll.
            {
                "stdout": (
                    "TARGET reg.example.com 443\n"
                    "ADDR 10.0.0.1\n"
                    "TCP reg.example.com 443 ok\n"
                )
            },
            _launch(),
            _poll(f"docker-rt-digest: {GOOD_DIGEST}\n", state="done rc=0"),
        ]
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream") or "" for event in events)

    assert "tcp=ok" in text, text
    assert "Starting kaniko" in text, text
    assert not [event for event in events if event.get("error")], events


@pytest.mark.asyncio
async def test_warn_mode_builds_even_when_the_push_target_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The archive is still worth having, so there has to be a way to say so."""
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "docker.io/jiangwc3439")
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH", "true")
    monkeypatch.setenv("DOCKER_RT_BUILD_PUSH_CHECK", "warn")
    _set_push_credentials(monkeypatch)

    sandbox = _FakeBuildSandbox(
        responses=[
            {"stdout": "TARGET index.docker.io 443\nTCP index.docker.io 443 fail\n"},
            _launch(),
            _poll(f"docker-rt-digest: {GOOD_DIGEST}\n", state="done rc=0"),
        ]
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream") or "" for event in events)

    assert not [event for event in events if event.get("error")], events
    assert "unreachable from this build sandbox" in text, text
    assert "Starting kaniko" in text, text


@pytest.mark.asyncio
async def test_build_in_sandbox_reports_a_wiped_workdir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vanished workdir means the container changed — not a failed launcher.

    Regression for the multi-stage bug: kaniko deletes the root filesystem when
    it moves to the next stage, and the old code read that as "the launcher did
    not reach the fork", which sent the investigation in the wrong direction.
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_BUILD_POLL_INTERVAL_S", "0.01")
    _set_push_credentials(monkeypatch)

    # The launcher succeeds and output flows, then the filesystem disappears.
    script = [
        _launch(),
        _poll("INFO[0004] Deleting filesystem...\n"),
        _poll(state="wiped"),
    ]
    made = _install_fake_factory(
        monkeypatch, lambda: _FakeBuildSandbox(responses=script)
    )

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )

    errors = [event for event in events if event.get("error")]
    assert errors, events
    assert "died before reporting an exit code" in errors[0]["error"]
    assert "did not reach the fork" not in errors[0]["error"]
    assert len(made) == 2
    assert made[0].cleaned


@pytest.mark.asyncio
async def test_build_in_sandbox_reports_each_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every step the user waits on has to be visible, upload included."""
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_BUILD_POLL_INTERVAL_S", "0.01")
    _set_push_credentials(monkeypatch)

    sandbox = _FakeBuildSandbox(
        stdout=f"INFO[0001] building\ndocker-rt-digest: {GOOD_DIGEST}\n"
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream", "") for event in events)

    for expected in (
        "==> Packing the build context",
        "==> Build context packed",
        "==> Creating the build sandbox",
        "waiting for it to run",
        "==> Build sandbox ready after",
        "==> Uploading the build context",
        "==> Build context uploaded after",
        "==> Starting kaniko",
        "==> kaniko is running",
        "==> kaniko finished after",
        f"==> Built {GOOD_DIGEST}",
        "push target: reg.example.com/rt/myapp:latest",
    ):
        assert expected in text, expected
    assert not [event for event in events if event.get("error")], events


@pytest.mark.asyncio
async def test_a_failed_build_replays_what_the_collapsing_hid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Collapsing must never cost the explanation of a failure."""
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_BUILD_POLL_INTERVAL_S", "0.01")
    _set_push_credentials(monkeypatch)

    noisy = "".join(f"step noise {i}\n" for i in range(20))
    sandbox = _FakeBuildSandbox(
        responses=[
            _launch(),
            {
                "stdout": noisy,
                "stderr": "docker-rt-status: done rc=1\n",
                "returncode": 1,
            },
        ]
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream", "") for event in events)
    errors = [event for event in events if event.get("error")]

    assert errors and "exited with code 1" in errors[0]["error"]
    assert "line(s) of step output hidden" in text
    assert "step noise 19" in text


@pytest.mark.asyncio
async def test_heartbeat_reports_progress_while_a_slow_await_runs() -> None:
    """A long silent wait must say something, or it reads as a hang."""
    from ..backend.build_sandbox import _heartbeat

    async def slow() -> str:
        await asyncio.sleep(0.05)
        return "ok"

    task = asyncio.ensure_future(slow())
    events = [
        event
        async for event in _heartbeat(
            task, label="the build sandbox to start", interval=0.01
        )
    ]
    assert await task == "ok"

    assert events, "a slow wait produced no heartbeat"
    assert all(
        "still waiting for the build sandbox to start" in event["stream"]
        for event in events
    )


@pytest.mark.asyncio
async def test_heartbeat_propagates_the_underlying_failure() -> None:
    """Heartbeating must not swallow the error the wait was going to raise."""
    from ..backend.build_sandbox import _heartbeat

    async def boom() -> None:
        await asyncio.sleep(0.01)
        raise RuntimeError("sandbox never started")

    task = asyncio.ensure_future(boom())
    _ = [event async for event in _heartbeat(task, label="x", interval=0.005)]
    with pytest.raises(RuntimeError, match="sandbox never started"):
        await task



# --------------------------------------------------------------------------
# workspace-storage context staging
# --------------------------------------------------------------------------

_STAGED_STDOUT = f"INFO built\ndocker-rt-digest: {GOOD_DIGEST}\n"


def _staging_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """The usual preconditions for reaching the sandbox at all."""
    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)


@pytest.mark.asyncio
async def test_context_is_staged_through_the_workspace_mount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No context bytes travel through the exec channel when staging works.

    ``put_archive`` is the slow path this replaces, so "it was never called" is
    the point of the test, not an implementation detail.
    """
    from ..backend import build_sandbox

    _staging_ready(monkeypatch)
    context = _context_tar()
    packed = build_sandbox.pack_build_context(context)
    staging = _install_staging(monkeypatch)
    sandbox = _FakeBuildSandbox(stdout=_STAGED_STDOUT, staged_bytes=len(packed))
    captured = _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=context, tags=["myapp"], namespace="ns")
    )
    text = "".join(event.get("stream", "") for event in events)
    stager = staging.stager

    # What went to storage is the gzipped context, under the planned key.
    assert stager.payload == packed

    # The sandbox was created with that directory mounted, and writable — plus
    # the archive directory the image is written to.
    assert captured["mounts"] == [
        _images_mount(),
        context_staging.mount_spec(stager.plan),
    ]

    # The first exec is the stage-in copy — ahead of the launcher, so the mount
    # only has to survive until the copy has been verified.
    stage_in = sandbox.calls[0]["script"]
    assert stager.plan.staged_path in stage_in
    assert f'if [ "$n" != "{len(packed)}" ]' in stage_in
    assert f"rm -rf {stager.plan.staged_dir}" in stage_in
    assert "docker-rt-status" not in stage_in
    assert sandbox.calls[0]["timeout"] == build_sandbox.STAGE_IN_TIMEOUT_S
    # ...and nothing later in the build touches the mount again.
    assert all(stager.plan.mount_path not in c["script"] for c in sandbox.calls[1:])

    assert sandbox.archives == []
    assert stager.cleaned_ok is True
    assert any(event.get("docker_rt") for event in events)
    assert "Build context copied in" in text
    assert "Uploading the build context" not in text


@pytest.mark.asyncio
async def test_a_refused_mount_fails_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No fallback: a mount the cluster refuses is a deployment error.

    Quietly dropping the mount and pushing the context down the exec channel is
    exactly how a misconfigured storage stayed undiagnosed (it only looked like
    a slow build).
    """
    from ..backend import build_sandbox, runtime

    _staging_ready(monkeypatch)
    staging = _install_staging(monkeypatch)
    sandbox = _FakeBuildSandbox(stdout=_STAGED_STDOUT)
    attempts: list[Any] = []

    async def fake_start(**kwargs: Any) -> _FakeBuildSandbox:
        attempts.append(kwargs.get("mounts") or [])
        raise RuntimeError("subPath .docker-rt-build not found")

    monkeypatch.setattr(runtime, "start_kube_environment", fake_start)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream", "") for event in events)
    error = next((event["error"] for event in events if event.get("error")), "")

    assert "cannot mount the staged build context" in error
    assert len(attempts) == 1, "the mount must not be retried without the context"
    assert not sandbox.archives, "no direct upload is allowed any more"
    # Whatever was already uploaded still has to go.
    assert staging.stager.cleaned_ok is True
    assert "retrying without it" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sandbox_kwargs,expected_reason",
    [
        # The script's own size gate failed: rc=9 plus its stderr message.
        (
            {
                "staged_bytes": 1,
                "stage_in_error": "staged context truncated: got 3 bytes, expected 9",
            },
            "truncated",
        ),
        # The copy call answered with something unparseable — no size marker at
        # all. Untrusted rather than assumed fine.
        ({"staged_bytes": None}, "the copy reported no size"),
        # The copy call itself died: dropped websocket or exec deadline.
        ({"raise_on_stage_in": RuntimeError("websocket dropped")}, "did not complete"),
    ],
)
async def test_an_unusable_staged_context_fails_the_build(
    monkeypatch: pytest.MonkeyPatch,
    sandbox_kwargs: dict[str, Any],
    expected_reason: str,
) -> None:
    """A short file must be caught here — and must not be papered over."""
    from ..backend import build_sandbox

    _staging_ready(monkeypatch)
    staging = _install_staging(monkeypatch)
    # ``staged_bytes=None`` means "not the stage-in call", which is exactly what
    # the "no size marker" case wants: the fake answers with the launcher reply.
    sandbox = _FakeBuildSandbox(stdout=_STAGED_STDOUT, **sandbox_kwargs)
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    error = next((event["error"] for event in events if event.get("error")), "")

    assert "cannot use the staged build context" in error
    assert expected_reason in error
    assert not sandbox.archives, "no direct upload is allowed any more"
    assert not any(event.get("docker_rt") for event in events)
    assert staging.stager.cleaned_ok is True


@pytest.mark.asyncio
async def test_staged_context_is_cleaned_up_when_the_build_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Six minutes of build must not leave a multi-GB object in the user's quota."""
    from ..backend import build_sandbox

    _staging_ready(monkeypatch)
    context = _context_tar()
    packed = build_sandbox.pack_build_context(context)
    staging = _install_staging(monkeypatch)
    sandbox = _FakeBuildSandbox(
        stdout="error: failed to solve", returncode=1, staged_bytes=len(packed)
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=context, tags=["myapp"], namespace="ns")
    )

    assert [event["error"] for event in events if event.get("error")]
    assert staging.stager.cleaned_ok is True


@pytest.mark.asyncio
async def test_a_failed_cleanup_is_reported_and_does_not_lose_the_build(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Stage-2 cleanup runs in a ``finally``, so it must never raise."""
    from ..backend import build_sandbox

    _staging_ready(monkeypatch)
    context = _context_tar()
    packed = build_sandbox.pack_build_context(context)
    staging = _install_staging(monkeypatch, cleanup_ok=False)
    sandbox = _FakeBuildSandbox(stdout=_STAGED_STDOUT, staged_bytes=len(packed))
    _install_fake(monkeypatch, sandbox)

    with caplog.at_level("WARNING", logger="docker_rt.build_sandbox"):
        events = await _collect(
            build_sandbox.build_in_sandbox(
                tar_bytes=context, tags=["myapp"], namespace="ns"
            )
        )

        assert staging.stager.cleaned is True
        assert any(event.get("docker_rt") for event in events)
        assert "was left behind" in caplog.text
        assert staging.stager.plan.object_dir in caplog.text


@pytest.mark.asyncio
async def test_storage_mode_fails_the_build_instead_of_falling_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``storage`` is the operator saying "the direct upload is unacceptable"."""
    from ..backend import build_sandbox

    _staging_ready(monkeypatch)
    staging = _install_staging(
        monkeypatch, mode="storage", upload_error=RuntimeError("credentials rejected")
    )
    sandbox = _FakeBuildSandbox()
    captured = _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )

    errors = [event for event in events if event.get("error")]
    assert len(errors) == 1
    assert errors[0]["error"].startswith(
        "cannot stage the build context: credentials rejected"
    )
    assert captured == {}
    assert sandbox.calls == []
    assert sandbox.archives == []
    # Nothing reached storage, so there is nothing to clean up.
    assert staging.count == 1
    assert staging.stager.cleaned is False


@pytest.mark.asyncio
async def test_storage_mode_fails_when_the_mount_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``storage`` must not quietly fall back when the mount cannot be created.

    ``auto`` treats a refused mount as an optimisation to give up on (see
    :func:`test_a_refused_mount_falls_back_to_a_direct_upload`); ``storage`` is
    the operator ruling that route out, so it has to surface as a failure.
    """
    from ..backend import build_sandbox, runtime

    _staging_ready(monkeypatch)
    staging = _install_staging(monkeypatch, mode="storage")
    sandbox = _FakeBuildSandbox(stdout=_STAGED_STDOUT)
    attempts: list[Any] = []

    async def fake_start(**kwargs: Any) -> _FakeBuildSandbox:
        attempts.append(kwargs.get("mounts"))
        raise RuntimeError("subPath .docker-rt-build not found")

    monkeypatch.setattr(runtime, "start_kube_environment", fake_start)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )

    errors = [event for event in events if event.get("error")]
    assert len(errors) == 1
    assert "cannot mount the staged build context" in errors[0]["error"]
    # It never retried without the mount, and never queued a direct upload.
    assert len(attempts) == 1
    assert sandbox.archives == []
    # What was already uploaded still has to go.
    assert staging.stager.cleaned_ok is True


@pytest.mark.asyncio
async def test_a_flaky_launcher_exit_frame_still_starts_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """启动器打印 launched 标记后、退出帧被错报成 1（2026-11-27 pre 网关抖动）。

    启动器是"先 fork、再打标记"，标记到了就说明 worker 已在跑；不能因为退出码
    1 把已经启动的构建判死。
    """
    from ..backend import build_sandbox

    sandbox = _FakeBuildSandbox(stdout=_STAGED_STDOUT, launch_returncode=1)
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream", "") for event in events)

    assert not [event for event in events if event.get("error")]
    assert "launched marker (gateway/stream blip)" in text
    assert len(sandbox.calls) >= 2  # 启动 + 至少一次状态轮询


@pytest.mark.asyncio
async def test_a_flaky_exit_frame_after_the_size_marker_still_builds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """rift exec 偶发把已经干完活的 stage-in 报成 rc=1（2026-11-27 pre 网关抖动）。

    尺寸标记只在 cp、尺寸比对、rm 都成功后打印，是唯一可信的证据；只看退出码
    会把成功的拷贝判死。构建必须继续，并在进度里说明这次抖动。
    """
    from ..backend import build_sandbox

    _staging_ready(monkeypatch)
    context = _context_tar()
    packed = build_sandbox.pack_build_context(context)
    staging = _install_staging(monkeypatch)
    sandbox = _FakeBuildSandbox(
        stdout=_STAGED_STDOUT,
        staged_bytes=len(packed),
        stage_in_returncode=1,
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=context, tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream", "") for event in events)

    assert not [event for event in events if event.get("error")]
    assert "gateway/stream blip" in text
    # 构建确实继续了：launcher 与轮询 exec 都发生过。
    assert len(sandbox.calls) >= 3
    assert staging.stager.cleaned_ok is True


@pytest.mark.asyncio
async def test_storage_mode_fails_when_the_staged_copy_is_unusable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A staged context that did not survive the copy is fatal in ``storage``.

    Quietly uploading it again would hide a broken mount behind a build that
    happens to work.
    """
    from ..backend import build_sandbox

    _staging_ready(monkeypatch)
    staging = _install_staging(monkeypatch, mode="storage")
    sandbox = _FakeBuildSandbox(stdout=_STAGED_STDOUT, staged_bytes=1)
    captured = _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )

    errors = [event for event in events if event.get("error")]
    assert len(errors) == 1
    assert "cannot use the staged build context" in errors[0]["error"]
    # The mount was still requested — that is how the context is meant to arrive.
    assert captured.get("mounts")
    assert sandbox.archives == []
    assert staging.stager.cleaned_ok is True


@pytest.mark.asyncio
async def test_auto_mode_also_refuses_to_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``auto`` is an alias for ``storage`` now — no silent direct upload.

    The old fallback turned a broken deployment into a build that was merely
    slow, which is why nobody fixed the storage configuration.
    """
    from ..backend import build_sandbox

    _staging_ready(monkeypatch)
    staging = _install_staging(
        monkeypatch, mode="auto", upload_error=RuntimeError("no such host")
    )
    sandbox = _FakeBuildSandbox(stdout=_STAGED_STDOUT)
    captured = _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    errors = [event for event in events if event.get("error")]

    assert len(errors) == 1
    assert "no such host" in errors[0]["error"]
    assert captured == {}, "no sandbox is created when staging fails"
    assert sandbox.archives == [], "no direct upload is allowed any more"
    assert not any(event.get("docker_rt") for event in events)
    # Nothing was uploaded, so cleanup is a no-op rather than a bogus delete.
    assert staging.stager.cleaned is False


@pytest.mark.asyncio
async def test_upload_mode_never_creates_a_stager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``upload`` is the escape hatch back to the pre-staging behaviour."""
    from ..backend import build_sandbox

    _staging_ready(monkeypatch)  # leaves DOCKER_RT_BUILD_CONTEXT_MODE=upload
    assert context_staging.staging_enabled() is False
    staging = _install_staging(monkeypatch, mode="upload")
    sandbox = _FakeBuildSandbox(stdout=_STAGED_STDOUT)

    def _explode(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("upload mode must not construct a stager")

    monkeypatch.setattr(context_staging, "StorageStager", _explode)
    captured = _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )

    assert captured["mounts"] == [_images_mount()]
    assert len(sandbox.archives) == 1
    assert any(event.get("docker_rt") for event in events)
    assert staging.count == 0


def test_the_build_sandbox_mounts_the_images_directory() -> None:
    """Mount source and target are the same path, and it is kaniko's constant.

    Mounting it at the workspace path (rather than somewhere kaniko-ish) is safe:
    kaniko adds every mount point from ``/proc/self/mountinfo`` to its ignore list,
    and ``DeleteFilesystem`` skips those directories wholesale, so the wipe it does
    between the stages of a multi-stage build cannot reach the user's images.
    """
    from ..backend import build_sandbox, kaniko

    spec = build_sandbox.images_mount_spec()
    assert spec == {
        "Source": "/workspace/docker_images",
        "Target": "/workspace/docker_images",
        "ReadOnly": False,
    }
    # One path for both sides, so the write target needs no translation.
    assert spec["Source"] == spec["Target"] == kaniko.DEFAULT_IMAGES_DIR


# --------------------------------------------------------------------------
# build-sandbox identity, and sweeping what a `kill -9` leaves running
# --------------------------------------------------------------------------


class _FakeSandboxListing:
    """A stand-in for ``AsyncSandboxClient`` covering only what the sweep uses."""

    def __init__(
        self,
        sandboxes: list[Any] | None = None,
        *,
        list_error: Exception | None = None,
        delete_error: Exception | None = None,
        status: str = "running",
        fail_deletes: int = 0,
    ) -> None:
        self.sandboxes = list(sandboxes or [])
        self.list_error = list_error
        self.delete_error = delete_error
        self.status = status
        self.fail_deletes = fail_deletes
        self.deleted: list[str] = []
        self.paused: list[str] = []
        self.closed = False

    async def list(self) -> list[Any]:
        if self.list_error is not None:
            raise self.list_error
        return list(self.sandboxes)

    async def get_sandbox(self, sandbox_id: str, **_kwargs: Any) -> Any:
        return SimpleNamespace(id=sandbox_id, status=self.status)

    async def pause(self, sandbox_id: str, **_kwargs: Any) -> Any:
        self.paused.append(sandbox_id)
        return SimpleNamespace(id=sandbox_id, status="stopped")

    async def delete(self, sandbox_id: str, **_kwargs: Any) -> None:
        if self.delete_error is not None:
            raise self.delete_error
        if self.fail_deletes > 0:
            self.fail_deletes -= 1
            raise RuntimeError(
                "INTERNAL_SERVER_ERROR: InstanceService.delete_instance-"
                "instance`s status is Running, can not delete!"
            )
        self.deleted.append(sandbox_id)

    async def close(self) -> None:
        self.closed = True


def _sandbox(name: str) -> SimpleNamespace:
    return SimpleNamespace(id=f"sb-{name}", name=name)


def _build_name(suffix: str = "a1b2c3") -> str:
    """A build-sandbox name shaped the way this module mints them."""
    return f"{build_sandbox.BUILD_SANDBOX_NAME_STEM}{suffix}"


def test_build_sandbox_names_are_unique_and_carry_the_prefix() -> None:
    """The name is the only handle the post-crash cleanup has on a sandbox."""
    name = build_sandbox.new_build_sandbox_name()
    assert name != build_sandbox.new_build_sandbox_name()
    assert build_sandbox.is_build_sandbox_name(name)


def test_build_sandbox_names_are_dns_safe() -> None:
    """It becomes a Pod name, so it has to survive the DNS-1123 rules."""
    name = build_sandbox.new_build_sandbox_name()
    assert re.fullmatch(r"[a-z0-9-]+", name)
    assert len(name) <= 63


def test_the_ownership_rule_is_the_prefix_and_nothing_else() -> None:
    """What a sweep may delete is decided here, so both edges are pinned.

    The user's own sandboxes are the case that matters: the platform labels a
    nameless one ``SANDBOX-<uuid>``, and it must never look deletable.
    """
    ours = [
        _build_name(),
        _build_name("012345"),
        _build_name("ABCdef"),
        # Names minted by the previous scheme still carry the prefix — which is
        # what lets this sweep reach leftovers from before it changed.
        _build_name("old-4242-host-a1b2c3"),
    ]
    not_ours = [
        "",
        None,
        "my-web-sandbox",
        "SANDBOX-2f1a9c",
        # The bare prefix, and a longer word that merely starts the same way.
        build_sandbox.BUILD_SANDBOX_NAME_PREFIX,
        f"{build_sandbox.BUILD_SANDBOX_NAME_PREFIX}x-a1b2c3",
        f"other-{_build_name()}",
    ]
    for name in ours:
        assert build_sandbox.is_build_sandbox_name(name) is True, name
    for name in not_ours:
        assert build_sandbox.is_build_sandbox_name(name) is False, name


def test_the_ownership_rule_ignores_surrounding_whitespace() -> None:
    """A padded name is still ours; the platform gives back what it stored."""
    assert build_sandbox.is_build_sandbox_name(f"  {_build_name()}  ") is True


@pytest.mark.asyncio
async def test_build_in_sandbox_names_the_sandbox_it_creates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unnamed sandbox is never swept, so the create has to name it."""
    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)
    sandbox = _FakeBuildSandbox(stdout=f"docker-rt-digest: {GOOD_DIGEST}\n")
    captured = _install_fake(monkeypatch, sandbox)

    await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )

    assert build_sandbox.is_build_sandbox_name(captured["container_name"])
    assert captured["container_name"] != build_sandbox.BUILD_SANDBOX_NAME_PREFIX



@pytest.mark.asyncio
async def test_sweep_deletes_every_build_sandbox_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The prefix is the entire rule — which is exactly why it is pinned here."""
    _clear(monkeypatch)
    first = _build_name("a1b2c3")
    second = _build_name("d4e5f6")
    client = _FakeSandboxListing(
        [
            _sandbox(first),
            _sandbox("my-web-sandbox"),
            _sandbox("SANDBOX-2f1a9c"),
            _sandbox(second),
            SimpleNamespace(id="sb-9", name=None),
        ]
    )

    removed = await build_sandbox.sweep_stale_build_sandboxes(client=client)

    assert removed == [first, second]
    assert client.deleted == [f"sb-{first}", f"sb-{second}"]


@pytest.mark.asyncio
async def test_sweep_deletes_a_sandbox_a_live_build_owns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cost of a prefix rule, stated on purpose rather than discovered later.

    ``list()`` is scoped to the account, not to this machine, so the sweep
    cannot tell a leaked sandbox from one a *live* build — here or on another
    machine — is using. It deletes both. A build that loses its sandbox fails
    visibly and can be re-run, whereas a leaked one burns quota for ever, and
    that is the trade this rule is making.
    """
    _clear(monkeypatch)
    name = _build_name()
    client = _FakeSandboxListing([_sandbox(name)])

    assert await build_sandbox.sweep_stale_build_sandboxes(client=client) == [name]
    assert client.deleted == [f"sb-{name}"]


@pytest.mark.asyncio
async def test_sweep_ignores_names_it_cannot_attribute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everything the user named — or the platform named for them — is left alone."""
    _clear(monkeypatch)
    client = _FakeSandboxListing(
        [
            _sandbox("my-own-sandbox"),
            _sandbox("SANDBOX-2f1a9c"),
            _sandbox(""),
            SimpleNamespace(id="sb-1", name=None),
        ]
    )

    assert await build_sandbox.sweep_stale_build_sandboxes(client=client) == []
    assert client.deleted == []


@pytest.mark.asyncio
async def test_sweep_reports_a_list_that_came_back_entirely_nameless(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unattributable list must be visible, because it looks like a clean one.

    Every sandbox the platform returns carries a name — it mints a default label
    when the caller gave none. So a list in which nothing is named means ``name``
    is no longer reaching us, and the sweep would then delete nothing, for ever,
    with no other trace of why.
    """
    _clear(monkeypatch)
    client = _FakeSandboxListing(
        [SimpleNamespace(id="sb-1", name=None), SimpleNamespace(id="sb-2", name="")]
    )

    with caplog.at_level("WARNING", logger="docker_rt.build_sandbox"):
        removed = await build_sandbox.sweep_stale_build_sandboxes(client=client)

    assert removed == []
    assert "without a name" in caplog.text


@pytest.mark.asyncio
async def test_sweep_stays_quiet_when_the_list_is_merely_not_ours(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Named sandboxes belonging to the user are the ordinary case, not a fault."""
    _clear(monkeypatch)
    client = _FakeSandboxListing([_sandbox("my-own-sandbox")])

    with caplog.at_level("WARNING", logger="docker_rt.build_sandbox"):
        removed = await build_sandbox.sweep_stale_build_sandboxes(client=client)

    assert removed == []
    assert "without a name" not in caplog.text


@pytest.mark.asyncio
async def test_sweep_is_disabled_by_the_knob(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_SANDBOX_SWEEP", "false")
    client = _FakeSandboxListing([_sandbox(_build_name())])

    assert await build_sandbox.sweep_stale_build_sandboxes(client=client) == []
    assert client.deleted == []


@pytest.mark.asyncio
async def test_sweep_still_runs_when_failed_builds_are_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KEEP 只影响"失败后是否保留本次沙箱"，不能再把清扫关掉。

    否则默认 KEEP=true 会让崩溃留下的沙箱永远堆着。
    """
    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_SANDBOX_KEEP", "true")
    client = _FakeSandboxListing([_sandbox(_build_name())])

    removed = await build_sandbox.sweep_stale_build_sandboxes(client=client)
    assert removed, "清扫必须照常执行"
    assert client.deleted


@pytest.mark.asyncio
async def test_sweep_survives_a_list_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unreachable API server must not turn into a watcher failure."""
    _clear(monkeypatch)
    client = _FakeSandboxListing(list_error=RuntimeError("no route to host"))

    assert await build_sandbox.sweep_stale_build_sandboxes(client=client) == []


@pytest.mark.asyncio
async def test_sweep_continues_after_a_delete_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear(monkeypatch)
    first = _build_name("a1b2c3")
    second = _build_name("d4e5f6")

    class _Flaky(_FakeSandboxListing):
        async def delete(self, sandbox_id: str, **_kwargs: Any) -> None:
            if sandbox_id == f"sb-{first}":
                raise RuntimeError("409 conflict")
            self.deleted.append(sandbox_id)

    client = _Flaky([_sandbox(first), _sandbox(second)])

    assert await build_sandbox.sweep_stale_build_sandboxes(client=client) == [second]


@pytest.mark.asyncio
async def test_sweep_skips_a_sandbox_without_an_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear(monkeypatch)
    client = _FakeSandboxListing([SimpleNamespace(id="", name=_build_name())])

    assert await build_sandbox.sweep_stale_build_sandboxes(client=client) == []
    assert client.deleted == []


@pytest.mark.asyncio
async def test_sweep_closes_a_client_it_opened_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The watcher is a short-lived process: it must not leak its connection pool."""
    from ..backend import pyromind_sdk_env

    _clear(monkeypatch)
    client = _FakeSandboxListing([_sandbox(_build_name())])
    monkeypatch.setattr(pyromind_sdk_env, "get_sandbox_client", lambda: client)

    removed = await build_sandbox.sweep_stale_build_sandboxes()

    assert removed
    assert client.closed is True


@pytest.mark.asyncio
async def test_sweep_leaves_a_client_it_was_given_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ownership is per-call: the daemon's long-lived client is not ours to close."""
    _clear(monkeypatch)
    client = _FakeSandboxListing([_sandbox(_build_name())])

    await build_sandbox.sweep_stale_build_sandboxes(client=client)

    assert client.closed is False


def test_a_host_only_acr_prefix_is_rejected_before_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ACR 的推送前缀少了命名空间 → **构建之前**就拒绝，别等构建跑完才 401。

    2026-10-09 用户的真实场景：`DOCKER_RT_BUILD_REGISTRY` 只给了 host，
    于是推 `…/my-console:dev-5`（少了 `/my-team`），kaniko 91 秒全成功、
    最后一行 `401 Unauthorized`；同一个 host 的 `docker login` 却是成功的。
    """
    from ..backend.build_sandbox import build_prerequisites_error

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:v1-debug")
    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1#pre")
    monkeypatch.setenv(
        "DOCKER_RT_BUILD_REGISTRY", "pyromind-registry.cn-shanghai.cr.aliyuncs.com"
    )
    _set_push_credentials(monkeypatch)

    message = build_prerequisites_error(["my-console:dev-5"], push=True)
    assert message
    assert "carries no namespace" in message
    assert "401" in message
    # 命名空间由**参数**给，代码不替用户填
    assert "Nothing is appended for you" in message

    # 补上命名空间就该放行
    monkeypatch.setenv(
        "DOCKER_RT_BUILD_REGISTRY",
        "pyromind-registry-vpc.cn-shanghai.cr.aliyuncs.com/my-team",
    )
    assert build_prerequisites_error(["my-console:dev-5"], push=True) is None


def test_push_rejected_hint_explains_an_acr_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """kaniko 的推送 401 只有状态码，这里要把可能的原因点出来。"""
    from ..backend.build_sandbox import push_rejected_hint
    from ..backend import registry_push

    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1#pre")
    monkeypatch.setenv(
        "DOCKER_RT_BUILD_REGISTRY",
        "pyromind-registry.cn-shanghai.cr.aliyuncs.com/my-team",
    )
    _set_push_credentials(monkeypatch)

    raw = (
        "INFO[0090] Pushing image to pyromind-registry.cn-shanghai.cr.aliyuncs.com"
        "/my-team/my-console:dev-5 \n"
        "error pushing image: failed to push to destination …: unexpected status "
        "code 401 Unauthorized (HEAD responses have no body, use GET for details)\n"
    )
    hint = push_rejected_hint(raw)
    assert hint
    assert "401/403" in hint
    # 说清"仓库路径"和"凭据属于哪个 host"这两件事
    assert "repo path must exist" in hint
    # namespace 文案来自 profile 配置默认值，测试里不写死
    acr_profile = registry_push.registry_profile("cn-east-1")
    assert (
        f"the namespace is {registry_push.registry_namespace(acr_profile, 'cn-east-1')!r}"
        in hint
    )
    assert "credentials must be valid for that host" in hint
    assert "username_password" in hint


def test_push_rejected_hint_stays_quiet_otherwise() -> None:
    """不是推送 401/403 就别插话。"""
    from ..backend.build_sandbox import push_rejected_hint

    assert push_rejected_hint("") is None
    # Dockerfile 自己失败：没有推送失败这回事
    assert push_rejected_hint("INFO[0012] error building image: exit status 1") is None
    # 推送失败但不是鉴权问题（比如超时）—— 那条由预检/网络提示管，别抢话
    assert (
        push_rejected_hint(
            "error pushing image: … dial tcp 104.244.46.5:443: i/o timeout"
        )
        is None
    )


def test_the_prefix_is_used_verbatim_no_namespace_is_ever_appended() -> None:
    """``registry`` 是逐字用的：告诉我们前缀是什么，我们就拼什么。

    用户 2026-10-09 明确要求："不要默认加吧，还像以前一样，在参数中，不然这样以后
    换命名空间或者推送不同的命名空间还要改代码"。所以这里把"代码不会替你补命名空间"
    钉成断言 —— 检查只负责**拒绝**一个没有命名空间的 ACR 前缀，绝不改写它。
    """
    from ..backend.build_sandbox import resolve_targets

    # 自定义命名空间：原样用，不会被换成 profile 的默认值
    aliases, error = resolve_targets(
        ["app:1"], registry="pyromind-registry.cn-shanghai.cr.aliyuncs.com/other-ns"
    )
    assert error is None
    assert aliases["app:1"] == (
        "pyromind-registry.cn-shanghai.cr.aliyuncs.com/other-ns/app:1"
    )

    # 多级命名空间也原样保留
    aliases, error = resolve_targets(
        ["app:1"], registry="reg.example.com/team/sub"
    )
    assert aliases["app:1"] == "reg.example.com/team/sub/app:1"

    # 就算前缀里**没有**命名空间，这里也照样原样拼 —— 是 build_prerequisites_error
    # 负责在构建之前把它拦下来，而不是这一层偷偷补上
    aliases, error = resolve_targets(
        ["app:1"], registry="pyromind-registry.cn-shanghai.cr.aliyuncs.com"
    )
    assert aliases["app:1"] == "pyromind-registry.cn-shanghai.cr.aliyuncs.com/app:1"


def test_push_rejected_hint_points_at_the_missing_acr_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ACR 对"仓库不存在"也回 401 —— 建仓被跳过时要把这条说出来。

    2026-10-09 用户的第二类 401：他把 ``DOCKER_RT_ACR_ACCESS_KEY_SECRET`` 写成了
    ``DOCKER_RT_ACR_SECRET``，建仓那步被静默跳过，构建跑完 216 秒后 ACR 回
    ``UNAUTHORIZED: authentication required``（仓库 ``my-team/my-console-1`` 不存在）。
    """
    from ..backend.build_sandbox import push_rejected_hint

    _clear(monkeypatch)
    monkeypatch.setenv("PYROMIND_CLUSTER", "cn-east-1#pre")
    monkeypatch.setenv(
        "DOCKER_RT_BUILD_REGISTRY",
        "pyromind-registry.cn-shanghai.cr.aliyuncs.com/my-team",
    )
    _set_push_credentials(monkeypatch)
    # 名字写错了：ID 和实例 ID 都对，只有 secret 那个变量不存在
    monkeypatch.setenv("DOCKER_RT_ACR_ACCESS_KEY_ID", "LTAIxxxxxxxxxxxxxxxx")
    monkeypatch.setenv("DOCKER_RT_ACR_INSTANCE_ID", "cri-xxxxxxxxxxxx")
    monkeypatch.setenv("DOCKER_RT_ACR_SECRET", "typo")

    raw = (
        "error pushing image: failed to push to destination "
        "pyromind-registry.cn-shanghai.cr.aliyuncs.com/my-team/my-console-1:dev-5: "
        "POST https://pyromind-registry.cn-shanghai.cr.aliyuncs.com/v2/my-team/"
        "my-console-1/blobs/uploads/: UNAUTHORIZED: authentication required\n"
    )
    hint = push_rejected_hint(
        raw, ["pyromind-registry.cn-shanghai.cr.aliyuncs.com/my-team/my-console-1:dev-5"]
    )
    assert hint
    assert "my-team/my-console-1:dev-5" in hint  # 精确指出推的是哪个仓库
    assert "created *first*" in hint
    assert "DOCKER_RT_ACR_ACCESS_KEY_SECRET" in hint
    # 顺带把"你还有个变量是错的"也带上
    assert "did you mean" in hint or "unrecognised" in hint


# --------------------------------------------------------------------------
# build context：客户端可能已经压过它
# --------------------------------------------------------------------------


def _a_real_tar() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, content in (("Dockerfile", b"FROM scratch\n"), ("a.txt", b"hello\n")):
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


@pytest.mark.parametrize(
    "compress",
    [
        pytest.param(gzip.compress, id="gzip"),
        pytest.param(bz2.compress, id="bzip2"),
        pytest.param(lzma.compress, id="xz"),
    ],
)
def test_pack_build_context_unwraps_a_compressed_context(compress) -> None:
    """客户端发来的 context 可能**已经压过**，必须先解开再压给 kaniko。

    2026-10-09/10 实测：`docker compose build`（classic builder + `--compress`，
    或 context 写成 `.tar.gz` URL）发来一个 772 B 的 gzip 流，我们**又压了一层**，
    kaniko 于是只报 `error resolving source context: archive/tar: invalid tar header`，
    0.1 秒就挂 —— 看起来完全不像压缩问题。moby 的 daemon 是靠 magic 嗅探解压的
    （`archive.DecompressStream`），我们也得这么做。
    """
    from ..backend.build_sandbox import pack_build_context

    original = _a_real_tar()
    packed = pack_build_context(compress(original))
    # kaniko 拿到的是**单层** gzip 的真实 tar
    assert gzip.decompress(packed) == original


def test_pack_build_context_leaves_a_plain_tar_alone() -> None:
    """没压过的 context 原样处理（别把正常路径弄坏）。"""
    from ..backend.build_sandbox import pack_build_context

    original = _a_real_tar()
    assert gzip.decompress(pack_build_context(original)) == original


def test_context_compression_sniffs_the_families_moby_supports() -> None:
    from ..backend.build_sandbox import context_compression

    assert context_compression(b"") == ""
    assert context_compression(_a_real_tar()) == ""
    assert context_compression(gzip.compress(b"x")) == "gzip"
    assert context_compression(bz2.compress(b"x")) == "bzip2"
    assert context_compression(lzma.compress(b"x")) == "xz"
    assert context_compression(b"\x28\xb5\x2f\xfd" + b"junk") == "zstd"


def test_an_unsupported_context_compression_fails_with_something_actionable() -> None:
    """解不开的时候不能产出"坏 tar"，要直接说清怎么办。"""
    from ..backend.build_sandbox import pack_build_context

    # zstd：本仓库跑的 Python(<3.14) 没有自带支持时，报错必须点名这件事和退路
    with pytest.raises(ValueError) as caught:
        pack_build_context(b"\x28\xb5\x2f\xfd" + b"\x00" * 32)
    text = str(caught.value)
    assert "zstd" in text
    assert "--compress=false" in text or "zstandard" in text


@pytest.mark.asyncio
async def test_sweep_pauses_a_running_sandbox_before_deleting_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """平台的规矩：**Running 的实例删不掉**，必须先 pause。

    2026-10-10 实测的报错就是这句 —— `docker rm` / `docker rm -f` 走的也是这套
    （`PyromindSDK.cleanup()` → pause → delete）。而清扫里原来直接 `client.delete()`，
    于是一个都没删掉过：构建沙箱的常态就是 Running（`sleep infinity`）。
    """
    _clear(monkeypatch)
    name = _build_name()
    client = _FakeSandboxListing([_sandbox(name)], status="running")

    assert await build_sandbox.sweep_stale_build_sandboxes(client=client) == [name]
    assert client.paused == [f"sb-{name}"], "Running 的沙箱必须先 pause"
    assert client.deleted == [f"sb-{name}"]


@pytest.mark.asyncio
async def test_sweep_does_not_pause_a_sandbox_that_is_already_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非 Running 平台允许直接删 —— 少一次 pause 往返。"""
    _clear(monkeypatch)
    name = _build_name()
    client = _FakeSandboxListing([_sandbox(name)], status="stopped")

    assert await build_sandbox.sweep_stale_build_sandboxes(client=client) == [name]
    assert client.paused == []
    assert client.deleted == [f"sb-{name}"]


@pytest.mark.asyncio
async def test_sweep_retries_a_delete_that_races_the_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pause 的状态迁移要一会儿，delete 会先撞上"还在 Running" —— 退避重试。"""
    _clear(monkeypatch)
    monkeypatch.setattr(build_sandbox, "SWEEP_DELETE_RETRY_DELAY_S", 0.0)
    name = _build_name()
    client = _FakeSandboxListing([_sandbox(name)], status="running", fail_deletes=2)

    assert await build_sandbox.sweep_stale_build_sandboxes(client=client) == [name]
    assert client.paused == [f"sb-{name}"]
    assert client.deleted == [f"sb-{name}"]      # 第三次成功


@pytest.mark.asyncio
async def test_sweep_reports_a_sandbox_that_simply_will_not_delete(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """一直删不掉就 warning 一次、继续下一个，绝不能把清扫整个带崩。"""
    _clear(monkeypatch)
    monkeypatch.setattr(build_sandbox, "SWEEP_DELETE_ATTEMPTS", 2)
    monkeypatch.setattr(build_sandbox, "SWEEP_DELETE_RETRY_DELAY_S", 0.0)
    name = _build_name()
    client = _FakeSandboxListing([_sandbox(name)], status="running", fail_deletes=99)

    with caplog.at_level(logging.WARNING):
        removed = await build_sandbox.sweep_stale_build_sandboxes(client=client)

    assert removed == [], "删不掉就不能报成删了"
    assert "failed to delete leftover build sandbox" in caplog.text
    assert client.paused == [f"sb-{name}"]


def test_the_build_sandbox_sweep_is_off_unless_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**默认不清理**：``kill -9`` 漏下的沙箱交给用户自己删。

    用户 2026-10-10：「我感觉你这个最后清理的有问题啊，不要清理了，用户自己停，
    或者自己删除吧」。理由：前缀 + 账号级的 ``list()`` 分不出"崩溃漏下的"和
    "另一台机器上正在跑的构建"的沙箱，清错就把别人的构建删了。
    所以默认关，只有 ``DOCKER_RT_BUILD_SANDBOX_SWEEP=true`` 才开。
    """
    monkeypatch.delenv("DOCKER_RT_BUILD_SANDBOX_SWEEP", raising=False)
    assert build_sandbox.sandbox_sweep_enabled() is False

    for value in ("true", "1", "on", "yes"):
        monkeypatch.setenv("DOCKER_RT_BUILD_SANDBOX_SWEEP", value)
        assert build_sandbox.sandbox_sweep_enabled() is True, value

    # 空值 / 乱七八糟的值 = 关（不能因为拼错就变成"悄悄开始删")
    for value in ("", "false", "0", "no", "maybe"):
        monkeypatch.setenv("DOCKER_RT_BUILD_SANDBOX_SWEEP", value)
        assert build_sandbox.sandbox_sweep_enabled() is False, value


@pytest.mark.asyncio
async def test_a_disabled_sweep_deletes_nothing_and_says_how_to_do_it_by_hand(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """关掉之后：一个都不删、一次 ``list()`` 都不发，只留一条"自己怎么删"的提示。"""
    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_SANDBOX_SWEEP", "false")
    name = _build_name()
    client = _FakeSandboxListing([_sandbox(name)])

    with caplog.at_level(logging.INFO):
        removed = await build_sandbox.sweep_stale_build_sandboxes(client=client)

    assert removed == []
    assert client.deleted == []
    assert client.paused == []
    assert "sweep is off" in caplog.text
    assert "docker rm -f" in caplog.text


# --------------------------------------------------------------------------
# the local (no-upload) route — a daemon started from a JupyterLab terminal
# --------------------------------------------------------------------------


class _RecordingLocalStager(context_staging.LocalStager):
    """The real LocalStager, but cleanup records instead of deleting.

    The end-to-end test needs to see the unpacked tree *after* the build has
    finished — which is exactly when the real cleanup has removed it. Trading
    the deletion (unit-tested in test_context_staging) for observability keeps
    the assertion about what landed on disk honest.
    """

    def __init__(self, plan: Any) -> None:
        super().__init__(plan)
        self.cleaned = False

    def cleanup(self) -> bool:
        self.cleaned = True
        return True


def _install_local_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_dir: Any,
    *,
    ready: bool = True,
) -> list[_RecordingLocalStager]:
    """auto mode with the workspace pointed at a temp dir; records stagers."""
    from ..backend import context_staging as cs

    _staging_ready(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_CONTEXT_MODE", "auto")
    monkeypatch.setenv("DOCKER_RT_BUILD_STAGING_WORKSPACE", str(tmp_dir))
    monkeypatch.setattr(cs, "local_workspace_ready", lambda: ready)
    created: list[_RecordingLocalStager] = []

    def factory(plan: Any, **_kwargs: Any) -> _RecordingLocalStager:
        stager = _RecordingLocalStager(plan)
        created.append(stager)
        return stager

    monkeypatch.setattr(cs, "LocalStager", factory)
    return created


@pytest.mark.asyncio
async def test_a_jupyterlab_daemon_unpacks_the_context_and_builds_in_place(
    monkeypatch: pytest.MonkeyPatch, tmp_dir: Any
) -> None:
    """The whole point: no upload, no copy inside the sandbox, no archive.

    The context is unpacked onto the shared workspace filesystem — the very one
    the sandbox mounts — and kaniko is pointed at that directory
    (``--context dir://…``), so it reads the tree where it lies instead of
    untarring an archive somebody had to copy in first.
    """
    from ..backend import build_sandbox

    context = _context_tar()
    created = _install_local_staging(monkeypatch, tmp_dir)
    sandbox = _FakeBuildSandbox(
        stdout=_STAGED_STDOUT,
        responses=[
            # 1. the verify exec — no copy, just prove the mount is real
            {"stdout": f"{context_staging.CONTEXT_MARKER}1\n"},
            # 2. the launcher
            {"stderr": "docker-rt-status: launched\n"},
            # 3. one poll that reports the build finished
            {"stdout": _STAGED_STDOUT, "stderr": "docker-rt-status: done rc=0\n"},
        ],
    )
    captured = _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=context, tags=["myapp"], namespace="ns")
    )
    text = "".join(event.get("stream", "") for event in events)

    assert len(created) == 1
    stager = created[0]
    # The Dockerfile is on disk, under the very path the mount exposes.
    unpacked = (
        tmp_dir / ".docker-rt-build" / stager.plan.build_id / "context" / "Dockerfile"
    )
    assert unpacked.is_file()
    assert unpacked.read_bytes() == b"FROM scratch\n"
    assert "no upload" in text
    assert "Build context in place" in text

    # No tar travelled through the sandbox file API and nothing was copied.
    assert sandbox.archives == []
    assert captured["mounts"] == [
        _images_mount(),
        context_staging.mount_spec(stager.plan),
    ]
    verify = sandbox.calls[0]["script"]
    assert stager.plan.staged_context in verify
    assert sandbox.calls[0]["timeout"] == build_sandbox.STAGE_IN_TIMEOUT_S

    # kaniko builds out of the mounted directory — no tar:// anywhere.
    worker = _worker_script(sandbox, index=1)
    assert f"--context=dir://{stager.plan.staged_context}" in worker
    assert "tar://" not in worker
    assert stager.cleaned is True
    assert any(event.get("docker_rt") for event in events)


@pytest.mark.asyncio
async def test_a_daemon_outside_the_cluster_still_uploads(
    monkeypatch: pytest.MonkeyPatch, tmp_dir: Any
) -> None:
    """A laptop daemon (or a closed terminal): the storage route, unchanged."""
    from ..backend import build_sandbox

    _staging_ready(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_STAGING_WORKSPACE", str(tmp_dir))
    # Pins local_workspace_ready False — the environment this test describes.
    storage = _install_staging(monkeypatch)
    context = _context_tar()
    packed = build_sandbox.pack_build_context(context)
    sandbox = _FakeBuildSandbox(stdout=_STAGED_STDOUT, staged_bytes=len(packed))
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=context, tags=["myapp"], namespace="ns")
    )

    assert storage.count == 1
    assert storage.stager.payload == packed
    assert sandbox.archives == []
    # Nothing was written to the workspace by a local route.
    assert not (tmp_dir / ".docker-rt-build").exists()
    assert any(event.get("docker_rt") for event in events)


@pytest.mark.asyncio
async def test_forced_local_mode_without_the_environment_fails_before_a_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``local`` forced on a daemon that is not in the cluster is an error.

    It must fail *before* a sandbox is spent, and it must name the variable to
    unset — an operator who forced this needs to know which switch to flip.
    """
    from ..backend import build_sandbox, runtime

    _staging_ready(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_CONTEXT_MODE", "local")
    monkeypatch.setattr(context_staging, "local_workspace_ready", lambda: False)
    context = _context_tar()
    starts: list[Any] = []

    async def fake_start(**kwargs: Any) -> Any:
        starts.append(kwargs)
        raise AssertionError("no sandbox may be spent on a misrouted build")

    monkeypatch.setattr(runtime, "start_kube_environment", fake_start)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=context, tags=["myapp"], namespace="ns")
    )

    errors = [event for event in events if event.get("error")]
    assert len(errors) == 1
    assert "DOCKER_RT_BUILD_CONTEXT_MODE=local" in errors[0]["error"]
    assert starts == []


@pytest.mark.asyncio
async def test_a_failed_local_write_falls_back_to_the_direct_upload(
    monkeypatch: pytest.MonkeyPatch, tmp_dir: Any
) -> None:
    """auto mode: a workspace that cannot hold the context is not fatal.

    Both routes end on the same filesystem, so the independent fallback is the
    sandbox-local upload — one retry, and the build still succeeds.
    """
    from ..backend import build_sandbox
    from ..backend import context_staging as cs

    _staging_ready(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_CONTEXT_MODE", "auto")
    monkeypatch.setattr(cs, "local_workspace_ready", lambda: True)
    blocker = tmp_dir / "a-file"
    blocker.write_text("not a directory")
    monkeypatch.setenv("DOCKER_RT_BUILD_STAGING_WORKSPACE", str(blocker))
    context = _context_tar()
    sandbox = _FakeBuildSandbox(stdout=_STAGED_STDOUT)
    captured = _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(tar_bytes=context, tags=["myapp"], namespace="ns")
    )
    text = "".join(event.get("stream", "") for event in events)

    assert "Could not unpack the build context into the shared workspace" in text
    # No staging mount was requested, and the context went through the exec
    # channel instead.
    assert captured["mounts"] == [_images_mount()]
    assert len(sandbox.archives) == 1
    assert any(event.get("docker_rt") for event in events)


# --------------------------------------------------------------------------
# failure hints
# --------------------------------------------------------------------------


def test_a_missing_context_file_is_recognised_in_the_real_kaniko_log() -> None:
    from ..backend import build_sandbox

    log = (
        "error building image: error building stage: failed to get files used "
        "from context: failed to get relative files: lstat "
        "/kaniko/buildcontext/go.mod: no such file or directory\n"
    )
    hint = build_sandbox.missing_context_files_hint(log)
    assert "`-f` only selects the Dockerfile" in hint
    assert "<project-dir>" in hint

    # An unrelated failure must not get the lecture.
    assert build_sandbox.missing_context_files_hint("error: exit status 1") == ""
    assert build_sandbox.missing_context_files_hint("") == ""


@pytest.mark.asyncio
async def test_a_context_missing_the_dockerfiles_files_is_explained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`-f` elsewhere + context `.` is the trap; say which argument was wrong.

    The daemon cannot detect this up front — the Docker API never sends the
    Dockerfile's original path, only a ``.dockerfile.<hash>`` name inside the
    tar — so the failure path is where the explanation has to land.
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)
    log = (
        "INFO[0001] Unpacking rootfs as cmd COPY go.mod go.sum ./ requires it.\n"
        "error building image: error building stage: failed to get files used "
        "from context: failed to get relative files: lstat "
        "/kaniko/buildcontext/go.mod: no such file or directory\n"
    )
    sandbox = _FakeBuildSandbox(stdout=log, returncode=1)
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream", "") for event in events)

    assert "the build context does not contain the files" in text
    assert "docker build -f <project-dir>/Dockerfile -t <tag> <project-dir>" in text
    assert any(event.get("error") for event in events)


# --------------------------------------------------------------------------
# retrying the launch — only when the command provably never started
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_first_frame_timeout_retries_the_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """中间件没读到首帧 ⇒ 命令没跑 ⇒ 重试安全（2026-10-23 用户实测）。

    现象：sandbox 起了 136s，前一次 exec（拷贝 context 3.7s）还成功，紧接着
    启动 kaniko 却收到 ``no exec-stream request frame within 10s`` —— 那是一帧
    没送达，不是 sandbox 坏了。一次抖动不该毁掉整个构建。
    """
    from ..backend import build_sandbox
    from ...exec_stream import SandboxExecStreamError

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)
    monkeypatch.setattr(build_sandbox, "LAUNCH_BACKOFF_S", 0.0)
    sandbox = _FakeBuildSandbox(
        stdout=_STAGED_STDOUT,
        raise_on_exec_once=SandboxExecStreamError(
            "no exec-stream request frame within 10s; closing",
            code="EXEC_STREAM_FIRST_FRAME_TIMEOUT",
        ),
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream", "") for event in events)

    assert "retrying (2/3)" in text
    # Two launch attempts, then one poll.
    assert len(sandbox.calls) == 3
    assert any(event.get("docker_rt") for event in events)


@pytest.mark.asyncio
async def test_a_lost_stream_is_never_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``EXEC_STREAM_LOST`` 的方向相反：命令可能已经跑过，重试会启动第二个构建。"""
    from ..backend import build_sandbox
    from ...exec_stream import SandboxExecStreamError

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)
    monkeypatch.setattr(build_sandbox, "LAUNCH_BACKOFF_S", 0.0)
    sandbox = _FakeBuildSandbox(
        stdout=_STAGED_STDOUT,
        raise_on_exec=SandboxExecStreamError(
            "exec stream lost before any exit event", code="EXEC_STREAM_LOST"
        ),
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )

    assert len([e for e in events if e.get("error")]) == 1
    assert len(sandbox.calls) == 1  # no second launch
    assert not any("retrying" in e.get("stream", "") for e in events)


@pytest.mark.asyncio
async def test_the_last_failed_retry_says_the_build_never_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重试用尽时要说清"命令没跑过、可以放心重试这次构建"。"""
    from ..backend import build_sandbox
    from ...exec_stream import SandboxExecStreamError

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)
    monkeypatch.setattr(build_sandbox, "LAUNCH_BACKOFF_S", 0.0)
    sandbox = _FakeBuildSandbox(
        stdout=_STAGED_STDOUT,
        raise_on_exec=SandboxExecStreamError(
            "no exec-stream request frame within 10s; closing",
            code="EXEC_STREAM_FIRST_FRAME_TIMEOUT",
        ),
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
        )
    )
    errors = [e for e in events if e.get("error")]

    assert len(errors) == 1
    assert "never started" in errors[0]["error"]
    assert len(sandbox.calls) == build_sandbox.LAUNCH_ATTEMPTS


def test_only_pre_start_failures_count_as_never_started() -> None:
    from ..backend import build_sandbox
    from ...exec_stream import SandboxExecStreamError

    assert build_sandbox._command_never_started(
        SandboxExecStreamError("x", code="EXEC_STREAM_FIRST_FRAME_TIMEOUT")
    )
    assert build_sandbox._command_never_started(
        SandboxExecStreamError("no exec-stream request frame within 10s; closing")
    )
    assert not build_sandbox._command_never_started(
        SandboxExecStreamError("x", code="EXEC_STREAM_LOST")
    )
    assert not build_sandbox._command_never_started(RuntimeError("boom"))


# --------------------------------------------------------------------------
# a lost exit frame is not a failed copy
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_lost_stage_in_stream_is_accepted_when_the_marker_arrived(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """30 字节的标记到了 ⇒ 拷贝成功，只是 exit 帧丢了（2026-10-23 实测）。

    stage-in 脚本的顺序是「cp → ``wc -c`` 校验 → 清理 → 打标记」，标记出现在
    已收到的字节里，就说明前面每一步都过了。以前这里判成失败，把 650 KiB 又
    重传了一遍。
    """
    from ...exec_stream import SandboxExecStreamError
    from ..backend import build_sandbox

    context = _context_tar()
    packed = build_sandbox.pack_build_context(context)
    _staging_ready(monkeypatch)
    storage = _install_staging(monkeypatch)
    sandbox = _FakeBuildSandbox(
        stdout=_STAGED_STDOUT,
        responses=[
            {
                "stdout": f"{context_staging.SIZE_MARKER}{len(packed)}\n",
                "raise": SandboxExecStreamError(
                    "exec stream connection lost before any exit event",
                    code="EXEC_STREAM_LOST",
                ),
            },
            {"stderr": "docker-rt-status: launched\n"},
            {"stdout": _STAGED_STDOUT, "stderr": "docker-rt-status: done rc=0\n"},
        ],
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=context, tags=["myapp"], namespace="ns"
        )
    )
    text = "".join(event.get("stream", "") for event in events)

    assert storage.count == 1, text
    assert "exit frame was lost" in text
    assert "uploading directly" not in text
    assert sandbox.archives == []  # nothing re-uploaded
    assert any(event.get("docker_rt") for event in events)


@pytest.mark.asyncio
async def test_run_exec_keeps_the_output_that_arrived_before_the_stream_died() -> None:
    """``_run_exec`` 把已收到的输出挂在异常上，而不是随异常一起丢掉。"""
    from ...exec_stream import SandboxExecStreamError
    from ..backend import build_sandbox

    sandbox = _FakeBuildSandbox(
        responses=[
            {
                "stdout": "half a line",
                "raise": SandboxExecStreamError("lost", code="EXEC_STREAM_LOST"),
            }
        ]
    )

    with pytest.raises(SandboxExecStreamError) as info:
        await build_sandbox._run_exec(sandbox, "echo x", timeout=5)

    partial = build_sandbox._partial_result(info.value)
    assert partial is not None
    assert partial.stdout == "half a line"
    # A plain error carries no partial result and must not crash the helper.
    assert build_sandbox._partial_result(RuntimeError("boom")) is None


# --------------------------------------------------------------------------
# no unbounded await: a stalled exec must not hang the build forever
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_hung_poll_fails_the_build_instead_of_hanging_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2026-10-23 实测：kaniko 早已推完镜像、``build.rc`` 都写了，轮询却永不返回。

    服务端的 ``timeout`` 只约束命令，不保证一定有结束帧；客户端不加墙钟就会
    永远等下去（CLI 一直打 "still building…"，沙箱十几分钟不释放）。
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)
    monkeypatch.setattr(build_sandbox, "_exec_deadline", lambda timeout: 0.05)
    monkeypatch.setattr(build_sandbox, "poll_interval", lambda: 0.01)
    # The launch answers; every poll after it stalls without closing.
    made = _install_fake_factory(
        monkeypatch,
        lambda: _FakeBuildSandbox(stdout=_STAGED_STDOUT, hang_after_calls=1),
    )

    events = await asyncio.wait_for(
        _collect(
            build_sandbox.build_in_sandbox(
                tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
            )
        ),
        timeout=10,
    )

    errors = [event for event in events if event.get("error")]
    assert len(errors) == 1
    assert "died before reporting an exit code" in errors[0]["error"]
    assert "Retried with 32Gi" in "".join(e.get("stream", "") for e in events)
    assert len(made) == 2
    for sandbox in made:
        assert len(sandbox.calls) == 1 + build_sandbox.MAX_POLL_FAILURES


@pytest.mark.asyncio
async def test_a_hung_launch_is_bounded_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """启动阶段的 exec 同样要封顶，否则整个构建停在 "Starting kaniko…"。"""
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)
    monkeypatch.setattr(build_sandbox, "_exec_deadline", lambda timeout: 0.05)
    sandbox = _FakeBuildSandbox(stdout=_STAGED_STDOUT, hang_after_calls=0)
    _install_fake(monkeypatch, sandbox)

    events = await asyncio.wait_for(
        _collect(
            build_sandbox.build_in_sandbox(
                tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
            )
        ),
        timeout=10,
    )

    errors = [event for event in events if event.get("error")]
    assert len(errors) == 1
    message = errors[0]["error"]
    assert "cannot start the build in the sandbox" in message
    # ...and never a bare colon: `str(TimeoutError())` is "", which produced
    # "cannot start the build in the sandbox: " with nothing after it (2026-10-23).
    assert message.split("sandbox:", 1)[1].strip()
    assert "no answer within" in message
    # A hung launch is not "the command never started" — no blind retry.
    assert len(sandbox.calls) == 1


def test_an_exception_with_no_message_still_says_something() -> None:
    from ..backend import build_sandbox

    assert build_sandbox._error_text(RuntimeError("boom")) == "boom"
    assert build_sandbox._error_text(asyncio.TimeoutError(), timeout=75) == (
        "no answer within 75s"
    )
    assert build_sandbox._error_text(asyncio.TimeoutError()) == "timed out"
    # A plain empty exception falls back to its type, never to "".
    assert build_sandbox._error_text(Exception()) == "Exception"


def test_the_exec_deadline_leaves_room_for_the_servers_own_timeout() -> None:
    from ..backend import build_sandbox

    assert build_sandbox._exec_deadline(60) > 60
    assert build_sandbox._exec_deadline(0) >= 1.0


@pytest.mark.asyncio
async def test_losing_the_sandbox_reports_where_the_build_got_to(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """连续失败时必须回答：上次答话是什么时候、当时到哪一步、镜像可能已推。

    这就是 2026-10-23 那条"卡在 still building…"的收尾文案——那次 kaniko 其实
    早就推完镜像了，日志却什么都没说，用户只能等着。现在这两行给用户，细节
    （到达哪一步、可能已推）进 daemon 日志。
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    _set_push_credentials(monkeypatch)
    monkeypatch.setattr(build_sandbox, "_exec_deadline", lambda timeout: 0.05)
    monkeypatch.setattr(build_sandbox, "poll_interval", lambda: 0.01)
    caplog.set_level(logging.WARNING)

    def fake() -> _FakeBuildSandbox:
        return _FakeBuildSandbox(
            stdout=_STAGED_STDOUT,
            responses=[
                {"stderr": "docker-rt-status: launched\n"},          # launch
                {"stderr": "docker-rt-status: running\n"},           # one good poll
            ],
            hang_after_calls=2,                                      # then it stalls
        )

    made = _install_fake_factory(monkeypatch, fake)

    events = await asyncio.wait_for(
        _collect(
            build_sandbox.build_in_sandbox(
                tar_bytes=_context_tar(), tags=["myapp"], namespace="ns"
            )
        ),
        timeout=10,
    )
    errors = [event for event in events if event.get("error")]

    assert len(errors) == 1
    assert "died before reporting an exit code" in errors[0]["error"]
    assert "Retried with 32Gi" in "".join(e.get("stream", "") for e in events)
    assert len(made) == 2

    log = caplog.text
    assert "lost contact with the build sandbox" in log
    assert "in a row failed" in log
    assert "reported state=running" in log      # where it got to
    assert "check reg.example.com/rt/myapp:latest" in log  # what to verify


def test_the_ready_heartbeat_ramps_up_as_the_wait_drags_on() -> None:
    """前 90s 每 30s 报一次（正常情况），之后越来越密（2026-10-23 用户要求）。

    195s 那次启动，15s 一条共 13 条，全是噪音；而真正异常的是 90s 之后那段，
    恰恰应该更密。
    """
    from ..backend import build_sandbox

    assert build_sandbox._ready_beat_interval(0) == 30.0
    assert build_sandbox._ready_beat_interval(89.9) == 30.0
    assert build_sandbox._ready_beat_interval(90.0) == 15.0
    assert build_sandbox._ready_beat_interval(119.9) == 15.0
    assert build_sandbox._ready_beat_interval(120.0) == 5.0
    assert build_sandbox._ready_beat_interval(600) == 5.0


@pytest.mark.asyncio
async def test_the_ready_heartbeat_reports_until_the_task_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ..backend import build_sandbox

    monkeypatch.setattr(build_sandbox, "_ready_beat_interval", lambda elapsed: 0.05)
    task = asyncio.ensure_future(asyncio.sleep(0.2))

    messages = [event async for event in build_sandbox._ready_heartbeat(task)]

    assert messages
    assert "still waiting for the build sandbox to start" in messages[0]["stream"]
    assert task.done()


@pytest.mark.asyncio
async def test_build_sandbox_idles_and_gates_on_rift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """构建沙箱必须显式 sleep infinity（覆盖镜像 ENTRYPOINT），并在 exec 前过 Ping 门禁。

    平台现在把镜像 Entrypoint/Cmd 交给 rift-client 监管执行：构建镜像的
    ENTRYPOINT 是 /kaniko/executor，不显式覆盖就会直接跑 executor。7500 端口
    由平台模板自带，create 不再传 port_bindings。
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1.24.0-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_USERNAME", "my-user")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_PASSWORD", PUSH_PASSWORD)

    sandbox = _FakeBuildSandbox(stdout=f"docker-rt-digest: {GOOD_DIGEST}\n")
    captured = _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="custom-user-1"
        )
    )

    assert not any("error" in event for event in events), events
    assert sandbox.connect_called, "构建沙箱必须先通过 rift Ping 门禁"
    assert captured["entrypoint"] == ["sleep", "infinity"]
    assert "port_bindings" not in captured
    # 真机上 kaniko 看到的是这段脚本里的 argv：忽略目录必须真的下发
    # （二进制在 /opt/rift，token 在 /opt/rift-token，两者都要忽略）。
    assert "--ignore-path=/opt/rift" in _worker_script(sandbox)
    assert "--ignore-path=/opt/rift-token" in _worker_script(sandbox)


@pytest.mark.asyncio
async def test_connect_failure_stops_the_build_before_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ping 门禁失败要立刻判构建失败，而不是跑满几分钟再挂在第一次 exec 上。"""
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1.24.0-debug")
    monkeypatch.setenv("DOCKER_RT_BUILD_REGISTRY", "reg.example.com/rt")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_USERNAME", "my-user")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_PASSWORD", PUSH_PASSWORD)

    sandbox = _FakeBuildSandbox(
        raise_on_connect=RuntimeError("rift gateway is not configured")
    )
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="custom-user-1"
        )
    )

    errors = [str(event.get("error", "")) for event in events if "error" in event]
    assert any("exec channel" in text for text in errors), events
    assert sandbox.calls == [], "门禁失败后不应再向沙箱发任何 exec"


def test_kaniko_ignores_the_rift_dirs() -> None:
    """平台注入目录必须交给 kaniko 忽略：二进制在 /opt/rift，token 在 /opt/rift-token。"""
    from ..backend import kaniko

    args = kaniko.kaniko_args(destinations=["myapp:1"])
    assert "--ignore-path=/opt/rift" in args
    assert "--ignore-path=/opt/rift-token" in args


@pytest.mark.asyncio
async def test_build_without_push_ignores_an_unresolvable_push_prefix(
    monkeypatch: pytest.MonkeyPatch,

) -> None:
    """``docker build -t short:1`` (push off) on a host-without-namespace cluster.

    The push prefix must not be resolved for a build that never pushes: doing so
    made the classic builder fail with ``DOCKER_RT_REGISTRY_NAMESPACE`` on
    clusters whose profile has a registry host but no namespace.
    """
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:1-debug")
    monkeypatch.setenv("DOCKER_RT_REGISTRY_CLUSTER", "us-west-1")
    monkeypatch.delenv("DOCKER_RT_BUILD_PUSH", raising=False)
    monkeypatch.delenv("DOCKER_RT_REGISTRY_NAMESPACE", raising=False)
    monkeypatch.delenv("DOCKER_RT_BUILD_REGISTRY", raising=False)

    sandbox = _FakeBuildSandbox(stdout=f"INFO building\ndocker-rt-digest: {GOOD_DIGEST}\n")
    _install_fake(monkeypatch, sandbox)

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=["myapp"], namespace="custom-user-1"
        )
    )

    assert not [event for event in events if event.get("error")], events
    assert any(event.get("docker_rt") for event in events)


def test_prerequisites_error_requires_at_least_one_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ..backend.build_sandbox import build_prerequisites_error

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:v1-debug")

    message = build_prerequisites_error([])

    assert message
    assert "at least one image tag (-t) is required" in message
    assert "docker.io/namespace_1/sandbox_example:test-01" in message


@pytest.mark.asyncio
async def test_build_without_a_tag_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from ..backend import build_sandbox

    _clear(monkeypatch)
    monkeypatch.setenv("DOCKER_RT_BUILD_IMAGE", "reg.example.com/rt/kaniko:v1-debug")

    events = await _collect(
        build_sandbox.build_in_sandbox(
            tar_bytes=_context_tar(), tags=[""], namespace="ns"
        )
    )

    assert events
    first = events[0]
    assert first["error"] == first["errorDetail"]["message"]
    assert "at least one image tag (-t) is required" in first["error"]
    assert "docker-rt-build:latest" not in str(events)
