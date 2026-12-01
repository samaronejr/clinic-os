"""Append only the R9e successor section after a successful remote readback."""

import fcntl
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

run = Path(sys.argv[1]).resolve(strict=True)
ev = run / "evidence"
out = run / "delivery"
claim = run.parent.parent.parent / "F5-CONSENT-CLAIM.md"
release = run / "release"


def digest(data):
    return hashlib.sha256(data).hexdigest()


verdict = json.loads((ev / "qualification-done.json").read_bytes())
sha, tree, invocation = (verdict[k] for k in ("sha", "tree", "invocation"))
assert (out / "remote-after.txt").read_text() == f"{sha}\trefs/heads/ulw/cpi-h-f5-consent\n"
assert verdict["all_passed_once"] and verdict["privacy_verified"]
assert (run / "qualify.exit").read_text().strip() == "0"
clock_refs = []
for file in ("clock_catalog_inventory.json", "clock_opaque_allowlist.json"):
    path = "tests/scheduling/" + file
    before = subprocess.check_output([
        "git", "-C", release, "show", f"6f2c186d06c37e35d80e529d47cb4c414c98bc4a:{path}",
    ])
    after = (release / path).read_bytes()
    clock_refs.append(f"`{file}`: `{digest(before)}` → `{digest(after)}`")
budget = json.loads((ev / "budget-before.json").read_bytes())
medium = json.loads((ev / "medium-entry.json").read_bytes())["identity"]
counts = ", ".join(f"{name} {size:,}" for name, size in verdict["cohort_counts"].items())
partitions = verdict["native_execution"]["native"]
stamp = datetime.now(UTC).isoformat(timespec="seconds")
relative = run.relative_to(claim.parent)
mark = "## R9e — decided-only portability and content-free evidence"
record = f"""

{mark}

The reviewed/rejected base was `6f2c186d06c37e35d80e529d47cb4c414c98bc4a`; its verdict and evidence were not rewritten. The unchanged divergent `07dd688ac617c063b35b6fd38a21cce1ae692666` remains under `backup/f5-07dd688a` and the original local lane branch. It contains explicit-choice form handling, rejection projection, race fixtures and scoped cleanup/broker changes; it was not merged. R9e is `{sha}`, tree `{tree}`, qualification invocation `{invocation}`, release namespace `{relative}/evidence`. A normal fast-forward and independent readback matched `{sha}` at {stamp} (`delivery/remote-after.txt`).

**Orchestrator decisions (not owner approval).** Permit an ordinary, filtered export even after withdrawal: only human-decided protected history leaves, whether or not the patient presently consents. Keep the seven decision-bearing relations; withhold approved action proposals and reviewed scribe drafts along with other machine-only rows. Rejected extraction preserves decision actor/time and not discarded content; filed observations, manual units and ordinary attachments remain in scope. Migration `interop.0007` freezes decided keys at claim, requires exact worker attestation and seals an empty pending list. It refuses in-flight upgrades or reversals. The ZIP manifest records count and SHA-256, not an origin-key inventory. `ready` requires checking all persisted parts against the verified portable ZIP through the requester’s sealed reader before commit. The HTTP refusal gate, materialization boundary, and original access decision remain unchanged; missing, malformed, or old nonempty proof remains refused (`ACCESS-DECISIONS-SUCCESSOR.md`). No new route, grant, model state, or live-data authority was added.

**Rollback (orchestrator decision, not owner approval).** `interop.0007` now uses `0006`'s own populated-install refusal before its first reverse operation. On populated installs reversing `interop.0007` or `ai.0024`–`ai.0026` requires restore; on unused installs the direct `0007` reversal remains supported. This carries forward the existing rollback convention without whole-plan hooks. The forward definition and enterprise rollback oracle are unchanged.

**Evidence privacy.** The three source parametrizations use stable labels; 20 historical hashes map one-to-one and 19 newly collected controls are explicit in `native-reference-proof.json`. Both JUnit and collection report only hash identities. Stock raw JUnit stays in a Linux memory file; pytest console and cache are not retained. Typed fields and format-based checks (not an identifier registry) reject unsafe paths and content in verify and over the exact retained artifact inventory before seal. A reviewer can correlate names against their own checkout at the pinned commit. The contaminated R9d originals remain restricted and unchanged; they are not described as sanitized.

The live `split_part(text, text, integer)` case was retired because the R9e portable guard no longer splits origin strings when sealing. The function still exists in PostgreSQL; it is no longer reachable in the reviewed clock graph. The live F5 mutation cases now derive from the reviewed graph that the database tests independently check. The old dependency remains covered by the historical rollback-graph controls. The retired identity is disclosed explicitly in the clock and native census reconciliation, not silently dropped.

**Verification and scope.** Passing cohorts: {counts}. The one native census had {partitions['memory']['passes']:,} memory and {partitions['broker']['passes']:,} broker passes; there were no skips or duplicate outcomes. The exact query budget matched all nine controls before and after native, never increasing the limit. Render measure was {budget['renders']:,} / {budget['render_limit']:,}, {budget['models']} models, state `{budget['state_sha256']}`; both ACLs matched {budget['acl_count']:,} rows (`{budget['acl_sha256']}`), triggers `{budget['trigger_counts']}`, and posture passed. Of {budget['deployed_count']} bound definitions only `{budget['changed_function']}` changed: `{budget['old_function_sha256']}` → `{budget['new_function_sha256']}`. Pins: {'; '.join(clock_refs)}. The current graph’s 305 cases were checked at R9e; the 126 historical graph removals and four opaque removals were replayed in the historical schema without counting them as current coverage.

The orchestrator chose the AI early stop and one native census; the reader pre-census, storage-medium panel, pilot, and browser suites were not repeated. The retained storage basis was re-attested on the new 4 GiB tmpfs over all {medium['settings_count']} settings, SHA-256 `{medium['settings_sha256']}`. Static, migration upgrade/drift, native controls, historical SQL and post-native gates passed before publication. `qualification-done.json` SHA-256 `{digest((ev / 'qualification-done.json').read_bytes())}` and `pre-push.sha256` SHA-256 `{digest((ev / 'pre-push.sha256').read_bytes())}` bind the exact evidence. This is synthetic qualification, not a fresh independent gate-review verdict, owner acceptance, a hosted CI/browser pass or live deployment authority.
""".encode()
with claim.open("a+b") as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    stream.seek(0)
    original = stream.read()
    assert mark.encode() not in original and original.endswith(b"\n")
    stream.write(record)
    stream.flush()
    os.fsync(stream.fileno())
    stream.seek(0)
    assert stream.read() == original + record
with (out / "claim-appended.json").open("x") as stream:
    json.dump({
        "sha": sha, "prefix_sha256": digest(original), "append_sha256": digest(record),
        "start_line": original.count(b"\n") + 3,
        "end_line": (original + record).count(b"\n"),
    }, stream, sort_keys=True)
print(f"F5 R9E CLAIM APPENDED {sha}")
