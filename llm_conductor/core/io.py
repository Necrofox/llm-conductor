# -*- coding: utf-8 -*-
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, TextIO, Union

from llm_conductor.constants import (
    BYTES_PER_MIB,
    DEFAULT_FILE_OPERATION_TIMEOUT,
    DEFAULT_LARGE_FILE_THRESHOLD_MB,
    JSON_FILE_INDENT,
    MIGRATION_DIGEST_CHUNK_SIZE,
    RETRYABLE_IO_ERRNOS,
    WINDOWS_BUSY_ERRORS,
    WINDOWS_DIRECTORY_NO_REPARSE,
    WINDOWS_FILE_LIST_DIRECTORY,
    WINDOWS_FILE_READ_ATTRIBUTES,
    WINDOWS_FILE_SHARE_READ_WRITE,
    WINDOWS_OPEN_EXISTING,
)
from llm_conductor.core.access import (
    Access,
    Destination,
    inspect_destination,
    platform,
    require_private,
    set_access,
    staging,
    unchanged,
    verify_parent,
)
from llm_conductor.core.paths import PathInfo, PathInspection
from llm_conductor.exceptions import FileDurabilityError, FileOperationError
from llm_conductor.interfaces import FileOperationsProtocol, Logger
from llm_conductor.utils import ThreadPoolTimeoutStrategy, run_with_timeout


@dataclass(frozen=True)
class _WriteBaseline:
    """Carry even a proved absence across retries and worker dispatch."""

    destination: Destination | None


@contextlib.contextmanager
def _pinned_directory(directory: str) -> Iterator[int | None]:
    """Pin a physical parent for atomic publication.

    POSIX operations address the open directory descriptor. On Windows,
    the open physical directory denies delete sharing for the duration of
    the commit (including ordinary renames of its containing directories).
    """
    if sys.platform != 'win32':
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            yield descriptor
        finally:
            os.close(descriptor)
        return

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    invalid_handle = ctypes.c_void_p(-1).value
    handle = create(directory, WINDOWS_FILE_LIST_DIRECTORY | WINDOWS_FILE_READ_ATTRIBUTES, WINDOWS_FILE_SHARE_READ_WRITE,
                    None, WINDOWS_OPEN_EXISTING, WINDOWS_DIRECTORY_NO_REPARSE, None)
    if handle == invalid_handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        details = os.lstat(directory)
        if details.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not stat.S_ISDIR(details.st_mode):
            raise OSError(f'Output directory was redirected: {directory}')
        yield None
    finally:
        close(handle)


def parse_json_with_duplicate_count(text: str) -> tuple[Any, int]:
    """Parse JSON with last-wins semantics and count repeated object keys."""
    count = 0

    def hook(pairs: list) -> dict:
        nonlocal count
        result = {}
        for key, value in pairs:
            if key in result:
                count += 1
            result[key] = value
        return result

    value = json.loads(text, object_pairs_hook=hook)
    return value, count


class FileOperations:
    """
    File reads and writes behind one interface: per-operation timeouts,
    retries and atomic replacement of the target file.

    Holds no mutable state after construction, so one instance is shared
    by every component of a run.
    """

    def __init__(self, logger: Optional[Logger] = None, timeout: int = DEFAULT_FILE_OPERATION_TIMEOUT,
                 large_file_threshold_mb: int = DEFAULT_LARGE_FILE_THRESHOLD_MB):
        """
        Args:
            logger: Optional logger for diagnostics.
            timeout: Timeout of a single read or write, seconds.
            large_file_threshold_mb: Size above which safe_write_file() warns.
        """
        self.logger = logger
        self.timeout = timeout
        self._large_file_threshold_mb = large_file_threshold_mb

    @property
    def large_file_threshold_mb(self) -> int:
        """Size in MB above which a write is reported as a large file."""
        return self._large_file_threshold_mb

    @staticmethod
    def open_sqlite(path: str, *, readonly: bool = False) -> sqlite3.Connection:
        """Open SQLite on the calling thread, optionally without write access.

        SQLite uses its own busy timeout. Its connections must not be created
        in the worker threads used for text IO timeouts.
        """
        if readonly:
            uri = Path(path).resolve().as_uri() + '?mode=ro'
            return sqlite3.connect(uri, uri=True, isolation_level=None)
        return sqlite3.connect(path, isolation_level=None)

    @staticmethod
    def create_directory(path: str) -> None:
        """Create a directory and any missing parents."""
        os.makedirs(path, exist_ok=True)

    @staticmethod
    def remove_path(path: str) -> None:
        """Remove a file or directory tree without following a directory symlink."""
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)

    @staticmethod
    def _sync_parent_directory(directory: str) -> None:
        """Persist the replacement's directory entry on Linux."""
        if sys.platform != 'linux':
            return
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def move_directory(self, source: str, destination: str) -> None:
        """Rename a directory on the same volume and sync its parent entries."""
        self.create_directory(os.path.dirname(destination))
        os.rename(source, destination)
        self._sync_parent_directory(os.path.dirname(destination))
        self._sync_parent_directory(os.path.dirname(source))

    def write_binary_atomic(self, path: str, writer: Callable[[str], None]) -> None:
        """Publish a binary file prepared by a callback on the calling thread.

        Args:
            path: Destination file. Its parent must already exist.
            writer: Fill the supplied unique temporary path and close all handles.

        Raises:
            OSError: Preparation, synchronization, or replacement failed.
            FileDurabilityError: Replacement succeeded but directory sync failed.

        Callback exceptions propagate after cleanup. This synchronous boundary
        supports SQLite backup without transferring its connection to a worker.
        """
        original = inspect_destination(path)
        self._binary(path, writer, original.access if original else None,
                     lambda: unchanged(path, original), exclusive=False)

    def check_publication_access(self, path: str, access: Access | None) -> None:
        """Prove that the destination permits a private temporary and intended ACL."""
        verify_parent(path)
        directory = os.path.dirname(path)
        with _pinned_directory(directory) as pinned:
            parent = directory if pinned is None else f'/proc/self/fd/{pinned}'
            with staging(parent, access) as (probe, descriptor):
                os.close(descriptor)
                try:
                    if access is not None:
                        set_access(probe, access)
                finally:
                    os.unlink(probe)

    def write_private_bytes(self, path: str, data: bytes) -> None:
        """Publish exact bytes to a new closed file without text conversion."""
        def emit(temporary: str) -> None:
            with open(temporary, 'wb') as stream:
                stream.write(data)
        self._binary(path, emit, None, lambda: None, exclusive=True)

    def closed_directory(self, path: str, *, exclusive: bool = False) -> None:
        """Create or verify a private directory without inheriting shared access."""
        try:
            platform.create(path, directory=True)
        except FileExistsError:
            if exclusive or not stat.S_ISDIR(os.lstat(path).st_mode):
                raise
        require_private(path)
        self._sync_parent_directory(os.path.dirname(path) or '.')

    def remove_regular(self, path: str) -> None:
        """Unlink a single checked file, never a tree."""
        if inspect_destination(path) is None:
            raise FileNotFoundError(path)
        os.unlink(path)
        try:
            self._sync_parent_directory(os.path.dirname(path) or '.')
        except OSError as exc:
            raise FileDurabilityError(f'Removed {path}, but directory sync failed') from exc

    def protected_copy(self, source: str, path: str, access: Access | None,
                       check: Callable[[], None], *, exclusive: bool) -> None:
        """Publish a verified copy, rechecking the transaction at commit."""
        def copy(temporary: str) -> None:
            shutil.copyfile(source, temporary)
            if self.file_digest(temporary) != self.file_digest(source):
                raise FileOperationError(f'Copy verification failed: {path}')

        self._binary(path, copy, access, check, exclusive=exclusive)

    def _binary(self, path: str, writer: Callable[[str], None], access: Access | None,
                check: Callable[[], None], *, exclusive: bool) -> None:
        directory = os.path.dirname(path) or '.'
        with _pinned_directory(directory) as pinned:
            parent = directory if pinned is None else f'/proc/self/fd/{pinned}'
            with staging(parent, access) as (temporary, descriptor):
                os.close(descriptor)
                try:
                    writer(temporary)
                    require_private(temporary)
                    with open(temporary, 'r+b') as binary:
                        if access is not None:
                            set_access(temporary, access)
                        os.fsync(binary.fileno())
                    check()
                    target = os.path.join(parent, os.path.basename(path))
                    if exclusive:
                        if os.name == 'nt':
                            os.rename(temporary, target)
                        else:
                            os.link(temporary, target)
                    else:
                        os.replace(temporary, target)
                    try:
                        self._sync_parent_directory(directory)
                    except OSError as exc:
                        raise FileDurabilityError(
                            f"Replaced {path}, but parent directory synchronization failed; "
                            "durability is not confirmed"
                        ) from exc
                finally:
                    if os.path.exists(temporary):
                        try:
                            os.remove(temporary)
                        except OSError as exc:
                            self._log_warning(f"Could not remove temporary binary file {temporary}: {exc}")

    def copy_file(self, source: str, destination: str) -> None:
        """Preserve a file through an atomic, synchronized binary copy."""
        def copy(temporary: str) -> None:
            shutil.copyfile(source, temporary)

        self.write_binary_atomic(destination, copy)

    @staticmethod
    def file_digest(path: str) -> str:
        """Return the SHA-256 of a file without loading it into memory."""
        digest = hashlib.sha256()
        with open(path, 'rb') as stream:
            while chunk := stream.read(MIGRATION_DIGEST_CHUNK_SIZE):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _is_retryable_io_error(exc: BaseException) -> bool:
        """
        True when a file-system error is worth retrying with backoff.

        PermissionError (file locked by another process on Windows) and
        TimeoutError are always transient. Other OSError values retry only
        for errno in RETRYABLE_IO_ERRNOS. Permanent path errors
        (FileNotFoundError, NotADirectoryError, IsADirectoryError) never
        retry - a second attempt cannot create a missing directory.
        """
        if isinstance(exc, (PermissionError, TimeoutError)):
            return True
        if isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
            return False
        if isinstance(exc, OSError):
            return getattr(exc, 'errno', None) in RETRYABLE_IO_ERRNOS
        return False

    def read_json(self, file_path: str) -> dict:
        """
        Read a JSON file with a timeout.

        Args:
            file_path: Path to the file.

        Returns:
            Parsed JSON data.

        Raises:
            TimeoutError: If the read exceeds the timeout.
            FileNotFoundError: If the file is missing.
            json.JSONDecodeError: If the file is not valid JSON.
        """
        def _read() -> dict:
            with open(file_path, 'r', encoding='utf-8') as f:
                return json.load(f)

        return run_with_timeout(_read, self.timeout, f"read_json({file_path})")

    def read_text_with_retry(self, file_path: str, encoding: str = 'utf-8',
                              max_retries: int = 3, retry_delay: float = 1.0) -> str:
        """
        Read a text file (e.g. TOML) with timeout and retry.

        Unlike read_json, retries with exponential backoff on transient
        filesystem errors (file briefly locked, network volume unavailable).

        Args:
            file_path: Path to the file.
            encoding: File encoding.
            max_retries: Maximum attempts.
            retry_delay: Base delay between attempts.

        Returns:
            File contents.

        Raises:
            TimeoutError: If the last attempt times out.
            FileNotFoundError: If the file is missing.
            OSError: For other filesystem errors on the last attempt.
        """
        last_error: BaseException = OSError(f"read_text_with_retry: max_retries must be >= 1, got {max_retries}")

        def _read() -> str:
            with open(file_path, 'r', encoding=encoding) as f:
                return f.read()

        for attempt in range(max_retries):
            try:
                return run_with_timeout(_read, self.timeout, f"read_text({file_path})")
            except OSError as e:
                if not self._is_retryable_io_error(e):
                    raise
                last_error = e
                if attempt < max_retries - 1:
                    time.sleep(retry_delay * (2 ** attempt))

        raise last_error

    def read_regular_bytes(self, file_path: str, max_retries: int = 3,
                           retry_delay: float = 1.0) -> tuple[bytes, tuple[int, int] | None]:
        """Read exact bytes and file identity under the configured IO deadline.

        Refuse special files before opening and verify the opened descriptor.
        Nonblocking open on POSIX also covers a replacement by a FIFO.
        """
        def read() -> tuple[bytes, tuple[int, int] | None]:
            if not stat.S_ISREG(os.stat(file_path).st_mode):
                raise OSError(f'Expected a regular file: {file_path}')
            flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
            with os.fdopen(os.open(file_path, flags), 'rb') as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise OSError(f'Expected a regular file: {file_path}')
                data = stream.read()
                after = os.fstat(stream.fileno())
                if (before.st_mtime_ns, before.st_ctime_ns, before.st_size) != (
                        after.st_mtime_ns, after.st_ctime_ns, after.st_size):
                    raise OSError(f'external_change: file changed during read: {file_path}')
                return data, (after.st_dev, after.st_ino) if after.st_ino else None

        last_error: OSError = OSError('read_regular_bytes requires at least one attempt.')
        for attempt in range(max_retries):
            try:
                return run_with_timeout(read, self.timeout, f'read_bytes({file_path})')
            except OSError as error:
                if not self._is_retryable_io_error(error):
                    raise
                last_error = error
                if attempt < max_retries - 1:
                    time.sleep(retry_delay * (2 ** attempt))
        raise last_error


    def _write_atomic(self, file_path: str, encoding: str, writer: Callable[[TextIO], object], *,
                      sync: bool = True, on_written: Optional[Callable[[int], None]] = None,
                      use_timeout: bool = True, replace_existing: bool = True,
                      newline: Optional[str] = None, baseline: _WriteBaseline | None = None,
                      guarded: tuple[str, PathInfo, Callable[[str], None]] | None = None,
                      before_commit: Callable[[], None] | None = None) -> None:
        """
        Shared atomic write via a temporary file.

        Creates a temp file in the target directory, lets ``writer`` fill it,
        flushes and closes it, then replaces the destination. With sync=True,
        fsyncs the temporary file first and its parent directory after the
        replacement on Linux. Other platforms only synchronize file contents.
        A timed-out worker may finish preparing its temporary file, but cannot
        replace the destination afterward. Once replacement starts, the caller
        waits for that commit boundary before returning or raising a timeout.

        Args:
            file_path: Destination path.
            encoding: File encoding.
            writer: Callback that writes into an open text file.
            sync: Synchronize file contents and, on Linux, the directory entry.
            on_written: Optional callback receiving the actual serialized byte
                size after a successful write. May run in the IO worker thread.
                Diagnostic callback failures are logged without failing the write.
            use_timeout: Apply the configured IO deadline to the write.
            replace_existing: Replace the destination; false creates it exclusively.
            newline: Text newline handling for the temporary file.

        Raises:
            TimeoutError: If the write exceeds the timeout.
            OSError: On filesystem failures.
            FileDurabilityError: The destination was replaced, but directory
                synchronization failed; its durability is not confirmed.
        """
        commit_lock = threading.Lock()
        cancelled = False

        def _do_write() -> None:
            with contextlib.ExitStack() as stack:
                directory_fd = None
                if guarded is not None:
                    directory_fd = stack.enter_context(_pinned_directory(os.path.dirname(file_path)))
                _prepare_and_commit(directory_fd, stack)

        def _prepare_and_commit(directory_fd: int | None, stack: contextlib.ExitStack) -> None:
            dir_name = os.path.dirname(file_path) or '.'
            base_name = os.path.basename(file_path)

            def verify_destination() -> None:
                if guarded is None:
                    return
                requested, expected, check = guarded
                current = PathInspection().inspect(os.path.dirname(requested))
                if current != expected:
                    raise OSError(f'external_change: Output directory changed during preparation: {requested}')
                if directory_fd is not None:
                    details = os.fstat(directory_fd)
                    if expected.identity != (details.st_dev, details.st_ino):
                        raise OSError(f'external_change: Output directory changed during preparation: {requested}')
                check(requested)
                if file_path != requested:
                    check(file_path)

            verify_destination()
            original = inspect_destination(file_path) if replace_existing else None
            if baseline is not None and original != baseline.destination:
                raise FileOperationError(f'external_change: Destination or access changed: {file_path}')
            access = original.access if original else None
            parent = dir_name if directory_fd is None else f'/proc/self/fd/{directory_fd}'
            temp_path, temp_fd = stack.enter_context(staging(parent, access))
            try:
                with os.fdopen(temp_fd, 'w', encoding=encoding, newline=newline) as tmp_file:
                    writer(tmp_file)
                    tmp_file.flush()
                    written_size = os.fstat(tmp_file.fileno()).st_size
                    if access is not None:
                        set_access(temp_path, access)
                    if sync:
                        os.fsync(tmp_file.fileno())

                if before_commit is not None:
                    before_commit()
                with commit_lock:
                    if cancelled:
                        return
                    verify_destination()
                    if replace_existing:
                        unchanged(file_path, original)
                        if directory_fd is None:
                            os.replace(temp_path, file_path)
                        else:
                            os.replace(temp_path, base_name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
                    elif os.name == 'nt':
                        os.rename(temp_path, file_path)
                    else:
                        os.link(temp_path, file_path)
                    if sync:
                        try:
                            if directory_fd is None:
                                self._sync_parent_directory(dir_name)
                            elif sys.platform == 'linux':
                                os.fsync(directory_fd)
                        except OSError as exc:
                            action = 'Replaced' if replace_existing else 'Created'
                            raise FileDurabilityError(
                                f"{action} {file_path}, but parent directory synchronization failed; "
                                "durability is not confirmed"
                            ) from exc
                if on_written is not None:
                    try:
                        on_written(written_size)
                    except Exception as exc:  # noqa: BLE001 - diagnostics must not retry a committed write
                        self._log_warning(f"Size diagnostics failed for {file_path}: {exc}")

            finally:
                try:
                    if directory_fd is None:
                        os.unlink(temp_path)
                    else:
                        os.unlink(temp_path, dir_fd=directory_fd)
                except OSError:
                    pass

        if not use_timeout:
            _do_write()
            return
        try:
            if guarded is not None:
                # Commit validation can itself perform bounded reads. A worker
                # avoids nesting the main-thread POSIX SIGALRM timeouts.
                ThreadPoolTimeoutStrategy().run(_do_write, self.timeout, f"write({file_path})")
            else:
                run_with_timeout(_do_write, self.timeout, f"write({file_path})")
        finally:
            with commit_lock:
                cancelled = True

    def write_json_atomic(self, file_path: str, data: dict, encoding: str = 'utf-8', *,
                          sync: bool = True, on_written: Optional[Callable[[int], None]] = None,
                          use_timeout: bool = True, _baseline: _WriteBaseline | None = None) -> None:
        """
        Atomically write a JSON file via a temporary file.

        Args:
            file_path: Destination path.
            data: JSON-serializable data.
            encoding: File encoding.
            sync: Synchronize contents and the Linux parent directory entry.
            on_written: Optional byte-size callback after success.
            use_timeout: Apply the configured IO deadline to the write. False
                runs synchronously so a committed replacement cannot report a timeout.

        Raises:
            TimeoutError: If the write exceeds the timeout.
            OSError: On filesystem failures.
            FileDurabilityError: Replacement succeeded but directory sync failed.
        """
        self._write_atomic(
            file_path, encoding, lambda f: json.dump(data, f, ensure_ascii=False, indent=JSON_FILE_INDENT),
            sync=sync, on_written=on_written, use_timeout=use_timeout, baseline=_baseline,
        )

    def write_guarded_text_atomic(self, file_path: str, data: str,
                                  check_destination: Callable[[str], None], *,
                                  before_commit: Callable[[], None]) -> None:
        """Publish a guarded external file using its verified physical parent.

        The destination guard runs before parent creation, after the parent is
        pinned, and immediately before the atomic commit. A redirected parent
        is refused and the temporary file is cleaned up through the same parent.
        """
        requested = os.path.abspath(file_path)
        directory = os.path.dirname(requested)
        before = PathInspection().inspect(directory)
        check_destination(requested)
        self.create_directory(directory)
        after = PathInspection().inspect(directory)
        if (not after.directory or after.physical != before.physical
                or before.identity is not None and before.identity != after.identity):
            raise OSError(f'external_change: Output directory changed during preparation: {requested}')
        physical = os.path.join(after.physical, os.path.basename(requested))
        self._write_atomic(physical, 'utf-8', lambda stream: stream.write(data), newline='\n',
                           guarded=(requested, after, check_destination), before_commit=before_commit)

    def write_text_atomic(self, file_path: str, data: str, encoding: str = 'utf-8', *,
                          sync: bool = True, on_written: Optional[Callable[[int], None]] = None,
                          _baseline: _WriteBaseline | None = None) -> None:
        """
        Atomically write a text file (e.g. TOML) via a temporary file.

        Args:
            file_path: Destination path.
            data: File contents.
            encoding: File encoding.
            sync: Synchronize contents and the Linux parent directory entry.
            on_written: Optional byte-size callback after success (IO thread).

        Raises:
            TimeoutError: If the write exceeds the timeout.
            OSError: On filesystem failures.
            FileDurabilityError: Replacement succeeded but directory sync failed.
        """
        self._write_atomic(file_path, encoding, lambda f: f.write(data), sync=sync, on_written=on_written,
                           baseline=_baseline)

    def write_fallback(self, path: str, data: Union[dict, str], *, sync: bool) -> None:
        """Save a private emergency copy without overwriting a colliding name."""
        def emit(stream: TextIO) -> None:
            if isinstance(data, str):
                stream.write(data)
            else:
                json.dump(data, stream, ensure_ascii=False, indent=JSON_FILE_INDENT)

        self._write_atomic(path, 'utf-8', emit, sync=sync, replace_existing=False)

    def create_text_if_absent(self, file_path: str, data: str) -> bool:
        """Atomically create UTF-8 text without replacing an existing destination."""
        try:
            self._write_atomic(file_path, 'utf-8', lambda stream: stream.write(data),
                               replace_existing=False, newline='\n')
        except FileExistsError:
            return False
        return True

    def _write_with_retry(self, file_path: str, encodings: list[str], max_retries: int, retry_delay: float,
                           atomic_write: Callable[[str, str, _WriteBaseline], None]) -> bool:
        """
        Shared retry with exponential backoff and an encoding fallback list.

        Used by write_json_with_retry and write_text_with_retry; the actual
        atomic write is delegated to ``atomic_write(file_path, encoding, baseline)``.

        Args:
            file_path: Destination path.
            encodings: Codecs to try in order.
            max_retries: Max attempts per encoding.
            retry_delay: Base delay between attempts.
            atomic_write: One-shot atomic write callback.

        Returns:
            True on success; False if every encoding/attempt failed.
        """
        initial = inspect_destination(file_path)
        for encoding in encodings:
            for attempt in range(max_retries):
                try:
                    unchanged(file_path, initial)
                    atomic_write(file_path, encoding, _WriteBaseline(initial))
                    return True

                except UnicodeEncodeError:
                    # Encoding mismatch - try the next codec, no backoff.
                    break

                except OSError as e:
                    unchanged(file_path, initial)
                    if isinstance(e, TimeoutError) or (isinstance(e, PermissionError) and e.errno is not None
                                                       and getattr(e, 'winerror', None) not in WINDOWS_BUSY_ERRORS):
                        raise FileOperationError(f'Write access or outcome unverified: {file_path}') from e
                    if not self._is_retryable_io_error(e):
                        return False
                    if attempt < max_retries - 1:
                        time.sleep(retry_delay * (2 ** attempt))
                    else:
                        # Exhausted retries for this path error; another
                        # encoding cannot fix a missing directory or lock.
                        return False

        return False

    def write_json_with_retry(self, file_path: str, data: dict,
                               max_retries: int = 3, retry_delay: float = 1.0, *,
                               sync: bool = True, on_written: Optional[Callable[[int], None]] = None) -> bool:
        """
        Write JSON with retry and fallback encodings.

        Args:
            file_path: Destination path.
            data: JSON-serializable data.
            max_retries: Max attempts per encoding.
            retry_delay: Base delay between attempts.
            sync: Synchronize contents and the Linux parent directory entry.
            on_written: Optional byte-size callback after success (IO thread).

        Returns:
            True on success; False on total failure.

        Raises:
            FileDurabilityError: Replacement succeeded but directory sync failed.
                This is not retried as a failed replacement.
        """
        encodings = ['utf-8', 'utf-8-sig', 'cp1251', 'latin-1']
        return self._write_with_retry(
            file_path, encodings, max_retries, retry_delay,
            lambda path, encoding, baseline: self.write_json_atomic(
                path, data, encoding, sync=sync, on_written=on_written, _baseline=baseline)
        )

    def write_text_with_retry(self, file_path: str, data: str,
                               max_retries: int = 3, retry_delay: float = 1.0, *,
                               sync: bool = True, on_written: Optional[Callable[[int], None]] = None) -> bool:
        """
        Write a text file (e.g. TOML) with retry.

        Unlike write_json_with_retry this does not walk encoding fallbacks —
        text config formats (TOML) are UTF-8 by specification.

        Args:
            file_path: Destination path.
            data: File contents.
            max_retries: Max attempts.
            retry_delay: Base delay between attempts.
            sync: Synchronize contents and the Linux parent directory entry.
            on_written: Optional byte-size callback after success (IO thread).

        Returns:
            True on success; False on total failure.

        Raises:
            FileDurabilityError: Replacement succeeded but directory sync failed.
                This is not retried as a failed replacement.
        """
        return self._write_with_retry(
            file_path, ['utf-8'], max_retries, retry_delay,
            lambda path, encoding, baseline: self.write_text_atomic(
                path, data, encoding, sync=sync, on_written=on_written, _baseline=baseline)
        )

    def _log_debug(self, message: str):
        """Log at DEBUG if a logger is attached."""
        if self.logger:
            self.logger.debug(message)

    def _log_warning(self, message: str):
        """Log at WARNING if a logger is attached."""
        if self.logger:
            self.logger.warning(message)

    def _log_error(self, message: str, include_traceback: bool = False):
        """Log at ERROR if a logger is attached."""
        if self.logger:
            self.logger.error(message, include_traceback)

def safe_read_file(file_path: str, description: str, file_ops: FileOperationsProtocol,
                    logger: Optional[Logger] = None, critical: bool = True,
                    as_text: Optional[bool] = None) -> Union[dict, str, None]:
    """
    Read a file as JSON or as raw text, turning every failure into one outcome.

    Args:
        file_path: Path to the file.
        description: Human-readable name of the file for messages.
        file_ops: File operations used for the read.
        logger: Logger for messages.
        critical: Raise on failure instead of returning None.
        as_text: Read mode. None picks it by extension (.json/.cache -> dict,
            anything else, including .toml -> text); True/False forces it.

    Returns:
        A dict (JSON mode), a str (text mode), or None when the read failed
        and critical is False.

    Raises:
        FileOperationError: On a read failure when critical is True.
    """
    if as_text is None:
        ext = os.path.splitext(file_path)[1].lower()
        as_text = ext not in ('.json', '.cache')

    def log_msg(msg: str, is_error: bool = False):
        """Log through the optional logger."""
        if logger:
            if is_error:
                logger.error(msg)
            else:
                logger.warning(msg)

    def fail(reason: str, source: Optional[BaseException]) -> None:
        """Single failure path: raise when critical, otherwise warn and fall through to None."""
        if critical:
            log_msg(f"Error: {reason}. Exiting.", is_error=True)
            raise FileOperationError(f"Failed to read {description}: {reason}") from source
        log_msg(f"Warning: {reason}. Proceeding without {description}.")

    try:
        if as_text:
            return file_ops.read_text_with_retry(file_path)
        return file_ops.read_json(file_path)
    except FileNotFoundError as e:
        fail(f"{description} not found", e)
        return None
    except TimeoutError as e:
        fail(f"timeout reading {description}", e)
        return None
    except json.JSONDecodeError as e:
        fail(f"{description} contains invalid JSON. Error: {e}", e)
        return None
    except PermissionError as e:
        fail(f"no permission to read {description}", e)
        return None
    except UnicodeDecodeError as e:
        fail(f"decoding error in {description}. Check encoding. Error: {e}", e)
        return None
    except Exception as e:  # noqa: BLE001 - unexpected read errors fold into fail()/None
        error_type = type(e).__name__

        if logger:
            is_debug = hasattr(logger, 'is_debug_mode') and logger.is_debug_mode
            if is_debug or critical:
                logger.error(f"Exception in safe_read_file: {error_type}: {e}", include_traceback=is_debug)

            if isinstance(e, AttributeError) and 'SIGALRM' in str(e):
                logger.error(
                    "SIGALRM not available (Windows detected). "
                    "File timeout features disabled. This is a code bug - please report."
                )

            if critical:
                logger.error("About to raise FileOperationError from safe_read_file")
                logger.error(f"  File: {file_path}")
                logger.error(f"  Description: {description}")
                logger.error(f"  Exception type: {error_type}")
                logger.error(f"  Exception message: {e}")

        fail(f"unexpected error reading {description} ({error_type}: {e})", e)
        return None

def safe_write_file(file_path: str, data: Union[dict, str], description: str,
                    file_ops: FileOperationsProtocol, logger: Optional[Logger] = None,
                    max_retries: int = 3, retry_delay: float = 1.0, *, sync: bool = True) -> bool:
    """
    Write a file atomically with retries and an emergency fallback copy.

    The mode follows the type of data: dict -> JSON, str -> text (e.g. TOML).

    Args:
        file_path: Path to the file.
        data: Content (dict for JSON, str for text).
        description: Human-readable name of the file for messages.
        file_ops: File operations used for the write; also supplies the
            large-file warning threshold.
        logger: Logger for messages.
        max_retries: Attempts before falling back.
        retry_delay: Base delay between attempts, seconds.
        sync: Synchronize contents and the Linux parent directory entry. False
            keeps atomic replacement without requesting durable storage.

    Returns:
        True on success, False on a write error that was only logged.

    Raises:
        FileOperationError: When the regular write failed, whether or not the
            fallback copy {file_path}.fallback_<ts>.{json|txt} was saved.
        FileDurabilityError: A file was replaced but directory sync failed.
            No replacement retry or emergency fallback is attempted in this case.
    """
    is_debug = hasattr(logger, 'is_debug_mode') and logger.is_debug_mode if logger else False
    as_text = isinstance(data, str)
    threshold_mb = file_ops.large_file_threshold_mb

    def report_size(written_bytes: int) -> None:
        """Log the flushed file size without serializing the payload again."""
        data_size_mb = written_bytes / BYTES_PER_MIB
        if data_size_mb > threshold_mb and logger:
            logger.warning(
                f"Large file warning: {description} is {data_size_mb:.2f} MB. "
                f"This may cause performance issues.")

        if is_debug and logger:
            logger.debug(f"Wrote {description}: {data_size_mb:.2f} MB")

    try:
        success = (
            file_ops.write_text_with_retry(
                file_path, data, max_retries, retry_delay, sync=sync, on_written=report_size)
            if isinstance(data, str)
            else file_ops.write_json_with_retry(
                file_path, data, max_retries, retry_delay, sync=sync, on_written=report_size)
        )

        if success:
            if is_debug and logger:
                logger.debug(f"Successfully wrote {description}")
            return True
        else:
            if logger:
                logger.error(f"Failed to write {description} after {max_retries} retries. Attempting fallback save...")

            # Emergency copy next to the target; the raise that reports
            # success must stay outside this try so it is not treated as
            # a failed fallback write.
            suffix = 'txt' if as_text else 'json'
            fallback_path = f"{file_path}.fallback_{int(time.time())}.{suffix}"
            try:
                file_ops.write_fallback(fallback_path, data, sync=sync)
            except FileDurabilityError:
                raise
            except Exception as fallback_error:
                if logger:
                    logger.error(f"Fallback save failed: {fallback_error}. DATA MAY BE LOST!")
                raise FileOperationError(f"Complete failure writing {description}") from fallback_error

            if logger:
                logger.warning(f"Data saved to fallback file: {fallback_path}")
            raise FileOperationError(f"Failed to write {description}, saved to {fallback_path}")

    except FileDurabilityError as exc:
        if logger:
            logger.error(str(exc))
        raise
    except FileOperationError:
        raise  # Re-raise FileOperationError unchanged.
    except PermissionError:
        if logger:
            logger.warning(f"Warning: No permission to write to {description}. Skipping.")
        return False
    except OSError as e:
        if logger:
            logger.warning(f"Warning: OS error writing to {description}. Error: {e}. Skipping.")
        return False
    except Exception as e:  # noqa: BLE001 - unexpected write errors are logged and skipped
        if is_debug and logger:
            logger.error(f"Exception in safe_write_file: {e}", include_traceback=True)
        if logger:
            logger.warning(f"Warning: Unexpected error writing to {description}. Skipping.")
        return False
