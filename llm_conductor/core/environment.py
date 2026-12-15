"""Immutable environment capture retaining the host's variable lookup semantics."""
import os
from types import MappingProxyType
from typing import Iterator, Mapping, Optional


class EnvironmentSnapshot(Mapping[str, str]):
    """A detached mapping; native Windows environment names remain case insensitive."""

    _values: Mapping[str, str]
    _fold: bool

    def __init__(self, environ: Optional[Mapping[str, str]] = None) -> None:
        """Capture values once, or retain an existing immutable capture.

        Args:
            environ: Explicit mappings keep their own exact key spelling.
                None or os.environ captures the native process environment.
        """
        if isinstance(environ, EnvironmentSnapshot):
            self._values = environ._values
            self._fold = environ._fold
        else:
            self._fold = os.name == 'nt' and (environ is None or environ is os.environ)
            self._values = MappingProxyType(dict(os.environ if environ is None else environ))

    def __getitem__(self, key: str) -> str:
        """Read a captured value using the original lookup convention."""
        return self._values[key.upper() if self._fold else key]

    def __iter__(self) -> Iterator[str]:
        """Iterate captured variable names."""
        return iter(self._values)

    def __len__(self) -> int:
        """Return the number of captured variables."""
        return len(self._values)
