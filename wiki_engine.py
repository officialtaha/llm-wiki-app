"""Karpathy-style LLM wiki engine: create, ingest, lint, query."""

from __future__ import annotations

import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pypdf import PdfReader

from llm_client import LLMError, chat_completion, extract_json_object

APP_ROOT = Path(__file__).resolve().parent
DATA_ROOT = APP_ROOT / "data"
RAW_DIR = DATA_ROOT / "raw"
WIKI_DIR = DATA_ROOT / "wiki"
SCHEMA_PATH = DATA_ROOT / "SCHEMA.md"
REFERENCE_PATH = DATA_ROOT / "llm-wiki.md"

KARPATHY_URL = (
    "https://gist.githubusercontent.com/karpathy/"
    "442a6bf555914893e9891c11519de94f/raw/"
    "ac46de1ad27f92b28ac95459c782c07f6b8c964a/llm-wiki.md"
)

ALLOWED_EXTENSIONS = {".txt", ".md", ".markdown", ".pdf"}
MAX_SOURCE_CHARS = 80_000
MAX_PAGE_CHARS_FOR_CONTEXT = 12_000
MAX_TOTAL_QUERY_CONTEXT = 40_000
MAX_STUB_CHARS = 4_000


SCHEMA_TEMPLATE = """# SCHEMA — LLM Wiki Maintainer

You are a disciplined wiki maintainer for a personal knowledge base.
Follow Karpathy's LLM Wiki pattern (see llm-wiki.md reference).

## Layers
- `raw/` — immutable source files. Never modify them.
- `wiki/` — markdown pages you create and update.
- This SCHEMA — rules you must follow.

## Wiki layout
- `wiki/index.md` — catalog of all pages (link, one-line summary, category).
- `wiki/log.md` — append-only activity log.
- `wiki/sources/` — one summary page per ingested source.
- `wiki/concepts/` — concept pages.
- `wiki/entities/` — entity / person / project pages.
- `wiki/syntheses/` — lasting Q&A / synthesis pages filed after good answers.
- `wiki/gaps/` — documented knowledge gaps when the wiki cannot answer.

## Page conventions
- Use clear markdown headings.
- Cross-link with relative markdown links like `[Title](concepts/foo.md)`.
- Prefer updating existing pages over creating duplicates.
- When sources disagree, note the contradiction explicitly.

## Operations you support
### Ingest
Read a new raw source, then emit JSON file operations that:
1. Write `wiki/sources/<slug>.md` summarizing the source.
2. Create/update relevant concept and entity pages.
3. Rewrite `wiki/index.md` with the full updated catalog.
4. Append a log entry to `wiki/log.md` with prefix `## [YYYY-MM-DD] ingest | <title>`.

### Query
Answer only from wiki pages provided. Cite page paths.
If the wiki cannot support the answer, set knowledge_gap=true and explain the gap.
Valuable grounded answers should be filed into wiki/syntheses/ so knowledge compounds.
Gaps should be filed into wiki/gaps/.

### Lint
Health-check for contradictions, orphans, missing concept pages, stale claims,
and missing cross-references. Emit optional fix ops for safe corrections.

## File operation response format
Always reply with a single JSON object (no prose outside JSON):

```json
{
  "summary": "short human-readable summary",
  "answer": "for query only — the markdown answer",
  "report": "for lint only — findings markdown",
  "ops": [
    {"op": "write", "path": "wiki/sources/example.md", "content": "..."},
    {"op": "append", "path": "wiki/log.md", "content": "..."}
  ]
}
```

Rules for ops:
- `path` must start with `wiki/` and end with `.md`.
- Prefer `write` for full page bodies; use `append` only for `wiki/log.md`.
- Include complete content for rewritten pages (especially index.md).
"""


def _now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def wiki_exists() -> bool:
    return SCHEMA_PATH.is_file() and (WIKI_DIR / "index.md").is_file()


def status() -> dict[str, Any]:
    exists = wiki_exists()
    pages = list_pages() if exists else []
    sources = list_sources() if exists else []
    pending = list_pending_sources() if exists else []
    return {
        "exists": exists,
        "page_count": len(pages),
        "source_count": len(sources),
        "pending_compile": len(pending),
        "data_root": str(DATA_ROOT),
    }


def create_wiki() -> dict[str, Any]:
    import requests

    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    for sub in ("sources", "concepts", "entities", "syntheses", "gaps"):
        (WIKI_DIR / sub).mkdir(parents=True, exist_ok=True)

    resp = requests.get(KARPATHY_URL, timeout=60)
    resp.raise_for_status()
    REFERENCE_PATH.write_text(resp.text, encoding="utf-8")
    SCHEMA_PATH.write_text(SCHEMA_TEMPLATE, encoding="utf-8")

    index = (
        "# Wiki Index\n\n"
        "Catalog of knowledge-base pages. Updated on every ingest.\n\n"
        "## Sources\n\n_None yet._\n\n"
        "## Concepts\n\n_None yet._\n\n"
        "## Entities\n\n_None yet._\n"
    )
    log = (
        f"# Wiki Log\n\n"
        f"## [{_today()}] init | Wiki created\n\n"
        f"- Bootstrapped from Karpathy llm-wiki.md at {_now_stamp()}\n"
        f"- Schema written to SCHEMA.md\n\n"
    )
    (WIKI_DIR / "index.md").write_text(index, encoding="utf-8")
    (WIKI_DIR / "log.md").write_text(log, encoding="utf-8")

    return {
        "ok": True,
        "message": "Wiki created from Karpathy llm-wiki.md",
        "status": status(),
    }


def list_sources() -> list[dict[str, Any]]:
    if not RAW_DIR.is_dir():
        return []
    pending_names = {p["raw"] for p in list_pending_sources()}
    items = []
    for path in sorted(RAW_DIR.iterdir()):
        if path.is_file() and not path.name.startswith("."):
            stat = path.stat()
            items.append(
                {
                    "name": path.name,
                    "size": stat.st_size,
                    "mtime": datetime.fromtimestamp(
                        stat.st_mtime, timezone.utc
                    ).strftime("%Y-%m-%d %H:%M UTC"),
                    "status": "pending" if path.name in pending_names else "compiled",
                }
            )
    return items


def list_pending_sources() -> list[dict[str, str]]:
    sources_dir = WIKI_DIR / "sources"
    if not sources_dir.is_dir():
        return []
    pending: list[dict[str, str]] = []
    for path in sorted(sources_dir.glob("*.md")):
        text = path.read_text(encoding="utf-8", errors="replace")
        meta = _parse_frontmatter(text)
        if meta.get("status", "pending") == "pending":
            pending.append(
                {
                    "path": path.relative_to(DATA_ROOT).as_posix(),
                    "slug": path.stem,
                    "raw": meta.get("source") or "",
                    "title": _page_title(path),
                }
            )
    return pending


def _parse_frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    block = text[3:end].strip()
    meta: dict[str, str] = {}
    for line in block.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        meta[key.strip()] = value.strip().strip("\"'")
    return meta


def list_pages() -> list[dict[str, str]]:
    if not WIKI_DIR.is_dir():
        return []
    pages = []
    for path in sorted(WIKI_DIR.rglob("*.md")):
        rel = path.relative_to(DATA_ROOT).as_posix()
        pages.append({"path": rel, "name": path.name, "title": _page_title(path)})
    return pages


def _page_title(path: Path) -> str:
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("# "):
                return line[2:].strip()
    except OSError:
        pass
    return path.stem.replace("-", " ").replace("_", " ").title()


def read_page(rel_path: str) -> dict[str, str]:
    path = _safe_data_path(rel_path)
    if not path.is_file():
        raise FileNotFoundError(rel_path)
    return {
        "path": path.relative_to(DATA_ROOT).as_posix(),
        "title": _page_title(path),
        "content": path.read_text(encoding="utf-8", errors="replace"),
    }


def _safe_data_path(rel_path: str) -> Path:
    cleaned = rel_path.replace("\\", "/").lstrip("/")
    candidate = (DATA_ROOT / cleaned).resolve()
    if not str(candidate).startswith(str(DATA_ROOT.resolve())):
        raise ValueError("Path escapes data root")
    return candidate


def _safe_wiki_path(rel_path: str) -> Path:
    cleaned = rel_path.replace("\\", "/").lstrip("/")
    if not cleaned.startswith("wiki/") or ".." in cleaned.split("/"):
        raise ValueError(f"Invalid wiki path: {rel_path}")
    if not cleaned.endswith(".md"):
        raise ValueError(f"Wiki path must be .md: {rel_path}")
    candidate = (DATA_ROOT / cleaned).resolve()
    wiki_root = WIKI_DIR.resolve()
    if not str(candidate).startswith(str(wiki_root)):
        raise ValueError(f"Path escapes wiki root: {rel_path}")
    return candidate


def apply_ops(ops: list[dict[str, Any]]) -> list[str]:
    applied: list[str] = []
    for op in ops or []:
        kind = (op.get("op") or "").strip().lower()
        # Models sometimes invent synonyms for write
        if kind in {"add", "create", "update", "put", "set"}:
            kind = "write"
        rel = (op.get("path") or "").strip()
        content = op.get("content")
        if content is None:
            content = ""
        if not isinstance(content, str):
            content = str(content)
        path = _safe_wiki_path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        if kind == "write":
            path.write_text(content, encoding="utf-8")
            applied.append(f"write {rel}")
        elif kind in {"append", "log"}:
            with path.open("a", encoding="utf-8") as fh:
                if path.exists() and path.stat().st_size > 0 and not content.startswith("\n"):
                    fh.write("\n")
                fh.write(content)
                if not content.endswith("\n"):
                    fh.write("\n")
            applied.append(f"append {rel}")
        elif not kind:
            raise ValueError("Missing op type")
        else:
            # Skip unknown ops rather than failing the whole turn
            applied.append(f"skipped {kind} {rel}")
    return applied


def extract_text_from_upload(filename: str, data: bytes) -> str:
    name = Path(filename).name
    suffix = Path(name).suffix.lower()
    # Some browsers send markdown as extensionless or odd names; sniff lightly.
    if suffix not in ALLOWED_EXTENSIONS:
        lowered = name.lower()
        if lowered.endswith(".md") or lowered.endswith(".markdown"):
            suffix = ".md"
        elif data[:5].lstrip().startswith(b"#") or b"\n# " in data[:2000]:
            suffix = ".md"
        else:
            raise ValueError("Only .txt, .md, and .pdf files are supported")

    if suffix in {".txt", ".md", ".markdown"}:
        if data.startswith(b"\xef\xbb\xbf"):
            data = data[3:]  # strip UTF-8 BOM
        text = data.decode("utf-8", errors="replace")
        if not text.strip():
            raise ValueError("Uploaded text/markdown file is empty")
        return text

    # PDF
    tmp = RAW_DIR / f".upload_tmp{suffix}"
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(data)
    try:
        reader = PdfReader(str(tmp))
        parts = []
        for page in reader.pages:
            parts.append(page.extract_text() or "")
        text = "\n".join(parts).strip()
        if not text:
            raise ValueError("Could not extract text from PDF")
        return text
    finally:
        if tmp.exists():
            tmp.unlink()


def _source_title_from_text(filename: str, text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip() or Path(filename).stem
    return Path(filename).stem.replace("-", " ").replace("_", " ").title()


def _slugify(name: str) -> str:
    stem = Path(name).stem.lower()
    stem = re.sub(r"[^a-z0-9]+", "-", stem).strip("-")
    return stem or "source"


def _unique_raw_path(filename: str) -> Path:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).name)
    if not Path(safe).suffix:
        safe = f"{safe}.md"
    candidate = RAW_DIR / safe
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    n = 2
    while True:
        alt = RAW_DIR / f"{stem}_{n}{suffix}"
        if not alt.exists():
            return alt
        n += 1


def _read_schema() -> str:
    return SCHEMA_PATH.read_text(encoding="utf-8")


def _read_index() -> str:
    return (WIKI_DIR / "index.md").read_text(encoding="utf-8", errors="replace")


def _all_wiki_snippets(limit_chars: int = 30_000) -> str:
    chunks: list[str] = []
    used = 0
    for page in list_pages():
        path = DATA_ROOT / page["path"]
        body = path.read_text(encoding="utf-8", errors="replace")
        snippet = body[:MAX_PAGE_CHARS_FOR_CONTEXT]
        block = f"\n\n---\n# FILE: {page['path']}\n{snippet}"
        if used + len(block) > limit_chars:
            break
        chunks.append(block)
        used += len(block)
    return "".join(chunks)


def retrieve_relevant_pages(question: str, top_k: int = 6) -> list[dict[str, str]]:
    tokens = {t for t in re.findall(r"[a-z0-9]{3,}", question.lower())}
    scored: list[tuple[int, dict[str, str]]] = []
    for page in list_pages():
        path = DATA_ROOT / page["path"]
        text = path.read_text(encoding="utf-8", errors="replace")
        lower = text.lower()
        score = sum(lower.count(tok) for tok in tokens)
        if page["path"].endswith("index.md"):
            score += 2
        if score > 0:
            scored.append(
                (
                    score,
                    {"path": page["path"], "content": text[:MAX_PAGE_CHARS_FOR_CONTEXT]},
                )
            )
    scored.sort(key=lambda x: x[0], reverse=True)
    selected = [item for _, item in scored[:top_k]]
    if not selected:
        for page in list_pages()[:top_k]:
            path = DATA_ROOT / page["path"]
            selected.append(
                {
                    "path": page["path"],
                    "content": path.read_text(encoding="utf-8", errors="replace")[
                        :MAX_PAGE_CHARS_FOR_CONTEXT
                    ],
                }
            )
    return selected


def _rebuild_index() -> None:
    sources: list[str] = []
    concepts: list[str] = []
    entities: list[str] = []
    syntheses: list[str] = []
    gaps: list[str] = []
    other: list[str] = []

    for page in list_pages():
        rel = page["path"]
        if rel.endswith("index.md") or rel.endswith("log.md"):
            continue
        title = page["title"]
        link_target = rel[len("wiki/") :] if rel.startswith("wiki/") else rel
        line = f"- [{title}]({link_target})"
        if "/sources/" in rel:
            meta = _parse_frontmatter((DATA_ROOT / rel).read_text(encoding="utf-8", errors="replace"))
            flag = " _(pending compile)_" if meta.get("status") == "pending" else ""
            sources.append(f"- [{title}]({link_target}){flag}")
        elif "/concepts/" in rel:
            concepts.append(line)
        elif "/entities/" in rel:
            entities.append(line)
        elif "/syntheses/" in rel:
            syntheses.append(line)
        elif "/gaps/" in rel:
            gaps.append(line)
        else:
            other.append(line)

    def section(name: str, lines: list[str]) -> str:
        body = "\n".join(lines) if lines else "_None yet._"
        return f"## {name}\n\n{body}\n"

    content = (
        "# Wiki Index\n\n"
        "Catalog of knowledge-base pages. Updated on attach, compile, and query.\n\n"
        + section("Sources", sources)
        + "\n"
        + section("Concepts", concepts)
        + "\n"
        + section("Entities", entities)
        + "\n"
        + section("Syntheses (Q&A filed back)", syntheses)
        + "\n"
        + section("Knowledge gaps", gaps)
    )
    if other:
        content += "\n" + section("Other", other)
    (WIKI_DIR / "index.md").write_text(content, encoding="utf-8")


def ingest_fast(filename: str, data: bytes) -> dict[str, Any]:
    """Save source + stub wiki page locally (no LLM). Seconds-fast."""
    if not wiki_exists():
        raise RuntimeError("Wiki does not exist. Create it first.")
    if not filename or not str(filename).strip():
        raise ValueError("Missing filename")

    text = extract_text_from_upload(filename, data)
    if len(text) > MAX_SOURCE_CHARS:
        text = text[:MAX_SOURCE_CHARS] + "\n\n[TRUNCATED]"

    dest = _unique_raw_path(filename)
    # Persist original bytes when possible; for text keep utf-8 content
    suffix = Path(dest.name).suffix.lower()
    if suffix in {".txt", ".md", ".markdown"}:
        dest.write_text(text, encoding="utf-8")
    else:
        dest.write_bytes(data)

    slug = _slugify(dest.name)
    title = _source_title_from_text(dest.name, text)
    excerpt = text[:MAX_STUB_CHARS].rstrip()
    if len(text) > MAX_STUB_CHARS:
        excerpt += "\n\n…(truncated for stub; full text remains in raw/)"

    source_rel = f"wiki/sources/{slug}.md"
    source_path = _safe_wiki_path(source_rel)
    source_body = (
        f"---\n"
        f"status: pending\n"
        f"source: {dest.name}\n"
        f"added: {_now_stamp()}\n"
        f"---\n\n"
        f"# {title}\n\n"
        f"Raw file: `raw/{dest.name}`\n\n"
        f"Status: **pending compile** — attached quickly without LLM. "
        f"Click **Compile into wiki** to expand concepts/entities.\n\n"
        f"## Excerpt\n\n{excerpt}\n"
    )
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_text(source_body, encoding="utf-8")

    apply_ops(
        [
            {
                "op": "append",
                "path": "wiki/log.md",
                "content": (
                    f"## [{_today()}] attach | {title}\n\n"
                    f"- Saved `raw/{dest.name}` at {_now_stamp()}\n"
                    f"- Stub page `{source_rel}` (pending compile)\n"
                ),
            }
        ]
    )
    _rebuild_index()

    return {
        "summary": (
            f"Attached `{dest.name}` in about a second. "
            f"Source stub created as pending — click **Compile into wiki** when ready."
        ),
        "source": dest.name,
        "source_page": source_rel,
        "status": status(),
        "applied": [f"write {source_rel}", "append wiki/log.md", "write wiki/index.md"],
    }


def compile_pending(model: str | None = None) -> dict[str, Any]:
    """Karpathy-style compile: materialize rich wiki pages from raw (structure-first).

    Fidelity comes from copying structured content from immutable raw/ into wiki/.
    LLM is optional polish for entity pages only.
    """
    if not wiki_exists():
        raise RuntimeError("Wiki does not exist. Create it first.")
    pending = list_pending_sources()
    targets: list[tuple[Path, str]] = []
    if pending:
        for item in pending:
            raw_name = item.get("raw") or ""
            raw_path = RAW_DIR / raw_name if raw_name else None
            if raw_path and raw_path.is_file():
                targets.append((raw_path, item["slug"]))
    else:
        # Re-enrich all raw files (fixes thin prior LLM compiles)
        if RAW_DIR.is_dir():
            for path in sorted(RAW_DIR.iterdir()):
                if path.is_file() and not path.name.startswith("."):
                    targets.append((path, _slugify(path.name)))

    # #region agent log
    from llm_client import _dbg

    _dbg(
        "A",
        "wiki_engine.py:compile_pending:entry",
        "compile_pending called",
        {
            "model": model,
            "pending_count": len(pending),
            "target_count": len(targets),
            "targets": [p.name for p, _ in targets],
        },
    )
    # #endregion

    if not targets:
        return {
            "summary": "Nothing to compile — no raw sources found.",
            "compiled": [],
            "status": status(),
        }

    compiled: list[dict[str, Any]] = []
    errors: list[str] = []
    for raw_path, slug in targets:
        try:
            result = materialize_wiki_from_raw(raw_path, slug)
            if model:
                try:
                    polish = _llm_polish_entities(model, raw_path, slug)
                    result["applied"] = result.get("applied", []) + polish.get("applied", [])
                    result["mode"] = f"{result['mode']}+llm-polish"
                    if polish.get("summary"):
                        result["summary"] = f"{result['summary']} {polish['summary']}"
                except Exception as polish_exc:  # noqa: BLE001
                    result["summary"] = (
                        f"{result['summary']} (LLM polish skipped: {polish_exc})"
                    )
            compiled.append(result)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{raw_path.name}: {exc}")

    _rebuild_index()
    summary_parts = [f"Compiled {len(compiled)} source(s) with structure-from-raw."]
    if errors:
        summary_parts.append("Errors:\n" + "\n".join(f"- {e}" for e in errors))

    # #region agent log
    _dbg(
        "D",
        "wiki_engine.py:compile_pending:exit",
        "compile_pending finished",
        {
            "compiled_count": len(compiled),
            "modes": [c.get("mode") for c in compiled],
            "error_count": len(errors),
            "errors": errors[:5],
            "status": status(),
        },
    )
    # #endregion
    return {
        "summary": "\n".join(summary_parts),
        "compiled": compiled,
        "errors": errors,
        "status": status(),
    }


def _llm_polish_entities(model: str, raw_path: Path, slug: str) -> dict[str, Any]:
    """Optional LLM pass: entity pages only; never overwrite the full source page."""
    if raw_path.suffix.lower() == ".pdf":
        text = extract_text_from_upload(raw_path.name, raw_path.read_bytes())
    else:
        text = raw_path.read_text(encoding="utf-8", errors="replace")
    if len(text) > 10_000:
        text = text[:10_000] + "\n\n[TRUNCATED]"
    prompt = (
        f"The wiki already has a full source page for `{raw_path.name}`.\n"
        "Return JSON ONLY with entity pages (people, books). Do not invent facts.\n"
        "{\n"
        '  "summary": "one line",\n'
        '  "entities": [{"slug":"kebab","title":"...","content_md":"short grounded page"}]\n'
        "}\n"
        "Max 4 entities.\n\n"
        f"## Source\n{text}\n"
    )
    raw = chat_completion(
        model,
        [
            {
                "role": "system",
                "content": "Extract entities for an LLM wiki. JSON only. Stay faithful.",
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0.1,
        max_tokens=1200,
        timeout=180,
        retries=0,
    )
    payload = extract_json_object(raw)
    ops: list[dict[str, Any]] = []
    for item in (payload.get("entities") or [])[:4]:
        eslug = _slugify(str(item.get("slug") or item.get("title") or "entity"))
        etitle = (item.get("title") or eslug).strip()
        content = (item.get("content_md") or item.get("content") or "").strip()
        if not content:
            continue
        ops.append(
            {
                "op": "write",
                "path": f"wiki/entities/{eslug}.md",
                "content": (
                    f"# {etitle}\n\n"
                    f"From source [`{raw_path.name}`](../sources/{slug}.md).\n\n"
                    f"{content}\n"
                ),
            }
        )
    applied = apply_ops(ops) if ops else []
    if applied:
        _rebuild_index()
        applied.append("write wiki/index.md")
    return {"summary": payload.get("summary") or "Entity polish done", "applied": applied}


def _split_markdown_sections(text: str) -> list[dict[str, str]]:
    """Split markdown on ## headings only (keep ### content inside the section)."""
    lines = text.splitlines()
    sections: list[dict[str, str]] = []
    current_title = "Overview"
    buf: list[str] = []

    def flush() -> None:
        body = "\n".join(buf).strip()
        if body:
            sections.append(
                {
                    "title": current_title,
                    "level": "2",
                    "content": body,
                    "slug": _slugify(current_title),
                }
            )

    for line in lines:
        if line.startswith("## ") and not line.startswith("### "):
            flush()
            current_title = line[3:].strip() or "Section"
            buf = []
        else:
            buf.append(line)
    flush()
    return sections


def materialize_wiki_from_raw(raw_path: Path, slug: str | None = None) -> dict[str, Any]:
    """
    Karpathy-aligned compile step 1: put real source content into the wiki.
    Raw stays immutable; wiki gets a faithful source page + concept pages per major section.
    Does not require an LLM.
    """
    if not wiki_exists():
        raise RuntimeError("Wiki does not exist. Create it first.")
    if not raw_path.is_file():
        raise FileNotFoundError(raw_path.name)

    suffix = raw_path.suffix.lower()
    if suffix == ".pdf":
        text = extract_text_from_upload(raw_path.name, raw_path.read_bytes())
    else:
        text = raw_path.read_text(encoding="utf-8", errors="replace")

    slug = slug or _slugify(raw_path.name)
    title = _source_title_from_text(raw_path.name, text)
    sections = _split_markdown_sections(text)

    source_body = (
        f"---\n"
        f"status: compiled\n"
        f"source: {raw_path.name}\n"
        f"compiled: {_now_stamp()}\n"
        f"mode: structure-from-raw\n"
        f"---\n\n"
        f"# {title}\n\n"
        f"Raw file: `raw/{raw_path.name}` (immutable source of truth).\n\n"
        f"This wiki source page preserves the compiled content from raw "
        f"so queries can answer from the knowledge base.\n\n"
        f"## Full source content\n\n"
        f"{text.strip()}\n"
    )
    ops: list[dict[str, Any]] = [
        {"op": "write", "path": f"wiki/sources/{slug}.md", "content": source_body}
    ]

    # Major ## sections become concept pages with that section's body
    concept_count = 0
    for sec in sections:
        if sec["level"] != "2":
            continue
        if sec["slug"] in {"overview", "main-takeaways"} and concept_count > 0:
            # still allow main-takeaways
            pass
        body = (
            f"# {sec['title']}\n\n"
            f"From source [`{raw_path.name}`](../sources/{slug}.md).\n\n"
            f"{sec['content']}\n"
        )
        ops.append(
            {
                "op": "write",
                "path": f"wiki/concepts/{sec['slug']}.md",
                "content": body,
            }
        )
        concept_count += 1
        if concept_count >= 12:
            break

    # Light entity hints from bold/italic names are skipped; keep deterministic.

    applied = apply_ops(ops)
    _rebuild_index()
    applied.append("write wiki/index.md")
    apply_ops(
        [
            {
                "op": "append",
                "path": "wiki/log.md",
                "content": (
                    f"## [{_today()}] compile | {title}\n\n"
                    f"- Structure-from-raw for `raw/{raw_path.name}`\n"
                    f"- Concepts created: {concept_count}\n"
                    f"- At {_now_stamp()}\n"
                ),
            }
        ]
    )
    return {
        "source": raw_path.name,
        "summary": (
            f"Compiled `{raw_path.name}` into wiki with full source content "
            f"and {concept_count} concept section page(s)."
        ),
        "applied": applied,
        "mode": "structure-from-raw",
        "concepts": concept_count,
    }


def retrieve_raw_excerpts(question: str, top_k: int = 2, max_chars: int = 14_000) -> list[dict[str, str]]:
    """Keyword-score raw sources and return excerpts for query grounding."""
    if not RAW_DIR.is_dir():
        return []
    tokens = {t for t in re.findall(r"[a-z0-9]{3,}", question.lower())}
    scored: list[tuple[int, Path, str]] = []
    for path in sorted(RAW_DIR.iterdir()):
        if not path.is_file() or path.name.startswith("."):
            continue
        try:
            if path.suffix.lower() == ".pdf":
                text = extract_text_from_upload(path.name, path.read_bytes())
            else:
                text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        lower = text.lower()
        score = sum(lower.count(tok) for tok in tokens) if tokens else 1
        # Prefer including everything when few files
        if score <= 0 and len(list(RAW_DIR.iterdir())) <= 3:
            score = 1
        if score > 0:
            scored.append((score, path, text))
    scored.sort(key=lambda x: x[0], reverse=True)
    out: list[dict[str, str]] = []
    budget = max_chars
    for _, path, text in scored[:top_k]:
        excerpt = text[:budget]
        out.append({"path": f"raw/{path.name}", "content": excerpt})
        budget -= len(excerpt)
        if budget < 1000:
            break
    return out


def _apply_compile_payload(
    payload: dict[str, Any],
    raw_name: str,
    slug: str,
    fallback_title: str,
) -> list[str]:
    ops: list[dict[str, Any]] = []
    title = (payload.get("source_title") or fallback_title or slug).strip()
    summary_md = (payload.get("source_summary_md") or payload.get("summary") or "").strip()
    source_body = (
        f"---\nstatus: compiled\nsource: {raw_name}\ncompiled: {_now_stamp()}\n---\n\n"
        f"# {title}\n\n"
        f"Raw file: `raw/{raw_name}`\n\n"
        f"{summary_md}\n"
    )
    ops.append({"op": "write", "path": f"wiki/sources/{slug}.md", "content": source_body})

    for item in (payload.get("concepts") or [])[:3]:
        cslug = _slugify(str(item.get("slug") or item.get("title") or "concept"))
        ctitle = (item.get("title") or cslug).strip()
        content = (item.get("content_md") or item.get("content") or "").strip()
        if not content:
            continue
        ops.append(
            {
                "op": "write",
                "path": f"wiki/concepts/{cslug}.md",
                "content": f"# {ctitle}\n\n{content}\n",
            }
        )

    for item in (payload.get("entities") or [])[:2]:
        eslug = _slugify(str(item.get("slug") or item.get("title") or "entity"))
        etitle = (item.get("title") or eslug).strip()
        content = (item.get("content_md") or item.get("content") or "").strip()
        if not content:
            continue
        ops.append(
            {
                "op": "write",
                "path": f"wiki/entities/{eslug}.md",
                "content": f"# {etitle}\n\n{content}\n",
            }
        )

    applied = apply_ops(ops)
    _rebuild_index()
    applied.append("write wiki/index.md")
    return applied


def _local_compile_fallback(
    raw_name: str,
    slug: str,
    title: str,
    text: str,
) -> list[str]:
    body = (
        f"---\nstatus: compiled\nsource: {raw_name}\ncompiled: {_now_stamp()}\n"
        f"mode: local-fallback\n---\n\n"
        f"# {title}\n\n"
        f"Raw file: `raw/{raw_name}`\n\n"
        f"Compiled locally because the LLM request timed out or failed.\n\n"
        f"## Content\n\n{text[:8000]}\n"
    )
    applied = apply_ops(
        [{"op": "write", "path": f"wiki/sources/{slug}.md", "content": body}]
    )
    _rebuild_index()
    applied.append("write wiki/index.md")
    return applied


def ingest(model: str, filename: str, data: bytes) -> dict[str, Any]:
    """Backward-compatible name: fast attach (model ignored). """
    return ingest_fast(filename, data)


def lint(model: str) -> dict[str, Any]:
    if not wiki_exists():
        raise RuntimeError("Wiki does not exist. Create it first.")
    prompt = (
        f"Perform LINT on the wiki. Current UTC date: {_today()}.\n"
        "Return JSON with `report` (markdown findings) and optional fix `ops`.\n\n"
        f"## SCHEMA\n{_read_schema()}\n\n"
        f"## index.md\n{_read_index()}\n\n"
        f"## Wiki pages\n{_all_wiki_snippets()}\n"
    )
    raw = chat_completion(
        model,
        [
            {
                "role": "system",
                "content": "You are linting an LLM wiki. Reply with JSON only.",
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0.2,
    )
    payload = extract_json_object(raw)
    ops = payload.get("ops") or []
    applied = apply_ops(ops) if ops else []
    # Always append a lint log entry if model didn't
    if not any(str(o.get("path", "")).endswith("log.md") for o in ops):
        apply_ops(
            [
                {
                    "op": "append",
                    "path": "wiki/log.md",
                    "content": (
                        f"## [{_today()}] lint | Health check\n\n"
                        f"- Ran at {_now_stamp()}\n"
                        f"- Applied {len(applied)} fix ops\n"
                    ),
                }
            ]
        )
        applied.append("append wiki/log.md")
    return {
        "summary": payload.get("summary") or "Lint complete",
        "report": payload.get("report") or payload.get("summary") or "No report",
        "applied": applied,
        "status": status(),
    }


def query(model: str, question: str, history: list[dict[str, str]] | None = None) -> dict[str, Any]:
    if not wiki_exists():
        raise RuntimeError("Wiki does not exist. Create it first.")

    for sub in ("syntheses", "gaps"):
        (WIKI_DIR / sub).mkdir(parents=True, exist_ok=True)

    pages = retrieve_relevant_pages(question)
    raw_hits = retrieve_raw_excerpts(question)
    context_parts = []
    used = 0
    for page in pages:
        block = f"\n\n---\n# FILE: {page['path']}\n{page['content']}"
        if used + len(block) > MAX_TOTAL_QUERY_CONTEXT:
            break
        context_parts.append(block)
        used += len(block)
    raw_parts = []
    for hit in raw_hits:
        block = f"\n\n---\n# FILE: {hit['path']}\n{hit['content']}"
        raw_parts.append(block)
    context = "".join(context_parts)
    raw_context = "".join(raw_parts)
    citation_paths = [p["path"] for p in pages] + [h["path"] for h in raw_hits]
    has_evidence = bool(context.strip() or raw_context.strip())

    messages: list[dict[str, str]] = [
        {
            "role": "system",
            "content": (
                "You answer ONLY from the provided wiki pages and raw source excerpts. "
                "Cite paths exactly as given (e.g. `wiki/concepts/foo.md` or `raw/Chapter1_Summary.md`).\n"
                "Return ONE JSON object:\n"
                "{\n"
                '  "summary": "one line",\n'
                '  "answer": "markdown answer grounded in the provided files",\n'
                '  "knowledge_gap": false,\n'
                '  "gap_reason": "required if knowledge_gap",\n'
                '  "save_to_wiki": true,\n'
                '  "synthesis_title": "short title if saving",\n'
                '  "used_citations": ["raw/...", "wiki/..."]\n'
                "}\n"
                "Rules:\n"
                "- Prefer quoting/paraphrasing the provided text closely.\n"
                "- If neither wiki nor raw excerpts support the answer, knowledge_gap=true "
                "and save_to_wiki=false. Do NOT invent.\n"
                "- If raw excerpts answer the question, knowledge_gap=false and cite the raw path.\n"
                "- save_to_wiki=true only for lasting grounded answers (not greetings).\n"
                "- used_citations must be a subset of provided FILE paths."
            ),
        }
    ]
    for item in (history or [])[-6:]:
        role = item.get("role")
        content = item.get("content")
        if role in {"user", "assistant"} and content:
            messages.append({"role": role, "content": content})

    messages.append(
        {
            "role": "user",
            "content": (
                f"Question: {question}\n\n"
                f"## index.md\n{_read_index()}\n\n"
                f"## Retrieved wiki pages\n{context or '_None_'}\n\n"
                f"## Raw source excerpts\n{raw_context or '_None_'}\n"
            ),
        }
    )

    raw = chat_completion(model, messages, temperature=0.1, max_tokens=1800, timeout=300, retries=0)

    knowledge_gap = False
    gap_reason = ""
    save_to_wiki = False
    synthesis_title = ""
    answer = raw
    summary = "Answer generated"
    used_citations: list[str] = []
    try:
        payload = extract_json_object(raw)
        answer = (payload.get("answer") or payload.get("summary") or raw).strip()
        summary = (payload.get("summary") or summary).strip()
        knowledge_gap = bool(payload.get("knowledge_gap"))
        gap_reason = (payload.get("gap_reason") or "").strip()
        save_to_wiki = bool(payload.get("save_to_wiki"))
        synthesis_title = (payload.get("synthesis_title") or "").strip()
        used_citations = [
            c for c in (payload.get("used_citations") or []) if isinstance(c, str) and c in citation_paths
        ]
    except LLMError:
        lower = answer.lower()
        if any(
            phrase in lower
            for phrase in (
                "don't know",
                "do not know",
                "not in the wiki",
                "no information",
                "cannot find",
                "can't find",
                "knowledge gap",
            )
        ):
            knowledge_gap = True
            gap_reason = "Model indicated missing information (non-JSON response)."

    if not has_evidence:
        knowledge_gap = True
        gap_reason = gap_reason or "No relevant wiki pages or raw excerpts were available."
        save_to_wiki = False
    elif knowledge_gap and raw_hits:
        # If raw clearly has keyword overlap, discourage false gaps unless model insisted
        # Soft correction: if answer looks empty/gap-like but raw exists, keep model decision
        # only when gap_reason is set; otherwise leave as-is.
        pass

    if not used_citations:
        used_citations = citation_paths[:6]

    # Strict save: only if grounded citations exist and not a gap
    if knowledge_gap:
        save_to_wiki = False
    elif save_to_wiki and not used_citations:
        save_to_wiki = False

    raw_answer = answer

    if knowledge_gap:
        if not gap_reason:
            gap_reason = "The knowledge base does not contain enough information to answer confidently."
        display_answer = (
            "## Knowledge gap\n\n"
            f"{gap_reason}\n\n"
            "---\n\n"
            f"{raw_answer}\n\n"
            "_This gap was logged under wiki/gaps/._"
        )
    else:
        display_answer = raw_answer

    saved_path = None
    applied: list[str] = []
    slug = _slugify(synthesis_title or question)[:60] or "query"

    if knowledge_gap:
        gap_path = _unique_wiki_md_path(f"wiki/gaps/{slug}.md")
        body = (
            f"---\n"
            f"type: knowledge_gap\n"
            f"asked: {_now_stamp()}\n"
            f"---\n\n"
            f"# Knowledge gap: {synthesis_title or question[:80]}\n\n"
            f"## Question\n\n{question}\n\n"
            f"## Gap\n\n{gap_reason}\n\n"
            f"## Model reply\n\n{raw_answer}\n\n"
            f"## Context considered\n\n"
            + ("\n".join(f"- `{p}`" for p in citation_paths) or "_None_")
            + "\n"
        )
        applied = apply_ops([{"op": "write", "path": gap_path, "content": body}])
        saved_path = gap_path
        _rebuild_index()
        applied.append("write wiki/index.md")
    elif save_to_wiki and len(raw_answer) >= 80:
        syn_path = _unique_wiki_md_path(f"wiki/syntheses/{slug}.md")
        title = synthesis_title or f"Q&A: {question[:60]}"
        body = (
            f"---\n"
            f"type: synthesis\n"
            f"asked: {_now_stamp()}\n"
            f"---\n\n"
            f"# {title}\n\n"
            f"## Question\n\n{question}\n\n"
            f"## Answer\n\n{raw_answer}\n\n"
            f"## Citations\n\n"
            + ("\n".join(f"- `{p}`" for p in used_citations) or "_None_")
            + "\n"
        )
        applied = apply_ops([{"op": "write", "path": syn_path, "content": body}])
        saved_path = syn_path
        _rebuild_index()
        applied.append("write wiki/index.md")

    try:
        apply_ops(
            [
                {
                    "op": "append",
                    "path": "wiki/log.md",
                    "content": (
                        f"## [{_today()}] query | {question[:80]}\n\n"
                        f"- Asked at {_now_stamp()}\n"
                        f"- knowledge_gap: {knowledge_gap}\n"
                        f"- saved: {saved_path or 'none'}\n"
                    ),
                }
            ]
        )
        applied.append("append wiki/log.md")
    except (ValueError, OSError):
        pass

    return {
        "summary": summary,
        "answer": display_answer,
        "citations": used_citations or citation_paths,
        "applied": applied,
        "knowledge_gap": knowledge_gap,
        "gap_reason": gap_reason,
        "saved_to_wiki": saved_path,
        "save_to_wiki": bool(saved_path) and not knowledge_gap,
    }


def _unique_wiki_md_path(rel_path: str) -> str:
    """Return a non-colliding wiki/*.md relative path."""
    path = _safe_wiki_path(rel_path)
    if not path.exists():
        return rel_path
    stem = path.stem
    parent = path.parent.relative_to(DATA_ROOT).as_posix()
    n = 2
    while True:
        candidate = f"{parent}/{stem}-{n}.md"
        if not _safe_wiki_path(candidate).exists():
            return candidate
        n += 1


def reset_wiki() -> None:
    """Destructive helper for tests — only deletes under DATA_ROOT."""
    if DATA_ROOT.exists():
        shutil.rmtree(DATA_ROOT)
