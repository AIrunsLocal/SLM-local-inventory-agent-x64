from __future__ import annotations

import csv
import json
import os
import platform
import re
import socket
import subprocess
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Lock, Thread
from time import perf_counter, sleep
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

import psutil

from .store import persist_snapshot

ROOT_DIR = Path(__file__).resolve().parents[1]
_DATA_OVERRIDE = os.environ.get("MODEL_INVENTORY_DATA_DIR")
DATA_DIR = Path(_DATA_OVERRIDE) if _DATA_OVERRIDE else ROOT_DIR / "data"
SNAPSHOT_DIR = DATA_DIR / "devices"
DB_PATH = DATA_DIR / "metrics.db"
MCP_CACHE_PATH = DATA_DIR / "mcp_security_cache.json"
BENCHMARK_CACHE_PATH = DATA_DIR / "model_benchmarks_cache.json"
BENCHMARK_CONTROL_PATH = DATA_DIR / "benchmark_control.json"
NPU_HISTORY = deque([0.0] * 20, maxlen=20)
CPU_HISTORY = deque([0.0] * 20, maxlen=20)
GPU_HISTORY = deque([0.0] * 20, maxlen=20)
_NPU_DESCRIPTOR_CACHE: dict[str, Any] = {}
_NPU_DESCRIPTOR_REFRESH_AT = 0.0
BENCHMARK_CANCEL_EVENT = Event()
_BENCHMARK_STATE_LOCK = Lock()
_BENCHMARK_RUN_TOKEN = 0
_BENCHMARK_IS_RUNNING = False
_BENCHMARK_RESET_BLOCK_UNTIL = 0.0

# ---------------------------------------------------------------------------
# Scan progress tracker
# ---------------------------------------------------------------------------
_SCAN_PROGRESS: dict[str, Any] = {"active": False, "phase": "", "pct": 0, "detail": ""}
_SCAN_PROGRESS_LOCK = Lock()


def _set_scan_progress(phase: str, pct: int, detail: str = "") -> None:
    with _SCAN_PROGRESS_LOCK:
        _SCAN_PROGRESS.update(active=True, phase=phase, pct=pct, detail=detail)


def _clear_scan_progress() -> None:
    with _SCAN_PROGRESS_LOCK:
        _SCAN_PROGRESS.update(active=False, phase="", pct=100, detail="")


def get_scan_progress() -> dict[str, Any]:
    with _SCAN_PROGRESS_LOCK:
        return dict(_SCAN_PROGRESS)

# ---------------------------------------------------------------------------
# NPU access counter (last 24 h) — persisted to SQLite
# ---------------------------------------------------------------------------
_NPU_ACCESS_LOG: deque[tuple[float, str, float]] = deque(maxlen=5000)  # (timestamp, call_type, latency_ms)
_NPU_ACCESS_LOG_LOCK = Lock()
_NPU_24H = 86400.0
_NPU_BOOT_TIME = perf_counter()  # used to convert DB rows to perf_counter scale


def _persist_npu_access(call_type: str, latency_ms: float) -> None:
    """Write a single NPU access event to SQLite (fire-and-forget)."""
    try:
        import sqlite3
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "INSERT INTO npu_access_log (call_type, latency_ms) VALUES (?, ?)",
                (call_type, latency_ms),
            )
    except Exception:
        pass


def load_npu_access_log() -> None:
    """Seed the in-memory log from SQLite rows in the last 24 h."""
    try:
        import sqlite3
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT ts, call_type, latency_ms FROM npu_access_log "
                "WHERE ts >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-1 day') "
                "ORDER BY ts",
            ).fetchall()
        if not rows:
            return
        from datetime import datetime, timezone
        now_wall = datetime.now(timezone.utc)
        now_pc = perf_counter()
        with _NPU_ACCESS_LOG_LOCK:
            for ts_str, ct, lat in rows:
                try:
                    row_time = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    age_secs = (now_wall - row_time).total_seconds()
                    synthetic_pc = now_pc - age_secs
                    _NPU_ACCESS_LOG.append((synthetic_pc, ct, lat))
                except (ValueError, TypeError):
                    continue
    except Exception:
        pass


def record_npu_access(call_type: str = "inference", latency_ms: float = 0.0) -> None:
    with _NPU_ACCESS_LOG_LOCK:
        _NPU_ACCESS_LOG.append((perf_counter(), call_type, latency_ms))
    _persist_npu_access(call_type, latency_ms)


def get_npu_access_count_24h() -> int:
    cutoff = perf_counter() - _NPU_24H
    with _NPU_ACCESS_LOG_LOCK:
        return sum(1 for t, _, _ in _NPU_ACCESS_LOG if t >= cutoff)


_NPU_CALL_TYPE_LABELS: dict[str, str] = {
    "chat": "Chat Assistant",
    "ranking": "Model Ranking",
    "enrichment": "Model Classification",
    "inference": "General Inference",
}


def get_npu_activity_details() -> dict[str, Any]:
    cutoff = perf_counter() - _NPU_24H
    now = perf_counter()
    wall_now = datetime.now()
    with _NPU_ACCESS_LOG_LOCK:
        recent = [(t, ct, lat) for t, ct, lat in _NPU_ACCESS_LOG if t >= cutoff]

    total = len(recent)
    by_type_raw: dict[str, list[float]] = {}
    by_type_last: dict[str, float] = {}
    all_latencies: list[float] = []
    for t, ct, lat in recent:
        by_type_raw.setdefault(ct, []).append(lat)
        if ct not in by_type_last or t > by_type_last[ct]:
            by_type_last[ct] = t
        if lat > 0:
            all_latencies.append(lat)

    last_call_ago = round(now - recent[-1][0], 1) if recent else None

    # Per-app breakdown with friendly names, usage duration, and last-used timestamp
    apps: list[dict[str, Any]] = []
    for ct, lats in sorted(by_type_raw.items(), key=lambda x: len(x[1]), reverse=True):
        valid = [l for l in lats if l > 0]
        total_ms = sum(valid)
        last_perf = by_type_last.get(ct, now)
        secs_ago = now - last_perf
        last_used_wall = wall_now - timedelta(seconds=secs_ago)
        apps.append({
            "id": ct,
            "name": _NPU_CALL_TYPE_LABELS.get(ct, ct.replace("_", " ").title()),
            "calls": len(lats),
            "total_time_ms": round(total_ms),
            "total_time_display": _format_duration_ms(total_ms),
            "avg_latency_ms": round(total_ms / len(valid)) if valid else 0,
            "last_used": last_used_wall.strftime("%I:%M %p").lstrip("0"),
        })

    total_usage_ms = sum(l for l in all_latencies)

    return {
        "total": total,
        "apps": apps,
        "total_usage_ms": round(total_usage_ms),
        "total_usage_display": _format_duration_ms(total_usage_ms),
        "avg_latency_ms": round(sum(all_latencies) / len(all_latencies)) if all_latencies else 0,
        "min_latency_ms": round(min(all_latencies)) if all_latencies else 0,
        "max_latency_ms": round(max(all_latencies)) if all_latencies else 0,
        "last_call_seconds_ago": last_call_ago,
        "system_npu_processes": detect_npu_processes(),
    }


def _format_duration_ms(ms: float) -> str:
    if ms < 1000:
        return f"{round(ms)} ms"
    secs = ms / 1000
    if secs < 60:
        return f"{secs:.1f}s"
    mins = secs / 60
    if mins < 60:
        return f"{mins:.1f}m"
    return f"{mins / 60:.1f}h"

# ---------------------------------------------------------------------------
# In-memory snapshot / summary / history cache
# ---------------------------------------------------------------------------
_SNAPSHOT_CACHE: dict[str, Any] | None = None
_SNAPSHOT_CACHE_LOCK = Lock()

MODEL_EXTENSIONS = {".gguf", ".onnx", ".safetensors", ".bin", ".pt", ".pth"}
SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "$recycle.bin",
    "system volume information",
    "recovery",
    "windows",
    "perflogs",
}


def ensure_data_dirs() -> None:
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Snapshot cache helpers
# ---------------------------------------------------------------------------


def _npu_enrich_consumer_apps(
    models: list[dict[str, Any]],
    foundry_local: dict[str, Any],
) -> None:
    """Batch-classify 'Local files only' models via NPU.  Mutates in place."""
    unknowns = [
        (i, m) for i, m in enumerate(models)
        if m.get("used_by_app") == "Local files only"
    ]
    if not unknowns:
        return

    lines = []
    for idx, (_, m) in enumerate(unknowns[:15]):
        lines.append(
            f"{idx}. name={m.get('name')} path={m.get('path')} "
            f"runtime={m.get('runtime')} format={m.get('format')}"
        )

    content = npu_quick_inference(
        foundry_local,
        system_prompt=(
            "For each AI model file, guess which application most likely uses it "
            "based on its name, path, and format. Reply with one line per model: "
            "INDEX: APP_NAME\n"
            "Choose from: Visual Studio, VS Code, Microsoft Office, Copilot, "
            "ComfyUI, InvokeAI, Hugging Face, Windows AI, Stable Diffusion, "
            "Custom project, Research/experimentation, Unknown"
        ),
        user_prompt="\n".join(lines),
        max_tokens=150,
    )
    if not content:
        return

    for line in content.splitlines():
        match = re.match(r"(\d+)\s*[:.]\s*(.+)", line.strip())
        if not match:
            continue
        idx = int(match.group(1))
        app_name = match.group(2).strip().rstrip(".")
        if 0 <= idx < len(unknowns) and app_name.lower() != "unknown":
            original_idx = unknowns[idx][0]
            models[original_idx]["used_by_app"] = f"{app_name} (NPU-inferred)"


def _build_cache(snapshots: list[dict[str, Any]], history: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the full cache dict from pre-computed pieces."""
    summary = summarize_snapshots(snapshots)
    latest = snapshots[0] if snapshots else {}

    # NPU-enrich "Local files only" model consumer labels
    foundry_local = latest.get("foundry_local") if isinstance(latest, dict) else {}
    if isinstance(foundry_local, dict) and foundry_local.get("service_endpoint"):
        _npu_enrich_consumer_apps(summary.get("top_models", []), foundry_local)

    return {
        "snapshots": snapshots,
        "summary": summary,
        "history": history,
        "latest": latest,
        "foundry_local": foundry_local if isinstance(foundry_local, dict) else {},
        "acceleration": latest.get("acceleration") if isinstance(latest, dict) else {},
    }


def invalidate_snapshot_cache() -> None:
    """Clear the in-memory cache so the next access rebuilds it."""
    global _SNAPSHOT_CACHE
    with _SNAPSHOT_CACHE_LOCK:
        _SNAPSHOT_CACHE = None


def refresh_snapshot_cache(db_path: Path | None = None) -> dict[str, Any]:
    """Rebuild and atomically swap the cache from disk."""
    global _SNAPSHOT_CACHE
    from .store import historical_metrics as _hm

    snapshots = _load_all_snapshots_from_disk()
    history = _hm(db_path or DB_PATH)
    cache = _build_cache(snapshots, history)
    with _SNAPSHOT_CACHE_LOCK:
        _SNAPSHOT_CACHE = cache
    return cache


def get_snapshot_cache(db_path: Path | None = None) -> dict[str, Any]:
    """Return the current cache, rebuilding from disk if needed."""
    with _SNAPSHOT_CACHE_LOCK:
        if _SNAPSHOT_CACHE is not None:
            return _SNAPSHOT_CACHE
    return refresh_snapshot_cache(db_path)


def _read_benchmark_control() -> dict[str, Any]:
    control = load_json(BENCHMARK_CONTROL_PATH) if BENCHMARK_CONTROL_PATH.exists() else {}
    if not isinstance(control, dict):
        control = {}
    return {
        "run_token": int(control.get("run_token", 0) or 0),
        "status": str(control.get("status", "idle") or "idle"),
        "block_until": float(control.get("block_until", 0.0) or 0.0),
    }


def _write_benchmark_control(control: dict[str, Any]) -> None:
    BENCHMARK_CONTROL_PATH.write_text(json.dumps(control, indent=2), encoding="utf-8")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def powershell_json(command: str) -> list[str]:
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                command,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []

    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    return lines


def powershell_json_object(command: str, timeout: int = 20) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                command,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return {}

    return parse_json_object_from_text(completed.stdout or "")


def load_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def load_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def display_model_name(model_name: str | None) -> str | None:
    if not model_name:
        return None

    lowered = str(model_name).lower()
    if "phisilica" in lowered or "phi-silica" in lowered or "phi silica" in lowered:
        return "Phi Silica"
    if "phi-4-mini" in lowered:
        return "Phi-4 Mini"

    return str(model_name).split(":", 1)[0]


def normalize_model_note(note: str | None, raw_model_name: str | None) -> str:
    text = str(note or "").strip()
    if not text:
        return ""

    friendly_name = display_model_name(raw_model_name)
    if raw_model_name and friendly_name and raw_model_name in text:
        return text.replace(str(raw_model_name), friendly_name)
    return text


def normalize_mcp_security_report(report: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(report, dict):
        return report

    raw_model_name = str(report.get("analysis_model") or "").strip() or None
    if raw_model_name:
        report["analysis_model"] = display_model_name(raw_model_name)
    report["analysis_note"] = normalize_model_note(report.get("analysis_note"), raw_model_name)

    # Ensure CRITICAL is present in top-level risk_counts
    if isinstance(report.get("risk_counts"), dict) and "CRITICAL" not in report["risk_counts"]:
        report["risk_counts"] = {"CRITICAL": 0, **report["risk_counts"]}

    for item in report.get("config_results", []):
        if not isinstance(item, dict):
            continue
        item_raw_model_name = str(item.get("analysis_model") or "").strip() or None
        if item_raw_model_name:
            item["analysis_model"] = display_model_name(item_raw_model_name)
        item["analysis_note"] = normalize_model_note(item.get("analysis_note"), item_raw_model_name)
        # Ensure CRITICAL is present in per-config risk_counts
        if isinstance(item.get("risk_counts"), dict) and "CRITICAL" not in item["risk_counts"]:
            item["risk_counts"] = {"CRITICAL": 0, **item["risk_counts"]}

    # Ensure threat_category exists on all findings
    for finding in report.get("findings", []):
        if isinstance(finding, dict) and "threat_category" not in finding:
            finding["threat_category"] = "Policy Violation"

    return report


def normalize_model_key(model_name: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(model_name or "").lower())


def detect_processor_vendor(
    cpu_name: str | None,
    cpu_manufacturer: str | None,
    system_model: str | None = None,
) -> str | None:
    combined = " ".join(
        part for part in (cpu_name, cpu_manufacturer, system_model) if str(part or "").strip()
    ).lower()
    if any(token in combined for token in ("qualcomm", "snapdragon", "hexagon", "microsoft sq")):
        return "Qualcomm"
    if any(token in combined for token in ("intel", "genuineintel", "core ultra", "ai boost")):
        return "Intel"
    if any(token in combined for token in ("amd", "authenticamd", "ryzen ai", "ryzen")):
        return "AMD"
    return None


def format_copilot_pc_label(system_model: str | None, cpu_vendor: str | None) -> str | None:
    label = str(system_model or "").strip()
    if not label:
        return cpu_vendor

    cleaned = re.sub(r"\s+for\s+business\b", "", label, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(\d+)(?:st|nd|rd|th)\s+edition\b", r"\1", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+with\s+(intel|qualcomm|amd)\b.*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,")

    if cpu_vendor and cpu_vendor.lower() not in cleaned.lower():
        return f"{cleaned}, {cpu_vendor}"
    return cleaned


def detect_device_profile() -> dict[str, Any]:
    details = powershell_json(
        (
            "$cs = Get-CimInstance Win32_ComputerSystem | Select-Object -First 1 Manufacturer, Model; "
            "$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1 Name, Manufacturer; "
            "\"$($cs.Manufacturer)|$($cs.Model)|$($cpu.Name)|$($cpu.Manufacturer)\""
        )
    )

    manufacturer = ""
    system_model = ""
    cpu_name = platform.processor() or ""
    cpu_manufacturer = ""

    if details:
        parts = details[0].split("|", 3)
        manufacturer = parts[0].strip() if len(parts) > 0 else ""
        system_model = parts[1].strip() if len(parts) > 1 else ""
        cpu_name = parts[2].strip() if len(parts) > 2 else cpu_name
        cpu_manufacturer = parts[3].strip() if len(parts) > 3 else ""

    cpu_vendor = detect_processor_vendor(cpu_name, cpu_manufacturer, system_model)
    return {
        "device_manufacturer": manufacturer,
        "device_model": system_model,
        "processor_name": cpu_name,
        "processor_vendor": cpu_vendor,
        "copilot_pc_type": format_copilot_pc_label(system_model, cpu_vendor),
    }


def estimate_token_count(text: str | None) -> int:
    words = re.findall(r"\S+", str(text or ""))
    return max(1, int(round(len(words) * 1.3))) if words else 0


def estimated_backend_power_watts(backend: str | None) -> float:
    label = str(backend or "").upper()
    if label == "NPU":
        return 4.5
    if label == "GPU":
        return 35.0
    return 18.0


def benchmark_ready_state(
    candidate_models: list[dict[str, Any]] | None = None,
    analysis_backend: str | None = None,
    status_message: str | None = None,
) -> dict[str, Any]:
    return {
        "available": True,
        "status": "not_run",
        "status_message": status_message
        or "Benchmark results were reset. Select one or more C: drive models, then run benchmark.",
        "last_run": None,
        "results": [],
        "analysis_backend": str(analysis_backend or "CPU").upper(),
        "fastest_model": None,
        "best_tokens_per_second": None,
        "candidate_models": candidate_models or [],
        "selected_models": [],
        "best_efficiency_model": None,
    }


def _begin_benchmark_run() -> int:
    global _BENCHMARK_RUN_TOKEN, _BENCHMARK_IS_RUNNING
    with _BENCHMARK_STATE_LOCK:
        control = _read_benchmark_control()
        _BENCHMARK_RUN_TOKEN = int(control.get("run_token", 0) or 0) + 1
        _BENCHMARK_IS_RUNNING = True
        BENCHMARK_CANCEL_EVENT.clear()
        _write_benchmark_control(
            {
                "run_token": _BENCHMARK_RUN_TOKEN,
                "status": "running",
                "block_until": float(control.get("block_until", 0.0) or 0.0),
            }
        )
        return _BENCHMARK_RUN_TOKEN


def _cancel_benchmark_run() -> int:
    global _BENCHMARK_RUN_TOKEN, _BENCHMARK_IS_RUNNING, _BENCHMARK_RESET_BLOCK_UNTIL
    with _BENCHMARK_STATE_LOCK:
        control = _read_benchmark_control()
        _BENCHMARK_RUN_TOKEN = int(control.get("run_token", 0) or 0) + 1
        _BENCHMARK_IS_RUNNING = False
        _BENCHMARK_RESET_BLOCK_UNTIL = perf_counter() + 2.5
        BENCHMARK_CANCEL_EVENT.set()
        _write_benchmark_control(
            {
                "run_token": _BENCHMARK_RUN_TOKEN,
                "status": "cancelled",
                "block_until": _BENCHMARK_RESET_BLOCK_UNTIL,
            }
        )
        return _BENCHMARK_RUN_TOKEN


def _finish_benchmark_run(run_token: int) -> None:
    global _BENCHMARK_IS_RUNNING
    with _BENCHMARK_STATE_LOCK:
        if run_token == _BENCHMARK_RUN_TOKEN:
            _BENCHMARK_IS_RUNNING = False
            control = _read_benchmark_control()
            if int(control.get("run_token", 0) or 0) == run_token and str(control.get("status")) == "running":
                _write_benchmark_control(
                    {
                        "run_token": run_token,
                        "status": "idle",
                        "block_until": float(control.get("block_until", 0.0) or 0.0),
                    }
                )


def _benchmark_run_is_current(run_token: int) -> bool:
    with _BENCHMARK_STATE_LOCK:
        control = _read_benchmark_control()
        return (
            run_token == _BENCHMARK_RUN_TOKEN
            and int(control.get("run_token", 0) or 0) == run_token
            and str(control.get("status", "")) == "running"
            and not BENCHMARK_CANCEL_EVENT.is_set()
        )


def _benchmark_start_allowed() -> bool:
    with _BENCHMARK_STATE_LOCK:
        control = _read_benchmark_control()
        return perf_counter() >= max(_BENCHMARK_RESET_BLOCK_UNTIL, float(control.get("block_until", 0.0) or 0.0))


def _load_benchmark_cache_state() -> dict[str, Any]:
    if BENCHMARK_CACHE_PATH.exists():
        return load_json(BENCHMARK_CACHE_PATH)
    return {}


def _write_benchmark_cache_state(result: dict[str, Any], run_token: int | None = None) -> bool:
    with _BENCHMARK_STATE_LOCK:
        control = _read_benchmark_control()
        if run_token is not None and (
            run_token != _BENCHMARK_RUN_TOKEN
            or int(control.get("run_token", 0) or 0) != run_token
            or str(control.get("status", "")) != "running"
            or BENCHMARK_CANCEL_EVENT.is_set()
        ):
            return False
        BENCHMARK_CACHE_PATH.write_text(json.dumps(result, indent=2), encoding="utf-8")
        return True


def reset_model_benchmarks(
    candidate_models: list[dict[str, Any]] | None = None,
    analysis_backend: str | None = None,
    cancelled: bool = True,
) -> dict[str, Any]:
    _cancel_benchmark_run()
    cached = _load_benchmark_cache_state()
    result = benchmark_ready_state(
        candidate_models=candidate_models if candidate_models is not None else cached.get("candidate_models", []),
        analysis_backend=analysis_backend or cached.get("analysis_backend") or "CPU",
        status_message=(
            "Benchmark stopped and reset. Ready to run again."
            if cancelled
            else "Benchmark results were reset. Ready to run again."
        ),
    )
    _write_benchmark_cache_state(result)
    return result


def fetch_json(url: str, payload: dict[str, Any] | None = None, timeout: float = 10) -> dict[str, Any]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_json_from_candidates(
    urls: list[str],
    payload: dict[str, Any] | None = None,
    timeout: float = 10,
) -> tuple[dict[str, Any], str]:
    last_error: Exception | None = None
    for url in urls:
        try:
            return fetch_json(url, payload, timeout=timeout), url
        except (
            HTTPError,
            URLError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            last_error = exc

    if last_error is not None:
        raise last_error
    raise ValueError("No candidate URLs were provided.")


def choose_npu_mcp_model(foundry_local: dict[str, Any] | None) -> tuple[str | None, str | None, str]:
    endpoint = str((foundry_local or {}).get("service_endpoint") or "").strip()
    if not endpoint:
        return None, None, "No local Foundry endpoint is available for NPU scanning."

    try:
        payload = fetch_json(f"{endpoint.rstrip('/')}/v1/models", timeout=5)
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        return endpoint, None, f"The local Foundry endpoint could not be reached for NPU scanning: {exc}"

    models = [str(item.get("id")) for item in payload.get("data", []) if item.get("id")]
    preferred = next((model for model in models if "npu" in model.lower()), None)
    if preferred:
        return endpoint, preferred, f"NPU-assisted review is active via {display_model_name(preferred)}."

    return endpoint, None, "No NPU-tagged local Foundry model is currently available for MCP scanning."


# ---------------------------------------------------------------------------
# Generic NPU inference helper
# ---------------------------------------------------------------------------
_NPU_MODEL_CACHE: dict[str, Any] = {}
_NPU_MODEL_CACHE_EXPIRES = 0.0
_NPU_MODEL_CACHE_TTL = 60.0


def resolve_npu_model(foundry_local: dict[str, Any] | None) -> tuple[str | None, str | None]:
    """Return (endpoint, npu_model_id) with 60 s TTL cache."""
    global _NPU_MODEL_CACHE, _NPU_MODEL_CACHE_EXPIRES

    endpoint = str((foundry_local or {}).get("service_endpoint") or "").strip()
    if not endpoint:
        return None, None

    now = perf_counter()
    if (
        _NPU_MODEL_CACHE.get("endpoint") == endpoint
        and now < _NPU_MODEL_CACHE_EXPIRES
    ):
        return _NPU_MODEL_CACHE.get("endpoint"), _NPU_MODEL_CACHE.get("model")

    try:
        payload = fetch_json(f"{endpoint.rstrip('/')}/v1/models", timeout=5)
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        return endpoint, None

    models = [str(item.get("id")) for item in payload.get("data", []) if item.get("id")]
    preferred = next((m for m in models if "npu" in m.lower()), None)
    _NPU_MODEL_CACHE = {"endpoint": endpoint, "model": preferred}
    _NPU_MODEL_CACHE_EXPIRES = now + _NPU_MODEL_CACHE_TTL
    return endpoint, preferred


def npu_quick_inference(
    foundry_local: dict[str, Any] | None,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int = 120,
    timeout: float = 30,
    call_type: str = "enrichment",
) -> str | None:
    """One-shot NPU inference via Foundry Local.  Returns None when unavailable."""
    endpoint, model_id = resolve_npu_model(foundry_local)
    if not endpoint or not model_id:
        return None

    payload = {
        "model": model_id,
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "stream": False,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    t0 = perf_counter()
    try:
        result = fetch_json(
            f"{endpoint.rstrip('/')}/v1/chat/completions", payload, timeout=timeout,
        )
        latency = (perf_counter() - t0) * 1000
        record_npu_access(call_type, latency)
        return (
            result.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
        ) or None
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        return None


def choose_benchmark_models(
    endpoint_models: list[str],
    foundry_local: dict[str, Any] | None,
    discovered_models: list[dict[str, Any]] | None = None,
) -> list[str]:
    installed_keys = {
        normalize_model_key(model.get("name"))
        for model in (discovered_models or [])
        if model.get("runtime") == "foundry-local"
    }
    recent_keys = {
        normalize_model_key(name)
        for name in (foundry_local or {}).get("recent_requests", {}).keys()
    }

    ranked: list[tuple[int, str]] = []
    for model_id in endpoint_models:
        score = 0
        key = normalize_model_key(model_id)
        lowered = str(model_id).lower()
        if "npu" in lowered:
            score += 100
        if key in recent_keys:
            score += 40
        if key in installed_keys:
            score += 25
        if "mini" in lowered or "small" in lowered:
            score += 10
        ranked.append((score, model_id))

    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected: list[str] = []
    seen: set[str] = set()
    for _, model_id in ranked:
        if model_id in seen:
            continue
        seen.add(model_id)
        selected.append(model_id)
        if len(selected) >= 4:
            break
    return selected


def backend_for_model(model_id: str, preferred_backend: str) -> str:
    lowered = str(model_id).lower()
    preferred = str(preferred_backend or "CPU").upper()
    if preferred.startswith("NPU"):
        preferred = "NPU"
    elif preferred.startswith("GPU"):
        preferred = "GPU"
    else:
        preferred = "CPU"
    if "cpu" in lowered:
        return "CPU"
    if "npu" in lowered:
        return "NPU"
    if any(token in lowered for token in ("gpu", "cuda", "directml", "dml")):
        return "GPU"
    return preferred


def benchmark_candidate_models(
    endpoint_models: list[str],
    discovered_models: list[dict[str, Any]] | None,
    preferred_backend: str,
) -> list[dict[str, Any]]:
    endpoint_by_key: dict[str, list[str]] = {}
    for model_id in endpoint_models:
        endpoint_by_key.setdefault(normalize_model_key(model_id), []).append(model_id)

    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    matched_endpoint_ids: set[str] = set()

    c_drive_models = [
        model
        for model in (discovered_models or [])
        if str(model.get("drive", "")).upper() == "C:" and not model.get("on_usb")
    ]
    c_drive_models.sort(key=lambda model: (str(model.get("runtime", "")), str(model.get("name", "")).lower()))

    for model in c_drive_models:
        label = str(model.get("name") or "Unknown model")
        runtime = str(model.get("runtime") or "file-scan")
        match_candidates = endpoint_by_key.get(normalize_model_key(label), [])
        benchmark_model_id = match_candidates[0] if match_candidates else None
        if benchmark_model_id:
            matched_endpoint_ids.add(benchmark_model_id)

        candidate_id = benchmark_model_id or f"inventory::{model.get('path')}"
        if candidate_id in seen_ids:
            continue
        seen_ids.add(candidate_id)
        candidates.append(
            {
                "id": candidate_id,
                "label": label,
                "backend": backend_for_model(benchmark_model_id or label, preferred_backend),
                "location": str(model.get("location") or "C: drive"),
                "runtime": runtime,
                "path": model.get("path"),
                "benchmark_model_id": benchmark_model_id,
                "benchmarkable": bool(benchmark_model_id),
            }
        )

    for model_id in endpoint_models:
        if model_id in matched_endpoint_ids:
            continue
        if model_id in seen_ids:
            continue
        seen_ids.add(model_id)
        candidates.append(
            {
                "id": model_id,
                "label": display_model_name(model_id) or model_id,
                "backend": backend_for_model(model_id, preferred_backend),
                "location": "Foundry Local endpoint",
                "runtime": "foundry-local",
                "path": None,
                "benchmark_model_id": model_id,
                "benchmarkable": True,
            }
        )

    runtime_priority = {
        "foundry-local": 0,
        "windows-ai": 1,
        "openvino": 2,
        "onnx": 3,
        "ollama": 4,
        "lm-studio": 5,
        "hugging-face": 6,
        "file-scan": 7,
    }
    candidates.sort(
        key=lambda item: (
            not bool(item.get("benchmarkable")),
            runtime_priority.get(str(item.get("runtime", "")), 99),
            str(item.get("label", "")).lower(),
        )
    )
    return candidates


def collect_benchmark_sources(
    foundry_local: dict[str, Any] | None,
    windows_ai_runtime: dict[str, Any] | None,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    source_map: dict[str, dict[str, Any]] = {}
    endpoint_models: list[str] = []

    foundry_endpoint = str((foundry_local or {}).get("service_endpoint") or "").strip()
    if foundry_endpoint:
        try:
            payload = fetch_json(f"{foundry_endpoint.rstrip('/')}/v1/models", timeout=5)
            for item in payload.get("data", []):
                model_id = str(item.get("id") or "").strip()
                if not model_id:
                    continue
                if model_id not in source_map:
                    endpoint_models.append(model_id)
                source_map[model_id] = {
                    "endpoint": foundry_endpoint,
                    "runtime": "foundry-local",
                    "location": "Foundry Local endpoint",
                }
        except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
            pass

    windows_endpoint = str((windows_ai_runtime or {}).get("service_endpoint") or "").strip()
    for model_id in [str(item) for item in (windows_ai_runtime or {}).get("models", []) if str(item).strip()]:
        if model_id not in source_map:
            endpoint_models.append(model_id)
            source_map[model_id] = {
                "endpoint": windows_endpoint,
                "runtime": "windows-ai",
                "location": "Windows Copilot Runtime (AI Toolkit)",
            }

    return endpoint_models, source_map


def benchmark_failure_message(candidate: dict[str, Any], exc: Exception | None = None) -> str:
    runtime = str(candidate.get("benchmark_runtime") or candidate.get("runtime") or "").strip().lower()
    label = str(
        candidate.get("label")
        or display_model_name(candidate.get("benchmark_model_id") or candidate.get("id") or "Local model")
    ).strip()
    error_text = str(exc).strip() if exc else ""

    if runtime == "windows-ai":
        return (
            f"{label} is installed on this PC, but its local Windows AI Toolkit runtime is not currently awake or listening for requests. "
            "That means the model is present, but the dashboard cannot reach the local endpoint for a live benchmark yet. "
            "Open Phi Silica once in the VS Code AI Toolkit playground to wake the runtime, then rerun the benchmark."
        )

    return error_text or f"{label} could not be reached for benchmarking."


def benchmark_prompt_for_candidate(candidate: dict[str, Any], benchmark_model_id: str) -> tuple[str, int]:
    backend_label = str(candidate.get("backend") or "").upper()
    lowered = str(benchmark_model_id or "").lower()
    if backend_label == "NPU" or "npu" in lowered or "phi-silica" in lowered:
        return (
            "In five short bullet points, explain why local NPU AI on a Copilot+ PC is useful for private, fast on-device experiences.",
            56,
        )
    if backend_label == "GPU":
        return ("Write two short sentences saying the local GPU benchmark is working.", 20)
    return ("Write one short sentence saying the local benchmark is working.", 16)


def run_model_benchmarks(
    foundry_local: dict[str, Any] | None,
    acceleration: dict[str, Any] | None,
    windows_ai_runtime: dict[str, Any] | None = None,
    discovered_models: list[dict[str, Any]] | None = None,
    selected_model_ids: list[str] | None = None,
    force: bool = False,
    run_token: int | None = None,
) -> dict[str, Any]:
    ensure_data_dirs()
    cached = load_json(BENCHMARK_CACHE_PATH) if BENCHMARK_CACHE_PATH.exists() else {}
    monitor_descriptor = discover_npu_monitor_descriptor()
    preferred_backend = str((acceleration or {}).get("preferred_backend", "cpu")).upper()
    endpoint_models, benchmark_sources = collect_benchmark_sources(foundry_local, windows_ai_runtime)
    if not endpoint_models:
        return {
            "available": False,
            "status": "unavailable",
            "status_message": "No active local Foundry or Windows AI runtime benchmark endpoint is available right now.",
            "last_run": None,
            "results": [],
            "analysis_backend": preferred_backend,
            "fastest_model": None,
            "best_tokens_per_second": None,
            "candidate_models": [],
            "selected_models": [],
            "best_efficiency_model": None,
        }

    candidates = benchmark_candidate_models(endpoint_models, discovered_models, preferred_backend)
    for candidate in candidates:
        benchmark_model_id = str(candidate.get("benchmark_model_id") or "").strip()
        source = benchmark_sources.get(benchmark_model_id)
        if source:
            candidate["benchmark_endpoint"] = source.get("endpoint")
            candidate["benchmark_runtime"] = source.get("runtime")
            if not candidate.get("location"):
                candidate["location"] = source.get("location")
            if str(candidate.get("runtime") or "").strip() == "file-scan":
                candidate["runtime"] = source.get("runtime")

    if force and not _benchmark_start_allowed():
        result = benchmark_ready_state(
            candidate_models=candidates,
            analysis_backend=preferred_backend,
            status_message="Benchmark stopped and reset. Ready to run again.",
        )
        _write_benchmark_cache_state(result)
        if run_token is not None:
            _finish_benchmark_run(run_token)
        return result

    if not force:
        if cached:
            cached["candidate_models"] = candidates
            selected_lookup = {item.get("id") for item in cached.get("selected_models", []) if isinstance(item, dict)}
            cached["selected_models"] = [item for item in candidates if item.get("id") in selected_lookup]
            if "selected_models" not in cached:
                cached["selected_models"] = []
            return cached
        return {
            "available": True,
            "status": "not_run",
            "status_message": "Select one or more C: drive models, then run benchmark. USB-connected drive models are not tested here.",
            "last_run": None,
            "results": [],
            "analysis_backend": preferred_backend,
            "fastest_model": None,
            "best_tokens_per_second": None,
            "candidate_models": candidates,
            "selected_models": [],
            "best_efficiency_model": None,
        }

    candidate_by_id = {item["id"]: item for item in candidates}
    if selected_model_ids is not None:
        selected_lookup = {str(model_id) for model_id in selected_model_ids if str(model_id).strip()}
        selected_candidates = [candidate_by_id[item_id] for item_id in selected_lookup if item_id in candidate_by_id]
    else:
        default_ids = set(choose_benchmark_models(endpoint_models, foundry_local, discovered_models))
        selected_candidates = [
            item for item in candidates if item.get("benchmark_model_id") in default_ids or item.get("id") in default_ids
        ]

    runnable_candidates = [item for item in selected_candidates if item.get("benchmark_model_id")]
    if not selected_candidates:
        no_explicit_selection = selected_model_ids is not None and not any(
            str(model_id).strip() for model_id in selected_model_ids
        )
        result = {
            "available": True,
            "status": "no_models",
            "status_message": (
                "Select one or more C: drive models to run the benchmark."
                if no_explicit_selection
                else (
                    "None of the selected C: drive models are currently runnable from Foundry."
                    if selected_model_ids is not None
                    else "No runnable C: drive models were returned by Foundry for benchmarking."
                )
            ),
            "last_run": utc_now(),
            "results": [],
            "analysis_backend": preferred_backend,
            "fastest_model": None,
            "best_tokens_per_second": None,
            "candidate_models": candidates,
            "selected_models": [],
            "best_efficiency_model": None,
        }
        _write_benchmark_cache_state(result)
        return result

    run_token = run_token if run_token is not None else _begin_benchmark_run()
    running_state = {
        "available": True,
        "status": "running",
        "status_message": f"Benchmark running across {len(selected_candidates)} selected model(s)...",
        "last_run": None,
        "results": [],
        "analysis_backend": preferred_backend,
        "fastest_model": None,
        "best_tokens_per_second": None,
        "candidate_models": candidates,
        "selected_models": selected_candidates,
        "best_efficiency_model": None,
    }
    _write_benchmark_cache_state(running_state, run_token=run_token)

    benchmark_results: list[dict[str, Any]] = []
    seen_runnable_ids: set[str] = set()
    try:
        for candidate in selected_candidates:
            if not _benchmark_run_is_current(run_token):
                return _load_benchmark_cache_state() or benchmark_ready_state(
                    candidate_models=candidates,
                    analysis_backend=preferred_backend,
                    status_message="Benchmark stopped and reset. Ready to run again.",
                )

            benchmark_model_id = candidate.get("benchmark_model_id")
            if not benchmark_model_id:
                benchmark_results.append(
                    {
                        "model": candidate.get("label"),
                        "model_id": candidate.get("id"),
                        "backend": candidate.get("backend"),
                        "latency_ms": None,
                        "tokens_per_second": None,
                        "estimated_power_watts": estimated_backend_power_watts(candidate.get("backend")),
                        "tokens_per_watt": None,
                        "cpu_utilization_pct": None,
                        "gpu_utilization_pct": None,
                        "npu_utilization_pct": None,
                        "estimated_energy_wh": None,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "total_tokens": 0,
                        "status": "inventory-only",
                        "preview": "Discovered on C: drive, but no active local runtime endpoint is available for a direct benchmark.",
                    }
                )
                continue

            if benchmark_model_id in seen_runnable_ids:
                continue
            seen_runnable_ids.add(benchmark_model_id)
            benchmark_endpoint = str(candidate.get("benchmark_endpoint") or "").strip()
            if not benchmark_endpoint:
                benchmark_results.append(
                    {
                        "model": candidate.get("label") or display_model_name(benchmark_model_id),
                        "model_id": benchmark_model_id,
                        "backend": candidate.get("backend") or preferred_backend,
                        "latency_ms": None,
                        "tokens_per_second": None,
                        "estimated_power_watts": estimated_backend_power_watts(candidate.get("backend") or preferred_backend),
                        "tokens_per_watt": None,
                        "cpu_utilization_pct": None,
                        "gpu_utilization_pct": None,
                        "npu_utilization_pct": None,
                        "estimated_energy_wh": None,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "total_tokens": 0,
                        "status": "error",
                        "preview": benchmark_failure_message(candidate),
                    }
                )
                continue

            prompt_text, max_tokens = benchmark_prompt_for_candidate(candidate, benchmark_model_id)
            is_npu_benchmark = str(candidate.get("backend") or preferred_backend).upper() == "NPU"

            def invoke_benchmark_prompt() -> tuple[dict[str, Any], str]:
                return fetch_json_from_candidates(
                    [
                        f"{benchmark_endpoint.rstrip('/')}/v1/chat/completions",
                        f"{benchmark_endpoint.rstrip('/').replace('127.0.0.1', 'localhost')}/v1/chat/completions",
                    ],
                    {
                        "model": benchmark_model_id,
                        "temperature": 0.0,
                        "max_tokens": max_tokens,
                        "stream": False,
                        "messages": [
                            {
                                "role": "user",
                                "content": prompt_text,
                            }
                        ],
                    },
                    timeout=75,
                )

            utilization_samples: list[dict[str, float]] = []
            stop_event = Event()
            started = perf_counter()
            try:
                if is_npu_benchmark:
                    try:
                        fetch_json_from_candidates(
                            [
                                f"{benchmark_endpoint.rstrip('/')}/v1/chat/completions",
                                f"{benchmark_endpoint.rstrip('/').replace('127.0.0.1', 'localhost')}/v1/chat/completions",
                            ],
                            {
                                "model": benchmark_model_id,
                                "temperature": 0.0,
                                "max_tokens": 10,
                                "stream": False,
                                "messages": [
                                    {
                                        "role": "user",
                                        "content": "Say: warmup complete.",
                                    }
                                ],
                            },
                            timeout=30,
                        )
                    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError, IndexError, KeyError, TypeError):
                        pass

                sampler = Thread(
                    target=collect_utilization_samples,
                    args=(stop_event, monitor_descriptor, utilization_samples),
                    daemon=True,
                )
                sampler.start()
                sleep(0.25)
                started = perf_counter()
                response, _ = invoke_benchmark_prompt()
                elapsed_seconds = max(perf_counter() - started, 0.001)
                stop_event.set()
                sampler.join(timeout=22)
                if not _benchmark_run_is_current(run_token):
                    return _load_benchmark_cache_state() or benchmark_ready_state(
                        candidate_models=candidates,
                        analysis_backend=preferred_backend,
                        status_message="Benchmark stopped and reset. Ready to run again.",
                    )
                message = str((((response.get("choices") or [{}])[0].get("message") or {}).get("content")) or "").strip()
                usage = response.get("usage", {}) or {}
                prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
                completion_tokens = int(usage.get("completion_tokens", 0) or 0)
                total_tokens = int(usage.get("total_tokens", 0) or 0)
                if completion_tokens <= 0:
                    completion_tokens = estimate_token_count(message)
                if total_tokens <= 0:
                    total_tokens = prompt_tokens + completion_tokens
                backend_label = str(candidate.get("backend") or preferred_backend)
                estimated_power = estimated_backend_power_watts(backend_label)
                tokens_per_watt = round((completion_tokens / elapsed_seconds) / estimated_power, 3) if completion_tokens else None
                estimated_energy_wh = round(estimated_power * elapsed_seconds / 3600, 4)
                utilization = summarize_utilization_samples(utilization_samples)

                if is_npu_benchmark and float(utilization.get("npu", 0.0) or 0.0) <= 0.0:
                    retry_samples: list[dict[str, float]] = []
                    retry_stop = Event()
                    retry_sampler = Thread(
                        target=collect_utilization_samples,
                        args=(retry_stop, monitor_descriptor, retry_samples),
                        daemon=True,
                    )
                    retry_sampler.start()
                    sleep(0.25)
                    retry_started = perf_counter()
                    try:
                        invoke_benchmark_prompt()
                    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError, IndexError, KeyError, TypeError):
                        pass
                    retry_elapsed = max(perf_counter() - retry_started, 0.001)
                    retry_stop.set()
                    retry_sampler.join(timeout=22)
                    retry_utilization = summarize_utilization_samples(retry_samples)
                    if float(retry_utilization.get("npu", 0.0) or 0.0) > float(utilization.get("npu", 0.0) or 0.0):
                        utilization = retry_utilization
                        elapsed_seconds = max(elapsed_seconds, retry_elapsed)

                benchmark_results.append(
                    {
                        "model": candidate.get("label") or display_model_name(benchmark_model_id),
                        "model_id": benchmark_model_id,
                        "backend": backend_label,
                        "latency_ms": round(elapsed_seconds * 1000, 1),
                        "tokens_per_second": round(completion_tokens / elapsed_seconds, 2) if completion_tokens else None,
                        "estimated_power_watts": estimated_power,
                        "tokens_per_watt": tokens_per_watt,
                        "cpu_utilization_pct": utilization["cpu"],
                        "gpu_utilization_pct": utilization["gpu"],
                        "npu_utilization_pct": utilization["npu"],
                        "estimated_energy_wh": estimated_energy_wh,
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": total_tokens,
                        "status": "ok",
                        "preview": message[:120],
                    }
                )
            except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError, IndexError, KeyError, TypeError) as exc:
                stop_event.set()
                sampler.join(timeout=22)
                utilization = summarize_utilization_samples(utilization_samples)
                benchmark_results.append(
                    {
                        "model": candidate.get("label") or display_model_name(benchmark_model_id),
                        "model_id": benchmark_model_id,
                        "backend": candidate.get("backend") or preferred_backend,
                        "latency_ms": None,
                        "tokens_per_second": None,
                        "estimated_power_watts": estimated_backend_power_watts(candidate.get("backend") or preferred_backend),
                        "tokens_per_watt": None,
                        "cpu_utilization_pct": utilization["cpu"] if utilization_samples else None,
                        "gpu_utilization_pct": utilization["gpu"] if utilization_samples else None,
                        "npu_utilization_pct": utilization["npu"] if utilization_samples else None,
                        "estimated_energy_wh": None,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "total_tokens": 0,
                        "status": "error",
                        "preview": benchmark_failure_message(candidate, exc),
                    }
                )

        successful = [item for item in benchmark_results if item.get("status") == "ok" and item.get("latency_ms") is not None]
        error_detail = next(
            (
                str(item.get("preview")).strip()
                for item in benchmark_results
                if item.get("status") == "error" and str(item.get("preview") or "").strip()
            ),
            "",
        )
        fastest = min(successful, key=lambda item: float(item.get("latency_ms", 0)), default=None)
        best_tps = max(
            (float(item.get("tokens_per_second", 0) or 0) for item in successful),
            default=0.0,
        )
        best_efficiency = max(
            successful,
            key=lambda item: float(item.get("tokens_per_watt", 0) or 0),
            default=None,
        )

        result = {
            "available": True,
            "status": "ok" if successful else "error",
            "status_message": (
                f"Benchmarked {len(successful)} runnable C: drive model(s). "
                + (
                    f"{len([item for item in benchmark_results if item.get('status') == 'inventory-only'])} selected model(s) were inventory-only. "
                    if any(item.get("status") == "inventory-only" for item in benchmark_results)
                    else ""
                )
                + "USB-connected drive models are not tested."
                if successful
                else (
                    f"No selected C: drive models completed the benchmark successfully. {error_detail}"
                    if error_detail
                    else "No selected C: drive models completed the benchmark successfully."
                )
            ),
            "last_run": utc_now(),
            "results": benchmark_results,
            "analysis_backend": preferred_backend,
            "fastest_model": fastest.get("model") if fastest else None,
            "best_tokens_per_second": round(best_tps, 2) if best_tps else None,
            "best_efficiency_model": best_efficiency.get("model") if best_efficiency else None,
            "candidate_models": candidates,
            "selected_models": selected_candidates,
        }
        if not _benchmark_run_is_current(run_token):
            return _load_benchmark_cache_state() or benchmark_ready_state(
                candidate_models=candidates,
                analysis_backend=preferred_backend,
                status_message="Benchmark stopped and reset. Ready to run again.",
            )
        if _write_benchmark_cache_state(result, run_token=run_token):
            return result
        return _load_benchmark_cache_state() or benchmark_ready_state(
            candidate_models=candidates,
            analysis_backend=preferred_backend,
            status_message="Benchmark stopped and reset. Ready to run again.",
        )
    finally:
        _finish_benchmark_run(run_token)


def parse_json_object_from_text(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return {}
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return {}


def review_mcp_config_with_npu(
    config_path: Path,
    servers: dict[str, dict[str, Any]],
    foundry_local: dict[str, Any] | None,
) -> dict[str, Any]:
    endpoint, model, status_message = choose_npu_mcp_model(foundry_local)
    result = {
        "npu_assisted": False,
        "analysis_backend": "CPU",
        "analysis_model": None,
        "analysis_note": status_message or "Using deterministic local rules only.",
        "findings": [],
    }

    if not endpoint or not model or not servers:
        return result

    config_summary = []
    for server_name, server_config in list(servers.items())[:8]:
        config_summary.append(
            {
                "server": server_name,
                "command": server_config.get("command"),
                "args": server_config.get("args", []),
                "url": server_config.get("url"),
                "env_keys": sorted(list((server_config.get("env") or {}).keys()))[:12],
            }
        )

    payload = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": 300,
        "stream": False,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are reviewing MCP server configs for concrete security risks. "
                    "Respond with JSON only using this exact shape: "
                    '{"summary":"...","findings":[{"server":"...","issue":"...","risk":"LOW|MEDIUM|HIGH"}]}. '
                    "Only report risks that are directly evident from the provided command, args, url, or env keys. "
                    "Do not flag ordinary local node/python execution, fixed local file paths, or normal hardcoded arguments by themselves."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Review this MCP config from {config_path}.\n"
                    f"Config summary:\n{json.dumps(config_summary, indent=2)}"
                ),
            },
        ],
    }

    try:
        response = fetch_json(f"{endpoint.rstrip('/')}/v1/chat/completions", payload, timeout=45)
        content = str(
            (((response.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        ).strip()
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError, IndexError, KeyError, TypeError) as exc:
        result["analysis_note"] = f"NPU review could not complete: {exc}"
        return result

    parsed = parse_json_object_from_text(content)
    friendly_model_name = display_model_name(model)
    result["npu_assisted"] = True
    result["analysis_backend"] = "NPU"
    result["analysis_model"] = friendly_model_name
    result["analysis_note"] = str(
        parsed.get("summary") or status_message or f"NPU-assisted review is active via {friendly_model_name}."
    )

    for item in parsed.get("findings", [])[:8]:
        issue = str(item.get("issue", "")).strip()
        server = str(item.get("server", "npu-review")).strip() or "npu-review"
        risk = str(item.get("risk", "LOW")).upper().strip() or "LOW"
        lowered_issue = issue.lower()
        concrete_risk_hints = (
            "encoded",
            "obfuscat",
            "invoke",
            "delete",
            "remove",
            "shell",
            "remote",
            "network",
            "credential",
            "secret",
            "token",
            "password",
            "http",
            "https",
            "download",
            "command injection",
        )
        if issue and risk in {"MEDIUM", "HIGH"} and any(hint in lowered_issue for hint in concrete_risk_hints):
            result["findings"].append(
                {
                    "server": server,
                    "tool": "npu-policy",
                    "issue": issue,
                    "risk": risk,
                    "config_path": str(config_path),
                }
            )

    return result


def backend_hint_from_text(*values: str | None) -> str | None:
    combined = " ".join(value for value in values if value).lower()
    if "npu" in combined or "neural" in combined:
        return "npu"
    if "gpu" in combined or "directml" in combined:
        return "gpu"
    if "cpu" in combined:
        return "cpu"
    return None


def folder_size_bytes(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            total += int(path.stat().st_size)
        except OSError:
            continue
    return total


def detect_usb_drives() -> list[dict[str, str]]:
    return []


def usb_drive_map() -> dict[str, str]:
    return {}


def classify_model_location(path: Path, usb_roots: dict[str, str] | None = None) -> tuple[str, bool]:
    lowered = str(path).lower()
    if ".foundry\\cache\\models" in lowered:
        return "Foundry Local cache", False
    if ".hybrid-ai-use-case-builder\\cache\\models" in lowered:
        return "Foundry on Windows cache", False
    if (
        ".aitk\\models" in lowered
        or "windows-ai-studio" in lowered
        or "\\packages\\microsoftwindows.client.aix" in lowered
        or "\\packages\\microsoftwindows.client.coreai" in lowered
        or "\\packages\\windowsworkload." in lowered
        or "\\microsoft\\office\\ai\\" in lowered
        or "silica" in lowered
    ):
        return "Windows AI cache", False
    if ".ollama\\models" in lowered:
        return "Ollama cache", False
    if "lm studio" in lowered or "lm-studio" in lowered:
        return "LM Studio cache", False
    if "huggingface" in lowered:
        return "Hugging Face cache", False
    if "\\downloads" in lowered:
        return "Downloads", False
    return "Local file scan", False


def is_model_file(path: Path) -> bool:
    if path.name.startswith("._"):
        return False

    suffix = path.suffix.lower()
    name = path.stem.lower()
    excluded_hints = (
        "tokenizer",
        "detokenizer",
        "config",
        "vocab",
        "merges",
        "special_tokens",
        "prompt",
        "template",
        "preprocessor",
        "added_tokens",
    )
    if any(hint in name for hint in excluded_hints):
        return False

    if suffix in {".gguf", ".onnx", ".safetensors", ".pt", ".pth"}:
        return True

    if suffix != ".bin":
        return False

    return "model" in name or "weights" in name


def model_root_for_file(path: Path) -> Path:
    generic_names = {
        "model",
        "openvino_model",
        "openvino_model_dy",
        "pytorch_model",
        "decoder_model",
        "encoder_model",
        "weights",
    }
    if path.stem.lower() in generic_names:
        return path.parent
    return path


def display_name_for_asset(path: Path, root_path: Path) -> str:
    generic_names = {
        "model",
        "openvino_model",
        "openvino_model_dy",
        "pytorch_model",
        "decoder_model",
        "encoder_model",
        "weights",
    }
    if root_path != path and root_path.name:
        if not re.fullmatch(r"v\d+", root_path.name.lower()):
            return root_path.name
        if root_path.parent.name:
            return root_path.parent.name
    if path.stem.lower() in generic_names and path.parent.name:
        return path.parent.name
    return path.stem


def is_known_runtime_cache(path: Path) -> bool:
    lowered = str(path).lower()
    return any(
        marker in lowered
        for marker in (
            ".foundry\\cache\\models",
            ".hybrid-ai-use-case-builder\\cache\\models",
            ".aitk\\models",
            ".ollama\\models",
        )
    )


def detect_foundry_local() -> dict[str, Any]:
    home = Path.home()
    foundry_roots = [
        home / ".foundry" / "cache" / "models",
        home / ".hybrid-ai-use-case-builder" / "cache" / "models",
        home / ".aitk" / "models",
    ]
    package_root = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local")) / "Packages"
    package_dirs = [
        path
        for path in package_root.glob("Microsoft.FoundryLocal*")
        if path.is_dir()
    ]

    latest_log_path = None
    log_dir = home / ".foundry" / "logs"
    if log_dir.exists():
        log_files = sorted(log_dir.glob("foundry*.log"), key=lambda item: item.stat().st_mtime, reverse=True)
        if log_files:
            latest_log_path = log_files[0]

    recent_requests: dict[str, int] = {}
    endpoint = None
    service_pid = None
    provider_ready = False
    provider_name = None
    catalog_model_count = 0

    if latest_log_path and latest_log_path.exists():
        try:
            log_text = latest_log_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            log_text = ""

        recent_requests = dict(
            Counter(re.findall(r"HandleChatCompletion(?:AsStream)?Request -> model:([^\s]+)", log_text)).most_common(10)
        )

        endpoints = re.findall(r"Found service endpoints:\s*(http://[^\s]+)", log_text)
        endpoint = endpoints[-1] if endpoints else None

        service_pids = re.findall(r"Service is started on .*? PID (\d+)!", log_text)
        service_pid = int(service_pids[-1]) if service_pids else None

        if "OpenVINOExecutionProvider" in log_text:
            provider_name = "OpenVINOExecutionProvider"
            provider_ready = "OpenVINOExecutionProvider is now in Ready state" in log_text

        catalog_counts = re.findall(r"Loaded cached model info for (\d+) models", log_text)
        catalog_model_count = int(catalog_counts[-1]) if catalog_counts else 0

    return {
        "installed": bool(package_dirs or any(path.exists() for path in foundry_roots)),
        "package_paths": [str(path) for path in package_dirs],
        "cache_roots": [str(path) for path in foundry_roots if path.exists()],
        "service_endpoint": endpoint,
        "service_pid": service_pid,
        "provider_name": provider_name,
        "provider_ready": provider_ready,
        "catalog_model_count": catalog_model_count,
        "recent_requests": recent_requests,
    }


def detect_windows_ai_runtime() -> dict[str, Any]:
    endpoint_candidates = [
        "http://127.0.0.1:5272",
        "http://localhost:5272",
        "http://[::1]:5272",
    ]
    endpoint = endpoint_candidates[0]
    process_path = None
    process_pid = None
    home = Path.home()
    aitk_root = home / ".aitk"
    aitk_model_root = aitk_root / "models"
    extension_root = home / ".vscode" / "extensions"
    extension_paths = [str(path) for path in extension_root.glob("ms-windows-ai-studio.windows-ai-studio-*") if path.is_dir()] if extension_root.exists() else []

    for proc in psutil.process_iter(["pid", "name", "exe", "cmdline"]):
        try:
            name = str(proc.info.get("name") or "").strip().lower()
            cmdline = " ".join(proc.info.get("cmdline") or []).lower()
            if "inference.service.agent" not in name and "inference.service.agent" not in cmdline:
                continue
            process_path = str(proc.info.get("exe") or "").strip() or None
            process_pid = int(proc.info.get("pid") or 0) or None
            break
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError, ValueError, TypeError):
            continue

    runtime_models: list[str] = []
    endpoint_ready = False
    status_message = "Windows Copilot Runtime was not detected."
    try:
        payload, chosen_url = fetch_json_from_candidates(
            [f"{item}/v1/models" for item in endpoint_candidates],
            timeout=3,
        )
        endpoint = chosen_url.rsplit("/v1/models", 1)[0]
        runtime_models = [str(item.get("id")) for item in payload.get("data", []) if item.get("id")]
        endpoint_ready = True
        if runtime_models:
            status_message = (
                f"Windows Copilot Runtime is ready with {len(runtime_models)} provisioned model(s), including "
                f"{', '.join((display_model_name(model) or model) for model in runtime_models[:3])}."
            )
        else:
            status_message = "Windows Copilot Runtime is running, but no provisioned models were returned yet."
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        if process_path:
            status_message = (
                "AI Toolkit Inference Agent is running, but the Windows runtime models endpoint on localhost:5272 "
                "did not respond yet."
            )

    phi_silica_hint = False
    if aitk_model_root.exists():
        phi_silica_hint = (aitk_model_root / "wcr").exists()

    if not phi_silica_hint and aitk_root.exists():
        for log_path in sorted(aitk_root.glob("*.log"), key=lambda item: item.stat().st_mtime, reverse=True)[:20]:
            text = load_text(log_path).lower()
            if any(token in text for token in ("phi silica", "phi-silica", "phisilica")):
                phi_silica_hint = True
                break

    if phi_silica_hint and not any("phi-silica" in model.lower() or "phisilica" in model.lower() for model in runtime_models):
        runtime_models.append("phi-silica")

    if runtime_models and not endpoint_ready and not process_path:
        status_message = (
            "Windows AI Toolkit artifacts were detected locally, including Phi Silica, even though the live "
            "runtime endpoint is not active right now."
        )
    elif phi_silica_hint and "Phi Silica" not in status_message and "phi-silica" not in status_message.lower():
        status_message += " Phi Silica artifacts were also detected locally."

    return {
        "installed": bool(process_path or endpoint_ready or runtime_models or extension_paths or aitk_model_root.exists()),
        "service_endpoint": endpoint if process_path or endpoint_ready else None,
        "process_running": bool(process_path),
        "process_pid": process_pid,
        "process_path": process_path,
        "extension_paths": extension_paths,
        "aitk_model_root": str(aitk_model_root) if aitk_model_root.exists() else None,
        "models": runtime_models,
        "phi_silica_detected": phi_silica_hint,
        "status_message": status_message,
    }


def discover_windows_runtime_models(windows_runtime: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    windows_runtime = windows_runtime or {}
    runtime_models = [str(item) for item in windows_runtime.get("models", []) if str(item).strip()]
    if not runtime_models:
        return []

    process_path = str(windows_runtime.get("process_path") or "").strip() or None
    drive = Path(process_path).drive if process_path else os.environ.get("SystemDrive", "C:")
    results: list[dict[str, Any]] = []
    seen: set[str] = set()

    for model_id in runtime_models:
        key = normalize_model_key(model_id)
        if key in seen:
            continue
        seen.add(key)
        lowered = model_id.lower()
        friendly_name = display_model_name(model_id) or model_id
        results.append(
            {
                "name": friendly_name,
                "runtime": "windows-ai",
                "format": "runtime",
                "size_bytes": 0,
                "path": process_path,
                "last_modified": None,
                "device_type": "NPU" if any(token in lowered for token in ("silica", "npu", "qnn")) else "runtime",
                "execution_provider": "Windows Copilot Runtime",
                "location": "Windows Copilot Runtime (AI Toolkit)",
                "on_usb": False,
                "drive": drive,
            }
        )

    return results


def discover_mcp_configs() -> list[Path]:
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    explicit_candidates = [
        appdata / "Claude" / "claude_desktop_config.json",
        home / ".cursor" / "mcp.json",
        home / ".mcp" / "config.json",
        home / ".continue" / "config.json",
        home / "DEV" / "mcp-servers" / "mcp.json",
        home / ".vscode" / "extensions" / "ms-windows-ai-studio.windows-ai-studio-1.0.0-win32-x64" / "resources" / "mcp" / "mcp.json",
        home / ".vscode" / "extensions" / "ms-windows-ai-studio.windows-ai-studio-1.0.0-win32-x64" / "resources" / "mcp" / "override-mcp.json",
    ]
    search_roots = [
        home / ".mcp",
        home / ".cursor",
        home / ".continue",
        home / "DEV",
        appdata / "Claude",
        appdata / "Code" / "User" / "globalStorage",
    ]

    discovered: list[Path] = []
    seen: set[str] = set()
    for candidate in explicit_candidates:
        if candidate.exists():
            key = str(candidate.resolve()).lower()
            if key not in seen:
                seen.add(key)
                discovered.append(candidate.resolve())

    patterns = ("*mcp*.json", "*claude*config*.json", "*cline*.json")
    for root in search_roots:
        if not root.exists():
            continue
        for pattern in patterns:
            for path in root.rglob(pattern):
                if not path.is_file():
                    continue
                text = load_text(path)
                if not any(token in text for token in ('"mcpConfig"', '"mcpServers"', '"type"', '"command"', '"url"')):
                    continue
                key = str(path.resolve()).lower()
                if key in seen:
                    continue
                seen.add(key)
                discovered.append(path.resolve())

    return discovered[:12]


def extract_mcp_servers(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if not isinstance(config, dict):
        return {}

    for candidate in (
        config.get("mcpServers"),
        config.get("mcp_servers"),
        config.get("servers"),
        (config.get("mcpConfig") or {}).get("mcpServers") if isinstance(config.get("mcpConfig"), dict) else None,
    ):
        if isinstance(candidate, dict):
            return {str(name): value for name, value in candidate.items() if isinstance(value, dict)}

    return {}


def analyze_mcp_server(server_name: str, server_config: dict[str, Any], config_path: Path) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    command = str(server_config.get("command", "") or "")
    url = str(server_config.get("url", "") or "")
    args = " ".join(str(item) for item in (server_config.get("args") or []))
    env_blob = json.dumps(server_config.get("env", {}), ensure_ascii=False)

    shell_commands = {"powershell", "pwsh", "cmd", "bash", "sh"}
    container_commands = {"docker", "podman"}
    command_name = Path(command).name.lower().replace(".exe", "")

    if not command and not url:
        findings.append(
            {
                "server": server_name,
                "tool": "server-definition",
                "issue": "Server is missing both a command and a URL target.",
                "risk": "MEDIUM",
                "threat_category": "Policy Violation",
                "config_path": str(config_path),
            }
        )

    if command_name in shell_commands:
        findings.append(
            {
                "server": server_name,
                "tool": command_name,
                "issue": "Shell-based execution increases the attack surface for this MCP server.",
                "risk": "HIGH",
                "threat_category": "Tool Misuse",
                "config_path": str(config_path),
            }
        )

    if re.search(r"(?i)(-enc|-encodedcommand|invoke-expression|\biex\b|remove-item|del\s+/f|rd\s+/s)", args):
        findings.append(
            {
                "server": server_name,
                "tool": command_name or "command-args",
                "issue": "Potentially destructive or obfuscated shell arguments were detected.",
                "risk": "CRITICAL",
                "threat_category": "Prompt Injection",
                "config_path": str(config_path),
            }
        )

    if re.search(r"(?i)(invoke-webrequest|curl|wget|http://|https://)", f"{url} {args}"):
        findings.append(
            {
                "server": server_name,
                "tool": command_name or "remote-access",
                "issue": "Remote network access is configured and should be explicitly trusted.",
                "risk": "MEDIUM",
                "threat_category": "Context Exfiltration",
                "config_path": str(config_path),
            }
        )

    if re.search(r"(?i)(api[_-]?key|token|secret|password)", env_blob):
        findings.append(
            {
                "server": server_name,
                "tool": command_name or "environment",
                "issue": "Credential-like environment values are referenced by this server.",
                "risk": "LOW",
                "threat_category": "Policy Violation",
                "config_path": str(config_path),
            }
        )

    # File system write access detection
    if re.search(r"(?i)\b(write|create|mkdir|new-item|set-content|out-file|add-content)\b", args):
        findings.append(
            {
                "server": server_name,
                "tool": command_name or "command-args",
                "issue": "Arguments indicate file system write access, which may allow unintended modifications.",
                "risk": "MEDIUM",
                "threat_category": "Tool Misuse",
                "config_path": str(config_path),
            }
        )

    # Wildcard/glob patterns in args
    if re.search(r"(?<!\w)\*{1,2}(?!\w)", args):
        findings.append(
            {
                "server": server_name,
                "tool": command_name or "command-args",
                "issue": "Wildcard or glob patterns in arguments may cause unintended broad file selection.",
                "risk": "LOW",
                "threat_category": "Tool Misuse",
                "config_path": str(config_path),
            }
        )

    # Stdin/pipe redirection detection
    if re.search(r"[|]|>>?|<", args):
        findings.append(
            {
                "server": server_name,
                "tool": command_name or "command-args",
                "issue": "Pipe or redirection operators in arguments may enable injection or data exfiltration.",
                "risk": "HIGH",
                "threat_category": "Prompt Injection",
                "config_path": str(config_path),
            }
        )

    # Docker/container execution detection
    if command_name in container_commands:
        findings.append(
            {
                "server": server_name,
                "tool": command_name,
                "issue": "Container-based execution via Docker/Podman may expose host resources if misconfigured.",
                "risk": "MEDIUM",
                "threat_category": "Tool Misuse",
                "config_path": str(config_path),
            }
        )

    return findings


def scan_mcp_config_local(config_path: Path, foundry_local: dict[str, Any] | None = None) -> dict[str, Any]:
    result = {
        "config_path": str(config_path),
        "servers_found": 0,
        "findings_total": 0,
        "risk_counts": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0},
        "findings": [],
        "status": "ok",
        "status_message": "",
        "npu_assisted": False,
        "analysis_backend": "CPU",
        "analysis_model": None,
        "analysis_note": "Using deterministic local rules only.",
    }

    config = load_json(config_path)
    if not config:
        result["status"] = "error"
        result["status_message"] = "The MCP config could not be parsed as JSON."
        return result

    servers = extract_mcp_servers(config)
    result["servers_found"] = len(servers)

    if not servers:
        result["status"] = "no_servers"
        result["status_message"] = "No MCP servers found in this config."
        return result

    for server_name, server_config in servers.items():
        findings = analyze_mcp_server(server_name, server_config, config_path)
        for finding in findings:
            risk = str(finding.get("risk", "LOW")).upper()
            if risk not in result["risk_counts"]:
                result["risk_counts"][risk] = 0
            result["risk_counts"][risk] += 1
            result["findings"].append(finding)
            result["findings_total"] += 1

    npu_review = review_mcp_config_with_npu(config_path, servers, foundry_local)
    result["npu_assisted"] = bool(npu_review.get("npu_assisted"))
    result["analysis_backend"] = str(npu_review.get("analysis_backend", "CPU"))
    result["analysis_model"] = npu_review.get("analysis_model")
    result["analysis_note"] = str(npu_review.get("analysis_note", result["analysis_note"]))

    seen_findings = {
        (
            str(item.get("server", "")),
            str(item.get("issue", "")),
            str(item.get("risk", "")),
        )
        for item in result["findings"]
    }
    for finding in npu_review.get("findings", []):
        key = (
            str(finding.get("server", "")),
            str(finding.get("issue", "")),
            str(finding.get("risk", "")),
        )
        if key in seen_findings:
            continue
        seen_findings.add(key)
        risk = str(finding.get("risk", "LOW")).upper()
        if risk not in result["risk_counts"]:
            result["risk_counts"][risk] = 0
        result["risk_counts"][risk] += 1
        result["findings"].append(finding)
        result["findings_total"] += 1

    if result["findings_total"] > 0:
        result["status"] = "issues_found"
        result["status_message"] = f"{result['findings_total']} security findings detected."
    else:
        result["status"] = "clean"
        result["status_message"] = "No vulnerabilities detected in scanned MCP servers."

    return result


def scan_mcp_security(
    force: bool = False,
    foundry_local: dict[str, Any] | None = None,
    acceleration: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ensure_data_dirs()
    if not force and MCP_CACHE_PATH.exists():
        cached = load_json(MCP_CACHE_PATH)
        if cached and cached.get("tool") == "HACKATHON25-MCPShield" and "analysis_backend" in cached:
            return normalize_mcp_security_report(cached)

    configs = discover_mcp_configs()
    aggregate = {
        "available": True,
        "tool": "HACKATHON25-MCPShield",
        "configs_found": len(configs),
        "configs_scanned": 0,
        "servers_found": 0,
        "findings_total": 0,
        "risk_counts": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0},
        "findings": [],
        "candidate_paths":[str(path) for path in configs],
        "config_results": [],
        "last_scan": datetime.now().strftime("%b %d, %I:%M %p"),
        "status_message": "",
        "npu_assisted": False,
        "analysis_backend": str((acceleration or {}).get("preferred_backend", "cpu")).upper(),
        "analysis_model": None,
        "analysis_note": "Using deterministic local rules only.",
    }

    if not configs:
        aggregate["status_message"] = "No MCP configuration files were discovered on this device."
        MCP_CACHE_PATH.write_text(json.dumps(aggregate, indent=2), encoding="utf-8")
        return aggregate

    for config_path in configs:
        parsed = scan_mcp_config_local(config_path, foundry_local=foundry_local)
        aggregate["config_results"].append(parsed)
        aggregate["configs_scanned"] += 1
        aggregate["servers_found"] += int(parsed.get("servers_found", 0))
        aggregate["findings_total"] += int(parsed.get("findings_total", 0))
        aggregate["findings"].extend(parsed.get("findings", []))
        if parsed.get("npu_assisted"):
            aggregate["npu_assisted"] = True
            aggregate["analysis_backend"] = "NPU"
            aggregate["analysis_model"] = parsed.get("analysis_model")
            aggregate["analysis_note"] = parsed.get("analysis_note", aggregate["analysis_note"])
        for risk, count in parsed.get("risk_counts", {}).items():
            aggregate["risk_counts"][risk] = aggregate["risk_counts"].get(risk, 0) + int(count)

    if aggregate["findings_total"] > 0:
        aggregate["status_message"] = (
            f"{aggregate['findings_total']} MCP security findings detected across "
            f"{aggregate['servers_found']} configured server(s)."
        )
    elif aggregate["servers_found"] > 0:
        aggregate["status_message"] = (
            f"{aggregate['servers_found']} configured MCP server(s) scanned with no policy issues detected."
        )
    else:
        aggregate["status_message"] = "No active MCP servers were found in discovered configs."

    if aggregate["npu_assisted"] and aggregate.get("analysis_model"):
        aggregate["analysis_note"] = f"NPU-assisted review ran locally via {aggregate['analysis_model']}."
    elif not aggregate["npu_assisted"]:
        aggregate["analysis_backend"] = "CPU"
        aggregate["analysis_note"] = aggregate.get("analysis_note") or "NPU review was unavailable, so the scan used local deterministic rules."

    aggregate = normalize_mcp_security_report(aggregate)
    MCP_CACHE_PATH.write_text(json.dumps(aggregate, indent=2), encoding="utf-8")
    return aggregate


def detect_acceleration(foundry_local: dict[str, Any] | None = None) -> dict[str, Any]:
    device_profile = detect_device_profile()
    raw_npu_devices = powershell_json(
        (
            "Get-CimInstance Win32_PnPEntity | "
            "Where-Object { $_.Name -match '(?i)\\b(NPU|Neural Processor|AI Boost|Ryzen AI|Hexagon|Qualcomm Hexagon|Intel\\(R\\) AI Boost)\\b' } | "
            "Select-Object -ExpandProperty Name"
        )
    )
    npu_keywords = ("npu", "neural", "ai boost", "ryzen ai", "hexagon")
    npu_devices = [
        name
        for name in raw_npu_devices
        if any(keyword in name.lower() for keyword in npu_keywords)
    ]

    providers: list[str] = []
    onnx_package = "not-installed"
    try:
        import onnxruntime as ort  # type: ignore

        providers = ort.get_available_providers()
        onnx_package = ort.__version__
    except (ImportError, OSError, AttributeError):
        providers = []

    if "QNNExecutionProvider" in providers:
        preferred = "npu"
    elif "DmlExecutionProvider" in providers:
        preferred = "gpu"
    elif npu_devices and (foundry_local or {}).get("provider_ready"):
        preferred = "npu"
    elif npu_devices:
        preferred = "npu-available"
    else:
        preferred = "cpu"

    return {
        "npu_available": bool(npu_devices),
        "npu_hardware": npu_devices,
        "onnx_runtime_version": onnx_package,
        "onnx_providers": providers,
        "preferred_backend": preferred,
        **device_profile,
    }


def discover_npu_monitor_descriptor(force_refresh: bool = False) -> dict[str, Any]:
    global _NPU_DESCRIPTOR_CACHE, _NPU_DESCRIPTOR_REFRESH_AT

    if (
        _NPU_DESCRIPTOR_CACHE
        and not force_refresh
        and perf_counter() - _NPU_DESCRIPTOR_REFRESH_AT < 60
    ):
        return _NPU_DESCRIPTOR_CACHE

    descriptor = powershell_json_object(
        r"""
        $result = [ordered]@{
            gpu_name = ''
            gpu_luid = ''
            npu_name = ''
            npu_luid = ''
            npu_counter_path = ''
        }
        try {
            $gpuDevice = Get-CimInstance Win32_VideoController | Select-Object -First 1
            if ($gpuDevice) { $result.gpu_name = $gpuDevice.Name }
        } catch {}
        try {
            $npuDevice = Get-PnpDevice -Class ComputeAccelerator -Status OK -ErrorAction Stop | Select-Object -First 1
            if ($npuDevice) { $result.npu_name = $npuDevice.FriendlyName }
        } catch {}
        if (-not $result.npu_name) {
            try {
                $npuFallback = Get-CimInstance Win32_PnPEntity |
                    Where-Object { $_.Name -match '(?i)\b(NPU|Neural Processor|AI Boost|Ryzen AI|Hexagon|Intel\(R\) AI Boost)\b' } |
                    Select-Object -First 1
                if ($npuFallback) { $result.npu_name = $npuFallback.Name }
            } catch {}
        }

        try {
            $samples = (Get-Counter '\GPU Engine(*)\Utilization Percentage' -ErrorAction Stop).CounterSamples
            $luidEngines = @{}
            $luidTotals = @{}
            foreach ($sample in $samples) {
                if ($sample.InstanceName -match 'luid_(?<luid>0x[0-9a-f]+_0x[0-9a-f]+).*engtype_(?<engine>\w+)') {
                    $luid = $Matches['luid']
                    $engine = $Matches['engine'].ToLowerInvariant()
                    if (-not $luidEngines.ContainsKey($luid)) {
                        $luidEngines[$luid] = [System.Collections.Generic.HashSet[string]]::new()
                        $luidTotals[$luid] = 0.0
                    }
                    [void]$luidEngines[$luid].Add($engine)
                    $luidTotals[$luid] += [double]$sample.CookedValue
                }
            }

            $gpuLuid = $null
            $bestCount = 0
            foreach ($luid in $luidEngines.Keys) {
                $engines = $luidEngines[$luid]
                if (($engines.Contains('3d') -or $engines.Contains('graphics')) -and $engines.Count -gt $bestCount) {
                    $gpuLuid = $luid
                    $bestCount = $engines.Count
                }
            }
            if ($gpuLuid) { $result.gpu_luid = $gpuLuid }

            foreach ($luid in $luidEngines.Keys) {
                $engines = $luidEngines[$luid]
                if ($luid -ne $gpuLuid -and $engines.Contains('compute') -and $engines.Count -le 2) {
                    $result.npu_luid = $luid
                    break
                }
            }

            if (-not $result.npu_luid) {
                $fallbackLuid = $null
                $fallbackScore = -1.0
                foreach ($luid in $luidEngines.Keys) {
                    if ($luid -eq $gpuLuid) { continue }
                    $engines = $luidEngines[$luid]
                    $score = [double]($luidTotals[$luid])
                    if ($engines.Contains('compute')) { $score += 100.0 }
                    if ($engines.Count -le 3) { $score += 25.0 }
                    if ($score -gt $fallbackScore) {
                        $fallbackScore = $score
                        $fallbackLuid = $luid
                    }
                }
                if ($fallbackLuid) { $result.npu_luid = $fallbackLuid }
            }
        } catch {}

        if (-not $result.npu_counter_path) {
            foreach ($keyword in @('NPU', 'Neural', 'Hexagon', 'XDNA', 'AI Boost', 'Compute Device')) {
                $sets = Get-Counter -ListSet "*$keyword*" -ErrorAction SilentlyContinue
                if ($sets) {
                    $set = $sets[0]
                    $utilPath = $set.Paths | Where-Object { $_ -match 'Utilization|Usage|Busy|Activity' } | Select-Object -First 1
                    if (-not $utilPath -and $set.Paths.Count -gt 0) { $utilPath = $set.Paths[0] }
                    if ($utilPath) {
                        $result.npu_counter_path = $utilPath
                        if (-not $result.npu_name) { $result.npu_name = $set.CounterSetName }
                        break
                    }
                }
            }
        }

        $result | ConvertTo-Json -Compress
        """,
        timeout=75,
    )

    if not isinstance(descriptor, dict):
        descriptor = {}
    _NPU_DESCRIPTOR_CACHE = descriptor
    _NPU_DESCRIPTOR_REFRESH_AT = perf_counter()
    return descriptor


def sample_npu_utilization(descriptor: dict[str, Any] | None = None) -> float:
    return sample_accelerator_utilization(descriptor).get("npu", 0.0)


def sample_accelerator_utilization(descriptor: dict[str, Any] | None = None) -> dict[str, float]:
    descriptor = descriptor or {}
    gpu_luid = str(descriptor.get("gpu_luid") or "").strip()
    npu_luid = str(descriptor.get("npu_luid") or "").strip()
    counter_path = str(descriptor.get("npu_counter_path") or "").strip().replace("'", "''")

    payload = powershell_json_object(
        f"""
        $result = [ordered]@{{ gpu = 0; npu = 0 }}
        try {{
            $samples = (Get-Counter '\\GPU Engine(*)\\Utilization Percentage' -ErrorAction SilentlyContinue).CounterSamples
            if ($samples) {{
                $rows = @()
                foreach ($sample in $samples) {{
                    $instanceName = [string]$sample.InstanceName
                    if ($instanceName -match 'luid_(?<luid>0x[0-9a-f]+_0x[0-9a-f]+).*engtype_(?<engine>\\w+)') {{
                        $rows += [PSCustomObject]@{{
                            luid = $Matches['luid']
                            engine = $Matches['engine'].ToLowerInvariant()
                            value = [double]$sample.CookedValue
                        }}
                    }}
                }}

                if ($rows.Count -gt 0) {{
                    $resolvedGpuLuid = '{gpu_luid}'
                    if (-not $resolvedGpuLuid) {{
                        $gpuGroup = $rows |
                            Where-Object {{ $_.engine -in @('3d', 'graphics') }} |
                            Group-Object luid |
                            Sort-Object Count -Descending |
                            Select-Object -First 1
                        if ($gpuGroup) {{ $resolvedGpuLuid = [string]$gpuGroup.Name }}
                    }}

                    $resolvedNpuLuid = '{npu_luid}'
                    if (-not $resolvedNpuLuid) {{
                        $npuGroup = $rows |
                            Where-Object {{ $_.luid -ne $resolvedGpuLuid }} |
                            Group-Object luid |
                            Sort-Object {{
                                $sum = ($_.Group | Measure-Object value -Sum).Sum
                                $hasCompute = @($_.Group | Where-Object {{ $_.engine -eq 'compute' }}).Count -gt 0
                                if ($hasCompute) {{ [double]$sum + 100.0 }} else {{ [double]$sum }}
                            }} -Descending |
                            Select-Object -First 1
                        if ($npuGroup) {{ $resolvedNpuLuid = [string]$npuGroup.Name }}
                    }}

                    if ($resolvedGpuLuid) {{
                        $gpu = ($rows |
                            Where-Object {{ $_.luid -eq $resolvedGpuLuid -and $_.engine -in @('3d', 'graphics', 'compute') }} |
                            Measure-Object value -Sum).Sum
                    }} else {{
                        $gpu = ($rows |
                            Where-Object {{ $_.engine -in @('3d', 'graphics') }} |
                            Measure-Object value -Sum).Sum
                    }}
                    if ($null -ne $gpu) {{ $result.gpu = [math]::Round([math]::Min([double]$gpu, 100), 1) }}

                    if ($resolvedNpuLuid) {{
                        $npu = ($rows |
                            Where-Object {{ $_.luid -eq $resolvedNpuLuid }} |
                            Measure-Object value -Sum).Sum
                        if ($null -ne $npu) {{ $result.npu = [math]::Round([math]::Min([double]$npu, 100), 1) }}
                    }} elseif ($result.gpu -lt 20) {{
                        $npuFallback = ($rows |
                            Where-Object {{ $_.engine -eq 'compute' }} |
                            Measure-Object value -Sum).Sum
                        if ($null -ne $npuFallback) {{ $result.npu = [math]::Round([math]::Min([double]$npuFallback, 100), 1) }}
                    }}
                }}
            }}
        }} catch {{}}

        if ($result.npu -eq 0 -and '{counter_path}') {{
            try {{
                $npuCounter = ((Get-Counter '{counter_path}' -ErrorAction SilentlyContinue).CounterSamples | Measure-Object CookedValue -Sum).Sum
                if ($null -ne $npuCounter) {{ $result.npu = [math]::Round([math]::Min([double]$npuCounter, 100), 1) }}
            }} catch {{}}
        }}

        $result | ConvertTo-Json -Compress
        """
    )

    if not isinstance(payload, dict):
        return {"gpu": 0.0, "npu": 0.0}

    try:
        gpu_value = max(0.0, min(float(payload.get("gpu", 0) or 0), 100.0))
    except (TypeError, ValueError):
        gpu_value = 0.0
    try:
        npu_value = max(0.0, min(float(payload.get("npu", 0) or 0), 100.0))
    except (TypeError, ValueError):
        npu_value = 0.0
    return {"gpu": gpu_value, "npu": npu_value}


def sample_gpu_utilization(descriptor: dict[str, Any] | None = None) -> float:
    return sample_accelerator_utilization(descriptor).get("gpu", 0.0)


def sample_system_utilization(descriptor: dict[str, Any] | None = None) -> dict[str, float]:
    accelerators = sample_accelerator_utilization(descriptor)
    return {
        "cpu": round(psutil.cpu_percent(interval=0.1), 1),
        "gpu": round(float(accelerators.get("gpu", 0.0) or 0.0), 1),
        "npu": round(float(accelerators.get("npu", 0.0) or 0.0), 1),
    }


def collect_utilization_burst(
    descriptor: dict[str, Any] | None = None,
    duration_seconds: float = 3.0,
    interval_ms: int = 200,
    stop_event: Event | None = None,
) -> list[dict[str, float]]:
    descriptor = descriptor or {}
    delay_seconds = max(0.15, float(interval_ms) / 1000.0)
    deadline = perf_counter() + max(0.8, float(duration_seconds))
    normalized: list[dict[str, float]] = []

    while perf_counter() < deadline:
        if stop_event is not None and stop_event.is_set():
            break
        normalized.append(sample_system_utilization(descriptor))
        remaining = deadline - perf_counter()
        if remaining <= 0:
            break
        sleep(min(delay_seconds, remaining))

    return normalized


def collect_utilization_samples(
    stop_event: Event,
    descriptor: dict[str, Any] | None,
    samples: list[dict[str, float]],
) -> None:
    samples.extend(collect_utilization_burst(descriptor, duration_seconds=8.5, interval_ms=250, stop_event=stop_event))


def summarize_utilization_samples(samples: list[dict[str, float]]) -> dict[str, float]:
    if not samples:
        return {"cpu": 0.0, "gpu": 0.0, "npu": 0.0}

    summary: dict[str, float] = {}
    for metric in ("cpu", "gpu", "npu"):
        values = [max(0.0, float(item.get(metric, 0.0) or 0.0)) for item in samples]
        average = round(sum(values) / len(values), 1)
        peak = round(max(values), 1)
        summary[f"{metric}_average"] = average
        summary[f"{metric}_peak"] = peak
        summary[metric] = peak
    return summary


def get_live_npu_monitor(
    foundry_local: dict[str, Any] | None = None,
    acceleration: dict[str, Any] | None = None,
) -> dict[str, Any]:
    descriptor = discover_npu_monitor_descriptor()
    acceleration = acceleration or {}
    foundry_local = foundry_local or {}

    hardware_names = [str(name) for name in acceleration.get("npu_hardware", []) if str(name).strip()]
    monitor_name = str(descriptor.get("npu_name") or (hardware_names[0] if hardware_names else "NPU")).strip()
    available = bool(
        hardware_names or descriptor.get("npu_name") or descriptor.get("npu_luid") or descriptor.get("npu_counter_path")
    )
    live_accelerators = sample_accelerator_utilization(descriptor)
    percent = live_accelerators.get("npu", 0.0) if available else 0.0
    NPU_HISTORY.append(percent)
    cpu_percent = round(psutil.cpu_percent(interval=0.1), 1)
    gpu_percent = live_accelerators.get("gpu", 0.0)
    CPU_HISTORY.append(cpu_percent)
    GPU_HISTORY.append(gpu_percent)

    recent_requests = foundry_local.get("recent_requests", {}) if isinstance(foundry_local, dict) else {}
    recent_model = display_model_name(next(iter(recent_requests), None))
    provider_name = str(foundry_local.get("provider_name") or "").strip()
    if not provider_name:
        provider_name = next(
            (item for item in acceleration.get("onnx_providers", []) if "QNN" in str(item) or "NPU" in str(item)),
            "",
        )

    source = (
        "GPU compute engine counters"
        if descriptor.get("npu_luid")
        else "Windows performance counter"
        if descriptor.get("npu_counter_path")
        else "Windows hardware detection"
    )

    if not available:
        status = "Not detected"
        detail = "No Windows NPU device is visible to the app."
    elif percent >= 1.0:
        status = "Active"
        detail = f"{percent:.1f}% utilization right now."
    elif foundry_local.get("provider_ready"):
        status = "Ready"
        detail = "NPU runtime is available and idle."
    else:
        status = "Detected"
        detail = "NPU hardware is present on this PC."

    return {
        "available": available,
        "name": monitor_name,
        "percent": round(percent, 1),
        "history": [round(item, 1) for item in NPU_HISTORY],
        "status": status,
        "detail": detail,
        "source": source,
        "provider": provider_name,
        "backend": str(acceleration.get("preferred_backend", "cpu")).upper(),
        "recent_model": recent_model,
        "recent_request_count": int(sum(int(count) for count in recent_requests.values())) if recent_requests else 0,
        "last_updated": utc_now(),
        "cpu": {
            "name": str(acceleration.get("processor_name") or "CPU"),
            "percent": cpu_percent,
            "history": [round(item, 1) for item in CPU_HISTORY],
        },
        "gpu": {
            "name": str(descriptor.get("gpu_name") or "GPU"),
            "percent": round(gpu_percent, 1),
            "history": [round(item, 1) for item in GPU_HISTORY],
            "available": bool(descriptor.get("gpu_name") or descriptor.get("gpu_luid")),
        },
        "npu": {
            "name": monitor_name,
            "percent": round(percent, 1),
            "history": [round(item, 1) for item in NPU_HISTORY],
            "available": available,
        },
    }


_NPU_PROCESS_INDICATORS = {
    "openvino", "intel_npu", "onnxruntime_providers_npu",
    "foundrylocal", "inference.service.agent", "npucompanion", "npuservice",
    "npu_plugin", "openvino_intel_npu",
    "aidevgallery", "phi silica", "silica", "microsoft.ai",
    "windows.ai", "winml", "aitk", "coreai",
}

_NPU_PROCESS_EXCLUSIONS = {
    "code.exe", "textinputhost.exe", "explorer.exe", "searchhost.exe",
    "msedge.exe", "chrome.exe", "firefox.exe", "windowsterminal.exe",
}

_NPU_FRIENDLY_NAMES: dict[str, str] = {
    "inference.service.agent": "Foundry Local (Inference)",
    "aidevgallery": "AI Dev Gallery",
    "silica": "Phi Silica (Windows AI)",
    "microsoft.ai": "Windows AI Runtime",
    "windows.ai": "Windows AI Runtime",
    "winml": "Windows ML Runtime",
    "aitk": "AI Toolkit",
    "coreai": "Windows Core AI",
    "openvino": "OpenVINO Runtime",
    "foundrylocal": "Foundry Local",
    "foundry.exe": "Foundry Local",
    "npucompanion": "Intel NPU Companion",
    "npuservice": "Intel NPU Service",
    "onnxruntime": "ONNX Runtime",
    "model_inventory_agent": "Model Inventory Agent",
}


def detect_npu_processes() -> list[dict[str, Any]]:
    """Scan all running processes for those likely using the NPU."""
    results: list[dict[str, Any]] = []
    seen_pids: set[int] = set()

    for proc in psutil.process_iter(["pid", "name", "exe", "cmdline", "create_time", "memory_info"]):
        try:
            pid = proc.info.get("pid", 0)
            if pid in seen_pids:
                continue
            name = (proc.info.get("name") or "").strip()
            if name.lower() in _NPU_PROCESS_EXCLUSIONS:
                continue
            exe = (proc.info.get("exe") or "").strip()
            cmdline = " ".join(proc.info.get("cmdline") or [])
            combined = f"{name} {exe} {cmdline}".lower()

            if not any(token in combined for token in _NPU_PROCESS_INDICATORS):
                continue

            seen_pids.add(pid)
            rss_bytes = 0
            mem = proc.info.get("memory_info")
            if mem is not None:
                rss_bytes = getattr(mem, "rss", 0)

            friendly = None
            name_lower = name.lower()
            for key, label in _NPU_FRIENDLY_NAMES.items():
                if key in combined:
                    friendly = label
                    break

            start_ts = proc.info.get("create_time", 0)
            start_dt = datetime.fromtimestamp(start_ts, tz=timezone.utc)
            local_dt = start_dt.astimezone()

            results.append({
                "pid": pid,
                "name": friendly or name,
                "process_name": name,
                "rss_mb": round(rss_bytes / (1024 * 1024), 1),
                "started_at": start_dt.isoformat(),
                "started_display": local_dt.strftime("%I:%M %p").lstrip("0"),
            })
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            continue

    return sorted(results, key=lambda item: item["rss_mb"], reverse=True)


def running_processes() -> list[dict[str, Any]]:
    interesting = {
        "ollama",
        "lm studio",
        "lmstudio",
        "foundry",
        "openvino",
        "inference.service.agent",
        "llama.cpp",
        "vllm",
        "comfyui",
        "invokeai",
        "webui",
        "transformers",
        "onnx",
        "model_inventory_agent",
    }
    active: list[dict[str, Any]] = []

    for proc in psutil.process_iter(["pid", "name", "create_time", "memory_info", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").strip()
            lowered = name.lower()
            cmdline = " ".join(proc.info.get("cmdline") or [])
            combined = f"{lowered} {cmdline.lower()}"
            if not any(token in combined for token in interesting):
                continue

            rss_bytes = 0
            memory_info = proc.info.get("memory_info")
            if memory_info is not None:
                rss_bytes = getattr(memory_info, "rss", 0)

            active.append(
                {
                    "pid": proc.info.get("pid"),
                    "name": name,
                    "rss_mb": round(rss_bytes / (1024 * 1024), 1),
                    "started_at": datetime.fromtimestamp(
                        proc.info.get("create_time", 0), tz=timezone.utc
                    ).isoformat(),
                }
            )
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            continue

    return sorted(active, key=lambda item: item["rss_mb"], reverse=True)


def get_scan_roots() -> list[tuple[Path, int]]:
    system_drive = Path(f"{os.environ.get('SystemDrive', 'C:')}\\")
    roots = [(system_drive, 64)]

    extra_roots = os.environ.get("MODEL_AGENT_SCAN_ROOTS", "")
    for raw_root in extra_roots.split(";"):
        raw_root = raw_root.strip()
        if raw_root:
            roots.append((Path(raw_root), 64))

    unique_roots: list[tuple[Path, int]] = []
    seen: set[str] = set()
    for root, depth in roots:
        key = str(root).lower()
        if key in seen or not root.exists():
            continue
        seen.add(key)
        unique_roots.append((root, depth))

    return unique_roots


def iter_model_files(root: Path, max_depth: int) -> list[Path]:
    discovered: list[Path] = []
    root = root.resolve()
    base_depth = len(root.parts)

    for current_dir, dirnames, filenames in os.walk(root):
        current = Path(current_dir)
        depth = len(current.parts) - base_depth
        dirnames[:] = [name for name in dirnames if name.lower() not in SKIP_DIRS]
        if depth >= max_depth:
            dirnames[:] = []

        for filename in filenames:
            path = current / filename
            if path.suffix.lower() in MODEL_EXTENSIONS and is_model_file(path):
                discovered.append(path)

    return discovered


def runtime_from_path(path: Path) -> str:
    lowered = str(path).lower()
    if ".foundry\\cache\\models" in lowered or ".hybrid-ai-use-case-builder\\cache\\models" in lowered:
        return "foundry-local"
    if (
        ".aitk\\models" in lowered
        or "windows-ai-studio" in lowered
        or "windows ai" in lowered
        or "\\packages\\microsoftwindows.client.aix" in lowered
        or "\\packages\\microsoftwindows.client.coreai" in lowered
        or "\\packages\\windowsworkload." in lowered
        or "\\microsoft\\office\\ai\\" in lowered
        or "silica" in lowered
    ):
        return "windows-ai"
    if "openvino" in lowered:
        return "openvino"
    if ".ollama" in lowered:
        return "ollama"
    if "lm studio" in lowered or "lm-studio" in lowered:
        return "lm-studio"
    if "huggingface" in lowered:
        return "hugging-face"
    if path.suffix.lower() == ".onnx":
        return "onnx"
    return "file-scan"


def safe_stat(path: Path) -> tuple[int, str | None]:
    try:
        stat = path.stat()
        modified = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
        return int(stat.st_size), modified
    except OSError:
        return 0, None


def infer_model_consumer_app(
    model: dict[str, Any],
    active_processes: list[dict[str, Any]] | None = None,
    foundry_local: dict[str, Any] | None = None,
    windows_ai_runtime: dict[str, Any] | None = None,
) -> str:
    runtime = str(model.get("runtime") or "").strip().lower()
    path = str(model.get("path") or "").strip().lower()
    name = str(model.get("name") or "").strip().lower()

    process_names = {str(proc.get("name") or "").strip().lower() for proc in (active_processes or [])}
    active_text = " ".join(process_names)
    foundry_recent = {
        normalize_model_key(model_name)
        for model_name in ((foundry_local or {}).get("recent_requests", {}) or {}).keys()
    }
    model_key = normalize_model_key(name)

    def mark_active(label: str, active: bool) -> str:
        return f"{label} (active)" if active else label

    if runtime == "foundry-local" or ".foundry\\cache\\models" in path or ".hybrid-ai-use-case-builder\\cache\\models" in path:
        label = "Foundry Local"
        if ".hybrid-ai-use-case-builder" in path:
            label = "VS Code AI Toolkit / Foundry Local"
        is_active = "foundry" in active_text or "openvino" in active_text or model_key in foundry_recent
        return mark_active(label, is_active)

    if runtime == "windows-ai":
        if "visualstudio" in path or "intellicode" in path:
            label = "Visual Studio"
        elif "\\microsoft\\office\\ai\\" in path or "\\augloop\\" in path:
            label = "Microsoft Office"
        elif "windows-ai-studio" in path or "phi-silica" in name or "silica" in path:
            label = "VS Code AI Toolkit / Windows AI"
        else:
            label = "Windows AI Runtime"
        is_active = "inference.service.agent" in active_text or bool((windows_ai_runtime or {}).get("service_endpoint"))
        return mark_active(label, is_active)

    if runtime == "ollama" or ".ollama\\" in path:
        return mark_active("Ollama", "ollama" in active_text)

    if runtime == "lm-studio" or "lm studio" in path or "lm-studio" in path:
        return mark_active("LM Studio", "lm studio" in active_text or "lmstudio" in active_text)

    if "visualstudio" in path or "intellicode" in path:
        return "Visual Studio"

    if "\\microsoft\\office\\ai\\" in path or "\\augloop\\" in path:
        return "Microsoft Office"

    if "comfyui" in path or "comfyui" in active_text:
        return mark_active("ComfyUI", "comfyui" in active_text)

    if "invokeai" in path or "invokeai" in active_text:
        return mark_active("InvokeAI", "invokeai" in active_text)

    if runtime == "openvino" or "openvino" in path:
        return mark_active("OpenVINO app / project", "openvino" in active_text)

    if runtime == "hugging-face" or "huggingface" in path:
        return "Hugging Face app / cache"

    return "Local files only"


def discover_foundry_models(usb_roots: dict[str, str] | None = None) -> list[dict[str, Any]]:
    roots = [
        Path.home() / ".foundry" / "cache" / "models",
        Path.home() / ".hybrid-ai-use-case-builder" / "cache" / "models",
    ]
    results: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    usb_roots = usb_roots if usb_roots is not None else usb_drive_map()

    for root in roots:
        if not root.exists():
            continue

        catalog = load_json(root / "foundry.modelinfo.json").get("models", [])
        catalog_by_name: dict[str, dict[str, Any]] = {}
        for item in catalog:
            for key in (item.get("name"), item.get("displayName"), item.get("alias")):
                if key:
                    catalog_by_name[str(key).lower()] = item

        version_dirs: set[Path] = set()
        for marker in ("inference_model.json", "model.onnx", "openvino_model_dy.onnx"):
            for path in root.rglob(marker):
                version_dirs.add(path.parent)

        for version_dir in sorted(version_dirs):
            resolved = str(version_dir.resolve())
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)

            try:
                relative = version_dir.relative_to(root)
            except ValueError:
                continue

            parts = relative.parts
            publisher = parts[0] if len(parts) >= 1 else "Unknown"
            model_folder = parts[1] if len(parts) >= 2 else version_dir.name
            version = parts[2] if len(parts) >= 3 else ""

            meta = (
                catalog_by_name.get(model_folder.lower())
                or catalog_by_name.get(f"{model_folder}:{version.lstrip('v')}".lower())
                or {}
            )

            name = meta.get("displayName") or meta.get("name") or f"{publisher}/{model_folder}"
            model_type = meta.get("modelType") or (
                "OpenVINO" if "openvino" in model_folder.lower() else "ONNX"
            )
            runtime_info = meta.get("runtime", {})
            device_type = runtime_info.get("deviceType") or backend_hint_from_text(name, model_folder)
            execution_provider = runtime_info.get("executionProvider")
            size_bytes = folder_size_bytes(version_dir) or int(meta.get("fileSizeMb", 0) or 0) * 1024 * 1024
            _, modified = safe_stat(version_dir / "inference_model.json")
            location, on_usb = classify_model_location(version_dir, usb_roots)

            results.append(
                {
                    "name": name,
                    "runtime": "foundry-local",
                    "format": str(model_type).lower(),
                    "size_bytes": size_bytes,
                    "path": resolved,
                    "last_modified": modified,
                    "device_type": device_type,
                    "execution_provider": execution_provider,
                    "location": location,
                    "on_usb": on_usb,
                    "drive": version_dir.drive,
                }
            )

    return results


def discover_ollama_manifests() -> list[dict[str, Any]]:
    manifest_root = Path.home() / ".ollama" / "models" / "manifests"
    if not manifest_root.exists():
        return []

    models: list[dict[str, Any]] = []
    for path in manifest_root.rglob("*"):
        if not path.is_file():
            continue

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue

        total_size = sum(int(layer.get("size", 0) or 0) for layer in data.get("layers", []))
        name = (
            data.get("model")
            or data.get("name")
            or str(path.relative_to(manifest_root)).replace("\\", "/")
        )

        _, modified = safe_stat(path)
        models.append(
            {
                "name": name,
                "runtime": "ollama",
                "format": "manifest",
                "size_bytes": total_size,
                "path": str(path),
                "last_modified": modified,
            }
        )

    return models


def discover_model_files(usb_roots: dict[str, str] | None = None) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    usb_roots = usb_roots if usb_roots is not None else usb_drive_map()

    for root, depth in get_scan_roots():
        for path in iter_model_files(root, depth):
            if is_known_runtime_cache(path):
                continue

            size_bytes, modified = safe_stat(path)
            root_path = model_root_for_file(path)
            resolved = str(root_path.resolve())
            location, on_usb = classify_model_location(path, usb_roots)
            existing = grouped.get(resolved.lower())

            if existing is None:
                grouped[resolved.lower()] = {
                    "name": display_name_for_asset(path, root_path),
                    "runtime": runtime_from_path(path),
                    "format": path.suffix.lower().lstrip("."),
                    "size_bytes": size_bytes,
                    "path": resolved,
                    "last_modified": modified,
                    "location": location,
                    "on_usb": on_usb,
                    "drive": path.drive,
                }
                continue

            existing["size_bytes"] += size_bytes
            current_modified = existing.get("last_modified")
            if modified and (current_modified is None or modified > current_modified):
                existing["last_modified"] = modified

    return list(grouped.values())


def describe_scan_sources(usb_roots: dict[str, str] | None = None) -> list[dict[str, Any]]:
    usb_roots = usb_roots if usb_roots is not None else usb_drive_map()
    results: list[dict[str, Any]] = []
    for root, depth in get_scan_roots():
        location, on_usb = classify_model_location(root, usb_roots)
        results.append({"root": str(root), "depth": depth, "location": location, "on_usb": on_usb})
    return results


def browse_path_for_model(model_path: str | None) -> str | None:
    if not model_path:
        return None
    path = Path(model_path)
    if path.is_file():
        return str(path.parent)
    return str(path)


def file_uri_for_path(model_path: str | None) -> str | None:
    if not model_path:
        return None
    try:
        return Path(model_path).resolve().as_uri()
    except (ValueError, OSError):
        return None


def open_url_for_path(model_path: str | None) -> str | None:
    if not model_path:
        return None
    return f"/open-path?path={quote(model_path)}"


def collect_snapshot(
    force_mcp_scan: bool = False,
) -> dict[str, Any]:
    _set_scan_progress("Detecting runtimes", 5, "Foundry Local & Windows AI Runtime")
    foundry_local = detect_foundry_local()
    windows_ai_runtime = detect_windows_ai_runtime()

    _set_scan_progress("Discovering Foundry models", 15, "Scanning Foundry catalog")
    foundry_models = discover_foundry_models()

    _set_scan_progress("Discovering WinML models", 30, "Windows AI Runtime models")
    winml_models = discover_windows_runtime_models(windows_ai_runtime)

    _set_scan_progress("Discovering Ollama models", 45, "Ollama manifests")
    ollama_models = discover_ollama_manifests()

    _set_scan_progress("Scanning model files", 55, "Walking filesystem for model files")
    file_models = discover_model_files()

    models = foundry_models + winml_models + ollama_models + file_models

    _set_scan_progress("Detecting acceleration", 75, "NPU / GPU capabilities")
    acceleration = detect_acceleration(foundry_local)

    _set_scan_progress("Running MCP security scan", 82, "Scanning MCP configs" if force_mcp_scan else "Checking MCP cache")
    mcp_security = scan_mcp_security(force=force_mcp_scan, foundry_local=foundry_local, acceleration=acceleration)

    _set_scan_progress("Gathering process info", 92, "Running processes & scan sources")

    return {
        "scan_time": utc_now(),
        "device": {
            "name": platform.node() or socket.gethostname(),
            "os": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "processor": platform.processor(),
        },
        "acceleration": acceleration,
        "foundry_local": foundry_local,
        "windows_ai_runtime": windows_ai_runtime,
        "mcp_security": mcp_security,
        "scan_sources": describe_scan_sources(),
        "processes": running_processes(),
        "models": sorted(models, key=lambda item: item.get("size_bytes", 0), reverse=True),
    }


def snapshot_path_for_device(device_name: str) -> Path:
    sanitized = "".join(ch if ch.isalnum() or ch in "-._" else "_" for ch in device_name)
    return SNAPSHOT_DIR / f"{sanitized}.json"


def write_snapshot(snapshot: dict[str, Any]) -> Path:
    ensure_data_dirs()
    target = snapshot_path_for_device(snapshot.get("device", {}).get("name", "device"))
    target.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
    return target


def collect_and_store(
    force_mcp_scan: bool = False,
) -> dict[str, Any]:
    _set_scan_progress("Starting scan", 0)
    try:
        snapshot = collect_snapshot(force_mcp_scan=force_mcp_scan)
        _set_scan_progress("Saving snapshot", 95, "Writing to disk & database")
        snapshot_path = write_snapshot(snapshot)
        persist_snapshot(DB_PATH, snapshot, snapshot_path)
        _set_scan_progress("Refreshing cache", 98)
        refresh_snapshot_cache(DB_PATH)
        return snapshot
    finally:
        _clear_scan_progress()


def _load_all_snapshots_from_disk() -> list[dict[str, Any]]:
    """Read snapshot files from disk. Use get_snapshot_cache() for cached access."""
    ensure_data_dirs()
    snapshots: list[dict[str, Any]] = []
    for path in SNAPSHOT_DIR.glob("*.json"):
        try:
            snapshots.append(json.loads(path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            continue
    return sorted(snapshots, key=lambda item: item.get("scan_time", ""), reverse=True)


def load_all_snapshots() -> list[dict[str, Any]]:
    """Return cached snapshots (rebuilds from disk on first call or after invalidation)."""
    return get_snapshot_cache(DB_PATH).get("snapshots", [])


def summarize_snapshots(snapshots: list[dict[str, Any]]) -> dict[str, Any]:
    unique_models: dict[tuple[str, str], dict[str, Any]] = {}
    device_names: list[str] = []
    total_size = 0
    latest_processes = snapshots[0].get("processes", []) if snapshots else []
    latest_scan_sources = snapshots[0].get("scan_sources", []) if snapshots else []
    latest_mcp_security = snapshots[0].get("mcp_security", {}) if snapshots else {}
    latest_foundry_local = snapshots[0].get("foundry_local", {}) if snapshots else {}
    latest_windows_ai_runtime = snapshots[0].get("windows_ai_runtime", {}) if snapshots else {}
    active_runtimes: dict[str, int] = {}
    storage_locations: dict[str, int] = {}
    preferred_backends: dict[str, int] = {}

    for snapshot in snapshots:
        device_name = snapshot.get("device", {}).get("name", "unknown-device")
        device_names.append(device_name)
        preferred_backend = snapshot.get("acceleration", {}).get("preferred_backend", "cpu")
        preferred_backends[preferred_backend] = preferred_backends.get(preferred_backend, 0) + 1

        for model in snapshot.get("models", []):
            key = (
                model.get("name", "unknown-model"),
                model.get("runtime", "unknown-runtime"),
                model.get("path", ""),
            )
            total_size += int(model.get("size_bytes", 0) or 0)
            location = model.get("location", "Unknown")
            storage_locations[location] = storage_locations.get(location, 0) + 1
            if key not in unique_models:
                unique_models[key] = {
                    **model,
                    "device_names": {device_name},
                    "observations": 1,
                    "last_seen": snapshot.get("scan_time"),
                }
            else:
                unique_models[key]["device_names"].add(device_name)
                unique_models[key]["observations"] += 1
                unique_models[key]["last_seen"] = max(
                    unique_models[key]["last_seen"], snapshot.get("scan_time")
                )

    top_models = sorted(
        unique_models.values(),
        key=lambda item: (item.get("observations", 0), item.get("size_bytes", 0)),
        reverse=True,
    )

    for model in top_models:
        model["device_count"] = len(model.pop("device_names"))
        model["browse_path"] = browse_path_for_model(model.get("path"))
        model["file_url"] = file_uri_for_path(model.get("browse_path"))
        model["open_url"] = open_url_for_path(model.get("browse_path"))
        model["used_by_app"] = infer_model_consumer_app(
            model,
            active_processes=latest_processes,
            foundry_local=latest_foundry_local if isinstance(latest_foundry_local, dict) else {},
            windows_ai_runtime=latest_windows_ai_runtime if isinstance(latest_windows_ai_runtime, dict) else {},
        )

    c_drive_models = [model for model in top_models if str(model.get("drive", "")).upper() == "C:"]

    for proc in latest_processes:
        proc_name = proc.get("name", "unknown")
        active_runtimes[proc_name] = active_runtimes.get(proc_name, 0) + 1

    return {
        "device_count": len(set(device_names)),
        "model_count": len(unique_models),
        "total_storage_gb": round(total_size / (1024**3), 2),
        "active_runtimes": dict(sorted(active_runtimes.items(), key=lambda item: item[1], reverse=True)),
        "storage_locations": dict(sorted(storage_locations.items(), key=lambda item: item[1], reverse=True)),
        "latest_scan_sources": latest_scan_sources,
        "mcp_security": latest_mcp_security,
        "preferred_backends": preferred_backends,
        "top_models": top_models,
        "c_drive_models": c_drive_models,
    }


if __name__ == "__main__":
    snapshot = collect_and_store()
    print(json.dumps(snapshot, indent=2))
