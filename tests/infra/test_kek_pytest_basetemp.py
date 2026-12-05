from __future__ import annotations

import os
from pathlib import Path

import pytest
from ops.testing.isolation_common import IsolationError
from ops.testing.kek_pytest_basetemp import (
    BROWSER_FILE,
    SOCKET_TESTS,
    preflight,
    socket_budget,
)
from ops.testing.kek_release_pytest import Gate


def _nodes() -> list[str]:
    return [f"{BROWSER_FILE}::{name}[synthetic]" for name in sorted(SOCKET_TESTS)]


def test_original_long_socket_refuses_before_full_marker(tmp_path: Path) -> None:
    base = Path(
        "/", "tmp", "cpi-kek-r4i-roles-01a20d6b", "pytest-of-samarone", "pytest-50"
    )
    reference = tmp_path / "reference.txt"
    reference.write_text("\n".join(_nodes()), encoding="ascii")
    receipts = tmp_path / "gate-sc5"
    receipts.mkdir(mode=0o700)
    gate = Gate(receipts, reference, "a" * 40, "b" * 32, full=True)
    with pytest.raises(IsolationError, match="108 bytes; refusing at 104"):
        gate.admit(base, Path("/redis"))
    assert not (tmp_path / "full.started").exists()
    assert not list(receipts.iterdir())


def test_104_encoded_bytes_refused_but_103_accepted() -> None:
    # A multibyte parent proves this is an encoded-byte, not a character limit.
    short = Path("/") / ("é" + "x" * 50) / "b"
    assert socket_budget(short, _nodes(), Path("/redis")).longest == 103
    long = short.parent.with_name(short.parent.name + "x") / "b"
    with pytest.raises(IsolationError, match="104 bytes; refusing at 104"):
        preflight(long, _nodes(), Path("/redis"))


def test_numbered_stem_collisions_and_redis_are_both_budgeted() -> None:
    nodes = _nodes()
    function = nodes[0].partition("[")[0]
    repeated = [f"{function}[{i}]" for i in range(12)]
    budget = socket_budget(Path("/b"), [*nodes[1:], *repeated], Path("/private-redis"))
    assert budget.socket_cases == 14
    assert budget.browser_relative.parent.name.endswith("11")
    assert budget.browser_bytes == len(
        os.fsencode(Path("/b") / budget.browser_relative)
    )
    redis = Path("/private-redis") / ("redis-ready-" + "0" * 32) / "r"
    assert budget.redis_bytes == len(os.fsencode(redis))
    with pytest.raises(IsolationError, match="refusing at 104"):
        preflight(Path("/b"), nodes, Path("/") / ("r" * 70))


def test_missing_socket_producer_cannot_certify_short_base() -> None:
    with pytest.raises(IsolationError, match="missing a browser socket producer"):
        socket_budget(Path("/b"), _nodes()[1:], Path("/redis"))
