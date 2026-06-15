"""One-shot agent execution on top of the Claude Agent SDK.

Each call to run_agent() spawns an independent Claude Code session (its own
context window) in the given working directory and returns the final text.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TextBlock,
    query,
)

# Tool sets by role. Tools listed in allowed_tools run without permission
# prompts, which is what makes unattended operation possible.
READ_ONLY_TOOLS = ["Read", "Glob", "Grep", "Bash"]
WRITE_TOOLS = ["Read", "Glob", "Grep", "Bash", "Write", "Edit"]


@dataclass
class AgentResult:
    text: str             # final answer (ResultMessage.result, or last text block)
    cost_usd: float
    num_turns: int
    is_error: bool


async def run_agent(
    prompt: str,
    *,
    system_prompt: str,
    cwd: Path,
    model: str,
    allowed_tools: list[str],
    max_turns: int | None = None,
    effort: str | None = None,
    on_turn: Callable[[int], None] | None = None,
) -> AgentResult:
    options = ClaudeAgentOptions(
        system_prompt=system_prompt,
        cwd=str(cwd),
        model=model,
        allowed_tools=allowed_tools,
        permission_mode="acceptEdits",
        max_turns=max_turns,
        effort=effort,  # "low".."max"; lower = faster, less reasoning per turn
        setting_sources=[],  # ignore target repo's .claude settings for determinism
    )

    last_text = ""
    turns = 0
    result: ResultMessage | None = None
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, AssistantMessage):
            turns += 1
            for block in message.content:
                if isinstance(block, TextBlock) and block.text.strip():
                    last_text = block.text
            if on_turn is not None:
                on_turn(turns)
        elif isinstance(message, ResultMessage):
            result = message

    return AgentResult(
        text=(result.result if result and result.result else last_text),
        cost_usd=(result.total_cost_usd or 0.0) if result else 0.0,
        num_turns=result.num_turns if result else 0,
        is_error=result.is_error if result else True,
    )
