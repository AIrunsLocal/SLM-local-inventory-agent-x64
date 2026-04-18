from __future__ import annotations

import json
import os
import platform
import re
import socket
import subprocess
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

import psutil

from .store import persist_snapshot

ROOT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT_DIR / "data"
SNAPSHOT_DIR = DATA_DIR / "devices"
DB_PATH = DATA_DIR / "metrics.db"
MCP_CACHE_PATH = DATA_DIR / "mcp_security_cache.json"
BENCHMARK_CACHE_PATH = DATA_DIR / "model_benchmarks_cache.json"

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

    for item in report.get("config_results", []):
        if not isinstance(item, dict):
            continue
        item_raw_model_name = str(item.get("analysis_model") or "").strip() or None
        if item_raw_model_name:
            item["analysis_model"] = display_model_name(item_raw_model_name)
        item["analysis_note"] = normalize_model_note(item.get("analysis_note"), item_raw_model_name)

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


def reset_model_benchmarks() -> dict[str, Any]:
    if BENCHMARK_CACHE_PATH.exists():
        try:
            BENCHMARK_CACHE_PATH.unlink()
        except OSError:
            pass

    return {
        "available": True,
        "status": "not_run",
        "status_message": "Benchmark results were reset. Select one or more C: drive models, then run benchmark.",
        "last_run": None,
        "results": [],
        "analysis_backend": "CPU",
        "fastest_model": None,
        "best_tokens_per_second": None,
        "candidate_models": [],
        "selected_models": [],
        "best_efficiency_model": None,
    }


def fetch_json(url: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def choose_npu_mcp_model(foundry_local: dict[str, Any] | None) -> tuple[str | None, str | None, str]:
    endpoint = str((foundry_local or {}).get("service_endpoint") or "").strip()
    if not endpoint:
        return None, None, "No local Foundry endpoint is available for NPU scanning."

    try:
        payload = fetch_json(f"{endpoint.rstrip('/')}/v1/models")
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        return endpoint, None, f"The local Foundry endpoint could not be reached for NPU scanning: {exc}"

    models = [str(item.get("id")) for item in payload.get("data", []) if item.get("id")]
    preferred = next((model for model in models if "npu" in model.lower()), None)
    if preferred:
        return endpoint, preferred, f"NPU-assisted review is active via {display_model_name(preferred)}."

    return endpoint, None, "No NPU-tagged local Foundry model is currently available for MCP scanning."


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
    if "cpu" in lowered:
        return "CPU"
    if "npu" in lowered:
        return "NPU"
    if any(token in lowered for token in ("gpu", "cuda", "directml", "dml")):
        return "GPU"
    return preferred_backend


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


def run_model_benchmarks(
    foundry_local: dict[str, Any] | None,
    acceleration: dict[str, Any] | None,
    discovered_models: list[dict[str, Any]] | None = None,
    selected_model_ids: list[str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    ensure_data_dirs()
    cached = load_json(BENCHMARK_CACHE_PATH) if BENCHMARK_CACHE_PATH.exists() else {}

    endpoint = str((foundry_local or {}).get("service_endpoint") or "").strip()
    preferred_backend = str((acceleration or {}).get("preferred_backend", "cpu")).upper()
    if not endpoint:
        return {
            "available": False,
            "status": "unavailable",
            "status_message": "Foundry Local is not running, so C: drive benchmarking is unavailable right now.",
            "last_run": None,
            "results": [],
            "analysis_backend": preferred_backend,
            "fastest_model": None,
            "best_tokens_per_second": None,
            "candidate_models": [],
            "selected_models": [],
            "best_efficiency_model": None,
        }

    try:
        payload = fetch_json(f"{endpoint.rstrip('/')}/v1/models")
        endpoint_models = [str(item.get("id")) for item in payload.get("data", []) if item.get("id")]
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        result = {
            "available": False,
            "status": "error",
            "status_message": f"Could not query the local model endpoint for C: drive benchmarking: {exc}",
            "last_run": utc_now(),
            "results": [],
            "analysis_backend": preferred_backend,
            "fastest_model": None,
            "best_tokens_per_second": None,
            "candidate_models": [],
            "selected_models": [],
            "best_efficiency_model": None,
        }
        BENCHMARK_CACHE_PATH.write_text(json.dumps(result, indent=2), encoding="utf-8")
        return result

    candidates = benchmark_candidate_models(endpoint_models, discovered_models, preferred_backend)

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
        BENCHMARK_CACHE_PATH.write_text(json.dumps(result, indent=2), encoding="utf-8")
        return result

    benchmark_results: list[dict[str, Any]] = []
    seen_runnable_ids: set[str] = set()
    for candidate in selected_candidates:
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
        started = perf_counter()
        try:
            response = fetch_json(
                f"{endpoint.rstrip('/')}/v1/chat/completions",
                {
                    "model": benchmark_model_id,
                    "temperature": 0.0,
                    "max_tokens": 48,
                    "stream": False,
                    "messages": [
                        {
                            "role": "user",
                            "content": "In one short sentence, say that local AI benchmarking is working.",
                        }
                    ],
                },
            )
            elapsed_seconds = max(perf_counter() - started, 0.001)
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
            benchmark_results.append(
                {
                    "model": candidate.get("label") or display_model_name(benchmark_model_id),
                    "model_id": benchmark_model_id,
                    "backend": backend_label,
                    "latency_ms": round(elapsed_seconds * 1000, 1),
                    "tokens_per_second": round(completion_tokens / elapsed_seconds, 2) if completion_tokens else None,
                    "estimated_power_watts": estimated_power,
                    "tokens_per_watt": tokens_per_watt,
                    "estimated_energy_wh": estimated_energy_wh,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": total_tokens,
                    "status": "ok",
                    "preview": message[:120],
                }
            )
        except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError, IndexError, KeyError, TypeError) as exc:
            benchmark_results.append(
                {
                    "model": candidate.get("label") or display_model_name(benchmark_model_id),
                    "model_id": benchmark_model_id,
                    "backend": candidate.get("backend") or preferred_backend,
                    "latency_ms": None,
                    "tokens_per_second": None,
                    "estimated_power_watts": estimated_backend_power_watts(candidate.get("backend") or preferred_backend),
                    "tokens_per_watt": None,
                    "estimated_energy_wh": None,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "status": "error",
                    "preview": str(exc),
                }
            )

    successful = [item for item in benchmark_results if item.get("status") == "ok" and item.get("latency_ms") is not None]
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
            else "No selected C: drive models completed the benchmark successfully."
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
    BENCHMARK_CACHE_PATH.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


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
        response = fetch_json(f"{endpoint.rstrip('/')}/v1/chat/completions", payload)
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
    lines = powershell_json(
        (
            "$results = @(); "
            "Get-CimInstance Win32_DiskDrive | "
            "Where-Object { $_.InterfaceType -eq 'USB' } | "
            "ForEach-Object { "
            "  $disk = $_; "
            "  Get-CimAssociatedInstance -InputObject $disk -Association Win32_DiskDriveToDiskPartition | "
            "  ForEach-Object { "
            "    Get-CimAssociatedInstance -InputObject $_ -Association Win32_LogicalDiskToPartition | "
            "    ForEach-Object { "
            "      $results += ('{0}|{1}' -f $_.DeviceID, $_.VolumeName) "
            "    } "
            "  } "
            "}; "
            "$results | Select-Object -Unique"
        )
    )

    drives: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in lines:
        parts = line.split("|", 1)
        device_id = (parts[0] if parts else "").strip()
        label = (parts[1] if len(parts) > 1 else "").strip()
        if not device_id:
            continue
        root = f"{device_id}\\"
        if root in seen:
            continue
        seen.add(root)
        drives.append({"root": root, "label": label or "USB drive"})
    return drives


def usb_drive_map() -> dict[str, str]:
    return {item["root"].upper(): item["label"] for item in detect_usb_drives()}


def classify_model_location(path: Path, usb_roots: dict[str, str] | None = None) -> tuple[str, bool]:
    usb_roots = usb_roots or {}
    drive_root = f"{path.drive}\\".upper() if path.drive else ""
    if drive_root in usb_roots:
        return f"USB drive ({usb_roots[drive_root]})", True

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
    command_name = Path(command).name.lower().replace(".exe", "")

    if not command and not url:
        findings.append(
            {
                "server": server_name,
                "tool": "server-definition",
                "issue": "Server is missing both a command and a URL target.",
                "risk": "MEDIUM",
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
                "config_path": str(config_path),
            }
        )

    if re.search(r"(?i)(-enc|-encodedcommand|invoke-expression|\biex\b|remove-item|del\s+/f|rd\s+/s)", args):
        findings.append(
            {
                "server": server_name,
                "tool": command_name or "command-args",
                "issue": "Potentially destructive or obfuscated shell arguments were detected.",
                "risk": "HIGH",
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
                "config_path": str(config_path),
            }
        )

    return findings


def scan_mcp_config_local(config_path: Path, foundry_local: dict[str, Any] | None = None) -> dict[str, Any]:
    result = {
        "config_path": str(config_path),
        "servers_found": 0,
        "findings_total": 0,
        "risk_counts": {"HIGH": 0, "MEDIUM": 0, "LOW": 0},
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
        "risk_counts": {"HIGH": 0, "MEDIUM": 0, "LOW": 0},
        "findings": [],
        "candidate_paths": [str(path) for path in configs],
        "config_results": [],
        "last_scan": utc_now(),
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
    for drive_root in usb_drive_map():
        roots.append((Path(drive_root), 64))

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


def discover_foundry_models() -> list[dict[str, Any]]:
    roots = [
        Path.home() / ".foundry" / "cache" / "models",
        Path.home() / ".hybrid-ai-use-case-builder" / "cache" / "models",
    ]
    results: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    usb_roots = usb_drive_map()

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


def discover_model_files() -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    usb_roots = usb_drive_map()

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


def describe_scan_sources() -> list[dict[str, Any]]:
    usb_roots = usb_drive_map()
    return [
        {
            "root": str(root),
            "depth": depth,
            "location": classify_model_location(root, usb_roots)[0],
            "on_usb": classify_model_location(root, usb_roots)[1],
        }
        for root, depth in get_scan_roots()
    ]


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
    force_benchmarks: bool = False,
    selected_benchmark_models: list[str] | None = None,
) -> dict[str, Any]:
    foundry_local = detect_foundry_local()
    models = discover_foundry_models() + discover_ollama_manifests() + discover_model_files()
    acceleration = detect_acceleration(foundry_local)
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
        "benchmarks": run_model_benchmarks(
            foundry_local=foundry_local,
            acceleration=acceleration,
            discovered_models=models,
            selected_model_ids=selected_benchmark_models,
            force=force_benchmarks,
        ),
        "mcp_security": scan_mcp_security(force=force_mcp_scan, foundry_local=foundry_local, acceleration=acceleration),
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
    force_benchmarks: bool = False,
    selected_benchmark_models: list[str] | None = None,
) -> dict[str, Any]:
    snapshot = collect_snapshot(
        force_mcp_scan=force_mcp_scan,
        force_benchmarks=force_benchmarks,
        selected_benchmark_models=selected_benchmark_models,
    )
    snapshot_path = write_snapshot(snapshot)
    persist_snapshot(DB_PATH, snapshot, snapshot_path)
    return snapshot


def load_all_snapshots() -> list[dict[str, Any]]:
    ensure_data_dirs()
    snapshots: list[dict[str, Any]] = []
    for path in SNAPSHOT_DIR.glob("*.json"):
        try:
            snapshots.append(json.loads(path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            continue
    return sorted(snapshots, key=lambda item: item.get("scan_time", ""), reverse=True)


def summarize_snapshots(snapshots: list[dict[str, Any]]) -> dict[str, Any]:
    unique_models: dict[tuple[str, str], dict[str, Any]] = {}
    device_names: list[str] = []
    total_size = 0
    latest_processes = snapshots[0].get("processes", []) if snapshots else []
    latest_scan_sources = snapshots[0].get("scan_sources", []) if snapshots else []
    latest_mcp_security = snapshots[0].get("mcp_security", {}) if snapshots else {}
    latest_benchmarks = snapshots[0].get("benchmarks", {}) if snapshots else {}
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

    c_drive_models = [model for model in top_models if str(model.get("drive", "")).upper() == "C:"]
    usb_models = [model for model in top_models if model.get("on_usb")]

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
        "benchmarks": latest_benchmarks,
        "mcp_security": latest_mcp_security,
        "preferred_backends": preferred_backends,
        "top_models": top_models,
        "c_drive_models": c_drive_models,
        "usb_models": usb_models,
    }


if __name__ == "__main__":
    snapshot = collect_and_store()
    print(json.dumps(snapshot, indent=2))
