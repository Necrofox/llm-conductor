"""Reader and records for the retired pilot JSON resume format."""
import os
from dataclasses import dataclass
from typing import Any, Dict, Optional

from llm_conductor.constants import RESUME_SCHEMA_VERSION
from llm_conductor.core.io import safe_read_file
from llm_conductor.exceptions import FileOperationError
from llm_conductor.interfaces import FileOperationsProtocol, Logger


@dataclass(frozen=True)
class ResumeLeafEntry:
    """One accepted leaf stored for continue / partial flush."""

    cache_key: str
    value: str


@dataclass(frozen=True)
class ResumeIndex:
    """On-disk resume document for one file and one stage."""

    schema_version: int
    stage: str
    operation: str
    run_fingerprint: str
    relative_path: str
    leaves: Dict[str, ResumeLeafEntry]


def load_resume_index(
    path: str,
    file_ops: FileOperationsProtocol,
    logger: Optional[Logger] = None,
) -> Optional[ResumeIndex]:
    """
    Load a resume index from disk.

    Returns:
        The index, or None when the file is missing.

    Raises:
        FileOperationError: If the file exists but is unreadable or corrupt.
    """
    if not os.path.exists(path):
        return None
    data = safe_read_file(path, "resume index", file_ops, logger, as_text=False)
    if not isinstance(data, dict):
        raise FileOperationError(f"resume index {path} is not a JSON object")
    version = data.get('schema_version')
    if version != RESUME_SCHEMA_VERSION:
        raise FileOperationError(
            f"resume index {path} has unsupported schema_version {version!r} "
            f"(expected {RESUME_SCHEMA_VERSION}); delete it or re-run without --continue"
        )
    stage = data.get('stage')
    operation = data.get('operation')
    run_fingerprint = data.get('run_fingerprint')
    relative_path = data.get('relative_path')
    leaves_raw = data.get('leaves')
    if not isinstance(stage, str) or not stage:
        raise FileOperationError(f"resume index {path}: missing stage")
    if not isinstance(operation, str) or not operation:
        raise FileOperationError(f"resume index {path}: missing operation")
    if not isinstance(run_fingerprint, str) or not run_fingerprint:
        raise FileOperationError(f"resume index {path}: missing run_fingerprint")
    if not isinstance(relative_path, str):
        raise FileOperationError(f"resume index {path}: missing relative_path")
    if not isinstance(leaves_raw, dict):
        raise FileOperationError(f"resume index {path}: leaves must be an object")

    leaves: Dict[str, ResumeLeafEntry] = {}
    for leaf_path, entry_raw in leaves_raw.items():
        if not isinstance(leaf_path, str) or not isinstance(entry_raw, dict):
            raise FileOperationError(f"resume index {path}: corrupt leaf {leaf_path!r}")
        cache_key = entry_raw.get('cache_key')
        value = entry_raw.get('value')
        if not isinstance(cache_key, str) or not isinstance(value, str):
            raise FileOperationError(f"resume index {path}: corrupt leaf {leaf_path!r}")
        leaves[leaf_path] = ResumeLeafEntry(cache_key=cache_key, value=value)

    return ResumeIndex(
        schema_version=RESUME_SCHEMA_VERSION,
        stage=stage,
        operation=operation,
        run_fingerprint=run_fingerprint,
        relative_path=relative_path,
        leaves=leaves,
    )


def resume_index_to_dict(index: ResumeIndex) -> Dict[str, Any]:
    """JSON document written under ``resume/<relative>``."""
    return {
        'schema_version': index.schema_version,
        'stage': index.stage,
        'operation': index.operation,
        'run_fingerprint': index.run_fingerprint,
        'relative_path': index.relative_path,
        'leaves': {
            path: {'cache_key': entry.cache_key, 'value': entry.value}
            for path, entry in index.leaves.items()
        },
    }


