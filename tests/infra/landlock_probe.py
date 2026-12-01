"""Reach the kernel's Landlock answers from a test without native code in the test.

KEK's pytest tripwire refuses ``ctypes`` in a test process, so the policy module's
kernel queries run in a fixed subprocess (``landlock_probe_helper.py``) that
returns typed facts. A test process started with ``-p landlock_ceiling_plugin``
and ``LANDLOCK_CEILING=<n>`` is answered as a kernel of ABI ``n`` would answer;
without the plugin the variable is ignored, so there is no ambient switch.
"""

import functools
import json
import os
import subprocess
import sys
from pathlib import Path

HELPER = Path(__file__).resolve().with_name("landlock_probe_helper.py")


def active_ceiling() -> int | None:
    """Return the ceiling this process was asked to emulate, if the plugin is on."""
    raw = os.environ.get("LANDLOCK_CEILING")
    if raw is None or "landlock_ceiling_plugin" not in sys.modules:
        return None
    return int(raw)


@functools.cache
def _ask(ceiling: int | None) -> tuple[int, str | None]:
    environment = {k: v for k, v in os.environ.items() if k != "LANDLOCK_CEILING"}
    if ceiling is not None:
        environment["LANDLOCK_CEILING"] = str(ceiling)
    completed = subprocess.run(  # noqa: S603 - fixed interpreter and helper, closed argv
        [sys.executable, "-I", str(HELPER)],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if completed.returncode != 0:
        message = f"landlock probe failed: {completed.stderr[-400:]}"
        raise RuntimeError(message)
    facts = json.loads(completed.stdout)
    abi, refusal = facts["kernel_abi"], facts["refusal"]
    if not isinstance(abi, int) or not (refusal is None or isinstance(refusal, str)):
        message = f"landlock probe returned untyped facts: {facts!r}"
        raise TypeError(message)
    return abi, refusal


def kernel_abi(ceiling: int | None = None) -> int:
    """Return the Landlock ABI the policy sees, or 0 when the kernel has none."""
    return _ask(active_ceiling() if ceiling is None else ceiling)[0]


def refusal(ceiling: int | None = None) -> str | None:
    """Return the policy's refusal of this kernel by name, or None when it is usable."""
    return _ask(active_ceiling() if ceiling is None else ceiling)[1]
