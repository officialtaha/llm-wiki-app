"""Flask knowledge-base chat app backed by hiperc2 + LLM wiki agent."""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

import agent
import llm_client
import wiki_engine

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20 MB


def _classic_mode() -> bool:
    return os.environ.get("WIKI_CLASSIC_MODE", "").strip() in {"1", "true", "yes", "on"}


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
    return jsonify(wiki_engine.status())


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
        agent_result = agent.run(
            "ingest",
            model,
            {"raw_path": saved["path"], "sources": [saved["path"]]},
        )
        return jsonify(
            {
                "ok": True,
                "saved": saved,
                "summary": agent_result.get("summary") or agent_result.get("answer"),
                "answer": agent_result.get("answer"),
                "tool_trace": agent_result.get("tool_trace") or [],
                "mode": agent_result.get("mode"),
                "iterations": agent_result.get("iterations"),
                "status": wiki_engine.status(),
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

        agent_result = agent.run("ingest", model, {"sources": sources})
        return jsonify(
            {
                "ok": True,
                "summary": agent_result.get("summary") or agent_result.get("answer"),
                "answer": agent_result.get("answer"),
                "tool_trace": agent_result.get("tool_trace") or [],
                "mode": agent_result.get("mode"),
                "iterations": agent_result.get("iterations"),
                "status": wiki_engine.status(),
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

        agent_result = agent.run("maintain", model, {})
        return jsonify(
            {
                "ok": True,
                "report": agent_result.get("answer"),
                "summary": agent_result.get("summary") or agent_result.get("answer"),
                "tool_trace": agent_result.get("tool_trace") or [],
                "mode": agent_result.get("mode"),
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

        agent_result = agent.run(
            "ask",
            model,
            {"question": question, "history": history},
        )
        return jsonify(
            {
                "ok": True,
                "answer": agent_result.get("answer"),
                "summary": agent_result.get("summary"),
                "tool_trace": agent_result.get("tool_trace") or [],
                "mode": agent_result.get("mode"),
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
