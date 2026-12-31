# -*- coding: utf-8 -*-
"""
Declarative schema of the two configuration files, llm.toml and conductor.toml.

The schema is the single source of truth for every section and key: its value
type, its default and its one-line description. Strict validation of a loaded
document (unknown keys, wrong types) and the commented templates written by
the ``init`` command are both derived from it, so a key cannot exist in one
place and be missing from the other.

Value invariants (ranges, non-empty strings) are not repeated here - they
belong to the ``validate()`` methods of the dataclasses in llm_conductor/config.py.
"""
import difflib
import math
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Tuple

from llm_conductor.constants import (
    CONDUCTOR_CONFIG_FILENAME,
    CONFIG_KEY_SUGGESTION_CUTOFF,
    CONTEXT_FILENAME,
    CONTEXT_MATCH_LAST,
    DEFAULT_API_KEEP_ALIVE,
    DEFAULT_CACHE_AUTO_SAVE_INTERVAL,
    DEFAULT_CACHE_DIR,
    DEFAULT_CACHE_ENABLED,
    DEFAULT_CACHE_EXPIRY_DAYS,
    DEFAULT_CACHE_MAX_SIZE,
    DEFAULT_CONTEXT_RULES,
    DEFAULT_DEDUP_ENABLED,
    DEFAULT_DEDUP_LOG_INTERVAL,
    DEFAULT_FAIL_ON_ANY_ERROR,
    DEFAULT_FILE_OPERATION_TIMEOUT,
    DEFAULT_GLOSSARY_CACHE_MAX_SIZE,
    DEFAULT_HEARTBEAT_INTERVAL_SEC,
    DEFAULT_LARGE_FILE_THRESHOLD_MB,
    DEFAULT_LOG_DIR,
    DEFAULT_LOG_EXTENDED_DIAGNOSTIC,
    DEFAULT_LOG_LEVEL,
    DEFAULT_LOG_RETENTION_DAYS,
    DEFAULT_MASK_PATTERN,
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    DEFAULT_MAX_ERROR_DISPLAY,
    DEFAULT_MAX_FAILURE_RATIO,
    DEFAULT_MAX_RECURSION_DEPTH,
    DEFAULT_MAX_TOKENS_PARAM,
    DEFAULT_OLLAMA_OMIT_PARAMETERS,
    DEFAULT_OPENAI_OMIT_PARAMETERS,
    DEFAULT_PREFLIGHT_CHECK_AVAILABILITY,
    DEFAULT_PREFLIGHT_TIMEOUT,
    DEFAULT_PROFILE_DESCRIPTION,
    DEFAULT_PROFILE_NAME,
    DEFAULT_REFINE_SYSTEM_PROMPT,
    DEFAULT_REFINE_USER_PROMPT,
    DEFAULT_REQUIRED_CONTENT_PATTERN,
    DEFAULT_RESUME_SAVE_INTERVAL,
    DEFAULT_SAMPLING_FREQUENCY_PENALTY,
    DEFAULT_SAMPLING_NUM_CTX,
    DEFAULT_SAMPLING_NUM_PREDICT,
    DEFAULT_SAMPLING_PRESENCE_PENALTY,
    DEFAULT_SAMPLING_REPEAT_PENALTY,
    DEFAULT_SAMPLING_TEMPERATURE,
    DEFAULT_SAMPLING_TOP_K,
    DEFAULT_SAMPLING_TOP_P,
    DEFAULT_STOP_SEQUENCES,
    DEFAULT_TRANSFORM_SYSTEM_PROMPT,
    DEFAULT_TRANSFORM_USER_PROMPT,
    DEFAULT_TRANSLATION_API_TIMEOUT,
    DEFAULT_TRANSLATION_API_TYPE,
    DEFAULT_TRANSLATION_API_URL,
    DEFAULT_TRANSLATION_MAX_RETRIES,
    DEFAULT_TRANSLATION_MODEL,
    DEFAULT_TRANSLATION_RETRY_BACKOFF_FACTOR,
    DEFAULT_TRANSLATION_SYSTEM_PROMPT,
    DEFAULT_TRANSLATION_USER_PROMPT,
    DEFAULT_VALIDATION_ALLOWED_SCRIPTS,
    DEFAULT_VALIDATION_CHECK_TAG_NESTING,
    DEFAULT_VALIDATION_ENABLED,
    DEFAULT_VALIDATION_LATIN_POLICY,
    DEFAULT_VALIDATION_MAX_LENGTH_RATIO,
    DEFAULT_VALIDATION_MAX_LENGTH_SLACK,
    DEFAULT_VALIDATION_SAVE_REJECTED_REPLIES,
    DEFAULT_VALIDATION_VOID_TAGS,
    DEFAULT_VERIFICATION_API_TIMEOUT,
    DEFAULT_VERIFICATION_API_TYPE,
    DEFAULT_VERIFICATION_API_URL,
    DEFAULT_VERIFICATION_MAX_RETRIES,
    DEFAULT_VERIFICATION_MODEL,
    DEFAULT_VERIFICATION_RETRY_BACKOFF_FACTOR,
    DEFAULT_VERIFICATION_SYSTEM_PROMPT,
    DEFAULT_VERIFICATION_USER_PROMPT,
    LLM_CONFIG_FILENAME,
    MAX_OPENAI_STOP_SEQUENCES,
    MAX_TEMPERATURE,
    MAX_TOP_P,
    MIN_TEMPERATURE,
    MIN_TOP_P,
    NATIVE_PROFILE_DESCRIPTION,
    NATIVE_RUN_STAGES,
    NATIVE_SAMPLING_OMITTABLE_PARAMETERS,
    NATIVE_SCHEMA_VERSION,
    PROFILE_FILENAME,
    RUN_STAGE_ALL,
    SAMPLING_OMITTABLE_PARAMETERS,
    STAGE_REFINE,
    STAGE_TRANSFORM,
    VALID_ALLOWED_SCRIPTS,
    VALID_API_TYPES,
    VALID_LATIN_POLICIES,
    VALID_LOG_LEVELS,
    VALID_MAX_TOKENS_PARAMS,
)
from llm_conductor.exceptions import ConfigValidationError

SectionPath = Tuple[str, ...]


class ValueKind(Enum):
    """TOML value type a setting accepts; the enum value is its human-readable name."""

    STRING = "string"
    INTEGER = "integer"
    FLOAT = "number"
    BOOLEAN = "boolean"
    STRING_LIST = "list of strings"
    KEY_PATH = "list of string keys and non-negative integer indices"

    def accepts(self, value: Any) -> bool:
        """
        Check a parsed TOML value against this kind.

        bool is a subclass of int in Python, so booleans are rejected
        explicitly for numeric kinds; an integer is a valid FLOAT.

        Args:
            value: Value produced by tomllib.

        Returns:
            True if the value has this kind.
        """
        if self is ValueKind.BOOLEAN:
            return isinstance(value, bool)
        if isinstance(value, bool):
            return False
        if self is ValueKind.STRING:
            return isinstance(value, str)
        if self is ValueKind.INTEGER:
            return isinstance(value, int)
        if self is ValueKind.FLOAT:
            return isinstance(value, (int, float))
        if self is ValueKind.KEY_PATH:
            return isinstance(value, list) and all(
                isinstance(item, str) or (type(item) is int and item >= 0) for item in value
            )
        return isinstance(value, list) and all(isinstance(item, str) for item in value)

    def normalize(self, value: Any) -> Any:
        """
        Convert an accepted value to its canonical immutable Python form.

        Args:
            value: Value for which accepts() returned True.

        Returns:
            float for FLOAT, tuple for STRING_LIST, the value itself otherwise.
        """
        if self is ValueKind.FLOAT:
            return float(value)
        if self in (ValueKind.STRING_LIST, ValueKind.KEY_PATH):
            return tuple(value)
        return value


@dataclass(frozen=True)
class Setting:
    """
    One key of a configuration section.

    Attributes:
        key: Key name inside its section.
        kind: Accepted value type.
        default: Value used when the key is absent.
        description: One line for the template comment, including the valid
            range when there is one.
        multiline: Render the default as a multi-line literal string.
        template_default: Value written by ``init`` when it must differ from
            ``default`` (example profile vs language-agnostic absent-key
            resolve); None means ``init`` writes ``default``.
        required: Whether the authored key must be present.
        minimum, maximum: Inclusive numeric bounds for native declarations.
        choices: Allowed string values or string list members.
        case: Optional ASCII case normalization for a string choice.
        nonempty, nonblank: Restrictions on authored text values.
    """

    key: str
    kind: ValueKind
    default: Any
    description: str
    multiline: bool = False
    template_default: Any = None
    required: bool = False
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    choices: Tuple[str, ...] = ()
    case: Optional[str] = None
    nonempty: bool = False
    nonblank: bool = False

    @property
    def init_value(self) -> Any:
        """Value ``init`` writes for this key."""
        return self.default if self.template_default is None else self.template_default

    def normalize(self, value: Any) -> Any:
        """Normalize a value to its effective immutable form."""
        value = self.kind.normalize(value)
        if self.case == 'upper':
            return value.upper()
        if self.case == 'lower':
            return value.lower()
        return value

    def constraint_error(self, value: Any) -> Optional[str]:
        """Return a value-independent error for an invalid native setting."""
        if self.kind is ValueKind.FLOAT:
            try:
                if not math.isfinite(value):
                    return 'must be finite'
            except OverflowError:
                return 'must be finite'
        if self.case is not None and not value.isascii():
            return f'must use values from {", ".join(self.choices)}'
        value = self.normalize(value)
        if self.minimum is not None and value < self.minimum:
            return f'must be at least {self.minimum:g}'
        if self.maximum is not None and value > self.maximum:
            return f'must be at most {self.maximum:g}'
        if self.nonempty and not value:
            return 'must not be empty'
        if self.nonblank and not value.strip():
            return 'must not be blank'
        if self.choices:
            items = value if self.kind is ValueKind.STRING_LIST else (value,)
            if any(item not in self.choices for item in items):
                return f'must use values from {", ".join(self.choices)}'
        return None


@dataclass(frozen=True)
class Section:
    """
    A TOML table with its settings.

    Attributes:
        path: Table path, e.g. ("translation", "sampling", "ollama").
        description: One line rendered above the table header.
        settings: Keys of the table, in template order.
    """

    path: SectionPath
    description: str
    settings: Tuple[Setting, ...]

    @property
    def name(self) -> str:
        """Dotted table name as written in a TOML header."""
        return ".".join(self.path)

    def find(self, key: str) -> Optional[Setting]:
        """
        Look up a setting by key.

        Args:
            key: Key name inside this section.

        Returns:
            The setting, or None if the section has no such key.
        """
        for setting in self.settings:
            if setting.key == key:
                return setting
        return None


@dataclass(frozen=True)
class TableArray:
    """
    A TOML array of tables (``[[rules]]``) with a fixed row shape.

    ``init_rows`` is what ``init`` writes. Loading a file does not fill a
    missing or empty array from ``init_rows``: the rows in the file are the
    whole catalog.
    """

    path: SectionPath
    description: str
    row: Tuple[Setting, ...]
    init_rows: Tuple[Mapping[str, Any], ...] = ()
    required: bool = False
    min_items: int = 0

    @property
    def name(self) -> str:
        """Dotted name of the array."""
        return ".".join(self.path)

    def find(self, key: str) -> Optional[Setting]:
        """Look up a row key."""
        for setting in self.row:
            if setting.key == key:
                return setting
        return None


@dataclass(frozen=True)
class TableMap:
    """
    Open-named subtables (``[templates.<name>]``) that share one entry shape.
    """

    path: SectionPath
    description: str
    entry: Tuple[Setting, ...]

    @property
    def name(self) -> str:
        """Dotted name of the map."""
        return ".".join(self.path)

    def find(self, key: str) -> Optional[Setting]:
        """Look up an entry key."""
        for setting in self.entry:
            if setting.key == key:
                return setting
        return None


class FileSchema:
    """
    Schema of one configuration file.

    Validates a parsed TOML document strictly - every unknown table or key
    and every value of a wrong type is an error - and resolves it into a
    read-only mapping with defaults filled in. Instances are immutable after
    construction and safe to share between threads.
    """

    def __init__(self, file_name: str, header: str, sections: Tuple[Section, ...] = (),
                 *, arrays: Tuple[TableArray, ...] = (), maps: Tuple[TableMap, ...] = (),
                 version: Optional[int] = None):
        """
        Args:
            file_name: Default file name, used in templates.
            header: Comment block rendered at the top of the template.
            sections: Fixed tables of the file, in template order.
            arrays: Arrays of tables (``[[name]]``).
            maps: Open-named subtables that share one entry shape.
            version: Required native format version, checked before the remaining fields.

        Raises:
            ValueError: If two sections, arrays or maps share a path.
        """
        self.file_name = file_name
        self.header = header
        self.sections = sections
        self.arrays = arrays
        self.maps = maps
        self.version = version
        self._by_path: Dict[SectionPath, Section] = {}
        for section in sections:
            if section.path in self._by_path:
                raise ValueError(f"Duplicate section [{section.name}] in schema of {file_name}")
            self._by_path[section.path] = section
        self._arrays: Dict[SectionPath, TableArray] = {}
        for array in arrays:
            if array.path in self._by_path or array.path in self._arrays:
                raise ValueError(f"Duplicate table [[{array.name}]] in schema of {file_name}")
            self._arrays[array.path] = array
        self._maps: Dict[SectionPath, TableMap] = {}
        for table_map in maps:
            if table_map.path in self._by_path or table_map.path in self._arrays or table_map.path in self._maps:
                raise ValueError(f"Duplicate table [{table_map.name}] in schema of {file_name}")
            self._maps[table_map.path] = table_map
        self._children: Dict[SectionPath, Tuple[str, ...]] = self._build_children()

    def _build_children(self) -> Dict[SectionPath, Tuple[str, ...]]:
        """Map every table path, including pure containers like [translation], to its sub-table names."""
        children: Dict[SectionPath, List[str]] = {}
        for section in self.sections:
            for depth in range(len(section.path)):
                parent, child = section.path[:depth], section.path[depth]
                names = children.setdefault(parent, [])
                if child not in names:
                    names.append(child)
        return {path: tuple(names) for path, names in children.items()}

    def resolve(self, document: Mapping[str, Any], source: Optional[str] = None
                ) -> Mapping[str, Mapping[str, Any]]:
        """
        Validate a parsed document and fill in defaults.

        Args:
            document: Result of tomllib.loads().
            source: File name for error messages; defaults to the schema's file name.

        Returns:
            Read-only mapping {section name: {key: value}} covering every
            section and key of the schema. Values are normalized by
            ValueKind.normalize().

        Raises:
            ConfigValidationError: Listing every problem found in the document.
        """
        self._validate_document(document, source)

        resolved: Dict[str, Mapping[str, Any]] = {}
        for section in self.sections:
            table = self._table_at(document, section.path)
            resolved[section.name] = self._normalize_row(section.settings, table)
        return MappingProxyType(resolved)

    def resolve_document(self, document: Mapping[str, Any], source: Optional[str] = None
                         ) -> Mapping[str, Any]:
        """Resolve a complete native document, preserving table and array structure."""
        sections = self.resolve(document, source)
        result: Dict[str, Any] = {}

        def store(path: SectionPath, value: Mapping[str, Any]) -> None:
            table = result
            for part in path:
                table = table.setdefault(part, {})
            table.update(value)

        for section in self.sections:
            store(section.path, sections[section.name])
        for array in self.arrays:
            rows = self._table_at(document, array.path[:-1]).get(array.path[-1], [])
            store(array.path[:-1], {array.path[-1]: tuple(
                self._normalize_row(array.row, row) for row in rows
            )})
        for table_map in self.maps:
            entries = self._table_at(document, table_map.path[:-1]).get(table_map.path[-1], {})
            store(table_map.path[:-1], {table_map.path[-1]: {
                name: self._normalize_row(table_map.entry, row) for name, row in entries.items()
            }})
        return self._freeze_mapping(result)

    @classmethod
    def _freeze_mapping(cls, table: Mapping[str, Any]) -> Mapping[str, Any]:
        return MappingProxyType({
            key: cls._freeze_mapping(value) if isinstance(value, Mapping) else value
            for key, value in table.items()
        })

    def _validate_document(self, document: Mapping[str, Any], source: Optional[str]) -> None:
        if self.version is not None:
            version = document.get('schema_version')
            if type(version) is not int or version != self.version:
                raise ConfigValidationError(
                    f"Invalid {source or self.file_name}: required integer schema_version = "
                    f"{self.version}. Use migrate to upgrade supported legacy files."
                )
        errors: List[str] = []
        self._collect_errors(document, (), errors)
        if errors:
            details = "\n".join(f"  - {error}" for error in errors)
            raise ConfigValidationError(f"Invalid {source or self.file_name}:\n{details}")

    def resolve_catalog(self, document: Mapping[str, Any], source: Optional[str] = None
                        ) -> Tuple[Tuple[Mapping[str, Any], ...], Mapping[str, Mapping[str, Any]]]:
        """
        Validate a context document and return its rules and templates.

        Missing ``[[rules]]`` and ``[templates]`` stay empty. ``init_rows``
        are not inserted: a file that omits the default catalog does not
        get it back.

        Args:
            document: Result of tomllib.loads().
            source: File name for error messages.

        Returns:
            Normalized rule rows, then templates keyed by entry name.

        Raises:
            ConfigValidationError: Listing every structural problem.
        """
        self._validate_document(document, source)
        array = self._arrays.get(("rules",))
        raw_rules = document.get("rules", [])
        rows: List[Mapping[str, Any]] = []
        if array is not None and isinstance(raw_rules, list):
            for raw in raw_rules:
                if isinstance(raw, dict):
                    rows.append(self._normalize_row(array.row, raw))

        table_map = self._maps.get(("templates",))
        templates: Dict[str, Mapping[str, Any]] = {}
        raw_templates = document.get("templates", {})
        if table_map is not None and isinstance(raw_templates, dict):
            for name, raw in raw_templates.items():
                if isinstance(raw, dict):
                    templates[str(name)] = self._normalize_row(table_map.entry, raw)
        return tuple(rows), MappingProxyType(templates)

    def resolve_leaves(self, document: Mapping[str, Any]) -> Tuple[Mapping[str, Any], ...]:
        """Normalize exact leaf rows after ``resolve_catalog`` validates the document."""
        array = self._arrays[("leaves",)]
        return tuple(self._normalize_row(array.row, row) for row in document.get("leaves", []))

    def _normalize_row(self, settings: Tuple[Setting, ...], raw: Mapping[str, Any]) -> Mapping[str, Any]:
        """Fill absent row keys with their defaults and normalize types."""
        values = {}
        for setting in settings:
            if setting.key in raw or setting.default is not None:
                value = setting.normalize(raw.get(setting.key, setting.default))
                if self.version is not None and setting.kind is ValueKind.FLOAT and value == 0:
                    value = 0.0
                values[setting.key] = value
        return MappingProxyType(values)

    @staticmethod
    def _table_at(document: Mapping[str, Any], path: SectionPath) -> Mapping[str, Any]:
        """Return the table at path, or an empty mapping if the document omits it."""
        table: Mapping[str, Any] = document
        for name in path:
            table = table.get(name, {})
        return table

    def _collect_errors(self, table: Mapping[str, Any], path: SectionPath, errors: List[str]) -> None:
        """Walk one table recursively and append a message for every violation."""
        section = self._by_path.get(path)
        children = self._children.get(path, ())
        location = f"[{'.'.join(path)}]" if path else "the top level"
        if section is not None:
            self._collect_required(section.settings, table, location, errors)
        for required_array in self.arrays:
            if required_array.required and required_array.path[:-1] == path and required_array.path[-1] not in table:
                errors.append(f"missing '{required_array.path[-1]}' in {location}")

        for key, value in table.items():
            child_path = path + (key,)
            array = self._arrays.get(child_path)
            if array is not None:
                self._collect_array_errors(array, value, location, errors)
                continue
            table_map = self._maps.get(child_path)
            if table_map is not None:
                self._collect_map_errors(table_map, value, location, errors)
                continue

            if key in children:
                if isinstance(value, dict):
                    self._collect_errors(value, path + (key,), errors)
                else:
                    errors.append(f"'{key}' in {location} must be a table [{'.'.join(path + (key,))}]")
                continue

            setting = section.find(key) if section else None
            if setting is None:
                known = list(children) + ([s.key for s in section.settings] if section else [])
                errors.append(f"unknown key '{key}' in {location}{self._suggestion(key, known)}")
            else:
                self._collect_setting_error(setting, value, location, errors)

    @staticmethod
    def _collect_required(settings: Tuple[Setting, ...], table: Mapping[str, Any],
                          location: str, errors: List[str]) -> None:
        for setting in settings:
            if setting.required and setting.key not in table:
                errors.append(f"missing '{setting.key}' in {location}")

    def _collect_setting_error(self, setting: Setting, value: Any, location: str,
                               errors: List[str]) -> None:
        if not setting.kind.accepts(value):
            actual = type(value).__name__ if self.version is not None else f"{type(value).__name__} {value!r}"
            errors.append(f"'{setting.key}' in {location}: expected {setting.kind.value}, got {actual}")
        elif self.version is not None:
            message = setting.constraint_error(value)
            if message is not None:
                errors.append(f"'{setting.key}' in {location}: {message}")

    def _collect_array_errors(self, array: TableArray, value: Any, location: str,
                              errors: List[str]) -> None:
        """Validate one ``[[array]]`` value: a list of tables with the row keys."""
        header = f"[[{array.name}]]"
        if not isinstance(value, list):
            errors.append(f"'{array.name}' in {location} must be an array of tables {header}")
            return
        if len(value) < array.min_items:
            errors.append(f"{header} must contain at least {array.min_items} entries")
        known = [setting.key for setting in array.row]
        for index, row in enumerate(value):
            where = f"{header}[{index}]"
            if not isinstance(row, dict):
                errors.append(f"{where} must be a table")
                continue
            self._collect_required(array.row, row, where, errors)
            for key, item in row.items():
                setting = array.find(key)
                if setting is None:
                    errors.append(f"unknown key '{key}' in {where}{self._suggestion(key, known)}")
                else:
                    self._collect_setting_error(setting, item, where, errors)

    def _collect_map_errors(self, table_map: TableMap, value: Any, location: str,
                            errors: List[str]) -> None:
        """Validate ``[map.<name>]`` entries."""
        header = f"[{table_map.name}]"
        if not isinstance(value, dict):
            errors.append(f"'{table_map.name}' in {location} must be a table {header}")
            return
        known = [setting.key for setting in table_map.entry]
        for name, entry in value.items():
            where = f"[{table_map.name}.{name}]"
            if not isinstance(entry, dict):
                errors.append(f"{where} must be a table")
                continue
            self._collect_required(table_map.entry, entry, where, errors)
            for key, item in entry.items():
                setting = table_map.find(key)
                if setting is None:
                    errors.append(f"unknown key '{key}' in {where}{self._suggestion(key, known)}")
                else:
                    self._collect_setting_error(setting, item, where, errors)

    @staticmethod
    def _suggestion(key: str, known: List[str]) -> str:
        """Format a 'did you mean' hint for a misspelled key, or an empty string."""
        matches = difflib.get_close_matches(key, known, n=1, cutoff=CONFIG_KEY_SUGGESTION_CUTOFF)
        return f" (did you mean '{matches[0]}'?)" if matches else ""

    def all_keys(self) -> List[str]:
        """
        List every key of the schema as 'section.key'.

        Returns:
            Fully qualified key names in template order.
        """
        return [f"{section.name}.{setting.key}" if section.path else setting.key
                for section in self.sections for setting in section.settings]


# ============================================================================
# llm.toml - everything that changes with the model or the provider
# ============================================================================

def _api_section(stage: str, url: str, api_type: str, model: str, timeout: int,
                 max_retries: int, backoff: float) -> Section:
    """Build the [<stage>.api] table; both stages share its layout."""
    return Section((stage, "api"), f"Endpoint of the {stage} stage.", (
        Setting("url", ValueKind.STRING, url,
                "Chat endpoint: Ollama '/api/chat' or OpenAI-compatible '/v1/chat/completions'."),
        Setting("type", ValueKind.STRING, api_type,
                f"Request format, one of: {', '.join(VALID_API_TYPES)}."),
        Setting("key_env", ValueKind.STRING, "",
                "Name of the environment variable holding the API key (takes priority over 'key')."),
        Setting("key", ValueKind.STRING, "",
                "Literal API key; required for 'openai' unless key_env is set. Ignored by Ollama."),
        Setting("timeout", ValueKind.INTEGER, timeout, "Request timeout, seconds (> 0)."),
        Setting("max_retries", ValueKind.INTEGER, max_retries,
                "Attempts per request for 5xx, timeouts and 429; values below 1 mean one attempt."),
        Setting("retry_backoff_factor", ValueKind.FLOAT, backoff,
                "Exponential backoff base: wait = factor ** attempt seconds."),
        Setting("model", ValueKind.STRING, model, "Model name as the provider knows it."),
        Setting("keep_alive", ValueKind.STRING, DEFAULT_API_KEEP_ALIVE,
                "How long Ollama keeps the model in VRAM after a reply "
                "(\"5m\", \"0\" unload now, \"-1\" forever). Empty = server default. "
                "Ignored by OpenAI-compatible endpoints."),
        Setting("max_tokens_param", ValueKind.STRING, DEFAULT_MAX_TOKENS_PARAM,
                f"Name of the reply-length field for OpenAI-compatible APIs, "
                f"one of: {', '.join(VALID_MAX_TOKENS_PARAMS)}. "
                f"Use max_completion_tokens for o-series and other models that "
                f"reject max_tokens. Ignored by Ollama."),
    ))


def _sampling_settings(temperature: float, top_p: float, top_k: int, repeat_penalty: float,
                            num_predict: int, num_ctx: int) -> Tuple[Setting, ...]:
    """Sampling values shared structurally by both transports and stages."""
    return (
        Setting("temperature", ValueKind.FLOAT, temperature,
                f"Randomness, {MIN_TEMPERATURE}..{MAX_TEMPERATURE}."),
        Setting("top_p", ValueKind.FLOAT, top_p, f"Nucleus sampling, {MIN_TOP_P}..{MAX_TOP_P}."),
        Setting("top_k", ValueKind.INTEGER, top_k, "Candidate tokens per step (Ollama only)."),
        Setting("repeat_penalty", ValueKind.FLOAT, repeat_penalty,
                "Penalty for repeated tokens, 1.0 = off (Ollama only)."),
        Setting("num_predict", ValueKind.INTEGER, num_predict,
                "Max tokens of the reply (> 0); sent to OpenAI-compatible APIs "
                "under the name chosen by [*.api].max_tokens_param."),
        Setting("num_ctx", ValueKind.INTEGER, num_ctx, "Context window, tokens (> 0, Ollama only)."),
    )


def _shared_sampling_settings(frequency_penalty: float, presence_penalty: float) -> Tuple[Setting, ...]:
    """Optional sampling controls available independently to each stage and transport."""
    return (
        Setting("frequency_penalty", ValueKind.FLOAT, frequency_penalty,
                "Penalty by token frequency (OpenAI-compatible only)."),
        Setting("presence_penalty", ValueKind.FLOAT, presence_penalty,
                "Penalty for any repeated token (OpenAI-compatible only)."),
        Setting("stop", ValueKind.STRING_LIST, DEFAULT_STOP_SEQUENCES,
                f"Stop sequences; at most {MAX_OPENAI_STOP_SEQUENCES} for 'openai'. "
                f"Ollama replaces the model's own stop tokens with this list."),
        Setting("omit_parameters", ValueKind.STRING_LIST, (),
                "Sampling names left out of the request, the preview and the cache identity. "
                "Allowed: " + ", ".join(SAMPLING_OMITTABLE_PARAMETERS) + ". "
                "Empty keeps normal transport selection; an omission wins over the value and the default."),
    )


def _stage_sections(stage: str, system: str, user: str) -> Tuple[Section, ...]:
    """Build identical prompt and transport-sampling layouts for each stage."""
    sampling = (
        _sampling_settings(DEFAULT_SAMPLING_TEMPERATURE, DEFAULT_SAMPLING_TOP_P,
                                DEFAULT_SAMPLING_TOP_K, DEFAULT_SAMPLING_REPEAT_PENALTY,
                                DEFAULT_SAMPLING_NUM_PREDICT, DEFAULT_SAMPLING_NUM_CTX)
        + _shared_sampling_settings(DEFAULT_SAMPLING_FREQUENCY_PENALTY, DEFAULT_SAMPLING_PRESENCE_PENALTY)
    )
    tables = []
    for transport, omitted in (("openai", DEFAULT_OPENAI_OMIT_PARAMETERS), ("ollama", DEFAULT_OLLAMA_OMIT_PARAMETERS)):
        settings = tuple(
            Setting(item.key, item.kind, omitted, item.description) if item.key == "omit_parameters" else item
            for item in sampling
        )
        tables.append(Section((stage, "sampling", transport),
                              f"Sampling selected only when [{stage}.api].type = '{transport}'.", settings))
    return (Section((stage, "prompts"), "Configure both language markers before use; leaf text follows user directly.", (
        Setting("system", ValueKind.STRING, system, "System instructions of this stage.", multiline=True),
        Setting("user", ValueKind.STRING, user,
                "User prompt with {LINGUISTIC_CONTEXT}/{GLOSSARY}; verification also uses {ORIGINAL_TEXT}. "
                "End with a label and newline.", multiline=True),
    )), *tables)


LLM_SCHEMA = FileSchema(
    LLM_CONFIG_FILENAME,
    "Model profile: endpoints, keys, prompts and sampling.\n"
    "Switch profiles with --llm-config PATH. Prompt rules: doc/prompts.md.\n"
    "Protected fragments become [T0], [T1] markers; rules: [processing].\n"
    "Upgrade existing 1.1.4 work with migrate --target PATH --dry-run before migrate --target PATH.",
    (
        Section(("processing",), "String eligibility and protected fragments; recipes: doc/content.md.", (
            Setting("required_content_pattern", ValueKind.STRING, DEFAULT_REQUIRED_CONTENT_PATTERN,
                    "Regex searched after protected fragments become spaces; empty admits all nonblank strings."),
            Setting("mask_pattern", ValueKind.STRING, DEFAULT_MASK_PATTERN,
                    "Full regex of protected fragments (replaces default); empty disables masking."),
        )),
        Section(("meta",), "Profile identity, printed in the run banner and the log.", (
            Setting("name", ValueKind.STRING, DEFAULT_PROFILE_NAME, "Short profile name."),
            Setting("description", ValueKind.STRING, DEFAULT_PROFILE_DESCRIPTION, "Free-form description."),
        )),
        Section(("preflight",), "Endpoint check before the run (minimal probe; honors sampling exclusions).", (
            Setting("check_availability", ValueKind.BOOLEAN, DEFAULT_PREFLIGHT_CHECK_AVAILABILITY,
                    "Check the endpoints before processing; false skips the check."),
            Setting("timeout", ValueKind.INTEGER, DEFAULT_PREFLIGHT_TIMEOUT, "Check timeout, seconds (> 0)."),
        )),
        _api_section("translation", DEFAULT_TRANSLATION_API_URL, DEFAULT_TRANSLATION_API_TYPE,
                     DEFAULT_TRANSLATION_MODEL, DEFAULT_TRANSLATION_API_TIMEOUT,
                     DEFAULT_TRANSLATION_MAX_RETRIES, DEFAULT_TRANSLATION_RETRY_BACKOFF_FACTOR),
        *_stage_sections("translation", DEFAULT_TRANSLATION_SYSTEM_PROMPT, DEFAULT_TRANSLATION_USER_PROMPT),
        _api_section("verification", DEFAULT_VERIFICATION_API_URL, DEFAULT_VERIFICATION_API_TYPE,
                     DEFAULT_VERIFICATION_MODEL, DEFAULT_VERIFICATION_API_TIMEOUT,
                     DEFAULT_VERIFICATION_MAX_RETRIES, DEFAULT_VERIFICATION_RETRY_BACKOFF_FACTOR),
        *_stage_sections("verification", DEFAULT_VERIFICATION_SYSTEM_PROMPT, DEFAULT_VERIFICATION_USER_PROMPT),
        # Language-dependent half of reply validation: travels with --llm-config.
        # Thresholds/policy (enabled, length, latin_text_policy) stay in conductor.toml.
        Section(("validation",),
                "Target writing systems for the reply sanity check (both stages). "
                "Other [validation] keys live in conductor.toml.", (
                    Setting(
                        "allowed_scripts", ValueKind.STRING_LIST, DEFAULT_VALIDATION_ALLOWED_SCRIPTS,
                        "Writing systems always allowed in model replies (besides characters "
                        "already in the source or glossary). Empty = none. Known names: "
                        + ", ".join(VALID_ALLOWED_SCRIPTS)
                        + ". Configure this for the target language; init and absent keys resolve empty.",
                    ),
                )),
    ),
)

# ============================================================================
# conductor.toml - behaviour of the tool, independent of the model
# ============================================================================

CONDUCTOR_SCHEMA = FileSchema(
    CONDUCTOR_CONFIG_FILENAME,
    "Behaviour of LLM-Conductor, independent of the model profile.\n"
    "Relative paths are resolved from the directory of this file.\n"
    "See doc/cli.md for review export filters (--file, --stage) and import --dry-run JSON output.\n"
    "publish rebuilds final/ from accepted progress without generation; see publication_report.json.",
    (
        Section(("logging",), "Run log.", (
            Setting("level", ValueKind.STRING, DEFAULT_LOG_LEVEL,
                    f"One of: {', '.join(VALID_LOG_LEVELS)}. DEBUG/VERBOSE add diagnostics."),
            Setting("dir", ValueKind.STRING, DEFAULT_LOG_DIR, "Directory of log files; created if missing."),
            Setting("retention_days", ValueKind.INTEGER, DEFAULT_LOG_RETENTION_DAYS,
                    "Rotated daily log files kept in [logging].dir (>= 1); the oldest is "
                    "deleted at midnight rotation."),
            Setting("extended_diagnostic", ValueKind.BOOLEAN, DEFAULT_LOG_EXTENDED_DIAGNOSTIC,
                    "Also write full prompts and cache-key hashes to a separate TRACE-level "
                    "log file."),
        )),
        Section(("cache",), "Disk cache of model replies.", (
            Setting("enabled", ValueKind.BOOLEAN, DEFAULT_CACHE_ENABLED, "Read and write the reply cache."),
            Setting("dir", ValueKind.STRING, DEFAULT_CACHE_DIR, "Directory of cache files; created if missing."),
            Setting("max_size", ValueKind.INTEGER, DEFAULT_CACHE_MAX_SIZE,
                    "Entries per cache file (> 0); the oldest are evicted first."),
            Setting("expiry_days", ValueKind.INTEGER, DEFAULT_CACHE_EXPIRY_DAYS,
                    "Entries older than this are dropped (> 0)."),
            Setting("auto_save_interval", ValueKind.INTEGER, DEFAULT_CACHE_AUTO_SAVE_INTERVAL,
                    "Flush to disk after this many new entries (>= 0, 0 = only at the end)."),
            Setting("glossary_patterns_max_size", ValueKind.INTEGER, DEFAULT_GLOSSARY_CACHE_MAX_SIZE,
                    "In-memory cache of compiled glossary term patterns (> 0)."),
        )),
        Section(("dedup",), "Reuse of replies for identical strings within one run.", (
            Setting("enabled", ValueKind.BOOLEAN, DEFAULT_DEDUP_ENABLED,
                    "Translate identical requests once per run."),
        )),
        Section(("resume",), "Accepted-progress database used by --continue.", (
            Setting(
                "save_interval", ValueKind.INTEGER, DEFAULT_RESUME_SAVE_INTERVAL,
                "Commit after this many new or changed accepted leaves, or discards "
                "of priors that were skipped, rejected, or no longer match "
                "(>= 0; 0 = only at stage end and on graceful interruption). "
                "Unchanged resume hits are not counted. A failed write does not "
                "promise a maximum number of unsaved leaves.",
            ),
        )),
        Section(("heartbeat",), "Progress snapshot for external monitors (progress_state.json).", (
            Setting("interval_sec", ValueKind.INTEGER, DEFAULT_HEARTBEAT_INTERVAL_SEC,
                    "Delay in seconds after a publication attempt before the next timer "
                    "snapshot, including while an API request waits (>= 0; 0 = urgent "
                    "events only). Start, accepted stop, errors and final state wake one "
                    "background writer; frequent changes coalesce. Timer snapshots refresh "
                    "time without advancing leaf counts or last_progress_at. Independent "
                    "of resume.save_interval."),
        )),
        Section(("limits",), "Safety limits.", (
            Setting("max_recursion_depth", ValueKind.INTEGER, DEFAULT_MAX_RECURSION_DEPTH,
                    "Deeper JSON subtrees are kept untranslated (> 0)."),
            Setting("large_file_threshold_mb", ValueKind.INTEGER, DEFAULT_LARGE_FILE_THRESHOLD_MB,
                    "Warn when writing a file larger than this, MB (> 0)."),
            Setting("file_operation_timeout", ValueKind.INTEGER, DEFAULT_FILE_OPERATION_TIMEOUT,
                    "Timeout of one file read or write, seconds (> 0)."),
            Setting("max_error_display", ValueKind.INTEGER, DEFAULT_MAX_ERROR_DISPLAY,
                    "Items listed in one diagnostic message (> 0)."),
            Setting("dedup_log_interval", ValueKind.INTEGER, DEFAULT_DEDUP_LOG_INTERVAL,
                    "Log progress every N reused duplicates (> 0)."),
        )),
        Section(("resilience",), "Circuit breaker for runs of consecutive model-call failures.", (
            Setting("max_consecutive_failures", ValueKind.INTEGER, DEFAULT_MAX_CONSECUTIVE_FAILURES,
                    "Abort a stage after this many consecutive failed calls (>= 0, 0 disables the breaker)."),
            Setting("max_failure_ratio", ValueKind.FLOAT, DEFAULT_MAX_FAILURE_RATIO,
                    "Exit with a non-zero code if a stage's failure share exceeds this, 0.0..1.0."),
            Setting("fail_on_any_error", ValueKind.BOOLEAN, DEFAULT_FAIL_ON_ANY_ERROR,
                    "Exit with code 5 if any leaf ended degraded (stricter than max_failure_ratio alone)."),
        )),
        Section(("validation",),
                "Sanity checks of a model reply before it is cached (both stages). "
                "allowed_scripts lives in llm.toml [validation] (travels with the profile).", (
            Setting("enabled", ValueKind.BOOLEAN, DEFAULT_VALIDATION_ENABLED,
                    "Reject an obviously broken reply instead of caching it."),
            Setting("check_tag_nesting", ValueKind.BOOLEAN, DEFAULT_VALIDATION_CHECK_TAG_NESTING,
                    "Check paired-tag nesting after unmasking when validation is enabled."),
            Setting("void_tags", ValueKind.STRING_LIST, DEFAULT_VALIDATION_VOID_TAGS,
                    "Names of ordinary opening tags that need no closing tag. Replaces the default list; "
                    "an empty list requires pairs or explicit self-closing tags."),
            Setting("max_length_ratio", ValueKind.FLOAT, DEFAULT_VALIDATION_MAX_LENGTH_RATIO,
                    "Reject a reply longer than original_length * ratio + slack (>= 0)."),
            Setting("max_length_slack", ValueKind.INTEGER, DEFAULT_VALIDATION_MAX_LENGTH_SLACK,
                    "Flat allowance added to the length check, characters (>= 0)."),
            Setting("latin_text_policy", ValueKind.STRING, DEFAULT_VALIDATION_LATIN_POLICY,
                    f"One of {', '.join(VALID_LATIN_POLICIES)}, for Latin text absent from "
                    f"the source and the glossary when latin is not in allowed_scripts."),
            Setting("save_rejected_replies", ValueKind.BOOLEAN, DEFAULT_VALIDATION_SAVE_REJECTED_REPLIES,
                    "Write each content-validator rejection's full masked reply under "
                    "[logging].dir/rejected/<operation>/ with a unique name and "
                    ".meta.json attribution (opt-in diagnostics)."),
        )),
    ),
)


def _context_rule_row() -> Tuple[Setting, ...]:
    """Keys of one ``[[rules]]`` table. Absent keys stay empty; init writes the catalog."""
    return (
        Setting("name", ValueKind.STRING, "", "Unique rule name."),
        Setting("match", ValueKind.STRING, "",
                f"Which string the pattern sees: {CONTEXT_MATCH_LAST} (last path segment) or path."),
        Setting("pattern", ValueKind.STRING, "", "Python regex. First match in file order fills the slot."),
    ) + _context_text_fields()


def _context_text_fields() -> Tuple[Setting, ...]:
    """Shared slot, priority and text/template fields for regex and exact entries."""
    return (
        Setting("slot", ValueKind.STRING, "", "Context channel. At most one text per slot per leaf."),
        Setting("priority", ValueKind.INTEGER, 0, "Orders texts of different slots in the prompt (higher first)."),
        Setting("text", ValueKind.STRING, "", "Context text. Set this or template, not both.", multiline=True),
        Setting("template", ValueKind.STRING, "", "Name of a [templates.<name>] entry."),
        Setting("value", ValueKind.STRING, "", "Replaces {value} in the template text."),
    )


def _context_init_rows() -> Tuple[Mapping[str, Any], ...]:
    """The gender / plural / formality catalog ``init`` writes. Not applied at load."""
    keys = ("name", "match", "pattern", "slot", "priority", "text")
    return tuple(
        {key: value for key, value in zip(keys, row)}
        for row in DEFAULT_CONTEXT_RULES
    )


CONTEXT_SCHEMA = FileSchema(
    CONTEXT_FILENAME,
    "Key-context catalog: rules that add text to a leaf from its JSON path.\n"
    "A file next to the target, or a manifest context field, replaces this file entirely.\n"
    "Omitting [[rules]] does not restore the catalog below.",
    arrays=(
        TableArray(
            ("rules",),
            "Rules, first match per slot wins. Speaker patterns are listed before generic suffixes.",
            _context_rule_row(),
            init_rows=_context_init_rows(),
        ),
        TableArray(
            ("leaves",),
            "Exact sidecar map. path is a JSON array of keys/indices; these slots override regex rules. "
            "Leaf mappings never inherit to descendants.",
            (Setting("path", ValueKind.STRING, "", "Structural JSON-array path, e.g. '[\"dialogs\",0,\"text\"]'."),)
            + _context_text_fields(),
        ),
    ),
    maps=(
        TableMap(
            ("templates",),
            "Reusable context texts. A rule selects one by template and may pass value.",
            (Setting("text", ValueKind.STRING, "", "Template body. {value} is replaced from the rule.",
                     multiline=True),),
        ),
    ),
)


# Versioned native declarations. The existing command dispatch continues to
# use the preceding schemas until the native persistence consumers are wired.
def _native_root(*settings: Setting) -> Section:
    return Section((), "Required native format version.", (
        Setting('schema_version', ValueKind.INTEGER, NATIVE_SCHEMA_VERSION,
                'Managed TOML format version.', required=True),
        *settings,
    ))


def _native_api(stage: str, timeout: int) -> Section:
    return Section((stage, 'api'), f'Endpoint of the {stage} stage.', (
        Setting('endpoint', ValueKind.STRING, DEFAULT_TRANSLATION_API_URL,
                'Chat endpoint of the selected provider.', nonempty=True),
        Setting('protocol', ValueKind.STRING, DEFAULT_TRANSLATION_API_TYPE,
                'Request protocol (ollama or openai).', choices=tuple(VALID_API_TYPES), case='lower'),
        Setting('api_key_env', ValueKind.STRING, '', 'Environment variable holding the API key.'),
        Setting('api_key', ValueKind.STRING, '', 'Literal API key; environment value takes priority.'),
        Setting('timeout_seconds', ValueKind.INTEGER, timeout, 'Request timeout in seconds.', minimum=1),
        Setting('max_attempts', ValueKind.INTEGER, DEFAULT_TRANSLATION_MAX_RETRIES,
                'Total attempts, including the first request.', minimum=1),
        Setting('retry_backoff_base', ValueKind.FLOAT, DEFAULT_TRANSLATION_RETRY_BACKOFF_FACTOR,
                'Exponential retry delay base.'),
        Setting('model', ValueKind.STRING, DEFAULT_TRANSLATION_MODEL, 'Provider model name.', nonempty=True),
        Setting('keep_alive', ValueKind.STRING, DEFAULT_API_KEEP_ALIVE, 'Ollama keep-alive; empty uses server default.'),
        Setting('token_limit_parameter', ValueKind.STRING, DEFAULT_MAX_TOKENS_PARAM,
                'OpenAI-compatible reply-length field.', choices=VALID_MAX_TOKENS_PARAMS),
    ))


def _native_sampling(stage: str, protocol: str, omitted: Tuple[str, ...]) -> Section:
    return Section((stage, 'sampling', protocol), f'Sampling for the {protocol} protocol.', (
        Setting('temperature', ValueKind.FLOAT, DEFAULT_SAMPLING_TEMPERATURE, 'Randomness.',
                minimum=MIN_TEMPERATURE, maximum=MAX_TEMPERATURE),
        Setting('top_p', ValueKind.FLOAT, DEFAULT_SAMPLING_TOP_P, 'Nucleus sampling.',
                minimum=MIN_TOP_P, maximum=MAX_TOP_P),
        Setting('top_k', ValueKind.INTEGER, DEFAULT_SAMPLING_TOP_K, 'Ollama candidate tokens per step.'),
        Setting('repeat_penalty', ValueKind.FLOAT, DEFAULT_SAMPLING_REPEAT_PENALTY, 'Ollama repetition penalty.'),
        Setting('max_output_tokens', ValueKind.INTEGER, DEFAULT_SAMPLING_NUM_PREDICT,
                'Maximum tokens of a reply.', minimum=1),
        Setting('context_window_tokens', ValueKind.INTEGER, DEFAULT_SAMPLING_NUM_CTX,
                'Ollama context window size in tokens.', minimum=1),
        Setting('frequency_penalty', ValueKind.FLOAT, DEFAULT_SAMPLING_FREQUENCY_PENALTY, 'OpenAI frequency penalty.'),
        Setting('presence_penalty', ValueKind.FLOAT, DEFAULT_SAMPLING_PRESENCE_PENALTY, 'OpenAI presence penalty.'),
        Setting('stop_sequences', ValueKind.STRING_LIST, DEFAULT_STOP_SEQUENCES, 'Provider stop sequences.'),
        Setting('omit_parameters', ValueKind.STRING_LIST, omitted, 'Logical sampling parameters omitted from requests.',
                choices=NATIVE_SAMPLING_OMITTABLE_PARAMETERS),
    ))


def _native_stage(stage: str, timeout: int, system: str, user: str) -> Tuple[Section, ...]:
    return (
        _native_api(stage, timeout),
        Section((stage, 'prompts'), f'Authored instructions for {stage}.', (
            Setting('system', ValueKind.STRING, system, 'Shared system instructions.', multiline=True),
            Setting('user', ValueKind.STRING, user, 'Replace the task marker; retain an active {TEXT}.', multiline=True),
        )),
        _native_sampling(stage, 'openai', DEFAULT_OPENAI_OMIT_PARAMETERS),
        _native_sampling(stage, 'ollama', DEFAULT_OLLAMA_OMIT_PARAMETERS),
    )


PROFILE_SCHEMA = FileSchema(
    PROFILE_FILENAME, 'Native model profile. Select a complete profile with --profile PATH.', (
        _native_root(),
        Section(('content',), 'String eligibility and protected fragments.', (
            Setting('include_pattern', ValueKind.STRING, '', 'Empty admits nonblank strings.'),
            Setting('protect_pattern', ValueKind.STRING, DEFAULT_MASK_PATTERN, 'Empty disables protection.'),
        )),
        Section(('meta',), 'Profile metadata.', (
            Setting('name', ValueKind.STRING, DEFAULT_PROFILE_NAME, 'Profile name.'),
            Setting('description', ValueKind.STRING, NATIVE_PROFILE_DESCRIPTION, 'Profile description.'),
        )),
        Section(('preflight',), 'Endpoint check before a run.', (
            Setting('enabled', ValueKind.BOOLEAN, DEFAULT_PREFLIGHT_CHECK_AVAILABILITY, 'Enable endpoint checks.'),
            Setting('timeout_seconds', ValueKind.INTEGER, DEFAULT_PREFLIGHT_TIMEOUT, 'Check timeout in seconds.', minimum=1),
        )),
        *_native_stage(STAGE_TRANSFORM, DEFAULT_TRANSLATION_API_TIMEOUT,
                       DEFAULT_TRANSFORM_SYSTEM_PROMPT, DEFAULT_TRANSFORM_USER_PROMPT),
        *_native_stage(STAGE_REFINE, DEFAULT_VERIFICATION_API_TIMEOUT,
                       DEFAULT_REFINE_SYSTEM_PROMPT, DEFAULT_REFINE_USER_PROMPT),
        Section(('validation',), 'Response validation policy shared by both stages.', (
            Setting('enabled', ValueKind.BOOLEAN, DEFAULT_VALIDATION_ENABLED, 'Master validation switch.'),
        )),
        Section(('validation', 'length'), 'Optional response length check.', (
            Setting('enabled', ValueKind.BOOLEAN, False, 'Enable length validation.'),
            Setting('max_ratio', ValueKind.FLOAT, DEFAULT_VALIDATION_MAX_LENGTH_RATIO, 'Maximum length ratio.', minimum=0),
            Setting('extra_chars', ValueKind.INTEGER, DEFAULT_VALIDATION_MAX_LENGTH_SLACK, 'Additional characters.', minimum=0),
        )),
        Section(('validation', 'scripts'), 'Optional script check.', (
            Setting('enabled', ValueKind.BOOLEAN, False, 'Enable script validation.'),
            Setting('allowed', ValueKind.STRING_LIST, (), 'Allowed scripts.', choices=VALID_ALLOWED_SCRIPTS),
            Setting('latin_policy', ValueKind.STRING, DEFAULT_VALIDATION_LATIN_POLICY, 'Latin text policy.', choices=VALID_LATIN_POLICIES),
        )),
        Section(('validation', 'tag_nesting'), 'Optional tag nesting check.', (
            Setting('enabled', ValueKind.BOOLEAN, False, 'Enable nesting validation.'),
            Setting('void_tags', ValueKind.STRING_LIST, DEFAULT_VALIDATION_VOID_TAGS, 'Tags that do not need closing tags.'),
        )),
    ), version=NATIVE_SCHEMA_VERSION,
)


NATIVE_CONDUCTOR_SCHEMA = FileSchema(
    CONDUCTOR_CONFIG_FILENAME, 'Native shared settings. Relative directories are based on this file.', (
        _native_root(),
        Section(('logging',), 'Logging and opt-in diagnostics.', (
            Setting('level', ValueKind.STRING, DEFAULT_LOG_LEVEL, 'Console log level.', choices=VALID_LOG_LEVELS, case='upper'),
            Setting('dir', ValueKind.STRING, DEFAULT_LOG_DIR, 'Log directory.', nonempty=True),
            Setting('retention_days', ValueKind.INTEGER, DEFAULT_LOG_RETENTION_DAYS, 'Daily logs retained.', minimum=1),
            Setting('trace_enabled', ValueKind.BOOLEAN, DEFAULT_LOG_EXTENDED_DIAGNOSTIC, 'Enable full diagnostic trace.'),
            Setting('save_rejected_responses', ValueKind.BOOLEAN, DEFAULT_VALIDATION_SAVE_REJECTED_REPLIES,
                    'Save rejected response diagnostics.'),
        )),
        Section(('cache',), 'Response cache.', (
            Setting('enabled', ValueKind.BOOLEAN, DEFAULT_CACHE_ENABLED, 'Enable disk cache.'),
            Setting('dir', ValueKind.STRING, DEFAULT_CACHE_DIR, 'Cache directory.', nonempty=True),
            Setting('max_entries', ValueKind.INTEGER, DEFAULT_CACHE_MAX_SIZE, 'Maximum entries per stage.', minimum=1),
            Setting('expiry_days', ValueKind.INTEGER, DEFAULT_CACHE_EXPIRY_DAYS, 'Cache expiry in days.', minimum=1),
            Setting('save_every_entries', ValueKind.INTEGER, DEFAULT_CACHE_AUTO_SAVE_INTERVAL,
                    'Periodic cache save frequency; zero disables periodic saves.', minimum=0),
            Setting('max_glossary_patterns', ValueKind.INTEGER, DEFAULT_GLOSSARY_CACHE_MAX_SIZE,
                    'In-memory glossary pattern limit.', minimum=1),
        )),
        Section(('dedup',), 'Within-run response reuse.', (
            Setting('enabled', ValueKind.BOOLEAN, DEFAULT_DEDUP_ENABLED, 'Enable within-run deduplication.'),
        )),
        Section(('resume',), 'Accepted work checkpoints.', (
            Setting('save_every_changes', ValueKind.INTEGER, DEFAULT_RESUME_SAVE_INTERVAL,
                    'Commit frequency; zero keeps explicit and end commits.', minimum=0),
        )),
        Section(('heartbeat',), 'Heartbeat publication.', (
            Setting('interval_seconds', ValueKind.INTEGER, DEFAULT_HEARTBEAT_INTERVAL_SEC,
                    'Timer interval in seconds; zero publishes urgent events only.', minimum=0),
        )),
        Section(('limits',), 'Safety limits.', (
            Setting('max_recursion_depth', ValueKind.INTEGER, DEFAULT_MAX_RECURSION_DEPTH, 'Traversal depth limit.', minimum=1),
            Setting('large_file_threshold_mib', ValueKind.INTEGER, DEFAULT_LARGE_FILE_THRESHOLD_MB, 'Size threshold in MiB.', minimum=1),
            Setting('file_operation_timeout_seconds', ValueKind.INTEGER, DEFAULT_FILE_OPERATION_TIMEOUT, 'File IO timeout.', minimum=1),
            Setting('max_diagnostic_items', ValueKind.INTEGER, DEFAULT_MAX_ERROR_DISPLAY, 'Maximum diagnostic items.', minimum=1),
            Setting('dedup_log_every_hits', ValueKind.INTEGER, DEFAULT_DEDUP_LOG_INTERVAL, 'Log every N dedup hits.', minimum=1),
        )),
        Section(('resilience',), 'Failure tolerance.', (
            Setting('max_consecutive_failures', ValueKind.INTEGER, DEFAULT_MAX_CONSECUTIVE_FAILURES,
                    'Circuit breaker limit; zero disables the breaker.', minimum=0),
            Setting('max_failure_ratio', ValueKind.FLOAT, DEFAULT_MAX_FAILURE_RATIO, 'Maximum failure ratio.', minimum=0, maximum=1),
            Setting('fail_on_degraded_leaf', ValueKind.BOOLEAN, DEFAULT_FAIL_ON_ANY_ERROR, 'Fail on any degraded leaf.'),
        )),
    ), version=NATIVE_SCHEMA_VERSION,
)


_NATIVE_CONTEXT_TEXT = (
    Setting('slot', ValueKind.STRING, None, 'Context channel.', required=True, nonblank=True),
    Setting('priority', ValueKind.INTEGER, 0, 'Higher-priority slots come first.'),
    Setting('text', ValueKind.STRING, '', 'Direct instruction.', multiline=True),
    Setting('template', ValueKind.STRING, '', 'Name of a template used by this instruction.'),
    Setting('value', ValueKind.STRING, '', 'Literal value substituted into a selected template.'),
)
NATIVE_CONTEXT_SCHEMA = FileSchema(
    CONTEXT_FILENAME, 'Context catalog. A new catalog has no rules, overrides or templates.', (
        _native_root(Setting('inherited_prefix', ValueKind.STRING, '', 'Prefix for inherited instructions.')),
    ), arrays=(
        TableArray(('rules',), 'Regex context rules.', (
            Setting('name', ValueKind.STRING, None, 'Unique rule name.', required=True, nonblank=True),
            Setting('match_on', ValueKind.STRING, None, 'Match a key or human-readable path.', required=True,
                    choices=('key', 'path')),
            Setting('pattern', ValueKind.STRING, '', 'Regular expression; empty matches any eligible subject.'),
            *_NATIVE_CONTEXT_TEXT,
        )),
        TableArray(('overrides',), 'Exact structural addresses.', (
            Setting('key_path', ValueKind.KEY_PATH, None, 'Typed structural key path.', required=True),
            *_NATIVE_CONTEXT_TEXT,
        )),
    ), maps=(
        TableMap(('templates',), 'Reusable instructions.', (
            Setting('text', ValueKind.STRING, None, 'Template text with optional {value}.', required=True, nonblank=True),
        )),
    ), version=NATIVE_SCHEMA_VERSION,
)


def _job_resource_fields() -> Tuple[Setting, ...]:
    return tuple(Setting(name, ValueKind.STRING, None, f'Selected {name} path.', nonempty=True)
                 for name in ('profile', 'context', 'glossary'))


MANIFEST_SCHEMA = FileSchema(
    'manifest.toml', 'Native job manifest.', (
        _native_root(
            Setting('stage', ValueKind.STRING, RUN_STAGE_ALL, 'Default selected stage.', choices=NATIVE_RUN_STAGES),
            *_job_resource_fields(),
            Setting('log_level', ValueKind.STRING, None, 'Run log level.', choices=VALID_LOG_LEVELS, case='upper'),
            Setting('work_dir', ValueKind.STRING, None, 'Work directory for the entire job.', nonempty=True),
            Setting('cache_dir', ValueKind.STRING, None, 'Cache directory for the entire job.', nonempty=True),
        ),
    ), arrays=(
        TableArray(('jobs',), 'Inputs and optional per-file selectors.', (
            Setting('input', ValueKind.STRING, None, 'Input JSON path.', required=True, nonempty=True),
            Setting('draft', ValueKind.STRING, None, 'Independent refine draft JSON.', nonempty=True),
            Setting('stage', ValueKind.STRING, None, 'Selected stage.', choices=NATIVE_RUN_STAGES),
            *_job_resource_fields(),
        ), required=True, min_items=1),
    ), version=NATIVE_SCHEMA_VERSION,
)
