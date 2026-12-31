"""Internal offline migration command. Only the coordinator publishes files."""
from __future__ import annotations

import argparse
import os
import sys

from llm_conductor.cli.locations import NativeConfigLocations
from llm_conductor.cli.migration_jobs import batch_versions, plan_job
from llm_conductor.cli.migration_plan import plan_configuration
from llm_conductor.cli.migration_work import (
    WorkJob,
    bind_work,
    combine_configuration,
    combine_work,
)
from llm_conductor.cli.native_jobs import JobOptions
from llm_conductor.constants import (
    EXIT_CONFIG_ERROR,
    EXIT_INTERNAL_ERROR,
    EXIT_USAGE_ERROR,
    MANIFEST_EXTENSION,
    MIGRATION_DIRECTORY,
    MIGRATION_PHASE_COMMITTED,
    MIGRATION_PHASE_RESTORED,
)
from llm_conductor.core.environment import EnvironmentSnapshot
from llm_conductor.core.migration_journal import EvidenceError
from llm_conductor.core.migration_recovery import problem, recover
from llm_conductor.core.native_migration import apply
from llm_conductor.core.native_migration_types import (
    Checkpoint,
    MigrationResult,
    VerifiedMigrationPlan,
)
from llm_conductor.core.paths import canonical_path
from llm_conductor.exceptions import (
    ConfigValidationError,
    FileOperationError,
    LockUnavailableError,
    ProgressError,
    RunInterrupted,
    TargetError,
)
from llm_conductor.interfaces import (
    Logger,
    ProtectedFileProtocol,
    WorkMigrationProtocol,
)


def _selection(args: argparse.Namespace, options: JobOptions) -> None:
    if not args.job:
        for flag in ('glossary', 'work_dir', 'cache_dir'):
            if getattr(options, flag) is not None:
                raise TargetError(f'--{flag.replace("_", "-")} requires --job.')
        return
    conflicts = options.manifest_conflicts()
    seen = set()
    for path in args.job:
        if conflicts and os.path.splitext(path)[1].lower() == MANIFEST_EXTENSION:
            raise TargetError(f'Job flags belong in the manifest: {", ".join(conflicts)}')
        key = canonical_path(path)
        if key in seen:
            raise TargetError(f'Duplicate job: {path}')
        seen.add(key)


def _outcome(result: MigrationResult, dry_run: bool) -> str:
    if result.recovered:
        return 'original files restored'
    if result.problems:
        if result.journals:
            journal = result.journals[-1]
            if journal.get('commit_receipt', {}).get('commit') == 'unknown':
                return 'commit unknown'
            if journal['state'] == MIGRATION_PHASE_COMMITTED:
                return 'committed with a finalization error'
            if journal['state'] == MIGRATION_PHASE_RESTORED:
                return 'restored after failure'
            return 'recovery required'
        return 'stopped' if result.stopped else 'refused'
    if dry_run:
        return 'dry-run'
    return 'committed' if result.journals else 'no changes required'


def _report(result: MigrationResult, plan: VerifiedMigrationPlan | None,
            jobs: tuple[WorkJob, ...], dry_run: bool) -> int:
    outcome = _outcome(result, dry_run)
    lines = [f'Migration: {outcome}']
    if plan is not None:
        if not jobs:
            lines.append('Configuration only, accumulated work not checked.')
        for request in jobs:
            job = request.selection.job
            cache = job.layout.cache_dir if job.conductor.cache_enabled else 'disabled'
            lines.extend((f'Job: {job.path}', f'Work: {job.layout.work_dir}', f'Cache: {cache}'))
        label = 'Planned' if dry_run or result.problems else 'Confirmed'
        for item in plan.files:
            lines.append(f'{label} {item.action} {item.artifact_kind}: {item.target.path}')
        lines.extend(f'Input: {proof.path}' for proof in plan.inputs if proof.destination)
        links = dict.fromkeys(ref for item in plan.files for ref in item.references)
        lines.extend(f'Prior source: {link.operation_id}/{link.archive_id}' for link in links)
        if links or any(item.action != 'unchanged' for item in plan.files):
            lines.append(f'Recovery and late migration archive: {os.path.join(plan.base, MIGRATION_DIRECTORY)}')
    lines.extend(f'Migration path: {path}' for path in dict.fromkeys(result.paths))
    if not result.problems:
        lines.extend(f'New private file: {path}' for path in result.private_paths)
    if result.journals or result.private_paths:
        print('Protected files can contain credentials and input text. Keep the journal and archive for recovery '
              'and late migration. Manage account access and cleanup manually.', file=sys.stderr)
    for notice in result.notices:
        print(notice, file=sys.stderr)
    for _, message in result.problems:
        print(f'Error: {message}', file=sys.stderr)
    print('\n'.join(lines))
    return result.code


def migrate(args: argparse.Namespace, app_dir: str, options: JobOptions, io: ProtectedFileProtocol,
            logger: Logger, checkpoint: Checkpoint, work: WorkMigrationProtocol | None) -> int:
    """Recover first, plan the entire selection offline and report one confirmed outcome.

    Args:
        args: Parsed native migration command and global configuration override.
        app_dir: Default configuration directory.
        options: Invocation-relative resource overrides and cache policy.
        io: Protected coordinator and snapshot operations.
        logger: Console-only reader diagnostics.
        checkpoint: Cooperative interruption boundary.
        work: Optional all-jobs verifier. Absence permits configuration only.

    Returns:
        Highest-priority exit code from planning, installation or recovery.
    """
    env = EnvironmentSnapshot()
    result = MigrationResult()
    plan = None
    jobs: tuple[WorkJob, ...] = ()
    try:
        locations = NativeConfigLocations.resolve(app_dir, args.config, None, env)
        recovery = recover(os.path.dirname(locations.conductor_path), io, dry_run=args.dry_run, checkpoint=checkpoint)
        if recovery.problems:
            return _report(recovery, None, (), args.dry_run)
        checkpoint()
        _selection(args, options)
        if args.job:
            batch = []
            evidence = batch_versions(args.job, locations.conductor_path, options, args.source_version, io, logger)
            for path in args.job:
                selected = plan_job(app_dir, path, io, logger, config=locations.conductor_path, options=options,
                                    source_version=evidence.versions[path], environ=env)
                batch.append(bind_work(selected, io, logger, env))
                checkpoint()
            jobs = tuple(batch)
            plan = combine_configuration(jobs)
            evidence.verify(plan)
            if work is None:
                preview = apply(plan, io, dry_run=True, checkpoint=checkpoint)
                if not preview.problems:
                    message = ('Work migration is unavailable. Accumulated work and cache compatibility '
                               'were not checked. No files were installed.')
                    preview.problems.append((EXIT_USAGE_ERROR, message))
                return _report(preview, plan, jobs, args.dry_run)
            try:
                reply = work.plan(jobs)
            except (FileOperationError, LockUnavailableError, OSError):
                raise
            except Exception:  # noqa: BLE001 - provider exceptions may include confidential values
                result.problems.append((EXIT_INTERNAL_ERROR, 'Internal work migration failure.'))
                return _report(result, plan, jobs, args.dry_run)
            try:
                plan = combine_work(plan, jobs, reply, io, env)
            except (TypeError, AttributeError, LookupError, ValueError, AssertionError):
                result.problems.append((EXIT_INTERNAL_ERROR, 'Invalid work migration response.'))
                return _report(result, plan, jobs, args.dry_run)
        else:
            plan = plan_configuration(app_dir, io, config=locations.conductor_path, profile=options.profile,
                                      context=options.context, source_version=args.source_version, environ=env)
        checkpoint()
        result = apply(plan, io, dry_run=args.dry_run, checkpoint=checkpoint)
    except ConfigValidationError as exc:
        result.problems.append((EXIT_CONFIG_ERROR, str(exc)))
    except (EvidenceError, RunInterrupted, LockUnavailableError, FileOperationError, OSError) as exc:
        problem(result, exc)
    except (ProgressError, TargetError) as exc:
        result.problems.append((EXIT_USAGE_ERROR, str(exc)))
    return _report(result, plan, jobs, args.dry_run)
