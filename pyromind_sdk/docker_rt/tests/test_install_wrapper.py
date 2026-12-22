from __future__ import annotations

import shutil
import stat
import subprocess

import pytest
from pytest import MonkeyPatch, fixture

from .. import install_wrapper as mod
from .. import site_hooks


@fixture(autouse=True)
def disable_sdk_timeout_hook(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        site_hooks,
        "ensure_docker_sdk_timeout_hook",
        lambda site_packages=None: None,
    )


def test_is_wrapper_installed_checks_version_marker(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    path = tmp_path / "docker"
    path.write_text(f'WRAPPER_VERSION="{mod.WRAPPER_VERSION}"\n', encoding="utf-8")
    path.chmod(0o755)
    monkeypatch.setattr(mod, "WRAPPER_PATH", path)

    assert mod.is_wrapper_installed() is True

    path.write_text('WRAPPER_VERSION="1"\n', encoding="utf-8")
    assert mod.is_wrapper_installed() is False


def test_ensure_wrapper_installed_noninteractive_installs(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    path = tmp_path / "docker"
    monkeypatch.setattr(mod, "WRAPPER_PATH", path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: "/usr/local/bin/docker")

    def fake_install():
        path.write_text(
            f'WRAPPER_VERSION="{mod.WRAPPER_VERSION}"\n',
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    monkeypatch.setattr(mod, "install_wrapper", fake_install)

    assert mod.ensure_wrapper_installed(interactive=False) is True
    assert mod.is_wrapper_installed() is True


def test_ensure_wrapper_installed_decline_stops_startup(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    path = tmp_path / "docker"
    monkeypatch.setattr(mod, "WRAPPER_PATH", path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: "/usr/local/bin/docker")
    monkeypatch.setattr("builtins.input", lambda _prompt="": "n")

    assert mod.ensure_wrapper_installed(interactive=True) is False


def test_ensure_wrapper_installed_stale_version_prompts_update(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    path = tmp_path / "docker"
    path.write_text('WRAPPER_VERSION="3"\n', encoding="utf-8")
    path.chmod(0o755)
    monkeypatch.setattr(mod, "WRAPPER_PATH", path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: "/usr/local/bin/docker")
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    def fake_install():
        path.write_text(
            f'WRAPPER_VERSION="{mod.WRAPPER_VERSION}"\n',
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    monkeypatch.setattr(mod, "install_wrapper", fake_install)

    assert mod.ensure_wrapper_installed(interactive=True) is True
    assert mod.is_wrapper_installed() is True


def test_ensure_wrapper_installed_stale_version_decline_cancels(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    path = tmp_path / "docker"
    path.write_text('WRAPPER_VERSION="3"\n', encoding="utf-8")
    path.chmod(0o755)
    monkeypatch.setattr(mod, "WRAPPER_PATH", path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: "/usr/local/bin/docker")
    monkeypatch.setattr("builtins.input", lambda _prompt="": "n")

    assert mod.ensure_wrapper_installed(interactive=True) is False


def test_ensure_wrapper_installed_legacy_without_version_updates_directly(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    path = tmp_path / "docker"
    path.write_text("# legacy wrapper without version marker\n", encoding="utf-8")
    path.chmod(0o755)
    monkeypatch.setattr(mod, "WRAPPER_PATH", path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: "/usr/local/bin/docker")

    def fake_install():
        path.write_text(
            f'WRAPPER_VERSION="{mod.WRAPPER_VERSION}"\n',
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    monkeypatch.setattr(mod, "install_wrapper", fake_install)

    assert mod.ensure_wrapper_installed(interactive=True) is True
    assert mod.is_wrapper_installed() is True


def test_wrapper_in_path_compares_resolved_docker(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    path = tmp_path / "docker"
    path.touch()
    path.chmod(0o755)
    monkeypatch.setattr(mod, "WRAPPER_PATH", path)
    monkeypatch.setattr(
        mod.shutil,
        "which",
        lambda name: str(path) if name == "docker" else None,
    )

    assert mod.wrapper_in_path() is True

    monkeypatch.setattr(
        mod.shutil,
        "which",
        lambda name: "/usr/local/bin/docker" if name == "docker" else None,
    )
    assert mod.wrapper_in_path() is False


def test_generated_wrapper_defers_ps_and_normalizes_rm(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    path = tmp_path / "docker"
    monkeypatch.setattr(mod, "WRAPPER_PATH", path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: "/usr/local/bin/docker")
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")

    actual = mod.install_wrapper()
    text = actual.read_text(encoding="utf-8")
    assert '"$REAL_DOCKER" rm "${rm_opts[@]}" "$target" >"$_rm_out"' in text
    assert "rm_opts+=(--force)" in text
    assert "Force remove?" not in text
    assert "read -r -p" not in text
    assert "printf '%s deleted\\n' \"$target\"" in text
    # rm parallelizes (>5 targets) with up to 10 concurrent workers and waits per pid.
    # rm parallelizes (>5 targets) with configurable concurrency (default 20).
    assert "${DOCKER_RT_RM_CONCURRENCY:-20}" in text
    assert "concurrency=20" in text and 'wait "$_pid"' in text
    # docker ps is rendered natively by the real Docker CLI; no ps interception.
    assert '"$REAL_DOCKER" "${args[@]}" --no-trunc --format' not in text
    assert '"$REAL_DOCKER" "${args[@]}"' in text


def test_wrapper_allows_docker_build_and_forces_the_classic_builder(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    path = tmp_path / "docker"
    monkeypatch.setattr(mod, "WRAPPER_PATH", path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: "/usr/local/bin/docker")
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")

    text = mod.install_wrapper().read_text(encoding="utf-8")

    # build is forwarded now, with BuildKit disabled so the CLI posts the context
    # tar to POST /build instead of dialling buildkitd over the socket.
    assert "export DOCKER_BUILDKIT=0" in text
    assert "does not support docker build / buildx build" not in text
    assert "does not support docker build." not in text


def test_wrapper_rejects_buildkit_only_build_flags(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    path = tmp_path / "docker"
    monkeypatch.setattr(mod, "WRAPPER_PATH", path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: "/usr/local/bin/docker")
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")

    text = mod.install_wrapper().read_text(encoding="utf-8")

    # kaniko cannot honour these; rejecting is the only honest answer.
    #
    # NOTE: `--platform` is deliberately NOT in this list. It is forwarded so the
    # daemon can read it off the /build query string and pass it to kaniko as
    # `--customPlatform`. Assert on the case-label list rather than on a bare
    # substring, because the flag name also appears in the comments above the loop.
    rejection_case = text.split("--builder|--builder=*|", 1)[1].split(")", 1)[0]
    for flag in ("--secret", "--ssh", "--output", "--cache-to", "--load", "--push"):
        assert flag in rejection_case, flag
    assert "--platform" not in rejection_case
    assert "not supported by the cluster build sandbox (kaniko)" in text
    assert '"$REAL_DOCKER" "${filtered_args[@]}"' in text


def test_wrapper_disables_cli_next_steps_hooks(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    """`docker exec -it … ; exit` must not print Docker's "What's next" banner.

    With a TTY attached, docker 27 runs every installed CLI plugin's hook after
    the command (``cmd/docker/docker.go`` → ``manager.RunCLICommandHooks``); the
    docker-debug plugin answers with

        What's next:
            Try Docker Debug … → docker debug <cid>

    on stderr, which reads like the exec failed. ``DockerCli.HooksEnabled()``
    honours DOCKER_CLI_HINTS (legacy) and DOCKER_CLI_HOOKS, so the wrapper must
    export both before handing over — but only for docker-rt, so a real Docker
    context keeps its hints.
    """
    if shutil.which("bash") is None:
        pytest.skip("bash is not available")

    wrapper = tmp_path / "docker"
    fake_docker = tmp_path / "fake-docker"
    log = tmp_path / "calls.log"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "{\n"
        '  echo "HINTS=${DOCKER_CLI_HINTS:-<unset>}"\n'
        '  echo "HOOKS=${DOCKER_CLI_HOOKS:-<unset>}"\n'
        '} >> "$FAKE_LOG"\n',
        encoding="utf-8",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(mod, "WRAPPER_PATH", wrapper)
    monkeypatch.setattr(mod, "WRAPPER_DIR", tmp_path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: str(fake_docker))
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")
    mod.install_wrapper()

    def run(*argv: str, docker_rt: bool = True) -> str:
        log.unlink(missing_ok=True)
        env = {
            "PATH": "/usr/bin:/bin",
            "FAKE_LOG": str(log),
            "DOCKER_HOST": (
                "unix:///tmp/docker-rt.sock"
                if docker_rt
                else "unix:///var/run/docker.sock"
            ),
        }
        subprocess.run(
            ["bash", str(wrapper), *argv],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return log.read_text(encoding="utf-8")

    on_docker_rt = run("ps")
    assert "HINTS=false" in on_docker_rt, on_docker_rt
    assert "HOOKS=false" in on_docker_rt, on_docker_rt

    # A real Docker context is handed over untouched: hints stay available.
    off_docker_rt = run("ps", docker_rt=False)
    assert "HINTS=<unset>" in off_docker_rt, off_docker_rt
    assert "HOOKS=<unset>" in off_docker_rt, off_docker_rt


def test_generated_wrapper_forwards_build_argv_verbatim(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    """Run the real wrapper and assert what the real docker CLI would receive.

    This is the behavioural counterpart to the text assertions above: it actually
    executes the generated bash, so a wrapper that silently drops or mangles build
    arguments fails here instead of only in the user's terminal.
    """
    if shutil.which("bash") is None:
        pytest.skip("bash is not available")

    wrapper = tmp_path / "docker"
    fake_docker = tmp_path / "fake-docker"
    log = tmp_path / "calls.log"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "{\n"
        '  echo "DOCKER_BUILDKIT=${DOCKER_BUILDKIT:-<unset>}"\n'
        '  for a in "$@"; do echo "ARG:$a"; done\n'
        '} >> "$FAKE_LOG"\n',
        encoding="utf-8",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(mod, "WRAPPER_PATH", wrapper)
    monkeypatch.setattr(mod, "WRAPPER_DIR", tmp_path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: str(fake_docker))
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")
    mod.install_wrapper()

    def run(argv: list[str], *, docker_rt: bool = True) -> subprocess.CompletedProcess:
        log.unlink(missing_ok=True)
        env = {
            "PATH": "/usr/bin:/bin",
            "FAKE_LOG": str(log),
            "DOCKER_HOST": (
                "unix:///tmp/docker-rt.sock" if docker_rt else "unix:///var/run/docker.sock"
            ),
        }
        return subprocess.run(
            ["bash", str(wrapper), *argv],
            env=env,
            capture_output=True,
            text=True,
        )

    def forwarded() -> list[str]:
        if not log.exists():
            return []
        return [ln[4:] for ln in log.read_text().splitlines() if ln.startswith("ARG:")]

    # The user's exact shape: --platform + -f + -t + an out-of-tree context path.
    user_args = [
        "build",
        "--platform",
        "linux/amd64",
        "-f",
        "Dockerfile-dev",
        "-t",
        "my-console:dev",
        "/Users/x/my-console-1",
    ]
    proc = run(user_args)
    assert proc.returncode == 0, proc.stderr
    assert forwarded() == user_args
    assert "DOCKER_BUILDKIT=0" in log.read_text()

    # BuildKit-only flags are refused before the real docker is touched.
    for argv in (
        ["build", "--secret", "id=x", "-t", "app:dev", "."],
        ["build", "--load", "-t", "app:dev", "."],
    ):
        proc = run(argv)
        assert proc.returncode == 1
        assert "not supported by the cluster build sandbox" in proc.stderr
        assert forwarded() == []

    # Outside the docker-rt context the wrapper is a pure passthrough: even the
    # flags it would otherwise refuse must reach the real CLI untouched.
    passthrough = ["build", "--secret", "id=x", "--platform", "linux/arm64", "-t", "a", "."]
    proc = run(passthrough, docker_rt=False)
    assert proc.returncode == 0, proc.stderr
    assert forwarded() == passthrough
    assert "DOCKER_BUILDKIT=0" not in log.read_text()


def test_wrapper_normalizes_unitless_memory_to_gi(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    """`--memory=0.23` must reach the real CLI as `--memory=0.23g`, not 0 bytes.

    The real CLI parses the memory flag with go-units' RAMInBytes, whose final
    branch for a suffix-less value is `return int64(size), nil`. So
    ``--memory=0.23`` is ``int64(0.23)`` = 0 bytes, which Docker reads as "no
    memory limit": the sandbox then quietly falls back to docker-rt's default of
    2Gi, and the user who asked for 0.23 gets 2Gi with no error anywhere.

    Docker cannot be made to tell the two apart afterwards - a missing ``-m`` and
    ``-m 0.23`` both arrive as ``HostConfig.Memory = 0`` - so the wrapper's argv
    is the last place the user's original text still exists. docker-rt's create
    API reads a plain number as Gi, and "g" is GiB in Docker's binary suffix map,
    so supplying "g" is exactly "unit-less means Gi".

    Asserted by executing the generated wrapper, because the bug is in the bytes
    the CLI actually receives.
    """
    if shutil.which("bash") is None:
        pytest.skip("bash is not available")

    wrapper = tmp_path / "docker"
    fake_docker = tmp_path / "fake-docker"
    log = tmp_path / "calls.log"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        'for a in "$@"; do echo "ARG:$a"; done >> "$FAKE_LOG"\n',
        encoding="utf-8",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(mod, "WRAPPER_PATH", wrapper)
    monkeypatch.setattr(mod, "WRAPPER_DIR", tmp_path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: str(fake_docker))
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")
    mod.install_wrapper()

    def forwarded(*argv: str, docker_rt: bool = True) -> list[str]:
        log.unlink(missing_ok=True)
        env = {
            "PATH": "/usr/bin:/bin",
            "FAKE_LOG": str(log),
            "DOCKER_HOST": (
                "unix:///tmp/docker-rt.sock" if docker_rt else "unix:///var/run/docker.sock"
            ),
        }
        proc = subprocess.run(
            ["bash", str(wrapper), *argv],
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        if not log.exists():
            return []
        return [ln[4:] for ln in log.read_text().splitlines() if ln.startswith("ARG:")]

    # The user's exact shape: a fractional cpu next to a unit-less memory.
    assert forwarded("run", "-d", "--cpus=0.12", "--memory=0.23", "img") == [
        "run",
        "-d",
        "--cpus=0.12",
        "--memory=0.23g",
        "img",
    ]
    # The short flag, the separate-value form, -m=V and the reservation flag all
    # feed the same contract (docker-rt reads HostConfig.Memory / .MemoryReservation).
    assert forwarded("run", "-m", "0.23", "img") == ["run", "-m", "0.23g", "img"]
    assert forwarded("run", "-m=2", "img") == ["run", "-m=2g", "img"]
    assert forwarded("run", "--memory-reservation=0.5", "img") == [
        "run",
        "--memory-reservation=0.5g",
        "img",
    ]
    # A bare integer means the same thing: 2 -> 2Gi, never 2 bytes.
    assert forwarded("create", "--memory", "2", "img") == [
        "create",
        "--memory",
        "2g",
        "img",
    ]

    # Values that already carry a unit are handed over exactly as typed.
    for argv in (
        ["run", "--memory=512Mi", "img"],
        ["run", "-m", "2g", "img"],
        ["run", "--memory=2Gi", "img"],
        ["run", "-m", "1G", "img"],
        ["run", "--memory=100M", "img"],
        ["run", "--memory=4gb", "img"],
    ):
        assert forwarded(*argv) == argv, argv

    # 0 is still 0 bytes, i.e. still "no limit" - the suffix does not change that.
    assert forwarded("run", "--memory=0", "img") == ["run", "--memory=0g", "img"]

    # Only run/create are touched: `docker commit -m` is a message, not memory.
    assert forwarded("commit", "-m", "123", "cid") == ["commit", "-m", "123", "cid"]
    # A memory flag with no value must not be swallowed (the CLI will reject it
    # itself, with its own wording).
    assert forwarded("run", "img", "-m") == ["run", "img", "-m"]

    # Outside docker-rt the wrapper is a pure passthrough - the rewrite is
    # docker-rt's contract, not something to impose on a real Docker daemon.
    assert forwarded("run", "--memory=0.23", "img", docker_rt=False) == [
        "run",
        "--memory=0.23",
        "img",
    ]


def test_wrapper_blocks_buildx_compose_and_network_outright(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    """2026-10-19 用户要求：这些命令直接拦截，不静默降级。

    以前只拦 ``buildx build`` 和 ``compose build`` —— 结果 ``buildx ls`` 会打印**本机**
    Docker CLI 的 builder（看着像"这里能用 BuildKit"），``compose up`` 会"成功"而服务名
    根本解析不了、也没有共享网络。全部拦掉，报错里说清原因和替代做法。
    """
    wrapper = tmp_path / "docker"
    fake_docker = tmp_path / "fake-docker"
    log = tmp_path / "calls.log"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        'for a in "$@"; do echo "ARG:$a"; done >> "$FAKE_LOG"\n',
        encoding="utf-8",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(mod, "WRAPPER_PATH", wrapper)
    monkeypatch.setattr(mod, "find_real_docker", lambda: str(fake_docker))
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")
    mod.install_wrapper()

    def run(*argv: str) -> subprocess.CompletedProcess[str]:
        log.unlink(missing_ok=True)
        return subprocess.run(
            ["bash", str(wrapper), *argv],
            env={
                "PATH": "/usr/bin:/bin",
                "FAKE_LOG": str(log),
                "DOCKER_HOST": "unix:///tmp/docker-rt.sock",
            },
            capture_output=True,
            text=True,
        )

    cases = (
        (("buildx", "build", "-t", "app:dev", "."), "docker-rt does not support docker buildx"),
        (("buildx", "ls"), "docker-rt does not support docker buildx"),
        (("compose", "up", "-d"), "docker-rt does not support docker compose"),
        (("compose", "build"), "docker-rt does not support docker compose"),
        (("compose", "ps"), "docker-rt does not support docker compose"),
        (("network", "create", "backend"), "docker-rt does not support docker network"),
        (("network", "ls"), "docker-rt does not support docker network"),
    )
    for argv, needle in cases:
        proc = run(*argv)
        assert proc.returncode == 1, (argv, proc.stdout, proc.stderr)
        assert needle in proc.stderr, (argv, proc.stderr)
        # Blocked means blocked: nothing may reach the real docker CLI.
        assert not log.exists(), (argv, log.read_text() if log.exists() else "")

    # A real Docker context is none of docker-rt's business — plain passthrough.
    log.unlink(missing_ok=True)
    proc = subprocess.run(
        ["bash", str(wrapper), "network", "ls"],
        env={
            "PATH": "/usr/bin:/bin",
            "FAKE_LOG": str(log),
            "DOCKER_HOST": "unix:///var/run/docker.sock",
        },
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert log.exists(), "on a real Docker context the wrapper must hand over"


def test_wrapper_build_filters_stderr_instead_of_execing_docker(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    path = tmp_path / "docker"
    monkeypatch.setattr(mod, "WRAPPER_PATH", path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: "/usr/local/bin/docker")
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")

    text = mod.install_wrapper().read_text(encoding="utf-8")

    # `exec` would hand the terminal straight to the real CLI, leaving no chance
    # to remove the legacy-builder banner it prints because of DOCKER_BUILDKIT=0.
    assert 'exec "$REAL_DOCKER" "${filtered_args[@]}"' not in text
    assert '_strip_legacy_builder_banner' in text
    assert (
        '"$REAL_DOCKER" "${filtered_args[@]}" 2>&1 1>&3 | _strip_legacy_builder_banner >&2'
        in text
    )
    # The real CLI's exit code must survive the pipeline.
    assert "_build_rc=${PIPESTATUS[0]}" in text
    assert "exit $_build_rc" in text


def test_generated_wrapper_drops_the_cli_legacy_builder_banner(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    """DOCKER_BUILDKIT=0 makes the real CLI print a banner users blame docker-rt for.

    The wrapper forces that variable (it is what routes the build to POST /build),
    so it must strip exactly the banner - both documented variants - while leaving
    docker's stdout, its other stderr lines and its exit code alone.
    """
    if shutil.which("bash") is None:
        pytest.skip("bash is not available")

    wrapper = tmp_path / "docker"
    fake_docker = tmp_path / "fake-docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "echo 'step 1/2 : FROM scratch'\n"
        "echo 'Sending build context to Docker daemon  95.57MB' >&2\n"
        # The DOCKER_BUILDKIT=0 variant, exactly as docker/cli prints it.
        "echo 'DEPRECATED: The legacy builder is deprecated and will be removed in a future release.' >&2\n"
        "echo '            BuildKit is currently disabled; enable it by removing the DOCKER_BUILDKIT=0' >&2\n"
        "echo '            environment-variable.' >&2\n"
        "echo '' >&2\n"
        "echo 'ERROR: something the user must still see' >&2\n"
        # The sibling "buildx is missing" variant shares the same first line.
        "echo 'DEPRECATED: The legacy builder is deprecated and will be removed in a future release.' >&2\n"
        "echo '            Install the buildx component to build images with BuildKit:' >&2\n"
        "echo '            https://docs.docker.com/go/buildx/' >&2\n"
        "echo '' >&2\n"
        "echo 'still-visible-stderr' >&2\n"
        "exit 7\n",
        encoding="utf-8",
    )
    fake_docker.chmod(
        fake_docker.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    )

    monkeypatch.setattr(mod, "WRAPPER_PATH", wrapper)
    monkeypatch.setattr(mod, "WRAPPER_DIR", tmp_path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: str(fake_docker))
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")
    mod.install_wrapper()

    proc = subprocess.run(
        ["bash", str(wrapper), "build", "-t", "app:dev", "."],
        env={"PATH": "/usr/bin:/bin", "DOCKER_HOST": "unix:///tmp/docker-rt.sock"},
        capture_output=True,
        text=True,
    )

    # The CLI's exit code is preserved even though it now runs through a pipeline.
    assert proc.returncode == 7, proc.stderr

    assert "DEPRECATED" not in proc.stderr
    assert "BuildKit is currently disabled" not in proc.stderr
    assert "environment-variable." not in proc.stderr
    assert "Install the buildx component" not in proc.stderr
    assert "https://docs.docker.com/go/buildx/" not in proc.stderr

    # Everything else docker wrote still reaches the user, on the right stream.
    assert "Sending build context to Docker daemon" in proc.stderr
    assert "ERROR: something the user must still see" in proc.stderr
    assert "still-visible-stderr" in proc.stderr
    assert "step 1/2 : FROM scratch" in proc.stdout
    assert "DEPRECATED" not in proc.stdout


def test_cp_never_runs_the_cli_through_script(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    """`script <file> <cmd>` 在 util-linux 上会**忽略命令**、起一个交互 shell。

    2026-10-30 线上：`docker cp` 在交互 shell 里打印 "Successfully copied" 但文件
    根本不存在 —— wrapper 用 `script -q -e /dev/null docker cp …` 包了 CLI，
    util-linux 只认 `-c`，于是 docker cp 从未执行。回归点：cp 分支不得出现
    `script` 调用，且必须直接执行 REAL_DOCKER。
    """
    path = tmp_path / "docker"
    monkeypatch.setattr(mod, "WRAPPER_PATH", path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: "/usr/local/bin/docker")
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")

    text = mod.install_wrapper().read_text(encoding="utf-8")
    assert 'script -q -e /dev/null "$REAL_DOCKER"' not in text
    assert 'script -q /dev/null "$REAL_DOCKER"' not in text
    assert '"$REAL_DOCKER" "${args[@]}" >"$_cp_out" 2>"$_cp_err"' in text
    # 失败行必须压过 CLI 先打印的 "Successfully copied"。
    assert "grep -av 'Successfully copied'" in text


def test_rm_does_not_claim_success_when_the_cli_prints_an_error(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    """`docker rm` 会"退出码 0 + stderr 报错"，wrapper 不能因此打印 deleted。

    2026-10-30：`docker rm /var/xxx.tar` 先打 "<path> deleted" 再打 `404: Not Found`，
    用户以为文件被删了。docker 27 在只有 404 时退出码是 0，所以成功判定必须看
    stderr，而不是只看退出码。
    """
    if shutil.which("bash") is None:
        pytest.skip("bash is not available")

    wrapper = tmp_path / "docker"
    fake_docker = tmp_path / "fake-docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "echo 'Error response from daemon: 404: Not Found' >&2\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(mod, "WRAPPER_PATH", wrapper)
    monkeypatch.setattr(mod, "WRAPPER_DIR", tmp_path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: str(fake_docker))
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")
    mod.install_wrapper()

    result = subprocess.run(
        ["bash", str(wrapper), "rm", "busybox"],
        env={"PATH": "/usr/bin:/bin", "DOCKER_HOST": "unix:///tmp/docker-rt.sock"},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1, result
    assert "deleted" not in result.stdout, result.stdout
    assert "404" in (result.stdout + result.stderr)


def test_rm_treats_any_stderr_as_failure(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    """CLI 退出码 0 但 stderr 有内容（例如 daemon 不在）也不能报 deleted。"""
    if shutil.which("bash") is None:
        pytest.skip("bash is not available")

    wrapper = tmp_path / "docker"
    fake_docker = tmp_path / "fake-docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "echo 'Cannot connect to the Docker daemon' >&2\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(mod, "WRAPPER_PATH", wrapper)
    monkeypatch.setattr(mod, "WRAPPER_DIR", tmp_path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: str(fake_docker))
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")
    mod.install_wrapper()

    result = subprocess.run(
        ["bash", str(wrapper), "rm", "busybox"],
        env={"PATH": "/usr/bin:/bin", "DOCKER_HOST": "unix:///tmp/docker-rt.sock"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result
    assert "deleted" not in result.stdout


def test_rm_rejects_a_file_path_with_a_hint(
    monkeypatch: MonkeyPatch,
    tmp_path,
) -> None:
    """`docker rm <路径>` 直接给用法，不再甩裸 404。"""
    if shutil.which("bash") is None:
        pytest.skip("bash is not available")

    wrapper = tmp_path / "docker"
    fake_docker = tmp_path / "fake-docker"
    log = tmp_path / "calls.log"
    fake_docker.write_text(
        f"#!/usr/bin/env bash\necho called >> {log}\n", encoding="utf-8"
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(mod, "WRAPPER_PATH", wrapper)
    monkeypatch.setattr(mod, "WRAPPER_DIR", tmp_path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: str(fake_docker))
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")
    mod.install_wrapper()

    result = subprocess.run(
        ["bash", str(wrapper), "rm", "/var/some.tar"],
        env={"PATH": "/usr/bin:/bin", "DOCKER_HOST": "unix:///tmp/docker-rt.sock"},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1, result
    assert "looks like a path" in result.stderr, result.stderr
    assert "docker exec <container> rm /var/some.tar" in result.stderr
    assert not log.exists(), "路径参数不应传给真正的 docker CLI"


def test_wrapper_requires_a_build_tag(
    monkeypatch: MonkeyPatch, tmp_path
) -> None:
    """A build without -t must fail locally, before the context is uploaded."""
    if shutil.which("bash") is None:
        pytest.skip("bash is not available")

    wrapper = tmp_path / "docker"
    fake_docker = tmp_path / "fake-docker"
    log = tmp_path / "calls.log"
    fake_docker.write_text(
        "#!/usr/bin/env bash\nprintf 'CALL\\n' >> \"$FAKE_LOG\"\n",
        encoding="utf-8",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(mod, "WRAPPER_PATH", wrapper)
    monkeypatch.setattr(mod, "WRAPPER_DIR", tmp_path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: str(fake_docker))
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")
    mod.install_wrapper()

    env = {
        "PATH": "/usr/bin:/bin",
        "FAKE_LOG": str(log),
        "DOCKER_HOST": "unix:///tmp/docker-rt.sock",
    }

    def run(argv: list[str]) -> subprocess.CompletedProcess:
        log.unlink(missing_ok=True)
        return subprocess.run(
            ["bash", str(wrapper), *argv],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    missing = run(["build", "."])
    assert missing.returncode == 1, missing.stderr
    assert "at least one image tag (-t) is required" in missing.stderr
    assert "docker.io/namespace_1/sandbox_example:test-01" in missing.stderr
    assert not log.exists(), "missing -t must not reach the real docker CLI"

    after_separator = run(["build", "--", "-t"])
    assert after_separator.returncode == 1, after_separator.stderr
    assert not log.exists()

    for argv in (
        ["build", "-t", "app:dev", "."],
        ["build", "--tag=app:dev", "."],
        ["build", "-qt", "app:dev", "."],
        ["build", "--help"],
    ):
        proc = run(argv)
        assert proc.returncode == 0, (argv, proc.stderr)
        assert log.exists(), argv


def test_wrapper_allows_only_supported_checkpoint_subcommands(
    monkeypatch: MonkeyPatch, tmp_path
) -> None:
    if shutil.which("bash") is None:
        pytest.skip("bash is not available")

    wrapper = tmp_path / "docker"
    fake_docker = tmp_path / "fake-docker"
    log = tmp_path / "calls.log"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        'for a in "$@"; do echo "ARG:$a" >> "$FAKE_LOG"; done\n',
        encoding="utf-8",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(mod, "WRAPPER_PATH", wrapper)
    monkeypatch.setattr(mod, "WRAPPER_DIR", tmp_path)
    monkeypatch.setattr(mod, "find_real_docker", lambda: str(fake_docker))
    monkeypatch.setattr(mod, "_shell_rc_path", lambda: tmp_path / "rc")
    mod.install_wrapper()

    def run(*argv: str) -> subprocess.CompletedProcess:
        log.unlink(missing_ok=True)
        return subprocess.run(
            ["bash", str(wrapper), *argv],
            env={
                "PATH": "/usr/bin:/bin",
                "FAKE_LOG": str(log),
                "DOCKER_HOST": "unix:///tmp/docker-rt.sock",
            },
            capture_output=True,
            text=True,
        )

    for sub in ("create", "ls", "rm"):
        res = run("checkpoint", sub, "c", "cp-1")
        assert res.returncode == 0, res.stderr
        assert log.exists(), sub

    for sub in ("inspect", "list", "restore"):
        res = run("checkpoint", sub, "c")
        assert res.returncode == 1
        assert "supported subcommands: create, ls, rm" in res.stderr
        assert not log.exists(), sub

    res = run("checkpoint")
    assert res.returncode == 1
    assert "requires one of: create, ls, rm" in res.stderr
    assert not log.exists()

    # 选项带独立取值（不是子命令）：原样交给真实 docker CLI。
    res = run(
        "checkpoint",
        "--checkpoint-dir",
        "/var/lib/docker/checkpoints",
        "create",
        "c",
        "cp-1",
    )
    assert res.returncode == 0, res.stderr
    assert log.exists()
