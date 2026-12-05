"""Check a fresh interpreter before entering a closed CI Python operation."""

from __future__ import annotations

import runpy
import sys
from typing import Final

from ops.testing.pidfd_preflight import require_pidfd_at_startup

MODULES: Final = frozenset(
    {
        "gunicorn",
        "mypy",
        "pip_audit",
        "playwright",
        "pytest",
        "ruff",
        "ops.db.posture",
        "uvicorn",
    }
)


def main() -> None:
    """Do not import workload code until this process passes its own check."""
    require_pidfd_at_startup()
    operation, *arguments = sys.argv[1:] or [""]
    sys.argv = [operation, *arguments]
    if operation == "manage.py":
        runpy.run_path(operation, run_name="__main__")
    elif operation in MODULES:
        runpy.run_module(operation, run_name="__main__", alter_sys=True)
    else:
        message = "CI Python workload is not recognized"
        raise SystemExit(message)


if __name__ == "__main__":
    main()
