"""Run the fixed tiny-profile scenarios after the private Django bootstrap."""

from __future__ import annotations

import dataclasses
import multiprocessing
from contextlib import ExitStack, nullcontext
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from ops.perf import fairness_runs, report, run, scenarios
from ops.perf.import_load import import_child
from ops.perf.profiles import PROFILES
from ops.perf.threads import run_workers

from perf_rig_support import GatedImportLoad, UnconfinedProcess

if TYPE_CHECKING:
    from collections.abc import Callable

    from ops.perf.import_load import ImportContext
    from ops.perf.threads import WorkerResult


def _coordinate(stack: ExitStack, *, withhold: bool) -> None:
    active: GatedImportLoad | None = None

    def make_load(
        target: Callable[..., None], processes: int, context: ImportContext
    ) -> GatedImportLoad:
        nonlocal active
        assert target is import_child
        active = GatedImportLoad(context, processes=processes)
        return active

    def run_editors(
        count: int, work: Callable[[int, WorkerResult], None]
    ) -> WorkerResult:
        if active is None or active.stop.is_set() or withhold:
            return run_workers(count, work)
        load = active

        class MeasuredSamples(list[float]):
            def append(self, value: float) -> None:
                super().append(value)
                if len(self) != 1:
                    return
                load.release.set()
                assert load.progressed.wait(fairness_runs.WARM_TIMEOUT_SECONDS), (
                    "import worker did not signal measured progress"
                )
                assert not load.failed.is_set(), "measured import worker failed"

        def editor(index: int, result: WorkerResult) -> None:
            if index == 0:
                result.samples_ms = MeasuredSamples()
            work(index, result)
            if index == 0:
                assert len(result.samples_ms) > 1, "expected saves after the commit"

        return run_workers(count, editor)

    stack.enter_context(patch.object(fairness_runs, "BackgroundLoad", make_load))
    stack.enter_context(patch.object(scenarios, "run_workers", run_editors))


def run_tiny_profile(*, withhold: bool) -> dict[str, Any]:
    profile = dataclasses.replace(
        PROFILES["P-small"],
        organizations=2,
        clinicians_per_clinic=2,
        visits_per_clinician_day=3,
        patients_per_org=40,
        staff_sessions=2,
        bulk_import=True,
        samples=12,
    )
    with ExitStack() as stack:
        stack.enter_context(patch.object(run, "ResourceRig", nullcontext))
        stack.enter_context(patch.object(run, "resource_snapshot", dict))
        stack.enter_context(patch.object(fairness_runs, "resource_snapshot", dict))
        stack.enter_context(
            patch.object(
                multiprocessing.get_context("spawn"), "Process", UnconfinedProcess
            )
        )
        _coordinate(stack, withhold=withhold)
        result = run.run_profile(profile, seed=9, only=None, fairness_trials=1)
    report.validate_report(result)
    return result
