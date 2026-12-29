"""Check a fresh interpreter before entering a closed CI Python operation."""

from __future__ import annotations

import runpy
import sys
from typing import Final

from ops.testing.pidfd_preflight import require_pidfd_at_startup
from ops.testing.pillow_audit import run as run_pillow_audit

MODULES: Final = frozenset(
    {
        "gunicorn",
        "mypy",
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
    elif operation == "pip_audit":
        if arguments != ["--local"]:
            message = "pip-audit requires exactly --local"
            raise SystemExit(message)
        run_pillow_audit()
    elif operation in MODULES:
        runpy.run_module(operation, run_name="__main__", alter_sys=True)
    else:
        message = "CI Python workload is not recognized"
        raise SystemExit(message)


if __name__ == "__main__":
    main()
