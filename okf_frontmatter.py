"""OKF v0.2 frontmatter parse/serialize helpers for the wiki bundle."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

OKF_VERSION = "0.2"
OKF_SPEC_URL = (
    "https://raw.githubusercontent.com/GoogleCloudPlatform/"
    "knowledge-catalog/main/okf/SPEC.md"
)

RESERVED_NAMES = frozenset({"index.md", "log.md"})

TYPE_BY_DIR = {
    "sources": "Source",
    "entities": "Entity",
    "concepts": "Concept",
    "syntheses": "Synthesis",
    "gaps": "Gap",
}

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_stamp(stamp: str) -> str:
    """Best-effort normalize 'YYYY-MM-DD HH:MM:SS UTC' → ISO-ish UTC."""
    s = stamp.strip()
    if s.endswith(" UTC"):
        s = s[: -len(" UTC")] + "Z"
    if " " in s and "T" not in s:
        date, rest = s.split(" ", 1)
        s = f"{date}T{rest}"
    if s.endswith("Z") and "T" not in s:
        pass
    return s


def split_frontmatter(text: str) -> tuple[dict[str, Any] | None, str]:
    """Return (meta, body). meta is None if no frontmatter block."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return None, text
    raw = match.group(1)
    try:
        meta = yaml.safe_load(raw)
    except yaml.YAMLError:
        return None, text
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        return None, text
    return meta, text[match.end() :]


def dump_frontmatter(meta: dict[str, Any], body: str) -> str:
    """Serialize YAML frontmatter + body. Preserves unknown keys."""
    yaml_text = yaml.safe_dump(
        meta,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    ).strip()
    body = body.lstrip("\n")
    if body and not body.endswith("\n"):
        body += "\n"
    return f"---\n{yaml_text}\n---\n\n{body}"


def infer_type_from_path(rel_wiki_path: str) -> str | None:
    """Infer OKF type from wiki-relative path like concepts/foo.md."""
    cleaned = rel_wiki_path.replace("\\", "/").lstrip("/")
    if cleaned.startswith("wiki/"):
        cleaned = cleaned[5:]
    parts = cleaned.split("/")
    if len(parts) >= 2 and parts[0] in TYPE_BY_DIR:
        return TYPE_BY_DIR[parts[0]]
    return None


def is_reserved(path: Path | str) -> bool:
    name = Path(path).name
    return name in RESERVED_NAMES


def normalize_legacy_meta(meta: dict[str, Any], *, page_type: str | None) -> dict[str, Any]:
    """Upgrade legacy frontmatter toward OKF v0.2 without dropping keys."""
    out = dict(meta)
    legacy_type = out.get("type")
    if isinstance(legacy_type, str):
        lt = legacy_type.strip().lower()
        if lt in {"knowledge_gap", "gap"}:
            out["type"] = "Gap"
        elif lt == "synthesis":
            out["type"] = "Synthesis"
        elif lt == "source":
            out["type"] = "Source"
        elif lt in {"entity", "concept"}:
            out["type"] = lt.capitalize()
        # else keep producer string as-is if already Title Case / descriptive
    if not out.get("type") and page_type:
        out["type"] = page_type

    # Map flat source string → OKF sources[] if missing
    if "sources" not in out and isinstance(out.get("source"), str) and out["source"].strip():
        src_name = out["source"].strip()
        out["sources"] = [
            {
                "id": "raw",
                "resource": f"../raw/{src_name}",
            }
        ]

    gen = out.get("generated")
    if isinstance(gen, dict) and isinstance(gen.get("at"), str):
        gen = dict(gen)
        at = str(gen["at"])
        # Repair prior bug: "2026-08-05T12:31:06TUTC"
        if at.endswith("TUTC"):
            at = at[: -len("TUTC")] + "Z"
        gen["at"] = _normalize_stamp(at)
        out["generated"] = gen
    elif "generated" not in out:
        at = out.get("compiled") or out.get("asked") or out.get("timestamp")
        if isinstance(at, str) and at.strip():
            out["generated"] = {
                "by": "process:llm-wiki-app",
                "at": _normalize_stamp(at.strip()),
            }
        else:
            out["generated"] = {
                "by": "process:llm-wiki-app",
                "at": now_iso(),
            }

    return out


def ensure_page_frontmatter(text: str, *, rel_wiki_path: str) -> str:
    """Ensure non-reserved pages have OKF-conformant frontmatter with type."""
    name = Path(rel_wiki_path).name
    if name in RESERVED_NAMES:
        if name == "index.md" and Path(rel_wiki_path).parent.name in {"wiki", "."}:
            meta, body = split_frontmatter(text)
            if meta is None:
                meta = {}
            meta["okf_version"] = OKF_VERSION
            # Root index may only carry okf_version per OKF §8 / §12
            return dump_frontmatter({"okf_version": OKF_VERSION}, body if meta else text)
        return text

    meta, body = split_frontmatter(text)
    page_type = infer_type_from_path(rel_wiki_path)
    if meta is None:
        meta = {}
        # Prefer first H1 as title
        title = None
        for line in body.splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
        if title:
            meta["title"] = title
        if page_type:
            meta["type"] = page_type
        meta["generated"] = {"by": "process:llm-wiki-app", "at": now_iso()}
    else:
        meta = normalize_legacy_meta(meta, page_type=page_type)
        if not meta.get("type") and page_type:
            meta["type"] = page_type
        if not meta.get("title"):
            for line in body.splitlines():
                if line.startswith("# "):
                    meta["title"] = line[2:].strip()
                    break

    return dump_frontmatter(meta, body)


def migrate_wiki_tree(wiki_dir: Path) -> list[str]:
    """Rewrite all wiki markdown files with OKF frontmatter. Returns changed paths."""
    changed: list[str] = []
    if not wiki_dir.is_dir():
        return changed
    for path in sorted(wiki_dir.rglob("*.md")):
        rel = path.relative_to(wiki_dir).as_posix()
        original = path.read_text(encoding="utf-8", errors="replace")
        # Root index: only okf_version frontmatter
        if rel == "index.md":
            meta, body = split_frontmatter(original)
            body_text = body if meta is not None else original
            updated = dump_frontmatter({"okf_version": OKF_VERSION}, body_text)
        elif path.name == "log.md":
            updated = original  # reserved; no type
        else:
            updated = ensure_page_frontmatter(original, rel_wiki_path=rel)
        if updated != original:
            path.write_text(updated, encoding="utf-8")
            changed.append(rel)
    return changed
