from __future__ import annotations

import json
import re
from time import monotonic, perf_counter
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .collector import record_npu_access


STOP_WORDS = {
    "the",
    "and",
    "for",
    "with",
    "that",
    "this",
    "from",
    "what",
    "which",
    "where",
    "show",
    "tell",
    "about",
    "have",
    "does",
    "into",
    "your",
    "data",
    "models",
    "model",
}


def fetch_json(url: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urlopen(request, timeout=90) as response:
        return json.loads(response.read().decode("utf-8"))


_CHAT_MODEL_CACHE: dict[str, Any] = {}
_CHAT_MODEL_CACHE_EXPIRES = 0.0
_CHAT_MODEL_CACHE_TTL = 60.0  # seconds


def choose_chat_model(latest: dict[str, Any]) -> tuple[str | None, str | None]:
    global _CHAT_MODEL_CACHE, _CHAT_MODEL_CACHE_EXPIRES

    endpoint = latest.get("foundry_local", {}).get("service_endpoint")
    if not endpoint:
        return None, None

    now = monotonic()
    cache_endpoint = _CHAT_MODEL_CACHE.get("endpoint")
    if cache_endpoint == endpoint and now < _CHAT_MODEL_CACHE_EXPIRES:
        return _CHAT_MODEL_CACHE.get("endpoint_val"), _CHAT_MODEL_CACHE.get("model")

    try:
        payload = fetch_json(f"{str(endpoint).rstrip('/')}/v1/models")
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        return str(endpoint), None

    models = [str(item.get("id")) for item in payload.get("data", []) if item.get("id")]
    if not models:
        return str(endpoint), None

    preferred = next((model for model in models if "npu" in model.lower()), None)
    result_model = preferred or models[0]

    _CHAT_MODEL_CACHE = {"endpoint": endpoint, "endpoint_val": str(endpoint), "model": result_model}
    _CHAT_MODEL_CACHE_EXPIRES = now + _CHAT_MODEL_CACHE_TTL
    return str(endpoint), result_model


def format_size_gb(size_bytes: int | None) -> str:
    return f"{(int(size_bytes or 0) / (1024**3)):.2f} GB"


def normalize_model_key(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def infer_usage_summary(latest: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    foundry = latest.get("foundry_local", {}) if isinstance(latest.get("foundry_local"), dict) else {}
    top_models = list(summary.get("top_models", []))

    recent_requests = {
        normalize_model_key(name): int(count or 0)
        for name, count in (foundry.get("recent_requests", {}) or {}).items()
    }

    active_models: list[dict[str, Any]] = []
    inactive_models: list[dict[str, Any]] = []
    seen_labels: set[str] = set()

    for model in top_models:
        name = str(model.get("name") or "").strip()
        if not name:
            continue
        dedupe_key = normalize_model_key(name.split(":", 1)[0])
        if dedupe_key in seen_labels:
            continue
        seen_labels.add(dedupe_key)
        key = normalize_model_key(name)
        request_count = int(recent_requests.get(key, 0) or 0)
        model_summary = {
            "name": name,
            "label": name.split(":", 1)[0],
            "runtime": model.get("runtime"),
            "location": model.get("location"),
            "request_count": request_count,
            "last_seen": model.get("last_seen"),
            "size_bytes": int(model.get("size_bytes", 0) or 0),
        }
        if request_count > 0:
            active_models.append(model_summary)
        else:
            inactive_models.append(model_summary)

    active_models.sort(key=lambda item: (item["request_count"], item["size_bytes"]), reverse=True)
    inactive_models.sort(key=lambda item: item["size_bytes"], reverse=True)
    return {
        "active_models": active_models,
        "inactive_models": inactive_models,
        "recent_request_total": sum(recent_requests.values()),
    }


def direct_inventory_answer(question: str, latest: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any] | None:
    lowered = question.lower()
    foundry = latest.get("foundry_local", {})
    windows_runtime = latest.get("windows_ai_runtime", {})
    mcp = latest.get("mcp_security", {})

    if "foundry" in lowered and "how many" in lowered and "model" in lowered:
        catalog_count = int(foundry.get("catalog_model_count", 0) or 0)
        local_count = len([model for model in summary.get("top_models", []) if model.get("runtime") == "foundry-local"])
        answer = (
            f"Foundry Local currently shows **{catalog_count} catalog models** available to the agent, "
            f"with **{local_count} installed model folders** discovered locally on this device."
        )
        return {
            "answer": answer,
            "model": None,
            "backend": str(latest.get("acceleration", {}).get("preferred_backend", "CPU")).upper(),
            "mode": "direct",
        }

    if "foundry" in lowered and any(token in lowered for token in ("where", "path", "installed", "install")):
        cache_roots = foundry.get("cache_roots", [])
        if cache_roots:
            answer = "Foundry Local models are installed under these local cache paths:\n- " + "\n- ".join(cache_roots)
        else:
            answer = "I couldn't find a Foundry Local cache path in the current scan."
        return {
            "answer": answer,
            "model": None,
            "backend": str(latest.get("acceleration", {}).get("preferred_backend", "CPU")).upper(),
            "mode": "direct",
        }

    if "phi silica" in lowered or "phi-silica" in lowered or "phisilica" in lowered:
        runtime_models = [str(item) for item in windows_runtime.get("models", []) if str(item).strip()]
        endpoint = str(windows_runtime.get("service_endpoint") or "").strip()
        if any("phi-silica" in item.lower() or "phisilica" in item.lower() for item in runtime_models):
            answer = (
                "Phi Silica is available through the **Windows Copilot Runtime / AI Toolkit Inference Agent** "
                + (f"at **{endpoint}**. " if endpoint else ". ")
                + "It is now treated as a **Windows AI** installed model in this inventory."
            )
        else:
            answer = (
                "I could not confirm a provisioned Phi Silica runtime model in the current scan. "
                + str(windows_runtime.get("status_message") or "")
            ).strip()
        return {
            "answer": answer,
            "model": None,
            "backend": str(latest.get("acceleration", {}).get("preferred_backend", "CPU")).upper(),
            "mode": "direct",
        }

    if "mcp" in lowered and "npu" in lowered:
        npu_assisted = bool(mcp.get("npu_assisted"))
        analysis_model = str(mcp.get("analysis_model") or "").strip()
        analysis_note = str(mcp.get("analysis_note") or "").strip()
        if npu_assisted and analysis_model:
            answer = f"Yes — the MCP scan is using **NPU-assisted local review** via **{analysis_model}**. {analysis_note}".strip()
        else:
            answer = f"Not right now. {analysis_note or 'The MCP scan is currently using local deterministic checks.'}".strip()
        return {
            "answer": answer,
            "model": None,
            "backend": str(latest.get("acceleration", {}).get("preferred_backend", "CPU")).upper(),
            "mode": "direct",
        }

    if "mcp" in lowered and any(token in lowered for token in ("risk", "secure", "vulnerab", "finding", "server", "config")):
        configs_found = int(mcp.get("configs_found", 0) or 0)
        servers_found = int(mcp.get("servers_found", 0) or 0)
        findings_total = int(mcp.get("findings_total", 0) or 0)
        risks = mcp.get("risk_counts", {})
        npu_assisted = bool(mcp.get("npu_assisted"))
        analysis_model = str(mcp.get("analysis_model") or "").strip()
        backend_note = (
            f"The scan is running with **NPU assistance** via **{analysis_model}**. "
            if npu_assisted and analysis_model
            else "The scan is currently using local deterministic policy checks. "
        )
        answer = (
            f"{backend_note}MCP Scan discovered **{configs_found} candidate config files** with "
            f"**{servers_found} configured server entries**, and found "
            f"**{findings_total} security findings** "
            f"(HIGH: {int(risks.get('HIGH', 0) or 0)}, MEDIUM: {int(risks.get('MEDIUM', 0) or 0)}, LOW: {int(risks.get('LOW', 0) or 0)}). "
            f"{mcp.get('status_message', '')}"
        ).strip()
        return {
            "answer": answer,
            "model": None,
            "backend": str(latest.get("acceleration", {}).get("preferred_backend", "CPU")).upper(),
            "mode": "direct",
        }

    if any(
        phrase in lowered
        for phrase in (
            "unused",
            "not used",
            "rarely used",
            "very often",
            "used at all",
            "least used",
            "infrequent",
        )
    ):
        usage = infer_usage_summary(latest, summary)
        active = usage.get("active_models", [])
        inactive = usage.get("inactive_models", [])

        if active or inactive:
            active_bits: list[str] = []
            if active:
                for item in active[:3]:
                    label = display_name = str(item.get("label") or item.get("name"))
                    request_count = int(item.get("request_count", 0) or 0)
                    if request_count > 0:
                        active_bits.append(f"**{display_name}** ({request_count} recent local requests)")

            inactive_bits = [f"**{str(item.get('label') or item.get('name'))}**" for item in inactive[:6]]
            if inactive_bits:
                answer = (
                    "Based on the local activity I can see, the models that look **unused or only lightly used** right now are "
                    + ", ".join(inactive_bits)
                    + ". "
                )
                if active_bits:
                    answer += "The ones with clear recent activity are " + ", ".join(active_bits) + ". "
                answer += (
                    "This is inferred from recent local request activity, so it reflects **recent usage**, not a full lifetime usage audit."
                )
            else:
                answer = "Every model I can currently see has at least some recent local request activity."
        else:
            answer = "I don’t have enough recent local request history yet to infer which models are rarely used."
        return {
            "answer": answer,
            "model": None,
            "backend": str(latest.get("acceleration", {}).get("preferred_backend", "CPU")).upper(),
            "mode": "direct",
        }

    return None


def _npu_rank_models(
    question: str,
    models: list[dict[str, Any]],
    endpoint: str,
    model_id: str,
    limit: int = 10,
) -> list[dict[str, Any]] | None:
    """Ask the NPU model to pick the most relevant models for a question."""
    if not models or not endpoint or not model_id or len(models) <= limit:
        return None

    lines = []
    for i, m in enumerate(models[:30]):
        lines.append(
            f"{i}. {m.get('name')} [{m.get('runtime')}, {m.get('format')}, "
            f"{m.get('location', '')}]"
        )

    payload = {
        "model": model_id,
        "temperature": 0.0,
        "max_tokens": 60,
        "stream": False,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Pick the model indices most relevant to the question. "
                    "Reply with ONLY comma-separated numbers, most relevant first. Max 10."
                ),
            },
            {
                "role": "user",
                "content": f"Q: {question}\n\n" + "\n".join(lines),
            },
        ],
    }

    try:
        t0 = perf_counter()
        result = fetch_json(f"{endpoint.rstrip('/')}/v1/chat/completions", payload)
        latency = (perf_counter() - t0) * 1000
        record_npu_access("ranking", latency)
        content = (
            result.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
        )
        indices: list[int] = []
        for token in re.findall(r"\d+", content):
            idx = int(token)
            if 0 <= idx < len(models) and idx not in indices:
                indices.append(idx)
            if len(indices) >= limit:
                break
        if indices:
            return [models[i] for i in indices]
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError, IndexError, TypeError):
        pass
    return None


def relevant_models(
    question: str,
    summary: dict[str, Any],
    limit: int = 18,
    npu_endpoint: str | None = None,
    npu_model: str | None = None,
) -> list[dict[str, Any]]:
    models = list(summary.get("top_models", []))

    # Try NPU semantic ranking when available
    if npu_endpoint and npu_model:
        ranked = _npu_rank_models(question, models, npu_endpoint, npu_model, limit)
        if ranked:
            return ranked

    # Fall back to keyword matching
    tokens = [
        token
        for token in re.findall(r"[A-Za-z0-9_.-]+", question.lower())
        if len(token) >= 3 and token not in STOP_WORDS
    ]

    if not tokens:
        return models[:limit]

    scored: list[tuple[int, dict[str, Any]]] = []
    for model in models:
        haystack = " ".join(
            str(model.get(field, ""))
            for field in ("name", "runtime", "format", "location", "path", "drive")
        ).lower()
        score = sum(1 for token in tokens if token in haystack)
        if score > 0:
            scored.append((score, model))

    if not scored:
        return models[:limit]

    scored.sort(key=lambda item: (item[0], int(item[1].get("size_bytes", 0) or 0)), reverse=True)
    return [model for _, model in scored[:limit]]


def build_inventory_context(
    question: str,
    latest: dict[str, Any],
    summary: dict[str, Any],
    history: list[dict[str, Any]],
    npu_endpoint: str | None = None,
    npu_model: str | None = None,
) -> str:
    lowered_question = question.lower()
    include_paths = any(token in lowered_question for token in ("where", "path", "location", "folder", "stored"))

    lines = [
        "Inventory summary:",
        f"- devices seen: {summary.get('device_count', 0)}",
        f"- unique models: {summary.get('model_count', 0)}",
        f"- total storage: {summary.get('total_storage_gb', 0)} GB",
        f"- preferred backend: {str(latest.get('acceleration', {}).get('preferred_backend', 'CPU')).upper()}",
    ]

    npu_hardware = latest.get("acceleration", {}).get("npu_hardware", [])
    if npu_hardware:
        lines.append(f"- NPU hardware: {', '.join(npu_hardware)}")

    foundry = latest.get("foundry_local", {})
    if foundry.get("installed"):
        lines.extend(
            [
                f"- Foundry Local endpoint: {foundry.get('service_endpoint') or 'not running'}",
                f"- Foundry Local provider ready: {foundry.get('provider_ready')}",
                f"- Foundry Local catalog models: {foundry.get('catalog_model_count', 0)}",
            ]
        )

    mcp = latest.get("mcp_security", {})
    if mcp:
        lines.extend(
            [
                f"- MCP configs found: {mcp.get('configs_found', 0)}",
                f"- MCP configs scanned: {mcp.get('configs_scanned', 0)}",
                f"- MCP servers found: {mcp.get('servers_found', 0)}",
                f"- MCP security findings: {mcp.get('findings_total', 0)}",
                f"- MCP status: {mcp.get('status_message', '')}",
            ]
        )
        for finding in mcp.get("findings", [])[:6]:
            lines.append(
                "  - MCP finding: "
                + f"server={finding.get('server')} tool={finding.get('tool')} "
                + f"risk={finding.get('risk')} issue={finding.get('issue')}"
            )

    scan_sources = latest.get("scan_sources", [])
    if scan_sources:
        lines.append("- scan roots:")
        lines.extend([f"  - {item.get('root')} ({item.get('location')})" for item in scan_sources[:6]])

    lines.append("- relevant collected models:")
    for model in relevant_models(question, summary, limit=10, npu_endpoint=npu_endpoint, npu_model=npu_model):
        line = (
            "  - "
            + f"{model.get('name')} | runtime={model.get('runtime')} | format={model.get('format')} "
            + f"| size={format_size_gb(model.get('size_bytes'))} | location={model.get('location')}"
        )
        if include_paths:
            line += f" | path={model.get('path')}"
        lines.append(line)

    if history:
        lines.append("- model observation history:")
        for item in history[:12]:
            lines.append(
                "  - "
                + f"{item.get('model_name')} seen {item.get('observations')} times; "
                + f"first={item.get('first_seen')}; last={item.get('last_seen')}"
            )

    return "\n".join(lines)


def fallback_answer(question: str, latest: dict[str, Any], summary: dict[str, Any]) -> str:
    mcp = latest.get("mcp_security", {})
    lines = [
        "I couldn't reach the local chat runtime, but here is the current inventory summary from the collected data:",
        f"- {summary.get('model_count', 0)} discovered models across {summary.get('device_count', 0)} device(s)",
        f"- {len(summary.get('c_drive_models', []))} on C Drive",
        f"- {len(summary.get('usb_models', []))} on USB drives",
        f"- preferred backend: {str(latest.get('acceleration', {}).get('preferred_backend', 'CPU')).upper()}",
    ]
    if mcp:
        lines.append(
            f"- MCP security: {mcp.get('findings_total', 0)} findings across {mcp.get('configs_scanned', 0)} scanned config(s)"
        )
    for model in relevant_models(question, summary, limit=8):
        lines.append(f"- {model.get('name')} at {model.get('path')}")
    return "\n".join(lines)


def answer_inventory_question(
    question: str,
    latest: dict[str, Any],
    summary: dict[str, Any],
    history: list[dict[str, Any]],
    chat_history: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    direct = direct_inventory_answer(question, latest, summary)
    if direct is not None:
        return direct

    endpoint, model = choose_chat_model(latest)
    if not endpoint or not model:
        return {
            "answer": fallback_answer(question, latest, summary),
            "model": None,
            "backend": str(latest.get("acceleration", {}).get("preferred_backend", "CPU")).upper(),
            "mode": "fallback",
        }

    context = build_inventory_context(
        question, latest, summary, history,
        npu_endpoint=endpoint, npu_model=model,
    )
    # Build messages with conversation history
    prior_turns = chat_history or []
    # Keep last 10 turns to stay within context limits
    prior_turns = prior_turns[-10:]
    messages = [
        {
            "role": "system",
            "content": (
                "You are the AI assistant for Model Inventory Agent, a local dashboard running on a "
                "Windows Copilot+ PC. You have FULL access to the inventory data provided in the context — "
                "this includes every discovered model, its size, runtime, format, location, and observation "
                "history (first seen, last seen, how many times observed across scans). "
                "RULES: "
                "1. Always answer based on the provided inventory data. Analyze it, do math, compare, rank. "
                "2. Never ask the user to collect more data or suggest improvements to the inventory process. "
                "3. If asked about unused models, look at observation history, model age, and size to make recommendations. "
                "4. If asked what to delete, give concrete model names and how much space would be freed. "
                "5. Be specific — use real model names, sizes, and paths from the context. "
                "6. Be concise. Give direct answers, not process advice."
            ),
        },
        {
            "role": "user",
            "content": f"Inventory context:\n{context}",
        },
        {
            "role": "assistant",
            "content": "I have the current inventory context. How can I help?",
        },
    ]
    for turn in prior_turns:
        role = turn.get("role", "")
        content = turn.get("content", "")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": question})

    payload = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": 400,
        "stream": False,
        "messages": messages,
    }

    try:
        t0 = perf_counter()
        result = fetch_json(f"{endpoint.rstrip('/')}/v1/chat/completions", payload)
        latency = (perf_counter() - t0) * 1000
        if "npu" in model.lower():
            record_npu_access("chat", latency)
        answer = (
            result.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
        )
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        import logging
        logging.getLogger(__name__).warning("Chat LLM call failed: %s", exc)
        answer = fallback_answer(question, latest, summary)
        return {
            "answer": answer,
            "model": model,
            "backend": "NPU" if "npu" in model.lower() else str(latest.get("acceleration", {}).get("preferred_backend", "CPU")).upper(),
            "mode": "fallback",
        }

    return {
        "answer": answer or fallback_answer(question, latest, summary),
        "model": model,
        "backend": "NPU" if "npu" in model.lower() else str(latest.get("acceleration", {}).get("preferred_backend", "CPU")).upper(),
        "mode": "local-foundry",
        "endpoint": endpoint,
    }
