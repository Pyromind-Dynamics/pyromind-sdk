"""Whether this daemon runs in a Jupyter Pod, decided by ``HOSTNAME``.

docker-rt builds only in JupyterLab: the daemon and the build sandbox share the
``/workspace`` filesystem, so the build context is copied there directly and no
object-storage upload exists.

The identity signal is the container hostname: Kubernetes sets ``HOSTNAME`` to
the Pod name, and the platform names Jupyter pods ``jupyter-...`` (for example
``jupyter-deployment-6afd8aec8b95-0``). A hostname that exists and follows that
Pod naming rule means "inside Jupyter".

Deliberately no parent-process inspection: the process chain breaks when the
terminal or supervisor re-parents the daemon, while ``HOSTNAME`` is stable for
the lifetime of the Pod.
"""

from __future__ import annotations

import os
import re

#: Kubernetes Pod names are DNS-1123 labels (lowercase, <=63, alnum at the
#: edges). Jupyter pods start with ``jupyter`` / ``jupyterlab`` optionally
#: followed by ``-<rest>``.
_JUPYTER_HOSTNAME = re.compile(
    r"^(?:jupyter|jupyterlab)(?:-[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)?$"
)

_HOSTNAME_MAX = 63


def is_jupyterlab_terminal() -> bool:
    """Whether ``HOSTNAME`` exists and follows the Jupyter Pod naming rule."""
    hostname = (os.getenv("HOSTNAME") or "").strip()
    if not hostname or len(hostname) > _HOSTNAME_MAX:
        return False
    return bool(_JUPYTER_HOSTNAME.match(hostname))
