from core.nlp import merge_paragraphs, naive_merge
from core.nlp.delim import DelimiterPattern, compile_delimiter_pattern, normalize_text_newlines
from deepdoc.parser.utils import get_text


class RAGFlowTxtParser:
    def __call__(self, fnm: str, binary: bytes | None = None, chunk_token_num: int = 128, delimiter: str = "\n!?;。；！？", *, keep_delimiters: bool = False) -> list[list[str]]:
        return self.parser_txt(get_text(fnm, binary), chunk_token_num, delimiter, keep_delimiters=keep_delimiters)

    @classmethod
    def parser_txt(cls, txt: str, chunk_token_num: int = 128, delimiter: str = "\n!?;。；！？", *, keep_delimiters: bool = False) -> list[list[str]]:
        if not isinstance(txt, str):
            raise TypeError("txt type should be str!")
        if keep_delimiters:
            # In a pipeline the next chunker owns removal. Keep every separator,
            # including leading, adjacent and trailing explicit literals.
            pattern = compile_delimiter_pattern(delimiter)
            if pattern:
                pattern = DelimiterPattern(pattern.regex, frozenset())
            return [[text, ""] for text, _ in merge_paragraphs([normalize_text_newlines(txt)], chunk_token_num, pattern)]
        return [[text, ""] for text in naive_merge(txt, chunk_token_num, delimiter)]
