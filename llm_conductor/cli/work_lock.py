"""Work exclusion shared by offline commands."""
import os
from contextlib import ExitStack, contextmanager
from typing import Iterable, Iterator

from llm_conductor.cli.work_layout import NativeWorkLayout
from llm_conductor.constants import CACHE_LOCK_FILENAME, PROGRESS_DB_FILENAME
from llm_conductor.core.locking import FileLock
from llm_conductor.core.migration_guard import require_no_migration
from llm_conductor.exceptions import ProgressError
from llm_conductor.interfaces import FileOperationsProtocol, Logger


@contextmanager
def hold_work(target_path: str, result_root: str) -> Iterator[None]:
    """Hold the target and result-root locks for one command."""
    if not os.path.isdir(result_root):
        raise ProgressError(
            f"no accepted progress at {os.path.join(result_root, PROGRESS_DB_FILENAME)}"
        )
    with ExitStack() as locks:
        locks.enter_context(FileLock(target_path))
        require_no_migration(target_path)
        locks.enter_context(FileLock(
            os.path.join(result_root, CACHE_LOCK_FILENAME), create=True,
        ))
        yield


@contextmanager
def hold_native_work(layout: NativeWorkLayout, inputs: Iterable[str], relative_paths: Iterable[str],
                     file_ops: FileOperationsProtocol, logger: Logger, *, include_cache: bool) -> Iterator[None]:
    """Check native paths, acquire cooperating locks and recheck before a writer acts."""
    selected_inputs = tuple(inputs)
    selected_paths = tuple(relative_paths)
    layout.check_paths(selected_inputs, selected_paths, include_cache=include_cache)
    layout.check_owner(file_ops, logger)
    with ExitStack() as locks:
        locks.enter_context(FileLock(layout.job_path))
        require_no_migration(layout.job_path)
        for path in layout.lock_paths(include_cache=include_cache):
            locks.enter_context(FileLock(path, create=True))
        layout.check_paths(selected_inputs, selected_paths, include_cache=include_cache)
        layout.check_owner(file_ops, logger)
        yield

