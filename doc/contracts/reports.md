# Machine documents, execution and effects, version 10

[managed-v10.schema.json](managed-v10.schema.json) defines the exact
document kinds, fields, nested object shapes, enum values, required
fields and nullability. It is the normative format for run_report,
usage_report, export_report, heartbeat, leaf_sidecar, request_preview
and review_import_preview, as well as native storage interchange.
All mandatory fields are present even when their specified value is
null, empty array/map, false or zero. A missing field differs from
an explicit null. Extra fields and unknown enum values are refused.

## Outcome, provenance and completeness

The recorded result status is accepted, skipped, blocked or degraded.
An accepted current-run record has result_source model, cache, dedup
or resume. A nonaccepted record has null result_source and origin;
its reason_code identifies the cause. Origin is persisted authorship
of an accepted answer (including manual import), independent of
current-run acquisition. A historical imported answer reused in a
new run has result_source resume, origin import. A warning-only
condition goes in warnings and does not constitute a rejected
answer. A fallback is not an accepted answer and does not establish
completeness. Historical sidecar records are never added to current-run
counts. Leaf reports do not count API calls.

Execution status is running/exit_code null, succeeded/0,
interrupted/130 or failed with one of the other nonzero codes.
Execution.stop_requested is independent and remains true even
when another cause has priority. The causes array retains every
known distinct reason for execution failure, including stop.
Its error_code identifies the operation/transport/storage failure,
reason_code identifies the concrete cause where applicable, message
is safe English diagnostic text and optional path/stage/leaf context
is represented by null when unknown. All codes are drawn from the
closed definitions in the managed schema. Reuse an existing code
for another occurrence of the same cause.

Result.complete is true only after a model-free completeness assessment
of the selected eligible leaves and actual compatible accepted state;
false when required results are known to be absent or unsuitable;
null if the check was not done or cannot be completed. Intentional
skips are allowed. Blocked leaves and known unfinished work are
incomplete. Depth exclusions are listed separately by structural
path. For independent frozen-draft refine no accepted transform is
required. Matching input/output text and an UNKNOWN string do not
establish acceptance or semantic quality.

Execution and completeness are independent. Failure tolerance can
allow a succeeded run with complete=false and degradation. Operational
failure can give failed and complete=true when accepted state was
complete but a mandatory output could not be written. Export may
succeed with complete=false and reports actual fallback provenance.
It does not reconstruct historical degradation events.

## Source machine field mappings

The public name mapping is fixed even for fields appearing in several
document families. Historical reports remain historical in their
original format. Use these mappings when converting an active sidecar
or interpreting old evidence for migration.

| Released field | Native field |
| --- | --- |
| target | job |
| result_root | work_dir |
| leaf_path / structural path | key_path |
| operation (preview) | stage |
| source (preview file) | relative_path |
| hints (preview) | context |
| source (review text) | input_text |
| reference (review text) | original_text |
| source_hash | input_digest |
| output_hash | output_digest |
| cache_key (public documents) | request_key |
| run_fingerprint (review) | stage_fingerprint |
| verification_resets | refine_resets |
| publication_id | export_id |
| provider (usage) | protocol |
| by_provider_model_stage | by_protocol_model_stage |
| prompt_tokens / completion_tokens | input_tokens / output_tokens |
| id / attempt (usage) | attempt_id / attempt_number |
| error_kind / failure_kind | error_code |
| reason (machine cause) | reason_code |
| aggregates | summary |

Old status values map as follows: ok to accepted (model or resume
where established), cache_hit to accepted/cache, dedup to accepted/dedup,
skipped to skipped, degraded to degraded, verify_skipped to blocked
with transform_missing or transform_degraded from the old reason.
For a historical converted record whose acquisition is unknown,
run_id and result_source can be null. In particular old ok did
not distinguish model and resume. Establish accepted origin and
identity from authoritative stored data and source proof.
An old accepted-looking sidecar without proved accepted work cannot
establish a native accepted result; retain the historical evidence
and report the actual missing or blocked state in the active view.
Old source_hash/output_hash of leaf reports use raw UTF-8 SHA-256;
the new domain digest requires the actual text. Nonaccepted records
may carry null digests when the actual material is unavailable.
Map translation_missing/translation_degraded to the corresponding
transform reason and old source_stale to source_changed, with
request_incompatible when an error code is applicable. Other known
transport or validation codes map to the specified closed code family.
Unknown old exception names are diagnosed safely using internal_error.

## Report families and counters

- run_report.json has run_id, job path/name/kind, work_dir, execution,
  result, summary and files in selected order. A file has relative_path,
  selected stages, completeness, current-run leaf records, excluded
  subtrees and actual output receipts. Count stage_results by stage and
  status; accepted_by_source separately by stage and result_source.
  Degraded_leaves counts distinct (relative_path,key_path) pairs with
  any degraded outcome in the current run. Counts do not include saved
  historical sidecars or intermediate candidate rejection events.
- usage_report.json shares run_id and execution with the run report.
  Each actual HTTP attempt has a unique attempt_id and positive
  attempt_number within its request/retry sequence, protocol, model,
  stage (including separate preflight), outcome, optional leaf context,
  request key and actual reported token counts. When usage is unknown
  record nullable token fields and usage_unknown; known zero is zero.
  Aggregate attempts and success/rejected/failed, unknown counts and
  sums of known input/output tokens by protocol/model/stage. Preflight
  aggregates remain separate. non_api counts accepted reused answers
  by stage/source with model=0, without incrementing HTTP attempts.
  Usage has no completeness claim.
- heartbeat.json in work_dir shares run_id, execution and job. It
  contains sequence, activity, last-progress time, elapsed time,
  counters, pending/done/failed files and stop information.
  Sequence is strictly increasing within a run. Before assessment
  result.complete=null. A confirmed terminal snapshot is never
  overwritten by an older/periodic snapshot of that run. Use the
  existing single background writer with coalescing, five-second
  default publication, urgent start/accepted-stop/error/terminal
  snapshots and no synchronous per-leaf write. With interval_seconds=0
  only urgent events publish. Updated_at is publication/liveness;
  last_progress_at changes with actual leaf progress.
- export_report.json has export_id, job/work_dir, execution and result,
  summary, selected file/stages/completeness, omissions/fallback
  records, output digest/origin and actual receipt. Summary counts
  output origins and known incomplete files. Successful incomplete
  export uses the documented fallback without changing accepted state.
- request_preview JSONL uses one kind/version per line with run_id,
  exact relative_path/key_path/stage, protocol, selected context
  metadata and actual prepared provider payload. Parent path is
  present as typed array for inherited instructions or null otherwise.
  Preliminary refine previews carry preliminary=true and null
  request_key because actual draft proof is unavailable; note explains
  this. A nonpreliminary preview has its full request identity.
- review_import_preview describes exact plan effects only and
  dry_run=true. A refused preview emits an error object with plan=null.
  Explicit machine output stays separate from ordinary diagnostics.
  Review files are not execution/completeness reports.
- rejected_reply_metadata is a managed diagnostic attribution document
  for the opt-in rejected response dump. It records run_id, relative_path
  (null if unavailable), typed key_path, key_path_display, stage,
  nullable attempt_id and the corresponding text dump's basename.
  Both files are best effort and historical diagnostics. Only the explicit
  opt-in diagnostic dump contains the masked rejected reply.

## Write and commit receipts

[Recovery examples](../migration.md#what-the-coordinator-protects) show when to
retain evidence after an uncertain write or failed cleanup.

One receipt belongs to a physical path and correlation operation_id.
Its action is create/replace/remove/move/unchanged/skip. Record before
and after raw-byte digests when established; absent or unavailable
material is null. The operation retains enough separate context
(action, effect and diagnostics) to distinguish absence from unknown
proof. effect is not_started, unchanged, replaced, removed or unknown.
written=true for confirmed installed content, false for a known
non-write (including a confirmed removal, recorded by effect), null
for unknown effect. For move use independent old removal and new
replacement receipts. durability distinguishes not_applicable,
confirmed, failed and unknown. Report replaced and written=true
even after a subsequent fsync fails; its durability failed and mandatory
write failure exit 8 remain visible. Attempting an output is not proof
that it was written.

| Action | Allowed effect |
| --- | --- |
| create, replace | not_started, replaced, unknown |
| remove | not_started, removed, unknown |
| move | not_started, replaced, removed, unknown for each physical action |
| unchanged | unchanged |
| skip | not_started |

For not_started or unchanged, durability is not_applicable. For replaced
or removed it is confirmed, failed or unknown. Unknown effect requires
unknown durability. Failed durability requires both error_code and
reason_code `durability_failed`. Unknown effect or durability requires
an explicit error and reason. A mandatory output with either of these
failures contributes exit 8, even when a higher-priority known cause
determines the overall exit. A known removal has after_digest=null.
An unchanged effect with established digests has identical before and
after bytes. Validate that equality in the consumer.

commit_receipt uses a separate operation_id, commit state
not_committed/committed/unknown and rollback state
not_required/restored/pending/unknown. A confirmed review import,
undo or migration commit is not rolled back because subsequent
logging, cache IO, stop or reporting fails. Unknown commit is never
reported as unchanged or rolled back unless restoration is verified.
Committed requires rollback=not_required; restored requires
commit=not_committed. Unknown commit records an explicit error and reason.

## Exit codes and finalization

| Code | Meaning |
| ---: | --- |
| 0 | Success |
| 1 | Unexpected internal error |
| 2 | Argument, input or contract error |
| 3 | Configuration error |
| 4 | Unavailable API/preflight |
| 5 | Failure ratio exceeded |
| 6 | Consecutive-failure breaker |
| 7 | Lock unavailable |
| 8 | Mandatory write failure |
| 130 | Interrupted |

Priority of known causes is **1 > 8 > 3 > 2 > 4 > 7 > 6 > 5 > 130 > 0**.
Preserve all known causes rather than replacing earlier failure with
the most recent exception. Stop is represented independently.

Mandatory effects include the selected command's accepted progress
commits, stage/final outputs, run/usage/export reports, review package,
configuration creation, migration backups/journal and an explicitly
requested preview file. The phase determines which outputs are due.
Dry-run and pre-ownership refusal do not create work reports.
Heartbeat, ordinary log writes and ordinary cache persistence remain
best effort when accepted progress is safely saved. Required revoked
cache cleanup before reuse is blocking; write failure 8, lock 7,
contract refusal 2.

Finalization stops new work, safely commits pending progress, publishes
applicable outputs with receipts, performs best-effort actions, writes
usage_report, then run_report with all currently known causes, and
finally terminal heartbeat best effort. Failure of one report does
not suppress safe attempts to write other required reports. A bounded
terminal snapshot correction after a newly known error can align a
previously published report; there is no indefinite rewrite loop.
On write failure a prior report or in-progress snapshot can remain;
actual exit and run/operation ID are authoritative.

Repeat stop during HTTP wait ends that wait and allows the normal
safe commit/finalization boundary. A repeated forced stop during
finalization can deliberately skip later work. Such a deliberate
skip does not itself produce exit 8. An already-started safe atomic
replacement may complete. Preserve confirmed effects and all known
exit causes.

## Safe diagnostics

All diagnostics, including trace/debug and error handling, use safe
English messages, stable codes, counts and paths (control characters
escaped). Do not expose credentials, credential-bearing endpoints or
headers, input/reply content, raw exception dumps or prepared prefixes
in ordinary output. Explicit requested request preview follows its
documented separate payload contract. Migration uses stdout for its
compact confirmed summary and stderr for progress/warnings/errors;
see [Migration](migration.md).
