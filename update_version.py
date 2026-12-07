#!/usr/bin/env python3
"""Update the package version (single source: pyproject.toml).

``__version__`` is read from the installed distribution metadata at runtime,
and ``setup.py`` no longer carries a version literal, so only pyproject.toml
needs to change.
"""

import re
import sys
from pathlib import Path

#: Same pattern the release shell scripts accept (PEP 440-ish).
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z]+)*")
_PROJECT_HEADER_RE = re.compile(r"(?m)^\[project\]\s*$")
_NEXT_SECTION_RE = re.compile(r"(?m)^\[")
_VERSION_LINE_RE = re.compile(r'(?m)^version\s*=\s*"[^"]*"\s*$')


def _project_section(content: str) -> tuple[int, int]:
    """Return the ``[project]`` section's ``(start, end)`` offsets.

    TOML tables also write keys at column 0, so a global ``^version =`` replace
    could rewrite ``[tool.*]`` tables added later. Restrict to the section.
    """
    header = _PROJECT_HEADER_RE.search(content)
    if header is None:
        raise SystemExit("Error: [project] section not found in pyproject.toml")
    start = header.end()
    next_section = _NEXT_SECTION_RE.search(content, start)
    end = next_section.start() if next_section else len(content)
    return start, end


def update_version(new_version: str):
    """把 pyproject.toml 的 [project] version 改成新版本。"""
    if not _VERSION_RE.fullmatch(new_version or ""):
        raise SystemExit(
            f"Error: invalid version {new_version!r}, e.g. 0.2.0 or 0.2.0-rc1"
        )
    pyproject_toml = Path(__file__).parent / "pyproject.toml"
    content = pyproject_toml.read_text(encoding="utf-8")
    start, end = _project_section(content)
    section = content[start:end]
    # lambda repl: 版本号不会进入正则替换模板，反斜杠/引号不会被当成转义
    section, count = _VERSION_LINE_RE.subn(
        lambda _match: f'version = "{new_version}"', section
    )
    if count != 1:
        raise SystemExit(
            "Error: expected exactly one [project] version line, "
            f"matched {count}"
        )
    pyproject_toml.write_text(
        content[:start] + section + content[end:], encoding="utf-8"
    )
    print(f"✓ Updated pyproject.toml to {new_version}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python update_version.py <new_version>")
        print("Example: python update_version.py 0.2.0")
        sys.exit(1)

    update_version(sys.argv[1])
