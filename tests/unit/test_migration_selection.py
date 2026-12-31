"""Independent invariants for released selection, projection and composite access."""
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from llm_conductor.core.access import Destination, ParentStamp, platform
from llm_conductor.core.migration_archive import intended_access
from llm_conductor.core.migration_journal import EvidenceError
from llm_conductor.core.native_migration_types import FileProof, PlannedFile
from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.migration_config import project_configuration, released_version
from llm_conductor.migration_context import convert_context
from llm_conductor.migration_legacy import convert_legacy_conductor
from llm_conductor.migration_prompt import PromptStatus, compile_released_prompt
from llm_conductor.schema import NATIVE_CONDUCTOR_SCHEMA, PROFILE_SCHEMA
from llm_conductor.source_contracts.schema_115 import CONDUCTOR_SCHEMA, LLM_SCHEMA


def test_projection_counts_and_policy_transfer():
    def count(schema):
        return sum(len(section.settings) for section in schema.sections)

    assert count(CONDUCTOR_SCHEMA) + count(LLM_SCHEMA) == 99
    assert count(NATIVE_CONDUCTOR_SCHEMA) == count(CONDUCTOR_SCHEMA) - 6 + 1
    assert count(PROFILE_SCHEMA) == count(LLM_SCHEMA) + 6 + 2 + 1
    settings = {'validation': {'enabled': False, 'max_length_slack': 71}}
    projection = project_configuration(settings, {}, str(Path.cwd() / 'conductor.toml'), {})
    assert 'validation' not in projection.conductor
    policy = projection.profile['validation']
    assert policy['enabled'] is False
    assert policy['length']['extra_chars'] == 71
    assert policy['length']['enabled'] is policy['scripts']['enabled'] is True


def test_one_release_must_cover_all_models_including_explicit_false():
    legacy = {'translation': {'prompts': {'strict': 'Strict'}}}
    single = {'translation': {'prompts': {'user': 'Single'}}}
    with pytest.raises(ConfigValidationError, match='Ambiguous'):
        released_version({}, {}, None)
    assert released_version({}, {}, None, legacy_manifest=True) == '1.1.4'
    for version, model in [('1.1.4', legacy), ('1.1.5', single)]:
        assert released_version({}, {}, None, additional=(model,)) == version
        assert released_version({}, model, None, additional=({},)) == version
    with pytest.raises(ConfigValidationError, match='Incompatible'):
        released_version({}, legacy, None, additional=(single,))


@pytest.mark.parametrize(('source', 'period'), [({}, 30), ({'interval_sec': 0}, 0), ({'interval_sec': 19}, 19)])
def test_old_timer_is_expanded_before_deleting_the_leaf_trigger(source, period):
    result = convert_legacy_conductor({'heartbeat': {**source, 'interval': 0}})
    assert result['heartbeat']['interval_sec'] == period
    assert 'interval' not in result['heartbeat']


def test_context_projection_keeps_root_index_and_string_key_distinct():
    paths = [('[]', []), ('["a.b", 0]', ['a.b', 0]), ('["a.b", "0"]', ['a.b', '0'])]
    source = {'leaves': [{'path': path, 'slot': 'tone', 'text': ' active '} for path, _ in paths]}
    native = tomllib.loads(convert_context(source, 'context.toml').decode())
    assert [row['key_path'] for row in native['overrides']] == [expected for _, expected in paths]
    assert all(row['text'] == 'active' for row in native['overrides'])
    assert native['inherited_prefix'] == '(inherited from parent) '


def test_only_the_last_authored_anchor_accepts_data():
    result = compile_released_prompt('transform', '', '{TEXT}{GLOSSARY}then{GLOSSARY}')
    assert result.status == PromptStatus.ORDINARY
    assert result.user.startswith('{{TEXT}}then{#CONTEXT}')
    assert result.user.count('{#GLOSSARY}') == 1
    assert result.user.endswith('{TEXT}')
    moving = compile_released_prompt('refine', '', 'Do your best.')
    assert moving.status == PromptStatus.NEEDS_JOB
    with pytest.raises(ConfigValidationError, match='--job'):
        moving.require_configuration()


@pytest.mark.parametrize('reverse', [False, True])
def test_private_source_cannot_be_lost_by_grouping_shared_contributors(monkeypatch, reverse):
    root = Path.cwd()
    monkeypatch.setattr(platform, 'private', lambda access: access['private'])
    parent = ParentStamp(str(root), (1, 1), {})
    shared = FileProof(str(root / 'model.toml'), Destination((1, 2, 0, 0), {'private': False}), 'a', parent)
    private = FileProof(str(root / 'conductor.toml'), Destination((1, 3, 0, 0), {'private': True}), 'b', parent)
    sources = (private, shared) if reverse else (shared, private)
    item = PlannedFile(shared, 'profile', 'replace', b'new', sources=sources, source_version='1.1.5')
    assert item.retained_sources == sources
    with pytest.raises(EvidenceError):
        intended_access(item)
    assert intended_access(replace(item, sources=(shared,))) == {'private': False}
    fresh = FileProof(str(root / 'new.toml'), None, None, parent)
    assert intended_access(replace(item, target=fresh, action='create')) is None
