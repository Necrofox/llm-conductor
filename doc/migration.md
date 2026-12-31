# Protected migration and recovery in v10

The public CLI still uses the [released migration command](cli.md#explicit-upgrade)
with `--target`. This guide describes the internal v10 command and its storage.
Use the executable that owns the interrupted operation. Do not run an older
binary against a partly converted directory.

## Internal command status

The examples below show arguments to the internal dispatcher. They are
not available at the public entry point.

| Arguments | What happens after the recovery check |
| --- | --- |
| `migrate --dry-run` | Preview the selected configuration. No locks, backups or write probes. |
| `migrate --profile other.toml --context rules.toml` | Convert the selected profile and its dependencies in one protected operation. |
| `migrate --job input.json --work-dir work --no-cache` | Validate the JSON selection and work paths with cache access disabled. |
| `migrate --job input.json --job jobs/batch.toml --dry-run` | Validate both selections together, including the last manifest entry and shared destinations. |

Without `--job`, a successful conversion leaves accumulated work unchecked.
The command accepts `--no-cache` for compatibility. It requires a job for
`--glossary`, `--work-dir` and `--cache-dir`. These switches never trigger
a search for work. Explicit JSON overrides are relative to the invocation
directory. A manifest owns its resource and directory settings. If any
selected job is a manifest, omit these overrides for the entire invocation.

**Work conversion is not connected yet.** With any `--job`, the command
reports the first detected problem. If the available checks pass, it
reports that work migration is unavailable and exits 2, including in
`--dry-run`. Neither mode installs a partial configuration, creates a new
journal or verifies accepted records, cache hits or future refine requests.
An earlier interrupted operation can still require recovery first.

Read the single summary on stdout for selected paths and the outcome.
Planned actions describe a preview or a refused attempt. Only confirmed
actions describe an installed selection. Diagnostics go to stderr.
Protect new private files and retain the archive for recovery and later
work selection. The command creates no separate migration report.

## Profile names and job selection

**v10 target contract.** For 1.1.4, the converter first expands the
released defaults and style/strict settings into the 1.1.5 representation
in memory. It publishes the v10 documents in one operation. No intermediate
files are installed. For 1.1.5, select the existing profile directly.
If an earlier upgrade produced separate profiles, select each additional
profile explicitly. A configuration-only upgrade leaves the original
job manifests in place.

The internal planner resolves the conductor and every selected source
profile together. An explicit `strict = false` in a released manifest
identifies a 1.1.4 setting just as `strict = true` does. If the documents
still fit both releases, supply the release that wrote them with
`--source-version`. A filename alone cannot establish the release.

| Selected source | Default or style profile | Strict profile |
| --- | --- | --- |
| 1.1.4 `llm.toml` | `profile.toml` | `profile.strict.toml` |
| 1.1.4 `game.ru.toml` | `game.ru.toml` | `game.ru.strict.toml` |
| 1.1.5 `llm.toml` | `profile.toml` | Already separate if selected |
| 1.1.5 `llm.strict.toml` | `llm.strict.toml` | No extra branch |

The direct 1.1.4 path prepares both intermediate profiles in memory.
Each keeps the shared sampling values, its own translation overrides
and the original verification task. The archive retains the actual
source files. An omitted heartbeat period stays at 30 seconds for 1.1.4
and five seconds for 1.1.5. Zero keeps only urgent publications. The
planner reports removal of an active 1.1.4 leaf-count trigger.

### A mixed manifest in a subdirectory

Suppose `conductor.toml` and `llm.toml` share a directory. The released
`jobs/batch.toml` selects strict by default and overrides it for one file.

```toml
strict = true
stage = "translate"
verb = "verbose"
result2target = true
cache2target = false

[[targets]]
original = "one.json"
strict = false

[[targets]]
original = "two.json"

[[targets]]
original = "three.json"
draft = "drafts/three.json"
```

The planned v10 manifest has the following effective bindings.

```toml
schema_version = 10
stage = "transform"
log_level = "VERBOSE"
work_dir = "result"

[[jobs]]
input = "one.json"

[[jobs]]
input = "two.json"
profile = "profile.strict.toml"

[[jobs]]
input = "three.json"
profile = "profile.strict.toml"
draft = "drafts/three.json"
```

The first job uses the conductor's default `profile.toml`. The other two
share one protected copy in `jobs/profile.strict.toml`. Explicit references
must stay inside the manifest directory. A draft implies independent
refine and has no per-entry stage. The work root is `jobs/result` and
the cache stays at the configured conductor location. With
`cache2target = true` the cache would move to `jobs/cache`. Omitting
`result2target` selects `result/batch.toml` beside the conductor.

**Check local copies after editing a profile.** A copy may contain
credentials. The preview identifies its destination without printing
its contents. Later edits to the main profile do not propagate to the
copy. A conflicting destination blocks the whole selection. Existing
reports, scripts, JSON inputs, drafts and glossaries remain untouched.

## When prompt migration needs a job

The internal planner checks ordinary templates offline. It keeps authored
text and whitespace, reconstructs the optional blocks, and checks the
provider messages and sampling settings. It reports incomplete setup by
stage and field. An incompatible template stops the selected conversion
before installation.

Consider a released verification prompt containing only `Do your best.`.
If the original contains `Guild A`, a blank line and then `Verify this`,
the old lookup can place a glossary block between those two parts.
Protection rules can change the result by masking the line breaks.
Another original with the same profile may need a different placement.
Matching one example cannot establish that the profile works for every input.

When the diagnostic requests `--job`, identify the JSON input or manifest
that supplies the original, context and glossary. The configuration-only
path stops without rewriting JSON or creating `request_prefixes.jsonl`.
With the job selected, the internal command can pass a provisional
template to the work verifier. While the verifier is unavailable, an
otherwise valid selection exits 2 without installing anything. Repeating
the same invocation cannot supply the missing verification. Keep the
released files for the completed job conversion path.

Check [how a released prompt carries over](prompts.md#how-a-released-prompt-carries-over)
for an example of a portable template.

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

### Configuration first, then two independent jobs

Consider two existing jobs, `one.json` and `two.json`, that used the same
released profile. The following describes the v10 migration contract.
The internal configuration planner can resolve these sources. Transfer
of accepted answers and caches requires the work converter.

1. **A converts configuration only.** The planner saves the original
   `conductor.toml` and `llm.toml` under A's protected `source/` directory.
   Both contribute to `profile.toml`, since the conductor supplied
   validation settings. A selected released context catalog has its own
   snapshot. The old `llm.toml` can stay in place. Neither job has been
   checked or assigned a work owner by A.
2. **B selects `one.json`.** The planner follows the committed links for
   the selected profile and conductor. It checks the archived documents,
   their permissions and any earlier dependencies. The work converter
   must compare the released requests with those made by today's profile.
   A completed transfer records references back to A.
3. **C selects `two.json`.** C still needs A's originals, even after B
   succeeds. C verifies the same references independently. B's outputs
   cannot establish the source configuration for C.

For a nested manifest, A may never have opened `jobs/context.toml`.
When B first selects that released catalog, the planner checks it with
the retained model and conductor. The combined operation must retain
its original bytes before replacing it. A later invocation checks the
context and glossary paths of each original entry, including absent
defaults. A new fallback file, a missing file or a redirected reference
can stop the selection. Restore the original selection before retrying.

If B created `jobs/profile.strict.toml`, keep the local copy and the
journals for A and B. Reopening the manifest follows the recorded
primary profile and the exact source references. A similarly named
file elsewhere cannot replace this evidence.

An edit to the active profile can change whether a request matches.
It leaves the archived original intact. If the history is ambiguous or
a required source is missing, stop and recover the verified evidence.
Changing `--source-version` cannot supply it. An unavailable optional
cache-only source makes just that entry unavailable.

### Missing or additional profiles

With a current conductor and a valid `profile.toml`, a configuration-only
repeat ignores a historical `llm.toml`. It creates no archive. If the
default profile is missing, explicitly select the original file. For
example, the v10 invocation from its directory is
`migrate --profile llm.toml`. Restoring a removed destination requires
the retained model and a match to its recorded conversion. If A selected
only a custom profile, a later conversion of another released profile
uses A's verified conductor for validation. The active conductor stays
in place.

### Manual cleanup

The journal records the roles of individual copies. A `source` copy
preserves evidence for future transfers. A `recovery` copy supports
restoration. When both roles apply, one file under `source/` serves
both purposes. Keep that file while either purpose remains.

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
