"""Portable file identities shared by storage and CLI adapters."""
import os

from llm_conductor.constants import MANIFEST_DRIVE_PATTERN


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


