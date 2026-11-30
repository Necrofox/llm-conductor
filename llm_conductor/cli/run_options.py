"""Stage and mode choices shared by processing and review commands."""
from dataclasses import dataclass
from typing import Tuple

from llm_conductor.cli.targets import TargetEntry
from llm_conductor.constants import (
    MODE_STRICT,
    MODE_STYLE,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    RUN_STAGE_ALL,
    RUN_STAGE_TRANSLATE,
    RUN_STAGE_VERIFY,
)


@dataclass(frozen=True)
class RunOptions:
    """Pipeline choices for one file (or the default for a lone JSON target)."""

    stage: str = RUN_STAGE_ALL
    strict: bool = False

    @classmethod
    def for_entry(cls, entry: TargetEntry) -> 'RunOptions':
        """Build options from a resolved ``TargetEntry``."""
        return cls(stage=entry.stage, strict=entry.strict)

    @property
    def translates(self) -> bool:
        """True when the translation stage runs."""
        return self.stage in (RUN_STAGE_ALL, RUN_STAGE_TRANSLATE)

    @property
    def verifies(self) -> bool:
        """True when the verification stage runs."""
        return self.stage in (RUN_STAGE_ALL, RUN_STAGE_VERIFY)

    @property
    def translation_mode(self) -> str:
        """MODE_STRICT or MODE_STYLE."""
        return MODE_STRICT if self.strict else MODE_STYLE

    @property
    def operations(self) -> Tuple[str, ...]:
        """Operation types of the stages that run, in pipeline order."""
        selected = []
        if self.translates:
            selected.append(OPERATION_TRANSLATION)
        if self.verifies:
            selected.append(OPERATION_VERIFICATION)
        return tuple(selected)


