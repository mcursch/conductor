# Conductor 🎼

An AI productivity tool for daily coding work. Point it at a repo (optionally
with a spec file), and it:

1. **Understands the project** — an orchestrator (planner) agent explores the
   repo and/or reads your spec.
2. **Proposes high-level epics** — you approve or reject each one in a local
   web dashboard. Nothing proceeds without your approval.
3. **Decomposes approved epics** into small, independent tasks and **posts
   them to Linear** as issues under a new project.
4. **Spawns parallel worker agents** — each claims a Linear issue, implements
   it in an isolated git worktree, and opens a GitHub PR linked to the issue.
5. **Spawns reviewer agents** — fresh-context review of each PR against the
   task's acceptance criteria; workers fix findings until the review clears
   (or cycles are exhausted).
6. **Presents the final report** — a list of PRs with review verdicts, in the
   terminal and on the dashboard. **You merge** — Conductor never merges.

Built on the [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk)
(Python), Linear's GraphQL API, and the GitHub REST API.

## Architecture

```
                ┌──────────────────────────────────────────────┐
                │  conductor run --repo ~/code/myproject       │
                └───────────────┬──────────────────────────────┘
                                ▼
   ┌─────────────┐      ┌──────────────┐       ┌────────────────────┐
   │  Dashboard  │◄────►│   Pipeline   │──────►│  Linear (GraphQL)  │
   │ localhost:  │ SQLite│ (orchestr.) │       │  project + issues  │
   │    8400     │ state └──┬───────┬──┘       └────────────────────┘
   └─────────────┘          │       │
              planner agent │       │ N parallel workers
                 (opus)     ▼       ▼
                      ┌──────────────────────────┐
                      │ per-task git worktree    │
                      │  worker agent  (sonnet)  │──► branch ──► GitHub PR
                      │  reviewer agent (sonnet) │──► review/fix loop
                      └──────────────────────────┘
```

Design choices worth knowing:

- **Agents never touch git.** Workers only write code; the harness does all
  branching, committing, pushing, and PR creation deterministically.
- **Linear writes are deterministic too** — issue creation and state
  transitions go through the GraphQL client, not through an agent deciding to
  call a tool.
- **Reviewers get fresh context.** A reviewer is a brand-new agent session
  that never saw the worker's reasoning, so it reviews the diff on its merits.
- **Parallelism via git worktrees** — each task gets its own checkout, so
  workers can't step on each other.

## Prerequisites

- WSL/Linux with Python ≥ 3.10 and git
- [Claude Code](https://claude.com/claude-code) installed and authenticated
  (`claude login`), or `ANTHROPIC_API_KEY` set — the Agent SDK drives the
  `claude` CLI
- A Linear workspace + [personal API key](https://linear.app/settings/account/security)
- A GitHub fine-grained PAT with **Contents: read/write** and
  **Pull requests: read/write** on the target repo
- The target repo must have an `origin` remote on GitHub

## Setup

```bash
cd ~/projects/ai_productivity_tool
python3 -m venv .venv
source .venv/bin/activate
pip install -e .

cp .env.example .env   # then fill in LINEAR_API_KEY, LINEAR_TEAM_KEY, GITHUB_TOKEN
```

## Usage

```bash
# Let the planner infer intent from the repo itself:
conductor run --repo ~/code/myproject

# Or hand it a spec describing what the project should accomplish:
conductor run --repo ~/code/myproject --spec ~/code/myproject/PROJECT.md

# Useful flags:
#   --no-linear          run without Linear (tasks get local T-1, T-2 ids)
#   --base-branch dev    PRs target 'dev' instead of the detected default
#   --max-workers 5      parallel worker agents (default 3)
#   --team ENG           Linear team key (or set LINEAR_TEAM_KEY)
#   --port 9000          dashboard port (default 8400; auto-falls back to the
#                        next free port if it's already in use)
#   --demo               offer one-click teardown after the run (see below)
```

### Demo mode (`--demo`)

For trying the tool against a throwaway repo, add `--demo`:

```bash
conductor run --repo ~/projects/conductor-demo --demo
```

When the run finishes, instead of exiting it parks on a **"Clean up this demo
run?"** prompt in the dashboard. Click **Clean up & reset** and Conductor undoes
exactly what this run created — deletes every Linear issue it opened plus the
run's Linear project, closes the PRs, deletes the branches (remote + local), and
force-restores the base branch to its pre-run commit — leaving the repo at its
original scaffold, ready to run again. Click **Keep everything** to leave it all
in place. Only the current run's artifacts are touched; nothing from other runs.

If you exit before choosing (or want to tear a run down later), the same cleanup
is available as a standalone command — it reads the run's saved state, so it
works after the process has ended:

```bash
conductor cleanup --repo ~/projects/conductor-demo          # most recent run
conductor cleanup --repo ~/projects/conductor-demo --run-id <id>
```

Then open **http://localhost:8400**, review the proposed epics, approve the
ones you want, and click **Approve plan & start build**. Watch progress live;
when the run finishes you get a report of every PR and its review verdict.

### Keeping PRs mergeable: `conductor sync`

Workers branch off the same base in parallel, so after you merge one PR the
others can develop merge conflicts. Instead of resolving them by hand, run:

```bash
conductor sync --repo ~/code/myproject
```

This finds every open `conductor/*` PR targeting the base, rebases each onto the
latest base in an isolated worktree, and — when a rebase conflicts — spawns a
resolver agent to fix the conflict markers and continue. Cleanly-rebased
branches are force-pushed (updating the PR); anything it can't auto-resolve is
left untouched with an explanatory PR comment. Run it after each merge.

### Merging everything: `conductor merge`

To merge **all** open Conductor PRs at once, conflicts and all:

```bash
conductor merge --repo ~/code/myproject
```

It merges them **sequentially** — each merge advances the base, so the next PR
is rebased onto the new tip (an agent resolving any conflicts) before it's
merged via the GitHub API. PRs whose conflicts can't be auto-resolved are
skipped with a comment. The merge method is `squash` by default
(`CONDUCTOR_MERGE_METHOD=merge|squash|rebase`).

The same thing is available as a **final pipeline stage**: pass `--merge` to
`run` (or `audit --fix`) and after review passes, the cleared PRs are merged
into the base automatically. It's opt-in because the human-merge gate is the
default — use it when you want a fully hands-off run.

### Where the spec lives

Keep the spec **inside the target project**, not in this tool. You can point at
it explicitly with `--spec`, or just drop it at a conventional path in the repo
and Conductor finds it automatically (no `--spec` needed). Searched in order:

1. `.conductor/spec.md`
2. `CONDUCTOR.md`
3. `PROJECT.md`
4. `docs/PROJECT.md`

The first one found is used. With none present and no `--spec`, the planner
infers intent from the code itself.

## Auditing a repo (`conductor audit`)

Point Conductor at any repo to get a health report of what's **broken**,
**unfinished**, or **buggy** — no Linear or GitHub needed, and it never modifies
the repo:

```bash
conductor audit --repo ~/code/myproject
conductor audit --repo ~/code/myproject --spec PROJECT.md   # judge completeness vs a spec
```

It fans out one read-only auditor agent per lens — **currently broken** (runs the
test suite/build to find failing tests, import errors, bad deps), **unfinished /
needs implementing** (stubs, missing features vs the README/spec), and **likely
bugs & security** — plus a deterministic **TODO/FIXME/HACK/XXX comment scan**
(`git grep`, so every marker is caught), then serves the results on a **live
dashboard page**
at `http://localhost:8400/audit` (severity-sorted, grouped by category, with
metric counts). The page shows "auditing…" while the agents run and fills in as
findings land. A `<repo>/.conductor/audit-report.md` copy is also written.

Tune depth with `CONDUCTOR_AUDITOR_MODEL` (default `sonnet`; set `opus` for a
deeper audit) and `CONDUCTOR_AUDITOR_EFFORT` (default `high`).

### Audit → fix (`--fix`)

Add `--fix` to turn findings into reviewed PRs:

```bash
conductor audit --repo ~/code/myproject --fix
```

This audits, then opens the dashboard with each finding as an **approvable
item**. Each item has three choices:

- **✓ Approve** — implement it directly on `main` (direct-to-main default).
- **✓ Approve & PR** — implement it on its own branch and open a **PR** for
  review instead of committing to `main`.
- **✗ Reject** — skip it (it'll resurface in the next audit if still present).

You can mix and match per item: routine fixes go direct, anything you want
reviewed gets a PR. Direct-approved items run first (sequentially, building up
`main`), then PR-approved items branch off the updated `main` and open PRs you
merge yourself. The same three options apply to the epic-approval step of a
normal `run`.

## Execution model: direct-to-main (default) vs branches

By **default, all work is done directly on the base branch**:

```bash
conductor run --repo ~/code/myproject     # direct-to-main (default)
```

Tasks run **strictly sequentially, committing straight onto `main`** — no feature
branches, no PRs, no merge conflicts ever. Each task sees every previous task's
committed code, so later integration tasks build on real implementations instead
of reinventing them (the failure mode that plagues parallel branches). The
reviewer agent still gates each commit (with fixer cycles) before it lands.

If you'd rather have parallel workers and reviewed PRs you merge yourself, opt
into the branch-per-task model with `--branches`:

```bash
conductor run --repo ~/code/myproject --branches
```

That runs workers in parallel on isolated branches, opens a reviewed PR per task,
and leaves merging to you (or to `conductor merge` / `--merge`). The trade-off is
the one direct-to-main avoids: branches off a shared base can produce conflicting
PRs, and a "wire X, Y, Z together" task can't see X/Y/Z on sibling branches.

## Running multiple instances at once

**Separate repos (recommended):** just launch one `conductor run` per repo —
they're naturally isolated. Each repo has its own `.conductor/state.db`, its own
GitHub repo (so branches/PRs never collide), and the dashboard **auto-falls back**
to the next free port (8400 → 8401 → …), printing the one it took. Optionally pin
distinct ports per instance for predictable URLs:

```bash
conductor run --repo ~/code/project-a --port 8400 &
conductor run --repo ~/code/project-b --port 8410 &
```

Two things to know:
- **Linear:** instances sharing one `LINEAR_TEAM_KEY` post to the same team (each
  run gets its own project, so they don't clash) — pass `--team` per instance to
  separate them onto different teams if you prefer.
- **Throughput ceiling is your Claude plan's rate limits**, not the tooling.
  N instances × their workers = that many concurrent agent sessions; if you see
  rate-limit backoff, run fewer instances or lower `--max-workers`/effort.

**Same repo, concurrent runs** also works: branches and worktrees are scoped by
run id (`conductor/<run-id>/<task>`) so they can't clobber each other, worktree
storage is keyed by full repo path, and `state.db` uses WAL mode. When several
runs share a repo, `conductor cleanup` / `conductor sync` target the **most
recent** run by default — pass `--run-id <id>` for a specific one.

## Configuration

| Env var | Default | Purpose |
|---|---|---|
| `LINEAR_API_KEY` | — | Linear personal API key |
| `LINEAR_TEAM_KEY` | — | Team key (the `ENG` in `ENG-123`) |
| `GITHUB_TOKEN` | — | PAT used to open PRs and comment |
| `CONDUCTOR_PLANNER_MODEL` | `opus` | Model for repo analysis + epic proposal |
| `CONDUCTOR_DECOMPOSER_MODEL` | `sonnet` | Model for breaking epics into tasks (set to `opus` for richer tasks at the cost of speed) |
| `CONDUCTOR_WORKER_MODEL` | `sonnet` | Model for implementation |
| `CONDUCTOR_REVIEWER_MODEL` | `sonnet` | Model for review |
| `CONDUCTOR_PLANNER_EFFORT` | `high` | Reasoning depth for planning (`low`..`max`) |
| `CONDUCTOR_DECOMPOSER_EFFORT` | `low` | Reasoning depth for decomposition |
| `CONDUCTOR_WORKER_EFFORT` | `medium` | Reasoning depth for implementation (lower = faster) |
| `CONDUCTOR_REVIEWER_EFFORT` | `medium` | Reasoning depth for review |
| `CONDUCTOR_MAX_WORKERS` | `3` | Parallel worker agents |
| `CONDUCTOR_MAX_REVIEW_CYCLES` | `2` | Review→fix iterations per PR |
| `CONDUCTOR_DASHBOARD_PORT` | `8400` | Dashboard port |

### Tuning for speed

The dominant cost is **per-task latency**, not parallelism. In rough order of impact:

- **Lower effort** (`CONDUCTOR_WORKER_EFFORT=low`, `CONDUCTOR_REVIEWER_EFFORT=low`) —
  fewer thinking tokens and tool round-trips per turn. Biggest lever; small quality
  tradeoff on complex tasks.
- **Faster planner** (`CONDUCTOR_PLANNER_MODEL=sonnet`) — planning is a single
  serial step on Opus by default; Sonnet is much faster.
- **Fewer review cycles** (`CONDUCTOR_MAX_REVIEW_CYCLES=1`).
- **More workers** (`--max-workers`) only helps when you have **many independent
  tasks** and aren't hitting your plan's rate limits — sweet spot is 2–4. It does
  not speed up an individual task, and too many parallel agents can trigger
  rate-limit backoff.

## Cost & safety notes

- **Auth determines what "cost" means.** The Agent SDK drives the `claude` CLI.
  If you're logged in via `claude login` on a Pro/Max plan (and `ANTHROPIC_API_KEY`
  is **not** set), agent usage is covered by your subscription — the per-task
  `cost_usd` on the dashboard is then an *estimate*, not a charge, and the real
  constraint is your plan's usage/rate limits. If `ANTHROPIC_API_KEY` **is** set,
  you pay per token at API rates. Running a model locally only helps if you leave
  Claude for an open-source model, which the Agent SDK does not support.
- A full run is **token-heavy**: planning on Opus plus one worker + reviewer
  session per task. To reduce token burn (dollars on API auth, or quota on a
  subscription): start with a small repo and `--max-workers 2`, keep workers and
  reviewers on Sonnet (the default), and consider a cheaper planner
  (`CONDUCTOR_PLANNER_MODEL=sonnet`). Watch the per-task cost on the dashboard.
- Worker agents run with `Bash` auto-approved **inside their worktree**, which
  is required for unattended operation (installing deps, running tests). Only
  run Conductor against repos you trust, and review PRs before merging — that
  final human gate is part of the design.
- Run state lives in `<repo>/.conductor/state.db` (gitignored); worktrees in
  `~/.cache/conductor/worktrees/`.

## Roadmap ideas

- `conductor resume <run-id>` to continue an interrupted run
- Dependency-aware task scheduling (DAG instead of fully-parallel)
- Linear MCP server wired into worker agents so they can comment on issues
- CI status polling before declaring a PR cleared
