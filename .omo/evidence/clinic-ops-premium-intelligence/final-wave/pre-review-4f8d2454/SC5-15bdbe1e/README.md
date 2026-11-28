# KEK r4i local synthetic release

Run `python -I -B roles_replay.py` from a Git repository containing this product and the published r4h evidence commit. Run `sha256sum --strict --check SHA256SUMS` in this directory. Only the single native SC-5 is used to reconstruct the five-field manifest; historical, targeted, canary, and mutation records contribute no release rows. The `held-*` records select expected tests and preserve the negative history, not a successful SC-5 for their SHA.

The process split is the orchestrator's decision, not an owner approval or an in-process native grant. The evidence is scoped to reviewed code, trusted startup, and local synthetic data. The native guard is a tripwire, not a sandbox. The separate post-cleanup publication receipt binds the remotely read refs and the resource ledger.
