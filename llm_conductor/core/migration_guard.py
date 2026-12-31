"""Detect incomplete explicit upgrades before normal commands write state."""
import os

from llm_conductor.constants import MIGRATION_GUARD_SUFFIX
from llm_conductor.exceptions import FileOperationError


def require_no_migration(path: str) -> None:
    """Reject an artifact with a pending coordinator guard.

    Args:
        path: Input, configuration, progress, or persistent cache path.

    Raises:
        FileOperationError: Recovery is required before this artifact is usable.
    """
    try:
        os.lstat(path + MIGRATION_GUARD_SUFFIX)
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as exc:
        raise FileOperationError(f'Cannot verify migration protection for {path}') from exc
    else:
        raise FileOperationError(f'Incomplete migration protects {path}; run migrate again to recover first')
