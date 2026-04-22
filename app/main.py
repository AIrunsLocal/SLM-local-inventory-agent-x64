from __future__ import annotations

import subprocess
from pathlib import Path
from threading import Thread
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
    get_npu_access_count_24h,
    get_npu_activity_details,
    get_scan_progress,
    get_snapshot_cache,
    load_npu_access_log,
    refresh_snapshot_cache,
    write_snapshot,
)
from .store import initialize_store, persist_snapshot

app = FastAPI(title="AI Runs Local: Model Inventory Agent")
templates = Jinja2Templates(directory=str(Path(ROOT_DIR) / "app" / "templates"))


@app.on_event("startup")
def startup() -> None:
    ensure_data_dirs()
    initialize_store(DB_PATH)
    load_npu_access_log()
    # Warm the cache immediately from whatever is already on disk
    refresh_snapshot_cache(DB_PATH)
    # Run the full scan in a background thread so the app is ready to serve now
    Thread(target=collect_and_store, daemon=True).start()


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> HTMLResponse:
    cache = get_snapshot_cache(DB_PATH)
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "summary": cache["summary"],
            "latest": cache["latest"],
            "snapshots": cache["snapshots"],
            "history": cache["history"],
            "npu_access_24h": get_npu_access_count_24h(),
            "npu_details": get_npu_activity_details(),
        },
    )


@app.get("/api/summary")
def api_summary() -> dict[str, Any]:
    cache = get_snapshot_cache(DB_PATH)
    return {
        "latest": cache["latest"],
        "summary": cache["summary"],
        "history": cache["history"],
    }


@app.get("/api/npu-monitor")
def api_npu_monitor() -> dict[str, Any]:
    cache = get_snapshot_cache(DB_PATH)
    foundry_local = cache.get("foundry_local")
    if not isinstance(foundry_local, dict):
        foundry_local = detect_foundry_local()

    acceleration = cache.get("acceleration")
    if not isinstance(acceleration, dict):
        acceleration = detect_acceleration(foundry_local)

    return get_live_npu_monitor(foundry_local=foundry_local, acceleration=acceleration)


@app.post("/api/scan")
def api_scan() -> dict[str, Any]:
    snapshot = collect_and_store(force_mcp_scan=True)
    cache = get_snapshot_cache(DB_PATH)
    return {
        "snapshot": snapshot,
        "summary": cache["summary"],
        "history": cache["history"],
    }


@app.get("/api/scan-progress")
def api_scan_progress() -> dict[str, Any]:
    return get_scan_progress()


@app.get("/api/npu-activity")
def api_npu_activity() -> dict[str, Any]:
    return get_npu_activity_details()


@app.post("/api/device-snapshot")
def ingest_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    path = write_snapshot(snapshot)
    persist_snapshot(DB_PATH, snapshot, path)
    refresh_snapshot_cache(DB_PATH)
    return {"status": "ok", "saved_to": str(path)}


@app.post("/api/chat")
async def api_chat(request: Request) -> dict[str, Any]:
    payload = await request.json()
    question = (payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="Question is required.")

    chat_history = payload.get("history") or []
    cache = get_snapshot_cache(DB_PATH)
    return answer_inventory_question(
        question, cache["latest"], cache["summary"], cache["history"],
        chat_history=chat_history,
    )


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
