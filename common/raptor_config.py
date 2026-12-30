"""Settings shared by the RAPTOR worker, document analysis and tree templates."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

DEFAULT_RAPTOR_PROMPT = """Summarize the paragraphs below without inventing facts or changing numbers.
Output exactly two parts in the same language as the source:
1. First line: a concise title only.
2. Following lines: a concise summary of the content.
Do not output labels, Markdown headings, bullet points, or any other commentary.

Paragraphs:
{cluster_content}"""

RETIRED_RAPTOR_FIELDS = frozenset(
    {
        "threshold",
        "clustering_method",
        "tree_builder",
        "cluster_percentile",
        "tree_order",
        "max_cluster",
        "random_seed",
        "psi_bucket_size",
        "psi_exact_max_leaves",
        "ext",
    }
)


class RaptorSettings(BaseModel):
    """Percentile and ratio are independent. Both zero values are intentional."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] = DEFAULT_RAPTOR_PROMPT
    max_token: int = Field(default=512, ge=512, le=2048)
    clustering_threshold: float = Field(default=0.3, ge=0, le=1)
    clustering_ratio: float = Field(default=0.5, ge=0, le=1)


class TreeRaptorSettings(RaptorSettings):
    rechunk: bool = False
    max_errors: int = Field(default=3, ge=1)


class ParserRaptorSettings(RaptorSettings):
    use_raptor: bool = False
    scope: Literal["file", "dataset"] = "file"
    auto_disable_for_structured_data: bool = True

    @classmethod
    def from_stored(cls, value: Any) -> "ParserRaptorSettings":
        """Read parser fields without copying unrelated extensions into the model."""
        if not isinstance(value, dict):
            raise ValueError("parser_config.raptor must be an object")
        if removed := RETIRED_RAPTOR_FIELDS.intersection(value):
            raise ValueError(f"Retired RAPTOR option {min(removed)}. Review and migrate the saved settings before running RAPTOR.")
        return cls.model_validate({k: v for k, v in value.items() if k in cls.model_fields})
