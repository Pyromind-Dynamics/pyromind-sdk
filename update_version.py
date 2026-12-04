#!/usr/bin/env python3
"""Update the package version (single source: pyproject.toml).

``__version__`` is read from the installed distribution metadata at runtime,
and ``setup.py`` no longer carries a version literal, so only pyproject.toml
needs to change.
"""

import re
import sys
from pathlib import Path


def update_version(new_version: str):
    """把 pyproject.toml 的 [project] version 改成新版本。"""
    pyproject_toml = Path(__file__).parent / "pyproject.toml"
    content = pyproject_toml.read_text(encoding="utf-8")
    updated, count = re.subn(
        r'(?m)^version\s*=\s*"[^"]*"\s*$',
        f'version = "{new_version}"',
        content,
    )
    if not count:
        raise SystemExit("Error: failed to locate [project] version in pyproject.toml")
    pyproject_toml.write_text(updated, encoding="utf-8")
    print(f"✓ Updated pyproject.toml to {new_version}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python update_version.py <new_version>")
        print("Example: python update_version.py 0.2.0")
        sys.exit(1)

    update_version(sys.argv[1])
