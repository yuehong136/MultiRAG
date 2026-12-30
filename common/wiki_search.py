"""BM25 over a caller's authorized Wiki publication, never the resume cache."""

import math
import re
from collections import Counter
from collections.abc import Iterable
from typing import Any


def _normal(value: Any) -> str:
    return str(value or "").strip().casefold()


def rank_wiki_pages(pages: Iterable[dict[str, Any]], query: str, *, key: str, include_body: bool = False) -> list[str]:
    """Keep identifiers and term counts only, even when reading large page bodies in batches."""
    query = _normal(query)
    if not query:
        return []
    terms = list(dict.fromkeys(re.findall(r"\w+", query))) or [query]
    documents = []
    frequencies: Counter[str] = Counter()
    for page in pages:
        title = _normal(page.get("title_kwd"))
        aliases = [_normal(v) for v in page.get("entity_names_kwd", [])]
        text = " ".join([title, _normal(page.get("slug_kwd")), *aliases, _normal(page.get("summary_with_weight"))])
        if include_body:
            text += " " + _normal(page.get("content_with_weight"))
        counts = {t: occurrences for t in terms if (occurrences := text.count(t))}
        frequencies.update(counts.keys())
        documents.append((page[key], title, aliases, counts, len(text)))
    average = sum(doc[-1] for doc in documents) / max(len(documents), 1) or 1
    scores = []
    for page, title, aliases, counts, size in documents:
        if not counts:
            continue
        norm = 1.2 * (0.25 + 0.75 * size / average)
        score = sum(math.log1p((len(documents) - frequencies[t] + 0.5) / (frequencies[t] + 0.5)) * n * 2.2 / (n + norm) for t, n in counts.items())
        scores.append(((query == title, query in aliases, score), page))
    return [page for _, page in sorted(scores, key=lambda item: item[0], reverse=True)]
