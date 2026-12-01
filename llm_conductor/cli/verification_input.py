"""Shared verification input and provenance reader for processing and audit."""
import os
from typing import Any, Mapping, Optional

from llm_conductor.cli.draft_validate import compare_json_structure
from llm_conductor.cli.targets import ResultLayout, TargetEntry
from llm_conductor.constants import STAGE_TRANSLATED
from llm_conductor.core.io import safe_read_file
from llm_conductor.core.leaf_report import legacy_sidecar_v1_reason
from llm_conductor.core.resume import overlay_resume_values
from llm_conductor.exceptions import FileOperationError
from llm_conductor.interfaces import VerificationInputConfigProtocol


class VerificationInputReader:
    """Read stage inputs and merge translation statuses without writing files."""

    def __init__(self, config: VerificationInputConfigProtocol, layout: ResultLayout) -> None:
        self._config = config
        self._layout = layout

    def _read_json(self, path: str, description: str) -> Any:
        return safe_read_file(
            path, description, self._config.file_ops, self._config.logger,
            critical=True, as_text=False,
        )

    def _reject_stale_translated_structure(
            self, entry: TargetEntry, source: Any, translated: Any,
    ) -> None:
        """
        Fail verify-only when ``translated/`` no longer matches the original shape.

        Text-only leaf changes at the same path stay allowed (``source_stale``
        handles those). Structural drift must not reach the editor or overwrite
        ``final/``.
        """
        issues = compare_json_structure(source, translated)
        if not issues:
            return
        detail = "\n".join(f"  {issue}" for issue in issues)
        raise FileOperationError(
            f"{entry.relative_path}: translated structure does not match original; "
            f"re-run translate before verify\n{detail}"
        )

    def _load_leaves_sidecar(self, entry: TargetEntry) -> None:
        """
        Load translation statuses for verify-only gates (degraded / missing / stale).

        Missing sidecar: verification still runs; log once that skip protection
        is unavailable. Loading a translation record enables
        ``translation_missing`` skips for that file only.
        Schema v1 sidecars are rejected with an instruction to re-run translate.
        """
        path = self._layout.leaves_path(entry)
        if not os.path.isfile(path):
            if self._config.leaf_outcomes.note_sidecar_missing():
                self._config.logger.warning(
                    "Leaf status sidecar missing; verification cannot apply "
                    "translation_degraded / translation_missing gates (status "
                    "is not inferred from string equality)."
                )
            return
        try:
            payload = self._read_json(path, "leaf status sidecar")
        except FileOperationError as exc:
            self._config.logger.warning(f"Failed to load leaf status sidecar {path}: {exc}")
            return
        if not isinstance(payload, dict):
            return
        v1_reason = legacy_sidecar_v1_reason(payload)
        if v1_reason is not None:
            raise FileOperationError(
                f"{entry.relative_path}: leaf status sidecar uses schema v1 "
                f"({v1_reason}); re-run translate to regenerate schema v2 "
                f"sidecars before verify"
            )
        self._config.leaf_outcomes.merge_sidecar(entry.relative_path, payload)

    def original(self, entry: TargetEntry) -> Any:
        """Read the original JSON tree for a target entry.

        Raises:
            FileOperationError: The original cannot be read as JSON.
        """
        return self._read_json(entry.source_path, "input data")

    def verification_input(
        self,
        entry: TargetEntry,
        source: Any,
        overlay: Optional[Mapping[str, str]] = None,
    ) -> Any:
        """
        Read the tree verify-only would send.

        A draft is returned unchanged. Without a draft, accepted translations
        replace leaves only when ``overlay`` is provided.

        Raises:
            FileOperationError: Input is unreadable, structurally stale, or uses a v1 sidecar.
        """
        if entry.draft_path is not None:
            return self._read_json(entry.draft_path, "draft data")
        translated_path = self._layout.stage_path(STAGE_TRANSLATED, entry)
        data = self._read_json(translated_path, "translated data")
        self._reject_stale_translated_structure(entry, source, data)
        self._load_leaves_sidecar(entry)
        if overlay:
            data = overlay_resume_values(data, overlay)
        return data

