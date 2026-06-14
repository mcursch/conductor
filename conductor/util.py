"""Small shared helpers."""

from __future__ import annotations

import json
import re


def slugify(text: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_len].rstrip("-") or "task"


def extract_json(text: str):
    """Pull the first JSON value out of an agent's reply.

    Agents are instructed to answer with a fenced ```json block, but this
    tolerates bare JSON and surrounding prose as well.
    """
    candidates: list[str] = []
    for match in re.finditer(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL):
        candidates.append(match.group(1))
    candidates.append(text)

    decoder = json.JSONDecoder()
    for candidate in candidates:
        # Decode only from the FIRST opening bracket of the candidate — the
        # intended top-level value. If that value is truncated (e.g. the agent
        # hit the output limit mid-array), this fails cleanly rather than
        # grabbing a smaller well-formed fragment from inside a string (like a
        # `["tests"]` embedded in a description), which would silently return the
        # wrong shape. A clean failure lets the caller retry.
        starts = [i for i in (candidate.find("["), candidate.find("{")) if i != -1]
        if not starts:
            continue
        try:
            value, _ = decoder.raw_decode(candidate[min(starts):])
            return value
        except json.JSONDecodeError:
            continue
    raise ValueError(f"No JSON value found in agent output:\n{text[:2000]}")
