# Released 1.1.4 migration baseline

Frozen before changing the translation-profile or heartbeat formats, from
commit `35626c23a7a058ef97c4509a52548cc8960259c9` (released v1.1.4).
This is source evidence for issues #42–#44 and #47, not an implemented
migration command or a definition of the future format.

`inputs.json` contains synthetic inputs only. All credentials are deliberately
fake; environment lookup uses the explicit fixture mapping, never the user's
environment. Endpoints use `.invalid` and no HTTP request is made.

`expected.json` records:

- The release commit and SHA-256 hashes of the archived package source and inputs.
- Every fixed configuration table/key, type, absent-key default, init value,
  description, context array/map shape and generated template.
- Allowed manifest keys, enum values, sampling omission names and numeric bounds.
- Resolved configuration values for omitted settings, init templates, custom
  Ollama and custom OpenAI profiles; both translation branches and verification.
- Full assembled leaf requests, masks, boundary whitespace, context/glossary,
  resource-key substitution, fingerprints, full cache keys, sampling identities
  and provider JSON payloads. These are configuration/request fixtures, not
  accepted-progress/database fixtures for #44.
- Effective per-target resolution for default and mixed manifests, including
  a target overriding inherited `strict = true` with `false` and an external draft.
- Representative rejected configurations and manifests. This is not exhaustive
  validation coverage; the source hashes identify the owning released validators.

Omitted `[heartbeat]` resolves to `interval = 100`, `interval_sec = 30`.
Omitted `validation.allowed_scripts` resolves to an empty list, whereas init
writes `["cyrillic"]`. Do not replace missing legacy values with target-version
defaults or confuse an init example with an absent-key default.

Reproduce into a **new** directory with the development environment:

```powershell
.\.venv\Scripts\python.exe tools/freeze_migration_baseline.py --output history/baseline-check
```

The tool reads the pinned commit using local `git archive`, imports its package
in a separate process and writes through `FileOperations`. It does not import
the working-tree schema to obtain legacy defaults. The commit must exist in the
local Git database. Dependencies come from the development environment; their
versions are not pinned by this fixture. App/work paths in manifest expectations
are replaced with `$APP` / `$WORK` and portable separators. File contents and
provider payloads are otherwise retained verbatim.

Compare the generated JSON to this frozen evidence. Do not regenerate the
expected results from 1.1.5 to make a migration test pass. Later migration tests
must compare converted target configurations to these **source** effective
values and payloads, allowing only explicitly documented representation changes
and heartbeat publication changes. Full cache-key changes require the separate
compatibility proof in #44; equal strings or short fingerprints are insufficient.

## Accepted-state evidence

`accepted/state.json` adds logical SQLite v2 snapshots and synthetic work files
created by the actual CLI from the same pinned release. It covers both branches,
mixed manifests, frozen drafts, OpenAI, imported canonical corrections and
mode-collapse compatibility/conflict and accepted empty corrections. The complex
scenario includes context,
glossary, masking, resource keys and boundary whitespace. Request clocks and
import UUIDs are controlled. `$WORK` substitutes the capture directory in SQL;
`PRAGMA user_version` is recorded explicitly because SQLite dumps omit it.

Reproduce into a new directory:

```powershell
.\.venv\Scripts\python.exe tools/freeze_migration_state.py --output history/accepted-baseline-check
```

The generator archives the pinned release and executes it in a subprocess with
HTTP intercepted by `responses`; `.invalid` endpoints never receive traffic.
Neither the installed CLI nor migration depends on Git or this test fixture.

## Additional normalization evidence

`normalization-inputs.json` and `normalization-expected.json` supplement the
original unchanged capture with uppercase provider names and whitespace-bearing
synthetic environment/literal credentials. The expected runtimes and payloads
were obtained from the same pinned release, not today's adapter. Regenerate a
full capture into a new local directory with:

```powershell
.\.venv\Scripts\python.exe tools/freeze_migration_baseline.py --inputs tests/fixtures/migration/v1_1_4/normalization-inputs.json --output history/normalization-check
```

The committed supplemental document retains the input hash, release commit,
source hashes for config/provider builders and the `configs` results; the
unchanged schema/template evidence is already in the original `expected.json`.

## Additional validation and historical report evidence

`validation-expected.json` captures the actual released protection,
restore and validation results using the shared synthetic
`../validation-inputs.json`. The released v1.1.4 does not apply the
later tag nesting check. Existing baseline and accepted-state evidence
remain intact. Additional historical report and shared owner examples
are captured in `accepted/extended-state.json` using the same release:

```powershell
.\.venv\Scripts\python.exe tools/freeze_migration_baseline.py --release 1.1.4 --validation --inputs tests/fixtures/migration/validation-inputs.json --output history/v114-validation
.\.venv\Scripts\python.exe tools/freeze_migration_state.py --release 1.1.4 --include-reports --output history/v114-extended-state
```

The shared owner marker is the released canonical target path, while
the local work layout permits its absence. Volatile timestamps, speed
and elapsed values and actual temporary paths in report evidence are
normalized as described in the v1.1.5 fixture README.

Shared `../cache-inputs.json` describes released cache decoding and
stricter transferable candidate proof cases. The integration checks
cover actual cached entries, complete revision allocation records,
and source schema refusals, including a view substituted for a required
physical table.
