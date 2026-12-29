# Pipeline internals

Operator-facing view of what happens to each string leaf. For architecture
rationale kept locally, see `history/` on a maintainer checkout.

## Native v10 request preparation

The native job resolver compiles the selected authored prompts and resolves
each profile, source/independent draft, context and glossary. For stages with
an active `{REQUEST_PREFIX}`, it also reads one complete native catalog and
verifies its owner, live dependency bindings and all required structural
addresses before request handling. Prefix lookups use this checked snapshot.
Read-only preparation rechecks inputs and guards before reporting success or
publishing the explicitly requested preview.
Each parser consumes the exact byte observation used for its input stamp.
Default resource presence is captured with selection, including absence.
Read-only preparation refuses changed stamps or a changed default selection.

For each eligible string, the native request builder separates boundary
whitespace, applies the selected mask policy and prepares reference original,
context, glossary and prefix values. Refine reference masking uses an
independent replacement map. The compiled template inserts these values
literally, and the selected provider's wire builder produces the actual JSON
body. Nothing automatically appends the input or adds block headings.

The prepared request includes its structural address, current unmasked input,
restoration data, effective content identity, context provenance and provider
payload. The native preview, identity and leaf transport components consume
that prepared body. The prepared catalog supplies inputs for a
request. Its lookup records no accepted answer and does not warm the cache.
Source, draft and request payload are stored as immutable material; consumers
receive detached JSON views. A compiled template must match its effective
stage and authored fields. Explicit preview publication pins the verified
physical destination directory and rechecks the inputs and output guard
before atomic replacement.
See the [native authoring grammar](prompts.md#native-v10-prompt-templates)
and [canonical request contract](contracts/requests.md).

## Native answer reuse

These v10 rules describe the development components and the accepted-state
contract. The released commands below still use their existing storage.

| Evidence | What it identifies |
| --- | --- |
| `stage_fingerprint` | Source tree and effective stage settings before leaf substitution |
| `request_key` | Stage, protocol, endpoint, effective provider body, unmasked input and content rules |
| `input_digest` | Full current stage input, including boundary whitespace |
| `output_digest` | Full restored answer |

The provider still receives an explicitly configured Ollama `keep_alive`.
It controls model residency and is excluded from the key. Validation
settings are excluded from both the request key and the stage fingerprint.

For example, a four-character answer to a two-character input passes
with a length ratio of 2 and zero extra characters. Lowering the ratio
to 1 makes that answer ineligible. It stays in history. Restoring the
ratio to 2 allows reuse if the record remains compatible, unexpired,
unrevoked and unreplaced. Another profile may accept it throughout.

Resume checks the full key and current policy for each candidate. For
accepted work it also checks the typed file and leaf address, stage,
input evidence and digest of the restored value. A rejected candidate
consumes no HTTP attempt. Search continues until a hit or exhaustion.
Each hit counts once as resume, cache hit or deduplication. Only a
completed model call updates the consecutive-failure streak. The call
that trips the breaker keeps its failure reason. Further calls are
stopped. Native [transport diagnostics](contracts/reports.md#safe-diagnostics)
omit URLs, provider bodies, prompts and exception text even in debug mode.

Dependent refine requires an eligible transform at the same address in
the current snapshot and the exact draft used for the request. Recheck
the transform even when selecting refine alone. A missing dependency
blocks the leaf. An explicit frozen draft has separate provenance and
does not require transform. Offline final export reads only accepted
work. It falls back to the eligible transform or the original as
applicable. A frozen draft is never a fallback. A fallback does not
complete a missing stage.

Under the [review contract](contracts/state.md#review), a historical
record can appear in review even if it fails today's final export checks.
A correction applies to every matching accepted record in the work.
Warnings identify the affected recipient and allow the edit. A single
rejection, even outside the export selection, blocks the entire import
and its preview. Undo restores history. Reuse checks the restored text
again.

## Leaf processing (order)

`publish` has a separate path from this inference walk: it reads one accepted
SQLite snapshot under the target/result-root locks and reconstructs `final/`.
Stage fingerprints and assembled full request keys prove each local accepted
answer. Current source, profile, glossary, context and verification input must
match; changed inputs fail rather than becoming silent fallbacks. Frozen-draft
provenance is independent of translation. Stage views, sidecars and cache are
never authority. Missing/invalidated rows stay missing, including when another
leaf has a canonical answer for the same key. Ordinary content skips remain
separate from missing required answers and blocked verification. Saved answers
follow the current nesting checks. Publication never creates accepted rows,
changes revisions/generations/stale flags, consumes undo, warms caches, records
token attempts, starts heartbeat or invokes the breaker. See the
[CLI and publication report](cli.md#publish-accepted-results).

1. Blank / whitespace-only → return as-is.
2. Content rule: peel boundaries for an eligibility view, replace each
   protected match with one space, and search `required_content_pattern`.
   No match → return as-is; no cache lookup or LLM round-trip. Defaults
   require a Unicode letter outside formatting. See [content.md](content.md)
   for the contract and regex recipes, including numeric/date processing.
3. Peel leading/trailing whitespace from the leaf (restore after accept).
4. Build glossary snippet (on verify: match terms in the **original**).
5. Key-context hints from the loaded `context.toml` (empty when no catalog is found).
6. Assemble enhanced prompt ([prompts.md](prompts.md)). When `{RESOURCE_KEY}`
   is present it is filled before both the API call and the cache hash.
   When it is absent the path is not inserted.
7. Full cache key + component fingerprints (on the **full** leaf, including
   outer whitespace). The hashed user prompt is the effective request. A
   substituted `{RESOURCE_KEY}` is part of that string; a path that was
   never substituted is not.
8. With `--continue`, progress-database lookup on the full key; then
   persistent cache lookup and in-run dedup (translation only) on the same key.
9. Mask formatting tags on the peeled core → call translate/verify → unmask.
10. Transport/parse/truncation/refusal failures → degrade to original; not
    cached; circuit breaker counts a failure.
11. If `[validation].enabled`, content validator (vs peeled core); reject →
    degrade, no cache.
12. Accept → restore outer whitespace; record success; write cache / update
    dedup and journal a new or changed accepted leaf. An unchanged resume
    hit is not rewritten.

Invariant: glossary, hints, and cache key use the **unmasked** full source;
the model sees the masked peeled core; outer whitespace is owned by the
client (not trusted to the model or reply `strip()`); the cache stores the
**unmasked** result with whitespace restored.

## Cache and dedup

| Mechanism | Persistence | Key |
|---|---|---|
| Disk cache | `{cache_dir}/translation_cache.json` / `verification_cache.json` | Hash of full request |
| Glossary regex cache | Memory | Term + boundary mode |
| Dedup index | Memory, this run | Same as disk cache key |

Full-request identity (see `CACHE_KEY_VERSION` / `CACHE_SAMPLING_IDENTITY_FIELDS`
in `llm_conductor/constants.py`) includes the operation type, API URL, model name,
system prompt, assembled user prompt (hints/glossary/original, and
`{RESOURCE_KEY}` when that marker is used), leaf value,
the active profile's allowed writing systems, both content-rule expressions,
and generation-affecting sampling that is actually sent. For OpenAI-compatible
APIs the cache and HTTP body share one sampling serializer: unsupported
`top_k`, `repeat_penalty`, and `num_ctx` and an empty `stop` list are absent.
The reply limit uses its actual field name, `max_tokens` or
`max_completion_tokens`, so switching that name misses the cache. When
`num_predict` is omitted, neither its stored value nor the selector affects
identity. Explicit omissions override configured values and defaults.
Stop sequence order is preserved. `keep_alive` is not generation-affecting.

OpenAI sampling identity uses the `openai-sampling-v1` namespace. Older
OpenAI cache entries used logical fields and cannot safely distinguish the
reply-limit selector; they are not reused and are rebuilt on demand. No
manual cache cleanup is needed. Ollama keeps its compatible logical-field
identity (`temperature`, `top_p`, `top_k`, `repeat_penalty`,
`frequency_penalty`, `presence_penalty`, `num_predict`, `num_ctx`, `stop`),
minus explicit omissions. `max_tokens_param` is an OpenAI selector and is
neither an Ollama option nor part of its cache identity. `CACHE_KEY_VERSION`
is unchanged, so compatible Ollama entries remain available.
Requests that substitute `{RESOURCE_KEY}` also include a versioned namespace
and the substituted value, including an empty string. This isolates them from
legacy entries hashed with the marker removed. Requests without the marker
keep their key format, subject to the OpenAI sampling migration above.

`--no-cache` / `[cache].enabled = false`: no disk read/write; in-memory dedup
still runs. Cache dir may still be created for `progress_state.json`.

Rejected validator replies are **never** cached. A warm-cache rerun that only
pays residual misses (new strings or past rejects) can trip exit code `5`
even after a previous full run exited `0`. Fix prompts/model or use
`--no-cache` to remeasure.

## File writes

Outputs, cache snapshots, sidecars and emergency fallback copies are written
to a temporary file in the destination directory, flushed, closed and
replaced with `os.replace`. Durable writes are the default: the temporary
file is synchronized before replacement; on Linux the parent directory is
also synchronized afterward. Windows and other platforms synchronize file
contents without this additional Linux directory step. These guarantees
depend on the underlying filesystem and storage.

A timed-out IO worker cannot later replace the destination with its old
temporary file. If replacement has already started, the call waits for
that commit boundary before returning or raising the timeout. Consequently
the configured IO timeout is not a hard deadline for an in-progress atomic
replacement or its directory synchronization.

If Linux directory synchronization fails after replacement, the new file
already exists but its persistence after a system crash is unconfirmed.
The error reports that distinction; the write is not retried as an ordinary
replacement failure and no emergency fallback is attempted. Cache snapshot
ordering still records the replacement so an older snapshot cannot overwrite it.

Heartbeat `progress_state.json` keeps atomic replacement but skips storage
synchronization: losing its latest update after a system crash is acceptable.
One background writer takes a detached snapshot under the state lock and
serializes and writes it outside that lock. Frequent updates coalesce without
a queue of snapshots. Leaf processing updates memory without waiting for IO.
Start, accepted stop, file/run errors and final state request urgent publication;
ordinary file/stage changes wait for the next snapshot. The timer delay
(`[heartbeat].interval_sec`, default 5 seconds) starts after an attempt finishes;
zero keeps urgent events only. Slow IO can delay publication without accumulating
missed timer ticks. `updated_at` and `elapsed_sec` advance when a snapshot is
published. `last_progress_at` and `progress.leaves_done` advance
only when a leaf finishes. `activity` is `waiting_api` during the model call,
including retry backoff and preflight, and `processing` otherwise. A snapshot
whose `updated_at` moved while `last_progress_at` and `leaves_done` did not
is a live process, not new completed work. `stop` is `null` until a stop is
accepted, then `{accepted, signal, wait}`. `wait` is `current_response`
while the current HTTP attempt is still allowed to finish, `repeated_stop`
after a second signal abandons that wait, or `checkpoint` when no request
is in flight. `activity` alone does not mean a stop was accepted.
`schema_version` remains 1. Finalization rechecks stop after terminal IO
and corrects the snapshot if necessary. After finalization finishes the
file stops changing and keeps the `stop` object.
Cache and translation/verification outputs retain durable writes. Large-file
warnings and debug sizes use the flushed temporary file's actual byte count
after a successful write, without a second JSON serialization.

## Reply validation

When enabled, checks (first failure wins) include: literal protected newlines
in the masked reply; marker mismatches; fabricated protected fragments;
optional paired-tag nesting; abnormal length; foreign scripts
outside `allowed_scripts` / source / glossary (Latin may warn or reject per
`latin_text_policy`). Soft Latin warnings do not reject.

A `tag_marker_mismatch` rejection logs structured `missing` / `duplicated` /
`extra` marker lists. Set `[validation].save_rejected_replies = true` to also
write each full masked reply under `[logging].dir/rejected/<operation>/` with
a unique filename (source file, leaf `report_key` digest, usage attempt id,
and a nanosecond stamp) plus a matching `.meta.json` attribution sidecar.
Human-readable filename labels are shortened by UTF-8 byte length to fit
filesystem limits; the metadata retains the complete file and leaf identities.
Diagnostic write failures are logged and never interrupt leaf fallback.

### Paired-tag validation

With `[validation].check_tag_nesting = true`, the validator checks the actual
stage input before checking a restored answer. If that input already
has crossed or unbalanced supported tags, the log reports
`tag_nesting_skipped` for that leaf. The other reply checks still run.
Otherwise broken nesting produces `invalid_tag_nesting` with the first
problem and its character position in the peeled text, and uses the regular
rejection and fallback path. The check covers tag structure. Highlighted
words and the order of complete fragments can vary with the translation.

Enabling the setting or editing `void_tags` keeps existing cache keys and
progress fingerprints. On reuse, the current nesting policy checks restored
answers from progress, canonical imports, the response cache, and deduplication.
A bad stored candidate is skipped and the lookup tries the next source.
An unusable cached answer counts as a miss in cache statistics. Only reused
answers count as cache or resume hits in the usage ledger.
`--dry-run --continue` reports unusable progress candidates without writing
to progress or cache. Review import applies the same check to edited answers.

## Resilience

- **Per-leaf degradation:** network/parse/truncation/refusal never abort the
  whole tree; the original string is kept. The outcome is recorded as
  `degraded` from the request/validation result — never inferred from
  `result == source` (names and ids may legally stay identical).
- **Verify gates** (standalone `--stage verify` with a loaded leaves sidecar,
  and same-run verify after translate). Decisions come from stage outcomes /
  hashes — never from `value == original`:
  - `translation_degraded` → `verify_skipped` (no editor call on the English
    fallback).
  - no translation stage record for a leaf after loading translation history
    for its file →
    `verify_skipped` with reason `translation_missing` (e.g. leaf never
    reached after a circuit-breaker abort). Keeps the current tree value.
    A sidecar loaded for one file must not gate later draft entries in the
    same manifest.
  - translation `source_hash` present and unequal to the hash of the current
    original leaf → `degraded` with `error_kind=source_stale`; restore the
    current original (no editor call). With `fail_on_any_error` enabled,
    this yields exit `5`. The request and file failure ratios exclude it.
    The check runs before the blank / format-only skip, so `final/` gets
    the current original even when the old draft is blank or placeholder-only.
  - Verify-only from `translated/`: JSON structure (keys, types, array lengths)
    must match the current original before any editor call or `final/` write.
    Text-only leaf changes at the same path stay on the `source_stale` path.
  - Schema v1 sidecars (dotted leaf keys) are rejected; re-run `translate` to
    regenerate schema v2. A missing sidecar or a legacy verification-only
    sidecar still allows verify without translation gates.
  - Frozen `draft` verify uses the draft marker/structure preflight and leaves
    any translation sidecar in place.
  Status is persisted under `result/<target>/leaves/<relative>` so a later
  verify still sees prior translation outcomes. Verify without translation
  history records outcomes in `run_report.json`.
- **Circuit breaker:** `[resilience].max_consecutive_failures` stops further
  leaves for that stage and then writes the partial traverse tree; exit `6`.
  Accepted rows for leaves the walk did not visit stay in the progress
  database. The next `--continue` reads the database, not that partial file.
- **Failure ratio:** after the run, request and file failure ratios vs
  `max_failure_ratio` → exit `5` if exceeded.
- **`fail_on_any_error`:** when `[resilience].fail_on_any_error = true`, any
  degraded leaf forces exit `5` even if the ratio stays under threshold
  (default `false`).
- **Shutdown:** SIGINT and SIGTERM use the same ladder. The first signal
  is acknowledged immediately on stdout. An HTTP attempt starts when its
  worker passes admission, serialized with the stop request. Stop before
  admission prevents the POST; stop after admission lets that current
  attempt finish or hit its existing network timeout. This applies to
  preflight and both processing stages. Replies take normal parsing and
  content checks: accepted answers follow the current cache/progress rules;
  rejected or failed answers are not done. No retry, later leaf, stage or
  manifest file starts. Retry backoff ends on the next stop poll.
  A second signal abandons HTTP waiting. An admitted attempt whose wait
  was abandoned remains in `usage.json` as `failed`, with
  `failure_kind: interrupted`, `usage_unknown: true` and unknown token
  counts. Refused admission is not an attempt. Abandoning the client wait
  does not cancel provider-side generation or billing.
  Accepted progress is flushed after persistence locks unwind. The current
  file's sidecar is saved after a successful graceful checkpoint; a failed
  commit does not publish new sidecar statuses. Cache,
  reports and preview are finalized once, then heartbeat ends as
  `interrupted` with exit `130`, even after an unsuccessful preflight. A
  first signal during normal final writes lets them finish and changes the
  exit to `130`; a repeated signal during finalization skips remaining
  saves. Forced exit can leave reports or the terminal heartbeat incomplete;
  it does not start another terminal heartbeat write or wait for the writer
  lock/thread. An atomic write already in progress may finish.
  Already committed state stays. The handler performs no storage,
  cache, report or heartbeat IO. Stdout and heartbeat describe the wait;
  the log names the stopped file, stage and finished-leaf count, excluding
  an abandoned leaf.
  Migration, snapshot and `VACUUM` are not model waits: the SQLite call
  returns, a committed transaction stays, and an open transaction rolls
  back if the stack unwinds. `export` / `import` abort on the first signal.
  Resume requires `--continue` on the next run.
  SIGKILL on POSIX, or forced process termination on Windows, cannot run
  finalization: only committed progress and completed file writes remain.
  In-memory changes can be lost and heartbeat can retain a stale `running`
  status; monitors must also check its update time.
- **Stage progress:** orthogonal to the LLM cache. Accepted leaves are
  identified by file, stage, and structural leaf path, so identical request
  keys can retain different stochastic answers. `--continue` requires a
  matching operation and file-level profile/source fingerprint, then checks
  each full request key. Verification fingerprints the original source.
  Context/glossary changes are checked per leaf. The opening `--continue`
  line reports how many candidate leaves were loaded. Confirmed reuse is
  counted only in the final stage summary. Missing local progress starts
  fresh unless a canonical imported answer matches the full request key;
  rejected/degraded leaves are never done. Unvisited prior rows
  survive repeated interruption as candidates whose keys must still match.
  The [save cadence](configuration.md#resume) counts changes rather than
  unchanged hits. A failed periodic commit rolls back and retains the dirty
  buffer for retry without degrading accepted replies. A failed final
  commit fails the file. Stage JSON is published after a successful commit,
  at stage end and on graceful interruption.
  With caching enabled, matching resume hits populate that stage's cache
  with normal request metadata and participate in cache auto-save. They do
  not fill in-run dedup and remain non-API `resume` events, without token
  attempts or cache-hit counts. `--no-cache` and `[cache].enabled = false`
  prohibit cache population.
  On `--continue`, one imported answer per full cache key is accepted as
  resume before the cache is read and before the model is called, including
  a leaf that is not in the database yet. When the cache is enabled, that
  value is written with the usual fingerprints and value index; a later
  resume hit does not replace it with a different string. A failed cache
  write leaves the database as committed. The next `--continue` tries the
  cache write again. The two stores are not one atomic commit.

## Progress database

`progress.sqlite` is an implementation layout, not a stable interchange
format. One `{result}/progress.sqlite` is owned by the utility and defines
one work. The result lock protects the entire run, including `result2target`;
within it, storage uses short transactions and verifies the header identity
before each batch. No transaction spans an HTTP request.

`PRAGMA user_version` is **2**. Writable opens migrate v1 and compatible v0
databases after validating their required columns and saving a consistent
`progress.sqlite.pre-migration` backup. The backup is distinct from the
fresh-run `.previous` snapshot. Backup failure prevents migration; DDL, data
transfer, and the version change commit in one transaction. Existing answers
are retained and no undo journal is invented for earlier imports. Preview
reads supported old schemas without migrating them. Older executables that
support only v1 reject v2; automatic downgrade is unavailable. Read-only and
writable opens validate the required tables and columns. Schema/read failures return exit
`2` for processing, audit, export and import without replacing accepted rows.
Opening a database runs `PRAGMA quick_check` (it does not compare index
contents with tables). Writers set `foreign_keys=ON`, journal mode DELETE,
`synchronous=FULL`, and a 5 second busy timeout. WAL is not used.

| Table | Role |
|---|---|
| `meta` | `legacy_migrated=1` after a successful pilot import. A `schema` key is written when the file is created and is not read |
| `file_stage` | One row per `(relative_path, stage)`: operation, run fingerprint, source digest, component digests |
| `leaf` | One accepted value per `(relative_path, stage, leaf_path)`: full `cache_key`, value, `revision`, `origin`, input digest, component fingerprints |

`origin` is `model`, `cache`, `dedup`, `resume`, `legacy`, or `import`.
`revision` starts at 1 and increases when that leaf path stores a new value.
An unchanged resume hit keeps both. A pilot import stores `origin=legacy`,
`revision=1`, and empty leaf digests. A later `--continue` whose file
fingerprint still matches fills empty `source_digest` and `components_json`
on that header. A matching accepted leaf fills missing `input_digest` and
component fingerprints once, preserving its value, revision, and origin.
Subsequent unchanged hits do not rewrite it. The `leaf_cache_key` index
is stored for later audit; resume reads by the primary key.

### Read-only resume audit

`run --dry-run --continue` reads accepted progress without opening a writable
connection, migrating a pilot index, or calling the model. When
`progress.sqlite` exists, that file is the only source; an unimported
`resume/` index is reported and not mixed in. When the database is absent, a
pilot index is parsed in memory and is not retired. Audit and migration both
reject indexes whose declared file/stage disagrees with their location.
Candidates and canonical imported answers are read from one snapshot of the
whole result root. The audit uses the same canonical-answer precedence as
processing; it does not seed or read the response cache. See
[CLI audit counts and exit codes](cli.md) for the counter definitions.
A fingerprint mismatch
names the changed component groups when `components_json` is present. Empty
or missing component digests say that the precise cause is unavailable.
Verification for `stage=all` is counted only where the translation result is
already known: a confirmed translation supplies its accepted answer, and a
content skip keeps the original string. Any other verification leaf is
undetermined and is not hashed. A stored path the current walk does not visit
stays in the loaded count and is not a resume miss.

### Review package

`export` writes `schema_version` 2, `kind` `llm-conductor.review`, and one
record per selected accepted `translated` or `redacted` leaf. Identity fields are
`relative_path`, `stage`, `leaf_path` (a JSON array of segments, the same
compact form as the database), `cache_key`, `revision`, `input_digest`,
`run_fingerprint`, `source`, `reference`, and `baseline`. Only `answer` is
edited. Unknown fields or a wrong version reject the whole package.

Canonicality is one accepted answer per full `cache_key` inside the current
result root. The same source text under another key, or the same key in
another result root, is a different answer. An unchanged record
(`answer == baseline`) is skipped without a current-identity check, including
after an ordinary run has replaced that row with a new revision. A changed
answer whose `revision` or `baseline` no longer matches the row rejects the
package. Two different answers for one key reject it. A leaf omitted from
the package is not deleted.

A real edit must still belong to this target. The file fingerprint, the
leaf digest, and the recomputed full cache key (hints, glossary,
`{RESOURCE_KEY}`, sampling, content identity) must match the record. The
recovered request text and original reference must equal the immutable
`source` and `reference` fields. The answer passes reply validation after
exact protected values are masked with a new collision-free marker map.
Their order may change; values and occurrence counts must stay intact.
Source anchors/lookarounds select those values only on input, so translated
surroundings may change. Missing, extra, or ambiguously overlapping literal
occurrences reject the package. Protected-fragment checks apply even when
the optional reply sanity checks are disabled. Rows
with an empty `input_digest` can be exported; editing one is rejected until
a matching `--continue` stores the digest. Relative file identities allow
dotfiles; roots, drive prefixes, and `.`/`..` components are forbidden.

Import validation and cache population strictly recover compatible inputs.
Translation uses the original leaf. Verification uses an explicit
manifest draft; otherwise accepted translation leaves overlay `translated/`.
If no translation row exists, the view supplies the input. A present input
digest must match this effective text; a stale view cannot override a newer
accepted translation. Cache population skips incompatible inputs with a
warning instead of indexing changed text under an old request key.

Unfiltered export includes the whole committed work, even files outside the
selected target. File and stage selectors reduce the records serialized from
that snapshot. Export resolves request text for selected records using the full
snapshot for accepted translation overlays. The package uses the same schema
for any subset, including an empty one. All committed source paths are resolved
safely relative to the target directory and protected against package overwrite.
Unknown drafts/profiles
are not guessed. Export leaves unavailable or digest-mismatched request text
as `source: null` and an unavailable original reference as `reference: null`,
with a warning, preserving the record's identity and accepted answer. An old
verification candidate can therefore remain in progress after a fresh
translation without blocking review of the new translation. Import ignores
unchanged records as usual; editing a null-source record or a file outside
the selected target rejects the entire package. Restore its inputs and export
under the appropriate target before editing it. No schema migration is needed.

Import plans every changed leaf of that cache key, sets `origin=import`,
and increments `revision` only where the stored value changes. A leaf that
already stores the canonical value keeps its `revision` and `origin`.
Changing a translation deletes dependent `redacted` rows at the same file and
leaf path, including a sibling whose translation value actually changed.
Each accepted verification leaf records its actual input kind and digest:
accepted translation, mutable translated view, frozen draft, or unknown for
old progress. An explicitly recorded frozen draft is independent and is
retained; unknown input provenance is conservatively dependent. Cache and
resume answers acquire the provenance of their current input. A
verification edit does not invalidate translations. The plan is one SQLite
transaction. Import does not open the LLM cache. Stage views catch up on
the next `run --continue`. The [import preview](cli.md#import-preview-and-undo)
reports this same plan from a read-only snapshot, including effects on accepted
rows outside the exported subset. Standalone `--stage verify --continue` overlays
accepted translation leaves from progress onto the `translated/` tree so
imported translations are proofread without waiting for that view to be
republished. The same reader supplies resume audit and processing with
translation provenance: matching committed input digests override stale
sidecar gates, absent accepted translations are skipped, and mismatched
digests follow `source_stale`. Legacy rows without leaf digests require a
matching file source digest or matching sidecar source/output hashes;
otherwise verification skips them with a warning. Explicit drafts retain precedence. Without a draft,
`--stage verify` without `--continue` reads the view file only.

A fresh run replaces only the file/stage pairs it enters. Before the first
replacement of existing rows in a process, SQLite backup produces an atomic
`progress.sqlite.previous` snapshot. Later replacements keep that same
snapshot. To restore it, stop every process using the root and replace
`progress.sqlite` with the snapshot. No database editor or separate
`sqlite3` executable is required.

On `--continue`, valid pilot indexes under `resume/<stage>/` are imported
in one transaction. Only after commit is the directory moved to
`resume.retired/<utc>/`. Invalid or conflicting indexes roll back the whole
import and stay in place. If retirement is interrupted after commit, a
marker prevents re-import on restart. A fresh run retires pilot indexes
without importing them.

A corrupt, unsupported, or remote database fails the run with exit `2` and
is not replaced with an empty one. Writable opens preserve corrupt files as
`progress.sqlite.corrupt-<utc>` when possible; read-only dry runs never copy
or change them. A failed pre-replacement snapshot also exits `2`, preserving
the live rows. Accepted rows already committed earlier in that run remain
available, and the cache and run report are saved.

At most three corrupt copies and three retired pilot directories are kept;
cleanup happens after a new copy or retirement succeeds. After a finished
run, compaction is attempted when free pages reach both 1000 pages and a
quarter of the file. Failed compaction keeps accepted rows. `--dry-run`
does not create, migrate, snapshot, compact, or replace progress.

UNC paths and Windows drives reported as remote are refused. Other
platforms do not detect NFS or SMB mounts; place the active database on a
local disk.

## Reports

After a run, the result root also gets:

| File | Contents |
|---|---|
| `run_report.json` | Per-leaf stage status (`ok` / `cache_hit` / `dedup` / `degraded` / `verify_skipped` / …), hashes, aggregates |
| `usage.json` | Token attempts by provider/model/stage (retries included); outcomes `success` / `rejected` / `failed`; preflight separate; cache/dedup/resume non-API counts; unknown usage marked |
| `leaves/<relative>` | Per-file sidecar used for verify gates across stage splits (`<relative>` is the same path as under `translated/` / `final/`) |

Resume hits have stage status `ok` in `run_report.json`; their separate
non-API count is `non_api.<operation>.resume` in `usage.json`.

Leaf identities in `run_report.json` / sidecars (schema version **2**) are
compact JSON arrays of `KeyPath` segments (e.g. `["a.b"]` vs `["a","b"]`),
so a literal dotted key cannot collide with a nested path. Logs still show
the human dotted form.

New sidecars include `translation_started`, a boolean recording translation
provenance even when a graceful stop happened before the first leaf. An
empty translation sidecar then keeps untranslated leaves out of verification.
Verification-only sidecars leave it false. Older sidecars without this field
retain the existing translation-record detection; the schema version is unchanged.

**File identities** (the `files` map keys in `run_report.json`, and
`relative_path` in each leaves sidecar) are target-relative paths with
**POSIX separators** (`/`), even on Windows. Example: a manifest entry
`original = "input/route-separate.json"` always serializes as
`input/route-separate.json`, never `input\\route-separate.json`. Physical
result paths under `translated/` / `redacted/` / `final/` / `leaves/` still
use the host OS layout. Schema version stays **2**; older native-separator
file keys are accepted on read (normalized to `/`) so records are not
dropped — consumers of archived Windows reports should apply the same
`\\` → `/` mapping when matching keys.

Aggregate units in `run_report.json`:

| Field | Counts |
|---|---|
| `skipped` | Content/blank stage records (a leaf can contribute once per stage) |
| `verify_skipped` | Verification skipped (`translation_degraded` or `translation_missing`) |
| `api_calls` | Leaf stage outcomes with status `ok` or `degraded` — **not** HTTP attempts |
| `usage.json` attempts | Every HTTP try including retries, plus a separate preflight bucket |

The final log banner includes explicit `untranslated` / `degraded` /
`verify_skipped` counts.

## Metrics

API metrics count every completed leaf call; failures break down by kind;
validator rejections are counted separately. A retry is not another leaf
call. `usage.json` additionally counts every HTTP attempt (including retries)
and preflight probes; a reply rejected by content validation keeps its token
totals but is marked `rejected` via the attempt id (safe if leaves later run
concurrently). The stage usage summary reports resume, cache hits, dedup, and
HTTP attempts from that ledger for translation and verification separately.
Preflight stays in its own bucket. Resume adds no tokens and is not a cache
hit. Leaf-call timing and the failure-ratio threshold stay on the leaf-call
counts. Token banners and stage summaries are English. Clean log-file retention depends on
`[logging].level` (see schema / `init` comments).

### Profile identity transition

Current leaf and resume identities use cache-key version 6, without a mode
component. The operation still separates translation and verification. Only the
active transport table contributes effective sampling. Profile names and paths
are not request-key ingredients. See [the upgrade contract](configuration.md#upgrading-from-114)
for explicit migration of compatible accepted work and review-package changes.

Upgrade planning uses the same leaf request assembler and provider payload
builder as processing. It compares old/new payloads and endpoint, authorization,
content and boundary/masking semantics without submitting HTTP requests. Profile
settings and actual leaf coverage are reported separately from accepted-state
key validation. Coverage aggregates retain no leaf text or payload and are
bounded by selected work/file/profile/stage groups. Accepted and selected scopes
are separate, so proving an accepted row and checking its selected source does
not imply two future calls. Missing future verification input is explicitly
unchecked; missing evidence for an existing accepted row blocks publication.
Profile-only selection cannot claim actual leaf-request coverage. See
[the preview report](cli.md#explicit-upgrade) for statuses and recovery behavior.

The explicit migrator reconstructs v5 requests using the pinned 1.1.4 defaults
and verifies the stored full leaf keys and file fingerprints before constructing
v6 identities. Both stages use the same request assembly as normal processing.
Every accepted file in a selected work must have a recoverable source/profile
binding. Equal strings and diagnostic component hashes are insufficient.

SQL conversion runs on a private copy of a consistent SQLite backup. It retains
accepted values, provenance, input dependencies, revision high-water marks and
stale-view bookkeeping. Changed keys raise revisions through existing triggers;
changed stage identities raise generations. The old last-import journal resets,
but persistent cache obligations remain independent of it. Backups are retained
outside the ordinary progress-snapshot rotation. Output views are published by
the next normal continue, without inference for compatible accepted leaves.

Distinct legacy keys may collapse after removal of mode. Equal effective
requests and compatible answers permit a shared new key while preserving
separate leaf rows. Conflicting accepted/cached values reject the selected
operation. Existing different model answers within a single old key group stay
separate; imported canonical-answer precedence remains unchanged. Frozen-draft
verification retains its external dependency, and invalidated verification
rows are never reconstructed from historical undo or cache state.
