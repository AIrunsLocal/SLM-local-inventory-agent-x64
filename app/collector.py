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
from typing import Any
from urllib.parse import quote

import psutil

from .store import persist_snapshot

ROOT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT_DIR / "data"
SNAPSHOT_DIR = DATA_DIR / "devices"
DB_PATH = DATA_DIR / "metrics.db"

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
        return "Hybrid AI Use Case Builder cache", False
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


def detect_acceleration(foundry_local: dict[str, Any] | None = None) -> dict[str, Any]:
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


def collect_snapshot() -> dict[str, Any]:
    foundry_local = detect_foundry_local()
    models = discover_foundry_models() + discover_ollama_manifests() + discover_model_files()
    return {
        "scan_time": utc_now(),
        "device": {
            "name": platform.node() or socket.gethostname(),
            "os": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "processor": platform.processor(),
        },
        "acceleration": detect_acceleration(foundry_local),
        "foundry_local": foundry_local,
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


def collect_and_store() -> dict[str, Any]:
    snapshot = collect_snapshot()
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
        "preferred_backends": preferred_backends,
        "top_models": top_models,
        "c_drive_models": c_drive_models,
        "usb_models": usb_models,
    }


if __name__ == "__main__":
    snapshot = collect_and_store()
    print(json.dumps(snapshot, indent=2))
