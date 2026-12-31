# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Add offline configuration migration from 1.1.4 and 1.1.5 to the internal
  v10 command. Preserve release defaults, separate style and strict profiles,
  check request compatibility and retain protected source copies for later
  work selection. Preserve manifest resource choices and the origin of
  local and prepared profiles across later selections. Job-dependent
  templates require verification before installation. Preview JSON and
  manifest selections together. Work
  conversion is still pending, so selecting a job stops before installation.
  The public command continues to use `--target`. See the
  [migration guide](doc/migration.md#internal-command-status).

- Compute native v10 request keys, stage fingerprints and dependency
  digests from the effective inputs and generation settings. Share the
  prepared payload between preview and inference. Recheck fresh and saved
  answers under the current profile without changing request identity
  when only validation settings change. Check proposed corrections against
  every affected recipient, including those outside the review selection.
  See [native answer reuse](doc/pipeline.md#native-answer-reuse).

- Implement the native prompt compiler, literal markers and optional sections,
  ordered glossary and context selection, and owner-bound prepared prefix
  catalog validation. Share a native provider payload producer with
  read-only request previews and the later identity, inference and migration
  consumers. Add independent system escape vectors, production catalog
  conformance tests and full frozen request payload replay. Verify exact-byte
  input snapshots, preserve immutable request material, and guard external
  preview publication against directory redirection.

- Prepare versioned native configuration, profile and manifest readers,
  template generation, command routing and job/work ownership checks for
  the 1.2.0 CLI. Add read-only job preparation, independent profile
  settings and configuration conformance tests. The native command cutover
  and first-result acceptance require integration with the native pipeline
  producers.

- Define the [1.2.0 v10 contracts](doc/contracts.md) for managed TOML,
  SQLite, request identities, reports, protected migration artifacts,
  review, cache obligations and prepared request prefixes. Include
  independent schema, grammar, identity, receipt and negative conformance
  fixtures for the subsequent implementation tasks.
- Freeze the supported v1.1.4 and v1.1.5 source interpretation and capture
  reproducible offline request payloads, complete source keys, validation,
  accepted state, cache ownership and recovery evidence. Keep historical
  readers and semantic protocols isolated from ordinary CLI commands.

### Fixed

- Prevent native HTTP diagnostics from exposing URLs, response bodies
  and exception text. Check protected line feeds before trimming replies
  and reject ambiguous fragments that cannot be verified after restoration.
  Preserve ASCII-only case folding for standalone tag names. Block dependent
  refine when the transform is missing or no longer eligible in the current
  snapshot.
- Harden native job preparation against redirected stage views, foreign work,
  pending migration guards, protected resource aliases and conflicting file
  and directory roles. Validate canonical JSON material in originals and
  frozen drafts, retain duplicate-key diagnostics and effective per-file
  dry-run settings, honor command-specific cache access and conductor IO
  limits, accept manifest/context UTF-8 BOMs, and reduce path alias checks
  to indexed filesystem identities.
- Refuse damaged or unsupported released SQLite layouts before migration
  writes, including views substituted for required tables and inconsistent
  revision/generation allocators. Preserve the historical high-water records
  needed to prove later migrations. Check prepared state against the
  destination's supported schema before publication.
- Use released cache filenames, key versions, timestamps, reply decoding
  and ownership rules for source transfer proof. Retain the stricter proof
  requirement for historical timestamps and malformed tuple values.
- Resolve v10 contract inconsistencies for historical empty context regexes,
  native cache value/revocation evidence, confirmation and durability
  receipts, exact digest length and typed structural addresses. Expand
  regression and mutation checks for SQLite, cache, source isolation and
  the normative schemas.

## [1.1.5] - 2026-12-15

### Added

- Add `publish --target PATH` to rebuild `final/` from compatible accepted
  progress without generation, probes, API credentials or cache IO. Publish
  complete JSON trees from incomplete work with accepted verification →
  accepted translation → original fallbacks and exit `0`. Reuse JSON/manifest
  target resolution, per-file profiles, stage selection, glossary, context and
  frozen drafts. Check one consistent accepted snapshot against current source,
  profile, full request and verification provenance; edited stage views and
  unaccepted drafts never supply fallback answers. A separate
  `publication_report.json` records completeness, stage/path omissions and
  write outcomes; `--details` also prints missing paths. Distinguish ordinary
  skips from missing answers and blocked verification. Preserve accepted state,
  verification invalidation, inference usage evidence and import undo. See
  [publication](doc/cli.md#publish-accepted-results) (#45).
- Coordinate publication with target/result locks, result ownership and output
  alias guards. Validate the entire selection before writes, replace JSON files
  atomically and track partial write failures in the separate publication
  report. The output set and report are not one transaction; operational errors
  remain nonzero even when incomplete publication itself succeeds (#45).
- Select review exports with repeatable `--file PATH` and `--stage translated`
  / `--stage redacted` filters. Match exact, case-sensitive portable file
  identities; combine listed files with listed stages, leaving omitted
  dimensions unrestricted. Invalid selectors exit `2` and preserve the package;
  valid empty selections write `records: []`. Subsets keep review-package
  schema v2 and normal unchanged-record, stale-edit and all-or-nothing conflict
  checks. Edited full keys still propagate across the whole accepted work and
  reset dependent verification, including records omitted from the export (#46).
- Add JSON schema v1 plans for `import --dry-run`: `--json` emits one document
  on stdout with diagnostics on stderr, and `--preview-output PATH` atomically
  writes a UTF-8 report after successful validation. Report direct edits,
  propagated updates, verification resets, unchanged records, affected views
  and counts; JSON errors include the exit code and diagnostic without a partial
  plan. Both flags require `--dry-run` and can be combined. Preview uses the
  real import plan without work locks, model calls, or progress/cache/log/view
  writes. Reject report paths that alias the package, any work original or a
  loaded input/configuration file, or sit inside result, cache or log directories.
  Validation and write failures preserve previous reports. See
  [import preview](doc/cli.md#import-preview-and-undo) (#46).
- Add opt-in paired-tag nesting validation after unmasking in both stages.
  `init` generates `[validation].check_tag_nesting` (default off) and a
  configurable `void_tags` list in `conductor.toml`. Complete fragments can
  move, and self-closing and standalone tags are supported. Crossed or
  unbalanced replies report `invalid_tag_nesting` and use the usual leaf
  fallback. Malformed stage inputs log `tag_nesting_skipped` for the affected
  leaf while the other reply checks still run. See
  [paired-tag configuration](doc/configuration.md#paired-tag-validation-global) (#31).
- Recheck cached, deduplicated, and resumed answers and review edits under
  the current nesting policy. Keep request keys and progress fingerprints,
  preserve explicit tag settings during migration, and check saved candidates
  in `--dry-run --continue` and before publishing partial results on a
  graceful stop. Standalone verification checks the effective translation
  only for leaves eligible for proofreading and reports when to rerun
  translation. Explicit verification drafts follow the stage-input warning
  policy.
- Explicit `migrate` for released 1.1.4 configurations, manifests and compatible
  accepted work. Preserve style and strict as separate profiles, effective
  manifest selections, custom values and source-version defaults. Carry accepted
  answers, progress and compatible response-cache entries; retain current files'
  bytes on repeat migration. Prepare the selected set before per-file atomic
  publication, with original backups, guards and interrupted-upgrade recovery.
- Write-free `migrate --dry-run` with profile and assembled-request equivalence
  reports and planned file actions. Report accepted and selected request coverage
  separately, including unavailable future verification inputs. Migration does
  not call models or print credential values. Write mode reports replacements,
  restoration attempts and backup/journal paths.

### Changed

- Document offline migration credentials and extend regressions for missing or
  blank key environments, accepted-state preservation and repeat migration.
  Cover cp1251, cp1252, ASCII and UTF-8 console output; add two mutation checks
  and frozen CLI checks for credential-free migration and redirected
  publication details.
- Share pure request identity, stage compatibility checks and offline work locks
  between publication and existing cache/review/audit paths without changing
  request keys or accepted-progress formats (#45).
- Extend offline publication regressions, mutation coverage and frozen Windows
  CLI checks. Give each mutation pytest invocation a 600-second deadline for
  Windows packaging checks and retain harness-error classification. Run relevant
  publication, request identity, cache and lock tests first while retaining the
  full selected suite.
- Publish heartbeat snapshots through one background writer with coalesced
  updates, a timer (new default 5 seconds), and urgent start/stop/error/final
  events. Remove the leaf-count publication trigger. Migration preserves the
  effective 1.1.4 timer, including its omitted 30-second default; zero seconds
  keeps urgent events only. Checkpoint intervals remain independent.
- Replace built-in style/strict translation branches with one translation
  behavior per model profile. Both stages use `prompts.system` / `prompts.user`
  and independent `sampling.openai` / `sampling.ollama` tables. Legacy selectors
  and settings are rejected with explicit migration guidance.
- Generate language-neutral templates with checked language setup markers,
  updated transport sampling defaults and empty stop lists. Existing sampling
  controls remain available; default exclusions are configurable.
- Use request-key version 6 without mode and review-package version 2. Migrate
  compatible 1.1.4 work explicitly; old review packages require re-export.
  Converting legacy accepted state resets last-import undo with a warning and
  a recoverable original snapshot. See
  [the upgrade contract](doc/configuration.md#upgrading-from-114).

### Fixed

- Allow offline `migrate` and `migrate --dry-run` without API credentials for
  both legacy and current profiles, while retaining other configuration checks
  and making no endpoint probes, even with preflight enabled.
- Preserve console diagnostics in limited stream encodings, including redirected
  Windows output, by escaping only unsupported characters such as
  `publish --details` arrows and leaf paths. Keep the stream encoding and error
  policy unchanged; UTF-8 log files retain the original text.
- Reject orphaned accepted progress before publication writes, including readable
  schemas without declared foreign keys. Preserve deeply nested subtrees beyond
  the publication traversal limit without recursive copying (#45).
- Count unusable cached replies as misses in cache statistics, including
  replies rejected by the active nesting policy.
- Resolve migration heartbeat defaults for the entire selected set and refuse
  ambiguous mixed current/legacy defaults. Preserve explicit seconds and current
  conductor bytes, and report removal of an active source-default leaf trigger
  even when the conductor does not need rewriting.
- Keep migration previews free of cache-directory creation and preserve released
  provider-name normalization and credential fallback. Resolve both sides against
  one environment snapshot, retaining case-insensitive Windows variable lookup.

## [1.1.4] - 2026-12-03

### Added

- Read-only `import --dry-run`, detailed terminal impact reports, and
  `undo-import` with strict conflict detection and atomic restoration of the
  last nonempty import. Independent subsequent progress is preserved.
- SQLite v2 with pre-migration backups, permanent revision allocation, stage
  generations, verification-input provenance, stale-view markers, and durable
  cache-write registration and targeted cleanup after undo. Frozen drafts
  remain independent of translation checkpoint edits. The review package
  remains schema v1; older executables reject v2 progress databases.

- `run --dry-run --continue` reports which accepted leaves can be resumed,
  without migrating or writing progress. The audit accounts for canonical
  imported answers across the result root, validates pilot-index locations,
  and returns exit 2 for unreadable progress, including late read failures.
  A real `--continue` logs loaded
  candidates, and the final stage summary counts resume, cache, dedup, and
  HTTP attempts from the usage ledger. Leaf-call metrics and the
  failure-ratio threshold stay on completed leaf calls.
- `export` and `import` exchange accepted leaves as a versioned JSON review
  package. Import commits one canonical answer per full cache key inside the
  current result root and drops verification rows that depended on a changed
  translation. `run --continue` then resumes those answers and, when the
  cache is enabled, writes them into the LLM cache. `run`, `export`, and
  `import` are separate invocations; one work runs only one of them at a time.
  Review supports external verification drafts and translated views, reordered
  protected fragments, dotfile targets, and metadata completion for migrated
  progress. Unchanged package records do not conflict with newer progress.
- Explicit `run --continue` resumes accepted leaves independently of the
  LLM response cache, including with `--no-cache`. Progress is isolated by
  file and stage; reuse requires matching profile/source fingerprints and
  each leaf's full request key. Missing progress starts fresh (#4).
- `[resume].save_interval` in `conductor.toml` controls progress commits
  independently of cache auto-save (default 10; `0` commits only at stage
  completion and graceful interruption). It counts new or changed accepts
  and discarded prior candidates, not unchanged resume hits.
- SQLite runtime validation in `check` and a bundled runtime in the frozen
  Windows executable; no separate database tools or server are required.
- An offline persistence benchmark for fresh and fully resumed runs,
  including startup time, write counts, and OS write-transfer bytes.

### Changed

- The first Ctrl+C or SIGTERM during `run` finishes the current HTTP
  response (or its existing timeout) and starts no further attempts,
  retries, stages, or files. A retry delay already in progress ends on
  the next stop poll. A repeated signal abandons that wait. A
  first signal during normal finalization lets writes finish with exit
  `130`; a repeated signal skips remaining saves. Abandoned HTTP attempts
  remain in usage reports with unknown token usage. Failed preflight and
  stop during terminal writes also preserve exit `130`. Stdout and
  `progress_state.json` show the accepted stop and whether the process is
  waiting for the response, a repeated stop, or the next checkpoint. The
  log names the file and how many leaves had finished. The signal handler
  does not write the cache or the progress database (#39).
- Replace pilot JSON resume indexes with utility-managed
  `{result}/progress.sqlite`. Persist changed leaves in short transactions
  instead of repeatedly rewriting the accumulated index and stage tree.
  Stage JSON files are outputs written at stage completion and graceful
  interruption; editing them does not change accepted progress (#36).
- Import valid pilot indexes transactionally on `--continue`, then retire
  the JSON directory. Fresh runs retire pilot indexes without importing
  them and preserve a consistent database snapshot before replacing existing
  progress. Corrupt or unsupported databases fail clearly; recovery copies
  and retired indexes have bounded retention, with automatic compaction.
  The active database requires local storage.
- Lock every result root for the whole run, including `result2target`.
  Concurrent writers exit `7` before API calls or progress changes.

### Fixed

- Keep verification gates consistent with committed translations after a
  graceful stop, and publish the current sidecar only after its checkpoint
  succeeds. Empty interrupted stages retain translation provenance too.
  Resume audit uses the same provenance reconciliation.
- Export the whole shared result root without guessing unselected drafts or
  profiles. Unrecoverable request context is null and cannot be edited;
  stale verification candidates no longer block review of new translations.
  Package paths also protect unselected source files in that work.
- Forced finalization no longer starts a terminal heartbeat save or waits
  for its writer lock/thread. Already-started atomic IO may finish.
- Validate required SQLite columns on writable opens and before adopting
  version-zero state; translate read failures consistently into progress
  errors (exit 2), preserving accepted rows.
- Matching resume hits populate the enabled LLM cache with normal request
  metadata and participate in cache auto-save while remaining non-API
  `resume` usage. `--no-cache` and `[cache].enabled = false` prevent this.
- Preserve unvisited accepted answers across repeated interruption and
  discard stale, skipped, or rejected prior candidates. Graceful shutdown
  flushes progress after traversal releases its locks; forced interruption
  skips that final flush.
- Retain accepted answers for retry after periodic progress-write failures
  without degrading them. Failed commits roll back so later writes can
  succeed; a failed final commit fails the file. Failed writes invalidate
  any fixed bound on unsaved progress.
- Detect conflicting file/stage identities before writing answers, and
  prevent temporary-snapshot cleanup failures from masking interruption.
- Refresh resume and cache mutation checks and reject stale mutation
  anchors before they can silently skip coverage.

## [1.1.3] - 2026-11-17

### Added

- `[translation.sampling].omit_parameters` and
  `[verification.sampling].omit_parameters` leave named sampling fields out
  of the preview, the HTTP body, and the cache identity. Unknown names fail
  at load. A profile without the key retains normal transport selection;
  `CACHE_KEY_VERSION` is unchanged.
- `[heartbeat].interval_sec` rewrites `progress_state.json` on a timer
  (default 30 seconds, `0` disables it). The snapshot adds
  `last_progress_at` and `activity` (`processing` or `waiting_api`). A newer
  `updated_at` means the process is alive; leaf progress is the other two
  fields. `schema_version` stays 1.
- `context.toml` key-context catalog, written by `init` from `schema.py` and
  resolved like a glossary with a fallback beside the program. Rules use
  `match` `last` or `path`, one text per `slot`, optional templates, and
  an exact structural-path sidecar map (`[[leaves]]`) that overrides regex slots.
  `{RESOURCE_KEY}` fills the leaf path in the user prompt. When the marker is
  used, that substituted value is part of the cache and dedup identity; when
  it is absent, the path stays diagnostic and does not by itself split
  identical requests. `--preview-prompts` prints the provider payload
  (including masked leaf text, system/user messages, and where each final
  hint came from) on a live run and, with `--dry-run`, without calling the
  API (#8). `--preview-path` selects exact structural paths, `--preview-limit`
  caps how many requests are shown, and `--preview-output` writes JSONL.
  Those filters do not change processing, call counts, or input preflight.
  Preview and HTTP submission share payload construction; preview errors
  return a nonzero exit status. Offline verification preview in stage `all`
  marks each editor request as preliminary because the future translation is
  not yet known.

### Changed

- `init` creates only files that are missing and prints `Created` or
  `Skipped`. When every file already exists it exits 0 and leaves the bytes
  unchanged. It does not repair existing files; `check` still validates them.
- Cache and in-run dedup hash the same user prompt that is sent. A
  substituted `{RESOURCE_KEY}` therefore creates a distinct entry; records
  hashed with that marker removed are not applied to new requests that send
  the key, including an empty-string key. Keyed requests use a separate
  namespace. `CACHE_KEY_VERSION` is unchanged; compatible entries are retained
  without a manual cache wipe, subject to the OpenAI sampling migration below.
- Suffix and prefix hints are no longer applied as built-in runtime detectors.
  A run with no `context.toml` adds no key context. The `init` catalog keeps the
  previous gender, plural, and formality wording.
- Mutation checks require a passing unmutated baseline, include example files
  in the test copy, and run unit tests before integration and system tests.
  Rewriting an already replaced cache snapshot version is no longer treated
  as an equivalent mutation; dedicated tests detect it.

### Fixed

- OpenAI HTTP payloads and cache identity share sampling serialization.
  Switching `max_tokens` to `max_completion_tokens` misses the cache when
  the limit is sent; editing unsupported `top_k`, `repeat_penalty`, or
  `num_ctx` does not. Omitted limits and empty stop lists do not create
  false misses. A separate sampling namespace rebuilds old OpenAI entries
  on demand while retaining compatible Ollama keys. The OpenAI field
  selector is no longer passed as an Ollama option.
- Periodic heartbeat writes use a thread-safe timeout strategy on POSIX.
  Timed-out IO workers cannot publish old snapshots after a newer write;
  a replacement already in progress finishes before its caller returns.
- Unexpected run failures finalize and stop the heartbeat with exit code 1.
  Preview failures during interruption preserve the interrupted status.
- Availability probes honor each stage's `omit_parameters`, including
  the mapped reply-length field, and distinguish different probe settings
  on a shared endpoint and model.
- Preview JSONL export refuses paths that alias run inputs or loaded
  configuration files, or enter the run's result, cache, or log directories,
  before inference, including during dry-run. Parent-directory creation
  failures produce a normal error outcome and preserve heartbeat finalization
  and interruption exit codes.
- Key-context analysis caches structural paths separately, preventing collisions
  between flat dotted keys and nested JSON paths.
- Manifest context resolution does not load the program catalog when every
  target selects another catalog; an invalid unused fallback cannot block a run.

## [1.1.2] - 2026-11-15

### Added

- Configurable string eligibility and protected-fragment expressions in
  `llm.toml` `[processing]`. Defaults preserve format-only skipping;
  opt in to numeric/date processing without wrapping inputs. Includes tested
  TOML recipes for Unicode letters, HTML/XML, and common placeholders. Each
  manifest target uses its effective model profile's content rules (#32).

### Changed

- Use `os.replace` for atomic file replacement on every platform. Keep
  durable writes enabled by default; heartbeat snapshots skip storage sync.
- Derive package and executable versions from Git tags with setuptools-scm;
  dev builds include commit identity instead of a fixed release version.
- Standardize text files on LF and enable Python-aware Git diff context.
- Target-relative file identities in `run_report.json` and leaves sidecars
  use portable POSIX separators on every host; filesystem result layout
  stays OS-native. Legacy native-separator keys are normalized on read (#33).
- Cache key version 5 includes both content-rule expressions and invalidates
  replies accepted before marker-origin fragment validation; previous cache
  entries are rebuilt as needed.

### Fixed

- Track marker-restored text when validating custom protected fragments so
  anchors and lookarounds allow relocation without hiding literal inventions.
- Limit rejected-reply filename labels by UTF-8 bytes so Unicode file and leaf
  names do not prevent saving diagnostic bodies and attribution metadata.
- Synchronize parent directories after durable file replacement on Linux.
  Report post-replacement sync failures without retrying the replacement or
  allowing older cache snapshots to overwrite the new file.
- Measure large-file warnings from actual serialized bytes, including
  nested JSON, indentation and encoding, without serializing the data twice.
- Reject paths resolving to the manifest base directory even with trailing
  base separators or case differences on Windows.
- Reject unsafe result-relative paths before processing, including POSIX
  single-file names made entirely of backslashes.
- Keep every opt-in rejected-reply dump under `logs/rejected/` instead of
  overwriting by sanitized leaf path; attribute each dump via `.meta.json`
  to source file, leaf identity, and usage attempt (#30).

## [1.1.1] - 2026-11-11

### Fixed

- Reject invalid stage inputs consistently in dry-run and real runs,
  check result ownership in dry-run, and preserve the lock exit code
  when a concurrent translation has yet to write its output.
- Restore the current original when standalone verification finds a
  stale blank or format-only translation. Honor `fail_on_any_error`.

## [1.1.0] - 2026-11-10

### Added

- TOML run manifests with per-target stage, profile, and glossary overrides.
- Verify a frozen draft from a run manifest and preview run settings with
  `run --dry-run`.

### Changed

- `.list` manifests are no longer supported. See `doc/cli.md` for migration.
- Leaf reports and sidecars use schema v2. Re-run translation to regenerate
  v1 sidecars before standalone verification.
- Cache key version 3 includes the API URL and the profile's allowed writing
  systems. Existing cache entries are rebuilt as needed.

### Fixed

- Reject stale translated trees and drafts with missing or changed markers.
- Preserve translation sidecars during draft verification and allow repeated
  standalone verification when translation history is unavailable.
- Apply each target profile's writing-system rules in both stages.
- Report pytest infrastructure errors separately from mutation kills.

## [1.0.2] - 2026-11-09

### Added

- Per-leaf run report (`run_report.json`), result-root `leaves/` sidecars,
  and banner counts for untranslated / degraded / verify_skipped (#6)
- Skip normal verification for `translation_degraded` leaves; status
  survives standalone `--stage verify` via sidecars (#11)
- Token usage export (`usage.json`) by provider / model / stage, including
  retries, preflight, cache/dedup non-API counts, and `success` /
  `rejected` / `failed` outcomes (#15)
- Opt-in `[resilience].fail_on_any_error` — exit `5` on any degraded leaf

### Changed

- README doc links use absolute GitHub URLs so the PyPI long description
  resolves correctly; `doc/cli.md` lists report artifacts in the result
  layout

## [1.0.1] - 2026-11-09

### Fixed

- Preserve leaf boundary whitespace and skip format-only leaves (#10)
- Include generation-affecting sampling parameters in the cache key;
  bump `CACHE_KEY_VERSION` to 2 (#12)

### Changed

- Enrich `tag_marker_mismatch` logs with missing/extra/duplicated detail;
  opt-in `[validation].save_rejected_replies` (#7)

## [1.0.0] - 2026-11-08

First public release.

### Added

- Installable package `llm-conductor` with console script and frozen Windows
  `.exe` release workflow
- Two-stage JSON localization pipeline (translate + verify) over Ollama or
  OpenAI-compatible APIs
- Strict TOML configuration (`conductor.toml` + `llm.toml`), `init` / `check` /
  `run` CLI
- Linguistic key hints, glossary, tag masking, disk cache, in-run dedup
- Reply validation, consecutive-failure circuit breaker, OS file locks,
  progress heartbeat
- English human documentation under `doc/`, `AGENTS.md`, examples, MIT license

### Notes

- Language pair is defined only by prompts in the model profile — not by an
  engine setting
- User-facing CLI and log messages are English
