"""Access rules common to file publication and migration."""
import contextlib
import os
import stat
import sys
import uuid
from dataclasses import dataclass
from typing import Any, Iterator

from llm_conductor.constants import STAGING_TOKEN_LENGTH
from llm_conductor.exceptions import FileOperationError
from llm_conductor.interfaces import AccessProtocol

if sys.platform == 'win32':
    from llm_conductor.core import access_windows
    platform: AccessProtocol = access_windows
else:
    from llm_conductor.core import access_posix
    platform = access_posix

Access = dict[str, Any]


@dataclass(frozen=True)
class Destination:
    """A physical destination and its original access, independent of contents."""

    identity: tuple[int, int, int, int]
    access: Access


def inspect_destination(path: str) -> Destination | None:
    """Distinguish a missing destination from an unsafe or unreadable one."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise FileOperationError(f'Unsupported or redirected destination: {path}')
    try:
        access = platform.capture(path)
    except OSError as exc:
        raise FileOperationError(f'Cannot verify destination permissions: {path}') from exc
    return Destination((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns), access)


def unchanged(path: str, before: Destination | None) -> None:
    """Reject an unexpected replacement or an ACL-only edit."""
    if inspect_destination(path) != before:
        raise FileOperationError(f'external_change: Destination or access changed: {path}')


@dataclass(frozen=True)
class ParentStamp:
    """Identity and access of a physical directory, excluding mutable timestamps."""

    path: str
    identity: tuple[int, int]
    access: Access


def verify_parent(path: str) -> ParentStamp:
    """Reject unsafe redirection and unprotected POSIX writable parents."""
    parent = os.path.abspath(os.path.dirname(path) or '.')
    while not os.path.lexists(parent):
        next_parent = os.path.dirname(parent)
        if next_parent == parent:
            raise FileOperationError(f'Cannot resolve parent for {path}')
        parent = next_parent
    info = os.lstat(parent)
    if (not stat.S_ISDIR(info.st_mode)
            or os.path.normcase(os.path.realpath(parent)) != os.path.normcase(parent)
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise FileOperationError(f'Unsafe parent for {path}')
    if sys.platform != 'win32' and info.st_mode & stat.S_IWOTH and not info.st_mode & stat.S_ISVTX:
        raise FileOperationError(f'Unrestricted writable parent for {path}')
    access = platform.capture(parent)
    current = os.lstat(parent)
    if not os.path.samestat(info, current):
        raise FileOperationError(f'Parent changed for {path}')
    return ParentStamp(parent, (info.st_dev, info.st_ino), access)


def require_account_owner(path: str) -> None:
    """Require ownership of historical instructions without trusted ACL records."""
    access = platform.capture(path)
    if sys.platform == 'win32':
        # Released tools used default creation permissions, including the token's
        # owner-capable group when Windows assigned it as the default owner.
        owner = access['owner_sid']
        owned = owner == access_windows.account() or owner == access_windows.default_owner()
    else:
        owned = access['uid'] == os.geteuid() and not (access['mode'] & 0o022)
    if not owned:
        raise FileOperationError(f'Cannot verify archive authority: {path}')


def require_private(path: str) -> None:
    """Refuse sensitive writes unless the object is private from creation."""
    info = os.lstat(path)
    if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not platform.private(platform.capture(path))):
        raise FileOperationError(f'Cannot verify closed access: {path}')


def set_access(path: str, access: Access) -> None:
    """Apply verified permissions, refusing unsupported or lossy transfers."""
    try:
        if platform.capture(path) != access:
            platform.apply(path, access)
        if platform.capture(path) != access:
            raise FileOperationError(f'Cannot preserve file access: {path}')
    except OSError as exc:
        raise FileOperationError(f'Cannot apply file access: {path}') from exc


@contextlib.contextmanager
def staging(directory: str, access: Access | None) -> Iterator[tuple[str, int]]:
    """Yield an exclusively created private temporary, shielding shared final ACLs."""
    token = uuid.uuid4().hex[:STAGING_TOKEN_LENGTH]
    parent = directory
    if access is not None and not platform.private(access):
        parent = os.path.join(directory, f'.{token}.stage')
        platform.create(parent, directory=True)
    try:
        if parent != directory:
            require_private(parent)
        path = os.path.join(parent, f'.{token}.tmp')
        fd = platform.create(path)
        try:
            require_private(path)
        except (OSError, FileOperationError):
            os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(path)
            raise
        yield path, fd
    finally:
        if parent != directory:
            with contextlib.suppress(OSError):
                os.rmdir(parent)
