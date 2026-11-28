"""Generate Praj_Document_Intelligence_Project_Book.docx from its markdown source.

Usage:
    python generate_book_docx.py

Reads:   Praj_Document_Intelligence_Project_Book.md
Writes:  Praj_Document_Intelligence_Project_Book.docx
Embeds:  any PNG referenced via ![alt](_media/...png) from the markdown
"""
from pathlib import Path
import re
from docx import Document
from docx.shared import Inches

HERE = Path(__file__).parent
SRC = HERE / "Praj_Document_Intelligence_Project_Book.md"
OUT = HERE / "Praj_Document_Intelligence_Project_Book.docx"

HEADING_RE = re.compile(r"^(#{1,3})\s+(.*)$")
BULLET_RE = re.compile(r"^-\s+(.*)$")
NUMBERED_RE = re.compile(r"^(\d+)\.\s+(.*)$")
IMAGE_RE = re.compile(r"^!\[([^\]]*)\]\(([^)]+)\)\s*$")
HR_RE = re.compile(r"^---+\s*$")
BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
ITALIC_RE = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")
CODE_RE = re.compile(r"`([^`]+)`")


def add_runs_with_inline_formatting(paragraph, text):
    """Split text on **bold**, *italic*, `code` and add runs with the matching formatting."""
    # Build a list of (text, bold, italic, code) tuples by walking through tokens.
    tokens = []
    i = 0
    while i < len(text):
        for pattern, kind in ((BOLD_RE, "bold"), (ITALIC_RE, "italic"), (CODE_RE, "code")):
            m = pattern.match(text, i)
            if m:
                tokens.append((m.group(1), kind))
                i = m.end()
                break
        else:
            # Collect plain text until next marker
            j = i
            while j < len(text):
                for pattern in (BOLD_RE, ITALIC_RE, CODE_RE):
                    if pattern.match(text, j):
                        break
                else:
                    j += 1
                    continue
                break
            tokens.append((text[i:j], "plain"))
            i = j
    for chunk, kind in tokens:
        if not chunk:
            continue
        r = paragraph.add_run(chunk)
        if kind == "bold":
            r.bold = True
        elif kind == "italic":
            r.italic = True
        elif kind == "code":
            r.font.name = "Consolas"


def generate():
    md = SRC.read_text(encoding="utf-8")
    doc = Document()

    lines = md.splitlines()
    i = 0
    buffer = []

    def flush_para():
        if not buffer:
            return
        text = " ".join(s.strip() for s in buffer).strip()
        buffer.clear()
        if not text:
            return
        p = doc.add_paragraph()
        add_runs_with_inline_formatting(p, text)

    while i < len(lines):
        line = lines[i]
        stripped = line.rstrip()

        if not stripped.strip():
            flush_para()
            i += 1
            continue

        if HR_RE.match(stripped):
            flush_para()
            i += 1
            continue

        m = HEADING_RE.match(stripped)
        if m:
            flush_para()
            level = len(m.group(1))
            doc.add_heading(m.group(2).strip(), level=min(level, 3))
            i += 1
            continue

        m = IMAGE_RE.match(stripped)
        if m:
            flush_para()
            alt, rel = m.group(1), m.group(2)
            img_path = (HERE / rel).resolve()
            if img_path.exists():
                try:
                    doc.add_picture(str(img_path), width=Inches(6.0))
                    cap = doc.add_paragraph()
                    cap_run = cap.add_run(alt)
                    cap_run.italic = True
                except Exception as e:
                    doc.add_paragraph(f"[Image not embedded: {rel} — {e}]")
            else:
                doc.add_paragraph(f"[Missing image: {rel}]")
            i += 1
            continue

        m = BULLET_RE.match(stripped)
        if m:
            flush_para()
            p = doc.add_paragraph(style="List Paragraph")
            p.add_run("•  ")
            add_runs_with_inline_formatting(p, m.group(1))
            i += 1
            continue

        m = NUMBERED_RE.match(stripped)
        if m:
            flush_para()
            p = doc.add_paragraph(style="List Paragraph")
            p.add_run(f"{m.group(1)}.  ")
            add_runs_with_inline_formatting(p, m.group(2))
            i += 1
            continue

        buffer.append(stripped)
        i += 1

    flush_para()
    doc.save(OUT)
    print(f"Wrote {OUT}")


if __name__ == "__main__":
    generate()
