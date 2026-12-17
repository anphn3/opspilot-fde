"""Tolerant extraction of the JSON object a model was asked to return (fences, prose, trailing text)."""

from __future__ import annotations

import json
import re
from typing import Any

from opspilot.core.errors import LLMOutputError

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def extract_json_object(text: str) -> dict[str, Any]:
    candidates: list[str] = [match.group(1) for match in _FENCE.finditer(text)]
    candidates.append(text)
    decoder = json.JSONDecoder()
    for candidate in candidates:
        start = candidate.find("{")
        while start != -1:
            try:
                value, _ = decoder.raw_decode(candidate, start)
            except json.JSONDecodeError:
                start = candidate.find("{", start + 1)
                continue
            if isinstance(value, dict):
                return value
            start = candidate.find("{", start + 1)
    raise LLMOutputError("model output did not contain a JSON object", details={"excerpt": text[:200]})
