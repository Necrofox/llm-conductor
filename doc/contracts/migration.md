# Migration, protected operations and recovery, version 10

The only supported source releases are the specifically frozen 1.1.4
and 1.1.5. Interpret an unversioned source with the released schema,
defaults, profile/query layout and identity algorithms. Ambiguous
source versions require explicit --source-version 1.1.4 or 1.1.5;
this selects meaning and does not provide missing provenance.
The fixed route for 1.1.4 is 1.1.4 → 1.1.5 → 1.2.0 in one
selected operation, with intermediate configuration prepared in memory.

Migrate without --job converts selected configuration and dependencies
only; accumulated work is not selected/checked. Repeat --job to select
multiple distinct works. A selected work_dir is converted as a whole,
with proved file/profile/source bindings for every accepted record.
Mixed native/source inputs require explicit compatible identities.
Independent unselected works and external scripts remain untouched.

For operator actions, see [protected migration and recovery](../migration.md).

## Proof before mutation

Plan/proof is read-only and offline: resolve selected configuration,
source and manifests, verify old owner and actual effective profile
bindings, recover original/dependent inputs, reconstruct released
requests and full old keys, compare exact prepared target requests and
effective behavior, apply the current target candidate validation.
Only after proof produce new SHA-256 identities from the actual
verified material. Do not convert digests by hashing old MD5 values.
With canonical imported corrections retain accepted provenance,
and verify actual refine dependencies. Missing original, stage input,
old identity, source binding or incompatible/invalid candidate prevents
the selected accepted-state conversion. Distinct answers collapsing
to one native key are a conflict; no arbitrary choice of answer.
Unknown future refine input is reported not checked; never generate
an input during migration to claim proof. Preserve source evidence.

Prefer an exact ordinary authored template if independently proved.
Where a selected finite set requires a prepared prefix, derive its
literal prefix from source request evidence and validate the native
catalog binding. Independently prove prefix independence of future
refine TEXT when original is fixed. Missing/stale/corrupt catalog
inputs remain explicit contract errors.

The artifact inventory specifies selected create/replace/move/archive/
unchanged actions. Compare existing independent destinations with
the exact prepared result and ownership; equivalent already-current
files remain byte-stable, conflicts refuse the selected operation.
Actual late migration uses retained immutable source documents and
explicit source bindings from the prior operation. It does not infer
source configuration from the currently active profile.

## Operations, transaction boundaries and receipts

Prepare every required backup and target payload and validate all
selected preconditions before installation. Acquire coordinator/work/
cache/artifact locks in deterministic canonical-path order and recheck
ownership, permission and input/destination fingerprints under those
locks. Reject path escapes, aliases/protected-input overlap, foreign
guards and conflicting ownership. Include all old and new selected
physical addresses, even destinations initially absent.

The planner supplies work and cache lock paths for both locations, even
when a directory has no selected writes. The coordinator adds the operation
root and affected parent locks, existing input files and manifest files.
A missing destination is bound to the nearest existing directory's identity
and access. Only directories exclusively created by the coordinator may
extend that proof. Read-only sources, drafts, glossaries, historical
progress copies and internal control files cannot become write targets.

Hold directory locks through cleanup. An existing mutable manifest is
locked until its durable guard is verified. Then release its file handle
before the atomic swap, which Windows can otherwise deny. Writers check
the guard after obtaining the file lock. Recovery uses the recorded lock
set and the same handoff. It never creates a missing manifest to lock it.

Allocate one operation_id for journal, receipts and cross-references.
For each action record immutable artifact_id, exact old_path/new_path,
artifact_kind, owner_digest when applicable, before/after raw-byte
digests (null is absence), needed backup/prepared references,
original/installed access metadata and actual receipt. Action move is
an explicit create or replace of new_path and a removal of old_path;
both physical effects have independent artifact records and receipts.
Use unchanged only for verified unchanged contents and ownership.
Archive-only records retain source evidence without claiming an
active-file replacement. No cross-file atomicity is claimed.

Securely create protected prepared artifacts and transaction-consistent
SQLite backups. Verify their bytes and SQLite integrity. Durably record
the journal and guards before applying selected replacements. Every
individual replacement is atomic; the set is recoverable using its
verified copies and guards. Record known effects and terminal state
at the safe storage boundary. For a known replacement followed by
failed fsync, receipt.written is true and error_code is durability_failed
with exit 8. An unknown replace/commit effect is represented as unknown.
See [Reports](reports.md) for all shared receipt fields.

The journal is authoritative for the operation's confirmed state.
After a confirmed committed journal, later stop, cleanup or reporting
errors do not undo its accepted replacements. On ordinary interruption
or precommit failure attempt verified restoration, retain original
error priority and record actual rollbacks. Repeated forced stop may
leave pending recovery. A process reporting success without confirmed
effects is not sufficient recovery evidence.

## Journal and archive layout

```text
.conductor-migrations/<operation_id>/
    journal.json
    source/
        <archive_id>...
    recovery/
        <archive_id>...
```

The managed migration_journal contains operation_id, state,
commit_receipt, source_bindings, archives, artifacts, guards, locks,
prior_archives and causes. These are closed shapes in
[managed-v10.schema.json](managed-v10.schema.json). Every array uses
explicit IDs. No duplicate artifact, archive, binding or guard IDs.

An empty initial `PLANNED` checkpoint precedes preparation. Publish the
complete selection before the first guard. Each `artifact_id` is the
lowercase SHA-256 of the immutable selection, a hyphen and the zero-based
record index. The ordered arrays cover guards (including read-only inputs),
locks, source bindings, archives, prior archives and artifacts. Include
`operation_id` and omit each artifact's ID and mutable receipt. Encode the
object as compact ASCII JSON with sorted keys and escaped non-ASCII text.
This detects incomplete or inconsistent records. File and directory
permissions protect authorship. Earlier experimental v10 IDs cannot prove
completeness. The released v1 reader retains its own format and checks
before, backup and backup_digest for consistent presence.

An archive entry is addressed by (operation_id, archive_id) and
its expected raw SHA-256 digest. Its relative_path is contained in
that operation directory and begins with the correct source/ or
recovery/ role directory. No path alias/symlink can escape it.

Source means retained material required to interpret the released
configuration or prior work later. Recovery means an original
backup required for restoration. Prepared means a retained target
copy used for installation/recovery. Dual-role source/recovery data
is stored once under source/ with both roles, and the journal
references that single verified copy. Prepared and recovery-only
data live under recovery/. Each entry records its original path
and release version if applicable, byte size, checksum, owning
work digest if applicable, and protected access metadata.
Archive entries for composite prepared artifacts may have null
source_version/source_path; explicit source records must identify
their actual source path/version.

Source bindings record binding_id, exact source_version, artifact
kind, original_path, raw source_digest, retained source_ref,
target_path/digest, owner and required archive dependencies. A
source_ref and dependency link are (operation_id, archive_id, digest).
Cross-operation links resolve to the referenced journal and
archive entry whose recorded digest and actual file bytes agree.
No inference from filenames or current profile selection.

For in-place SQLite conversion, `source_digest` fingerprints the original
database bytes. `source_ref.digest` fingerprints the verified SQLite backup,
which may have different physical bytes. The dual-role backup and source
references address the same copy. Verify all selected source, prepared,
recovery and required prior copies before publication and again before
commit. Independent terminal operations need no deleted recovery-only files.

The plan separates content contributors (`sources` and `dependencies`)
from `proof_dependencies` that supply evidence only. Both reference sets
must resolve. A shared destination requires compatible original access for
each contributor and retention of directory traversal restrictions. An
archive's private ACL alone cannot establish original sharing rights.

Each guard is an operation-owned v10 migration_guard object at the
physical guarded path's `.migration.json` sidecar, with exact
path, journal_path and operation_id. The journal's guard list
contains the same exact identity.
On recovery check both sides, preserve foreign guards and retain
affected own guards when recovery cannot finish safely. The locks
list contains canonical physical lock paths. Guards are not work
locks and a terminal journal state does not establish that guard
cleanup happened.

An absent receipt before installation proves no recorded attempt. Persist
an unknown effect before a destructive operation and confirm its receipt
after publication. Only a confirmed creation permits automatic removal of
a new file. A matching digest alone cannot establish ownership. Validate
the complete original set before the first rollback effect. Report
`RESTORING` and `RESTORED` only after saving or verifying the checkpoint
by read-back. A failed read-back leaves the outcome uncertain and guards
in place. A verified read-back does not clear a durability error.

### Recovery state machine

| State | Durable facts and allowed transition |
| --- | --- |
| PLANNED | Operation identified and selected preconditions recorded. No published replacement. → PREPARED or RESTORING. |
| PREPARED | Required backup/prepared artifacts and access metadata verified, journal/guards durable. → APPLYING or RESTORING. |
| APPLYING | Per-file installation may have confirmed, pending or unknown effects. → COMMITTED or RESTORING. |
| COMMITTED | The complete chosen installation was confirmed; terminal, no automatic restoration. Own-guard cleanup only. |
| RESTORING | Original-state restoration is in progress; confirm each path against recorded before/after and access state. → RESTORED when all required restorations verified. |
| RESTORED | Original set verified and restoration terminal; own-guard cleanup remains possible. |

The journal state constrains the commit receipt:

| State | Commit | Rollback |
| --- | --- | --- |
| PLANNED, PREPARED | not_committed | not_required |
| APPLYING | not_committed, unknown | not_required, pending, unknown |
| COMMITTED | committed | not_required |
| RESTORING | not_committed, unknown | pending, unknown |
| RESTORED | not_committed | restored |

An unknown commit records an explicit error and reason. Terminal restored
requires verified restoration of the original set. Do not write a
committed/restored terminal state based on a missing checksum or unknown
effect.

Detect any pending recovery before planning a new migration. Dry-run
reports recovery required with no writes, lock creation or probe files.
Ordinary pending recovery restores the verified original set, exits 2
and asks for a fresh migrate invocation. If terminal cleanup alone
is needed, process only owned guards. Conflicting external bytes
or access changes prevent overwrite; retain recovery journal, guards
and affected paths for intervention. Old v1.1.5 journal and guard
documents read using the frozen release recovery reader and checksum
semantics; preserve their original path/layout/version. Their original
access metadata may be unknown and must be reported as such.

## Access metadata and protection

All source/recovery archives, journal, prepared and sensitive temporaries
(including SQLite auxiliary files) have closed access from creation.
Check the safety of destination-parent access/inheritance and
temporary-file creation before sensitive bytes are written. A known
unsafe pre-write contract/permission conflict is exit 2. Failure of
a required protected write or recovery is exit 8.

The journal access union describes the actual access state recorded
before and after replacement. POSIX stores uid, gid, integer mode
(including special permission bits), and explicit access/default
ACL metadata (null if absent). ACL strings are complete canonical
POSIX ACL text describing the applied owner/group/mask/entries;
default ACL applies only to directories. Closed new directories/files
start at 0700/0600, including control of default/inherited ACLs.
Windows stores owner_sid, nullable group_sid, DACL SDDL, protected
and auto-inherited flags and file_attributes. Record the complete
effective DACL, including ACE/inheritance flags, so restoration
compares access semantics and preserves authorized ownership and
inheritance. Source/recovery/temporary archives are account-restricted
from creation, not made private after content is written.

Existing destination replacement/restoration preserves its verified
access state, including later ordinary atomic writes. For a new file
derived from one source, preserve source access safely at its new
location. New composite active files (including prepared prefixes)
are closed to the migrating account by default. Check that copying
sensitive data into a shared destination is allowed by its access
state before applying any replacement. Additional account access
is operator-managed. Never claim restored unknown access metadata
for an old journal; if safe restoration is unprovable leave recovery
pending for intervention. Dry-run reports known conflicts and
unverified conditions without writing ACL probes.

## Archive lifecycle and truthful outcome

There is no automatic archive expiration, deletion or cleanup command.
Recovery-only data may be removed manually after terminal state,
verification of result, completion of own-guard cleanup and explicit
determination that manual recovery is unnecessary. Required source
and journal bindings remain available while late migration or
unresolved recovery can depend on them. A completed archive whose
source material is no longer needed can be removed after the
operator relinquishes that future proof. Old flat archive roles are
unknown until established; treat it as a unit for cleanup.

Permitted cleanup of unused terminal recovery/source files does not
break independent native run/review/export or byte-stable current
migrate. Missing archive material required for a selected late proof
or pending recovery is a refusal, with explicit dependency/path.
Deleting active request_prefixes.jsonl is not checkpoint cleanup.

Migrate emits compact factual terminal information to stdout
regardless of log level, and progress/warnings/errors to stderr.
Report actual selected paths, confirmed configuration/work/cache/
review effects, counts where established, archive/journal and prior
source links, newly closed native files and operator-managed account
access. Warn that retained protected materials may contain credentials
or input text, and describe recovery/late-transfer dependencies and
manual cleanup. No additional migration_report.json is created.
Respect exit priority and the distinction between full/config-only/
dry-run/no-op/refusal/restored/pending-recovery/committed with
finalization error/unknown commit. No-op creates no new archive.
