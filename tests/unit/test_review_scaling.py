"""Bound import-planning work independently of machine timings."""
from collections.abc import Sequence
from types import SimpleNamespace

import pytest

from llm_conductor.cli import review
from llm_conductor.cli.run_options import RunOptions
from llm_conductor.cli.targets import RunTarget
from llm_conductor.core.progress_types import ReviewSnapshot
from llm_conductor.core.review import package_document
from tests.support import RecordingLogger
from tests.unit.test_review import _leaf, _record


class CountedLeaves(Sequence):
    def __init__(self, leaves):
        self.leaves = tuple(leaves)
        self.visits = 0

    def __len__(self):
        return len(self.leaves)

    def __getitem__(self, index):
        self.visits += 1
        return self.leaves[index]


@pytest.mark.parametrize('size', [256, 4096])
@pytest.mark.parametrize('edited_stride', [None, 8])
def test_import_planning_scans_leaves_linearly(monkeypatch, size, edited_stride):
    leaves = CountedLeaves(_leaf(leaf_path=f'["{index}"]', cache_key=f'key-{index}')
                           for index in range(size))
    records = [_record(leaf, answer='FIXED' if edited_stride and index % edited_stride == 0 else leaf.value)
               for index, leaf in enumerate(leaves)]
    leaves.visits = 0
    document = package_document(records)
    validated = []
    monkeypatch.setattr(review, 'safe_read_file', lambda *args, **kwargs: document)
    monkeypatch.setattr(review, 'load_review_snapshot', lambda *args: ReviewSnapshot(leaves, {}, {}))
    monkeypatch.setattr(review.ReviewValidator, 'validate', lambda self, edit: validated.append(edit))
    config = SimpleNamespace(file_ops=None, logger=RecordingLogger())
    review.import_work(config, RunTarget('source.json', ()), SimpleNamespace(root='unused'), 'package.json',
                       factories={}, glossaries={}, contexts={}, default_options=RunOptions(),
                       bootstrap_llm='unused', dry_run=True)
    assert leaves.visits <= size * 6
    assert len(validated) == (size // edited_stride if edited_stride else 0)
