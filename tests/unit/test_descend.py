# -*- coding: utf-8 -*-
"""Unit tests for shared JSON descent."""
from llm_conductor.l10n.descend import original_child


def test_translation_does_not_thread_the_original():
    assert original_child({"a": "Hello"}, "a", is_verification=False) is None
    assert original_child(["Hello"], 0, is_verification=False) is None


def test_verification_reads_dict_and_list_children():
    assert original_child({"a": "Hello"}, "a", is_verification=True) == "Hello"
    assert original_child({"a": "Hello"}, "missing", is_verification=True) is None
    assert original_child(["Hello", "World"], 1, is_verification=True) == "World"
    assert original_child(["Hello"], 1, is_verification=True) is None
    assert original_child(None, "a", is_verification=True) is None
    assert original_child(["Hello"], True, is_verification=True) is None
