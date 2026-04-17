from __future__ import annotations

import json
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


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
    with urlopen(request, timeout=45) as response:
        return json.loads(response.read().decode("utf-8"))


def choose_chat_model(latest: dict[str, Any]) -> tuple[str | None, str | None]:
    endpoint = latest.get("foundry_local", {}).get("service_endpoint")
    if not endpoint:
        return None, None

    payload = fetch_json(f"{str(endpoint).rstrip('/')}/v1/models")
    models = [str(item.get("id")) for item in payload.get("data", []) if item.get("id")]
    if not models:
        return str(endpoint), None

    preferred = next((model for model in models if "npu" in model.lower()), None)
    return str(endpoint), preferred or models[0]


def format_size_gb(size_bytes: int | None) -> str:
    return f"{(int(size_bytes or 0) / (1024**3)):.2f} GB"


def relevant_models(question: str, summary: dict[str, Any], limit: int = 18) -> list[dict[str, Any]]:
    models = list(summary.get("top_models", []))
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
) -> str:
    lowered_question = question.lower()
    include_paths = any(token in lowered_question for token in ("where", "path", "location", "folder", "stored"))
    include_history = any(token in lowered_question for token in ("history", "seen", "first", "last", "when"))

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

    scan_sources = latest.get("scan_sources", [])
    if scan_sources:
        lines.append("- scan roots:")
        lines.extend([f"  - {item.get('root')} ({item.get('location')})" for item in scan_sources[:6]])

    lines.append("- relevant collected models:")
    for model in relevant_models(question, summary, limit=10):
        line = (
            "  - "
            + f"{model.get('name')} | runtime={model.get('runtime')} | format={model.get('format')} "
            + f"| size={format_size_gb(model.get('size_bytes'))} | location={model.get('location')}"
        )
        if include_paths:
            line += f" | path={model.get('path')}"
        lines.append(line)

    if include_history and history:
        lines.append("- historical observations:")
        for item in history[:6]:
            lines.append(
                "  - "
                + f"{item.get('model_name')} seen {item.get('observations')} times; "
                + f"first={item.get('first_seen')}; last={item.get('last_seen')}"
            )

    return "\n".join(lines)


def fallback_answer(question: str, latest: dict[str, Any], summary: dict[str, Any]) -> str:
    lines = [
        "I couldn't reach the local chat runtime, but here is the current inventory summary from the collected data:",
        f"- {summary.get('model_count', 0)} discovered models across {summary.get('device_count', 0)} device(s)",
        f"- {len(summary.get('c_drive_models', []))} on C Drive",
        f"- {len(summary.get('usb_models', []))} on USB drives",
        f"- preferred backend: {str(latest.get('acceleration', {}).get('preferred_backend', 'CPU')).upper()}",
    ]
    for model in relevant_models(question, summary, limit=8):
        lines.append(f"- {model.get('name')} at {model.get('path')}")
    return "\n".join(lines)


def answer_inventory_question(
    question: str,
    latest: dict[str, Any],
    summary: dict[str, Any],
    history: list[dict[str, Any]],
) -> dict[str, Any]:
    endpoint, model = choose_chat_model(latest)
    if not endpoint or not model:
        return {
            "answer": fallback_answer(question, latest, summary),
            "model": None,
            "backend": str(latest.get("acceleration", {}).get("preferred_backend", "CPU")).upper(),
            "mode": "fallback",
        }

    context = build_inventory_context(question, latest, summary, history)
    payload = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": 400,
        "stream": False,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a local inventory assistant. Answer only using the provided inventory context. "
                    "If the answer is not supported by the context, say so plainly. Be concise and practical."
                ),
            },
            {
                "role": "user",
                "content": f"Context:\n{context}\n\nQuestion: {question}",
            },
        ],
    }

    try:
        result = fetch_json(f"{endpoint.rstrip('/')}/v1/chat/completions", payload)
        answer = (
            result.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
        )
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError):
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
