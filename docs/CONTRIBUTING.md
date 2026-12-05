# Contributing to the Clinic OS foundation

Changes must preserve tenant isolation, the single RBAC authority, trusted
audit context, and explicit Phase 1A synthetic boundaries. Read
[ARCHITECTURE.md](ARCHITECTURE.md) and [SECURITY.md](SECURITY.md) before changing
identity, tenancy, audit, or a deferred domain.

## Local setup

Use Python 3.12 or 3.13, `uv`, Docker Compose, and PostgreSQL 16. Follow the
source-backed start sequence in [RUNBOOK.md](RUNBOOK.md): create an ignored
`.env`, start the database, run `make db-bootstrap`, `make migrate`, and
`make db-posture`, then use the runtime connection for the application.

Do not add a dependency unless the task explicitly requires it and existing
code cannot satisfy the boundary. Update and review `uv.lock` whenever an
approved Python dependency changes.

## Commit protocol

Use Conventional Commits and keep each commit small, buildable, and focused on
one decision. In this workspace, every commit is also a concise Lore decision
record. Begin with a why-oriented intent line, optionally add a short rationale,
then keep applicable trailers contiguous:

```text
Constraint: external constraint that shaped the decision
Rejected: alternative | reason it was rejected
Confidence: low|medium|high
Scope-risk: narrow|moderate|broad
Directive: warning for future modifiers
Tested: exact fresh verification
Not-tested: known validation gaps
```

Never commit credentials, `.env`, Terraform state/plans, generated caches,
database volumes, screenshots with patient data, or test artifacts containing
tokens or identifiers.

## Required gates

Run the smallest targeted suite while developing, then the repository gate
before handoff:

```sh
make ci
git diff --check
uv run python manage.py check
uv run python manage.py makemigrations --check --dry-run
```

The Python driver refuses an unsupported interpreter before gate work. A Make
exit status under `-i` is not evidence that the gate passed.

The gate also takes `uv` as an explicit input: `make ci` passes the uv that
runs it (`--uv`), and the driver refuses any binary but the release that
`.github/workflows/ci.yml` installs (version and SHA-256 pinned in
`ops/testing/ci_process.py`). Only the test stage receives it, for the
posture handoff's `make db-posture`; no gate process finds a tool on your
`PATH`.

`make ci` owns the locked sync, database bootstrap/migration/posture, Ruff,
format, strict mypy, full test/coverage, and dependency-audit gates. It creates
and releases a PostgreSQL instance for this invocation, using a private lease
and an allocated loopback port. It needs Docker, not a running Compose `db`
or exported database URLs. Its
image contract builds committed source, so it requires a clean Git tree.

The test/coverage gate is `python -m ops.testing.ci_pytest`, shared by `make ci`,
the hosted Python jobs and the renewal runner. It runs the default collection as a
`pytest-xdist` phase (one cloned test database per worker) plus a
single-process phase for the tests classified in
`ops/testing/ci-serial-tests.txt`, combines coverage for the unchanged
`--cov-fail-under=90` (measured with coverage.py's `sys.monitoring` core,
`COVERAGE_CORE=sysmon`), and fails when the executed population differs from
the collected one. A test that commits cluster-global PostgreSQL state (roles,
role or database settings, databases, `ALTER SYSTEM`, migrations through
`tenancy.0006`) belongs in that file: the parallel phase's server-state guard
fails the run otherwise.

Hosted CI divides both phases into nine deterministic, file-atomic shards per
Python version. The 90-minute job limit is unchanged; size the matrix from
hosted phase timings with headroom, not from test counts alone. The split is
balanced by recorded test durations: `ops/testing/ci-pytest-durations.json`
holds each test file's milliseconds per phase, and a file it does not list
weighs its test count times the table's fixed fallback. `DURATIONS_SHA256` in
`ops/testing/ci_pytest_partition.py` pins the table's bytes, and every shard
manifest records that hash. Refresh the table from all green shard bundles of
one Python version with `python -m ops.testing.ci_pytest_durations --source
hosted --note TEXT BUNDLE...` and update the pin in the same commit. Each shard
collects the complete reference independently and retains its raw line
coverage, exactly-once execution reports with each test's duration, refusal
census and shared-catalog certificate. The `python-coverage` jobs require every
shard and the same duration table,
prove their disjoint union equals that reference, require every derived refusal
exit across the union, revalidate every catalog certificate, and combine raw
coverage before enforcing the same 90% floor. `Renewal RC acceptance` requires
the shard and merge jobs and revalidates all their bound artifacts. Local
`make ci` and renewal-runner coverage remain unsharded.

Every execution process records its complete collection before shard
deselection. Additions or missing reference nodes fail the job, with serial
collection checked against all reference items in its selected files. Bound
live unions and per-process count/digest certificates let the combined gate
compare actual reported node lifecycles with the full live collection, not
just the saved reference. Accounted nodes include existing skips; they are
not a count of passing test bodies.

For uncommitted work, the renewal runner is the verified current-source
route:

```sh
uv run --frozen --no-sync --no-env-file python -m ops.testing.renewal_runner ci
uv run --frozen --no-sync --no-env-file python -m ops.testing.renewal_runner browser --suite smoke
```

It snapshots the working tree, provisions its own PostgreSQL container,
serves through Gunicorn as `clinic_app`, and drives a real Chromium. The
runner exports `CLINIC_RENEWAL_BASE_URL`, `CLINIC_RENEWAL_ARTIFACT_ROOT`,
`CLINIC_RENEWAL_BROWSER_EXECUTABLE`, `CLINIC_RENEWAL_USERNAME` and
`CLINIC_RENEWAL_PASSWORD` privately to its own suite processes; browser
fixtures skip without them, and the junit gate rejects skips, so a bare
pytest run can never fake a green browser pass. Prerequisites and failure
behavior are in [RUNBOOK.md](RUNBOOK.md#renewal-verification-runner).

When the optional tools are installed, also run:

```sh
actionlint .github/workflows/ci.yml
terraform -chdir=terraform fmt -check -recursive
terraform -chdir=terraform init -backend=false
terraform -chdir=terraform validate
```

Do not run Terraform plan/apply for foundation work. Hosted GitHub Actions are
an additional Python 3.12/3.13 and actionlint signal; local completion cannot
claim a hosted run unless a remote, authentication, and an actual green run are
available.

## High-risk boundaries and targeted tests

Changes to tenancy/RLS, audit, identity/RBAC, TOTP, or step-up require
line-by-line self-review and fresh targeted tests before the full gate.

Tenant isolation and schema drift:

```sh
uv run pytest --reuse-db tests/infra/test_schema_policy.py tests/identity/test_tenancy_rls.py tests/identity/test_tenant_guc_boundaries.py tests/identity/test_tenant_middleware.py tests/identity/test_identity_isolation.py
```

Audit append, immutability, and verification:

```sh
uv run pytest --reuse-db tests/audit/test_audit_append.py tests/audit/test_audit_ledger.py
```

RBAC and relational integrity:

```sh
uv run pytest --reuse-db tests/identity/test_identity_rbac.py tests/identity/test_identity_tenancy_models.py tests/auth/test_auth_backend.py tests/infra/test_resolver_catalog.py
```

TOTP enrollment, isolation, session, redirect, and telemetry behavior:

```sh
uv run pytest --reuse-db tests/auth/test_2fa.py tests/auth/test_2fa_enrollment.py tests/auth/test_2fa_security.py tests/auth/test_2fa_sessions.py tests/auth/test_2fa_redirect_security.py tests/auth/test_2fa_telemetry.py tests/auth/test_totp_device_isolation.py
```

Recent-verification policy, challenge, session, telemetry, and UI behavior:

```sh
uv run pytest --reuse-db tests/auth/test_stepup_policy.py tests/auth/test_stepup_challenge.py tests/auth/test_stepup_sessions.py tests/auth/test_stepup_telemetry.py tests/auth/test_stepup_ui.py
```

## Migrations, tenant tables, and RLS

- Create schema changes through migrations and execute them as
  `clinic_owner`; never make `clinic_app` an owner or bypass role.
- Every new tenant table must carry an organization key, receive exact
  `ENABLE` plus `FORCE ROW LEVEL SECURITY` DDL and the fail-closed
  `tenant_isolation` policy, and pass `tests/infra/test_schema_policy.py`. Update the
  expected table/policy matrix in the same reviewed change. Every new tenant
  table must pass schema drift before merge.
- Preserve the request order: set `app.current_user_id`, validate membership
  through `user_has_org`, then set transaction-local `app.current_tenant`.
- Resolver/auth functions stay fixed-SQL, `SECURITY DEFINER`, owned by the
  `NOLOGIN` `clinic_resolver`, pinned to a trusted `search_path`, revoked from
  `PUBLIC`, and exposed only through the exact needed execute grants.
- Preserve the composite membership foreign key. Do not create an alternate
  tenant lookup or authorization table.
- Do not weaken a test, add a permissive bypass policy, or grant direct
  `identity_user` access to make a change pass.

## Audit, RBAC, TOTP, and step-up rules

- `UserClinicRole` is the only application RBAC authority. Authorization must
  name the clinic and allowed stored roles and must remain tenant-scoped.
- Tenant audit events derive organization and actor from GUCs. Do not add
  caller-supplied organization/actor parameters or direct base-table writes.
- Audit payloads use only the existing fixed metadata vocabulary. Do not place
  patient, credential, token, free-form instruction, or clinical content in
  the ledger.
- Preserve version/domain separation, RFC 8785 canonicalization, per-tenant
  serialization, system-chain restrictions, immutability triggers, and
  payload-free verification failures.
- TOTP tokens and seeds are sensitive. Preserve exact-device ownership,
  confirmation, replay/throttle checks, secret filtering, safe redirects,
  private cache headers, and session rotation.
- Operation-specific step-up must call `assert_step_up` at the service boundary
  or use `require_recent_verification` at the view boundary for every role
  allowed to perform the sensitive operation. Do not substitute baseline
  privileged-role TOTP for freshness.

## Deferred domains, live data, and AI-assisted code

No deferred `services.py` entrypoint remains: the last one,
`interop.exchange_clinical_record`, shipped with todo 68 as a fixture-only RNDS
homologation leg behind EG-7. Do not describe that leg, or any gated synthetic
slice, as a working production integration. The
[renewal roadmap](plans/clinic-os-renewal-roadmap.md) maps each formerly
deferred domain to its owning wave.

`retention.apply_retention_policy` implements only synthetic `raw_audio`,
`ai_artifact` and `transcript_partial` retention. Preserve its exact keyword-only
`clinic_id, record_class` boundary, dedicated principal authority, default dry-run,
legal holds and confirmed-absence receipts. Clinical-record destruction and live
retention remain unavailable; the [retention contract](../apps/retention/README.md)
defines the execution and restore-tombstone requirements.

**AI-generated or AI-assisted code requires line-by-line human review and
targeted tests for prescription, consent, audit, RBAC, and RLS behavior before
merge.** Generated output does not relax ownership, security review, data
minimization, migration, or verification requirements. Reject invented APIs,
dependencies, provider commands, clinical assumptions, and tests that merely
mirror an implementation without proving the boundary.

Patient and scheduling work in Phase 1A is synthetic-only. A contributor may
not add live identifiers, hosted deployment claims, backup credentials, or
provider recovery steps. The unapproved templates are not evidence of approval;
every item in [LIVE-DATA-GATE.md](compliance/LIVE-DATA-GATE.md) must remain
unchecked until its named accountable owner records external approval.

## Data hygiene and review evidence

Use synthetic, non-identifying fixtures. Never include real names, national
identifiers, contact details, clinical records, credentials, database URLs,
session cookies, OTP seeds/tokens, or production telemetry in source, tests,
logs, screenshots, evidence, commits, or review messages. Keep failure messages
and audit verification evidence payload-free.

Review evidence must name the exact commit, commands, exit codes, observed
behavior, test counts, and anything not tested. A green static check does not
replace exercising the changed CLI, HTTP, or browser surface. Clean temporary
containers, volumes, servers, ports, `.terraform/`, and scratch files before
handoff.

The `secret-scan` pre-commit hook refuses committed credentials. A synthetic
fixture that must look like one goes in `ops/testing/secret-scan-allowlist.txt`
with its reason; don't weaken a rule. A new threat-model mitigation needs a
Tests cell whose first non-browser test proves it (a test that fails when the
control is removed); a control that is not in place is written after
`**Gap:**` and a clause no test proves after `**Unproved:**`, never mapped to
an unrelated test. Closing or adding such a row changes the totals that
`tests/infra/test_threat_model_coverage.py` pins. A runtime dependency change
needs `python -m ops.release.sbom write`.

Source anchors: [CI target](../Makefile),
[hosted workflow](../.github/workflows/ci.yml),
[module boundaries](../tests/infra/test_module_boundaries.py),
[schema policy](../tests/infra/test_schema_policy.py), and
[pre-commit hooks](../.pre-commit-config.yaml).
