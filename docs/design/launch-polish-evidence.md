# Launch check: synthetic clinics

| Who | What changed |
| --- | --- |
| Reception and scheduling | Search accepts separate name words. Registration checks possible duplicates. The grid distinguishes booking from a temporary hold. An uncalled arrival can be undone when no related work blocks it. |
| Physicians and nurses | My day and reception share visit progress. Clinicians can reopen completed visits and reach results from the inbox. Drafts and recording controls distinguish unsaved work from confirmed changes. |
| Patients and representatives | The portal shows appointments in clinic time, asks before changes and offers clinic contact details. Questionnaire drafts remain separate from submitted answers. |
| Managers and finance | Staff choose the patient explicitly for a charge. Payment screens distinguish outstanding charges, simulated codes and receipts. |
| Visitors | The public booking page separates the clinic code from the single-use invitation. Public claims remain tied to the website registry. |

## Evidence and limits

The integration rehearsal at `39934ea7` compared a fresh PostgreSQL 16 install
with an upgrade from `2e0f3b44`. Both matched the migration plan and each other
(1,862 indexes); 51 catalog, layout and parity checks passed. These are
integration receipts, not certification of a later release.

The role walks at `97ef67fb` used a synthetic clinic with 23 appointments.
They included touch-sized windows, keyboard use, native forms, interrupted
requests and two tabs. The visit-state test reads the same two appointments
on six staff screens and the patient page. Staff see **Atrasada** for a visit
35 minutes late; the patient sees **Agendada**. Completed visits read
**Concluída** wherever listed.

Desktop Chromium, Firefox and WebKit are not real phones, screen readers or
Safari itself. Closing a tab can interrupt the last draft save, notably in
Firefox. Check the saved revision before leaving.

## Before release

1. Rehearse the upgrade and restore. Identity `0062` changes registry matching,
   scheduling `0012` retains withdrawn arrivals and intake `0030` supplies
   clinic contact details. Follow the [runbook](../RUNBOOK.md) for rollback
   and per-clinic contact checks.
2. Run the local gate and hosted acceptance on the final candidate, including
   both Python coverage and refusal checks and the browser journeys.
3. Renew any required AI evaluations and approvals against the final source
   and catalogs. Synthetic evidence does not authorize real patients, live
   providers or payments.
