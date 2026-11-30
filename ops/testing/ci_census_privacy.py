"""Fail closed over content-free serial census artifacts."""

from __future__ import annotations

import html
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Final, Never
from urllib.parse import unquote

from ops.testing.isolation_common import IsolationError

CASE: Final = re.compile(r"sha256-[a-f0-9]{64}")
_RAW_ID: Final = re.compile(r"\btest_[A-Za-z0-9_]+\[")
_FIXTURE_LABEL: Final = re.compile(r"(?i)\b(?:sint[eé]tic[oa]|synthetic)[-_][0-9]+\b")
IDENTIFIER_LENGTHS: Final = frozenset({11, 15})
_STORED_SHAPE: Final = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    + "|".join(
        rf"(?:[0-9][\s./-]*){{{length - 1}}}[0-9]"
        for length in sorted(IDENTIFIER_LENGTHS)
    )
    + r")(?![A-Za-z0-9])"
)
_PHASE_LINE: Final = re.compile(
    r"ci-pytest census (?:reference|memory|broker): exit=[0-5]\n"
)
PHASE_LINE: Final = "ci-pytest census {phase}: exit={status}\n"
UNION_LINE: Final = (
    "ci-pytest serial census: {{'memory': {memory}, 'broker': {broker}}}\n"
)
CENSUS_FILES: Final = frozenset(
    {"reference.json", "memory.json", "memory.xml", "broker.json", "broker.xml"}
)
_SUFFIXES: Final = frozenset(
    {
        ".args",
        ".csv",
        ".exit",
        ".invocation",
        ".json",
        ".log",
        ".path",
        ".sha",
        ".sha256",
        ".tree",
        ".tsv",
        ".txt",
        ".xml",
    }
)
_ESCAPE: Final = re.compile(r"\\(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]+)")
_COUNT_PROPERTIES: Final = frozenset({"queries", "shared_fences", "final_batches"})
_ROUTE: Final = re.compile(r"config\.urls(?:_realtime)?:[a-zA-Z0-9_:.<>/+\-]+")
_TIMING: Final = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_XML_ATTRIBUTES: Final = {
    "testsuites": frozenset(),
    "testsuite": frozenset({"tests", "failures", "errors", "skipped", "time"}),
    "testcase": frozenset({"name", "time"}),
    "properties": frozenset(),
    "property": frozenset({"name", "value"}),
    "failure": frozenset(),
    "error": frozenset(),
    "skipped": frozenset(),
}
_HTTP_MIN: Final = 100
_HTTP_MAX: Final = 599


def _fail() -> Never:
    # Report neither the offending value nor a user-controlled filename.
    message = "census privacy: uninspectable or unsafe artifact"
    raise IsolationError(message)


def inspect_text(value: str) -> None:
    """Scan complete evidence text and each of its decoded forms."""
    for _ in range(10):
        # Search from every numeric boundary, not just the start of the
        # maximal chain: a nearby number or decimal point is not a shield.
        if (
            _RAW_ID.search(value)
            or _FIXTURE_LABEL.search(value)
            or _STORED_SHAPE.search(value)
        ):
            _fail()
        decoded = _ESCAPE.sub(_unescape, html.unescape(unquote(value)))
        if decoded == value:
            return
        value = decoded
    _fail()


def _unescape(match: re.Match[str]) -> str:
    token = match.group()
    if token.startswith("\\u"):
        return chr(int("0x" + token[2:], 0))
    payload = token[2:]
    if len(payload) % 2:
        return token
    decoded = bytes.fromhex(payload).decode("utf-8", errors="replace")
    # A bytea marker is itself a boundary, even when the next decoded pass
    # joins the digits directly to adjacent label text.
    if _STORED_SHAPE.search(decoded):
        _fail()
    return decoded


def _json(value: object) -> None:
    if isinstance(value, str):
        inspect_text(value)
    elif isinstance(value, dict):
        for key, field in value.items():
            inspect_text(key)
            _json(field)
    elif isinstance(value, list):
        for field in value:
            _json(field)


def _xml(text: str) -> ET.Element:
    if "<!" in text:
        _fail()
    return ET.fromstring(text)  # noqa: S314 - reject declarations above


def _inspect_xml(text: str) -> None:
    doc = _xml(text)
    if doc.tag not in ("testsuite", "testsuites") or not list(doc.iter("testsuite")):
        _fail()
    for node in doc.iter():
        if (
            node.tag not in _XML_ATTRIBUTES
            or set(node.attrib) != _XML_ATTRIBUTES[node.tag]
            or (node.text or "").strip()
            or (node.tail or "").strip()
        ):
            _fail()
        if "time" in node.attrib and not _TIMING.fullmatch(node.attrib["time"]):
            _fail()
        if node.tag == "testsuite" and not all(
            re.fullmatch(r"[0-9]+", node.attrib[k])
            for k in ("tests", "failures", "errors", "skipped")
        ):
            _fail()
        if node.tag == "testcase" and not CASE.fullmatch(node.attrib["name"]):
            _fail()
        for key, value in node.attrib.items():
            inspect_text(key)
            inspect_text(value)
        if node.tag == "property" and not _property_is_safe(
            node.attrib["name"], node.attrib["value"]
        ):
            _fail()


def _inspect_file(path: Path) -> None:
    if not path.is_file() or path.suffix not in _SUFFIXES:
        _fail()
    text = path.read_bytes().decode("utf-8")
    if "\0" in text or (path.suffix == ".log" and not _PHASE_LINE.fullmatch(text)):
        _fail()
    inspect_text(text)
    if path.suffix == ".json":
        _json(json.loads(text))
    elif path.suffix == ".xml":
        _inspect_xml(text)


def _walk_error(_: OSError) -> Never:
    _fail()


def inspect_artifacts(root: Path) -> None:
    """Require inspectable UTF-8 artifacts; require hash-only JUnit case names."""
    try:
        if not root.is_dir() or root.resolve() != root.absolute():
            _fail()
        for directory, dirs, files in os.walk(root, onerror=_walk_error):
            for name in [*dirs, *files]:
                inspect_text(name)
                if (Path(directory) / name).is_symlink():
                    _fail()
            for name in files:
                _inspect_file(Path(directory) / name)
    except (OSError, ValueError, ET.ParseError, RecursionError):
        _fail()


def inspect_census(root: Path, expected: set[str] | None = None) -> None:
    """Refuse any unrecognized files or paths in a cohort root."""
    try:
        files = {path.name for path in root.iterdir()}
        if not files <= CENSUS_FILES or (expected is not None and files != expected):
            _fail()
        if any(not path.is_file() or path.is_symlink() for path in root.iterdir()):
            _fail()
        inspect_artifacts(root)
    except OSError:
        _fail()


def verify_transcript(root: Path, name: str, counts: dict[str, int]) -> None:
    """Recompute every retained reporter line from the verified cohort."""
    try:
        for phase in ("reference", "memory"):
            log = root / f"{name}-{phase}.log"
            if log.read_bytes() != PHASE_LINE.format(phase=phase, status=0).encode():
                _fail()
        if (root / f"{name}-union.txt").read_bytes() != UNION_LINE.format(
            **counts
        ).encode():
            _fail()
    except OSError:
        _fail()


def _property_is_safe(name: str, value: str) -> bool:
    if name in _COUNT_PROPERTIES:
        return bool(re.fullmatch(r"[0-9]{1,8}", value))
    if name != "resolved_requests":
        return False
    reached = json.loads(value)
    if not isinstance(reached, dict) or not all(
        _ROUTE.fullmatch(route) and type(code) is int and _HTTP_MIN <= code <= _HTTP_MAX
        for route, code in reached.items()
    ):
        _fail()
    return True


def _case(suite: ET.Element, case: ET.Element, node: str, identity: str) -> None:
    unparametrized, marker, params = node.partition("[")
    path, *symbols, function = unparametrized.split("::")
    expected = function + marker + params
    module = ".".join([path.removesuffix(".py").replace("/", "."), *symbols])
    name = identity.rsplit("::", 1)[-1]
    duration = case.get("time", "")
    if (
        case.get("name") != expected
        or case.get("classname") != module
        or not CASE.fullmatch(name)
        or not _TIMING.fullmatch(duration)
    ):
        _fail()
    safe = ET.SubElement(suite, "testcase", name=name, time=duration)
    props = [
        (key, value)
        for field in case.findall("properties/property")
        if _property_is_safe(
            key := field.get("name", ""), value := field.get("value", "")
        )
    ]
    if props:
        prop_node = ET.SubElement(safe, "properties")
        for key, value in props:
            inspect_text(value)
            ET.SubElement(prop_node, "property", name=key, value=value)
    for tag in ("failure", "error", "skipped"):
        if case.find(tag) is not None:
            ET.SubElement(safe, tag)


def rewrite_junit(raw: Path, nodeids: list[str], public: list[str]) -> bytes:
    """Bind raw reporter order to collection, retaining only typed fields."""
    (source,) = _xml(raw.read_text(encoding="utf-8")).iter("testsuite")
    cases = list(source.iter("testcase"))
    counts = ("tests", "failures", "errors", "skipped")
    fields = {k: source.get(k, "") for k in (*counts, "time")}
    if (
        not all(fields[k].isascii() and fields[k].isdecimal() for k in counts)
        or len(cases) != len(nodeids)
        or len(cases) != len(public)
        or int(fields["tests"]) != len(cases)
        or not _TIMING.fullmatch(fields["time"])
    ):
        _fail()
    output = ET.Element("testsuites")
    suite = ET.SubElement(output, "testsuite", fields)
    for case, node, identity in zip(cases, nodeids, public, strict=True):
        _case(suite, case, node, identity)
    wire = ET.tostring(output, encoding="utf-8", xml_declaration=True)
    if not isinstance(wire, bytes):
        _fail()
    return wire


def verify_junit(path: Path, public: list[str]) -> None:
    """Require ordered hash IDs across the independent retained JUnit sink."""
    (suite,) = _xml(path.read_text(encoding="utf-8")).iter("testsuite")
    cases = list(suite.iter("testcase"))
    expected = [node.rsplit("::", 1)[-1] for node in public]
    if (
        int(suite.get("tests", "0")) != len(public)
        or [case.get("name") for case in cases] != expected
        or any(suite.get(key) != "0" for key in ("errors", "failures", "skipped"))
        or any(
            child.tag in ("failure", "error", "skipped")
            for case in cases
            for child in case
        )
    ):
        _fail()


def main() -> int:
    """Run the same read-only privacy gate immediately before a release seal."""
    try:
        (root,) = sys.argv[1:]
        inspect_artifacts(Path(root))
    except (ValueError, IsolationError):
        sys.stderr.write("census privacy: refused\n")
        return 2
    sys.stdout.write("census privacy: verified\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
