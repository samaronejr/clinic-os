# KEK r4i repair decision (orchestrator, 2026-11-28)

This is the orchestrator's own best-judgment choice under the owner's "consult after more than 5 failures" rule. The owner did not approve it and may override it. Inputs: `r4i-a8b64f3e/DIAGNOSIS.md`, `architect-r4i.md` and `ultrabrain-r4i.md`. `a8b64f3e` stays held and unpublished.

## Where the consults disagree, and the choice

- **Native policy.** The architect proposes in-process recorded grants: `multiprocessing.sharedctypes` from four recorded caller files, with `dlopen(None)` admitted under the grant. Ultrabrain proposes a process split: arm the unchanged strict guard only at the protected entry points, and run the two shared-memory proofs as contained workloads outside the guarded interpreter.
- **Chosen: ultrabrain's process split.** Reasons:
  - It keeps "no loader or symbol lookup is exempted" true, so there's no new exemption to defend.
  - Ultrabrain showed in one interpreter that the real constructors and a cold no-loader rule can't both hold. A frame-identity grant doesn't make the resulting object integer-only.
  - It also fixes the non-pytest regression ultrabrain reproduced: a cold `ops.perf` import installs the policy, so `Value`/`Array` fail outside pytest.
  - It was demonstrated feasible in a disposable delegated unit with the two unchanged proof bodies.

## Taken from both

1. **Native roles.**
   - Replace activation on any `ops.testing` import with monotonic pre-import arming of the same strict guard for the protected roots: `kill_domain_client`/`pidfd_command`, `renewal_runner`, `ci_pytest`, `ci_pytest_plugin`, and project pytest startup, including nested pytest.
   - There is no test-name allowlist, env opt-out or disarm. Neutral imports (`runtime_paths`, `isolation_common`) install nothing.
   - The PSP and perf proofs keep their public test IDs and assertions. They run their fixed bodies through `pidfd_command` as normal contained workloads and return typed facts only.
   - PSP uses a self-only fault signal.
2. **cffi (from the architect).** Add `cffi`/`_cffi_backend` to the names refused for first-party requesters.
3. **Release claim (both).**
   - The hook is a tripwire for drift, not a sandbox. Disclose in `docs/SECURITY.md` (with its phrase pins) and the claim that it doesn't mediate cffi, already-resolved native callables, `os`/`signal` built-ins or exec'd helpers.
   - The claim covers reviewed KEK code with trusted boot, not adversarial same-uid tests. Its "Not claimed" items follow ultrabrain section 3.
   - Correct the one wrong r8 sentence ("a per-test check that pytest has no children").
4. **Reaping oracles (both agree).**
   - Use the owned-family identity oracle from ultrabrain section 2: pinned pidfds, a direct-child `waitid(P_PIDFD, ..., WNOWAIT)` that returns `None` before and raises `ECHILD` after, `POLLHUP` on each pinned member, generation removal, and protocol plus writer EOF.
   - Add a live foreign sentinel and a `WNOWAIT`-held foreign-zombie sentinel, as r8 required.
   - The leader-first fixture becomes sole-reader.
   - `test_posture_birth_custody` calls `run_orphan()` directly under runner spies.
   - Fix the wrong-parent inner-PID queries at `test_posture_birth_custody.py:63-68` and `test_posture_signal_native.py:37-42`.
   - No `waitpid(-1)` in pytest.
5. **Redis (both agree).** Stage the digest-verified lane-private `redis-server` on the effective PATH of the SC-5 unit. Check version and readiness at the `exact.py host` step, before `full.started` is written. Fixtures keep failing closed and `CLINIC_BROKER_GATE=required` stays.
6. **Fourth native failure (architect).** Verify `test_full_run_reports_every_scenario_and_fairness` under the new roles.
7. **Shared-process canary gate before SC-5 (architect).** The sentinels, the two proof tests and the lane tests run in one pytest process, in both orders.
8. **Mutations (ultrabrain section 3 table).** Each must go red when reverted:
   - restoring unconditional install;
   - allowing one protected loader event;
   - the PSP duplicate effect or lost increment;
   - the perf double count;
   - restoring the global wait with sentinels;
   - a withheld targeted reap;
   - an early writer EOF;
   - a second gate reader;
   - `run_orphan` legacy routing or a changed timeout;
   - a hidden `redis-server` with a healthy endpoint.
9. **Gate order.** Targeted positives and mutations, then the canary gate, then one new serialized exact-SHA SC-5, with independent ID and phase equality (16,741 plus any added IDs), coverage, and post-run guard and cleanup receipts. Nothing from `a8b64f3e` carries over.
