"""Flask knowledge-base chat app backed by hiperc2 + LLM wiki agent."""

from __future__ import annotations

import json
import os
import queue
import threading
from typing import Any

from flask import Flask, Response, jsonify, render_template, request, stream_with_context

import agent
import llm_client
import wiki_engine
import wiki_state

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20 MB


def _classic_mode() -> bool:
    return os.environ.get("WIKI_CLASSIC_MODE", "").strip() in {"1", "true", "yes", "on"}


def _wants_stream() -> bool:
    accept = (request.headers.get("Accept") or "").lower()
    if "text/event-stream" in accept:
        return True
    if request.args.get("stream") in {"1", "true", "yes"}:
        return True
    if request.is_json:
        payload = request.get_json(silent=True) or {}
        return bool(payload.get("stream"))
    return (request.form.get("stream") or "").strip() in {"1", "true", "yes"}


def _tool_mode_from_request(payload: dict[str, Any] | None = None) -> str:
    """UI/API tool mode: auto | native | react."""
    mode = ""
    if payload is not None:
        mode = str(payload.get("tool_mode") or "")
    elif request.is_json:
        body = request.get_json(silent=True) or {}
        mode = str(body.get("tool_mode") or "")
    if not mode:
        mode = str(request.form.get("tool_mode") or request.args.get("tool_mode") or "")
    mode = mode.strip().lower()
    if mode not in {"auto", "native", "react"}:
        return "auto"
    return mode


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _run_agent_streaming(
    event: str,
    model: str,
    payload: dict[str, Any],
    *,
    after_ingest: bool = False,
    tool_mode: str = "auto",
) -> Response:
    q: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()

    def on_event(entry: dict[str, Any]) -> None:
        q.put(("tool", entry))

    def worker() -> None:
        try:
            result = agent.run(
                event, model, payload, tool_mode=tool_mode, on_event=on_event
            )
            maintain_result = None
            state_info = None
            if after_ingest and event == "ingest":
                state_info = wiki_state.record_ingest_success()
                q.put(("state", state_info))
                if state_info.get("run_maintain"):
                    q.put(
                        (
                            "maintain_start",
                            {
                                "summary": (
                                    f"Auto-maintain after ingest "
                                    f"#{state_info['ingest_count']}"
                                )
                            },
                        )
                    )
                    maintain_result = agent.run(
                        "maintain",
                        model,
                        {},
                        tool_mode=tool_mode,
                        on_event=on_event,
                    )
            q.put(
                (
                    "final",
                    {
                        "ok": True,
                        "event": event,
                        "answer": result.get("answer"),
                        "summary": result.get("summary") or result.get("answer"),
                        "tool_trace": result.get("tool_trace") or [],
                        "mode": result.get("mode"),
                        "tool_mode": result.get("tool_mode") or tool_mode,
                        "iterations": result.get("iterations"),
                        "hermes_xml_count": result.get("hermes_xml_count"),
                        "status": wiki_engine.status(),
                        "state": state_info,
                        "maintain": (
                            {
                                "summary": maintain_result.get("summary"),
                                "tool_trace": maintain_result.get("tool_trace"),
                            }
                            if maintain_result
                            else None
                        ),
                    },
                )
            )
        except Exception as exc:  # noqa: BLE001
            q.put(("error", {"error": str(exc)}))
        finally:
            q.put(None)

    threading.Thread(target=worker, daemon=True).start()

    @stream_with_context
    def generate():
        yield _sse("status", {"summary": f"agent {event} started", "model": model})
        while True:
            item = q.get()
            if item is None:
                break
            kind, data = item
            yield _sse(kind, data)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/models")
def api_models():
    try:
        payload = llm_client.list_models_with_hints()
        return jsonify(payload)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Could not list models: {exc}"}), 502


@app.get("/api/wiki/status")
def api_wiki_status():
    status = wiki_engine.status()
    status["state"] = wiki_state.load_state()
    return jsonify(status)


@app.post("/api/wiki/create")
def api_wiki_create():
    try:
        if wiki_engine.wiki_exists():
            return jsonify(
                {
                    "ok": True,
                    "message": "Wiki already exists",
                    "status": wiki_engine.status(),
                }
            )
        result = wiki_engine.create_wiki()
        return jsonify(result)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Create wiki failed: {exc}"}), 500


@app.post("/api/wiki/clean")
def api_wiki_clean():
    try:
        wiki_engine.reset_wiki()
        return jsonify(
            {
                "ok": True,
                "message": "Knowledge base cleared. Click Create Wiki to start again.",
                "status": wiki_engine.status(),
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Clean failed: {exc}"}), 500


@app.get("/api/wiki/sources")
def api_wiki_sources():
    if not wiki_engine.wiki_exists():
        return jsonify({"sources": []})
    return jsonify({"sources": wiki_engine.list_sources()})


@app.get("/api/wiki/pages")
def api_wiki_pages():
    if not wiki_engine.wiki_exists():
        return jsonify({"pages": []})
    return jsonify({"pages": wiki_engine.list_pages()})


@app.get("/api/wiki/page")
def api_wiki_page():
    rel = (request.args.get("path") or "").strip()
    if not rel:
        return jsonify({"error": "path is required"}), 400
    try:
        return jsonify(wiki_engine.read_page(rel))
    except FileNotFoundError:
        return jsonify({"error": "Page not found"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/wiki/ingest")
def api_wiki_ingest():
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"error": "Attach a .txt, .md, or .pdf file."}), 400
    model = (request.form.get("model") or "").strip()
    try:
        if _classic_mode():
            result = wiki_engine.ingest_fast(file.filename, file.read())
            return jsonify(result)

        if not model:
            return jsonify({"error": "Select a model first for agent ingest."}), 400

        saved = wiki_engine.save_raw_upload(file.filename, file.read())
        payload = {"raw_path": saved["path"], "sources": [saved["path"]]}
        tool_mode = _tool_mode_from_request()
        if _wants_stream():
            return _run_agent_streaming(
                "ingest", model, payload, after_ingest=True, tool_mode=tool_mode
            )

        agent_result = agent.run("ingest", model, payload, tool_mode=tool_mode)
        state_info = wiki_state.record_ingest_success()
        maintain_result = None
        if state_info.get("run_maintain"):
            maintain_result = agent.run(
                "maintain", model, {}, tool_mode=tool_mode
            )
        return jsonify(
            {
                "ok": True,
                "saved": saved,
                "summary": agent_result.get("summary") or agent_result.get("answer"),
                "answer": agent_result.get("answer"),
                "tool_trace": agent_result.get("tool_trace") or [],
                "mode": agent_result.get("mode"),
                "tool_mode": agent_result.get("tool_mode") or tool_mode,
                "iterations": agent_result.get("iterations"),
                "status": wiki_engine.status(),
                "state": state_info,
                "maintain": (
                    {
                        "summary": maintain_result.get("summary"),
                        "tool_trace": maintain_result.get("tool_trace"),
                    }
                    if maintain_result
                    else None
                ),
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Ingest failed: {exc}"}), 500


@app.post("/api/wiki/compile")
def api_wiki_compile():
    payload = request.get_json(silent=True) or {}
    model = (payload.get("model") or "").strip() or None
    try:
        if _classic_mode():
            result = wiki_engine.compile_pending(model)
            return jsonify(result)

        if not model:
            return jsonify({"error": "Select a model first for agent compile/ingest."}), 400

        pending = wiki_engine.list_pending_sources()
        sources: list[str] = []
        if pending:
            for item in pending:
                raw_name = item.get("raw") or ""
                if raw_name:
                    sources.append(f"raw/{raw_name}")
        else:
            for src in wiki_engine.list_sources():
                sources.append(f"raw/{src['name']}")

        if not sources:
            return jsonify(
                {
                    "ok": True,
                    "summary": "No raw sources to ingest.",
                    "tool_trace": [],
                    "status": wiki_engine.status(),
                }
            )

        agent_payload = {"sources": sources}
        tool_mode = _tool_mode_from_request(payload)
        if _wants_stream():
            return _run_agent_streaming(
                "ingest",
                model,
                agent_payload,
                after_ingest=True,
                tool_mode=tool_mode,
            )

        agent_result = agent.run(
            "ingest", model, agent_payload, tool_mode=tool_mode
        )
        state_info = wiki_state.record_ingest_success()
        maintain_result = None
        if state_info.get("run_maintain"):
            maintain_result = agent.run(
                "maintain", model, {}, tool_mode=tool_mode
            )
        return jsonify(
            {
                "ok": True,
                "summary": agent_result.get("summary") or agent_result.get("answer"),
                "answer": agent_result.get("answer"),
                "tool_trace": agent_result.get("tool_trace") or [],
                "mode": agent_result.get("mode"),
                "tool_mode": agent_result.get("tool_mode") or tool_mode,
                "iterations": agent_result.get("iterations"),
                "status": wiki_engine.status(),
                "state": state_info,
                "maintain": (
                    {
                        "summary": maintain_result.get("summary"),
                        "tool_trace": maintain_result.get("tool_trace"),
                    }
                    if maintain_result
                    else None
                ),
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Compile failed: {exc}"}), 500


@app.post("/api/wiki/lint")
def api_wiki_lint():
    payload = request.get_json(silent=True) or {}
    model = (payload.get("model") or "").strip()
    if not model:
        return jsonify({"error": "Select a model first."}), 400
    try:
        if _classic_mode():
            result = wiki_engine.lint(model)
            return jsonify(result)

        tool_mode = _tool_mode_from_request(payload)
        if _wants_stream():
            return _run_agent_streaming(
                "maintain", model, {}, tool_mode=tool_mode
            )

        agent_result = agent.run("maintain", model, {}, tool_mode=tool_mode)
        return jsonify(
            {
                "ok": True,
                "report": agent_result.get("answer"),
                "summary": agent_result.get("summary") or agent_result.get("answer"),
                "tool_trace": agent_result.get("tool_trace") or [],
                "mode": agent_result.get("mode"),
                "tool_mode": agent_result.get("tool_mode") or tool_mode,
                "iterations": agent_result.get("iterations"),
                "status": wiki_engine.status(),
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Lint/maintain failed: {exc}"}), 500


@app.post("/api/chat")
def api_chat():
    payload = request.get_json(silent=True) or {}
    model = (payload.get("model") or "").strip()
    question = (payload.get("question") or "").strip()
    history = payload.get("history") or []
    if not model:
        return jsonify({"error": "Select a model first."}), 400
    if not question:
        return jsonify({"error": "Enter a question."}), 400
    try:
        if _classic_mode():
            result = wiki_engine.query(model, question, history)
            return jsonify(result)

        agent_payload = {"question": question, "history": history}
        tool_mode = _tool_mode_from_request(payload)
        if _wants_stream():
            return _run_agent_streaming(
                "ask", model, agent_payload, tool_mode=tool_mode
            )

        agent_result = agent.run(
            "ask", model, agent_payload, tool_mode=tool_mode
        )
        return jsonify(
            {
                "ok": True,
                "answer": agent_result.get("answer"),
                "summary": agent_result.get("summary"),
                "tool_trace": agent_result.get("tool_trace") or [],
                "mode": agent_result.get("mode"),
                "tool_mode": agent_result.get("tool_mode") or tool_mode,
                "iterations": agent_result.get("iterations"),
                "knowledge_gap": False,
                "citations": [],
                "status": wiki_engine.status(),
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Chat failed: {exc}"}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5005, debug=True)
