"""A control token may span arbitrary provider events, even its closing brackets."""

import pytest

from core.llm.chat_model.minimax_content import MiniMaxContent, clean_minimax_content


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("开]<]minimax[>[关", "开关"),
        (" ]<]  MiniMAX \n[>[", " "),
        ("<MiniMax>好[MINIMAX]！", "好！"),
        ("MiniMax helps, miniMax-2 and [mini] stay.", "MiniMax helps, miniMax-2 and [mini] stay."),
        ("未完 ]<]minimax", "未完 ]<]minimax"),
        ("<mini>max[", "<mini>max["),
        ("</think>正文", "</think>正文"),
    ],
)
def test_control_boundaries(source: str, expected: str) -> None:
    assert clean_minimax_content(source) == expected
    for i in range(len(source) + 1):
        for j in range(i, len(source) + 1):
            cleaner = MiniMaxContent()
            assert cleaner.feed(source[:i]) + cleaner.feed(source[i:j]) + cleaner.feed(source[j:]) + cleaner.flush() == expected
            assert cleaner.flush() == ""


def test_only_possible_token_suffix_is_delayed() -> None:
    cleaner = MiniMaxContent()
    assert cleaner.feed("正文" + "a" * 2000 + "]<]mi") == "正文" + "a" * 2000
    assert cleaner.feed("nimax[>[继续") == "继续"
    assert len(cleaner.feed("[" * 10000)) >= 9984
    assert len(cleaner.pending) <= 16
