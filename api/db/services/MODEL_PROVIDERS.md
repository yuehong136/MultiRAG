# Tenant model providers and instances

The Python API manages a tenant's provider, its independently configured instances,
and each instance's models through `/api/v1/providers` and `/api/v1/models`.
`provider_api.py` owns HTTP validation and request transactions;
`model_provider_service.py` uses the caller's `AsyncSession`. It never commits
inside lifecycle operations. Mutations lock the tenant before checking conflicts
or references, and the route commits once or rolls back the request.

A provider name is unique within a tenant; an instance name is unique within that
provider. Credential values are not identities. Two instances can share a key and
use different endpoints. `api_key` is a string, including an existing provider's
complete JSON credential envelope. The API preserves provider-specific fields.
Instance listings return `has_api_key`, never the credential. An omitted or blank
PATCH credential retains it; `clear_api_key: true` explicitly clears it only for
providers that allow keyless configuration. An empty region is valid.

Owner-only instance responses optionally include `provider_settings`. A
provider-specific allowlist exposes editable options such as OCR endpoints,
algorithm, retention, voice reference and routing order. Endpoint URLs with
credentials, queries or fragments are omitted. Project and account identifiers
and private tokens are represented by presence flags only. The editor sends
a complete replacement credential when changing settings bound to a secret.
Renames, status changes and Google region edits retain the stored credential.

An instance advertises `supports_balance` when its factory has an account
protocol. Use `GET /api/v1/providers/{provider}/instances/{instance}/balance`
with the provider name and the stable instance ID. The endpoint also accepts the
instance name. Only the active owner's saved instance supplies the credential
and endpoint. The request uses a public HTTPS destination with pinned DNS,
no redirects, a 30-second deadline and a 1 MiB response limit. It never updates
tenant settings or sends an inference request.

GiteeAI, Moonshot, SILICONFLOW, DeepInfra, NovitaAI and OpenRouter return
`balance` and `currency`. NovitaAI billing units are converted to USD.
DeepSeek also reports `is_available` and `balance_infos` for every currency.
Fish Audio returns `credit`. CometAPI returns `total_quota` with optional
`total_used_quota` and `request_count`. Quotas and credits retain their
provider units. Inactive instances or invalid configuration return 400,
inaccessible instances return 404, unsupported factories return 501 and
provider failures return 502. Responses omit supplier diagnostics and credentials.

New API connects to an operator-configured OpenAI-compatible service.
Provide its base URL and key. A gateway prefix is preserved and a missing
version defaults to `/v1`. Credentials require HTTPS, except for literal
loopback endpoints. Discovery reads `/models` without registering models.
Review the inferred capabilities before saving selected models as custom
registrations. Chat, vision, embeddings, reranking, transcription and speech
synthesis are supported. Registered model IDs remain stable. Only requests
to the gateway strip a legacy `___` suffix from the model name.

Tongyi-Qianwen accepts `cn`, `intl`, or an empty/default region. Empty/default
selects China. Provider listings publish official regional endpoints in the
optional `url` map. A nonempty `base_url` takes precedence; unknown regions fail
before provider I/O. Native DashScope embedding, rerank, speech and video calls
use request-local endpoints and credentials. Official compatible endpoints map
to the corresponding native `/api/v1` host; custom native endpoints must end in
`/api/v1`. A failed request never retries in another region.

The model table owns its 32-character lowercase hexadecimal ID. The registered
model name stays in `model_name`, and the instance owns the credentials and
endpoint. The Python tables under `usr_ai` use the RAGFlow capability bits for
chat, embedding, speech-to-text, image-to-text, rerank, TTS and OCR. Image generation
(`image_generation`) is a local capability with the bit `1 << 16`, above the bits RAGFlow
assigns (its Go implementation uses 128 and 256 for `decision` and `scoring`); it has no
tenant default. The model gateway relays it, and inside the platform the `ImageGenerationModel`
driver serves the Agent image tool (see `core/llm/README.md`). Kling checks access to the
Beijing task endpoint using a fresh external ID. Other image probes generate one real
image at the provider's cheapest settings. A listed image generation model also carries
`image_generation`: the parameters its driver takes, as JSON Schema properties, and the ones worth
deciding per request.

Video generation (`video_generation`, bit `1 << 17`) has no tenant default. Only the
[supported provider and model pairs](../../../common/video_protocol.py) can use this capability.
Each is registered as video generation alone, so the first-capability probe cannot accidentally
invoke a chat model. Verification checks access to Kling task metadata, Ark model metadata or Google Cloud
Interactions metadata without generating a video. It cannot guarantee generation entitlement.
See the [short video guide](../../../docs/references/video-generation.md) for credentials and usage.

Model metadata
keeps the token limit and tool flag in `extra`, with `used_tokens` alongside it
for MultiRAG accounting. Scoped resolution checks ownership, model/instance/provider
status and the requested capability before passing credentials to a driver.

`GET /api/v1/models/default` lists configured defaults. PATCH accepts
`{"model_type":"chat","model_id":"a42aeb7fc0064670b7bfdd2d0e13d6d8"}`.
An empty model ID clears that capability. Instance settings use PUT. DELETE
on the `/instances` or instance `/models` collection takes `instances` or
`model_name` respectively, each a nonempty name array. Model status PATCH
uses the model name path within the instance and can confirm the expected
`model_id` in the body. The direct model-create POST uses `model_type` as its
capability array and `extra.is_tools` for the tool flag. Instance and model
inventories project `extra.verify` and any explicitly stored `is_tools` and
`thinking` booleans, including `false`. Private metadata stays in storage.

SoMark instances own the endpoint and plain API token. Cloud endpoints require
a token. A private endpoint can omit it. Selecting a new address requires a fresh
token or explicit removal of the old one. Each OCR model owns its output formats
(images, equations, tables and chemical structures) and seven layout switches.
Set these in `custom_model.extra`, each `custom_models` or `model_info` entry,
or the model POST and PATCH `extra` object. The permitted fields and values are
defined in [the model contract](../model_contract.py). A partial update preserves
other settings. Verification and parsing use the same effective options. The
reader applies legacy instance defaults only when the model omits a field,
and saves them on the existing models before rotating an old token.

PUT on the instance `/models` collection takes
`{"model_name":["model-a","model-b"],"model_type":["chat","image2text"]}`.
It replaces the capabilities of every named model in one transaction. An unknown
name rejects the entire request. Naming a regional catalog model explicitly can
register it in the selected instance. Existing rows retain their ID, metadata and
status. A default for a removed capability stays configured with `enable: false`
and fails capability checks at inference. Restoring the capability restores that
default for an active model. Provider catalog, `supported=true` and provider-level
discovery continue to advertise candidate capabilities. Instance and tenant model
inventories report the saved capabilities.

Scoped inventories keep the MultiRAG paginated response and controlled
candidate/discovery workflow. The Go permission/membership subsystem, model
groups, scoring and decision adapters are outside this Python model contract.
An explicit empty `model_ids` list excludes catalog models. Supply at least one
custom model in that case; an entirely empty selection is rejected. Omitting
`model_ids` selects that provider's catalog. Distinct custom and discovered
models can share the same typed candidate, verification and atomic creation.
Verification itself writes no registrations; creation verifies again before its
transactional write. MinerU verification performs a real generated-PDF parse,
with the probe timeout forwarded to its HTTP request.

Deletion checks persisted defaults and model-reference fields in datasets,
documents, dialogs, memory, canvases and versions, saved searches, skills and
execution configurations before deleting any model. Unrelated free text and
other tenants' legacy names do not count as references. An empty provider can be
deleted. A conflict leaves the whole request unchanged.

## Read-only model catalog

Authenticated clients can browse model specifications in Settings → Model
providers → Model catalog. Both `/api/v1` and the separately authenticated
`/api/v1/admin` prefix expose these GET routes without a request body.

- `/all-models` lists every public provider preset, the same lists the
  per-provider route below reads, as `data` with a top-level `total`. Omit
  pagination for all entries. A positive `page_size` enables zero-based `page`,
  independent of one-based inventories.
  - One row per model. Spellings that share a last path segment, ignoring case,
    are one model (`glm-5.3`, `zai-org/GLM-5.3`): the shortest is `name`, the
    others are `alias`.
  - `providers` lists each provider's own preset in provider order: provider,
    `region` (`cn`/`intl` for SiliconFlow, otherwise empty), the provider's model
    name, capabilities, `max_tokens` and `is_tools`. The row's `model_types` is
    their union, `max_tokens` the largest and `is_tools` true when any provider
    declares tools.
  - `configs/all_models.json`, shared with the Go catalog, adds
    `max_completion_tokens`, dimensions, document and character limits and
    `thinking` to a row whose spelling it names. An explicit `public_spec: true`
    also makes an unbound specification browsable with `providers: []`.
    Such entries carry no provider installation or inference entitlement.
    All other unbound specifications remain private.
- `/all-models/{selector}` resolves a case-insensitive name or alias of a row.
  Encode the UTF-8 bytes with standard padded Base64 and URL-escape the path
  segment.
- `/providers/{provider}/models/{name}` reads a public provider preset by
  exact name, URL-escaped directly, with the same optional `region` as the
  provider list. A provider that relies on discovery may have no presets.

The catalog grants no inference capability. Use the owner's `/models`
inventory and persisted model IDs for that. Invalid selectors return 400,
missing entries 404, and an unreadable or ambiguous `all_models.json` or an
invalid preset 503, never a partial catalog.

Building the list from the presets keeps a separate list from drifting away from
them: LobeHub joins its per-provider `model-bank` lists the same way, and like
its discover pages, models.dev and OpenRouter, a model offered by several
providers is one row with a provider breakdown. The parallel Go server still
lists `configs/all_models.json` itself; the Web catalog shows provider
breakdowns only when a row carries them.

## Existing installations

Alembic revision `f7a9c2e4b6d8` performs an atomic PostgreSQL cutover. It
links any remaining legacy registrations, maps old integer IDs deterministically
to hexadecimal IDs, moves model status, context limits and usage, and remaps
SQL model references by their stored field or owning tenant. It handles current
memory embedding bindings whose original fingerprints match, and retains
historical evidence of model drift. It also migrates gateway settings, key
allow-lists and request logs, including references to removed registrations.
Registration order stays independent of the new IDs so shared gateway names
keep resolving to the same model. An ambiguous selector, orphaned bound field,
unverified in-flight state, or failed integrity check aborts the transaction.
Once complete, the revision drops `t_ai_tenant_llms`; new model registrations
write only to `t_ai_tenant_models`. The old model management paths are retired.

For a deployment, take and verify a restorable backup, stop writers and drain
model-bound work, including queued and claimed memory maintenance executions,
before the cutover. Unsubmitted incremental analysis plans retain their audit
hashes and need a new discovery before submission. Deploy the matching API,
workers and Web together. Existing clients carrying numeric IDs or the old route shapes
require coordinated upgrades. First reads refresh stale Redis Agent replicas
from the migrated SQL snapshot. Restore the pre-upgrade database together with
the previous binaries if recovery is needed. The migration provides no automatic
downgrade. See [database migration](../../../docs/database-migration.md).

The source baseline is [RAGFlow model and instance routes at 91c702e](https://github.com/infiniflow/ragflow/blob/91c702e86be3dcb3cabc9f6d81e485d02241bef8/internal/router/router.go#L524-L575).

## Verification boundaries

The integration suite `tests/integration/test_provider_instances.py` uses an
isolated PostgreSQL database and a controlled OpenAI-compatible HTTP server. It
covers request rollback, independent SQL readback, ownership, references,
idempotent migration, defaults, credential separation and usage accounting.
It does not prove vendor entitlement, paid-provider behavior or a production
worker run. Browser acceptance against the Python application and final combined
CI are separate checks.

## Catalog and initialization

Static declarations accept either a single `mdl_type` or a list of capabilities.
Modern catalog and discovery retain the list, explicit `is_tools: false`, and a
zero `max_tokens`. Existing tenant registrations remain authoritative for their
capabilities; changing the static inventory does not rebind or enable saved models.
The active legacy admin inventory stores a primary capability and the vision tag
in its scalar SQL columns. Catalog replacement validates every declaration and
rolls back the replacement on failure. New-user defaults read the typed catalog
and seed only configured model references, rather than every model of each
configured factory. User, tenant, membership, root folder, model linkage and
default model identities commit together.

MinerU, PaddleOCR and OpenDataLoader environment configuration is imported at
startup and registration, and when a parser explicitly needs an env fallback.
The importer uses the caller's transaction, creates linked provider/instance/model
identities, preserves edited instances and disabled registrations, and is
idempotent for unchanged credentials. GET model listings perform no imports.
PDF parsers accept the registered model ID; implicit selection prefers an
active OCR registration and honors an applicable OCR default. Resolution still checks tenant ownership and capability.
PaddleOCR uses an OCR candidate with zero tokens and keeps its typed algorithms,
PDF job lifecycle and independent parser initialization.

VolcEngine new structured credentials use a JSON string with `api_key` and optional
`endpoint_id`. The raw key form and persisted `ark_api_key` envelopes remain
accepted by discovery, verification and runtime. Conflicting key or endpoint aliases
are rejected without echoing their values. Chat and vision use an explicit endpoint
for the provider request while retaining the registered model name and ID;
embeddings use the registered model name. A blank PATCH key preserves stored
credentials and endpoint options.

## Provider websites

These links identify providers with registered local adapters. They are informational
websites; inference endpoints remain the `url`/`base_url` contract. A registered
adapter or static model declaration does not establish access to a paid model or
prove a vendor account's capabilities.

| Provider | Website |
| --- | --- |
| Anthropic | [https://www.anthropic.com](https://www.anthropic.com) |
| Astraflow | [https://astraflow.ucloud-global.com/en-us](https://astraflow.ucloud-global.com/en-us) |
| Astraflow-CN | [https://astraflow.ucloud.cn/](https://astraflow.ucloud.cn/) |
| Avian | [https://www.avian.io](https://www.avian.io) |
| Azure-OpenAI | [https://azure.microsoft.com/en-us/products/ai-services/openai-service](https://azure.microsoft.com/en-us/products/ai-services/openai-service) |
| BaiChuan | [https://www.baichuan-ai.com](https://www.baichuan-ai.com) |
| BaiduYiyan | [https://yiyan.baidu.com](https://yiyan.baidu.com) |
| Bedrock | [https://aws.amazon.com/bedrock/](https://aws.amazon.com/bedrock/) |
| Cohere | [https://cohere.com](https://cohere.com) |
| DeepSeek | [https://www.deepseek.com](https://www.deepseek.com) |
| Fish Audio | [https://fish.audio](https://fish.audio) |
| FuturMix | [https://futurmix.ai](https://futurmix.ai) |
| Gemini | [https://gemini.google.com](https://gemini.google.com) |
| Google Cloud | [https://cloud.google.com](https://cloud.google.com) |
| GPUStack | [https://gpustack.ai](https://gpustack.ai) |
| Groq | [https://groq.com](https://groq.com) |
| HuggingFace | [https://huggingface.co](https://huggingface.co) |
| Jina | [https://jina.ai](https://jina.ai) |
| LocalAI | [https://localai.io](https://localai.io) |
| LongCat | [https://longcat.chat](https://longcat.chat) |
| LM-Studio | [https://lmstudio.ai](https://lmstudio.ai) |
| MiniMax | [https://www.minimaxi.com](https://www.minimaxi.com) |
| MinerU | [https://mineru.net/](https://mineru.net/) |
| Mistral | [https://mistral.ai](https://mistral.ai) |
| ModelScope | [https://www.modelscope.cn](https://www.modelscope.cn) |
| Moonshot | [https://www.moonshot.cn](https://www.moonshot.cn) |
| NovitaAI | [https://novita.ai](https://novita.ai) |
| NVIDIA | [https://www.nvidia.com](https://www.nvidia.com) |
| Ollama | [https://ollama.com](https://ollama.com) |
| OpenAI | [https://openai.com](https://openai.com) |
| OpenRouter | [https://openrouter.ai](https://openrouter.ai) |
| Perplexity | [https://www.perplexity.ai](https://www.perplexity.ai) |
| Replicate | [https://replicate.com](https://replicate.com) |
| PPIO | [https://ppio.com](https://ppio.com) |
| SILICONFLOW | [https://siliconflow.cn](https://siliconflow.cn) |
| StepFun | [https://www.stepfun.com](https://www.stepfun.com) |
| Tencent Hunyuan | [https://hunyuan.tencent.com](https://hunyuan.tencent.com) |
| Tencent Cloud | [https://cloud.tencent.com](https://cloud.tencent.com) |
| TogetherAI | [https://www.together.ai](https://www.together.ai) |
| TokenPony | [https://tokenpony.cn](https://tokenpony.cn) |
| Tongyi-Qianwen | [https://tongyi.aliyun.com](https://tongyi.aliyun.com) |
| Upstage | [https://www.upstage.ai](https://www.upstage.ai) |
| VLLM | [https://vllm.ai](https://vllm.ai) |
| VolcEngine | [https://www.volcengine.com](https://www.volcengine.com) |
| Voyage AI | [https://www.voyageai.com](https://www.voyageai.com) |
| Xinference | [https://github.com/xorbitsai/inference](https://github.com/xorbitsai/inference) |
| XunFei Spark | [https://xinghuo.xfyun.cn](https://xinghuo.xfyun.cn) |
| xAI | [https://x.ai](https://x.ai) |
| ZHIPU-AI | [https://www.zhipuai.cn](https://www.zhipuai.cn) |
| DeepInfra | [https://deepinfra.com](https://deepinfra.com) |
| 302.AI | [https://302.ai](https://302.ai) |
| CometAPI | [https://cometapi.com](https://cometapi.com) |
| DeerAPI | [https://deerapi.com](https://deerapi.com) |
| Jiekou.AI | [https://jiekou.ai](https://jiekou.ai) |
