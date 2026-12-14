"""Credentials come from the Docker CLI's ``config.json`` only."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from ..backend import docker_config


def _write(tmp_path: Path, payload: dict) -> Path:
    root = tmp_path / "docker"
    root.mkdir()
    (root / "config.json").write_text(json.dumps(payload), encoding="utf-8")
    return root


def _auth(user: str, password: str) -> str:
    return base64.b64encode(f"{user}:{password}".encode()).decode()


def test_reads_auth_for_the_exact_host(tmp_path: Path, monkeypatch) -> None:
    root = _write(
        tmp_path,
        {"auths": {"registry.example.com": {"auth": _auth("user", "pass")}}},
    )
    monkeypatch.setenv("DOCKER_CONFIG", str(root))

    assert docker_config.credentials_for_host("registry.example.com") == (
        "user",
        "pass",
    )


def test_accepts_scheme_path_and_docker_hub_spellings(tmp_path: Path, monkeypatch) -> None:
    root = _write(
        tmp_path,
        {
            "auths": {
                "https://index.docker.io/v1/": {"auth": _auth("hub", "token")},
                "https://registry.example.com/": {"auth": _auth("reg", "s3cret")},
            }
        },
    )
    monkeypatch.setenv("DOCKER_CONFIG", str(root))

    assert docker_config.credentials_for_host("docker.io") == ("hub", "token")
    assert docker_config.credentials_for_host("registry-1.docker.io") == (
        "hub",
        "token",
    )
    assert docker_config.credentials_for_host("registry.example.com") == (
        "reg",
        "s3cret",
    )


def test_keeps_ports_distinct(tmp_path: Path, monkeypatch) -> None:
    root = _write(
        tmp_path,
        {"auths": {"localhost:5000": {"auth": _auth("local", "pw")}}},
    )
    monkeypatch.setenv("DOCKER_CONFIG", str(root))

    assert docker_config.credentials_for_host("localhost:5000") == ("local", "pw")
    assert docker_config.credentials_for_host("localhost:5001") is None


def test_unknown_host_is_none(tmp_path: Path, monkeypatch) -> None:
    root = _write(
        tmp_path,
        {"auths": {"registry.example.com": {"auth": _auth("user", "pass")}}},
    )
    monkeypatch.setenv("DOCKER_CONFIG", str(root))

    assert docker_config.credentials_for_host("other.example.com") is None


def test_missing_file_and_invalid_base64_are_none(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "absent"))
    assert docker_config.credentials_for_host("registry.example.com") is None

    root = _write(
        tmp_path,
        {"auths": {"registry.example.com": {"auth": "not-base64::"}}},
    )
    monkeypatch.setenv("DOCKER_CONFIG", str(root))
    assert docker_config.credentials_for_host("registry.example.com") is None


def test_plain_username_password_fields_are_accepted(tmp_path: Path, monkeypatch) -> None:
    root = _write(
        tmp_path,
        {
            "auths": {
                "registry.example.com": {
                    "username": "user",
                    "password": "pass",
                }
            }
        },
    )
    monkeypatch.setenv("DOCKER_CONFIG", str(root))

    assert docker_config.credentials_for_host("registry.example.com") == (
        "user",
        "pass",
    )


def test_default_path_is_the_docker_config_home(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DOCKER_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert docker_config.config_path() == tmp_path / ".docker" / "config.json"
