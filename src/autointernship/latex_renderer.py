"""Real LaTeX (MiKTeX pdfLaTeX) + Jinja2 + PyMuPDF resume renderer with automatic 1-page fill tuning."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pymupdf as fitz
from jinja2 import Environment, FileSystemLoader

from autointernship.config import Settings

DANGEROUS_TEX_CMDS_RE = re.compile(
    r"\\(?:write18|immediate|input|include|openout|openin|read|newwrite|catcode|def|let|expandafter)\b",
    re.I,
)

UNICODE_REPLACEMENTS = {
    "\u2013": "--",      # en-dash
    "\u2014": "---",     # em-dash
    "\u2018": "`",       # left single quote
    "\u2019": "'",       # right single quote / apostrophe
    "\u201c": "``",      # left double quote
    "\u201d": "''",      # right double quote
    "\u2011": "-",       # non-breaking hyphen
    "\u2010": "-",       # hyphen
    "\u2212": "-",       # minus sign
    "\u00a0": " ",       # nbsp
    "\u20b9": "Rs. ",    # Indian Rupee symbol
    "\u2022": "*",       # bullet
    "\u2192": "->",      # arrow
    "\u2265": ">=",      # >=
    "\u2264": "<=",      # <=
    "\u00d7": "x",       # times
}


def escape_latex(value: Any) -> str:
    """Strictly sanitize external/content text for LaTeX: strip backslashes & unsafe commands, escape specials."""
    if value is None:
        return ""
    s = str(value)
    s = DANGEROUS_TEX_CMDS_RE.sub("", s)
    for src, dst in UNICODE_REPLACEMENTS.items():
        s = s.replace(src, dst)
    # Prompt rule: strip backslashes so raw commands can never be injected from JD/LLM/external data
    s = s.replace("\\", "")
    # Protect ASCII hyphenated `--` / `---` already introduced while escaping specials
    s = s.replace("{", "\\{").replace("}", "\\}")
    s = s.replace("&", "\\&")
    s = s.replace("%", "\\%")
    s = s.replace("$", "\\$")
    s = s.replace("#", "\\#")
    s = s.replace("_", "\\_")
    s = s.replace("~", "\\textasciitilde{}")
    s = s.replace("^", "\\textasciicircum{}")
    return re.sub(r"[ \t]+", " ", s).strip()


def escape_latex_url(url: Any) -> str:
    """Allow only safe http/https/mailto URLs and escape LaTeX-active URL chars."""
    u = str(url or "").strip()
    if not re.match(r"^(?:https?://|mailto:)", u, re.I):
        return ""
    u = DANGEROUS_TEX_CMDS_RE.sub("", u).replace("\\", "")
    for ch in ("#", "%", "&", "_", "{", "}"):
        u = u.replace(ch, f"\\{ch}")
    return u


def resolve_pdflatex(settings: Settings | None = None) -> str:
    """Find pdflatex.exe using configured PDFLATEX_PATH, PATH, or standard MiKTeX install folders."""
    s = settings or Settings()
    candidates: list[str] = []
    if getattr(s, "pdflatex_path", ""):
        candidates.append(s.pdflatex_path)
    env_p = os.getenv("PDFLATEX_PATH", "").strip()
    if env_p:
        candidates.append(env_p)
    found = shutil.which("pdflatex")
    if found:
        candidates.append(found)

    local_app = os.getenv("LOCALAPPDATA", "")
    prog_files = os.getenv("ProgramFiles", "C:\\Program Files")
    user_home = str(Path.home())
    standard_bins = [
        Path(local_app) / "Programs" / "MiKTeX" / "miktex" / "bin" / "x64" / "pdflatex.exe",
        Path(user_home) / "AppData" / "Local" / "Programs" / "MiKTeX" / "miktex" / "bin" / "x64" / "pdflatex.exe",
        Path(prog_files) / "MiKTeX" / "miktex" / "bin" / "x64" / "pdflatex.exe",
        Path("C:/Program Files/MiKTeX/miktex/bin/x64/pdflatex.exe"),
    ]
    candidates.extend(str(p) for p in standard_bins)

    for cand in candidates:
        if cand and Path(cand).is_file():
            # Preserve symlink filename (on Linux /usr/bin/pdflatex -> pdftex selects format via argv[0])
            return os.path.abspath(str(cand))
    raise FileNotFoundError(
        "pdflatex.exe not found. Install MiKTeX (`winget install MiKTeX.MiKTeX`) or set PDFLATEX_PATH in .env."
    )


def get_pdflatex_version(pdflatex_exe: str) -> str:
    r = subprocess.run([pdflatex_exe, "--version"], capture_output=True, text=True, timeout=15)
    first_line = (r.stdout or r.stderr or "").splitlines()[0] if (r.stdout or r.stderr) else ""
    return first_line.strip()


def compile_latex_to_pdf(
    tex_source: str,
    pdf_out: Path,
    tex_out: Path | None = None,
    pdflatex_exe: str | None = None,
    timeout_seconds: int = 60,
) -> Path:
    """Write .tex, compile inside a temporary folder with strict flags, copy PDF, and clean up aux files."""
    exe = pdflatex_exe or resolve_pdflatex()
    pdf_out = Path(pdf_out)
    pdf_out.parent.mkdir(parents=True, exist_ok=True)
    if tex_out is not None:
        tex_out = Path(tex_out)
        tex_out.parent.mkdir(parents=True, exist_ok=True)
        tex_out.write_text(tex_source, encoding="utf-8")

    # Ensure MiKTeX automatic on-the-fly package installation never pops a GUI prompt
    env = os.environ.copy()
    env["MIKTEX_AUTOINSTALL"] = "1"
    exe_dir = str(Path(exe).parent)
    if exe_dir not in env.get("PATH", ""):
        env["PATH"] = f"{exe_dir}{os.pathsep}{env.get('PATH', '')}"

    with tempfile.TemporaryDirectory(prefix="autointern_tex_") as tmp_dir:
        tmp = Path(tmp_dir)
        job_tex = tmp / "resume.tex"
        job_tex.write_text(tex_source, encoding="utf-8")
        cmd = [
            exe,
            "-interaction=nonstopmode",
            "-halt-on-error",
            "-no-shell-escape",
            f"-output-directory={tmp}",
            str(job_tex),
        ]
        # Two passes ensure hyperref / \hfill geometry settle cleanly
        last_proc: subprocess.CompletedProcess[str] | None = None
        for _ in range(2):
            run_kw: dict[str, Any] = {
                "cwd": str(tmp),
                "env": env,
                "stdin": subprocess.DEVNULL,
                "capture_output": True,
                "text": True,
                "timeout": timeout_seconds,
            }
            if os.name == "nt":
                run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            last_proc = subprocess.run(cmd, **run_kw)
            if last_proc.returncode != 0:
                log_path = tmp / "resume.log"
                log_tail = ""
                if log_path.exists():
                    lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                    log_tail = "\n".join(lines[-35:])
                raise RuntimeError(
                    f"pdflatex failed (exit={last_proc.returncode}):\n"
                    f"{(last_proc.stdout + last_proc.stderr)[-1200:]}\n{log_tail}"
                )

        compiled_pdf = tmp / "resume.pdf"
        if not compiled_pdf.exists():
            raise RuntimeError("pdflatex reported success but resume.pdf was not produced.")
        shutil.copy2(compiled_pdf, pdf_out)

    # Remove any stray aux files in pdf_out.parent if any ever existed
    for ext in (".aux", ".log", ".out", ".toc", ".fls", ".fdb_latexmk"):
        stray = pdf_out.with_suffix(ext)
        if stray.exists():
            stray.unlink(missing_ok=True)
    return pdf_out


def measure_pdf_layout(pdf_path: Path, bottom_margin_in: float = 0.42) -> dict[str, Any]:
    """Use PyMuPDF to measure page count, bottom/right edge distances, bottom margin gap, and fill ratio."""
    doc = fitz.open(str(pdf_path))
    try:
        pages = len(doc)
        if pages == 0:
            return {
                "pages": 0,
                "fill_ratio": 0.0,
                "bottom_gap_in": 11.7,
                "bottom_margin_gap_in": 11.3,
                "bottom_edge_gap_in": 11.7,
                "right_edge_gap_in": 8.27,
                "lowest_y_pt": 0.0,
            }
        page = doc[0]
        blocks = [b for b in page.get_text("blocks") if str(b[4]).strip()]
        lowest_y = max((float(b[3]) for b in blocks), default=0.0)
        max_x = max((float(b[2]) for b in blocks), default=0.0)
        page_h = float(page.rect.height)
        page_w = float(page.rect.width)
        usable_bottom = page_h - (bottom_margin_in * 72.0)
        margin_gap_pt = usable_bottom - lowest_y
        edge_gap_pt = page_h - lowest_y
        right_gap_pt = page_w - max_x
        fill_ratio = min(1.0, lowest_y / usable_bottom) if usable_bottom > 0 else 0.0
        return {
            "pages": pages,
            "lowest_y_pt": round(lowest_y, 2),
            "max_x_pt": round(max_x, 2),
            "usable_bottom_pt": round(usable_bottom, 2),
            "page_height_pt": round(page_h, 2),
            "page_width_pt": round(page_w, 2),
            "bottom_margin_gap_in": round(margin_gap_pt / 72.0, 3),
            "bottom_edge_gap_in": round(edge_gap_pt / 72.0, 3),
            "bottom_gap_in": round(max(0.0, margin_gap_pt) / 72.0, 3),
            "right_edge_gap_in": round(right_gap_pt / 72.0, 3),
            "fill_ratio": round(fill_ratio, 4),
        }
    finally:
        doc.close()


def render_pdf_to_png(pdf_path: Path, png_path: Path, dpi: int = 180) -> Path:
    """Render first page of a PDF to PNG using PyMuPDF for visual inspection."""
    png_path = Path(png_path)
    png_path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(str(pdf_path))
    try:
        pix = doc[0].get_pixmap(dpi=dpi)
        pix.save(str(png_path))
        return png_path
    finally:
        doc.close()


def extract_pdf_text_pymupdf(pdf_path: Path) -> str:
    doc = fitz.open(str(pdf_path))
    try:
        return "\n".join(page.get_text("text") for page in doc)
    finally:
        doc.close()


def check_pdf_parse(pdf_path: Path) -> dict[str, Any]:
    """Verify compiled PDF text extraction: reading order, broken characters, and preserved hyperlinks."""
    doc = fitz.open(str(pdf_path))
    try:
        pages = len(doc)
        if pages == 0:
            return {"passed": False, "reading_order_ok": False, "broken_chars": ["empty pdf"], "links_count": 0, "links_preserved": False}
        page = doc[0]
        text = page.get_text("text")
        low = text.lower()
        broken: list[str] = []
        if "\ufffd" in text:
            broken.append("unicode replacement char (\\ufffd)")
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text):
            broken.append("control character in text")

        heading_pats = [
            r"(?im)^professional summary\s*$",
            r"(?im)^education\s*$",
            r"(?im)^(?:relevant ai and technical )?projects\s*$",
            r"(?im)^(?:technical |core )?skills\s*$",
            r"(?im)^certifications\s*$",
        ]
        found_pos: list[int] = []
        for pat in heading_pats:
            m = re.search(pat, text)
            if m:
                found_pos.append(m.start())
        reading_order_ok = len(found_pos) >= 4 and found_pos == sorted(found_pos)

        links = [lnk.get("uri", "") for lnk in page.get_links() if lnk.get("uri")]
        links_preserved = len(links) >= 4
        passed = (pages == 1) and reading_order_ok and (not broken) and links_preserved
        return {
            "passed": passed,
            "reading_order_ok": reading_order_ok,
            "broken_chars": broken,
            "links_count": len(links),
            "links_preserved": links_preserved,
        }
    finally:
        doc.close()


def render_jinja_tex(template_path: Path, context: dict[str, Any]) -> str:
    """Render a Jinja2 LaTeX template using custom << >> and <% %> delimiters."""
    env = Environment(
        loader=FileSystemLoader(str(template_path.parent)),
        block_start_string="<%",
        block_end_string="%>",
        variable_start_string="<<",
        variable_end_string=">>",
        comment_start_string="<#",
        comment_end_string="#>",
        trim_blocks=True,
        lstrip_blocks=True,
        autoescape=False,
    )
    env.filters["tex"] = escape_latex
    env.filters["tex_url"] = escape_latex_url
    tpl = env.get_template(template_path.name)
    return tpl.render(**context)
