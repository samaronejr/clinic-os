"""Real forked counter; only its child self-terminates after the synthetic effect."""

from __future__ import annotations

import json
import multiprocessing
import signal
import sys
from dataclasses import asdict
from typing import TYPE_CHECKING

from apps.billing.psp_fixtures import RecordedPaymentProvider
from apps.billing.psp_flow import dispatch_payment

from billing.psp_proof_facts import KEY, PAID, REQUEST, SECRET

if TYPE_CHECKING:
    from multiprocessing.sharedctypes import Synchronized

    from apps.billing.psp_contracts import PaymentRequest, PaymentStatus


class KillAfterRemoteEffect(RecordedPaymentProvider):
    def __init__(self, effects: Synchronized[int], *, crash: bool) -> None:
        super().__init__(secret=SECRET, records={KEY: PAID})
        self.effects = effects
        self.crash = crash

    def lookup(self, *, request: PaymentRequest) -> PaymentStatus | None:
        return PAID if self.effects.value else None

    def create_charge(self, *, request: PaymentRequest) -> PaymentStatus:
        self.effects.value += 1
        if self.crash:
            signal.raise_signal(signal.SIGKILL)
            raise AssertionError
        return PAID


def _send_and_die(effects: Synchronized[int]) -> None:
    dispatch_payment(
        provider=KillAfterRemoteEffect(effects, crash=True), request=REQUEST
    )


def observe() -> dict[str, object]:
    context = multiprocessing.get_context("fork")
    effects = context.Value("i", 0)
    worker = context.Process(target=_send_and_die, args=(effects,))
    worker.start()
    worker.join(timeout=10)
    # A stall is a failed proof, never permission to signal a PID. The outer
    # lifeline is responsible for the entire job, including abnormal exit.
    code = worker.exitcode
    assert code is not None, "synthetic fault child did not exit"
    worker.close()
    before = effects.value
    recovered = dispatch_payment(
        provider=KillAfterRemoteEffect(effects, crash=False),
        request=REQUEST,
        recovery=True,
    )
    return {
        "child_exit": code,
        "before_recovery": before,
        "recovered": asdict(recovered) if recovered is not None else None,
        "after_recovery": effects.value,
    }


if __name__ == "__main__":
    json.dump(observe(), sys.stdout, allow_nan=False, separators=(",", ":"))
