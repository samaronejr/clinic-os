"""Fail closed over content-free serial census artifacts."""

from __future__ import annotations

import hashlib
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
# The app keeps only the digits of a CPF/CNS input and drops every other code
# point, so no separator list can describe what it accepts. A unit holding no
# more digits than this, in any decoded form, holds no input the app stores.
DIGIT_LIMIT: Final = min(IDENTIFIER_LENGTHS) - 1
SHAPED_KINDS: Final = frozenset({"cpf", "cns"})
# No digit count recognizes these kinds; only closed evidence fields exclude them.
SHAPELESS_KINDS: Final = frozenset({"rg", "passport", "other"})
# Only a value the seal recomputes may hold more digits, and only as a lowercase
# SHA-1 or SHA-256 digest: bare, prefixed, or as the hash of a node id.
_DIGEST: Final = re.compile(
    r"(?:(?P<path>tests/[a-z0-9_/]+\.py)::sha256-|sha256[-:])?(?P<sha256>[0-9a-f]{64})"
    r"|(?P<sha1>[0-9a-f]{40})"
)
_MANIFEST_LINE: Final = re.compile(r"(?P<digest>[0-9a-f]{64})  (?P<path>[^\n]+)\n")
_PIN: Final = re.compile(r"[0-9a-f]{64}")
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
        ".exit",
        ".invocation",
        ".json",
        ".log",
        ".sha",
        ".sha256",
        ".tree",
        ".txt",
        ".xml",
    }
)
_ESCAPE: Final = re.compile(r"\\(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]+)")
_COUNT_PROPERTIES: Final = frozenset({"queries", "shared_fences", "final_batches"})
_ROUTE: Final = re.compile(r"config\.urls(?:_realtime)?:[a-zA-Z0-9_:.<>/+\-]+")
_COUNT: Final = re.compile(r"[0-9]{1,8}")
_TIMING: Final = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,3})?")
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


def digit_count(value: str) -> int:
    """Count every character that an app CPF/CNS codec could read as a digit."""
    return sum(map(str.isdigit, value))


def inspect_text(value: str) -> None:
    """Refuse one evidence unit unless no decoded form could hold an identifier."""
    digest = _DIGEST.fullmatch(value)
    if digest is None:
        _inspect_free(value)
        return
    if _holds_whole_identifier(value, digest["sha256"] or digest["sha1"]):
        _fail()
    _inspect_free(digest["path"] or "")


def _holds_whole_identifier(unit: str, digest: str) -> bool:
    # The seal recomputes every digest; before it, refuse one the app would
    # accept whole: exactly 11 or 15 digits in the unit or in its digest.
    return bool({digit_count(unit), digit_count(digest)} & IDENTIFIER_LENGTHS)


def _inspect_free(value: str) -> None:
    # The raw form and every decoded form are each one unit under the limit.
    for _ in range(10):
        if (
            digit_count(value) > DIGIT_LIMIT
            or _RAW_ID.search(value)
            or _FIXTURE_LABEL.search(value)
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
    return bytes.fromhex(payload).decode("utf-8", errors="replace")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # A repeated key would hide its first value from every later reader.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        _fail()
    return fields


def _refuse_number(_: str) -> Never:
    # A float, NaN or infinity can spell an identifier's digits.
    _fail()


def _load_json(text: str) -> object:
    return json.loads(
        text,
        object_pairs_hook=_unique,
        parse_float=_refuse_number,
        parse_constant=_refuse_number,
    )


def _json(value: object) -> None:
    if isinstance(value, str):
        inspect_text(value)
    elif isinstance(value, bool) or value is None:
        return
    elif isinstance(value, int):
        _inspect_free(str(value))
    elif isinstance(value, dict):
        for key, field in value.items():
            inspect_text(key)
            _json(field)
    elif isinstance(value, list):
        for field in value:
            _json(field)
    else:
        _fail()


def _xml(text: str) -> ET.Element:
    if "<!" in text:
        _fail()
    return ET.fromstring(text)  # noqa: S314 - reject declarations above


def _inspect_xml(text: str, wire: bytes) -> None:
    doc = _xml(text)
    # ElementTree drops comments and processing instructions, so only its own
    # serialization proves that every retained byte was parsed and inspected.
    if (
        ET.tostring(doc, encoding="utf-8", xml_declaration=True) != wire
        or doc.tag not in ("testsuite", "testsuites")
        or not list(doc.iter("testsuite"))
    ):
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
            _COUNT.fullmatch(node.attrib[k])
            for k in ("tests", "failures", "errors", "skipped")
        ):
            _fail()
        if node.tag == "testcase" and not CASE.fullmatch(node.attrib["name"]):
            _fail()
        for key, value in node.attrib.items():
            inspect_text(key)
            # A property value is inspected unit by unit as its declared type.
            if node.tag != "property" or key != "value":
                inspect_text(value)
        if node.tag == "property" and not _property_is_safe(
            node.attrib["name"], node.attrib["value"]
        ):
            _fail()


def _inspect_lines(text: str, wire: bytes, pins: frozenset[str]) -> None:
    # The caller recomputes a pinned file byte for byte before it seals.
    if hashlib.sha256(wire).hexdigest() in pins:
        return
    lines = text.splitlines(keepends=True)
    entries = [_MANIFEST_LINE.fullmatch(line) for line in lines]
    if lines and all(entries):
        for line, entry in zip(lines, entries, strict=True):
            if entry is None or _holds_whole_identifier(line, entry["digest"]):
                _fail()
            _inspect_free(entry["path"])
        return
    # Any other text file is one unit: a status, a digest line or a listing.
    inspect_text(text.removesuffix("\n"))


def inspect_wire(name: str, wire: bytes, *, pins: frozenset[str] = frozenset()) -> None:
    """Inspect one evidence file's bytes, including bytes a seal will write."""
    try:
        suffix = Path(name).suffix
        text = wire.decode("utf-8")
        if suffix not in _SUFFIXES or "\0" in text:
            _fail()
        if suffix == ".json":
            _json(_load_json(text))
        elif suffix == ".xml":
            _inspect_xml(text, wire)
        elif suffix == ".log":
            if not _PHASE_LINE.fullmatch(text):
                _fail()
            inspect_text(text.removesuffix("\n"))
        else:
            _inspect_lines(text, wire, pins)
    except (ValueError, ET.ParseError, RecursionError):
        _fail()


def _walk_error(_: OSError) -> Never:
    _fail()


def inspect_artifacts(root: Path, pins: frozenset[str] = frozenset()) -> None:
    """Require inspectable UTF-8 artifacts; require hash-only JUnit case names."""
    try:
        if not root.is_dir() or root.resolve() != root.absolute():
            _fail()
        for directory, dirs, files in os.walk(root, onerror=_walk_error):
            for name in [*dirs, *files]:
                _inspect_free(name)
                if (Path(directory) / name).is_symlink():
                    _fail()
            for name in files:
                path = Path(directory) / name
                if not path.is_file():
                    _fail()
                inspect_wire(name, path.read_bytes(), pins=pins)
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
        return bool(_COUNT.fullmatch(value))
    if name != "resolved_requests":
        return False
    reached = _load_json(value)
    if not isinstance(reached, dict) or not all(
        _ROUTE.fullmatch(route) and type(code) is int and _HTTP_MIN <= code <= _HTTP_MAX
        for route, code in reached.items()
    ):
        _fail()
    for route in reached:
        inspect_text(route)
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
    """Run the same read-only privacy gate immediately before a release seal.

    Arguments: the evidence root, then the SHA-256 of each listing the caller
    recomputes byte for byte before it seals.
    """
    try:
        root, *pins = sys.argv[1:]
        if not all(_PIN.fullmatch(pin) for pin in pins):
            _fail()
        inspect_artifacts(Path(root), frozenset(pins))
    except (ValueError, IsolationError):
        sys.stderr.write("census privacy: refused\n")
        return 2
    sys.stdout.write("census privacy: verified\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
