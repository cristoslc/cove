"""The released wheel carries the runtime package and nothing else.

Regression guard for a packaging defect found 2026-12-15 while inspecting the
published `cove_cli-0.15.19` wheel: it held 1336 entries, and **1170** of them
were `build/lib/build/lib/...` — every earlier build nested inside the next one,
because `[tool.setuptools.packages.find]` had no `include` filter and
setuptools' namespace discovery (`namespaces` defaults to true) walks any
`build/` directory left in `cli/`. The same defect also shipped `tests/` and
`scripts/`.

It compounds: a fresh build from a tree that already contained `build/`
produced 1674 such entries, so every release grew. Nothing about it is visible
from the outside — the installed CLI works, because the real package is
`site-packages/cove` — which is why it survived several releases unnoticed.

Two guards: the build configuration cannot select anything but `cove*`, and the
built wheel (shared session fixture, so this costs no extra build) contains no
top-level directory outside the runtime package.
"""

import tomllib
import zipfile
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def _find_config() -> dict:
    data = tomllib.loads(PYPROJECT.read_text())
    return data["tool"]["setuptools"]["packages"]["find"]


def test_the_package_finder_is_limited_to_the_runtime_package():
    """`include = ["cove*"]` is the whole fix: no `build*`, no `tests`, no
    `scripts`. Widening it re-opens the nesting defect."""
    find = _find_config()

    assert find.get("include") == ["cove*"], (
        "the wheel must contain only `cove*`; anything else means namespace "
        "discovery is picking up unrelated directories (2026-12-15: 1170 of "
        "1336 wheel entries were recursively nested copies of cli/build)"
    )
    assert find.get("where") == ["."], "the source root is cli/"


def test_the_built_wheel_carries_only_the_runtime_package(built_wheel):
    """End-to-end: the artifact itself, not the configuration that produced it.

    The isolated build tree has no `build/` directory, so this catches the
    second half of the defect (`tests/` and `scripts/` were packaged as
    top-level packages) rather than the nesting, which only a dirty in-place
    build produces.
    """
    with zipfile.ZipFile(built_wheel) as zf:
        names = zf.namelist()

    top_level = {name.split("/")[0] for name in names}
    stray = sorted(
        entry for entry in top_level
        if entry != "cove" and not entry.endswith(".dist-info")
    )

    assert not stray, (
        f"the wheel ships top-level entries besides `cove/`: {stray}. "
        "Only the runtime package and dist-info belong in the artifact."
    )
