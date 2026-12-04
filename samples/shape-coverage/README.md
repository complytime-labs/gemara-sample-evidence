# Shape and size coverage corpus

## What the corpus is

`scripts/generate-shape-coverage.py` (Python 3.9+, standard library only) emits a
deterministic set of synthetic Gemara 1.3.0 `EvaluationLog` files as JSON. Each
file probes one structural or size property of an evidence ingest path: how
many evaluations, assessment logs, steps or evidence items a document carries;
how deeply a payload nests; which strings and numbers appear; how large the
document is; and which malformed forms must be refused.

Every run of the generator with the same profile and the same limits produces
identical bytes and identical case ids. All content is synthetic. Nothing is
uploaded and nothing contacts a network; the corpus is written locally and a
separate harness decides what to do with it.

The default profile produces 72 cases in six families, listed here in sort
order:

| Family | Purpose |
|---|---|
| `valid` | Structurally valid documents, one knob varied per case, including exact size bands from 499 B up to the declared-size limit (1048576 B, inclusive) |
| `schema-invalid` | Well-formed JSON that is not a valid `EvaluationLog` (missing or empty required members, wrong `metadata.type`, and one case each just past the depth, member and string ceilings) |
| `json-invalid` | Bytes that are not strictly valid JSON for ingest (byte-order mark, duplicate member, trailing value, decimal, exponent, negative zero, out-of-range integer, non-object top level, gzip, YAML) |
| `size-invalid` | A 1048577-byte document (`limit-plus-one`), and a small document whose declared size is 1048577 |
| `integrity` | A document whose declared digest does not match its bytes |
| `rejected-type` | Valid Gemara documents of a type other than `EvaluationLog` (`Policy`, `GuidanceCatalog`, `MappingDocument`) |

`limit-plus-one` is generated and measured but is never worth uploading: create
refuses it with `413 DECLARED_SIZE_UNSUPPORTED`, so its manifest entry expects
`failure_point` `create` and there is no upload step to exercise.

The integrity case's manifest entry encodes `create_status` `201`,
`failure_point` `storage` and a `null` `terminal`; the ingest harness, not the
manifest, asserts the storage-stage status and reason (`400 BadDigest`).

## How to run it

From the repository root:

```sh
make shape-coverage
```

This runs `python3 scripts/generate-shape-coverage.py` with its defaults and
writes into `.test-output/shape-coverage/default/`:

```
.test-output/shape-coverage/default/
  manifest.json
  cases/
    <case id>.json
```

The default batch size is 10, so a bare run writes only the first 10 cases.
Each run **replaces** `cases/` and `manifest.json` in its output directory with
the batch it just generated; it does not accumulate. Pass `--count` to write
more, for example `python3 scripts/generate-shape-coverage.py --count 1000`
writes all 72 cases.

### Options

| Flag | Environment default | Fallback | Meaning |
|---|---|---|---|
| `--offset` | `SHAPE_CASE_OFFSET` | `0` | Index of the first case of the batch (non-negative integer) |
| `--count` | `SHAPE_CASE_COUNT` | `10` | Maximum cases in the batch (positive integer) |
| `--output` | `SHAPE_OUTPUT_DIR` | `.test-output/shape-coverage` | Base directory; the profile name is appended |
| `--list` | none | off | Print the selected batch and write nothing |

A flag overrides its environment variable. `SHAPE_PROFILE` selects the profile
(only `default` exists today). The output directory must resolve inside the
repository's `.test-output/` directory; the generator refuses any other
location, and a relative `--output` is resolved against the repository root.
Invalid input exits with status 2 and an `error:` message on stderr.

### Inspect a batch with `--list`

`--list` prints one line per case, tab-separated: `id`, `family`, `bytes`,
`assertion_mode`, `provenance`. It creates no files and does not validate
`--output` or `SHAPE_OUTPUT_DIR`, since listing writes nothing.

```sh
python3 scripts/generate-shape-coverage.py --offset 66 --count 3 --list
```

```
default-size-invalid-declared-over-limit-6b7bdb05	size-invalid	499	exact	observed
default-size-invalid-limit-plus-one-d7db950d	size-invalid	1048577	exact	observed
default-integrity-digest-mismatch-661e448a	integrity	499	exact	observed
```

### Tile the corpus into batches

Cases are ordered by family, then by slug, and that order is stable. Use
`--offset` and `--count` to cover the corpus in fixed-size batches. Because
each run replaces its output directory, give every batch its own `--output`:

```sh
python3 scripts/generate-shape-coverage.py --offset 0  --count 10 --output .test-output/batches/b0
python3 scripts/generate-shape-coverage.py --offset 10 --count 10 --output .test-output/batches/b10
python3 scripts/generate-shape-coverage.py --offset 70 --count 5  --output .test-output/batches/tail
```

The environment forms are equivalent:

```sh
SHAPE_CASE_OFFSET=70 SHAPE_CASE_COUNT=5 python3 scripts/generate-shape-coverage.py --output .test-output/batches/tail
```

The last batch may be short: that final command writes the two cases that
remain (indexes 70 and 71). An offset at or beyond the number of cases is an
error. Run with `--list` and a large `--count` to see how many cases exist, or
read `generation.total_cases` from any manifest.

## The manifest

`manifest.json` describes the batch that was just written. Its top-level keys
are `generator`, `generation`, and `cases`.

```json
{
  "generator": { "name": "generate-shape-coverage", "version": "1.0.0" },
  "generation": {
    "generator_version": "1.0.0",
    "profile": "default",
    "limits": {
      "max_declared_size_bytes": 1048576,
      "max_depth": 32,
      "max_members": 256,
      "max_string_bytes": 65536,
      "size_provenance": "observed",
      "ceilings_provenance": "assumed"
    },
    "batch": { "offset": 70, "count": 5 },
    "total_cases": 72
  },
  "cases": []
}
```

- `generation.batch.count` is the count that was requested, even when a short
  final batch wrote fewer cases. `cases` holds one entry per file written, so
  `len(cases) <= batch.count` always holds.
- `generation.total_cases` is the case count of the whole corpus, not the batch.

Each entry in `cases` has exactly these keys:

| Key | Meaning |
|---|---|
| `id` | Stable id: `<profile>-<family>-<slug>-<8 hex digits of a hash of the knobs>` |
| `profile` | Profile name |
| `family` | One of the six families above |
| `knobs` | The property this case varies (`knob`, `value`, and sometimes extra detail such as `target_bytes`) |
| `file` | Path of the case file relative to the output directory, `cases/<id>.json` |
| `bytes` | Size of the file on disk |
| `sha256` | `sha256:` followed by the hex SHA-256 of the file |
| `s3_checksum` | Base64 of the raw SHA-256, the form S3 uses for `ChecksumSHA256` |
| `declared_size` | Size a harness should declare when creating the record. Equals `bytes` unless the case tests a size mismatch |
| `declared_digest` | Digest a harness should declare. Equals `sha256` unless the case tests a digest mismatch |
| `expected` | Expected outcome: `create_status`, `create_code`, `terminal`, `terminal_reason`, `failure_point`. `failure_point` is `null` when no failure is expected, as in every `SEALED` case. For the `integrity` case, `exact` mode can score only `create_status`, `failure_point` and `terminal`: the storage-stage `400 BadDigest` is asserted by the ingest harness and is not encoded here |
| `assertion_mode` | How strictly a harness should compare `expected` (below) |
| `provenance` | How much trust the expectation deserves (below) |

### `assertion_mode`

- `exact`: compare the full expected outcome.
- `class`: compare only the terminal class (for example sealed versus
  quarantined).
- `observe`: record the result and do not assert on it.

### `provenance`

- `documented`: the ingest service's published contract states the
  rejection, for example its encoding and lexical rules (byte-order mark,
  strict JSON, trailing values).
- `observed`: the outcome was measured on a development deployment of the
  ingest service. The size limit (1048576), the 413 and 400 outcomes, and the
  storage-stage digest-mismatch outcome (`failure_point` `storage`, S3
  `BadDigest`) are only as general as that deployment.
- `assumed`: not pinned by a contract or a recorded observation. This includes
  schema-shape expectations derived from the Gemara 1.3.0 CUE schema, which are
  `assumed`, not `documented`, because the ingest contract does not state them.
  Treat a mismatch as a prompt to investigate the assumption, not as proof of a
  service defect.

In the default profile, `valid` cases are `assumed` with mode `class`, and the
malformed families are mixed. Cases the dev deployment confirmed it rejects are
`documented` (lexical rules) or `assumed` (schema shape) with mode `class`.
Cases it accepted despite the strict contract are `observed` with mode `observe`:
they record what happened instead of asserting a rejection the service does not
perform. `wrong-type` is `observed` with mode `exact`, because create refuses it
outright. `size-invalid`, `integrity` and `rejected-type` cases are `observed`
with mode `exact`.

## Profile limits

A profile fixes the limits the generator builds against. `default` uses:

| Limit | Value | Environment override | Provenance |
|---|---|---|---|
| Declared-size limit | `1048576` bytes | `EVIDENCE_MAX_SIZE` | `observed` |
| Maximum nesting depth | `32` | `SHAPE_MAX_DEPTH` | `assumed` |
| Maximum members in one object or array | `256` | `SHAPE_MAX_MEMBERS` | `assumed` |
| Maximum bytes in one string or key | `65536` | `SHAPE_MAX_STRING_BYTES` | `assumed` |

The size limit was observed on a development deployment of the ingest service.
The three ceilings are **unverified internal values**: they are the generator's
working assumptions, not published service limits. The manifest records both labels
(`size_provenance` and `ceilings_provenance`) so a consumer can tell them apart.
Each override must be a positive base-10 integer. Overrides apply to the
`limits` block and move the boundary cases with them. So that every remaining
case states an outcome the limits in force can produce, a non-default profile
omits:

- any `valid` case a lowered ceiling would breach;
- any size band, including `limit-plus-one`, that cannot be built to its exact
  byte count without breaching a ceiling (for example, when
  `SHAPE_MAX_MEMBERS` × `SHAPE_MAX_STRING_BYTES` is below the target);
- any `schema-invalid` depth, member or string case whose document cannot land
  exactly one past that ceiling, so its slug always matches the measured value;
- any case in any family whose declared size exceeds `EVIDENCE_MAX_SIZE` but
  expects something other than `413`.

The default profile omits nothing, and `generation.total_cases` reports the
count after omission.

## Baseline documents and drift protection

Valid cases are built from four baseline documents committed as JSON in
`samples/shape-coverage/baseline/` (`evaluation-log.json`,
`guidance-catalog.json`, `mapping-document.json`, `policy.json`). They are
committed JSON, not parsed from `samples/good/*.yaml` at run time, because the
generator is standard library only and Python has no built-in YAML parser.
Committing the JSON keeps generation dependency-free and reproducible.

Two copies of the same data can drift, so `BaselineTest` in
`test/test_shape_coverage.py` loads every `samples/good/*.yaml` with PyYAML and
requires it to equal the matching baseline JSON, and requires
`gemara-version` `1.3.0`. If you change a good sample, `make test` fails until
the baseline JSON is updated to match.

## Sanitization scope

After writing a batch, the generator runs the repository sanitizer over
`cases/`. It rejects real-looking AWS ARN prefixes, AWS access key ID prefixes,
and non-synthetic 12-digit account ids (see the root `README.md`). If it finds
a match, the batch's `cases/` directory is removed and the run fails.

The sanitizer does **not** scan `manifest.json`. The manifest necessarily
carries SHA-256 digests, and a digest's hex digits can contain a run of exactly
twelve decimal digits bounded by non-digit characters (the check matches
`(^|[^0-9])[0-9]{12}([^0-9]|$)`), which it would flag as an account id.
Scanning the manifest could therefore produce false positives. The manifest
holds only generator metadata, limits, and the per-case fields listed above; it
never contains evidence content.

## Verification against the dev deployment

A full run on 2026-12-01 against a development deployment of the ingest service
processed all 72 cases. Every sealed receipt echoed the declared digest and
size, so the service accepted those exact bytes.

- `valid`: 48 of 48 sealed.
- `size-invalid`: both refused at create with `413 DECLARED_SIZE_UNSUPPORTED`.
- `integrity`: reached storage and returned `400 BadDigest`.
- `rejected-type`: all three returned `400 INVALID_REQUEST`.
- `json-invalid`: `array`, `scalar`, `gzip` and `trailing-value` were
  quarantined with `SCHEMA_INVALID`.
- `schema-invalid`: `empty-object` and `missing-evaluations` were quarantined
  with `SCHEMA_INVALID`; `wrong-type` was refused at create with `400
  INVALID_REQUEST`.
- Accepted despite the strict contract: `json-invalid` `bom`, `decimal`,
  `exponent`, `duplicate-member`, `negative-zero`, `integer-out-of-range` and
  `yaml`; `schema-invalid` `empty-assessment-logs`, `depth-33`, `members-257`
  and `string-65537`. These sealed, so their manifest entries record that
  outcome in `observe` mode.
- Two cases first returned a transient `503 DEPENDENCY_UNAVAILABLE` and sealed
  on retry.

This note records one deployment's behaviour; a later deployment may differ. The
`provenance` values described above follow from it, and regenerating the corpus
does not re-run the deployment.

## Limitations

- **Structurally valid is not semantically valid.** A `valid` case satisfies
  the shape rules the generator checks. It makes no claim that the control,
  requirement or reference identifiers resolve to anything real. The checker
  mirrors only part of the 1.3.0 schema: `metadata.author.type` and
  `target.type` must be members of the closed `#EntityType` enum (`Human`,
  `Software`,`Group`, `Software Assisted`), which is why the minimal skeleton is 499
  bytes; fields such as `confidence-level` are not validated.
- **Most malformed classes assert "must not seal".** For `schema-invalid` and
  `json-invalid` cases the service rejects, `expected` says the record must end
  quarantined. `terminal_reason` (`SCHEMA_INVALID` in every quarantine case) is
  advisory in the manifest: `class` mode compares the terminal class and ignores
  the recorded reason code. These cases assert "must not seal", not which reason
  code the service reports. The eleven malformed cases the deployment accepted
  are the exception: they use `observe` mode and record the acceptance, because
  the manifest must not claim a rejection the service does not perform. If such
  a case seals, treat it as a finding about the deployment — a duplicate-member
  document sealing, for example, implies a decoder that silently picks a winner.
- **Nothing uploads.** The generator writes local files and a manifest. Creating
  records, uploading bytes, and comparing outcomes against `expected` are the job
  of whatever harness consumes the corpus.
- **Output is never committed.** The corpus lives under `.test-output/`, which
  is gitignored; regenerate it instead of checking it in.
