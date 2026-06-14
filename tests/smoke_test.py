"""Offline smoke test: imports, helpers, state store, dashboard API.

Run: .venv/bin/python tests/smoke_test.py
(No agents are spawned and no network calls are made.)
"""

import pathlib
import tempfile

from conductor import config, gitops, github_api, linear_client, pipeline, state, util  # noqa: F401
from conductor.agents import planner, prompts, reviewer, runner, worker  # noqa: F401
from conductor.dashboard import server


def test_util():
    assert util.extract_json('blah ```json\n{"a": [1,2]}\n``` end') == {"a": [1, 2]}
    assert util.extract_json('prefix [{"x": 1}] suffix') == [{"x": 1}]
    assert util.slugify("Fix the API: rate-limit bug!!") == "fix-the-api-rate-limit-bug"

    # Truncated array (agent hit the output limit) must fail cleanly, NOT return
    # a smaller fragment like ["tests"] embedded in a string. See the decomposer
    # truncation bug.
    truncated = '```json\n[\n  {"title": "x", "description": "set testpaths=[\\"tests\\"], async'
    raised = False
    try:
        util.extract_json(truncated)
    except ValueError:
        raised = True
    assert raised, "truncated JSON should raise, not return an inner fragment"


def test_state_and_dashboard():
    from fastapi.testclient import TestClient

    with tempfile.TemporaryDirectory() as d:
        st = state.StateStore(pathlib.Path(d) / "t.db")
        rid = st.create_run("/tmp/repo")
        st.add_epics(rid, [{"title": "E1", "summary": "s", "rationale": "r"}])
        epic = st.list_epics(rid)[0]
        tid = st.add_task(
            rid, epic["id"], {"title": "T1", "description": "d", "acceptance_criteria": ["c1"]}
        )
        st.update_task(tid, status="pr_open", pr_url="http://x", pr_number=7)
        st.add_task_cost(tid, 0.5)
        st.add_task_cost(tid, 0.25)
        task = st.get_task(tid)
        assert task["status"] == "pr_open" and task["pr_number"] == 7
        assert abs(task["cost_usd"] - 0.75) < 1e-9
        assert task["acceptance_criteria"] == ["c1"]
        st.update_meta(rid, project_summary="hello")
        assert st.get_run(rid)["meta"]["project_summary"] == "hello"

        client = TestClient(server.create_app(st, rid))
        data = client.get("/api/state").json()
        assert data["run"]["phase"] == "planning"
        assert data["epics"][0]["title"] == "E1"
        assert data["tasks"][0]["title"] == "T1"
        assert "<title>Conductor</title>" in client.get("/").text

        # approval flow: decision + start gate
        st.set_phase(rid, "awaiting_approval")
        r = client.post(f"/api/epics/{epic['id']}/decision", json={"decision": "approved"})
        assert r.status_code == 200
        r = client.post("/api/start")
        assert r.status_code == 200
        assert st.get_run(rid)["phase"] == "approved"


def test_spec_discovery():
    with tempfile.TemporaryDirectory() as d:
        repo = pathlib.Path(d)
        assert config.discover_spec(repo) is None  # nothing present

        (repo / "PROJECT.md").write_text("# spec")
        assert config.discover_spec(repo) == (repo / "PROJECT.md").resolve()

        (repo / "CONDUCTOR.md").write_text("# spec")  # higher priority
        assert config.discover_spec(repo).name == "CONDUCTOR.md"

        (repo / ".conductor").mkdir()
        (repo / ".conductor" / "spec.md").write_text("# spec")  # highest priority
        assert config.discover_spec(repo).match("*/.conductor/spec.md")


def test_cleanup_endpoints():
    from fastapi.testclient import TestClient

    with tempfile.TemporaryDirectory() as d:
        st = state.StateStore(pathlib.Path(d) / "t.db")
        rid = st.create_run("/tmp/repo")
        client = TestClient(server.create_app(st, rid))

        # Not awaiting cleanup yet -> rejected
        assert client.post("/api/cleanup").status_code == 409

        st.set_phase(rid, "awaiting_cleanup")
        assert client.post("/api/cleanup").status_code == 200
        assert st.get_run(rid)["meta"].get("cleanup_requested") is True

        # finish path on a second run
        rid2 = st.create_run("/tmp/repo")
        client2 = TestClient(server.create_app(st, rid2))
        st.set_phase(rid2, "awaiting_cleanup")
        assert client2.post("/api/finish").status_code == 200
        assert st.get_run(rid2)["meta"].get("cleanup_skipped") is True

        # standalone cleanup targets the most recent run by default
        assert st.latest_run_id() == rid2


def test_find_free_port():
    import socket

    from conductor.dashboard.server import find_free_port

    # Occupy a port, then confirm the finder skips it.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        busy = s.getsockname()[1]
        s.listen(1)
        got = find_free_port(busy)
        assert got > busy, (busy, got)


def test_audit_render():
    from conductor.audit import render_markdown

    assert "🎉" in render_markdown("demo", [])  # empty = clean
    md = render_markdown(
        "demo",
        [
            {"category": "breakage", "severity": "blocker", "file": "app.py",
             "title": "Import error", "detail": "x", "suggestion": "y"},
            {"category": "missing", "severity": "major", "file": "api.py",
             "title": "Stub handler", "detail": "x", "suggestion": "y"},
        ],
    )
    assert "Currently broken" in md and "needs implementing" in md
    assert "Import error" in md and "`app.py`" in md
    assert "1 blocker" in md and "1 major" in md


def test_finding_to_task():
    from conductor.audit import finding_to_task

    t = finding_to_task(
        {"category": "breakage", "severity": "blocker", "file": "app.py",
         "title": "Import error in app.py", "detail": "module X missing",
         "suggestion": "add X to deps"}
    )
    assert t["title"] == "Import error in app.py"
    assert "module X missing" in t["description"] and "add X to deps" in t["description"]
    assert "app.py" in t["description"]
    assert isinstance(t["acceptance_criteria"], list) and t["acceptance_criteria"]
    # breakage gets the "now passes" criterion
    assert any("passes" in c for c in t["acceptance_criteria"])


def test_todo_scan():
    import subprocess

    from conductor.audit import scan_todos

    with tempfile.TemporaryDirectory() as d:
        repo = pathlib.Path(d)
        subprocess.run(["git", "init", "-q"], cwd=repo)
        (repo / "a.py").write_text("# TODO: x\nx=1  # FIXME y\n# lowercase todo prose\n")
        subprocess.run(["git", "add", "-A"], cwd=repo)
        todos = scan_todos(repo)
        assert any("TODO" in t["title"] for t in todos)
        assert any("FIXME" in t["title"] and t["severity"] == "major" for t in todos)
        assert all(t["category"] == "todo" for t in todos)
        assert not any("lowercase todo prose" in t["detail"] for t in todos)


def test_audit_dashboard():
    from fastapi.testclient import TestClient

    with tempfile.TemporaryDirectory() as d:
        st = state.StateStore(pathlib.Path(d) / "t.db")
        rid = st.create_run("/tmp/repo")
        client = TestClient(server.create_app(st, rid))
        assert "<title>Conductor · Audit</title>" in client.get("/audit").text
        assert client.get("/api/audit").json()["done"] is False
        st.update_meta(rid, audit={
            "findings": [{"category": "bug", "severity": "major", "title": "t"}],
            "cost": 0.1, "repo": "demo", "done": True,
        })
        a = client.get("/api/audit").json()
        assert a["done"] and a["repo"] == "demo" and len(a["findings"]) == 1


def test_rebase_plumbing():
    """Drive a real rebase conflict through the gitops helpers (no agents)."""
    from conductor import gitops

    with tempfile.TemporaryDirectory() as d:
        repo = pathlib.Path(d)
        gitops.run_git(["init", "-q"], repo)
        gitops.run_git(["symbolic-ref", "HEAD", "refs/heads/main"], repo)
        (repo / "f.txt").write_text("line A\n")
        gitops.commit_all(repo, "base")

        gitops.run_git(["checkout", "-q", "-b", "feature"], repo)
        (repo / "f.txt").write_text("line FEATURE\n")
        gitops.commit_all(repo, "feature change")

        gitops.run_git(["checkout", "-q", "main"], repo)
        (repo / "f.txt").write_text("line MAIN\n")
        gitops.commit_all(repo, "main change")

        gitops.run_git(["checkout", "-q", "feature"], repo)
        assert gitops.rebase_onto_base(repo, "main") == "conflict"
        assert gitops.rebase_in_progress(repo)
        assert "f.txt" in gitops.conflicted_files(repo)
        assert "f.txt" in gitops.files_with_markers(repo, ["f.txt"])

        # simulate the resolver agent producing a clean merge
        (repo / "f.txt").write_text("line MERGED\n")
        assert gitops.files_with_markers(repo, ["f.txt"]) == []
        gitops.stage_all(repo)
        assert gitops.rebase_continue(repo) == "ok"
        assert not gitops.rebase_in_progress(repo)


if __name__ == "__main__":
    test_util()
    test_state_and_dashboard()
    test_spec_discovery()
    test_cleanup_endpoints()
    test_find_free_port()
    test_audit_render()
    test_finding_to_task()
    test_todo_scan()
    test_audit_dashboard()
    test_rebase_plumbing()
    print("SMOKE_OK")
