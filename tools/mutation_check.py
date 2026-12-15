# -*- coding: utf-8 -*-
"""
Manual mutation testing of the test shield.

Each mutation is a plausible bug (swapped condition, dropped cache-key
component, reversed traversal order...). The script copies llm_conductor/, tests/,
the entry point and pytest.ini into a temp directory, applies mutations
one at a time and runs ``pytest -x``. A mutation is "killed" if at least
one test fails during its call; "survived" means the tests would have missed the defect.
Collection, setup/teardown, import and runner failures are HARNESS_ERROR, never kills.

Why: check that tests catch errors, not only confirm the claimed
behaviour. mutmut does not work natively on Windows, so mutations are
listed by hand.

Run from the repository root (~3 min, does not touch working files):
    python tools/mutation_check.py
    python tools/mutation_check.py key_no_model dedup_by_value   # selective

Exit code 1 — unexpected survivors or mutations whose pattern is no
longer found in the code (SKIP: code changed — update the list), or any
HARNESS_ERROR (including timeout); these do not count as successful kills.

Equivalent mutations (5th tuple element = True) do not change behaviour
and are expected to survive; the list is for the history of findings:
  - unmask_order: [T1] is not a prefix of [T10] (closing bracket), so
    replacement order in unmask_tags() has no effect — doc/pipeline.md;
  - review_import_writes_cache: review commands construct a non-persistent
    cache manager, so an injected save has no disk effects;
"""
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from llm_conductor.core.io import FileOperations, safe_read_file
from llm_conductor.exceptions import FileOperationError

REPO = Path(__file__).resolve().parents[1]
COPIED_DIRS = ("llm_conductor", "tests", "doc", "examples")
COPIED_FILES = (
    "llm-conductor.py", "llm-conductor.spec", "pytest.ini", "pyproject.toml",
    "README.md", "LICENSE", ".gitignore", ".gitattributes",
)

# (id, file, old, new, description[, equivalent])
MUTANTS = [
    ("upgrade_heartbeat_notice_requires_rewrite", "llm_conductor/cli/migrate.py",
     "        if self.convert_conductor or declared or formats == {MIGRATION_SOURCE_VERSION}:",
     "        if self.convert_conductor:",
     "an unchanged conductor hides removal of its active legacy leaf trigger"),
    ("upgrade_dangling_link_overwritten", "llm_conductor/core/migration_transaction.py",
     "    if not os.path.lexists(path):", "    if not os.path.exists(path):",
     "an existing broken link is replaced without retaining its original entry"),
    ("upgrade_environment_is_live", "llm_conductor/core/environment.py",
     "            self._values = MappingProxyType(dict(os.environ if environ is None else environ))",
     "            self._values = os.environ if environ is None else environ",
     "migration credentials change between source and destination resolution"),
    ("upgrade_source_rules_from_target", "llm_conductor/cli/migrate.py",
     "legacy_runtime(document, op, branch, source_rules, self.environ)",
     "legacy_runtime(document, op, branch, config.processing, self.environ)",
     "the source content proof borrows changed target masking rules"),
    ("upgrade_identity_cache_creates_directory", "llm_conductor/cli/main.py",
     "        return Config(replace(data, cache_enabled=False), logger)",
     "        return Config(data, logger)", "dry-run identity services create a response-cache directory"),
    ("upgrade_payload_comparison_skipped", "llm_conductor/core/migration.py",
     "    if old_wire != new_wire:", "    if False:",
     "configuration upgrade accepts a changed provider payload"),
    ("upgrade_future_input_claimed", "llm_conductor/core/migration.py",
     "MIGRATION_PROOF_SELECTED, MIGRATION_PROOF_NOT_CHECKED, reason=MIGRATION_FUTURE_INPUT_UNAVAILABLE)",
     "MIGRATION_PROOF_SELECTED, MIGRATION_PROOF_IDENTICAL, reason=MIGRATION_FUTURE_INPUT_UNAVAILABLE)",
     "unknown future verification is reported as a proved identical request"),
    ("upgrade_mixed_defaults_guessed", "llm_conductor/cli/migrate.py",
     "            if len(formats) > 1 and not declared:", "            if False:",
     "mixed current and legacy profiles silently select heartbeat defaults"),
    ("upgrade_current_conductor_rewritten", "llm_conductor/cli/migrate.py",
     "            self.convert_conductor = self.legacy_heartbeat", "            self.convert_conductor = True",
     "a profile conversion rewrites an already-current conductor"),
    ("upgrade_legacy_timer_lost", "llm_conductor/cli/migrate.py",
     "            self.convert_conductor = declared or formats == {MIGRATION_SOURCE_VERSION}",
     "            self.convert_conductor = False", "omitted legacy seconds inherit the new five-second default"),
    ("upgrade_explicit_false_lost", "llm_conductor/cli/migrate.py",
     "            strict = row.pop(MIGRATION_STRICT_BRANCH, top_strict)",
     "            strict = row.pop(MIGRATION_STRICT_BRANCH, top_strict) or top_strict",
     "an explicit false manifest selector loses to inherited strict"),
    ("upgrade_cleanup_guard_ignored", "llm_conductor/cli/cache_reconcile.py",
     "                require_no_migration(os.path.join(directory, CACHE_FILENAME_TEMPLATE.format(operation=operation)))",
     "                pass", "historical cleanup changes a cache protected by an interrupted upgrade"),
    ("upgrade_branch_input_unchecked", "llm_conductor/core/migration.py",
     "    if translation is not None and translation.cache_key == old_key:",
     "    if translation is not None:", "another branch's accepted answer hides a compatible verification cache"),
    ("upgrade_current_file_misclassified", "llm_conductor/core/migration_types.py",
     "        return bool(self.profiles) and all(profile.branch == MIGRATION_CURRENT_PROFILE for profile in self.profiles)",
     "        return False", "mixed works validate current rows as legacy state"),
    ("upgrade_current_collision_ignored", "llm_conductor/core/migration.py",
     "            _record_answer(collisions, row.cache_key, row.cache_key, imports.get(row.cache_key, row.value))",
     "            pass", "a legacy conversion silently collides with accepted current answers"),
    ("upgrade_noop_database_rewritten", "llm_conductor/core/migration.py",
     "            if headers:", "            if snapshot.headers:",
     "converting only configuration rewrites current SQLite and discards new undo"),
    ("upgrade_array_path_unmatched", "llm_conductor/core/migration.py",
     "            leaf_path = KeyPath(tuple(segments)).report_key()",
     "            leaf_path = json.dumps(segments, ensure_ascii=False)",
     "array verification cache cannot find its accepted translation because of path serialization drift"),
    ("upgrade_manifest_profile_ignored", "llm_conductor/core/migration.py",
     "    if file.selected_branch is not None:", "    if False:",
     "upgrade proves an unused profile instead of the manifest's effective selection"),
    ("upgrade_shared_revocation_late", "llm_conductor/core/migration.py",
     "(row for selected_snapshot in snapshots.values()\n                                   for row in selected_snapshot.cache_writes)",
     "snapshot.cache_writes", "a later work's revocation arrives after its shared cache answer was cloned"),
    ("upgrade_resource_marker_origin", "llm_conductor/core/migration.py",
     "    if 'resource_key' in request.fingerprints:", "    if '{RESOURCE_KEY}' in runtime['prompt']:",
     "legacy key namespace ignores substitution originating from hints or glossary"),
    ("upgrade_ambiguous_shape_guessed", "llm_conductor/cli/migrate.py",
     "            if not is_legacy_profile(document) and self.source_version != MIGRATION_SOURCE_VERSION:",
     "            if False:", "overlapping unversioned profiles silently inherit legacy behavior"),
    ("upgrade_old_key_unchecked", "llm_conductor/core/migration.py",
     "        if old_key != row.cache_key:", "        if False:",
     "upgrade accepts a stored key that was never proved against the source request"),
    ("upgrade_unavailable_is_success", "llm_conductor/core/migration_types.py",
     "        return not self.issues", "        return True",
     "unavailable or conflicting accepted state authorizes all replacements"),
    ("upgrade_canonical_cache_lost", "llm_conductor/core/migration.py",
     "                text = imports.get(old_key, text)", "                text = text",
     "stale model cache replaces the canonical imported answer during upgrade"),
    ("upgrade_dependency_unchecked", "llm_conductor/core/migration.py",
     "    if row.input_digest is not None and row.input_digest != leaf_input_digest(value):",
     "    if False:", "upgrade ignores changed accepted input dependencies"),
    ("upgrade_collision_selected", "llm_conductor/core/migration.py",
     "    if len(group) > 1 and len(set().union(*group.values())) > 1:",
     "    if False:", "distinct accepted answers silently collapse into one new key"),
    ("upgrade_undo_drops_obligations", "llm_conductor/core/progress.py",
     "            if plan.reset_undo:\n                connection.execute('DELETE FROM review_journal')",
     "            if plan.reset_undo:\n                connection.execute('DELETE FROM review_journal')\n                connection.execute('DELETE FROM cache_write')",
     "resetting old undo discards correctness-critical pending cache work"),
    ("upgrade_snapshot_skipped", "llm_conductor/core/progress.py",
     "        file_ops.write_binary_atomic(backup, capture)", "        pass",
     "accepted-state conversion proceeds without its recoverable original snapshot"),
    ("upgrade_guard_ignored", "llm_conductor/core/migration_guard.py",
     "    if os.path.exists(path + MIGRATION_GUARD_SUFFIX):", "    if False:",
     "normal commands use partially migrated files without recovery"),
    ("upgrade_recovery_overwrites_edit", "llm_conductor/core/migration_transaction.py",
     "            if actual != item['after']:", "            if False:",
     "recovery overwrites an external edit after interruption"),
    ("review_reindexes_every_record", "llm_conductor/cli/review.py",
     "classify_edits(ReviewPackage((record,)), leaves_by_identity)",
     "classify_edits(ReviewPackage((record,)), index_leaves(leaves))",
     "import repeatedly scans the whole accepted selection for every record"),
    ("review_work_root_not_held", "llm_conductor/cli/runner.py",
     "held_directories=(self._layout.root, config.cache_dir)",
     "held_directories=(config.cache_dir,)",
     "historical cache cleanup conflicts with the command's own work lock"),
    ("undo_conflicts_ignored", "llm_conductor/core/review.py",
     "    if errors:\n        raise ReviewError('Undo is not applicable; nothing was restored:",
     "    if False:\n        raise ReviewError('Undo is not applicable; nothing was restored:",
     "undo overwrites subsequent accepted progress"),
    ("import_group_guard_ignored", "llm_conductor/core/progress.py",
     "                    if plan.affected_keys:", "                    if False:",
     "import fails to recheck unchanged members of its affected key group"),
    ("import_journal_not_saved", "llm_conductor/core/progress.py",
     "                    record_import(self._conn, plan, before, _review_snapshot(self._conn))",
     "                    pass", "accepted import commits without its undo journal"),
    ("undo_cache_not_revoked", "llm_conductor/core/progress_review.py",
     "    connection.execute('UPDATE cache_write SET revoked=1 WHERE operation_id=?', (plan.operation_id,))",
     "    pass", "undo fails to preserve its cache cleanup obligation"),
    ("cache_intent_not_registered", "llm_conductor/core/cache.py",
     "                observer.prepare_cache_write(self.cache_dir, cache_type, cache_to_save)",
     "                pass", "a saved imported answer has no durable registration"),
    ("cleanup_save_skipped", "llm_conductor/cli/cache_reconcile.py",
     "                    file_ops.write_json_atomic(path, data)",
     "                    pass", "cleanup acknowledges deletion without saving the cache"),
    ("cleanup_intent_assumed_written", "llm_conductor/cli/cache_reconcile.py",
     "written = bool(obligation.confirmed or isinstance(entry, dict)",
     "written = bool(True or isinstance(entry, dict)",
     "an unconfirmed intention authorizes deleting a foreign cache value"),
    ("migration_backup_skipped", "llm_conductor/core/progress.py",
     "                self.file_ops.write_binary_atomic(destination, backup)",
     "                pass", "migration changes the database without preserving its backup"),
    ("undo_reuses_deleted_revision", "llm_conductor/core/progress_review.py",
     "SELECT revision + 1\n          FROM leaf_revision", "SELECT 1\n          FROM leaf_revision",
     "recreated accepted rows reuse an old revision identity"),
    ("progress_failed_commit_not_rolled_back", "llm_conductor/core/progress.py",
     "            if self._conn.in_transaction:\n                self._conn.rollback()",
     "            if False and self._conn.in_transaction:\n                self._conn.rollback()",
     "a failed COMMIT prevents every subsequent retry"),
    ("progress_header_conflict_ignored", "llm_conductor/core/progress.py",
     "        if identity != (header.operation, header.run_fingerprint):",
     "        if False:", "answers from a conflicting profile enter another header"),
    ("progress_result2target_unlocked", "llm_conductor/cli/runner.py",
     "        locks.enter_context(FileLock(root_lock, create=True))",
     "        if self._layout.shared_by_name:\n            locks.enter_context(FileLock(root_lock, create=True))",
     "result2target allows concurrent writers to the same work"),
    ("resume_cache_not_populated", "llm_conductor/l10n/processor.py",
     "                if self.cache_enabled and cache_manager is not None:",
     "                if False and cache_manager is not None:",
     "resume hits fail to populate an enabled cache"),
    ("resume_ignores_cache_disable", "llm_conductor/l10n/processor.py",
     "                if self.cache_enabled and cache_manager is not None:",
     "                if cache_manager is not None:",
     "resume hits populate the cache despite --no-cache or config disabling it"),
    ("resume_cache_autosave_skipped", "llm_conductor/l10n/processor.py",
     "                    self._maybe_auto_save(operation_type)",
     "                    pass", "resumed cache entries bypass periodic auto-save"),
    ("resume_index_mode_inferred", "llm_conductor/core/legacy_resume.py",
     '    data = safe_read_file(path, "resume index", file_ops, logger, as_text=False)',
     '    data = safe_read_file(path, "resume index", file_ops, logger)',
     "resume indexes for extensionless targets are read as plain text"),
    ("resume_missing_index_fatal", "llm_conductor/core/legacy_resume.py",
     "    if not os.path.exists(path):\n        return None\n",
     "    if False:\n        return None\n", "missing resume indexes fail a fresh stage"),
    ("resume_wrong_key_reused", "llm_conductor/core/resume.py",
     "            if entry is None or entry.cache_key != cache_key:",
     "            if entry is None:", "resume reuses a changed full request key"),
    ("resume_prior_dropped", "llm_conductor/core/resume.py",
     "            leaves = {**self._prior, **self._completed}",
     "            leaves = dict(self._completed)", "another interruption discards unvisited prior progress"),
    ("resume_periodic_failure_degrades", "llm_conductor/core/resume.py",
     '            self.logger.warning(f"Failed to flush stage resume; will retry: {exc}")',
     "            raise", "periodic IO failure escapes into leaf degradation"),
    ("resume_shutdown_flush_skipped", "llm_conductor/l10n/processor.py",
     "resume_session is not None and resume_session.flush_for_shutdown()",
     "resume_session is not None and True",
     "graceful interruption loses the stage journal"),
    ("resume_forced_flush", "llm_conductor/l10n/processor.py",
     "        if not exc.forced:\n",
     "        if True:\n", "forced interruption still flushes stage progress"),
    ("resume_silent_without_continue", "llm_conductor/core/resume.py",
     "        if not self.continue_mode:\n            return None\n",
     "        if False:\n            return None\n",
     "a fresh run reuses saved leaves"),
    ("resume_unchanged_hit_counts", "llm_conductor/core/resume.py",
     "            if existing is not None and existing.cache_key == cache_key and existing.value == value:",
     "            if False and existing is not None and existing.cache_key == cache_key and existing.value == value:",
     "an unchanged resume hit is written again and counts toward the save interval"),
    ("resume_json_retired_before_commit", "llm_conductor/core/progress.py",
     "        self._import_legacy_documents(documents)\n        self._retire_legacy_directory()",
     "        self._retire_legacy_directory()\n        self._import_legacy_documents(documents)",
     "pilot JSON is removed before the migration transaction commits"),
    ("cache_openai_limit_selector_ignored", "llm_conductor/core/cache.py",
     "payload['max_tokens_param'] = runtime_config.get('max_tokens_param', DEFAULT_MAX_TOKENS_PARAM)",
     "payload['max_tokens_param'] = DEFAULT_MAX_TOKENS_PARAM",
     "OpenAI cache ignores the actual reply-limit field name"),
    ("cache_openai_unused_top_k", "llm_conductor/core/cache.py",
     "wire = build_openai_sampling_payload(payload)",
     "wire = {**build_openai_sampling_payload(payload), 'top_k': payload.get('top_k')}",
     "OpenAI cache hashes a top_k value that HTTP never sends"),
    ("cache_openai_legacy_namespace", "llm_conductor/core/cache.py",
     "payload = {'transport': OPENAI_SAMPLING_CACHE_NAMESPACE, 'parameters': wire}",
     "payload = wire", "OpenAI sampling identity can collide with legacy entries"),
    ("worker_signal_timeout", "llm_conductor/utils.py",
     "and threading.current_thread() is not threading.main_thread()):",
     "and False):", "worker IO uses POSIX signal timeouts"),
    ("atomic_timeout_not_cancelled", "llm_conductor/core/io.py",
     "                    if cancelled:\n                        return",
     "                    if False:\n                        return",
     "timed-out preparation can overwrite a newer file"),
    ("atomic_commit_unlocked", "llm_conductor/core/io.py",
     "                with commit_lock:\n", "                if True:\n",
     "timeout returns while an old replacement can still commit"),
    ("run_heartbeat_not_finalized", "llm_conductor/cli/runner.py",
     "                elif heartbeat.started and not heartbeat.finalized:",
     "                elif False:", "unexpected failures leave heartbeat running"),
    ("preflight_omission_ignored", "llm_conductor/cli/validators.py",
     "            omit_parameters=omit_parameters)", "            omit_parameters=())",
     "preflight sends an excluded reply-length field"),
    ("preflight_omission_identity", "llm_conductor/cli/runner.py",
     "                    'num_predict' in omitted,", "                    False,",
     "preflight conflates stage-specific omissions on a shared endpoint"),
    # (id, file, old, new, description)
    ("unmask_order", "llm_conductor/utils.py", "key=len, reverse=True", "key=len, reverse=False", "unmask: [T1]/[T10] replacement order", True),
    ("mask_counter", "llm_conductor/utils.py", 'marker = f"[{prefix}{counter}]"', 'marker = f"[{prefix}0]"', "mask: marker counter does not increment"),
    ("mask_prefix_ignores_collision", "llm_conductor/utils.py",
     "if not re.search(r'\\[' + re.escape(prefix) + r'\\d+\\]', text):",
     "if True:",
     "mask: prefix selection ignores collision with a literal"),
    ("original_text_after_label", "llm_conductor/l10n/prompt.py",
     "return prompt[:sentence_start] + original_text_block + prompt[sentence_start:]",
     "return prompt + original_text_block",
     "verify: [ORIGINAL] block is inserted after the text label, not before it"),
    ("mask_no_newline", "llm_conductor/constants.py", r"|(?:\n)|", "|", "regex does not mask \\n"),
    ("content_joins_fragments", "llm_conductor/l10n/content.py", "parts.extend((core[previous:start], CONTENT_MASK_REPLACEMENT))", "parts.extend((core[previous:start], ''))", "content eligibility joins text across protection"),
    ("content_gate_disabled", "llm_conductor/l10n/content.py", "return self._required.search(self.eligibility_text(text)) is not None", "return True", "content eligibility ignores the required pattern"),
    ("custom_mask_ignored", "llm_conductor/l10n/request.py", "masked_text, tag_map = mask_tags(core, rules)", "masked_text, tag_map = mask_tags(core)", "model masking ignores the custom content policy"),
    ("profile_content_ignored", "llm_conductor/l10n/processor.py", "rules = runtime_config.get('processing', self.config.processing)", "rules = self.config.processing", "manifest processing uses the bootstrap profile"),
    ("key_no_content", "llm_conductor/core/cache.py", "api_url, sorted(set(allowed_scripts)), content_identity,", "api_url, sorted(set(allowed_scripts)),", "cache key ignores content policy"),
    ("key_no_resource_namespace", "llm_conductor/core/cache.py",
     "        if resource_key is not None:\n            cache_key_data.append",
     "        if False:\n            cache_key_data.append",
     "keyed cache accepts legacy entries for an empty key"),
    ("preview_inputs_unchecked", "llm_conductor/cli/paths.py",
     "        if aliases_input:\n            raise TargetError",
     "        if False:\n            raise TargetError",
     "preview export can overwrite an input or configuration"),
    ("preview_parent_error_unhandled", "llm_conductor/l10n/preview.py",
     "        except OSError as exc:", "        except FileNotFoundError as exc:",
     "preview directory errors bypass heartbeat finalization"),
    ("fragment_origin_unchecked", "llm_conductor/l10n/validation.py", "    if _has_fabricated_fragments(masked_reply, unmasked_reply, tag_map, rules):", "    if False:", "literal inventions bypass fragment-origin validation"),
    ("restored_regions_ignored", "llm_conductor/l10n/validation.py", "    restored = _restored_fragment_spans(masked_reply, tag_map)", "    restored: List[Tuple[int, int]] = []", "relocated protected fragments lose their marker origin"),
    ("dump_char_limit", "llm_conductor/l10n/processor.py", "        return sanitized.encode('utf-8')[:REJECTED_REPLY_LABEL_MAX_BYTES].decode('utf-8', errors='ignore')", "        return sanitized[:REJECTED_REPLY_LABEL_MAX_BYTES]", "dump labels truncate characters instead of UTF-8 bytes"),
    ("key_no_model", "llm_conductor/core/cache.py", "CACHE_KEY_VERSION, operation_type, model, system_prompt,\n            enhanced_prompt, value, sampling_identity,", "CACHE_KEY_VERSION, operation_type, system_prompt,\n            enhanced_prompt, value, sampling_identity,", "cache key without model"),
    ("key_no_prompt", "llm_conductor/core/cache.py", "CACHE_KEY_VERSION, operation_type, model, system_prompt,\n            enhanced_prompt, value, sampling_identity,", "CACHE_KEY_VERSION, operation_type, model, system_prompt,\n            value, sampling_identity,", "cache key without assembled prompt"),
    ("key_no_sampling", "llm_conductor/core/cache.py", "CACHE_KEY_VERSION, operation_type, model, system_prompt,\n            enhanced_prompt, value, sampling_identity,", "CACHE_KEY_VERSION, operation_type, model, system_prompt,\n            enhanced_prompt, value,", "cache key without sampling identity"),
    ("capacity_gt", "llm_conductor/core/cache.py", "while len(self.data) >= self.max_size:", "while len(self.data) > self.max_size:", "eviction: size becomes max_size+1"),
    ("evict_lifo", "llm_conductor/core/cache.py", "cache_key, entry = self.data.popitem(last=False)", "cache_key, entry = self.data.popitem(last=True)", "evicts the fresh entry instead of the oldest"),
    ("expiry_inverted", "llm_conductor/core/cache.py", "if current_time - v['timestamp'] < expiry_seconds:\n                            entry = v", "if current_time - v['timestamp'] > expiry_seconds:\n                            entry = v", "load: expiry inverted"),
    ("no_version_check", "llm_conductor/core/cache.py", "if entry.get('cache_key_version') != CACHE_KEY_VERSION:", "if False:", "load: old key format is accepted"),
    ("no_deepcopy", "llm_conductor/core/cache.py", "value = copy.deepcopy(value)", "pass", "get: without deepcopy"),
    ("deindex_skip", "llm_conductor/core/cache.py", "        self.deindex_key(cache_key, value_hash)\n        return cache_key", "        return cache_key", "eviction does not clean value_index"),
    ("coord_lt", "llm_conductor/core/cache.py", "if version <= self._last_written_version:", "if version < self._last_written_version:", "coordinator: rewrite of the same version"),
    ("glossary_lru_off", "llm_conductor/core/cache.py", "                self._cache.move_to_end(cache_key)\n                self._hits += 1", "                self._hits += 1", "glossary LRU becomes FIFO"),
    ("inherit_priority", "llm_conductor/l10n/context.py", "priority=max(hint.priority - 5, 1)", "priority=hint.priority", "inherited hint without priority demotion"),
    ("hints_sort_asc", "llm_conductor/l10n/context.py", "hints.sort(reverse=True)", "hints.sort()", "hints sorted by ascending priority"),
    ("ancestor_order", "llm_conductor/l10n/context.py", "for ancestor_path in reversed(ancestors):", "for ancestor_path in ancestors:", "inheritance from distant ancestor, not nearest"),
    ("replace_first_marker", "llm_conductor/l10n/prompt.py", "last_pos = text.rfind(marker)", "last_pos = text.find(marker)", "replaces the first marker instead of the last"),
    ("sentence_off_by_one", "llm_conductor/l10n/prompt.py", "        return single_newline + 1", "        return single_newline", "sentence start: off-by-one"),
    ("dedup_by_value", "llm_conductor/l10n/processor.py", "                if cache_key in self._dedup_index:\n                    _, translated = self._dedup_index[cache_key]", "                if value in self._dedup_index:\n                    _, translated = self._dedup_index[value]", "dedup by value (full-key regression)"),
    ("dedup_store_value", "llm_conductor/l10n/processor.py", "self._dedup_index[cache_key] = (path, unmasked_result)", "self._dedup_index[value] = (path, unmasked_result)", "dedup stored under the value"),
    ("verify_no_original", "llm_conductor/l10n/descend.py", "        return original.get(segment)", "        return None", "verification loses the original in a dict"),
    ("list_reversed", "llm_conductor/l10n/processor.py", "            result.append(\n", "            result.insert(0,\n", "list traversal reverses order"),
    ("invalid_verify_masked", "llm_conductor/l10n/processor.py", "                self.config.metrics.record_rejection(operation_type)\n\n                if self.config.circuit_breaker.record_failure(operation_type):\n                    self._log_circuit_breaker_trip(operation_type)\n\n                with self._stats_lock:\n                    self.stats['failed_leaves'] += 1\n\n                error_kind = validation.reason or FAILURE_KIND_REJECTED\n                outcomes.record(\n                    leaf_path, operation_type, make_degraded(value, error_kind)\n                )\n                # Reclassify by attempt id so concurrent leaves cannot race\n                # on “last success” when validation rejects a paid reply.\n                if outcome.usage_attempt_id is not None:\n                    self.config.usage_ledger.mark_attempt_rejected(\n                        outcome.usage_attempt_id, failure_kind=error_kind,\n                    )\n                return value", "                self.config.metrics.record_rejection(operation_type)\n\n                if self.config.circuit_breaker.record_failure(operation_type):\n                    self._log_circuit_breaker_trip(operation_type)\n\n                with self._stats_lock:\n                    self.stats['failed_leaves'] += 1\n\n                error_kind = validation.reason or FAILURE_KIND_REJECTED\n                outcomes.record(\n                    leaf_path, operation_type, make_degraded(value, error_kind)\n                )\n                # Reclassify by attempt id so concurrent leaves cannot race\n                # on “last success” when validation rejects a paid reply.\n                if outcome.usage_attempt_id is not None:\n                    self.config.usage_ledger.mark_attempt_rejected(\n                        outcome.usage_attempt_id, failure_kind=error_kind,\n                    )\n                return outcome.text", "rejected verification returns masked text"),
    ("usage_reject_skipped", "llm_conductor/l10n/processor.py", "                if outcome.usage_attempt_id is not None:\n                    self.config.usage_ledger.mark_attempt_rejected(\n                        outcome.usage_attempt_id, failure_kind=error_kind,\n                    )\n", "", "validation reject leaves usage outcome as success"),
    ("cache_masked_value", "llm_conductor/l10n/processor.py", "operation_type, cache_key, unmasked_result, metadata, source_value=value", "operation_type, cache_key, outcome.text, metadata, source_value=value", "cache stores the masked result (§4.4 invariant)"),
    ("autosave_gt", "llm_conductor/l10n/processor.py", "should_save = self._leaves_since_save >= interval", "should_save = self._leaves_since_save > interval", "autosave at N+1"),
    ("openai_no_max_tokens", "llm_conductor/core/sampling.py", "openai_params[tokens_key] = sampling_params['num_predict']", "pass", "OpenAI: num_predict is not mapped"),
    ("ollama_tokens_swapped", "llm_conductor/core/api_client.py", "prompt_tokens = response_json.get('prompt_eval_count', 0) if has_prompt else 0\n        completion_tokens = response_json.get('eval_count', 0) if has_completion else 0", "prompt_tokens = response_json.get('eval_count', 0) if has_prompt else 0\n        completion_tokens = response_json.get('prompt_eval_count', 0) if has_completion else 0", "Ollama: token counters swapped"),
    ("backoff_linear", "llm_conductor/core/api_client.py", "            else:\n                wait_time = backoff_factor ** attempt\n", "            else:\n                wait_time = backoff_factor * attempt\n", "linear backoff"),
    ("no_strip", "llm_conductor/core/api_client.py", "result_value = parsed.text.strip()", "result_value = parsed.text", "model reply is not stripped"),
    ("openai_no_auth", "llm_conductor/core/api_client.py", "if api_type == 'openai' and isinstance(api_key, str) and api_key.strip():", "if False:", "no Bearer in the request"),
    ("metrics_no_total", "llm_conductor/core/metrics.py", "            metrics['total_requests'] += 1\n\n            if failed:", "            if failed:", "total_requests stops growing"),
    ("cleanup_guard", "llm_conductor/core/shutdown.py",
     "            if self._shutdown_requested:\n                return\n\n            save_caches = self._save_caches",
     "            if False:\n                return\n\n            save_caches = self._save_caches",
     "atexit after a signal saves again"),
    ("shutdown_one_cache", "llm_conductor/cli/runner.py",
     "                (OPERATION_TRANSLATION, OPERATION_VERIFICATION)\n",
     "                (OPERATION_TRANSLATION,)\n",
     "a stop saves only the translation cache"),
    ("stop_still_retries", "llm_conductor/core/api_client.py",
     "    if is_shutdown_requested():\n        raise_if_stop_requested()\n",
     "    if False:\n        raise_if_stop_requested()\n",
     "retry backoff does not stop cooperatively"),
    ("handler_saves_cache", "llm_conductor/core/shutdown.py",
     "    action = _shutdown_manager.note_signal(_signal_name(signum))\n",
     ("    action = _shutdown_manager.note_signal(_signal_name(signum))\n"
      "    if _shutdown_manager._save_caches is not None:\n"
      "        _shutdown_manager._save_caches()\n"),
     "signal handler writes caches while caller locks may be held"),
    ("stop_admission_ignored", "llm_conductor/core/shutdown.py",
     "            if self._generation is not owner._generation or owner._shutdown_requested:",
     "            if self._generation is not owner._generation:",
     "a worker admits HTTP after an accepted stop"),
    ("stop_usage_lost", "llm_conductor/core/api_client.py",
     "            if exc.attempt_started:\n",
     "            if False:\n",
     "an abandoned started HTTP attempt disappears from usage"),
    ("stop_preflight_error_wins", "llm_conductor/cli/runner.py",
     "                raise_if_stop_requested()\n                if not available:",
     "                if not available:",
     "a failed preflight hides the accepted stop"),
    ("stop_first_finalization_forced", "llm_conductor/core/shutdown.py",
     "            if self._phase == STOP_PHASE_RUNNING:",
     "            if self._phase == STOP_PHASE_RUNNING and not self._finalizing:",
     "the first stop aborts normal finalization"),
    ("stop_terminal_heartbeat_stale", "llm_conductor/cli/heartbeat.py",
     "            signal_name = stop_signal() if stop_signal is not None else None",
     "            signal_name = None",
     "a stop during terminal heartbeat IO leaves completed status"),
    ("heartbeat_leaf_publication", "llm_conductor/cli/heartbeat.py",
     "            self._last_progress_at = _timestamp()",
     "            self._last_progress_at = _timestamp()\n            self._request_unlocked()",
     "leaf updates request disk publication"),
    ("heartbeat_io_holds_state", "llm_conductor/cli/heartbeat.py",
     "                self._publish(snapshot)",
     "                with self._lock:\n                    self._publish(snapshot)",
     "slow heartbeat IO blocks leaf state updates"),
    ("heartbeat_urgent_not_woken", "llm_conductor/cli/heartbeat.py",
     "        self._requested += 1\n        self._wake.set()",
     "        self._requested += 1",
     "urgent events fail to wake the writer"),
    ("heartbeat_zero_has_no_writer", "llm_conductor/cli/heartbeat.py",
     "            while not self._stop.is_set() and not is_forced_stop():",
     "            while self._interval_sec > 0 and not self._stop.is_set() and not is_forced_stop():",
     "zero seconds disables urgent publication too"),
    ("heartbeat_terminal_not_waited", "llm_conductor/cli/heartbeat.py",
     "            self._wait_for_attempt(generation)\n            if self._aborted.is_set()",
     "            # terminal attempt is not awaited\n            if self._aborted.is_set()",
     "terminal signal correction runs before publication finishes"),
    ("heartbeat_late_updates", "llm_conductor/cli/heartbeat.py",
     "                    self._terminal = True", "                    self._terminal = False",
     "normal state changes can enter the terminal snapshot"),
    ("heartbeat_catchup_ticks", "llm_conductor/cli/heartbeat.py",
     "deadline = self._clock() + self._interval_sec if self._interval_sec > 0 else None",
     "deadline = (deadline if deadline is not None else self._clock()) + self._interval_sec if self._interval_sec > 0 else None",
     "slow IO accumulates missed timer periods"),
    ("heartbeat_timer_moves_progress", "llm_conductor/cli/heartbeat.py",
     "                self._publish(snapshot)",
     "                snapshot['last_progress_at'] = _timestamp()\n                self._publish(snapshot)",
     "timer publication invents leaf progress"),
    ("heartbeat_corrected_abort_ignored", "llm_conductor/cli/heartbeat.py",
     "            if not self._aborted.is_set() and not is_forced_stop():",
     "            if True:",
     "abort after corrected terminal IO still waits for the state lock"),
    ("upgrade_heartbeat_mixed_skipped", "llm_conductor/cli/migrate.py",
     "        self.legacy_heartbeat = 'interval' in self.conductor.get('heartbeat', {})",
     "        self.legacy_heartbeat = False",
     "legacy heartbeat cannot migrate with a current profile"),
    ("upgrade_heartbeat_new_default", "llm_conductor/migration_legacy.py",
     "    del heartbeat['interval']",
     "    heartbeat['interval_sec'] = 5\n    del heartbeat['interval']",
     "migration replaces the effective source timer with the new default"),
    ("openai_key_optional", "llm_conductor/config.py", "if self.api_type == 'openai' and not self.api_key:", "if False:", "openai without a key passes validation"),
    ("stage_transport_swap", "llm_conductor/config.py",
     "return self.openai if self.api.api_type == 'openai' else self.ollama",
     "return self.ollama if self.api.api_type == 'openai' else self.openai",
     "runtime selects the inactive transport sampling table"),
    ("language_setup_ignored", "llm_conductor/config.py",
     "        stage.require_ready(operation)", "        pass",
     "an unconfigured selected stage reaches HTTP"),
    ("openai_stop_limit_inclusive", "llm_conductor/config.py",
     "len(translation_config.stop) > MAX_OPENAI_STOP_SEQUENCES",
     "len(translation_config.stop) >= MAX_OPENAI_STOP_SEQUENCES",
     "OpenAI rejects exactly the permitted number of stop sequences"),
    ("legacy_profile_guard_removed", "llm_conductor/config.py",
     "        _reject_legacy_profile(llm_doc, llm_source or LLM_CONFIG_FILENAME)",
     "        pass",
     "removed profile settings lose the explicit migration diagnostic"),
    ("default_sampling_omissions_lost", "llm_conductor/schema.py",
     "Setting(item.key, item.kind, omitted, item.description)",
     "Setting(item.key, item.kind, (), item.description)",
     "new profiles unexpectedly send excluded sampling parameters"),
    ("num_ctx_unchecked", "llm_conductor/cli/validators.py", "if 'num_ctx' in runtime_config and runtime_config['num_ctx'] <= 0:", "if False:", "num_ctx <= 0 is skipped"),
    ("atomic_no_cleanup", "llm_conductor/core/io.py", "                if os.path.exists(temp_path):\n                    try:\n                        os.unlink(temp_path)", "                if False:\n                    try:\n                        os.unlink(temp_path)", "failed write leaves a .tmp behind"),
    ("atomic_file_sync_skipped", "llm_conductor/core/io.py", "                    if sync:\n                        os.fsync(tmp_file.fileno())", "                    if False:\n                        os.fsync(tmp_file.fileno())", "durable writes skip file synchronization"),
    ("atomic_directory_sync_skipped", "llm_conductor/core/io.py", "                        self._sync_parent_directory(dir_name)", "                        pass", "durable writes skip parent directory synchronization"),
    ("atomic_replace_rename", "llm_conductor/core/io.py", "                os.replace(temp_path, file_path)", "                os.rename(temp_path, file_path)", "atomic writes use platform-dependent rename semantics"),
    ("atomic_size_zero", "llm_conductor/core/io.py", "                    written_size = os.fstat(tmp_file.fileno()).st_size", "                    written_size = 0", "size diagnostics ignore serialized bytes"),
    ("durability_as_oserror", "llm_conductor/exceptions.py", "class FileDurabilityError(FileOperationError):", "class FileDurabilityError(OSError):", "post-replacement durability failures enter ordinary IO retry"),
    ("cache_durability_freshness", "llm_conductor/core/cache.py", "            except FileDurabilityError:\n                self._last_written_version = version\n                raise", "            except FileDurabilityError:\n                raise", "older cache snapshots overwrite a replacement after directory sync failure"),
    ("heartbeat_durable", "llm_conductor/cli/heartbeat.py", "                sync=False,\n", "                sync=True,\n", "heartbeat requests durable storage on every update"),
    ("depth_off", "llm_conductor/l10n/processor.py", "if current_depth > self.max_recursion_depth:", "if current_depth > self.max_recursion_depth + 1:", "depth limit is 1 too high"),
    ("unmask_silent_debug", "llm_conductor/utils.py", "if missing_markers and config.is_debug_mode:", "if False:", "lost markers are not logged"),
    ("glossary_by_translation", "llm_conductor/l10n/request.py", "glossary_string = build_glossary_string(original_data, dict(glossary), config)", "glossary_string = build_glossary_string(value, dict(glossary), config)", "verification glossary keyed off the translation"),
    # Configuration layer: strict TOML schema, key lookup, path anchoring, init.
    ('schema_unknown_ignored', 'llm_conductor/schema.py', 'errors.append(f"unknown key \'{key}\' in {location}{self._suggestion(key, known)}")', '(f"unknown key \'{key}\' in {location}{self._suggestion(key, known)}")', 'unknown TOML keys are silently accepted'),
    ('context_array_unknown', 'llm_conductor/schema.py', '                setting = array.find(key)\n                if setting is None:\n                    errors.append(f"unknown key \'{key}\' in {where}{self._suggestion(key, known)}")', '                setting = array.find(key)\n                if setting is None:\n                    (f"unknown key \'{key}\' in {where}{self._suggestion(key, known)}")', 'unknown context fields are silently accepted'),
    ('context_template_unknown', 'llm_conductor/schema.py', '                setting = table_map.find(key)\n                if setting is None:\n                    errors.append(f"unknown key \'{key}\' in {where}{self._suggestion(key, known)}")', '                setting = table_map.find(key)\n                if setting is None:\n                    (f"unknown key \'{key}\' in {where}{self._suggestion(key, known)}")', 'unknown context fields are silently accepted'),
    ("schema_bool_as_int", "llm_conductor/schema.py", "        if isinstance(value, bool):\n            return False\n", "", "true/false accepted where a number is expected"),
    ("key_env_ignored", "llm_conductor/config.py", "api_key = env_key if env_key.strip() else api[\"key\"]", "api_key = api[\"key\"]", "key_env is never consulted"),
    ("dir_not_anchored", "llm_conductor/config.py", "return os.path.normpath(os.path.join(base_dir, path))", "return path", "cache/log dirs resolved from the cwd again"),
    ("glossary_size_unchecked", "llm_conductor/config.py", "if self.glossary_patterns_cache_max_size <= 0:", "if False:", "glossary_patterns_max_size = 0 passes validation"),
    ("limits_timeout_ignored", "llm_conductor/config.py", "            timeout=config_data.limits.file_operation_timeout,\n", "", "[limits].file_operation_timeout has no effect"),
    ("llm_next_to_app_dir", "llm_conductor/cli/locations.py", "else os.path.join(os.path.dirname(conductor_path), LLM_CONFIG_FILENAME))", "else os.path.join(app_dir, LLM_CONFIG_FILENAME))", "default llm.toml ignores LLMC_CONFIG"),
    ("init_overwrites", "llm_conductor/cli/init.py", "        if os.path.exists(path):\n", "        if False:\n", "init overwrites an existing profile"),
    # The run command: stages, cache switches, manifests, locks, exit codes.
    ("preflight_always", "llm_conductor/cli/runner.py", "        if not config.preflight.check_availability:", "        if False:", "[preflight].check_availability is ignored"),
    ("stage_verify_uses_source", "llm_conductor/cli/verification_input.py", "        data = self._read_json(translated_path, \"translated data\")", "        data = source", "--stage verify proofreads the English source"),
    ("first_stage_cache_unsaved", "llm_conductor/cli/runner.py",
     "            saved = [self._config.cache_manager.save(operation) for operation in operations]",
     "            saved = [self._config.cache_manager.save(operation) for operation in operations[1:]]",
     "the cache of the first stage is not saved"),
    ("file_failure_stops_run", "llm_conductor/cli/runner.py", "            logger.error(f\"{entry.relative_path}: {e}\")\n            return FileOutcome(entry, FileStatus.FAILED)", "            raise", "a failed file aborts the whole run"),
    ("file_ratio_ignored", "llm_conductor/cli/runner.py", "            if ratio > threshold:", "            if False:", "failed files never fail the run"),
    ("cache_not_locked", "llm_conductor/cli/runner.py", "        if self._config.cache_enabled:\n            cache_lock =", "        if False:\n            cache_lock =", "the cache directory is not locked"),
    ("no_cache_ignored", "llm_conductor/cli/main.py", "cache_enabled=False if args.no_cache else None,", "cache_enabled=None,", "--no-cache has no effect"),
    ("disabled_cache_saved", "llm_conductor/core/cache.py", "        if not self.persistent:\n            return True\n\n        cache_filename", "        cache_filename", "a disabled cache is still written"),
    ("glossary_from_cwd", "llm_conductor/cli/glossary.py", "candidate = os.path.join(target.directory, GLOSSARY_FILENAME)", "candidate = GLOSSARY_FILENAME", "the implicit glossary is read from the cwd again"),
    ("manifest_escape", "llm_conductor/cli/paths.py", "    if os.path.normcase(source_path) == os.path.normcase(base_dir) or not is_inside(source_path, base_dir):", "    if os.path.normcase(source_path) == os.path.normcase(base_dir):", "manifest paths may leave the manifest directory"),
    ("manifest_base_not_normalized", "llm_conductor/cli/paths.py", "    base_dir = os.path.abspath(base_dir)\n", "", "base directory aliases bypass self-path rejection"),
    ("result_identity_unchecked", "llm_conductor/cli/targets.py", "            host_relative_path(self.relative_path)\n", "            pass\n", "unsafe file identities reach the result layout"),
    ("host_identity_unchecked", "llm_conductor/core/paths.py", "        raise ValueError(\n            \"Expected a non-empty relative file path without roots, drive prefixes or dot components\")", "        return portable_relative_path(portable)", "unsafe host-relative paths are accepted"),
    ("manifest_absolute", "llm_conductor/cli/paths.py", "    if drive or MANIFEST_DRIVE_PATTERN.match(portable) or os.path.isabs(portable) or portable.startswith('/'):", "    if False:", "absolute manifest paths are accepted"),
    ("manifest_duplicates", "llm_conductor/cli/run_manifest.py", "            if original_key in first_original:", "            if False:", "duplicate manifest entries are accepted"),
    ("inside_by_prefix", "llm_conductor/cli/paths.py", "        return os.path.commonpath([path_key, dir_key]) == dir_key", "        return path_key.startswith(dir_key)", "a common string prefix counts as containment"),
    ("result_overlap_unchecked", "llm_conductor/cli/main.py", "    layout.check_disjoint(target)\n", "", "inputs inside result/ may be overwritten"),
    ("lock_over_content", "llm_conductor/constants.py", "LOCK_REGION_OFFSET = 0x7FFFFFF0", "LOCK_REGION_OFFSET = 0", "the Windows lock covers the file content (POSIX: equivalent)"),
    ("interrupt_is_exception", "llm_conductor/exceptions.py", "class RunInterrupted(BaseException):", "class RunInterrupted(Exception):", "Ctrl+C is swallowed by the degradation `except Exception`"),
    ("interrupt_exit_zero", "llm_conductor/cli/main.py", "        code = EXIT_INTERRUPTED\n    except Exception", "        code = EXIT_SUCCESS\n    except Exception", "an interrupted run exits with 0"),
    ("ratio_beats_breaker", "llm_conductor/constants.py", "    EXIT_CONSECUTIVE_FAILURES,\n    EXIT_FAILURE_RATIO_EXCEEDED,", "    EXIT_FAILURE_RATIO_EXCEEDED,\n    EXIT_CONSECUTIVE_FAILURES,", "exit code priority: 5 wins over 6"),
    ("review_unchanged_overwrites", "llm_conductor/core/review.py",
     "            if leaf.value == answer:\n                continue",
     "            if False:\n                continue",
     "an unchanged canonical value still rewrites the row"),
    ("review_sibling_not_updated", "llm_conductor/core/review.py",
     "        for leaf in by_key.get(cache_key, []):",
     "        for leaf in [leaf for leaf in by_key.get(cache_key, []) if any(edit.leaf.relative_path == leaf.relative_path and edit.leaf.stage == leaf.stage and edit.leaf.leaf_path == leaf.leaf_path for edit in edits)]:",
     "a sibling with the same cache key keeps the old answer"),
    ("review_verification_kept", "llm_conductor/core/review.py",
     "        if dependent is not None and dependent.input_kind != INPUT_FROZEN_DRAFT:\n            deletes.append(LeafDelete(relative_path, STAGE_REDACTED, leaf_path))",
     "        if False:\n            deletes.append(LeafDelete(relative_path, STAGE_REDACTED, leaf_path))",
     "a changed translation leaves its verification row in place"),
    ("review_continue_warms_disabled_cache", "llm_conductor/cli/runner.py",
     "                if config.cache_enabled:",
     "                if True:",
     "continue writes accepted answers into a disabled cache"),
    ("review_import_writes_cache", "llm_conductor/cli/review.py",
     "                store.apply_review(plan)",
     "                store.apply_review(plan)\n                config.cache_manager.save(OPERATION_TRANSLATION)",
     "save of the non-persistent review cache has no disk effects", True),
    ("review_identity_by_source_text", "llm_conductor/cli/review.py",
     "    if request.cache_key != record.cache_key:",
     "    if current != record.source:",
     "a review edit is matched by leaf text instead of the full cache key"),
    ("review_result_lock_skipped", "llm_conductor/cli/review.py",
     "        locks.enter_context(FileLock(\n            os.path.join(result_root, CACHE_LOCK_FILENAME), create=True,\n        ))",
     "        pass",
     "export or import opens a work without the result lock"),
    ("review_unchanged_classified_as_edit", "llm_conductor/core/review.py",
     "        if record.answer == record.baseline:", "        if False:",
     "unchanged records conflict with newer accepted state"),
    ("review_immutable_text_unchecked", "llm_conductor/cli/review.py",
     "    if current is None or current != record.source or original != record.reference:",
     "    if current is None:", "edited source/reference fields are silently accepted"),
    ("review_draft_input_ignored", "llm_conductor/cli/work_inputs.py",
     "        if entry.draft_path is not None:", "        if False:",
     "review uses a translated view instead of the explicit draft"),
    ("review_input_digest_ignored", "llm_conductor/cli/work_inputs.py",
     "        if leaf.input_digest and (source is None or leaf_input_digest(source) != leaf.input_digest):",
     "        if False:", "changed input text is indexed under an old accepted request key"),
    ("review_fragment_counts_ignored", "llm_conductor/l10n/validation.py",
     "    if (Counter(tag_map.values()) != Counter(fragments)\n            or _has_fabricated_fragments(masked, answer, tag_map, rules)):",
     "    if False:", "a human answer can lose or duplicate protected fragments"),
    ("resume_metadata_backfill_skipped", "llm_conductor/core/resume.py",
     "                    input_digest=existing.input_digest or leaf_input_digest(input_text),",
     "                    input_digest=existing.input_digest,",
     "migrated accepted leaves can never become reviewable"),
    ("review_cache_false_ignored", "llm_conductor/cli/runner.py",
     "                if not cache_manager.save(operation_type):\n                    raise FileOperationError(f\"Could not save {operation_type} cache\")",
     "                cache_manager.save(operation_type)",
     "cache-save False is reported as successful reconciliation"),
    ("review_new_leaf_loses_provenance", "llm_conductor/l10n/processor.py",
     "origin=PROGRESS_ORIGIN_IMPORT if resumed == canonical else PROGRESS_ORIGIN_RESUME,",
     "origin=PROGRESS_ORIGIN_RESUME,", "new canonical leaves lose their import provenance"),
    ("review_file_identity_unchecked", "llm_conductor/core/review.py",
     "        host_relative_path(relative_path)", "        pass",
     "review accepts rooted, drive-prefixed or traversing file identities"),
    ("audit_foreign_key_matches", "llm_conductor/cli/resume_audit.py",
     "            and stored.cache_key == request.cache_key",
     "            and True",
     "a changed leaf cache key is reported as a confirmed resume match"),
    ("audit_unknown_translation_hashed", "llm_conductor/cli/resume_audit.py",
     ("        if isinstance(value, _UnknownTranslation):\n"
      "            tally.undetermined += 1\n"
      "            return\n"),
     ("        if isinstance(value, _UnknownTranslation):\n"
      "            value = original if isinstance(original, str) else \"\"\n"),
     "an unknown verification input is hashed as the original text"),
    ("audit_draft_gets_accepted_overlay", "llm_conductor/cli/verification_input.py",
     ("        if entry.draft_path is not None:\n"
      "            return self._read_json(entry.draft_path, \"draft data\")\n"),
     ("        if entry.draft_path is not None:\n"
      "            data = self._read_json(entry.draft_path, \"draft data\")\n"
      "            if saved is not None:\n"
      "                overlay = {path: leaf.value for path, leaf in saved.leaves.items()}\n"
      "                data = overlay_resume_values(data, overlay)\n"
      "            return data\n"),
     "a verify draft is replaced by accepted translation before the audit"),
    ("audit_unvisited_stored_path_is_a_miss", "llm_conductor/cli/resume_audit.py",
     ("    walk(data, original_data, KeyPath(segments=()), 0)\n"
      "    return tally\n"),
     ("    walk(data, original_data, KeyPath(segments=()), 0)\n"
      "    if record_matches:\n"
      "        for leaf_path in leaves:\n"
      "            tally.misses += 1\n"
      "    return tally\n"),
     "stored paths outside the current tree are reported as resume misses"),
    ("audit_preview_limit_narrows", "llm_conductor/cli/main.py",
     "        if args.continue_stage:\n",
     "        if args.continue_stage and args.preview_limit is None:\n",
     "a preview limit skips the resume audit"),
    ("summary_resume_called_cache_hit", "llm_conductor/config.py",
     'f"  {label}: resume {row[\'resume\']}, cache hits {row[\'cache_hit\']}, "',
     'f"  {label}: resume {row[\'cache_hit\']}, cache hits {row[\'cache_hit\']}, "',
     "the stage summary labels resumed leaves as cache hits"),
    ("summary_attempts_from_leaf_metrics", "llm_conductor/config.py",
     "            attempts = row['api_attempts']",
     "            attempts = self.metrics.get_snapshot().get(operation, {}).get('total_requests', 0)",
     "HTTP retries disappear because the summary counts leaf calls"),
    ("audit_opens_progress_writable", "llm_conductor/core/progress.py",
     ("        connection = _connect_readonly(db_path, file_ops)\n"
      "        ready = False\n"),
     ("        connection = file_ops.open_sqlite(db_path)\n"
      "        ready = False\n"),
     "the resume audit opens the progress database for writing"),
    ("continue_logs_reusing", "llm_conductor/core/resume.py",
     'f"--continue: loaded {len(self._prior)} candidate leaf(ves) "',
     'f"--continue: reusing {len(self._prior)} accepted leaf(ves) "',
     "continue claims leaves are reused before their keys are checked"),
    ("mismatch_hides_named_component", "llm_conductor/core/resume.py",
     "            names=tuple(names), details=tuple(details), cause_unavailable=False,",
     "            names=tuple(names), details=tuple(details), cause_unavailable=True,",
     "a known component change is reported as an unavailable cause"),
    ("audit_canonical_answer_ignored", "llm_conductor/cli/resume_audit.py",
     ("            resolve_resume_value(request.cache_key, candidate, canonical_imports,\n"
      "                                 accepts=accepts if check is not None else None)"),
     "            candidate", "audit projects a local answer instead of the canonical import"),
    ("audit_fresh_canonical_ignored", "llm_conductor/cli/resume_audit.py",
     "        record_matches=snapshot.header is not None or bool(canonical_imports),",
     "        record_matches=snapshot.header is not None,",
     "audit ignores canonical answers when the local stage has no header"),
    ("resume_canonical_precedence_lost", "llm_conductor/core/resume.py",
     "    return canonical_imports.get(cache_key, candidate)",
     "    return candidate", "continue ignores canonical imported answers"),
    ("pilot_location_unchecked", "llm_conductor/core/progress.py",
     "        if loaded.stage != item.stage or loaded.relative_path != item.relative_path:",
     "        if False:", "audit and migration trust misplaced pilot indexes"),
    ("audit_late_progress_error_escapes", "llm_conductor/cli/resume_audit.py",
     "        except (ProgressError, FileOperationError) as exc:",
     "        except FileOperationError as exc:", "late snapshot failures become internal errors"),
    ("audit_sqlite_work_error_escapes", "llm_conductor/core/progress.py",
     '                raise ProgressError(f"Cannot read accepted work from {self._db_path}: {exc}") from exc',
     "                raise", "SQLite read failures escape the progress boundary"),
    ("writable_schema_columns_unchecked", "llm_conductor/core/progress.py",
     "            _require_readable_schema(self._conn)", "            pass",
     "a writable open accepts a schema missing required columns"),
    ("zero_version_columns_unchecked", "llm_conductor/core/progress.py",
     "                _require_schema_columns(self._conn)", "                pass",
     "a malformed version-zero database is marked current before validation"),
    ("export_uses_strict_request_recovery", "llm_conductor/cli/review.py",
     "        texts = inputs.resolve_for_export(leaf)", "        texts = inputs.resolve(leaf)",
     "a stale verification or unselected file blocks whole-work export"),
    ("export_unselected_source_unprotected", "llm_conductor/cli/review.py",
     "            package_path,\n            input_paths=[inputs.export_source_path(path) for path in committed_files]",
     "            package_path,\n            input_paths=[]", "a package overwrites an unselected source in the same work"),
    ("review_export_selection_unioned", "llm_conductor/cli/review.py",
     "                    and (not stages or leaf.stage in stages)]",
     "                    or (not stages or leaf.stage in stages)]",
     "export selects records matching either dimension instead of both"),
    ("review_export_only_last_selector", "llm_conductor/cli/main.py",
     "files=frozenset(args.file), stages=frozenset(args.stage)",
     "files=frozenset(args.file[-1:]), stages=frozenset(args.stage[-1:])",
     "export drops earlier values of a repeatable selector"),
    ("review_preview_unselected_source_unprotected", "llm_conductor/cli/review.py",
     "                input_paths=[inputs.export_source_path(path) for path in committed_files]",
     "                input_paths=[]",
     "the preview report can overwrite an unselected original in the same work"),
    ("review_preview_writes_progress", "llm_conductor/cli/review.py",
     "if not dry_run and (plan.updates or plan.deletes):",
     "if plan.updates or plan.deletes:",
     "a dry-run applies the plan and rewrites accepted progress"),
    ("review_preview_write_deadline", "llm_conductor/cli/main.py",
     "write_json_atomic(preview_output, document, sync=False, use_timeout=False)",
     "write_json_atomic(preview_output, document, sync=False)",
     "a preview file can replace the previous report and still return a timeout"),
    ("verify_committed_provenance_ignored", "llm_conductor/cli/verification_input.py",
     "        if saved is not None and saved.header is not None:", "        if False:",
     "standalone verification trusts stale sidecar gates instead of committed progress"),
    ("verify_stale_input_accepted", "llm_conductor/cli/verification_input.py",
     "                compatible = leaf.input_digest == leaf_input_digest(original)",
     "                compatible = True", "a committed translation hides a changed original"),
    ("shutdown_sidecar_not_published", "llm_conductor/l10n/processor.py",
     "                    on_shutdown_checkpoint()", "                    pass",
     "graceful checkpoint does not publish translation provenance"),
    ("forced_terminal_heartbeat_started", "llm_conductor/cli/runner.py",
     "                if is_forced_stop():\n                    heartbeat.abort()",
     "                if False:\n                    heartbeat.abort()",
     "forced finalization still enters heartbeat saves"),
    ("heartbeat_abort_waits_for_lock", "llm_conductor/cli/heartbeat.py",
     "        self._aborted.set()",
     "        with self._lock:\n            self._aborted.set()",
     "forced heartbeat abort blocks on its current writer"),
    ("forced_problem_update_pulse_kept", "llm_conductor/cli/runner.py",
     "                if is_forced_stop() and not heartbeat.finalized:",
     "                if False:",
     "a forced signal during heartbeat metadata leaves its pulse active"),
    ("empty_translation_provenance_lost", "llm_conductor/l10n/processor.py",
     "            config.leaf_outcomes.mark_translation_started()",
     "            pass",
     "a stop before the first leaf lets originals enter standalone verification"),
    ("tag_nesting_crossed", "llm_conductor/l10n/tag_nesting.py",
     "                if closing != expected:", "                if False:",
     "crossed closing tags bypass the stack comparison"),
    ("tag_nesting_unclosed", "llm_conductor/l10n/tag_nesting.py",
     "        if stack:\n            name, position", "        if False:\n            name, position",
     "open tags at the end of the leaf are accepted"),
    ("tag_nesting_void_override", "llm_conductor/l10n/tag_nesting.py",
     "for name in config.void_tags", "for name in ()",
     "configured standalone tags are ignored"),
    ("tag_nesting_source_gate", "llm_conductor/l10n/tag_nesting.py",
     "        if problem is None:\n            return self",
     "        if True:\n            return self",
     "an inherited source defect is treated as an answer rejection"),
    ("tag_nesting_reply_unchecked", "llm_conductor/l10n/validation.py",
     "    if tag_nesting is not None and (problem := tag_nesting.problem(unmasked_reply)) is not None:",
     "    if False and (problem := None):",
     "fresh replies can bypass active tag checks"),
    ("tag_nesting_resume_unchecked", "llm_conductor/l10n/processor.py",
     "resumed, self._canonical_imports, accepts=accepts_saved,",
     "resumed, self._canonical_imports,",
     "canonical and local progress bypass active tag checks"),
    ("tag_nesting_cache_unchecked", "llm_conductor/l10n/processor.py",
     "if accepts_saved is not None and not accepts_saved(sanitized_result, PROGRESS_ORIGIN_CACHE):",
     "if False:",
     "persisted cache hits bypass active tag checks"),
    ("tag_nesting_cache_rejected_hit", "llm_conductor/core/cache.py",
     "            if decoded is None:\n                op.misses += 1",
     "            if False:\n                op.misses += 1",
     "an unusable cached reply counts as a hit"),
    ("tag_nesting_warm_unchecked", "llm_conductor/cli/runner.py",
     "if tag_nesting is not None and tag_nesting.problem(source) is None:",
     "if False:",
     "rejected progress is copied to the response cache before processing"),
    ("tag_nesting_audit_unchecked", "llm_conductor/cli/resume_audit.py",
     "accepts=accepts if check is not None else None", "accepts=None",
     "the audit confirms answers the real resume rejects"),
    ("tag_nesting_review_unchecked", "llm_conductor/cli/review.py",
     "        tag_nesting=tag_nesting,", "        tag_nesting=None,",
     "review import can accept an editor's crossed tags"),
    ("tag_nesting_verify_unchecked", "llm_conductor/cli/verification_input.py",
     "                require_usable_translation(self._tag_nesting, original, translated, location)",
     "                pass",
     "standalone verification uses an older structurally broken translation"),
    ("tag_nesting_verify_ignores_gate", "llm_conductor/cli/verification_input.py",
     "                if disposition is not LeafDisposition.PROCEED:",
     "                if False:",
     "standalone verification checks the nesting of excluded leaves"),
    ("tag_nesting_review_input_unchecked", "llm_conductor/cli/review.py",
     "if (self._tag_nesting is not None and record.stage == STAGE_REDACTED",
     "if (False and record.stage == STAGE_REDACTED",
     "review accepts verification edits for an unusable previous translation"),
    ("tag_nesting_shutdown_unchecked", "llm_conductor/core/resume.py",
     "        try:\n            self._discard_invalid_unvisited()\n            self.commit()",
     "        try:\n            self.commit()",
     "a graceful stop publishes an unvisited prior without structural validation"),
]


def _prepare_copy(work: Path) -> None:
    for name in COPIED_DIRS:
        shutil.copytree(REPO / name, work / name, ignore=shutil.ignore_patterns("__pycache__"))
    for name in COPIED_FILES:
        shutil.copy2(REPO / name, work / name)


def _discard_bytecode(path: Path) -> None:
    """Invalidate only this module's caches, including optimization variants."""
    for cached in (path.parent / '__pycache__').glob(f'{path.stem}.*.pyc'):
        cached.unlink(missing_ok=True)


def _run_mutant(work: Path, rel: str, old: str, new: str, priority: str = ""):
    """Return (status, first failed check)."""
    path = work / rel
    original = path.read_text(encoding="utf-8")
    if original.count(old) != 1:
        return "SKIP", f"pattern found {original.count(old)} time(s)"
    path.write_text(original.replace(old, new), encoding="utf-8")
    try:
        _discard_bytecode(path)
        return _run_pytest(work, priority=priority or Path(rel).stem)
    finally:
        path.write_text(original, encoding="utf-8")
        _discard_bytecode(path)


def _run_pytest(work: Path, *, priority: str = ""):
    """Run the copied suite and classify its verdict."""
    with tempfile.TemporaryDirectory(prefix="llmc-pytest-", ignore_cleanup_errors=True) as report_dir:
        report_path = Path(report_dir) / "results.xml"
        # Catch command regressions before expensive packaging checks. Every
        # non-live tier remains selected, including for the unmutated baseline.
        tiers = ["tests/unit", "tests/system", "tests/integration"] if (work / "tests/unit").is_dir() else []
        if priority and tiers:
            files = [path for tier in tiers for path in sorted((work / tier).rglob("test_*.py"))]
            # Stable ordering keeps all selected tests exactly once; only their
            # order changes so -x can detect component regressions sooner.
            related = {
                'api_client': ('http_wait', 'api_call', 'api_clients'),
                'shutdown': ('shutdown', 'signals', 'http_wait', 'soft_stop', 'resume'),
                'runner': ('undo_import', 'soft_stop', 'pipeline', 'resume'),
                'cache': ('cache_memory', 'cache_manager', 'undo_import'),
                'heartbeat': ('heartbeat', 'soft_stop'),
                'legacy_resume': ('resume', 'progress'),
                'processor': ('processor', 'soft_stop', 'resume'),
                'progress': ('review_v2', 'progress', 'resume', 'review'),
                'migration': ('migration_contract', 'state_migration'),
                'migration_proof': ('migration_contract',),
                'migration_types': ('state_migration',),
                'migration_guard': ('state_migration',),
                'migration_transaction': ('state_migration',),
                'progress_review': ('review_v2', 'undo_import', 'review_store'),
                'review': ('review_scaling', 'review_journal', 'review', 'undo_import', 'review_v2'),
                'review_journal': ('review_journal', 'review_v2', 'undo_import'),
                'cache_reconcile': ('review_v2', 'undo_import'),
                'main': ('review_selection', 'cli_subprocess', 'pipeline', 'soft_stop'),
                'validators': ('api_call', 'pipeline'),
                'sampling': ('api_clients', 'api_call', 'cache_memory'),
                'locking': ('locking', 'pipeline'),
                'exceptions': ('signals', 'soft_stop', 'pipeline'),
                'constants': ('exit_status', 'content', 'pipeline'),
            }.get(priority, (priority,))
            files.sort(key=lambda path: next(
                (index for index, name in enumerate(related)
                 if path.stem == f"test_{name}" or path.stem.startswith(f"test_{name}_")),
                len(related),
            ))
            tiers = [path.relative_to(work).as_posix() for path in files]
        try:
            result = subprocess.run(
                [sys.executable, "-m", "pytest", *tiers, "-x", "-q", "-p", "no:cacheprovider",
                 "-m", "not live and not meta", "--basetemp", str(Path(report_dir) / "tmp"),
                 "--junitxml", str(report_path)],
                cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=300, check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return "HARNESS_ERROR", str(exc)
        if result.returncode == 0:
            return "SURVIVED", ""
        diagnostics = f"pytest exit {result.returncode}:\n{result.stdout}\n{result.stderr}".strip()
        if result.returncode != 1:
            return "HARNESS_ERROR", diagnostics
        try:
            report = ET.fromstring(safe_read_file(
                str(report_path), "pytest report", FileOperations(), as_text=True,
            ))
        except (ET.ParseError, FileOperationError) as exc:
            return "HARNESS_ERROR", f"{exc}\n{diagnostics}"
        failures = report.findall(".//failure")
        if (report.find(".//error") is not None or not failures
                or any(failure.get("message", "").startswith(("ImportError:", "ModuleNotFoundError:"))
                       for failure in failures)):
            return "HARNESS_ERROR", diagnostics
        failed = next((ln[len("FAILED "):] for ln in result.stdout.splitlines()
                       if ln.startswith("FAILED ")), failures[0].get("message", "test failure"))
        return "KILLED", failed.split(" - ")[0] if priority else diagnostics


def main(selected) -> int:
    mutants = [m for m in MUTANTS if not selected or m[0] in selected]
    unexpected = []
    with tempfile.TemporaryDirectory(prefix="llmc-mutants-") as tmp:
        work = Path(tmp)
        _prepare_copy(work)
        baseline, detail = _run_pytest(work)
        if baseline != "SURVIVED":
            print(f"HARNESS_ERROR baseline: unmutated copy did not pass\n{detail}")
            return 1
        print("Baseline: unmutated copy passed")
        for mutant_id, rel, old, new, description, *rest in mutants:
            equivalent = bool(rest and rest[0])
            priority = ''
            if mutant_id.startswith('upgrade_'):
                priority = 'migration'
            elif mutant_id.startswith('tag_nesting_'):
                priority = 'tag_nesting'
            status, detail = _run_mutant(work, rel, old, new, priority)
            label = status + (" (equivalent)" if equivalent and status == "SURVIVED" else "")
            print(f"{label:26} {mutant_id:24} {description}  {detail}")
            if status in {"SKIP", "HARNESS_ERROR"} or (status == "SURVIVED" and not equivalent):
                unexpected.append(mutant_id)

    killed_total = len(mutants) - len(unexpected)
    print(f"\nMutations: {len(mutants)}; unexpectedly survived, skipped or harness errors: {unexpected or 'none'}")
    print(f"Killed or expected survivors: {killed_total}/{len(mutants)}")
    return 1 if unexpected else 0


if __name__ == "__main__":
    sys.exit(main(set(sys.argv[1:])))
