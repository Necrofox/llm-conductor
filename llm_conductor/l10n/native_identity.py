"""Effective stage and request fingerprints for prepared native requests."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from llm_conductor.constants import (
    NATIVE_INPUT_DOMAIN,
    NATIVE_OUTPUT_DOMAIN,
    NATIVE_PROTOCOL_OLLAMA,
    NATIVE_REQUEST_DOMAIN,
    NATIVE_SOURCE_DOMAIN,
    NATIVE_STAGE_DOMAIN,
)
from llm_conductor.core.api_client import create_api_client
from llm_conductor.core.native_identity import domain_digest, valid_digest
from llm_conductor.interfaces import ContentRulesProtocol, NativeRequestStageProtocol
from llm_conductor.l10n.native_prompt import CompiledPrompt
from llm_conductor.l10n.native_request import NativeLeafRequest, content_digest


@dataclass(frozen=True)
class Fingerprint:
    """Full identity and independently hashed components for safe diagnostics."""

    digest: str
    components: Mapping[str, str]


def source_digest(tree: Any) -> str:
    """Hash a parsed original or frozen draft tree."""
    return domain_digest(NATIVE_SOURCE_DOMAIN, tree)


def input_digest(text: str) -> str:
    """Hash the full unmasked stage input, including boundary whitespace."""
    return domain_digest(NATIVE_INPUT_DOMAIN, text)


def output_digest(text: str) -> str:
    """Hash the full restored output, including boundary whitespace."""
    return domain_digest(NATIVE_OUTPUT_DOMAIN, text)


def _material(request: NativeLeafRequest) -> dict[str, Any]:
    body = request.payload
    if request.protocol == NATIVE_PROTOCOL_OLLAMA:
        body.pop('keep_alive', None)
    return {'stage': request.stage, 'protocol': request.protocol, 'endpoint': request.endpoint,
            'payload': body, 'input_text': request.input_text, 'content_digest': request.content_digest}


def native_request_key(request: NativeLeafRequest) -> str:
    """Return the full key of the prepared wire request without modifying it."""
    return domain_digest(NATIVE_REQUEST_DOMAIN, _material(request))


def _settings(protocol: str, body: dict[str, Any]) -> dict[str, Any]:
    messages = body['messages']
    sampling = (body['options'] if protocol == NATIVE_PROTOCOL_OLLAMA else
                {k: v for k, v in body.items() if k not in ('model', 'messages', 'stream')})
    return {'model': body['model'], 'system': messages[0]['content'] if messages[0]['role'] == 'system' else None,
            'sampling': sampling}


def _components(domain: str, values: dict[str, Any]) -> Mapping[str, str]:
    return MappingProxyType({k: domain_digest(f'{domain}_component', [k, v]) for k, v in values.items()})


def request_fingerprint(request: NativeLeafRequest) -> Fingerprint:
    """Diagnose generation differences without exposing raw request data."""
    material = _material(request)
    body = material['payload']
    fields = dict(protocol=request.protocol, endpoint=request.endpoint, input_text=request.input_text,
                  content=material['content_digest'], prompt=body['messages'][-1]['content'],
                  **_settings(request.protocol, body))
    return Fingerprint(domain_digest(NATIVE_REQUEST_DOMAIN, material), _components(NATIVE_REQUEST_DOMAIN, fields))


def stage_fingerprint(stage: NativeRequestStageProtocol, template: CompiledPrompt,
                      rules: ContentRulesProtocol, source: str) -> Fingerprint:
    """Project the stage before rendering individual leaves, even for an empty tree."""
    if not valid_digest(source) or (stage.name, stage.system, stage.user) != (
            template.stage, template.authored_system, template.authored_user):
        raise ValueError('Invalid stage source or mismatched compiled prompt.')
    api = stage.api
    body = create_api_client(api.protocol).build_request_payload(
        api.model, stage.user, template.system, stage.transport_sampling())
    fields = dict(stage=stage.name, protocol=api.protocol, endpoint=api.endpoint, prompt=stage.user,
                  content_digest=content_digest(rules), source_digest=source, **_settings(api.protocol, body))
    return Fingerprint(domain_digest(NATIVE_STAGE_DOMAIN, fields), _components(NATIVE_STAGE_DOMAIN, fields))
