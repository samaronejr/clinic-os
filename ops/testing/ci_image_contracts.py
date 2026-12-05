"""Run the stand-alone image contract test gate."""

from __future__ import annotations

from pathlib import Path

import pytest

from ops.testing.ci_process import close_gate_environment
from ops.testing.pidfd_preflight import require_pidfd_at_startup


def main() -> int:
    """Run the fixed image contract suite after checking interpreter support."""
    require_pidfd_at_startup()
    return pytest.main(["-q", "tests/isolation/test_container_contract.py"])


if __name__ == "__main__":
    close_gate_environment(Path.cwd())
    raise SystemExit(main())
