#!/usr/bin/env python3
"""One-off: rewrite generated.at on all non-reserved wiki pages to server UTC now."""

from __future__ import annotations

import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))

from okf_frontmatter import dump_frontmatter, is_reserved, now_iso, split_frontmatter  # noqa: E402

WIKI = APP_ROOT / "data" / "wiki"


def main() -> int:
    stamp = now_iso()
    changed: list[str] = []
    for path in sorted(WIKI.rglob("*.md")):
        if is_reserved(path.name):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        meta, body = split_frontmatter(text)
        if meta is None:
            meta = {}
            body = text
        gen = dict(meta["generated"]) if isinstance(meta.get("generated"), dict) else {}
        old = gen.get("at")
        gen["at"] = stamp
        gen.setdefault("by", "process:llm-wiki-app")
        meta["generated"] = gen
        updated = dump_frontmatter(meta, body)
        if updated != text:
            path.write_text(updated, encoding="utf-8")
            rel = path.relative_to(WIKI).as_posix()
            changed.append(f"{rel}: {old!r} -> {stamp!r}")
    print(f"stamped {len(changed)} pages with generated.at={stamp}")
    for line in changed:
        print(" ", line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
