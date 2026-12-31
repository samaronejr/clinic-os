# Scheduling

Phase 1A implements practitioner availability creation, listing and retirement;
appointment booking; day/week agendas; rescheduling; and terminal cancellation.
Staff workflows preserve tenant and clinic scope, role restrictions,
idempotency, overlap protection, and clinic-local time handling.

The staff service facade is `services.py`; HTTP routes are in `urls.py`.
`patient_booking.py` exposes `/patient/appointments/` to enrollment-bound sessions
with an explicit `booking` operation. New invitations grant this operation;
existing invitations/sessions are not upgraded. Patient authority never sets a
staff actor or tenant GUC. Narrow database policies expose only the patient's
clinic appointments; resolver projections return free slots, not occupied rows.

Patients choose signed 30-minute clinic-local slots (up to 200 per selected day).
Submission derives enrollment/clinic from the validated session and reuses the
staff booking service's revalidation, lock order, idempotency and exclusion
constraints. Replaying a successful key returns the current row, even after a
transition. Rescheduling retains the practitioner; cancellation uses
`patient_request`, remains terminal and is safe to repeat. Database-owned
immutable `PatientBookingEvent` receipts identify the real patient session,
without fabricating staff audit events. Native forms carry identifiers only in
POST bodies and reject hidden scope fields. The registered `self-booking`
browser suite exercises these flows against the `clinic_app` server.

Todo 50 adds booking by service type. `patient_services()` lists the session
clinic's active service types and `patient_slots(day, service_type_id=...)`
projects `clinic_app.patient_service_slots`: quarter-hour starts whose buffered
window fits the practitioner's availability, with one active, available,
under-capacity resource of every required kind. The signed slot token binds
the service and those resources, and `book_patient_slot` writes through
`create_patient_service_booking` and the shared `_create_appointment` path, so
`booking_selection`, `validate_resource_window` and the capacity guard's unit
allocation decide the write; a lost race is `resource_conflict`. Patient
sessions read their clinic's service types, resources and availability
templates (`patient_booking_read`), and the capacity guard admits the session's
own patient on a service INSERT. Where `self_booking_requires_approval` is on,
the lifecycle guard keeps refusing patient service rows (they would be born
`requested`, which has no service edges), the resolver refuses and the screen
offers no service. Rescheduling keeps the practitioner slots; a service token
is never accepted there.

A refused time answers 409 with fresh times for the same choice: a refused move
stays a move of the same visit and a refused service booking keeps its type of
visit, read back from the signed token (`patient_slot_choice`). A move that came
back as a plain booking would book a second visit.

## Waitlists and offers

`waitlist.py` records an enrolled patient's requested practitioner and UTC window.
The immutable entry ID is its FIFO sequence. Staff manage the queue at
`/scheduling/clinics/<clinic>/waitlist/`; patients inspect only their own offers at
`/patient/offers/`, using the existing invited `booking` authority. Identifiers
travel in POST bodies; staff routes preserve clinic roles and privileged TOTP.

Issuing an offer chooses the first matching, currently eligible entry. Overlapping
pending offers are excluded in PostgreSQL, with one pending offer per entry.
Offers expire after 30 minutes, shown explicitly in the clinic timezone. They
are not reservations: ordinary booking remains possible. Acceptance locks and
rechecks the offer, calls the existing booking service atomically, then checks
the deadline again after booking locks. Expiry during booking rolls the booking
back. Replays return the original terminal result, never another appointment.

Expired, declined and fulfilled entries and every offer remain in history.
A stale opening returns the entry to its original FIFO position for another
opening. Expiry is reconciled on viewing or issuing; staff explicitly issue the
next offer. There is no timer-driven delivery or inferred clinical priority.

Offers are notices in the patient portal. External notice eligibility requires
an explicit `waitlist_offer` preference and a verified current destination;
reminder/confirmation consent is not reused. `waitlist_notice_channels` rechecks
consent, verification and offer state/expiry. It is an eligibility gate, not a
delivery receipt. Task 19 implements appointment-reminder workers, not external
waitlist-offer delivery; real messaging remains blocked by independent approvals.
The registered `waitlist` browser suite exercises cancel/offer/accept/FIFO,
expired/replayed/stale offers, scope denial, and native responsive journeys.

## Resources, services and calendar definitions

Scheduling Settings is linked from clinic Settings at
`/scheduling/clinics/<clinic>/settings/`. Native, no-store forms publish resources,
service types, weekly templates, holidays and absences; selectors stay in POST
bodies. Scheduler, reception and clinic-manager booking permissions authorize
configuration, as does organization configuration authority. Remove-only permission
grants are rechecked. Physician booking authority is limited to their own schedule;
new service bookings also support nurse/allied practitioners when the service's
required professional roles permit them. Legacy physician-only entrypoints retain
their existing authority and exclusion semantics.

`prepare_booking(*, clinic_id, enrollment_id, service_type_id=None, resource_ids=())`
returns scoped availability and selected duration/buffer metadata.
`create_service_appointment(*, clinic_id, enrollment_id, practitioner_id, booking,
idempotency_key)` takes `ServiceBooking(local_range, service_type_id, resource_ids)`.
It shares the legacy `create_appointment` write path, without changing that public
signature or old fingerprints. Service/resource selection participates in the new
fingerprint and is immutable after booking. Move and cancel keep those bindings;
cancellation releases occupancy without deleting reservation history.

A resource represents 1-64 interchangeable units of a room, equipment or location.
A database-owned trigger allocates the lowest free unit. `AppointmentResource`
excludes overlapping `[start,end)` effective intervals per `(resource, unit)`;
runtime callers can only read these rows. Capacity is therefore enforced even
without Python prechecks. Service buffers also have a separate practitioner
exclusion; the original practitioner and patient exclusions are unchanged. The
shared advisory order is identity, clinic, practitioner/user, resource UUIDs, then
patient. Availability and appointment row locks follow. Clinic row share/exclusive
locks serialize calendar-definition changes against direct SQL booking writes.

Definitions are immutable except one-way `active -> retired`. Service duration is
1-720 minutes, each buffer 0-240 minutes. `insurer_billable` and `price_ref` are
configuration metadata, not a charge or payer authorization. A template has one
local interval, selected weekdays (Monday=0), inclusive validity dates, exactly one
practitioner/resource and a captured clinic timezone. Multiple daily intervals use
separate templates. Template creation freezes clinic timezone before any generation.

The explicit-date `generate_availability` job creates concrete `AvailabilityBlock`
rows keyed by `(template_id, generated_date)`, with deterministic idempotency UUIDs.
It is atomic, retryable, bounded to 366 date steps, and never depends on a timer or
current time. DST gaps/folds are refused, not silently resolved. Settings invokes the
same job; unattended callers can use `manage.py generate_scheduling_availability`
with `--user-id --organization-id --clinic-id --template-id --start-date --end-date`
on the ordinary runtime connection. These are trusted execution bindings, not a
service-level actor override; revoked permission still refuses the job.

Closures use closed, non-clinical reason codes. A holiday/absence overlapping an
existing occupied appointment is refused; it never silently invalidates or cancels
that booking. Occupied generated templates cannot be retired. Service failures expose
`resource_conflict`, `outside_template`, `holiday` or `buffer_violation` with pt-BR
messages; unknown and foreign selectors share the same denial. Patient free-slot
projections also exclude holidays, absences, retired templates and practitioner
buffers, and submission independently rechecks the database rules.

Migration `0005_resources_templates` is additive. Empty-schema reverse/forward is
supported; downgrade refuses once any new definition is populated, rather than
losing history. After rollout, rollback is a restore, not hard deletion. Capacity
guards name `{held, scheduled, arrived, in_progress}`; todo 22 widened the
appointment lifecycle to match (below).

## Appointment lifecycle v2, holds and series

Todo 22 (D-9) widens `Appointment.Status` additively: `requested`, `held`,
`arrived`, `in_progress`, `completed`, `expired` and `no_show` join the stored
`scheduled` (booked/confirmed, shown as "Agendada") and `cancelled`. `status`
is 16 characters. Both named slot exclusions and the buffer exclusion cover the
capacity-consuming states `{held, scheduled, arrived, in_progress}`; `requested`
never occupies. The database enforces these edges. Only an uncalled arrival
may be corrected backwards. Nothing is hard deleted.

| From | To | Actor (has_permission terms) |
|---|---|---|
| new | requested | patient session, only when `self_booking_requires_approval` |
| new | held / scheduled | staff `appointment.book` or own `appointment.book_own`; patient |
| requested | held / scheduled | staff book terms |
| held | scheduled | staff book terms or the booked patient, before the deadline |
| requested / held | cancelled | staff `appointment.move` / own `appointment.move_own`; patient |
| scheduled | arrived / no_show | staff move terms; no-show only once start <= DB time |
| scheduled | cancelled | unchanged legacy authority (manager roles, patient guard) |
| arrived | scheduled | same staff move terms as arrival; only the waiting ticket described below |
| arrived | in_progress, in_progress -> completed | the booked clinician (`appointment.move_own`) |
| arrived | cancelled | staff move terms |
| held | expired | W: no human actor, and only when the deadline <= DB time |

Services are keyword-only `hold`, `book`, `arrive`, `start`, `complete`,
`cancel`, `expire` and `mark_no_show(*, clinic_id, appointment_id,
expected_revision, command_id)`; `create_hold` creates a hold. The database owns
`revision`, `transitioned_at` and `hold_expires_at` (clinic `hold_ttl_minutes`,
default 10) and writes an immutable `AppointmentTransition` receipt per status
change; `command_id` is unique per organization, so replays return the current
row and reuse elsewhere is an idempotency conflict. Refusal codes are
`illegal_transition`, `hold_expired` and `revision_conflict`; unknown, foreign
and unauthorized selectors share one denial and write nothing.

A hold is due exactly when its deadline equals or precedes DB time
(`scheduling_hold_due`). Due holds stop occupying: any overlapping booking first
expires them as the machine actor, and the `apps.scheduling.tasks.expire_holds`
beat job (every 60 s, `clinical` queue) expires the rest, one transaction and
deterministic command per hold. W uses the runtime connection with no human
actor or patient session; the job can only perform what the clock already
mandates. Task 7's availability-only `clinic_agent` grant is not widened.
Every held -> expired edge (job, explicit `expire` or lazy release) appends the
registered `scheduling.appointment.expired` event (component
`clinic-os-worker`, no human actor, metadata only) to the organization's audit
chain in the same transaction, through the owner-owned trigger of
`0008_expiry_audit`. The W expiry takes the clinic, practitioner, resource and
patient gates before its row lock, as every appointment write does.

`create_series` materializes a bounded weekly, biweekly or monthly-by-weekday
rule (count <= 52 or until <= 366 days) atomically as ordinary bookings bound by
`(series, series_index)`; one conflict rejects the whole series. `edit_series`
applies `SeriesEdit(kind cancelled|moved, occurrence_index, scope this|future)`
under the move terms (own = the series practitioner) and appends an immutable
`SeriesException`; occurrences are never deleted. Moves keep each date's
clinic-local wall time, so a DST-free zone never shifts.

`ServiceBooking` optionally selects a `payer_membership_id` and
`payer_contract_id` together. Membership is a real FK to the clinic's claim
membership, itself bound to the original intake registration and enrolled
patient. Both IDs participate in the new fingerprint without changing legacy
uninsured fingerprints. Same-organization visibility never permits a
foreign-clinic membership or another patient's registration.

Payers requiring eligibility/authorization use `create_service_hold`, then
finance's `request_payer_check` with the actual appointment in `PayerCheck`.
Immutable checks reference that exact appointment/membership/contract. Their
insert receipt alone advances the appointment's current check FKs and the
authorization reference, increments its revision and leaves care/status/time
bindings untouched. Finance gains no scheduling move or care permission.
Confirming the hold requires affirmative supported checks; denial produces
`payer_refused`, an unknown/missing result `payer_pending`. No payer outcome
automatically cancels care or switches the patient to self-pay. Explicit
uninsured booking retains its existing rules. Replaying an older authorization
cannot replace a later refusal.

Migration `0011_insurer_membership` retains the UUID column's values and
adds validated, immediate scope FKs. It is non-atomic, idempotent and
irreversible. Unknown old references, missing contract bindings or unverified
old authorization strings stop upgrade with an aggregate preflight refusal;
the migration never clears, guesses or silently reassigns them. Live catalog,
upgrade and restore checks must confirm the source-derived relationships.

Arrival is refused before the appointment's start date in the clinic's
timezone, by the scheduling clock. A forgotten arrival can still be registered
on a later day from the agenda, so the physician can write that visit; it
creates no ticket. A ticket is created only on the visit's own date.
Only today's reception page carries the live queue, call and undo controls,
rooms, delays and devices. Other dates show their own appointment rows only,
including visits already completed or marked absent.

The agenda offers arrival, late no-show, start and completion exactly where
`authorize_transition` accepts them: the move terms record arrival (reception,
schedulers and managers on any row, the booked clinician on their own), and
only the booked clinician starts and completes the visit. Physicians open the
encounter once the patient has arrived. Migration `0007_appointment_lifecycle_v2`
is one rehearsed transaction; reverse refuses once v2 states exist
(rollback = restore).

## Multi-resource day grid (todo 23)

`view_day_grid(*, clinic_id, date)` returns one clinic-local day as practitioner
columns (every active physician for managers, only themself for a physician)
followed by active room columns, with the agenda's scope, statuses and
`scheduling.agenda.viewed` audit event. An appointment appears in its
practitioner's column and in every room it occupies. `move_appointment(*,
clinic_id, appointment_id, expected_revision, local_range)` is
`reschedule_appointment` with the same locks, authority and audit, plus two
refusals: a revision other than the stored one raises
`AppointmentLifecycleError("revision_conflict")` and writes nothing (no lost
update), and an appointment of another clinic shares the unknown-appointment
denial. The HTMX grid (`/scheduling/clinics/<clinic>/agenda/grid/<day>/`, move
POST `.../agenda/grid/move/` with every selector in the body) answers a lost
race or a taken time with 409 and the current grid. With JavaScript off each
movable appointment POSTs its selector to the same clinic-scoped endpoint,
which renders a native move form without changing the appointment. Both
selection and submission keep identifiers in the body and retain the grid's
rendered revision. ADR-001 records why this HTMX variant, not a React island,
was selected.

The move POST requires `authorized_agenda_scope` before any write, matching
the list agenda on Wave B: manager roles and RP booking staff see every
professional, while a physician sees only their own column. The selected
booking's authority is then rechecked under the write locks: legacy bookings
retain the manager roles; service bookings use `appointment.move` or
`appointment.move_own` for the booked clinician. Scheduler and clinic manager
can therefore view the grid and move service bookings, and the booked
physician can move their own service booking. The grid renders POST buttons
and move hooks only where those same rules accept a scheduled booking. Unknown,
foreign and unauthorized selectors share one refusal and write nothing.

The grid lists every agenda lifecycle state except expired holds. Due holds
are also hidden using the database clock. Only `{held, scheduled, arrived,
in_progress}` occupy time; cancelled, requested, completed and no-show rows
remain visible without blocking a new move. Held/requested, completed and
inactive rows reuse the design system's warning, success and muted treatments.
Professional column names come from the service catalog and agenda label
resolver, including nurse/allied practitioners, rather than raw UUIDs.

## Agenda board (todo 24)

`view_agenda_board(*, clinic_id, view, date, filters=None)` widens the todo 23
grid to four clinic-local views: `day` (every active professional, then active
rooms and equipment), `week` (one lane's ISO week: the filtered professional
or resource, else the first lane), `month` (appointments starting on each day,
counts only) and `list` (the filtered week as a ledger). `AgendaFilters`
narrows by professional, resource, service type and status; the unit filter is
the clinic itself, switched by a POST that redirects to the other clinic's
board. A filter naming anything outside the actor's catalog (`board_catalog`)
is an input error. Filters never hide capacity: every capacity-consuming
booking still makes its lane busy. A professional's bookings in another unit
of the organization appear as "Ocupado (outra unidade)" intervals with no
patient, unit or service detail; opt-in cross-organization busy time is a
disabled capability (`CROSS_ORGANIZATION_BUSY = False`) pending a separate
owner decision. Hooks mirror the services: move hooks follow `_move_rules`,
arrive/no-show/cancel the move terms and confirm the booking terms, as
`authorize_transition` decides them; no-show appears only once the start time
has passed, and the database decides again.

Routes carry only the clinic, the civil view and the civil date
(`.../agenda/grid/<day>/` for the day, `.../agenda/board/<view>/<day>/`).
Filters live in the server-side session; saved views are
`identity.saved_views` rows (destination `agenda`, view `grid-<view>`, and the
catalog identifiers `professional`, `resource`, `service` plus a status slug).
Preparing a patient's booking binds that authorized enrollment through the
existing patient context, respecting the switch guards. The board checks the
enrollment named in the dialog against the current session before either
action. Success feedback names the patient on the affected appointment,
not a later selection; redirects keep only a server-side reference.
The board action POST (`.../agenda/grid/action/`) books for the patient in
context immediately through `create_appointment` or
`create_service_appointment`. Only an explicit reservation creates an expiring
hold (`create_hold`, or `create_service_hold` with rooms and equipment).
Its receipt and the agenda list offer confirmation (`book`) with the deadline.
A refused booking keeps its dialog and entered choices. The board also
cancels, records arrival or no-show, or finds a movable booking's free starts
on another day (`free_move_slots`). Every selector, revision, command id and
booking key travels in the POST body. Refusals share the unknown-clinic 404
and write nothing, not even the session; a lost race answers 409 with the
current board and "Horário acabou de ser ocupado". `POST /api/ui/v1/agenda/board/`
returns the same read as a typed DTO (`clinic_id` optional: the shell's clinic).
This deviates from the todo 24 plan wording, which widens `agenda/query` to the
board; `agenda/query` keeps its pinned response keys and required `clinic_id`,
so the board is a separate endpoint. Root accepted this provisionally; the gate
review decides it.

The page stays HTMX over native forms (ADR-001 variant A): realtime hints and
the polling fallback refetch the board with its filters, a refetch that shows
someone else's change raises the remote-change note, an open appointment
dialog warns when its booking changed meanwhile, and holds near their database
deadline read "Reserva expirando". With JavaScript off the list view carries
every action as a native form, the move form page has the slot finder, and the
classic ledger remains the agenda's fallback. `view_day_grid` keeps its todo
23 contract.

## Reception operations (todo 25)

Reception Today is `/scheduling/clinics/<clinic_id>/reception/`. Native POST forms
register arrivals or late no-shows, call tickets to rooms, change room conditions and broadcast
bounded clinician-delay estimates. The clinic-local date is selectable; record
selectors stay in POST bodies. Queue hints use `clinic:<id>:queue` and contain
only the existing closed `{kind, version}` envelope. Realtime refresh preserves
an active form and prompts the operator to refresh rather than overwriting edits.

`mark_arrived` preserves lifecycle arrival authority (`appointment.move`, or
`appointment.move_own` for the booked clinician). It atomically performs arrival
and allocates one retained location ticket. An already-arrived appointment can
be added to its arrival-location queue without another appointment transition.
The existing command receipt handles arrival retries; a ticket cannot be moved
to a different location by replaying the command.

Every agenda arrival button uses the same step through `register_arrival`, and
its answer says the ticket, with the desk's name where there are several. The clinic's only active location is used without
asking; several locations need the choice reception also asks for, and a missing
one records nothing. A clinic without a location has no queue, so its agenda
still records the arrival alone, as before. So does a forgotten arrival
registered after the visit's day; a location sent with it is ignored.

`undo_arrival(*, clinic_id, queue_entry_id, expected_revision)` uses those same
arrival terms and appointment gates. Only a waiting, uncalled ticket without
a room qualifies. An encounter (including one with documents) or an invoice
created since arrival prevents correction. The booked time does not move,
even if it has passed. Migration `0012_undo_arrival` binds ticket withdrawal
to that single status change. The old position, location, arrival time and
transition receipts remain. Uniqueness applies to active tickets; a later
arrival gets a new number. The original ticket's retry cannot withdraw the new
one or report it as scheduled. Withdrawn tickets remain in the historical
organization export, but not the daily queue, waiting display or waiting-time
facts. The existing `scheduling.queue.progressed` audit entry identifies the old
ticket with `reason_code=arrival_undone`. After the first withdrawal, downgrade
requires a restore rather than discarding history.

The single additive permission `reception.queue` belongs only to receptionists
and nurses. It permits `call_to_room`, `update_room_status` and administrative
reception reads. It grants no arrival, cancellation, rescheduling, start or
completion authority. Delay broadcasts and display-device issuance/revocation
also require the existing `appointment.move` permission; nurses do not gain them.
Permission subtraction and current membership are checked in Python and SQL.

Readiness is computed server-side from draft questionnaires, current optional
consent metadata, issued open charges and recorded identity-document metadata.
Payment status is unavailable when the actor lacks `charge.read`. These flags
do not block arrival or care, and they expose no clinical answers, document
values, consent text or amounts. An open charge is not described as a mandatory
deposit when the clinic has no deposit-specific requirement.

Queue states are `waiting`, `called`, `in_room`, `done` and `withdrawn`. The existing clinician
start/completion transaction advances its ticket; it does not transfer those
clinical permissions to nurses. Room calls honor reservation bindings, immutable
capacity, room conditions and an exclusive active occupancy constraint. Room
choices follow booked units beside the professional's name. Room
conditions are `available`, `cleaning` and `unavailable`; an occupied room cannot
be released through the condition form. Display room numbers are allocated once,
under the clinic write lock, and are unique per clinic and room unit.

`/waiting-display/` is independent of staff sessions. It accepts a high-entropy
device bearer token, or a token paired through its native POST form into a
path-scoped HttpOnly, SameSite=Strict cookie. The database stores only the digest.
Its SECURITY DEFINER projection returns ticket codes, generated room numbers and
closed queue states, never free text, patient names, services, clinicians or
clinical identifiers. The initial clinic display policy is ticket codes only.
Every read rechecks revocation. Absent, forged and revoked credentials all show
the same disconnected 403, even with a valid staff cookie. The response is
private/no-store and uses no browser storage or service-worker precache.

All operational transitions append registered metadata-only audit events in the
same transaction and emit only post-commit hints. The four reception tables
retain history, use FORCE RLS, have column-only runtime update grants and reject
DELETE/TRUNCATE. A populated reception schema can be rolled back only by restore.

## Appointment reminders

Booking (including patient and waitlist booking) atomically schedules eligible
reminders through the comms-owned database hook. Cancellation and rescheduling
invalidate pending notices under the shared send lock. The agenda links to the
clinic-scoped delivery-status screen. See [communications](../comms/README.md)
for the 24-hour clinic-local schedule, independent gates and receipt semantics.

## Machine availability reads

Task 7 declares only availability SELECT in `AGENT_GRANTS`. The `clinic_agent`
role has no appointment or scheduling write privileges. Availability keeps its
existing tenant policy and additionally applies the restrictive `agent_grant`
policy, requiring a login-bound, active `appointment.read` grant for that exact
clinic. Consumers use `.using('agent')` inside `service_principal_context`.
Booking/moving is not enabled by a read grant and awaits its domain policy.

Current screens and fixtures are synthetic-only; see
[the architecture](../../docs/ARCHITECTURE.md) and
[the live-data gate](../../docs/compliance/LIVE-DATA-GATE.md).
