# Clinic OS Phase 1A security model

This is the implemented Phase 1A synthetic-data security contract. It explains what the
controls do and, equally importantly, what they do not do. Operational steps
are in [RUNBOOK.md](RUNBOOK.md); architectural context is in
[ARCHITECTURE.md](ARCHITECTURE.md).

## Database roles and posture

The bootstrap separates runtime, migration, administration, and inspection:

| Role | Login | Superuser | `rolbypassrls` | Intended use |
| --- | --- | --- | --- | --- |
| `clinic_owner` | yes | no | no | database/schema owner and Django migration connection |
| `clinic_app` | yes | no | **no** | ordinary runtime connection; it is not the database or schema owner |
| `clinic_agent` | yes (no default password) | no | **no** | NOINHERIT machine role; no ownership, staff membership, default DML, audit or key-table reads |
| `clinic_resolver` | no | no | yes | narrowly privileged owner of fixed resolver/auth `SECURITY DEFINER` functions |
| `clinic_super` | yes | yes | no (superuser still bypasses RLS) | local/CI database administration and test setup only, never application runtime |
| `clinic_posture` | yes (no default password) | no | no | independent catalog inspection; needs `CONNECT`, not a runtime role, database owner, or privileged monitoring role |

`clinic_app` is `NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE`. It receives
the minimum tenant-table DML needed by the foundation, cannot log in as
`clinic_resolver`, and has no direct table or column privilege on
`identity_user`.

`clinic_resolver` is `NOLOGIN BYPASSRLS`. It has narrowly enumerated reads on
the identity membership tables and owns four fixed-SQL functions:
`user_has_org`, `user_organizations`, `auth_lookup`, and `load_current_user`.
It has schema `USAGE, CREATE` only so an owner-controlled migration can
`SET ROLE clinic_resolver` and create those resolver-owned functions; there is
no credential with which an application process can assume it directly.
Each is `SECURITY DEFINER`, pins `search_path` to trusted schemas, uses no
dynamic SQL, accepts no arbitrary-user argument, and is revoked from `PUBLIC`.
Only the exact execute surface needed by `clinic_app` is granted. Bypass RLS is
therefore contained behind reviewed functions rather than exposed to a runtime
credential.

`user_has_org` joins the actor's `identity_user` row and requires `is_active`,
so a deactivated account cannot open a tenant transaction even with a valid
session. `user_organizations` does not check `is_active`, because it is a
post-login lookup and not a gate. Its only caller chooses the session's initial
`active_org_id` after the login backend has already refused inactive accounts,
and `user_has_org` rechecks `is_active` before any tenant work.
`load_current_user` returns the row including `is_active`, and every caller
refuses an inactive row.

### Machine authority (ADR-019)

Service principals use a separate optional `AGENT_DATABASE_URL` alias, never a
staff actor GUC. Each owner-provisioned principal binds uniquely to its database
`session_user` and one clinic. `principal_scope` and `principal_has` are fixed
resolver-owned SECURITY DEFINER functions with a trusted search path and no
PUBLIC execute. Registrations and grants are owner-only FORCE-RLS tables;
revocation is irreversible, and both functions are VOLATILE, so it stops the
next row of an open cursor or a running READ COMMITTED statement.
`service_principal_context` refuses mixed human/patient contexts and nested or
repeatable-read transactions. Staff services reject a machine connection even
if it forges `app.current_user_id`.

V1 allows only clinic-scoped availability reads. Each exposed table needs an
explicit per-app `AGENT_GRANTS` declaration and a grant-aware restrictive policy,
so the existing permissive tenant policy cannot authorize an ungranted machine.
There is no agent clinical/fiscal execution authority or generic tool surface.
See [identity's contract](../apps/identity/README.md#service-principals-adr-019-task-7)
for owner provisioning, unique login mapping and future grant-version rules.

## Tenant boundary and fail-closed order

`TenantMiddleware.__call__` owns an outermost transaction for each tenant
request. It validates the signed session identifiers, then:

1. sets transaction-local `app.current_user_id`;
2. validates the selected organization with `user_has_org(org_id)`, whose user
   identity comes from that GUC;
3. sets transaction-local `app.current_tenant` only after membership passes;
4. executes lazy session-user rehydration and all domain work before the
   transaction closes;
5. resets both GUCs on normal, rejected, and exceptional exits.

Every current tenant table has both `ENABLE` and `FORCE ROW LEVEL SECURITY`.
The single permissive policy applies to all commands and uses the same
`USING`/`WITH CHECK` predicate. `NULLIF(current_setting(..., true), '')`
ensures an unset or empty tenant fails closed. Tests enumerate the complete
tenant-model/policy set, so a new tenant table must update and pass that drift
check before merge.

### Threat boundary

Transaction-local app-set GUCs, membership validation, FORCE RLS, and the
trusted-context append API protect against accidental tenant leakage and
cross-tenant appends by ordinary application code using `clinic_app`. They are
defense in depth against application mistakes; they are **not** a defense
against a fully compromised PostgreSQL superuser, database host, or migration
owner. A sufficiently privileged database attacker can change roles, functions,
policies, rows, or server state. Independent external audit anchoring is
deferred to a later wave and is required to detect tampering beyond this trust
boundary.

## Session authentication and identity writes

Phase 1A screens use Django session authentication and require authentication by
default. There is no service-account web login or token mode; machine database
principals use the separate boundary above. The custom backend calls `auth_lookup` before session creation and
`load_current_user` for GUC-bound session rehydration; runtime SQL cannot read
`identity_user` directly.

Phase 1A deliberately disconnects Django's `update_last_login` receiver, so
login does **not** maintain `last_login`. The read-only runtime boundary also
means `request.user.save()`, password reset, admin user editing, and ordinary
runtime user creation are unsupported. User creation and password mutation
must use an owner/migration-controlled process today or a later, narrowly
scoped mutation `SECURITY DEFINER` function with dedicated review and tests.
Do not grant `clinic_app` write access to `identity_user` as a shortcut.

Signed sessions are invalidated by normal Django logout. Password login clears
any previous OTP device and recent-verification state before establishing the
new session.

## TOTP and recent-verification step-up

Privileged foundation routes require a confirmed django-otp TOTP device bound
to the authenticated user. TOTP secrets and submitted tokens are marked as
sensitive, excluded from telemetry, and never belong in logs, issues, fixtures,
or documentation.

For an operation-specific step-up, `assert_step_up(request)` or
`require_recent_verification()` enforces a default 300-second window. The
boundary is inclusive: age 0 through 300 seconds is accepted; age 301 is not.
It requires all of the following:

- an authenticated, active project `User` that django-otp reports verified;
- a confirmed TOTP device owned by that exact user;
- an exact match between the session's persistent device identifier and the
  current device;
- an integer `otp_verified_at` that is neither in the future nor older than the
  configured non-negative integer maximum age.

Missing, boolean, non-integer, malformed, future, or stale freshness fails
closed. Invalid user/device state also clears the device binding. A stale,
non-negative integer timestamp is refused but left in place: it can only age
further, the challenge replaces it, and the refused request therefore writes no
session and sets no cookie. A malformed maximum-age argument fails closed.
Successful enrollment, ordinary TOTP verification, and re-verification rotate
the session key, bind the confirmed device, and stamp fresh verification time.

The `/auth/step-up/` challenge accepts GET/POST, uses CSRF protection, applies
the existing OTP throttling/replay checks, rejects users without a confirmed
device, and sanitizes `next` to a same-host destination outside authentication
flows. Standard redirects use 302; valid HTMX redirects use 204 plus
`HX-Redirect`. Authentication responses are private, no-cache, no-store,
must-revalidate, and vary on the HTMX request header.

The step-up API is a reusable extension point only. Prescription issuance,
consent capture, document issuance, and other sensitive product operations are
not implemented in Phase 0 and must not be represented as available.

### In-database verification boundary

The recent-verification check is also enforced in PostgreSQL, and the runtime
role cannot forge it. The TOTP secret lives in the resolver-owned
`identity_totpsecret` table: `clinic_app` and `clinic_owner` have no `SELECT` on
it, and `otp_totp_totpdevice.key` is cleared. One `clinic_resolver` SECURITY
DEFINER, `identity_totp_verify(device, code)`, computes the RFC 6238 code with
pgcrypto against that hidden secret, reproducing django-otp exactly (same step,
drift window and ThrottlingMixin backoff). It is the only writer of the device's
`last_t`, `last_used_at`, `drift`, throttling columns and `confirmed`; it refuses
a replayed time step through `last_t` monotonicity, another user's device, and an
inactive account except for its own pending staff-invitation device; and a
device-table guard trigger refuses every other role's change to those columns
and any code-less confirmed insert. `identity_session_verify` stamps a session
only inside the transaction in which the verifier accepted a genuine code for
that device and consumes that acceptance, so one code verifies one session and
a real user's fresh use cannot verify a session registered elsewhere. The SQL
step-up consumers — agent-approval votes (`apps/ai`), the billing finance
session and the intake merge authority — can no longer be driven by a forged
device write or a borrowed genuine one. Self-enrollment generates the
secret inside the resolver and the staff-invitation writer stores the one it
receives in the hidden table; a provisioning seed is returned only for the
enrolling user's own unconfirmed device (its QR), never once the device is
confirmed.

Passkey step-up stays Python-verified: pgcrypto cannot verify a WebAuthn
ECDSA/EdDSA assertion, and the server process runs as `clinic_app` throughout,
so the `identity_passkey_use` / `identity_session_verify_passkey` writers trust
that `apps/identity/passkeys` and `passkey_authentication.verify_assertion`
checked the signature first (and the guarded registration insert trusts the
attestation check). The verification row itself cannot be forged at the SQL
level: `identity_session_change_guard` refuses any non-resolver change to a
session's `verification_device_id`, `verification_passkey_id` or `verified_at`,
`clinic_app` has no `INSERT` on `identity_sessionrecord`, and the passkey guard
and column ACL keep `sign_count`/`last_used` resolver-only. A runtime-role
caller that fully controls the process can still record a passkey verification
through those two writers without a genuine signature; this residual is
irreducible without a WebAuthn verifier in the database (a resolver-held
challenge ledger is a separate decision, `b1-options.md`). Its
blast radius is bounded: the billing and intake SQL step-up gates accept only the
TOTP path, and the agent-approval gate accepts the passkey path only under
`Organization.passkey_step_up_enabled`, which is turned on only through a step-up
that is now itself TOTP-sound.

## Content-Security-Policy and the internal UI API

`ContentSecurityPolicyMiddleware` (`apps/core/middleware.py`) sets one strict
first-party policy on every response produced below WhiteNoise, including
tenant, CSRF and API refusals. Responses answered above it carry no policy:
static files served by WhiteNoise, the empty live-halt 503 and
SecurityMiddleware redirects.

```text
default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; worker-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'
```

There is no `'unsafe-inline'`, `'unsafe-eval'` or nonce: templates carry no
inline script, style, event handler or `javascript:` URL, and htmx runs with
`allowEval: false`, `includeIndicatorStyles: false` and `style` removed from
`attributesToSettle` (the `htmx-config` meta in `base.html`). `tests/core/test_csp.py` scans templates and static scripts
for those constructs, and every browser suite fails on a console CSP
violation (`tests/renewal/browser/conftest.py`, report `csp-console.json`).

The same meta turns the htmx history cache off (`historyCacheSize: 0`,
`refreshOnHistoryMiss: true`): a boosted or pushed navigation never copies page
HTML into `sessionStorage`, and Back reloads the page from the server instead of
restoring a snapshot. htmx applies only the first `htmx-config` meta, so the
shell renders it before every child block and drops the output of the
`workspace_refusal` hook that runs before the doctype. htmx still writes the
current path (`htmx-current-path-for-history`), which carries no PHI because
record selectors travel in POST bodies. `tests/infra/test_htmx_history.py`
checks rendered pages for that single configuration, that no child block can
pre-empt it and that only `base.html` loads htmx,
`tests/security/test_browser_storage.py` admits no other storage-touching
library, and the `patient-workspace` browser suite checks storage after tab
switches and after Back.

The policy is enforced by default. `CLINIC_CSP_REPORT_ONLY=true` switches to
`Content-Security-Policy-Report-Only` with the same policy as a synthetic-only
rollout and rollback lever; live data mode refuses it at startup. Per-route
extensions (`register_csp_extension`) may add exact `https`/`wss` origins to
`connect-src`, `img-src` or `media-src` only while their `is_active` check
passes. Teleconsult provider origins will register there from the provider
lifecycle registry once a provider is activated; until then no extension
exists.

The internal UI API lives under `/api/ui/v1/` (`apps/core/api/`). Its
contract is the committed `docs/api/ui-v1.yaml`, regenerated by
`uv run python manage.py spectacular --file docs/api/ui-v1.yaml` and checked
for drift by `tests/infra/test_openapi_drift.py`. Endpoints are POST-only JSON
with record identifiers in the body, Django session authentication plus the
`X-CSRFToken` header, and the same TOTP requirement for privileged roles as
the HTML views. Every refusal is `{code, message_key}`; unknown and foreign
records share the single `access_denied` body. Out-of-range input (agenda dates
outside 2000-01-01..2199-12-31, pages above 10000) is `invalid_input`, an
unexpected exception is a JSON `internal_error` 500, and any unpublished path
under `/api/ui/v1/` returns `not_found`. The 500 is logged on `django.request`
as the exception type, route name and traceback frame locations only: never
the exception message, its arguments, chained exceptions, locals or request
data.

The partner API lives under `/api/v1/` (`apps/interop/api/`), with the
committed contract `docs/api/external-v1.yaml` and the same drift test. It
bypasses the tenant middleware: a request's only authority is what
`interop_api_session` resolves from the SHA-256 digest of an OAuth 2.0
client-credentials bearer token (15 minutes), for an active client whose
approving administrator still holds organization authority. Client secrets and
tokens are stored as digests only. Patient-linked records are addressed by
opaque, organization-bound AES-SIV external ids, so unknown, foreign and forged
ids are one `404`, and no resource carries clinical narrative. Each client
spends a Redis token bucket per request (`429` with `Retry-After`; `503` when
the broker cannot decide) and every write needs an `Idempotency-Key`. Partner
webhooks are signed `Clinic-Signature: t=<ts>,v1=<HMAC-SHA256>` with a 300
second replay tolerance and are delivered only through the action outbox; no
URL, body or patient data reaches outbox rows, attempt logs, audit or logs.

## Patient representation authority

Guardian, curator and adult-delegate grants are retained in
`identity_patientdelegategrant`, separately from staff roles, service principals
and patient contact records. Runtime roles cannot insert, update or delete that
table or change a patient session's representation columns. Fixed
`SECURITY DEFINER` commands enforce evidence scope, authorized verification,
immutable purposes and operations, lifecycle revisions, revocation and expiry.
An unknown selector and a wrong-clinic selector receive the same denial.

The authenticated session identity is never rewritten. Its selected
representation is checked by `clinic_app.current_patient_authority` at every
use, including existing sessions after revocation. Every patient surface uses
the resulting enrollment and operation intersection. Confidential record
releases and questionnaires default to deny for delegates, and consent is
further limited to the exact verified purpose. An expired grant permits only a
pending renewal request or an explicit reset to the original identity; it
cannot restore clinical access. Selectors remain in POST bodies and transition
audits contain no document bytes, patient selectors or contact information.
EG-2 human review of legal authority and clinic confidentiality policy remains
required before live-data use.

## Audit ledger

`record_event` accepts a bounded semantic event and only five payload keys:
`http_method`, `http_status`, `object_verb`, `reason_code`, and `request_id`.
Sensitive clinical or identity fields are rejected rather than placed in the
ledger. Organization and actor are trusted context derived from
`app.current_tenant` and `app.current_user_id`; callers cannot supply a
different tenant to `audit_append`.

The content hash is versioned and domain-separated: SHA-256 covers the
`clinic-audit-v1` domain plus RFC 8785 canonical JSON. PostgreSQL serializes
each organization chain and hashes the content hash together with the previous
link. The ordinary append function requires valid tenant and actor GUCs. The
separate all-zero system chain is owner-only. Ordinary runtime code can select
only the tenant-filtered view; direct insert/update/delete/truncate privileges
are revoked, and triggers reject UPDATE, DELETE, and TRUNCATE even for relation
paths that reach the table. `verify_chain()` replays both semantic and link
hashes and emits payload-free failure evidence.

External anchoring, immutable off-database storage, and alert delivery are not
implemented. Treat chain verification as an integrity check inside the stated
database trust boundary, not as proof against a superuser.

## Secrets, encryption, and telemetry

- Django binds values on the server on the default, lock and machine
  connections. PostgreSQL receives placeholder SQL even for an idle backend's
  last statement. This does not enable named prepared statements or change
  transaction pooling (ADR-018).
- Run `make db-bootstrap` before deploying this configuration, run
  `make db-posture`, and recycle existing server sessions (including the lock
  pool). Role defaults take effect on **login**, not on `SET ROLE`. Repeat
  bootstrap and posture when provisioning a `clinic_agent_*` machine login;
  PostgreSQL does not inherit another role's configuration.
- Posture follows every membership edge of the app, owner and machine logins,
  including SET-only and ADMIN-only paths. It rejects reachable superusers,
  `CREATEROLE`, `REPLICATION`, `BYPASSRLS`, backend signaling, server file/program and
  monitoring roles, and delegated parameter `SET`/`ALTER SYSTEM`. The only
  bypass exception is the migration owner's path to the NOLOGIN
  `clinic_resolver`; the same resolver is forbidden from any runtime login.
- Posture enumerates **every row of `pg_database`**, including templates and
  databases with no app `CONNECT`. It authenticates the supplied runtime URL
  as `clinic_app` first. On that same selected endpoint, preserving TLS options,
  it then logs into **each** database as `clinic_posture` with the independent
  `CLINIC_POSTURE_PASSWORD`. It verifies both role identities and database
  name/OID. A missing credential, closed database, HBA rejection, denied
  catalog read, or wrong identity fails the gate. Use a direct single-cluster
  endpoint with database creation, role changes and ACL changes quiescent:
  separate read-only transactions do not form an atomic cluster snapshot.
- Every installed `pg_catalog` or extension-schema routine with an explicit
  ACL withholding `PUBLIC EXECUTE` is restricted. Original PostgreSQL and
  extension ACLs in `pg_init_privs` remain authoritative even if a new
  `PUBLIC` grant would otherwise remove the routine from the inventory.
  Actual extension member namespaces are included, not just `extnamespace`.
  The gate checks effective access through the whole family, including the
  **local** edge from the current database's owner to `pg_database_owner`.
  Runtime reachability of that owner role **itself** is forbidden, even
  without another grant. Database ownership and ownership of *any* namespace
  by a runtime-reachable role are checked in every target. Schema ownership
  is an independent forbidden DDL capability, not a PostgreSQL membership
  edge. Only the migration login may reach its intended owners. The scanner
  closes the primary runtime transaction and connection after capturing the
  authenticated endpoint, target inventory, configuration and login family,
  before opening the first inspector peer. The endpoint and identity checks
  remain in effect. No native routine or extension member has an exception.
- The application schema also hosts extensions: migration-owned application
  routines there are **not** exempt as a class. Every non-extension member
  in `clinic_app` is protected independently of extension placement, initial
  ACL and current PUBLIC access. Intended public extension routines still use
  the extension policy. Exceptions use the exact OID-derived `regprocedure`
  and `pg_get_function_identity_arguments(oid)`, owner and PG16 definition
  digest. `ops/db/routine-exceptions.tsv` separates maximum EXECUTE grantees
  from maximum grant-option grantees (`-` grants no delegation). A bare grant
  is not authority to delegate. No current exception permits a grant option.
  Private definer/migration helpers do not become staff or machine exceptions.
  Unknown executable overloads, widened ACLs, changed definitions, ambiguous
  policy rows, or exposure to an unintended runtime root fail closed.
- Ownership is an independent source of delegation. Revoking all ordinary
  privileges from both the owner and `PUBLIC` does not remove the owner's
  implicit grant options (PostgreSQL 16, §5.7). In every database, a runtime
  login or *any* role in its membership closure must not own a database,
  schema, relation (including tables and sequences), type or large object.
  Any runtime-reachable routine owner, in **any** namespace, requires the
  exact reviewed signature, identity arguments, owner and definition **and**
  authorization for the effective delegation. There are no such approvals
  in the current policy. Merely being an approved EXECUTE grantee never
  authorizes ownership. The scanner reads catalogs, not object contents.
- Each exception cites creation of the surviving object, last installation of
  its signature, and last definition. Audit these by observing the local OID
  and its full identity after **each committed migration** in a clean replay;
  renames are not new creations. The purpose distinguishes runtime callers,
  internal definers and administrative grants (including restore-only
  `clinic_super` on the exact `tenant_decrypt` overload). Never learn approval
  from the installation under inspection.
- The module-isolated handoff test runs the preceding populated migration
  rehearsal, closes its clone, keeps that lease idle during an independent
  fresh control, and sends the real Make/uv/verifier through the original
  15-second deadline on the same cluster. Trace only fixed stages, monotonic
  durations, backend counts/state/waits/transaction age/blocking, and process
  scheduling counters; never SQL, connection strings or input values.
  Before spawning, save the inherited `SIGCHLD` disposition, install `SIG_DFL`
  (including when the old setting appears to be default), and restore it on
  exit. The caller owns the only writer of a private lifeline pipe. If that
  writer closes, the launcher tears down the entire job. Admission, exit
  status and empty-domain confirmation are bytes; the caller receives no
  pidfd and never pins or signals a process. Losing a Python constructor
  result does not transfer or discard cleanup authority. Missing, incomplete
  or invalid status is not evidence of an empty tree.
  A fresh single-birth thread arms its final wait before creation. A lost
  spawn return is resolved only among that thread's own children in the
  unchanged process group; it never drains pytest's children. Admission
  failures revoke the writer and wake the owner before the wait. Close joins
  that same reap even after a birth-publication or terminal-read fault.
  On the **first** close, a one-shot synchronous exception in an owner-held
  operation still revokes the writer, joins the existing wait, and releases
  the owner's descriptors before the original exception propagates. The
  force deadline is sampled after revocation. An ambiguous terminal read
  is not replayed as proof of empty. Under exclusive `SIG_DFL` the birth
  thread consumes the direct child's status; with inherited `SIG_IGN` the
  kernel can auto-reap it. The common guarantee is **no waitable launcher
  remains**, not that Python consumed a status in both modes.
  **Not claimed:** a Python signal-handler exception delivered *between*
  statements, permanently stuck kernel work, or simultaneous loss of both
  cleanup owners. Close does not install a signal mask or swap signal
  handlers. Owner loss still closes the lifeline.
  Only a declared stoppable browser accepts `STOP`. Its isolated launcher
  requires Linux 6.9+ and probes actual pidfd process-group signal support
  before permitting application exec. A failure refuses by name: no numeric
  signal or silent hard-stop fallback. Bubblewrap keeps TERM ignored; the
  trusted application-side exec resets and unblocks it. A normal request
  signals the pinned original group once, with an absolute grace capped by
  the session deadline. Startup before the application's handler is installed
  is not a guarantee of a handled TERM. Lifeline EOF, owner loss or deadline
  forces the remaining owned family; force confirmation still has the separate
  five-second recovery bound. The application and its workers can drain
  before the monitor reports their status; monitor exit alone is not empty.
  With delegated cgroup v2, glibc creates the workload directly in an
  exclusively created cgroup (`POSIX_SPAWN_SETCGROUP`, `CLONE_INTO_CGROUP`).
  `setsid()` changes a session, not this membership. The launcher writes
  `cgroup.kill`, observes `populated 0`, and drains its own children through
  `ECHILD`. Before admission its independent ancestor already holds the same
  private directory and control FDs. On launcher SIGKILL or OOM that ancestor
  completes the same teardown and reports **launcher lost**, not success.
  When delegation is mandatory, its absence is a pre-admission error named
  `no-delegated-cgroup-v2`. Portable operation explicitly reports that name
  and reaps adopted descendants through authenticated child handles instead.
  **Residual without delegation:** if the launcher itself is killed while
  descendants remain, those descendants may survive. Owner death alone does
  not have that residual. The local certification gates require delegation.
  No signal, including signal 0, uses a numeric PID or PGID. Close the procfs
  sampling window before releasing ownership; database observations do not
  hold that window open. Observer teardown has a separate bounded budget,
  not an extension of the 15-second Make deadline. The trace locates observed
  waits, not the historical cause of an unmeasured stall.
- The orphan regression driver, Make/process probes, pooling helpers and
  bounded renewal commands use handle-bound deadlines as well. The KEK
  static gate (`python -m ops.testing.kek_signal_audit`) derives its Python,
  shell and Make source census from the paths the KEK lane's own commits
  changed, the fixed range from the lane base to the reviewed lane tip, read
  at the audited revision; a working-tree run adds pending changes, renames
  and new, non-ignored files. Lanes merged later are outside this census. A
  lane file renamed, moved or deleted after that tip fails the audit instead
  of leaving the census silently.
  It rejects numeric signal APIs, unresolved process signal methods and
  implicit `subprocess` signalling, including the untimed communication-error
  path. This is lint on exact Git blobs, not a proof of native confinement.
  Native setup runs in a separate, non-importable executable. The test-facing
  client exposes no native object. A protected pytest, renewal/CI or client
  process arms the strict native guard before its protected entry point loads;
  importing a neutral utility or an ordinary perf workload does not arm it.
  The guard refuses first-party imports of `ctypes`, `_ctypes`, `cffi` and
  `_cffi_backend`, and the enumerated `ctypes` resolution/data events. The
  original refusal guard is separate. This is a **tripwire, not a sandbox**:
  it does not mediate the cffi backend, already-resolved native callables,
  built-in `os`/`signal` operations, or exec'd helpers. Real fork/spawn
  shared-memory proofs run as fixed, contained workloads returning typed facts
  only. They do not receive a native grant in their pytest owner.
  The locked psycopg binary provider's optional system-library finder is
  not a permission to load native code. In an owner started without any FFI
  module, that exact dependency import receives a deny-only namespace: it
  has no finder, cannot resolve a symbol, and is never entered in `sys.modules`.
  Unrecognized dependency bytes do not receive it. Renewal's fixed serving-role
  query runs separately, so provisioning imports no database driver into the
  owner. No loader or symbol lookup is exempted from the audit hook.
  The prior recommendation to require “pytest has no children” was wrong.
  Prove the complete **owned** family is no longer live or waitable and
  no unrelated child is reaped: pin its actual direct recovery ancestor, inner
  supervisor, live members and cgroup generation, require hangup after teardown,
  targeted `ECHILD`, protocol and independent writer EOF, and preserve the
  live and held-zombie foreign sentinels. Under inherited auto-reap or a
  competing waiter, this shows no longer waitable, not who reaped it.
  This claim is about reviewed KEK code, trusted boot/CPython and a private
  non-escaping delegated job. It does not claim containment of hostile same-UID
  tests or native extensions, every process on the host, external service
  leases, survival after simultaneous loss of both cleanup owners, or an
  unconditional teardown deadline during a kernel stall.
- Give the inspector `CONNECT` on restricted databases; do not grant runtime
  logins extra access for the check. On a stock PG16 cluster even a superuser
  cannot connect to `template0` while `datallowconn` is false. With an explicit
  inspection credential, administrative bootstrap revokes `PUBLIC` access,
  checks the owner and remaining `CONNECT` grants, then allows connections in
  the same transaction. The read-only verifier never changes a database to
  make itself pass. If site policy requires `template0` closed, coordinate an
  operator-managed audit window and restore the setting afterwards; while it
  is closed, this all-database attestation is unavailable. Keep the inspector's
  credential out of application environments and repeat for each runtime/lock cluster.
- The bootstrap disables parameter logging for sampled statements and errors.
  PostgreSQL 16 allows any login to override `log_parameter_max_length_on_error`
  in its own session. The second control is `log_error_verbosity=terse`,
  which the runtime cannot change; it omits error detail and context from
  stderr/syslog. `db-posture` rejects CSV and JSON destinations, which write
  those fields independently of verbosity. This covers core statement,
  duration, sampling and bind-error reporting, not an untrusted superuser,
  extension, proxy logger, or SQL function explicitly logging its arguments.
- Copy `.env.example` only as a schema for local variables. Replace every
  placeholder locally; never commit `.env`, database URLs, credentials,
  session keys, OTP seeds, tokens, patient identifiers, or clinical data.
- Production settings require an explicit Django secret key. Sentry is inert
  without a DSN and is configured with PII and local-variable capture disabled.
- The Terraform skeleton requests encrypted RDS storage and provider-managed
  master-password rotation, but it has not been applied. TLS termination,
  application-field encryption, KMS policy, key rotation, and restoration are
  deployment-specific hooks requiring an approved production runbook.
- Use synthetic, non-identifying values in tests and evidence. Audit payloads
  are metadata, not a place for PHI.

## Dependency provenance and security readiness

- `make ci`, hosted CI, renewal CI and F2 run the local package audit through
  `python -m ops.testing.ci_python_workload pip_audit --local`. An accepted
  vulnerability needs a documented exception with an expiry date in this file.
  No `frontend/` island exists, so there is no npm audit yet.
- The owner approved **pillow 13.0.0** only on 2026-12-26 for CVE-2026-137940
  (GHSA-rr9w-vmjp-9cg9). The exception expires at **2027-01-09T00:00:00Z**.
  Uploaded images are untrusted, but the application never uses the affected
  ImageMath operations. `tests/infra/test_pillow_audit.py` checks this in
  `test_application_never_imports_imagemath`. The finding stays visible; no
  other finding is accepted.
  On update to 13.1.0, refresh the lock and SBOM, delete
  `ops/testing/pillow_audit.py` and `tests/infra/test_pillow_audit.py`, remove
  the special import and branch in `ci_python_workload.py`, restore `pip_audit`
  to `MODULES` and delete this exception paragraph.
- The CycloneDX runtime SBOM
  ([docs/releases/sbom/clinic-os-runtime.cdx.json](releases/sbom/clinic-os-runtime.cdx.json))
  is generated from `uv.lock` by `python -m ops.release.sbom write`;
  `tests/infra/test_sbom.py` fails when the locked runtime closure drifts from
  it. Each release record cites the SBOM's SHA-256.
- The `secret-scan` pre-commit hook (`ops/testing/secret_scan.py`) refuses
  private keys, provider tokens, credentialed connection URLs, OTP
  provisioning URIs, JWTs, `.env` files and Terraform state or variables. A
  synthetic fixture that must look like a credential is listed with a reason
  in `ops/testing/secret-scan-allowlist.txt`.
- Each threat model's mitigation table has a Tests column; its first
  non-browser id is the mitigation's designated proof. A mitigation is
  covered only by execution evidence: `python -m
  ops.testing.threat_model_coverage report --junit <pytest junit.xml>
  --output threat-coverage.json` requires a mapped non-browser test to have
  passed and none to have failed, never counts skipped or not-run tests, and
  refuses to run without JUnit. `tests/infra/test_threat_model_coverage.py`
  runs every designated proof and applies that verdict; `inventory` only
  checks the mapping. Text after `**Gap:**` in a mitigation is a known
  missing control (state `gap`); text after `**Unproved:**` is a clause no
  mapped test proves (state `partial`). Neither counts as covered, every
  report lists them, and `report` exits 0 only when all rows are covered.
  Today: all 98 covered, 0 partial, 0 gap. The patient access log lists
  each delegate read (grant, record type, time) next to break-glass reads
  (DG-R1), and the shipped scribe-capture script's 60 s capture-time cap also
  runs outside the browser, under the Node runtime of the locked `playwright`
  wheel (SM-I1).
- `ops/testing/sentinel_scan.py` is the shared PHI-sentinel scanner. It
  checks emitted logs, URLs, SSE frames, push payloads, artifact trees and
  every text, JSON and bytea column (audit and outbox rows included) for
  injected synthetic sentinels; `tests/security/test_sentinel_sinks.py` drives
  it through real requests. The renewal runner applies it to every browser
  suite (`ops/testing/sentinel_runtime.py`): it records the suite's broker
  frames and browser request URLs, sends fresh sentinels through the live
  server after the suite, then scans the logs, URLs, frames, database and
  artifacts, and fails the suite on any finding (`sentinel-runtime.json`).
  No push sender exists, so push is not applicable.
- [security/assessment-scope.md](security/assessment-scope.md) is the scope
  package for an independent assessment. No assessment has been performed,
  and EG-12 stays open until the owner accepts one.

## Synthetic recovery and live-data gate

`make restore-rehearsal` transports only the reviewed table/sequence manifest
between two task-owned PostgreSQL 16.14 containers. It verifies the archive
hash and TOC before target mutation, migrates the target first, restores no
framework/session/migration state, and compares restored domain rows and
posture read-only. `clinic_super` is confined to exact task database creation
and data transport; source and target PostgreSQL clients run inside their own
containers. The rehearsal executes no restored bootstrap, provisioning,
password, login, TOTP, helper, browser, or runner action. It restores the
attachment objects from a backup copy and the tenant KEK from a separate
escrow, and refuses before touching the target when either is missing or the
escrow no longer opens the live keys.

This is not an encrypted backup, provider PITR or recovery approval; its
measured RPO/RTO are synthetic L1 figures, not service commitments.
Live data is prohibited until every item in
[LIVE-DATA-GATE.md](compliance/LIVE-DATA-GATE.md) is independently approved.

## Incident response

Report suspected tenant leakage, credential exposure, authentication bypass,
OTP compromise, audit-chain failure, or unexpected database-role drift to the
maintainers immediately through the private incident channel. Maintainers must
acknowledge and triage a report within **three business days**; active exposure
or patient-safety risk requires immediate containment rather than waiting for
that service target.

Containment priorities are: preserve evidence without copying PHI into tickets,
disable affected credentials or traffic, capture current role/policy/function
posture, verify the relevant audit chains, and identify the earliest trusted
restore point. Rotation and recovery actions require the authorized provider
or deployment runbook; do not improvise destructive database commands. Record
the timeline, scope, decisions, and follow-up tests in a restricted incident
record.

## ADR index

The Clinic Ops successor plan records its security-relevant decisions as ADRs
and its new attack surfaces as STRIDE threat models with Mermaid data-flow
diagrams. Both describe planned controls. Nothing in them changes the
synthetic-only boundary above, and none of them clears an item in
LIVE-DATA-GATE.md. The full ADR list is in
[ARCHITECTURE.md](ARCHITECTURE.md#adr-index).

Security-relevant decisions:

| ADR | Decision |
| --- | --- |
| [ADR-003](adr/ADR-003-authorization-permission-bundles.md) | One permission-bundle model, enforced in services and RLS |
| [ADR-006](adr/ADR-006-ai-gateway-routing.md) | AI gateway with egress allowlist, budgets, kill switches and no cross-jurisdiction fallback |
| [ADR-008](adr/ADR-008-workflows-and-approval-binding.md) | Approvals bound to an RFC 8785 + SHA-256 digest, revalidated at execution |
| [ADR-010](adr/ADR-010-prescription-signature-trust.md) | Exact-bytes approval and independent verification of qualified signatures |
| [ADR-014](adr/ADR-014-observability-redaction.md) | Allowlist redaction; clinical content never exported |
| [ADR-015](adr/ADR-015-isolation-encryption-search.md) | FORCE RLS, envelope encryption, blind indexes, no plaintext duplicates |
| [ADR-016](adr/ADR-016-recovery-with-key-escrow.md) | Restore fails when keys or objects are missing |
| [ADR-019](adr/ADR-019-service-principals.md) | `clinic_agent` NOBYPASSRLS login; principals never impersonate clinicians |

Threat models (mitigation ids map to todo numbers, and each table's Tests
column maps them to the tests that prove them):

| Surface | Threat model |
| --- | --- |
| Realtime event channel | [threat-models/realtime.md](threat-models/realtime.md) |
| Scribe audio capture and media storage | [threat-models/scribe-media.md](threat-models/scribe-media.md) |
| AI gateway | [threat-models/ai-gateway.md](threat-models/ai-gateway.md) |
| Agents, proposals and approvals | [threat-models/agents.md](threat-models/agents.md) |
| Guardian and delegate access | [threat-models/delegates.md](threat-models/delegates.md) |
| Payments, journal and fiscal documents | [threat-models/payments.md](threat-models/payments.md) |
| Import, export and external API | [threat-models/import-export.md](threat-models/import-export.md) |
| Support access, break-glass and enterprise identity | [threat-models/support-access.md](threat-models/support-access.md) |

Source anchors: [database bootstrap](../ops/db/bootstrap.sql),
[RLS policy builder](../apps/tenancy/rls.py),
[resolver migration](../apps/tenancy/migrations/0002_rls_and_resolvers.py),
[authentication backend](../apps/identity/auth_backends.py),
[step-up policy](../apps/identity/stepup.py),
[canonical audit content](../apps/audit/canonical.py), and
[append migration](../apps/audit/migrations/0002_audit_append.py).
