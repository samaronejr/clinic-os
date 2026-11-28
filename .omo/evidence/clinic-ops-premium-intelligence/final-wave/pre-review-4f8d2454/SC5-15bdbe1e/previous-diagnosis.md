# KEK binding r4i — failed SC-5 diagnosis

Candidate `a8b64f3e91168e18387fb2fb45e9065cda729516`, parent
`ee79bbe27c48c16b48d267272b73bd81aefe3369`, native SC-5 invocation
`e3667ead593e467f8f78d1aa6b3c311a`, November 27–28, 2026 (UTC−03:00).
This is a diagnosis of the failed attempt, not replacement gate evidence.

## What failed

| Expected IDs | Passed | Failed calls | Setup errors | Skipped | Missing | Extra | Duplicate |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 16,741 | 16,697 | 6 | 38 | 0 | 0 | 0 | 0 |

`full.started`, `gate-sc5/run-id`, the JUnit suite name and `gate-sc5/unit.json`
agree on the invocation. Set comparison of `gate-reference/reference.txt`,
`gate-sc5/junit.xml` and `gate-sc5/phases.json` found 16,741 distinct IDs in
each. The phases confirm all 38 errors were in setup, all six failures in
call, and all teardowns passed. `sc5_report.py` deliberately clears exception
payloads from native JUnit. The traceback and summary in `gate-sc5/log` supply
the exact text and raw selectors below; hashing each complete parameterized
selector as the plugin does matched all 44 negative JUnit IDs. Coverage
**93.43%** met the 90% threshold. Pytest exited 1 after 15,586.65 seconds,
and `suite.sh` refused that status at `test "$rc" = "$expected"`; the
post-success lifecycle/trigger checks were not reached. The pre-test trigger
check logged `verified=126 repaired=0 disabled=0`. All nine prerequisite
gate exit files are zero, including the focused positive, isolation, and
608-routine provenance gates.

Evidence hashes (SHA-256):

| File | SHA-256 |
| --- | --- |
| `gate-reference/reference.txt` | `0838cf0ac2b0e4a49b9f6f4c2d4c1ccef7661e2615e56efe5fd7300d0c100b8c` |
| `gate-sc5/junit.xml` | `75bba1c8f3e9e51ce3fcf186b7f4d122b8fab50bafdf32b0ee74b0ce9d53a2ca` |
| `gate-sc5/phases.json` | `a75f6310c51b8434685acbc9e9867525d18f422aa9d930a5dfd585aab18a4bb8` |
| `gate-sc5/log` | `3e1bafeaf340396348b9e9907d7ef9de8eb6bbe921a9a07a382919de3a5d5448` |

## Attribution

1. **38 setup errors: environmental prerequisite / gate provisioning.**
   Each fixture failed at `shutil.which("redis-server") is None` (or the
   ensuing required-broker assertion), before its Redis-dependent test body.
   In `gate.sh:14` and `suite.sh:53` the gate exports and pings
   `CLINIC_WORKER_GATE_BROKER_URL`; that positive check does not supply a host
   binary to fairness or interop or set PSP's *different*
   `CLINIC_PSP_GATE_BROKER_URL` override (`tests/billing/psp_broker_support.py:82`).
   The PSP traceback proves the override was not in effect. `redis-server`
   was also absent from the ordinary host PATH at diagnosis. These fixtures
   are byte-identical on the parent; their prerequisite is inherited, but the
   published parent run passed all 38. Fix the release environment/preflight
   rather than treating these as app defects or relaxing required-gate tests.
2. **Two direct calls and one nested proof: r4i harness native-boundary regression.**
   Importing `ops.testing` installs a process-global import wrapper and audit
   hook (`ops/testing/__init__.py:3–5`, `kill_domain_native_policy.py:108–115`).
   `_scope()` walks through stdlib frames to the test and `_checked()` rejects
   `ctypes` (`kill_domain_native_policy.py:47–65, 89–103`). Both inherited
   tests use ordinary `multiprocessing` shared values; `Value` and `Array`
   lazily load `multiprocessing.sharedctypes`, which imports `ctypes` before
   either proof reaches its actual behavior. The threat-model gate's nested
   run reported **1 failed, 315 passed**; its single negative was that same
   PSP test, not a separate threat-model or product failure. The parent
   `ops.testing/__init__.py` is an empty package marker and its suite passed
   all three IDs. Isolated replay reproduced the two direct failures on r4i
   and passed both on the parent. A blanket exception, warm import, or
   uninstallation would change the explicit `docs/SECURITY.md` boundary.
3. **Three posture calls: r4i harness ownership-oracle regression, not a
   demonstrated containment failure.** `Family.start()` already required
   delegated cgroup admission; `Process.wait()` or `.close()` returned the
   expected status after terminal receipt, EOF and the targeted launcher
   wait (`kill_domain_client.py:286–310`), and the independent workload pipe
   reached EOF (`lifeline_evidence.py:65–78`). Only then did the test call
   process-wide `os.waitpid(-1, os.WNOHANG)` in pytest. On r4h the broad wait
   ran in a dedicated driver, not in pytest (`test_posture_group_identity.py:68–122`
   and `test_posture_signal_native.py:106–149` at `ee79bbe2`). The r4i birth
   timeout-seam test also invokes `_real_orphan()` despite mocking the
   `run_text` entry point. All three IDs passed the r4i positive gate and
   passed again in clean diagnostic pytest. One unrelated live direct child
   in that same pytest reproduced **all three exact assertions**, and that
   child was still live and individually waitable afterwards. That proves
   the oracle is not scoped to the launcher; the original wait's return
   value and child identity were not logged, so it does not prove which
   child caused the SC-5 result or rule out every possible launcher fault.
   The release traces do not report `NotConfirmedEmpty`, a cgroup failure, or
   a timeout. The launcher records its deadline cut before `domain.empty()`
   (`kill_domain_launcher.py:352–358, 396–404`); the separate positive
   injected-deadline receipt reports five pre-kill processes, group reaped,
   zero leftover backends. The failing assertions do not exercise that cut.

The published parent baseline at `.omo/evidence/clinic-ops-premium-intelligence/final-wave/pre-review-4f8d2454/SC5-ee79bbe2/`
has 16,702 passing IDs and zero negatives. All 44 r4i negative IDs exist there
with passing setup, call, and teardown. No observed negative is a
pre-existing failure on the published parent. There is no evidenced
application defect in these 44 outcomes. Concurrent load may explain wall
time and the reported 523.9 MiB swap peak; the SC-5 unit finished all cases
with `code=exited`, `status=1`, `result=exit-code`, not an OOM, signal or
timeout. The F5 disk wait does not explain any recorded r4i exception.

## Downstream exits

The user journal records ordinary `code=exited, status=1/FAILURE` and
`Failed with result 'exit-code'` for all four units. Child stdout for the
three downstream units is not present in the queried user-journal records;
the script strings below are reconstructed from the retained exit receipts
and control flow, not quoted as observed journal messages.

| Unit suffix | Journal time, Nov 28 (UTC−03:00) | Exit reason |
| --- | --- | --- |
| `sc5-a8b64f3e` | 00:34:22 | `R4I GATE sc5 EXIT=1` in `gate-sc5/log`; unexpected pytest 1. Native manager receipt agrees. |
| `release-a8b64f3e` | 00:34:23 | `R4I RELEASE GATES EXIT=1`: `chain.sh:14,34` rejects `gate-sc5/exit=1`, persisted in `chain.exit`. |
| `witness-a8b64f3e` | 00:34:24 | `R4I NATIVE SYSTEMD RESULT 1`: `observe.py:26–27` returns the witnessed SC-5 `ExecMainStatus`. `gate-sc5/unit.json` exists with matching invocation, `code=1` (`CLD_EXITED`), `status=1`, `state=failed`, `result=exit-code`; the observer itself successfully produced the witness. |
| `publish-a8b64f3e` | 00:34:25 | `R4I PUBLICATION WITHHELD: gate-sc5 failed`: `publish_when_ready.sh:10` refuses the nonzero SC-5 exit file; `publish.py` is not reached. |

Release, publication, and the witness status all cascade from SC-5. No
independent downstream failure is indicated.

## Exact negative IDs

There were no missing IDs and hence no missing-ID exceptions. The source
location and exact exception preceding each code block apply to every ID in
that block.

**Redis provisioning — 1 setup error:** `tests/billing/psp_broker_support.py:98`:
`Failed: required PSP broker gate needs redis-server` (`gate-sc5/log:260–262`).

```text
tests/billing/test_psp_broker.py::test_required_broker_redelivers_after_remote_effect_sigkill_without_duplicate
```

**Redis provisioning — 36 setup errors:** `tests/core/test_fairness.py:146`:
`Failed: broker gate requires the redis-server binary`
(`gate-sc5/log:263–822,837–852`).

```text
tests/core/test_fairness.py::test_empty_bucket_refusals_skip_database_and_emit_every_metric
tests/core/test_fairness.py::test_negative_preflight_does_not_rewrite_a_fresh_bucket_expiry
tests/core/test_fairness.py::test_negative_preflight_never_refuses_when_actual_quota_admits
tests/core/test_fairness.py::test_exhausted_bucket_observes_published_quota_increase_immediately
tests/core/test_fairness.py::test_credited_bucket_observes_published_quota_decrease_immediately
tests/core/test_fairness.py::test_possible_credit_uses_fresh_quota_on_every_admission
tests/core/test_fairness.py::test_contended_decision_rechecks_credit_without_reusing_authority[False]
tests/core/test_fairness.py::test_contended_decision_rechecks_credit_without_reusing_authority[True]
tests/core/test_fairness.py::test_expired_decision_slot_requires_fresh_authority
tests/core/test_fairness.py::test_token_bucket_enforces_per_org_quota
tests/core/test_fairness.py::test_token_bucket_refills_at_quota_rate
tests/core/test_fairness.py::test_concurrent_acquires_never_exceed_quota
tests/core/test_fairness.py::test_malformed_stored_quota_fails_closed
tests/core/test_fairness_notifications.py::test_bucket_decisions_match_across_idle_expiry_with_clock_skew
tests/core/test_fairness_notifications.py::test_registered_completion_before_wait_fans_out_without_streams
tests/core/test_fairness_notifications.py::test_waiter_blocks_and_rechecks_fresh_authority
tests/core/test_fairness_notifications.py::test_completion_during_initial_registration_requires_fresh_recheck
tests/core/test_fairness_notifications.py::test_missed_completion_uses_lease_recheck_and_fresh_authority
tests/core/test_fairness_notifications.py::test_subscriber_failure_reconnects_with_new_same_key_registration
tests/core/test_fairness_notifications.py::test_reconnect_ack_precedes_contended_authority_recheck
tests/core/test_fairness_notifications.py::test_real_subscriber_disconnect_recovers_subscription
tests/core/test_fairness_notifications.py::test_fork_reset_discards_inherited_registration_and_factory_lock
tests/core/test_fairness_notifications.py::test_successor_preserves_waiters_after_lease_expiry
tests/core/test_fairness_notifications.py::test_failed_authority_releases_and_signals_waiters[False]
tests/core/test_fairness_notifications.py::test_failed_authority_releases_and_signals_waiters[True]
tests/core/test_fairness_notifications.py::test_timeout_rechecks_abandoned_lease_without_refusal
tests/core/test_fairness_notifications.py::test_notification_outage_preserves_authority_and_failure_order[scenario0]
tests/core/test_fairness_notifications.py::test_notification_outage_preserves_authority_and_failure_order[scenario1]
tests/core/test_fairness_notifications.py::test_notification_outage_preserves_authority_and_failure_order[scenario2]
tests/core/test_fairness_notifications.py::test_notification_outage_preserves_authority_and_failure_order[scenario3]
tests/core/test_fairness_notifications.py::test_merged_hash_reads_preserve_legacy_decisions_and_balances[1]
tests/core/test_fairness_notifications.py::test_merged_hash_reads_preserve_legacy_decisions_and_balances[60]
tests/core/test_fairness_notifications.py::test_merged_hash_reads_preserve_legacy_decisions_and_balances[600]
tests/core/test_fairness_notifications.py::test_merged_hash_reads_preserve_legacy_decisions_and_balances[100000]
tests/core/test_fairness_notifications.py::test_merged_bucket_reads_remove_commands_without_extra_roundtrips
tests/perf/test_perf_harness.py::test_full_run_reports_every_scenario_and_fairness
```

**Redis provisioning — 1 setup error:** `tests/interop/test_external_api.py:613`:
`Failed: broker gate requires the redis-server binary` (`gate-sc5/log:834–836`).

```text
tests/interop/test_external_api.py::test_redis_lua_bucket_bursts_refills_and_isolates_clients
```

**Six failed calls:**

| Raw ID | Classification and exact exception/assertion |
| --- | --- |
| `tests/billing/test_psp_adapter.py::test_sigkill_after_remote_effect_recovers_without_a_second_create` | Native boundary. `ops.testing.kill_domain_native_policy.NativeAccessError: native access refused outside the isolated KEK launcher` at `ops/testing/kill_domain_native_policy.py:71`; `effects = context.Value("i", 0)` at `tests/billing/test_psp_adapter.py:218`. Log 854–879. |
| `tests/infra/test_posture_birth_custody.py::test_orphan_driver_timeout_uses_handle_runner` | Process-wide reaping oracle. `Failed: DID NOT RAISE ChildProcessError` at `tests/infra/test_posture_group_identity.py:58` (`with pytest.raises(ChildProcessError): os.waitpid(-1, os.WNOHANG)`); invoked at `tests/infra/test_posture_birth_custody.py:106`. Log 880–924. |
| `tests/infra/test_posture_group_identity.py::test_successful_leader_with_surviving_owned_child_is_reaped` | Same reaping oracle. `Failed: DID NOT RAISE ChildProcessError` at `tests/infra/test_posture_group_identity.py:58`, called from line 87. Log 925–945. |
| `tests/infra/test_posture_signal_native.py::test_outer_watchdog_handle_terminates_its_owned_session` | Same reaping oracle. `Failed: DID NOT RAISE ChildProcessError` at `tests/infra/test_posture_signal_native.py:85` (`with pytest.raises(ChildProcessError): os.waitpid(-1, os.WNOHANG)`). Log 946–958. |
| `tests/infra/test_threat_model_coverage.py::test_every_mitigation_has_a_passing_mapped_test` | Cascading native-boundary failure. `assert completed.returncode == 0, completed.stdout.decode()[-4000:]` reported `assert 1 == 0` at `tests/infra/test_threat_model_coverage.py:79`; the nested failure is the PSP `NativeAccessError` above. Log 959–1032. |
| `tests/perf/test_resource_rig.py::test_producer_only_transports_results_and_counts_them` | Native boundary. `ops.testing.kill_domain_native_policy.NativeAccessError: native access refused outside the isolated KEK launcher` at `ops/testing/kill_domain_native_policy.py:71`; `counts = spawn.Array("q", [0, 0])` at `tests/perf/test_resource_rig.py:247`. Log 1033–1071. |

## Diagnostic replay and judgement

Used an exact detached private clone, the lane's installed CPython 3.12
environment, and disposable `Delegate=yes`, Nice=10 user units with
`CLINIC_KEK_REQUIRE_CGROUP=1`. No release gate was restarted. On r4i, the two
non-DB shared-state failures reproduced the named `NativeAccessError`. For
the three posture IDs, the first scratch checkout under `/run` hit a
different error: bubblewrap masks `/run` (`kill_domain_payload.py:37–42`),
so the inert child could not read its script. With a mode-0700 `/tmp`
checkout the clean replay passed **3/3**, and a replay with an inert
`/usr/bin/cat` blocked on a private stdin pipe failed **3/3** at the original
lines. The pipe was closed and the child waited by its owner. On the parent
all five non-DB IDs passed in one comparison invocation.

No DB pytest was run: other pytest work remained active, the Redis failures
are exact setup refusals with unchanged fixture code, and replaying the
threat-model wrapper would run all 316 nested proofs. No database, Redis or
other container was created or reused; no port or service on another lane
was modified. The private scratch trees, diagnostic units and their cgroups
were verified absent after replay. The 123 original files in the r4i
receipt tree were unchanged by SHA-256 comparison.

**Judgement: design-level consultation before the next candidate.** Broker
provisioning and making the posture oracle check the owned child are bounded
harness fixes. The native-policy regression needs an explicit choice about
preserving the boundary while exercising real multiprocessing shared state:
move the affected proofs into an independently governed helper process, or
replace the test transports with equivalent non-FFI IPC and retain the
proofs' original semantics. Do not weaken the guard to make the suite green.
