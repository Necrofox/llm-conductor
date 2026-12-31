# -*- coding: utf-8 -*-
"""
CLI orchestration: argparse, subcommands, the single process exit point.

conductor.toml is looked up next to the running program (frozen exe,
console-script shim, or the repo-root ``llm-conductor.py`` wrapper — see
``doc/concepts.md``); ``LLMC_CONFIG`` overrides the path. The model
profile defaults to ``llm.toml`` in the same directory; ``--llm-config``
replaces it (JSON targets only; TOML run manifests use precedence B).

main() is the only place that exits the process; every subcommand returns
an exit code of the contract in llm_conductor.constants (EXIT_*).
"""
import argparse
import atexit
import json
import os
import signal
import sqlite3
import sys
import threading
from dataclasses import dataclass, replace
from typing import IO, Dict, List, Mapping, Optional, Sequence, Tuple

from llm_conductor import __version__
from llm_conductor.cli.context_file import (
    ContextResolver,
    ContextSource,
    load_contexts_for_target,
)
from llm_conductor.cli.dry_run import run_dry_run
from llm_conductor.cli.glossary import GlossarySource
from llm_conductor.cli.init import create_config_files
from llm_conductor.cli.locations import ConfigLocations, resolve_app_dir
from llm_conductor.cli.native_commands import dispatch_native, parse_native_args
from llm_conductor.cli.paths import (
    host_relative_path,
    validate_package_path,
    validate_preview_output,
)
from llm_conductor.cli.preflight import validate_target_inputs
from llm_conductor.cli.publication import (
    PublicationContext,
    PublicationJob,
    publish_work,
)
from llm_conductor.cli.review import (
    export_work,
    import_preview_document,
    import_work,
    report_import,
    undo_work,
)
from llm_conductor.cli.run_manifest import is_legacy_list_path, is_run_manifest_path
from llm_conductor.cli.run_options import RunOptions
from llm_conductor.cli.runner import (
    ProfileEndpoints,
    TargetRunner,
    load_glossaries_for_target,
)
from llm_conductor.cli.targets import (
    ResultLayout,
    RunTarget,
    TargetEntry,
    TargetResolver,
)
from llm_conductor.config import (
    Config,
    ConfigData,
    ConfigFileLoader,
    ConfigLogger,
    RunOverrides,
    RuntimeConfigFactory,
)
from llm_conductor.constants import (
    CONTEXT_FILENAME,
    CONTEXT_ORIGIN_PROGRAM,
    DEFAULT_FILE_OPERATION_TIMEOUT,
    DEFAULT_LARGE_FILE_THRESHOLD_MB,
    DEFAULT_LOG_LEVEL,
    EXIT_CONFIG_ERROR,
    EXIT_INTERNAL_ERROR,
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
    EXIT_TARGET_LOCKED,
    EXIT_USAGE_ERROR,
    GLOSSARY_FILENAME,
    LEGACY_LIST_EXTENSION,
    MANIFEST_EXTENSION,
    MIGRATION_SOURCE_VERSION,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PROFILE_MIGRATION_HINT,
    REVIEW_PREVIEW_KIND,
    REVIEW_PREVIEW_SCHEMA_VERSION,
    REVIEW_STAGES,
    RUN_STAGE_ALL,
    TARGET_CACHE_DIR_NAME,
    VALID_LOG_LEVELS,
    VALID_RUN_STAGES,
)
from llm_conductor.core.cache import GlossaryPatternCache
from llm_conductor.core.environment import EnvironmentSnapshot
from llm_conductor.core.io import FileOperations
from llm_conductor.core.progress import probe_progress, sqlite_runtime_version
from llm_conductor.core.request_identity import RequestIdentity
from llm_conductor.core.shutdown import (
    _shutdown_manager,
    cleanup_on_exit,
    signal_handler,
)
from llm_conductor.exceptions import (
    ConfigValidationError,
    FileOperationError,
    LockUnavailableError,
    ProgressError,
    ReviewError,
    RunInterrupted,
    TargetError,
)
from llm_conductor.interfaces import (
    NativeRequestKeyProtocol,
    PromptReadinessProtocol,
    WorkMigrationProtocol,
)
from llm_conductor.l10n.native_identity import native_request_key
from llm_conductor.l10n.preview import PreviewSelection, parse_preview_path
from llm_conductor.schema import CONDUCTOR_SCHEMA

# Job flags forbidden with a TOML run manifest (precedence B). Session flags
# (--verb, --no-cache, --continue, --dry-run) remain allowed.
_JOB_FLAG_ATTRS: Tuple[Tuple[str, str], ...] = (
    ('stage', '--stage'),
    ('llm_config', '--llm-config'),
    ('glossary', '--glossary'),
    ('context', '--context'),
    ('result2target', '--result2target'),
    ('cache2target', '--cache2target'),
)

# Job flags forbidden on export/import of a TOML run manifest. ``--verb`` stays.
_REVIEW_JOB_FLAG_ATTRS: Tuple[Tuple[str, str], ...] = (
    ('llm_config', '--llm-config'),
    ('glossary', '--glossary'),
    ('context', '--context'),
    ('result2target', '--result2target'),
)


class RemovedStrictAction(argparse.Action):
    """Recognize a removed flag solely to provide an actionable error."""

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error("--strict was removed. " + PROFILE_MIGRATION_HINT)


def _install_interrupt_signals(handler) -> None:
    """Register SIGINT/SIGTERM for the rest of this process."""
    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def _raise_review_interrupted(signum, _frame) -> None:
    """Turn a review-command signal into ``RunInterrupted`` without saving caches."""
    try:
        name = signal.Signals(signum).name
    except ValueError:
        name = f"signal {signum}"
    raise RunInterrupted(name)


def _non_negative_int(text: str) -> int:
    """argparse type: integer >= 0."""
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return value


def _reject_overlapping_inputs(layout: ResultLayout, target: RunTarget) -> None:
    """Refuse inputs that a stage write could overwrite."""
    layout.check_disjoint(target)


def _preview_selection_from_args(args: argparse.Namespace) -> PreviewSelection:
    """
    Build the run's preview filter.

    Raises:
        TargetError: If a path is not a structural JSON array, or a filter is
            set without a preview sink.
    """
    raw_paths = args.preview_path or []
    try:
        paths = tuple(parse_preview_path(raw) for raw in raw_paths)
    except ValueError as exc:
        raise TargetError(f"--preview-path: {exc}") from exc
    output = args.preview_output
    stdout = bool(args.preview_prompts)
    if (paths or args.preview_limit is not None) and not stdout and output is None:
        raise TargetError(
            "--preview-path and --preview-limit require --preview-prompts or --preview-output"
        )
    return PreviewSelection(
        paths=frozenset(paths) if paths else None,
        limit=args.preview_limit,
        stdout=stdout,
        output_path=os.path.abspath(output) if output else None,
    )


def _review_file_path(path: str) -> str:
    """Accept only exact portable review file identities."""
    if '\\' in path or not all(path.split('/')):
        raise argparse.ArgumentTypeError('expected a non-empty relative file path with / separators')
    try:
        host_relative_path(path)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return path


def _add_review_command(subcommands, name: str, help_text: str, *, package_help: str) -> None:
    """Register export or import. Neither command calls the model."""
    command = subcommands.add_parser(name, help=help_text)
    command.add_argument(
        '--target', required=True, metavar='PATH',
        help=f'Input .json file, or a {MANIFEST_EXTENSION} run manifest with [[targets]]',
    )
    command.add_argument('--package', required=True, metavar='PATH', help=package_help)
    if name == 'import':
        command.add_argument('--dry-run', action='store_true', help='Preview changes without writing work state')
        command.add_argument('--details', action='store_true', help='Show every affected structural path')
        command.add_argument('--json', action='store_true', help='Print the --dry-run result as JSON on stdout')
        command.add_argument('--preview-output', metavar='PATH', help='Write a successful --dry-run plan as JSON')
    else:
        command.add_argument('--file', action='append', type=_review_file_path, default=[], metavar='PATH',
                             help='Select an exact relative_path from the review package (repeatable)')
        command.add_argument('--stage', action='append', choices=REVIEW_STAGES, default=[],
                             help='Select an accepted progress stage (repeatable)')
    command.add_argument(
        '--strict', nargs=0, action=RemovedStrictAction, help=argparse.SUPPRESS,
    )
    command.add_argument('--llm-config', metavar='PATH', help=(
        'Model profile to use instead of llm.toml next to conductor.toml '
        f'(JSON targets only; forbidden with a {MANIFEST_EXTENSION} manifest)'
    ))
    command.add_argument(
        '--context', metavar='PATH',
        help='Key-context TOML used to check edited answers '
             f'(JSON targets only; forbidden with a {MANIFEST_EXTENSION} manifest)',
    )
    command.add_argument(
        '--glossary', metavar='PATH',
        help='Glossary JSON used to check edited answers '
             f'(JSON targets only; forbidden with a {MANIFEST_EXTENSION} manifest)',
    )
    command.add_argument(
        '--verb', metavar='LEVEL', type=str.upper, choices=VALID_LOG_LEVELS,
        help=f"Log level instead of [logging].level: {', '.join(VALID_LOG_LEVELS)}",
    )
    command.add_argument(
        '--result2target', action='store_true',
        help='Use result/ next to the target instead of the shared result/<target name>/ '
             f'(JSON targets only; forbidden with a {MANIFEST_EXTENSION} manifest)',
    )


def _build_parser() -> argparse.ArgumentParser:
    """Command line of the subcommands."""
    parser = argparse.ArgumentParser(
        prog='llm-conductor',
        description='JSON localization with language models (Ollama and OpenAI-compatible APIs)',
        epilog='Example: llm-conductor run --target strings.json --stage translate',
    )
    parser.add_argument(
        '--version',
        action='version',
        version=f'%(prog)s {__version__}',
    )
    subcommands = parser.add_subparsers(
        dest='command', metavar='{run,init,check,export,import,publish,undo-import,migrate}',
    )

    llm_config_help = 'Model profile to use instead of llm.toml next to conductor.toml'

    run = subcommands.add_parser(
        'run',
        help=f'Translate and verify a JSON file or a {MANIFEST_EXTENSION} run manifest',
    )
    run.add_argument(
        '--target', required=True, metavar='PATH',
        help=f'Input .json file, or a {MANIFEST_EXTENSION} run manifest with [[targets]]',
    )
    # default=None so a TOML manifest can detect a *passed* --stage (precedence B).
    run.add_argument(
        '--stage', choices=VALID_RUN_STAGES, default=None,
        help='Stages to run (default: all); verify reads result/translated/ of an earlier run '
             f'(JSON targets only; forbidden with a {MANIFEST_EXTENSION} manifest)',
    )
    run.add_argument(
        '--strict', nargs=0, action=RemovedStrictAction, help=argparse.SUPPRESS,
    )
    run.add_argument(
        '--no-cache', action='store_true',
        help='Neither read nor write the disk cache (in-memory deduplication still works)',
    )
    run.add_argument(
        '--continue', dest='continue_stage', action='store_true',
        help='Resume accepted leaves from the progress database (explicit; no silent auto-resume). '
             'Reuse only leaves whose full cache_key still matches; fingerprint mismatch fails the file. '
             'A run without this flag replaces saved progress. Session flag; allowed with a run manifest',
    )
    run.add_argument(
        '--dry-run', action='store_true',
        help='Validate the target / manifest and print effective settings without API calls '
             'or result writes (session flag; allowed with a run manifest)',
    )
    run.add_argument('--llm-config', metavar='PATH', help=llm_config_help)
    run.add_argument(
        '--context', metavar='PATH',
        help='Key-context TOML (else context.toml beside the target, else beside the program, '
             'else no key context; JSON targets only; forbidden with a '
             f'{MANIFEST_EXTENSION} manifest)',
    )
    run.add_argument(
        '--preview-prompts', action='store_true',
        help='Print each shown leaf path, hint origins and the provider payload sent to the API. '
             'With --dry-run, print only (no API). Without it, the run still calls the API.',
    )
    run.add_argument(
        '--preview-path', action='append', default=None, metavar='JSON',
        help='Exact structural path as a JSON array, such as ["flat.key"] or ["flat","key"]. '
             'Repeat to select several paths. Filters the preview only '
             '(session flag; allowed with a run manifest).',
    )
    run.add_argument(
        '--preview-limit', type=_non_negative_int, default=None, metavar='N',
        help='Maximum number of preview requests to show across the whole run. '
             'Does not limit processing or API calls '
             '(session flag; allowed with a run manifest).',
    )
    run.add_argument(
        '--preview-output', metavar='PATH',
        help='Write the preview as JSONL. Does not by itself print to stdout '
             '(session flag; allowed with a run manifest).',
    )
    run.add_argument(
        '--glossary', metavar='PATH',
        help='Glossary JSON; default: glossary.json next to the target, if present '
             f'(JSON targets only; forbidden with a {MANIFEST_EXTENSION} manifest)',
    )
    run.add_argument(
        '--verb', metavar='LEVEL', type=str.upper, choices=VALID_LOG_LEVELS,
        help=f"Log level instead of [logging].level: {', '.join(VALID_LOG_LEVELS)}",
    )
    run.add_argument(
        '--result2target', action='store_true',
        help='Write result/ next to the target instead of the shared result/<target name>/ '
             f'(JSON targets only; forbidden with a {MANIFEST_EXTENSION} manifest)',
    )
    run.add_argument(
        '--cache2target', action='store_true',
        help='Keep the cache in cache/ next to the target instead of [cache].dir '
             f'(JSON targets only; forbidden with a {MANIFEST_EXTENSION} manifest)',
    )

    subcommands.add_parser(
        'init',
        help='Create any missing conductor.toml, llm.toml and context.toml templates and exit',
    )

    check = subcommands.add_parser('check', help='Validate conductor.toml and the model profile and exit')
    check.add_argument('--llm-config', metavar='PATH', help=llm_config_help)

    publish = subcommands.add_parser('publish', help='Publish accepted answers without generation, including incomplete work')
    publish.add_argument('--target', required=True, metavar='PATH', help='Original JSON file or TOML run manifest')
    publish.add_argument('--stage', choices=VALID_RUN_STAGES, default=None,
                         help='Stages to publish (default: all; JSON targets only)')
    publish.add_argument('--llm-config', metavar='PATH', help=llm_config_help)
    publish.add_argument('--glossary', metavar='PATH', help='Glossary JSON (JSON targets only)')
    publish.add_argument('--context', metavar='PATH', help='Context TOML (JSON targets only)')
    publish.add_argument('--result2target', action='store_true', help='Use result/ next to a JSON target')
    publish.add_argument('--verb', type=str.upper, choices=VALID_LOG_LEVELS)
    publish.add_argument('--details', action='store_true', help='Show every missing accepted stage and structural leaf path')

    _add_review_command(
        subcommands, 'export',
        'Write a review package for the accepted progress of one result root',
        package_help='Where to write the review package JSON',
    )
    _add_review_command(
        subcommands, 'import',
        'Apply edited answers from a review package into accepted progress',
        package_help='Review package JSON to apply',
    )

    undo = subcommands.add_parser('undo-import', help='Undo the last nonempty import for one work')
    undo.add_argument('--target', required=True, metavar='PATH')
    undo.add_argument('--dry-run', action='store_true', help='Preview restoration without writing files')
    undo.add_argument('--details', action='store_true', help='Show every restored structural path')
    undo.add_argument('--no-cache', action='store_true', help='Leave cache cleanup pending without accessing caches')
    undo.add_argument('--result2target', action='store_true', help='Use result/ next to a JSON target')
    undo.add_argument('--verb', type=str.upper, choices=VALID_LOG_LEVELS)
    migrate = subcommands.add_parser('migrate', help='Explicitly upgrade 1.1.4 profiles and compatible work')
    migrate.add_argument('--target', action='append', default=[], metavar='PATH',
                         help='JSON work or manifest; repeat for a complete conversion set')
    migrate.add_argument('--dry-run', action='store_true', help='Prove compatibility without writes or model calls')
    migrate.add_argument('--llm-config', metavar='PATH', help=llm_config_help)
    migrate.add_argument('--result2target', action='store_true')
    migrate.add_argument('--cache2target', action='store_true')
    migrate.add_argument('--no-cache', action='store_true')
    migrate.add_argument('--glossary', metavar='PATH')
    migrate.add_argument('--context', metavar='PATH')
    migrate.add_argument('--source-version', choices=(MIGRATION_SOURCE_VERSION,),
                         help='Declare 1.1.4 for ambiguous source profiles or conductor defaults')
    return parser


def _command_migrate(args: argparse.Namespace, app_dir: str) -> int:
    """Plan and apply one coordinated configuration and accepted-state upgrade."""
    from llm_conductor.cli.migrate import UpgradePlanner
    from llm_conductor.core.migration_transaction import (
        apply_migration,
        pending_migration,
        recover_migrations,
    )

    locations = ConfigLocations.resolve(app_dir, args.llm_config)
    base = os.path.dirname(locations.conductor_path)
    logger = ConfigLogger.create(log_to_file=False)
    file_ops = FileOperations(logger)
    signals = 0
    first_signal = 'SIGINT'

    def interrupt(signum, _frame) -> None:
        nonlocal signals, first_signal
        signals += 1
        first_signal = signal.Signals(signum).name
        if signals > 1:
            raise RunInterrupted(signal.Signals(signum).name, forced=True)
        print('Migration stop accepted; restoring originals at the next safe boundary.', file=sys.stderr)

    def checkpoint() -> None:
        if signals:
            raise RunInterrupted(first_signal)

    migration_environ = EnvironmentSnapshot()

    def factory(llm_doc, conductor_doc, base_dir):
        data = ConfigData.from_toml(llm_doc, conductor_doc, base_dir=base_dir,
                                    environ=migration_environ, require_api_key=False)
        # Identity services must not create a cache directory. Response-cache
        # selection and conversion belong to the migration coordinator.
        return Config(replace(data, cache_enabled=False), logger)

    _install_interrupt_signals(interrupt)
    try:
        if args.dry_run:
            pending = pending_migration(base, file_ops, logger)
            if pending is not None:
                raise ProgressError(f'Recovery required before planning: {pending}')
        if not args.dry_run:
            recovered = recover_migrations(base, file_ops, logger)
            checkpoint()
            if recovered:
                return EXIT_USAGE_ERROR
        if args.llm_config and any(is_run_manifest_path(path) for path in args.target):
            raise ProgressError('Manifest migration takes llm_config from the manifest')
        planner = UpgradePlanner(locations.conductor_path, locations.llm_path, factory, file_ops, logger,
                                 source_version=args.source_version, environ=migration_environ)
        plan = planner.plan(tuple(args.target), result2target=args.result2target,
                            cache2target=args.cache2target, no_cache=args.no_cache,
                            glossary=args.glossary, context=args.context)
        checkpoint()
        for notice in (*plan.notices, *plan.state.warnings):
            logger.warning(notice)
        for issue in plan.state.issues:
            logger.error(issue)
        for profile_proof in plan.profile_proofs:
            status = 'different' if profile_proof.differences else 'identical'
            fields = f'; fields: {", ".join(profile_proof.differences)}' if profile_proof.differences else ''
            logger.info(f'Profile proof {status}: {profile_proof.path} / {profile_proof.branch} / {profile_proof.operation}{fields}')
        for proof in plan.state.request_proofs:
            reasons = f'; reasons: {", ".join(proof.reasons)}' if proof.reasons else ''
            fields = f'; fields: {", ".join(proof.differences)}' if proof.differences else ''
            logger.info(f'Request proof ({proof.scope}): {proof.root} / {proof.relative_path} / '
                        f'{proof.branch} / {proof.operation}: identical={proof.identical}, '
                        f'different={proof.different}, not checked={proof.not_checked}{reasons}{fields}')
        for path, action in plan.file_actions:
            logger.info(f'Migration file {action}: {path}')
        logger.info(f'Migration {"compatible" if plan.state.compatible else "incompatible"}: '
                    f'{len(plan.state.selection.works)} work(s), '
                    f'{sum(len(work.files) for work in plan.state.selection.works)} file(s), '
                    f'{sum(len(db.headers) for db in plan.state.databases)} stage(s), '
                    f'{sum(len(db.leaves) for db in plan.state.databases)} accepted leaf/leaves, '
                    f'{sum(cache.converted for cache in plan.state.caches)} cache mapping(s), '
                    f'{sum(cache.unavailable for cache in plan.state.caches)} unavailable cache entries')
        if not plan.state.compatible:
            return EXIT_USAGE_ERROR
        if args.dry_run:
            return EXIT_SUCCESS
        apply_migration(plan.state, dict(plan.texts), base, file_ops, logger, checkpoint)
        return EXIT_SUCCESS
    except RunInterrupted:
        return EXIT_INTERRUPTED
    except LockUnavailableError as exc:
        logger.error(str(exc))
        return EXIT_TARGET_LOCKED
    except ProgressError as exc:
        logger.error(str(exc))
        return EXIT_USAGE_ERROR
    except (OSError, sqlite3.Error, FileOperationError, ConfigValidationError, TargetError):
        logger.error('Migration refused or failed; originals and any recovery journal are retained. '
                     'Check selected inputs, profile collisions, ownership, and pending recovery.')
        return EXIT_USAGE_ERROR


def _command_init(locations: ConfigLocations) -> int:
    """Write the configuration templates; returns the exit code."""
    try:
        create_config_files(locations.conductor_path, locations.llm_path)
    except (ConfigValidationError, FileOperationError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    return EXIT_SUCCESS


def _command_check(locations: ConfigLocations) -> int:
    """Validate configuration files without creating logs or caches; returns the exit code."""
    try:
        data = ConfigFileLoader().load(locations.conductor_path, locations.llm_path)
        data.require_ready()
        context_path = os.path.join(os.path.dirname(locations.conductor_path), CONTEXT_FILENAME)
        if os.path.isfile(context_path):
            ContextResolver(FileOperations(), ConfigLogger.create(log_to_file=False)).load_path(
                context_path, CONTEXT_ORIGIN_PROGRAM,
            )
    except (FileOperationError, ConfigValidationError, TargetError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    try:
        sqlite_version = sqlite_runtime_version(FileOperations())
    except ProgressError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_INTERNAL_ERROR

    print(f"OK: {locations.conductor_path}")
    print(f"OK: {locations.llm_path} (profile: {data.profile_name})")
    print(f"OK: SQLite {sqlite_version}")
    if os.path.isfile(os.path.join(os.path.dirname(locations.conductor_path), CONTEXT_FILENAME)):
        print(f"OK: {os.path.join(os.path.dirname(locations.conductor_path), CONTEXT_FILENAME)}")
    return EXIT_SUCCESS


def _passed_job_flags(args: argparse.Namespace) -> List[str]:
    """Names of job CLI flags that were passed (precedence B)."""
    passed: List[str] = []
    for attr, flag in _JOB_FLAG_ATTRS:
        value = getattr(args, attr, None)
        if attr in ('result2target', 'cache2target'):
            if value:
                passed.append(flag)
        elif value is not None:
            passed.append(flag)
    return passed


def _reject_job_flags_for_manifest(args: argparse.Namespace) -> None:
    """
    Precedence B: any passed job flag with a ``.toml`` target → exit 2.

    Raises:
        TargetError: Naming the forbidden flags.
    """
    passed = _passed_job_flags(args)
    if not passed:
        return
    raise TargetError(
        f"Job flags {', '.join(passed)} are not allowed with a {MANIFEST_EXTENSION} "
        f"run manifest (set them in the manifest instead; session flags "
        f"--verb / --no-cache / --continue / --dry-run still apply)"
    )


def _run_overrides(args: argparse.Namespace, *, cache2target: bool,
                   target_dir: str) -> RunOverrides:
    """conductor.toml settings replaced by session / layout choices."""
    return RunOverrides(
        log_level=args.verb,
        cache_enabled=False if args.no_cache else None,
        cache_dir=os.path.join(target_dir, TARGET_CACHE_DIR_NAME) if cache2target else None,
    )


def _load_profiles(conductor_path: str, llm_paths: Sequence[str],
                   overrides: RunOverrides, *, console_stream: IO[str] | None = None) -> Dict[str, ConfigData]:
    """
    Load unique llm profiles against the same conductor.toml.

    Raises:
        FileOperationError, ConfigValidationError: On load failure.
    """
    loader = ConfigFileLoader(console_stream=console_stream)
    profiles: Dict[str, ConfigData] = {}
    for llm_path in llm_paths:
        if llm_path in profiles:
            continue
        # Session overrides (verb / no-cache / cache dir) apply to every profile
        # copy so RuntimeConfigFactory sees the same conductor-side settings.
        profiles[llm_path] = loader.load(conductor_path, llm_path, overrides)
    return profiles


@dataclass(frozen=True)
class _PreparedTarget:
    """Resolved command inputs before the full Config and log files exist."""

    locations: ConfigLocations
    target: RunTarget
    llm_paths: Tuple[str, ...]
    result2target: bool
    cache2target: bool


def _prepare_target(args: argparse.Namespace, app_dir: str, *, console_stream: IO[str] | None = None) -> _PreparedTarget:
    """Resolve target/profile precedence shared by run, export, and import.

    Raises:
        TargetError: The input or manifest cannot be resolved.
    """
    llm_override = None if is_run_manifest_path(args.target) else args.llm_config
    locations = ConfigLocations.resolve(app_dir, llm_override)
    early_logger = ConfigLogger.create(log_to_file=False, console_stream=console_stream)
    early_ops = FileOperations(logger=early_logger)
    target = TargetResolver(
        early_ops, early_logger, conductor_dir=os.path.dirname(locations.conductor_path),
    ).resolve(args.target)
    if target.is_manifest and target.settings is not None:
        result2target = target.settings.result2target
        cache2target = target.settings.cache2target
        if args.verb is None and target.settings.verb is not None:
            args.verb = target.settings.verb
        llm_paths = tuple(dict.fromkeys(
            entry.llm_config_path or locations.llm_path for entry in target.entries
        ))
        locations = ConfigLocations(locations.conductor_path, llm_paths[0])
    else:
        result2target = bool(args.result2target)
        cache2target = bool(getattr(args, 'cache2target', False))
        llm_paths = (locations.llm_path,)
    return _PreparedTarget(locations, target, llm_paths, result2target, cache2target)


def _protected_paths(locations: ConfigLocations, target: RunTarget,
                     profiles: Mapping[str, ConfigData],
                     glossaries: Mapping[Optional[str], GlossarySource],
                     contexts: Mapping[Optional[str], ContextSource],
                     extra_paths: Sequence[Optional[str]] = ()) -> List[str]:
    """Collect explicit inputs and discovered resource files for output guards."""
    paths = [target.path, locations.conductor_path, locations.llm_path, *profiles]
    for entry in target.entries:
        paths.extend(path for path in (
            entry.source_path, entry.draft_path, entry.llm_config_path,
            entry.glossary_path, entry.context_path,
        ) if path is not None)
    paths.extend(source.path for source in glossaries.values() if source.path is not None)
    paths.extend(source.path for source in contexts.values() if source.path is not None)
    paths.extend(os.path.abspath(path) for path in extra_paths if path is not None)
    for directory, filename in (
        (target.directory, GLOSSARY_FILENAME), (target.directory, CONTEXT_FILENAME),
        (os.path.dirname(locations.conductor_path), CONTEXT_FILENAME),
    ):
        candidate = os.path.join(directory, filename)
        if os.path.isfile(candidate):
            paths.append(candidate)
    return list(dict.fromkeys(paths))


def _execute_run(config: Config, args: argparse.Namespace,
                 locations: ConfigLocations, target,
                 profiles: Dict[str, ConfigData],
                 result2target: bool,
                 preview: PreviewSelection) -> int:
    """
    Resolve glossary and layout, then run the pipeline.

    Returns:
        The exit code of the run.

    Raises:
        TargetError: If the target, its manifest or the glossary is unusable.
    """
    config.logger.info("=" * 70)
    config.logger.info(f"LLM-CONDUCTOR {__version__} - JSON LOCALIZATION TOOL")
    config.logger.info("=" * 70)
    config.logger.info(f"  - Model profile: {config.profile_name} ({locations.llm_path})")
    config.logger.info(f"  - Configuration: {locations.conductor_path}")

    glossaries = load_glossaries_for_target(
        target, config.file_ops, config.logger, cli_glossary=args.glossary,
    )
    program_dir = os.path.dirname(locations.conductor_path)
    contexts = load_contexts_for_target(
        target, config.file_ops, config.logger,
        cli_context=getattr(args, "context", None),
        program_dir=program_dir,
    )
    layout = ResultLayout.for_target(
        target, os.path.dirname(locations.conductor_path), result2target,
    )
    _reject_overlapping_inputs(layout, target)
    protected_paths = _protected_paths(locations, target, profiles, glossaries, contexts)
    validate_preview_output(
        preview.output_path, input_paths=protected_paths,
        reserved_dirs=(layout.root, config.cache_dir, config.log_dir),
    )

    stage = args.stage if args.stage is not None else RUN_STAGE_ALL
    options = RunOptions(stage=stage)
    for entry in target.entries:
        effective = RunOptions.for_entry(entry) if target.is_manifest else options
        factory = RuntimeConfigFactory(profiles[entry.llm_config_path or locations.llm_path])
        for operation in effective.operations:
            factory.get_stage_config(operation)

    if args.dry_run:
        try:
            probe_progress(layout.root, config.logger, config.file_ops)
        except ProgressError as e:
            config.logger.error(f"{e}. Nothing was processed.")
            return EXIT_USAGE_ERROR
        layout.check_owner(target.path, config.file_ops, config.logger)
        content_rules_by_target = {
            entry.index: profiles[entry.llm_config_path or locations.llm_path].processing
            for entry in target.entries
        }
        validate_target_inputs(
            target, config.file_ops, config.logger, layout=layout, default_stage=stage,
            content_rules_by_target=content_rules_by_target,
        )
        code = run_dry_run(
            config, target, layout, profiles, glossaries, contexts,
            default_options=options, bootstrap_llm=locations.llm_path,
            content_rules_by_target=content_rules_by_target,
            continue_stage=bool(args.continue_stage),
        )
        if code != EXIT_SUCCESS:
            return code
        wants_preview = args.preview_prompts or args.preview_output
        if not args.continue_stage and not wants_preview:
            return code
        factories = {
            path: RuntimeConfigFactory(data) for path, data in profiles.items()
        }
        endpoints = {
            path: ProfileEndpoints(
                translation=data.translation_api,
                verification=data.verification_api,
            )
            for path, data in profiles.items()
        }
        runner = TargetRunner(
            config, target, layout, factories, endpoints, glossaries, contexts,
            default_options=options, preview_prompts=args.preview_prompts,
            preview_only=True, preview=preview,
            continue_stage=bool(args.continue_stage),
        )
        if args.continue_stage:
            code = runner.audit_continue()
            if code != EXIT_SUCCESS:
                return code
        if not wants_preview:
            return code
        return runner.preview()

    factories = {
        path: RuntimeConfigFactory(data) for path, data in profiles.items()
    }
    endpoints = {
        path: ProfileEndpoints(
            translation=data.translation_api,
            verification=data.verification_api,
        )
        for path, data in profiles.items()
    }
    return TargetRunner(
        config, target, layout, factories, endpoints, glossaries, contexts,
        default_options=options,
        preview_prompts=args.preview_prompts,
        preview=preview,
        continue_stage=bool(args.continue_stage),
    ).run()


def _command_run(args: argparse.Namespace, app_dir: str) -> int:
    """
    Run the pipeline on the target of the command line.

    Returns:
        The exit code; the reason of a non-zero code is already logged
        (or printed to stderr when the configuration itself failed to load).
    """
    target_path = os.path.abspath(args.target)

    try:
        preview = _preview_selection_from_args(args)
    except TargetError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_USAGE_ERROR

    # Early contract checks that do not need Config / logs.
    if is_legacy_list_path(target_path):
        print(
            f"Error: {LEGACY_LIST_EXTENSION} manifests are no longer supported "
            f"(target was {target_path}).\n"
            f"  Migration: create a {MANIFEST_EXTENSION} run manifest; each former "
            f"line becomes:\n"
            f"    [[targets]]\n"
            f"    original = \"path/from/line.json\"\n"
            f"  Then: llm-conductor run --target that{MANIFEST_EXTENSION}\n"
            f"  Job options (stage, glossary, llm_config, …) go in the manifest; "
            f"see doc/cli.md.",
            file=sys.stderr,
        )
        return EXIT_USAGE_ERROR

    if is_run_manifest_path(target_path):
        try:
            _reject_job_flags_for_manifest(args)
        except TargetError as e:
            print(f"Error: {e}", file=sys.stderr)
            return EXIT_USAGE_ERROR

    try:
        prepared = _prepare_target(args, app_dir)
    except TargetError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_USAGE_ERROR
    locations, target = prepared.locations, prepared.target
    llm_paths = prepared.llm_paths
    result2target, cache2target = prepared.result2target, prepared.cache2target

    overrides = _run_overrides(
        args, cache2target=cache2target,
        target_dir=os.path.dirname(target_path),
    )

    try:
        profiles = _load_profiles(locations.conductor_path, llm_paths, overrides)
        config = Config.create_from_files(
            locations.conductor_path, locations.llm_path,
            log_to_file=not args.dry_run,
            overrides=overrides, log_name=os.path.basename(args.target),
        )
    except (FileOperationError, ConfigValidationError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    # Ensure bootstrap profile is in the map (same path key).
    if locations.llm_path not in profiles:
        profiles[locations.llm_path] = profiles[llm_paths[0]]

    def save_caches() -> None:
        config.cache_manager.save(OPERATION_TRANSLATION)
        config.cache_manager.save(OPERATION_VERIFICATION)

    _shutdown_manager.clear()
    _shutdown_manager.register_services(config.logger, save_caches)
    _install_interrupt_signals(signal_handler)
    atexit.register(cleanup_on_exit)

    code = EXIT_INTERNAL_ERROR
    try:
        code = _execute_run(
            config, args, locations, target, profiles, result2target, preview,
        )
    except ConfigValidationError as e:
        config.logger.error(str(e))
        code = EXIT_CONFIG_ERROR
    except TargetError as e:
        config.logger.error(f"{e}. Nothing was processed.")
        code = EXIT_USAGE_ERROR
    except RunInterrupted:
        # The pipeline already flushed accepted progress and saved caches
        # unless the stop was forced during finalization.
        config.logger.warning(f"Run interrupted; exiting with code {EXIT_INTERRUPTED}")
        code = EXIT_INTERRUPTED
    except Exception as e:  # noqa: BLE001 - last resort: log the traceback, exit with EXIT_INTERNAL_ERROR
        config.logger.error("=" * 70)
        config.logger.error(f"Unexpected failure: {type(e).__name__}: {e}")
        config.logger.error("Full traceback:", include_traceback=True)
        config.logger.error("=" * 70)
        code = EXIT_INTERNAL_ERROR
    finally:
        _shutdown_manager.register_services(None, None)
        # A non-zero exit can reflect a problem logged below ERROR (e.g. the
        # WARNING of an interrupted run) - the log of such a run is kept too.
        config.close_log_files(always_keep=code != EXIT_SUCCESS)

    return code


def _review_job_flags(args: argparse.Namespace) -> List[str]:
    """Job flags passed to export or import."""
    passed: List[str] = []
    for attr, flag in _REVIEW_JOB_FLAG_ATTRS:
        value = getattr(args, attr, None)
        if attr in ('result2target',):
            if value:
                passed.append(flag)
        elif value is not None:
            passed.append(flag)
    return passed


def _command_review(args: argparse.Namespace, app_dir: str) -> int:
    """
    Export or import the review package of one result root.

    Returns:
        The exit code. A package, identity, or progress error is 2. A held
        work lock is 7. An interrupt before commit is 130.
    """
    dry_run = getattr(args, 'dry_run', False)
    json_stdout = getattr(args, 'json', False)
    preview_output = getattr(args, 'preview_output', None)
    console_stream = sys.stderr if json_stdout else None
    config: Config | None = None
    document: dict | None = None
    error: str | None = None
    code = EXIT_INTERNAL_ERROR
    try:
        if (json_stdout or preview_output is not None) and not dry_run:
            raise TargetError('--json and --preview-output require --dry-run')
        if preview_output == '':
            raise TargetError('--preview-output requires a non-empty path')
        if preview_output is not None:
            preview_output = os.path.abspath(preview_output)
        target_path = os.path.abspath(args.target)
        if is_legacy_list_path(target_path):
            raise TargetError(f"{LEGACY_LIST_EXTENSION} manifests are no longer supported (target was {target_path}).")
        if is_run_manifest_path(target_path) and (passed := _review_job_flags(args)):
            raise TargetError(
                f"Job flags {', '.join(passed)} are not allowed with a "
                f"{MANIFEST_EXTENSION} run manifest (set them in the manifest instead; "
                f"the session flag --verb still applies)"
            )
        _install_interrupt_signals(_raise_review_interrupted)
        prepared = _prepare_target(args, app_dir, console_stream=console_stream)
        locations, target = prepared.locations, prepared.target
        llm_paths = prepared.llm_paths
        overrides = RunOverrides(
            log_level=args.verb,
            cache_enabled=False,
            cache_dir=(os.path.join(target.directory, TARGET_CACHE_DIR_NAME)
                       if prepared.cache2target else None),
        )
        try:
            profiles = _load_profiles(locations.conductor_path, llm_paths, overrides, console_stream=console_stream)
            config = Config.create_from_files(
                locations.conductor_path, locations.llm_path,
                log_to_file=not dry_run, overrides=overrides,
                log_name=os.path.basename(args.target), console_stream=console_stream,
            )
        except FileOperationError as exc:
            raise ConfigValidationError(str(exc)) from exc

        if locations.llm_path not in profiles:
            profiles[locations.llm_path] = profiles[llm_paths[0]]

        config.logger.info("=" * 70)
        config.logger.info(f"LLM-CONDUCTOR {__version__} - REVIEW {args.command.upper()}")
        config.logger.info("=" * 70)
        layout = ResultLayout.for_target(
            target, os.path.dirname(locations.conductor_path), prepared.result2target,
        )
        _reject_overlapping_inputs(layout, target)
        layout.check_owner(target.path, config.file_ops, config.logger)
        package_path = os.path.abspath(args.package)
        glossaries: Dict[Optional[str], GlossarySource] = {}
        contexts: Dict[Optional[str], ContextSource] = {}
        if args.command == 'import':
            glossaries = load_glossaries_for_target(
                target, config.file_ops, config.logger, cli_glossary=args.glossary,
            )
            contexts = load_contexts_for_target(
                target, config.file_ops, config.logger,
                cli_context=args.context,
                program_dir=os.path.dirname(locations.conductor_path),
            )
        protected = _protected_paths(
            locations, target, profiles, glossaries, contexts,
            extra_paths=(args.glossary, args.context),
        )
        reserved_dirs = (layout.root, config.cache_dir, config.log_dir)
        validate_package_path(package_path, input_paths=protected, reserved_dirs=reserved_dirs)
        if args.command == 'export':
            export_work(config, target, layout, package_path, files=frozenset(args.file), stages=frozenset(args.stage))
        else:
            validate_preview_output(preview_output, input_paths=[package_path, *protected], reserved_dirs=reserved_dirs)
            factories = {path: RuntimeConfigFactory(data) for path, data in profiles.items()}
            result = import_work(
                config, target, layout, package_path,
                factories=factories,
                glossaries=glossaries,
                contexts=contexts,
                default_options=RunOptions(stage=RUN_STAGE_ALL),
                bootstrap_llm=locations.llm_path,
                dry_run=dry_run,
                preview_output=preview_output,
            )
            if json_stdout or preview_output is not None:
                document = import_preview_document(result)
                if preview_output is not None:
                    try:
                        config.file_ops.create_directory(os.path.dirname(preview_output))
                        config.file_ops.write_json_atomic(preview_output, document, sync=False, use_timeout=False)
                    except (OSError, FileOperationError) as exc:
                        raise FileOperationError(f'Cannot write import preview {preview_output}: {exc}') from exc
            if not json_stdout:
                report_import(result, dry_run=dry_run, details=args.details)
        code = EXIT_SUCCESS
    except (KeyboardInterrupt, RunInterrupted):
        error = f"Review interrupted; exiting with code {EXIT_INTERRUPTED}"
        code = EXIT_INTERRUPTED
    except LockUnavailableError as e:
        error = f"{e}; exiting - a later command will pick the work up."
        code = EXIT_TARGET_LOCKED
    except ConfigValidationError as e:
        error = str(e) if config is None else f"Runtime configuration is invalid: {e}"
        code = EXIT_CONFIG_ERROR
    except (ReviewError, ProgressError, TargetError, FileOperationError) as e:
        error = str(e)
        code = EXIT_USAGE_ERROR
    except Exception as e:  # noqa: BLE001 - last resort: log the traceback, exit with EXIT_INTERNAL_ERROR
        error = f"Unexpected failure: {type(e).__name__}: {e}"
        if config is not None:
            config.logger.error("Full traceback:", include_traceback=True)
        code = EXIT_INTERNAL_ERROR
    finally:
        if error is not None:
            if config is None:
                print(f"Error: {error}", file=sys.stderr)
            elif code == EXIT_INTERRUPTED:
                config.logger.warning(error)
            else:
                config.logger.error(error)
        if config is not None:
            config.close_log_files(always_keep=code != EXIT_SUCCESS)
    if json_stdout:
        print(json.dumps(document if error is None else {
            'kind': REVIEW_PREVIEW_KIND,
            'schema_version': REVIEW_PREVIEW_SCHEMA_VERSION,
            'status': 'error',
            'error': {'exit_code': code, 'message': error},
        }))
    return code


def _command_publish(args: argparse.Namespace, app_dir: str) -> int:
    """Publish a read-only accepted snapshot without endpoint credentials."""
    logger = ConfigLogger.create(log_to_file=False)
    try:
        if is_run_manifest_path(args.target):
            passed = _passed_job_flags(args)
            if passed:
                raise TargetError(f'Job flags {", ".join(passed)} are not allowed with a TOML run manifest; '
                                  'set them in the manifest instead')
        _install_interrupt_signals(_raise_review_interrupted)
        prepared = _prepare_target(args, app_dir)
        locations, target = prepared.locations, prepared.target
        loader = ConfigFileLoader(logger=logger)
        try:
            profiles = {
                path: loader.load(locations.conductor_path, path,
                                  RunOverrides(log_level=args.verb), require_api_key=False)
                for path in prepared.llm_paths
            }
        except FileOperationError as exc:
            raise ConfigValidationError(str(exc)) from exc
        data = profiles[locations.llm_path]
        logger = ConfigLogger.create(log_level=data.log_level, log_to_file=False)
        file_ops = FileOperations(logger=logger, timeout=data.limits.file_operation_timeout,
                                  large_file_threshold_mb=data.limits.large_file_threshold_mb)
        context = PublicationContext(
            logger, file_ops, data.is_debug_mode, data.validation, data.processing,
            data.limits.max_recursion_depth,
            GlossaryPatternCache(data.glossary_patterns_cache_max_size), RequestIdentity(),
        )
        glossaries = load_glossaries_for_target(target, file_ops, logger, cli_glossary=args.glossary)
        contexts = load_contexts_for_target(
            target, file_ops, logger, cli_context=args.context,
            program_dir=os.path.dirname(locations.conductor_path),
        )
        layout = ResultLayout.for_target(target, os.path.dirname(locations.conductor_path), prepared.result2target)
        jobs = [PublicationJob(
            entry, RunOptions.for_entry(entry) if target.is_manifest else RunOptions(args.stage or RUN_STAGE_ALL),
            RuntimeConfigFactory(profiles[entry.llm_config_path or locations.llm_path]),
            glossaries.get(entry.glossary_path, GlossarySource()).terms,
            tuple(contexts.get(entry.context_path, ContextSource()).rules),
        ) for entry in target.entries]
        publish_work(context, target, layout, jobs,
                     protected_paths=_protected_paths(locations, target, profiles, glossaries, contexts),
                     reserved_dirs=(data.cache_dir, data.log_dir), details=args.details)
        return EXIT_SUCCESS
    except (KeyboardInterrupt, RunInterrupted):
        logger.warning('Publication interrupted; accepted progress is unchanged.')
        return EXIT_INTERRUPTED
    except LockUnavailableError as exc:
        logger.error(str(exc))
        return EXIT_TARGET_LOCKED
    except ConfigValidationError as exc:
        logger.error(str(exc))
        return EXIT_CONFIG_ERROR
    except (ProgressError, ReviewError, TargetError, FileOperationError, OSError) as exc:
        logger.error(str(exc))
        return EXIT_USAGE_ERROR
    except Exception as exc:  # noqa: BLE001 - command boundary reports unexpected errors
        logger.error(f'Unexpected publication failure: {exc}', include_traceback=True)
        return EXIT_INTERNAL_ERROR


def _command_undo(args: argparse.Namespace, app_dir: str) -> int:
    """Resolve storage and restore review state without loading a model profile."""
    logger = ConfigLogger.create(log_to_file=False, log_level=args.verb or 'INFO')
    file_ops = FileOperations(logger=logger)
    try:
        locations = ConfigLocations.resolve(app_dir)
        document = ConfigFileLoader(logger=logger, file_ops=file_ops).read_document(
            locations.conductor_path, 'configuration')
        settings = CONDUCTOR_SCHEMA.resolve(document, locations.conductor_path)
        cache_enabled = settings['cache']['enabled'] and not args.no_cache
    except (FileOperationError, ConfigValidationError) as exc:
        logger.error(str(exc))
        return EXIT_CONFIG_ERROR
    try:
        path = os.path.abspath(args.target)
        if is_legacy_list_path(path):
            raise TargetError(f'{LEGACY_LIST_EXTENSION} manifests are no longer supported')
        if is_run_manifest_path(path):
            if args.result2target:
                raise TargetError('--result2target is allowed only with JSON targets')
            target = TargetResolver(file_ops, logger,
                                    conductor_dir=os.path.dirname(locations.conductor_path)).resolve(path)
            result2target = bool(target.settings and target.settings.result2target)
        else:
            target = RunTarget(path, (TargetEntry(path, os.path.basename(path)),))
            result2target = args.result2target
        layout = ResultLayout.for_target(target, os.path.dirname(locations.conductor_path), result2target)
        _install_interrupt_signals(_raise_review_interrupted)
        undo_work(target, layout, file_ops, logger, dry_run=args.dry_run,
                  details=args.details, cache_enabled=cache_enabled)
        return EXIT_SUCCESS
    except (KeyboardInterrupt, RunInterrupted):
        logger.warning('Undo interrupted; a committed restoration and pending cleanup are preserved.')
        return EXIT_INTERRUPTED
    except LockUnavailableError as exc:
        logger.error(str(exc))
        return EXIT_TARGET_LOCKED
    except (ReviewError, ProgressError, TargetError, FileOperationError) as exc:
        logger.error(str(exc))
        return EXIT_USAGE_ERROR


def _dispatch(argv=None) -> int:
    """Parse the command line and run the subcommand; returns the exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return EXIT_USAGE_ERROR

    app_dir = resolve_app_dir(__file__)

    if args.command == 'migrate':
        return _command_migrate(args, app_dir)

    if args.command == 'init':
        locations = ConfigLocations.resolve(app_dir, None)
        return _command_init(locations)
    if args.command == 'check':
        locations = ConfigLocations.resolve(app_dir, getattr(args, 'llm_config', None))
        return _command_check(locations)
    if args.command in ('export', 'import'):
        return _command_review(args, app_dir)
    if args.command == 'publish':
        return _command_publish(args, app_dir)
    if args.command == 'undo-import':
        return _command_undo(args, app_dir)
    return _command_run(args, app_dir)


def _native_read_services(timeout: int, threshold_mib: int, log_level: str
                          ) -> Tuple[ConfigFileLoader, FileOperations, ConfigLogger]:
    """Compose console-only services for native read-only preparation."""
    logger = ConfigLogger.create(log_to_file=False, log_level=log_level, console_stream=sys.stderr)
    ops = FileOperations(logger=logger, timeout=timeout, large_file_threshold_mb=threshold_mib)
    return ConfigFileLoader(logger=logger, file_ops=ops), ops, logger


def _dispatch_native(argv: Sequence[str], check_prompt: PromptReadinessProtocol | None = None, *,
                     identity: NativeRequestKeyProtocol | None = None,
                     work_migration: WorkMigrationProtocol | None = None) -> int:
    """Compose native CLI preparation with its production prompt checker."""
    args = parse_native_args(argv)
    reader, file_ops, logger = _native_read_services(DEFAULT_FILE_OPERATION_TIMEOUT, DEFAULT_LARGE_FILE_THRESHOLD_MB,
                                                     DEFAULT_LOG_LEVEL)
    previous = {}
    stopped = False

    def interrupt(signum, _frame) -> None:
        nonlocal stopped
        if stopped:
            raise RunInterrupted(signal.Signals(signum).name, forced=True)
        stopped = True

    def checkpoint() -> None:
        if stopped:
            raise RunInterrupted('SIGINT')

    if args.command == 'migrate' and threading.current_thread() is threading.main_thread():
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        _install_interrupt_signals(interrupt)
    try:
        return dispatch_native(args, resolve_app_dir(__file__), reader=reader,
                               template_writer=file_ops, services_factory=_native_read_services, check_prompt=check_prompt,
                               identity=native_request_key if identity is None else identity,
                               migration_io=file_ops, logger=logger, checkpoint=checkpoint, work_migration=work_migration)
    finally:
        for sig, handler in previous.items():
            if handler is not None:
                signal.signal(sig, handler)


def main() -> None:
    """The single exit point of the process."""
    try:
        code = _dispatch()
    except RunInterrupted:
        code = EXIT_INTERRUPTED
    sys.exit(code)


if __name__ == "__main__":
    main()
