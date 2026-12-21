# Protected migration and recovery in v10

This guide describes the v10 storage and recovery component. The current
public CLI still uses the [released migration command](cli.md). The native
configuration and accepted-work converters are separate integration steps.
Use the executable that owns the interrupted operation. Do not run an older
binary against a partly converted directory.

## What the coordinator protects

The coordinator checks the selected files as a set. It checks the source
and destination again under locks, prepares verified copies, records a
journal and places a `.migration.json` guard beside each protected address.
Only then can it install files. A single replacement is atomic. A crash can
leave a mix of old and new files until recovery finishes.

Keep the original configuration location available. The coordinator finds
the operation directory beside the selected `conductor.toml`, even when the
profile or configuration itself needs repair. Do not move a pending
operation, delete guards to bypass a lock or edit the journal.

| Observation | What to do | Effect on saved work |
| --- | --- | --- |
| A preview reports recovery required | Check the paths and use the same configuration location for recovery. | The preview creates no locks, probes or backups. It cannot prove that a protected write will succeed. |
| A lock is busy (7) | Let the other process finish. Check which work and cache directories it uses. | A lock file can remain after release. Its presence alone does not mean a process holds it. |
| Recovery restored the originals (2) | Check the restored files. Invoke migration again when ready. | This invocation stops after recovery. It never continues with a new conversion. |
| A path, owner or permission conflicts before installation (2) | Compare the selected paths and access rules. Resolve the conflict before retrying. | The coordinator refuses the conflicting selection. |
| A required write or recovery fails (8) | Keep the journal, copies and guards. Check available space, account access and the affected paths. | A replacement may already have happened. A failed directory sync leaves durability uncertain. |
| The original bytes or rights changed externally | Preserve the external edit and both versions. Investigate before intervening. | Even a permission change with identical bytes can prevent automatic recovery. |
| A stop is requested (130 unless a higher priority cause wins) | Allow restoration to finish. After a second stop, inspect recovery on the next invocation. | An interrupted rollback may need another pass. |
| Commit cannot be confirmed | Retain all evidence and inspect the journal with the owning version. | Do not infer success or rollback from the process exit alone. |
| The journal confirms `COMMITTED` but cleanup failed | Check the installed files and let the coordinator remove its remaining guards. | Later output or cleanup errors never trigger automatic rollback of committed files. |

A damaged or unknown journal blocks automatic changes. A journal from
1.1.5 keeps its original layout and checksums. It lacks original access
metadata. When safe restoration is possible, a replaced original is
private to the recovering account. Check its permissions manually. Files
that need no replacement keep their access. Conflicting original and
backup information blocks recovery before any file changes.

If a new file appears before installation, matching bytes and permissions
alone cannot prove who created it. A crash between creating a file and
recording its receipt can produce the same ambiguity. Automatic recovery
leaves that file and the guards in place. Preserve the directory for
investigation by the operator who owns the migration.

Examples of recovery diagnostics and decisions

- `Installed permissions changed: C:\work\profile.toml` identifies a
  file whose access no longer matches the installation. Check who changed
  the access and why. Keep the edit and the journal for reconciliation.
- If a required archived source is missing, stop the transfer. Locate
  the exact verified copy from the recorded operation. Substituting a
  current profile or a similarly named archive cannot establish its history.
- A recovery write may fail after the originals have been restored.
  If reading the checkpoint also fails, rollback remains unknown. Exit 8
  and remaining guards require investigation. Retry recovery when storage
  is available, using the same version and configuration location. A
  confirmed `RESTORED` permits cleanup of that operation's guards only.

A development build that created an earlier v10 journal without the
complete selection identifiers must finish its pending operation before
switching builds. The current component refuses such ambiguous records.
Keep any retained sources and their original journals together.

## Account access

Use an account authorized to read the selected sources and preserve the
destination owners and access rules. Archives, the journal, sensitive
temporary files and SQLite preparation are private from creation. On Linux
the initial private modes are `0700` for directories and `0600` for files.
On Windows a protected DACL restricts access to the account. Use a local
filesystem that supports these controls.

An existing destination retains its owner, permissions and inheritance
during replacement and restoration. This applies to subsequent atomic
writes through the file service, including exports and reports. Moving
data from one source to a new file also requires safe permissions at the
new location. The coordinator refuses an incompatible shared destination.
Archived data follows the access rules of its original source. Shared
publication requires evidence of compatible rights and directory access.
A copy outside its source directory tree starts private if the original
directory restrictions cannot be preserved. An access change between
ordinary write attempts stops the write without creating a fallback.

New files created through the atomic file service also start private when
there is no existing destination or explicit source access to preserve.
This includes new exports. Check the consuming account before handing off
a new output directory.

A new composite file such as `request_prefixes.jsonl` starts private. If a
scheduled service runs as another account, first decide whether it may see
the source text in that file. Grant the required access yourself and check
it under the service account. Access to the profile alone is insufficient.

After ordinary write retries fail, a private emergency copy may appear as
`<path>.fallback_<timestamp>.json` or `.txt`. It never replaces a colliding
name. The primary write still failed. Do not use that copy as proof of a
completed migration. An access conflict, unknown outcome or failed sync
after replacement must not cause a second publication.

## Keep the right evidence

A configuration-only move can leave this directory beside the configuration.

```text
.conductor-migrations/
    operation-A/
        journal.json
        source/
            profile-copy
        recovery/
            prepared-copy
```

Names here are illustrative. Check the journal for the actual paths and
roles. Protected material may include credentials, input text, prompts and
answers. Do not attach the entire archive to a support request.

Suppose operation A converts a profile. Operation B later converts one of
two jobs using A's saved profile. The second job still needs A's source
copy and journal. A later profile edit cannot reconstruct those settings.
A file needed both for recovery and for later proof is stored once under
`source/`. A missing required source blocks that transfer. A missing
optional cache-only source makes just that entry unavailable.

1. Keep everything while recovery is pending, unknown or disputed.
   If the process and journal disagree, stop other writers. Preserve the
   complete set until the coordinator can validate the terminal checkpoint,
   affected paths and access. Never clear a guard by hand.
2. Confirm `COMMITTED` or `RESTORED`, verify the resulting files and access,
   and confirm cleanup of the operation's own guards.
3. If you no longer need manual restoration, remove only verified
   recovery-only material under `recovery/`.
4. Keep the relevant source copies and journals until you give up further
   transfers from them and no outstanding recovery needs them. A historical
   reference alone does not require permanent retention.
5. Treat a flat older archive as one unit until its roles and dependencies
   are known. Never infer that a file is disposable from its name.

Cleanup is manual. There is no retention timer or cleanup command.
Current work and unchanged repeat operations can proceed after permitted
cleanup. The active profile, `progress.sqlite` and `request_prefixes.jsonl`
are working data outside this lifecycle. Deleting the active prefix catalog
can prevent a prepared job from running.

See the [journal contract](contracts/migration.md),
[artifact inventory](contracts/artifacts.md) and
[write outcomes](contracts/reports.md) for the exact machine fields.
