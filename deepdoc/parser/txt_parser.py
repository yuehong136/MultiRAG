from core.nlp import naive_merge
from deepdoc.parser.utils import get_text


class RAGFlowTxtParser:
    def __call__(self, fnm: str, binary: bytes | None = None, chunk_token_num: int = 128, delimiter: str = "\n!?;。；！？") -> list[list[str]]:
        return self.parser_txt(get_text(fnm, binary), chunk_token_num, delimiter)

    @classmethod
    def parser_txt(cls, txt: str, chunk_token_num: int = 128, delimiter: str = "\n!?;。；！？") -> list[list[str]]:
        if not isinstance(txt, str):
            raise TypeError("txt type should be str!")
        return [[text, ""] for text in naive_merge(txt, chunk_token_num, delimiter)]
