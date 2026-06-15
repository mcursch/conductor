# Conductor demos (presenter mode)

Two scripted drivers that show off Conductor's real dashboards **without** spending
tokens, waiting 15–20 minutes, or needing live Linear/GitHub. Each one boots the
real FastAPI dashboard and feeds it scripted state on a fast, repeatable clock —
every visual (phase rail, approval gate, kanban board, FLIP animations, cost
ticker, Linear/PR links, streaming findings, cleanup) is the actual UI.

Run from the repo root.

## 1. Streaming audit — `streaming_audit_demo.py`

```bash
uv run python demo/streaming_audit_demo.py            # opens http://localhost:8400/audit
uv run python demo/streaming_audit_demo.py --slow     # leisurely, for narration
```

Creates a throwaway git repo with planted TODO/FIXME/HACK markers and real bugs,
then runs the **real** `run_audit` streaming path. The TODO scan lands instantly;
the three agent lenses (breakage / completeness / bugs) finish independently, so
findings pop in incrementally while the progress bar fills and the lens chips flip
running → done. Only the paid Claude call is stubbed.

Flags: `--speed N`, `--slow`, `--port`, `--no-browser`, `--keep`.

## 2. Full pipeline — `pipeline_demo.py`

```bash
uv run python demo/pipeline_demo.py --demo            # interactive: you click approve
uv run python demo/pipeline_demo.py --auto --demo     # hands-off, plays straight through
```

Drives the main dashboard (`/`) through planning → epic approval → decompose →
post → parallel build → done → one-click cleanup. A small "Linkly" URL-shortener
is the scripted story: 4 proposed epics (approve some direct, some as PR, reject
one), tasks fan out across parallel workers, one PR task runs two review cycles
(the review→fix loop), direct tasks merge to base while PR tasks end "awaiting
human merge", and the cost ticker climbs.

- **Interactive (default)** — parks at the approval gate so you click the buttons
  on camera, then click "Approve plan & start build" to kick off the build.
- **`--auto`** — auto-approves and plays through, for an unattended sizzle take.

Flags: `--demo` (end on cleanup beat), `--auto`, `--slow`, `--speed N`,
`--max-workers N`, `--port`, `--no-browser`.

### Making the card links real

By default the Linear / PR links on the cards are cosmetic placeholders
(`acme/linkly`) — they look right on screen but 404 if clicked. To make them open
real pages on camera, point the demo at a throwaway GitHub repo and Linear project
you own. No API tokens needed — the links are "real but generic": every **PR #N**
link opens the repo's pull-requests list, and every **Linear** link (plus the
header "Linear project ↗") opens the project page.

One-time setup:
1. Create an empty throwaway GitHub repo, e.g. `myhandle/linkly-demo`.
2. Create a throwaway Linear project and copy its URL.

Then pass them (or set the env vars):

```bash
uv run python demo/pipeline_demo.py --demo \
  --gh-slug myhandle/linkly-demo \
  --linear-url https://linear.app/myteam/project/linkly-abc123

# or, so you don't repeat them every take:
export CONDUCTOR_DEMO_GH_SLUG=myhandle/linkly-demo
export CONDUCTOR_DEMO_LINEAR_URL=https://linear.app/myteam/project/linkly-abc123
uv run python demo/pipeline_demo.py --demo
```

### Populating the props automatically — `setup_demo_props.py`

So the repo's `/pulls` page and the Linear project page aren't empty when you click
through, run the one-time setup helper. It creates **real** open PRs (real branches
+ commits) titled to match the demo's tasks, and a **real** Linear project with one
issue per task — using Conductor's own GitHub/Linear clients. Each side is optional.

GitHub needs `GITHUB_TOKEN` (Contents + Pull requests: read/write on the repo);
Linear needs `LINEAR_API_KEY` + a team key. Both are read from your environment /
`.env`, same as Conductor.

```bash
# create the props (both sides)
uv run python demo/setup_demo_props.py --gh-slug myhandle/linkly-demo --team ENG

# or just one side
uv run python demo/setup_demo_props.py --gh-slug myhandle/linkly-demo   # GitHub only
uv run python demo/setup_demo_props.py --team ENG                       # Linear only
```

It prints the exact `CONDUCTOR_DEMO_GH_SLUG` / `CONDUCTOR_DEMO_LINEAR_URL` values to
export, records what it made in `demo/.demo_props.json` (gitignored), and tears it
all down again with:

```bash
uv run python demo/setup_demo_props.py --teardown
```

## Sanity check

```bash
uv run python demo/_selftest.py    # asserts the audit streaming contract
```

---

# 3–4 minute narrated walkthrough

A scene-by-scene script. Run each command, narrate over it, cut between scenes.
Record the dashboard at 1280×800+; dark theme reads well. Use `--slow` (or
`--speed 0.7`) so you have room to talk.

### Scene 1 — "What's wrong with this repo?" (the audit)  ~0:00–0:45
**Run:** `uv run python demo/streaming_audit_demo.py --slow`
**On screen:** the audit page; progress bar filling, lens chips, findings appearing.
**Say:** "Point Conductor at any repo and ask what's broken, unfinished, or buggy.
It fans out a read-only agent per lens — breakage, completeness, bugs — plus a
deterministic TODO scan. Notice findings stream in as they're detected, with a
live progress bar, instead of making you wait for the whole run." Let the bar reach
100% and the severity counts settle.

### Scene 2 — Planning & the approval gate  ~0:45–1:25
**Run (new terminal):** `uv run python demo/pipeline_demo.py --slow --demo`
**On screen:** phase rail (Plan active) → "Project understanding" card → four epic
cards.
**Say:** "Now the full pipeline. The planner explores the repo and proposes
high-level epics — but nothing proceeds without you. For each one you choose:
approve it directly, approve it as a reviewed PR, or reject it."
**Do (live):** Approve **User authentication** as PR, **Link click analytics**
direct, **Rate limiting** as PR, **reject Dark-mode dashboard**. Click
**Approve plan & start build.**

### Scene 3 — Decompose & post to Linear  ~1:25–1:45
**On screen:** phase rail advances; task cards appear in **Queued**, picking up
`ENG-###` ids and Linear links.
**Say:** "Approved epics get decomposed into small, independent tasks and posted to
Linear as issues — one project per run. All of that is deterministic; agents write
code, the harness owns Linear and git."

### Scene 4 — The parallel build board (hero shot)  ~1:45–2:45
**On screen:** cards flowing Queued → Implementing → PR Open → In Review →
Cleared / Merged, FLIP-animating between columns, spinners on active work, the
cost ticker climbing in the header.
**Say:** "Here's where it earns its name. Workers run in parallel, each in its own
git worktree. Watch this one go back to Implementing after review — a fresh-context
reviewer requested changes, the worker fixed them, and it re-reviewed until it
cleared. Direct-approved tasks commit straight to main in order; the PR tasks open
reviewed pull requests." Point at a **PR #** link and a **Linear** link on a card.

### Scene 5 — "You merge"  ~2:45–3:05
**On screen:** the Cleared ✅ column holding the PR tasks.
**Say:** "When review passes, the PR is cleared and waits — Conductor never merges
for you. That final human gate is the whole point." (Mention `conductor merge` /
`--merge` exists for hands-off runs.)

### Scene 6 — One-click cleanup  ~3:05–3:25
**On screen:** the "🧹 Clean up this demo run?" card.
**Do (live):** Click **Clean up & reset** → spinner → "✅ Demo cleaned."
**Say:** "Trying it on a throwaway repo? One click tears down everything the run
created — the Linear project and issues, the branches and PRs — and restores the
repo to its original state. Run it again as many times as you like."

**Close (~3:25–3:40):** "Plan, approve, build, review — in parallel, fully watched,
and always under your control. That's Conductor."
