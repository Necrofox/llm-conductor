"""Select released documents by committed migration bindings, never by file discovery."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from llm_conductor.constants import MIGRATION_PHASE_COMMITTED
from llm_conductor.core.input_snapshot import read_input_snapshot
from llm_conductor.core.migration_archive import resolve_source
from llm_conductor.core.migration_journal import TERMINAL, journals
from llm_conductor.core.native_migration_types import (
    ArchiveRef,
    Document,
    ManifestResources,
    ProfileProjection,
)
from llm_conductor.exceptions import FileOperationError, ProgressError, TargetError
from llm_conductor.interfaces import EvidenceReaderProtocol


@dataclass(frozen=True)
class RetainedDocument:
    """Verified released bytes and their exact archive identity."""

    path: str
    version: str
    reference: ArchiveRef
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class _Binding:
    original: str
    version: str
    reference: ArchiveRef
    target_digest: str
    dependencies: tuple[ArchiveRef, ...]
    origin_kind: str | None
    action: str


class SourceHistory:
    """Index committed configuration effects for one read-only planning pass."""

    def __init__(self, base: str, io: EvidenceReaderProtocol):
        self._base = base
        self._io = io
        self._links: dict[tuple[str, str], set[_Binding]] = {}
        self._documents: dict[ArchiveRef, RetainedDocument] = {}
        self._resources: dict[ArchiveRef, tuple[ManifestResources, ...]] = {}
        self._projections: dict[str, set[tuple[ProfileProjection, tuple[ArchiveRef, ...]]]] = {}
        for path, journal in journals(base, io):
            if journal['state'] not in TERMINAL:
                raise ProgressError(f'Migration recovery required before source selection: {path}')
            if 'schema_version' in journal and journal['state'] == MIGRATION_PHASE_COMMITTED:
                self._index(journal)

    def _index(self, journal: Document) -> None:
        effects = {item['new_path'] or item['old_path']: item for item in journal['artifacts']}
        for path, effect in effects.items():
            if 'projection' in effect:
                entry = ProfileProjection(**effect['projection'])
                dependencies = tuple(ArchiveRef(**ref) for ref in effect['dependencies'])
                self._projections.setdefault(os.path.normcase(path), set()).add((entry, dependencies))
        for link in journal['source_bindings']:
            kind = link['artifact_kind']
            if kind not in ('conductor', 'profile', 'context', 'manifest') or link['owner_digest'] is not None:
                continue
            target = link['target_path']
            origin = effects.get(link['original_path'])
            role = None
            if origin and origin['before_digest'] == link['source_digest']:
                role = origin['artifact_kind']
            binding = _Binding(link['original_path'], link['source_version'], ArchiveRef(**link['source_ref']),
                               link['target_digest'], tuple(ArchiveRef(**ref) for ref in link['dependencies']),
                               role, effects[target]['action'])
            self._links.setdefault((kind, os.path.normcase(target)), set()).add(binding)
            if kind == 'manifest' and binding.original == target:
                self._resources[binding.reference] = tuple(
                    ManifestResources(**row) for row in effects[target].get('manifest_resources', ()))

    def resources(self, manifest: RetainedDocument) -> tuple[ManifestResources, ...]:
        """Return the original selections without consulting current fallback files."""
        return self._resources[manifest.reference]

    def projection(self, path: str) -> ProfileProjection | None:
        """Reject competing projections instead of choosing the most recent operation."""
        entries = self._projections.get(os.path.normcase(path))
        if not entries:
            return None
        if len(entries) != 1:
            raise ProgressError(f'Ambiguous retained projection: {path}')
        return next(iter(entries))[0]

    def _read(self, link: _Binding) -> RetainedDocument:
        ref = link.reference
        if ref not in self._documents:
            try:
                path = resolve_source(self._base, ref, self._io)
                assert path is not None
                snapshot = read_input_snapshot(path, self._io)
                if snapshot.stamp.digest != ref.digest:
                    raise ProgressError('Retained bytes changed during selection.')
            except (FileOperationError, OSError, ProgressError, TargetError, RecursionError):
                raise ProgressError(f'Invalid or unavailable retained source: {link.original}') from None
            self._documents[ref] = RetainedDocument(link.original, link.version, ref, snapshot.data)
        return self._documents[ref]

    def has_binding(self, kind: str, path: str) -> bool:
        """Distinguish a native selection from one requiring archived evidence."""
        return (kind, os.path.normcase(path)) in self._links

    def document(self, kind: str, path: str) -> RetainedDocument:
        """Require one exact in-place source for a conductor, manifest or context."""
        links = self._links.get((kind, os.path.normcase(path)), set())
        if len(links) != 1:
            raise ProgressError(f'Missing or ambiguous retained {kind} binding: {path}')
        link, = links
        if (link.origin_kind != kind or os.path.normcase(link.original) != os.path.normcase(path)
                or link.action != 'replace'):
            raise ProgressError(f'Incompatible retained {kind} binding: {path}')
        return self._read(link)

    def _profile_origin(self, path: str, projection: ProfileProjection) -> tuple[str, set[ArchiveRef]]:
        """Trace copies to the released binding, keeping only proofs shared by every hop."""
        common: set[ArchiveRef] | None = None
        seen: set[str] = set()
        while True:
            key = os.path.normcase(path)
            if key in seen or self.has_binding('profile', path):
                raise ProgressError(f'Conflicting retained profile origins: {path}')
            seen.add(key)
            current, refs = next(iter(self._projections[key]))
            common = set(refs) if common is None else common.intersection(refs)
            assert current.primary is not None
            path = current.primary
            parent = self.projection(path)
            if parent is None:
                return path, common
            if (parent.prepared_owner or parent.branch != projection.branch
                    or parent.ordinary_digest != projection.ordinary_digest):
                raise ProgressError(f'Incompatible retained profile projection: {path}')

    def profile(self, path: str, conductor: RetainedDocument) -> tuple[RetainedDocument, str]:
        """Require the model and prove which conductor contributed its validation policy.

        Returns:
            Original model document and the ordinary projection digest.
            The current profile may have changed independently.
        """
        projection = self.projection(path)
        primary = path
        refs: set[ArchiveRef] = set()
        if projection and projection.primary:
            primary, refs = self._profile_origin(path, projection)
        links = self._links.get(('profile', os.path.normcase(primary)), set())
        models = [link for link in links if link.origin_kind == 'profile' and link.action != 'archive']
        if len(models) != 1:
            raise ProgressError(f'Missing or ambiguous retained profile binding: {path}')
        model, = models
        # The first conversion binds both sources in one operation. A later
        # profile can only reference the earlier conductor as a dependency.
        direct = {link.reference for link in links if link.origin_kind == 'conductor'}
        if (model.version != conductor.version or len(links) != 1 + len(direct)
                or any(link.reference.operation_id != model.reference.operation_id for link in links)
                or (direct and direct != {conductor.reference})
                or (not direct and conductor.reference not in model.dependencies)):
            raise ProgressError(f'Unproved conductor contribution to profile: {path}')
        if projection:
            if projection.primary and (not {conductor.reference, model.reference}.issubset(refs)
                                       or projection.ordinary_digest != model.target_digest):
                raise ProgressError(f'Unproved local profile origin: {path}')
            return self._read(model), projection.ordinary_digest
        return self._read(model), model.target_digest

    def original_model(self, path: str) -> RetainedDocument | None:
        """Identify a previously retained profile by its exact original path."""
        matches = {link.reference: link for (kind, _), links in self._links.items() if kind == 'profile'
                   for link in links if link.origin_kind == 'profile'
                   and os.path.normcase(link.original) == os.path.normcase(path)}
        if len(matches) > 1:
            raise ProgressError(f'Ambiguous retained profile source: {path}')
        return self._read(next(iter(matches.values()))) if matches else None
