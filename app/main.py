from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .chat import answer_inventory_question
from .collector import (
    DB_PATH,
    ROOT_DIR,
    collect_and_store,
    detect_acceleration,
    detect_foundry_local,
    ensure_data_dirs,
    get_live_npu_monitor,
    load_all_snapshots,
    summarize_snapshots,
    write_snapshot,
)
from .store import historical_metrics, initialize_store

app = FastAPI(title="AI Runs Local: Model Inventory Agent")
templates = Jinja2Templates(directory=str(Path(ROOT_DIR) / "app" / "templates"))


@app.on_event("startup")
def startup() -> None:
    ensure_data_dirs()
    initialize_store(DB_PATH)
    collect_and_store()


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> HTMLResponse:
    snapshots = load_all_snapshots()
    latest = snapshots[0] if snapshots else {}
    summary = summarize_snapshots(snapshots)
    history = historical_metrics(DB_PATH)
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "summary": summary,
            "latest": latest,
            "snapshots": snapshots,
            "history": history,
        },
    )


@app.get("/api/summary")
def api_summary() -> dict[str, Any]:
    snapshots = load_all_snapshots()
    return {
        "latest": snapshots[0] if snapshots else {},
        "summary": summarize_snapshots(snapshots),
        "history": historical_metrics(DB_PATH),
    }


@app.get("/api/npu-monitor")
def api_npu_monitor() -> dict[str, Any]:
    snapshots = load_all_snapshots()
    latest = snapshots[0] if snapshots else {}
    foundry_local = latest.get("foundry_local") if isinstance(latest, dict) else None
    if not isinstance(foundry_local, dict):
        foundry_local = detect_foundry_local()

    acceleration = latest.get("acceleration") if isinstance(latest, dict) else None
    if not isinstance(acceleration, dict):
        acceleration = detect_acceleration(foundry_local)

    return get_live_npu_monitor(foundry_local=foundry_local, acceleration=acceleration)


@app.post("/api/scan")
def api_scan() -> dict[str, Any]:
    snapshot = collect_and_store(force_mcp_scan=True)
    snapshots = load_all_snapshots()
    return {
        "snapshot": snapshot,
        "summary": summarize_snapshots(snapshots),
        "history": historical_metrics(DB_PATH),
    }


@app.post("/api/device-snapshot")
def ingest_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    path = write_snapshot(snapshot)
    return {"status": "ok", "saved_to": str(path)}


@app.post("/api/chat")
def api_chat(payload: dict[str, str]) -> dict[str, Any]:
    question = (payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="Question is required.")

    snapshots = load_all_snapshots()
    latest = snapshots[0] if snapshots else {}
    summary = summarize_snapshots(snapshots)
    history = historical_metrics(DB_PATH)
    return answer_inventory_question(question, latest, summary, history)


@app.get("/open-path")
def open_path(path: str = Query(..., min_length=3)) -> RedirectResponse:
    target = Path(path)
    if not target.is_absolute():
        raise HTTPException(status_code=400, detail="Path must be absolute.")
    if not target.exists():
        raise HTTPException(status_code=404, detail="Path does not exist.")

    try:
        if target.is_file():
            subprocess.Popen(["explorer.exe", "/select,", str(target)])
        else:
            subprocess.Popen(["explorer.exe", str(target)])
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Unable to open path: {exc}") from exc

    return RedirectResponse(url="/", status_code=303)
