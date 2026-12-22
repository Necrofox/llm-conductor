# Released 1.1.5 migration baseline

The source is the released v1.1.5 commit
`25fee4473427086391c1b3ac7545373d00e80d9a`. All input trees, models,
credentials and endpoints are synthetic. Captures use isolated Git
archives, not the current runtime's schemas, request or identity code.
No inference or external endpoint is needed.

## Reproduce

Run with the development environment from the repository root.
Every output directory must be new; no golden fixture is overwritten.

```powershell
.\.venv\Scripts\python.exe tools/freeze_release_contracts.py --output history/v115-capture
.\.venv\Scripts\python.exe tools/freeze_release_contracts.py --inputs tests/fixtures/migration/v1_1_5/prefix-inputs.jsonl --output history/v115-prefix-capture
.\.venv\Scripts\python.exe tools/freeze_migration_state.py --release 1.1.5 --output history/v115-state-capture
.\.venv\Scripts\python.exe tools/freeze_migration_state.py --release 1.1.5 --recovery --output history/v115-recovery-capture
.\.venv\Scripts\python.exe tools/freeze_migration_baseline.py --release 1.1.5 --validation --inputs tests/fixtures/migration/validation-inputs.json --output history/v115-validation-capture
```

Compare the generated files with the checked-in evidence. The prefix
capture's prompt-expected.jsonl and provenance.json correspond to
prefix-expected.jsonl and prefix-provenance.json here. The configuration
capture's provenance records source-file SHA-256, input checksums
and the linked Python/SQLite/regex/requests/responses versions.
Input checksum material is the decoded UTF-8 file with universal
newline handling of the document container. CRLF/LF inside individual
JSON string values are preserved verbatim. Source code provenance
uses the original archived file bytes. The state capture records the
release archive digest and fixed clock; logical database contents
and report shapes are the comparison contract. Capture platform
paths substitute $WORK/$APP; selected volatile report timestamps and
elapsed/speed values are normalized. Historical raw recovery file
bytes are recorded in hexadecimal for exact backup checksum tests.

## Source fixture groups

- configuration-inputs.json / configuration-expected.json — every fixed
  schema field, init defaults, omitted defaults, actual effective
  configuration and runtime settings, prompt readiness results,
  valid/invalid manifest/configuration cases.
- prompt-inputs.jsonl / prompt-expected.jsonl — 2960 API cases across
  baseline markers/whitespace (92), optional context/glossary (108),
  original/masking note (168), markers in data (544), inherited
  context (128) and keyword placement (1920). Each input includes the
  authored template, decoded strings, typed path, ordered glossary and
  source context/catalog inputs. The prior investigation's payload
  digest is checked by the fresh released capture. Evidence includes
  full actual source request key, diagnostic fingerprints, mask map,
  effective request and full source/stage fingerprint for cases with
  a reconstructible synthetic original.
- 140 API-only refine cases lack a string original. Their stage
  identity is null. 2820 have reconstructible original/input.
  The synthetic API runtimes explicitly supply omitted penalty
  values as null and a synthetic endpoint for full identity
  calculation. Their payload remains the originally captured
  provider payload. These are request tests, not accepted-state
  proof of a real CLI configuration.
- prefix-inputs.jsonl / prefix-expected.jsonl — 32 base cases on
  two files, four typed paths, both stages and protocols; 48 changed
  refine drafts with fixed known original and prefix; four ordered/
  reordered glossary comparisons. Native catalog address, binding and
  negative fixtures are in [contracts/v10](../../contracts/v10/).
- accepted/state.json — real released run/continue/review/publish
  commands with stub HTTP responses; logical SQLite schema and
  rows, stage/final views/sidecars, cache, old report and owner
  evidence. The deferred_undo case persists a confirmed revoked
  verification cache registration after disabled-cache undo.
- accepted/recovery.json — genuine committed and pending v1.1.5
  migration journal documents from the released CLI, backup/prepared
  content, actual installed bytes and guards. Pending is produced by
  a deterministic forced stop after a replacement.
- validation-expected.json — direct released masking/restoration,
  eligibility and reply-validation results, including the 1.1.5
  nesting behavior.
- The shared `../cache-inputs.json` documents focused synthetic
  entry load/decode, proof-only timestamp and ownership cases for keys
  5 and 6. The tests also read actual source cache entries and the
  released deferred-undo registration from accepted/state.json.
  The snapshot reader is checked against the SQL's complete revision
  allocator, including released deleted-leaf records.

Keep golden expectations independent of the production historical
readers and the later v10 runtime. Any discrepancy with the released
capture needs investigation, not automatic regeneration from the
working tree. The native consumer tests will reproduce these payloads,
proofs and compatible accepted-state effects on their real CLI paths.
