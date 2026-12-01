# F5 release resource ownership

Use `python -m ops.testing.release_retirement` for a **new** isolated run. The
historical F5 receipt scripts and their running directories are not a source of
ownership for this entry. An old worktree, cache, log, database or volume may
not be claimed simply because its name matches.

Before starting its workloads, the release supervisor runs:

```
python -m ops.testing.release_retirement begin DELIVERY NEW_SCRATCH EXTERNAL/initial.json
```

Use canonical absolute paths, an existing private receipt directory, a clean
delivery checkout, and an absent scratch directory. `begin` records the
delivery checkout and creates an independent detached exact Git clone. It
inventories ignored/untracked Git status **and** filesystem entries (including
empty directories), and records the identities of the private clone, its Git
administration, and scratch. Existing delivery Git administration is retained.
Repository names, suffixes and ownership by the same Unix account are not
proof of ownership by the run.

Use `issue DELIVERY SCRATCH LAST.json --root ROOT --path RELATIVE --source FILE
--next-receipt NEXT.json` to create further artifacts. Each allocation is
exclusive and issues a new immutable external receipt. An existing output or
an output written by an uninstrumented tool cannot be adopted. Keep such tools'
temporary data outside these retirement roots, under their own ownership
protocol. Missing/substituted objects, links and unregistered entries refuse.
Use `check DELIVERY SCRATCH LAST.json` before external retirement effects, and
`retire DELIVERY SCRATCH LAST.json` to remove the registered files, then the
empty directories. The receipt directory supplies the exclusive run lock;
this is not a guarantee about a privileged process ignoring that lock.

For a broker-backed batch, execute `bash ops/testing/release_broker.sh COMMAND
[ARG ...]` from its systemd unit. The run label and exact container, mount,
volume and attachment receipts must all match **before** the first removal;
the volume is checked again before it is deleted. On refusal preserve the
resources for the operator. Neither command runs the release census or pushes.
