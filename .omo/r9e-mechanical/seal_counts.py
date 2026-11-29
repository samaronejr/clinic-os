"""Bind the impacted union to independently verified phase receipts."""

import re
from pathlib import Path

UNION = re.compile(
    r"ci-pytest serial census: \{'memory': (0|[1-9][0-9]*), "
    r"'broker': (0|[1-9][0-9]*)\}\n"
)


def impacted_total(receipt: Path, phase_counts: dict[str, int]) -> int:
    match = UNION.fullmatch(receipt.read_text(encoding="utf-8"))
    if match is None:
        raise ValueError("malformed impacted union receipt")
    memory, broker = map(int, match.groups())
    if memory <= 100 or phase_counts != {"memory": memory, "broker": broker}:
        raise ValueError("impacted union does not match the verified partitions")
    return memory + broker
