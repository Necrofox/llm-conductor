"""Request recovery must agree across review and cache population."""
from dataclasses import replace

import pytest

from llm_conductor.cli.targets import ResultLayout, RunTarget, TargetEntry
from llm_conductor.cli.work_inputs import WorkInputs, stored_segments
from llm_conductor.core.io import FileOperations
from llm_conductor.core.progress_types import WorkLeaf
from llm_conductor.core.resume import leaf_input_digest
from llm_conductor.exceptions import ReviewError
from tests.support import RecordingLogger


def _inputs(tmp_path, *, draft=False, accepted="Translation", request_text="Translation"):
    ops = FileOperations()
    source = tmp_path / "source.json"
    ops.write_json_atomic(str(source), {"t": "Hello"})
    draft_path = tmp_path / "draft.json"
    if draft:
        ops.write_json_atomic(str(draft_path), {"t": "Draft"})
    entry = TargetEntry(str(source), "source.json", draft_path=str(draft_path) if draft else None)
    target = RunTarget(str(source), (entry,))
    layout = ResultLayout(str(tmp_path / "result"))
    view = layout.stage_path("translated", entry)
    ops.create_directory(str(tmp_path / "result" / "translated"))
    ops.write_json_atomic(view, {"t": "View"})
    leaf = WorkLeaf("source.json", "redacted", '["t"]', "verify-key", "OK", 1, "model",
                    leaf_input_digest(request_text), None, "fp", "verification")
    leaves = [leaf]
    if accepted is not None:
        leaves.append(replace(leaf, stage="translated", value=accepted))
    return WorkInputs(target, layout, leaves, ops, RecordingLogger()), leaf, source, ops


@pytest.mark.parametrize("draft,accepted,request_text", [
    (False, "Translation", "Translation"),
    (False, None, "View"),
    (True, "Translation", "Draft"),
])
def test_effective_verification_input_uses_pipeline_precedence(tmp_path, draft, accepted, request_text):
    inputs, leaf, _, _ = _inputs(tmp_path, draft=draft, accepted=accepted, request_text=request_text)
    texts = inputs.resolve(leaf)
    assert texts.source == request_text
    assert texts.reference == "Hello"


def test_stale_accepted_translation_cannot_fall_back_to_matching_view(tmp_path):
    inputs, leaf, _, _ = _inputs(tmp_path, accepted="Changed", request_text="View")
    with pytest.raises(ReviewError, match="request text no longer matches"):
        inputs.resolve(leaf)


def test_legacy_verification_can_export_without_recoverable_text(tmp_path):
    inputs, leaf, _, ops = _inputs(tmp_path, accepted=None)
    ops.remove_path(str(tmp_path / "result" / "translated" / "source.json"))
    texts = inputs.resolve(replace(leaf, input_digest=None))
    assert texts.source is None
    assert texts.reference == "Hello"


def test_input_trees_are_cached_only_within_one_command(tmp_path, monkeypatch):
    inputs, leaf, source, ops = _inputs(tmp_path)
    read = ops.read_json
    paths = []

    def count(path):
        paths.append(path)
        return read(path)

    monkeypatch.setattr(ops, "read_json", count)
    inputs.resolve(leaf)
    inputs.resolve(leaf)
    assert paths == [str(source)]


def test_unknown_or_missing_original_is_not_guessed(tmp_path):
    inputs, leaf, source, ops = _inputs(tmp_path)
    with pytest.raises(ReviewError, match="not in this target"):
        inputs.resolve(replace(leaf, relative_path="other.json"))
    ops.write_json_atomic(str(source), {"other": "Hello"})
    with pytest.raises(ReviewError, match="original text is missing"):
        inputs.resolve(leaf)


def test_export_retains_unrecoverable_verification_without_relaxing_strict_recovery(tmp_path):
    inputs, leaf, _, _ = _inputs(tmp_path, accepted='Changed', request_text='View')
    assert inputs.resolve_for_export(leaf).source is None
    assert inputs.resolve_for_export(leaf).reference == 'Hello'
    with pytest.raises(ReviewError, match='request text no longer matches'):
        inputs.resolve(leaf)


def test_export_unavailable_original_has_null_reference(tmp_path):
    inputs, leaf, source, ops = _inputs(tmp_path)
    ops.remove_path(str(source))
    texts = inputs.resolve_for_export(leaf)
    assert texts.source is None and texts.reference is None


@pytest.mark.parametrize('relative', ['../outside.json', '/root.json', 'C:/root.json'])
def test_export_rejects_malformed_file_identity(tmp_path, relative):
    inputs, leaf, _, _ = _inputs(tmp_path)
    with pytest.raises(ReviewError, match='invalid stored file identity'):
        inputs.resolve_for_export(replace(leaf, relative_path=relative))


@pytest.mark.parametrize("raw", ["not JSON", '"t"', '[true]', '[{}]'])
def test_malformed_stored_paths_fail_explicitly(raw):
    with pytest.raises(ReviewError, match="stored leaf path"):
        stored_segments(raw)
