"""Recognize and redact retired personnel inputs still present in saved workflows."""

import re
from typing import Any

PERSONDATA_REDACTED_VALUE = "[PERSON_DATA_DECRYPTED]"
_PERSONDATA_TYPE_RE = re.compile(r"[\s_-]+")


def is_persondata_input(input_spec: Any) -> bool:
    if not isinstance(input_spec, dict):
        return False

    input_type = input_spec.get("type")
    if not isinstance(input_type, str):
        return False

    return _PERSONDATA_TYPE_RE.sub("", input_type).lower() == "persondata"


def redact_persondata_inputs(value: Any) -> Any:
    if isinstance(value, dict):
        copied = {}
        for key, item in value.items():
            if key == "value" and is_persondata_input(value):
                copied[key] = PERSONDATA_REDACTED_VALUE
            else:
                copied[key] = redact_persondata_inputs(item)
        return copied

    if isinstance(value, list):
        return [redact_persondata_inputs(item) for item in value]

    return value
