# Released source contracts

The migration source versions are fixed versions of the released CLI.
Their defaults, request construction, stored keys and recovery
semantics are interpreted from those versions, independently of
the current native configuration or renderer.

| Source release | Commit | Request/cache key version | Progress schema |
| --- | --- | --- | --- |
| v1.1.4 | `35626c23a7a058ef97c4509a52548cc8960259c9` | MD5 v5 | SQLite 2 |
| v1.1.5 | `25fee4473427086391c1b3ac7545373d00e80d9a` | MD5 v6 | SQLite 2 |

Both use full 32-character MD5 request and file-stage fingerprints.
The source tree and leaf input digests are also full MD5. Request
component diagnostics are the released 12-character truncated MD5,
while stage component diagnostics are full MD5. These are historical
interpretations, never native v10 identities.
The released leaf report's source_hash/output_hash use raw-string
SHA-256, independently of the progress/cache MD5 fields.

## Frozen readers and provenance

The internal `llm_conductor/source_contracts/` package preserves the
necessary deterministic source logic from those two commits. Both
release-specific schema/configuration/manifest modules contain the
released declaration and resolver logic. Shared schema types have
identical released behavior; the common Section differs in a
documentation example only.

| Isolated reader | Released ownership and correspondence |
| --- | --- |
| constants_114.py, constants_115.py | Literal constants and dependent definitions from each released constants.py, limited to historical reader semantics |
| schema_114.py, schema_115.py, schema_types.py | Released schema.py declarations and fixed table/default validation |
| configuration_114.py, configuration_115.py | Released config.py immutable configuration data, validation and runtime mapping, excluding composition root, logs, network and file-loading orchestration |
| manifest_114.py, manifest_115.py, paths.py | Released cli/run_manifest.py and relative path helpers; return historical resolved records independent of native runner entry types |
| content.py, masking.py, context.py, prompt.py | Common released l10n content/context/prompt behavior and the pure protected-text portion of utils.py |
| glossary_cache.py, sampling.py, provider.py, request.py | Common glossary matching and effective wire behavior, with pure request payload assembly and no transport execution |
| cache.py | Released v5/v6 cache filenames, entry load/decode, ownership marker and stricter migration proof candidate interpretation |
| interfaces.py | Historical semantic request/content/validation protocols with common neutral logging, independent of native field names |
| identity.py | Exact v1.1.4 cache/create key and resume fingerprint layouts and v1.1.5 request identity/resume layouts; v5 includes legacy mode, v6 omits it |
| validation.py, tag_nesting.py | Released reply checks with the optional v1.1.5 tag nesting rule; v1.1.4 passes no nesting rule |
| state.py, progress_types.py, review_journal.py | Frozen SQLite v2 committed snapshot, source record shapes and undo document codec |
| recovery.py, guard.py | Released v1.1.5 v1 migration journal interpretation and recovery operations, including SHA-256 file-byte checksums and guard ownership |

Absolute imports connect these source modules to one another and to
the neutral IO, lock, exception and Protocol boundaries. Source logic
does not depend on native config/schema/defaults, request preparation,
validation, review code or changing native storage semantics.
The historical request identity receives the source mode for v1.1.4
(style, strict or verification); v1.1.5 has no mode.
Current normal CLI imports and commands do not load/call these
historical readers. Explicit migration uses them for source-side
request/identity, source interpretation and recovery, while its
destination uses the corresponding destination contracts.

The corresponding independent source fixtures are generated using
the exact released package archived from Git, rather than the
reader being tested. The production readers require no Git, fixture
files or release checkout. Source code is intentionally historical;
future native changes must not rewrite this historical behavior.
Where a historical recovery lacks access information, the frozen
interpretation establishes byte/operation state only. The v10 safe
coordinator must apply the separately documented access constraints
before performing recovery.

## Source configuration and request evidence

The checked-in configuration captures record every released fixed
schema field/default, init default example, effective profile values
and selected model/sampling settings, manifest path/binding behavior
and representative invalid configurations. In particular:

- v1.1.4 translates using style/strict branches with nested sampling
  overrides and verification's edit prompt. Omitted heartbeat resolves
  interval 100 and interval_sec 30.
- v1.1.5 has independent user prompts and Ollama/OpenAI transport
  sampling per stage, with omitted heartbeat interval_sec 5.
  Raw schema defaults differ from some generated init examples.
- Both assemble context and glossary according to source selection,
  order, wrapping, last-marker substitution, keyword insertion,
  masking and literal data behavior. The full actual source key is
  checked independently of compatibility of a reconstructed payload.
- The source version's own validation is captured independently
  (including masks, failed checks and v1.1.5 nesting). Native saved
  answer eligibility uses the active native policy.

See the two fixture readmes for reproducible capture commands and
the proof limits of each fixture group. The matrices include API-only
refine inputs without an original, which cannot establish compatible
accepted CLI work. The accepted-state fixtures are created through
real released CLI commands with a local stub HTTP transport, including
frozen drafts, manual corrections and old review undo/cache metadata.

## Stored source versions

| Artifact | v1.1.4 | v1.1.5 |
| --- | --- | --- |
| Conductor, profile, context, run manifest | unversioned released TOML | unversioned released TOML |
| Accepted state | SQLite v2 | SQLite v2 |
| Cache files | unversioned mapping, entries carry key version 5 | unversioned mapping, entries carry key version 6 |
| Leaf sidecar and run report | schema_version 2 | schema_version 2 |
| Usage report | schema_version 1 | schema_version 1 |
| Shared cache heartbeat | schema_version 1 | schema_version 1 |
| Review package | llm-conductor.review, schema_version 1 | llm-conductor.review, schema_version 2 |
| Review import preview | unavailable | llm-conductor.review-preview, schema_version 1 |
| Publication report | unavailable | llm-conductor.publication, schema_version 1 |
| Work owner | .llmc.target plain canonical path for shared-by-name layout | same |
| Migration journal | unavailable | version 1 at .conductor-migrations/<operation>/journal.json |
| Migration guard | unavailable | .migration.json object with journal field |
| Rejected replies | opt-in log_dir/rejected/<operation>/<stem>.txt plus unversioned .meta.json | same |

## Historical response cache

The two source filenames are `translation_cache.json` and
`verification_cache.json`. Both store an unversioned JSON object keyed by
the released full request MD5. Source entries written by the released cache
contain `value`, numeric epoch `timestamp` and `cache_key_version` (5 or 6).
Optional metadata includes `original_key`, `path`, `fingerprints`,
`value_hash` (MD5 of the actual unmasked source string for miss diagnostics)
and `review_operation` (the importing review operation ID).
The emitted `original_key` is a two-element array containing the actual
unmasked input and prepared glossary string. `path` is the human path
display. `fingerprints` maps the released diagnostic component names to
their 12-character MD5 values. `review_operation`, when present, is the
stored review operation string. None of these optional diagnostic fields
replaces the full key and reconstructed source material.

The released loader checks version and expiry. It supplies the current
timestamp when a versioned entry has a value and omits timestamp. For a
released cached reply, a JSON list with two or more elements decodes its
second element. Malformed one-element or empty lists historically fall
back to the first element or actual current-stage input respectively.
Only a string is usable. The source migration proof is stricter: missing
or invalid timestamps, malformed lists, expired or unproved versions are
unavailable as transferable entries. Decoding alone is no accepted-state
or active-validation proof. See `source_contracts/cache.py`.
In both source releases, Python timestamp arithmetic could also admit a
malformed boolean timestamp. The frozen proof reader refuses it as invalid
timestamp evidence, while preserving the original cache file.

A confirmed cache-write registration owns the recorded physical key under
the released cleanup rule. Without confirmation, ownership requires a
matching `review_operation` marker on the entry. A revoked owned key was
removed by source cleanup. Apply the same historical classification when
examining retained source-cache files for late migration. A confirmed old
registration may supply ownership without a known value digest. The new
registration must record native value evidence under the v10 rules.

Historical rejected-reply attribution JSON has `file`, `leaf` (encoded
structural path), `leaf_display`, `operation`, nullable integer
`attempt_id`, and `dump` (relative basename). Its corresponding text
dump and metadata are diagnostic evidence only.

Old journal states are PLANNED, PREPARED, APPLYING, COMMITTED,
RESTORING and RESTORED. The released artifact keys are path, before,
backup, backup_digest, prepared and after. The outer journal has
version, state, guards, locks, artifacts and may have installed.
Raw-byte digests are SHA-256, whereas work and request identities in
the old database remain MD5. A pending restoration uses the exact old
journal and copies, and terminal guard cleanup checks ownership.
It is retained historically without relabeling as a native journal.

Both released SQLite v2 schemas have tables meta, file_stage, leaf,
leaf_revision, stage_generation, review_journal, stale_view,
cache_write, the request-key index and the five revision/generation
triggers. Version 2 alone does not distinguish releases. Logical
SQL snapshots in fixtures preserve constraints, triggers, source
keys, revisions, accepted authorship, dependencies and durable
cache registrations. The frozen snapshot exposes the complete
leaf_revision high-water map, including deleted leaves, metadata and
stage generations. Required physical tables and allocator consistency
are checked in the same read transaction. A missing original or unproved dependent input
is a reason to refuse a selected conversion, even if an old view or
cache file contains a matching string.
