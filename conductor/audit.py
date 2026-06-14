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

from .agents import auditor, prompts
from .config import Config

log = logging.getLogger("conductor")

_SEVERITY_ORDER = {"blocker": 0, "major": 1, "minor": 2}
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


async def run_audit(cfg: Config) -> dict:
    dims = prompts.AUDIT_DIMENSIONS
    log.info(
        "Auditing %s across %d lenses with %s ...",
        cfg.repo_path.name,
        len(dims),
        cfg.auditor_model,
    )
    results = await asyncio.gather(*(auditor.audit_dimension(cfg, d) for d in dims))

    findings: list[dict] = []
    cost = 0.0
    for found, c in results:
        findings.extend(found)
        cost += c

    # Deterministic TODO scan (free — no agent), merged alongside the lenses.
    todos = scan_todos(cfg.repo_path)
    if todos:
        log.info("TODO scan found %d marker comment(s).", len(todos))
    findings.extend(todos)

    findings.sort(
        key=lambda f: (_SEVERITY_ORDER.get(f.get("severity"), 3), f.get("file", ""))
    )
    return {"findings": findings, "cost": cost}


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
