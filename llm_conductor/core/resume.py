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
from dataclasses import replace
from typing import Any, Dict, Mapping, Optional, Tuple

from llm_conductor.constants import (
    CACHE_KEY_VERSION,
    PROGRESS_ORIGIN_MODEL,
)
from llm_conductor.core.io import safe_write_file
from llm_conductor.core.progress_types import FileStageHeader, StoredLeaf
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
    mode: str,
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
        mode,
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
    mode: str,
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
        'mode': mode,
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
            raise FileOperationError(
                f"--continue: progress database fingerprint does not match the current "
                f"profile/source for {self.relative_path} (prompt, model, sampling, "
                f"content rules, or source changed). Re-run without --continue "
                f"or restore the previous profile."
            )
        self._store.complete_file_stage(self._header)
        self._prior = self._store.fetch_leaves(self.relative_path, self.stage)
        self.logger.info(
            f"--continue: reusing {len(self._prior)} accepted leaf(ves) "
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

    def flush(self, *, stage_tree: Optional[Any] = None) -> bool:
        """
        Commit, then write the stage JSON view.

        Args:
            stage_tree: Traverse result after a finished walk. When None, overlay
                committed values onto the source (graceful interruption).

        Raises:
            FileOperationError: The commit or the stage file write failed.
        """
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
        return True

    def flush_for_shutdown(self) -> None:
        """Commit and write the overlay view. Failures are logged, not raised."""
        try:
            self.commit()
            tree = overlay_resume_values(self.source, self.snapshot_values())
            if not safe_write_file(
                self.stage_path, tree, f"{self.stage} output (resume flush)",
                self.file_ops, self.logger,
            ):
                self.logger.warning(
                    f"Resume flush during shutdown did not fully succeed ({self.stage_path})"
                )
        except Exception as exc:  # noqa: BLE001 - signal path must finish
            self.logger.warning(f"Failed to flush stage resume during shutdown: {exc}")
