"""The shared Ask prompt handles ambiguous evidence without a fixed-language reply."""

import pytest

from core.prompts.generator import ASK_SUMMARY, PROMPT_JINJA_ENV


@pytest.mark.parametrize("knowledge", ["苹果公司生产手机", "Apple is a fruit.", "", "Paris – a name, a date, or a city"])
def test_ask_summary_grounds_partial_matches_in_the_question_language(knowledge: str) -> None:
    rendered = PROMPT_JINJA_ENV.from_string(ASK_SUMMARY).render(knowledge=knowledge)
    assert knowledge in rendered
    assert "partially relevant" in rendered and "closest relevant content" in rendered
    assert "a name, date, or phrase" in rendered
    assert "completely irrelevant" in rendered and "language of user's question" in rendered
    assert "DO NOT make things up" in rendered
    assert "JUST SAY" not in rendered and "{{ knowledge }}" not in rendered
