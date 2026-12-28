"""Whether this daemon runs in a Jupyter Pod, decided by the hostname.

docker-rt builds only in JupyterLab: the daemon and the build sandbox share the
``/workspace`` filesystem, so the build context is copied there directly and no
object-storage upload exists.

The identity signal is the kernel hostname: Kubernetes names Jupyter pods
``jupyter-...`` (for example ``jupyter-deployment-6afd8aec8b95-0``) and the
kubelet sets the container hostname to the Pod name. The ``HOSTNAME``
environment variable is only a copy of that value, and it is lost whenever the
process tree is rebuilt (an SSH/VS Code terminal, ``su``, ``env -i``); the
kernel hostname survives those.

Deliberately no parent-process inspection: the process chain breaks when the
terminal or supervisor re-parents the daemon, while the kernel hostname is
stable for the lifetime of the Pod.
"""

from __future__ import annotations

import os
import re
import socket

#: Kubernetes Pod names are DNS-1123 labels (lowercase, <=63, alnum at the
#: edges). Jupyter pods start with ``jupyter`` / ``jupyterlab`` optionally
#: followed by ``-<rest>``.
_JUPYTER_HOSTNAME = re.compile(
    r"^(?:jupyter|jupyterlab)(?:-[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)?$"
)

_HOSTNAME_MAX = 63


def _pod_hostname() -> str:
    """Pod 名。内核 hostname 由 kubelet 设置，经 sshd/VS Code 终端重建环境也不会丢；
    HOSTNAME 环境变量只是它的副本，仅在读不到内核值时兜底。"""
    try:
        kernel = socket.gethostname().strip()
    except OSError:
        kernel = ""
    return kernel or (os.getenv("HOSTNAME") or "").strip()


def is_jupyterlab_terminal() -> bool:
    """hostname 存在且符合 Jupyter Pod 命名规则即为 Jupyter 环境。"""
    hostname = _pod_hostname()
    if not hostname or len(hostname) > _HOSTNAME_MAX:
        return False
    return bool(_JUPYTER_HOSTNAME.match(hostname))
