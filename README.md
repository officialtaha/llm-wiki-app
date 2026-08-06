# LLM Wiki Knowledge Base

Flask chat app that maintains a Karpathy-style LLM wiki using models from:

`http://hiperc2.buffalostate.edu:1234/v1`

## Quick start

```bash
cd ~/llm-wiki-app
source .venv/bin/activate
python app.py
```

Open **http://127.0.0.1:5005**

## Usage

1. Choose a model
2. Click **Create Wiki** (fetches Karpathy `llm-wiki.md` and bootstraps `data/`)
3. **Attach & ingest** `.txt`, `.md`, or `.pdf`
4. Optionally run **Lint wiki** from the Action dropdown
5. Ask questions — answers are grounded in wiki pages

## Layout

- App code: this folder
- Persistent wiki data: `data/raw/` and `data/wiki/`
- No system/admin changes required; runs as a user process on port 5005
