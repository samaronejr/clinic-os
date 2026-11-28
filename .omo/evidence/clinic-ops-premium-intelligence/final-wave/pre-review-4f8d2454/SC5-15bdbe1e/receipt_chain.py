"""Derive qualification status from native gate receipts, never unit state."""
import json
import re
import sys
from pathlib import Path

GATES = (
    "reference", "positive", "listener", "parent", "decision", "mutations",
    "recorder", "canary-first", "canary-last", "static", "isolation", "origin", "sc5",
)
ARTIFACTS = {
    "reference": ("counts.json", "reference.txt", "socket-base.json", "socket-retired.json", "receipt-regression.json"),
    "positive": ("custody.json", "handoff-summary.json"),
    "listener": ("listener.json",),
    "parent": ("reviewed.json", "successor.json"),
    "decision": ("decision-mutations.json", "hidden-redis.json", "long-negative.json"),
    "mutations": ("mutation-summary.json",),
    "recorder": ("controls.json",),
    "canary-first": ("canary.json",), "canary-last": ("canary.json",),
    "static": ("sources.json", "census.json"), "isolation": (),
    "origin": ("origins.json",), "sc5": ("interpreter.json", "id-equality.json"),
}
for _g in ("positive","listener","mutations","recorder","canary-first","canary-last","isolation","sc5"):
    ARTIFACTS[_g] += ("socket-base.json", "socket-retired.json")
for _g in ("positive","sc5"):
    ARTIFACTS[_g] += ("socket-paths.json",)
PYTEST = {"positive": 0, "listener": 1, "mutations": 1, "recorder": 1,
          "canary-first": 0, "canary-last": 0, "isolation": 0, "sc5": 0}
ROOT_ARTIFACTS = {
    "positive": ("focused.json", "focused.xml", "handoff.json", "deadline.json"),
    "recorder": ("recorder.json", "recorder.xml"),
    "mutations": ("mutations.json",), "origin": ("catalog-origins.json",),
}


class ReceiptError(ValueError):
    pass


def require(value, label):
    if not value:
        raise ReceiptError(label)


def artifact(root, name):
    p = root / name
    require(p.is_file() and not p.is_symlink() and p.stat().st_size > 0, str(p))
    return p


def derive(root, gates, finishing=None):
    """`finishing` reads the caller's provisional exit, before its atomic commit."""
    freeze = json.loads(artifact(root, "freeze.json").read_bytes())
    sha, tree = freeze["sha"], freeze["tree"]
    require(all(re.fullmatch("[0-9a-f]{40}", v) for v in (sha, tree)), "freeze identity")
    require(gates == GATES[:len(gates)] and (finishing is None or
            (gates and finishing == gates[-1])), "not an ordered prefix")
    admitted = {}
    previous_finish = 0
    for g in gates:
        d = root / ("gate-" + g)
        rid = artifact(d, "run-id").read_text().strip()
        require(re.fullmatch("[0-9a-f]{32}", rid) and rid not in admitted.values(), g + " invocation")
        require(artifact(d, "tree").read_text().strip() == tree, g + " tree")
        end = artifact(d, "exit.pending" if finishing == g else "exit")
        require(end.read_bytes() == b"0\n", g + " native gate exit")
        require(previous_finish <= (d / "run-id").stat().st_mtime_ns <= end.stat().st_mtime_ns,
                g + " out-of-order receipts")
        previous_finish = end.stat().st_mtime_ns
        h = json.loads(artifact(d, "host.json").read_bytes())
        require((h.get("sha"), h.get("tree"), h.get("run_id"), h.get("unit"), h.get("delegated"))
                == (sha, tree, rid, f"cpi-kek-r4i-roles-{g}-{sha[:8]}.service", True),
                g + " host identity")
        for n in ARTIFACTS[g]:
            artifact(d, n)
        for n in ROOT_ARTIFACTS.get(g, ()):
            artifact(root, n)
        if g in PYTEST:
            require(artifact(d, "pytest.exit").read_text().strip() == str(PYTEST[g]), g + " pytest exit")
            for n in ("junit.xml", "phases.json"):
                artifact(d, n)
        if g == "sc5":
            require(artifact(root, "full.started").read_text().strip() == rid, "SC-5 admission")
        with artifact(d, "log").open("rb") as log:
            marker = f"R4I GATE {g} PASSED {sha}\n".encode("ascii")
            require(sum(line == marker for line in log) == 1, g + " missing or duplicate PASS")
        admitted[g] = rid
    return {"schema": 1, "sha": sha, "tree": tree, "receipts": admitted,
            "verdict": "PASS" if gates == GATES else "PREFIX"}


def sealed(root):
    observed = derive(root, GATES)
    require(json.loads(artifact(root, "chain-PASS.json").read_bytes()) == observed, "aggregate seal")
    return observed


def main(args):
    op, loc, *rest = args
    root = Path(loc)
    if op == "sealed" and not rest:
        return sealed(root)
    if op == "all" and not rest:
        return derive(root, GATES)
    require(len(rest) == 1 and rest[0] in GATES and op in ("before", "through", "finishing"),
            "unknown receipt operation")
    g = rest[0]
    gates = GATES[:GATES.index(g) + int(op != "before")]
    outcome = derive(root, gates, g if op == "finishing" else None)
    if op == "finishing" and g == "sc5":
        with (root / "chain-pass.pending").open("x") as f:
            json.dump(outcome, f, sort_keys=True)
            f.write("\n")
    return outcome


if __name__ == "__main__":
    try:
        result = main(sys.argv[1:])
    except (OSError, ValueError, KeyError, TypeError) as err:
        print("R4I RECEIPTS FAIL:", err, file=sys.stderr)
        raise SystemExit(1)
    print("R4I RECEIPTS", result["verdict"], len(result["receipts"]), result["sha"])
