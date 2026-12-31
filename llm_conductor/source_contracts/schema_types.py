"""Schema validation primitives shared by the two frozen source releases."""
import difflib
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Tuple

from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.source_contracts.constants_115 import CONFIG_KEY_SUGGESTION_CUTOFF

SectionPath = Tuple[str, ...]


class ValueKind(Enum):
    """TOML value type a setting accepts; the enum value is its human-readable name."""

    STRING = "string"
    INTEGER = "integer"
    FLOAT = "number"
    BOOLEAN = "boolean"
    STRING_LIST = "list of strings"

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
        if self is ValueKind.STRING_LIST:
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
    """

    key: str
    kind: ValueKind
    default: Any
    description: str
    multiline: bool = False
    template_default: Any = None

    @property
    def init_value(self) -> Any:
        """Value ``init`` writes for this key."""
        return self.default if self.template_default is None else self.template_default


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
                 *, arrays: Tuple[TableArray, ...] = (), maps: Tuple[TableMap, ...] = ()):
        """
        Args:
            file_name: Default file name, used in templates.
            header: Comment block rendered at the top of the template.
            sections: Fixed tables of the file, in template order.
            arrays: Arrays of tables (``[[name]]``).
            maps: Open-named subtables that share one entry shape.

        Raises:
            ValueError: If two sections, arrays or maps share a path.
        """
        self.file_name = file_name
        self.header = header
        self.sections = sections
        self.arrays = arrays
        self.maps = maps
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
        errors: List[str] = []
        self._collect_errors(document, (), errors)
        if errors:
            details = "\n".join(f"  - {error}" for error in errors)
            raise ConfigValidationError(f"Invalid {source or self.file_name}:\n{details}")

        resolved: Dict[str, Mapping[str, Any]] = {}
        for section in self.sections:
            table = self._table_at(document, section.path)
            values = {
                setting.key: setting.kind.normalize(table.get(setting.key, setting.default))
                for setting in section.settings
            }
            resolved[section.name] = MappingProxyType(values)
        return MappingProxyType(resolved)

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
        errors: List[str] = []
        self._collect_errors(document, (), errors)
        if errors:
            details = "\n".join(f"  - {error}" for error in errors)
            raise ConfigValidationError(f"Invalid {source or self.file_name}:\n{details}")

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

    @staticmethod
    def _normalize_row(settings: Tuple[Setting, ...], raw: Mapping[str, Any]) -> Mapping[str, Any]:
        """Fill absent row keys with their defaults and normalize types."""
        return MappingProxyType({
            setting.key: setting.kind.normalize(raw.get(setting.key, setting.default))
            for setting in settings
        })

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
            elif not setting.kind.accepts(value):
                errors.append(
                    f"'{key}' in {location}: expected {setting.kind.value}, "
                    f"got {type(value).__name__} {value!r}"
                )

    def _collect_array_errors(self, array: TableArray, value: Any, location: str,
                              errors: List[str]) -> None:
        """Validate one ``[[array]]`` value: a list of tables with the row keys."""
        header = f"[[{array.name}]]"
        if not isinstance(value, list):
            errors.append(f"'{array.name}' in {location} must be an array of tables {header}")
            return
        known = [setting.key for setting in array.row]
        for index, row in enumerate(value):
            where = f"{header}[{index}]"
            if not isinstance(row, dict):
                errors.append(f"{where} must be a table")
                continue
            for key, item in row.items():
                setting = array.find(key)
                if setting is None:
                    errors.append(f"unknown key '{key}' in {where}{self._suggestion(key, known)}")
                elif not setting.kind.accepts(item):
                    errors.append(
                        f"'{key}' in {where}: expected {setting.kind.value}, "
                        f"got {type(item).__name__} {item!r}"
                    )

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
            for key, item in entry.items():
                setting = table_map.find(key)
                if setting is None:
                    errors.append(f"unknown key '{key}' in {where}{self._suggestion(key, known)}")
                elif not setting.kind.accepts(item):
                    errors.append(
                        f"'{key}' in {where}: expected {setting.kind.value}, "
                        f"got {type(item).__name__} {item!r}"
                    )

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
        return [f"{section.name}.{setting.key}" for section in self.sections for setting in section.settings]


# ============================================================================
# llm.toml - everything that changes with the model or the provider
# ============================================================================
