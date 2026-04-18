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


def direct_inventory_answer(question: str, latest: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any] | None:
    lowered = question.lower()
    foundry = latest.get("foundry_local", {})
    mcp = latest.get("mcp_security", {})
    benchmarks = latest.get("benchmarks", {})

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

    if "benchmark" in lowered or ("fastest" in lowered and "model" in lowered):
        results = benchmarks.get("results", []) if isinstance(benchmarks, dict) else []
        if results:
            successful = [item for item in results if item.get("status") == "ok"]
            fastest = min(successful, key=lambda item: float(item.get("latency_ms", 0) or 0), default=None)
            if fastest:
                answer = (
                    f"The latest local benchmark ran on **{len(successful)} C: drive model(s)**. "
                    f"The fastest result was **{fastest.get('model')}** on **{fastest.get('backend')}**, "
                    f"with about **{fastest.get('latency_ms')} ms** latency and "
                    f"**{fastest.get('tokens_per_second')} tokens/sec**. "
                    f"The most power-efficient result was **{benchmarks.get('best_efficiency_model') or fastest.get('model')}**. "
                    "USB-hosted models are not included in this benchmark."
                )
            else:
                answer = str(benchmarks.get("status_message") or "The benchmark did not complete successfully.")
        else:
            answer = str(benchmarks.get("status_message") or "No benchmark has been run yet from the dashboard.")
        return {
            "answer": answer,
            "model": None,
            "backend": str(latest.get("acceleration", {}).get("preferred_backend", "CPU")).upper(),
            "mode": "direct",
        }

    if any(token in lowered for token in ("power", "watt", "efficient", "efficiency")):
        results = benchmarks.get("results", []) if isinstance(benchmarks, dict) else []
        successful = [item for item in results if item.get("status") == "ok"]
        efficient = max(successful, key=lambda item: float(item.get("tokens_per_watt", 0) or 0), default=None)
        if efficient:
            answer = (
                f"The most power-efficient benchmarked model is **{efficient.get('model')}** on **{efficient.get('backend')}**, "
                f"at about **{efficient.get('estimated_power_watts')} W** and **{efficient.get('tokens_per_watt')} tokens/sec/W**. "
                "These power figures are estimated so you can compare CPU, GPU, and NPU runs consistently."
            )
        else:
            answer = "No power-efficiency benchmark has been recorded yet. Run the benchmark first."
        return {
            "answer": answer,
            "model": None,
            "backend": str(latest.get("acceleration", {}).get("preferred_backend", "CPU")).upper(),
            "mode": "direct",
        }

    return None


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

    benchmarks = latest.get("benchmarks", {})
    if benchmarks:
        lines.extend(
            [
                f"- benchmark status: {benchmarks.get('status_message', '')}",
                f"- fastest benchmarked model: {benchmarks.get('fastest_model') or 'not available'}",
                f"- best benchmark throughput: {benchmarks.get('best_tokens_per_second') or 0} tokens/sec",
                f"- best benchmark efficiency: {benchmarks.get('best_efficiency_model') or 'not available'}",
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
    benchmarks = latest.get("benchmarks", {})
    if benchmarks and benchmarks.get("results"):
        lines.append(
            f"- local benchmarks: {len(benchmarks.get('results', []))} result(s); fastest model {benchmarks.get('fastest_model') or 'unknown'}"
        )
    for model in relevant_models(question, summary, limit=8):
        lines.append(f"- {model.get('name')} at {model.get('path')}")
    return "\n".join(lines)


def answer_inventory_question(
    question: str,
    latest: dict[str, Any],
    summary: dict[str, Any],
    history: list[dict[str, Any]],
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
