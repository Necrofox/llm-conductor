# -*- coding: utf-8 -*-
"""Unit tests for stage-local resume helpers (llm_conductor/core/resume.py)."""
import json

import pytest

from llm_conductor.core.resume import (
    build_run_fingerprint,
    describe_resume_fingerprint_mismatch,
    overlay_resume_values,
    resolve_resume_value,
    source_fingerprint,
    stage_mode,
)


def test_overlay_resume_values_sets_report_key_paths():
    source = {"ui": {"title": "Hello", "other": "x"}, "items": ["a", "b"]}
    key = '["ui","title"]'
    out = overlay_resume_values(source, {key: "RU(Hello)"})
    assert out["ui"]["title"] == "RU(Hello)"
    assert out["ui"]["other"] == "x"
    assert source["ui"]["title"] == "Hello"


@pytest.mark.parametrize("candidate,imports,expected", [
    ("local", {"key": "canonical"}, "canonical"),
    (None, {"key": "canonical"}, "canonical"),
    ("local", {"other": "canonical"}, "local"),
    (None, {"other": "canonical"}, None),
    ("local", {"key": ""}, ""),
    ("", {}, ""),
])
def test_resume_resolution_uses_only_full_keys_and_preserves_empty_answers(candidate, imports, expected):
    assert resolve_resume_value("key", candidate, imports) == expected


def test_overlay_handles_lists_literal_keys_and_root_strings():
    source = {'flat.key': ['a', {'title': 'b'}]}
    assert overlay_resume_values(source, {'["flat.key",1,"title"]': 'translated'}) == {
        'flat.key': ['a', {'title': 'translated'}],
    }
    assert overlay_resume_values('source', {'[]': 'translated'}) == 'translated'


@pytest.mark.parametrize('path', ['not json', '{}', '[]', '[true]', '[2]', '["missing"]', '[0,"x"]'])
def test_overlay_ignores_invalid_or_incompatible_paths(path):
    assert overlay_resume_values(['source'], {path: 'bad'}) == ['source']


def test_source_fingerprint_changes_with_leaf_text():
    a = source_fingerprint({"t": "one"})
    b = source_fingerprint({"t": "two"})
    assert a != b


@pytest.mark.parametrize(('field', 'changed'), [
    ('operation_type', 'verification'), ('model', 'other'),
    ('system_prompt', 'new system'), ('prompt_template', 'new prompt'),
    ('mode', 'strict'), ('sampling_identity', '{"temperature": 1}'),
    ('api_url', 'http://other'), ('allowed_scripts', ('cyrillic',)),
    ('content_identity', ('changed', 'b')), ('source_digest', 'changed'),
])
def test_run_fingerprint_changes_with_generation_or_source_identity(field, changed):
    common = {
        "operation_type": "translation",
        "model": "m",
        "system_prompt": "",
        "prompt_template": "Translate: ",
        "mode": "style",
        "sampling_identity": "{}",
        "api_url": "http://x",
        "allowed_scripts": (),
        "content_identity": ("a", "b"),
        "source_digest": "abc",
    }
    one = build_run_fingerprint(**common)
    two = build_run_fingerprint(**{**common, field: changed})
    assert one != two


def test_stage_mode_uses_style_when_the_config_omits_mode():
    assert stage_mode({}) == "style"
    assert stage_mode({"mode": "strict"}) == "strict"


@pytest.mark.parametrize(("label", "key"), [
    ("source", "source"),
    ("model-endpoint", "model"),
    ("model-endpoint", "api_url"),
    ("sampling", "sampling"),
    ("content", "content_rules"),
    ("content", "allowed_scripts"),
])
def test_fingerprint_mismatch_names_the_component_group(label, key):
    assert describe_resume_fingerprint_mismatch(
        json.dumps({key: "old"}), {key: "new"},
    ) == f"changed: {label} ({key})"


def test_fingerprint_mismatch_names_a_changed_prompt_component():
    current = {'system_prompt': 'same', 'prompt_template': 'new', 'source': 'same'}
    stored = {'system_prompt': 'same', 'prompt_template': 'old', 'source': 'same'}
    assert describe_resume_fingerprint_mismatch(json.dumps(stored), current) == (
        'changed: prompt (prompt_template)'
    )


def test_fingerprint_mismatch_names_mode_when_only_mode_changed():
    current = {'mode': 'strict', 'operation': 'translation'}
    stored = {'mode': 'style', 'operation': 'translation'}
    assert describe_resume_fingerprint_mismatch(json.dumps(stored), current) == (
        'changed: mode (mode)'
    )


@pytest.mark.parametrize('stored', [None, '', '{}', '{"mode": "same"}'])
def test_fingerprint_mismatch_does_not_guess_a_cause(stored):
    current = {'mode': 'same', 'prompt_template': 'new'}
    assert describe_resume_fingerprint_mismatch(stored, current) == (
        'precise cause is unavailable'
    )
