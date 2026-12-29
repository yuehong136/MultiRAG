import base64
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

import tiktoken

from common.tokenizer_vocab import read_vocabulary


def _cl100k_encoder() -> tiktoken.Encoding:
    # Keep the cl100k_base definition in sync with the locked tiktoken_ext.openai_public.
    # Its registry loader can delete a bad cache and fetch the URL. Construct the
    # encoding directly from the verified bytes, even on a read-only deployment.
    _, table = read_vocabulary()
    ranks = {base64.b64decode(key, validate=True): int(rank) for key, rank in (line.split() for line in table.splitlines())}
    return tiktoken.Encoding(
        name="cl100k_base",
        pat_str=r"'(?i:[sdmt]|ll|ve|re)|[^\r\n\p{L}\p{N}]?+\p{L}++|\p{N}{1,3}+| ?[^\s\p{L}\p{N}]++[\r\n]*+|\s++$|\s*[\r\n]|\s+(?!\S)|\s",
        mergeable_ranks=ranks,
        special_tokens={"<|endoftext|>": 100257, "<|fim_prefix|>": 100258, "<|fim_middle|>": 100259, "<|fim_suffix|>": 100260, "<|endofprompt|>": 100276},
    )


encoder = _cl100k_encoder()


def num_tokens_from_string(string: str) -> int:
    """Returns the number of tokens in a text string."""
    try:
        code_list = encoder.encode(string)
        return len(code_list)
    except Exception:
        return 0


def embedding_token_count(value: object, previous: int = 0) -> int:
    """Check model or JSON usage before adding it to a document's INTEGER ledger."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or previous < 0 or value + previous > 2**31 - 1:
        raise ValueError("Invalid embedding token consumption")
    return previous + value


def cohere_meta_tokens(response: Any) -> int | None:
    """Cohere SDK represents V1 token counts as optional floats."""
    meta = getattr(response, "meta", None)
    tokens = getattr(meta, "tokens", None)
    prompt = getattr(tokens, "input_tokens", None)
    completion = getattr(tokens, "output_tokens", None)
    if prompt is None and completion is None:
        return None
    total = 0
    for value in (prompt, completion):
        if value is not None:
            total = embedding_token_count(value, total)
    return total


def total_token_count_from_response(resp):
    """
    Extract token count from LLM response in various formats.

    Handles None responses and different response structures from various LLM providers.
    Returns 0 if token count cannot be determined.
    """
    if resp is None:
        return 0

    try:
        if hasattr(resp, "usage") and hasattr(resp.usage, "total_tokens"):
            return resp.usage.total_tokens
    except Exception:
        pass

    try:
        if hasattr(resp, "usage_metadata") and hasattr(resp.usage_metadata, "total_tokens"):
            return resp.usage_metadata.total_tokens
    except Exception:
        pass

    try:
        if hasattr(resp, "meta") and hasattr(resp.meta, "billed_units") and hasattr(resp.meta.billed_units, "input_tokens"):
            return resp.meta.billed_units.input_tokens
    except Exception:
        pass

    if isinstance(resp, dict) and "usage" in resp and "total_tokens" in resp["usage"]:
        try:
            return resp["usage"]["total_tokens"]
        except Exception:
            pass

    if isinstance(resp, dict) and "usage" in resp and "input_tokens" in resp["usage"] and "output_tokens" in resp["usage"]:
        try:
            return resp["usage"]["input_tokens"] + resp["usage"]["output_tokens"]
        except Exception:
            pass

    if isinstance(resp, dict) and "meta" in resp and "tokens" in resp["meta"] and "input_tokens" in resp["meta"]["tokens"] and "output_tokens" in resp["meta"]["tokens"]:
        try:
            return resp["meta"]["tokens"]["input_tokens"] + resp["meta"]["tokens"]["output_tokens"]
        except Exception:
            pass
    return 0


class ChatTokens(int):
    """Carry the provider split on the driver's integer result, never on a shared model."""

    prompt: int
    completion: int
    calls: int

    def __new__(cls, total: int, prompt: int = 0, completion: int = 0) -> "ChatTokens":
        result = super().__new__(cls, total)
        result.calls = int(total > 0)
        result.prompt, result.completion = (prompt, completion) if prompt + completion == total else (0, 0)
        return result

    def plus(self, other: int) -> "ChatTokens":
        result = ChatTokens(self + other, self.prompt + getattr(other, "prompt", 0), self.completion + getattr(other, "completion", 0))
        result.calls = self.calls + (other.calls if isinstance(other, ChatTokens) else int(other > 0))
        return result


class ChatStreamFailure(str):
    """Preserve incurred usage even when a consumer stops at the error frame."""

    tokens: ChatTokens

    def __new__(cls, message: str, tokens: ChatTokens) -> "ChatStreamFailure":
        result = super().__new__(cls, message)
        result.tokens = tokens
        return result


def chat_tokens_from_response(response: Any) -> ChatTokens:
    """Read a provider snapshot, including usage-only final streaming chunks."""
    usage = response.get("usage") if isinstance(response, dict) else getattr(response, "usage", None)
    native_metadata = usage is None
    if native_metadata:
        usage = response.get("usage_metadata") if isinstance(response, dict) else getattr(response, "usage_metadata", None)
        if usage is None:
            return ChatTokens(0)

    def read(*names: str) -> int | None:
        for name in names:
            value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                continue
            try:
                count = int(value)
            except ValueError:
                continue
            if count >= 0:
                return count
        return None

    if native_metadata:
        # Only native Gemini counts tool inputs and thoughts separately.
        prompt = read("prompt_token_count")
        completion = read("candidates_token_count")
        total = read("total_token_count")
        if (tool := read("tool_use_prompt_token_count")) is not None:
            prompt = (prompt or 0) + tool
        if (thoughts := read("thoughts_token_count")) is not None:
            completion = (completion or 0) + thoughts
    else:
        prompt = read("prompt_tokens", "input_tokens", "promptTokens", "inputTokens")
        completion = read("completion_tokens", "output_tokens", "completionTokens", "outputTokens")
        total = read("total_tokens", "totalTokens")
    if prompt is None and completion is None and total is None:
        return ChatTokens(0)
    # A reported zero is a real snapshot. Missing usage has no call to
    # report and can still fall back to a content estimate in a stream.
    tokens = ChatTokens(total or (prompt or 0) + (completion or 0), prompt or 0, completion or 0)
    tokens.calls = 1
    return tokens


@dataclass
class AgentRunUsage:
    tenant_id: str | None
    session_id: str | None
    user_id: str | None
    _counts: dict[str, int] = field(default_factory=lambda: {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "calls": 0})
    _lock: Lock = field(default_factory=Lock)

    def record(self, prompt: int, completion: int, total: int, *, calls: int = 1) -> None:
        # Parallel tools can run in different threads sharing the same copied context.
        with self._lock:
            self._counts["prompt_tokens"] += prompt
            self._counts["completion_tokens"] += completion
            self._counts["total_tokens"] += total
            self._counts["calls"] += calls

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return self._counts.copy()


agent_run_usage: ContextVar[AgentRunUsage | None] = ContextVar("agent_run_usage", default=None)


def truncate_for_embedding(text: str, max_tokens: int | None) -> str:
    """Reserve model overhead only if the supplied context is large enough."""
    limit = max_tokens if max_tokens is not None and max_tokens > 0 else 8192
    budget = limit - 10 if limit > 10 else limit
    return truncate_embedding_input(text, budget)


def truncate_embedding_input(text: str, budget: int, *, model: str = "", index: int = 0) -> str:
    """Use an exact token budget and never return an incomplete code point."""
    if budget < 1:
        raise ValueError("Embedding token budget must be positive")
    if len(text.encode("utf-8")) <= budget:
        return text
    tokens = encoder.encode_ordinary(text)
    if len(tokens) <= budget:
        return text
    if model:
        logging.debug("Embedding input truncated: model=%s input_index=%d original_tokens=%d target_tokens=%d", model, index, len(tokens), budget)
    # Tokenization may change at the new end of a string. Recheck the decoded
    # prefix, including when the last token ended halfway through a character.
    end = budget
    while end:
        prefix = encoder.decode_bytes(tokens[:end]).decode("utf-8", errors="ignore")
        if not prefix:
            break
        if len(encoder.encode_ordinary(prefix)) <= budget:
            return prefix
        end -= 1
    raise ValueError("Embedding limit cannot fit the first character")


def truncate(string: str, max_len: int) -> str:
    """Returns truncated text if the length of text exceed max_len."""
    return encoder.decode(encoder.encode(string)[:max_len])
