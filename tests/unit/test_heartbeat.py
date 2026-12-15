"""String-leaf pre-scan boundaries used by progress reporting."""
import pytest

from llm_conductor.l10n.processor import count_string_leaves


@pytest.mark.parametrize("tree, max_depth, expected", [
    ("hi", 30, 1),
    ({"a": "x", "b": "  ", "c": 1}, 30, 2),
    (["a", ["b", "c"]], 30, 3),
    ({"deep": {"x": "y"}}, 0, 0),  # child dict at depth 1 > 0
    ({"deep": {"x": "y"}}, 1, 0),  # string at depth 2 > 1
    ({"deep": {"x": "y"}}, 2, 1),
])
def test_count_string_leaves(tree, max_depth, expected):
    assert count_string_leaves(tree, max_depth) == expected
