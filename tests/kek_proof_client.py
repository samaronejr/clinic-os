"""Fixed proof jobs. Only validated JSON facts return to the guarded test."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Final, TypedDict

from ops.testing.pidfd_command import Command, run_bytes

ROOT: Final = Path(__file__).resolve().parents[1]
_PURE: Final = {
    "billing.psp_effect_workload": {
        "child_exit",
        "before_recovery",
        "recovered",
        "after_recovery",
    },
    "perf.producer_workload": {
        "requests",
        "roles",
        "counts",
        "warm",
        "failed",
        "admission_calls",
    },
}


def _keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        message = "duplicate proof fact"
        raise ValueError(message)
    return obj


def _fixed(module: str, timeout: int, request: bytes | None = None) -> dict[str, Any]:
    if module not in _PURE and module != "perf.profile_workload":
        message = "unknown proof job"
        raise ValueError(message)
    result = run_bytes(
        (sys.executable, "-P", "-B", "-m", module),
        Command(
            timeout,
            cwd=ROOT,
            stdin=request,
            env={
                "LANG": "C.UTF-8",
                "PATH": "/usr/bin:/bin",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": os.pathsep.join(map(str, (ROOT / "tests", ROOT))),
            },
        ),
    )
    if result.returncode or not result.stdout or len(result.stdout) > 262144:
        message = f"{module}: missing proof record (exit {result.returncode})"
        raise RuntimeError(message)
    record = json.loads(result.stdout, object_pairs_hook=_keys)
    if not isinstance(record, dict):
        message = "expected an object of proof facts"
        raise TypeError(message)
    if module in _PURE and set(record) != _PURE[module]:
        message = "unknown or missing proof facts"
        raise ValueError(message)
    return record


class EffectFacts(TypedDict):
    child_exit: int
    before_recovery: int
    recovered: dict[str, object] | None
    after_recovery: int


class ProducerFacts(TypedDict):
    requests: list[int]
    roles: list[str]
    counts: list[int]
    warm: bool
    failed: bool
    admission_calls: int


def _integer(value: object) -> int:
    if type(value) is not int:
        message = "expected an integer proof fact"
        raise TypeError(message)
    return value


def _flag(value: object) -> bool:
    if type(value) is not bool:
        message = "expected a boolean proof fact"
        raise TypeError(message)
    return value


def _integers(values: object) -> list[int]:
    if not isinstance(values, list):
        message = "expected a list of integer proof facts"
        raise TypeError(message)
    return [_integer(value) for value in values]


def psp_effect() -> EffectFacts:
    record = _fixed("billing.psp_effect_workload", 20)
    payment = record["recovered"]
    if payment is not None:
        words = {
            "provider_reference",
            "status",
            "currency",
            "payment_code",
            "payment_url",
        }
        numbers = {"amount_minor", "fee_minor", "version"}
        if not isinstance(payment, dict) or set(payment) != words | numbers:
            message = "unexpected synthetic payment record"
            raise ValueError(message)
        if not all(isinstance(payment[k], str) for k in words):
            message = "expected payment text fields"
            raise TypeError(message)
        for key in numbers:
            _integer(payment[key])
    return EffectFacts(
        child_exit=_integer(record["child_exit"]),
        before_recovery=_integer(record["before_recovery"]),
        recovered=payment,
        after_recovery=_integer(record["after_recovery"]),
    )


def producer_transport() -> ProducerFacts:
    record = _fixed("perf.producer_workload", 20)
    roles = record["roles"]
    if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
        message = "invalid producer role observations"
        raise TypeError(message)
    return ProducerFacts(
        requests=_integers(record["requests"]),
        roles=roles,
        counts=_integers(record["counts"]),
        warm=_flag(record["warm"]),
        failed=_flag(record["failed"]),
        admission_calls=_integer(record["admission_calls"]),
    )


def complete_profile(request: dict[str, str | bool]) -> dict[str, Any]:
    return _fixed("perf.profile_workload", 360, json.dumps(request).encode())
