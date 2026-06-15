"""`conductor audit`: scan a repo and report what's broken / unfinished / buggy.

Fans out one read-only auditor agent per lens (breakage, missing, bugs), each
grounding its findings by running the project's tests/build, then merges and
renders a report. Read-only — it never writes to the repo's code or git.
"""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
from collections.abc import Callable

from .agents import auditor, prompts
from .config import Config

log = logging.getLogger("conductor")

_SEVERITY_ORDER = {"blocker": 0, "major": 1, "minor": 2}

# Short labels for the live progress display (one chip per work unit).
_LENS_LABELS = {
    "breakage": "🔴 Breakage",
    "incomplete": "🧩 Completeness",
    "bugs": "🐛 Bugs & security",
    "todo": "📝 TODO scan",
}
# Rough turn count a lens takes, used only to animate its progress chunk while
# it runs. The chunk caps below 100% until the lens actually completes.
_EXPECTED_TURNS = 25
_CATEGORY_TITLES = {
    "breakage": "🔴 Currently broken",
    "missing": "🧩 Unfinished / needs implementing",
    "todo": "📝 TODO / FIXME comments",
    "bug": "🐛 Likely bugs & security",
    "quality": "✨ Quality",
}

# Deterministic TODO scan — guarantees every marker comment is captured, rather
# than relying on an agent to spot them all.
_TODO_MARKERS = ("TODO", "FIXME", "HACK", "XXX")
_TODO_RE = re.compile(r"\b(TODO|FIXME|HACK|XXX)\b")  # case-sensitive: skip prose
_MAX_TODOS = 60


def scan_todos(repo_path) -> list[dict]:
    """Find TODO/FIXME/HACK/XXX comments in tracked files via `git grep`."""
    try:
        proc = subprocess.run(
            ["git", "grep", "-n", "-I", "-E", "|".join(_TODO_MARKERS)],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
        )
    except Exception:
        return []

    findings = []
    for line in proc.stdout.splitlines():
        parts = line.split(":", 2)  # path:lineno:content
        if len(parts) < 3:
            continue
        path, lineno, content = parts
        m = _TODO_RE.search(content)
        if not m:
            continue
        marker = m.group(1)
        text = content.strip()
        if len(text) > 200:
            text = text[:200] + "…"
        findings.append({
            "category": "todo",
            "severity": "major" if marker == "FIXME" else "minor",
            "file": f"{path}:{lineno}",
            "title": f"{marker}: {text[:80]}",
            "detail": text,
            "suggestion": "Implement what the comment describes and remove the marker.",
        })
        if len(findings) >= _MAX_TODOS:
            log.info("TODO scan hit the cap of %d; more may exist.", _MAX_TODOS)
            break
    return findings


async def run_audit(
    cfg: Config,
    on_progress: Callable[[list[dict], dict], None] | None = None,
) -> dict:
    """Audit the repo across all lenses, merging findings and the TODO scan.

    Findings stream in as each unit of work completes rather than all at once:
    `on_progress(findings_so_far, progress)` is called whenever a lens starts,
    advances a turn, or finishes — letting a caller surface results live and
    drive a progress bar. `progress` is {"percent": int, "lenses": [...]}, where
    each lens carries its key/label/status/turns/found. The TODO scan runs first
    so its results appear instantly; the agent lenses run concurrently and land
    independently. The return value is unchanged: {"findings": [...], "cost": ...}.
    """
    dims = prompts.AUDIT_DIMENSIONS
    log.info(
        "Auditing %s across %d lenses with %s ...",
        cfg.repo_path.name,
        len(dims),
        cfg.auditor_model,
    )

    # One progress unit per agent lens plus the deterministic TODO scan.
    units: dict[str, dict] = {
        d["key"]: {"key": d["key"], "status": "pending", "turns": 0, "found": 0}
        for d in dims
    }
    units["todo"] = {"key": "todo", "status": "pending", "turns": 0, "found": 0}

    # Findings keyed by source so a unit can update its own slice in place.
    findings_by_source: dict[str, list[dict]] = {}

    def merged_findings() -> list[dict]:
        out: list[dict] = []
        for v in findings_by_source.values():
            out.extend(v)
        out.sort(
            key=lambda f: (_SEVERITY_ORDER.get(f.get("severity"), 3), f.get("file", ""))
        )
        return out

    def percent() -> int:
        frac = 0.0
        for u in units.values():
            if u["status"] == "done":
                frac += 1.0
            elif u["status"] == "running":
                frac += min(u["turns"] / _EXPECTED_TURNS, 0.9)
        return int(100 * frac / len(units))

    def push() -> None:
        if on_progress is None:
            return
        lenses = [
            {**units[k], "label": _LENS_LABELS.get(k, k)}
            for k in list(units)
        ]
        on_progress(merged_findings(), {"percent": percent(), "lenses": lenses})

    # TODO scan: deterministic and instant, so it surfaces before any agent.
    units["todo"]["status"] = "running"
    push()
    todos = scan_todos(cfg.repo_path)
    if todos:
        log.info("TODO scan found %d marker comment(s).", len(todos))
    findings_by_source["todo"] = todos
    units["todo"].update(status="done", found=len(todos))
    push()

    def on_turn(key: str, n: int) -> None:
        units[key]["turns"] = n
        push()

    async def run_lens(d: dict) -> float:
        units[d["key"]]["status"] = "running"
        push()
        found, c = await auditor.audit_dimension(
            cfg, d, on_turn=lambda n, key=d["key"]: on_turn(key, n)
        )
        findings_by_source[d["key"]] = found
        units[d["key"]].update(status="done", found=len(found))
        push()
        return c

    cost = 0.0
    for task in asyncio.as_completed([run_lens(d) for d in dims]):
        cost += await task

    return {"findings": merged_findings(), "cost": cost}


def finding_to_task(finding: dict) -> dict:
    """Turn one audit finding into a fix task for the build pipeline."""
    file = finding.get("file", "-")
    parts = [finding.get("detail", "").strip()]
    if finding.get("suggestion"):
        parts.append(f"Suggested fix: {finding['suggestion'].strip()}")
    if file and file != "-":
        parts.append(f"Relevant file: {file}")
    description = "\n\n".join(p for p in parts if p) or "Resolve the audit finding."

    cat = finding.get("category")
    if cat == "breakage":
        criteria = ["The previously failing test/build now passes", "No existing tests regress"]
    elif cat == "todo":
        criteria = [
            "What the TODO/FIXME describes is implemented",
            "The marker comment is removed",
            "Existing tests still pass",
        ]
    else:
        criteria = [
            "The described issue is resolved",
            "Existing tests still pass; add a test if appropriate",
        ]
    return {
        "title": (finding.get("title") or "Fix audit finding")[:120],
        "description": description,
        "acceptance_criteria": criteria,
    }


def render_markdown(repo_name: str, findings: list[dict]) -> str:
    lines = [f"# Conductor audit — {repo_name}", ""]
    if not findings:
        lines.append("No flaws found across breakage, completeness, and bug lenses. 🎉")
        return "\n".join(lines) + "\n"

    counts = {}
    for f in findings:
        counts[f.get("severity", "?")] = counts.get(f.get("severity", "?"), 0) + 1
    summary = ", ".join(
        f"{counts[s]} {s}" for s in ("blocker", "major", "minor") if s in counts
    )
    lines.append(f"**{len(findings)} findings** ({summary})")
    lines.append("")

    by_cat: dict[str, list[dict]] = {}
    for f in findings:
        by_cat.setdefault(f.get("category", "other"), []).append(f)

    for cat, items in by_cat.items():
        lines.append(f"## {_CATEGORY_TITLES.get(cat, cat)} ({len(items)})")
        lines.append("")
        for f in items:
            sev = f.get("severity", "?")
            file = f.get("file", "-")
            lines.append(f"- **[{sev}] {f.get('title', '')}** — `{file}`")
            if f.get("detail"):
                lines.append(f"  - {f['detail']}")
            if f.get("suggestion"):
                lines.append(f"  - _Fix:_ {f['suggestion']}")
        lines.append("")
    return "\n".join(lines) + "\n"
