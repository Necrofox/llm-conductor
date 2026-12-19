# Frozen from released source; see doc/contracts/source-releases.md.
"""Detect incomplete explicit upgrades before normal commands write state."""
import os

from llm_conductor.exceptions import FileOperationError
from llm_conductor.source_contracts.constants_115 import MIGRATION_GUARD_SUFFIX


def require_no_migration(path: str) -> None:
    """Reject an artifact with a pending coordinator guard.

    Args:
        path: Input, configuration, progress, or persistent cache path.

    Raises:
        FileOperationError: Recovery is required before this artifact is usable.
    """
    if os.path.exists(path + MIGRATION_GUARD_SUFFIX):
        raise FileOperationError(f'Incomplete migration protects {path}; run migrate again to recover first')
