# Billing

Task 37 provides scoped invoice services, not a payment provider or billing UI.
`create_invoice` binds the current organization, an authorized clinic and its
patient enrollment, with optional matching appointment/encounter IDs. Clinical
content is never read or copied. Financial inputs are positive integer BRL
centavos (up to PostgreSQL bigint); floats, Decimal values, zero, negatives and
other currencies are rejected rather than rounded.

Every creation names its operation with a caller-supplied `idempotency_key`
that is unique per organization in the database, so replaying one submission
returns the charge it already created instead of opening a second one. The
stored `create_fingerprint` covers the clinic, patient and exact BRL terms:
reusing a key for different terms raises `BillingIdempotencyConflictError`
rather than resolving to the first charge, and two intentionally identical
charges remain possible under their own keys. Neither column is updatable by
the runtime or resolver role.

The existing owner, clinic_admin and receptionist assignments authorize billing
within their exact clinic. Physicians have no billing authority by that role
alone. FORCE RLS and runtime grants enforce this independently of the services.

Draft edits use expected revisions and retain database-generated snapshots.
`issue_invoice` freezes amount, currency, reference and scope. Charges progress
from draft to open, then paid or cancelled; paid charges cannot be cancelled.
`release_invoice` separately makes an issued charge and its eventual receipt
available to its patient. New patient invitations include the `billing` operation;
previous grants/sessions are not upgraded. `patient_charges` revalidates the live
session and returns only its own released financial projection, with no clinical,
internal settlement or staff fields. Direct patient table reads return no rows.

`confirm_settlement` is an explicit billing-staff attestation of an independently
confirmed **manual** settlement, identified by an opaque evidence UUID. It is not
a provider callback handler and must not be used to infer payment from charge
creation, an unchecked webhook or synthetic adapter success. The database checks
exact issued terms, locks the invoice, retains the confirmation actor/time and
creates one immutable receipt in the same transaction. Exact retries return the
same receipt. Real provider authentication/reconciliation remains unavailable
under task 6 and belongs to task 39. No provider or live readiness is claimed.

The Charges screen names its single manual attestation per invoice with a
server-derived UUID. It does not collect a terminal NSU or receipt text.
Keep external evidence with the invoice reference outside Clinic Ops. This
does not classify a cash drawer or card rail, or change legacy journal posting.

Task 38 adds `apps.billing.pix.prepare_pix_charge` and `complete_pix_charge`.
Both require current exact-clinic billing authority. The task-6 PIX record selects
no provider: Asaas is only a historical candidate. Real creation is permanently
disabled, including with credentials or an asserted runtime approval flag. No
credentials are accepted, persisted, returned or sent by this implementation.
Only `CLINIC_DATA_MODE=synthetic` plus explicit Django setting
`BILLING_SYNTHETIC_PIX=True` permits the local rehearsal adapter (default: off).

Prepare an immutable request, commit its tenant context, then complete it in a
subsequent context. Stable invoice identity, not arbitrary browser retry keys,
selects the original operation. Exact integer amount, BRL, invoice reference and
30-minute expiry bind a deterministic synthetic provider reference and exact PNG/
copy text. Every QR encodes `SYNTHETIC-NOT-PAYABLE`, not a payable PIX BR Code.
Completion verifies the entire response before storing it and never marks an
invoice paid or creates a receipt. Retried/concurrent completion returns the same
stored result. A timeout after local generation leaves the committed request for
exact replay; there is no external side effect to reconcile.

An expired request/result is never edited. Pass its `previous_id` to prepare a
linked successor; retries of that regeneration converge. Expired pending local
requests can also regenerate because no external charge exists. This rule must
not be reused for ambiguous real-provider timeouts. FORCE RLS, exact clinic
predicates, invoice-binding triggers and insert/select-only grants protect the
append-only operation/result history. Patient QR presentation belongs to task 40.

Before adding a real adapter, obtain provider/owner/account/package approval and
pin its current official sandbox charge, QR, expiry and exact idempotency/lookup
contract. A real adapter needs an out-of-transaction durable send and authoritative
reconciliation path; it cannot replace the local adapter in this transaction.
The core create-idempotency helper names patient, scheduling and charge-creation
payloads; PIX instead uses immutable invoice binding plus unique root/successor
constraints.

Task 39 adds `apps.billing.reconciliation`: `receive_payment_event` authenticates
the raw provider event through the registered `PaymentEventAdapter` before any
stored charge or tenant is resolved, then resolves tenant, clinic, invoice and
the recorded operation actor only from the stored `(provider,
provider_reference)` pair. Payload tenant claims are never read. Each event is
verified against the adapter's authoritative charge lookup (run with no open
transaction) before settlement; `reconcile_charge` recovers a missed event
through the same verified path. Because the lookup precedes the per-operation
lock, its answer is rechecked under that lock: a newer recorded event with
different authoritative terms (status, amount or currency) supersedes it and
is recorded `operator_required`/`superseded` instead of settling. Exactly one
immutable `PaymentEvent` row is recorded per `(provider, event_id)`;
redelivery converges. Recovery attempts mint a unique generated event id and
deduplicate on the recorded authoritative terms, so a superseded or rejected
attempt never permanently consumes the recovered facts. Only a verified exact
settlement creates the settlement and its receipt in one transaction. Expiration, cancellation, reversal, mismatched or
overpaid amounts, unverifiable claims, superseded observations and rejected
settlements are recorded as explicit `operator_required` states with a fixed
reason vocabulary; reconciliation never sends money, cancels an invoice or
refunds. The synthetic adapter authenticates rehearsal
events with the `BILLING_SYNTHETIC_PIX_SECRET` HMAC setting and reports only
pending/expired authoritative states, so a synthetic settlement claim is always
flagged `unverified_settlement` and can never create a receipt.

Reconciliation records payment events for a deactivated actor on purpose. The
`billing_event_recorder` insert policy admits the operation's recorded actor
through `billing_payment_event_recorder` without an `is_active` check, just as
it already admits an actor who no longer holds a billing role.
`receive_payment_event` authenticates the raw event through the adapter before
any stored charge or tenant is resolved. `reconcile_charge`, which has no
inbound event, takes its facts from the provider's authoritative lookup for the
stored charge; if that lookup fails, it records the stored charge's own terms
as `operator_required`/`provider_query_failed`, which never settles. In both
paths `billing_payment_event_guard` validates every event against the stored
operation (tenant, invoice, provider, actor) and, for a settlement, the stored
settlement row. A money event for a charge started by since-offboarded staff is
therefore recorded instead of lost. It does not settle the charge, because the
settlement guard and RLS refuse the deactivated actor: the event is recorded
`operator_required`/`settlement_rejected`, the invoice stays open, and no
settlement or receipt is created. A deactivated account cannot reach this path
from the web: login, session rehydration and tenant entry all refuse it.

No insurance, fiscal tax invoice, refund automation or clinical/provider metadata
payload is added. Financial history cannot be edited or deleted by the runtime
role.

Task 40 adds the payment surfaces. `apps.billing.presentation` projects stored
rows into one closed display vocabulary - `draft`, `issued`, `pending`,
`expired`, `flagged`, `paid`, `cancelled`, plus the patient ledger's summary
`open` - and `apps.billing.views` renders the staff ledger and charge screen
plus the patient charge and receipt screens. Presentation reads committed state
only: it never calls a provider, never writes, and `paid` requires the stored
receipt row, so creating a charge, refreshing a page or an authenticated but
unverified event can never render success. Reconciliation is deliberately not
reachable from a view: a request already owns its tenant transaction, and the
authoritative provider path requires an outermost one.

Every state change is a POST that redirects to its safe GET, so refresh, back
and retry re-read state instead of creating a second charge. The create
operation is named by the server - signed-in actor and session, clinic,
patient, exact BRL terms, and the charge this submission deliberately repeats -
instead of a value minted per rendered page, so the form a browser restores on
Back recomputes the same organization-unique name and resolves to the charge it
already opened. Editing the value names a different charge and still opens it
exactly once. A genuinely second identical charge stays possible as an explicit
act: "Criar outra cobrança igual" prefills the create form with the charge it
repeats, which changes the operation name, and that repeat submission is itself
retry-safe. The charge action resolves the request to act on from stored
rows: a live request is completed again and returns its exact stored result,
and only an expired one gets a linked successor. Payment instructions render
only while paying still does something: a cancelled or paid charge keeps its
stored code in history but offers neither the copy text nor the QR. Status refresh is bounded by the server: each response emits
the next refresh hop with an incremented attempt and stops emitting it at the
limit, leaving the manual refresh control that also works without JavaScript. A
refresh that fails says the screen may be stale; it never changes the state.

Migration `0008_invoice_create_idempotency` adds that create key and
fingerprint to `billing_invoice` with their unique organization constraint.
Migration `0007_patient_charge_detail` adds the resolver
`clinic_app.billing_patient_charge(uuid)`. It repeats the exact session
predicate of `billing_patient_charges` - live unrevoked session, matching
organization, clinic and patient, `billing` operation granted - and returns
only public payment fields plus the current copy text, QR bytes, expiry, a
flag that an event still needs clinic verification, and the clinic time zone
every displayed time is read in. Another patient's identifier resolves to
nothing, and unreleased or undrafted charges stay invisible.

Payment copy carries no clinical text and no provider implementation metadata:
no encounter or appointment reference, no provider name, event id, reason code
vocabulary or transport detail. The QR is rendered from the stored bytes and the
copy text is selectable without JavaScript; the clipboard button appears only
when the browser can write to the clipboard. Both carry the synthetic rehearsal
badge, because the code is explicitly not payable.

## Task 57: recorded sandbox PSP and statements

`PaymentProvider` adds charge creation, authoritative lookup by the original
idempotency key, refund, payout, statement fetch and raw-byte authentication.
Only `RecordedPaymentProvider` is registered. It makes no network calls, collects
no card/bank/patient data, and produces `SYNTHETIC-NOT-PAYABLE` dynamic PIX text
or a `payments.invalid` card link. Its recorded fixtures are local rehearsals,
not recordings obtained from a real PSP or proof that a real sandbox passed.

Every external sandbox/production/provider leg remains
**BLOCKED-ON-EG-1/EG-5**, and `PspCapability.real_enabled` is always `False`.
`BILLING_SYNTHETIC_PSP` defaults off. An explicit opt-in also requires the
current provider lifecycle version to be an approved `sandbox`, with provider
`recorded-psp-v1`, environment `sandbox`, and account `fixture`. The logical
`psp_pix` key uses the registry's existing canonical `pix` alias; cards use
`psp_card`. This code never creates approvals, advances a gate or selects a real
provider. Replacing or revoking that version blocks new effects. Lookup-only
recovery and local journal application retain the intent's approved sandbox
version after replacement; revocation still closes that version.

`set_psp_policy` appends an authorized clinic installment policy (1-12).
`prepare_psp_charge` freezes issued patient net terms and its policy/version;
PIX has one installment. One target has one immutable `PspIntent` and provider
key. Creating instructions never marks an invoice paid. Approved refund/payout
reservations use `prepare_psp_outgoing`, which requires current Finance authority
and genuine fresh step-up. The worker revalidates the exact dispatch session
before sending, not merely the historical approval.

Preparation and the shared action outbox commit together. The first send looks
up the original provider key before any mutation. Timeout or worker death leaves
the same outbox row in progress; `AmbiguousSendError` never resets it to pending.
The registered recovery adapter performs lookup only, without consuming send
attempts or minting another key. A not-found/unknown recovery remains held; it
does not infer that an effect failed and resend. The required real broker/PG
variant has a durable fixture remote effect immediately before SIGKILL.

`receive_psp_event` authenticates exact raw bytes before resolving the unique
stored provider/reference binding. Tenant claims are never read. Independent
authoritative amount, currency, status and version must match. Replays converge;
contradictions are quarantined, and stale versions cannot regress newer facts.
`reconcile_psp_intent` recovers a missing callback by the same key.
`reconcile_psp_statement` fetches outside transactions and matches reference,
gross integer centavos, currency, kind and separate fees. Foreign/unmatched
references are reported, not attributed to a guessed tenant. The retained
evidence includes the actual mismatching statement amount. Quarantined statement
observations cannot supersede independently verified status facts.

Callbacks retain immutable evidence; they do not approve outgoing money.
`apply_psp_evidence` requires current exact-clinic Finance permission and uses
the existing journal services. Gross collection posts to PSP clearing, net
collection earns repasse before PSP fees, and an independent matched statement
releases clearing to bank with a separate fee expense. Outgoing confirmation
requires fresh step-up and preserves the original refund/payout reservation.
Unknown outcomes can be recorded without releasing that reservation.
Provider sequence and delivery identity are separate. A replay acknowledges
the original callback but retains a changed authoritative lookup under its own
key, even when the delivery ID is already consumed. Statement reconciliation
retains the independent lookup before matching lines. Newer or contradictory
facts also fence `unknown` outgoing observations; they cannot advance a
reservation. Replaying a fact cannot create a second collection, receipt,
refund or fee.
An `unknown` at a provider sequence records uncertainty, not a contrary
status. An independent concrete result can resolve it at that sequence,
but not below it. A concrete reversal at the same or a later sequence
still blocks stale application and completion.
First send and lookup-only recovery use the same database finalizer. It locks
against evidence inserts, checks the retained observation in the guarded update,
and writes the completion audit in the same transaction. A late response can
remain in evidence without setting the outbox reference or marking it succeeded.

`PspReceipt` is created only after a verified collection is posted and exactly
allocated. Existing legacy Settlement/Receipt one-to-one contracts remain intact.
Patient/delegate projections revalidate released-invoice billing authority and
show stored non-payable instructions or the sealed synthetic receipt. Encrypted
codes/links, FORCE RLS, immutable guards, exact resolver ACLs and recovery
classification cover every new table. No payloads or credentials enter outbox,
audit, error text or evidence.
Before dispatch, binding and evidence inserts require the active intent actor.
After dispatch, the recorded PSP observer may look up the original key, retain
facts, and resolve the outbox, but cannot send, approve, post or release money.
The requester remains immutable. Observer evidence and recovery completion
are attributed to the non-user observer UUID in the clinic's audit chain.
Financial read authority alone cannot manufacture proof for another actor.

For this synthetic rehearsal, provision `psp-observer-v1` in the managed
secret store independently of the callback secret and tenant encryption key.
`set_psp_policy` stores only the verifier of the clinic-derived credential.
Only the resolver can read the raw intent-to-operation association. The
runtime dispatch check requires the current proof for the requested clinic;
unknown, wrong-clinic and unauthorized inputs have the same null result, not
a dispatch flag or an operation UUID.
After an upgrade or credential rotation, append a fresh authorized policy
with a new command ID; no old intent or approval changes. A missing or stale
credential or revoked capability leaves an abandoned send unresolved. Fresh
sends still require the original actor's current authority, and outgoing sends
also require the exact dispatch session. Neither observer nor staff can enable
a real provider here.

## Task 56: operational journal

The binding economic policy is
[`completion-net-v1`](../../docs/accounting/operational-journal-policy.md).
Its missing-U1 provenance is explicit: root chose service-completion accrual
and net verified-collection repasse on best judgment after the owner question
timed out. This is **not explicit owner approval** or a reconstruction of U1.

`JournalBook` is clinic/legal-entity scoped. Its immutable minimum chart,
`JournalEntry` and `JournalLine` retain positive bigint centavos and a side.
`post_entry(*, book_id, source_fact, lines)` seals once per economic fact.
Changed-content retries conflict; PostgreSQL defers balance to COMMIT.
Posted facts cannot be edited, deleted or truncated; corrections link reversals.
Clinic Ops' own SaaS revenue never enters these books.

Service completion recognizes gross revenue against patient/insurer A/R,
with explicit discounts and payer adjustments reducing net receivables.
Issuing a charge does not recognize revenue. Prepayments remain advances and
are applied at completion. `InvoiceTerms` freezes payer, reductions and the
exact optional practitioner rule before collection. Without a specified
contract, no practitioner fee is guessed. Completion joins the clinician's
appointment transition atomically; Finance can separately attest external
completion evidence for a service without an appointment.

`JournalSettlement` retains observed -> verified -> posted or quarantined
money facts. A synthetic adapter success is never verification.
`SettlementAllocation` adds partial/installment/deposit many-to-many edges.
The original `Settlement.invoice`, `Receipt.invoice` and `Receipt.settlement`
remain one-to-one; the migration never rewrites historic rows.
New independently confirmed manual settlements bridge additively when a book
exists. Historical rows are not silently imported. The exact `create_invoice`
signature remains unchanged, and the current Finance permission bundle can
use the same exact-clinic charge boundary.

Repasse accrues on allocated verified **net collection**, before PSP/card fees.
Rules are immutable percent/basis-point or fixed-per-service versions.
Cumulative half-even rounding prevents splitting gains; largest remainder
conserves every allocated cent. The clinic separately expenses PSP fees.
Confirmed refunds/chargebacks reverse entitlement proportionally through
linked entries; an already paid practitioner can have a visible clawback
balance, never an automatic bank debit.

Refunds reserve capacity at request. Payout requests reserve only earned
unreserved practitioner debt; approval moves it into transit. Unknown outcomes
retain reservations. Exact-clinic Finance permissions plus genuine persisted
fresh session verification approve both; legacy manager/owner equivalence
does not approve outgoing money. Dispatch revalidates the executor's current
Finance authority and fresh persisted proof; the original approval remains
historical evidence. Authorized Finance can still record separately evidenced
outcomes after dispatch if an original approver was offboarded.
The confirmation evidence UUID identifies one transfer **line**, not a whole
bank statement or batch. Refunds and payouts share one `(book, transfer line)`
unique constraint. Clearing on the same instruction is idempotent; reuse on a
different instruction rolls back both its state change and posting. Migration
0015 backfills the private claim from confirmed postings and refuses conflicting
historical evidence rather than silently assigning it to one instruction.

`CashSession` counts must match posted petty cash. `CashSessionEvent` preserves
each count/reopening and command identity. Unknown outcomes, unexplained
receipts, unresolved settlement verification and suspense prevent close.
Reopening requires fresh step-up, the reviewed revision and a closed reason.
The policy owner records evidenced opening balances explicitly; closing never
creates a balancing plug.

The Finance screen supplies native POST commands and an HTMX read refresh,
receivables, collections, exceptions, outgoing reservations, cash history,
PSP-fee recording, frozen rules/terms and scoped CSV/custom OFX-like XML
exports. Recent tables are bounded; exports cover their full chosen period.
Operational financial rows exclude clinician-only and patient identities.
Audit events contain only registered metadata keys. Presentation uses English
msgids and the pt-BR catalog; selectors remain in POST bodies.

PostgreSQL applies the RP charges/settlements view cell itself. Every journal
record row, from accounts and entries to cash events, and the practitioner
choices need charge.read together with a Finance command in the exact clinic.
The book row needs only the command, so a role whose clinic narrowed
charge.read still resolves its book and is shown the permission denial;
clinician-only roles see no book. Seeding the chart takes the book lock, so
opening the book needs charge.read like every other Finance command.

Sending/outcome operations are **local synthetic rehearsals only**.
PSP, sandbox and live-money legs remain **BLOCKED-ON-EG**. No provider call,
credentials, activation flag, fiscal tax classification or SaaS book is added.
Migration rollback after posting is restore, never deletion of financial history.

## Task 58: fiscal documents are not receipts

`FiscalDocument` is separate from `Receipt`, settlement and journal posting.
Payment never authorizes an NFS-e and fiscal authorization never settles a
charge. Receipt headings say **Recibo (não é nota fiscal)**. Finance shows a
separate **NFS-e** history; synthetic authorization remains visibly a rehearsal
without fiscal validity. No patient identifiers or fiscal payloads enter HTML.

`FiscalConfiguration` is an immutable, owner-written capture of an external
review for one clinic/book/legal entity: encrypted legal-entity identifiers,
municipality, service code, tax regime, explicit IBS/CBS applicability and
encrypted tax groups, opaque reviewer evidence, review kind/date/expiry, and
the reviewer-supplied cancellation window. The runtime has SELECT only.
No service here creates an EG-9 approval or chooses a tax classification,
rate, applicability decision or municipal deadline. An `eg9` reference must
come from the accountable external fiscal/accounting reviewer. Test-only
reviews use `synthetic_fixture`, never `eg9`; changing terms requires a new
configuration record.

`apps.billing.fiscal` services require exact-clinic Finance authority
(`settlement.post`), not legacy manager/owner equivalence. Unknown and foreign
selectors have identical denials. Creation binds the immutable review and the
issued invoice; command receipts make retries content-bound. PostgreSQL owns
the transitions `draft -> submitted -> authorized/rejected`, and cancellation
of a draft or an authorized document before its recorded deadline. Timeout or
an invalid response leaves `submitted`; replay queries the original DPS
instead of submitting a second one. The database writes immutable transition
receipts and prohibits deletion/truncation. Every transition appends registered
metadata-only audit. XML, PDF and cancellation bytes are envelope encrypted;
their opaque references select those bytes on the same row, not public URLs.

`FiscalProvider` has national and aggregator implementations. The national
boundary encodes exact DPS/event bytes as gzip/base64, follows DPS lookup to
the access key, correlates responses and bounds XML inflation. Aggregator
methods define an internal interface only; no aggregator has been selected.
Raw provider descriptions are discarded; bounded rejection codes accompany
fixed pt-BR recovery copy. No XML signing, XSD acceptance, signature validation
or homologation is claimed by the synthetic fixtures.

Only local deterministic adapters run, with `CLINIC_DATA_MODE=synthetic` and
explicit `BILLING_SYNTHETIC_NFSE=True` (absent/default: off). Their unsigned
XML says `SYNTHETIC-NOT-FISCAL`; no provider request, money movement or receipt
creation occurs. Live submission checks an unexpired `eg9` review and the
`nfse` lifecycle gate, then still refuses **BLOCKED-ON-EG**. Both adapters keep
`real_enabled=False`. Production/sandbox transports, certificates, reviewed
signed DPS/events, municipal acceptance and IBS/CBS schema selection remain
**BLOCKED-ON-EG-1/EG-5/EG-9**. Future real sends must use the after-commit
outbox/action-operation boundary; they cannot reuse the local fake's tenant
transaction. Synthetic evidence never satisfies an external gate.

Official documentation rechecked 2026-11-06 keeps production documentation
separate from restricted testing with IBS/CBS groups. This lane does not guess
which restricted tax groups apply in production. Sources and their dates are
retained in task-58 evidence. Migration `0013_fiscal_documents`
adds protected fields atomically with their grants inside an irreversible,
non-atomic migration container; rollback = restore. Foreign keys are installed
inline on the new empty tables before FORCE RLS, so no existing table's posture
or grants change. The fiscal functions receive temporary owner installation
grants, all revoked before migration commit. Local evidence does not authorize
provider sandbox, external fiscal review or live issuance.
