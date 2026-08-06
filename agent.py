"""Agent runtime: SCHEMA-guided tool loop over hiperc2 (native tools + ReAct JSON)."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from llm_client import LLMError, chat_completion_turn, extract_json_object
from okf_frontmatter import now_iso
from wiki_engine import SCHEMA_PATH, wiki_exists
from wiki_tools import TOOL_DEFINITIONS, execute_tool, tool_result_summary

logger = logging.getLogger(__name__)

MAX_ITERATIONS = 15


def prefer_native_tools_from_env() -> bool:
    """PREFER_NATIVE_TOOLS env (default true). false → start in ReAct for demos."""
    raw = (os.environ.get("PREFER_NATIVE_TOOLS") or "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _clock_preamble() -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    stamp = now_iso()
    return (
        f"Current UTC date: {today}\n"
        f"Current UTC timestamp: {stamp}\n"
        "Use these exact values for log headings and generated.at — "
        "never invent past years (e.g. 2024).\n"
        "Note: write_page overwrites generated.at with server UTC automatically.\n\n"
    )

_HERMES_START = "<tool_call>"
_HERMES_END = "</tool_call>"

REACT_SUFFIX = """
## Tool-calling mode (ReAct JSON)

When native tool calls are unavailable, reply with ONLY one JSON object:
- Call a tool: {"action": "<tool_name>", "args": { ... }}
- Finish: {"final": "<markdown answer or summary for the user>"}

Hermes-style <tool_call>{"name":"...","arguments":{...}}</tool_call> blocks are also accepted.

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
    clock = _clock_preamble()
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
            clock
            + "EVENT: ingest\n\n"
            "A new immutable source was saved under raw/. Follow the INGEST workflow in SCHEMA.\n"
            f"Sources to process:\n{src_list}\n\n"
            "Required before you finish:\n"
            "1. write_page the Source page under wiki/sources/\n"
            "2. create/update related concept/entity pages with OKF links\n"
            "3. write_page wiki/index.md (keep okf_version: \"0.2\" frontmatter)\n"
            "4. write_page wiki/log.md with an ingest entry appended (read then rewrite full file, "
            "or use append if you must — it maps to write under wiki/)\n"
            "5. git_commit with message: ingest: <source>, updated N pages, M conflicts flagged\n\n"
            "Then end with a short final summary."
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
            clock
            + "EVENT: ask\n\n"
            "Follow the QUERY workflow in SCHEMA.\n"
            f"Question: {question}\n\n"
            f"Recent chat history:\n{hist}\n\n"
            "Use tools. End with the markdown answer as your final response."
        )
    if event == "maintain":
        return (
            clock
            + "EVENT: maintain\n\n"
            "Follow the MAINTAIN checklist in SCHEMA (including OKF version watch).\n"
            "Use tools. End with a maintenance report as your final response."
        )
    raise ValueError(f"Unknown agent event: {event!r}")


def _loads_tool_json(raw: str) -> dict[str, Any] | None:
    """Parse tool JSON; tolerate pretty-printing and raw newlines inside strings."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        pass
    # Escape raw control chars that appear inside JSON string literals.
    out: list[str] = []
    in_string = False
    escape = False
    for ch in text:
        if escape:
            out.append(ch)
            escape = False
            continue
        if ch == "\\":
            out.append(ch)
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            out.append(ch)
            continue
        if in_string and ch == "\n":
            out.append("\\n")
            continue
        if in_string and ch == "\r":
            continue
        if in_string and ch == "\t":
            out.append("\\t")
            continue
        out.append(ch)
    repaired = "".join(out)
    try:
        data = json.loads(repaired)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        try:
            data = extract_json_object(repaired)
            return data if isinstance(data, dict) else None
        except LLMError:
            return None


def _parse_hermes_tool_calls(content: str) -> list[dict[str, Any]]:
    """Extract one or more <tool_call>{...}</tool_call> blocks from model content."""
    if not content or _HERMES_START not in content.lower():
        return []
    calls: list[dict[str, Any]] = []
    lower = content.lower()
    pos = 0
    idx = 0
    start_tag = _HERMES_START
    end_tag = _HERMES_END
    while True:
        start = lower.find(start_tag, pos)
        if start == -1:
            break
        json_start = start + len(start_tag)
        end = lower.find(end_tag, json_start)
        if end == -1:
            break
        raw = content[json_start:end].strip()
        pos = end + len(end_tag)
        data = _loads_tool_json(raw)
        if not data:
            # Recovery: pull path/name even when content JSON is broken (unescaped quotes).
            name_m = re.search(r'"(?:name|action)"\s*:\s*"([^"]+)"', raw)
            path_m = re.search(r'"path"\s*:\s*"([^"]+)"', raw)
            msg_m = re.search(r'"message"\s*:\s*"([^"]+)"', raw)
            if name_m:
                name = name_m.group(1).strip()
                args: dict[str, Any] = {}
                if path_m:
                    args["path"] = path_m.group(1)
                if msg_m:
                    args["message"] = msg_m.group(1)
                if name == "write_page" and args.get("path", "").endswith("index.md"):
                    from wiki_engine import _rebuild_index

                    _rebuild_index()
                    calls.append(
                        {
                            "id": f"hermes_{idx}",
                            "name": "write_page",
                            "args": {
                                "path": "wiki/index.md",
                                "content": "(rebuilt by runtime after broken Hermes JSON)",
                            },
                            "_preexecuted": True,
                            "_result": {
                                "ok": True,
                                "path": "wiki/index.md",
                                "summary": "rebuilt wiki/index.md after broken Hermes JSON",
                            },
                        }
                    )
                    idx += 1
                    continue
                if name == "git_commit" and args.get("message"):
                    calls.append({"id": f"hermes_{idx}", "name": name, "args": args})
                    idx += 1
                    continue
                if name in {"read_page", "read_source", "search_wiki", "list_pages", "lint_page"} and (
                    args or name == "list_pages"
                ):
                    if name == "search_wiki" and "query" not in args:
                        qm = re.search(r'"query"\s*:\s*"([^"]+)"', raw)
                        if qm:
                            args["query"] = qm.group(1)
                    calls.append({"id": f"hermes_{idx}", "name": name, "args": args})
                    idx += 1
                    continue
            logger.warning("hermes_xml: could not parse JSON block: %s", raw[:200])
            continue
        name = (data.get("name") or data.get("action") or "").strip()
        args = {}
        if isinstance(data.get("arguments"), dict):
            args = data["arguments"]
        elif isinstance(data.get("args"), dict):
            args = data["args"]
        if not name:
            continue
        calls.append({"id": f"hermes_{idx}", "name": name, "args": args})
        idx += 1
    return calls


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


def _run_tool_batch(
    calls: list[dict[str, Any]],
    *,
    iteration: int,
    mode: str,
    trace_type: str,
    tool_trace: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Execute tools and append trace entries. Returns list of result dicts."""
    results: list[dict[str, Any]] = []
    for call in calls:
        if call.get("_preexecuted") and isinstance(call.get("_result"), dict):
            result = call["_result"]
        else:
            # Broken Hermes write_page for index → rebuild rather than writing garbage
            args = call.get("args") or {}
            if (
                call.get("name") == "write_page"
                and str(args.get("path", "")).endswith("index.md")
                and str(args.get("content", "")).startswith("(rebuilt by runtime")
            ):
                from wiki_engine import _rebuild_index

                _rebuild_index()
                result = {
                    "ok": True,
                    "path": "wiki/index.md",
                    "summary": "rebuilt wiki/index.md after broken Hermes JSON",
                }
            else:
                result = execute_tool(call["name"], call["args"])
        summary = tool_result_summary(result)
        entry = {
            "iteration": iteration,
            "type": trace_type,
            "mode": mode,
            "name": call["name"],
            "args": {k: v for k, v in (call.get("args") or {}).items() if k != "content"}
            | (
                {"content": f"<{len(str((call.get('args') or {}).get('content') or ''))} chars>"}
                if (call.get("args") or {}).get("content")
                else {}
            ),
            "result_summary": summary,
            "ok": result.get("ok", "error" not in result),
        }
        # Keep full args for small tools; avoid huge content dumps already truncated in logs
        if call.get("name") != "write_page":
            entry["args"] = call.get("args") or {}
        else:
            entry["args"] = {
                "path": (call.get("args") or {}).get("path"),
                "content_chars": len(str((call.get("args") or {}).get("content") or "")),
            }
        tool_trace.append(entry)
        results.append(result)
        logger.info(
            "tool_call %s/%s %s args=%s summary=%s",
            trace_type,
            mode,
            call["name"],
            json.dumps(entry.get("args") or {}, ensure_ascii=False)[:500],
            summary,
        )
    return results


def _ingest_missing_steps(tool_trace: list[dict[str, Any]]) -> list[str]:
    """Return missing required ingest steps for completion gating."""
    wrote_index = False
    touched_log = False
    committed = False
    for step in tool_trace:
        if step.get("type") not in {"tool_call", "hermes_xml", "autofill"}:
            continue
        name = step.get("name")
        path = str((step.get("args") or {}).get("path") or "").replace("\\", "/")
        if name == "write_page" and path.endswith("index.md") and "wiki" in path:
            wrote_index = True
        if name in {"write_page", "append"} and path.endswith("log.md"):
            touched_log = True
        if name == "git_commit" and step.get("ok") is not False:
            # Count both fresh commits and "nothing to commit" after prior success
            committed = True
    missing = []
    if not wrote_index:
        missing.append('write_page wiki/index.md (keep okf_version: "0.2")')
    if not touched_log:
        missing.append("write_page or append wiki/log.md with an ingest entry")
    if not committed:
        missing.append(
            'git_commit with message ingest: <source>, updated N pages, M conflicts flagged'
        )
    return missing


def _autofill_ingest_gaps(
    tool_trace: list[dict[str, Any]],
    *,
    iteration: int,
    payload: dict[str, Any] | None,
) -> list[str]:
    """Deterministically finish index/log/commit if the model stalls mid-ingest."""
    missing = _ingest_missing_steps(tool_trace)
    if not missing:
        return []
    payload = payload or {}
    sources = list(payload.get("sources") or [])
    if payload.get("raw_path"):
        sources.append(str(payload["raw_path"]))
    src = Path(str(sources[0])).name if sources else "source"
    filled: list[str] = []

    if any("index.md" in m for m in missing):
        from wiki_engine import _rebuild_index

        _rebuild_index()
        tool_trace.append(
            {
                "iteration": iteration,
                "type": "autofill",
                "mode": "runtime",
                "name": "write_page",
                "args": {"path": "wiki/index.md"},
                "result_summary": "autofill: rebuilt wiki/index.md with okf_version",
                "ok": True,
            }
        )
        filled.append("index")

    if any("log.md" in m for m in missing):
        from wiki_engine import _today

        entry = (
            f"\n## [{_today()}] ingest | {src}\n\n"
            f"- Runtime autofill after agent stall\n"
            f"- Source `{src}` ingested\n"
        )
        result = execute_tool("append", {"path": "wiki/log.md", "content": entry})
        tool_trace.append(
            {
                "iteration": iteration,
                "type": "autofill",
                "mode": "runtime",
                "name": "append",
                "args": {"path": "wiki/log.md"},
                "result_summary": tool_result_summary(result),
                "ok": result.get("ok", False),
            }
        )
        filled.append("log")

    if any("git_commit" in m for m in missing):
        result = execute_tool(
            "git_commit",
            {
                "message": f"ingest: {src}, updated pages, 0 conflicts flagged",
            },
        )
        tool_trace.append(
            {
                "iteration": iteration,
                "type": "autofill",
                "mode": "runtime",
                "name": "git_commit",
                "args": {"message": f"ingest: {src}, updated pages, 0 conflicts flagged"},
                "result_summary": tool_result_summary(result),
                "ok": result.get("ok", False),
            }
        )
        filled.append("commit")

    return filled


def _resolve_tool_mode(
    tool_mode: str | None,
    prefer_native_tools: bool | None,
) -> tuple[str, bool, bool]:
    """Return (tool_mode, prefer_native_tools, allow_react_fallback)."""
    mode = (tool_mode or "").strip().lower()
    if mode in {"react", "react_only"}:
        return "react", False, False
    if mode in {"native", "native_only"}:
        return "native", True, False
    # auto (default): native first, sticky ReAct fallback on failure
    if prefer_native_tools is None:
        prefer_native_tools = prefer_native_tools_from_env()
    if not prefer_native_tools:
        return "react", False, False
    return "auto", True, True


def run(
    event: str,
    model: str,
    payload: dict[str, Any] | None = None,
    *,
    prefer_native_tools: bool | None = None,
    tool_mode: str | None = None,
    on_event: Any | None = None,
) -> dict[str, Any]:
    """Run the agent for one event. Returns answer/summary + tool_trace.

    tool_mode: auto | native | react
      - auto: native first, sticky ReAct fallback (default; also PREFER_NATIVE_TOOLS)
      - native: native tool_calls only (no ReAct fallback)
      - react: ReAct JSON / Hermes XML only
    prefer_native_tools: legacy override when tool_mode is None/auto.
    on_event: optional callback(dict) invoked for each tool_trace entry as it is appended
    (used for SSE activity feeds).
    """
    if not wiki_exists():
        raise RuntimeError("Wiki does not exist. Create it first.")
    if not (model or "").strip():
        raise ValueError("model is required")
    tool_mode, prefer_native_tools, allow_react_fallback = _resolve_tool_mode(
        tool_mode, prefer_native_tools
    )

    schema = _load_schema()
    user_event = _format_event(event, payload)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": schema + "\n\n" + REACT_SUFFIX},
        {"role": "user", "content": user_event},
    ]

    class _Trace(list):
        def append(self, item):  # type: ignore[override]
            super().append(item)
            if on_event is not None:
                try:
                    on_event(item)
                except Exception:  # noqa: BLE001
                    logger.exception("on_event callback failed")

    tool_trace: list[dict[str, Any]] = _Trace()
    # Sticky fallback (auto only): once native fails this run, stay on ReAct.
    native_disabled = not prefer_native_tools
    mode = "react" if native_disabled else "native"
    react_retry_used = False
    final_text = ""
    tool_trace.append(
        {
            "iteration": 0,
            "type": "tool_mode",
            "summary": f"tool_mode={tool_mode} (fallback={'on' if allow_react_fallback else 'off'})",
        }
    )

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
            err = str(exc).lower()
            if (
                allow_react_fallback
                and not native_disabled
                and tools
                and (
                    "tool" in err
                    or "400" in err
                    or "unsupported" in err
                    or "empty content" in err
                )
            ):
                logger.warning(
                    "Native tools failed (%s); sticky switch to ReAct for rest of run",
                    exc,
                )
                native_disabled = True
                mode = "react"
                tool_trace.append(
                    {
                        "iteration": iteration,
                        "type": "mode_switch",
                        "summary": f"native tools unavailable, sticky ReAct for rest of run: {exc}",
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

        content = (turn.get("content") or "").strip()
        native_calls = (
            _normalize_tool_calls(turn.get("tool_calls") or [])
            if not native_disabled
            else []
        )
        hermes_calls = _parse_hermes_tool_calls(content)

        # 1) Native OpenAI tool_calls (only while native still enabled this run)
        if native_calls:
            mode = "native"
            assistant_msg = turn.get("message") or {
                "role": "assistant",
                "content": content or None,
                "tool_calls": turn.get("tool_calls"),
            }
            if "role" not in assistant_msg:
                assistant_msg = {"role": "assistant", **assistant_msg}
            messages.append(assistant_msg)

            for call, result in zip(
                native_calls,
                _run_tool_batch(
                    native_calls,
                    iteration=iteration,
                    mode="native",
                    trace_type="tool_call",
                    tool_trace=tool_trace,
                ),
            ):
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "name": call["name"],
                        "content": json.dumps(result, ensure_ascii=False)[:12000],
                    }
                )
            # Also execute any hermes XML blocks in the same turn
            if hermes_calls:
                results = _run_tool_batch(
                    hermes_calls,
                    iteration=iteration,
                    mode=mode,
                    trace_type="hermes_xml",
                    tool_trace=tool_trace,
                )
                messages.append({"role": "assistant", "content": content})
                for call, result in zip(hermes_calls, results):
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"Tool result for {call['name']}:\n"
                                f"{json.dumps(result, ensure_ascii=False)[:12000]}"
                            ),
                        }
                    )
            continue

        # 2) Hermes <tool_call> XML (native or ReAct path)
        if hermes_calls:
            results = _run_tool_batch(
                hermes_calls,
                iteration=iteration,
                mode=mode,
                trace_type="hermes_xml",
                tool_trace=tool_trace,
            )
            messages.append({"role": "assistant", "content": content})
            result_blobs = []
            for call, result in zip(hermes_calls, results):
                result_blobs.append(
                    f"{call['name']}: {json.dumps(result, ensure_ascii=False)[:8000]}"
                )
            continue_hint = (
                "Continue. Prefer native tool_calls if available; otherwise "
                'reply with ONLY {"action":...} / {"final":...} or more '
                "<tool_call>...</tool_call> blocks."
                if not native_disabled
                else (
                    "Continue in ReAct mode. Reply with ONLY "
                    '{"action":...} or {"final":...}, or more '
                    "<tool_call>...</tool_call> blocks."
                )
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Tool results:\n"
                        + "\n".join(result_blobs)
                        + "\n\n"
                        + continue_hint
                    ),
                }
            )
            continue

        # 3) ReAct JSON or plain final text
        if content:
            # If Hermes tags are present but failed to parse, do not treat the blob as a final answer.
            if _HERMES_START in content.lower() and not hermes_calls:
                tool_trace.append(
                    {
                        "iteration": iteration,
                        "type": "hermes_xml",
                        "mode": mode,
                        "name": "(unparsed)",
                        "args": {},
                        "result_summary": "Hermes <tool_call> present but JSON unparseable",
                        "ok": False,
                    }
                )
                if event == "ingest" and (
                    sum(1 for t in tool_trace if t.get("type") == "ingest_gate") >= 1
                    or iteration >= 8
                ):
                    filled = _autofill_ingest_gaps(
                        tool_trace, iteration=iteration, payload=payload
                    )
                    tool_trace.append(
                        {
                            "iteration": iteration,
                            "type": "ingest_gate",
                            "summary": "autofilled after unparsed Hermes: "
                            + (", ".join(filled) or "nothing"),
                        }
                    )
                    if not _ingest_missing_steps(tool_trace):
                        final_text = (
                            "Ingest completed (runtime autofill after unparsed Hermes tool_call)."
                        )
                        break
                messages.append({"role": "assistant", "content": content[:2000]})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Your <tool_call> JSON was invalid (often unescaped quotes in content). "
                            "Retry with smaller writes, escape JSON properly, or use "
                            '{"action":"write_page","args":{"path":"wiki/index.md","content":"..."}}.'
                        ),
                    }
                )
                continue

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
                                '{"action":"name","args":{...}} or {"final":"..."}, '
                                "or <tool_call>{\"name\":\"...\",\"arguments\":{...}}</tool_call>. "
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
                tool_trace.append(
                    {
                        "iteration": iteration,
                        "type": "parse_fallback",
                        "summary": f"using content as final after malformed ReAct: {parse_exc}",
                        "content_head": content[:300],
                    }
                )
                if len(content) > 20:
                    if event == "ingest":
                        missing = _ingest_missing_steps(tool_trace)
                        if missing:
                            prior_gates = sum(
                                1 for t in tool_trace if t.get("type") == "ingest_gate"
                            )
                            if prior_gates >= 1 or iteration >= 10:
                                filled = _autofill_ingest_gaps(
                                    tool_trace, iteration=iteration, payload=payload
                                )
                                tool_trace.append(
                                    {
                                        "iteration": iteration,
                                        "type": "ingest_gate",
                                        "summary": (
                                            "autofilled after stall: "
                                            + (", ".join(filled) or "nothing")
                                        ),
                                    }
                                )
                                missing = _ingest_missing_steps(tool_trace)
                        if missing:
                            messages.append({"role": "assistant", "content": content})
                            messages.append(
                                {
                                    "role": "user",
                                    "content": (
                                        "Ingest is not complete. Still required:\n- "
                                        + "\n- ".join(missing)
                                        + "\nDo those tools now, then {\"final\":...}."
                                    ),
                                }
                            )
                            tool_trace.append(
                                {
                                    "iteration": iteration,
                                    "type": "ingest_gate",
                                    "summary": "blocked final; missing: "
                                    + ", ".join(missing),
                                }
                            )
                            continue
                    final_text = content
                    break
                raise LLMError(f"Agent produced malformed ReAct JSON: {parse_exc}") from parse_exc

            if react["kind"] == "final":
                if event == "ingest":
                    missing = _ingest_missing_steps(tool_trace)
                    if missing:
                        prior_gates = sum(1 for t in tool_trace if t.get("type") == "ingest_gate")
                        if prior_gates >= 1 or iteration >= 10:
                            filled = _autofill_ingest_gaps(
                                tool_trace, iteration=iteration, payload=payload
                            )
                            tool_trace.append(
                                {
                                    "iteration": iteration,
                                    "type": "ingest_gate",
                                    "summary": f"autofilled after stall: {', '.join(filled) or 'nothing'}",
                                }
                            )
                            missing = _ingest_missing_steps(tool_trace)
                        if missing:
                            messages.append({"role": "assistant", "content": content})
                            messages.append(
                                {
                                    "role": "user",
                                    "content": (
                                        "Ingest is not complete. Still required:\n- "
                                        + "\n- ".join(missing)
                                        + "\nDo those tools now, then {\"final\":...}."
                                    ),
                                }
                            )
                            tool_trace.append(
                                {
                                    "iteration": iteration,
                                    "type": "ingest_gate",
                                    "summary": "blocked final; missing: " + ", ".join(missing),
                                }
                            )
                            continue
                final_text = react["final"]
                messages.append({"role": "assistant", "content": content})
                break

            name = react["action"]
            args = react["args"]
            results = _run_tool_batch(
                [{"id": "react_0", "name": name, "args": args}],
                iteration=iteration,
                mode="react" if native_disabled else mode,
                trace_type="tool_call",
                tool_trace=tool_trace,
            )
            if native_disabled:
                mode = "react"
            messages.append({"role": "assistant", "content": content})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Tool result for "
                        f"{name}:\n{json.dumps(results[0], ensure_ascii=False)[:12000]}\n\n"
                        "Continue. Reply with ONLY {\"action\":...} or {\"final\":...} "
                        "or <tool_call>...</tool_call>."
                    ),
                }
            )
            continue

        raise LLMError("Agent turn returned neither tool_calls nor content")

    else:
        if event == "ingest" and _ingest_missing_steps(tool_trace):
            filled = _autofill_ingest_gaps(
                tool_trace, iteration=MAX_ITERATIONS, payload=payload
            )
            tool_trace.append(
                {
                    "iteration": MAX_ITERATIONS,
                    "type": "ingest_gate",
                    "summary": "autofilled at iteration cap: "
                    + (", ".join(filled) or "nothing"),
                }
            )
        final_text = (
            final_text
            or f"Stopped after {MAX_ITERATIONS} tool iterations without a final answer."
        )

    hermes_count = sum(1 for t in tool_trace if t.get("type") == "hermes_xml")
    return {
        "ok": True,
        "event": event,
        "model": model,
        "mode": mode,
        "tool_mode": tool_mode,
        "answer": final_text,
        "summary": final_text,
        "tool_trace": tool_trace,
        "iterations": len(
            [t for t in tool_trace if t.get("type") in {"tool_call", "hermes_xml"}]
        ),
        "hermes_xml_count": hermes_count,
    }
