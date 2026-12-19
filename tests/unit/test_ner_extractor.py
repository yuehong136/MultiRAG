"""Exercise the packaged spaCy models and the independent typed NER contract."""

import pytest

from core.graphrag.ner import DepRelationExtractor, Entity, NERExtractor, Relation


@pytest.mark.parametrize(
    ("text", "subj", "predicate", "obj"),
    [
        ("Apple Inc. was founded by Steve Jobs.", "Apple Inc.", "founded_by", "Steve Jobs"),
        ("John works for Microsoft.", "John", "works_for", "Microsoft"),
        ("Microsoft is based in Redmond.", "Microsoft", "located_in", "Redmond"),
        ("Albert Einstein was born in Germany.", "Albert Einstein", "born_in", "Germany"),
        ("Sundar Pichai is the CEO of Google.", "Sundar Pichai", "ceo_of", "Google"),
        ("Elon Musk is a co-founder of Tesla.", "Elon Musk", "founded_by", "Tesla"),
    ],
)
def test_typed_relations(text: str, subj: str, predicate: str, obj: str) -> None:
    result = NERExtractor().extract(text)
    edges = [(r.subject.text, r.predicate, r.obj.text) for r in result.relations]
    assert (subj, predicate, obj) in edges
    assert (subj, "related_to", obj) in edges
    assert result.metadata["n_relations"] == sum(p != "related_to" for _, p, _ in edges)
    tokens = result.metadata["tokens"]
    assert result.metadata["n_tokens"] == len(tokens)
    assert any(t["dep"] == "ROOT" and t["index"] == t["head"] and t["pos"] and t["tag"] for t in tokens)
    for entity in result.entities:
        assert text[entity.start_char : entity.end_char] == entity.text


def test_negation_and_sentence_boundaries() -> None:
    a, b, c, d = NERExtractor().extract_batch(
        [
            "Mary does not work for Google.",
            "John is not the CEO of Microsoft.",
            "John works for Microsoft. Mary works for Microsoft.",
            "The cat sat on the mat.",
        ],
        batch_size=2,
    )
    for result in (a, b):
        assert [r.predicate for r in result.relations] == ["related_to"]
    assert [r.obj.start_char for r in c.relations if r.predicate == "works_for"] == [15, 41]
    assert [(r.subject.text, r.obj.text) for r in c.relations if r.predicate == "related_to"] == [("John", "Microsoft"), ("Mary", "Microsoft")]
    assert "tokens" not in c.metadata
    assert not d.entities and not d.relations


def test_non_ascii_offsets_and_optional_extraction() -> None:
    text = "马云在杭州创立了阿里巴巴。"
    result = NERExtractor(language="zh").extract(text)
    assert [(e.text, e.label, e.start_char, e.end_char) for e in result.entities] == [
        ("马云", "PERSON", 0, 2),
        ("杭州", "GPE", 3, 5),
        ("阿里巴巴", "ORG", 8, 12),
    ]
    assert len(result.relations) == 3
    plain = NERExtractor().extract("John works for Microsoft.", extract_relations=False, include_tokens=False)
    assert len(plain.entities) == 2 and not plain.relations and "tokens" not in plain.metadata
    filtered = NERExtractor(confidence_threshold=0.9).extract("John works for Microsoft.")
    assert not filtered.entities
    with pytest.raises(OSError):
        NERExtractor(spacy_model="multirag_does_not_exist").extract("John works for Microsoft.")


def test_inference_and_distance_filters() -> None:
    a, b, c = Entity("A", "PERSON", 0, 1), Entity("B", "ORG", 13, 14), Entity("C", "ORG", 16, 17)
    inferred = DepRelationExtractor._infer_multi_hop([Relation(a, "works_for", b, 0.8), Relation(b, "is_subsidiary_of", c, 0.7)])
    assert inferred[-1].metadata["method"] == "multi_hop"
    assert inferred[-1].subject == a and inferred[-1].obj == c
    assert inferred[-1].confidence == pytest.approx(0.63)
    assert DepRelationExtractor(max_distance=2).extract("A works with B", [a, b]) == []
    assert [rel.predicate for rel in DepRelationExtractor().extract("A works with B", [a, b])] == ["related_to"]
