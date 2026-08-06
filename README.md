# LLM Wiki

A web app where an **AI agent builds and maintains a personal knowledge base** (a wiki), then answers your questions from that wiki — with citations.

You do not need to write wiki pages yourself. You **add source files**; the agent reads them, creates/updates wiki pages, and keeps an index. When you ask a question, the agent searches the wiki and answers from what’s stored there.

---

## What this is (in plain terms)

Think of it like a notebook that organizes itself:

1. You create an empty wiki.
2. You upload a document (`.txt`, `.md`, or `.pdf`).
3. An agent **ingests** that document into structured wiki pages.
4. You ask questions in chat.
5. The agent **reads the wiki**, answers, and cites which pages it used.
6. If something isn’t covered, it can log a **knowledge gap** instead of inventing an answer.

The large language models come from the hiperc2 OpenAI-compatible API:

`http://hiperc2.buffalostate.edu:1234/v1`

---

## Requirements

- Linux/macOS (or similar) with Python 3.10+
- Network access to the hiperc2 LLM API
- No admin/sudo needed for normal use

---

## Install (first time)

```bash
cd ~/llm-wiki-app
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

---

## Run the app

**Start:**

```bash
cd ~/llm-wiki-app
.venv/bin/python app.py
```

Then open in a browser:

- Local: http://127.0.0.1:5005  
- On this lab host (example): http://136.183.56.87:5005  

**Stop:**

```bash
pkill -f '/home/mian/llm-wiki-app/.venv/bin/python app.py'
```

(Or press `Ctrl+C` in the terminal where the app is running.)

---

## How to use it (first session)

1. **Choose a model** in the top bar.  
   Prefer a tool-capable model (e.g. Hermes). The dropdown shows short hints.
2. **Tool mode** (next to Model):
   - **Auto** — try native tool calling first; fall back to ReAct if needed (recommended).
   - **Native only** — OpenAI-style tools only.
   - **ReAct only** — force the text/JSON tool loop (useful if native tools fail).
3. Click **Create Wiki** (sidebar). This sets up the empty knowledge base under `data/`.
4. Click **Add source** and pick a `.txt`, `.md`, or `.pdf`.  
   The agent will ingest it automatically — you should see steps in **Agent activity**.
5. Ask a question in the chat box at the bottom, e.g.  
   `What is the design rule for agentic AI?`
6. Click a page in the sidebar (or a citation under an answer) to read it in the reader panel.

Answers can take a while. The agent may call the model many times (search → read pages → write updates). Watch **Agent activity** to see progress.

---

## The “More” menu

These are secondary tools — not part of the everyday path:

| Action | What it does |
| --- | --- |
| **Maintain wiki** | Runs a health/lint pass (fix links, consistency). Also auto-runs every few successful ingests. |
| **Retry pending ingest** | Re-runs ingest if something was left unfinished. Normal uploads already ingest on **Add source**. |
| **Clean knowledge base** | Deletes all sources and wiki pages. You must **Create Wiki** again afterward. |

---

## What you’ll see in the UI

- **Sidebar** — sources (raw uploads) and wiki pages, grouped by folder.
- **Status chip** — `Ready`, or how many sources still need ingest.
- **Chat** — your questions and the agent’s answers.
- **Agent activity** — live tool steps (opens while the agent is working).
- **Reader** — full page view when you click a source or wiki page.

---

## Project layout

```text
llm-wiki-app/
  app.py              # Flask web server + API
  agent.py            # Agent loop (ingest / ask / maintain)
  wiki_tools.py       # Tools the agent can call
  wiki_engine.py      # File storage helpers
  llm_client.py       # Talks to hiperc2
  templates/          # HTML
  static/             # CSS, JS, favicon
  data/               # Your wiki (created at runtime)
    SCHEMA.md         # Rules the agent follows
    raw/              # Immutable uploaded sources
    wiki/             # Pages the agent writes (concepts, sources, …)
    state.json        # Ingest counter / auto-maintain state
```

`data/` is the living knowledge base. Cleaning the wiki removes it.

---

## Classic mode (optional)

By default the app uses the **agent**. To force the older non-agent compile path:

```bash
WIKI_CLASSIC_MODE=1 .venv/bin/python app.py
```

Most users should leave this unset.

---

## Branch

Active development for the agentic UI lives on the `dev-agent` branch.

---

## Troubleshooting

- **“Select a model first”** — pick a model before Create / Add source / Ask.
- **Slow answers** — normal for multi-step agent runs on large models; check Agent activity.
- **Native tools fail** — switch Tool mode to **ReAct only** and try again.
- **Empty / wrong answers** — make sure you created the wiki and added a relevant source first.
- **Port already in use** — stop the old process, then start again (see Run section).
