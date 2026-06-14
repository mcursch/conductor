"""Conflict-resolver agent: edits conflicted files during a rebase."""

from __future__ import annotations

from pathlib import Path

from ..config import Config
from . import prompts
from .runner import WRITE_TOOLS, AgentResult, run_agent


async def resolve_conflicts(
    cfg: Config, worktree: Path, branch: str, base: str, files: list[str]
) -> AgentResult:
    return await run_agent(
        prompts.RESOLVER_PROMPT.format(
            branch=branch,
            base=base,
            files="\n".join(f"- {f}" for f in files) or "(none listed)",
        ),
        system_prompt=prompts.RESOLVER_SYSTEM,
        cwd=worktree,
        model=cfg.worker_model,
        allowed_tools=WRITE_TOOLS,
        max_turns=60,
        effort=cfg.worker_effort,
    )
