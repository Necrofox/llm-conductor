"""Portable file identities shared by storage and CLI adapters."""
import os
import stat
import sys
from dataclasses import dataclass

from llm_conductor.constants import MANIFEST_DRIVE_PATTERN, WINDOWS_DRIVE_REMOTE


def canonical_path(path: str) -> str:
    """Return the host-normalized physical identity of a path."""
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def validate_path_text(path: str) -> str:
    """Reject empty paths and characters that cannot be passed to filesystem APIs."""
    if not path.strip() or '\x00' in path:
        raise ValueError('Expected a nonempty filesystem path without NUL characters.')
    return path


@dataclass(frozen=True)
class PathInfo:
    """A normalized path and its existing physical identity, if available."""

    path: str
    physical: str
    mode: int | None
    identity: tuple[int, int] | None

    @property
    def directory(self) -> bool:
        """Whether the existing object is a directory."""
        return self.mode is not None and stat.S_ISDIR(self.mode)

    @property
    def regular_file(self) -> bool:
        """Whether the existing object is an ordinary file."""
        return self.mode is not None and stat.S_ISREG(self.mode)


class PathInspection:
    """Cache filesystem identities for one read-only path-validation pass."""

    def __init__(self) -> None:
        self._paths: dict[str, PathInfo] = {}

    def inspect(self, path: str) -> PathInfo:
        """Inspect each distinct host path once, including absent destinations."""
        normalized = os.path.normcase(os.path.abspath(validate_path_text(path)))
        if normalized not in self._paths:
            physical = canonical_path(normalized)
            try:
                details = os.stat(normalized)
            except (FileNotFoundError, NotADirectoryError):
                mode = None
                identity = None
            else:
                mode = details.st_mode
                identity = (details.st_dev, details.st_ino) if details.st_ino else None
            self._paths[normalized] = PathInfo(normalized, physical, mode, identity)
        return self._paths[normalized]


def paths_alias(left: str, right: str) -> bool:
    """Check both resolved path spellings and existing filesystem aliases."""
    if canonical_path(left) == canonical_path(right):
        return True
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def is_remote_path(path: str) -> bool:
    """Detect a UNC path or a Windows remote drive for local SQLite work."""
    normalized = os.path.abspath(path)
    if normalized.startswith(('\\\\', '//')):
        return True
    if sys.platform != 'win32':
        return False
    drive = os.path.splitdrive(normalized)[0]
    if not drive:
        return False
    import ctypes
    kind = ctypes.windll.kernel32.GetDriveTypeW(drive + '\\')
    return int(kind) == WINDOWS_DRIVE_REMOTE


def portable_relative_path(path: str) -> str:
    """
    Normalize a target-relative path to POSIX separators.

    Used as the stable file identity in ``run_report.json``, leaves
    sidecars, and heartbeat snapshots so the same nested manifest input
    serializes identically on Windows and POSIX. Accepts older native
    separator forms (``\\\\``) so consumers can migrate without dropping
    records.
    """
    return path.replace('\\', '/')


def host_relative_path(portable: str) -> str:
    """
    Convert a portable relative path to a host-OS relative path.

    Args:
        portable: Target-relative path with ``/`` (or legacy ``\\\\``) separators.

    Returns:
        Path suitable for ``os.path.join`` on the current platform.

    Raises:
        ValueError: If the path is empty, rooted, contains a drive prefix,
            or contains ``.`` or ``..`` components.
    """
    normalized = portable_relative_path(portable)
    parts = [part for part in normalized.split('/') if part]
    if (not parts or normalized.startswith('/') or any(
            part in (os.curdir, os.pardir)
            or os.path.splitdrive(part)[0]
            or MANIFEST_DRIVE_PATTERN.match(part)
            for part in parts)):
        raise ValueError(
            "Expected a non-empty relative file path without roots, drive prefixes or dot components")
    return os.path.join(*parts)


def valid_native_relative_path(value: object) -> bool:
    """Check the exact portable spelling accepted by native v10 addresses."""
    if not isinstance(value, str) or '\\' in value or any(ord(char) < 32 for char in value):
        return False
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return all(part and part not in ('.', '..') and not MANIFEST_DRIVE_PATTERN.match(part)
               for part in value.split('/'))


def native_relative_identity(path: str, base: str) -> str:
    """Produce a native identity from host-relative components without lossy normalization."""
    relative = os.path.relpath(path, base)
    portable = relative.replace(os.sep, '/')
    if not valid_native_relative_path(portable):
        raise ValueError('Expected an exact portable native file identity.')
    return portable


def valid_native_key_path(value: object) -> bool:
    """Check typed structural segments for a native JSON string-leaf address."""
    if not isinstance(value, (list, tuple)):
        return False
    for segment in value:
        if type(segment) is int and segment >= 0:
            continue
        if type(segment) is not str:
            return False
        try:
            segment.encode('utf-8')
        except UnicodeEncodeError:
            return False
    return True


