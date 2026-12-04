import ast
import copy
import hashlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def setUpModule():
    """Create the ignored directory the tests write temporary batches into."""
    (ROOT / ".test-output").mkdir(parents=True, exist_ok=True)


def load_generator():
    path = ROOT / "scripts" / "generate-shape-coverage.py"
    spec = importlib.util.spec_from_file_location("generate_shape_coverage", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class BaselineTest(unittest.TestCase):
    def test_baseline_json_matches_yaml(self):
        sources = sorted((ROOT / "samples" / "good").glob("*.yaml"))
        baselines = sorted((ROOT / "samples" / "shape-coverage" / "baseline").glob("*.json"))
        self.assertEqual(
            [path.stem for path in sources],
            ["evaluation-log", "guidance-catalog", "mapping-document", "policy"],
        )
        self.assertEqual([path.stem for path in sources], [path.stem for path in baselines])
        for source in sources:
            target = ROOT / "samples" / "shape-coverage" / "baseline" / (source.stem + ".json")
            with source.open(encoding="utf-8") as handle:
                from_yaml = yaml.safe_load(handle)
            with target.open(encoding="utf-8") as handle:
                from_json = json.load(handle)
            self.assertEqual(from_yaml, from_json, source.name)
            self.assertEqual(from_json["metadata"]["gemara-version"], "1.3.0")


g = load_generator()


class CheckerTest(unittest.TestCase):
    def test_strict_accepts_compact_valid_document(self):
        doc = g.minimal_doc()
        self.assertEqual(g.check_strict(g.serialize(doc)), [])

    def test_strict_reports_named_reasons(self):
        base = g.serialize(g.minimal_doc())
        cases = {
            "bom": b"\xef\xbb\xbf" + base,
            "duplicate_member": base.replace(b'{"metadata"', b'{"result":"Passed","metadata"', 1),
            "trailing_value": base + b"{}",
            "not_object": b"[]",
        }
        for reason, payload in cases.items():
            with self.subTest(reason=reason):
                self.assertIn(reason, g.check_strict(payload))

    def test_ceiling_breaches_are_reported(self):
        profile = g.load_profile({})
        doc = g.minimal_doc()
        doc["evaluations"][0]["assessment-logs"][0]["message"] = "x" * (profile.max_string_bytes + 1)
        self.assertIn("string_bytes", g.ceiling_breaches(doc, profile))

    def test_output_directory_cannot_escape_test_output(self):
        with self.assertRaises(g.ShapeError):
            g.resolve_output_dir("/tmp/elsewhere", {})
        with self.assertRaises(g.ShapeError):
            g.resolve_output_dir(None, {"SHAPE_OUTPUT_DIR": "/tmp/elsewhere"})
        with self.assertRaises(g.ShapeError):
            g.resolve_output_dir("../samples/shape-coverage", {})
        self.assertTrue(str(g.resolve_output_dir(None, {})).startswith(str(g.repo_root() / ".test-output")))

    def test_invalid_limits_raise(self):
        for env in ({"EVIDENCE_MAX_SIZE": "0"}, {"SHAPE_MAX_DEPTH": "x"}, {"SHAPE_PROFILE": "nope"}):
            with self.subTest(env=env), self.assertRaises(g.ShapeError):
                g.load_profile(env)


class StrictNumberAndEncodingTest(unittest.TestCase):
    def strict(self, payload):
        return g.check_strict(payload)

    def test_number_rules(self):
        cases = {
            "negative_zero": (b'{"n":-0}', "negative_zero"),
            "non_integer_number": (b'{"n":1.5}', "non_integer_number"),
            "exponent_lexeme": (b'{"n":1e2}', "non_integer_number"),
            "float_zero": (b'{"n":0.0}', "non_integer_number"),
            "integer_out_of_range": (b'{"n":9007199254740992}', "integer_out_of_range"),
            "negative_out_of_range": (b'{"n":-9007199254740992}', "integer_out_of_range"),
            "nan": (b'{"n":NaN}', "invalid_number"),
            "infinity": (b'{"n":Infinity}', "invalid_number"),
            "digits_4300": (b'{"n":' + b"9" * 4300 + b"}", "integer_out_of_range"),
            "digits_4301": (b'{"n":' + b"9" * 4301 + b"}", "integer_out_of_range"),
            "digits_5000": (b'{"n":' + b"9" * 5000 + b"}", "integer_out_of_range"),
            "negative_digits_5000": (b'{"n":-' + b"9" * 5000 + b"}", "integer_out_of_range"),
        }
        for name, (payload, reason) in cases.items():
            with self.subTest(name=name):
                self.assertIn(reason, self.strict(payload))

    def test_oversized_integers_are_never_invalid_number(self):
        for digits in (4300, 4301, 5000):
            with self.subTest(digits=digits):
                self.assertEqual(self.strict(b'{"n":' + b"9" * digits + b"}"), ["integer_out_of_range"])

    def test_safe_integer_bounds_are_accepted(self):
        for literal in (b"0", b"-1", b"9007199254740991", b"-9007199254740991"):
            with self.subTest(literal=literal):
                self.assertEqual(self.strict(b'{"n":' + literal + b"}"), [])

    def test_encoding_and_syntax_reasons(self):
        base = g.serialize(g.minimal_doc())
        cases = {
            "compressed": b"\x1f\x8b\x08\x00" + base,
            "invalid_utf8": b'{"a":"\xff"}',
            "invalid_syntax": b'{"a":',
            "empty": b"",
            "deep_recursion": b"[" * 100000,
        }
        expected = {"empty": "invalid_syntax", "deep_recursion": "invalid_syntax"}
        for name, payload in cases.items():
            with self.subTest(name=name):
                self.assertEqual(self.strict(payload), [expected.get(name, name)])

    def test_whitespace_around_object_is_allowed_but_other_trailing_data_is_not(self):
        self.assertEqual(self.strict(b' \n{"a":1}\r\n\t'), [])
        self.assertEqual(self.strict(b'{"a":1} x'), ["trailing_value"])
        self.assertEqual(self.strict(b'{"a":1}\xc2\xa0'), ["trailing_value"])

    def test_nested_duplicate_member_is_detected(self):
        self.assertEqual(self.strict(b'{"a":{"b":1,"b":2}}'), ["duplicate_member"])


class CeilingTest(unittest.TestCase):
    def setUp(self):
        self.profile = g.load_profile({})

    def nested(self, containers):
        node = 0
        for _ in range(containers):
            node = [node]
        return node

    def test_depth_counts_root_container_as_one(self):
        self.assertEqual(g.ceiling_breaches(self.nested(self.profile.max_depth), self.profile), [])
        self.assertEqual(g.ceiling_breaches(self.nested(self.profile.max_depth + 1), self.profile), ["depth"])

    def test_members_apply_to_objects_and_arrays(self):
        limit = self.profile.max_members
        self.assertEqual(g.ceiling_breaches([0] * limit, self.profile), [])
        self.assertEqual(g.ceiling_breaches([0] * (limit + 1), self.profile), ["members"])
        wide = {str(i): 0 for i in range(limit + 1)}
        self.assertEqual(g.ceiling_breaches(wide, self.profile), ["members"])

    def test_string_bytes_use_utf8_length_for_keys_and_values(self):
        limit = self.profile.max_string_bytes
        self.assertEqual(g.ceiling_breaches({"k": "x" * limit}, self.profile), [])
        self.assertEqual(g.ceiling_breaches({"k": "x" * (limit + 1)}, self.profile), ["string_bytes"])
        self.assertEqual(g.ceiling_breaches({"k": "\U0001F600" * (limit // 4 + 1)}, self.profile), ["string_bytes"])
        self.assertEqual(g.ceiling_breaches({"x" * (limit + 1): 0}, self.profile), ["string_bytes"])

    def test_minimal_document_is_within_ceilings(self):
        self.assertEqual(g.ceiling_breaches(g.minimal_doc(), self.profile), [])

    def test_deep_tree_does_not_recurse(self):
        self.assertEqual(g.ceiling_breaches(self.nested(50000), self.profile), ["depth"])


class ShapeTest(unittest.TestCase):
    def test_minimal_doc_and_baseline_have_no_problems(self):
        self.assertEqual(g.check_shape(g.minimal_doc()), [])
        baseline = ROOT / "samples" / "shape-coverage" / "baseline" / "evaluation-log.json"
        self.assertEqual(g.check_shape(json.loads(baseline.read_text(encoding="utf-8"))), [])

    def test_minimal_doc_uses_a_valid_entity_type(self):
        self.assertEqual(g.minimal_doc()["target"]["type"], "Software")
        self.assertIn(g.minimal_doc()["target"]["type"], g.ENTITY_TYPES)

    def test_check_shape_rejects_invalid_target_type(self):
        doc = g.minimal_doc()
        doc["target"]["type"] = "Unspecified"
        self.assertIn(
            "$.target.type: must be one of " + ", ".join(g.ENTITY_TYPES),
            g.check_shape(doc),
        )

    def test_minimal_doc_is_deterministic_with_metadata_first(self):
        self.assertEqual(g.serialize(g.minimal_doc()), g.serialize(g.minimal_doc()))
        self.assertEqual(next(iter(g.minimal_doc())), "metadata")
        self.assertTrue(g.serialize(g.minimal_doc()).startswith(b'{"metadata"'))

    def test_serialize_is_compact_unsorted_utf8_with_newline(self):
        payload = g.serialize({"b": "\u6f22", "a": 1})
        self.assertEqual(payload, '{"b":"\u6f22","a":1}\n'.encode("utf-8"))

    def test_each_required_field_is_enforced(self):
        def drop(path):
            def mutate(doc):
                node = doc
                for part in path[:-1]:
                    node = node[part]
                del node[path[-1]]
            return mutate

        evaluation = ("evaluations", 0)
        log = evaluation + ("assessment-logs", 0)
        required = [
            ("metadata",), ("metadata", "id"), ("metadata", "type"), ("metadata", "gemara-version"),
            ("metadata", "description"), ("metadata", "author"), ("metadata", "author", "id"),
            ("metadata", "author", "name"), ("metadata", "author", "type"),
            ("result",), ("target",), ("target", "id"), ("target", "name"), ("target", "type"),
            ("evaluations",),
            evaluation + ("name",), evaluation + ("result",), evaluation + ("message",),
            evaluation + ("control",), evaluation + ("control", "reference-id"),
            evaluation + ("control", "entry-id"), evaluation + ("assessment-logs",),
            log + ("requirement",), log + ("description",), log + ("result",), log + ("message",),
            log + ("applicability",), log + ("steps",), log + ("start",),
        ]
        for path in required:
            with self.subTest(path=path):
                doc = g.minimal_doc()
                drop(path)(doc)
                where = "$" + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in path)
                problems = g.check_shape(doc)
                self.assertTrue(
                    any(problem.startswith(where + ":") for problem in problems),
                    (where, problems),
                )

    def test_value_constraints_are_enforced(self):
        def broken(mutate):
            doc = g.minimal_doc()
            mutate(doc)
            return g.check_shape(doc)

        log = lambda d: d["evaluations"][0]["assessment-logs"][0]
        self.assertTrue(broken(lambda d: d["metadata"].update(type="Policy")))
        self.assertTrue(broken(lambda d: d["metadata"]["author"].update(type="Robot")))
        self.assertTrue(broken(lambda d: d.update(result="passed")))
        self.assertTrue(broken(lambda d: d["evaluations"].clear()))
        self.assertTrue(broken(lambda d: d["evaluations"][0]["assessment-logs"].clear()))
        self.assertTrue(broken(lambda d: log(d).update(steps=[])))
        self.assertTrue(broken(lambda d: log(d).update(applicability=[])))
        self.assertTrue(broken(lambda d: d.update(target="x")))
        self.assertTrue(broken(lambda d: d["evaluations"].append("x")))
        self.assertEqual(g.check_shape([]), ["$: must be an object"])

    def test_every_gemara_result_value_is_accepted(self):
        self.assertEqual(g.RESULT_VALUES, ("Not Run", "Passed", "Failed", "Needs Review", "Not Applicable", "Unknown"))
        for value in g.RESULT_VALUES:
            with self.subTest(value=value):
                doc = g.minimal_doc()
                doc["result"] = value
                self.assertEqual(g.check_shape(doc), [])

    def test_evidence_items_need_id_type_and_collected_at(self):
        item = {"id": "ev-1", "type": "Log", "collected-at": "2026-01-15T10:00:00Z"}
        doc = g.minimal_doc()
        doc["evaluations"][0]["assessment-logs"][0]["evidence"] = [dict(item)]
        self.assertEqual(g.check_shape(doc), [])
        for field in item:
            with self.subTest(field=field):
                doc = g.minimal_doc()
                partial = {k: v for k, v in item.items() if k != field}
                doc["evaluations"][0]["assessment-logs"][0]["evidence"] = [partial]
                where = f"$.evaluations[0].assessment-logs[0].evidence[0].{field}:"
                problems = g.check_shape(doc)
                self.assertTrue(any(p.startswith(where) for p in problems), (where, problems))

    def test_datetime_fields_must_be_full_rfc3339(self):
        valid = ["2026-01-15T10:00:00Z", "2026-01-15T10:00:00+05:30", "2026-01-15T10:00:00-08:00"]
        invalid = [
            "2026-01-15", "2026-01-15T10:00:00", "2026-01-15 10:00:00Z", "2026-01-15T10:00Z",
            "2026-01-15T10:00:00+0530", "2026-01-15T10:00:00z", "yesterday", "",
        ]
        item = {"id": "ev-1", "type": "Log", "collected-at": "x"}
        setters = {
            "$.metadata.date": lambda d, v: d["metadata"].update(date=v),
            "$.evaluations[0].assessment-logs[0].start":
                lambda d, v: d["evaluations"][0]["assessment-logs"][0].update(start=v),
            "$.evaluations[0].assessment-logs[0].end":
                lambda d, v: d["evaluations"][0]["assessment-logs"][0].update(end=v),
            "$.evaluations[0].assessment-logs[0].evidence[0].collected-at":
                lambda d, v: d["evaluations"][0]["assessment-logs"][0].update(
                    evidence=[dict(item, **{"collected-at": v})]
                ),
        }
        for where, setter in setters.items():
            for value in valid:
                with self.subTest(where=where, value=value):
                    doc = g.minimal_doc()
                    setter(doc, value)
                    self.assertEqual(g.check_shape(doc), [])
            for value in invalid:
                with self.subTest(where=where, value=value):
                    doc = g.minimal_doc()
                    setter(doc, value)
                    problems = g.check_shape(doc)
                    self.assertTrue(any(p.startswith(where + ":") for p in problems), (where, problems))

    def test_datetime_must_be_a_string_when_present(self):
        doc = g.minimal_doc()
        doc["metadata"]["date"] = 20260115
        self.assertTrue(any(p.startswith("$.metadata.date:") for p in g.check_shape(doc)))

    def test_evidence_must_be_a_non_empty_list_of_objects(self):
        where = "$.evaluations[0].assessment-logs[0].evidence:"
        item = {"id": "ev-1", "type": "Log", "collected-at": "2026-01-15T10:00:00Z"}
        for bad in ([], {}, "x", None, 1):
            with self.subTest(evidence=bad):
                doc = g.minimal_doc()
                doc["evaluations"][0]["assessment-logs"][0]["evidence"] = bad
                self.assertTrue(any(p.startswith(where) for p in g.check_shape(doc)), bad)
        doc = g.minimal_doc()
        doc["evaluations"][0]["assessment-logs"][0]["evidence"] = [item, "x"]
        self.assertTrue(any("evidence[1]" in p for p in g.check_shape(doc)))


class ProfileAndDigestTest(unittest.TestCase):
    def test_default_profile_values(self):
        profile = g.load_profile({})
        self.assertEqual(
            (profile.name, profile.max_declared_size_bytes, profile.max_depth,
             profile.max_members, profile.max_string_bytes, profile.ceilings_provenance),
            ("default", 1048576, 32, 256, 65536, "assumed"),
        )

    def test_environment_overrides_limits(self):
        env = {"EVIDENCE_MAX_SIZE": "2048", "SHAPE_MAX_DEPTH": "5", "SHAPE_MAX_MEMBERS": "7", "SHAPE_MAX_STRING_BYTES": "9"}
        profile = g.load_profile(env)
        self.assertEqual(
            (profile.max_declared_size_bytes, profile.max_depth, profile.max_members, profile.max_string_bytes),
            (2048, 5, 7, 9),
        )

    def test_integer_parsers_reject_bad_input(self):
        for bad in ("", "-1", "1.5", "+1", " 1", "1_0", "\u0661", "abc", "9" * 5000):
            with self.subTest(bad=bad), self.assertRaises(g.ShapeError):
                g.parse_positive_int("X", bad)
        with self.assertRaises(g.ShapeError):
            g.parse_positive_int("X", "0")
        self.assertEqual(g.parse_non_negative_int("X", "0"), 0)
        self.assertEqual(g.parse_positive_int("X", "12"), 12)
        for bad in ("-1", "", "x"):
            with self.subTest(bad=bad), self.assertRaises(g.ShapeError):
                g.parse_non_negative_int("X", bad)

    def test_valid_output_directories_include_profile_name(self):
        root = g.repo_root() / ".test-output"
        self.assertEqual(g.resolve_output_dir(None, {}), root / "shape-coverage" / "default")
        self.assertEqual(g.resolve_output_dir(".test-output/tmp-x", {}), root / "tmp-x" / "default")
        self.assertEqual(g.resolve_output_dir(str(root / "abs"), {}), root / "abs" / "default")
        self.assertEqual(g.resolve_output_dir(None, {"SHAPE_OUTPUT_DIR": ".test-output/rel"}), root / "rel" / "default")

    def test_empty_values_are_errors_not_defaults(self):
        with self.assertRaises(g.ShapeError):
            g.resolve_output_dir("", {})
        with self.assertRaises(g.ShapeError):
            g.resolve_output_dir(None, {"SHAPE_OUTPUT_DIR": ""})
        with self.assertRaises(g.ShapeError):
            g.load_profile({"SHAPE_PROFILE": ""})
        with self.assertRaises(g.ShapeError):
            g.resolve_output_dir(None, {"SHAPE_PROFILE": ""})

    def test_profile_error_is_not_blamed_on_output_directory(self):
        with self.assertRaises(g.ShapeError) as caught:
            g.resolve_output_dir(None, {"SHAPE_PROFILE": "nope"})
        message = str(caught.exception)
        self.assertIn("SHAPE_PROFILE", message)
        self.assertNotIn("output directory", message)

    def test_traversal_and_symlink_escapes_are_refused(self):
        root = g.repo_root() / ".test-output"
        for value in (".test-output/../samples", ".test-output/..", ".", "/", "nul\0byte"):
            with self.subTest(value=value), self.assertRaises(g.ShapeError):
                g.resolve_output_dir(value, {})
        with tempfile.TemporaryDirectory() as outside:
            link = root / "escape-link"
            link.unlink(missing_ok=True)
            link.symlink_to(outside)
            try:
                with self.assertRaises(g.ShapeError):
                    g.resolve_output_dir(".test-output/escape-link", {})
            finally:
                link.unlink()

    def test_symlink_loop_is_a_shape_error(self):
        loop = ROOT / ".test-output" / "resolve-loop"
        loop.unlink(missing_ok=True)
        loop.symlink_to(loop)
        try:
            with self.assertRaises(g.ShapeError):
                g.resolve_output_dir(".test-output/resolve-loop/x", {})
        finally:
            loop.unlink()

    def test_digest_helpers(self):
        self.assertEqual(
            g.sha256_digest(b"abc"),
            "sha256:ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        )
        self.assertEqual(g.s3_checksum(b"abc"), "ungWv48Bz+pBQUDeXa4iI7ADYaOWF3qctBD/YfIAFa0=")



class ValidFamilyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = g.load_profile({})
        cls.seeds = g.valid_cases(cls.profile)
        cls.by_slug = {seed.slug: seed for seed in cls.seeds}

    def doc(self, slug):
        return json.loads(self.by_slug[slug].payload)

    def test_every_valid_case_passes_all_checkers(self):
        for seed in self.seeds:
            with self.subTest(slug=seed.slug):
                self.assertIsInstance(seed.payload, bytes)
                self.assertEqual(g.check_strict(seed.payload), [])
                doc = json.loads(seed.payload)
                self.assertEqual(g.check_shape(doc), [])
                self.assertEqual(g.ceiling_breaches(doc, self.profile), [])

    def test_results_cover_all_six_gemara_values(self):
        covered = {seed.knobs.get("result") for seed in self.seeds if seed.knobs.get("result")}
        self.assertEqual(covered, set(g.RESULT_VALUES))

    def test_result_case_sets_root_evaluation_and_assessment(self):
        for value in g.RESULT_VALUES:
            seed = next(s for s in self.seeds if s.knobs.get("result") == value)
            doc = json.loads(seed.payload)
            self.assertEqual(doc["result"], value)
            for evaluation in doc["evaluations"]:
                self.assertEqual(evaluation["result"], value)
                for log in evaluation["assessment-logs"]:
                    self.assertEqual(log["result"], value)

    def test_no_valid_document_has_empty_assessment_logs(self):
        for seed in self.seeds:
            doc = json.loads(seed.payload)
            for evaluation in doc["evaluations"]:
                self.assertTrue(evaluation["assessment-logs"], seed.slug)

    def test_string_case_bytes_are_utf8_lengths(self):
        string_seeds = [s for s in self.seeds if s.knobs.get("knob") == "strings"]
        self.assertEqual(len(string_seeds), 6)
        for seed in string_seeds:
            doc = json.loads(seed.payload)
            value = doc["evaluations"][0]["message"].encode("utf-8")
            self.assertEqual(len(value), seed.knobs["bytes"])
        self.assertEqual(
            max(s.knobs["bytes"] for s in string_seeds), self.profile.max_string_bytes
        )

    def test_valid_cases_are_class_scored_and_assumed(self):
        for seed in self.seeds:
            self.assertEqual(seed.assertion_mode, "class")
            self.assertEqual(seed.provenance, "assumed")
            self.assertEqual(seed.expected, g.EXPECTED_SEALED)

    def test_expected_sealed_values(self):
        self.assertEqual(
            g.EXPECTED_SEALED,
            {
                "create_status": 201,
                "create_code": None,
                "terminal": "SEALED",
                "terminal_reason": None,
                "failure_point": None,
            },
        )

    def test_seed_is_frozen_with_size_defaults(self):
        seed = self.seeds[0]
        self.assertIsNone(seed.declared_size)
        self.assertIsNone(seed.declared_digest)
        with self.assertRaises(Exception):
            seed.slug = "changed"

    def test_slugs_are_unique_and_prefixed_by_knob(self):
        self.assertEqual(len(self.by_slug), len(self.seeds))
        for seed in self.seeds:
            self.assertEqual(seed.family, "valid")
            self.assertTrue(seed.slug.startswith(seed.knobs["knob"]), seed.slug)

    def test_every_payload_keeps_metadata_as_first_root_key(self):
        for seed in self.seeds:
            self.assertTrue(seed.payload.startswith(b'{"metadata"'), seed.slug)

    def test_payload_generation_is_deterministic(self):
        again = g.valid_cases(self.profile)
        self.assertEqual([(s.slug, s.payload) for s in self.seeds], [(s.slug, s.payload) for s in again])

    def test_every_knob_is_present(self):
        knobs = {seed.knobs["knob"] for seed in self.seeds}
        self.assertEqual(
            knobs,
            {
                "baseline", "evaluations", "assessment_logs", "steps", "evidence", "depth",
                "strings", "numbers", "optional_presence", "results", "maximal",
            },
        )

    def test_count_knobs_hit_exact_sizes(self):
        def values(knob):
            return sorted(s.knobs["value"] for s in self.seeds if s.knobs["knob"] == knob)

        self.assertEqual(values("evaluations"), [1, 2, 64, 256])
        self.assertEqual(values("assessment_logs"), [1, 8, 256])
        self.assertEqual(values("steps"), [1, 16, 256])
        for seed in self.seeds:
            doc = json.loads(seed.payload)
            knob, value = seed.knobs["knob"], seed.knobs["value"]
            if knob == "evaluations":
                self.assertEqual(len(doc["evaluations"]), value)
            elif knob == "assessment_logs":
                self.assertEqual(len(doc["evaluations"][0]["assessment-logs"]), value)
            elif knob == "steps":
                self.assertEqual(len(doc["evaluations"][0]["assessment-logs"][0]["steps"]), value)

    def test_evidence_cases(self):
        def _first_log(doc):
            return doc["evaluations"][0]["assessment-logs"][0]

        def evidence(slug):
            return _first_log(self.doc(slug))["evidence"]

        self.assertNotIn("evidence", _first_log(self.doc("evidence-0")))
        self.assertEqual(self.by_slug["evidence-0"].knobs["value"], 0)
        kinds = {
            "object": dict, "array": list, "string": str, "integer": int, "null": type(None),
        }
        for name, kind in kinds.items():
            items = evidence(f"evidence-{name}")
            self.assertEqual(len(items), 1)
            self.assertIs(type(items[0]["payload"]), kind)
        cycled = evidence("evidence-32")
        self.assertEqual(len(cycled), 32)
        self.assertEqual(
            [type(item["payload"]) for item in cycled[:5]], list(kinds.values())
        )
        self.assertEqual(
            [type(item["payload"]) for item in cycled[5:10]], list(kinds.values())
        )
        self.assertEqual(len({item["id"] for item in cycled}), 32)

    def test_depth_cases_measure_exact_depth(self):
        depths = sorted(s.knobs["value"] for s in self.seeds if s.knobs["knob"] == "depth")
        self.assertEqual(depths, [8, 16, 32])
        for depth in depths:
            doc = self.doc(f"depth-{depth}")
            at = g.Profile("probe", 1, depth, 1000, 1000)
            below = g.Profile("probe", 1, depth - 1, 1000, 1000)
            self.assertEqual(g.ceiling_breaches(doc, at), [])
            self.assertEqual(g.ceiling_breaches(doc, below), ["depth"])

    def test_number_cases_carry_exact_integer_payloads(self):
        numbers = sorted(
            self.doc(s.slug)["evaluations"][0]["assessment-logs"][0]["evidence"][0]["payload"]
            for s in self.seeds
            if s.knobs["knob"] == "numbers"
        )
        self.assertEqual(numbers, [-9007199254740991, -1, 0, 9007199254740991])

    def test_optional_presence_has_minimal_and_maximal(self):
        self.assertEqual(self.doc("optional_presence-minimal"), g.minimal_doc())
        maximal = self.doc("optional_presence-maximal")
        self.assertEqual(maximal, g.maximal_doc())
        self.assertEqual(self.doc("maximal"), g.maximal_doc())

    def test_size_family_is_absent(self):
        self.assertFalse(any(s.knobs["knob"] == "size" for s in self.seeds))

    def test_small_profile_never_emits_a_breaching_valid_case(self):
        small = g.load_profile({"SHAPE_MAX_DEPTH": "16", "SHAPE_MAX_MEMBERS": "64", "SHAPE_MAX_STRING_BYTES": "100"})
        seeds = g.valid_cases(small)
        self.assertTrue(seeds)
        for seed in seeds:
            self.assertEqual(g.ceiling_breaches(json.loads(seed.payload), small), [], seed.slug)
        slugs = {seed.slug for seed in seeds}
        self.assertNotIn("depth-32", slugs)
        self.assertNotIn("evaluations-256", slugs)

    def test_valid_cases_keep_exactly_the_non_breaching_cases(self):
        everything = {seed.slug for seed in self.seeds}
        self.assertEqual(len(self.seeds), 40)
        dropped = {
            ("SHAPE_MAX_DEPTH", "8"): {"depth-16", "depth-32"},
            ("SHAPE_MAX_DEPTH", "16"): {"depth-32"},
            ("SHAPE_MAX_MEMBERS", "64"): {"evaluations-256", "assessment_logs-256", "steps-256"},
            ("SHAPE_MAX_MEMBERS", "63"): {"evaluations-64", "evaluations-256", "assessment_logs-256", "steps-256"},
        }
        for (var, value), expected_dropped in dropped.items():
            with self.subTest(var=var, value=value):
                profile = g.load_profile({var: value})
                kept = {seed.slug for seed in g.valid_cases(profile)}
                self.assertEqual(kept, everything - expected_dropped)

    def test_string_ceiling_profile_sizes_the_max_string_case(self):
        profile = g.load_profile({"SHAPE_MAX_STRING_BYTES": "60"})
        kept = {seed.slug: seed for seed in g.valid_cases(profile)}
        self.assertEqual(set(kept), {seed.slug for seed in self.seeds})
        message = json.loads(kept["strings-max"].payload)["evaluations"][0]["message"]
        self.assertEqual(len(message), 60)


class MaximalDocTest(unittest.TestCase):
    def test_maximal_doc_passes_checkers_and_adds_optional_fields(self):
        doc = g.maximal_doc()
        self.assertEqual(g.check_shape(doc), [])
        self.assertEqual(g.check_strict(g.serialize(doc)), [])
        self.assertEqual(next(iter(doc)), "metadata")
        metadata = doc["metadata"]
        for field in ("version", "date", "mapping-references", "applicability-groups", "draft", "lexicon"):
            self.assertIn(field, metadata)
        self.assertEqual(
            metadata["lexicon"]["reference-id"], metadata["mapping-references"][0]["id"]
        )
        self.assertRegex(metadata["date"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}:\d{2})$")
        for reference in metadata["mapping-references"]:
            self.assertEqual(set(reference), {"id", "title", "version", "description", "url"})
        self.assertEqual(set(metadata["applicability-groups"][0]), {"id", "title", "description"})
        self.assertEqual(set(metadata["author"]["contact"]), {"name", "affiliation", "email", "social"})
        self.assertIn("environment", doc["target"])
        self.assertEqual(set(doc["target"]["owner"]), {"name", "affiliation", "email", "social"})
        log = doc["evaluations"][0]["assessment-logs"][0]
        for field in ("plan", "steps-executed", "end", "recommendation", "confidence-level", "evidence"):
            self.assertIn(field, log)
        self.assertEqual(set(log["plan"]), {"reference-id", "entry-id", "remarks"})
        self.assertEqual(log["confidence-level"], "High")
        self.assertEqual(len(log["evidence"]), 1)

    def test_maximal_doc_carries_every_optional_field(self):
        evaluation = ("evaluations", 0)
        log = evaluation + ("assessment-logs", 0)
        optional = [
            ("metadata", "version"), ("metadata", "date"), ("metadata", "draft"),
            ("metadata", "mapping-references", 0, "description"),
            ("metadata", "mapping-references", 0, "url"),
            ("metadata", "applicability-groups"),
            ("metadata", "lexicon", "remarks"),
            ("metadata", "author", "version"), ("metadata", "author", "description"),
            ("metadata", "author", "uri"),
            ("metadata", "author", "contact", "affiliation"), ("metadata", "author", "contact", "email"),
            ("metadata", "author", "contact", "social"),
            ("target", "version"), ("target", "description"), ("target", "uri"),
            ("target", "environment"),
            ("target", "owner", "affiliation"), ("target", "owner", "email"), ("target", "owner", "social"),
            evaluation + ("control", "remarks"),
            log + ("requirement", "remarks"),
            log + ("plan", "remarks"), log + ("steps-executed",), log + ("end",),
            log + ("recommendation",), log + ("confidence-level",),
            log + ("evidence", 0, "payload"), log + ("evidence", 0, "description"),
        ]
        doc = g.maximal_doc()
        for path in optional:
            with self.subTest(path=path):
                node = doc
                for part in path:
                    if isinstance(part, int):
                        self.assertIsInstance(node, list)
                        self.assertGreater(len(node), part)
                    else:
                        self.assertIn(part, node)
                    node = node[part]

    def test_maximal_doc_declares_every_referenced_mapping(self):
        doc = g.maximal_doc()
        declared = {reference["id"] for reference in doc["metadata"]["mapping-references"]}
        used = {doc["metadata"]["lexicon"]["reference-id"]}
        for evaluation in doc["evaluations"]:
            used.add(evaluation["control"]["reference-id"])
            for log in evaluation["assessment-logs"]:
                used.add(log["requirement"]["reference-id"])
                if "plan" in log:
                    used.add(log["plan"]["reference-id"])
        self.assertIn("TST-CTRL", declared)
        self.assertLessEqual(used, declared)
        self.assertEqual(len(declared), len(doc["metadata"]["mapping-references"]))

    def test_maximal_doc_formats_and_ceilings_hold(self):
        doc = g.maximal_doc()
        profile = g.load_profile({})
        email = r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$"
        metadata = doc["metadata"]
        for contact in (metadata["author"]["contact"], doc["target"]["owner"]):
            self.assertRegex(contact["email"], email)
            self.assertTrue(contact["email"].endswith(".invalid"))
        for entity in (metadata["author"], doc["target"]):
            self.assertRegex(entity["uri"], r"^https?://[^\s]+$")
        for reference in metadata["mapping-references"]:
            self.assertRegex(reference["url"], r"^(https?|file)://[^\s]+$")
        for url in [e["uri"] for e in (metadata["author"], doc["target"])] + \
                [r["url"] for r in metadata["mapping-references"]]:
            self.assertRegex(url, r"^https://example\.invalid/")
        self.assertEqual(g.ceiling_breaches(doc, profile), [])
        payload = g.serialize(doc)
        self.assertNotIn(b"arn:" + b"aws:", payload)
        self.assertNotIn(b"AKIA", payload)
        self.assertNotRegex(payload.decode("utf-8"), r"(^|[^0-9])[0-9]{12}([^0-9]|$)")

    def test_load_baseline_reads_reviewed_json(self):
        doc = g.load_baseline("evaluation-log")
        path = ROOT / "samples" / "shape-coverage" / "baseline" / "evaluation-log.json"
        self.assertEqual(doc, json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(next(iter(doc)), "metadata")

    def test_load_baseline_returns_independent_copies(self):
        first = g.load_baseline("evaluation-log")
        first["result"] = "Failed"
        self.assertEqual(g.load_baseline("evaluation-log")["result"], "Passed")


# The brief pinned 461, but the 1.3.0 CUE requires non-empty applicability, steps,
# and a closed #EntityType on target.type; the required-only document cannot
# serialize below 499.
MINIMAL_BYTES = 499


class SizeFamilyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = g.load_profile({})
        cls.seeds = g.size_cases(cls.profile)

    def test_bands_hit_exact_byte_counts(self):
        expected = {512, 1024, 4096, 65536, 524288,
                    self.profile.max_declared_size_bytes - 1,
                    self.profile.max_declared_size_bytes}
        sizes = {seed.knobs["target_bytes"] for seed in self.seeds if seed.family == "valid"}
        self.assertTrue(expected <= sizes)
        for seed in self.seeds:
            if seed.family == "valid":
                self.assertEqual(len(seed.payload), seed.knobs["target_bytes"], seed.slug)

    def test_solver_is_monotonic_and_exact(self):
        targets = [MINIMAL_BYTES, 500, 512, 1024, 4096, 65536, 524288]
        sizes = [len(g.serialize(g.solve_size(t, self.profile))) for t in targets]
        self.assertEqual(sizes, targets)

    def test_solver_refuses_impossible_targets(self):
        with self.assertRaises(g.ShapeError):
            g.solve_size(10, self.profile)
        with self.assertRaises(g.ShapeError):
            g.solve_size(self.profile.max_declared_size_bytes * 20, self.profile)

    def test_limit_plus_one_is_size_invalid(self):
        plus = next(s for s in self.seeds if s.family == "size-invalid" and s.slug == "limit-plus-one")
        self.assertEqual(len(plus.payload), self.profile.max_declared_size_bytes + 1)
        self.assertEqual(plus.expected["create_status"], 413)
        self.assertEqual(plus.expected["create_code"], "DECLARED_SIZE_UNSUPPORTED")

    def test_minimal_doc_is_pinned_size_and_valid(self):
        payload = g.serialize(g.minimal_doc())
        self.assertEqual(len(payload), MINIMAL_BYTES)
        self.assertEqual(g.check_strict(payload), [])
        self.assertEqual(g.check_shape(g.minimal_doc()), [])

    def test_solved_documents_are_valid_and_within_ceilings(self):
        for target in (MINIMAL_BYTES, 512, 4096, 65536, 524288, self.profile.max_declared_size_bytes):
            doc = g.solve_size(target, self.profile)
            self.assertEqual(g.check_shape(doc), [], target)
            self.assertEqual(g.ceiling_breaches(doc, self.profile), [], target)
            self.assertEqual(g.check_strict(g.serialize(doc)), [], target)

    def test_solver_fills_only_ascii_and_is_deterministic(self):
        first = g.serialize(g.solve_size(4096, self.profile))
        self.assertEqual(first, g.serialize(g.solve_size(4096, self.profile)))
        first.decode("ascii")

    def test_solver_refuses_when_members_ceiling_is_reached(self):
        tiny = g.Profile("tiny", 1048576, 32, 8, 64)
        with self.assertRaisesRegex(g.ShapeError, r"exceeds the capacity of 8 evaluations"):
            g.solve_size(100000, tiny)

    def test_solver_refuses_targets_between_evaluation_counts(self):
        tiny = g.Profile("tiny", 1048576, 32, 8, 64)
        message = g.minimal_doc()["evaluations"][0]["assessment-logs"][0]["message"]
        full = MINIMAL_BYTES + tiny.max_string_bytes - len(message)
        self.assertEqual(len(g.serialize(g.solve_size(full, tiny))), full)
        with self.assertRaisesRegex(g.ShapeError, rf"size {full + 1} falls between evaluation counts 1 and 2"):
            g.solve_size(full + 1, tiny)

    def test_solver_refuses_when_skeleton_message_exceeds_string_ceiling(self):
        zero = g.Profile("zero", 1048576, 32, 8, 0)
        with self.assertRaisesRegex(g.ShapeError, r"minimal document already exceeds the string ceiling"):
            g.solve_size(MINIMAL_BYTES, zero)

    def test_solver_names_the_breached_ceiling(self):
        narrow = g.Profile("narrow", 1048576, 32, 4, 65536)
        with self.assertRaisesRegex(g.ShapeError, r"breaches the members ceiling"):
            g.solve_size(MINIMAL_BYTES, narrow)

    def test_solver_measures_utf8_bytes_not_characters(self):
        original = g.minimal_doc

        def multibyte_doc():
            doc = original()
            doc["evaluations"][0]["name"] = "caf\u00e9\u6f22"
            doc["evaluations"][0]["message"] = "\u00e9"
            return doc

        profile = g.Profile("bytes", 1048576, 32, 8, 64)
        two = multibyte_doc()
        extra = copy.deepcopy(two["evaluations"][0])
        extra["message"] = "x"
        two["evaluations"].append(extra)
        base = len(g.serialize(multibyte_doc()))
        step = len(g.serialize(two)) - base
        full_first = base + 64 - len("\u00e9".encode("utf-8"))
        with mock.patch.object(g, "minimal_doc", multibyte_doc):
            for target in (full_first, full_first + step + 5, full_first + step + 63):
                doc = g.solve_size(target, profile)
                self.assertEqual(len(g.serialize(doc)), target)
                self.assertEqual(g.ceiling_breaches(doc, profile), [])
            with self.assertRaisesRegex(g.ShapeError, r"size \d+ falls between evaluation counts 1 and 2"):
                g.solve_size(full_first + 1, profile)

    def test_solver_names_every_breached_ceiling(self):
        both = g.Profile("both", 1048576, 3, 4, 65536)
        with self.assertRaisesRegex(g.ShapeError, r"breaches the depth and members ceilings$"):
            g.solve_size(MINIMAL_BYTES, both)
        with mock.patch.object(g, "ceiling_breaches", return_value=["depth", "members", "string_bytes"]):
            with self.assertRaisesRegex(
                g.ShapeError, r"breaches the depth, members and string_bytes ceilings$"
            ):
                g.solve_size(MINIMAL_BYTES, g.Profile("all", 1048576, 32, 256, 65536))

    def test_solver_refuses_below_skeleton(self):
        with self.assertRaises(g.ShapeError):
            g.solve_size(MINIMAL_BYTES - 1, self.profile)

    def test_valid_size_seeds_are_sealed_class_assumed(self):
        valid = [s for s in self.seeds if s.family == "valid"]
        self.assertTrue(valid)
        for seed in valid:
            self.assertEqual(seed.expected, g.EXPECTED_SEALED, seed.slug)
            self.assertEqual((seed.assertion_mode, seed.provenance), ("class", "assumed"), seed.slug)
            self.assertEqual(g.check_strict(seed.payload), [], seed.slug)
            self.assertIsNone(seed.declared_size, seed.slug)

    def test_size_invalid_seeds_are_exact_observed(self):
        invalid = {s.slug: s for s in self.seeds if s.family == "size-invalid"}
        self.assertEqual(set(invalid), {"limit-plus-one", "declared-over-limit"})
        expected = {"create_status": 413, "create_code": "DECLARED_SIZE_UNSUPPORTED",
                    "terminal": None, "terminal_reason": None, "failure_point": "create"}
        limit = self.profile.max_declared_size_bytes
        for seed in invalid.values():
            self.assertEqual(seed.expected, expected, seed.slug)
            self.assertEqual((seed.assertion_mode, seed.provenance), ("exact", "observed"), seed.slug)
        small = invalid["declared-over-limit"]
        self.assertEqual(small.declared_size, limit + 1)
        self.assertLess(len(small.payload), limit)
        self.assertEqual(g.check_strict(small.payload), [])
        self.assertEqual(g.check_shape(json.loads(small.payload)), [])

    def test_slugs_are_unique_and_bands_respect_limit(self):
        slugs = [s.slug for s in self.seeds]
        self.assertEqual(len(slugs), len(set(slugs)))
        small = g.Profile("small", 2048, 32, 256, 65536)
        sizes = sorted(s.knobs["target_bytes"] for s in g.size_cases(small) if s.family == "valid")
        self.assertEqual(sizes, sorted(set(sizes)))
        self.assertEqual(sizes[-2:], [2047, 2048])
        self.assertTrue(all(size <= 2048 for size in sizes))


# sha256 over "<id>\t<bytes>" lines of the default corpus, joined by "\n".
DEFAULT_CORPUS_FINGERPRINT = "8a6deb8b6a0c1583076c5861f6c8582549aa5307627bea1e5a81966bf0e74ca6"
CEILING_SLUG = r"^(depth|members|string)-([0-9]+)$"
CEILING_INDEX = {"depth": 0, "members": 1, "string": 2}


def corpus_fingerprint(profile, seeds):
    lines = [f"{g.case_id(profile.name, s.family, s.slug, s.knobs)}\t{len(s.payload)}" for s in seeds]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def declared_bytes(seed):
    return len(seed.payload) if seed.declared_size is None else seed.declared_size


class LimitOverrideTest(unittest.TestCase):
    def run_list(self, extra):
        env = {"PATH": "/usr/bin:/bin", **extra}
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "generate-shape-coverage.py"), "--list", "--count", "1000"],
            capture_output=True, text=True, env=env, cwd=ROOT, check=False)

    def test_default_corpus_is_unchanged_by_omission_rules(self):
        profile = g.load_profile({})
        seeds = g.all_cases(profile)
        self.assertEqual(len(seeds), 72)
        self.assertEqual(corpus_fingerprint(profile, seeds), DEFAULT_CORPUS_FINGERPRINT)

    def test_lowered_string_and_member_ceilings_skip_unreachable_size_bands(self):
        dropped = {
            "SHAPE_MAX_STRING_BYTES": ("1000", {"size-bytes-524288", "size-limit-minus-one", "size-limit",
                                                "limit-plus-one"}),
            "SHAPE_MAX_MEMBERS": ("8", {"size-limit-minus-one", "size-limit", "limit-plus-one"}),
        }
        default_size = {s.slug for s in g.size_cases(g.load_profile({}))}
        for var, (value, missing) in dropped.items():
            with self.subTest(var=var):
                profile = g.load_profile({var: value})
                seeds = g.all_cases(profile)
                capacity = profile.max_members * profile.max_string_bytes
                sized = [s for s in seeds if "target_bytes" in s.knobs]
                for seed in sized:
                    self.assertLessEqual(seed.knobs["target_bytes"], capacity, seed.slug)
                    self.assertEqual(len(seed.payload), seed.knobs["target_bytes"], seed.slug)
                self.assertEqual({s.slug for s in g.size_cases(profile)}, default_size - missing)
                result = self.run_list({var: value})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(result.stdout.splitlines()), len(seeds))

    def test_skeleton_breaching_profile_omits_every_size_band(self):
        for env in ({"SHAPE_MAX_DEPTH": "5"}, {"SHAPE_MAX_MEMBERS": "4"}, {"SHAPE_MAX_STRING_BYTES": "9"}):
            with self.subTest(env=env):
                profile = g.load_profile(env)
                seeds = g.all_cases(profile)
                self.assertFalse([s.slug for s in seeds if "target_bytes" in s.knobs])
                self.assertEqual(self.run_list(env).returncode, 0)

    def test_lowered_size_limit_omits_cases_that_would_be_413(self):
        profile = g.load_profile({"EVIDENCE_MAX_SIZE": "100000"})
        seeds = g.all_cases(profile)
        for seed in seeds:
            if seed.expected["create_status"] != 413:
                self.assertLessEqual(declared_bytes(seed), 100000, seed.slug)
        keys = {(s.family, s.slug) for s in seeds}
        for absent in (("valid", "evaluations-256"), ("valid", "assessment_logs-256"),
                       ("schema-invalid", "members-257")):
            self.assertNotIn(absent, keys)
        for present in (("valid", "size-limit"), ("size-invalid", "limit-plus-one"),
                        ("size-invalid", "declared-over-limit"), ("schema-invalid", "string-65537")):
            self.assertIn(present, keys)
        plus = next(s for s in seeds if s.slug == "limit-plus-one")
        self.assertEqual((len(plus.payload), plus.expected["create_status"]), (100001, 413))
        for direct in (g.valid_cases(profile), g.schema_invalid_cases(profile), g.size_cases(profile)):
            for seed in direct:
                if seed.expected["create_status"] != 413:
                    self.assertLessEqual(declared_bytes(seed), 100000, seed.slug)
        result = self.run_list({"EVIDENCE_MAX_SIZE": "100000"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), len(seeds))

    def test_tiny_size_limit_omits_every_non_413_case_above_it(self):
        profile = g.load_profile({"EVIDENCE_MAX_SIZE": "100"})
        seeds = g.all_cases(profile)
        for seed in seeds:
            if seed.expected["create_status"] != 413:
                self.assertLessEqual(declared_bytes(seed), 100, seed.slug)
        self.assertEqual({s.family for s in seeds}, {"schema-invalid", "json-invalid", "size-invalid"})
        self.assertEqual({s.slug for s in seeds if s.family != "size-invalid"}, {"empty-object", "array", "scalar"})
        self.assertEqual({s.slug for s in seeds if s.family == "size-invalid"}, {"declared-over-limit"})

    def test_ceiling_breach_slugs_match_the_measured_value(self):
        envs = ({}, {"SHAPE_MAX_DEPTH": "5"}, {"SHAPE_MAX_DEPTH": "8"}, {"SHAPE_MAX_MEMBERS": "5"},
                {"SHAPE_MAX_MEMBERS": "8"}, {"SHAPE_MAX_STRING_BYTES": "9"}, {"SHAPE_MAX_STRING_BYTES": "1000"})
        for env in envs:
            profile = g.load_profile(env)
            for seed in g.schema_invalid_cases(profile):
                match = re.match(CEILING_SLUG, seed.slug)
                if not match:
                    continue
                with self.subTest(env=env, slug=seed.slug):
                    measured = g._measure(json.loads(seed.payload))[CEILING_INDEX[match.group(1)]]
                    self.assertEqual(int(match.group(2)), measured)

    def test_ceiling_case_is_absent_when_the_skeleton_already_breaches(self):
        slugs = {s.slug for s in g.schema_invalid_cases(g.load_profile({"SHAPE_MAX_DEPTH": "5"}))}
        self.assertFalse({s for s in slugs if s.startswith("depth-")})
        slugs = {s.slug for s in g.schema_invalid_cases(g.load_profile({"SHAPE_MAX_MEMBERS": "5"}))}
        self.assertFalse({s for s in slugs if s.startswith("members-")})
        slugs = {s.slug for s in g.schema_invalid_cases(g.load_profile({"SHAPE_MAX_STRING_BYTES": "9"}))}
        self.assertFalse({s for s in slugs if s.startswith("string-")})
        slugs = {s.slug for s in g.schema_invalid_cases(g.load_profile({"SHAPE_MAX_MEMBERS": "8"}))}
        self.assertIn("members-9", slugs)


JSON_INVALID_REASONS = {
    "bom": "bom",
    "duplicate-member": "duplicate_member",
    "trailing-value": "trailing_value",
    "decimal": "non_integer_number",
    "exponent": "non_integer_number",
    "negative-zero": "negative_zero",
    "integer-out-of-range": "integer_out_of_range",
    "array": "not_object",
    "scalar": "not_object",
    "gzip": "compressed",
    "yaml": "invalid_syntax",
}
QUARANTINED = {"create_status": 201, "create_code": None, "terminal": "QUARANTINED",
               "terminal_reason": "SCHEMA_INVALID", "failure_point": "ingest"}


class MalformedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = g.load_profile({})
        cls.seeds = g.all_cases(cls.profile)

    def test_json_invalid_cases_fail_strict_with_named_reason(self):
        seeds = {s.slug: s for s in self.seeds if s.family == "json-invalid"}
        self.assertEqual(set(seeds), set(JSON_INVALID_REASONS))
        for slug, reason in JSON_INVALID_REASONS.items():
            with self.subTest(slug=slug):
                self.assertIn(reason, g.check_strict(seeds[slug].payload))

    def test_live_accepted_malformed_cases_are_observed_not_asserted(self):
        accepted = {
            "json-invalid": g.ACCEPTED_JSON_SLUGS,
            "schema-invalid": g.ACCEPTED_SCHEMA_SLUGS,
        }
        self.assertTrue(all(accepted.values()))
        seeds = {(seed.family, seed.slug): seed for seed in self.seeds}
        for family, slugs in accepted.items():
            for slug in slugs:
                with self.subTest(family=family, slug=slug):
                    seed = seeds[(family, slug)]
                    self.assertEqual(seed.assertion_mode, "observe")
                    self.assertEqual(seed.provenance, "observed")
                    self.assertEqual(seed.expected["terminal"], "SEALED")
                    self.assertIsNone(seed.expected["failure_point"])

    def test_wrong_type_is_rejected_at_create(self):
        seed = next(seed for seed in self.seeds if seed.slug == "wrong-type")
        self.assertEqual(
            seed.expected,
            {"create_status": 400, "create_code": "INVALID_REQUEST",
             "terminal": None, "terminal_reason": None, "failure_point": "create"},
        )
        self.assertEqual(seed.assertion_mode, "exact")
        self.assertEqual(seed.provenance, "observed")

    def test_schema_invalid_cases_pass_strict_and_fail_shape_or_ceiling(self):
        shape_messages = {
            "empty-object": "$.metadata: required object",
            "missing-evaluations": "$.evaluations: required non-empty array",
            "wrong-type": "$.metadata.type: must be EvaluationLog",
            "empty-assessment-logs": "$.evaluations[0].assessment-logs: required non-empty array",
        }
        slugs = set()
        for seed in self.seeds:
            if seed.family != "schema-invalid":
                continue
            slugs.add(seed.slug)
            with self.subTest(slug=seed.slug):
                self.assertEqual(g.check_strict(seed.payload), [])
                doc = json.loads(seed.payload)
                problems = g.check_shape(doc)
                if seed.slug in shape_messages:
                    self.assertTrue(any(shape_messages[seed.slug] in p for p in problems), problems)
                else:
                    self.assertEqual(problems, [])
                    self.assertTrue(g.ceiling_breaches(doc, self.profile))
        self.assertEqual(slugs, {"empty-object", "missing-evaluations", "wrong-type",
                                 "empty-assessment-logs", "depth-33", "members-257", "string-65537"})

    def test_every_ceiling_breach_is_genuine(self):
        depth = next(s for s in self.seeds if s.slug == "depth-33")
        members = next(s for s in self.seeds if s.slug == "members-257")
        string = next(s for s in self.seeds if s.slug == "string-65537")
        self.assertIn("depth", g.ceiling_breaches(json.loads(depth.payload), self.profile))
        self.assertIn("members", g.ceiling_breaches(json.loads(members.payload), self.profile))
        self.assertIn("string_bytes", g.ceiling_breaches(json.loads(string.payload), self.profile))

    def test_ceiling_breaches_overshoot_by_exactly_one(self):
        by_slug = {s.slug: json.loads(s.payload) for s in self.seeds if s.family == "schema-invalid"}
        self.assertEqual(g._measure(by_slug["depth-33"])[0], self.profile.max_depth + 1)
        self.assertEqual(g._measure(by_slug["members-257"])[1], self.profile.max_members + 1)
        self.assertEqual(g._measure(by_slug["string-65537"])[2], self.profile.max_string_bytes + 1)
        for slug in ("depth-33", "members-257", "string-65537"):
            self.assertEqual(len(g.ceiling_breaches(by_slug[slug], self.profile)), 1, slug)

    def test_ceiling_slugs_follow_the_profile(self):
        small = g.Profile("small", 1048576, 8, 8, 60)
        slugs = {s.slug for s in g.schema_invalid_cases(small)}
        self.assertTrue({"depth-9", "members-9", "string-61"} <= slugs)
        for seed in g.schema_invalid_cases(small):
            if seed.slug in {"depth-9", "members-9", "string-61"}:
                self.assertTrue(g.ceiling_breaches(json.loads(seed.payload), small), seed.slug)

    def test_every_case_has_a_checkable_outcome(self):
        keys = {"create_status", "create_code", "terminal", "terminal_reason", "failure_point"}
        for seed in self.seeds:
            self.assertIn(seed.assertion_mode, {"exact", "class", "observe"})
            self.assertIn(seed.provenance, {"documented", "observed", "assumed"})
            self.assertIn(seed.expected["failure_point"], {"create", "storage", "ingest", None})
            self.assertEqual(set(seed.expected), keys, seed.slug)
            if seed.expected["terminal"] == "SEALED":
                self.assertIsNone(seed.expected["failure_point"], seed.slug)
            else:
                self.assertIsNotNone(seed.expected["failure_point"], seed.slug)

    def test_semantic_malformed_cases_pin_expected_outcomes(self):
        self.assertEqual(g.EXPECTED_QUARANTINED, QUARANTINED)
        for seed in self.seeds:
            if seed.family == "schema-invalid":
                if seed.slug in g.ACCEPTED_SCHEMA_SLUGS:
                    self.assertEqual((seed.expected, seed.assertion_mode, seed.provenance),
                                     (g.EXPECTED_ACCEPTED, "observe", "observed"), seed.slug)
                elif seed.slug == "wrong-type":
                    self.assertEqual((seed.assertion_mode, seed.provenance),
                                     ("exact", "observed"), seed.slug)
                else:
                    self.assertEqual((seed.expected, seed.assertion_mode, seed.provenance),
                                     (QUARANTINED, "class", "assumed"), seed.slug)
            elif seed.family == "json-invalid":
                if seed.slug in g.ACCEPTED_JSON_SLUGS:
                    self.assertEqual((seed.expected, seed.assertion_mode, seed.provenance),
                                     (g.EXPECTED_ACCEPTED, "observe", "observed"), seed.slug)
                else:
                    self.assertEqual((seed.expected, seed.assertion_mode, seed.provenance),
                                     (QUARANTINED, "class", "documented"), seed.slug)

    def test_textual_mutations_apply_once_to_the_root(self):
        base = g.serialize(self.valid_with_payload())
        self.assertEqual(base.count(b'"payload":1}'), 1)
        self.assertTrue(base.startswith(b'{"metadata"'))
        seeds = {s.slug: s for s in self.seeds if s.family == "json-invalid"}
        self.assertEqual(seeds["bom"].payload, b"\xef\xbb\xbf" + base)
        self.assertEqual(seeds["duplicate-member"].payload,
                         base.replace(b'{"metadata"', b'{"result":"Passed","metadata"', 1))
        self.assertEqual(seeds["trailing-value"].payload, base + b"{}")
        self.assertEqual(seeds["decimal"].payload, base.replace(b'"payload":1}', b'"payload":1.5}'))
        self.assertEqual(seeds["exponent"].payload, base.replace(b'"payload":1}', b'"payload":1e3}'))
        self.assertEqual(seeds["negative-zero"].payload, base.replace(b'"payload":1}', b'"payload":-0}'))
        self.assertEqual(seeds["integer-out-of-range"].payload,
                         base.replace(b'"payload":1}', b'"payload":9007199254740992}'))
        self.assertEqual(seeds["array"].payload, b"[]")
        self.assertEqual(seeds["scalar"].payload, b'"x"')

    def test_each_numeric_mutation_triggers_only_its_reason(self):
        seeds = {s.slug: s for s in self.seeds if s.family == "json-invalid"}
        for slug in ("decimal", "exponent", "negative-zero", "integer-out-of-range",
                     "bom", "duplicate-member", "trailing-value"):
            with self.subTest(slug=slug):
                self.assertEqual(g.check_strict(seeds[slug].payload), [JSON_INVALID_REASONS[slug]])

    @staticmethod
    def valid_with_payload():
        doc = copy.deepcopy(g.minimal_doc())
        doc["evaluations"][0]["assessment-logs"][0]["evidence"] = [g._evidence_item(1, 1)]
        return doc

    def test_gzip_and_yaml_cases_are_deterministic_and_faithful(self):
        import gzip
        seeds = {s.slug: s for s in self.seeds if s.family == "json-invalid"}
        valid = g.serialize(self.valid_with_payload())
        self.assertEqual(gzip.decompress(seeds["gzip"].payload), valid)
        self.assertEqual(seeds["gzip"].payload, gzip.compress(valid, mtime=0))
        self.assertEqual(seeds["gzip"].payload, next(
            s for s in g.json_invalid_cases() if s.slug == "gzip").payload)
        yaml_bytes = (ROOT / "samples" / "good" / "evaluation-log.yaml").read_bytes()
        self.assertEqual(seeds["yaml"].payload, yaml_bytes)

    def test_integrity_case_declares_a_wrong_digest_for_a_valid_document(self):
        seeds = g.integrity_cases()
        self.assertEqual(len(seeds), 1)
        seed = seeds[0]
        self.assertEqual(seed.family, "integrity")
        self.assertEqual(seed.payload, g.serialize(g.minimal_doc()))
        self.assertEqual(seed.declared_digest, "sha256:" + "0" * 64)
        self.assertNotEqual(seed.declared_digest, g.sha256_digest(seed.payload))
        self.assertEqual(seed.expected, {"create_status": 201, "create_code": None, "terminal": None,
                                         "terminal_reason": None, "failure_point": "storage"})
        self.assertEqual((seed.assertion_mode, seed.provenance), ("exact", "observed"))
        self.assertEqual(g.check_strict(seed.payload), [])
        self.assertEqual(g.check_shape(json.loads(seed.payload)), [])

    def test_rejected_type_cases_are_valid_documents_of_other_types(self):
        seeds = g.rejected_type_cases()
        types = []
        for seed in seeds:
            doc = json.loads(seed.payload)
            types.append(doc["metadata"]["type"])
            self.assertEqual(seed.family, "rejected-type")
            self.assertEqual(g.check_strict(seed.payload), [])
            self.assertEqual(seed.expected, {"create_status": 400, "create_code": "INVALID_REQUEST",
                                             "terminal": None, "terminal_reason": None,
                                             "failure_point": "create"})
            self.assertEqual((seed.assertion_mode, seed.provenance), ("exact", "observed"))
        self.assertEqual(sorted(types), ["GuidanceCatalog", "MappingDocument", "Policy"])

    def test_corpus_ordering_and_uniqueness(self):
        order = {family: index for index, family in enumerate(g.FAMILIES)}
        keys = [(order[s.family], s.slug) for s in self.seeds]
        self.assertEqual(keys, sorted(keys))
        ids = [g.case_id(self.profile.name, s.family, s.slug, s.knobs) for s in self.seeds]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual({s.family for s in self.seeds}, set(g.FAMILIES))
        self.assertEqual(self.seeds, g.all_cases(self.profile))

    def test_duplicate_case_ids_are_refused(self):
        duplicate = g.rejected_type_cases()[0]
        with mock.patch.object(g, "rejected_type_cases", return_value=[duplicate, duplicate]):
            with self.assertRaises(g.ShapeError):
                g.all_cases(self.profile)

    def test_case_id_shape_and_knob_sensitivity(self):
        first = g.case_id("p", "valid", "slug", {"a": 1, "b": 2})
        self.assertRegex(first, r"^p-valid-slug-[0-9a-f]{8}$")
        self.assertEqual(first, g.case_id("p", "valid", "slug", {"b": 2, "a": 1}))
        self.assertNotEqual(first, g.case_id("p", "valid", "slug", {"a": 1, "b": 3}))
        digest = hashlib.sha256(b'{"a":1,"b":2}').hexdigest()[:8]
        self.assertTrue(first.endswith(digest))

    def test_select_batch_slices_and_validates(self):
        seeds = list(range(7))
        self.assertEqual(g.select_batch(seeds, 0, 3), [0, 1, 2])
        self.assertEqual(g.select_batch(seeds, 5, 10), [5, 6])
        self.assertEqual(g.select_batch(seeds, 6, 1), [6])
        for offset, count in ((-1, 1), (0, 0), (0, -2), (7, 1), (99, 1)):
            with self.subTest(offset=offset, count=count):
                with self.assertRaises(g.ShapeError):
                    g.select_batch(seeds, offset, count)

    def test_batches_tile_the_corpus(self):
        seen = []
        offset = 0
        while offset < len(self.seeds):
            seen.extend(g.select_batch(self.seeds, offset, 10))
            offset += 10
        self.assertEqual(seen, self.seeds)


class MaterializeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = g.load_profile({})
        cls.seeds = g.all_cases(cls.profile)

    def test_write_batch_records_and_writes_exactly_one_batch(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            batch = g.select_batch(self.seeds, 0, 5)
            manifest = g.write_batch(self.profile, batch, Path(tmp), 0, 5)
            self.assertEqual(manifest["generation"]["batch"], {"offset": 0, "count": 5})
            self.assertEqual([c["id"] for c in manifest["cases"]],
                             [g.case_id(self.profile.name, s.family, s.slug, s.knobs) for s in batch])
            for case in manifest["cases"]:
                path = Path(tmp) / case["file"]
                data = path.read_bytes()
                self.assertEqual(len(data), case["bytes"])
                self.assertEqual(g.sha256_digest(data), case["sha256"])
                self.assertEqual(g.s3_checksum(data), case["s3_checksum"])
            self.assertEqual(sorted(p.name for p in (Path(tmp) / "cases").iterdir()),
                             sorted(Path(c["file"]).name for c in manifest["cases"]))

    def test_tail_batch_records_requested_count_but_writes_only_remaining_cases(self):
        offset = len(self.seeds) - 2
        batch = g.select_batch(self.seeds, offset, 7)
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            manifest = g.write_batch(self.profile, batch, Path(tmp), offset, 7)
            self.assertEqual(manifest["generation"]["batch"], {"offset": offset, "count": 7})
            self.assertEqual(len(manifest["cases"]), 2)
            self.assertEqual(sorted(p.name for p in (Path(tmp) / "cases").iterdir()),
                             sorted(Path(c["file"]).name for c in manifest["cases"]))

    def test_manifest_has_the_spec_keys_and_whole_corpus_total(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            manifest = g.write_batch(self.profile, self.seeds[:3], Path(tmp), 0, 3)
            on_disk = json.loads((Path(tmp) / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest, on_disk)
        self.assertEqual(set(manifest), {"generator", "generation", "cases"})
        self.assertEqual(manifest["generator"], {"name": "generate-shape-coverage",
                                                 "version": g.GENERATOR_VERSION})
        generation = manifest["generation"]
        self.assertEqual(set(generation), {"generator_version", "profile", "limits", "batch", "total_cases"})
        self.assertEqual(generation["generator_version"], g.GENERATOR_VERSION)
        self.assertEqual(generation["profile"], self.profile.name)
        self.assertEqual(generation["total_cases"], len(self.seeds))
        self.assertEqual(len(manifest["cases"]), 3)
        self.assertEqual(generation["limits"], {
            "max_declared_size_bytes": self.profile.max_declared_size_bytes,
            "max_depth": self.profile.max_depth,
            "max_members": self.profile.max_members,
            "max_string_bytes": self.profile.max_string_bytes,
            "size_provenance": "observed",
            "ceilings_provenance": "assumed",
        })

    def test_case_entries_carry_exactly_the_spec_keys(self):
        keys = {"id", "profile", "family", "knobs", "file", "bytes", "sha256", "s3_checksum",
                "declared_size", "declared_digest", "expected", "assertion_mode", "provenance"}
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            manifest = g.write_batch(self.profile, self.seeds[:2], Path(tmp), 0, 2)
        for case, seed in zip(manifest["cases"], self.seeds[:2]):
            self.assertEqual(set(case), keys)
            self.assertEqual(case["file"], f"cases/{case['id']}.json")
            self.assertEqual(case["profile"], self.profile.name)
            self.assertEqual((case["family"], case["knobs"]), (seed.family, seed.knobs))
            self.assertEqual(case["expected"], seed.expected)

    def test_declared_values_default_to_actual_and_honor_seed_overrides(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            plain = g.materialize(self.seeds[0], self.profile, Path(tmp))
            self.assertEqual(plain["declared_size"], plain["bytes"])
            self.assertEqual(plain["declared_digest"], plain["sha256"])
            over = next(s for s in self.seeds if s.slug == "declared-over-limit")
            entry = g.materialize(over, self.profile, Path(tmp))
            self.assertEqual(entry["declared_size"], over.declared_size)
            self.assertNotEqual(entry["declared_size"], entry["bytes"])
            self.assertEqual(entry["declared_digest"], entry["sha256"])
            wrong = next(s for s in self.seeds if s.family == "integrity")
            entry = g.materialize(wrong, self.profile, Path(tmp))
            self.assertEqual(entry["declared_digest"], "sha256:" + "0" * 64)
            self.assertNotEqual(entry["declared_digest"], entry["sha256"])
            self.assertEqual(entry["declared_size"], entry["bytes"])

    def test_write_batch_clears_stale_cases_only_under_its_directory(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            stale = Path(tmp) / "cases" / "stale.json"
            stale.parent.mkdir()
            stale.write_text("{}", encoding="utf-8")
            sibling = Path(tmp) / "keep.txt"
            sibling.write_text("keep", encoding="utf-8")
            g.write_batch(self.profile, self.seeds[:1], Path(tmp), 0, 1)
            self.assertFalse(stale.exists())
            self.assertTrue(sibling.exists())

    def test_repeated_batches_are_byte_identical(self):
        outputs = []
        for _ in range(2):
            with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
                g.write_batch(self.profile, self.seeds[:12], Path(tmp), 0, 12)
                tree = {str(p.relative_to(tmp)): p.read_bytes()
                        for p in sorted(Path(tmp).rglob("*")) if p.is_file()}
                outputs.append(tree)
        self.assertEqual(outputs[0], outputs[1])

    def test_sanitize_check_passes_clean_and_rejects_planted_arn(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            (Path(tmp) / "ok.json").write_text('{"a":1}\n', encoding="utf-8")
            g.run_sanitize_check(Path(tmp))
            (Path(tmp) / "bad.json").write_text('{"a":"arn:' + 'aws:s3:::x"}\n', encoding="utf-8")
            with self.assertRaises(g.ShapeError) as raised:
                g.run_sanitize_check(Path(tmp))
            self.assertIn("ARN", str(raised.exception))
            self.assertIn("bad.json", str(raised.exception))
            self.assertNotIn("ok.json", str(raised.exception))

    def test_sanitize_failure_message_is_bounded_for_one_line_json(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            filler = "x" * (1024 * 1024)
            extra = 50
            (Path(tmp) / "huge.json").write_text(
                '{"a":"arn:' + 'aws:s3:::x","b":"' + filler + '"}\n'
                + ''.join('"arn:' + f'aws:s3:::line-{n}"\n' for n in range(extra)), encoding="utf-8")
            with self.assertRaises(g.ShapeError) as raised:
                g.run_sanitize_check(Path(tmp))
        message = str(raised.exception)
        self.assertIn("huge.json", message)
        self.assertIn("ARN", message)
        self.assertIn("...", message)
        captured = 1 + 1 + extra
        hidden = captured - g.SANITIZE_LINE_CAP
        lines = message.splitlines()
        self.assertEqual(len(lines), g.SANITIZE_LINE_CAP + 1)
        self.assertEqual(lines[-1], f"... {hidden} more lines")
        self.assertNotIn(f"line-{extra - 1}", message)
        self.assertLess(len(message), (g.SANITIZE_LINE_CAP + 1) * (g.SANITIZE_LINE_LIMIT + 4) + 200)
        for line in lines[1:]:
            self.assertLessEqual(len(line), g.SANITIZE_LINE_LIMIT + len("..."))

    def test_write_batch_removes_cases_and_manifest_when_sanitize_fails(self):
        planted = g.CaseSeed("valid", "planted", {"knob": "planted"},
                             b'{"a":"arn:' + b'aws:s3:::x"}\n', dict(g.EXPECTED_SEALED), "class", "assumed")
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            (Path(tmp) / "manifest.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(g.ShapeError) as raised:
                g.write_batch(self.profile, [planted], Path(tmp), 0, 1)
            self.assertIn("planted", str(raised.exception))
            self.assertFalse((Path(tmp) / "cases").exists())
            self.assertFalse((Path(tmp) / "manifest.json").exists())
            self.assertTrue(Path(tmp).is_dir())

    def test_write_batch_refuses_directories_outside_test_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp)
            self.assertFalse(outside.resolve().is_relative_to((ROOT / ".test-output").resolve()))
            victim = outside / "cases" / "precious.json"
            victim.parent.mkdir()
            victim.write_text("keep", encoding="utf-8")
            before = sorted(p.relative_to(outside) for p in outside.rglob("*"))
            with self.assertRaises(g.ShapeError):
                g.write_batch(self.profile, self.seeds[:1], outside, 0, 1)
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
            self.assertEqual(sorted(p.relative_to(outside) for p in outside.rglob("*")), before)

    def test_write_batch_treats_a_symlink_loop_as_a_shape_error(self):
        loop = ROOT / ".test-output" / "write-loop"
        loop.unlink(missing_ok=True)
        loop.symlink_to(loop)
        try:
            with self.assertRaises(g.ShapeError):
                g.write_batch(self.profile, self.seeds[:1], loop, 0, 1)
        finally:
            loop.unlink()

    def test_write_batch_refuses_symlink_escaping_test_output(self):
        with tempfile.TemporaryDirectory() as outside, \
                tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            link = Path(tmp) / "escape"
            link.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(g.ShapeError):
                g.write_batch(self.profile, self.seeds[:1], link, 0, 1)
            self.assertEqual(list(Path(outside).iterdir()), [])

    def test_write_batch_rejects_cases_file_and_keeps_previous_manifest(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text('{"previous": true}\n', encoding="utf-8")
            (Path(tmp) / "cases").write_text("not a directory", encoding="utf-8")
            with self.assertRaises(g.ShapeError) as raised:
                g.write_batch(self.profile, self.seeds[:1], Path(tmp), 0, 1)
            self.assertIn("cases", str(raised.exception))
            self.assertEqual(manifest.read_text(encoding="utf-8"), '{"previous": true}\n')
            self.assertEqual((Path(tmp) / "cases").read_text(encoding="utf-8"), "not a directory")

    def test_write_batch_reports_unpreparable_output_directory(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("regular file", encoding="utf-8")
            with self.assertRaises(g.ShapeError) as raised:
                g.write_batch(self.profile, self.seeds[:1], blocker / "batch", 0, 1)
            self.assertIn("cannot prepare output directory", str(raised.exception))
            self.assertEqual(blocker.read_text(encoding="utf-8"), "regular file")

    def test_write_batch_rechecks_confinement_after_creating_directories(self):
        real_mkdir = Path.mkdir
        for swapped in ("batch", "cases"):
            with self.subTest(swapped=swapped), tempfile.TemporaryDirectory() as outside, \
                    tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
                output = Path(tmp).resolve() / "batch"
                victim = output if swapped == "batch" else output / "cases"
                done = []

                def mkdir_then_swap(path, *args, **kwargs):
                    real_mkdir(path, *args, **kwargs)
                    if path == victim and not done:
                        done.append(path)
                        path.rmdir()
                        path.symlink_to(outside, target_is_directory=True)

                with mock.patch.object(Path, "mkdir", autospec=True, side_effect=mkdir_then_swap):
                    with self.assertRaises(g.ShapeError):
                        g.write_batch(self.profile, self.seeds[:1], output, 0, 1)
                self.assertEqual(list(Path(outside).iterdir()), [])

    def test_materialize_refuses_directories_outside_test_output(self):
        with tempfile.TemporaryDirectory() as outside:
            with self.assertRaises(g.ShapeError):
                g.materialize(self.seeds[0], self.profile, Path(outside))
            self.assertEqual(list(Path(outside).iterdir()), [])

    def test_write_batch_does_not_publish_a_manifest_when_sanitize_fails(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            (Path(tmp) / "manifest.json").write_text("{}", encoding="utf-8")
            with mock.patch.object(g, "run_sanitize_check", side_effect=g.ShapeError("planted")):
                with self.assertRaises(g.ShapeError):
                    g.write_batch(self.profile, self.seeds[:1], Path(tmp), 0, 1)
            self.assertFalse((Path(tmp) / "manifest.json").exists())

    def test_full_corpus_passes_the_sanitizer(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            g.write_batch(self.profile, self.seeds, Path(tmp), 0, len(self.seeds))
            self.assertEqual(len(list((Path(tmp) / "cases").iterdir())), len(self.seeds))


class MainTest(unittest.TestCase):
    def run_main(self, argv, env):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            code = g.main(argv, env)
        return code, out.getvalue()

    def test_main_writes_default_batch_under_profile_directory(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            code, _ = self.run_main([], {"SHAPE_OUTPUT_DIR": tmp})
            self.assertEqual(code, 0)
            manifest = json.loads((Path(tmp) / "default" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["generation"]["batch"], {"offset": 0, "count": 10})
            self.assertEqual(len(manifest["cases"]), 10)

    def test_main_builds_the_corpus_once_per_write(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            with mock.patch.object(g, "all_cases", wraps=g.all_cases) as spy:
                code, _ = self.run_main(["--count", "2"], {"SHAPE_OUTPUT_DIR": tmp})
            self.assertEqual(code, 0)
            self.assertEqual(spy.call_count, 1)
            manifest = json.loads((Path(tmp) / "default" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["generation"]["total_cases"], 72)

    def test_write_batch_records_a_supplied_total_without_rebuilding(self):
        seeds = g.all_cases(g.load_profile({}))
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            with mock.patch.object(g, "all_cases", side_effect=AssertionError("rebuilt")):
                manifest = g.write_batch(g.load_profile({}), seeds[:1], Path(tmp), 0, 1, total_cases=99)
        self.assertEqual(manifest["generation"]["total_cases"], 99)

    def test_flags_override_environment(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            env = {"SHAPE_OUTPUT_DIR": tmp, "SHAPE_CASE_OFFSET": "1", "SHAPE_CASE_COUNT": "2"}
            self.run_main([], env)
            manifest = json.loads((Path(tmp) / "default" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["generation"]["batch"], {"offset": 1, "count": 2})
            self.run_main(["--offset", "3", "--count", "4", "--output", tmp], {})
            manifest = json.loads((Path(tmp) / "default" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["generation"]["batch"], {"offset": 3, "count": 4})
            all_ids = [g.case_id("default", s.family, s.slug, s.knobs)
                       for s in g.all_cases(g.load_profile({}))]
            self.assertEqual([c["id"] for c in manifest["cases"]], all_ids[3:7])

    def test_list_prints_tab_separated_rows_and_writes_nothing(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            code, text = self.run_main(["--list", "--count", "3"], {"SHAPE_OUTPUT_DIR": tmp})
            self.assertEqual(code, 0)
            self.assertEqual(list(Path(tmp).iterdir()), [])
        rows = [line.split("\t") for line in text.splitlines()]
        self.assertEqual(len(rows), 3)
        profile = g.load_profile({})
        for row, seed in zip(rows, g.all_cases(profile)):
            self.assertEqual(row, [g.case_id(profile.name, seed.family, seed.slug, seed.knobs),
                                   seed.family, str(len(seed.payload)),
                                   seed.assertion_mode, seed.provenance])

    def test_list_does_not_validate_the_output_directory(self):
        outside = "/tmp/shape-coverage-unconfined"
        for env, argv in (({"SHAPE_OUTPUT_DIR": outside}, ["--list", "--count", "2"]),
                          ({}, ["--list", "--count", "2", "--output", outside])):
            with self.subTest(env=env, argv=argv):
                code, text = self.run_main(argv, env)
                self.assertEqual(code, 0)
                self.assertEqual(len(text.splitlines()), 2)

    def test_readme_list_example_matches_generator_output(self):
        readme = (ROOT / "samples" / "shape-coverage" / "README.md").read_text(encoding="utf-8")
        code, text = self.run_main(["--list", "--offset", "66", "--count", "3"], {})
        self.assertEqual(code, 0)
        self.assertEqual(len(text.splitlines()), 3)
        for line in text.splitlines():
            self.assertIn(line, readme)

    def test_invalid_configuration_raises_shape_error(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            base = {"SHAPE_OUTPUT_DIR": tmp}
            bad = [
                ({**base, "SHAPE_CASE_COUNT": "0"}, []),
                ({**base, "SHAPE_CASE_COUNT": "abc"}, []),
                ({**base, "SHAPE_CASE_OFFSET": "-1"}, []),
                ({**base, "SHAPE_CASE_OFFSET": "9999"}, []),
                ({**base, "SHAPE_PROFILE": "nope"}, []),
                ({"SHAPE_OUTPUT_DIR": "/tmp"}, []),
                (base, ["--count", "0"]),
                (base, ["--offset", "x"]),
                (base, ["--output", "../outside"]),
            ]
            for env, argv in bad:
                with self.subTest(env=env, argv=argv):
                    with self.assertRaises(g.ShapeError):
                        g.main(argv, env)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_script_writes_a_batch_and_exits_zero(self):
        env = {"PATH": "/usr/bin:/bin"}
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            result = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "generate-shape-coverage.py"),
                 "--count", "2", "--output", tmp],
                capture_output=True, text=True, env=env, cwd=ROOT)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            out = Path(tmp) / "default"
            self.assertEqual(len(list((out / "cases").glob("*.json"))), 2)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["cases"]), 2)

    def test_script_exits_two_on_invalid_configuration(self):
        env = {"PATH": "/usr/bin:/bin", "SHAPE_CASE_COUNT": "0"}
        result = subprocess.run([sys.executable, str(ROOT / "scripts" / "generate-shape-coverage.py")],
                                capture_output=True, text=True, env=env, cwd=ROOT)
        self.assertEqual(result.returncode, 2)
        self.assertIn("SHAPE_CASE_COUNT", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


class IntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = g.load_profile({})
        cls.seeds = g.all_cases(cls.profile)
        cls.tmp = tempfile.TemporaryDirectory(dir=ROOT / ".test-output")
        cls.addClassCleanup(cls.tmp.cleanup)

    def test_batches_tile_the_corpus_without_gaps_or_repeats(self):
        seen = []
        for offset in range(0, len(self.seeds), 7):
            manifest = g.write_batch(self.profile, g.select_batch(self.seeds, offset, 7),
                                     Path(self.tmp.name), offset, 7)
            seen.extend(case["id"] for case in manifest["cases"])
        self.assertEqual(seen, [g.case_id(self.profile.name, s.family, s.slug, s.knobs) for s in self.seeds])

    def test_manifest_describes_only_its_batch(self):
        manifest = g.write_batch(self.profile, g.select_batch(self.seeds, 3, 4),
                                 Path(self.tmp.name), 3, 4)
        self.assertEqual(manifest["generation"]["batch"], {"offset": 3, "count": 4})
        self.assertEqual(len(manifest["cases"]), 4)

    def test_case_ids_are_stable_and_profile_sensitive(self):
        first = [g.case_id("default", s.family, s.slug, s.knobs) for s in self.seeds]
        again = [g.case_id("default", s.family, s.slug, s.knobs) for s in self.seeds]
        other = [g.case_id("other-profile", s.family, s.slug, s.knobs) for s in self.seeds]
        self.assertEqual(first, again)
        self.assertTrue(all(a != b for a, b in zip(first, other)))

    def test_selection_rejects_bad_offsets_and_counts(self):
        for offset, count in ((len(self.seeds), 1), (-1, 1), (0, 0), (0, -1)):
            with self.subTest(offset=offset, count=count), self.assertRaises(g.ShapeError):
                g.select_batch(self.seeds, offset, count)

    def test_non_numeric_batch_env_is_rejected(self):
        with self.assertRaises(g.ShapeError) as raised:
            g.main(["--list"], {"SHAPE_CASE_COUNT": "x"})
        self.assertIn("SHAPE_CASE_COUNT", str(raised.exception))

    def test_two_runs_are_byte_identical(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as one, \
             tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as two:
            for directory in (one, two):
                g.write_batch(self.profile, self.seeds, Path(directory), 0, len(self.seeds))
            for case in self.seeds:
                name = g.case_id(self.profile.name, case.family, case.slug, case.knobs)
                self.assertEqual((Path(one) / "cases" / f"{name}.json").read_bytes(),
                                 (Path(two) / "cases" / f"{name}.json").read_bytes())
            self.assertEqual((Path(one) / "manifest.json").read_bytes(),
                             (Path(two) / "manifest.json").read_bytes())

    def test_sanitize_check_still_rejects_injected_identifiers(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            g.write_batch(self.profile, self.seeds[:2], Path(tmp), 0, 2)
            g.run_sanitize_check(Path(tmp) / "cases")
            victim = next((Path(tmp) / "cases").glob("*.json"))
            victim.write_text(victim.read_text() + '"arn:aws:s3:::real-bucket"')
            with self.assertRaises(g.ShapeError):
                g.run_sanitize_check(Path(tmp) / "cases")

    def test_list_writes_nothing(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            result = subprocess.run(
                [sys.executable, str(ROOT / "scripts/generate-shape-coverage.py"),
                 "--list", "--count", "2", "--output", tmp],
                capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}, cwd=ROOT, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(result.stdout.splitlines()), 2)
            self.assertEqual(list(Path(tmp).rglob("*")), [])

    def test_generator_imports_only_stdlib(self):
        tree = ast.parse((ROOT / "scripts" / "generate-shape-coverage.py").read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
        self.assertTrue(names <= set(sys.stdlib_module_names))

    def test_manifest_schema_is_closed(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".test-output") as tmp:
            manifest = g.write_batch(self.profile, self.seeds, Path(tmp), 0, len(self.seeds),
                                     total_cases=len(self.seeds))
        self.assertEqual(len(manifest["cases"]), 72)
        self.assertEqual(set(manifest), {"generator", "generation", "cases"})
        self.assertEqual(set(manifest["generation"]),
                         {"generator_version", "profile", "limits", "batch", "total_cases"})
        self.assertEqual(set(manifest["generation"]["limits"]),
                         {"max_declared_size_bytes", "max_depth", "max_members",
                          "max_string_bytes", "size_provenance", "ceilings_provenance"})
        for case in manifest["cases"]:
            self.assertEqual(set(case), {"id", "profile", "family", "knobs", "file", "bytes",
                                         "sha256", "s3_checksum", "declared_size",
                                         "declared_digest", "expected", "assertion_mode",
                                         "provenance"})
            self.assertRegex(case["sha256"], r"^sha256:[0-9a-f]{64}$")
            self.assertRegex(case["declared_digest"], r"^sha256:[0-9a-f]{64}$")
            self.assertRegex(case["s3_checksum"], r"^[A-Za-z0-9+/]{43}=$")
        leaves = list(string_leaves(manifest))
        self.assertGreater(len(leaves), 72 * 8)
        for path, value in leaves:
            with self.subTest(path=path, value=value[:80]):
                self.assertTrue(manifest_string_allowed(path, value))

    def test_manifest_string_allowlist_rejects_unknown_paths_and_values(self):
        self.assertTrue(manifest_string_allowed(("cases", "[]", "family"), "valid"))
        rejected = (
            (("cases", "[]", "notes"), "anything"),
            (("cases", "[]", "knobs", "comment"), "free text"),
            (("generator", "author"), "someone"),
            (("cases", "[]", "family"), "unknown-family"),
            (("cases", "[]", "knobs", "value"), "arn:" + "aws:s3:::bucket"),
            (("cases", "[]", "file"), "../escape.json"),
            (("cases", "[]", "expected", "terminal"), "DELETED"),
        )
        for path, value in rejected:
            with self.subTest(path=path, value=value):
                self.assertFalse(manifest_string_allowed(path, value))


SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
CASE_ID = r"default-[a-z0-9_]+(?:-[a-z0-9_]+)*-[0-9a-f]{8}"
SHA256 = r"sha256:[0-9a-f]{64}"
RESULTS = {"Passed", "Failed", "Needs Review", "Not Applicable", "Not Run", "Unknown"}
MANIFEST_LITERALS = {
    ("generator", "name"): {"generate-shape-coverage"},
    ("generator", "version"): {"1.0.0"},
    ("generation", "generator_version"): {"1.0.0"},
    ("generation", "profile"): {"default"},
    ("generation", "limits", "size_provenance"): {"documented", "observed", "assumed"},
    ("generation", "limits", "ceilings_provenance"): {"documented", "observed", "assumed"},
    ("cases", "[]", "profile"): {"default"},
    ("cases", "[]", "family"): {"valid", "schema-invalid", "json-invalid", "size-invalid",
                                "integrity", "rejected-type"},
    ("cases", "[]", "assertion_mode"): {"exact", "class", "observe"},
    ("cases", "[]", "provenance"): {"documented", "observed", "assumed"},
    ("cases", "[]", "expected", "create_code"): {"INVALID_REQUEST", "DECLARED_SIZE_UNSUPPORTED"},
    ("cases", "[]", "expected", "terminal"): {"SEALED", "QUARANTINED"},
    ("cases", "[]", "expected", "terminal_reason"): {"SCHEMA_INVALID"},
    ("cases", "[]", "expected", "failure_point"): {"create", "storage", "ingest"},
    ("cases", "[]", "knobs", "result"): RESULTS,
}
MANIFEST_PATTERNS = {
    ("cases", "[]", "id"): rf"^{CASE_ID}$",
    ("cases", "[]", "file"): rf"^cases/{CASE_ID}\.json$",
    ("cases", "[]", "sha256"): rf"^{SHA256}$",
    ("cases", "[]", "declared_digest"): rf"^{SHA256}$",
    ("cases", "[]", "s3_checksum"): r"^[A-Za-z0-9+/]{43}=$",
    ("cases", "[]", "knobs", "knob"): r"^[a-z]+(?:_[a-z]+)*$",
    ("cases", "[]", "knobs", "value"): rf"^{SLUG}$",
}


def string_leaves(node, path=()):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from string_leaves(value, path + (key,))
    elif isinstance(node, list):
        for value in node:
            yield from string_leaves(value, path + ("[]",))
    elif isinstance(node, str):
        yield path, node


def manifest_string_allowed(path, value):
    if path == ("cases", "[]", "knobs", "value") and value in RESULTS:
        return True
    if path in MANIFEST_LITERALS:
        return value in MANIFEST_LITERALS[path]
    if path in MANIFEST_PATTERNS:
        return re.fullmatch(MANIFEST_PATTERNS[path], value) is not None
    return False


if __name__ == "__main__":
    unittest.main()
