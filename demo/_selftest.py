"""Quick non-interactive check that the demo streams correctly."""
import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace

import streaming_audit_demo as d
from conductor.agents import auditor
from conductor.audit import run_audit

tmp = tempfile.mkdtemp(prefix="conductor-selftest-")
repo = Path(tmp)
d.build_fixture_repo(repo)
auditor.audit_dimension = d.make_fake_audit_dimension(speed=8.0)
cfg = SimpleNamespace(repo_path=repo, auditor_model="demo")

snapshots = []
def on_progress(findings, progress):
    snapshots.append((progress["percent"], len(findings),
                      tuple(l["status"] for l in progress["lenses"])))

result = asyncio.run(run_audit(cfg, on_progress=on_progress))

percents = [s[0] for s in snapshots]
counts = [s[1] for s in snapshots]
print(f"progress callbacks: {len(snapshots)}")
print(f"percent path: {percents[0]} -> ... -> {percents[-1]} (max {max(percents)})")
print(f"findings count path: first={counts[0]} ... last={counts[-1]}")
print(f"distinct finding counts seen (incremental): {sorted(set(counts))}")
print(f"final findings: {len(result['findings'])}, cost ~${result['cost']:.2f}")

# Assertions
assert len(snapshots) >= 8, "expected many incremental updates"
assert any(c >= 1 for c in counts[:3]), "TODO scan should surface findings almost immediately"
assert len(set(counts)) >= 3, "findings should grow in steps as lenses land"
assert max(percents) >= 95, "progress should approach 100%"
assert counts[-1] == len(result["findings"]), "last snapshot == final"
cats = {f["category"] for f in result["findings"]}
assert {"breakage", "missing", "bug", "todo"} <= cats, f"missing categories: {cats}"
print("\nALL CHECKS PASSED")

import shutil
shutil.rmtree(tmp, ignore_errors=True)
