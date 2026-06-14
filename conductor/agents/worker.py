"""Worker agent: implements one task inside an isolated worktree."""

from __future__ import annotations

from pathlib import Path

from ..config import Config
from . import prompts
from .runner import WRITE_TOOLS, AgentResult, run_agent


async def implement_task(
    cfg: Config, worktree: Path, task: dict, project_summary: str
) -> AgentResult:
    return await run_agent(
        prompts.WORKER_PROMPT.format(
            title=task["title"],
            identifier=task.get("linear_identifier") or task["id"],
            description=task["description"],
            criteria=prompts.criteria_block(task["acceptance_criteria"]),
            project_summary=project_summary,
        ),
        system_prompt=prompts.WORKER_SYSTEM,
        cwd=worktree,
        model=cfg.worker_model,
        allowed_tools=WRITE_TOOLS,
        max_turns=120,
        effort=cfg.worker_effort,
    )


async def fix_findings(
    cfg: Config, worktree: Path, task: dict, findings: list[dict]
) -> AgentResult:
    return await run_agent(
        prompts.FIXER_PROMPT.format(
            title=task["title"],
            findings=prompts.findings_block(findings),
        ),
        system_prompt=prompts.WORKER_SYSTEM,
        cwd=worktree,
        model=cfg.worker_model,
        allowed_tools=WRITE_TOOLS,
        max_turns=80,
        effort=cfg.worker_effort,
    )
