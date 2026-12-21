# Identity and authorization

`UserClinicRole` remains the sole staff membership authority. Never infer
clinical authority from Django flags, a professional registration, a care-team
row, or a caller-supplied actor. Offboarding revokes membership; it never deletes
a user (`UserClinicRole.user` retains its legacy CASCADE relationship).

## Permission bundles v1

`permissions.PERMISSIONS` is the closed action vocabulary. `BUNDLES_V1` is an
immutable mapping of stored staff roles to immutable permission sets, following
ADR-003 and the successor RP matrix. Released versions are immutable; a change
requires a new bundle version and migration, not editing v1 SQL in place.

- Nurse and allied-professional defaults are observation/task scope, not SOAP
  narrative or prescribing rights. Their registrations remain profession-specific.
- Scheduler uses the reception bundle; clinic_admin uses clinic_manager; owner
  uses org_admin. These aliases describe **new permission checks**, not a rewrite
  of the legacy service contracts.
- Administrative roles have no default clinical narrative permission.
- `appointment.*_own` is authority only over the actor's agenda/care-team slots;
  consumers must filter the practitioner/slot. It is not `appointment.book`.
- Read, billing-minimum read, route, request, propose and approve are distinct
  actions. Consumers must not treat one as another.
- Restricted notes have a minimal EHR-scoped explicit grant (see
  `apps/ehr/README.md`). Non-author readers need an active note grant in
  addition to current clinical/care authority; grants never add draft access.
  No v1 staff bundle supplies `restricted.read`. A general identity
  positive-grant framework remains future work.
- Patient/delegate, support and service-principal RP cells are **not staff
  bundles**. Their separate grant boundaries belong to todos 19, 65 and 7.
- Break-glass permissions permit requesting a grant, never accessing a chart.

`current_context.require_permission(permission, *, clinic_id,
patient_enrollment_id=None)` returns the current GUC-bound actor or raises
`CurrentActorError` without reflecting selectors. It delegates every decision to
`clinic_app.has_permission(text, uuid, uuid)`. The resolver is fixed SQL,
SECURITY DEFINER, owned by clinic_resolver, revoked from PUBLIC, and pinned to
`pg_catalog,clinic_app,pg_temp`. It reads current membership, active-user state,
exact clinic/organization, active removals and subject scope on every call.
There is no authorization cache. READ COMMITTED observes a committed revocation
at the next statement, including inside an existing request transaction.

`require_current_actor_org_admin(organization_id, roles)` keeps todo 9's
organization-wide coverage requirement. Each clinic needs either a caller-allowed
legacy assignment or a canonical `org_admin` assignment that passes
`require_permission("staff.organization", clinic_id=...)`. Canonical assignments
never bypass remove-only grants, even when `org_admin` appears in `roles`.
A single clinic's assignment, an empty role contract, an empty organization or
a foreign organization cannot authorize an organization-wide operation. Legacy
clinic settings still require their existing exact-clinic roles and TOTP; this
helper does not migrate or bypass those domain guards.

Clinical actions additionally require a current, regular, synthetic professional
registration matching clinic UF and the exact canonical clinical role. They also
require an enrollment in that clinic and either a current care-team membership
for that role or an open encounter assigned to the physician. An unknown or
wrong-clinic enrollment is indistinguishable. Permission eligibility does not
replace domain-level author restrictions, class eligibility, release policy,
approval or recent step-up; prescribing continues to use per-attempt physician
verification. No real council verification or provider activation is introduced.

## Scope records and database posture

- `RoleGrant` is a clinic-and-role subtraction, never a membership or positive
  grant. A database CHECK permits only `effect=remove`, version 1; a second CHECK
  confines its permission to that role's frozen bundle. Half-open validity is
  `[valid_from, valid_to)`, with a nullable upper bound. Rows are immutable.
  Multiple canonical roles compose by union after each role's own removals.
- `CareTeamMembership` binds clinic, enrollment, user and clinical role with the
  same half-open validity convention. It cannot create a staff membership.
- `ProfessionalRegistration` stores council as bounded data (CRM, COREN, CRP,
  CREFITO and other allied councils), encrypted number and specialty, UF, role,
  reused PhysicianProfile status vocabulary, and a bounded validity window.
  An optional legacy PhysicianProfile link must match organization/user/UF and
  is revalidated for current synthetic registry status on use. It does not
  replace or mutate PhysicianEvidence or the signing verification workflow.

These are owner-provisioned authority records, like existing PhysicianProfile.
`scope_provisioning` supplies keyword-only `narrow_role`, `assign_care_team`,
`register_professional`, `revoke_care_team` and `revoke_professional` services.
They require the clinic_owner database connection plus a current exact-clinic
`staff.organization` permission. Call them inside the owner lifecycle's bound
operator context, after its authentication/step-up boundary; they are not web
handlers. Each transition appends a registered metadata-only audit event in the
same transaction. Revocation retries serialize and do not append duplicate events;
a failed audit rolls back the scope change. No runtime provisioning UI is added.
The runtime has SELECT only, no column writes. RLS allows a member to read their
own scope, or an exact-clinic staff administrator to inspect scope. Even an org
administrator needs the explicit clinic assignment. Composite foreign keys reject
cross-clinic/organization links. The database forbids deletes and identity changes;
care/professional records permit only irreversible `revoked_at` transitions.

## Legacy compatibility and migrations

No legacy role guard is replaced: none has identical full semantics to the RP
boundary (for example, legacy owners book, whereas the org-admin default is
agenda read-only). `tests/identity/legacy_guards.json` is a reviewed authorization
census, not a list of calls to one role helper. Its AST discovery includes
scope/access functions, membership predicates, SQL resolver calls, denial
branches, decorators, mixins, current-actor checks and tenant boundaries.
The parity suite rejects unclassified candidates and inventory drift. Each
candidate names executable probes, explicitly delegates to probed guards, or
has a reviewed non-staff/infrastructure/presentation/state-only classification.
New permission-bundle boundaries remain covered by their dedicated tests.

The `legacy_*boundaries.py` adapters call real Python boundaries and PostgreSQL
resolvers for owner, physician, receptionist and clinic_admin, using valid and
foreign/missing subjects, unauthenticated requests, stale verification and
revoked/unassigned scope as appropriate. Every named Python probe must actually
enter its target callable; role-tuple inference cannot satisfy the test.
Positive fixtures contain real records, memberships, confirmed devices and
synthetic provider results. Savepoint rollback isolates each decision. Only the
verification clock and asynchronous transport handoff are controlled; authority
is never mocked. Denial-only helpers are paired with successful service probes.
Existing services retain their assignment, step-up, audit and RLS contracts
until their owning feature migrates them.

Migration `0013_permission_bundles`, after `0012_queue_quotas`, is additive, with table creation, default-DML revocation and
FORCE RLS in one DDL transaction. Protected columns are bytea from creation;
there is no plaintext conversion, backfill or plaintext rollback. Existing
protected-field conversion migrations remain non-atomic and irreversible.
Reversing this additive migration removes only the new tables/helper; role
values already stored in UserClinicRole are not rewritten. Once new authority
history exists, use an additive forward correction rather than dropping it.

## Service principals (ADR-019, task 7)

Todo 43 adds an explicitly provisioned v3 `retention` principal with only
`retention.execute`. `register_retention_principal` uses the authenticated
owner lifecycle; it never changes an existing v1 identity or grant.
Its fixed resolvers expose purge metadata and commands, never clinical content.
The synthetic retention configuration is seven days, dry-run enabled, with a
35-day simulated backup-expiry horizon; live terms remain BLOCKED-ON-EG.

`ServicePrincipal` is a machine identity, never a UserClinicRole or a clinician.
Its organization, exact clinic, machine slug name/purpose, database login and
version are immutable; only `active=True -> False` is allowed. `db_identity` is
unique across organizations: sharing a credential between caller-selectable
principals would defeat the boundary. The initial login is `clinic_agent`;
separate owner-provisioned `clinic_agent_*` logins can inherit that role's narrow
privileges, never staff/resolver privileges. Bootstrap creates no such child
logins and supplies no default machine password.

`service_principals` exposes keyword-only `register_principal`, `grant_principal`,
`revoke_principal` and `revoke_principal_grant`. Like `scope_provisioning`, these
require an authenticated owner lifecycle transaction and the current operator's
exact-clinic `staff.organization` permission. Every transition records a fixed
metadata-only audit event atomically; revocation retries do not duplicate events.
Names/purposes are machine slugs, not personal names or free-text instructions.
Neither clinic_app nor clinic_agent can read or write the underlying authority
tables. Resolver-owned fixed functions expose only the authorization decision.

`service_principal_context(*, principal_id, clinic_id)` owns an outermost
transaction on `DATABASES['agent']`; consumers explicitly use `.using('agent')`.
It verifies `session_user == db_identity`, an active registration and active
exact-clinic grant before setting `app.current_principal` and
`app.current_tenant`. It never sets `app.current_user_id`. Nesting, mixed
staff/patient context and repeatable-read snapshots are refused. The
`clinic_app.principal_has(permission, clinic)` RLS helper checks the stored
identity and active grants for every row it guards. It and `principal_scope`
are VOLATILE, like staff `has_permission`, so each call takes a fresh READ
COMMITTED snapshot: a committed revocation stops the next row of an open
cursor or a running statement, not only the next statement. All four context
GUCs are cleared on exit. Staff guards reject an active machine context and
non-staff database roles even when a physician GUC has been forged.

V1 grants intentionally permit only `appointment.read`, with `subject_scope`
exactly `clinic`. Availability is the sole initial table exposed, under an
agent-only restrictive policy in addition to the unchanged tenant policy.
Clinical, financial, staff-management and wildcard grants are not supported;
future domains must add reviewed grant versions, explicit `AGENT_GRANTS` and
RLS, not silently reinterpret a v1 scope. Audit/key tables have no agent SELECT.

Follow-up when widening the v1 grant CHECK: today `principal_scope` and
`principal_has` read the same principal row and the same `appointment.read`
grant, so a fresh snapshot in either one enforces revocation, and one gate
turned STABLE is caught only by its definition and posture pins. If the CHECK
ever allows a permission other than `appointment.read`, add a revocation test
that revokes that non-read grant while `appointment.read` stays live: only
`principal_has`'s own snapshot can refuse it.
Machine action approvals and execution receipts remain owned by the later
action gateway, not a fabricated human outbox actor.

Migration `0014_service_principals` is additive and installs FORCE RLS, exact
ACLs, immutable history triggers and composite organization foreign keys in
one DDL transaction. Rehearsal reversal is for an empty synthetic database;
after authority history exists, retain the tables and use forward corrections.

## Saved views (todo 13)

`SavedView` stores one user's saved workspace view: a destination slug plus at
most four slug parameters (`apps.identity.saved_views`). Parameters are never
free text, so a saved view cannot carry patient data; `apps.core.saved_views`
decides which destinations and values the workspace offers (today the agenda
day/week view, reopened at the clinic-local date). Migration `0015_saved_views`
creates the table with FORCE RLS: a row is visible and writable only for
`app.current_user_id`, in `app.current_tenant`, while the user still holds a
role in the row's clinic. The runtime role has SELECT and INSERT plus UPDATE of
`archived_at` only; a transition trigger admits only active-to-archived writes,
refusing resurrection, rewrites and deletes. Creation and archival append
`identity.saved_view.created` / `identity.saved_view.archived` metadata-only
audit events in the same transaction; failed audit rolls back the write.
`list_saved_views`, `save_view` and
`archive_saved_view` are keyword-only with an explicit `clinic_id`; unknown,
foreign and other users' views share one `SavedViewError`. Reversing the
migration drops the policy and table; it holds no clinical data.

## Passkeys (todo 16)

`Passkey` is an organization-scoped, current-user-owned public credential.
Credential IDs, COSE public keys, uint32 counters and closed transport values
are retained; private keys never reach the server. Nicknames are encrypted
from creation. Removal is irreversible; deletion and truncation are forbidden.
The discoverable user handle is organization UUID bytes followed by user UUID
bytes, allowing independent registrations in multiple organizations.

The four `/auth/passkey/{register,assert}/{begin,finish}/` endpoints are
CSRF-protected POST ceremonies. Registration requires fresh persisted enrollment
authority. Recent primary authentication suffices for nonprivileged staff;
privileged staff always need a fresh actual factor (TOTP, or an already
registered passkey once their organization enables passkey substitution), so a
privileged account's password-only session cannot enroll the passkey that
replaces its TOTP (0061). The gate reads current roles only: a passkey enrolled
while nonprivileged is not retired by a later promotion.
`/account/passkeys/` lists only own current-organization
history, with native body-only removal and organization policy POST forms.

Assertion endpoints are narrow sessionless authentication entrypoints, not
general tenant bypasses. A resolver selects active stored organization/user
scope, never posted tenant claims. Verification checks real signed bytes, exact
challenge, RP ID, origin and required user verification. Only a valid signature
can attribute a counter regression; positive counters must increase, while
legitimate zero-counter devices still need a fresh single-use server challenge.
The pinned `webauthn` runtime dependency supplies registration and signed
assertion verification, credential parsing and browser option serialization at
these boundaries.

Challenges live in database-backed server sessions for at most 300 seconds.
Finish locks and consumes the persisted challenge, including expired, malformed
and denied attempts; browser options carry it only in transient memory.
Assertions rotate and inventory the session, binding the exact credential.
Sensitive boundaries recheck credential, account, membership, session and the
current default-off `Organization.passkey_step_up_enabled` policy. Removal
rejects bound sessions on their next request; recovery, reset and final
offboarding retire old passkeys too.

`CLINIC_WEBAUTHN_RP_ID` configures the RP ID per environment.
`CLINIC_WEBAUTHN_ORIGIN` supplies the exact origin; live mode requires HTTPS.
Only synthetic loopback serving may bind its ephemeral origin at begin.
Registration requests no attestation, a resident platform credential and user
verification. Credential material never enters audit payloads. TOTP remains
the native unsupported-device/no-JavaScript fallback. Real device and other
live/provider evidence remain external-gate work, not synthetic acceptance.

## In-database TOTP verification boundary (0050)

The TOTP secret is resolver-owned and unreadable by the runtime or owner roles:
it lives in `identity_totpsecret` (owner `clinic_resolver`, FORCE RLS, no
`clinic_app`/`clinic_owner` `SELECT`; the owner holds only `INSERT`/`TRUNCATE`
for provisioning and test teardown), and `otp_totp_totpdevice.key` is cleared.
`identity_totp_verify(device, code)` is the single `clinic_resolver` SECURITY
DEFINER that checks the RFC 6238 code with pgcrypto against that secret,
reproducing django-otp (step, drift window, ThrottlingMixin backoff). It is the
only writer of the device's `last_t`, `last_used_at`, `drift`, throttling
columns and `confirmed`, refuses a replayed time step (`last_t` monotonicity),
refuses another user's device, and refuses an inactive account except for the
device of its own pending staff invitation (confirmation precedes activation).
A device-table guard trigger (`identity_totp_device_boundary`) refuses every
other role's change to those columns and any code-less confirmed insert;
deleting a device stays allowed (it removes an authenticator, it cannot forge a
use) and the foreign key cascades to the hidden secret. `identity_totp_enroll()`
generates the seed inside the resolver; the staff-invitation writer stores the
seed it receives in the hidden table and clears `key`. A provisioning secret is
returned only for the enrolling user's own unconfirmed device, for its QR (again
on re-render, and on invitation resume through
`identity_invitation_device_secret`), never once the device is confirmed.
`identity_session_verify` now stamps a session only inside the transaction in
which `identity_totp_verify` accepted a genuine code for that device, and it
consumes that acceptance (`identity_totpsecret.verified_xact`): one code
verifies one session, and a real user's fresh use can never verify a session
registered on another connection. The SQL step-up consumers (ai agent
approvals, billing finance sessions, intake merge authority) can therefore no
longer be driven by a forged device write or by a borrowed genuine one.
`apps.identity.otp.verify_totp_code` / `start_enrollment` are the Python
adapters; login, step-up, enrollment, invitation acceptance and the owner CLI
verify through them instead of django-otp's Python `verify_token`.

Passkey step-up stays Python-verified: pgcrypto cannot verify a WebAuthn
ECDSA/EdDSA assertion, so `identity_passkey_use`/`identity_session_verify_passkey`
trust that `passkey_authentication.verify_assertion` checked the signature (and
the guarded passkey registration insert trusts the attestation check). The
verification row itself is not forgeable: `identity_session_change_guard`
refuses any non-resolver change to a session's `verification_device_id`,
`verification_passkey_id` or `verified_at`, `clinic_app` has no `INSERT` on
`identity_sessionrecord`, and `identity_passkey_guard` plus the column ACL keep
`sign_count`/`last_used` resolver-only (pinned by
`test_runtime_cannot_write_a_session_or_passkey_verification_row`). That
residual is irreducible without a WebAuthn verifier in the database (a
resolver-held challenge ledger is a separate decision); its reach is bounded
because billing and intake accept only the TOTP path and the ai gate accepts the
passkey path only under `Organization.passkey_step_up_enabled`, enabled solely
through a now-TOTP-sound step-up. See `docs/SECURITY.md`.

Migration 0050 is reversible without loss. The forward pass refuses a non-hex
`key` before anything moves, copies each seed into the store and clears `key`;
the reverse writes every seed back into `key` as `clinic_resolver` before it
drops the store, verifier and guard. Rolling back therefore returns exactly to
the pre-0050 posture (the runtime role can read the seed again) and never
strands a user. Irreversibility was rejected: identity migration tests and
rollback rehearsals migrate past 0050 on populated databases, and a reverse that
dropped the seeds would lock every TOTP user out of code that verifies in Python.

## Enterprise identity and the staff-context fence (0051)

SSO, SCIM, break-glass, support access and unit governance live in the ten
tables of `apps/identity/enterprise_contract.py`, each FORCE RLS with
resolver-owned SECURITY DEFINER authority. Only the deterministic synthetic
OIDC/SCIM fixture is runnable (`CLINIC_ENTERPRISE_SYNTHETIC` in synthetic data
mode); real IdP and SCIM legs stay behind the provider lifecycle. SCIM is
bearer-only under `/scim/v2/` (`apps/identity/scim_paths.py`): opaque
server-generated UUID4 resource ids are the only path selectors (Root decision,
2026-10-23); filters, names and every other selector travel in POST bodies.

IdP claims never grant a role: only an organization administrator's approved
group mapping does, and SSO never stamps OTP freshness. Break-glass needs a
current clinician, a non-blank reason, an enrollment or encounter scope and an
expiry of at most four hours; it notifies the clinic manager, writes a
patient-visible access-log entry and opens a mandatory review task. Support
access is approved by the customer administrator, masked and never writes
clinical rows. `/support/diagnostics/` (GET form, POST body selectors) renders
the masked snapshot: provider capability states plus the aggregates of
`enterprise_support_overview(grant, clinic, session_hash)` (migration 0052), a
SECURITY DEFINER resolver that re-runs `enterprise_support_scope` and also
requires the grant installed in `app.current_support_grant`. It returns only
closed labels, counts and oldest timestamps for outbox operations, work tasks,
units and active staff by role; no identifier, name, payload or error text.
Every refusal renders the same 403 page. Every governance action needs organization administration in
every unit; a unit-scoped administrator who opens the governance page sees an
explanation and no organization data.

SCIM, pre-auth SSO and support diagnostics set a tenant for envelope
encryption, so 0051 narrows every other policy that applies to `clinic_app`
(PUBLIC or `clinic_app` itself) with `enterprise_staff_context()`, which is
false for `clinic_app` while any of those GUCs is set. Owner-only setup policies
and the machine principal's reviewed gates are never touched: under those roles
the fence is constantly true. The fence keeps each expression's meaning (an
ALL/UPDATE policy without WITH CHECK is checked with its USING; an absent
expression grants nothing when permissive and restricts nothing when
restrictive). Its statements are static, built from the reviewed rows in
`migrations/_enterprise_fence_policies.py`, so the clock census decodes every
one, and the forward refuses to finish while any applicable policy is unfenced.
0051 therefore depends on every app's leaf, and a migration that creates a
`clinic_app` policy after it must carry the fence itself:
`tests/identity/test_enterprise_migration.py` and
`tests/infra/test_schema_policy.py` fail otherwise.

Because nothing may follow it, 0051 also applies the interop rules for the
relations it creates: import rollback activity v2
(`apps/interop/migrations/_import_activity_v2_sql.py`) counts its break-glass
grants as use of an imported enrollment, and organization export v3
(`apps/interop/migrations/_export_v3_sql.py`, `docs/api/export-v3.md`)
classifies its ten relations. Export v4
(`apps/interop/migrations/_export_v4_sql.py`, `docs/api/export-v4.md`) adds
todo 68's RNDS submission log, which precedes 0051 but extends v3's relation
set, so 0051 applies it too.

Migration 0051 reverses only while every enterprise table is empty; populated
authority history rolls back by restore. An unused install's reverse restores
the prior coordination workflow guard, audit append, import rollback check and
export reader, strips the fence and
removes every object and grant it added. Rollback tests that cross it (0050's
TOTP reverse, analytics, subscriptions, care plans, inventory, teleconsult)
therefore return to identical functions, triggers and grants, with policy
expressions re-parsed to the same meaning, and re-apply 0051 byte for byte.
