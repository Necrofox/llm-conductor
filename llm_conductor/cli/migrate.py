"""Selection and configuration projection for one recoverable explicit upgrade."""
from __future__ import annotations

import copy
import os
import tomllib
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping

from llm_conductor.cli.context_file import ContextResolver
from llm_conductor.cli.draft_validate import compare_json_structure
from llm_conductor.cli.glossary import GlossaryResolver
from llm_conductor.cli.init import format_toml_value
from llm_conductor.cli.run_manifest import RunManifestParser
from llm_conductor.cli.targets import (
    ResultLayout,
    RunTarget,
    TargetEntry,
    is_manifest_path,
)
from llm_conductor.constants import (
    CONTEXT_FILENAME,
    GLOSSARY_FILENAME,
    LLM_CONFIG_FILENAME,
    MIGRATION_BRANCHES,
    MIGRATION_CURRENT_PROFILE,
    MIGRATION_SOURCE_VERSION,
    MIGRATION_STRICT_BRANCH,
    MIGRATION_STRICT_PROFILE_SUFFIX,
    MIGRATION_STYLE_BRANCH,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PROGRESS_DB_FILENAME,
    RESULT_OWNER_FILENAME,
    RUN_STAGE_VERIFY,
    TARGET_CACHE_DIR_NAME,
)
from llm_conductor.core.environment import EnvironmentSnapshot
from llm_conductor.core.io import safe_read_file
from llm_conductor.core.migration import plan_state_migration
from llm_conductor.core.migration_guard import require_no_migration
from llm_conductor.core.migration_transaction import assert_inputs, fingerprint
from llm_conductor.core.migration_types import (
    MigrationFile,
    MigrationProfile,
    MigrationWork,
    ProfileProof,
    StateMigrationPlan,
    StateMigrationSelection,
)
from llm_conductor.exceptions import ProgressError
from llm_conductor.interfaces import (
    FileOperationsProtocol,
    Logger,
    MigrationConfigProtocol,
)
from llm_conductor.migration_legacy import (
    convert_legacy_conductor,
    convert_legacy_profile,
    expand_legacy,
    is_current_profile,
    is_legacy_profile,
    legacy_runtime,
)
from llm_conductor.source_contracts.cache import cache_filename as source_cache_filename
from llm_conductor.source_contracts.configuration_115 import (
    ConfigData as SourceConfigData,
)
from llm_conductor.source_contracts.configuration_115 import (
    RuntimeConfigFactory as SourceRuntimeFactory,
)
from llm_conductor.source_contracts.constants_115 import UTF8_BOM as SOURCE_UTF8_BOM
from llm_conductor.source_contracts.content import ContentRules as SourceContentRules
from llm_conductor.source_contracts.context import ContextRule as SourceContextRule
from llm_conductor.source_contracts.context import (
    compile_context_rules as compile_source_context_rules,
)
from llm_conductor.source_contracts.context import (
    compile_leaf_context as compile_source_leaf_context,
)
from llm_conductor.source_contracts.schema_115 import (
    CONTEXT_SCHEMA as SOURCE_CONTEXT_SCHEMA,
)

ConfigFactory = Callable[[dict[str, Any], dict[str, Any], str], MigrationConfigProtocol]


def _runtime_differences(source: Mapping[str, Any], target: Mapping[str, Any]) -> tuple[str, ...]:
    """Compare equivalent settings across distinct content rule implementations."""
    source_values = dict(source, processing=source['processing'].identity)
    target_values = dict(target, processing=target['processing'].identity)
    return tuple(sorted(key for key in source_values.keys() | target_values.keys()
                        if key not in source_values or key not in target_values
                        or source_values[key] != target_values[key]))


def render_document(document: Mapping[str, Any]) -> str:
    """Render scalar tables and table arrays without changing any TOML values."""
    lines: list[str] = []

    def table(node: Mapping[str, Any], path: tuple[str, ...], array: bool = False) -> None:
        if path:
            name = '.'.join(format_toml_value(part) for part in path)
            lines.append(f'[[{name}]]' if array else f'[{name}]')
        for key, value in node.items():
            if not isinstance(value, dict) and not (isinstance(value, list) and value and isinstance(value[0], dict)):
                lines.append(f'{format_toml_value(key)} = {format_toml_value(value)}')
        lines.append('')
        for key, value in node.items():
            if isinstance(value, dict):
                table(value, (*path, key))
            elif isinstance(value, list) and value and isinstance(value[0], dict):
                for item in value:
                    table(item, (*path, key), True)
    table(document, ())
    return '\n'.join(lines)


@dataclass(frozen=True)
class UpgradePlan:
    """Configuration replacements and accepted-state proof from one selection."""

    state: StateMigrationPlan
    texts: tuple[tuple[str, str], ...]
    notices: tuple[str, ...]
    profile_proofs: tuple[ProfileProof, ...] = ()
    file_actions: tuple[tuple[str, str], ...] = ()


class UpgradePlanner:
    """Resolve selected resources while retaining every read/absence precondition."""

    def __init__(self, conductor_path: str, llm_path: str, factory: ConfigFactory,
                 file_ops: FileOperationsProtocol, logger: Logger, *, source_version: str | None = None,
                 environ: Mapping[str, str] | None = None) -> None:
        self.conductor_path = os.path.abspath(conductor_path)
        self.llm_path = os.path.abspath(llm_path)
        self.base = os.path.dirname(self.conductor_path)
        self.factory, self.file_ops, self.logger = factory, file_ops, logger
        self.inputs: dict[str, str | None] = {}
        self.texts: dict[str, str] = {}
        self.notices: list[str] = []
        self.profiles: dict[str, tuple[dict[str, str], tuple[MigrationProfile, ...]]] = {}
        self.documents: dict[str, dict[str, Any]] = {}
        self.profile_proofs: list[ProfileProof] = []
        self.profile_issues: list[str] = []
        self.environ = EnvironmentSnapshot(environ)
        self.conductor = self._toml(self.conductor_path)
        self.expanded_conductor = convert_legacy_conductor(self.conductor)
        self.source_heartbeat = expand_legacy(
            {'heartbeat': self.conductor.get('heartbeat', {})}, 'conductor.toml',
        )['heartbeat']
        self.legacy_heartbeat = 'interval' in self.conductor.get('heartbeat', {})
        self.convert_conductor = False
        self.runtime_conductor = self.conductor
        self.source_version = source_version
        self.protected: set[str] = set()
        self.branches: dict[tuple[str, str], str] = {}

    def _track(self, path: str) -> None:
        path = os.path.abspath(path)
        digest = fingerprint(path, self.file_ops)
        if path in self.inputs and self.inputs[path] != digest:
            raise ProgressError(f'Migration input changed while planning: {path}')
        self.inputs[path] = digest

    def _read(self, path: str, *, text: bool = True) -> Any:
        require_no_migration(path)
        self._track(path)
        value = safe_read_file(path, 'migration input', self.file_ops, self.logger,
                               critical=True, as_text=text)
        self._track(path)
        return value

    def _toml(self, path: str) -> dict[str, Any]:
        path = os.path.abspath(path)
        if path in self.documents:
            return self.documents[path]
        try:
            document = tomllib.loads(self._read(path))
        except tomllib.TOMLDecodeError as exc:
            raise ProgressError(f'Invalid TOML migration input: {path}') from exc
        self.documents[path] = document
        return document

    @staticmethod
    def _manifest_source(document: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """Validate legacy selector containers before invoking the current parser."""
        stripped = copy.deepcopy(document)
        top_strict = stripped.pop(MIGRATION_STRICT_BRANCH, False)
        if type(top_strict) is not bool:
            raise ProgressError('Invalid legacy manifest strict selector')
        branches = []
        rows = stripped.get('targets', [])
        if not isinstance(rows, list):
            raise ProgressError('Invalid manifest targets array')
        for row in rows:
            if not isinstance(row, dict):
                raise ProgressError('Invalid manifest target table')
            strict = row.pop(MIGRATION_STRICT_BRANCH, top_strict)
            if type(strict) is not bool:
                raise ProgressError('Invalid legacy target strict selector')
            branches.append(MIGRATION_STRICT_BRANCH if strict else MIGRATION_STYLE_BRANCH)
        return stripped, branches

    def _select_conductor(self, targets: tuple[str, ...]) -> None:
        """Resolve heartbeat defaults for the entire set before constructing runtimes."""
        formats = set()
        paths: list[str] = []
        for selected in targets:
            path = os.path.abspath(selected)
            if is_manifest_path(path):
                stripped, _ = self._manifest_source(self._toml(path))
                settings = RunManifestParser(path, self.base, self.file_ops, self.logger).parse_text(
                    render_document(stripped))
                paths.extend(entry.llm_config for entry in settings.targets)
            else:
                paths.append(self.llm_path)
        for path in sorted(set(paths or [self.llm_path])):
            document = self._toml(path)
            if is_current_profile(document):
                formats.add(MIGRATION_CURRENT_PROFILE)
            else:
                if not is_legacy_profile(document) and self.source_version != MIGRATION_SOURCE_VERSION:
                    raise ProgressError('unavailable: ambiguous unversioned profile; specify --source-version '
                                        '1.1.4 only when this is a released 1.1.4 input')
                formats.add(MIGRATION_SOURCE_VERSION)
        heartbeat = self.conductor.get('heartbeat', {})
        declared = self.source_version == MIGRATION_SOURCE_VERSION
        if 'interval_sec' not in heartbeat and not self.legacy_heartbeat:
            if len(formats) > 1 and not declared:
                raise ProgressError('unavailable: ambiguous heartbeat defaults in mixed profiles; '
                                    'declare --source-version 1.1.4 or set heartbeat.interval_sec explicitly')
            self.convert_conductor = declared or formats == {MIGRATION_SOURCE_VERSION}
        else:
            self.convert_conductor = self.legacy_heartbeat
        if self.convert_conductor:
            self.runtime_conductor = tomllib.loads(render_document(self.expanded_conductor))
        if self.convert_conductor or declared or formats == {MIGRATION_SOURCE_VERSION}:
            seconds = self.expanded_conductor['heartbeat']['interval_sec']
            self.notices.append(f'Heartbeat: interval_sec={seconds}; '
                                + ('urgent events only' if seconds == 0 else 'timer and urgent events'))
            # The pinned source default matters even when the key was omitted.
            if self.source_heartbeat['interval'] > 0:
                self.notices.append('Heartbeat: removed active leaf publication trigger; '
                                    'leaf updates now coalesce in memory')

    def _add_text(self, path: str, text: str, *, new: bool = False) -> None:
        path = os.path.abspath(path)
        self._track(path)
        if path in self.texts:
            if self.texts[path] != text:
                raise ProgressError(f'conflict: multiple migration outputs own {path}')
            return
        if new and self.inputs[path] is not None:
            raise ProgressError(f'conflict: converted profile already exists: {path}')
        self.texts[path] = text

    def _profile(self, path: str) -> tuple[dict[str, str], tuple[MigrationProfile, ...]]:
        path = os.path.abspath(path)
        if path in self.profiles:
            return self.profiles[path]
        document = self._toml(path)
        result: tuple[dict[str, str], tuple[MigrationProfile, ...]]
        if is_current_profile(document):
            config = self.factory(document, self.runtime_conductor, self.base)
            runtimes = {op: config.get_stage_config(op) for op in (OPERATION_TRANSLATION, OPERATION_VERIFICATION)}
            source_data = SourceConfigData.from_toml(
                document, self.runtime_conductor, self.base, self.environ, require_api_key=False)
            source_factory = SourceRuntimeFactory(source_data)
            old = {op: source_factory.get_stage_config(op) for op in runtimes}
            result = ({MIGRATION_CURRENT_PROFILE: path}, (MigrationProfile(MIGRATION_CURRENT_PROFILE, old, runtimes, config),))
            for op, runtime in old.items():
                differences = _runtime_differences(runtime, runtimes[op])
                self.profile_proofs.append(ProfileProof(path, MIGRATION_CURRENT_PROFILE, op, differences))
                if differences:
                    self.profile_issues.append(f'incompatible: current effective profile settings changed: {path}')
        else:
            converted = convert_legacy_profile(document)
            source_rules = SourceContentRules(**expand_legacy(document, 'llm.toml')['processing'])
            strict_path = os.path.splitext(path)[0] + MIGRATION_STRICT_PROFILE_SUFFIX
            paths = {MIGRATION_STYLE_BRANCH: path, MIGRATION_STRICT_BRANCH: strict_path}
            bindings = []
            for branch in MIGRATION_BRANCHES:
                text = render_document(converted[branch])
                parsed = tomllib.loads(text)
                if parsed != converted[branch]:
                    raise ProgressError('incompatible: profile TOML round trip changed values')
                config = self.factory(parsed, self.runtime_conductor, self.base)
                old = {op: legacy_runtime(document, op, branch, source_rules, self.environ)
                       for op in (OPERATION_TRANSLATION, OPERATION_VERIFICATION)}
                new_runtime = {op: config.get_stage_config(op) for op in (OPERATION_TRANSLATION, OPERATION_VERIFICATION)}
                binding = MigrationProfile(branch, old, new_runtime, config)
                profile_different = False
                for op, old_runtime in old.items():
                    differences = _runtime_differences(old_runtime, new_runtime[op])
                    self.profile_proofs.append(ProfileProof(paths[branch], branch, op, differences))
                    profile_different = profile_different or bool(differences)
                if profile_different:
                    self.profile_issues.append(f'incompatible: converted effective profile settings changed: {paths[branch]}')
                bindings.append(binding)
                self._add_text(paths[branch], text, new=branch == MIGRATION_STRICT_BRANCH)
            self.notices.append(f'Profiles: style={path}; strict={strict_path}')
            result = paths, tuple(bindings)
        self.profiles[path] = result
        return result

    def _reference(self, path: str, manifest: str, branch: str) -> str:
        base = os.path.dirname(manifest)
        relative = os.path.relpath(path, base)
        if relative == os.pardir or relative.startswith(os.pardir + os.sep):
            local = os.path.join(base, os.path.splitext(os.path.basename(path))[0] + f'.{branch}.toml')
            self._add_text(local, self.texts[path], new=True)
            relative = os.path.relpath(local, base)
        return relative.replace('\\', '/')

    def _manifest(self, path: str) -> tuple[RunTarget, dict[str, tuple[MigrationProfile, ...]]]:
        document = self._toml(path)
        stripped, branches = self._manifest_source(document)
        parser = RunManifestParser(path, self.base, self.file_ops, self.logger)
        settings = parser.parse_text(render_document(stripped))
        bindings = {}
        changed = document != stripped
        for entry, branch, row in zip(settings.targets, branches, stripped['targets']):
            paths, profiles = self._profile(entry.llm_config)
            bindings[entry.relative_path] = profiles
            self.branches[path, entry.relative_path] = MIGRATION_CURRENT_PROFILE if MIGRATION_CURRENT_PROFILE in paths else branch
            if MIGRATION_CURRENT_PROFILE in paths:
                original_row = document['targets'][entry.index - 1]
                if MIGRATION_STRICT_BRANCH in document or MIGRATION_STRICT_BRANCH in original_row:
                    raise ProgressError('unavailable: legacy selector has no legacy source profile')
            else:
                row['llm_config'] = self._reference(paths[branch], path, branch)
                changed = True
        if changed:
            self._add_text(path, render_document(stripped))
            settings = parser.parse_text(render_document(stripped))
        return RunTarget(path, tuple(entry.as_entry() for entry in settings.targets), settings), bindings

    def plan(self, targets: tuple[str, ...], *, result2target: bool = False,
             cache2target: bool = False, no_cache: bool = False,
             glossary: str | None = None, context: str | None = None) -> UpgradePlan:
        """Prepare configuration and accepted-state proofs without filesystem writes.

        Args:
            targets: Complete JSON works or manifests; empty selects configuration only.
            result2target: Place JSON results beside the target.
            cache2target: Select the JSON target's local response cache.
            no_cache: Skip response-cache reads and conversion.
            glossary: Explicit glossary path for JSON targets, relative to the cwd.
            context: Explicit context path for JSON targets, relative to the cwd.

        Returns:
            Configuration replacements, notices, and a state plan whose issues
            prohibit publication. Current and legacy files are checked separately.

        Raises:
            ProgressError: Inputs changed, ownership is missing, or outputs conflict.
            ConfigValidationError: A selected profile or conductor document is invalid.
            TargetError: A manifest, glossary, or context catalog is invalid.
            FileOperationError: A required input cannot be read.
            OSError: An input cannot be inspected or fingerprinted.
        """
        self._select_conductor(targets)
        works = []
        for selected in targets:
            path = os.path.abspath(selected)
            self._track(path)
            if is_manifest_path(path):
                if result2target or cache2target or glossary or context or self.llm_path != os.path.join(self.base, LLM_CONFIG_FILENAME):
                    raise ProgressError('Manifest migration takes job options from the manifest')
                target, bindings = self._manifest(path)
            else:
                _, profiles = self._profile(self.llm_path)
                target = RunTarget(path, (TargetEntry(path, os.path.basename(path)),))
                bindings = {target.entries[0].relative_path: profiles}
            next_to_target = target.settings.result2target if target.settings else result2target
            layout = ResultLayout.for_target(target, self.base, next_to_target)
            self._track(os.path.join(layout.root, RESULT_OWNER_FILENAME))
            if (layout.shared_by_name and os.path.isfile(os.path.join(layout.root, PROGRESS_DB_FILENAME))
                    and not layout.check_owner(path, self.file_ops, self.logger)):
                raise ProgressError(f'unavailable: missing work owner: {layout.root}')
            files = []
            for entry in target.entries:
                original = self._read(entry.source_path, text=False)
                if original is None:
                    raise ProgressError('Invalid migration source: root null is unsupported')
                self.protected.add(entry.source_path)
                draft = self._read(entry.draft_path, text=False) if entry.draft_path else None
                if entry.draft_path:
                    if draft is None or compare_json_structure(original, draft):
                        raise ProgressError('incompatible: draft structure differs from original')
                    self.protected.add(entry.draft_path)
                translated_path = layout.stage_path('translated', entry)
                self._track(translated_path)
                translated = self._read(translated_path, text=False) if os.path.isfile(translated_path) else None
                if entry.stage == RUN_STAGE_VERIFY and translated is not None and compare_json_structure(original, translated):
                    raise ProgressError('incompatible: translated structure differs from original')
                glossary_resolver = GlossaryResolver(self.file_ops, self.logger)
                glossary_path = entry.glossary_path or glossary
                for candidate in (glossary_path, os.path.join(target.directory, GLOSSARY_FILENAME)):
                    if candidate:
                        self._track(candidate)
                terms = (glossary_resolver.load_path(glossary_path) if glossary_path
                         else glossary_resolver.resolve(None, target))
                context_resolver = ContextResolver(self.file_ops, self.logger, self.base)
                context_path = entry.context_path or context
                for candidate in (context_path, os.path.join(target.directory, CONTEXT_FILENAME),
                                  os.path.join(self.base, CONTEXT_FILENAME)):
                    if candidate:
                        self._track(candidate)
                hints = context_resolver.resolve(context_path, target)
                source_context: tuple[SourceContextRule, ...] = ()
                if hints.path:
                    old_catalog = tomllib.loads(self._read(hints.path).lstrip(SOURCE_UTF8_BOM))
                    rows, templates = SOURCE_CONTEXT_SCHEMA.resolve_catalog(old_catalog, source=hints.path)
                    source_context = (compile_source_leaf_context(SOURCE_CONTEXT_SCHEMA.resolve_leaves(old_catalog), templates)
                                      + compile_source_context_rules(rows, templates))
                self.protected.update(path for path in (terms.path, hints.path, translated_path) if path)
                files.append(MigrationFile(entry.relative_path, original, bindings[entry.relative_path],
                                           terms.terms, hints.rules, draft, translated,
                                           self.branches.get((target.path, entry.relative_path)), entry.stage,
                                           source_context))
            cache = self.expanded_conductor['cache']
            per_target = target.settings.cache2target if target.settings else cache2target
            cache_dir = (os.path.join(target.directory, TARGET_CACHE_DIR_NAME) if per_target else
                         os.path.abspath(os.path.join(self.base, cache['dir'])))
            enabled = cache['enabled'] and not no_cache
            if enabled:
                for operation in (OPERATION_TRANSLATION, OPERATION_VERIFICATION):
                    self._track(os.path.join(cache_dir, source_cache_filename(operation)))
            self._track(os.path.join(layout.root, PROGRESS_DB_FILENAME))
            works.append(MigrationWork(layout.root, tuple(files), cache_dir if enabled else None,
                                       cache['expiry_days']))
        if not targets:
            self._profile(self.llm_path)
            self.notices.append('Leaf requests and accumulated work not checked: configuration-only selection')
        if self.convert_conductor:
            self._add_text(self.conductor_path, render_document(self.expanded_conductor))
        selection = StateMigrationSelection(tuple(works), tuple(self.inputs.items()))
        state = plan_state_migration(selection, self.file_ops, self.logger)
        state = replace(state, issues=(*self.profile_issues, *state.issues))
        outputs = list(self.texts) + [cache.path for cache in state.caches if cache.changed]
        outputs += [os.path.join(db.root, PROGRESS_DB_FILENAME) for db in state.databases]
        for index, output in enumerate(outputs):
            for other in (*self.protected, *outputs[index + 1:]):
                aliases = os.path.normcase(os.path.realpath(output)) == os.path.normcase(os.path.realpath(other))
                if not aliases and os.path.exists(output) and os.path.exists(other):
                    aliases = os.path.samefile(output, other)
                if aliases:
                    raise ProgressError(f'conflict: migration output aliases another owned input/output: {output}')
        actions = {path: ('create' if self.inputs[path] is None else 'replace') for path in outputs}
        for path in (self.conductor_path, *self.documents):
            actions.setdefault(path, 'unchanged')
        assert_inputs(tuple(self.inputs.items()), self.file_ops)
        return UpgradePlan(state, tuple(self.texts.items()), tuple(self.notices),
                           tuple(self.profile_proofs), tuple(sorted(actions.items())))
