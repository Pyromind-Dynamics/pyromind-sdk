"""Jupyter 身份判定：内核 hostname 优先，HOSTNAME 环境变量仅兜底。"""

from __future__ import annotations

import pytest

from ..backend import jupyter_env


def _set_kernel_hostname(monkeypatch, hostname: str) -> None:
    monkeypatch.setattr(jupyter_env.socket, "gethostname", lambda: hostname)


@pytest.mark.parametrize(
    "hostname",
    [
        "jupyter",
        "jupyterlab",
        "jupyter-0",
        "jupyter-deployment-6afd8aec8b95-0",
        "jupyterlab-deployment-abc12-1",
    ],
)
def test_matches_jupyter_pod_names(monkeypatch, hostname: str) -> None:
    monkeypatch.delenv("HOSTNAME", raising=False)
    _set_kernel_hostname(monkeypatch, hostname)
    assert jupyter_env.is_jupyterlab_terminal() is True


@pytest.mark.parametrize(
    "hostname",
    [
        "my-app-0",
        "JUPYTER-0",
        "jupyter_0",
        "jupyter-",
        "-jupyter",
        "jupyter--",
        "jupyter.example.com",
        "a" * 64,
    ],
)
def test_rejects_other_names_even_when_env_says_jupyter(
    monkeypatch, hostname: str
) -> None:
    # 内核 hostname 有值时 env 不能覆盖它，否则伪造 HOSTNAME 就能绕过判定。
    monkeypatch.setenv("HOSTNAME", "jupyter-deployment-abc12-0")
    _set_kernel_hostname(monkeypatch, hostname)
    assert jupyter_env.is_jupyterlab_terminal() is False


def test_env_is_only_a_fallback_when_kernel_is_empty(monkeypatch) -> None:
    monkeypatch.setenv("HOSTNAME", "jupyter-deployment-abc12-0")
    _set_kernel_hostname(monkeypatch, "")
    assert jupyter_env.is_jupyterlab_terminal() is True


def test_kernel_read_failure_falls_back_to_env(monkeypatch) -> None:
    monkeypatch.setenv("HOSTNAME", "jupyterlab-deployment-abc12-1")

    def fail() -> str:
        raise OSError("hostname unavailable")

    monkeypatch.setattr(jupyter_env.socket, "gethostname", fail)
    assert jupyter_env.is_jupyterlab_terminal() is True


def test_missing_hostname_is_not_jupyter(monkeypatch) -> None:
    monkeypatch.delenv("HOSTNAME", raising=False)
    _set_kernel_hostname(monkeypatch, "")
    assert jupyter_env.is_jupyterlab_terminal() is False


def test_hostname_at_the_length_limit_is_accepted(monkeypatch) -> None:
    hostname = "jupyter-" + "a" * 55  # 63 characters
    _set_kernel_hostname(monkeypatch, hostname)
    assert len(hostname) == 63
    assert jupyter_env.is_jupyterlab_terminal() is True
