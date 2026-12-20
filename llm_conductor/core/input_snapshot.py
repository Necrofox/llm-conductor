"""Exact input bytes and the physical identity used for native preparation."""
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Iterable

from llm_conductor.core.migration_guard import require_no_migration
from llm_conductor.core.paths import PathInspection
from llm_conductor.exceptions import TargetError
from llm_conductor.interfaces import FileOperationsProtocol


@dataclass(frozen=True)
class InputStamp:
    """Physical identity and digest of the bytes supplied to a parser."""

    physical: str
    identity: tuple[int, int] | None
    digest: str


@dataclass(frozen=True)
class InputSnapshot:
    """One bounded read of an ordinary file."""

    stamp: InputStamp
    data: bytes = field(repr=False)

    def text(self) -> str:
        """Decode the exact bytes without translating physical line endings."""
        return self.data.decode('utf-8')


def read_input_snapshot(path: str, file_ops: FileOperationsProtocol) -> InputSnapshot:
    """Capture material and identity together, refusing filesystem redirection."""
    try:
        before = PathInspection().inspect(path)
        require_no_migration(before.physical)
        if not before.regular_file:
            raise TargetError(f'Expected a regular file: {path}')
        data, identity = file_ops.read_regular_bytes(path)
        after = PathInspection().inspect(path)
    except OSError as error:
        raise TargetError(f'Cannot read selected input {path}: {error}') from error
    if before != after or after.identity != identity or not after.regular_file:
        raise TargetError(f'external_change: input changed during preparation: {path}')
    return InputSnapshot(InputStamp(after.physical, identity, sha256(data).hexdigest()), data)


def recheck_input_stamps(stamps: Iterable[tuple[str, InputStamp]], file_ops: FileOperationsProtocol) -> None:
    """Refuse a changed or inaccessible captured input before reporting success."""
    for path, expected in stamps:
        try:
            actual = read_input_snapshot(path, file_ops).stamp
        except TargetError as error:
            raise TargetError(f'external_change: input cannot be rechecked: {path}') from error
        if actual != expected:
            raise TargetError(f'external_change: input changed during preparation: {path}')
