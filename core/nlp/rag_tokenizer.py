#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#

from copy import copy
from functools import lru_cache

import infinity.rag_tokenizer
from nltk.stem.snowball import SnowballStemmer


class RagTokenizer(infinity.rag_tokenizer.RagTokenizer):
    def tokenize(self, line: str) -> str:
        from common import settings  # moved from the top of the file to avoid circular import

        if settings.DOC_ENGINE_INFINITY:
            return line
        else:
            return super().tokenize(line)

    def fine_grained_tokenize(self, tks: str) -> str:
        from common import settings  # moved from the top of the file to avoid circular import

        if settings.DOC_ENGINE_INFINITY:
            return tks
        else:
            return super().fine_grained_tokenize(tks)


def is_chinese(s):
    return infinity.rag_tokenizer.is_chinese(s)


def is_number(s):
    return infinity.rag_tokenizer.is_number(s)


def is_alphabet(s):
    return infinity.rag_tokenizer.is_alphabet(s)


def naive_qie(txt):
    return infinity.rag_tokenizer.naive_qie(txt)


tokenizer = RagTokenizer()
tokenize = tokenizer.tokenize
fine_grained_tokenize = tokenizer.fine_grained_tokenize
tag = tokenizer.tag
freq = tokenizer.freq
tradi2simp = tokenizer._tradi2simp
strQ2B = tokenizer._strQ2B


def for_language(language: str | None) -> RagTokenizer:
    """Share the dictionary, never change another document's stemmer."""
    key = (language or "").strip().lower()
    key = {"nl": "dutch", "nl-nl": "dutch", "nederlands": "dutch", "portuguese br": "portuguese"}.get(key, key)
    if key == "english" or key not in SnowballStemmer.languages:
        return tokenizer
    return _localized(key)


@lru_cache(maxsize=32)
def _localized(key: str) -> RagTokenizer:
    localized = copy(tokenizer)
    localized.set_language(key)
    return localized
