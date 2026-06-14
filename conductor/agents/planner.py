"""Planner agent: repo analysis -> epics; approved epic -> subtasks."""

from __future__ import annotations

from pathlib import Path

from ..config import Config
from ..util import extract_json
from . import prompts
from .runner import READ_ONLY_TOOLS, run_agent

MAX_EPICS = 6
MIN_TASKS, MAX_TASKS = 2, 6


async def analyze_and_propose_epics(cfg: Config) -> tuple[str, list[dict], float]:
    """Returns (project_summary, epics, cost_usd)."""
    spec_section = ""
    if cfg.spec_path:
        spec_text = Path(cfg.spec_path).read_text(encoding="utf-8")
        spec_section = prompts.SPEC_SECTION.format(spec=spec_text)

    result = await run_agent(
        prompts.ANALYZE_AND_EPICS_PROMPT.format(
            spec_section=spec_section, max_epics=MAX_EPICS
        ),
        system_prompt=prompts.PLANNER_SYSTEM,
        cwd=cfg.repo_path,
        model=cfg.planner_model,
        allowed_tools=READ_ONLY_TOOLS,
        max_turns=60,
        effort=cfg.planner_effort,
    )
    data = extract_json(result.text)
    if not isinstance(data, dict) or "epics" not in data:
        raise ValueError(f"Planner returned unexpected shape: {result.text[:500]}")
    return data.get("project_summary", ""), data["epics"], result.cost_usd


DECOMPOSE_RETRY = (
    "\n\nIMPORTANT: your previous response could not be parsed (likely truncated "
    "or wrapped in prose). Respond with ONLY one compact ```json array and nothing "
    "else. Keep each description to 2-3 sentences with NO code, file contents, or "
    "config snippets."
)


async def decompose_epic(cfg: Config, project_summary: str, epic: dict) -> tuple[list[dict], float]:
    """Returns (tasks, cost_usd). Retries once if the JSON can't be parsed."""
    base_prompt = prompts.DECOMPOSE_PROMPT.format(
        project_summary=project_summary,
        epic_title=epic["title"],
        epic_summary=epic["summary"],
        min_tasks=MIN_TASKS,
        max_tasks=MAX_TASKS,
    )
    total_cost = 0.0
    last_text = ""
    for attempt in range(2):
        result = await run_agent(
            base_prompt + (DECOMPOSE_RETRY if attempt else ""),
            system_prompt=prompts.PLANNER_SYSTEM,
            cwd=cfg.repo_path,
            model=cfg.decomposer_model,
            allowed_tools=READ_ONLY_TOOLS,
            max_turns=30,
            effort=cfg.decomposer_effort,
        )
        total_cost += result.cost_usd
        last_text = result.text
        try:
            data = extract_json(result.text)
        except ValueError:
            continue
        if isinstance(data, list):
            return data, total_cost
    raise ValueError(
        f"Decomposer returned unparseable output after 2 attempts: {last_text[:500]}"
    )
