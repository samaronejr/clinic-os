#!/bin/bash
# Native KEK release entrypoint. Both modes use the same immutable gate driver.
set -euo pipefail
umask 077
[[ $# = 4 ]] || { echo 'usage: kek_release_chain.sh LEDGER PRODUCT_SHA EVIDENCE_CODE_SHA --stop-before-sc5|--release' >&2; exit 64; }
root=$1; subject=$2; tools=$3; mode=$4
[[ $mode = --stop-before-sc5 || $mode = --release ]]
[[ $subject =~ ^[0-9a-f]{40}$ && $tools =~ ^[0-9a-f]{40}$ ]]
[[ $root = /* && $(realpath -m -- "$root") = "$root" && ! -e $root && ! -L $root ]]
head=$(git rev-parse HEAD)
dirty=$(git status --porcelain)
[[ $head = "$subject" && -z $dirty ]]
rel=.omo/evidence/clinic-ops-premium-intelligence/kek-consult/r4j-seal
[[ $(git cat-file -t "$tools") = commit ]]
[[ $(git rev-list --parents -n 1 "$tools") = "$tools $subject" ]]
if ! git diff --quiet "$subject" "$tools" -- . ":(top,exclude)$rel/"; then
  echo 'refusing a controller commit with changes outside the evidence directory' >&2
  exit 1
fi
mkdir -m 700 -- "$root" "$root/controller"
git ls-tree -z "$tools:$rel" |
  while IFS= read -r -d '' entry; do
    name=${entry#*$'\t'}
    if [[ $name =~ ^[a-z][a-z0-9_]*\.py$ ]]; then
      [[ $entry = '100644 blob '* ]]
      git cat-file blob "$tools:$rel/$name" >"$root/controller/$name"
      chmod 400 "$root/controller/$name"
    fi
  done
printf '%s\n' "$tools" >"$root/controller-commit"
exec "$PWD/.venv/bin/python" -I -B "$root/controller/release_launcher.py" "$root" "$subject" "$mode"
