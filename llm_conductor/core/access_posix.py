"""Closed creation and canonical numeric Linux POSIX ACL snapshots."""
import errno
import os
import stat
import struct
import sys
from typing import Any, Mapping

from llm_conductor.constants import (
    POSIX_ACL_TAGS,
    POSIX_ACL_UNDEFINED_ID,
    POSIX_ACL_VERSION,
    PRIVATE_DIRECTORY_MODE,
    PRIVATE_FILE_MODE,
)

if sys.platform != 'win32':
    def _acl(path: str, name: str) -> str | None:
        if sys.platform != 'linux':
            raise OSError('POSIX ACL inspection unavailable on this platform')
        try:
            data = os.getxattr(path, 'system.posix_acl_' + name, follow_symlinks=False)
        except OSError as error:
            if error.errno in (errno.ENODATA, errno.ENOTSUP):
                return None
            raise
        if not data.startswith(struct.pack('<I', POSIX_ACL_VERSION)):
            raise OSError('Unknown POSIX ACL format')
        lines = []
        for tag, bits, who in struct.iter_unpack('<HHI', data[struct.calcsize('<I'):]):
            subject = '' if who == POSIX_ACL_UNDEFINED_ID else str(who)
            rights = ''.join(c if bits & mask else '-' for c, mask in zip('rwx', (4, 2, 1)))
            lines.append(f'{POSIX_ACL_TAGS[tag]}:{subject}:{rights}')
        return '\n'.join(lines)


    def capture(path: str) -> dict[str, Any]:
        """Read mode, ownership and extended ACLs without following a link."""
        info = os.lstat(path)
        return {'platform': 'posix', 'uid': info.st_uid, 'gid': info.st_gid, 'mode': stat.S_IMODE(info.st_mode),
                    'access_acl': _acl(path, 'access'),
                    'default_acl': _acl(path, 'default') if stat.S_ISDIR(info.st_mode) else None}


    def private(access: Mapping[str, Any]) -> bool:
        """Require owner-only access, with no inherited grants for children."""
        return (access['uid'] == os.geteuid() and access['mode'] in (PRIVATE_FILE_MODE, PRIVATE_DIRECTORY_MODE)
                and access['default_acl'] is None and access['access_acl'] is None)


    def _remove_acl(path: str, name: str) -> None:
        try:
            os.removexattr(path, 'system.posix_acl_' + name, follow_symlinks=False)
        except OSError as error:
            if error.errno not in (errno.ENODATA, errno.ENOTSUP):
                raise


    def create(path: str, *, directory: bool = False) -> int:
        """Create exclusively, constraining any inherited ACL before writing."""
        fd = -1
        if directory:
            os.mkdir(path, PRIVATE_DIRECTORY_MODE)
        else:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, PRIVATE_FILE_MODE)
        try:
            if directory:
                _remove_acl(path, 'default')
            _remove_acl(path, 'access')
            os.chmod(path, PRIVATE_DIRECTORY_MODE if directory else PRIVATE_FILE_MODE)
            return fd
        except OSError:
            if fd >= 0:
                os.close(fd)
            raise


    def apply(path: str, access: Mapping[str, Any]) -> None:
        """Rebuild a verified access ACL inside a private staging directory."""
        info = os.lstat(path)
        if (info.st_uid, info.st_gid) != (access['uid'], access['gid']):
            os.chown(path, access['uid'], access['gid'], follow_symlinks=False)
        os.chmod(path, access['mode'])
        if access['access_acl'] is None:
            _remove_acl(path, 'access')
            return
        data = bytearray(struct.pack('<I', POSIX_ACL_VERSION))
        for line in access['access_acl'].splitlines():
            label, subject, rights = line.split(':')
            tag = next(k for k, v in POSIX_ACL_TAGS.items() if v == label and (k in (2, 8)) == bool(subject))
            bits = sum(mask for c, mask in zip(rights, (4, 2, 1)) if c != '-')
            data.extend(struct.pack('<HHI', tag, bits, int(subject) if subject else POSIX_ACL_UNDEFINED_ID))
        os.setxattr(path, 'system.posix_acl_access', bytes(data), follow_symlinks=False)
