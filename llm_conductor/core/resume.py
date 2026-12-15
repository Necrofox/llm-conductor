# -*- coding: utf-8 -*-
"""
Stage-local resume session.

Orthogonal to the LLM response cache. Accepted leaves live in the progress
database; ``translated/`` and ``redacted/`` are views written from committed
rows. A leaf is done only when its full ``cache_key`` still matches.
Explicit ``run --continue`` is required to reuse those rows.
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from llm_conductor.constants import (
    CACHE_KEY_VERSION,
    DEFAULT_CONTENT_IDENTITY,
    INPUT_UNKNOWN,
    PROFILE_MIGRATION_HINT,
    PROGRESS_ORIGIN_IMPORT,
    PROGRESS_ORIGIN_MODEL,
    PROGRESS_ORIGIN_RESUME,
)
from llm_conductor.core.cache import build_sampling_identity
from llm_conductor.core.io import safe_write_file
from llm_conductor.core.progress_types import FileStageHeader, StoredLeaf
from llm_conductor.core.review import string_at
from llm_conductor.exceptions import FileOperationError
from llm_conductor.interfaces import (
    FileOperationsProtocol,
    Logger,
    ProgressStorageProtocol,
)


def source_fingerprint(source: Any) -> str:
    """Stable digest of the input tree (structure + leaf values)."""
    payload = json.dumps(source, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.md5(payload.encode('utf-8')).hexdigest()


def build_run_fingerprint(
    *,
    operation_type: str,
    model: str,
    system_prompt: str,
    prompt_template: str,
    sampling_identity: str,
    api_url: str,
    allowed_scripts: Tuple[str, ...],
    content_identity: Tuple[str, str],
    source_digest: str,
) -> str:
    """
    File-level identity for hard-fail on ``--continue``.

    Path-specific hints/glossary stay in the per-leaf ``cache_key``; this
    fingerprint catches profile / prompt / source churn for the whole file.
    """
    payload = [
        CACHE_KEY_VERSION,
        operation_type,
        model,
        system_prompt,
        prompt_template,
        sampling_identity,
        api_url,
        sorted(set(allowed_scripts)),
        list(content_identity),
        source_digest,
    ]
    raw = json.dumps(payload, ensure_ascii=False)
    return hashlib.md5(raw.encode('utf-8')).hexdigest()


def run_component_fingerprints(
    *,
    operation_type: str,
    model: str,
    system_prompt: str,
    prompt_template: str,
    sampling_identity: str,
    api_url: str,
    allowed_scripts: Tuple[str, ...],
    content_identity: Tuple[str, str],
    source_digest: str,
) -> Dict[str, str]:
    """
    Per-component digests of the file-level resume fingerprint.

    The combined fingerprint in ``build_run_fingerprint`` stays the hard-fail
    check. These digests let a later audit name which component changed.
    Pilot JSON indexes have no components, so migrated rows leave the column empty.
    """
    parts = {
        'cache_key_version': str(CACHE_KEY_VERSION),
        'operation': operation_type,
        'model': model,
        'system_prompt': system_prompt,
        'prompt_template': prompt_template,
        'sampling': sampling_identity,
        'api_url': api_url,
        'allowed_scripts': json.dumps(sorted(set(allowed_scripts)), ensure_ascii=False),
        'content_rules': json.dumps(list(content_identity), ensure_ascii=False),
        'source': source_digest,
    }
    return {
        name: hashlib.md5(text.encode('utf-8')).hexdigest()
        for name, text in parts.items()
    }


# Operator-facing groups. The combined fingerprint stays the hard-fail check.
_COMPONENT_GROUPS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ('source', ('source',)),
    ('prompt', ('system_prompt', 'prompt_template')),
    ('model-endpoint', ('model', 'api_url')),
    ('sampling', ('sampling',)),
    ('content', ('content_rules', 'allowed_scripts')),
    ('operation', ('operation',)),
    ('cache_key_version', ('cache_key_version',)),
)


@dataclass(frozen=True)
class StageResumeIdentity:
    """File-level resume identity shared by continue and the read-only audit."""

    source_digest: str
    run_fingerprint: str
    components: Dict[str, str]

    @property
    def components_json(self) -> str:
        """Canonical JSON stored on ``file_stage.components_json``."""
        return json.dumps(self.components, sort_keys=True, ensure_ascii=False)


@dataclass(frozen=True)
class ResumeComponentDiff:
    """Named component groups that differ from stored digests."""

    names: Tuple[str, ...]
    details: Tuple[str, ...]
    cause_unavailable: bool


def stage_resume_identity(
    *,
    operation_type: str,
    model: str,
    system_prompt: str,
    prompt_template: str,
    sampling_identity: str,
    api_url: str,
    allowed_scripts: Tuple[str, ...],
    content_identity: Tuple[str, str],
    source_digest: str,
) -> StageResumeIdentity:
    """Build the file fingerprint and the per-component digests from one input."""
    return StageResumeIdentity(
        source_digest=source_digest,
        run_fingerprint=build_run_fingerprint(
            operation_type=operation_type,
            model=model,
            system_prompt=system_prompt,
            prompt_template=prompt_template,
            sampling_identity=sampling_identity,
            api_url=api_url,
            allowed_scripts=allowed_scripts,
            content_identity=content_identity,
            source_digest=source_digest,
        ),
        components=run_component_fingerprints(
            operation_type=operation_type,
            model=model,
            system_prompt=system_prompt,
            prompt_template=prompt_template,
            sampling_identity=sampling_identity,
            api_url=api_url,
            allowed_scripts=allowed_scripts,
            content_identity=content_identity,
            source_digest=source_digest,
        ),
    )


def stage_resume_identity_for_config(
    *,
    operation: str,
    runtime_config: Mapping[str, Any],
    input_data: Any,
    original_data: Any,
    default_processing: Any,
    default_allowed_scripts: Any,
) -> StageResumeIdentity:
    """
    Identity of one file and stage from the same fields ``--continue`` stores.

    ``original_data`` wins when it is present so a changed source
    invalidates continue. Verification and translation both use that rule.
    """
    rules = runtime_config.get('processing', default_processing)
    content_identity = tuple(getattr(rules, 'identity', DEFAULT_CONTENT_IDENTITY))
    allowed_scripts = tuple(runtime_config.get('allowed_scripts', default_allowed_scripts))
    fingerprint_source = original_data if original_data is not None else input_data
    return stage_resume_identity(
        operation_type=operation,
        model=str(runtime_config['model']),
        system_prompt=str(runtime_config['system_prompt']),
        prompt_template=str(runtime_config['prompt']),
        sampling_identity=build_sampling_identity(runtime_config),
        api_url=str(runtime_config.get('api_url', '')),
        allowed_scripts=allowed_scripts,
        content_identity=(str(content_identity[0]), str(content_identity[1])),
        source_digest=source_fingerprint(fingerprint_source),
    )


def _parse_component_json(stored_json: Optional[str]) -> Optional[Mapping[str, Any]]:
    """Return a component object, or None when the precise cause cannot be named."""
    if stored_json is None or not str(stored_json).strip():
        return None
    try:
        stored = json.loads(stored_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(stored, dict) or not stored:
        return None
    return stored


def changed_resume_components(
    stored_json: Optional[str],
    current: Mapping[str, str],
) -> ResumeComponentDiff:
    """
    Name stored component digests that differ from ``current``.

    ``cause_unavailable`` is set when the stored JSON is missing, empty,
    or cannot explain a fingerprint mismatch. Matching digests are not
    turned into a guessed cause.
    """
    stored = _parse_component_json(stored_json)
    if stored is None:
        return ResumeComponentDiff(names=(), details=(), cause_unavailable=True)
    names = []
    details = []
    for label, keys in _COMPONENT_GROUPS:
        changed = []
        for key in keys:
            raw = stored.get(key)
            if not isinstance(raw, str):
                continue
            if raw != current.get(key):
                changed.append(key)
        if changed:
            names.append(label)
            details.extend(changed)
    if names:
        return ResumeComponentDiff(
            names=tuple(names), details=tuple(details), cause_unavailable=False,
        )
    # Comparable digests match, or the stored row omits the groups that changed.
    return ResumeComponentDiff(names=(), details=(), cause_unavailable=True)


def describe_resume_fingerprint_mismatch(
    stored_json: Optional[str],
    current: Mapping[str, str],
) -> str:
    """One clause for a file-level fingerprint mismatch."""
    diff = changed_resume_components(stored_json, current)
    if diff.cause_unavailable:
        return 'precise cause is unavailable'
    names = ', '.join(diff.names)
    details = ', '.join(diff.details)
    return f'changed: {names} ({details})'


def compatibility_reason(
    *,
    header: Optional[FileStageHeader],
    identity: StageResumeIdentity,
    operation: str,
    relative_path: str,
    stage: str,
) -> Optional[str]:
    """
    Return why a stored header cannot be reused.

    None means the local header is absent or the fingerprint matches.
    """
    if header is None:
        return None
    if header.relative_path != relative_path or header.stage != stage:
        return 'stored progress does not match this file and stage'
    if header.operation != operation:
        return (
            f'stored operation {header.operation!r} does not match '
            f'current operation {operation!r}'
        )
    if header.run_fingerprint != identity.run_fingerprint:
        return describe_resume_fingerprint_mismatch(
            header.components_json, identity.components,
        )
    return None



def resolve_resume_value(
    cache_key: str,
    candidate: Optional[str],
    canonical_imports: Mapping[str, str],
    *,
    accepts: Optional[Callable[[str, str], bool]] = None,
) -> Optional[str]:
    """Prefer a canonical full-key answer over a matching local candidate.

    None means there is no accepted answer; an empty string is a valid answer.
    """
    if accepts is None:
        return canonical_imports.get(cache_key, candidate)
    canonical = canonical_imports.get(cache_key)
    if canonical is not None and accepts(canonical, PROGRESS_ORIGIN_IMPORT):
        return canonical
    if candidate is not None and candidate != canonical and accepts(candidate, PROGRESS_ORIGIN_RESUME):
        return candidate
    return None


def _set_at_path(tree: Any, segments: list, value: str) -> bool:
    """Set a leaf; return False when the path does not exist or types disagree."""
    if not segments:
        return False
    node = tree
    for segment in segments[:-1]:
        if isinstance(node, dict) and isinstance(segment, str) and segment in node:
            node = node[segment]
            continue
        if isinstance(node, list) and type(segment) is int and 0 <= segment < len(node):
            node = node[segment]
            continue
        return False
    last = segments[-1]
    if isinstance(node, dict) and isinstance(last, str) and last in node:
        node[last] = value
        return True
    if isinstance(node, list) and type(last) is int and 0 <= last < len(node):
        node[last] = value
        return True
    return False


def overlay_resume_values(source: Any, values: Mapping[str, str]) -> Any:
    """
    Deep-copy ``source`` and set string leaves from ``report_key`` → value.

    Unknown or structurally incompatible paths are skipped (fingerprint
    mismatch should already have refused continue).
    """
    tree = copy.deepcopy(source)
    for report_key, value in values.items():
        try:
            segments = json.loads(report_key)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(segments, list):
            continue
        if not segments and isinstance(tree, str):
            tree = value
            continue
        _set_at_path(tree, segments, value)
    return tree


def leaf_input_digest(text: Optional[str]) -> Optional[str]:
    """MD5 of a leaf's request text, or None when the text was not stored."""
    if text is None:
        return None
    return hashlib.md5(text.encode('utf-8')).hexdigest()


class StageResumeSession:
    """
    Accepted leaves for one file and one stage walk.

    The database is updated in short commits. The stage JSON file is written
    only from committed state, at the end of the walk and on graceful shutdown.
    """

    def _queue_delete_locked(self, leaf_path: str) -> None:
        self._prior.pop(leaf_path, None)
        self._dirty.pop(leaf_path, None)
        self._pending_deletes.add(leaf_path)
        self._since_flush += 1

    def _interval_reached_locked(self) -> bool:
        return self.save_interval > 0 and self._since_flush >= self.save_interval

    def commit(self) -> bool:
        """
        Write dirty accepts and discards. The buffer stays dirty if this fails.

        Returns:
            True when there was nothing to write or the transaction committed.
        """
        with self._lock:
            upserts = dict(self._dirty)
            deletes = list(self._pending_deletes)
        if not upserts and not deletes:
            return True
        self._store.write_stage_changes(self._header, upserts, deletes)
        with self._lock:
            for leaf_path in upserts:
                self._dirty.pop(leaf_path, None)
            self._pending_deletes.difference_update(deletes)
            if not self._dirty and not self._pending_deletes:
                self._since_flush = 0
        return True

    def _commit_periodic(self) -> None:
        try:
            self.commit()
        except (FileOperationError, OSError) as exc:
            self.logger.warning(f"Failed to flush stage resume; will retry: {exc}")

    def _load_prior(self) -> None:
        header = self._store.fetch_file_stage(self.relative_path, self.stage)
        if header is None:
            self.continue_mode = False
            self.logger.warning(
                f"--continue: no accepted progress for {self.relative_path} "
                f"({self.stage}); starting stage fresh"
            )
            return
        if header.relative_path != self.relative_path or header.stage != self.stage:
            raise FileOperationError(
                f"--continue: stored progress for {self.relative_path} does not match "
                f"this file and stage"
            )
        if header.operation != self.operation:
            raise FileOperationError(
                f"--continue: stored progress operation is {header.operation!r}, "
                f"current operation is {self.operation!r}"
            )
        if header.run_fingerprint != self.run_fingerprint:
            diff = changed_resume_components(header.components_json, _parse_component_json(self._header.components_json) or {})
            if 'cache_key_version' in diff.names:
                raise FileOperationError(PROFILE_MIGRATION_HINT)
            raise FileOperationError(
                f"--continue: progress database fingerprint does not match the current "
                f"profile/source for {self.relative_path} (prompt, model, sampling, "
                f"content rules, or source changed). Re-run without --continue "
                f"or restore the previous profile."
            )
        self._store.complete_file_stage(self._header)
        self._prior = self._store.fetch_leaves(self.relative_path, self.stage)
        self.logger.info(
            f"--continue: loaded {len(self._prior)} candidate leaf(ves) "
            f"from {self._store.db_path}"
        )

    def __init__(
        self,
        *,
        store: ProgressStorageProtocol,
        source: Any,
        stage: str,
        operation: str,
        relative_path: str,
        run_fingerprint: str,
        source_digest: str,
        components_json: Optional[str],
        stage_path: str,
        file_ops: FileOperationsProtocol,
        logger: Logger,
        continue_mode: bool = False,
        save_interval: int = 0,
        input_kind: str = INPUT_UNKNOWN,
        input_kinds: Optional[Mapping[str, str]] = None,
        accepts_unvisited: Optional[Callable[[str, str, str], bool]] = None,
    ) -> None:
        self._store = store
        self.source = source
        self.stage = stage
        self.operation = operation
        self.relative_path = relative_path
        self.run_fingerprint = run_fingerprint
        self.stage_path = stage_path
        self.file_ops = file_ops
        self.logger = logger
        self.continue_mode = continue_mode
        self.save_interval = max(0, save_interval)
        self._input_kind = input_kind
        self._input_kinds = input_kinds or {}
        self._accepts_unvisited = accepts_unvisited
        self._header = FileStageHeader(
            relative_path=relative_path,
            stage=stage,
            operation=operation,
            run_fingerprint=run_fingerprint,
            source_digest=source_digest,
            components_json=components_json,
        )
        self._lock = threading.Lock()
        self._completed: Dict[str, StoredLeaf] = {}
        self._dirty: Dict[str, StoredLeaf] = {}
        self._pending_deletes: set = set()
        self._since_flush = 0
        self._prior = {}
        if continue_mode:
            self._load_prior()
        else:
            store.replace_file_stage(relative_path, stage)

    def lookup(self, leaf_path: str, cache_key: str) -> Optional[str]:
        """Return a prior value when ``--continue`` and ``cache_key`` still match."""
        if not self.continue_mode:
            return None
        should_commit = False
        with self._lock:
            entry = self._completed.get(leaf_path)
            if entry is None:
                entry = self._prior.get(leaf_path)
            if entry is None or entry.cache_key != cache_key:
                if leaf_path in self._prior:
                    self._queue_delete_locked(leaf_path)
                    should_commit = self._interval_reached_locked()
                found = None
            else:
                found = entry.value
        if should_commit:
            self._commit_periodic()
        return found

    def discard_prior(self, leaf_path: str) -> None:
        """Discard a visited prior candidate, including skipped or degraded leaves."""
        should_commit = False
        with self._lock:
            if leaf_path in self._completed or leaf_path not in self._prior:
                return
            self._queue_delete_locked(leaf_path)
            should_commit = self._interval_reached_locked()
        if should_commit:
            self._commit_periodic()

    def note_accepted(
        self,
        leaf_path: str,
        cache_key: str,
        value: str,
        *,
        origin: str = PROGRESS_ORIGIN_MODEL,
        input_text: Optional[str] = None,
        fingerprints: Optional[Mapping[str, str]] = None,
    ) -> None:
        """Record an accepted leaf, filling missing legacy request metadata once."""
        should_commit = False
        with self._lock:
            existing = self._completed.get(leaf_path)
            if existing is None:
                existing = self._prior.get(leaf_path)
            if existing is not None and existing.cache_key == cache_key and existing.value == value:
                leaf = replace(
                    existing,
                    input_kind=self._input_kinds.get(leaf_path, self._input_kind),
                    input_digest=existing.input_digest or leaf_input_digest(input_text),
                    fingerprints_json=existing.fingerprints_json or (
                        json.dumps(dict(fingerprints), sort_keys=True, ensure_ascii=False)
                        if fingerprints else None
                    ),
                )
                if leaf == existing:
                    self._completed[leaf_path] = existing
                    self._prior.pop(leaf_path, None)
                    return
            else:
                revision = 1 if existing is None else existing.revision + 1
                leaf = StoredLeaf(
                    cache_key=cache_key,
                    value=value,
                    revision=revision,
                    origin=origin,
                    input_digest=leaf_input_digest(input_text),
                    fingerprints_json=(
                        json.dumps(dict(fingerprints), sort_keys=True, ensure_ascii=False)
                        if fingerprints else None
                    ),
                    input_kind=self._input_kinds.get(leaf_path, self._input_kind),
                )
            self._completed[leaf_path] = leaf
            self._prior.pop(leaf_path, None)
            self._pending_deletes.discard(leaf_path)
            self._dirty[leaf_path] = leaf
            self._since_flush += 1
            should_commit = self._interval_reached_locked()
        if should_commit:
            self._commit_periodic()

    def snapshot_values(self) -> Dict[str, str]:
        """Committed and pending accepted values, including unvisited priors."""
        with self._lock:
            # Unvisited prior candidates must survive another interruption.
            leaves = {**self._prior, **self._completed}
        return {path: entry.value for path, entry in leaves.items()}

    def _discard_invalid_unvisited(self) -> None:
        """Check old priors before a partial view can publish them as answers."""
        accepts = self._accepts_unvisited
        if accepts is None:
            return
        with self._lock:
            prior = dict(self._prior)
        for path, entry in prior.items():
            try:
                segments = json.loads(path)
            except ValueError:
                continue
            source = string_at(self.source, segments) if isinstance(segments, list) else None
            if source is not None and not accepts(path, source, entry.value):
                with self._lock:
                    if self._prior.get(path) is entry:
                        self._queue_delete_locked(path)

    def flush(self, *, stage_tree: Optional[Any] = None) -> bool:
        """
        Commit, then write the stage JSON view.

        Args:
            stage_tree: Traverse result after a finished walk. When None, overlay
                committed values onto the source (graceful interruption).

        Raises:
            FileOperationError: The commit or the stage file write failed.
        """
        if stage_tree is None:
            self._discard_invalid_unvisited()
        self.commit()
        tree = stage_tree if stage_tree is not None else overlay_resume_values(
            self.source, self.snapshot_values(),
        )
        if not safe_write_file(
            self.stage_path, tree, f"{self.stage} output",
            self.file_ops, self.logger,
        ):
            raise FileOperationError(
                f"Failed to save {self.stage} results to {self.stage_path}"
            )
        self._store.mark_published(self.relative_path, self.stage)
        return True

    def flush_for_shutdown(self) -> bool:
        """Commit and publish the overlay, returning whether both succeeded."""
        try:
            self._discard_invalid_unvisited()
            self.commit()
            tree = overlay_resume_values(self.source, self.snapshot_values())
            if not safe_write_file(
                self.stage_path, tree, f"{self.stage} output (resume flush)",
                self.file_ops, self.logger,
            ):
                self.logger.warning(
                    f"Resume flush during shutdown did not fully succeed ({self.stage_path})"
                )
                return False
            self._store.mark_published(self.relative_path, self.stage)
            return True
        except Exception as exc:  # noqa: BLE001 - signal path must finish
            self.logger.warning(f"Failed to flush stage resume during shutdown: {exc}")
            return False
