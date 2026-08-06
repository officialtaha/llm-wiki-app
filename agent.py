"""Agent runtime: SCHEMA-guided tool loop over hiperc2 (native tools + ReAct JSON)."""

from __future__ import annotations

import json
import logging
from typing import Any

from llm_client import LLMError, chat_completion_turn, extract_json_object
from wiki_engine import SCHEMA_PATH, wiki_exists
from wiki_tools import TOOL_DEFINITIONS, execute_tool, tool_result_summary

logger = logging.getLogger(__name__)

MAX_ITERATIONS = 15

REACT_SUFFIX = """
## Tool-calling mode (ReAct JSON)

When native tool calls are unavailable, reply with ONLY one JSON object:
- Call a tool: {"action": "<tool_name>", "args": { ... }}
- Finish: {"final": "<markdown answer or summary for the user>"}

Allowed tools: list_pages, read_page, write_page, search_wiki, read_source, lint_page, git_commit.
Do not wrap the JSON in markdown fences. Do not add prose outside the JSON object.
""".strip()


def _load_schema() -> str:
    if not SCHEMA_PATH.is_file():
        raise RuntimeError("SCHEMA.md missing; create the wiki first.")
    return SCHEMA_PATH.read_text(encoding="utf-8")


def _format_event(event: str, payload: dict[str, Any] | None) -> str:
    payload = payload or {}
    event = (event or "").strip().lower()
    if event == "ingest":
        sources = payload.get("sources") or []
        if payload.get("raw_path"):
            sources = list(sources) + [payload["raw_path"]]
        # dedupe
        seen: set[str] = set()
        uniq = []
        for s in sources:
            s = str(s).strip()
            if s and s not in seen:
                seen.add(s)
                uniq.append(s)
        src_list = "\n".join(f"- `{s}`" for s in uniq) or "- (none listed — inspect raw/)"
        return (
            "EVENT: ingest\n\n"
            "A new immutable source was saved under raw/. Follow the INGEST workflow in SCHEMA.\n"
            f"Sources to process:\n{src_list}\n\n"
            "Use tools. End with a short final summary of pages updated and conflicts flagged."
        )
    if event == "ask":
        question = (payload.get("question") or "").strip()
        history = payload.get("history") or []
        hist_lines = []
        for turn in history[-6:]:
            role = turn.get("role", "")
            content = (turn.get("content") or "")[:500]
            hist_lines.append(f"{role}: {content}")
        hist = "\n".join(hist_lines) if hist_lines else "(none)"
        return (
            "EVENT: ask\n\n"
            "Follow the QUERY workflow in SCHEMA.\n"
            f"Question: {question}\n\n"
            f"Recent chat history:\n{hist}\n\n"
            "Use tools. End with the markdown answer as your final response."
        )
    if event == "maintain":
        return (
            "EVENT: maintain\n\n"
            "Follow the MAINTAIN checklist in SCHEMA (including OKF version watch).\n"
            "Use tools. End with a maintenance report as your final response."
        )
    raise ValueError(f"Unknown agent event: {event!r}")


def _parse_react(content: str) -> dict[str, Any]:
    data = extract_json_object(content)
    if "final" in data and data["final"] is not None:
        return {"kind": "final", "final": str(data["final"])}
    # Common variants from local models
    if "action" in data:
        args = data.get("args") if isinstance(data.get("args"), dict) else {}
        if not args and isinstance(data.get("arguments"), dict):
            args = data["arguments"]
        return {"kind": "action", "action": str(data["action"]), "args": args}
    if "name" in data and (
        isinstance(data.get("args"), dict)
        or isinstance(data.get("arguments"), dict)
        or "args" in data
        or "arguments" in data
    ):
        args = data.get("args") if isinstance(data.get("args"), dict) else {}
        if not args and isinstance(data.get("arguments"), dict):
            args = data["arguments"]
        return {"kind": "action", "action": str(data["name"]), "args": args}
    if "answer" in data and data["answer"] is not None:
        return {"kind": "final", "final": str(data["answer"])}
    raise LLMError("ReAct JSON must contain 'action'/'name' or 'final'/'answer'")


def _normalize_tool_calls(raw_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = []
    for call in raw_calls:
        fn = call.get("function") or {}
        name = (fn.get("name") or call.get("name") or "").strip()
        raw_args = fn.get("arguments", call.get("arguments", {}))
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError:
                args = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            args = {}
        if not name:
            continue
        normalized.append(
            {
                "id": call.get("id") or f"call_{len(normalized)}",
                "name": name,
                "args": args,
            }
        )
    return normalized


def run(
    event: str,
    model: str,
    payload: dict[str, Any] | None = None,
    *,
    prefer_native_tools: bool = True,
) -> dict[str, Any]:
    """Run the agent for one event. Returns answer/summary + tool_trace."""
    if not wiki_exists():
        raise RuntimeError("Wiki does not exist. Create it first.")
    if not (model or "").strip():
        raise ValueError("model is required")

    schema = _load_schema()
    user_event = _format_event(event, payload)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": schema + "\n\n" + REACT_SUFFIX},
        {"role": "user", "content": user_event},
    ]

    tool_trace: list[dict[str, Any]] = []
    mode = "native" if prefer_native_tools else "react"
    native_disabled = not prefer_native_tools
    react_retry_used = False
    final_text = ""

    for iteration in range(1, MAX_ITERATIONS + 1):
        tools = None if native_disabled else TOOL_DEFINITIONS
        try:
            turn = chat_completion_turn(
                model,
                messages,
                tools=tools,
                temperature=0.2,
                max_tokens=4096,
                timeout=600,
                retries=1,
            )
        except LLMError as exc:
            # If native tools cause API failure, fall back to ReAct for remaining turns.
            err = str(exc).lower()
            if not native_disabled and tools and (
                "tool" in err
                or "400" in err
                or "unsupported" in err
                or "empty content" in err
            ):
                logger.warning("Native tools failed (%s); switching to ReAct JSON", exc)
                native_disabled = True
                mode = "react"
                tool_trace.append(
                    {
                        "iteration": iteration,
                        "type": "mode_switch",
                        "summary": f"native tools unavailable, switching to ReAct: {exc}",
                    }
                )
                turn = chat_completion_turn(
                    model,
                    messages,
                    tools=None,
                    temperature=0.2,
                    max_tokens=4096,
                    timeout=600,
                    retries=1,
                )
            else:
                raise

        tool_calls = _normalize_tool_calls(turn.get("tool_calls") or [])
        content = (turn.get("content") or "").strip()

        if tool_calls and not native_disabled:
            mode = "native"
            assistant_msg = turn.get("message") or {
                "role": "assistant",
                "content": content or None,
                "tool_calls": turn.get("tool_calls"),
            }
            if "role" not in assistant_msg:
                assistant_msg = {"role": "assistant", **assistant_msg}
            messages.append(assistant_msg)

            for call in tool_calls:
                result = execute_tool(call["name"], call["args"])
                summary = tool_result_summary(result)
                entry = {
                    "iteration": iteration,
                    "type": "tool_call",
                    "mode": "native",
                    "name": call["name"],
                    "args": call["args"],
                    "result_summary": summary,
                    "ok": result.get("ok", "error" not in result),
                }
                tool_trace.append(entry)
                logger.info(
                    "tool_call native %s args=%s summary=%s",
                    call["name"],
                    json.dumps(call["args"], ensure_ascii=False)[:500],
                    summary,
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "name": call["name"],
                        "content": json.dumps(result, ensure_ascii=False)[:12000],
                    }
                )
            continue

        # No native tool_calls → ReAct JSON or plain final text
        if content:
            try:
                react = _parse_react(content)
            except LLMError as parse_exc:
                if not react_retry_used:
                    react_retry_used = True
                    messages.append({"role": "assistant", "content": content})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Malformed output. Reply with ONLY one JSON object: "
                                '{"action":"name","args":{...}} or {"final":"..."}. '
                                f"Parse error: {parse_exc}"
                            ),
                        }
                    )
                    tool_trace.append(
                        {
                            "iteration": iteration,
                            "type": "parse_retry",
                            "summary": f"malformed ReAct JSON, one retry: {parse_exc}",
                        }
                    )
                    continue
                # After retry exhausted: treat as final plain text if it looks like an answer
                tool_trace.append(
                    {
                        "iteration": iteration,
                        "type": "parse_fallback",
                        "summary": f"using content as final after malformed ReAct: {parse_exc}",
                        "content_head": content[:300],
                    }
                )
                if len(content) > 20:
                    final_text = content
                    break
                raise LLMError(f"Agent produced malformed ReAct JSON: {parse_exc}") from parse_exc

            if react["kind"] == "final":
                final_text = react["final"]
                messages.append({"role": "assistant", "content": content})
                break

            # action
            mode = "react"
            name = react["action"]
            args = react["args"]
            result = execute_tool(name, args)
            summary = tool_result_summary(result)
            tool_trace.append(
                {
                    "iteration": iteration,
                    "type": "tool_call",
                    "mode": "react",
                    "name": name,
                    "args": args,
                    "result_summary": summary,
                    "ok": result.get("ok", "error" not in result),
                }
            )
            logger.info(
                "tool_call react %s args=%s summary=%s",
                name,
                json.dumps(args, ensure_ascii=False)[:500],
                summary,
            )
            messages.append({"role": "assistant", "content": content})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Tool result for "
                        f"{name}:\n{json.dumps(result, ensure_ascii=False)[:12000]}\n\n"
                        "Continue. Reply with ONLY {\"action\":...} or {\"final\":...}."
                    ),
                }
            )
            continue

        raise LLMError("Agent turn returned neither tool_calls nor content")

    else:
        final_text = (
            final_text
            or f"Stopped after {MAX_ITERATIONS} tool iterations without a final answer."
        )

    return {
        "ok": True,
        "event": event,
        "model": model,
        "mode": mode,
        "answer": final_text,
        "summary": final_text,
        "tool_trace": tool_trace,
        "iterations": len([t for t in tool_trace if t.get("type") == "tool_call"]),
    }
