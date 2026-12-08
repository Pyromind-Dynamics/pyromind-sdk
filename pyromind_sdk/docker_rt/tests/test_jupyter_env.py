"""``HOSTNAME`` is the only Jupyter identity signal."""

from __future__ import annotations

import pytest

from ..backend import jupyter_env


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
    monkeypatch.setenv("HOSTNAME", hostname)
    assert jupyter_env.is_jupyterlab_terminal() is True


@pytest.mark.parametrize(
    "hostname",
    [
        "",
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
def test_rejects_other_names(monkeypatch, hostname: str) -> None:
    monkeypatch.setenv("HOSTNAME", hostname)
    assert jupyter_env.is_jupyterlab_terminal() is False


def test_missing_hostname_is_not_jupyter(monkeypatch) -> None:
    monkeypatch.delenv("HOSTNAME", raising=False)
    assert jupyter_env.is_jupyterlab_terminal() is False


def test_hostname_at_the_length_limit_is_accepted(monkeypatch) -> None:
    hostname = "jupyter-" + "a" * 55  # 63 characters
    monkeypatch.setenv("HOSTNAME", hostname)
    assert len(hostname) == 63
    assert jupyter_env.is_jupyterlab_terminal() is True
