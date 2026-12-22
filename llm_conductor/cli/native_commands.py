"""Native CLI registration and read-only preparation for the versioned pipeline."""
from __future__ import annotations

import argparse
import os
import sys
from typing import Callable, Sequence

from llm_conductor import __version__
from llm_conductor.cli.init import create_native_config_files
from llm_conductor.cli.locations import NativeConfigLocations
from llm_conductor.cli.native_jobs import (
    JobOptions,
    NativeJobResolver,
    PreparedJob,
    configured_read_services,
    read_native_document,
)
from llm_conductor.cli.native_preview import preview_native_job
from llm_conductor.constants import (
    CONTEXT_FILENAME,
    DEFAULT_FILE_OPERATION_TIMEOUT,
    DEFAULT_LARGE_FILE_THRESHOLD_MB,
    DEFAULT_LOG_LEVEL,
    EXIT_CONFIG_ERROR,
    EXIT_INTERNAL_ERROR,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    NATIVE_RUN_STAGES,
    NATIVE_STAGES,
    STAGE_REFINE,
    VALID_LOG_LEVELS,
)
from llm_conductor.core.input_snapshot import read_input_snapshot, recheck_input_stamps
from llm_conductor.core.migration_recovery import recover
from llm_conductor.core.paths import host_relative_path, validate_path_text
from llm_conductor.core.progress import sqlite_runtime_version
from llm_conductor.exceptions import (
    ConfigValidationError,
    FileOperationError,
    ProgressError,
    TargetError,
)
from llm_conductor.interfaces import (
    NativeReadServicesFactoryProtocol,
    NativeRequestKeyProtocol,
    PromptReadinessProtocol,
    ProtectedFileProtocol,
    TemplateWriterProtocol,
    TomlReaderProtocol,
)
from llm_conductor.l10n.native_prompt import PromptSyntaxError, compile_prompt
from llm_conductor.l10n.preview import PreviewSelection, parse_preview_path
from llm_conductor.native_config import NativeConductor, NativeProfile, resolve_context

_LEGACY_COMMANDS = {'check': 'validate', 'publish': 'export', 'import': 'review import', 'undo-import': 'review undo'}
_LEGACY_OPTIONS = {
    '--target': '--job', '--llm-config': '--profile', '--continue': '--resume', '--verb': '--log-level',
    '--result2target': '--work-dir PATH', '--cache2target': '--cache-dir PATH', '--preview-prompts': '--preview-requests',
    '--strict': '--profile PATH (migrate a legacy strict profile first)',
}
_LEGACY_STAGES = {'translate': 'transform', 'verify': 'refine', 'translated': 'transform', 'redacted': 'refine'}


def _nonempty_path(text: str) -> str:
    try:
        return validate_path_text(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _nonnegative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError('must be an integer') from exc
    if value < 0:
        raise argparse.ArgumentTypeError('must be >= 0')
    return value


def _path_filter(text: str) -> str:
    try:
        return parse_preview_path(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _review_file(text: str) -> str:
    if '\\' in text or not all(text.split('/')):
        raise argparse.ArgumentTypeError('expected an exact portable relative file path')
    try:
        host_relative_path(validate_path_text(text))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return text


def _job_options(parser: argparse.ArgumentParser, *, cache: bool = False,
                 profile: bool = True, log_level: bool = True) -> None:
    parser.add_argument('--job', required=True, type=_nonempty_path, metavar='PATH', help='JSON input or TOML job manifest')
    if profile:
        parser.add_argument('--profile', type=_nonempty_path, metavar='PATH', help='Complete model profile for a JSON job')
        parser.add_argument('--context', type=_nonempty_path, metavar='PATH', help='Context catalog for a JSON job')
        parser.add_argument('--glossary', type=_nonempty_path, metavar='PATH', help='Glossary for a JSON job')
    parser.add_argument('--work-dir', type=_nonempty_path, metavar='PATH', help='Explicit work directory for a JSON job')
    if cache:
        parser.add_argument('--cache-dir', type=_nonempty_path, metavar='PATH', help='Explicit cache directory for a JSON job')
    if log_level:
        parser.add_argument('--log-level', type=str.upper, choices=VALID_LOG_LEVELS, help='Session log level')


def build_native_parser() -> argparse.ArgumentParser:
    """Register the versioned command tree and its command-specific options."""
    parser = argparse.ArgumentParser(prog='llm-conductor', allow_abbrev=False,
                                     description='Transform and refine JSON string leaves through language models.')
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    parser.add_argument('--config', type=_nonempty_path, metavar='PATH', help='Conductor configuration; precedes the command')
    commands = parser.add_subparsers(dest='command')
    commands.add_parser('init', allow_abbrev=False, help='Create missing native TOML templates')
    validate = commands.add_parser('validate', allow_abbrev=False, help='Check the complete profile and SQLite runtime')
    validate.add_argument('--profile', type=_nonempty_path, metavar='PATH')

    run = commands.add_parser('run', allow_abbrev=False, help='Execute the selected job stages')
    _job_options(run, cache=True)
    run.add_argument('--stage', choices=NATIVE_RUN_STAGES, help='Stage selection for a JSON job (default all)')
    run.add_argument('--resume', action='store_true', help='Resume compatible accepted work')
    run.add_argument('--no-cache', action='store_true', help='Disable disk-cache reads and writes')
    run.add_argument('--dry-run', action='store_true', help='Check readiness of the selected job without model calls or work writes')
    run.add_argument('--preview-requests', action='store_true', help='Show requests on stdout; run still executes without --dry-run')
    run.add_argument('--preview-path', action='append', type=_path_filter, metavar='JSON', help='Exact structural path, repeatable')
    run.add_argument('--preview-limit', type=_nonnegative_int, metavar='N', help='Run-wide preview limit; zero shows none')
    run.add_argument('--preview-output', type=_nonempty_path, metavar='PATH', help='Write JSONL independently of the stdout preview')

    export = commands.add_parser('export', allow_abbrev=False, help='Build final output from accepted work without generation')
    _job_options(export)
    export.add_argument('--stage', choices=NATIVE_RUN_STAGES)
    export.add_argument('--details', action='store_true')

    review = commands.add_parser('review', allow_abbrev=False, help='Export or edit accepted answers')
    review_commands = review.add_subparsers(dest='review_command', required=True)
    review_export = review_commands.add_parser('export', allow_abbrev=False, help='Write a review package')
    _job_options(review_export)
    review_export.add_argument('--package', type=_nonempty_path, required=True, metavar='PATH')
    review_export.add_argument('--file', type=_review_file, action='append', default=[], metavar='PATH')
    review_export.add_argument('--stage', choices=NATIVE_STAGES, action='append', default=[])
    review_import = review_commands.add_parser('import', allow_abbrev=False, help='Apply an edited review package')
    _job_options(review_import)
    review_import.add_argument('--package', type=_nonempty_path, required=True, metavar='PATH')
    review_import.add_argument('--dry-run', action='store_true')
    review_import.add_argument('--details', action='store_true')
    review_import.add_argument('--json', action='store_true', help='Print the import dry-run plan as JSON')
    review_import.add_argument('--preview-output', type=_nonempty_path, metavar='PATH')
    undo = review_commands.add_parser('undo', allow_abbrev=False, help='Undo the last nonempty review import')
    _job_options(undo, profile=False)
    undo.add_argument('--dry-run', action='store_true')
    undo.add_argument('--details', action='store_true')
    undo.add_argument('--no-cache', action='store_true')

    migrate = commands.add_parser('migrate', allow_abbrev=False, help='Explicitly upgrade selected released configuration or work')
    migrate.add_argument('--job', type=_nonempty_path, action='append', default=[], metavar='PATH')
    for option in ('--profile', '--context', '--glossary', '--work-dir', '--cache-dir'):
        migrate.add_argument(option, type=_nonempty_path, metavar='PATH')
    migrate.add_argument('--source-version', choices=('1.1.4', '1.1.5'))
    migrate.add_argument('--dry-run', action='store_true')
    migrate.add_argument('--no-cache', action='store_true')
    return parser


def parse_native_args(argv: Sequence[str]) -> argparse.Namespace:
    """Reject old command forms with migration guidance before resolving any files."""
    parser = build_native_parser()
    args = list(argv)
    command_index = 2 if args and args[0] == '--config' else 1 if args and args[0].startswith('--config=') else 0
    command = args[command_index] if len(args) > command_index else None
    if command in _LEGACY_COMMANDS:
        parser.error(f'{command} was replaced by {_LEGACY_COMMANDS[command]}. See the migration guide.')
    options = {token.split('=', 1)[0] for token in args[command_index + 1:] if token.startswith('--')}
    if command == 'export' and '--package' in options:
        parser.error('Use review export --job PATH --package PATH to write a review package.')
    for option, replacement in _LEGACY_OPTIONS.items():
        if option in options:
            parser.error(f'{option} was replaced by {replacement}. See the migration guide.')
    for index, token in enumerate(args):
        stage = token.partition('=')[2] if token.startswith('--stage=') else (
            args[index + 1] if token == '--stage' and index + 1 < len(args) else '')
        if stage in _LEGACY_STAGES:
            parser.error(f'Stage {stage} was replaced by {_LEGACY_STAGES[stage]}.')
    parsed = parser.parse_args(args)
    if parsed.command is None:
        parser.error('a command is required')
    if parsed.command == 'run':
        try:
            native_preview_selection(parsed)
        except TargetError as exc:
            parser.error(str(exc))
    if (parsed.command == 'review' and parsed.review_command == 'import'
            and (parsed.json or parsed.preview_output is not None) and not parsed.dry_run):
        parser.error('--json and --preview-output require --dry-run')
    return parsed


def native_preview_selection(args: argparse.Namespace) -> PreviewSelection:
    """Resolve independent preview sinks and the presentation-only filter budget."""
    paths = args.preview_path or []
    if (paths or args.preview_limit is not None) and not args.preview_requests and args.preview_output is None:
        raise TargetError('--preview-path and --preview-limit require --preview-requests or --preview-output')
    return PreviewSelection(paths=frozenset(paths) if paths else None, limit=args.preview_limit,
                            stdout=args.preview_requests,
                            output_path=os.path.abspath(args.preview_output) if args.preview_output is not None else None)


def _options(args: argparse.Namespace) -> JobOptions:
    stage = getattr(args, 'stage', None)
    if args.command == 'review':
        stage = None  # Review export's repeatable stage filter does not select job execution.
    offline = args.command == 'export' or (args.command == 'review' and
                                           (args.review_command != 'undo' or args.dry_run))
    return JobOptions(stage=stage, profile=getattr(args, 'profile', None), context=getattr(args, 'context', None),
                      glossary=getattr(args, 'glossary', None), work_dir=getattr(args, 'work_dir', None),
                      cache_dir=getattr(args, 'cache_dir', None), log_level=getattr(args, 'log_level', None),
                      no_cache=offline or getattr(args, 'no_cache', False))


def _print_readiness(prepared: PreparedJob) -> None:
    job = prepared.job
    print(f'OK: {job.path}\nWork: {job.layout.work_dir}\nCache: {job.layout.cache_dir}')
    print(f'Cache enabled: {job.conductor.cache_enabled}\nLog level: {job.conductor.log_level}')
    print('Input | Stage | Profile | Context | Glossary | Draft')
    for item in prepared.entries:
        entry = item.entry
        print(' | '.join((entry.relative_path, entry.stage, entry.profile_path, entry.context_path or '-',
                          entry.glossary_path or '-', entry.draft_path or '-')))


def dispatch_native(args: argparse.Namespace, app_dir: str, *, reader: TomlReaderProtocol,
                    template_writer: TemplateWriterProtocol, services_factory: NativeReadServicesFactoryProtocol,
                    check_prompt: PromptReadinessProtocol | None = None,
                    identity: NativeRequestKeyProtocol | None = None,
                    recovery_io: ProtectedFileProtocol | None = None,
                    recovery_checkpoint: Callable[[], None] = lambda: None) -> int:
    """Dispatch implemented native checks without opening any historical writer."""
    try:
        locations = NativeConfigLocations.resolve(app_dir, args.config, getattr(args, 'profile', None))
        if args.command == 'init':
            create_native_config_files(locations.conductor_path, locations.profile_path, template_writer)
            return EXIT_SUCCESS
        if args.command == 'validate':
            _, bootstrap_ops, _ = services_factory(DEFAULT_FILE_OPERATION_TIMEOUT,
                                                   DEFAULT_LARGE_FILE_THRESHOLD_MB, DEFAULT_LOG_LEVEL)
            conductor_snapshot = read_input_snapshot(locations.conductor_path, bootstrap_ops)
            conductor = NativeConductor.from_toml(
                read_native_document(reader, locations.conductor_path, 'conductor configuration',
                                     snapshot=conductor_snapshot), locations.conductor_path)
            reader, file_ops, logger = configured_read_services(conductor, services_factory)
            profile_snapshot = read_input_snapshot(locations.profile_path, file_ops)
            stamps = [(locations.conductor_path, conductor_snapshot.stamp), (locations.profile_path, profile_snapshot.stamp)]
            profile = NativeProfile.from_toml(read_native_document(reader, locations.profile_path, 'model profile',
                                                                   snapshot=profile_snapshot),
                                              source=locations.profile_path)
            context_path = os.path.join(os.path.dirname(locations.conductor_path), CONTEXT_FILENAME)
            context_present = os.path.isfile(context_path)
            if context_present:
                context_snapshot = read_input_snapshot(context_path, file_ops)
                stamps.append((context_path, context_snapshot.stamp))
                resolve_context(read_native_document(reader, context_path, 'context catalog', allow_utf8_bom=True,
                                                     snapshot=context_snapshot),
                                context_path)
            sqlite_version = sqlite_runtime_version(file_ops)
            errors = list(profile.readiness_errors(NATIVE_STAGES, check_prompt)) if check_prompt is not None else []
            for name in NATIVE_STAGES:
                stage = profile.stages[name]
                try:
                    prompt = compile_prompt(name, stage.system, stage.user)
                except PromptSyntaxError as error:
                    if error.code == 'unresolved_setup_marker':
                        errors.extend(f'{error.code}: {message}' for message in stage.setup_errors())
                    else:
                        errors.append(str(error))
                    continue
                for code in prompt.warnings():
                    logger.warning(f'{name}.prompts.user: {code}')
            if errors:
                raise ConfigValidationError('\n'.join(f'{locations.profile_path}: {error}' for error in errors))
            recheck_input_stamps(stamps, file_ops)
            if os.path.isfile(context_path) != context_present:
                raise ConfigValidationError(f'external_change: default resource selection changed: {context_path}')
            print(f'OK: {locations.conductor_path}\nOK: {locations.profile_path}\nOK: SQLite {sqlite_version}')
            return EXIT_SUCCESS
        if args.command == 'migrate':
            if recovery_io is not None:
                result = recover(os.path.dirname(locations.conductor_path), recovery_io, dry_run=args.dry_run,
                                 checkpoint=recovery_checkpoint)
                for notice in result.notices:
                    print(notice, file=sys.stderr)
                for _, message in result.problems:
                    print(message, file=sys.stderr)
                if result.problems:
                    for path in result.paths:
                        print(f'Migration path: {path}', file=sys.stderr)
                    return result.code
            return _writer_unavailable('migrate')

        resolver = NativeJobResolver(reader, services_factory)
        job = resolver.resolve(args.job, locations.conductor_path, _options(args))
        package = getattr(args, 'package', None)
        inputs = job.protected_inputs
        relative_paths = tuple(entry.relative_path for entry in job.entries)
        if package is not None:
            package = os.path.abspath(package)
            job.layout.check_external_file(package, inputs, relative_paths, log_dir=job.conductor.log_dir,
                                           include_cache=job.conductor.cache_enabled, flag='--package')
            inputs = (*inputs, package)
        preview_output = getattr(args, 'preview_output', None)
        if preview_output is not None:
            job.layout.check_external_file(os.path.abspath(preview_output), inputs, relative_paths,
                                           log_dir=job.conductor.log_dir,
                                           include_cache=job.conductor.cache_enabled, flag='--preview-output')
        if args.command == 'run':
            preview = native_preview_selection(args)
            prepared = resolver.prepare(job, check_prompt, can_call_api=not args.dry_run,
                                        warn_duplicates=args.dry_run)
            if args.dry_run and not args.resume and not os.path.exists(job.layout.progress_path):
                if any(entry.entry.stage == STAGE_REFINE and entry.entry.draft_path is None for entry in prepared.entries):
                    raise TargetError('Refine requires compatible accepted transform work or a frozen draft.')
                if preview.captures:
                    _, file_ops, logger = configured_read_services(job.conductor, services_factory)
                    displayed = preview_native_job(prepared, preview, file_ops, logger, identity)
                    for message in displayed:
                        print(message)
                    return EXIT_SUCCESS
                _print_readiness(prepared)
                return EXIT_SUCCESS
        action = args.command if args.command != 'review' else f'review {args.review_command}'
        return _writer_unavailable(action)
    except ConfigValidationError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return EXIT_CONFIG_ERROR
    except FileOperationError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return EXIT_CONFIG_ERROR if args.command in ('init', 'validate') else EXIT_USAGE_ERROR
    except TargetError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return EXIT_CONFIG_ERROR if args.command == 'validate' else EXIT_USAGE_ERROR
    except ProgressError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return EXIT_INTERNAL_ERROR


def _writer_unavailable(command: str) -> int:
    print(f'Error: native {command} execution requires its production pipeline components.', file=sys.stderr)
    return EXIT_INTERNAL_ERROR
