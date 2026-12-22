"""Format the actual native request and its attribution for explicit preview sinks."""
from __future__ import annotations

import json
from typing import Any

from llm_conductor.constants import (
    NATIVE_PREVIEW_KIND,
    NATIVE_REFINE_PRELIMINARY_NOTE,
    NATIVE_SCHEMA_VERSION,
)
from llm_conductor.core.request_prefixes import valid_digest
from llm_conductor.exceptions import ProgressError
from llm_conductor.l10n.native_request import NativeLeafRequest
from llm_conductor.l10n.preview import hint_preview_fields


def preview_fields(request: NativeLeafRequest, *, preliminary: bool) -> dict[str, Any]:
    """Project the same request data for the human and machine previews."""
    context = []
    for hint in request.hints:
        fields = hint_preview_fields(hint)
        fields.setdefault('parent', None)
        context.append(fields)
    return {'relative_path': request.relative_path, 'key_path': list(request.key_path.segments),
            'stage': request.stage, 'protocol': request.protocol, 'context': context, 'payload': request.payload,
            'preliminary': preliminary, 'note': NATIVE_REFINE_PRELIMINARY_NOTE if preliminary else ''}


def native_preview_record(request: NativeLeafRequest, run_id: str, *, preliminary: bool,
                          request_key: str | None) -> dict[str, Any]:
    """Construct one v10 machine record only when the appropriate identity is known."""
    if preliminary and request_key is not None or not preliminary and not valid_digest(request_key):
        raise ProgressError('A nonpreliminary request preview requires its full native request identity.')
    return {'kind': NATIVE_PREVIEW_KIND, 'schema_version': NATIVE_SCHEMA_VERSION, 'run_id': run_id,
            **preview_fields(request, preliminary=preliminary), 'request_key': request_key}


def format_native_preview(request: NativeLeafRequest, *, preliminary: bool) -> str:
    """Show the actual body with typed address and selected context provenance."""
    fields = preview_fields(request, preliminary=preliminary)
    address = json.dumps(fields['key_path'], ensure_ascii=False, separators=(',', ':'))
    lines = [f'--- {request.stage}: {request.relative_path} {address} ---',
             f'relative_path: {request.relative_path}', f'key_path: {address}', f'stage: {request.stage}',
             f'protocol: {request.protocol}', 'context:']
    for hint in fields['context']:
        parent = json.dumps(hint['parent'], ensure_ascii=False, separators=(',', ':'))
        lines.append(f"  {hint['slot']} [{hint['origin']} {hint['rule']}, parent {parent}]: {hint['text']}")
    if fields['note']:
        lines.append(f"note: {fields['note']}")
    lines.append(json.dumps(request.payload, ensure_ascii=False, indent=2))
    return '\n'.join(lines)
