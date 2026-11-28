"""Run the stand-alone image contract test gate."""

from __future__ import annotations

from pathlib import Path

import pytest

from ops.testing.ci_process import enter_gate


def main() -> int:
    """Run the fixed image contract suite after checking interpreter support."""
    enter_gate(Path.cwd())
    return pytest.main(["-q", "tests/isolation/test_container_contract.py"])


if __name__ == "__main__":
    raise SystemExit(main())
