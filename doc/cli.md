# CLI and results

The [version 10 CLI contract](contracts/configuration.md#cli-and-precedence)
defines the development command tree. Its parser, configuration templates,
native request preparation and read-only preview are staged for integration. The commands
below remain valid for the currently connected released pipeline.
The native contract also describes the command-specific option table,
readiness diagnostics, filesystem guards and offline cache policy.

## Native request readiness and preview

The development native `validate` checks both profile stages. `run --dry-run`
checks the selected job stages and the required dependencies, so a ready
transform-only job can use a profile with an unfinished refine task. An
independent frozen-draft refine does not require a ready transform prompt.

After native command cutover, an explicit request preview uses:

```text
llm-conductor --config conductor.toml run --job job.json --stage transform --dry-run --preview-requests
llm-conductor --config conductor.toml run --job job.json --dry-run --preview-output requests.jsonl --preview-path '["items",0,"text"]'
```

The stdout preview shows the prepared provider JSON body, stable relative
file path, typed key path, stage, protocol and selected context provenance.
Future refine requests with an unknown draft are marked preliminary and
use source text as a placeholder. Machine previews carry `request_preview`
records with schema version 10 and a full request key for nonpreliminary
requests, or a null key for preliminary ones. The two explicit sinks are
independent. `--preview-path` filters exact structural paths and
`--preview-limit` counts displayed records across the entire selection,
including zero. Neither changes the required job or catalog coverage.

Read-only native preparation checks all required prefix bindings before
publishing a preview. An invalid selection makes no model calls and writes
no accepted state, locks or preview file. Preview destinations must not alias
the original, profile, catalog or other protected inputs.
Readiness and publication also refuse changes to the selected file material,
default resource selection and destination directory during preparation.

The development dispatcher can publish stdout and JSONL previews for a
fresh transform or an independent frozen draft. For these requests,
`request_key` contains 64 lowercase hexadecimal characters. A preliminary
refine record cannot establish a cache hit. Previewing a saved transform
requires the native accepted-state reader. The public entry point still
uses the released command tree below.

## Commands

```text
llm-conductor init                          # create any missing conductor.toml, llm.toml, context.toml
llm-conductor check                         # strict validate the TOML files that exist
llm-conductor run --target PATH [options]   # pipeline
llm-conductor run --target PATH --dry-run   # preflight plan (no API / result writes)
llm-conductor export --target PATH --package PATH [--file PATH ...] [--stage {translated,redacted} ...]
llm-conductor import --target PATH --package PATH [--dry-run] [--details] [--json] [--preview-output PATH]
llm-conductor publish --target PATH [--stage {all,translate,verify}] [--details]
llm-conductor undo-import --target PATH [--dry-run] [--details]
llm-conductor migrate [--target PATH ...] [--dry-run] [--no-cache]
llm-conductor --version
```

`init` writes a template only when that path is absent. It prints
`Created <path>` or `Skipped <path> (already exists)` and exits 0 when every
file is already present. Existing files are not opened for writing and are
not repaired. The OpenAI key hint is printed only when `llm.toml` is created
in that run. A write error exits 3. `check` validates the files that exist.

From a checkout without install: `python llm-conductor.py …` (same configs
layout as the frozen exe). After `pip install`: `llm-conductor …`.

### Explicit upgrade

The public command below accepts `--target`. The [internal v10 migration
route](migration.md#internal-command-status) uses `--job` and currently
installs configuration only.

`migrate` converts released 1.1.4 profiles and selected compatible work to the
single-profile format. Start with `migrate --target job.toml --dry-run`, then
repeat without `--dry-run`. Repeat `--target` to select multiple works in one
operation. Include all inputs and profile bindings for every accepted file in
each selected result root. A missing or incompatible accepted request blocks
the entire set before originals are replaced. No endpoint availability check
or inference is performed.

JSON targets accept `--llm-config`, `--result2target`, `--cache2target`,
`--glossary`, and `--context`; manifests carry those job settings themselves.
`--no-cache` preserves progress without reading or writing response-cache
files. Without `--target`, only configuration is converted: leaf requests and
accumulated work are explicitly reported as unchecked.
Include accumulated works on the first upgrade invocation. Selecting them later
requires their matching original profile settings; current defaults cannot
reconstruct the old requests.

The original profile path becomes the preserved style profile; the sibling
`<stem>.strict.toml` preserves strict. Existing sibling collisions are errors.
Manifests select the converted profile for each effective legacy `strict`
value, including an explicit `false`. For standalone strict work, use the
reported strict path with `--llm-config` when continuing. A manifest-local
profile copy is created if its converted reference would otherwise escape
the manifest directory. Current files retain their bytes on repeat migration.
A manifest may combine current profiles and legacy profiles awaiting conversion.
Current accepted rows, revisions and stage generations are validated and retained;
only legacy state is converted. Converting configuration for an unprocessed legacy
file leaves an existing current database and its last-import undo unchanged. An
actual legacy database conversion resets the work's undo with a warning and an
original snapshot.
Explicit current transport tables also identify the current format when its
user prompts are omitted. An overlapping unversioned shape (for example an
empty profile) requires `--source-version 1.1.4`; use that declaration only for
known released source files. The running executable version is not used to
guess the file format.

The report distinguishes compatibility failures from unavailable inputs and
conflicts, and counts selected works/files, converted stages/leaves, cache
mappings and unmapped cache entries. Cache mappings do not predict API calls.
Output contains paths and reasons, not prompts, text or credentials.

The preview reports three independent kinds of evidence. `Profile proof`
compares effective endpoint, prompts, sampling and validation/content settings
for each output branch and stage. A `current` branch means the profile already
uses the current format; it does not reconstruct a missing 1.1.4 profile.
`Request proof (selected)` compares assembled provider payloads for selected
file/profile/stage inputs. `Request proof (accepted)` separately checks inputs
used by existing accepted records. The accepted-state summary and cache mapping
counts describe conversion, not the number of proved future requests or API calls.

For example, a fresh work can report `identical=1` for translation and
`not checked=1; reasons: verification_input_unavailable` for verification.
No translation is generated just to finish this preview. A frozen draft or an
available verify-only translated view can supply a verification input. Missing
future inputs permit migration with explicit incomplete coverage; a missing
required resource, different request, or unprovable accepted record exits 2 and
blocks the entire set. Config-only selection checks profiles and explicitly
leaves leaf requests unchecked. Known differences are reported by field name,
such as `api_timeout` or `provider_payload.messages`, without their values.

`Migration file create`, `replace`, and `unchanged` describe the plan. Write mode
uses the same checks before publication and reports actual replacements,
restoration attempts and backup/journal paths, including on failure. A preview
is not a reusable authorization: write mode replans and rechecks input hashes.

Typical preview scenarios:

- `migrate --target ready-job.toml --dry-run`: with matching accepted inputs or
  a complete selected draft, the profile/request comparisons are identical and
  verification coverage has no unavailable inputs. A compatible set exits 0.
- `migrate --target fresh-job.toml --dry-run --no-cache`: original leaves can be
  checked before any translation exists. Future verification inputs are reported
  as not checked; equivalent profiles and no incompatible accepted state still
  permit exit 0. No preview inference is performed to fill the missing inputs.
- `migrate --target mixed-job.toml --dry-run`: mixed current/legacy profiles with
  neither heartbeat key are refused with exit 2. Resolve the conductor's origin
  or set explicit seconds before retrying. Similarly, changing the legacy model
  before migrating its accepted work can make stored full keys incompatible;
  migration refuses the set rather than substituting a request or losing work.

Original snapshots and prepared copies remain in
`.conductor-migrations/<operation>/` beside `conductor.toml`. Each replacement
is individually atomic; there is no transaction spanning SQLite, profiles,
manifests and response caches. On ordinary failure the coordinator attempts
restoration. A first interrupt requests restoration at a safe boundary;
a repeated interrupt stops further work and retains the journal and guards.

Run the same `migrate` command with the same `LLMC_CONFIG` location to recover
an interrupted operation. Recovery restores originals first and returns exit
2; invoke migration again after reviewing the recovery report. Unexpected
external changes are not overwritten. Original backups and the journal are
retained for manual recovery if restoration cannot safely finish. Pending
guards block normal use of affected configurations, progress and caches.
This includes deferred cache cleanup initiated by another work. Cleanup of a
protected historical cache directory is deferred without reading its cache files
or retiring obligations; a protected selected cache fails required cleanup.
Reconciliation resumes after recovery removes the guards.
Use the upgrading executable for recovery; do not run the old release against
a partially applied set. Do not edit or delete the recovery evidence while
an operation is pending. A committed migration keeps its backups.

Exit codes are 0 for a compatible preview or completed operation, 2 for an
invalid/incompatible set, a failed operation or required recovery, 7 for a
competing writer, and 130 for interruption. Dry-run creates no locks, logs,
backups, journal, progress or output files.

`--version` reports the version generated at build/install time. A fresh
checkout without generated version metadata reports `0.0.0+unknown`.
See [CONTRIBUTING.md](../CONTRIBUTING.md#versions-and-builds) for dev builds.

### Migration arguments for the v10 target contract

These examples exercise the internal dispatcher. Keep using `--target`
with the public command above. The following sequence assumes an original
1.1.4 `llm.toml` beside the conductor and a JSON input in the current
directory. The second invocation installs configuration. The third checks
the installed files without creating a new archive.

```text
migrate --source-version 1.1.4 --dry-run
migrate --source-version 1.1.4
migrate
migrate --job one.json --profile profile.strict.toml --no-cache --dry-run
```

The final command selects the strict branch explicitly. It currently exits
2 after the available checks because accumulated work conversion is pending.
Do not use a successful configuration preview as a readiness check for work.
Exit 2 also covers invalid selections and recovery. After restoration,
inspect the summary and invoke migration again. Configuration errors use 3,
a busy lock uses 7, mandatory write failures use 8 and interruption uses 130.
See [exit priority](contracts/reports.md#exit-codes-and-finalization) for
multiple causes.

On repeat, the internal command compiles the current profile's ready
templates. A syntax error such as a missing unconditional `{TEXT}` exits
3, as in `validate`. An unfinished setup marker still produces a notice
and must be resolved before running that stage. An unexpected failure
of the work verifier exits 1 without printing its exception text.

Jobs that select the same released profile share the evidence for its
source version. A manifest's explicit `strict = false` can disambiguate
a JSON job using that profile even if the JSON job comes first.

Update scripts manually when switching to v10. Replace each `--target`
with `--job`, use `--profile` for a standalone JSON input and keep resource
and directory choices inside a [manifest](migration.md#a-mixed-manifest-in-a-subdirectory).
Explicit command-line paths use the invocation directory. Read status from
the exit code, the summary from stdout and diagnostics from stderr.

### Review package

`export` and `import` exchange accepted leaves as one JSON package
(`kind` `llm-conductor.review`). They do not call the model. `run`,
`export`, and `import` are different invocations.

Each invocation takes one subcommand; combining subcommands is a usage error
(exit `2`). A typical review cycle is:

```text
llm-conductor run --target strings.json --no-cache
# Stop with Ctrl+C. The current response may finish; a second Ctrl+C interrupts the wait.
llm-conductor export --target strings.json --package review.json
# Edit only the answer fields in review.json; keep the other fields intact.
llm-conductor import --target strings.json --package review.json
llm-conductor run --target strings.json --continue
```

The last command republishes results and warms the enabled cache. A later
ordinary run can use that cache. Editing a nested stage output alone does
not update accepted progress. See the [package contract](pipeline.md#review-package)
for identity, conflicts, and protected fragments.

After import, `llm-conductor publish --target strings.json` rebuilds `final/`
without processing residual misses or warming the cache. See
[publish accepted results](#publish-accepted-results) for incomplete work and
the separate publication report.

One work is one result root. Processing `run`, `publish`, `export`, applying `import`,
and applying `undo-import` exclude other writers. Preview commands take no
work lock. For a manifest the work includes the whole manifest and its
`progress.sqlite`, not one file inside `[[targets]]`. A second writer on
that work exits `7` immediately and does not wait. `export` and `import` of
the same work also exclude each other. Two different result roots still run
in parallel. `init`, `check`, and `run --dry-run` do not take this lock.

`--target` is a JSON file or a TOML manifest, resolved like `run`.
`--result2target`, `--llm-config`, `--glossary`, `--context`
are job flags and are forbidden with a manifest, the same way as on `run`.
`--verb` is a session flag. `--package` must not alias an input, a draft, the manifest, a config,
a glossary, or a context file, and it must not sit inside the result root,
the cache directory, or the log directory.

```bash
llm-conductor export --target job.toml --package dialogue.json \
  --file locale/dialogue.json --file locale/tutorial.json --stage translated
```

Without filters, export includes accepted records from the entire result root,
including files outside the selected target. Use repeatable `--file PATH` to
match exact, case-sensitive `relative_path` values. Use `/` and a path relative
to the manifest directory, or the basename for an individual JSON target.
Selectors accept literal paths, including dotfiles. Empty paths and path
components, roots, drive prefixes, backslashes, `.` and `..` are usage errors.
Each file must occur in the current target or in accepted progress for this work.

Repeat `--stage translated` or `--stage redacted` to select accepted stages.
Any listed file can match any listed stage. With one dimension omitted, export
includes all values in that dimension. A valid selection with zero accepted
records writes a normal package with `records: []` and exits `0`. An invalid
selector exits `2` and preserves any existing package. Import validates edits
against current accepted progress and propagates by full cache key across the
result root, including rows omitted from the package.

Export protects the sources of all accepted files against package overwrite.
For a file outside the selected target it resolves only a safe relative
source path; it does not guess an external draft or profile. Unavailable or
digest-mismatched request text is exported as `source: null` with a warning;
an unavailable original reference is `reference: null`. Identity, revision and
accepted answers are retained. This also lets a new translation be reviewed
when an older verification request can no longer be reconstructed.

Unchanged records with unavailable context are valid. Editing a record with
`source: null`, or editing a file outside the selected target, rejects the
whole import with exit `2`. Restore the matching inputs and export again
using that file's target (or a manifest containing the files and their
profiles/drafts) before editing it.

A package error, an identity or fingerprint mismatch, and a progress error
exit `2`. A held work lock exits `7`. An interrupt before commit exits `130`
and rolls the import transaction back. Success with no edits exits `0`.
Neither command starts the model, preflight, `usage.json`, or the heartbeat.

### Import preview and undo

```bash
llm-conductor import --target job.toml --package review.json --dry-run --details
llm-conductor import --target job.toml --package review.json --dry-run --json
llm-conductor import --target job.toml --package review.json --dry-run --preview-output preview.json
llm-conductor import --target job.toml --package review.json --details
llm-conductor undo-import --target job.toml --dry-run --details
llm-conductor undo-import --target job.toml
```

Import and undo show summary counts. `--details` lists every updated, reset,
or restored structural path. Import distinguishes direct package edits from
propagated answer updates and skipped unchanged records. All independently
found validation errors are reported even without `--details`; any error
rejects the entire package.

Preview uses one read-only database snapshot without taking work locks or
writing logs, backups, migrations, cache files, or result views. It can read an
older supported database. Apply validates current state again before committing.

With `import --dry-run --json`, stdout contains one JSON document and diagnostics
go to stderr. `--preview-output PATH` keeps the text report and atomically writes
a UTF-8 JSON file after successful validation. Resolve `PATH` from the current
directory. It must stay outside the result, cache and log directories and must
not alias the package, any original in the work, or a loaded input or configuration
file. Validation and write failures preserve a previous report at `PATH`. If both
flags are used, write the file before emitting the same document on stdout.
Both flags require `--dry-run`.

The document has `kind` `llm-conductor.review-preview` and `schema_version` `1`.
For `status: "ok"`, `direct_edits`, `propagated_updates`, `verification_resets`
and `unchanged_records` contain sorted identities with `relative_path`, `stage`
and a structural `leaf_path` array. `affected_views` lists the `relative_path`
and `stage` of changed stage and final views. `counts` gives each record array's
length and `answer_updates`, the total of direct and propagated updates. An
unchanged package record has `answer == baseline` and can still receive a
propagated update. An answer update followed by a verification reset appears in
both operation lists. JSON contains all identities, regardless of `--details`.

Failures after argument parsing emit `status: "error"` on the `--json` channel,
with `error.exit_code` matching the process status and `error.message` carrying
the English diagnostic. Invalid packages, protected report paths, and failed
report writes use exit `2`. Argument syntax errors and `--help` use normal CLI
output. A JSON error contains no partial plan.

Only the last successful nonempty import can be undone. Empty, failed, and
preview imports preserve that operation. Undo restores previous answers,
provenance, and removed dependent verification rows atomically, using new
revisions. Changes outside the affected region survive. Changes within it,
new accepted leaves of an affected full key, new dependent verification, or
a fresh replacement of an affected stage reject the whole undo and retain
the journal. Unchanged resume hits and output publication allow undo.
There is no force, redo, or deeper undo history.

`undo-import` accepts `--target`, `--dry-run`, `--details`, `--verb`,
`--no-cache`, and JSON-only `--result2target`. It has no package, stage, or
profile options. It uses storage configuration and the target manifest when
selected, without loading model profiles, glossary, context, originals, or
draft contents. For a missing JSON original, supply its previous target path.
Undo restores accepted state, not compatibility with changed external inputs;
the next run performs the usual source, draft, and profile checks.

Undo commits the database before cleaning affected keys from caches where
this work actually saved imported answers. Cache cleanup is not atomic with
SQLite. Unavailable or locked historical caches leave durable obligations
and a warning, with exit `0` after a successful restoration. `--no-cache`
performs no cache access and leaves cleanup pending. Switching `cache.dir`
does not cancel old obligations. Before either an ordinary or continued run
uses its selected cache, required cleanup must succeed; failure exits `2`
(IO/progress) or `7` (lock) before processing. Other deferred directories do
not prevent using an already reconciled cache. Unused directories, arbitrary
cache copies, and copies written only by other works are not searched; undo
does not retract accepted progress from another work.

A cache stored directly in the work's result root is also reconciled after
switching cache directories. The command reuses its existing work lock for
that directory.

Import and undo mark affected output views stale without rewriting frozen
drafts. Reports list these views; `run --continue` republishes processed
files and stages and may call the model for missing answers. Publishing one
view does not clear another view's marker. Fresh standalone verification
refuses a known-stale `translated/` input and explains which stage to resume.
An explicit frozen draft remains usable independently of that view.

A `run` without `--continue` still replaces progress for the files and
stages it enters. After import, the next `run --continue` republishes
`translated/`, `redacted/`, and `final/`. Import itself does not rewrite
those views and does not write the LLM cache. `--stage verify --continue`
overlays accepted translations from progress onto the `translated/` view
before proofreading, so a translation import is visible without republishing
that view first. An explicit manifest `draft` remains the verification input.
Committed translation input digests also reconcile the verification gates:
accepted progress overrides stale sidecar flags, missing translations are
skipped, and a changed original follows `source_stale`. Legacy rows require
a matching stored source digest or matching sidecar hashes; otherwise they
are skipped with a warning until their metadata is restored.
Without a draft, `--stage verify` without `--continue` reads `translated/` only.
Review also supports verification-only work with an external draft or an
existing `translated/` file, without translation rows in progress.

With paired-tag validation enabled, standalone verification checks the
effective translation after applying that overlay. The check uses the
selected profile's content rules, the recursion limit, and the same
translation-status gates as proofreading. If an eligible translation has
broken nesting and the corresponding original has valid nesting, the file
fails before proofreading. Re-run `run --target PATH --stage translate --continue`
with validation enabled, then retry verification. For a manifest, select
translation in the job settings. For explicit drafts, an inherited defect
warns and skips nesting only for that string. Review
import also rejects verification edits based on an unusable translation.

### Publish accepted results

```bash
llm-conductor publish --target strings.json
llm-conductor publish --target strings.json --stage translate --details
llm-conductor publish --target job.toml
```

`publish` rebuilds `final/` from one consistent accepted-progress snapshot.
It makes no model calls or endpoint probes, token attempts, inference-breaker
checks, heartbeat updates or response-cache accesses. The endpoint may be
offline and an OpenAI API key may be absent. Profiles and other request inputs
must still be valid and compatible. `run_report.json`, `usage.json`,
`progress_state.json`, stage views, sidecars and the import/undo boundary remain
unchanged. Editing an output JSON alone does not change what is published.

For JSON targets, `--stage` defaults to `all`; `--llm-config`, `--glossary`,
`--context`, `--result2target` and `--verb` resolve as on `run`. TOML manifests
use their existing per-target stages, profiles, drafts and layout. Job overrides
are forbidden with a manifest; `--verb` and `--details` remain available.
There are no cache, generation, arbitrary output-path or dry-run options.

| Stage selection | Answer priority at each string leaf |
| --- | --- |
| `translate` | accepted translation → original |
| `all` | accepted verification → accepted translation → original |
| `verify` | accepted verification → compatible accepted translation → original |

Only a local accepted row with matching file/stage/structural path and full
request identity supplies an answer. Missing rows are never filled from another
leaf's canonical correction or old output. Changed source/profile/request or
unprovable existing verification provenance is an error, not a fallback. In
`verify`, translation is checked when supplying an input or lower-priority
answer. A frozen draft supplies verification request text; its unaccepted text
does not enter the fallback chain. Accepted frozen verification is independent
of translation-profile changes. An invalidated verification stays absent.

The original JSON structure, keys and non-string values are preserved.
Ordinary blank/content skips need no accepted row and do not make a publication
incomplete. Missing required translation blocks dependent verification; it is
not an ordinary skip. Current paired-tag checks can make a saved answer unusable
without deleting it. Subtrees beyond `max_recursion_depth` stay unchanged and
are reported separately; completeness covers the selected traversal.

An existing healthy database with missing answers, including an empty database,
can publish successfully with `complete: false`. A missing database is an error.
Accepted rows without a matching stage header are a progress error, not missing
answers; publication refuses them before replacing any final file or report.
Success means all requested final files and the terminal publication report
were written: exit `0` also applies to an incomplete publication. Input,
progress, compatibility and IO errors exit `2`; configuration errors exit `3`;
a busy target/result lock exits `7`; interruption exits `130`; unexpected
failures exit `1`.

The command takes target then result-root locks and validates all selected files
before publishing any final file. It checks result ownership and rejects output
aliases to protected inputs or internal work files. Final outputs stay inside
the physical `final/` directory, including when stage views are missing; a
junction or symlink cannot redirect them into another stage. Each JSON
replacement is atomic; the whole manifest and output/report pair are not one transaction.
Before final writes, the report is replaced with `status: in_progress`; after
all writes it becomes `success`. On failure it is finalized as `error` when
possible, with the written subset. A crash or report-write failure may leave
`in_progress`; consult the exit status and diagnostics. Writes run synchronously
under the locks. Repeating the command safely reconstructs the publication.
Validation errors before publication preserve previous final files and do not
promise a new report. A later `run` may overwrite views again.

#### Publication report v1

`{result}/publication_report.json` is separate from inference usage evidence.
Console output always states complete/incomplete, missing counts by stage,
fallback counts and report location. `--details` prints every missing path;
the JSON report always includes all such paths.

| Field | Meaning |
| --- | --- |
| `kind`, `schema_version` | `llm-conductor.publication`, `1` |
| `publication_id`, `created_at` | Unique invocation ID and UTC timestamp |
| `target`, `result_root` | Resolved absolute work locations |
| `status`, `exit_code` | `in_progress`, `success` or `error`; terminal exit code |
| `complete` | No missing required answers in the prepared selection, independent of write status |
| `summary` | `files_total`, `files_written`, `accepted_translation`, `accepted_verification`, `skipped`, `missing`, `missing_by_stage`, `fallback_translation`, `fallback_original`, `output_origins`, `excluded_subtrees` |
| `files[]` | Portable `relative_path`, selected `stage`, absolute `output_path`, `source_digest`, `output_digest`, optional `draft_digest`, `written`, `complete`, stage counts, file counts, `output_origins`, `issues`, `excluded_subtrees` |
| `files[].stages` | Selected `translated`/`redacted` stages with `accepted`, `missing`, `skipped`, `blocked`; `blocked` is a subset of `missing` |
| `files[].issues[]` | `relative_path`, `stage`, structural `leaf_path` array, `reason`, `output_origin` |
| `files[].excluded_subtrees[]` | Subtree `leaf_path` and `reason: depth_limit` |
| `errors[]` | Execution `category` (`io`/`interrupted`) and diagnostic `message` |

Issue reasons are `accepted_missing`, `verification_input_missing` and
`saved_answer_unusable`. Origins are `verification`, `translation`, `original`.
Missing-answer counts use `(file, stage, leaf_path)`, whereas fallback counts
use output leaves: one source fallback can correspond to two missing stages.
Accepted counts cover selected stages; an unselected translation used by
verify-only contributes to output origins/fallbacks. `output_origins` covers all
output string leaves within the traversal, including ordinary skips. Fallback
counts cover only missing required answers, excluding ordinary skips.

For example, one accepted translation with missing verification in `all` yields
`status: success`, `complete: false`, `missing: 1`, `fallback_translation: 1`.
Original text remains for leaves missing both answers. Digests identify the
read inputs and reconstructed output using the same canonical-tree digest as
resume; they are not authentication signatures. The report contains no prompts,
API keys or answer text. `written` means replacement completed, including a
replacement whose directory synchronization failed; that failure still exits
nonzero. A process killed during a write can leave an unfinished report.

### `run` options

| Flag | Meaning |
|---|---|
| `--target PATH` | Required. `.json` file or `.toml` run manifest |
| `--stage {all,translate,verify}` | Default `all` (JSON targets only) |
| `--no-cache` | Disable persistent cache for this run |
| `--continue` | Resume accepted leaves from `{result}/progress.sqlite` (session flag; explicit only — no silent auto-resume). Reuses leaves whose full `cache_key` still matches; a file-level fingerprint mismatch fails that file. A run without this flag replaces saved progress for each file and stage it enters |
| `--dry-run` | Validate inputs and print effective settings; no API, locks, or result writes (session flag). Without `--continue`, warns when accepted progress exists and does not count matches. With `--continue`, counts which stored leaves can be resumed |
| `--preview-prompts` | Print each shown leaf: source file, structural path, operation, final hints with origin, and the provider JSON payload. With `--dry-run`, print only. Without it, the run still calls the API (session flag) |
| `--preview-path JSON` | Exact structural path as a JSON array (`["flat.key"]`, `["flat","key"]`, `["items",0,"name"]`). Repeatable. Filters the preview only (session flag) |
| `--preview-limit N` | Non-negative maximum number of preview requests across all files and stages. Default: unlimited; `0` emits none. Does not limit processing or API calls (session flag) |
| `--preview-output PATH` | Write the same preview as JSONL. Does not by itself print to stdout (session flag) |
| `--llm-config PATH` | Alternate profile, cwd-relative (JSON targets only) |
| `--context PATH` | Key-context TOML (else `context.toml` beside the target, else beside the program, else none; JSON targets only) |
| `--glossary PATH` | Glossary JSON (else `glossary.json` beside target, else empty; JSON targets only) |
| `--verb LEVEL` | Log level override (session flag; also overrides manifest `verb`) |
| `--result2target` | Write `result/` next to the target (JSON targets only) |
| `--cache2target` | Put cache dir next to the target (JSON targets only) |

`check` validates TOML and that the SQLite runtime can open an in-memory
database (not manifests, locks, or live API). It prints the SQLite version.
`run --dry-run` is the target/manifest audit: same settings resolver as a real
`run`, exit `0` on a clean plan, exit `2` on contract/path/JSON/glossary/draft
errors, exit `3` when a resolved profile/config fails to load (same as a real
`run`). On success it prints an effective-settings table (index, original,
draft, stage, llm_config, glossary, context, result paths). If
accepted progress or an unimported pilot index is readable, it warns that a
run without `--continue` replaces that progress. Without `--continue` it
does not count matching leaves. It does not migrate, snapshot, or compact.
A corrupt, unsupported, or unreadable database (including missing required
columns or a failure while reading progress), or a network result path, exits
`2` and leaves the file in place.
`run --dry-run --continue` then counts, for every file and stage, loaded
candidates, confirmed full-key matches, definite resume misses, undetermined
verification inputs, and skipped leaves. `loaded` counts local file/stage
candidates; `confirmed` counts accepted answers whose full request key matches,
including canonical imported answers elsewhere in the same result root, even
outside the current manifest. An imported answer takes precedence over a local
candidate if it passes the active paired-tag check. Thus `confirmed` can
exceed `loaded`. If no valid resume answer remains at that path, the audit
counts a resume miss. Without a local header or an
applicable canonical answer, the stage is fresh and still exits `0`; a missing
database is also fresh. A resume miss is further
work, not an API call: cache or dedup may satisfy it, and the plan does not
estimate that cost. An incompatible operation or file fingerprint exits `2`
after every file is reported. On a real `--continue` that same mismatch fails
the file and can exit `5` when the file-failure ratio is exceeded.
`--preview-path` and `--preview-limit` do not change these audit counts.
`--preview-prompts` with `--dry-run` then prints the provider JSON payload of
every shown leaf and still makes no API call and writes no results.
`--preview-path` and `--preview-limit` choose which of those requests are
shown; they do not change the set of processed resources, the resume-audit
counts, the number of real calls, or input preflight. Using either without `--preview-prompts` or
`--preview-output` is exit 2. `--preview-output` writes one JSON object per
shown request and does not print that preview to stdout unless
`--preview-prompts` is also set.
During dry-run, duplicate object keys in originals and drafts emit one WARNING per file
(last value wins) and do **not** fail the plan. Dry-run does not acquire locks
or report lock contention. There is no `plan` / `inspect` command and no
`dry_run` field in the manifest (unknown key → exit 2).

### Dry-run vs real-run failure modes

Both modes check any existing result owner marker and run the same input
preflight. Dry-run reads the marker without claiming ownership. A real run
takes its locks first, then validates the inputs before claiming an unowned
result directory or probing the API. A real run can create lock files even
when input preflight fails. Dry-run makes no model calls, takes no locks, and
writes no results.

| Fault | Stages | Dry-run | Real run |
|---|---|---|---|
| Manifest / path / glossary / context / result-ownership contract | any | exit `2` | exit `2` |
| Unreadable or invalid original JSON | any | exit `2` | exit `2` |
| Root JSON `null` (original) | any | exit `2` | exit `2` |
| Draft missing / unreadable / structure or marker mismatch | verify via `draft` | exit `2` | exit `2` |
| Verify-only without `draft`: missing / unreadable / null / structure-mismatched `translated/` | `verify` | exit `2` | exit `2` |
| Profile / conductor load failure | any | exit `3` | exit `3` |
| Duplicate object keys in an original or draft | any | WARNING; exit `0` | Last value wins; continues |
| API unavailable | stages that call the model | not checked | exit `4` |
| Target / cache / result lock held | any | not checked | exit `7` |
| Leaf degradation / request or file failure ratio | processing | not applicable | exit `5` when a failure ratio exceeds its threshold or `fail_on_any_error` is enabled and a leaf is degraded (exit `6` on circuit breaker) |
| Saved progress operation or file fingerprint does not match | any | exit `2` when `--continue` is set, after every file is reported; without `--continue`, not a failure | the file fails on `--continue`; exit `5` when the file-failure ratio is exceeded |
| Stale / missing leaves sidecar gates during verify | `verify` without `draft` | with `--continue`, gates apply (schema v1 exits `2`; a missing sidecar warns); without `--continue`, not checked | warning or per-file fail as documented in [pipeline.md](pipeline.md) |

`translate` and `all` do not require a prior `translated/` tree (the run
writes it). `verify` without `draft` does.

## Run manifest (`.toml`)

Batch input is a **run manifest**: a `.toml` file with a non-empty
`[[targets]]` array. Detection: `--target` ending in `.toml` must parse as
that shape; any other TOML (e.g. `conductor.toml` / `llm.toml`) → exit 2
(«not a run manifest»).

```toml
verb = "INFO"
result2target = true
cache2target = false
stage = "all"          # all | translate | verify
llm_config = "llm.toml"
glossary = "glossary.json"
context = "context.toml"

[[targets]]
original = "dialogs/ui.json"
# draft = "drafts/ui.ru.json"   # implies verify; do not set stage here
# llm_config = "profiles/editor-a.toml"
# glossary = "glossaries/matrix.json"
# context = "contexts/dialog.toml"

[[targets]]
original = "mechanics.json"
llm_config = "profiles/mechanics.toml"
```

### Precedence B (manifest target)

Job fields come **only** from the manifest: `stage`, `llm_config`,
`glossary`, `context`, `result2target`, `cache2target`, plus per-target `original` /
`draft` / overrides. Any **passed** job CLI flag with a `.toml` target →
**exit 2** (not quiet ignore). Session flags still apply: `--verb`,
`--no-cache`, `--dry-run`, `--preview-prompts`, `--preview-path`,
`--preview-limit`, `--preview-output`.

Effective settings per target: `target ?? run ?? default`. Paths
(`original`, `draft`, manifest-relative `llm_config` / `glossary` / `context`) are
relative to the manifest directory, must not use `..` to escape it, and are
validated for the whole manifest before inference (1-based `[[targets]]`
index in errors). Duplicate `original` after normpath/normcase and
result-path collisions are rejected.

### `draft` (frozen verify input)

Optional `[[targets]].draft` is the only way to feed a frozen translation
into verification. It implies stage `verify` (editor model only). Setting
`stage` on the **same** target → exit 2. Run-level `stage` is unused for that
target (not a conflict). Before any API call, original and draft are matched
by full JSON key path **and** by tag/placeholder multiset per string leaf
(selected by `[processing].mask_pattern` in the target's effective `llm_config`
profile, the same rule as reply masking;
defaults protect `{N}`, newlines, XML-like tags). See [content.md](content.md)
for the contract and recipes. Structure
or marker mismatch → exit 2. Neither file is mutated. There is **no** CLI
`--draft` / `--original`. A lone `--target file.json` cannot take a draft —
use a one-entry `.toml`.

Comparing two editor profiles on the same `original` + `draft` needs **two
run manifests** (or two copies of the input under different relative paths):
duplicate `original` after normpath/normcase is rejected inside one
manifest, so two `[[targets]]` rows cannot share the same source file.

### Migration from `.list`

`.list` manifests are **removed**. Passing `--target something.list` exits 2
with an explicit migration message. Each former non-comment line becomes:

```toml
[[targets]]
original = "path/from/line.json"
```

## Glossary resolution

**JSON target:** `--glossary PATH` (missing → exit 2) → else `glossary.json`
beside the target → else no terms.

**Run manifest:** `glossary` on the target or run (manifest-relative); if
unset everywhere → `glossary.json` beside the manifest, else empty. CLI
`--glossary` is forbidden (precedence B).

A found but invalid file is an error. Source is always logged at INFO.

## Key-context resolution

**JSON target:** `--context PATH` (missing → exit 2) → else `context.toml`
beside the target → else `context.toml` beside the program (`init`) → else
no key context.

**Run manifest:** `context` on the target or run (manifest-relative); if
unset everywhere → `context.toml` beside the manifest when that file exists,
else the program file. CLI `--context` is forbidden (precedence B).

A found but invalid file exits 2. The selected file is the whole catalog:
it is not merged with the program file, and omitted `[[rules]]` are not
filled back in. Source is logged at INFO. `check` validates the program
file when it exists (invalid → exit 3); absence is success.

## Result layout

Without `result2target`: `result/<target-name>/` next to `conductor.toml`.
With `result2target` (CLI for JSON, or manifest field): `result/` next to the
target / manifest.

| Path | When |
|---|---|
| `{result}/translated/{rel}` | After the translation walk, including a walk stopped by the circuit breaker. Also the committed overlay on graceful interruption |
| `{result}/redacted/{rel}` | Same for verification |
| `{result}/final/{rel}` | Always (also partial on circuit-breaker abort) |
| `{result}/run_report.json` | Per-leaf stage status + aggregates |
| `{result}/usage.json` | Token attempts by provider / model / stage |
| `{result}/publication_report.json` | Separate completeness, fallback and write report from `publish` |
| `{result}/leaves/{rel}` | Translation sidecar used by later verify runs |
| `{result}/progress.sqlite` | Accepted leaves for this result root. `--continue` reads this file, not the stage JSON |
| `{result}/progress.sqlite.previous` | One snapshot taken before the first replace of a fresh run |
| `{result}/progress.sqlite.pre-migration` | One consistent backup before upgrading an existing SQLite schema |
| `{result}/resume.retired/<utc>/` | Pilot JSON indexes moved aside after a successful migration or a fresh run |

Semantics of statuses and usage outcomes:
[pipeline.md](pipeline.md#reports).

To continue an interrupted run, repeat its command with `--continue`:

```bash
llm-conductor run --target source.json --no-cache
# After interruption, keep the same profile and source:
llm-conductor run --target source.json --no-cache --continue
# Or enable caching for resumed answers and the remaining model replies:
llm-conductor run --target source.json --continue
# A run manifest can be continued in the same way:
llm-conductor run --target job.toml --continue
```

Accepted leaves live in `{result}/progress.sqlite`, one database per result
root. A result root defines a work: targets using the same `result2target`
directory share that work. Use separate directories for independent work.
`--continue` requires the stored operation and profile/source fingerprint
to match, then checks each leaf's full request key. Missing progress starts
fresh. A mismatch fails the affected file without changing its rows.
Context and glossary changes invalidate only affected leaf keys.

A run without `--continue` replaces progress for each file and stage it
enters, preserving one previous database snapshot first. Stage JSON files
are outputs; editing them does not change accepted progress. See
[save cadence](configuration.md#resume) and
[database lifecycle, pilot migration, and snapshot recovery](pipeline.md#progress-database).

When caching is enabled, accepted resume hits populate the LLM cache too,
so a later ordinary run without `--continue` can reuse them. They remain
`resume` events in usage, with no additional API calls or tokens. Passing
`--no-cache` or setting `[cache].enabled = false` prevents cache population.

`{rel}` is the path relative to the manifest directory (or the file name for
a single target), including its `.json` suffix when present — so a target
`job.json` writes `leaves/job.json` (not `leaves/job.json.json`). In
machine-readable reports the same `{rel}` is always written with POSIX
`/` separators (see [pipeline.md](pipeline.md#reports)); the on-disk layout
still follows the host OS. Inputs are never modified. An input that already
lies under `{result}` is rejected. Shared `result/<name>/` is claimed with
`.llmc.target` so a same-named target from another path cannot silently
overwrite.

Result-relative paths must be non-empty and contain no root, drive prefix,
or `.` / `..` components. Backslashes are treated as separators on every
platform, including in POSIX single-file names. A target name that violates
these rules exits `2` before processing. Manifest paths may still use inner
`..` segments when they resolve inside the manifest directory; their result
paths are derived after normalization.

## Exit codes

Only `main()` calls `sys.exit`. When a run records multiple exit codes, it
uses this priority order.

`1 > 3 > 2 > 4 > 7 > 6 > 5 > 130 > 0`

| Code | When |
|---|---|
| `0` | Success; failure ratios within threshold |
| `1` | Unexpected exception |
| `2` | Usage / target / manifest / glossary / result ownership / progress database / review package |
| `3` | Config invalid, or `init` could not write a template |
| `4` | Preflight API unavailable |
| `5` | Request or file failure ratio above `[resilience].max_failure_ratio`, or any degraded leaf when `[resilience].fail_on_any_error` is true |
| `6` | Consecutive-failure circuit breaker tripped |
| `7` | Target, cache dir, or result root locked by another command |
| `130` | Interrupted (SIGINT/SIGTERM). The current response may finish; accepted progress is kept. A repeated signal during finalization skips remaining saves |

Unreadable or invalid input JSON, root `null`, draft faults, and verify-only
missing/`null`/structure-mismatched `translated/` fail shared preflight with
usage error `2` before inference. A corrupt, unsupported, or remote progress
database also exits `2` and is not replaced with an empty database. A file
that passes preflight but then fails during processing still counts as a
failed file (ratio may yield `5`).

**Warm cache + exit 5:** rejected replies are not cached. A rerun that only
hits residual misses can exceed the failure ratio even if an earlier full
run exited `0`. Fix prompts/model or remeasure with `--no-cache`. See
[pipeline.md](pipeline.md).

## Locks and progress

OS-level non-blocking locks cover the target, enabled cache directory, and
every result root, including `result2target`. A second writer to the same
work exits `7` before API calls or progress changes. `export` and `import`
take the target lock and the result-root lock for the whole command, in
that order, and do not lock the cache directory. SQLite's busy timeout
handles short database contention; it does not replace the work lock.

Heartbeat JSON: `{cache_dir}/progress_state.json` (written even with
`--no-cache`) is a report for external monitors, not the process exit or
resume authority. Accepted progress is described under
[Progress database](pipeline.md#progress-database).

One background writer publishes coalesced snapshots. The timer is
`[heartbeat].interval_sec` (default 5 seconds; 0 means urgent events only).
Start, accepted stop, file/run errors and final state wake it immediately;
ordinary file/stage/leaf updates can wait for the next snapshot. Urgent requests
may coalesce too. Slow IO can delay publication. Normal finalization waits for
the terminal attempt, including existing IO retries; a diagnosed write failure
does not fail translation or prevent shutdown. Leaf processing never waits for
heartbeat disk IO. There is no leaf-count publication trigger.

Read `last_progress_at`, `progress.leaves_done`, and `activity` for work
done. `updated_at` and `elapsed_sec` also move on
`[heartbeat].interval_sec` while a request or retry is waiting
(`activity` is `waiting_api`) and do not mean another leaf finished.
`last_progress_at` stays `null` until the first completed leaf.
`schema_version` is still 1. After a stop is accepted, `stop` is
`{accepted: true, signal, wait}` with `wait` of `current_response`,
`repeated_stop`, or `checkpoint`. Until then `stop` is `null`.
`waiting_api` by itself is not a stop. `status` ends as `completed`
(including a failed run, with `exit_code`) or `interrupted`. Finalization
rechecks stop after terminal IO, correcting the snapshot if necessary;
the file stops changing once finalization finishes. It keeps `stop`.
`progress.leaves_done` counts string leaves that returned a value. The log
line `Stopped file ... after 1 leaf` or `after N leaves` uses that same
count. An interrupted run also writes `usage.json` and `run_report.json`
including an admitted attempt whose HTTP wait was abandoned: it is
`failed` with `failure_kind: interrupted` and unknown token usage. A
request refused before admission is not an attempt. The first Ctrl+C
during normal final writes lets them finish with exit `130`; another
signal skips remaining saves and can leave reports or the terminal snapshot
incomplete. See [shutdown behavior](pipeline.md#resilience).
Forced finalization stops the heartbeat without another terminal write or
waiting for its writer lock/thread. An atomic operation already in progress
may finish; the last heartbeat can still say `running`.

On Windows, readers should retry transient sharing violations when opening
the snapshot during atomic replacement. Use bounded retries and report a
persistent read failure; successfully read snapshots are complete JSON.


## Prompt preview accuracy

```bash
llm-conductor run --target strings.json --stage translate --dry-run --preview-prompts
llm-conductor run --target review.toml --dry-run --preview-prompts \
  --preview-path '["flat.key"]' --preview-limit 20 --preview-output preview.jsonl
```

Preview and HTTP submission use the same payload builder, including masked
leaf text, system message, context, glossary and provider-specific sampling.
Each shown request names the source file, the operation, and the structural
path as a JSON array, so a flat key `["flat.key"]` is distinct from a nested
path `["flat","key"]` and from an array index. Final hints are listed per
slot with where that text won: `exact` (a `[[leaves]]` row, named `leaf-<index>`),
`rule` (a local `[[rules]]` entry or registered detector, by name), or
`inherited` (the same rule on an ancestor, plus that parent's structural path).
The listing explains the hint that was already chosen; it does not change
which text wins a slot. Authentication headers are never printed. Preview
does not contact or probe the endpoint. File-processing errors return a
nonzero status (currently exit 1).

`--preview-output` writes the same records as JSONL. Each line has `source`,
`path` (segment array), `operation`, `hints` (`slot`, `text`, `origin`,
`rule`, and `parent` when inherited), `payload`, `preliminary`, and `note`.
A manifest run puts the source file's portable relative path in `source`.
The destination is relative to the working directory. An existing export is
replaced, not appended to; no matches or `--preview-limit 0` produces an empty
file. Parent directories are created when the export is written. Export paths
that alias an original, draft, manifest, or loaded configuration/glossary/context
file, or lie inside this run's result, cache, or log directories, are rejected
with exit 2 before any API calls. This also applies to dry-run. Write failures
return a nonzero status and a real run's heartbeat records its final status.

With `stage = "all"`, offline preview cannot know the future translation:
the verification payload uses the original string as a placeholder, the log
emits a warning, and each verification record sets `preliminary` with a note
that the future translation is not yet known and the editor request is
preliminary. Use verify with an existing translated result or a manifest
`draft` for an exact verification payload. On a real run, verification
previews use the actual translation and are not marked preliminary. Previews
are printed before cache/dedup lookup, so a printed candidate payload does
not imply that an HTTP call will be needed. A path filter or limit stops
only this output.

### Single-profile translation

Translation has no style/strict selector. Select another `llm.toml` with
`--llm-config` for a JSON target, or `llm_config` in a run manifest.
Removed `--strict` flags and manifest `strict` fields are errors, including
`strict=false`; follow [the upgrade contract](configuration.md#upgrading-from-114).

`init` writes a neutral template without overwriting existing files. `check`
validates both stages and reports unresolved `<SOURCE_LANGUAGE>` and
`<TARGET_LANGUAGE>` markers. Configure language names in prompts before running.
Run and prompt-preview validate only the stages selected for each target, before
preflight or processing any file. An unused stage may retain its template markers.
