"""The orchestration pipeline.

Phases (mirrored in runs.phase so the dashboard can render them):
  planning            planner agent analyzes repo/spec, proposes epics
  awaiting_approval   human approves/rejects epics in the dashboard
  decomposing         approved epics broken into tasks
  posting             tasks posted to Linear
  executing           workers implement tasks in parallel; reviewers gate PRs
  done                final report available
"""

from __future__ import annotations

import asyncio
import logging
import traceback

from . import github_api, gitops
from .agents import planner, reviewer, worker
from .agents.prompts import findings_block
from .config import Config
from .linear_client import LinearClient
from .state import StateStore
from .teardown import teardown_run
from .util import slugify

log = logging.getLogger("conductor")


class Pipeline:
    def __init__(self, cfg: Config, state: StateStore, run_id: str):
        self.cfg = cfg
        self.state = state
        self.run_id = run_id
        self.linear = LinearClient(cfg.linear_api_key) if cfg.use_linear else None
        self.team: dict | None = None
        self.base_branch: str = ""
        self.repo_slug: str = ""

    # ------------------------------------------------------------- helpers

    def _dashboard_port(self) -> int:
        return self.state.get_run(self.run_id)["meta"].get(
            "dashboard_port", self.cfg.dashboard_port
        )

    def _linear_state(self, task: dict, state_key: str, comment: str | None = None):
        if not (self.linear and self.team and task.get("linear_issue_id")):
            return
        try:
            self.linear.set_issue_state(
                task["linear_issue_id"], self.team["states"].get(state_key)
            )
            if comment:
                self.linear.comment(task["linear_issue_id"], comment)
        except Exception as exc:  # Linear hiccups must not kill the build
            log.warning("Linear update failed for %s: %s", task.get("title"), exc)

    # --------------------------------------------------------------- phases

    async def _setup(self) -> None:
        gitops.fetch(self.cfg.repo_path)
        self.base_branch = self.cfg.base_branch or gitops.default_branch(self.cfg.repo_path)
        self.repo_slug = gitops.remote_slug(self.cfg.repo_path)
        # Snapshot the base SHA so demo cleanup can restore the scaffold exactly.
        start_sha = gitops.current_sha(self.cfg.repo_path, self.base_branch)
        self.state.update_meta(
            self.run_id,
            base_branch=self.base_branch,
            repo_slug=self.repo_slug,
            start_sha=start_sha,
        )
        if self.linear:
            me = self.linear.viewer()
            self.team = self.linear.team(self.cfg.linear_team_key)
            log.info("Linear connected as %s, team %s", me["name"], self.team["name"])

    async def run(self) -> None:
        await self._setup()

        # Phase: planning
        log.info("Planning: analyzing repository with %s ...", self.cfg.planner_model)
        summary, epics, cost = await planner.analyze_and_propose_epics(self.cfg)
        self.state.update_meta(self.run_id, project_summary=summary, planning_cost=cost)
        self.state.add_epics(self.run_id, epics)
        self.state.set_phase(self.run_id, "awaiting_approval")
        log.info(
            "Proposed %d epics. Review them in the dashboard: http://localhost:%d",
            len(epics),
            self._dashboard_port(),
        )

        # Phase: awaiting_approval — dashboard flips phase to 'approved'
        while self.state.get_run(self.run_id)["phase"] == "awaiting_approval":
            await asyncio.sleep(1)

        approved = [
            e for e in self.state.list_epics(self.run_id)
            if e["decision"] in ("approved", "approved_pr")
        ]
        if not approved:
            self.state.set_phase(self.run_id, "done")
            log.info("No epics approved — nothing to do.")
            return

        # Phase: decomposing — epics are independent, so decompose them
        # concurrently (bounded by max_workers) instead of one Opus session
        # at a time.
        self.state.set_phase(self.run_id, "decomposing")
        log.info(
            "Decomposing %d epic(s) with %s (up to %d in parallel) ...",
            len(approved),
            self.cfg.decomposer_model,
            self.cfg.max_workers,
        )
        dsem = asyncio.Semaphore(self.cfg.max_workers)

        async def decompose_one(epic: dict):
            async with dsem:
                tasks, _ = await planner.decompose_epic(self.cfg, summary, epic)
                log.info("Decomposed '%s' -> %d task(s)", epic["title"], len(tasks))
                return epic, tasks

        # Persist sequentially (SQLite single-writer) once each agent returns.
        for coro in asyncio.as_completed([decompose_one(e) for e in approved]):
            epic, tasks = await coro
            via_pr = epic["decision"] == "approved_pr"
            for t in tasks:
                self.state.add_task(self.run_id, epic["id"], t, via_pr=via_pr)

        await self._post_tasks(summary)
        await self._execute_all()
        await self._finish()

    # ----------------------------------------------------- shared phases

    async def _post_tasks(self, summary: str) -> None:
        self.state.set_phase(self.run_id, "posting")
        if self.linear and self.team:
            project_name = self.cfg.project_name or f"Conductor: {self.cfg.repo_path.name}"
            project = self.linear.create_project(
                self.team["id"], project_name, description=summary, content=summary
            )
            self.state.update_meta(
                self.run_id,
                linear_project_url=project["url"],
                linear_project_id=project["id"],
            )
            for task in self.state.list_tasks(self.run_id):
                criteria = "\n".join(f"- [ ] {c}" for c in task["acceptance_criteria"])
                body = f"{task['description']}\n\n**Acceptance criteria**\n{criteria}\n\n_Created by Conductor_"
                issue = self.linear.create_issue(
                    self.team["id"], task["title"], body, project_id=project["id"]
                )
                self.state.update_task(
                    task["id"],
                    status="posted",
                    linear_issue_id=issue["id"],
                    linear_identifier=issue["identifier"],
                    linear_url=issue["url"],
                )
                log.info("Posted %s: %s", issue["identifier"], task["title"])
        else:
            for i, task in enumerate(self.state.list_tasks(self.run_id), 1):
                self.state.update_task(task["id"], status="posted", linear_identifier=f"T-{i}")

    async def _execute_all(self) -> None:
        self.state.set_phase(self.run_id, "executing")
        tasks = self.state.list_tasks(self.run_id)

        async def guarded(task_row: dict, direct: bool):
            try:
                if direct:
                    await self.execute_task_direct(task_row["id"])
                else:
                    await self.execute_task(task_row["id"])
            except Exception as exc:
                log.error("Task '%s' failed: %s", task_row["title"], exc)
                log.debug(traceback.format_exc())
                self.state.update_task(task_row["id"], status="failed", error=str(exc))
                self._linear_state(
                    self.state.get_task(task_row["id"]),
                    "todo",
                    f"Conductor worker failed: {exc}",
                )

        # A task is PR-routed if it was approved-with-PR, or if the whole run is
        # in --branches mode. Everything else goes direct-to-main.
        pr_tasks = [t for t in tasks if t["via_pr"] or not self.cfg.direct]
        direct_tasks = [t for t in tasks if not (t["via_pr"] or not self.cfg.direct)]

        # Direct tasks first, strictly sequential, so they build up main; each
        # sees the previous one's committed work.
        if direct_tasks:
            try:
                gitops.run_git(["checkout", self.base_branch], self.cfg.repo_path)
            except gitops.GitError:
                pass
            for t in direct_tasks:
                await guarded(t, direct=True)

        # PR-routed tasks branch off the now-updated main and run in parallel.
        if pr_tasks:
            sem = asyncio.Semaphore(self.cfg.max_workers)

            async def bounded(task_row):
                async with sem:
                    await guarded(task_row, direct=False)

            await asyncio.gather(*(bounded(t) for t in pr_tasks))

    async def _finish(self) -> None:
        if self.cfg.auto_merge:
            await self._merge_stage()
        self.print_report()
        if self.cfg.demo:
            await self.await_cleanup()
        else:
            self.state.set_phase(self.run_id, "done")

    async def _merge_stage(self) -> None:
        """Final stage (opt-in via --merge): merge the cleared PRs into the base,
        sequentially, rebasing+resolving conflicts before each merge."""
        from . import rebase

        self.state.set_phase(self.run_id, "merging")
        tasks = [
            t
            for t in self.state.list_tasks(self.run_id)
            if t["status"] == "review_passed" and t.get("pr_number")
        ]
        if not tasks:
            log.info("No review-passed PRs to merge.")
            return

        log.info(
            "Merging %d cleared PR(s) into %s (sequential, resolving conflicts) ...",
            len(tasks),
            self.base_branch,
        )
        for t in tasks:
            ident = t.get("linear_identifier") or t["id"]
            gitops.fetch(self.cfg.repo_path)  # pick up the prior merge
            status, cost = await rebase.rebase_branch_onto(
                self.cfg, self.cfg.repo_path, self.base_branch, t["branch"]
            )
            self.state.add_task_cost(t["id"], cost)
            if status != "rebased":
                github_api.comment_pr(
                    self.cfg.github_token, self.repo_slug, t["pr_number"],
                    "## ⚠️ Conductor merge\nCould not auto-resolve conflicts; left "
                    "for manual merge.",
                )
                log.info("[%s] merge skipped (%s)", ident, status)
                continue
            merged = github_api.merge_pr(
                self.cfg.github_token, self.repo_slug, t["pr_number"], self.cfg.merge_method
            )
            if merged.get("merged"):
                self.state.update_task(t["id"], status="merged")
                self._linear_state(t, "done", "Merged into base ✅")
                log.info("[%s] merged", ident)
            else:
                log.warning("[%s] merge failed: %s", ident, merged.get("error"))

    # --------------------------------------------------------- audit → fix

    async def run_audit_fix(self) -> None:
        """Audit the repo, then run worker fixes for the findings you approve."""
        from .audit import finding_to_task, run_audit

        await self._setup()

        self.state.set_phase(self.run_id, "auditing")
        log.info("Auditing repository with %s ...", self.cfg.auditor_model)
        result = await run_audit(self.cfg)
        findings = result["findings"]
        summary = f"Audit of {self.cfg.repo_path.name}: {len(findings)} finding(s)."
        self.state.update_meta(
            self.run_id, project_summary=summary, planning_cost=result["cost"]
        )
        if not findings:
            self.state.set_phase(self.run_id, "done")
            log.info("Audit found no flaws — nothing to fix.")
            return

        # Present each finding as an approvable item (reusing the epic UI).
        self.state.add_epics(
            self.run_id,
            [
                {
                    "title": f"[{f.get('severity', '?')}] {f.get('title', '')}",
                    "summary": f.get("detail", ""),
                    "rationale": f"File: {f.get('file', '-')} · Fix: {f.get('suggestion', '')}",
                }
                for f in findings
            ],
        )
        self.state.set_phase(self.run_id, "awaiting_approval")
        log.info(
            "Audit found %d flaw(s). Approve the fixes you want in the dashboard: "
            "http://localhost:%d",
            len(findings),
            self._dashboard_port(),
        )
        while self.state.get_run(self.run_id)["phase"] == "awaiting_approval":
            await asyncio.sleep(1)

        approved = [
            e for e in self.state.list_epics(self.run_id)
            if e["decision"] in ("approved", "approved_pr")
        ]
        if not approved:
            self.state.set_phase(self.run_id, "done")
            log.info("No fixes approved — nothing to do.")
            return

        # Each approved finding becomes exactly one fix task (no decomposition).
        self.state.set_phase(self.run_id, "decomposing")
        for epic in approved:
            finding = findings[epic["position"]]
            self.state.add_task(
                self.run_id, epic["id"], finding_to_task(finding),
                via_pr=epic["decision"] == "approved_pr",
            )

        await self._post_tasks(summary)
        await self._execute_all()
        await self._finish()

    # ------------------------------------------------------- demo cleanup

    async def await_cleanup(self) -> None:
        """Demo mode: park on a dashboard prompt; tear down on request."""
        self.state.set_phase(self.run_id, "awaiting_cleanup")
        log.info(
            "Demo mode — open the dashboard to clean up or keep this run: "
            "http://localhost:%d",
            self._dashboard_port(),
        )
        while True:
            meta = self.state.get_run(self.run_id)["meta"]
            if meta.get("cleanup_requested"):
                await self.cleanup_run()
                self.state.set_phase(self.run_id, "cleaned")
                log.info("Demo cleanup complete — repo back to original scaffold.")
                return
            if meta.get("cleanup_skipped"):
                self.state.set_phase(self.run_id, "done")
                return
            await asyncio.sleep(1)

    async def cleanup_run(self) -> None:
        self.state.set_phase(self.run_id, "cleaning")
        teardown_run(self.cfg, self.state, self.run_id)

    # ------------------------------------------------- direct-to-main task

    async def execute_task_direct(self, task_id: str) -> None:
        """Implement a task directly on the base branch (no worktree, no PR).

        Runs in the live repo, so the worker can see every previously-completed
        task's code, and commits land sequentially on main — there are never
        parallel branches to conflict. The reviewer still gates each commit.
        """
        task = self.state.get_task(task_id)
        summary = self.state.get_run(self.run_id)["meta"].get("project_summary", "")
        ident = task.get("linear_identifier") or task_id
        repo = self.cfg.repo_path

        log.info("[%s] (direct) %s", ident, task["title"])
        self.state.update_task(task_id, status="in_progress", branch=self.base_branch)
        self._linear_state(task, "in_progress", "Conductor worker started (direct-to-main).")

        before = gitops.head_sha(repo)
        result = await worker.implement_task(self.cfg, repo, task, summary)
        self.state.add_task_cost(task_id, result.cost_usd)
        if not gitops.has_changes(repo):
            raise RuntimeError(f"Worker made no changes. Report: {result.text[:400]}")
        gitops.commit_all(repo, f"{ident}: {task['title']}\n\n{result.text[:800]}")

        # Review the new commit(s); fixer commits go on top of the same base.
        self.state.update_task(task_id, status="reviewing")
        verdict = None
        for cycle in range(1, self.cfg.max_review_cycles + 1):
            self.state.update_task(task_id, review_cycles=cycle)
            verdict, cost = await reviewer.review_task(self.cfg, repo, task, before)
            self.state.add_task_cost(task_id, cost)
            if verdict["approved"]:
                break
            if cycle == self.cfg.max_review_cycles:
                break
            fix = await worker.fix_findings(self.cfg, repo, task, verdict["findings"])
            self.state.add_task_cost(task_id, fix.cost_usd)
            if gitops.has_changes(repo):
                gitops.commit_all(repo, f"{ident}: address review findings (cycle {cycle})")

        import json as _json

        self.state.update_task(task_id, review_verdict=_json.dumps(verdict))
        gitops.push(repo, self.base_branch)
        self.state.update_task(task_id, status="merged")
        if verdict and verdict["approved"]:
            self._linear_state(task, "done", "Implemented on main ✅")
            log.info("[%s] committed to %s (review passed)", ident, self.base_branch)
        else:
            self._linear_state(
                task, "done", "Implemented on main with unresolved review notes ⚠"
            )
            log.info("[%s] committed to %s (review notes remain)", ident, self.base_branch)

    # --------------------------------------------------------- task worker

    async def execute_task(self, task_id: str) -> None:
        task = self.state.get_task(task_id)
        summary = self.state.get_run(self.run_id)["meta"].get("project_summary", "")
        ident = task.get("linear_identifier") or task_id
        # Scope branch + worktree by run_id so concurrent runs (even on the same
        # repo, even with --no-linear's T-1/T-2 identifiers) never collide.
        slug = slugify(f"{ident}-{task['title']}", 50)
        branch = f"conductor/{self.run_id}/{slug}"
        worktree = self.cfg.worktree_root / self.run_id / slug

        log.info("[%s] starting: %s", ident, task["title"])
        self.state.update_task(task_id, status="in_progress", branch=branch)
        self._linear_state(task, "in_progress", "Conductor worker started on this issue.")

        gitops.create_worktree(self.cfg.repo_path, worktree, branch, self.base_branch)
        try:
            # 1. Implement
            result = await worker.implement_task(self.cfg, worktree, task, summary)
            self.state.add_task_cost(task_id, result.cost_usd)

            if gitops.has_changes(worktree):
                gitops.commit_all(worktree, f"{ident}: {task['title']}\n\n{result.text[:1000]}")
            if gitops.ahead_count(worktree, self.base_branch) == 0:
                raise RuntimeError(
                    f"Worker made no changes. Worker report: {result.text[:500]}"
                )

            # 2. Push + open PR
            gitops.push(worktree, branch)
            criteria = "\n".join(f"- [ ] {c}" for c in task["acceptance_criteria"])
            pr_body = (
                f"### {ident}: {task['title']}\n\n{task['description']}\n\n"
                f"**Acceptance criteria**\n{criteria}\n\n"
                + (f"Linear: {task['linear_url']}\n\n" if task.get("linear_url") else "")
                + f"**Worker report**\n{result.text[:2000]}\n\n"
                "🤖 Generated by Conductor"
            )
            pr = github_api.create_pr(
                self.cfg.github_token,
                self.repo_slug,
                head=branch,
                base=self.base_branch,
                title=f"{ident}: {task['title']}",
                body=pr_body,
            )
            self.state.update_task(
                task_id, status="pr_open", pr_url=pr["url"], pr_number=pr["number"]
            )
            self._linear_state(task, "in_review", f"PR opened: {pr['url']}")
            log.info("[%s] PR opened: %s", ident, pr["url"])

            # 3. Review/fix loop
            self.state.update_task(task_id, status="reviewing")
            verdict = None
            for cycle in range(1, self.cfg.max_review_cycles + 1):
                self.state.update_task(task_id, review_cycles=cycle)
                verdict, cost = await reviewer.review_task(
                    self.cfg, worktree, task, self.base_branch
                )
                self.state.add_task_cost(task_id, cost)

                if verdict["approved"]:
                    break

                findings_md = findings_block(verdict["findings"])
                github_api.comment_pr(
                    self.cfg.github_token,
                    self.repo_slug,
                    pr["number"],
                    f"## 🔍 Conductor review (cycle {cycle}) — changes requested\n\n"
                    f"{verdict['summary']}\n\n{findings_md}",
                )
                log.info("[%s] review cycle %d requested changes", ident, cycle)

                if cycle == self.cfg.max_review_cycles:
                    break

                fix = await worker.fix_findings(self.cfg, worktree, task, verdict["findings"])
                self.state.add_task_cost(task_id, fix.cost_usd)
                if gitops.has_changes(worktree):
                    gitops.commit_all(worktree, f"{ident}: address review findings (cycle {cycle})")
                    gitops.push(worktree, branch)

            # 4. Verdict
            import json as _json

            self.state.update_task(task_id, review_verdict=_json.dumps(verdict))
            if verdict and verdict["approved"]:
                github_api.comment_pr(
                    self.cfg.github_token,
                    self.repo_slug,
                    pr["number"],
                    f"## ✅ Conductor review — approved\n\n{verdict['summary']}\n\n"
                    "Ready for human review and merge.",
                )
                self.state.update_task(task_id, status="review_passed")
                self._linear_state(
                    task, "in_review", f"Agent review passed ✅ — awaiting human merge: {pr['url']}"
                )
                log.info("[%s] review passed", ident)
            else:
                self.state.update_task(task_id, status="changes_unresolved")
                self._linear_state(
                    task,
                    "in_review",
                    "Agent review found unresolved issues after "
                    f"{self.cfg.max_review_cycles} cycles — needs human attention: {pr['url']}",
                )
                log.info("[%s] review cycles exhausted with open findings", ident)
        finally:
            gitops.remove_worktree(self.cfg.repo_path, worktree)

    # --------------------------------------------------------------- report

    def print_report(self) -> None:
        tasks = self.state.list_tasks(self.run_id)
        total_cost = sum(t["cost_usd"] for t in tasks) + self.state.get_run(self.run_id)[
            "meta"
        ].get("planning_cost", 0)
        print("\n" + "=" * 72)
        print("CONDUCTOR RUN COMPLETE")
        print("=" * 72)
        for t in tasks:
            ident = t.get("linear_identifier") or t["id"]
            print(f"  [{t['status']:>18}] {ident}: {t['title']}")
            if t.get("pr_url"):
                print(f"  {'':>20} PR: {t['pr_url']}")
            if t.get("error"):
                print(f"  {'':>20} error: {t['error'][:120]}")
        print("-" * 72)
        passed = sum(1 for t in tasks if t["status"] == "review_passed")
        print(
            f"  {passed}/{len(tasks)} PRs cleared review · ~${total_cost:.2f} total agent cost"
        )
        print(f"  Full report: http://localhost:{self.cfg.dashboard_port}")
        print("=" * 72)
