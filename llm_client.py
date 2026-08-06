"""OpenAI-compatible client for hiperc2 LLM API."""

from __future__ import annotations

import json
import re
import time
from typing import Any

import requests

API_BASE = "http://hiperc2.buffalostate.edu:1234/v1"
DEFAULT_TIMEOUT = 180
# #region agent log
_DEBUG_LOG = "/home/mian/.cursor/debug-e5a3be.log"


def _dbg(hypothesis_id: str, location: str, message: str, data: dict[str, Any] | None = None) -> None:
    try:
        payload = {
            "sessionId": "e5a3be",
            "hypothesisId": hypothesis_id,
            "location": location,
            "message": message,
            "data": data or {},
            "timestamp": int(time.time() * 1000),
        }
        with open(_DEBUG_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except Exception:
        pass


# #endregion


class LLMError(RuntimeError):
    pass


# Pattern → (best_for label, tool_capable). First match wins (order matters).
MODEL_HINTS: list[tuple[str, str, bool]] = [
    ("hermes", "Best for agent tasks — strongest tool calling (recommended)", True),
    ("llama-3.3", "Reliable all-rounder, good tool calling", True),
    ("gpt-oss", "Fast, good for quick questions", True),
    ("qwen3.5-35b", "Good reasoning, decent tool calling", True),
    ("qwen3.5-9b", "Fastest, chat only — weak with agent tools", False),
    ("qwen3-4b", "Fastest, chat only — weak with agent tools", False),
    ("qwen2.5", "Fastest, chat only — weak with agent tools", False),
    ("quen2.5", "Fastest, chat only — weak with agent tools", False),
    ("35b", "Good reasoning, decent tool calling", True),  # other large qwen ids
    ("gemma", "Lightweight, chat only — not recommended for ingest", False),
]

DEFAULT_MODEL_ID = "nousresearch/hermes-4-70b"
UNKNOWN_MODEL_HINT = ("Untested", False)


def model_hint(model_id: str) -> dict[str, Any]:
    """Return {best_for, tool_capable} for a model id."""
    lower = (model_id or "").lower()
    for pattern, label, capable in MODEL_HINTS:
        if pattern in lower:
            return {"best_for": label, "tool_capable": capable}
    best_for, capable = UNKNOWN_MODEL_HINT
    return {"best_for": best_for, "tool_capable": capable}


def is_chat_model(model: str) -> bool:
    lower = (model or "").lower()
    return bool(model) and "embed" not in lower and "embedding" not in lower


def list_models(timeout: int = 30) -> list[str]:
    resp = requests.get(f"{API_BASE}/models", timeout=timeout)
    resp.raise_for_status()
    payload = resp.json()
    models: list[str] = []
    for item in payload.get("data", []):
        model_id = (item.get("id") or "").strip()
        if model_id:
            models.append(model_id)
    models.sort()
    return models


def list_models_with_hints(timeout: int = 30) -> dict[str, Any]:
    """Models plus per-id hints and recommended default."""
    models = list_models(timeout=timeout)
    hints = {mid: model_hint(mid) for mid in models}
    default = DEFAULT_MODEL_ID if DEFAULT_MODEL_ID in models else (models[0] if models else "")
    # Prefer hermes match if exact default missing
    if default != DEFAULT_MODEL_ID:
        for mid in models:
            if "hermes" in mid.lower() and is_chat_model(mid):
                default = mid
                break
    return {
        "models": models,
        "hints": hints,
        "default_model": default,
    }


def chat_completion(
    model: str,
    messages: list[dict[str, Any]],
    *,
    temperature: float = 0.3,
    timeout: int = DEFAULT_TIMEOUT,
    max_tokens: int | None = 2048,
    retries: int = 1,
) -> str:
    """Classic helper: return assistant text content only."""
    turn = chat_completion_turn(
        model,
        messages,
        temperature=temperature,
        timeout=timeout,
        max_tokens=max_tokens,
        retries=retries,
        tools=None,
    )
    content = (turn.get("content") or "").strip()
    if not content:
        raise LLMError("LLM returned empty content")
    return content


def chat_completion_turn(
    model: str,
    messages: list[dict[str, Any]],
    *,
    temperature: float = 0.3,
    timeout: int = DEFAULT_TIMEOUT,
    max_tokens: int | None = 2048,
    retries: int = 1,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | None = None,
) -> dict[str, Any]:
    """One chat turn. Returns content and/or tool_calls from the assistant message."""
    if not is_chat_model(model):
        raise LLMError(
            f"`{model}` is not a chat model. Pick something like qwen/qwen3.5-9b "
            "or google/gemma-4-12b-qat."
        )

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice or "auto"

    prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
    _dbg(
        "A",
        "llm_client.py:chat_completion_turn:entry",
        "chat_completion_turn start",
        {
            "model": model,
            "timeout": timeout,
            "max_tokens": max_tokens,
            "retries": retries,
            "prompt_chars": prompt_chars,
            "tools": len(tools or []),
        },
    )

    last_error: Exception | None = None
    attempts = max(1, retries + 1)
    for attempt in range(attempts):
        t0 = time.time()
        try:
            resp = requests.post(
                f"{API_BASE}/chat/completions",
                json=payload,
                timeout=timeout,
            )
            elapsed_ms = int((time.time() - t0) * 1000)
            if not resp.ok:
                _dbg(
                    "A",
                    "llm_client.py:chat_completion_turn:http_error",
                    "non-OK LLM response",
                    {
                        "model": model,
                        "attempt": attempt,
                        "status": resp.status_code,
                        "body": resp.text[:500],
                        "elapsed_ms": elapsed_ms,
                    },
                )
                raise LLMError(f"LLM API {resp.status_code}: {resp.text[:800]}")
            data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                raise LLMError("LLM returned no choices")
            message = choices[0].get("message") or {}
            content = message.get("content") or choices[0].get("text") or ""
            if not str(content).strip():
                content = message.get("reasoning_content") or ""
            tool_calls = message.get("tool_calls") or []
            if not isinstance(tool_calls, list):
                tool_calls = []
            if not str(content).strip() and not tool_calls:
                raise LLMError("LLM returned empty content and no tool_calls")
            _dbg(
                "B",
                "llm_client.py:chat_completion_turn:success",
                "LLM response OK",
                {
                    "model": model,
                    "attempt": attempt,
                    "elapsed_ms": elapsed_ms,
                    "content_chars": len(str(content)),
                    "tool_calls": len(tool_calls),
                    "finish_reason": choices[0].get("finish_reason"),
                },
            )
            return {
                "content": str(content) if content is not None else "",
                "tool_calls": tool_calls,
                "finish_reason": choices[0].get("finish_reason"),
                "message": message,
            }
        except requests.Timeout as exc:
            elapsed_ms = int((time.time() - t0) * 1000)
            last_error = exc
            _dbg(
                "B",
                "llm_client.py:chat_completion_turn:timeout",
                "LLM read/connect timeout",
                {
                    "model": model,
                    "attempt": attempt,
                    "elapsed_ms": elapsed_ms,
                    "timeout": timeout,
                    "error": str(exc),
                },
            )
            if attempt + 1 >= attempts:
                break
        except requests.ConnectionError as exc:
            elapsed_ms = int((time.time() - t0) * 1000)
            last_error = exc
            _dbg(
                "E",
                "llm_client.py:chat_completion_turn:conn_error",
                "LLM connection error",
                {
                    "model": model,
                    "attempt": attempt,
                    "elapsed_ms": elapsed_ms,
                    "error": str(exc),
                },
            )
            if attempt + 1 >= attempts:
                break
        except LLMError as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                break
    raise LLMError(f"LLM request failed after {attempts} attempt(s): {last_error}")


def extract_json_object(text: str) -> dict[str, Any]:
    """Parse a JSON object from model output, tolerating markdown fences."""
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1)
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end == -1 or end <= start:
            # #region agent log
            _dbg(
                "C",
                "llm_client.py:extract_json:no_object",
                "no JSON object found",
                {"text_head": text[:300], "text_chars": len(text)},
            )
            # #endregion
            raise LLMError("Could not find JSON object in model response")
        cleaned = cleaned[start : end + 1]
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        # #region agent log
        _dbg(
            "C",
            "llm_client.py:extract_json:invalid",
            "invalid JSON",
            {"error": str(exc), "cleaned_head": cleaned[:300]},
        )
        # #endregion
        raise LLMError(f"Invalid JSON from model: {exc}") from exc
    if not isinstance(data, dict):
        raise LLMError("Expected a JSON object from model")
    # #region agent log
    _dbg(
        "C",
        "llm_client.py:extract_json:ok",
        "JSON parsed",
        {
            "keys": list(data.keys()),
            "concepts": len(data.get("concepts") or []),
            "entities": len(data.get("entities") or []),
        },
    )
    # #endregion
    return data
