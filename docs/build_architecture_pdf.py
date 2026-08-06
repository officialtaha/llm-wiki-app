#!/usr/bin/env python3
"""Build docs/architecture.pdf with a locally drawn architecture diagram."""

from __future__ import annotations

from pathlib import Path

from fpdf import FPDF
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
PNG = DOCS / "architecture-diagram.png"
PDF = DOCS / "architecture.pdf"


def draw_diagram(out: Path) -> None:
    w, h = 1100, 620
    img = Image.new("RGB", (w, h), "#f7f7f5")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 16)
        font_b = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 15)
        font_s = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 13)
    except OSError:
        font = font_b = font_s = ImageFont.load_default()

    def box(xy, text, fill, outline="#333333"):
        x1, y1, x2, y2 = xy
        draw.rounded_rectangle(xy, radius=12, fill=fill, outline=outline, width=2)
        # center-ish text
        bbox = draw.textbbox((0, 0), text, font=font_b)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text(((x1 + x2 - tw) / 2, (y1 + y2 - th) / 2), text, fill="#111111", font=font_b)

    def arrow(a, b):
        draw.line([a, b], fill="#444444", width=3)
        # simple arrowhead
        x0, y0 = a
        x1, y1 = b
        draw.polygon([(x1, y1), (x1 - 10, y1 - 6), (x1 - 10, y1 + 6)], fill="#444444")

    # Left to right layout
    box((40, 250, 220, 340), "Browser UI", "#d6eaf8")
    box((280, 250, 470, 340), "Flask app.py", "#fdebd0")
    box((530, 140, 760, 230), "wiki_engine.py", "#d5f5e3")
    box((530, 300, 760, 390), "llm_client.py", "#e8daef")
    box((820, 60, 1060, 140), "data/raw/", "#fcf3cf")
    box((820, 170, 1060, 250), "data/wiki/", "#fcf3cf")
    box((820, 280, 1060, 360), "SCHEMA / llm-wiki", "#fcf3cf")
    box((820, 430, 1060, 520), "hiperc2 /v1 API", "#f5b7b1")
    box((820, 540, 1060, 600), "Karpathy gist", "#f5b7b1")

    arrow((220, 295), (280, 295))
    arrow((470, 280), (530, 190))
    arrow((470, 310), (530, 345))
    arrow((760, 185), (820, 100))
    arrow((760, 200), (820, 210))
    arrow((760, 215), (820, 320))
    arrow((760, 345), (820, 475))
    # create wiki to gist
    draw.line([(645, 230), (645, 570), (820, 570)], fill="#444444", width=2)

    draw.text((40, 30), "LLM Wiki App - High-Level Architecture", fill="#111", font=font_b)
    draw.text((40, 60), "Local markdown KB + remote OpenAI-compatible LLM", fill="#555", font=font_s)
    draw.text((40, 520), "Solid boxes = app modules / storage", fill="#555", font=font_s)
    draw.text((40, 545), "Red-tint boxes = external services", fill="#555", font=font_s)

    img.save(out)


def build_pdf() -> None:
    draw_diagram(PNG)

    modules = [
        ("Browser UI", "Chat client: model picker, attach/compile/lint/clean, wiki sidebar."),
        ("Flask app.py", "HTTP routes and JSON API; serves the page."),
        ("wiki_engine.py", "KB lifecycle: create, attach, compile, query, lint, file I/O."),
        ("llm_client.py", "Calls hiperc2 /v1 models and chat completions."),
        ("data/raw/", "Immutable uploaded sources (txt/md/pdf)."),
        ("data/wiki/", "Compiled markdown knowledge base."),
        ("hiperc2 API", "Remote LLM host for chat/lint/polish."),
        ("Karpathy gist", "Reference pattern fetched on Create Wiki."),
    ]
    flows = [
        "Create wiki: UI -> Flask -> engine creates folders + schema; may fetch gist.",
        "Attach: upload saved to raw/ plus pending stub in wiki/sources/.",
        "Compile: materialize rich wiki pages from raw/ (optional LLM entity polish).",
        "Chat: retrieve wiki + raw excerpts -> llm_client -> hiperc2; may write syntheses/gaps.",
        "Lint: wiki context sent to hiperc2; optional file updates.",
        "Browse: page list/content via Flask without calling the LLM.",
    ]

    pdf = FPDF(format="letter", unit="mm")
    pdf.set_margins(18, 18, 18)
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 16)
    pdf.multi_cell(0, 8, "LLM Wiki App - High-Level Architecture")
    pdf.ln(2)
    pdf.set_font("Helvetica", "", 11)
    pdf.multi_cell(
        0,
        5,
        "Karpathy-style knowledge base as a Flask chat UI: attach sources, compile a "
        "markdown wiki, ask grounded questions, file answers/gaps back to disk.",
    )
    pdf.ln(4)

    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 7, "Architecture diagram", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(1)
    pdf.image(str(PNG), x=pdf.l_margin, w=pdf.epw)
    pdf.add_page()

    pdf.set_x(pdf.l_margin)
    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 7, "Main modules", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(1)
    pdf.set_font("Helvetica", "", 10)
    for name, desc in modules:
        pdf.set_x(pdf.l_margin)
        pdf.set_font("Helvetica", "B", 10)
        pdf.multi_cell(pdf.epw, 5, f"- {name}")
        pdf.set_x(pdf.l_margin)
        pdf.set_font("Helvetica", "", 10)
        pdf.multi_cell(pdf.epw, 5, f"  {desc}")
        pdf.ln(1)

    pdf.ln(2)
    pdf.set_x(pdf.l_margin)
    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 7, "Main data flows", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(1)
    pdf.set_font("Helvetica", "", 10)
    for i, line in enumerate(flows, 1):
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(pdf.epw, 5, f"{i}. {line}")
        pdf.ln(1)

    pdf.ln(2)
    pdf.set_x(pdf.l_margin)
    pdf.set_font("Helvetica", "I", 10)
    pdf.multi_cell(pdf.epw, 5, "No database - persistence is the local markdown tree under data/.")

    pdf.output(str(PDF))
    print(f"Wrote {PDF}")
    print(f"Wrote {PNG}")


if __name__ == "__main__":
    build_pdf()
