"""Import every module in the package.

Catches the class of mistake unit tests miss: a module that only fails when it
is first imported (a circular import, a bad name in ``__all__``, a top-level
call to something that is not available yet). CI runs it before the smoke
test so a broken import fails fast with a clear message.
"""

from __future__ import annotations

import importlib
import pkgutil
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))


def main() -> int:
    import agentmesh

    failures: list[tuple[str, str]] = []
    checked = 0

    for module in pkgutil.walk_packages(agentmesh.__path__, prefix="agentmesh."):
        checked += 1
        try:
            importlib.import_module(module.name)
        except Exception as exc:  # noqa: BLE001 - reporting is the point
            failures.append((module.name, f"{type(exc).__name__}: {exc}"))

    # The application factories are where wiring mistakes actually surface.
    for label, factory in (
        ("api.create_app", lambda: importlib.import_module("agentmesh.api.main").create_app()),
        (
            "research.build_app",
            lambda: importlib.import_module("agentmesh.agents.research.a2a_server").build_app(),
        ),
    ):
        checked += 1
        try:
            factory()
        except Exception as exc:  # noqa: BLE001
            failures.append((label, f"{type(exc).__name__}: {exc}"))

    for name, error in failures:
        print(f"FAIL {name}: {error}")

    print(f"\nchecked {checked} modules and factories, {len(failures)} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
