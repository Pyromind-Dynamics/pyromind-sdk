"""Build context staging on the shared workspace filesystem (no storage)."""

from __future__ import annotations

import io
import os
import tarfile
import time

import pytest

from ..backend import context_staging as cs


def _tar(names: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, payload in names.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def _plan(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_RT_BUILD_STAGING_WORKSPACE", str(tmp_path))
    return cs.plan_staging(archive="context.tar.gz")


def test_plan_lives_under_the_shared_workspace(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DOCKER_RT_BUILD_STAGING_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("DOCKER_RT_BUILD_STAGING_PREFIX", ".docker-rt-build")
    plan = cs.plan_staging(archive="context.tar.gz")

    assert plan.host_path == f"{tmp_path}/.docker-rt-build"
    assert plan.staged_context == f"{cs.staging_mount_path()}/{plan.build_id}/context"


def test_mount_spec_is_writable(tmp_path, monkeypatch) -> None:
    plan = _plan(tmp_path, monkeypatch)
    spec = cs.mount_spec(plan)
    assert spec == {
        "Source": plan.host_path,
        "Target": plan.mount_path,
        "ReadOnly": False,
    }


def test_local_stager_unpacks_and_cleans(tmp_path, monkeypatch) -> None:
    plan = _plan(tmp_path, monkeypatch)
    stager = cs.LocalStager(plan)

    stager.unpack(_tar({"Dockerfile": b"FROM scratch\n"}))

    assert os.path.isfile(os.path.join(stager.context_dir, "Dockerfile"))
    assert stager.cleanup() is True
    assert not os.path.exists(stager.build_dir)


def test_local_stager_rejects_path_traversal(tmp_path, monkeypatch) -> None:
    plan = _plan(tmp_path, monkeypatch)
    stager = cs.LocalStager(plan)

    with pytest.raises(cs.StagingError):
        stager.unpack(_tar({"../escape": b"x"}))

    assert not os.path.exists(os.path.join(tmp_path, "escape"))


def test_local_stager_rejects_empty_context(tmp_path, monkeypatch) -> None:
    plan = _plan(tmp_path, monkeypatch)
    with pytest.raises(cs.StagingError):
        cs.LocalStager(plan).unpack(_tar({}))


def test_local_workspace_ready_requires_jupyter_and_a_writable_dir(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("DOCKER_RT_BUILD_STAGING_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(cs.jupyter_env, "is_jupyterlab_terminal", lambda: True)
    assert cs.local_workspace_ready() is True

    monkeypatch.setattr(cs.jupyter_env, "is_jupyterlab_terminal", lambda: False)
    assert cs.local_workspace_ready() is False

    monkeypatch.setattr(cs.jupyter_env, "is_jupyterlab_terminal", lambda: True)
    monkeypatch.setenv("DOCKER_RT_BUILD_STAGING_WORKSPACE", str(tmp_path / "missing"))
    assert cs.local_workspace_ready() is False


def _make_build_dir(root, pid: int, *, age_s: float = 0.0) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(time.time() - age_s))
    name = f"{stamp}-{pid}-0-abc123"
    path = root / name
    path.mkdir(parents=True)
    (path / "context").mkdir()
    return name


def test_sweep_removes_only_dead_or_aged_directories(tmp_path) -> None:
    root = tmp_path / ".docker-rt-build"
    root.mkdir()
    dead = _make_build_dir(root, 999999)
    live = _make_build_dir(root, os.getpid())
    old = root / "unattributable-old"
    old.mkdir()
    fresh = root / "unattributable-fresh"
    fresh.mkdir()
    now = time.time()
    os.utime(old, (now - 48 * 3600, now - 48 * 3600))

    swept = cs.sweep_local_stale_staging(
        dead_pid=None,
        workspace=str(tmp_path),
        prefix=".docker-rt-build",
        max_age_s=24 * 3600,
    )

    assert dead in swept
    assert "unattributable-old" in swept
    assert live not in swept
    assert "unattributable-fresh" not in swept
    assert not (root / dead).exists()
    assert (root / live).exists()


def test_sweep_can_be_disabled(tmp_path, monkeypatch) -> None:
    root = tmp_path / ".docker-rt-build"
    root.mkdir()
    name = _make_build_dir(root, 999999)
    monkeypatch.setenv("DOCKER_RT_BUILD_STAGING_SWEEP", "false")

    assert cs.sweep_local_stale_staging(workspace=str(tmp_path), prefix=".docker-rt-build") == []
    assert (root / name).exists()


@pytest.mark.parametrize("value", ["off", "disabled"])
def test_sweep_legacy_disable_values_still_disable(monkeypatch, value) -> None:
    """沿用旧写法 DOCKER_RT_BUILD_STAGING_SWEEP=off/disabled 仍然关闭清扫。"""
    monkeypatch.setenv("DOCKER_RT_BUILD_STAGING_SWEEP", value)
    assert cs.sweep_enabled() is False


def test_pid_alive_treats_unknown_oserror_as_alive(monkeypatch) -> None:
    """无法判断存活时必须按“仍存活”处理，避免 sweep 误删正在构建的目录。"""

    def _kill(_pid, _sig):
        raise OSError("weird")

    monkeypatch.setattr(cs.os, "kill", _kill)
    assert cs._pid_alive(1234) is True


def test_detach_tag_from_meta_removes_tag_from_other_sidecars(
    tmp_path, monkeypatch
) -> None:
    from ..backend import build_sandbox

    monkeypatch.setenv("DOCKER_RT_BUILD_STAGING_WORKSPACE", str(tmp_path))
    images = tmp_path / "docker_images"
    images.mkdir()
    (images / "a.tar.meta.json").write_text(
        '{"tags": ["old-registry/app:1", "old-registry/app:2"]}'
    )
    (images / "b.tar.meta.json").write_text('{"tags": ["old-registry/app:2"]}')
    monkeypatch.setattr(build_sandbox, "image_cache_dir", lambda: tmp_path / "cache")

    changed = cs.detach_tag_from_meta(
        tag="old-registry/app:2", keep_archive="docker_images/b.tar"
    )

    assert changed == 1
    kept_old = cs._read_json(images / "a.tar.meta.json")["tags"]
    kept_new = cs._read_json(images / "b.tar.meta.json")["tags"]
    assert kept_old == ["old-registry/app:1"]
    assert kept_new == ["old-registry/app:2"]
