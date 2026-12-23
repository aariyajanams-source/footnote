"""Local, append-only trace of every tool call. Local only: no network, no telemetry."""

from __future__ import annotations

import functools
import hashlib
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def approx_tokens(text: str) -> int:
    """Rough token estimate (about 4 characters per token). It is an estimate, not a tokenizer."""
    return max(1, round(len(text) / 4))


class TraceWriter:
    def __init__(self, path: Path, catalog_version: Callable[[], str]) -> None:
        self.path = path
        self._catalog_version = catalog_version

    def write(self, record: dict[str, Any]) -> None:
        record = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "catalog": self._catalog_version(),
            **record,
        }
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def traced(self, tool_name: str) -> Callable[[Callable[..., dict[str, Any]]], Callable[..., dict[str, Any]]]:
        def deco(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
                started = time.monotonic()
                try:
                    result = fn(*args, **kwargs)
                except Exception as e:  # unexpected: record, then surface a structured error
                    self.write(
                        {
                            "tool": tool_name,
                            "status": "exception",
                            "error_category": "InternalError",
                            "latency_ms": round((time.monotonic() - started) * 1000, 2),
                            "args_hash": _hash(kwargs),
                        }
                    )
                    return {
                        "ok": False,
                        "error": {
                            "category": "InternalError",
                            "message": type(e).__name__,
                            "hint": "This is a bug in the server; it was recorded in the local trace.",
                        },
                    }
                ok = bool(result.get("ok", True))
                payload = json.dumps(result, ensure_ascii=False, default=str)
                self.write(
                    {
                        "tool": tool_name,
                        "status": "success" if ok else "error",
                        "error_category": None if ok else result.get("error", {}).get("category"),
                        "latency_ms": round((time.monotonic() - started) * 1000, 2),
                        "rows": result.get("row_count"),
                        "response_tokens_est": approx_tokens(payload),
                        "args_hash": _hash(kwargs),
                    }
                )
                return result

            return wrapper

        return deco


def _hash(kwargs: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(kwargs, sort_keys=True, default=str).encode()).hexdigest()[:12]


def read_traces(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_tool: dict[str, dict[str, Any]] = {}
    for r in records:
        t = by_tool.setdefault(r["tool"], {"calls": 0, "errors": 0, "latencies": [], "tokens": 0})
        t["calls"] += 1
        t["errors"] += r["status"] != "success"
        t["latencies"].append(r["latency_ms"])
        t["tokens"] += r.get("response_tokens_est") or 0
    out = {}
    for tool, t in sorted(by_tool.items()):
        lat = sorted(t["latencies"])
        out[tool] = {
            "calls": t["calls"],
            "errors": t["errors"],
            "p50_ms": lat[len(lat) // 2],
            "p95_ms": lat[min(len(lat) - 1, int(len(lat) * 0.95))],
            "response_tokens_est": t["tokens"],
        }
    return out
