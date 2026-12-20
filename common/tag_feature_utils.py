import ast
import json
import math


def parse_tag_features(raw, *, allow_json_string=True, allow_python_literal=False):
    if raw is None:
        return {}

    parsed = raw
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return {}

        parsed = None
        if allow_json_string:
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None

        if parsed is None and allow_python_literal:
            try:
                parsed = ast.literal_eval(raw)
            except Exception:
                parsed = None

        if parsed is None:
            return {}
    elif not isinstance(raw, dict):
        return {}

    if not isinstance(parsed, dict):
        return {}

    cleaned = {}
    for key, value in parsed.items():
        if not isinstance(key, str):
            continue
        key = key.strip()
        if not key:
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and math.isfinite(float(value)):
            cleaned[key] = float(value)
    return cleaned


def validate_tag_features(raw: object) -> dict[str, float] | None:
    if raw is None:
        return None

    if not isinstance(raw, dict):
        raise ValueError("must be an object mapping string tags to finite numeric scores")

    cleaned = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise ValueError("keys must be strings")
        key = key.strip()
        if not key:
            raise ValueError("keys must be non-empty strings")
        message = "values must be finite numbers greater than 0"
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(message)
        try:
            numeric = float(value)
        except OverflowError as exc:
            raise ValueError(message) from exc
        if not math.isfinite(numeric) or numeric <= 0:
            raise ValueError(message)
        cleaned[key] = numeric

    return cleaned
