"""Released 1.1.4 schemas used by the explicit compatibility adapter."""

from llm_conductor.source_contracts.schema_114 import CONDUCTOR_SCHEMA, LLM_SCHEMA
from llm_conductor.source_contracts.schema_types import FileSchema

SOURCE_COMMIT = '35626c23a7a058ef97c4509a52548cc8960259c9'


def legacy_schema(name: str) -> FileSchema:
    """Return the released schema independently of current defaults."""
    return {LLM_SCHEMA.file_name: LLM_SCHEMA, CONDUCTOR_SCHEMA.file_name: CONDUCTOR_SCHEMA}[name]
