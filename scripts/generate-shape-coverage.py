#!/usr/bin/env python3
"""Generate a synthetic corpus of Gemara 1.3.0 EvaluationLog JSON files.

Standard library only. Output stays inside <repo>/.test-output/. All content is
synthetic; nothing here uploads or contacts a network.
"""
import argparse
import base64
import copy
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

GENERATOR_VERSION = "1.0.0"
GEMARA_VERSION = "1.3.0"
RESULT_VALUES = ("Not Run", "Passed", "Failed", "Needs Review", "Not Applicable", "Unknown")
ENTITY_TYPES = ("Human", "Software", "Software Assisted")
FAMILIES = ("valid", "schema-invalid", "json-invalid", "size-invalid", "integrity", "rejected-type")

MAX_SAFE_INTEGER = 2**53 - 1
JSON_WHITESPACE = " \t\n\r"
DIGITS = re.compile(r"[0-9]+")
DATETIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|[+-][0-9]{2}:[0-9]{2})")


class ShapeError(ValueError):
    """Invalid configuration or an unsafe request."""


@dataclass(frozen=True)
class Profile:
    name: str
    max_declared_size_bytes: int
    max_depth: int
    max_members: int
    max_string_bytes: int
    ceilings_provenance: str = "assumed"


PROFILES = {"default": Profile("default", 1048576, 32, 256, 65536)}


def _parse_int(name, value, minimum):
    text = value if isinstance(value, str) else str(value)
    if not DIGITS.fullmatch(text):
        raise ShapeError(f"{name} must be a base-10 integer, got {value!r}")
    try:
        number = int(text)
    except ValueError:
        raise ShapeError(f"{name} is not a usable integer") from None
    if number < minimum:
        raise ShapeError(f"{name} must be >= {minimum}, got {number}")
    return number


def parse_positive_int(name, value):
    return _parse_int(name, value, 1)


def parse_non_negative_int(name, value):
    return _parse_int(name, value, 0)


def load_profile(env):
    name = env.get("SHAPE_PROFILE", "default")
    base = PROFILES.get(name)
    if base is None:
        raise ShapeError(f"unknown SHAPE_PROFILE {name!r}; known: {', '.join(sorted(PROFILES))}")

    def limit(var, default):
        raw = env.get(var)
        return default if raw is None else parse_positive_int(var, raw)

    return Profile(
        name=base.name,
        max_declared_size_bytes=limit("EVIDENCE_MAX_SIZE", base.max_declared_size_bytes),
        max_depth=limit("SHAPE_MAX_DEPTH", base.max_depth),
        max_members=limit("SHAPE_MAX_MEMBERS", base.max_members),
        max_string_bytes=limit("SHAPE_MAX_STRING_BYTES", base.max_string_bytes),
        ceilings_provenance=base.ceilings_provenance,
    )


def repo_root():
    return Path(__file__).resolve().parent.parent


def _resolved(path):
    """Resolve path, turning unusable paths (including symlink loops) into ShapeError."""
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError, ValueError) as error:
        raise ShapeError(f"unusable output directory {str(path)!r}: {error}") from None


def require_confined(target):
    confine = _resolved(repo_root() / ".test-output")
    target = _resolved(target)
    if not target.is_relative_to(confine):
        raise ShapeError(f"output directory {str(target)!r} is outside {str(confine)!r}")


def resolve_output_dir(cli_value, env):
    root = repo_root()
    profile_name = load_profile(env).name
    if cli_value is not None:
        base = cli_value
    else:
        base = env.get("SHAPE_OUTPUT_DIR", str(root / ".test-output" / "shape-coverage"))
    if not base:
        raise ShapeError("output directory must not be empty")
    target = _resolved(root / base / profile_name)
    require_confined(target)
    return target


def serialize(doc):
    return (json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def minimal_doc():
    return {
        "metadata": {
            "id": "a",
            "type": "EvaluationLog",
            "gemara-version": GEMARA_VERSION,
            "description": "a",
            "author": {"id": "a", "name": "a", "type": "Human"},
        },
        "result": "Passed",
        "target": {"id": "a", "name": "a", "type": "Software"},
        "evaluations": [
            {
                "name": "a",
                "control": {"reference-id": "a", "entry-id": "a"},
                "result": "Passed",
                "message": "a",
                "assessment-logs": [
                    {
                        "requirement": {"reference-id": "a", "entry-id": "a"},
                        "description": "a",
                        "result": "Passed",
                        "message": "a",
                        "applicability": ["a"],
                        "steps": ["a"],
                        "start": "2026-01-15T10:00:00Z",
                    }
                ],
            }
        ],
    }


def check_strict(payload):
    """Return reasons the payload is not strictly valid JSON for ingest."""
    if payload[:2] == b"\x1f\x8b":
        return ["compressed"]
    if payload.startswith(b"\xef\xbb\xbf"):
        return ["bom"]
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return ["invalid_utf8"]

    reasons = []

    def note(reason):
        if reason not in reasons:
            reasons.append(reason)

    def pairs(items):
        keys = [key for key, _ in items]
        if len(set(keys)) != len(keys):
            note("duplicate_member")
        return dict(items)

    def parse_float(lexeme):
        note("non_integer_number")
        return 0

    def parse_int(lexeme):
        if lexeme == "-0":
            note("negative_zero")
            return 0
        try:
            value = int(lexeme)
        except ValueError:
            note("integer_out_of_range")
            return 0
        if abs(value) > MAX_SAFE_INTEGER:
            note("integer_out_of_range")
        return value

    def parse_constant(lexeme):
        note("invalid_number")
        return 0

    decoder = json.JSONDecoder(
        object_pairs_hook=pairs,
        parse_float=parse_float,
        parse_int=parse_int,
        parse_constant=parse_constant,
    )
    start = len(text) - len(text.lstrip(JSON_WHITESPACE))
    try:
        value, end = decoder.raw_decode(text, start)
    except (json.JSONDecodeError, RecursionError):
        note("invalid_syntax")
        return reasons
    if text[end:].strip(JSON_WHITESPACE):
        note("trailing_value")
    if not isinstance(value, dict):
        note("not_object")
    return reasons


def _measure(doc):
    """Return (depth, members, string_bytes) maxima for a parsed tree."""
    depth = members = string_bytes = 0
    stack = [(doc, 1)]
    while stack:
        node, level = stack.pop()
        if isinstance(node, dict):
            depth = max(depth, level)
            members = max(members, len(node))
            for key, child in node.items():
                string_bytes = max(string_bytes, len(key.encode("utf-8", "surrogatepass")))
                stack.append((child, level + 1))
        elif isinstance(node, list):
            depth = max(depth, level)
            members = max(members, len(node))
            stack.extend((child, level + 1) for child in node)
        elif isinstance(node, str):
            string_bytes = max(string_bytes, len(node.encode("utf-8", "surrogatepass")))
    return depth, members, string_bytes


def ceiling_breaches(doc, profile):
    """Return which of depth, members, string_bytes the parsed tree exceeds."""
    depth, members, string_bytes = _measure(doc)
    breaches = []
    if depth > profile.max_depth:
        breaches.append("depth")
    if members > profile.max_members:
        breaches.append("members")
    if string_bytes > profile.max_string_bytes:
        breaches.append("string_bytes")
    return breaches


def _text(parent, key, path, problems):
    value = parent.get(key)
    if not isinstance(value, str) or not value:
        problems.append(f"{path}.{key}: required non-empty string")
    return value


def _datetime(parent, key, path, problems, required=True):
    if key not in parent and not required:
        return
    value = parent.get(key)
    if required and (not isinstance(value, str) or not value):
        problems.append(f"{path}.{key}: required non-empty string")
    elif not isinstance(value, str) or not DATETIME.fullmatch(value):
        problems.append(f"{path}.{key}: must be an RFC3339 datetime (YYYY-MM-DDTHH:MM:SSZ or +/-HH:MM)")


def _object(parent, key, path, problems):
    value = parent.get(key)
    if not isinstance(value, dict):
        problems.append(f"{path}.{key}: required object")
        return {}
    return value


def _non_empty_list(parent, key, path, problems):
    value = parent.get(key)
    if not isinstance(value, list) or not value:
        problems.append(f"{path}.{key}: required non-empty array")
        return []
    return value


def _result(parent, path, problems):
    if parent.get("result") not in RESULT_VALUES:
        problems.append(f"{path}.result: must be one of {', '.join(RESULT_VALUES)}")


def _reference(parent, key, path, problems):
    ref = _object(parent, key, path, problems)
    for field in ("reference-id", "entry-id"):
        _text(ref, field, f"{path}.{key}", problems)


def _check_assessment_log(log, path, problems):
    if not isinstance(log, dict):
        problems.append(f"{path}: must be an object")
        return
    _reference(log, "requirement", path, problems)
    _text(log, "description", path, problems)
    _result(log, path, problems)
    _text(log, "message", path, problems)
    _non_empty_list(log, "applicability", path, problems)
    _non_empty_list(log, "steps", path, problems)
    _datetime(log, "start", path, problems)
    _datetime(log, "end", path, problems, required=False)
    if "evidence" in log:
        items = log["evidence"]
        if not isinstance(items, list) or not items:
            problems.append(f"{path}.evidence: must be a non-empty array")
            return
        for index, item in enumerate(items):
            item_path = f"{path}.evidence[{index}]"
            if not isinstance(item, dict):
                problems.append(f"{item_path}: must be an object")
                continue
            for field in ("id", "type"):
                _text(item, field, item_path, problems)
            _datetime(item, "collected-at", item_path, problems)


def _check_evaluation(evaluation, path, problems):
    if not isinstance(evaluation, dict):
        problems.append(f"{path}: must be an object")
        return
    _text(evaluation, "name", path, problems)
    _reference(evaluation, "control", path, problems)
    _result(evaluation, path, problems)
    _text(evaluation, "message", path, problems)
    for index, log in enumerate(_non_empty_list(evaluation, "assessment-logs", path, problems)):
        _check_assessment_log(log, f"{path}.assessment-logs[{index}]", problems)


def check_shape(doc):
    """Return problems against the required EvaluationLog 1.3.0 structure."""
    if not isinstance(doc, dict):
        return ["$: must be an object"]
    problems = []
    metadata = _object(doc, "metadata", "$", problems)
    _text(metadata, "id", "$.metadata", problems)
    if metadata.get("type") != "EvaluationLog":
        problems.append("$.metadata.type: must be EvaluationLog")
    if metadata.get("gemara-version") != GEMARA_VERSION:
        problems.append(f"$.metadata.gemara-version: must be {GEMARA_VERSION}")
    _text(metadata, "description", "$.metadata", problems)
    _datetime(metadata, "date", "$.metadata", problems, required=False)
    author = _object(metadata, "author", "$.metadata", problems)
    _text(author, "id", "$.metadata.author", problems)
    _text(author, "name", "$.metadata.author", problems)
    if author.get("type") not in ENTITY_TYPES:
        problems.append(f"$.metadata.author.type: must be one of {', '.join(ENTITY_TYPES)}")
    _result(doc, "$", problems)
    target = _object(doc, "target", "$", problems)
    for field in ("id", "name", "type"):
        _text(target, field, "$.target", problems)
    if target.get("type") not in ENTITY_TYPES:
        problems.append(f"$.target.type: must be one of {', '.join(ENTITY_TYPES)}")
    for index, evaluation in enumerate(_non_empty_list(doc, "evaluations", "$", problems)):
        _check_evaluation(evaluation, f"$.evaluations[{index}]", problems)
    return problems


def sha256_digest(payload):
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def s3_checksum(payload):
    return base64.b64encode(hashlib.sha256(payload).digest()).decode("ascii")


EXPECTED_SEALED = {
    "create_status": 201,
    "create_code": None,
    "terminal": "SEALED",
    "terminal_reason": None,
    "failure_point": None,
}

EVIDENCE_PAYLOADS = (
    ("object", {"key": "value"}),
    ("array", [1, 2, 3]),
    ("string", "synthetic evidence text"),
    ("integer", 42),
    ("null", None),
)
STRING_SAMPLES = (
    ("ascii", "abc"),
    ("cjk", "\u6f22\u5b57"),
    ("combining", "e\u0301"),
    ("rtl", "\u0634\u0643\u0631\u0627"),
    ("astral", "\U0001f600"),
)
NUMBER_SAMPLES = (
    ("zero", 0),
    ("negative-one", -1),
    ("max-safe", MAX_SAFE_INTEGER),
    ("min-safe", -MAX_SAFE_INTEGER),
)


@dataclass(frozen=True)
class CaseSeed:
    family: str
    slug: str
    knobs: dict
    payload: bytes
    expected: dict
    assertion_mode: str
    provenance: str
    declared_size: int = None
    declared_digest: str = None


def within_declared_limit(seeds, profile):
    """Drop seeds that expect anything but a 413 yet declare more than the size limit."""
    kept = []
    for seed in seeds:
        declared = len(seed.payload) if seed.declared_size is None else seed.declared_size
        if seed.expected["create_status"] == 413 or declared <= profile.max_declared_size_bytes:
            kept.append(seed)
    return kept


def load_baseline(artifact):
    path = repo_root() / "samples" / "shape-coverage" / "baseline" / f"{artifact}.json"
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def _evidence_item(index, payload):
    return {
        "id": f"evidence-{index:03d}",
        "type": "synthetic-log",
        "collected-at": "2026-01-15T10:01:00Z",
        "payload": copy.deepcopy(payload),
    }


def _mapping_reference(identifier, title):
    return {
        "id": identifier,
        "title": title,
        "version": "1.0.0",
        "description": f"Test-only {title.lower()}",
        "url": f"https://example.invalid/mappings/{identifier.lower()}",
    }


def _contact(name, affiliation, handle):
    return {
        "name": name,
        "affiliation": affiliation,
        "email": f"{handle}@example.invalid",
        "social": f"@{handle}",
    }


def maximal_doc():
    doc = load_baseline("evaluation-log")
    metadata = doc["metadata"]
    metadata["version"] = "1.0.0"
    metadata["date"] = "2026-01-15T10:00:00Z"
    metadata["mapping-references"] = [
        _mapping_reference("TST-MAP", "Synthetic Mapping Reference"),
        _mapping_reference("TST-CTRL", "Synthetic Control Catalog"),
    ]
    metadata["applicability-groups"] = [
        {"id": "cloud-storage", "title": "Cloud Storage", "description": "Synthetic applicability group"}
    ]
    metadata["draft"] = False
    metadata["lexicon"] = {"reference-id": "TST-MAP", "remarks": "Synthetic lexicon mapping"}
    author = metadata["author"]
    author["version"] = "1.0.0"
    author["description"] = "Synthetic evaluating organization"
    author["uri"] = "https://example.invalid/entities/test-org"
    author["contact"] = _contact("Test Contact", "Test Organization", "contact")
    target = doc["target"]
    target["version"] = "1.0.0"
    target["description"] = "Synthetic evaluated application"
    target["uri"] = "https://example.invalid/entities/test-application"
    target["environment"] = "test"
    target["owner"] = _contact("Test Owner", "Test Organization", "owner")
    evaluation = doc["evaluations"][0]
    evaluation["control"]["remarks"] = "Synthetic control mapping"
    log = evaluation["assessment-logs"][0]
    log["requirement"]["remarks"] = "Synthetic requirement mapping"
    log["plan"] = {"reference-id": "TST-CTRL", "entry-id": "TST-PLAN-01", "remarks": "Synthetic plan mapping"}
    log["steps-executed"] = len(log["steps"])
    log["end"] = "2026-01-15T10:05:00Z"
    log["recommendation"] = "No action required"
    log["confidence-level"] = "High"
    item = _evidence_item(1, EVIDENCE_PAYLOADS[0][1])
    item["description"] = "Synthetic evidence item"
    log["evidence"] = [item]
    return doc


def _first_log(doc):
    return doc["evaluations"][0]["assessment-logs"][0]


def _repeat_first(items, count):
    return [copy.deepcopy(items[0]) for _ in range(count)]


def _with_evaluations(count):
    doc = load_baseline("evaluation-log")
    doc["evaluations"] = _repeat_first(doc["evaluations"], count)
    return doc


def _with_assessment_logs(count):
    doc = load_baseline("evaluation-log")
    evaluation = doc["evaluations"][0]
    evaluation["assessment-logs"] = _repeat_first(evaluation["assessment-logs"], count)
    return doc


def _with_steps(count):
    doc = load_baseline("evaluation-log")
    _first_log(doc)["steps"] = [f"Run step {number}" for number in range(1, count + 1)]
    return doc


def _with_evidence(payloads):
    doc = load_baseline("evaluation-log")
    if payloads:
        _first_log(doc)["evidence"] = [
            _evidence_item(number, payload) for number, payload in enumerate(payloads, 1)
        ]
    return doc


def _with_depth(target):
    doc = _with_evidence([EVIDENCE_PAYLOADS[0][1]])
    item = _first_log(doc)["evidence"][0]
    while _measure(doc)[0] < target:
        item["payload"] = {"nested": item["payload"]}
    return doc


def _with_string(text):
    doc = load_baseline("evaluation-log")
    doc["evaluations"][0]["message"] = text
    return doc


def _with_result(value):
    doc = load_baseline("evaluation-log")
    doc["result"] = value
    for evaluation in doc["evaluations"]:
        evaluation["result"] = value
        for log in evaluation["assessment-logs"]:
            log["result"] = value
    return doc


def valid_cases(profile):
    """Return CaseSeeds for structurally valid documents, one knob per case.

    Cases that would breach the profile's ceilings or exceed its declared-size
    limit are omitted so the family stays valid under any profile.
    """
    cases = [("baseline", "baseline", "baseline", load_baseline("evaluation-log"), {})]
    for count in (1, 2, 64, 256):
        cases.append(("evaluations", f"evaluations-{count}", count, _with_evaluations(count), {}))
    for count in (1, 8, 256):
        cases.append(("assessment_logs", f"assessment_logs-{count}", count, _with_assessment_logs(count), {}))
    for count in (1, 16, 256):
        cases.append(("steps", f"steps-{count}", count, _with_steps(count), {}))
    cases.append(("evidence", "evidence-0", 0, _with_evidence([]), {}))
    for name, payload in EVIDENCE_PAYLOADS:
        cases.append(("evidence", f"evidence-{name}", name, _with_evidence([payload]), {}))
    cycled = [EVIDENCE_PAYLOADS[index % len(EVIDENCE_PAYLOADS)][1] for index in range(32)]
    cases.append(("evidence", "evidence-32", 32, _with_evidence(cycled), {}))
    for depth in (8, 16, 32):
        cases.append(("depth", f"depth-{depth}", depth, _with_depth(depth), {}))
    samples = STRING_SAMPLES + (("max", "x" * profile.max_string_bytes),)
    for name, text in samples:
        extra = {"bytes": len(text.encode("utf-8"))}
        cases.append(("strings", f"strings-{name}", name, _with_string(text), extra))
    for name, number in NUMBER_SAMPLES:
        cases.append(("numbers", f"numbers-{name}", number, _with_evidence([number]), {}))
    cases.append(("optional_presence", "optional_presence-minimal", "minimal", minimal_doc(), {}))
    cases.append(("optional_presence", "optional_presence-maximal", "maximal", maximal_doc(), {}))
    for value in RESULT_VALUES:
        slug = "results-" + value.lower().replace(" ", "-")
        cases.append(("results", slug, value, _with_result(value), {"result": value}))
    cases.append(("maximal", "maximal", "maximal", maximal_doc(), {}))

    seeds = []
    for knob, slug, value, doc, extra in cases:
        if ceiling_breaches(doc, profile):
            continue
        seeds.append(
            CaseSeed(
                family="valid",
                slug=slug,
                knobs={"knob": knob, "value": value, **extra},
                payload=serialize(doc),
                expected=dict(EXPECTED_SEALED),
                assertion_mode="class",
                provenance="assumed",
            )
        )
    return within_declared_limit(seeds, profile)


SIZE_BANDS = (512, 1024, 4096, 65536, 524288)
SIZE_INVALID_EXPECTED = {
    "create_status": 413,
    "create_code": "DECLARED_SIZE_UNSUPPORTED",
    "terminal": None,
    "terminal_reason": None,
    "failure_point": "create",
}


def _evaluation_count(target, base, step, first_room, cap, profile):
    """Return the fewest evaluations whose slot capacity can absorb target."""
    for count in range(1, profile.max_members + 1):
        smallest = base + (count - 1) * step
        largest = smallest + first_room + (count - 1) * (cap - 1)
        if largest >= target:
            if smallest > target:
                raise ShapeError(f"size {target} falls between evaluation counts {count - 1} and {count}")
            return count
    raise ShapeError(f"size {target} exceeds the capacity of {profile.max_members} evaluations")


def _utf8_len(text):
    return len(text.encode("utf-8"))


def _size_plan(target_bytes, profile):
    """Return (doc, template, count, base, step) for target_bytes, or raise ShapeError if unreachable."""
    doc = minimal_doc()
    base = len(serialize(doc))
    if target_bytes < base:
        raise ShapeError(f"size {target_bytes} is below the {base}-byte minimal document")
    cap = profile.max_string_bytes
    template = copy.deepcopy(doc["evaluations"][0])
    template["message"] = "x"
    step = _utf8_len(json.dumps(template, ensure_ascii=False, separators=(",", ":"))) + 1
    first_room = cap - _utf8_len(doc["evaluations"][0]["message"])
    if first_room < 0:
        raise ShapeError("minimal document already exceeds the string ceiling")
    count = _evaluation_count(target_bytes, base, step, first_room, cap, profile)
    return doc, template, count, base, step


def size_reachable(target_bytes, profile):
    """Return whether solve_size can build target_bytes without breaching a ceiling."""
    if ceiling_breaches(minimal_doc(), profile):
        return False
    try:
        _size_plan(target_bytes, profile)
    except ShapeError:
        return False
    return True


def solve_size(target_bytes, profile):
    """Return a valid minimal-shape document serializing to exactly target_bytes.

    Filler is ASCII "x" appended to evaluation messages, each capped at
    profile.max_string_bytes. Extra evaluations are appended only when the
    existing messages cannot absorb the target.
    """
    doc, template, count, base, step = _size_plan(target_bytes, profile)
    cap = profile.max_string_bytes
    doc["evaluations"].extend(copy.deepcopy(template) for _ in range(count - 1))

    size = base + (count - 1) * step
    for evaluation in doc["evaluations"]:
        grow = min(target_bytes - size, cap - _utf8_len(evaluation["message"]))
        evaluation["message"] += "x" * grow
        size += grow
    final = len(serialize(doc))
    breaches = ceiling_breaches(doc, profile)
    if breaches:
        names = ", ".join(breaches[:-1]) + " and " + breaches[-1] if len(breaches) > 1 else breaches[0]
        plural = "ceilings" if len(breaches) > 1 else "ceiling"
        raise ShapeError(f"size {target_bytes} breaches the {names} {plural}")
    if final != target_bytes:
        raise ShapeError(f"could not solve exactly {target_bytes} bytes (reached {final})")
    return doc


def size_cases(profile):
    """Return CaseSeeds for exact size bands and declared/actual size overruns.

    Bands the solver cannot reach under the profile's ceilings are omitted.
    """
    limit = profile.max_declared_size_bytes
    targets = [("smallest", len(serialize(minimal_doc())))]
    targets += [(f"bytes-{band}", band) for band in SIZE_BANDS if band < limit]
    targets += [("limit-minus-one", limit - 1), ("limit", limit)]

    seeds = []
    for slug, target in targets:
        if not size_reachable(target, profile):
            continue
        seeds.append(
            CaseSeed(
                family="valid",
                slug=f"size-{slug}",
                knobs={"knob": "size", "value": slug, "target_bytes": target},
                payload=serialize(solve_size(target, profile)),
                expected=dict(EXPECTED_SEALED),
                assertion_mode="class",
                provenance="assumed",
            )
        )
    over = limit + 1
    if size_reachable(over, profile):
        seeds.append(
            CaseSeed(
                family="size-invalid",
                slug="limit-plus-one",
                knobs={"knob": "size", "value": "limit-plus-one", "target_bytes": over},
                payload=serialize(solve_size(over, profile)),
                expected=dict(SIZE_INVALID_EXPECTED),
                assertion_mode="exact",
                provenance="observed",
            )
        )
    small = serialize(minimal_doc())
    seeds.append(
        CaseSeed(
            family="size-invalid",
            slug="declared-over-limit",
            knobs={"knob": "size", "value": "declared-over-limit", "declared_size": over},
            payload=small,
            expected=dict(SIZE_INVALID_EXPECTED),
            assertion_mode="exact",
            provenance="observed",
            declared_size=over,
        )
    )
    return within_declared_limit(seeds, profile)


EXPECTED_QUARANTINED = {
    "create_status": 201,
    "create_code": None,
    "terminal": "QUARANTINED",
    "terminal_reason": "SCHEMA_INVALID",
    "failure_point": "ingest",
}
EXPECTED_ACCEPTED = {
    "create_status": 201,
    "create_code": None,
    "terminal": "SEALED",
    "terminal_reason": None,
    "failure_point": None,
}
# The 2026-12-01 dev-deployment run sealed these malformed cases instead of
# quarantining them. They keep probing the strict contract but are scored in
# observe mode, so the corpus records what happened without asserting it.
ACCEPTED_JSON_SLUGS = frozenset(
    {"bom", "decimal", "exponent", "duplicate-member", "negative-zero", "integer-out-of-range", "yaml"}
)
ACCEPTED_SCHEMA_SLUGS = frozenset({"empty-assessment-logs", "depth-33", "members-257", "string-65537"})
INTEGRITY_EXPECTED = {
    "create_status": 201,
    "create_code": None,
    "terminal": None,
    "terminal_reason": None,
    "failure_point": "storage",
}
REJECTED_TYPE_EXPECTED = {
    "create_status": 400,
    "create_code": "INVALID_REQUEST",
    "terminal": None,
    "terminal_reason": None,
    "failure_point": "create",
}
REJECTED_TYPES = (
    ("policy", "policy"),
    ("guidance-catalog", "guidance-catalog"),
    ("mapping-document", "mapping-document"),
)
WRONG_DIGEST = "sha256:" + "0" * 64


def _quarantined(family, slug, value, payload, provenance):
    return CaseSeed(
        family=family,
        slug=slug,
        knobs={"knob": "malformed", "value": value},
        payload=payload,
        expected=dict(EXPECTED_QUARANTINED),
        assertion_mode="class",
        provenance=provenance,
    )


def _observed(family, slug, value, payload):
    return CaseSeed(
        family=family,
        slug=slug,
        knobs={"knob": "malformed", "value": value},
        payload=payload,
        expected=dict(EXPECTED_ACCEPTED),
        assertion_mode="observe",
        provenance="observed",
    )


def _replace_once(data, needle, replacement):
    if data.count(needle) != 1:
        raise ShapeError(f"mutation needle {needle!r} must occur exactly once, found {data.count(needle)}")
    return data.replace(needle, replacement)


def json_invalid_cases():
    """Return CaseSeeds whose bytes are not strictly valid JSON for ingest."""
    doc = copy.deepcopy(minimal_doc())
    _first_log(doc)["evidence"] = [_evidence_item(1, 1)]
    valid = serialize(doc)
    literal = b'"payload":1}'

    def number(text):
        return _replace_once(valid, literal, b'"payload":' + text + b"}")

    payloads = (
        ("bom", b"\xef\xbb\xbf" + valid),
        ("duplicate-member", _replace_once(valid, b'{"metadata"', b'{"result":"Passed","metadata"')),
        ("trailing-value", valid + b"{}"),
        ("decimal", number(b"1.5")),
        ("exponent", number(b"1e3")),
        ("negative-zero", number(b"-0")),
        ("integer-out-of-range", number(str(MAX_SAFE_INTEGER + 1).encode("ascii"))),
        ("array", b"[]"),
        ("scalar", b'"x"'),
        ("gzip", gzip.compress(valid, mtime=0)),
        ("yaml", (repo_root() / "samples" / "good" / "evaluation-log.yaml").read_bytes()),
    )
    seeds = []
    for slug, payload in payloads:
        if slug in ACCEPTED_JSON_SLUGS:
            seeds.append(_observed("json-invalid", slug, slug, payload))
        else:
            seeds.append(_quarantined("json-invalid", slug, slug, payload, "documented"))
    return seeds


def schema_invalid_cases(profile):
    """Return CaseSeeds for well-formed JSON that is not a valid EvaluationLog.

    A ceiling case is omitted when the document cannot land exactly one past
    that ceiling (the baseline skeleton already exceeds it), and any case over
    the declared-size limit is omitted because it would be refused with 413.
    """
    missing = minimal_doc()
    del missing["evaluations"]
    wrong_type = minimal_doc()
    wrong_type["metadata"]["type"] = "Policy"
    empty_logs = minimal_doc()
    empty_logs["evaluations"][0]["assessment-logs"] = []
    docs = [
        ("empty-object", {}),
        ("missing-evaluations", missing),
        ("wrong-type", wrong_type),
        ("empty-assessment-logs", empty_logs),
    ]
    ceilings = (
        ("depth", 0, profile.max_depth + 1, _with_depth(profile.max_depth + 1)),
        ("members", 1, profile.max_members + 1, _with_evaluations(profile.max_members + 1)),
        ("string", 2, profile.max_string_bytes + 1, _with_string("x" * (profile.max_string_bytes + 1))),
    )
    for name, index, breach, doc in ceilings:
        if _measure(doc)[index] == breach:
            docs.append((f"{name}-{breach}", doc))
    seeds = []
    for slug, doc in docs:
        payload = serialize(doc)
        if slug == "wrong-type":
            seeds.append(
                CaseSeed(
                    family="schema-invalid",
                    slug=slug,
                    knobs={"knob": "malformed", "value": slug},
                    payload=payload,
                    expected={
                        "create_status": 400,
                        "create_code": "INVALID_REQUEST",
                        "terminal": None,
                        "terminal_reason": None,
                        "failure_point": "create",
                    },
                    assertion_mode="exact",
                    provenance="observed",
                )
            )
        elif slug in ACCEPTED_SCHEMA_SLUGS:
            seeds.append(_observed("schema-invalid", slug, slug, payload))
        else:
            seeds.append(_quarantined("schema-invalid", slug, slug, payload, "assumed"))
    return within_declared_limit(seeds, profile)


def integrity_cases():
    return [
        CaseSeed(
            family="integrity",
            slug="digest-mismatch",
            knobs={"knob": "digest", "value": "mismatch"},
            payload=serialize(minimal_doc()),
            expected=dict(INTEGRITY_EXPECTED),
            assertion_mode="exact",
            provenance="observed",
            declared_digest=WRONG_DIGEST,
        )
    ]


def rejected_type_cases():
    return [
        CaseSeed(
            family="rejected-type",
            slug=slug,
            knobs={"knob": "artifact_type", "value": slug},
            payload=serialize(load_baseline(artifact)),
            expected=dict(REJECTED_TYPE_EXPECTED),
            assertion_mode="exact",
            provenance="observed",
        )
        for slug, artifact in REJECTED_TYPES
    ]


def case_id(profile_name, family, slug, knobs):
    canonical = json.dumps(knobs, sort_keys=True, separators=(",", ":"))
    digest8 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]
    return f"{profile_name}-{family}-{slug}-{digest8}"


def all_cases(profile):
    """Return every CaseSeed in stable family-then-slug order.

    Profile-independent families pass through the same declared-size filter as
    the profile-aware ones, so no case under any profile claims a non-413
    outcome for a document over the size limit.
    """
    seeds = (
        valid_cases(profile)
        + schema_invalid_cases(profile)
        + within_declared_limit(json_invalid_cases(), profile)
        + size_cases(profile)
        + within_declared_limit(integrity_cases(), profile)
        + within_declared_limit(rejected_type_cases(), profile)
    )
    order = {family: index for index, family in enumerate(FAMILIES)}
    seeds.sort(key=lambda seed: (order[seed.family], seed.slug))
    seen = set()
    for seed in seeds:
        identifier = case_id(profile.name, seed.family, seed.slug, seed.knobs)
        if identifier in seen:
            raise ShapeError(f"duplicate case id {identifier!r}")
        seen.add(identifier)
    return seeds


def select_batch(seeds, offset, count):
    if offset < 0:
        raise ShapeError(f"offset must be >= 0, got {offset}")
    if count < 1:
        raise ShapeError(f"count must be >= 1, got {count}")
    if offset >= len(seeds):
        raise ShapeError(f"offset {offset} is beyond the {len(seeds)} available cases")
    return seeds[offset : offset + count]


def materialize(seed, profile, output_dir):
    """Write one case file under output_dir/cases and return its manifest entry."""
    require_confined(output_dir)
    identifier = case_id(profile.name, seed.family, seed.slug, seed.knobs)
    relative = f"cases/{identifier}.json"
    target = Path(output_dir) / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(seed.payload)
    digest = sha256_digest(seed.payload)
    return {
        "id": identifier,
        "profile": profile.name,
        "family": seed.family,
        "knobs": seed.knobs,
        "file": relative,
        "bytes": len(seed.payload),
        "sha256": digest,
        "s3_checksum": s3_checksum(seed.payload),
        "declared_size": len(seed.payload) if seed.declared_size is None else seed.declared_size,
        "declared_digest": digest if seed.declared_digest is None else seed.declared_digest,
        "expected": seed.expected,
        "assertion_mode": seed.assertion_mode,
        "provenance": seed.provenance,
    }


SANITIZE_LINE_LIMIT = 200
SANITIZE_LINE_CAP = 20


def _clip(line):
    """Shorten one sanitizer output line; a hit on one-line JSON echoes the whole file."""
    return line if len(line) <= SANITIZE_LINE_LIMIT else line[:SANITIZE_LINE_LIMIT] + "..."


def run_sanitize_check(directory):
    """Run the repository sanitizer over directory; raise ShapeError on findings."""
    script = repo_root() / "scripts" / "generate-samples.sh"
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; sanitize_check "$2"', "_", str(script), str(directory)],
        env={**os.environ, "GENERATE_SAMPLES_LIB_ONLY": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        lines = (result.stderr.strip() + "\n" + result.stdout.strip()).strip().splitlines()
        shown = [_clip(line) for line in lines[:SANITIZE_LINE_CAP]]
        if len(lines) > SANITIZE_LINE_CAP:
            shown.append(f"... {len(lines) - SANITIZE_LINE_CAP} more lines")
        detail = "\n".join(shown)
        raise ShapeError(f"sanitize check failed for {directory}: {detail}")


def write_batch(profile, seeds, output_dir, offset, count, *, total_cases=None):
    """Write one batch's case files and manifest into output_dir; return the manifest.

    total_cases is the whole-corpus size; it is computed when not supplied.
    """
    if total_cases is None:
        total_cases = len(all_cases(profile))
    output_dir = _resolved(output_dir)
    require_confined(output_dir)
    cases_dir = output_dir / "cases"
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        require_confined(output_dir)
        # Assumes a single-user, trusted filesystem: a symlink planted between
        # mkdir and these checks is out of scope for a local test tool.
        if cases_dir.is_symlink():
            raise ShapeError(f"refusing to clear symlinked directory {str(cases_dir)!r}")
        if cases_dir.exists() and not cases_dir.is_dir():
            raise ShapeError(f"{str(cases_dir)!r} exists and is not a directory")
        (output_dir / "manifest.json").unlink(missing_ok=True)
        if cases_dir.exists():
            shutil.rmtree(cases_dir)
        cases_dir.mkdir()
        if cases_dir.is_symlink():
            raise ShapeError(f"refusing to write into symlinked directory {str(cases_dir)!r}")
        require_confined(cases_dir)
    except OSError as error:
        raise ShapeError(f"cannot prepare output directory {output_dir}: {error}") from error
    entries = [materialize(seed, profile, output_dir) for seed in seeds]
    try:
        run_sanitize_check(cases_dir)
    except ShapeError:
        shutil.rmtree(cases_dir)
        raise
    manifest = {
        "generator": {"name": "generate-shape-coverage", "version": GENERATOR_VERSION},
        "generation": {
            "generator_version": GENERATOR_VERSION,
            "profile": profile.name,
            "limits": {
                "max_declared_size_bytes": profile.max_declared_size_bytes,
                "max_depth": profile.max_depth,
                "max_members": profile.max_members,
                "max_string_bytes": profile.max_string_bytes,
                "size_provenance": "observed",
                "ceilings_provenance": profile.ceilings_provenance,
            },
            "batch": {"offset": offset, "count": count},
            "total_cases": total_cases,
        },
        "cases": entries,
    }
    text = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    (output_dir / "manifest.json").write_text(text, encoding="utf-8")
    return manifest


def _flag_or_env(parse, flag, value, env, variable, default):
    if value is not None:
        return parse(flag, value)
    return parse(variable, env.get(variable, default))


def main(argv=None, env=None):
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description="Generate a synthetic Gemara EvaluationLog corpus batch.")
    parser.add_argument("--offset", help="first case index (default SHAPE_CASE_OFFSET or 0)")
    parser.add_argument("--count", help="cases per batch (default SHAPE_CASE_COUNT or 10)")
    parser.add_argument("--output", help="output base directory (default SHAPE_OUTPUT_DIR)")
    parser.add_argument("--list", action="store_true", help="print the batch and write nothing")
    args = parser.parse_args(argv)

    offset = _flag_or_env(parse_non_negative_int, "--offset", args.offset, env, "SHAPE_CASE_OFFSET", "0")
    count = _flag_or_env(parse_positive_int, "--count", args.count, env, "SHAPE_CASE_COUNT", "10")
    profile = load_profile(env)
    seeds = all_cases(profile)
    batch = select_batch(seeds, offset, count)

    if args.list:
        for seed in batch:
            identifier = case_id(profile.name, seed.family, seed.slug, seed.knobs)
            print("\t".join((identifier, seed.family, str(len(seed.payload)), seed.assertion_mode, seed.provenance)))
        return 0
    output_dir = resolve_output_dir(args.output, env)
    manifest = write_batch(profile, batch, output_dir, offset, count, total_cases=len(seeds))
    print(f"wrote {len(manifest['cases'])} cases to {output_dir}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ShapeError as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(2)
