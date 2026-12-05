from __future__ import annotations

from pathlib import Path

import pytest
from ops.testing.isolation_common import IsolationError
from ops.testing.validate_action_pins import _validate_workflow, validate_repository

PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = PROJECT_ROOT / ".github/workflows/ci.yml"
SNAPSHOT = (
    "uv run --locked python ops/testing/isolation_ledger.py snapshot --approved-plan "
    '"$GITHUB_WORKSPACE/docs/plans/clinic-os-phase1a-approved.md" '
    "--tracked-ci-sidecar "
    '"$GITHUB_WORKSPACE/docs/plans/clinic-os-phase1a-approved.sha256" '
    "--foundation-sha cffbb1900ae2132560f20c27fcf1a514a1ef71aa "
    '--worktree "$GITHUB_WORKSPACE"'
)


def test_hosted_jobs_are_snapshot_first_and_service_free() -> None:
    # Given: the tracked hosted workflow consumed by every CI run.
    source = WORKFLOW.read_text(encoding="utf-8")

    # When / Then: no runner service exists and every first command is the snapshot.
    assert "\n    services:" not in source
    provenance = validate_repository(PROJECT_ROOT)
    assert len(provenance) == 5
    assert source.count(f"run: {SNAPSHOT}") == 8


def test_database_jobs_pass_a_private_lease_to_checked_driver() -> None:
    source = WORKFLOW.read_text(encoding="utf-8")
    assert source.count(' --database-lease "$RUNNER_TEMP/') == 4
    assert "ci-postgres.env" not in source
    assert "ops/testing/ci_postgres.sh" not in source
    assert "make db-bootstrap" not in source
    assert "make migrate" not in source
    assert "make db-posture" not in source


@pytest.mark.parametrize(
    "command",
    [
        "uv run pytest tests",
        "uv run python -m pytest tests",
        "uv run python -m ops.testing.ci_pytest --workers 4",
    ],
)
def test_artifact_combiner_cannot_hide_a_database_consumer(command: str) -> None:
    source = WORKFLOW.read_text(encoding="utf-8")
    altered = source.replace(
        "uv run --locked --all-groups --no-env-file python -m "
        "ops.testing.ci_pytest_artifacts",
        command,
    )
    with pytest.raises(
        IsolationError, match="consumes PostgreSQL before claimed startup"
    ):
        _validate_workflow(altered, "ci.yml")
