import pytest

from core.nlp import bullets_category, tree_merge


@pytest.mark.parametrize("reference", ["2.1.3的规定", "1.10.24.3中的要求"])
def test_numbered_cross_reference_stays_with_previous_heading(reference: str) -> None:
    sections = ["1.1.1 适用范围", "前置正文", "  " + reference, "1.1.2 下一节"]
    assert bullets_category([reference]) == -1
    assert tree_merge(bullets_category(sections), sections, 2) == ["1.1.1 适用范围\n前置正文\n" + reference, "1.1.2 下一节"]
