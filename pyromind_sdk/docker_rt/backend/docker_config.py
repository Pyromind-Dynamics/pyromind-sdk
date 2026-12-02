"""Read registry credentials from the Docker CLI's ``config.json``.

``docker login`` writes credentials here (the CLI stores them locally after the
daemon answers ``POST /auth``).  Push uses the same file so a successful login
is the only thing a user has to do.  There is no environment-variable source:
the credential is exactly the one the CLI saved for that registry.

Only plain ``auths`` entries are read.  Credentials kept by a helper
(``credsStore`` / ``credHelpers``, common on Docker Desktop) do not appear in
the file, so they are not visible here.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path

logger = logging.getLogger("docker_rt.docker_config")

#: Docker Hub appears under several names in ``auths``.
_DOCKER_HUB = {"docker.io", "index.docker.io", "registry-1.docker.io"}


def config_path() -> Path:
    """``$DOCKER_CONFIG/config.json``, else ``~/.docker/config.json``."""
    base = os.getenv("DOCKER_CONFIG") or str(Path.home() / ".docker")
    return Path(base) / "config.json"


def _normalize_host(value: str) -> str:
    """``https://index.docker.io/v1/`` → ``docker.io``; ports stay intact."""
    raw = (value or "").strip().lower()
    for prefix in ("https://", "http://"):
        if raw.startswith(prefix):
            raw = raw[len(prefix) :]
            break
    raw = raw.split("/", 1)[0]
    return "docker.io" if raw in _DOCKER_HUB else raw


def _decode_auth(value: dict) -> tuple[str, str] | None:
    auth = str(value.get("auth") or "").strip()
    if auth:
        try:
            decoded = base64.b64decode(auth).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        username, sep, password = decoded.partition(":")
        if sep and username and password:
            return username, password
        return None
    username = str(value.get("username") or "")
    password = str(value.get("password") or "")
    if username and password:
        return username, password
    return None


def credentials_for_host(host: str) -> tuple[str, str] | None:
    """``(username, password)`` for ``host`` from the Docker config, or ``None``."""
    wanted = _normalize_host(host)
    if not wanted:
        return None
    path = config_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning("cannot read docker config %s: %s", path, exc)
        return None
    try:
        doc = json.loads(raw or "{}")
    except ValueError:
        logger.warning("docker config %s is not valid JSON; ignoring it", path)
        return None
    auths = doc.get("auths") if isinstance(doc, dict) else None
    if not isinstance(auths, dict):
        return None
    for key, value in auths.items():
        if _normalize_host(str(key)) != wanted or not isinstance(value, dict):
            continue
        found = _decode_auth(value)
        if found:
            return found
    return None
