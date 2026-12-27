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


async def test_tokenizer_uses_language_for_all_index_terms(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.component import component_class
    from core.flow.pipeline import Pipeline

    monkeypatch.setattr(settings, "DOC_ENGINE_INFINITY", False)
    text = "fietsen huizen"
    dutch = rag_tokenizer.for_language("Dutch").tokenize(text)
    assert dutch != rag_tokenizer.tokenize(text)
    graph = Pipeline({"components": {}}, tenant_id="owner", language="Dutch")
    graph.callback = lambda *args, **kwargs: None
    params = component_class("TokenizerParam")()
    params.search_method = ["full_text"]
    result = await component_class("Tokenizer")(graph, "Tokenizer", params).invoke(
        name=text + ".txt",
        output_format="chunks",
        chunks=[{"text": "body", "summary": text, "questions": text, "keywords": text}, {"text": text}, {"text": "existing", "content_ltks": "old", "content_sm_ltks": "kept"}],
    )
    assert not result.get("_ERROR"), result
    summary, body, old = result["chunks"]
    for key in ("title_tks", "content_ltks", "important_tks", "question_tks"):
        assert summary[key] == dutch
    assert body["content_ltks"] == dutch
    assert old["content_ltks"] == "old" and old["content_sm_ltks"] == "kept"


@pytest.mark.parametrize(("language", "provided", "effective"), [(None, "nl", "nl"), ("Dutch", "English", "Dutch"), ("English", "nl", "English")])
async def test_tokenizer_upstream_language_only_fills_missing_graph_language(monkeypatch: pytest.MonkeyPatch, language: str | None, provided: str, effective: str) -> None:
    from core.flow.pipeline import Pipeline
    from core.flow.tokenizer.tokenizer import Tokenizer, TokenizerParam

    monkeypatch.setattr(settings, "DOC_ENGINE_INFINITY", False)
    graph = Pipeline({"components": {}}, tenant_id="owner", language=language)
    graph.callback = lambda *args, **kwargs: None
    text = "fietsen huizen"
    params = TokenizerParam()
    params.search_method = ["full_text"]
    try:
        result = await Tokenizer(graph, "Tokenizer", params).invoke(output_format="chunks", lang=provided, chunks=[{"text": text}])
        assert not result.get("_ERROR"), result
        assert result["chunks"][0]["content_ltks"] == rag_tokenizer.for_language(effective).tokenize(text)
        result = await Tokenizer(graph, "Tokenizer", params).invoke(output_format="chunks", lang=["nl"], chunks=[{"text": text}])
        assert "lang" in result["_ERROR"] and result["chunks"] == [{"text": text}]
    finally:
        graph._thread_pool.shutdown(wait=True)
