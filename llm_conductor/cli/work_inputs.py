"""Recover the request texts of committed leaves without model or cache calls."""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence

from llm_conductor.cli.targets import ResultLayout, RunTarget, TargetEntry
from llm_conductor.constants import STAGE_TRANSLATED
from llm_conductor.core.io import safe_read_file
from llm_conductor.core.progress_types import WorkLeaf
from llm_conductor.core.resume import leaf_input_digest
from llm_conductor.core.review import string_at
from llm_conductor.exceptions import ReviewError
from llm_conductor.interfaces import FileOperationsProtocol, Logger


@dataclass(frozen=True)
class LeafTexts:
    """Unmasked stage input and optional original-text reference."""

    source: Optional[str]
    reference: Optional[str]


def stored_segments(raw: str) -> tuple[str | int, ...]:
    """Decode a stored structural path, rejecting malformed segments.

    Raises:
        ReviewError: The stored path is not an array of string/integer segments.
    """
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReviewError(f"stored leaf path is not JSON: {raw}") from exc
    if not isinstance(parsed, list) or any(type(part) not in (str, int) for part in parsed):
        raise ReviewError(f"stored leaf path must be a JSON array of strings or integers: {raw}")
    return tuple(parsed)


class WorkInputs:
    """Command-local request recovery with a shared cache of input trees.

    Explicit drafts take precedence, as in verify-only processing. Otherwise
    accepted translations overlay the translated view. A present digest must
    match that effective input; stale views cannot override accepted progress.

    Args:
        target: Resolved files of this work.
        layout: Stage-view locations.
        leaves: Committed snapshot used for translation overlays.
        file_ops: Input reader.
        logger: Diagnostics for file reads.
    """

    def __init__(self, target: RunTarget, layout: ResultLayout, leaves: Sequence[WorkLeaf],
                 file_ops: FileOperationsProtocol, logger: Logger):
        self._entries = {entry.relative_path: entry for entry in target.entries}
        self._layout = layout
        self._translated = {
            (leaf.relative_path, leaf.leaf_path): leaf.value
            for leaf in leaves if leaf.stage == STAGE_TRANSLATED
        }
        self._file_ops = file_ops
        self._logger = logger
        self._trees: Dict[str, Any] = {}
        self._lock = threading.Lock()

    def entry(self, relative_path: str) -> TargetEntry:
        """Find a leaf's target entry.

        Raises:
            ReviewError: The committed leaf does not belong to this target.
        """
        entry = self._entries.get(relative_path)
        if entry is None:
            raise ReviewError(f"accepted progress includes a file that is not in this target: {relative_path}")
        return entry

    def _read_tree(self, path: str, label: str) -> Any:
        with self._lock:
            if path not in self._trees:
                self._trees[path] = safe_read_file(
                    path, label, self._file_ops, self._logger, critical=True, as_text=False,
                )
            return self._trees[path]

    def source_tree(self, entry: TargetEntry) -> Any:
        """Read the original tree once for this command."""
        return self._read_tree(entry.source_path, "input data")

    def _verification_input(self, entry: TargetEntry, leaf: WorkLeaf,
                            segments: tuple[str | int, ...]) -> Optional[str]:
        if entry.draft_path is not None:
            return string_at(self._read_tree(entry.draft_path, "draft data"), segments)
        accepted = self._translated.get((leaf.relative_path, leaf.leaf_path))
        if accepted is not None:
            return accepted
        path = self._layout.stage_path(STAGE_TRANSLATED, entry)
        if os.path.isfile(path):
            return string_at(self._read_tree(path, "translated data"), segments)
        return None

    def resolve(self, leaf: WorkLeaf) -> LeafTexts:
        """Recover texts compatible with one accepted request.

        Legacy verification leaves without an input digest may have no
        recoverable request text. They can be exported but cannot be edited.

        Raises:
            ReviewError: The original is missing or the request digest changed.
            FileOperationError: An input tree cannot be read.
        """
        entry = self.entry(leaf.relative_path)
        segments = stored_segments(leaf.leaf_path)
        original = string_at(self.source_tree(entry), segments)
        if original is None:
            raise ReviewError(f"original text is missing for {leaf.relative_path} leaf {leaf.leaf_path}")
        source: Optional[str]
        reference: Optional[str]
        if leaf.stage == STAGE_TRANSLATED:
            source, reference = original, None
        else:
            source, reference = self._verification_input(entry, leaf, segments), original
        if leaf.input_digest and (source is None or leaf_input_digest(source) != leaf.input_digest):
            raise ReviewError(f"request text no longer matches accepted progress for "
                              f"{leaf.relative_path} stage {leaf.stage} leaf {leaf.leaf_path}")
        return LeafTexts(source, reference)
