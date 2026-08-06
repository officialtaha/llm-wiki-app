# LLM Wiki App — High-Level Architecture

Karpathy-style personal knowledge base as a Flask chat UI: users attach sources, compile them into a markdown wiki, then ask questions grounded in that wiki (plus raw excerpts), with answers/gaps filed back to disk.

## Architecture diagram

```mermaid
flowchart LR
  Browser["Browser UI - HTML/CSS/JS chat and wiki browser"]
  Flask["Flask app.py - HTTP routes and JSON API"]
  Engine["wiki_engine.py - Create/attach/compile/query/lint KB"]
  LLM["llm_client.py - Call OpenAI-compatible chat API"]
  Raw["data/raw/ - Immutable uploaded sources"]
  Wiki["data/wiki/ - Compiled markdown knowledge base"]
  Schema["SCHEMA.md / llm-wiki.md - Wiki rules and Karpathy reference"]
  Hiperc["hiperc2 :1234/v1 - Remote LLM models API"]
  Gist["GitHub gist - Karpathy llm-wiki.md on create"]

  Browser -->|"pages, uploads, chat"| Flask
  Flask --> Engine
  Flask --> LLM
  Engine --> Raw
  Engine --> Wiki
  Engine --> Schema
  Engine -->|"query/lint/polish prompts"| LLM
  LLM -->|"/models + /chat/completions"| Hiperc
  Engine -->|"fetch on Create Wiki"| Gist
```

## Main modules (one line each)

- **Browser UI** (`templates/` + `static/`) — ChatGPT-like client: model picker, attach/compile/lint/clean, sidebar for sources and wiki pages.
- **Flask (`app.py`)** — Thin web layer: serves the page and exposes `/api/*` endpoints that call the other modules.
- **`wiki_engine.py`** — Knowledge-base brain: wiki lifecycle, structure-from-raw compile, retrieval, Q&A with gaps/syntheses, lint orchestration.
- **`llm_client.py`** — Network adapter to hiperc2 (list models, chat completions, JSON extraction).
- **`data/raw/`** — Source-of-truth uploads (txt/md/pdf); never rewritten by the LLM.
- **`data/wiki/`** — Persistent compiled KB (sources, concepts, entities, syntheses, gaps, index, log).
- **hiperc2 API** — External LLM host used for compile polish, chat, and lint.
- **Karpathy gist** — External doc fetched once when creating the wiki skeleton.

## Main data flows

1. **Create wiki** — UI → Flask → engine creates folders + schema; optionally downloads Karpathy gist.
2. **Attach** — UI uploads file → engine saves to `raw/` + pending stub in `wiki/sources/`.
3. **Compile** — Engine materializes rich wiki pages from `raw/` (optional LLM entity polish via `llm_client` → hiperc2).
4. **Chat** — Engine retrieves wiki pages + raw excerpts → `llm_client` → hiperc2 → answer; may write `wiki/syntheses/` or `wiki/gaps/`.
5. **Lint** — Engine sends wiki context to hiperc2; may apply returned wiki file ops.
6. **Browse** — UI reads wiki page list/content through Flask without calling the LLM.

No database — persistence is the local markdown tree under `data/`.
