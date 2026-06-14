"""Reviewer agent: fresh-context review of a branch against its task."""

from __future__ import annotations

from pathlib import Path

from ..config import Config
from ..util import extract_json
from . import prompts
from .runner import READ_ONLY_TOOLS, run_agent


async def review_task(
    cfg: Config, worktree: Path, task: dict, base_ref: str
) -> tuple[dict, float]:
    """Returns (verdict, cost). verdict = {approved, summary, findings}."""
    result = await run_agent(
        prompts.REVIEWER_PROMPT.format(
            title=task["title"],
            description=task["description"],
            criteria=prompts.criteria_block(task["acceptance_criteria"]),
            base_ref=base_ref,
        ),
        system_prompt=prompts.REVIEWER_SYSTEM,
        cwd=worktree,
        model=cfg.reviewer_model,
        allowed_tools=READ_ONLY_TOOLS,
        max_turns=80,
        effort=cfg.reviewer_effort,
    )
    verdict = extract_json(result.text)
    if not isinstance(verdict, dict) or "approved" not in verdict:
        raise ValueError(f"Reviewer returned unexpected shape: {result.text[:500]}")
    verdict.setdefault("summary", "")
    verdict.setdefault("findings", [])
    return verdict, result.cost_usd
