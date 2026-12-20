from concurrent.futures import ThreadPoolExecutor

import pytest
from nltk.stem.snowball import SnowballStemmer

from common import settings
from core.app import naive, qa, tag
from core.nlp import doc_tokenize_chunks_with_images, rag_tokenizer, tokenize_chunks, tokenize_chunks_with_images, tokenize_table


def test_dutch_tokenization_is_per_document(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DOC_ENGINE_INFINITY", False)
    text = "fietsen huizen"
    english = rag_tokenizer.tokenize(text)
    dutch = " ".join(SnowballStemmer("dutch").stem(w) for w in text.split())
    assert dutch != english

    def parse(language: str) -> str:
        return naive.chunk("test.txt", binary=text.encode(), lang=language, callback=lambda *a, **kw: None, parser_config={"chunk_token_num": 128})[0]["content_ltks"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(parse, ["Dutch", "English", "nl", "Chinese"] * 3)) == [dutch, english, dutch, english] * 3
    assert rag_tokenizer.tokenize(text) == english
    for item in [qa.beAdoc({}, text, "answer", False, language="Dutch"), tag.beAdoc({}, text, "answer", False, language="Dutch")]:
        assert item["content_ltks"] == dutch
    for chunks in [
        tokenize_chunks([text], {}, False, language="Dutch"),
        doc_tokenize_chunks_with_images([{"text": text}], {}, False, language="Dutch"),
        tokenize_chunks_with_images([text], {}, False, [None], language="Dutch"),
        tokenize_table([((None, text), [])], {}, False, language="Dutch"),
    ]:
        assert chunks[0]["content_ltks"] == dutch
        assert chunks[0]["content_with_weight"] == text
    monkeypatch.setattr(settings, "DOC_ENGINE_INFINITY", True)
    assert rag_tokenizer.for_language("Dutch").tokenize(text) == text


@pytest.mark.parametrize(("language", "separator"), [("Dutch", "; "), ("Chinese", "； "), ("Japanese", "； ")])
def test_language_specific_table_batches(language: str, separator: str) -> None:
    chunks = tokenize_table([((None, ["one", "two", "three"]), [])], {}, False, batch_size=2, language=language)
    assert [d["content_with_weight"] for d in chunks] == [f"one{separator}two", "three"]
