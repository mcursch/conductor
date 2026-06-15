"""Auditor agent: read-only health check of a repo along one focus lens."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ..config import Config
from ..util import extract_json
from . import prompts
from .runner import READ_ONLY_TOOLS, run_agent


async def audit_dimension(
    cfg: Config,
    dimension: dict,
    on_turn: Callable[[int], None] | None = None,
) -> tuple[list[dict], float]:
    """Run one audit lens. Returns (findings, cost_usd). Never raises — a lens
    that can't be parsed contributes no findings rather than failing the audit.

    `on_turn(n)` is called with the running turn count as the agent works, so
    callers can surface live progress during the multi-minute lens run."""
    spec_section = ""
    if cfg.spec_path:
        spec_text = Path(cfg.spec_path).read_text(encoding="utf-8")
        spec_section = prompts.SPEC_SECTION.format(spec=spec_text)

    base_prompt = prompts.AUDIT_PROMPT.format(
        spec_section=spec_section,
        focus=dimension["focus"],
        category=dimension["category"],
    )
    total_cost = 0.0
    for attempt in range(2):
        result = await run_agent(
            base_prompt + (prompts.AUDIT_RETRY if attempt else ""),
            system_prompt=prompts.AUDITOR_SYSTEM,
            cwd=cfg.repo_path,
            model=cfg.auditor_model,
            allowed_tools=READ_ONLY_TOOLS,
            max_turns=60,
            effort=cfg.auditor_effort,
            on_turn=on_turn,
        )
        total_cost += result.cost_usd
        try:
            data = extract_json(result.text)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("findings"), list):
            # Stamp the dimension's category in case the model omitted it.
            for f in data["findings"]:
                f.setdefault("category", dimension["category"])
            return data["findings"], total_cost
    return [], total_cost
