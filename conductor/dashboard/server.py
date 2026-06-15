"""Local approval/monitoring dashboard (FastAPI, runs in a daemon thread).

The dashboard communicates with the pipeline exclusively through the SQLite
state store: epic decisions and the start signal are DB writes the pipeline
polls for.
"""

from __future__ import annotations

import socket
import threading
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from ..state import StateStore

STATIC_DIR = Path(__file__).parent / "static"


class Decision(BaseModel):
    decision: str  # "approved" | "rejected" | "pending"


def create_app(state: StateStore, run_id: str) -> FastAPI:
    app = FastAPI(title="Conductor")

    @app.get("/", response_class=HTMLResponse)
    def index():
        return (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    @app.get("/api/state")
    def get_state():
        return {
            "run": state.get_run(run_id),
            "epics": state.list_epics(run_id),
            "tasks": state.list_tasks(run_id),
        }

    @app.get("/audit", response_class=HTMLResponse)
    def audit_page():
        return (STATIC_DIR / "audit.html").read_text(encoding="utf-8")

    @app.get("/api/audit")
    def get_audit():
        run = state.get_run(run_id)
        meta = run["meta"]
        audit = meta.get("audit", {})
        return {
            "phase": run["phase"],
            "repo": audit.get("repo", ""),
            "done": audit.get("done", False),
            "findings": audit.get("findings", []),
            "progress": audit.get("progress", {}),
            "cost": audit.get("cost", 0),
        }

    @app.post("/api/epics/{epic_id}/decision")
    def decide(epic_id: str, body: Decision):
        if body.decision not in ("approved", "approved_pr", "rejected", "pending"):
            raise HTTPException(400, "decision must be approved|approved_pr|rejected|pending")
        if state.get_run(run_id)["phase"] != "awaiting_approval":
            raise HTTPException(409, "run is not awaiting approval")
        state.set_epic_decision(epic_id, body.decision)
        return {"ok": True}

    @app.post("/api/cleanup")
    def cleanup():
        if state.get_run(run_id)["phase"] != "awaiting_cleanup":
            raise HTTPException(409, "run is not awaiting cleanup")
        state.update_meta(run_id, cleanup_requested=True)
        return {"ok": True}

    @app.post("/api/finish")
    def finish():
        if state.get_run(run_id)["phase"] != "awaiting_cleanup":
            raise HTTPException(409, "run is not awaiting cleanup")
        state.update_meta(run_id, cleanup_skipped=True)
        return {"ok": True}

    @app.post("/api/start")
    def start():
        run = state.get_run(run_id)
        if run["phase"] != "awaiting_approval":
            raise HTTPException(409, "run is not awaiting approval")
        epics = state.list_epics(run_id)
        if not any(e["decision"] in ("approved", "approved_pr") for e in epics):
            raise HTTPException(400, "approve at least one epic first")
        # Implicitly reject anything still pending, then release the pipeline.
        for e in epics:
            if e["decision"] == "pending":
                state.set_epic_decision(e["id"], "rejected")
        state.set_phase(run_id, "approved")
        return {"ok": True}

    return app


def find_free_port(preferred: int, attempts: int = 50) -> int:
    """First free TCP port on 127.0.0.1 at or above `preferred`."""
    for candidate in range(preferred, preferred + attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", candidate))
                return candidate
            except OSError:
                continue
    raise RuntimeError(
        f"No free port found in {preferred}..{preferred + attempts - 1}"
    )


def start_dashboard(
    state: StateStore, run_id: str, port: int
) -> tuple[threading.Thread, int]:
    """Start the dashboard, falling back to the next free port if `port` is
    taken. Returns (thread, actual_port)."""
    actual_port = find_free_port(port)
    app = create_app(state, run_id)
    config = uvicorn.Config(app, host="127.0.0.1", port=actual_port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True, name="conductor-dashboard")
    thread.start()
    return thread, actual_port
