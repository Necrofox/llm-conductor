"""Work exclusion shared by offline commands."""
import os
from contextlib import ExitStack, contextmanager
from typing import Iterator

from llm_conductor.constants import CACHE_LOCK_FILENAME, PROGRESS_DB_FILENAME
from llm_conductor.core.locking import FileLock
from llm_conductor.exceptions import ProgressError


@contextmanager
def hold_work(target_path: str, result_root: str) -> Iterator[None]:
    """Hold the target and result-root locks for one command."""
    if not os.path.isdir(result_root):
        raise ProgressError(
            f"no accepted progress at {os.path.join(result_root, PROGRESS_DB_FILENAME)}"
        )
    with ExitStack() as locks:
        locks.enter_context(FileLock(target_path))
        locks.enter_context(FileLock(
            os.path.join(result_root, CACHE_LOCK_FILENAME), create=True,
        ))
        yield

