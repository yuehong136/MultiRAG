"""Request bodies of the model gateway management API."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StrictFloat, StrictInt, StringConstraints, model_validator

from api.db.model_contract import ModelID

_MAX_TAGS = 16
_MAX_TAG_KEY = 64
_MAX_TAG_VALUE = 256
_MAX_ALLOWED_MODELS = 500
_MAX_ALLOWED_INSTANCES = 200

ModelAlias = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")]
# A model alias, or one with ``*`` in it; ``[`` and ``]`` are for Claude Code's "[1m]" mark.
RoutePattern = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9*][A-Za-z0-9._:/@\[\]*-]{0,127}$")]
_MAX_MODEL_ROUTES = 50
KeyName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Description = Annotated[str, StringConstraints(max_length=2000)]


def _valid_tags(tags: dict[str, str] | None) -> dict[str, str] | None:
    if tags is None:
        return None
    if len(tags) > _MAX_TAGS:
        raise ValueError(f"at most {_MAX_TAGS} tags are allowed")
    for name, value in tags.items():
        if not name or len(name) > _MAX_TAG_KEY or len(value) > _MAX_TAG_VALUE:
            raise ValueError(f"tag names are 1-{_MAX_TAG_KEY} characters and values at most {_MAX_TAG_VALUE}")
    return tags


def _future_instant(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        raise ValueError("expires_at must include a time zone offset")
    if value <= datetime.now(UTC):
        raise ValueError("expires_at must be in the future")
    return value


Tags = Annotated[dict[str, str] | None, AfterValidator(_valid_tags)]
Expiry = Annotated[datetime | None, AfterValidator(_future_instant)]
# Registered model ids, and connection (instance) ids whose models are all allowed.
AllowedModelIds = Annotated[list[ModelID], Field(max_length=_MAX_ALLOWED_MODELS)]
AllowedInstanceIds = Annotated[list[Annotated[str, StringConstraints(min_length=1, max_length=64)]], Field(max_length=_MAX_ALLOWED_INSTANCES)]
# Limits are positive; leaving one out (or sending null) means unlimited.
RateLimit = Annotated[int, Field(gt=0, le=2_000_000_000)]
# ``5h`` opens with a call and closes five hours later; the others are UTC calendar periods (the week from Monday).
QuotaWindow = Literal["5h", "day", "week", "month"]
# What a quota allows: a number of tokens, or US dollars of what the calls cost.
QuotaUnit = Literal["tokens", "usd", "image_usd"]
# The largest of each. Counted in billionths, a budget this large is still a whole number a counter holds exactly.
_MAX_TOKEN_QUOTA = 9_000_000_000_000_000
_MAX_BUDGET_USD = 1_000_000
# A millionth of a dollar: what a budget is told and stored to.
_BUDGET_DECIMALS = 6
# LiteLLM's ``weight`` and ``order`` of a deployment; null returns to the default.
Weight = Annotated[int, Field(ge=1, le=1000)]
DeploymentOrder = Annotated[int, Field(ge=1, le=100)]
# USD per token under LiteLLM's field names; twelve decimals hold a hundredth of a cent per million tokens.
TokenCost = Annotated[Decimal, Field(ge=0, le=1, max_digits=13, decimal_places=12)]


class _Body(BaseModel):
    # ``model_id`` and ``model_type`` are domain names here, not pydantic internals.
    model_config = ConfigDict(extra="forbid", protected_namespaces=())


class _Limits(_Body):
    rpm_limit: RateLimit | None = None
    tpm_limit: RateLimit | None = None
    max_parallel_requests: RateLimit | None = None


class KeyQuota(_Body):
    """What a key may use in one window: ``limit`` tokens, or with ``unit`` ``usd`` that many dollars of what its calls cost."""

    window: QuotaWindow
    unit: QuotaUnit = "tokens"
    # A number as JSON has it: neither a string nor ``true``.
    limit: Annotated[StrictInt | StrictFloat, Field(gt=0)]

    @model_validator(mode="after")
    def _a_limit_its_unit_counts(self) -> Self:
        if self.unit == "image_usd" and self.window != "day":
            raise ValueError("an image budget uses the UTC day")
        if self.unit == "tokens":
            if self.limit != int(self.limit) or self.limit > _MAX_TOKEN_QUOTA:
                raise ValueError(f"a token quota is a whole number of tokens, at most {_MAX_TOKEN_QUOTA}")
            self.limit = int(self.limit)
        else:
            rounded = round(float(self.limit), _BUDGET_DECIMALS)
            if not 0 < rounded <= _MAX_BUDGET_USD:
                raise ValueError(f"a budget is between a millionth of a dollar and {_MAX_BUDGET_USD} dollars")
            self.limit = rounded
        return self


class _KeyLimits(_Limits):
    ipm_limit: RateLimit | None = None
    # At most one of each unit per window. Left out, a key's quotas stay as they are; an empty list removes them.
    quotas: Annotated[list[KeyQuota], Field(max_length=9)] | None = None

    @model_validator(mode="after")
    def _one_quota_of_a_unit_per_window(self) -> Self:
        held = [(quota.window, quota.unit) for quota in self.quotas or []]
        if len(set(held)) != len(held):
            raise ValueError("each window may hold one quota of each unit")
        return self


class CatalogModelPatch(_Limits):
    """Gateway settings of one registered model; omitted fields stay as they are."""

    enabled: bool | None = None
    alias: ModelAlias | None = None
    preferred: bool | None = None
    description: Description | None = None
    # Share of traffic among deployments of one order (default 1), and which order is tried first.
    weight: Weight | None = None
    order: DeploymentOrder | None = None
    # The operator's price; null returns the model to LiteLLM's cost map.
    input_cost_per_token: TokenCost | None = None
    output_cost_per_token: TokenCost | None = None
    cache_read_input_token_cost: TokenCost | None = None

    @model_validator(mode="after")
    def _a_price_starts_with_its_input_rate(self) -> Self:
        sent = self.model_fields_set
        clears_input = "input_cost_per_token" in sent and self.input_cost_per_token is None
        sets_other = self.output_cost_per_token is not None or self.cache_read_input_token_cost is not None
        if sets_other and (clears_input or "input_cost_per_token" not in sent):
            raise ValueError("output_cost_per_token and cache_read_input_token_cost need input_cost_per_token in the same request")
        return self


class CatalogInstancePatch(_Body):
    enabled: bool


class ModelRoute(_Body):
    """A name callers use that is no model here, with ``*`` for any run of characters, and the model it stands for."""

    pattern: RoutePattern
    model: ModelAlias


# The search services ``web_search.PROVIDERS`` offers, by LiteLLM's names.
SearchProvider = Literal["tavily", "brave", "exa_ai", "serper", "perplexity", "firecrawl", "linkup", "searxng"]


class WebSearchSettings(_Body):
    """The search service behind the web searches the gateway runs for callers' models."""

    provider: SearchProvider
    # Left out, the key stored for the same service stays; it is never sent back.
    api_key: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)] | None = None
    # The service's address, for one the owner runs (SearXNG) or reaches through a proxy.
    api_base: Annotated[str, StringConstraints(strip_whitespace=True, max_length=512, pattern=r"^https?://\S+$")] | None = None
    max_results: Annotated[int, Field(ge=1, le=20)] = 5


class WebSearchTrial(WebSearchSettings):
    """A search service to try, saved or not, and what to search for."""

    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] = "model gateway"


class GatewaySettingsPatch(_Body):
    """What is left out stays as it is."""

    new_models_enabled: bool | None = None
    model_routes: Annotated[list[ModelRoute], Field(max_length=_MAX_MODEL_ROUTES)] | None = None
    # Null switches the gateway's web search off: a model that asks for a search is then told there is none.
    web_search: WebSearchSettings | None = None

    @model_validator(mode="after")
    def _one_rule_per_pattern(self) -> Self:
        patterns = [route.pattern.lower() for route in self.model_routes or []]
        if len(set(patterns)) != len(patterns):
            raise ValueError("each pattern may appear once")
        return self


class GatewayKeyPolicy(_KeyLimits):
    name: KeyName
    description: Description | None = None
    tags: Tags = None
    allow_all_models: bool = False
    allowed_model_ids: AllowedModelIds = Field(default_factory=list)
    allowed_instance_ids: AllowedInstanceIds = Field(default_factory=list)


class GatewayKeyCreate(GatewayKeyPolicy):
    expires_at: Expiry = None


ImportDigest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class GatewayKeyImport(GatewayKeyPolicy):
    """Target policy and source metadata supplied by a privileged migration operator."""

    source_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    tenant_id: Annotated[str, StringConstraints(min_length=1, max_length=32)]
    sha256: ImportDigest
    alternate_sha256: Annotated[list[ImportDigest], Field(max_length=8)] = Field(default_factory=list)
    allow_raw_authorization: bool = False
    status: Literal["active", "disabled", "revoked"]
    expires_at: AwareDatetime | None
    # The converter must explicitly account for constraints the destination cannot enforce.
    unresolved: list[str]

    @model_validator(mode="after")
    def _unambiguous_scope(self) -> Self:
        if self.allow_all_models and (self.allowed_instance_ids or self.allowed_model_ids):
            raise ValueError("choose all models or a restricted scope")
        return self


class GatewayKeyImportBatch(_Body):
    source: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    keys: Annotated[list[GatewayKeyImport], Field(min_length=1, max_length=1000)]


class GatewayKeyRotate(_Body):
    """Replace a key's secret. The old secret keeps working for the grace period (LiteLLM's ``grace_period``)."""

    grace_period_seconds: int = Field(default=0, ge=0, le=30 * 86400)


class GatewayKeyPatch(_KeyLimits):
    name: KeyName | None = None
    description: Description | None = None
    tags: Tags = None
    expires_at: Expiry = None
    allow_all_models: bool | None = None
    allowed_model_ids: AllowedModelIds | None = None
    allowed_instance_ids: AllowedInstanceIds | None = None
    status: Literal["active", "disabled"] | None = None
