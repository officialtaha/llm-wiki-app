"""Agent toolbox: thin wrappers over wiki_engine + OKF lint + data git commit.

Slice existing logic; do not reimplement retrieval/path safety.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import date
from pathlib import Path
from typing import Any, Callable

import wiki_engine
from okf_frontmatter import (
    OKF_VERSION,
    RESERVED_NAMES,
    split_frontmatter,
)

DATA_ROOT = wiki_engine.DATA_ROOT
WIKI_DIR = wiki_engine.WIKI_DIR
RAW_DIR = wiki_engine.RAW_DIR

_WIKILINK_RE = re.compile(r"\[\[[^\]]+\]\]")
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")


def _normalize_wiki_rel(path: str) -> str:
    cleaned = (path or "").replace("\\", "/").strip()
    # Strip accidental absolute / OS paths models invent (e.g. /Users/.../wiki/index.md)
    if cleaned.startswith("/"):
        lower = cleaned.lower()
        marker = "/wiki/"
        idx = lower.rfind(marker)
        if idx != -1:
            cleaned = "wiki/" + cleaned[idx + len(marker) :]
        else:
            cleaned = cleaned.lstrip("/")
    if cleaned.startswith("data/"):
        cleaned = cleaned[len("data/") :]
    # Drop drive-like or home prefixes that slipped through
    for junk in ("Users/", "home/", "Documents/"):
        if junk in cleaned and not cleaned.startswith("wiki/"):
            # take from last wiki/ if present
            li = cleaned.replace("\\", "/").rfind("wiki/")
            if li != -1:
                cleaned = cleaned[li:]
            break
    if not cleaned.startswith("wiki/"):
        cleaned = f"wiki/{cleaned}"
    # Collapse accidental wiki/Users/.../wiki/foo → wiki/foo
    while "wiki/" in cleaned[5:]:
        cleaned = "wiki/" + cleaned.rsplit("wiki/", 1)[-1]
    return cleaned


def _normalize_raw_rel(path: str) -> str:
    cleaned = (path or "").replace("\\", "/").strip().lstrip("/")
    if cleaned.startswith("data/"):
        cleaned = cleaned[len("data/") :]
    if cleaned.startswith("raw/"):
        return cleaned
    return f"raw/{cleaned}"


def tool_list_pages() -> dict[str, Any]:
    pages = wiki_engine.list_pages()
    return {"ok": True, "pages": pages, "count": len(pages)}


def tool_read_page(path: str) -> dict[str, Any]:
    rel = _normalize_wiki_rel(path)
    if not rel.startswith("wiki/") or ".." in rel.split("/"):
        raise ValueError(f"read_page only allows wiki/ paths; got {path!r}")
    # Reuse engine read after validating via wiki path helper
    wiki_engine._safe_wiki_path(rel)
    return wiki_engine.read_page(rel)


def _stamp_generated_at(rel: str, content: str) -> str:
    """Force generated.at to real server UTC on every non-reserved write."""
    from okf_frontmatter import dump_frontmatter, is_reserved, now_iso, split_frontmatter

    name = Path(rel).name
    if is_reserved(name):
        return content
    meta, body = split_frontmatter(content)
    if meta is None:
        meta = {}
        body = content
    gen = dict(meta["generated"]) if isinstance(meta.get("generated"), dict) else {}
    gen["at"] = now_iso()
    gen.setdefault("by", "agent/llm-wiki")
    meta["generated"] = gen
    return dump_frontmatter(meta, body)


def tool_write_page(path: str, content: str) -> dict[str, Any]:
    """Write a wiki page. Hard-rejects any path outside wiki/ (including raw/)."""
    rel = _normalize_wiki_rel(path)
    # Explicit hard rejects before engine helper
    if not rel.startswith("wiki/"):
        raise ValueError(f"write_page hard-rejects path outside wiki/: {path!r}")
    if rel.startswith("raw/") or "/raw/" in rel or rel == "raw":
        raise ValueError("write_page hard-rejects raw/; sources are immutable")
    if ".." in rel.split("/"):
        raise ValueError(f"write_page rejects path traversal: {path!r}")
    if not isinstance(content, str):
        content = str(content)

    content = _stamp_generated_at(rel, content)
    target = wiki_engine._safe_wiki_path(rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return {
        "ok": True,
        "path": rel,
        "bytes": len(content.encode("utf-8")),
        "summary": f"wrote {rel} ({len(content)} chars)",
    }


def tool_search_wiki(query: str, top_k: int = 6) -> dict[str, Any]:
    hits = wiki_engine.retrieve_relevant_pages(query, top_k=top_k)
    return {
        "ok": True,
        "query": query,
        "hits": [{"path": h["path"], "excerpt": h["content"][:2000]} for h in hits],
        "count": len(hits),
    }


def tool_read_source(path: str) -> dict[str, Any]:
    rel = _normalize_raw_rel(path)
    if not rel.startswith("raw/") or ".." in rel.split("/"):
        raise ValueError(f"read_source only allows raw/ paths; got {path!r}")
    target = wiki_engine._safe_data_path(rel)
    if not str(target.resolve()).startswith(str(RAW_DIR.resolve())):
        raise ValueError(f"read_source path escapes raw/: {path!r}")
    if not target.is_file():
        raise FileNotFoundError(rel)
    text = target.read_text(encoding="utf-8", errors="replace")
    return {
        "path": rel,
        "title": target.stem,
        "content": text,
        "bytes": target.stat().st_size,
    }


def _resolve_bundle_link(from_rel: str, target: str) -> Path | None:
    """Resolve markdown link target relative to wiki bundle. Skip external URLs."""
    t = target.strip()
    if not t or t.startswith("#") or "://" in t or t.startswith("mailto:"):
        return None
    t = t.split("#", 1)[0].split("?", 1)[0]
    if not t:
        return None
    if t.startswith("/"):
        # Bundle-absolute from wiki root
        return (WIKI_DIR / t.lstrip("/")).resolve()
    base = (DATA_ROOT / from_rel).parent
    return (base / t).resolve()


def tool_lint_page(path: str | None = None) -> dict[str, Any]:
    """OKF v0.2 lint. path=None lints all wiki pages."""
    if path:
        rels = [_normalize_wiki_rel(path)]
        wiki_engine._safe_wiki_path(rels[0])
    else:
        rels = [p["path"] for p in wiki_engine.list_pages()]

    results: list[dict[str, Any]] = []
    error_count = 0
    warn_count = 0
    today = date.today()

    for rel in rels:
        page_path = DATA_ROOT / rel
        entry: dict[str, Any] = {"path": rel, "errors": [], "warnings": []}
        if not page_path.is_file():
            entry["errors"].append("file not found")
            error_count += 1
            results.append(entry)
            continue

        text = page_path.read_text(encoding="utf-8", errors="replace")
        name = page_path.name
        meta, body = split_frontmatter(text)

        if name in RESERVED_NAMES:
            if name == "index.md" and page_path.parent.resolve() == WIKI_DIR.resolve():
                if meta is None:
                    entry["warnings"].append("root index.md missing okf_version frontmatter")
                else:
                    ver = str(meta.get("okf_version", "")).strip().strip("\"'")
                    if ver != OKF_VERSION:
                        entry["warnings"].append(
                            f"root index okf_version is {ver!r}, pinned is {OKF_VERSION!r}"
                        )
                    extra = set(meta.keys()) - {"okf_version"}
                    if extra:
                        entry["warnings"].append(
                            f"root index frontmatter has non-okf_version keys: {sorted(extra)}"
                        )
            # log.md: no type required
        else:
            if meta is None:
                entry["errors"].append("missing or unparseable YAML frontmatter")
            else:
                typ = meta.get("type")
                if not isinstance(typ, str) or not typ.strip():
                    entry["errors"].append("required frontmatter field type is missing or empty")
                for rec in ("title", "description", "tags"):
                    if rec not in meta:
                        entry["warnings"].append(f"recommended field missing: {rec}")
                if "sources" not in meta:
                    entry["warnings"].append("recommended field missing: sources")
                elif not isinstance(meta.get("sources"), list):
                    entry["warnings"].append("sources should be a list of objects (OKF §5.1)")
                stale = meta.get("stale_after")
                if isinstance(stale, str) and re.match(r"^\d{4}-\d{2}-\d{2}$", stale):
                    if today >= date.fromisoformat(stale):
                        entry["warnings"].append(f"page is stale (stale_after={stale})")

        if _WIKILINK_RE.search(text):
            entry["warnings"].append("Obsidian [[wikilinks]] found; use OKF markdown links")

        wiki_root = WIKI_DIR.resolve()
        for match in _MD_LINK_RE.finditer(body if meta is not None else text):
            target = match.group(1).strip()
            resolved = _resolve_bundle_link(rel, target)
            if resolved is None:
                continue
            if not str(resolved).startswith(str(wiki_root)):
                continue
            if not resolved.is_file():
                entry["warnings"].append(f"broken link: {target}")

        error_count += len(entry["errors"])
        warn_count += len(entry["warnings"])
        results.append(entry)

    return {
        "ok": error_count == 0,
        "okf_version_pinned": OKF_VERSION,
        "pages_linted": len(results),
        "error_count": error_count,
        "warning_count": warn_count,
        "results": results,
        "summary": f"linted {len(results)} pages: {error_count} errors, {warn_count} warnings",
    }


def tool_git_commit(message: str) -> dict[str, Any]:
    """Commit all changes in the nested data/ git repo. No global git config writes."""
    msg = (message or "").strip()
    if not msg:
        raise ValueError("git_commit requires a non-empty message")

    data_git = DATA_ROOT / ".git"
    if not data_git.is_dir():
        raise RuntimeError("data/ is not a git repository; run Phase 1 baseline first")

    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Mian")
    env.setdefault("GIT_AUTHOR_EMAIL", "officialtaha100@gmail.com")
    env.setdefault("GIT_COMMITTER_NAME", env["GIT_AUTHOR_NAME"])
    env.setdefault("GIT_COMMITTER_EMAIL", env["GIT_AUTHOR_EMAIL"])

    def run(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            args,
            cwd=str(DATA_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    add = run(["git", "add", "-A"])
    if add.returncode != 0:
        raise RuntimeError(f"git add failed: {add.stderr.strip() or add.stdout.strip()}")

    status = run(["git", "status", "--porcelain"])
    if not status.stdout.strip():
        return {
            "ok": True,
            "committed": False,
            "summary": "nothing to commit",
            "message": msg,
        }

    commit = run(["git", "commit", "-m", msg])
    if commit.returncode != 0:
        raise RuntimeError(
            f"git commit failed: {commit.stderr.strip() or commit.stdout.strip()}"
        )

    head = run(["git", "rev-parse", "--short", "HEAD"])
    sha = head.stdout.strip() if head.returncode == 0 else ""
    return {
        "ok": True,
        "committed": True,
        "sha": sha,
        "message": msg,
        "summary": f"committed {sha}: {msg}" if sha else f"committed: {msg}",
    }


# OpenAI-compatible tool definitions for the agent loop (Phase 3).
TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_pages",
            "description": "List all markdown pages under wiki/ with path and title.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_page",
            "description": "Read a wiki page by path (must be under wiki/).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Path like wiki/concepts/foo.md or concepts/foo.md",
                    }
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_page",
            "description": (
                "Create or overwrite a page under wiki/ only. "
                "Hard-rejects raw/ and any path outside wiki/."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "wiki/.../.md path"},
                    "content": {"type": "string", "description": "Full markdown file contents"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_wiki",
            "description": "Keyword search over wiki pages; returns top matching excerpts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_source",
            "description": "Read-only access to an immutable raw/ source file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Path like raw/Chapter1_Summary.md",
                    }
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lint_page",
            "description": (
                "Validate OKF v0.2 frontmatter/links for one wiki path, "
                "or all pages if path is omitted."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Optional wiki path; omit to lint entire bundle",
                    }
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_commit",
            "description": "Commit pending changes in the nested data/ git repository.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "Commit message, e.g. ingest: file.md, updated N pages, M conflicts flagged",
                    }
                },
                "required": ["message"],
                "additionalProperties": False,
            },
        },
    },
]

_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "list_pages": lambda **_: tool_list_pages(),
    "read_page": lambda **kwargs: tool_read_page(kwargs["path"]),
    "write_page": lambda **kwargs: tool_write_page(kwargs["path"], kwargs["content"]),
    "search_wiki": lambda **kwargs: tool_search_wiki(
        kwargs["query"], int(kwargs.get("top_k") or 6)
    ),
    "read_source": lambda **kwargs: tool_read_source(kwargs["path"]),
    "lint_page": lambda **kwargs: tool_lint_page(kwargs.get("path")),
    "git_commit": lambda **kwargs: tool_git_commit(kwargs["message"]),
}


def execute_tool(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dispatch a tool by name. Returns a result dict; never raises for unknown→error dict."""
    args = dict(args or {})
    # Compatibility: models invent "append"; implement via read+write under wiki/ only.
    if name == "append":
        path = str(args.get("path") or "")
        chunk = args.get("content")
        if chunk is None:
            chunk = ""
        try:
            existing = ""
            try:
                existing = tool_read_page(path).get("content") or ""
            except FileNotFoundError:
                existing = ""
            if existing and not existing.endswith("\n"):
                existing += "\n"
            merged = existing + str(chunk)
            if not merged.endswith("\n"):
                merged += "\n"
            result = tool_write_page(path, merged)
            result = dict(result)
            result["summary"] = f"append→write {result.get('path', path)}"
            return result
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc), "summary": f"append failed: {exc}"}

    handler = _HANDLERS.get(name)
    if handler is None:
        return {"ok": False, "error": f"unknown tool: {name}"}
    try:
        result = handler(**args)
        if "summary" not in result:
            result = dict(result)
            result["summary"] = f"{name} ok"
        return result
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "summary": f"{name} failed: {exc}"}


def tool_result_summary(result: dict[str, Any]) -> str:
    if not isinstance(result, dict):
        return str(result)[:500]
    if result.get("summary"):
        return str(result["summary"])[:500]
    return json.dumps(result, ensure_ascii=False)[:500]
