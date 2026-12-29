# Accepted state, cache and review, version 10

## Authoritative work

The work directory is owned by a native `work_owner` document
(`.llmc.owner`). Its job path and work path are canonical absolute
filesystem paths: resolve actual paths/aliases and apply the host's
case normalization. Derive owner_digest as specified in
[Requests](requests.md). It distinguishes works even when they use the
same input and profile. Each writable work's SQLite owner row matches
that digest. Locks use canonical physical path identity and ensure
cooperating commands do not concurrently claim, mutate or migrate the
same work. Protect catalog, source, draft and other selected inputs.

[progress-v10.sql](progress-v10.sql) defines the SQLite schema. Check
user_version, meta version, owner, required tables/columns/triggers,
integrity and dependencies on the read path. Only a selected
transaction may install or change accepted records. The DB is local,
with foreign keys and durable per-transaction commits. Atomically
committed accepted rows are independent of their derived JSON views.
The store has no rows for skipped, blocked or degraded results.

The structural address is (relative_path, stage, key_path). key_path
is stored as C(array) decoded to text, using the canonical serialization
from [Requests](requests.md). Validate that each segment is a string
or nonnegative integer (not bool), and address the actual tree.
All digests have full native forms. The file_stage contains source
and stage fingerprints and the component map, whose keys are the
stage-material member names. Leaf input/output digests are computed
from unmasked strings; value is the restored accepted result.
Store the request diagnostic component map as fingerprints_json.

Input_kind and dependency fields establish provenance. Transform is
original and has null dependency_digest/draft_digest. Refine on an
eligible accepted transform is accepted_transform; its input digest
must match the actual accepted transform value at the same structural
address. Refine on an explicit protected draft is frozen_draft,
and draft_digest describes that entire validated draft tree.
The refine_dependency digest binds the actual input digest and
input kind, with draft_digest null or present as appropriate.
Always reconstruct and validate the actual stage input; a dependency
digest alone is not evidence that the underlying answer is eligible.
An identical eligible transform can preserve refine when all of the
refine inputs and its full request agree. A changed input triggers
normal reset/recheck. Legacy unknown or view-only provenance must be
resolved by migration proof before becoming a native accepted row.

Revision is monotonic across changes and deletions at a structural
address. Triggers preserve the durable high-water mark, including
after a deletion/recreation. Stage generation similarly increases
when a header is explicitly recreated. Stale-view records identify
derived outputs requiring rebuilding, independent of stored answers.
A native read never adopts a manually edited view or reconstructs
accepted state from old reports.

## Cache file and obligations

Each cache directory has one managed response_cache document per stage,
`transform_cache.json` or `refine_cache.json`. Its schema_version and
request_key_version are both 10, checked independently. The entries
object maps full request_key strings to value, timestamp (epoch UTC
seconds), fingerprints and nullable review_operation_id. Preserve
expiry and eviction policy, no-cache semantics, and canonical imported
answer precedence. There is no cache-level completeness claim.

A durable cache-write obligation registers the actual physical cache
file, directory, source/native operation, cache schema version (null
for an old unversioned root), request key version and complete key.
The registration's identity is
(operation_id, file_path, operation, request_key_version, request_key).
The operation_id is the originating review import. Directory and
file_path are canonical absolute host paths, and file_path must be
the expected file for the registered format/operation in directory.
The obligation includes confirmed, revoked, resolution and the
associated value_digest/revoked_value_digest when proved. Native
registrations record the full H(leaf_output,value) value digest
before attempting any cache write. Historical unknown value evidence
is retained as null rather than fabricated. A confirmed old
registration or a matching old operation marker is source ownership
evidence; apply the source-format cleanup semantics before any
conversion or reuse of that old answer. Unknown proof is not a cache hit.

Create a pending registration in the owning progress transaction before
an imported value is persisted to cache. Confirm only after the actual
write/ownership is established. Undo marks the appropriate obligations
revoked within the restoration transaction. Revoked_pending requires
cleanup before a cache is used again. The cache file remains untouched
when excluded; revocation survives undo reset, source migration and
disabled cache. Confirmed and revoked are independent (a previously
confirmed answer can be revoked). A registration that has a confirmed
old value and proved equivalent target key may contain a counterpart
address, using the exact new physical path and key. Counterparts only
record actual proved mappings; they do not prove a cache write occurred.
Any required write at a counterpart also has its own durable
registration. Deduplicate obligation identity; different keys or
different physical paths remain independent.

A native revoked registration retains its original value_digest and sets
revoked_value_digest to the same digest. The revoked_value_digest is null
while revoked is false. Old registrations can have unknown value digests.
The JSON `cache_address` definition specifies each item of counterparts_json.
Validate the actual path and format of each address, uniqueness and the
native revoked/value digest equality before storage or reconciliation.

For reconciliation, check known value/lineage and actual cache owner
under its lock. An unresolved, foreign or mismatched entry cannot
be accepted as the known imported answer. For native entries remove
only the matching revoked value/lineage; preserve a demonstrably
independently valid replacement. With legacy ownership evidence use
the frozen source cleanup rule on the old physical address.
If cleanup is required and cannot be established, retain the
obligation, report conflict or failure and block reuse of that
affected cache. Lock unavailable is exit 7, contract conflict 2,
mandatory cleanup write failure 8. Defer a known independently
addressed unavailable cache only according to the existing safe
policy; it cannot seed another cache in the meantime.

Resolution values: pending (unconfirmed write), confirmed (confirmed
nonrevoked write), revoked_pending (revocation requires reconciliation),
resolved (verified no further effect needed), conflict (needs proof
or intervention). Keep unresolved registrations independently of
review_journal. Retire a resolved registration only when no remaining
undo/late-source cleanup obligation requires it. A known revoked
source answer must be excluded from a late source-cache seed, even
when its old undo history and current cache are absent.

## Review

review_package is a transferable record document with no inferred
work completeness. A record specifies exact relative_path, typed
key_path, stage, request_key, stage_fingerprint, revision, full
input/output digests, input_text, reference original_text (null when
not applicable), input_kind, origin, baseline and answer. Only answer
is editable. Export includes compatible proven accepted rows within
valid selection. An empty subset is a valid records: [] document.
An invalid selector or invalid path does not replace an existing package.

Import checks actual edits against current profile, source/request
identity, precise input/dependencies, revision, baseline and current
validation before its single transaction. An unchanged exported
record cannot restore a more recent stored value. A conflict or
invalid edit refuses the selected import atomically. One canonical
answer per full request key propagates across all matching accepted
rows in the work, including rows outside export selection. Validate each
proposed answer under every recipient's current policy before writing.
A rejection at any recipient refuses the entire import and its preview.
A warning alone permits the edit. Different
answers for a common key are a conflict. Refine dependencies reset
only when their actual accepted transform input changes. Frozen
drafts remain independent.

The singleton review_journal stores the exact `review_undo_journal`
document defined in managed-v10.schema.json. It saves the last
successful nonempty import's before and expected records, affected
keys/addresses, stage generations, previous headers, stale views and
cache answers. Validate every current point/generation/revision and
expected state before restoration. An applicable undo restores
recorded answers/dependencies in one transaction, preserves revision
monotonicity and marks cache obligations revoked. A no-op import
does not replace prior undo. Subsequent use rechecks the restored
answer under the current policy.

review_import_preview is the same pure import planning result. It
has dry_run=true, exact direct/propagated edits, refine resets,
unchanged records and affected views plus counts, or a structured
error without a partial plan. Counts match distinct structural
identities and answer update count includes direct and propagated.
The preview file is published only on a valid plan. Run and review
dry-runs do not mutate progress, cache, logs, views, locks or normal
reports; an explicitly requested valid preview file is their only
permitted output write. Stdout JSON has no ordinary diagnostic text.

## Derived views and final export

Sidecars hold the latest known per-stage outcomes by address,
including nonaccepted outcomes; run_id records their actual provenance
or null for converted historical records. A historical accepted
record can have result_source=null when the released evidence does
not identify acquisition (the old ok status covered both model and
resume). A current-run record always has the ordinary accepted
result_source. They are never a source
of accepted rows or current-run counters. Transform/refine views
reflect accepted state and applicable result/fallback behavior.

Offline final export uses one consistent authoritative snapshot
and actual selected dependencies. It invokes no preflight, model,
credentials or cache. Prefer eligible accepted refine for selected
refine, otherwise eligible accepted transform when applicable,
otherwise the original. A frozen draft independently supplies refine
input; it is not itself an accepted fallback. Nonstring values and
keys retain the original structure. Distinguish skipped, missing,
blocked and unproved results and record actual output_origin.
An incomplete export may succeed (exit 0) while complete=false.
See [Reports](reports.md) for its receipt and diagnostic semantics.
