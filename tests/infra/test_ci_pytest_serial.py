"""Exercise the opt-in census with actual pytest collection and phase reports."""

from __future__ import annotations

import functools
import hashlib
import itertools
import json
import random
import string
import sys
import unicodedata
import xml.etree.ElementTree as ET
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import quote

import pytest
from apps.intake.demographics import (
    CNS_LENGTH,
    CPF_LENGTH,
    IdentifierInputError,
    normalize_identifier,
)
from apps.intake.models import IDENTIFIER_KIND_VALUES
from apps.interop.rnds_bundle import cns_valid, cpf_valid
from ops.testing import ci_census_privacy as privacy
from ops.testing import ci_pytest
from ops.testing import ci_pytest_serial as serial
from ops.testing.ci_census_privacy import (
    PHASE_LINE,
    UNION_LINE,
    inspect_artifacts,
    inspect_census,
    rewrite_junit,
    verify_transcript,
)
from ops.testing.isolation_common import IsolationError, JsonValue, canonical_bytes

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

    type Normalizer = Callable[[str, object], str]

SOURCE = """\
import pytest

@pytest.fixture
def real_redis():
    return object()

def test_memory():
    pass

@pytest.mark.release_real_broker
@pytest.mark.parametrize("value", [1, 2])
def test_marked(value):
    assert value

@pytest.mark.usefixtures("real_redis")
def test_fixture():
    pass
"""

# Same registered synthetic CPF as the R9f review and the patients create test.
REGISTERED_CPF = "52998224725"
CNS_CONTROL = "1" + "0" * (CNS_LENGTH - 1)
CODE_POINTS: Final = range(sys.maxunicode + 1)
ASCII_DIGITS: Final = frozenset(string.digits)
CASE_ID: Final = "sha256-" + "a" * 64
SEED: Final = 20261130
CATEGORIES: Final = (
    *("Cc", "Cf", "Cn", "Co", "Cs", "Ll", "Lm", "Lo", "Lt", "Lu"),
    *("Mc", "Me", "Mn", "Nd", "Nl", "No", "Pc", "Pd", "Pe", "Pf"),
    *("Pi", "Po", "Ps", "Sc", "Sk", "Sm", "So", "Zl", "Zp", "Zs"),
)
CONTEXTS: Final = {
    "bare": "{}",
    "letter-glued": "cpf{}",
    "hex-glued": "deadbeef{}cafe",
    "beside-a-number": "7 {}",
    "route": "config.urls:view/{}",
    "labelled": "CPF: {} (titular)",
}


@pytest.fixture
def clean_root(tmp_path: Path) -> Path:
    """An empty evidence root; tmp_path also holds the autouse tenant key secrets."""
    root = tmp_path / "evidence"
    root.mkdir()
    inspect_artifacts(root)
    return root


@pytest.fixture
def cases(tmp_path: Path) -> Path:
    tests = tmp_path / "tests"
    tests.mkdir()
    source = tests / "test_population.py"
    source.write_text(SOURCE, encoding="utf-8")
    return source


def _phase(cases: Path, phase: serial.Phase) -> serial.Census:
    observer = serial.Census(
        phase,
        None if phase == "reference" else _phase(cases, "reference").items,
    )
    args = ["-c", "/dev/null", "--rootdir", str(cases.parents[1])]
    args.extend(["-o", "markers=release_real_broker"])
    with serial._junit_memory() as raw:
        if phase == "reference":
            args.append("--collect-only")
        else:
            args.extend(("-o", "junit_family=xunit1", f"--junitxml={raw}"))
        result = pytest.main([*args, str(cases)], plugins=[observer])
        assert result == pytest.ExitCode.OK
        if phase != "reference":
            safe = rewrite_junit(raw, observer.raw_selected, observer.items[phase])
            (cases.parents[1] / f"{phase}.xml").write_bytes(safe)
    return observer


def _write(root: Path, observation: serial.Census, *, reports: object) -> None:
    (root / f"{observation.phase}.json").write_bytes(
        canonical_bytes(
            {
                "phase": observation.phase,
                "selectors_sha256": "test-selectors",
                "items": cast("JsonValue", observation.items),
                "reports": cast("JsonValue", reports),
                "pid": 123,
                "exit": 0,
                "source": {
                    "commit": "a" * 40,
                    "tree": "b" * 40,
                    "ignored_status_bytes": 0,
                },
            }
        )
    )


def _junit(root: ET.Element) -> bytes:
    """Serialize JUnit exactly as the census reporter retains it."""
    wire = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    assert isinstance(wire, bytes)
    return wire


def _cohort(root: Path) -> tuple[ET.Element, ET.Element]:
    """Write one valid memory cohort; return its suite and route property."""
    root.mkdir(parents=True)
    reference = serial.Census("reference", None)
    reference.items["memory"] = [f"tests/test_memory.py::{CASE_ID}"]
    memory = serial.Census("memory", reference.items)
    memory.items = reference.items
    _write(root, reference, reports={})
    _write(root, memory, reports={reference.items["memory"][0]: serial.REPORTS})
    suite = ET.Element(
        "testsuite", tests="1", errors="0", failures="0", skipped="0", time="1.234"
    )
    testcase = ET.SubElement(suite, "testcase", name=CASE_ID, time="0.012")
    route = ET.SubElement(
        ET.SubElement(testcase, "properties"),
        "property",
        name="resolved_requests",
        value='{"config.urls:view":200}',
    )
    (root / "memory.xml").write_bytes(_junit(suite))
    return suite, route


def _cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["ci_census_privacy", *argv])
    return privacy.main()


def _cpf(nine: str) -> str:
    """Append both check digits, so no test stores an identifier literal."""
    for weight in (10, 11):
        remainder = sum(int(n) * (weight - i) for i, n in enumerate(nine)) % 11
        nine += str(0 if remainder < 2 else 11 - remainder)
    return nine


def _typed(stored: str, separator: str) -> str:
    """Write a stored CPF or CNS the way a person types it, in four groups."""
    cuts = (3, 6, 9) if len(stored) == CPF_LENGTH else (3, 7, 11)
    return separator.join(
        stored[start:end] for start, end in zip((0, *cuts), (*cuts, None), strict=True)
    )


def _stored(normalize: Normalizer, kind: str, value: str) -> str | None:
    try:
        return normalize(kind, value)
    except IdentifierInputError:
        return None


def _accepts(normalize: Normalizer, kind: str, value: str) -> bool:
    return _stored(normalize, kind, value) is not None


def _lettered(seed: bytes) -> str:
    """Write a SHA-256 digest without digits, as the lane writes run identity."""
    return (
        hashlib.sha256(seed)
        .hexdigest()
        .translate(str.maketrans("0123456789", "ghijklmnop"))
    )


def _rnds_accepts(check: Callable[[str], bool], value: str) -> bool:
    try:
        return check(value)
    except ValueError:  # It parses a digit with no decimal value, such as U+00B2.
        return False


def _refused(unit: str) -> bool:
    try:
        privacy.inspect_text(unit)
    except IsolationError:
        return True
    return False


def test_real_collection_and_reports_cover_disjoint_populations(
    cases: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The synthetic child suite has neither Django fixtures nor browser tests.
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    reference = _phase(cases, "reference")
    memory = _phase(cases, "memory")
    broker = _phase(cases, "broker")
    assert not (memory.reports.keys() & broker.reports.keys())
    assert (memory.reports.keys() | broker.reports.keys()) == (
        set(reference.items["memory"]) | set(reference.items["broker"])
    )
    for phase in (reference, memory, broker):
        _write(cases.parents[1], phase, reports=phase.reports)
    evidence = cases.parents[1] / "evidence"
    evidence.mkdir()
    for name in (
        "reference.json",
        "memory.json",
        "memory.xml",
        "broker.json",
        "broker.xml",
    ):
        (cases.parents[1] / name).rename(evidence / name)
    assert serial.verify(evidence, "test-selectors") == {
        "memory": 1,
        "broker": 3,
    }
    # Exercise the real verify command on the same collected populations.
    monkeypatch.chdir(serial.REPOSITORY)
    source = {"commit": "a" * 40, "tree": "b" * 40, "ignored_status_bytes": 0}
    monkeypatch.setattr(serial, "_source", lambda: source)
    monkeypatch.setattr(serial, "_selectors", lambda _: ([], "test-selectors"))
    argv = [
        "--phase",
        "verify",
        "--artifact-root",
        str(evidence),
        "--selectors",
        str(cases),
    ]
    assert serial.main(argv) == 0
    assert capsys.readouterr().out.endswith(UNION_LINE.format(memory=1, broker=3))
    for value in (
        "0" * 15,
        "000 0000 0000 0000",
        "\\x" + (b"0" * 15).hex(),
        "free text",
    ):
        planted = evidence / "unexpected.log"
        planted.write_text(value)
        assert serial.main(argv) == 2
        captured = capsys.readouterr()
        assert not captured.out
        assert "refused" in captured.err
        planted.unlink()


@pytest.mark.parametrize("phase", serial.POPULATIONS)
@pytest.mark.parametrize(
    "violation", ["skip", "duplicate", "missing", "other-population"]
)
def test_union_rejects_non_passing_or_misassigned_ids(
    tmp_path: Path, phase: serial.Population, violation: str
) -> None:
    root = tmp_path / "evidence"
    root.mkdir()
    expected: serial.Partition = {
        "memory": ["tests/test_memory.py::sha256-" + "a" * 64],
        "broker": ["tests/test_broker.py::sha256-" + "b" * 64],
    }
    reference = serial.Census("reference", None)
    reference.items = expected
    _write(root, reference, reports={})
    for population in serial.POPULATIONS:
        selected = serial.Census(population, expected)
        selected.items = expected
        (node,) = expected[population]
        reports = {node: list(serial.REPORTS)}
        if population == phase:
            match violation:
                case "skip":
                    reports[node][1] = "call:skipped"
                case "duplicate":
                    reports[node].append("call:passed")
                case "missing":
                    reports.clear()
                case "other-population":
                    other: serial.Population = (
                        "broker" if phase == "memory" else "memory"
                    )
                    reports[expected[other][0]] = list(serial.REPORTS)
        _write(root, selected, reports=reports)
        junit = ET.Element(
            "testsuite", tests="1", errors="0", failures="0", skipped="0", time="0"
        )
        ET.SubElement(junit, "testcase", name=node.rsplit("::", 1)[-1], time="0")
        (root / f"{population}.xml").write_bytes(_junit(junit))
    with pytest.raises(IsolationError, match=r"exact partition|did not pass"):
        serial.verify(root, "test-selectors")


def test_opt_in_does_not_call_legacy_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def native(args: list[str]) -> int:
        seen.extend(args)
        return 7

    monkeypatch.setattr(serial, "main", native)
    assert ci_pytest.main(["--serial-census", "--phase", "memory"]) == 7
    assert seen == ["--phase", "memory"]


@pytest.mark.parametrize(
    "sink", ["junit", "log", "receipt", "unknown", "report-attribute", "raw-name"]
)
def test_artifact_gate_rejects_a_planted_identifier(tmp_path: Path, sink: str) -> None:
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    identity = "sha256-" + "a" * 64
    suspect = "019.298.574-06"  # A format-shaped synthetic value, not a registry entry.
    root = ET.Element(
        "testsuite", tests="1", errors="0", failures="0", skipped="0", time="0"
    )
    ET.SubElement(root, "testcase", name=identity, time="0")
    (evidence / "memory.xml").write_bytes(_junit(root))
    (evidence / "run.log").write_text("ci-pytest census memory: exit=0\n")
    (evidence / "verify.json").write_text('{"status":"pass"}\n')
    inspect_artifacts(evidence)
    match sink:
        case "junit":
            root[0].set("name", suspect)
            (evidence / "memory.xml").write_bytes(_junit(root))
        case "log":
            (evidence / "run.log").write_text("test_portability%5B" + suspect + "%5D\n")
        case "receipt":
            (evidence / "verify.json").write_text(
                '{"status":"\\u0030' + suspect[1:] + '"}\n'
            )
        case "unknown":
            (evidence / "opaque.zip").write_bytes(b"not inspectable")
        case "report-attribute":
            ET.SubElement(root[0], "failure", message="clinical free text")
            (evidence / "memory.xml").write_bytes(_junit(root))
        case "raw-name":
            (evidence / "run.log").write_text(
                "test_portability[unclassified chart input]\n"
            )
    with pytest.raises(IsolationError, match="unsafe artifact") as rejected:
        inspect_artifacts(evidence)
    assert suspect not in str(rejected.value)


@pytest.mark.parametrize("length", [11, 15], ids=("cpf-shape", "cns-shape"))
@pytest.mark.parametrize("form", ["bare", "typed", "bytea"])
@pytest.mark.parametrize("sink", ["json-value", "json-key", "filename", "junit"])
def test_stored_identifier_shapes_are_refused(
    clean_root: Path, length: int, form: str, sink: str
) -> None:
    kind, stored = (
        ("cpf", _cpf("123456789"))
        if length == CPF_LENGTH
        else (
            "cns",
            "0" * length,
        )
    )
    value = stored
    if form == "typed":
        value = " ".join((value[:3], value[3:7], value[7:]))
        assert normalize_identifier(kind, value) == stored
    elif form == "bytea":
        value = "\\x" + value.encode().hex()
    assert normalize_identifier(kind, stored) == stored
    match sink:
        case "json-value":
            (clean_root / "reference.json").write_text(json.dumps({"value": value}))
        case "json-key":
            (clean_root / "reference.json").write_text(json.dumps({value: 1}))
        case "filename":
            (clean_root / f"{value}.json").write_text("{}")
        case "junit":
            suite = ET.Element(
                "testsuite", tests="1", errors="0", failures="0", skipped="0", time="0"
            )
            ET.SubElement(suite, "testcase", name="sha256-" + "a" * 64, time=value)
            (clean_root / "memory.xml").write_bytes(_junit(suite))
    with pytest.raises(IsolationError, match="unsafe artifact"):
        inspect_artifacts(clean_root)


# The R9g review's typed inputs, each registered by the real add_identifier,
# and a separator that a percent decoder consumes along with two digits.
WITNESSES: Final = {
    "cpf-percent": _typed(REGISTERED_CPF, "%"),
    "cpf-two-spaces": _typed(REGISTERED_CPF, "  "),
    "cpf-en-dash": _typed(REGISTERED_CPF, "\u2013"),
    "cpf-hyphen": _typed(REGISTERED_CPF, "\u2010"),
    "cpf-minus": _typed(REGISTERED_CPF, "\u2212"),
    "cpf-comma": _typed(REGISTERED_CPF, ","),
    "cpf-underscore": _typed(REGISTERED_CPF, "_"),
    "cpf-colon": _typed(REGISTERED_CPF, ":"),
    "cpf-zero-width": _typed(REGISTERED_CPF, "\u200b"),
    "cpf-letters": "cpf" + REGISTERED_CPF,
    "cns-en-dash": _typed(CNS_CONTROL, "\u2013"),
    "cns-underscore": _typed(CNS_CONTROL, "_"),
}
# Route keys the R9g route grammar admits with a typed CPF inside.
ROUTE_WITNESSES: Final = (
    "config.urls:view/" + _typed(REGISTERED_CPF, "_"),
    "config.urls:<" + _typed(REGISTERED_CPF, "+") + ">",
)


@functools.cache
def _separator_pools() -> dict[str, tuple[str, ...]]:
    """Every code point except the ASCII digits, by Unicode general category."""
    pools: dict[str, list[str]] = {category: [] for category in CATEGORIES}
    for character in map(chr, CODE_POINTS):
        if character not in ASCII_DIGITS:
            pools[unicodedata.category(character)].append(character)
    pools["ascii-punctuation"] = list(string.punctuation)
    pools["ascii-letters"] = list(string.ascii_letters)
    return {name: tuple(members) for name, members in pools.items()}


def _html(text: str) -> str:
    return "".join(f"&#x{ord(character):x};" for character in text)


def _unicode_escape(text: str) -> str:
    wire = text.encode("utf-16-be", "surrogatepass")
    return "".join(f"\\u{wire[i : i + 2].hex()}" for i in range(0, len(wire), 2))


def _utf8(text: str) -> bytes:
    return text.encode("utf-8", "surrogatepass")


ENCODINGS: Final[dict[str, Callable[[str], str]]] = {
    "raw": str,
    "percent": lambda text: quote(_utf8(text), safe=""),
    "html": _html,
    "unicode-escape": _unicode_escape,
    "bytea": lambda text: "\\x" + _utf8(text).hex(),
    "percent-over-html": lambda text: quote(_html(text), safe=""),
}
STRATA: Final = (len(CATEGORIES) + 3) * len(CONTEXTS) * len(ENCODINGS)


def _identifiers(rng: random.Random) -> list[tuple[str, str]]:
    values = [("cpf", REGISTERED_CPF), ("cns", CNS_CONTROL)]
    while len(values) < 42:
        cpf = _cpf("".join(rng.choices(string.digits, k=9)))
        if _accepts(normalize_identifier, "cpf", cpf):
            values.append(("cpf", cpf))
    values.extend(
        ("cns", "".join(rng.choices(string.digits, k=CNS_LENGTH))) for _ in range(40)
    )
    return values


def _layout(rng: random.Random, stored: str, pools: Sequence[Sequence[str]]) -> str:
    """Insert runs of one to three separators in every, some or one gap."""
    gaps = range(1, len(stored))
    match rng.choice(("every", "some", "one")):
        case "every":
            chosen = set(gaps)
        case "some":
            chosen = set(rng.sample(gaps, rng.randint(1, len(gaps))))
        case _:
            chosen = {rng.choice(gaps)}
    return "".join(
        "".join(
            rng.choice(rng.choice(pools))
            for _ in range(rng.randint(1, 3) * (i in chosen))
        )
        + digit
        for i, digit in enumerate(stored)
    )


def _generated(count: int) -> Iterator[str]:
    """Yield units holding an identifier the app accepts, stratum by stratum.

    Strata cycle through each separator pool (every general category, ASCII
    punctuation, ASCII letters and three-pool mixtures), then each context,
    then each encoding, so the first STRATA cases cover every combination once.
    """
    rng = random.Random(SEED)  # noqa: S311 - reproducible plants, not secrets
    pools = _separator_pools()
    names = [*pools, "mixture"]
    identifiers = _identifiers(rng)
    contexts, encodings = list(CONTEXTS), list(ENCODINGS)
    for case in range(count):
        name = names[case % len(names)]
        mixed = [pools[pool] for pool in rng.sample(list(pools), 3)]
        members = [pools[name]] if name != "mixture" else mixed
        kind, stored = rng.choice(identifiers)
        typed = _layout(rng, stored, members)
        # Oracle: the real normalizer stores exactly this identifier.
        assert normalize_identifier(kind, typed) == stored
        context = contexts[case // len(names) % len(contexts)]
        encoding = encodings[case // (len(names) * len(contexts)) % len(encodings)]
        yield ENCODINGS[encoding](CONTEXTS[context].format(typed))


def test_generated_identifier_plants_are_refused() -> None:
    units = [*WITNESSES.values(), *_generated(20_000)]
    accepted = [case for case, unit in enumerate(units) if not _refused(unit)]
    assert accepted == [], f"seed {SEED}"


def test_allowed_evidence_fields_are_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    evidence = tmp_path / "evidence"
    cohort = evidence / "query-before"
    suite, route = _cohort(cohort)
    clean_junit = (cohort / "memory.xml").read_bytes()
    render = evidence / "before" / "render.json"
    render.parent.mkdir()
    clean = b'{"arm":"before","renders":27724}\n'
    render.write_bytes(clean)
    assert serial.verify(cohort, "test-selectors") == {"memory": 1, "broker": 0}
    assert _cli(monkeypatch, str(evidence)) == 0
    testcase = suite[0]
    units = [*WITNESSES.values(), *ROUTE_WITNESSES, *_generated(STRATA)]
    sinks = [(route, "value", json.dumps({unit: 200})) for unit in units]
    sinks += [
        (suite, "time", f"1.{REGISTERED_CPF}"),
        (testcase, "time", f"0.{REGISTERED_CPF}"),
        (testcase, "time", f"0.{CNS_CONTROL}"),
    ]
    for unit in units:
        render.write_text(json.dumps({"arm": unit, "renders": 27724}))
        assert _cli(monkeypatch, str(evidence)) == 2
        render.write_bytes(clean)
    for node, key, plant in sinks:
        old = node.attrib[key]
        node.set(key, plant)
        (cohort / "memory.xml").write_bytes(_junit(suite))
        with pytest.raises(IsolationError, match="unsafe artifact"):
            serial.verify(cohort, "test-selectors")
        assert _cli(monkeypatch, str(evidence)) == 2
        node.set(key, old)
    (cohort / "memory.xml").write_bytes(clean_junit)
    assert serial.verify(cohort, "test-selectors") == {"memory": 1, "broker": 0}
    assert _cli(monkeypatch, str(evidence)) == 0
    assert capsys.readouterr().err.count("census privacy: refused\n") == (
        len(units) + len(sinks)
    )


# The R9h gate, tied to the app: the meta-test below runs the real normalizer.
# Ten checksum-valid CPFs holding each digit value at index 0.
CPF_TEMPLATES: Final = tuple(_cpf(f"{value}12345678") for value in range(10))
RNDS_CNS_TEMPLATES: Final = tuple(
    next(
        cns for tail in range(1000) if cns_valid(cns := f"1{value}{'0' * 10}{tail:03d}")
    )
    for value in range(10)
)


def _overread(normalize: Normalizer, point: int) -> bool:
    """Whether the app reads more digits from one code point than the gate counts."""
    character = chr(point)
    counted = privacy.digit_count(character)
    worth = next(
        (
            CNS_LENGTH - ones
            for ones in range(CNS_LENGTH - 1, privacy.DIGIT_LIMIT - 1, -1)
            if _accepts(normalize, "cns", "1" * ones + character)
        ),
        0,
    )
    return worth > counted or (
        not counted
        and any(
            _accepts(normalize, "cpf", character + cpf[1:]) for cpf in CPF_TEMPLATES
        )
    )


def _rnds_overread(point: int) -> bool:
    """Whether rnds_bundle reads a digit from a code point the gate does not count."""
    character = chr(point)
    return not privacy.digit_count(character) and (
        any(_rnds_accepts(cpf_valid, character + cpf[1:]) for cpf in CPF_TEMPLATES)
        or any(
            _rnds_accepts(cns_valid, cns[0] + character + cns[2:])
            for cns in RNDS_CNS_TEMPLATES
        )
    )


def _length_misreads(normalize: Normalizer) -> list[tuple[str, int]]:
    """Digit strings of 0 to 64 digits the app accepts at a non-identifier length."""
    zero_led = CPF_TEMPLATES[0]
    misreads = []
    for length in range(65):
        cpf = (
            zero_led[CPF_LENGTH - length :]
            if length <= CPF_LENGTH
            else "0" * (length - CPF_LENGTH) + zero_led
        )
        if _accepts(normalize, "cpf", cpf) != (length == CPF_LENGTH):
            misreads.append(("cpf", length))
        if _accepts(normalize, "cns", "1" * length) != (length == CNS_LENGTH):
            misreads.append(("cns", length))
    return misreads


def test_gate_counts_every_digit_an_app_codec_reads() -> None:
    assert all(normalize_identifier("cpf", cpf) == cpf for cpf in CPF_TEMPLATES)
    assert all(cpf_valid(cpf) for cpf in CPF_TEMPLATES)
    assert all(cns_valid(cns) for cns in RNDS_CNS_TEMPLATES)
    overread = [
        point
        for point in CODE_POINTS
        if _overread(normalize_identifier, point) or _rnds_overread(point)
    ]
    assert overread == []


def test_app_accepts_only_identifier_lengths() -> None:
    assert {CPF_LENGTH, CNS_LENGTH} == privacy.IDENTIFIER_LENGTHS
    assert min(CPF_LENGTH, CNS_LENGTH) - 1 == privacy.DIGIT_LIMIT
    assert _length_misreads(normalize_identifier) == []


def test_app_reads_no_digit_from_context() -> None:
    characters = [*map(chr, CODE_POINTS)]
    digits = [c for c in characters if c.isdigit()]
    # Combining marks, format characters and every compatibility digit form.
    others = [
        c
        for c in characters
        if not c.isdigit()
        and (
            unicodedata.category(c) in {"Mn", "Cf"}
            or privacy.digit_count(unicodedata.normalize("NFKD", c))
            or privacy.digit_count(unicodedata.normalize("NFKC", c))
        )
    ]
    rng = random.Random(SEED)  # noqa: S311 - reproducible sequences, not secrets
    accepted = []
    for case in range(200_000):
        text = rng.choices(digits, k=rng.randint(0, privacy.DIGIT_LIMIT))
        text += rng.choices(others, k=rng.randint(0, 20))
        rng.shuffle(text)
        value = "".join(text)
        assert privacy.digit_count(value) <= privacy.DIGIT_LIMIT
        if any(_accepts(normalize_identifier, kind, value) for kind in ("cpf", "cns")):
            accepted.append(case)
    assert accepted == [], f"seed {SEED}"


def test_every_identifier_kind_is_classified() -> None:
    # A new kind fails here until someone decides how the gate covers it.
    assert set(IDENTIFIER_KIND_VALUES) == privacy.SHAPED_KINDS | privacy.SHAPELESS_KINDS
    assert not privacy.SHAPED_KINDS & privacy.SHAPELESS_KINDS


def test_every_separator_the_app_drops_is_refused() -> None:
    read = {
        chr(point)
        for point in CODE_POINTS
        if _accepts(normalize_identifier, "cns", "1" * (CNS_LENGTH - 1) + chr(point))
    }
    assert read == ASCII_DIGITS
    missed = []
    for point in CODE_POINTS:
        if chr(point) in ASCII_DIGITS:
            continue
        for kind, stored in (("cpf", REGISTERED_CPF), ("cns", CNS_CONTROL)):
            typed = _typed(stored, chr(point))
            if _stored(normalize_identifier, kind, typed) != stored or not _refused(
                typed
            ):
                missed.append(point)
    assert missed == []


def _nfkc_first(kind: str, value: object) -> str:
    return normalize_identifier(kind, unicodedata.normalize("NFKC", str(value)))


def _zero_padded_cpf(kind: str, value: object) -> str:
    if kind == "cpf" and sum(c in ASCII_DIGITS for c in str(value)) == CPF_LENGTH - 1:
        return normalize_identifier(kind, "0" + str(value))
    return normalize_identifier(kind, value)


def _letter_o_as_zero(kind: str, value: object) -> str:
    return normalize_identifier(kind, str(value).replace("O", "0"))


WRONG_NORMALIZERS: Final[dict[str, Normalizer]] = {
    "nfkc-first": _nfkc_first,
    "zero-padded-cpf": _zero_padded_cpf,
    "letter-o-as-zero": _letter_o_as_zero,
}


@pytest.mark.parametrize("wrong", sorted(WRONG_NORMALIZERS))
def test_meta_test_detects_a_divergent_normalizer(wrong: str) -> None:
    normalize = WRONG_NORMALIZERS[wrong]
    assert _length_misreads(normalize) or any(
        _overread(normalize, point) for point in CODE_POINTS
    )


def test_digit_limit_is_deterministic() -> None:
    privacy.inspect_text(string.digits)
    for length in range(privacy.DIGIT_LIMIT + 1, CNS_LENGTH):
        unit = "1" * length
        # No window of the unit is an identifier the app would store.
        assert not any(
            _accepts(normalize_identifier, kind, unit[start : start + size])
            for kind, size in (("cpf", CPF_LENGTH), ("cns", CNS_LENGTH))
            for start in range(length)
        )
        assert _refused(unit)


def test_decoded_digits_count_even_when_the_raw_unit_has_none() -> None:
    # rnds_bundle reads any decimal digit, and the HTML references of Gujarati
    # four to nine hold no digit at all: only the decoded form shows them.
    cns = next(
        cns
        for tail in itertools.product("456789", repeat=CNS_LENGTH - 1)
        if cns_valid(cns := "1" + "".join(chr(0x0AE6 + int(d)) for d in tail))
    )
    unit = cns[0] + _html(cns[1:])
    assert privacy.digit_count(unit) == 1
    assert _refused(unit)


# Digest-shaped units: the seal recomputes them, but none may be a whole identifier.
DIGEST_UNITS: Final = {
    "sha256": (hashlib.sha256(b"clean").hexdigest(), False),
    "lettered-digest": (_lettered(b"run"), False),
    "node-hash": ("tests/x.py::sha256-" + hashlib.sha256(b"x").hexdigest(), False),
    "sha256-cpf": ("sha256-" + REGISTERED_CPF + "a" * 53, True),
    "sha256-cns": (CNS_CONTROL + "b" * 49, True),
    "sha1-cpf": (REGISTERED_CPF + "c" * 29, True),
    "node-hash-cpf": ("tests/x.py::sha256-" + REGISTERED_CPF + "d" * 53, True),
    "prefix-completes-eleven": ("sha256-" + "12345678" + "e" * 56, True),
    "node-path": (f"tests/{_typed(REGISTERED_CPF, '_')}.py::{CASE_ID}", True),
    "raw-invocation": ("93e2ed1867514ad4b91d7649d9f8a31a", True),
}


@pytest.mark.parametrize("label", sorted(DIGEST_UNITS))
def test_digest_shaped_units_never_hold_a_whole_identifier(label: str) -> None:
    unit, refused = DIGEST_UNITS[label]
    assert _refused(unit) is refused


def test_manifest_lines_are_inspected_line_by_line() -> None:
    digest = hashlib.sha256(b"clean").hexdigest()
    privacy.inspect_wire("pre-push.sha256", f"{digest}  native/memory.json\n".encode())
    for line in (
        f"{REGISTERED_CPF}{'f' * 53}  native/memory.json\n",
        f"{digest}  {_typed(REGISTERED_CPF, '_')}.json\n",
        f"{digest}  native/memory.json\n{digest}\n",
    ):
        with pytest.raises(IsolationError, match="unsafe artifact"):
            privacy.inspect_wire("pre-push.sha256", line.encode())


# Bytes a reader would drop or hide before inspecting what remains.
COVERAGE_PLANTS: Final[dict[str, tuple[str, Callable[[bytes], bytes]]]] = {
    "json-duplicate-key": (
        "memory.json",
        lambda w: w.replace(b'"pid":123', f'"pid":{REGISTERED_CPF},"pid":123'.encode()),
    ),
    "json-float": (
        "memory.json",
        lambda w: w.replace(b'"pid":123', b'"pid":5.2998224725e10'),
    ),
    "json-nan": ("memory.json", lambda w: w.replace(b'"pid":123', b'"pid":NaN')),
    "json-integer": (
        "memory.json",
        lambda w: w.replace(b'"pid":123', f'"pid":{REGISTERED_CPF}'.encode()),
    ),
    "json-trailing": ("memory.json", lambda w: w + REGISTERED_CPF.encode()),
    "json-bom": ("memory.json", lambda w: "\ufeff".encode() + w),
    "nul": ("memory.json", lambda w: w + b"\0"),
    "xml-processing-instruction": (
        "memory.xml",
        lambda w: w.replace(b"?>\n", f"?>\n<?plant {REGISTERED_CPF}?>".encode()),
    ),
    "xml-comment": (
        "memory.xml",
        lambda w: w.replace(b"</testsuite>", b"<!-- note --></testsuite>"),
    ),
    "xml-character-reference": (
        "memory.xml",
        lambda w: w.replace(b'time="0.012"', b'time="&#48;.012"'),
    ),
    "xml-extra-attribute": (
        "memory.xml",
        lambda w: w.replace(b"<testcase ", f'<testcase note="{CNS_CONTROL}" '.encode()),
    ),
    "xml-element-text": (
        "memory.xml",
        lambda w: w.replace(b"</testcase>", f"{REGISTERED_CPF}</testcase>".encode()),
    ),
    "xml-trailing": ("memory.xml", lambda w: w + REGISTERED_CPF.encode()),
}


@pytest.mark.parametrize("entry", ["cli", "verify"])
@pytest.mark.parametrize("plant", sorted(COVERAGE_PLANTS))
def test_coverage_plants_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, plant: str
) -> None:
    cohort = tmp_path / "query-before"
    _cohort(cohort)
    assert serial.verify(cohort, "test-selectors") == {"memory": 1, "broker": 0}
    assert _cli(monkeypatch, str(cohort)) == 0
    name, mutate = COVERAGE_PLANTS[plant]
    wire = (cohort / name).read_bytes()
    assert mutate(wire) != wire
    (cohort / name).write_bytes(mutate(wire))
    if entry == "cli":
        assert _cli(monkeypatch, str(cohort)) == 2
    else:
        with pytest.raises(IsolationError):
            serial.verify(cohort, "test-selectors")


def test_clean_closed_evidence_passes_only_with_its_listing_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = tmp_path / "evidence"
    _cohort(evidence / "native")
    lettered = _lettered(b"invocation")
    listing = "".join(f"clinic_app|table_{i}|{i * 7919}\n" for i in range(40))
    files = {
        "candidate.sha": "730f89e69f187180dc92d7d6c4a3ecb0d24984ba",
        "qualify.invocation": lettered,
        "static.exit": "0",
        "native-memory.log": PHASE_LINE.format(phase="memory", status=0).strip(),
        "native-union.txt": UNION_LINE.format(memory=15461, broker=127).strip(),
        "before/clinic.acl.txt": listing.strip(),
        "before/render.json": json.dumps({"arm": "before", "renders": 27724}),
        "medium-entry.json": json.dumps(
            {
                "identity": {
                    "image": "sha256:" + hashlib.sha256(b"image").hexdigest(),
                    "memory_swap_bytes": 6442450944,
                    "run_identity": lettered,
                },
                "pgdata_kib_used": 180588,
            }
        ),
    }
    for name, text in files.items():
        (evidence / name).parent.mkdir(exist_ok=True)
        (evidence / name).write_text(text + "\n")
    paths = sorted(path for path in evidence.rglob("*") if path.is_file())
    manifest = "".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(evidence)}\n"
        for p in paths
    )
    (evidence / "pre-push.sha256").write_text(manifest)
    pin = hashlib.sha256((evidence / "before/clinic.acl.txt").read_bytes()).hexdigest()
    assert _cli(monkeypatch, str(evidence), pin) == 0
    assert _cli(monkeypatch, str(evidence)) == 2
    assert _cli(monkeypatch, str(evidence), pin.upper()) == 2


@pytest.mark.parametrize("form", ["bare", "typed", "bytea", "shapeless"])
@pytest.mark.parametrize("layer", ["verify-root", "cli-log", "seal-log", "seal-union"])
def test_closed_layers_refuse_record_content(
    clean_root: Path, form: str, layer: str
) -> None:
    value = {
        "bare": "0" * 15,
        "typed": "000 0000 0000 0000",
        "bytea": "\\x" + (b"0" * 15).hex(),
        "shapeless": "not a number",
    }[form]
    _plant_closed_layer(clean_root, layer, None)
    with pytest.raises(IsolationError, match="unsafe artifact"):
        _plant_closed_layer(clean_root, layer, value)


def _plant_closed_layer(root: Path, layer: str, value: str | None) -> None:
    """Write one closed layer, planted with value unless it is None, and check it."""
    if layer == "verify-root":
        if value is not None:
            (root / "unrecognized.log").write_text(value)
        inspect_census(root)
    elif layer == "cli-log":
        (root / "cohort-memory.log").write_text(
            PHASE_LINE.format(phase="memory", status=0) + (value or "")
        )
        inspect_artifacts(root)
    else:
        for phase in ("reference", "memory"):
            (root / f"cohort-{phase}.log").write_text(
                PHASE_LINE.format(phase=phase, status=0)
                + ((value or "") if layer == "seal-log" and phase == "memory" else "")
            )
        (root / "cohort-union.txt").write_text(
            UNION_LINE.format(memory=1, broker=0)
            + ((value or "") if layer == "seal-union" else "")
        )
        verify_transcript(root, "cohort", {"memory": 1, "broker": 0})


def test_junit_rewrite_refuses_same_count_wrong_case(tmp_path: Path) -> None:
    raw = tmp_path / "memory.xml"
    raw.write_text(
        '<testsuite tests="1" failures="0" errors="0" skipped="0" time="0">'
        '<testcase classname="tests.f" name="test_replaced" time="0"/></testsuite>'
    )
    with pytest.raises(IsolationError, match="unsafe artifact"):
        rewrite_junit(
            raw, ["tests/f.py::test_expected"], ["tests/f.py::sha256-" + "a" * 64]
        )


def test_reporter_keeps_red_without_identity_or_capture(tmp_path: Path) -> None:
    raw = tmp_path / "raw.xml"
    raw.write_text(
        '<testsuite tests="1" failures="1" errors="0" skipped="0" time="0">'
        '<testcase classname="tests.f" name="test_example[SINTETICO-931]" time="0">'
        '<failure message="SINTETICO-931">SINTETICO-931</failure>'
        "<system-out>SINTETICO-931</system-out></testcase></testsuite>"
    )
    wire = rewrite_junit(
        raw,
        ["tests/f.py::test_example[SINTETICO-931]"],
        ["tests/f.py::sha256-" + "a" * 64],
    )
    assert b"SINTETICO-931" not in wire
    assert b'tests="1" failures="1"' in wire
    assert b"<failure" in wire
