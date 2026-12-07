"""Bounded, value-free evidence for the explicit configuration upgrade."""
from __future__ import annotations

from dataclasses import replace

from llm_conductor.constants import (
    MIGRATION_PROOF_DIFFERENT,
    MIGRATION_PROOF_IDENTICAL,
    MIGRATION_PROOF_NOT_CHECKED,
)
from llm_conductor.core.migration_types import RequestProofSummary
from llm_conductor.exceptions import ProgressError


class RequestProofError(ProgressError):
    """A request differs; only canonical field names are retained."""

    def __init__(self, differences: tuple[str, ...]) -> None:
        """Initialize a safe diagnostic from known request field names."""
        self.differences = differences
        super().__init__('incompatible: effective request changed; fields: ' + ', '.join(differences))


class RequestProofCounter:
    """Command-local coverage, bounded by file/profile/stage rather than leaves."""

    def __init__(self) -> None:
        """Start an empty, unshared collection of immutable aggregates."""
        self._groups: dict[tuple[str, ...], RequestProofSummary] = {}

    def record(self, root: str, relative_path: str, branch: str, operation: str,
               scope: str, status: str, *, reason: str = '',
               differences: tuple[str, ...] = ()) -> None:
        """Count one proof or unavailable input without retaining its content.

        Args:
            root: Owning work root.
            relative_path: File identity in the work.
            branch: Explicit profile branch.
            operation: Translation or verification.
            scope: Selected request coverage or accepted-state proof.
            status: Identical, different, or not checked.
            reason: Fixed reason code for an unavailable input.
            differences: Canonical differing field names, without values.
        """
        key = root, relative_path, branch, operation, scope
        prior = self._groups.get(key, RequestProofSummary(*key))
        if status not in (MIGRATION_PROOF_IDENTICAL, MIGRATION_PROOF_DIFFERENT, MIGRATION_PROOF_NOT_CHECKED):
            raise ValueError('Unsupported migration proof status')
        self._groups[key] = replace(
            prior, **{status: getattr(prior, status) + 1},
            reasons=tuple(sorted(set(prior.reasons) | ({reason} if reason else set()))),
            differences=tuple(sorted(set(prior.differences) | set(differences))),
        )

    def summaries(self) -> tuple[RequestProofSummary, ...]:
        """Return deterministic, detached aggregate records."""
        return tuple(self._groups[key] for key in sorted(self._groups))
