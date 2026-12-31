# Persisted artifact inventory

Absolute work, cache and configuration paths are known from resolved
source/target settings. Paths below are relative to their indicated
owner unless explicitly absolute. Writer ownership and retention are
part of the migration contract; unrelated or unselected work is not
modified. Guard and lock coverage includes both physical old and new
paths for every selected action, including destinations initially absent.

| Artifact and owner | Source v1.1.4 / v1.1.5 | Native v10 | Migration action and lifetime |
| --- | --- | --- | --- |
| Operator conductor configuration | conductor.toml (unversioned TOML) | conductor.toml, TOML 10 | Verify, snapshot and replace selected source config. Byte-stable current repeat. |
| Model profile | llm.toml or custom name, unversioned | profile.toml default, custom names retained, TOML 10 | Resolve released defaults and explicit branch copies; archive the source and create/replace the planned target. At a different name retain the old file as historical material. An in-place conversion replaces only the selected profile. |
| Direct 1.1.4 strict branch | Same original model and conductor | profile.strict.toml or a custom stem with .strict.toml | Preserve the separate branch and its source bindings. Create a protected local copy only when default selection and contained references cannot reach the chosen profile. Copies are independent after installation. |
| Context catalog | context.toml or selected catalog, unversioned | TOML 10 | Convert rules, templates, overrides and inherited behavior; preserve explicit selection. |
| Job manifest | unversioned targets TOML | jobs TOML 10 | Convert bindings and paths, preserving effective selections and relative location semantics. |
| Glossary | JSON term/value map | same user JSON | Read-only input; canonical dependency preserves term order. No managed wrapper. |
| Source JSON | user tree | same user JSON | Read-only protected input. Parsed structure and values are proof dependencies. |
| Frozen draft | user tree | same user JSON | Read-only protected input. Version-independent structure and actual input evidence. |
| Work result root | result/<target name> near config or legacy local result | result/<job name> or explicit work_dir | Resolve ownership before any mutation; create/claim only as selected. |
| Work owner | .llmc.target plain canonical path for shared-by-name layout; absent permitted for source local layout | .llmc.owner, work_owner JSON 10 | Preserve/check source ownership; archive the existing old marker and create/replace the native marker with proof. Retire the superseded old marker as an explicitly recorded removal. Guard both addresses. |
| Work lock and cache lock | .llmc.lock in each work and cache directory (physical cooperating locks) | same physical lock identities | Acquire relevant locks before mutation, check aliases. Lock file presence alone does not establish a held lock. |
| Authoritative accepted state | work_dir/progress.sqlite, user_version 2; cache keys v5/v6 | work_dir/progress.sqlite, user_version 10 | Snapshot through SQLite, convert proven headers/rows/dependencies and preserve obligations; replace prepared DB per file. |
| Progress backup and quarantine | work_dir/progress.sqlite.previous, progress.sqlite.pre-migration, progress.sqlite.corrupt-<utc> (where present) | v10 progress maintenance or archived historical SQLite files | Preserve existing source backups and quarantine evidence as historical. Only a verified, version-compatible native snapshot may restore active v10 state. Migration's own recovery backups follow its journal. |
| Revision, stage generation, stale views | progress.sqlite leaf_revision, stage_generation, stale_view | v10 tables of same roles | Preserve/invalidate according to actual proof. No leaf accepted from a view. |
| Last-import undo | progress.sqlite review_journal v2 layout | review_undo_journal document in SQLite 10 | Preserve accepted corrections, reset old undo only on actual accepted-state conversion. Archive source; no-op/current repeat preserves new undo. |
| Durable cache write intentions | progress.sqlite cache_write, actual directory/operation/cache_key | cache_write_obligation with source/native physical address and linked counterparts | Convert/reconcile independently of undo. Preserve confirmed, uncertain, revoked obligations even with cache excluded. |
| Transform cache | cache_dir/translation_cache.json, unversioned object keyed by v5/v6 MD5 | cache_dir/transform_cache.json, response_cache JSON 10 | Prove complete keys/values, create/replace native document; retain source file and unproved entries for historical/late proof. Apply selected revocation reconciliation by its registered physical address. Guard old and new paths. |
| Refine cache | cache_dir/verification_cache.json, unversioned object keyed by v5/v6 MD5 | cache_dir/refine_cache.json, response_cache JSON 10 | Create/replace native document with the same retention and revocation policy as transform, with actual refine dependency proof. |
| Transform view | work_dir/translated/<relative_path> | work_dir/transform/<relative_path> | Create/replace active view from accepted proof. Retain the old view as historical. |
| Refine view | work_dir/redacted/<relative_path> | work_dir/refine/<relative_path> | Create/replace active view from accepted proof. Retain the old view as historical. |
| Final result | work_dir/final/<relative_path> ordinary derived JSON | work_dir/final/<relative_path> | Historical output persists until a selected native export/run writes derived output with receipts. |
| Active sidecar | work_dir/leaves/<relative_path>, schema_version 2 | same path, leaf_sidecar JSON 10 | Convert active compatible state while preserving historical original evidence; latest-known outcomes, not authoritative acceptance. |
| Review interchange | chosen review package, source schema 1/2 | review_package JSON 10 at chosen path | Historical package remains; re-export current package. No automatic import/overwrite of external package. |
| Review import preview | v1.1.5 explicit stdout or chosen JSON path, schema_version 1 (v1.1.4 unavailable) | review_import_preview JSON 10 | Historical preview remains; new valid plan may publish explicitly. |
| Request preview | explicit stdout/JSONL, unversioned | request_preview JSONL 10 | Historical preview remains; new explicit payload output only. |
| Run report | work_dir/run_report.json, schema_version 2 | work_dir/run_report.json, run_report 10 | Retain historical old report; next ordinary run may replace it. Migration does not convert it to current evidence. |
| Usage report | work_dir/usage.json, schema_version 1 | work_dir/usage_report.json, usage_report 10 | Retain old path/document historical; new run uses new path. |
| Export/publication report | v1.1.5 work_dir/publication_report.json, schema_version 1 (v1.1.4 absent) | work_dir/export_report.json, export_report 10 | Retain old path/document historical; ordinary export writes new path. |
| Heartbeat | cache_dir/progress_state.json, source schema 1 | work_dir/heartbeat.json, heartbeat 10 | Old shared cache heartbeat may belong to a different work. Retain historical and never install it as active native evidence. |
| Prepared prefix input | absent | work_dir/request_prefixes.jsonl, prefix kinds 10 | Create/replace verified selected catalog as protected active input, independent of progress reset. |
| Legacy pilot resume indexes | work_dir/resume/ and work_dir/resume.retired/<utc>/ where present | none as active v10 source | Unsupported for direct old-to-v10 proof; follow supported released preparation route. Preserve original and retired evidence. |
| Migration archive | v1.1.5 .conductor-migrations/<operation>/ flat v1 journal/backups | .conductor-migrations/<operation>/journal.json, source/, recovery/, v10 | Recover old pending using frozen old interpretation. Retain old format, no implicit conversion or cleanup. New operations create closed archives with explicit roles. |
| Migration guards | v1.1.5 <physical_path>.migration.json, v1 journal reference (v1.1.4 absent) | v10 migration_guard documents, old or new physical paths | Create before apply; remove only own guard when eligible, retain pending/conflicting guards. |
| Diagnostic logs | configured log directory | same ordinary diagnostic role | Historical, best effort. Ordinary diagnostics protect sensitive values. |
| Rejected reply and attribution | log_dir/rejected/<operation>/<stem>.txt and unversioned <stem>.meta.json | log_dir/rejected/<stage>/<stem>.txt and rejected_reply_metadata JSON 10 | Opt-in diagnostic writes. Preserve historical dumps and metadata; migration does not convert them or use them as accepted work. If selected as archive evidence, identify each separately as rejected_reply/rejected_reply_metadata. |
| Temporary/prepared/SQLite auxiliaries | source-specific IO artifacts | protected migration temporaries | Closure from creation, verification and disposal only according to actual recovery/archive role. |

File output paths replace independently. A replaced destination with
subsequent durability failure has a confirmed replacement effect and
an error. A new output cannot silently overwrite a protected source,
profile, context, glossary, draft, catalog, package or foreign work.
Paths not selected for migration remain independent.

SQLite maintenance files at `progress.sqlite.previous` and
`progress.sqlite.pre-migration` use artifact_kind `progress_backup` if
the chosen operation retains them. `progress.sqlite.corrupt-<utc>` uses
`progress_quarantine`. The original bytes and historical version remain
identified. These files are never automatic substitutes for selected
authoritative work proof.
