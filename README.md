# gemara-sample-evidence

## What lives here

The `gemara-sample-evidence` repository is a collection of tooling and versioned sample data. A deterministic sample evidence generator that produces known-good and known-bad [Gemara](https://gemara.openssf.org/) sample data. Sanitation ensures prevention of real data and credentials being leaked into test fixtures.

```
samples/
  good/                       # well-formed Gemara documents
    evaluation-log.yaml         # EvaluationLog with evaluations
    guidance-catalog.yaml       # GuidanceCatalog with groups and guidelines
    mapping-document.yaml       # MappingDocument with source/target mappings
    policy.yaml                 # Policy with title and RACI contacts
  bad/                        # intentionally defective documents
    empty.yaml                  # 0-byte file
    malformed.yaml              # unparseable YAML
    missing-required.yaml       # valid type but missing required body fields
    missing-type.yaml           # no metadata.type
    missing-version.yaml        # no metadata.gemara-version
    truncated.yaml              # YAML cut off mid-value
    wrong-type.yaml             # unrecognized metadata.type
  shape-coverage/             # inputs for the shape/size coverage corpus
    README.md                   # corpus guide: families, manifest, limits, limitations
    baseline/                   # committed JSON copies of samples/good/ (kept in sync by test)
scripts/
  generate-samples.sh          # assembles fixtures + dynamic files into .test-output/samples/
  generate-shape-coverage.py   # emits the shape/size coverage corpus into .test-output/shape-coverage/
test/
  sample-generator.test.sh     # unit tests (no AWS needed)
  test_shape_coverage.py       # unit tests for the shape-coverage generator
```

All sample data targets **gemara-version 1.3.0**.

## Usage

The generators need Python 3.9 or newer. The unit tests additionally need
PyYAML (`pip install -r test-requirements.txt`), and schema validation uses
`cue`.

### Static fixtures only

Clone and point your project at `samples/`:

```sh
git clone https://github.com/complytime-labs/gemara-sample-evidence.git
ls gemara-sample-evidence/samples/good/
```

### Full generation (static + dynamic)

The generator copies static fixtures and produces runtime-dependent files
(e.g. an oversized document exceeding `MAX_FILE_SIZE`).

```sh
make generate          # output in .test-output/samples/
make shape-coverage    # output in .test-output/shape-coverage/ (see below)
make test              # run unit tests (pip install -r test-requirements.txt; cue for schema validation)
make clean             # remove .test-output/
```

### Shape and size coverage

`make shape-coverage` writes a deterministic corpus of synthetic `EvaluationLog`
JSON files and a `manifest.json` under `.test-output/shape-coverage/default/`.
The corpus probes document shape, size limits, malformed input, and rejected
artifact types. By default a run writes the first 10 cases; select others with
`--offset` and `--count`, or inspect them with `--list`. Nothing is uploaded.
See [`samples/shape-coverage/README.md`](samples/shape-coverage/README.md) for
the families, manifest fields, profile limits, and limitations.

### Consuming from another project

```sh
# As a git submodule
git submodule add https://github.com/complytime-labs/gemara-sample-evidence.git vendor/sample-evidence

# Point your test harness at the fixtures
export FIXTURES_DIR=vendor/sample-evidence/samples
bash vendor/sample-evidence/scripts/generate-samples.sh
```

### Environment variables

| Variable | Default | Description |
|---|---|---|
| `FIXTURES_DIR` | `samples/` | Path to static fixture directory |
| `SAMPLE_DIR` | `.test-output/samples` | Output directory for assembled samples |
| `MAX_FILE_SIZE` | `102400` | Byte threshold for oversized bad sample |
| `GENERATE_SAMPLES_LIB_ONLY` | unset | Set to `1` to source functions without running |
| `GEMARA_CUE_VERSION` | `v1.3.0` | Gemara schema version for CUE validation |
| `SHAPE_PROFILE` | `default` | Shape-coverage profile (only `default` exists) |
| `SHAPE_OUTPUT_DIR` | `.test-output/shape-coverage` | Base output directory for the shape-coverage corpus (must be inside `.test-output/`; the profile name is appended) |
| `SHAPE_CASE_COUNT` | `10` | Cases per shape-coverage batch (`--count` overrides) |
| `SHAPE_CASE_OFFSET` | `0` | Index of the first case in the batch (`--offset` overrides) |
| `EVIDENCE_MAX_SIZE` | `1048576` | Declared-size limit in bytes for shape-coverage (observed) |
| `SHAPE_MAX_DEPTH` | `32` | Nesting-depth ceiling for shape-coverage (assumed, unverified) |
| `SHAPE_MAX_MEMBERS` | `256` | Members-per-container ceiling for shape-coverage (assumed, unverified) |
| `SHAPE_MAX_STRING_BYTES` | `65536` | String/key byte ceiling for shape-coverage (assumed, unverified) |

## Sanitization

The generator includes a sanitization check that rejects output containing:
- `arn:aws:` — real AWS ARN prefixes
- `AKIA` — AWS access key ID prefixes
- Non-synthetic 12-digit account IDs (only `000000000000` and `123456789012` are allowed)

## Process for contributions

<!-- Insert contribution procedure here>