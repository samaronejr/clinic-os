# KEK binding r4i — failed SC-5 diagnosis

Candidate `50143e92343ea31f19e6577ed38ba2a5a7716d64` (tree
`1f891786170834f304000a824b02a3ad8072ec18`), direct parent `a8b64f3e`,
published r4h baseline `ee79bbe27c48c16b48d267272b73bd81aefe3369`.
This diagnosis is not replacement release evidence.

## Exact outcomes

| Expected IDs | Passed | Failed calls | Setup/teardown errors | Skipped | Missing | Extra | Duplicate |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 16,760 | 16,749 | 11 | 0 | 0 | 0 | 0 | 0 |

The `journalctl --user -u cpi-kek-r4i-roles-sc5-50143e92` start entry points
to the **roles** run directory,
`/run/user/1000/cpi-kek-r4i-roles-01a20d6b/release-psp/` (hereafter the
release directory), not the previous attempt under
`/run/user/1000/cpi-kek-r4i-01a20d6b/release-deadline/`.
The prior reference's 16,741 distinct IDs are a strict subset of the new
reference: 17 native-role and two owned-reap-control IDs were added
(`exact.py:32–42`). Independent enumeration found exact set equality among
`gate-reference/reference.txt`, JUnit testcase names and phase keys. Setup
and teardown passed for all 16,760. The 11 failed call phases agree with
JUnit; hashing the full raw parameterized selectors from the pytest log
matches every redacted negative JUnit name. `full.started`, `gate-sc5/run-id`,
the JUnit suite name and `gate-sc5/unit.json` agree on invocation
`d3e456d19edc47f3918b894eced1dfff`. The unit journal records one start.

Pytest exited 1 after 14,222.96 seconds with **93.59%** coverage (threshold
90%). The unit ran 3h57m28s wall time and consumed 1h54m58.915s CPU, with
2.3G memory peak and 329.9M swap peak; it exited normally with status 1
(`exit-code`), not by signal, OOM, or timeout.

| Retained input | SHA-256 |
| --- | --- |
| `gate-reference/reference.txt` | `acb3040e9e0671355fe2728622164a37142c2d9f2ef991398f0486653294e4f0` |
| `gate-sc5/junit.xml` | `bc8e8b37c3fb1a72fb3ac653d304de60aa1a2b0e386a30d70cb03832c75cb55c` |
| `gate-sc5/phases.json` | `893e75677887a0a9468246e6f76fa1df56cc0d15ca6b82f7a24782ffd4c68c67` |
| `gate-sc5/log` | `bf6044ba87e8135b925b1b14877005755771faacf022b60185fcf69f26a4c53c` |

## Every negative ID

All 11 are failed **calls** in `tests/browser/test_browser_settings.py`.
Each raised exactly **`OSError: AF_UNIX path too long`** at
`server.bind(str(socket_path))`, before the intended assertion or attestation
exchange. Prefix each selector below with `tests/browser/test_browser_settings.py::`.
There are no errored or missing IDs.

| Selector | Source line | `gate-sc5/log` traceback lines |
| --- | ---: | ---: |
| `test_browser_environment_is_closed_synthetic_and_claim_bound[unknown-key]` | 140 | 237–264 |
| `test_browser_environment_is_closed_synthetic_and_claim_bound[wrong-host]` | 140 | 265–292 |
| `test_browser_environment_is_closed_synthetic_and_claim_bound[shared-project]` | 140 | 293–320 |
| `test_browser_environment_is_closed_synthetic_and_claim_bound[shared-database]` | 140 | 321–348 |
| `test_browser_environment_is_closed_synthetic_and_claim_bound[fixed-secret]` | 140 | 349–376 |
| `test_browser_environment_is_closed_synthetic_and_claim_bound[owner-role]` | 140 | 377–404 |
| `test_browser_environment_is_closed_synthetic_and_claim_bound[permissive-tls]` | 140 | 405–432 |
| `test_browser_environment_is_closed_synthetic_and_claim_bound[timeout-four]` | 140 | 433–460 |
| `test_browser_environment_is_closed_synthetic_and_claim_bound[live-mode]` | 140 | 461–488 |
| `test_browser_rpc_receives_one_canonical_reserved_attestation` | 194 | 489–502 |
| `test_browser_settings_import_uses_only_attested_app_runtime` | 227 | 503–522 |

## Classification and controlled replay

**11/11: release harness temp-path regression, exposing a latent pathname
limit in unchanged tests.** The roles `environment:31` exports
`TMPDIR=/tmp/cpi-kek-r4i-roles-01a20d6b`; `release-psp/gate.sh:11` sources it
and `suite.sh:4,63` supplies no `--basetemp`. Pytest used a 60-byte session
base ending in `/pytest-of-samarone/pytest-50`. All observed paths
(`tmp_path / "ledger-rpc.sock"`) are 108 bytes; for example:

```text
/tmp/cpi-kek-r4i-roles-01a20d6b/pytest-of-samarone/pytest-50/test_browser_environment_is_cl0/ledger-rpc.sock
```

The Linux pathname socket allows 107 pathname bytes before its terminator.
The previous launcher's root omitted `-roles` (six bytes shorter);
the same suffix under that root would be 102 bytes. The browser-settings
test file has the same Git blob `7ea4b69f34308d6e22483a6664e42c111937f5df`
on `ee79bbe2`, `a8b64f3e` and `50143e92`. The published
`final-wave/pre-review-4f8d2454/SC5-ee79bbe2/phases.json.gz` and the
`a8b64f3e` SC-5 phase receipt both show all 11 passing. The limit is
pre-existing; these failures were not present in either recorded run.

Only these 11 selectors were replayed, serially, using each detached SHA in
one mode-0700 owned scratch clone. The diagnostic used the lane's Python
and a disposable local PG 16.14 container with its own non-5432 port inside
and a Docker-assigned non-5432 loopback port outside. The selectors do not
request Django database access; no DB pytest or existing lane container
was used. Both revisions had identical results with only pytest base-path
length varied:

| Revision | 60-byte `--basetemp` (108-byte sockets) | 19-byte `--basetemp` (67-byte sockets) |
| --- | --- | --- |
| `50143e92` | 11/11 same exception | 11/11 passed |
| `ee79bbe2` | 11/11 same exception | 11/11 passed |

This deterministic reproduction does not require any F5/UAS interference.
Concurrent work might affect elapsed time or resource use, but none of
these failures is a collision, timeout or starvation. The failure is not
caused by the native roles or arming finder, workload split, reaping oracle,
Redis preflight logic, or receipt accounting. **All 44 prior negative IDs
now pass all three phases**. SC-5 `host.json` records digest-verified Redis
7.4.11 private startup/ping and worker endpoint ping, without a PSP
override. Both canaries passed 75/75, but neither selected any of the
11 pathname-sensitive IDs. These receipts explain why admission was green.

## Downstream results

All 12 prerequisite exit files are `0`. User journals for the four
`cpi-kek-r4i-roles-*-50143e92` units record this sequence on
November 28, 2026 (UTC−03:00):

| Unit | Exit time | Cause |
| --- | --- | --- |
| `sc5` | 08:17:57 | `gate-sc5/pytest.exit=1`; `suite.sh:5–12,63` rejects it before the post-success lifecycle and trigger checks. `gate-sc5/exit=1`; no chain PASS seal. |
| `release` | 08:17:57 | The `systemd-run --wait` at `chain.sh:36–38,47` returns the SC-5 status; the trap persists `chain.exit=1` and logs `R4I RELEASE GATES EXIT=1` (`chain.sh:9–20`). |
| `witness` | 08:17:58 | Successfully wrote the matching native manager receipt with `state=failed`, `code=1` (`CLD_EXITED`), `status=1`, `result=exit-code`; then returned that witnessed status (`observe.py:17–27`). Journal: `R4I NATIVE SYSTEMD RESULT 1`. |
| `publish` | 08:17:59 | Journal: `R4I PUBLICATION WITHHELD: chain failed`. The `chain.exit` check (`publish_when_ready.sh:11`) exits before the publisher at line 20. |

All three downstream nonzero exits were cascades from SC-5; there is no
independent release, witness, publication, or receipt defect in these
observed exits.

**Judgement: bounded harness fix, not a new design consultation.** Give the
release pytest invocation a short, private `--basetemp` with socket path
headroom, separate from the longer `TMPDIR` that stages Redis. Exercise
these pathname-sensitive IDs under the exact launch geometry before
admitting a future SC-5. Keep the original isolation and receipt checks.

The disposable scratch and Docker container were removed (Docker destroy
event and no remaining matching cgroup). All 234 original roles-release
files matched their pre-diagnosis SHA-256 fingerprints. No source, branch
or remote was modified; no gate was restarted or publication attempted.
