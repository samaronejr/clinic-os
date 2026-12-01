# R9e mechanical launcher replacements

The three commits are local prep only. Do not launch qualification or edit
`interop.0007` until the rollback decision authorizes it. Keep the failed run,
its launcher snapshot, and historical evidence unchanged.

For a future authorized attempt, overlay `reference-proof.py`, `seal.py`,
`seal_counts.py`, `append-claim.py`, and `deliver-after.sh` onto the successor
launcher bundle; take the unchanged scripts and selectors from the existing
bundle. The Python helpers must be siblings of `qualify.sh` and `deliver.sh`;
the unit waiter must be a sibling of `deliver.sh`. Do not run these launchers
from this source directory. The new qualification and delivery launchers will
also need to bind the whole exact successor commit chain to reviewed
`6f2c186d`, rather than require it to be the immediate parent.
