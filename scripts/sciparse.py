#!/usr/bin/env python3
"""sciparse.py - layout-aware scientific PDF parser with page/bbox evidence.

Usage:
  python3 sciparse.py PDF [--out DIR] [--ocr auto|force|off] [--lang eng+chi_sim]
                          [--pages 1-5,8] [--dpi 300] [--max-ocr-pages 40]

Writes into DIR (default <tempdir>/paper_glance_parse/<pdf-stem>):
  doc.json     structured result: pages, blocks (reading order), sections outline,
               tables (cell grid), figures, equations, footnotes, references, warnings
  doc.md       reading-order markdown; every block is prefixed with its evidence id
               [pP.bN] (page P, block N) so answers can cite it
  tables/      one .md + .csv per detected table
  summary.txt  short overview (also printed to stdout)

Backends (auto-selected, best first): PyMuPDF -> pdfplumber -> poppler pdftotext
-bbox-layout -> tesseract OCR (per page, for pages without a usable text layer).
Only the Python standard library is strictly required; every backend is optional.
"""
from __future__ import annotations

import argparse
import csv
import glob
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter, defaultdict

sys.dont_write_bytecode = True
from concurrent.futures import ThreadPoolExecutor

VERSION = "1.1.5"

# --------------------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------------------

def log(*a):
    print("[sciparse]", *a, file=sys.stderr, flush=True)


_EXTRA_POSIX_TOOL_DIRS = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/opt/local/bin",
    os.path.expanduser("~/.local/bin"),
    "/usr/bin",
)


def _extra_windows_tool_dirs():
    dirs = [
        r"C:\Program Files\Tesseract-OCR",
        r"C:\Program Files (x86)\Tesseract-OCR",
        os.path.expanduser(r"~\scoop\shims"),
        r"C:\ProgramData\chocolatey\bin",
        os.path.join(sys.prefix, "Library", "bin"),
        os.path.join(sys.prefix, "Scripts"),
    ]
    for pat in (
        r"C:\Program Files\poppler*\Library\bin",
        r"C:\Program Files\poppler*\bin",
        r"C:\poppler*\Library\bin",
        r"C:\tools\poppler*\Library\bin",
    ):
        dirs.extend(sorted(glob.glob(pat), reverse=True))
    return dirs


def find_tool(name):
    """Locate an external CLI binary across PATH plus macOS Homebrew/MacPorts & common Windows install dirs."""
    found = shutil.which(name)
    if found:
        return found
    if os.name != "nt":
        for d in _EXTRA_POSIX_TOOL_DIRS:
            cand = os.path.join(d, name)
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    else:
        names = [name] if name.lower().endswith(".exe") else [name + ".exe", name]
        for d in _extra_windows_tool_dirs():
            for nm in names:
                cand = os.path.join(d, nm)
                if os.path.isfile(cand):
                    return cand
    return None


def bbox_union(bs):
    bs = [b for b in bs if b]
    if not bs:
        return None
    return [min(b[0] for b in bs), min(b[1] for b in bs), max(b[2] for b in bs), max(b[3] for b in bs)]


def rnd(b):
    return [round(float(x), 1) for x in b] if b else b


def overlap_1d(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


def inside(inner, outer, tol=2.0, frac=0.6):
    """True if at least `frac` of inner's area lies inside outer (expanded by tol)."""
    ox0, oy0, ox1, oy1 = outer[0] - tol, outer[1] - tol, outer[2] + tol, outer[3] + tol
    w = overlap_1d(inner[0], inner[2], ox0, ox1)
    h = overlap_1d(inner[1], inner[3], oy0, oy1)
    area = max(1e-6, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    return (w * h) / area >= frac


def parse_pages_arg(spec, n):
    if not spec:
        return list(range(1, n + 1))
    out = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            a = int(a) if a else 1
            b = int(b) if b else n
            out.update(range(max(1, a), min(n, b) + 1))
        else:
            k = int(part)
            if 1 <= k <= n:
                out.add(k)
    return sorted(out)


LIGATURES = {"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
             "\ufb05": "st", "\ufb06": "st", "\u00ad": "", "\u200b": "", "\ufeff": ""}
_SYMBOL_PUA_TRANS = str.maketrans({
    "\uf020": " ", "\uf0a0": " ", "\uf0b7": "•", "\uf0a7": "§", "\uf0b0": "°",
    "\uf0b1": "±", "\uf0b4": "×", "\uf0d7": "×", "\uf0b8": "÷", "\uf02d": "−", "\uf0be": "—",
    "\uf0a3": "≤", "\uf0b3": "≥", "\uf0bb": "≈", "\uf0b9": "≠", "\uf0ba": "≡",
    "\uf0ae": "→", "\uf0ac": "←", "\uf0ad": "↑", "\uf0af": "↓", "\uf0ab": "↔",
    "\uf0de": "⇒", "\uf0dc": "⇐", "\uf0db": "⇔", "\uf0a5": "∞", "\uf0b6": "∂",
    "\uf0e5": "∑", "\uf0f2": "∫", "\uf0d5": "∏", "\uf0d6": "√", "\uf0ce": "∈",
    "\uf0cf": "∉", "\uf022": "∀", "\uf024": "∃", "\uf0c5": "⊕", "\uf0c4": "⊗",
    "\uf05e": "⊥", "\uf0d0": "∠", "\uf0d1": "∇",
    "\uf044": "Δ", "\uf046": "Φ", "\uf047": "Γ", "\uf04c": "Λ", "\uf050": "Π",
    "\uf051": "Θ", "\uf053": "Σ", "\uf057": "Ω", "\uf058": "Ξ", "\uf059": "Ψ",
    "\uf061": "α", "\uf062": "β", "\uf067": "γ", "\uf064": "δ", "\uf065": "ε",
    "\uf07a": "ζ", "\uf068": "η", "\uf071": "θ", "\uf06b": "κ", "\uf06c": "λ",
    "\uf06d": "μ", "\uf06e": "ν", "\uf078": "ξ", "\uf070": "π", "\uf072": "ρ",
    "\uf073": "σ", "\uf074": "τ", "\uf066": "φ", "\uf06a": "ϕ", "\uf063": "χ",
    "\uf079": "ψ", "\uf077": "ω", "\uf076": "ϖ",
    **LIGATURES,
})
_UNICODE_SPACES_RE = re.compile(r"[\u00a0\u2002-\u200a\u202f\u205f]")


def clean_text(s):
    if not s:
        return ""
    s = s.translate(_SYMBOL_PUA_TRANS)
    s = _UNICODE_SPACES_RE.sub(" ", s)
    return s


def garble_ratio(text):
    """Fraction of characters that indicate a broken text layer or unembedded CJK font soup."""
    if not text:
        return 0.0
    bad = 0
    n = 0
    mojibake_latin = 0
    safe_sci = set("±°µ×÷·§©®²³¹¼½¾αβγδεζηθικλμνξοπρστυφχψωΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩ")
    for ch in text:
        if ch.isspace():
            continue
        n += 1
        o = ord(ch)
        if ch == "\ufffd" or 0xE000 <= o <= 0xF8FF or (o < 32) or unicodedata.category(ch) in ("Co", "Cn", "Cc"):
            bad += 1
        elif 0x00A1 <= o <= 0x00FF and ch not in safe_sci:
            mojibake_latin += 1
    bad += 5 * len(re.findall(r"\(cid:\d+\)", text))
    base_ratio = min(1.0, bad / max(1, n))

    # Catch unembedded legacy CJK font substitution (e.g., Founder GBK -> fullwidth Latin/digits or shattered single letters)
    if n >= 40:
        tokens = text.split()
        cjk_chars = len(re.findall(r"[\u4e00-\u9fff]", text))
        normal_words = len(re.findall(r"[A-Za-z]{3,}", text))
        fw_alnum = sum(
            1 for ch in text
            if (0xFF10 <= ord(ch) <= 0xFF19) or (0xFF21 <= ord(ch) <= 0xFF3A) or (0xFF41 <= ord(ch) <= 0xFF5A)
        )
        fw_latin = sum(
            1 for ch in text
            if (0xFF21 <= ord(ch) <= 0xFF3A) or (0xFF41 <= ord(ch) <= 0xFF5A)
        )
        if (fw_alnum >= 40 and fw_alnum / n >= 0.10) or fw_latin >= 30:
            base_ratio = max(base_ratio, round(min(0.24, 0.12 + (fw_alnum / n) * 0.25), 3))
        if mojibake_latin / n >= 0.12 and cjk_chars / n < 0.05 and normal_words < max(8, len(tokens) * 0.15):
            base_ratio = max(base_ratio, min(1.0, (bad + mojibake_latin) / n))
        if len(tokens) >= 25:
            single_junk = sum(1 for t in tokens if len(t) == 1 and not ("\u4e00" <= t <= "\u9fff"))
            junk_ratio = single_junk / len(tokens)
            if junk_ratio >= 0.55 and cjk_chars / n < 0.10 and normal_words / len(tokens) < 0.20:
                base_ratio = max(base_ratio, round(min(1.0, junk_ratio * 0.75), 3))
            shattered_runs = len(re.findall(r"(?:(?<![A-Za-z])[a-z]\s+){4,}[a-z](?![A-Za-z])", text))
            if shattered_runs >= 3 and normal_words < shattered_runs * 5:
                base_ratio = max(base_ratio, 0.16)
    return min(1.0, base_ratio)


def assess_page_text_anomaly(lines, raw_joined: str) -> tuple[float, str | None]:
    """Detect unembedded Founder fullwidth-font anomalies and old-scan dirty OCR text layers (even without PyMuPDF)."""
    if not lines or not raw_joined:
        return 0.0, None
    non_space = re.sub(r"\s+", "", raw_joined)
    n = len(non_space)
    if n < 35:
        return 0.0, None

    line_texts = [re.sub(r"\s+", " ", (l.get("text") or "")).strip() for l in lines if (l.get("text") or "").strip()]
    joined_lines = "\n".join(line_texts)
    cjk_cnt = len(re.findall(r"[\u4e00-\u9fff]", non_space))
    digit_cnt = sum(1 for ch in non_space if "0" <= ch <= "9")
    fw_alnum = sum(
        1 for ch in non_space
        if (0xFF10 <= ord(ch) <= 0xFF19) or (0xFF21 <= ord(ch) <= 0xFF3A) or (0xFF41 <= ord(ch) <= 0xFF5A)
    )
    fw_latin = sum(
        1 for ch in non_space
        if (0xFF21 <= ord(ch) <= 0xFF3A) or (0xFF41 <= ord(ch) <= 0xFF5A)
    )

    # Born-digital formula pages (MathType / LaTeX) split into many 1-2 glyph lines of Latin letters, digits and operators;
    # they must never be reported as old-scan dirty OCR or shattered fonts
    math_sym_cnt = len(re.findall(r"[=+\-−×÷·∑∏∫∂∇√≈≠≤≥∞±→∈αβγδεζηθικλμνξπρστυφχψωΓΔΘΛΞΠΣΦΨΩ]", non_space))
    pua_cnt = sum(1 for ch in non_space if 0xE000 <= ord(ch) <= 0xF8FF)
    math_heavy = (math_sym_cnt >= 12 and math_sym_cnt / n >= 0.012) or pua_cnt >= 4

    # 1. Historical old-scan dirty OCR layer: fragmented 1-2 CJK-glyph garbage lines or vertical-form brackets + OCR repeat chars
    vert_forms = len(re.findall(r"[︵︶︷︸︹︺︻︼︱︳︴]", non_space))
    if len(line_texts) >= 20 and cjk_cnt >= 45 and not math_heavy:
        short_1_2 = sum(
            1 for lt in line_texts
            if 1 <= len(re.sub(r"\s+", "", lt)) <= 2
            and re.fullmatch(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]+", re.sub(r"\s+", "", lt))
        )
        short_ratio = short_1_2 / len(line_texts)
        if short_ratio >= 0.40 and (digit_cnt / n) < 0.08:
            return 0.22, f"老扫描脏文字层（单字碎行率 {short_ratio:.0%}，易错字漏数，请核对原页图像）"
    if vert_forms >= 3 and cjk_cnt >= 40:
        return 0.19, "老扫描脏文字层（含竖排残片与错识字符，请核对原页图像）"

    # 2. Old-scan dirty OCR layer where Arabic numbers/years were dropped (e.g., stripped control chars -> "一 年", "余座", " 公里")
    if cjk_cnt >= 220 and digit_cnt <= 2:
        hollow_hits = len(
            re.findall(
                r"(?:(?<![\d一二三四五六七八九十百千万零〇两半数几多])(?:余座|余件|余米|余处)|"
                r"(?<![\d一二三四五六七八九十百千万零〇两半数几多])\s+(?:公里|公尺|厘米|毫米)|"
                r"年第\s*期|第\s*[期卷]|(?<![一二三四五六七八九十〇零])一\s*年)",
                joined_lines,
            )
        )
        measure_cues = len(re.findall(r"(?:年|公里|公尺|厘米|余座|余件|发掘|墓葬|器物)", joined_lines))
        if hollow_hits >= 2 or (hollow_hits >= 1 and measure_cues >= 6):
            return 0.18, "老扫描脏文字层（年份与数量数字缺失，请以原页图像为准）"

    # 3. Unembedded legacy Founder/CJK font causing fullwidth English/number mapping & shattered line breaks
    if (fw_alnum >= 45 and fw_alnum / n >= 0.10) or fw_latin >= 30:
        return 0.15, "未嵌入字体编码异常（英文与数字呈全角碎裂断行，引文与外文请核对原页）"

    normal_words = len(re.findall(r"[A-Za-z]{3,}", joined_lines))
    shattered_runs = len(re.findall(r"(?:(?<![A-Za-z])[a-z]\s+){4,}[a-z](?![A-Za-z])", joined_lines))
    if shattered_runs >= 3 and normal_words < shattered_runs * 5 and not math_heavy:
        return 0.16, "字体映射异常（英文单词逐字碎裂，请核对原页图像）"

    return 0.0, None


# --------------------------------------------------------------------------------------
# Backends -> normalized page model
# page = {page, width, height, rotation, lines:[line], images:[bbox], drawings:[bbox],
#         source: 'pymupdf'|'pdfplumber'|'pdftotext'|'ocr'}
# line = {text, rich, bbox, size, bold, italic, fonts:set, dir:(dx,dy), conf}
# --------------------------------------------------------------------------------------

MATH_FONT_RE = re.compile(
    r"(CMMI|CMSY|CMEX|MSAM|MSBM|Math|Symbol|STIX(?:Math|Integrals|Size|Variants|NonUnicode)|Cambria Math|rsfs|eufm|LMMath|Mathematical)",
    re.I,
)


def _span_rich(spans, base_size):
    """Rebuild a line's text marking sub/superscripts by baseline offset and size."""
    if not spans:
        return ""
    out = []
    base_y = None
    # baseline of the line = origin y of the largest-size spans
    big = [s for s in spans if s["size"] >= base_size - 0.3]
    if big:
        base_y = Counter(round(s["oy"], 0) for s in big).most_common(1)[0][0]
    for s in spans:
        t = s["text"]
        if not t:
            continue
        mark = ""
        if base_y is not None and s["size"] < base_size * 0.85 and t.strip():
            dy = s["oy"] - base_y
            if dy < -base_size * 0.18:
                mark = "^"
            elif dy > base_size * 0.08:
                mark = "_"
        if mark and t.strip():
            out.append(f"{mark}{{{t.strip()}}}" + (" " if t.endswith(" ") else ""))
        else:
            out.append(t)
    return "".join(out)


def load_pymupdf(path, pages_wanted, password=None):
    try:
        import pymupdf as fitz  # noqa
    except Exception:
        import fitz  # type: ignore
    try:
        fitz.TOOLS.mupdf_display_errors(False)
    except Exception:
        pass
    doc = fitz.open(path)
    meta = {"backend": "pymupdf", "backend_version": getattr(fitz, "VersionBind", getattr(fitz, "__version__", "?")),
            "page_count": doc.page_count, "metadata": {k: v for k, v in (doc.metadata or {}).items() if v},
            "encrypted": bool(doc.is_encrypted), "needs_pass": bool(doc.needs_pass)}
    if doc.needs_pass:
        ok = doc.authenticate(password or "")
        meta["decrypted"] = bool(ok)
        if not ok:
            raise PermissionError("PDF is password protected (user password required)")
    try:
        toc = doc.get_toc(simple=True)
        meta["pdf_outline"] = [{"level": l, "title": clean_text(t), "page": p} for l, t, p in toc]
    except Exception:
        meta["pdf_outline"] = []
    pages = []
    for pno in pages_wanted:
        page = doc[pno - 1]
        W, H = page.rect.width, page.rect.height
        txt_flags = getattr(fitz, "TEXT_PRESERVE_WHITESPACE", 1) | getattr(fitz, "TEXT_MEDIABOX_CLIP", 0)
        d = page.get_text("dict", flags=txt_flags)
        lines = []
        for blk in d.get("blocks", []):
            if blk.get("type", 0) != 0:
                continue
            for ln in blk.get("lines", []):
                spans = []
                for sp in ln.get("spans", []):
                    t = clean_text(sp.get("text", ""))
                    if t == "":
                        continue
                    sbb = list(sp.get("bbox"))
                    # Deduplicate overlapping ghost-bold spans emitted at identical coordinates by Word/MathType
                    if spans and spans[-1]["text"] == t:
                        pbb = spans[-1]["bbox"]
                        if abs(sbb[0] - pbb[0]) <= 1.2 and abs(sbb[1] - pbb[1]) <= 1.2:
                            spans[-1]["flags"] = spans[-1]["flags"] | 16
                            continue
                    spans.append({"text": t, "size": float(sp.get("size", 0)), "font": sp.get("font", ""),
                                  "flags": int(sp.get("flags", 0)), "bbox": sbb,
                                  "oy": float(sp.get("origin", (0, sbb[3]))[1])})
                if not spans or not "".join(s["text"] for s in spans).strip():
                    continue
                text = "".join(s["text"] for s in spans)
                sizes = Counter()
                for s in spans:
                    sizes[round(s["size"], 1)] += len(s["text"].strip())
                size = sizes.most_common(1)[0][0] if sizes else spans[0]["size"]
                chars = sum(len(s["text"].strip()) for s in spans) or 1
                bold_chars = sum(len(s["text"].strip()) for s in spans
                                 if (s["flags"] & 16) or re.search(r"bold|black|heavy|semibold|demi|medi|\.B$|-B$|CMBX", s["font"], re.I))
                ital_chars = sum(len(s["text"].strip()) for s in spans if (s["flags"] & 2) or re.search(r"italic|oblique|CMTI", s["font"], re.I))
                math_chars = sum(len(s["text"].strip()) for s in spans if MATH_FONT_RE.search(s["font"]))
                lines.append({
                    "text": text, "rich": _span_rich(spans, size), "bbox": list(ln["bbox"]), "size": float(size),
                    "bold": bold_chars / chars > 0.6, "italic": ital_chars / chars > 0.6,
                    "math": math_chars / chars, "fonts": sorted({s["font"] for s in spans})[:4],
                    "dir": tuple(round(x, 2) for x in ln.get("dir", (1, 0))), "conf": None,
                })
        images = []
        try:
            for im in page.get_image_info():
                b = im.get("bbox")
                if b and (b[2] - b[0]) > 5 and (b[3] - b[1]) > 5:
                    images.append(list(b))
        except Exception:
            pass
        drawings = []
        hrules = []
        raw_drawing_count = 0
        try:
            raw_drs = (page.get_cdrawings() if hasattr(page, "get_cdrawings") else page.get_drawings()) or []
            raw_drawing_count = len(raw_drs)
            heavy_vec = raw_drawing_count > 6000
            for dr in raw_drs:
                if len(drawings) >= 4000 and len(hrules) >= 2000:
                    break
                r = dr.get("rect")
                if r is None:
                    continue
                if isinstance(r, (tuple, list)):
                    b = [float(r[0]), float(r[1]), float(r[2]), float(r[3])]
                else:
                    b = [float(r.x0), float(r.y0), float(r.x1), float(r.y1)]
                if len(drawings) < 4000:
                    drawings.append(b)
                if len(hrules) < 2000:
                    if (b[3] - b[1]) < 2.5 and (b[2] - b[0]) > 15:
                        hrules.append(b)
                    elif not heavy_vec:
                        items = dr.get("items") or []
                        if len(items) <= 120:
                            for it in items:
                                if it[0] == "l":
                                    p1, p2 = it[1], it[2]
                                    x1_p, y1_p = (float(p1[0]), float(p1[1])) if isinstance(p1, (tuple, list)) else (float(p1.x), float(p1.y))
                                    x2_p, y2_p = (float(p2[0]), float(p2[1])) if isinstance(p2, (tuple, list)) else (float(p2.x), float(p2.y))
                                    if abs(y1_p - y2_p) < 1.0 and abs(x1_p - x2_p) > 15:
                                        hrules.append([min(x1_p, x2_p), y1_p, max(x1_p, x2_p), y1_p])
                                        if len(hrules) >= 2000:
                                            break
        except Exception:
            pass
        pages.append({"page": pno, "width": W, "height": H, "rotation": page.rotation, "lines": lines,
                      "images": images, "drawings": drawings, "drawing_count": raw_drawing_count,
                      "hrules": hrules, "source": "pymupdf"})
    doc.close()
    return meta, pages


def load_pdfplumber(path, pages_wanted, password=None):
    import pdfplumber
    pdf = pdfplumber.open(path, password=password or "")
    meta = {"backend": "pdfplumber", "backend_version": getattr(pdfplumber, "__version__", "?"),
            "page_count": len(pdf.pages), "metadata": {k: str(v) for k, v in (pdf.metadata or {}).items()}, "pdf_outline": []}
    pages = []
    for pno in pages_wanted:
        p = pdf.pages[pno - 1]
        W, H = float(p.width), float(p.height)
        words = p.extract_words(extra_attrs=["size", "fontname"], keep_blank_chars=False, use_text_flow=False, x_tolerance=1.5)
        # group words to lines by (rounded top, size) then split by large x gaps
        words.sort(key=lambda w: (round(w["top"] / 2.0), w["x0"]))
        rows = []
        for w in words:
            if rows and abs(rows[-1][-1]["top"] - w["top"]) < max(1.5, w["size"] * 0.3) and w["x0"] - rows[-1][-1]["x1"] < w["size"] * 1.2:
                rows[-1].append(w)
            else:
                rows.append([w])
        lines = []
        for r in rows:
            text = " ".join(clean_text(w["text"]) for w in r)
            sizes = Counter(round(float(w["size"]), 1) for w in r)
            size = sizes.most_common(1)[0][0]
            bold = sum(1 for w in r if re.search(r"bold|black|heavy|semibold|demi|medi|CMBX", w.get("fontname", ""), re.I)) / len(r) > 0.6
            math = sum(1 for w in r if MATH_FONT_RE.search(w.get("fontname", ""))) / len(r)
            lines.append({"text": text, "rich": text, "bbox": [min(w["x0"] for w in r), min(w["top"] for w in r),
                                                               max(w["x1"] for w in r), max(w["bottom"] for w in r)],
                          "size": float(size), "bold": bold, "italic": False, "math": math,
                          "fonts": sorted({w.get("fontname", "") for w in r})[:4], "dir": (1, 0), "conf": None})
        images = [[float(i["x0"]), float(i["top"]), float(i["x1"]), float(i["bottom"])] for i in p.images]
        hrules = [[float(l["x0"]), float(l["top"]), float(l["x1"]), float(l["bottom"])] for l in p.lines
                  if abs(l["top"] - l["bottom"]) < 2 and (l["x1"] - l["x0"]) > 15]
        hrules += [[float(r["x0"]), float(r["top"]), float(r["x1"]), float(r["bottom"])] for r in p.rects
                   if (r["bottom"] - r["top"]) < 2.5 and (r["x1"] - r["x0"]) > 15]
        drawings = [[float(r["x0"]), float(r["top"]), float(r["x1"]), float(r["bottom"])] for r in (p.rects + p.curves)][:4000]
        pages.append({"page": pno, "width": W, "height": H, "rotation": int(getattr(p, "rotation", 0) or 0), "lines": lines, "images": images,
                      "drawings": drawings, "hrules": hrules, "source": "pdfplumber"})
    pdf.close()
    return meta, pages


def load_pdftotext(path, pages_wanted, password=None, pages_spec=None):
    exe = find_tool("pdftotext")
    if not exe:
        raise RuntimeError("pdftotext not available")
    meta = {"backend": "pdftotext-bbox", "backend_version": "poppler", "pdf_outline": []}
    info_exe = find_tool("pdfinfo")
    info = (
        subprocess.run(
            [info_exe] + (["-upw", password] if password else []) + [path],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        if info_exe else None
    )
    n = None
    if info and info.returncode == 0:
        m = re.search(r"Pages:\s+(\d+)", info.stdout)
        n = int(m.group(1)) if m else None
    meta["page_count"] = n
    cmd = [exe, "-bbox-layout", "-enc", "UTF-8"]
    start_pi = 1
    if pages_spec and pages_wanted:
        lo_p, hi_p = min(pages_wanted), max(pages_wanted)
        if n is not None:
            hi_p = min(hi_p, n)
        if lo_p <= hi_p:
            cmd += ["-f", str(lo_p), "-l", str(hi_p)]
            start_pi = lo_p
    cmd += (["-upw", password] if password else []) + [path, "-"]
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=300)
    if r.returncode != 0:
        raise RuntimeError("pdftotext failed: " + (r.stderr or "")[:300])
    html = r.stdout
    pages = []
    import html as htmlmod
    for pi, pm in enumerate(re.finditer(r'<page width="([\d.]+)" height="([\d.]+)">(.*?)</page>', html, re.S), start=start_pi):
        if pi not in pages_wanted:
            continue
        W, H, body = float(pm.group(1)), float(pm.group(2)), pm.group(3)
        lines = []
        for lm in re.finditer(r'<line xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</line>', body, re.S):
            words = re.findall(r'<word[^>]*>(.*?)</word>', lm.group(5), re.S)
            text = clean_text(htmlmod.unescape(" ".join(words)))
            if not text.strip():
                continue
            b = [float(lm.group(i)) for i in range(1, 5)]
            size = (b[3] - b[1]) * 0.85
            lines.append({"text": text, "rich": text, "bbox": b, "size": round(size, 1), "bold": False, "italic": False,
                          "math": 0.0, "fonts": [], "dir": (1, 0), "conf": None})
        pages.append({"page": pi, "width": W, "height": H, "rotation": 0, "lines": lines, "images": [], "drawings": [],
                      "hrules": [], "source": "pdftotext"})
    if meta["page_count"] is None:
        meta["page_count"] = (start_pi - 1) + len(re.findall(r"<page ", html))
    return meta, pages


def load_pypdf(path, pages_wanted, password=None):
    """Pure-Python text-only fallback using pypdf or PyPDF2 when PyMuPDF, pdfplumber & Poppler are all absent."""
    try:
        import pypdf as _pypdf
        be_name = "pypdf"
    except Exception:
        import PyPDF2 as _pypdf  # type: ignore
        be_name = "PyPDF2"
    reader = _pypdf.PdfReader(path)
    if getattr(reader, "is_encrypted", False):
        ok = reader.decrypt(password or "")
        if not ok:
            raise PermissionError("PDF is password protected (user password required)")
    raw_meta = {}
    try:
        for k, v in (reader.metadata or {}).items():
            if v:
                raw_meta[str(k).lstrip("/").lower()] = str(v)
    except Exception:
        pass
    n = len(reader.pages)
    meta = {
        "backend": be_name,
        "backend_version": getattr(_pypdf, "__version__", "?"),
        "page_count": n,
        "metadata": raw_meta,
        "pdf_outline": [],
    }
    pages = []
    for pno in pages_wanted:
        if pno < 1 or pno > n:
            continue
        pg = reader.pages[pno - 1]
        try:
            W = float(pg.mediabox.width) or 595.0
            H = float(pg.mediabox.height) or 842.0
        except Exception:
            W, H = 595.0, 842.0
        rot = int(getattr(pg, "rotation", 0) or 0)
        try:
            raw_txt = pg.extract_text() or ""
        except Exception:
            raw_txt = ""
        raw_lines = [clean_text(ln) for ln in raw_txt.splitlines() if clean_text(ln).strip()]
        lines = []
        step_y = min(14.0, (H * 0.84) / max(1, len(raw_lines)))
        y = H * 0.08
        for txt in raw_lines:
            lines.append({
                "text": txt, "rich": txt,
                "bbox": [W * 0.08, round(y, 1), W * 0.92, round(y + max(8.0, step_y * 0.85), 1)],
                "size": 10.0, "bold": False, "italic": False, "math": 0.0,
                "fonts": [], "dir": (1, 0), "conf": None,
            })
            y += step_y
        pages.append({
            "page": pno, "width": W, "height": H, "rotation": rot,
            "lines": lines, "images": [], "drawings": [], "hrules": [], "source": "pypdf",
        })
    return meta, pages


def render_page_png(path, pno, dpi, outpng, password=None):
    try:
        try:
            import pymupdf as fitz
        except Exception:
            import fitz  # type: ignore
        doc = fitz.open(path)
        if doc.needs_pass:
            doc.authenticate(password or "")
        pix = doc[pno - 1].get_pixmap(matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0), colorspace=fitz.csGRAY)
        pix.save(outpng)
        doc.close()
        return True
    except Exception:
        pass
    ppm_exe = find_tool("pdftoppm")
    if ppm_exe:
        base = outpng[:-4]
        r = subprocess.run([ppm_exe, "-r", str(dpi), "-gray", "-png", "-singlefile", "-f", str(pno), "-l", str(pno)]
                           + (["-upw", password] if password else []) + [path, base],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        return r.returncode == 0 and os.path.exists(outpng)
    return False


def preprocess_png(png):
    """Light preprocessing for OCR: grayscale, autocontrast, upscale small renders."""
    try:
        from PIL import Image, ImageOps
        im = Image.open(png).convert("L")
        im = ImageOps.autocontrast(im, cutoff=1)
        if im.width < 1800:
            f = 1800 / im.width
            im = im.resize((int(im.width * f), int(im.height * f)))
        im.save(png)
    except Exception:
        pass


def ocr_page(path, pno, W, H, dpi, lang, tmpdir, password=None):
    """Tesseract OCR of one page -> normalized lines in PDF coordinates (points)."""
    exe = find_tool("tesseract")
    if not exe:
        raise RuntimeError("tesseract not available")
    png = os.path.join(tmpdir, f"p{pno}.png")
    if not render_page_png(path, pno, dpi, png, password):
        raise RuntimeError(f"cannot render page {pno}")
    preprocess_png(png)
    try:
        from PIL import Image
        iw, ih = Image.open(png).size
    except Exception:
        iw, ih = W * dpi / 72.0, H * dpi / 72.0
    sx, sy = W / iw, H / ih
    r = subprocess.run([exe, png, "stdout", "-l", lang, "--psm", "1", "tsv"],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=300,
                       env=dict(os.environ, OMP_THREAD_LIMIT="1"))
    if r.returncode != 0:
        raise RuntimeError("tesseract failed: " + (r.stderr or "")[:200])
    groups = defaultdict(list)
    for row in r.stdout.splitlines()[1:]:
        f = row.split("\t")
        if len(f) < 12 or f[0] != "5":
            continue
        txt = f[11]
        if not txt.strip():
            continue
        key = (int(f[2]), int(f[3]), int(f[4]))
        x, y, w, h, conf = int(f[6]), int(f[7]), int(f[8]), int(f[9]), float(f[10])
        groups[key].append((x, y, w, h, conf, txt))
    lines = []
    cjk = re.compile(r"[\u3400-\u9fff]")
    segs = []
    for key in sorted(groups):
        ws = sorted(groups[key], key=lambda t: t[0])
        hmed = sorted(t[3] for t in ws)[len(ws) // 2]
        cur = [ws[0]]
        for w in ws[1:]:
            if w[0] - (cur[-1][0] + cur[-1][2]) > 1.6 * hmed:  # big horizontal gap -> column/table cell boundary
                segs.append(cur)
                cur = [w]
            else:
                cur.append(w)
        segs.append(cur)
    for ws in segs:
        parts = []
        for i, (x, y, w, h, conf, txt) in enumerate(ws):
            t = txt if conf >= 45 else f"{txt}⟦?⟧"
            if parts and not (cjk.search(parts[-1][-1:] or "") and cjk.search(t[:1])):
                parts.append(" ")
            parts.append(t)
        text = "".join(parts)
        x0 = min(t[0] for t in ws) * sx
        y0 = min(t[1] for t in ws) * sy
        x1 = max(t[0] + t[2] for t in ws) * sx
        y1 = max(t[1] + t[3] for t in ws) * sy
        conf = sum(t[4] for t in ws) / len(ws)
        lines.append({"text": text, "rich": text, "bbox": [x0, y0, x1, y1], "size": round((y1 - y0) * 0.8, 1), "bold": False,
                      "italic": False, "math": 0.0, "fonts": ["OCR"], "dir": (1, 0), "conf": round(conf, 1)})
    return lines


# --------------------------------------------------------------------------------------
# Layout analysis
# --------------------------------------------------------------------------------------

def norm_hf(t):
    t = t.strip().lower()
    t = re.sub(r"\d+", "#", t)
    t = re.sub(r"\s+", " ", t)
    return t


def _merge_removed_lines(lines):
    """Merge fragmented header/footer spans on the same horizontal row (e.g. '·','3','2','·' -> '·23·')."""
    valid = [l for l in lines if (l.get("text") or "").strip() and isinstance(l.get("bbox"), (list, tuple)) and len(l["bbox"]) == 4]
    if not valid:
        return []
    rows = []
    for l in sorted(valid, key=lambda x: ((x["bbox"][1] + x["bbox"][3]) * 0.5, x["bbox"][0])):
        ym = (l["bbox"][1] + l["bbox"][3]) * 0.5
        if rows and abs(ym - rows[-1][0]) <= 4.0:
            rows[-1][1].append(l)
        else:
            rows.append([ym, [l]])
    out = []
    frag_re = re.compile(r"^[\d·•\-—–./]+$")
    bare_pno_re = re.compile(r"^\d{1,4}$")
    for _, grp in rows:
        grp.sort(key=lambda x: x["bbox"][0])
        clusters = [[grp[0]]]
        for item in grp[1:]:
            prev = clusters[-1][-1]
            t_cur = item["text"].strip()
            t_prev = prev["text"].strip()
            gap = item["bbox"][0] - prev["bbox"][2]
            both_short_frag = (len(t_cur) <= 2 and bool(frag_re.match(t_cur))) and (len(t_prev) <= 2 and bool(frag_re.match(t_prev)))
            # Keep standalone page numbers ('58') separate from running headers ('S. Alehagen et al.')
            sep_page_and_hdr = (
                (bool(bare_pno_re.match(t_prev)) and len(t_cur) >= 4 and not frag_re.match(t_cur))
                or (bool(bare_pno_re.match(t_cur)) and len(t_prev) >= 4 and not frag_re.match(t_prev))
            )
            if both_short_frag and gap <= 12.0:
                clusters[-1].append(item)
            elif (not sep_page_and_hdr) and gap <= 4.0:
                clusters[-1].append(item)
            else:
                clusters.append([item])
        for cl in clusters:
            parts = []
            for idx, item in enumerate(cl):
                txt = item["text"].strip()
                if not txt:
                    continue
                if parts:
                    prev_item = cl[idx - 1]
                    prev_txt = parts[-1]
                    gap = item["bbox"][0] - prev_item["bbox"][2]
                    short_frag = (len(txt) <= 2 and bool(frag_re.match(txt))) or (
                        len(prev_txt) <= 2 and bool(frag_re.match(prev_txt))
                    )
                    if gap <= 2.5 or short_frag:
                        parts[-1] = prev_txt + txt
                    else:
                        parts.append(txt)
                else:
                    parts.append(txt)
            merged = " ".join(parts).strip()
            if merged:
                out.append(merged[:80])
    return out


def detect_running(pages):
    """Mark header/footer/page-number/margin lines. Returns stats."""
    n = len(pages)
    cand = Counter()
    for p in pages:
        H = p["height"]
        seen = set()
        for ln in p["lines"]:
            y0, y1 = ln["bbox"][1], ln["bbox"][3]
            if y1 < H * 0.10 or y0 > H * 0.90:
                k = norm_hf(ln["text"])
                if k and k not in seen:
                    seen.add(k)
                    cand[k] += 1
    rep = {k for k, c in cand.items() if n >= 2 and c >= max(2, 0.3 * n)}
    for p in pages:
        W, H = p["width"], p["height"]
        for ln in p["lines"]:
            b = ln["bbox"]
            t = ln["text"].strip()
            role = None
            dx, dy = ln.get("dir", (1, 0))
            if (abs(dy) > 0.5 or ((b[3] - b[1]) > 2.5 * (b[2] - b[0]) and (b[3] - b[1]) > 25)) and (b[2] < W * 0.12 or b[0] > W * 0.88):
                role = "margin"  # rotated side stamps (e.g. arXiv id)
            elif b[3] < H * 0.10 or b[1] > H * 0.90:
                if norm_hf(t) in rep:
                    role = "header" if b[3] < H * 0.5 else "footer"
                elif re.fullmatch(r"(page\s*)?[-–—]?\s*\d{1,4}\s*[-–—]?(\s*(of|/)\s*\d+)?|[ivxlcdm]{1,6}", t, re.I):
                    role = "page_number"
            ln["role"] = role
    return sorted(rep)


def find_gutters(lines, W, H):
    """Return x-intervals of vertical gutters (column separators) for a page."""
    body = [l for l in lines if not l.get("role") and abs(l["dir"][1]) < 0.5
            and not l.get("in_table") and not l.get("in_figure")]
    if len(body) < 4:
        return []
    xs0 = min(l["bbox"][0] for l in body)
    xs1 = max(l["bbox"][2] for l in body)
    bw = xs1 - xs0
    if bw <= 0:
        return []
    narrow_all = [l for l in body if (l["bbox"][2] - l["bbox"][0]) < 0.62 * bw]
    # centred short lines (title, authors, affiliations) are ignored while searching the gutter
    centred = [l for l in narrow_all if abs((l["bbox"][0] + l["bbox"][2]) / 2 - W / 2) < 0.03 * W]
    narrow = [l for l in narrow_all if not any(l is c for c in centred)]
    wide_h = sum(l["bbox"][3] - l["bbox"][1] for l in body if (l["bbox"][2] - l["bbox"][0]) >= 0.62 * bw and len(l["text"]) > 30)
    all_h = sum(l["bbox"][3] - l["bbox"][1] for l in body)
    if all_h and wide_h / all_h > 0.5:
        return []  # page is dominated by full-width text lines -> single column
    if len(narrow) < 4:
        return []
    res = 1.0
    nb = int(bw / res) + 2
    cov = [0.0] * nb
    for l in narrow:
        a = int(math.floor((l["bbox"][0] - xs0) / res))
        b = int(math.ceil((l["bbox"][2] - xs0) / res))
        h = l["bbox"][3] - l["bbox"][1]
        for i in range(max(0, a), min(nb, max(a + 1, b))):
            cov[i] += h
    total_h = sum(l["bbox"][3] - l["bbox"][1] for l in narrow)
    hs = sorted(l["bbox"][3] - l["bbox"][1] for l in narrow)
    thr = max(total_h * 0.015, 2.5 * hs[len(hs) // 2])  # tolerate a few centred lines (authors) crossing the gutter
    gutters = []
    i = 0
    lo, hi = int(0.12 * nb), int(0.88 * nb)
    while i < nb:
        if lo <= i <= hi and cov[i] <= thr:
            j = i
            while j + 1 < nb and cov[j + 1] <= thr:
                j += 1
            width = (j - i + 1) * res
            if width >= 2.5 and j < hi:
                x0, x1 = xs0 + i * res, xs0 + (j + 1) * res
                left = sum(l["bbox"][3] - l["bbox"][1] for l in narrow if l["bbox"][2] <= x0 + 1.5)
                right = sum(l["bbox"][3] - l["bbox"][1] for l in narrow if l["bbox"][0] >= x1 - 1.5)
                cross = sum(l["bbox"][3] - l["bbox"][1] for l in narrow if l["bbox"][0] < x0 - 1 and l["bbox"][2] > x1 + 1)
                cross_c = sum(l["bbox"][3] - l["bbox"][1] for l in centred if l["bbox"][0] < x0 and l["bbox"][2] > x1)
                min_w = 2.5 if (cross == 0 and left > 0.20 * total_h and right > 0.20 * total_h) else 5.0
                if width >= min_w and left > 0.15 * total_h and right > 0.15 * total_h and cross_c < 0.5 * min(left, right):
                    gutters.append((x0, x1))
            i = j + 1
        else:
            i += 1
    # keep the strongest few gutters (max 3 -> 4 columns)
    return gutters[:3]


def order_lines(lines, gutters, W, H):
    """Reading order: full-width lines split the page into bands; inside a band read
    column by column, left to right; each column top-to-bottom."""
    body = [l for l in lines if not l.get("role")]
    for l in body:
        l["col"] = None
    if not gutters:
        for l in body:
            l["col"] = 0
        body = merge_rows(body, W)
        return sorted(body, key=lambda l: (round(l["bbox"][1], 0), l["bbox"][0]))
    bounds = [-1e9] + [ (g[0] + g[1]) / 2 for g in gutters] + [1e9]

    def col_of(l):
        x0, x1 = l["bbox"][0], l["bbox"][2]
        for gi, g in enumerate(gutters):
            if x0 < g[0] - 1 and x1 > g[1] + 1:
                return None  # spans a gutter
        cx = (x0 + x1) / 2
        for ci in range(len(bounds) - 1):
            if bounds[ci] <= cx < bounds[ci + 1]:
                return ci
        return 0

    for l in body:
        l["col"] = col_of(l)
    body = merge_rows(body, W)
    spans = sorted([l for l in body if l["col"] is None], key=lambda l: l["bbox"][1])
    cols = [l for l in body if l["col"] is not None]
    out = []
    # merge spanning lines that sit on the same row (e.g. centered titles) into separators
    seps = []
    for s in spans:
        if seps and s["bbox"][1] < seps[-1][1] - 1:
            seps[-1] = (seps[-1][0], max(seps[-1][1], s["bbox"][3]), seps[-1][2] + [s])
        else:
            seps.append((s["bbox"][1], s["bbox"][3], [s]))
    prev_y = -1e9
    for (y0, y1, group) in seps + [(1e9, 1e9, [])]:
        band = [l for l in cols if prev_y - 1 <= (l["bbox"][1] + l["bbox"][3]) / 2 < y0 + 1 and not l.get("_used")]
        for l in band:
            l["_used"] = True
        band.sort(key=lambda l: (l["col"], round(l["bbox"][1], 0), l["bbox"][0]))
        out.extend(band)
        out.extend(sorted(group, key=lambda l: (round(l["bbox"][1], 0), l["bbox"][0])))
        prev_y = y1
    rest = [l for l in cols if not l.get("_used")]
    out.extend(sorted(rest, key=lambda l: (l["col"], l["bbox"][1])))
    for l in cols:
        l.pop("_used", None)
    return out


def merge_rows(lines, W):
    """Merge fragments that sit on the same visual row of the same column (section numbers
    split from titles, equation numbers, detached sub/superscripts, footnote marks)."""
    groups = defaultdict(list)
    for l in lines:
        groups[l.get("col")].append(l)
    out = []
    for col, ls in groups.items():
        ls = sorted(ls, key=lambda l: (l["bbox"][1], l["bbox"][0]))
        rows = []
        for l in ls:
            b = l["bbox"]
            h = b[3] - b[1]
            placed = False
            for r in rows[-4:]:
                rb = r["bbox"]
                rh = rb[3] - rb[1]
                ov = overlap_1d(b[1], b[3], rb[1], rb[3])
                cy = (b[1] + b[3]) / 2
                same = ov >= 0.5 * min(h, rh) or (h < rh * 0.85 and rb[1] - 1 <= cy <= rb[3] + 1)
                if not same:
                    continue
                if overlap_1d(b[0], b[2], rb[0], rb[2]) > 0.3 * min(b[2] - b[0], rb[2] - rb[0]):
                    continue  # overlapping horizontally -> different rows/stacked, not same row
                # horizontal gap to nearest member
                gap = min(abs(b[0] - m["bbox"][2]) if b[0] >= m["bbox"][2] else abs(m["bbox"][0] - b[2]) for m in r["m"])
                t = l["text"].strip()
                if gap > 0.12 * W and not EQNUM_RE.fullmatch(t) and len(t) > 3 and not any(EQNUM_RE.fullmatch(m["text"].strip()) for m in r["m"]):
                    continue
                r["m"].append(l)
                r["bbox"] = bbox_union([r["bbox"], b])
                placed = True
                break
            if not placed:
                rows.append({"bbox": list(b), "m": [l]})
        for r in rows:
            if len(r["m"]) == 1:
                out.append(r["m"][0])
                continue
            ms = sorted(r["m"], key=lambda m: m["bbox"][0])
            main = max(ms, key=lambda m: m["size"] * len(m["text"]))
            mcy = (main["bbox"][1] + main["bbox"][3]) / 2
            mh = main["bbox"][3] - main["bbox"][1]
            texts, riches = [], []
            for m in ms:
                t = m["text"].strip()
                rt = (m.get("rich") or m["text"]).strip()
                if m is not main and m["size"] < main["size"] * 0.85 and t:
                    cy = (m["bbox"][1] + m["bbox"][3]) / 2
                    if cy < mcy - 0.15 * mh:
                        rt = "^{" + rt + "}"
                    elif cy > mcy + 0.1 * mh:
                        rt = "_{" + rt + "}"
                texts.append(t)
                riches.append(rt)
            nl = dict(main)
            nl["text"] = " ".join(texts)
            nl["rich"] = " ".join(riches)
            nl["bbox"] = bbox_union([m["bbox"] for m in ms])
            nl["bold"] = main["bold"] if len(ms) <= 2 else sum(m["bold"] for m in ms) * 2 > len(ms)
            nl["bold"] = all(m["bold"] for m in ms if len(m["text"].strip()) > 3) if any(len(m["text"].strip()) > 3 for m in ms) else main["bold"]
            nl["math"] = max(m.get("math", 0) for m in ms)
            nl["in_table"] = all(m.get("in_table") for m in ms)
            nl["in_figure"] = all(m.get("in_figure") for m in ms)
            nl["merged"] = len(ms)
            out.append(nl)
    return out


CAPTION_RE = re.compile(
    r"^\s*(?P<kind>fig\.?|figure|table|tab\.|algorithm|scheme|chart|plate|supplementary\s+(?:figure|fig\.?|table)|extended\s+data\s+(?:fig\.?|figure|table))\s*(?P<num>[A-Z]?\s?\d+(?:\.\d+)?[a-z]?|[IVX]+)\s*([:.：．|—–]|\s*$|\s+(?=[A-Z\u4e00-\u9fff(]))"
    r"|^\s*(?P<kind2>图版|图|表|算法)\s*(?P<num2>\d+(?:[.-]\d+)?|[一二三四五六七八九十百零〇壹贰叁肆伍陆柒捌玖拾]{1,4})(?=\s|$|[：:．.，,（(])",
    re.I,
)
_CAPTION_PROSE_CONT_RE = re.compile(
    r"^\s*(?:fig\.?|figure|table|tab\.?)\s*(?:[A-Z]?\d+(?:\.\d+)?[a-z]?|[IVX]+)\s+"
    r"(?:shows?|illustrates?|compares?|presents?|demonstrates?|indicates?|summarizes?|reports?|lists?|displays?|depicts?|plots?|gives?|"
    r"is|are|was|were|can|will|has|have|and|or|in|of|to|as|for|with|at|by|on|from|that|which)\b"
    r"|^\s*(?:tables|figures|figs\.)\s*\d"
    r"|^\s*(?:图|表)\s*(?:\d+(?:[.-]\d+)?|[一二三四五六七八九十]+)\s*(?:可知|可见|表明|显示|所示|列出|给出|说明|反映|对比|统计|分别|中|为|是|的|和|与|第\s*[（(]?\s*\d+\s*[）)]?)",
    re.I,
)
_BARE_CAP_REF_RE = re.compile(r"^\s*(?:fig\.?|figure|table|tab\.?)\s*[A-Za-z]?\d+(?:\.\d+)?\.?\s*$", re.I)
HEAD_NUM_RE = re.compile(r"^\s*((?P<num>(\d+(\.\d+){0,3}|[IVX]{1,5}|[A-H](\.\d+){0,3}))[.)]?\s+|(?P<cn>第[一二三四五六七八九十百\d]+[章节部分])\s*|(?P<cnum>[一二三四五六七八九十]+、)\s*|(?P<cpar>[（(][一二三四五六七八九十]+[）)])\s*)(?P<title>\S.{0,120})$")
UNNUM_HEAD_RE = re.compile(r"^\s*[■▪●◆•□▫❖▸►▶\u25a0-\u25ff]*\s*(a\s*b\s*s\s*t\s*r\s*a\s*c\s*t|abstract|résumé|resumen|zusammenfassung|introduction|related work|background|methods?|methodology|materials and methods|results?|discussion|conclusions?|acknowledge?ments?|references|références|bibliographie|bibliography|literatur(?:verzeichnis)?|referencias|bibliografía|appendix|appendices|supplementary.*|experiments?|evaluation|limitations?|summary|keywords|data availability|author contributions|funding|conflicts? of interest|competing interests|摘要|关键词|引言|前言|结论|讨论|参考文献|致谢|附录)\b[\s.:：]*$", re.I)
REF_HEAD_RE = re.compile(
    r"^\s*[■▪●◆•□▫❖▸►▶\u25a0-\u25ff]*\s*((\d+|[IVX]+)\.?\s*)?(references(?:\s+and\s+notes)?|références|bibliography|bibliographie|bibliografía|referencias|literatur(?:verzeichnis)?|literature cited|works cited|"
    r"参考文献(?:与注释)?|注释与参考文献|引用文献|主要参考文献)\s*(?:[:：]|\s*[/—–\-|]\s*[^\n]{1,40})?\s*$",
    re.I,
)
# Heading glued onto the first entry in one text block, e.g. "参考文献 [1] 庞云璇.谈…" or "■REFERENCES (1) ..."
REF_GLUED_RE = re.compile(
    r"^\s*[■▪●◆•□▫❖▸►▶\u25a0-\u25ff]*\s*(?:参考文献|References)\s*[:：]?\s*(?:\[1\]|\(1\)|1\s*[.、)]|[A-Z][a-z]+,\s|[\u4e00-\u9fff]{2,4}[、，,])",
    re.I,
)
EQNUM_RE = re.compile(r"\((\d+(\.\d+)?[a-z]?|[A-Z]\.?\d+)\)\s*$")
MATHCHAR_RE = re.compile(r"[=+−\-×·∑∏∫√∂∇≈≠≤≥∞±→←⇒∈∉⊂⊆∪∩∀∃αβγδεζηθικλμνξπρστυφχψωΓΔΘΛΞΠΣΦΨΩ^_{}|‖⟨⟩]")


NUM_HEAD_LINE_RE = re.compile(r"^\s*(\d+(\.\d+){0,3}\.?|[IVX]{1,5}\.)\s+[A-Z\u3400-\u9fff][^.]*$")


def cap_kind(m):
    if not m:
        return ""
    k = m.group("kind") or m.group("kind2") or ""
    k = k.lower()
    return "table" if (k.startswith("tab") or k == "表" or "table" in k) else ("figure" if k else "")


def cap_label(m):
    if not m:
        return ""
    return ((m.group("kind") or m.group("kind2") or "") + " " + (m.group("num") or m.group("num2") or "")).strip()


def is_mathy(line):
    t = line["text"].strip()
    if not t:
        return False
    letters = sum(c.isalpha() for c in t)
    mc = len(MATHCHAR_RE.findall(t))
    words = re.findall(r"[A-Za-z]{4,}", t)
    # Normal English/CJK prose sentences are never equations even if set in a text+math font like STIX-Regular
    if len(words) >= 4 and mc / max(1, len(t)) <= 0.08:
        return False
    if line.get("math", 0) > 0.35:
        return True
    return mc >= 2 and len(words) <= 3 and mc / max(1, len(t)) > 0.08 and letters / max(1, len(t)) < 0.7


def group_blocks(page, ordered, body_size):
    """Merge ordered lines into paragraph-like blocks."""
    blocks = []
    cur = None
    for l in ordered:
        b = l["bbox"]
        h = max(1.0, b[3] - b[1])
        t = l["text"].strip()
        start_new = True
        if cur is not None:
            last = cur["lines"][-1]
            lb = last["bbox"]
            same_col = last.get("col") == l.get("col")
            gap = b[1] - lb[3]
            size_ok = abs(last["size"] - l["size"]) <= max(0.6, 0.12 * l["size"])
            style_ok = last["bold"] == l["bold"] or len(t) > 60
            xs_ok = overlap_1d(lb[0], lb[2], b[0], b[2]) > 0 or abs(b[0] - lb[0]) < 3 * h
            sz = max(4.0, l["size"])
            right = max(x["bbox"][2] for x in cur["lines"])
            left = min(x["bbox"][0] for x in cur["lines"])
            para_end = (len(cur["lines"]) >= 1 and lb[2] < right - 2.0 * sz and re.search(r"[.!?:。！？；]\s*$", last["text"])
                        and len(cur["lines"]) > 1)
            indent = len(cur["lines"]) >= 2 and 0.8 * sz < b[0] - left < 4 * sz and abs(lb[0] - left) < 0.5 * sz
            if (same_col and size_ok and style_ok and xs_ok and -h * 0.6 <= gap <= max(2.5, h * 0.75)
                    and not (gap > 0.45 * h and len(t) > 0) and not para_end and not indent
                    and not CAPTION_RE.match(t) and not (HEAD_NUM_RE.match(t) and l["bold"] and len(t) < 90)
                    and not REF_HEAD_RE.match(t)):
                start_new = False
                # do not glue equations to prose and vice versa
                if is_mathy(l) != is_mathy(last) and (EQNUM_RE.search(t) or EQNUM_RE.search(last["text"]) or l.get("math", 0) > 0.5 or last.get("math", 0) > 0.5):
                    start_new = True
                # same-row fragments (e.g. equation number) stay in block
            if cur is not None and not start_new and last["bold"] and len(last["text"].strip()) < 80 and not l["bold"]:
                start_new = True  # bold heading line followed by normal text
            if (cur is not None and not start_new and page.get("source") in ("ocr", "pdftotext") and len(cur["lines"]) == 1
                    and NUM_HEAD_LINE_RE.match(last["text"]) and len(last["text"].strip()) < 70):
                start_new = True  # no font info: numbered heading line stands alone
        if start_new:
            cur = {"lines": [l], "page": page["page"], "col": l.get("col")}
            blocks.append(cur)
        else:
            cur["lines"].append(l)
    return blocks


_COMPOUND_HYPHEN_PREFIXES = frozenset({
    "self", "non", "pre", "post", "co", "re", "semi", "anti", "multi", "cross",
    "inter", "intra", "sub", "super", "micro", "macro", "nano", "high", "low",
    "real", "long", "short", "two", "three", "four", "one", "full", "half",
    "well", "all", "mid", "end", "up", "down", "out", "in", "on", "off",
    "over", "under", "meta", "quasi", "pseudo", "auto", "bio", "geo",
    "electro", "thermo", "hydro", "photo", "magneto", "neuro", "socio",
    "open", "closed", "large", "small", "fast", "slow", "wide", "deep",
    "single", "double", "triple", "zero", "first", "second", "third",
    "state", "time", "space", "phase", "field", "power", "grid", "line",
    "fine", "solid", "data", "model", "fault", "error", "energy", "water",
    "difference", "differences", "of", "to", "by", "at", "per",
})
_COMPOUND_HYPHEN_SUFFIXES = frozenset({
    "based", "driven", "free", "like", "wise", "level", "scale", "order",
    "side", "step", "stage", "term", "time", "rate", "type", "mode", "modes",
    "wave", "band", "line", "form", "state", "field", "force", "value",
    "point", "range", "width", "length", "depth", "space", "layer", "phase",
    "dependent", "independent", "tolerant", "tuning", "tuned", "qubit", "dose",
    "sectional", "attention", "dimensional", "world", "scale", "specific", "related",
})


def join_lines(lines, rich=False):
    out = ""
    key = "rich" if rich else "text"
    for l in lines:
        t = l.get(key) or l["text"]
        t = t.rstrip()
        if not out:
            out = t.lstrip()
            continue
        if re.search(r"[A-Za-z]-$", out) and re.match(r"^\s*[a-z]", t):
            # Preserve true compound hyphens (e.g., self-attention, two-qubit, low-dose, solid-state) while dehyphenating soft wraps
            m_pre = re.search(r"([A-Za-z]+)-$", out)
            m_nxt = re.match(r"^\s*([a-z]+)", t)
            pre_w = m_pre.group(1).lower() if m_pre else ""
            nxt_w = m_nxt.group(1).lower() if m_nxt else ""
            if pre_w in _COMPOUND_HYPHEN_PREFIXES or nxt_w in _COMPOUND_HYPHEN_SUFFIXES:
                out = out + t.lstrip()
            else:
                out = out[:-1] + t.lstrip()
        elif re.search(r"[\u3040-\u30ff\u3400-\u9fff，。；：、）」』】》]$", out) and re.match(r"^\s*[\u3040-\u30ff\u3400-\u9fff（「『【《]", t):
            out = out + t.lstrip()
        else:
            out = out + " " + t.lstrip()
    return re.sub(r"[ \t]+", " ", out).strip()


def classify(blocks, pages_by_no, body_size, first_page_no):
    """Assign block types: title, authors, abstract, heading, paragraph, caption, equation,
    footnote, reference, list_item, figure_text, table_text."""
    in_refs = False
    after_refs = False
    title_done = False
    title_block = None
    # Detect Elsevier / publisher journal masthead zone on page 1 ("Contents lists available at ScienceDirect" ... "journal homepage:")
    masthead_y_max = 0.0
    for b in blocks:
        if b["page"] != first_page_no:
            continue
        bt = (b["text"] or "").strip()
        if re.search(r"(?:journal\s+homepage\s*:|contents\s+lists\s+available\s+at\s+sciencedirect)", bt, re.I):
            masthead_y_max = max(masthead_y_max, float(b["bbox"][3]))
    _ARTICLE_TYPE_RE = re.compile(
        r"^(?:full\s+length\s+article|original\s+(?:research\s+)?article|research\s+(?:article|paper)|"
        r"review\s+article|short\s+communication|article|review|letter|correspondence|editorial|perspective|communication|"
        r"《[^》]{1,40}》\s*网络首发论文|网络首发论文|博士学位论文|硕士学位论文|专业学位论文|学位论文)$",
        re.I,
    )
    fp = [
        b for b in blocks
        if b["page"] == first_page_no and b["bbox"][1] < pages_by_no[first_page_no]["height"] * 0.5
        and 6 <= len(b["text"].strip()) < 300 and not b.get("in_figure") and not b.get("in_table")
        and (masthead_y_max <= 0 or b["bbox"][1] >= masthead_y_max - 2.0)
        and not _ARTICLE_TYPE_RE.match(b["text"].strip())
        and not _ARTICLE_TYPE_RE.match(re.sub(r"\s+", "", b["text"].strip()))
    ]
    if not fp:
        fp = [b for b in blocks if b["page"] == first_page_no and b["bbox"][1] < pages_by_no[first_page_no]["height"] * 0.5
              and 6 <= len(b["text"].strip()) < 300 and not b.get("in_figure") and not b.get("in_table")]
    if fp:
        def bsize(b):
            return Counter(round(l["size"], 1) for l in b["lines"]).most_common(1)[0][0]
        cand = max(fp, key=bsize)
        if bsize(cand) >= body_size * 1.2:
            title_block = cand
            # Merge immediate continuation lines of a multi-line title split into separate blocks (e.g. Elsevier Fuel/CES)
            ti = blocks.index(title_block)
            tsize = bsize(title_block)
            to_drop = []
            for nxt_i in range(ti + 1, min(len(blocks), ti + 4)):
                nb = blocks[nxt_i]
                if nb["page"] != first_page_no or nb.get("in_table") or nb.get("in_figure"):
                    break
                nsize = bsize(nb)
                vgap = float(nb["bbox"][1]) - float(title_block["bbox"][3])
                ntxt = (nb["text"] or "").strip()
                if (
                    abs(nsize - tsize) <= max(1.0, 0.12 * tsize)
                    and -tsize * 0.6 <= vgap <= tsize * 1.35
                    and len(ntxt) >= 3 and len(title_block["text"]) + len(ntxt) < 320
                    and not re.search(r"@|https?://|doi\s*:|received\s*:|^\s*(?:abstract|a\s*b\s*s\s*t\s*r\s*a\s*c\s*t|keywords)\b", ntxt, re.I)
                    and not re.search(r"[A-Z][a-z]+\s+[A-Z][a-z]+\s*[a-f\d,*†‡]+,", ntxt)
                ):
                    title_block["lines"].extend(nb["lines"])
                    title_block["text"] = join_lines(title_block["lines"])
                    title_block["rich"] = join_lines(title_block["lines"], rich=True)
                    title_block["bbox"] = bbox_union([l["bbox"] for l in title_block["lines"]])
                    to_drop.append(nxt_i)
                else:
                    break
            for di in reversed(to_drop):
                blocks.pop(di)
    max_page_no = max((int(k) for k in pages_by_no.keys()), default=1)
    _UNHEADED_REF_START_RE = re.compile(
        r"^\s*(?:\[\d{1,3}\]|\d{1,3}\.)\s+(?:[A-Z][a-zA-Z\-']{1,24},\s+[A-Z]\.|[A-Z]\.\s+(?:[A-Z]\.\s+)?[A-Z][a-zA-Z\-']{1,24},)"
    )
    _UNHEADED_REF_YEAR_RE = re.compile(r"(?:\((?:19|20)\d\d[a-z]?\)|,\s*(?:19|20)\d\d\b|arXiv:|doi:|10\.\d{4,9}/)", re.I)

    def _looks_like_unheaded_ref_cluster(idx_start: int) -> bool:
        b0 = blocks[idx_start]
        p0 = int(b0["page"])
        if p0 < max(2, int(max_page_no * 0.40)):
            return False
        t0 = (b0.get("text") or "").strip()
        if not (_UNHEADED_REF_START_RE.match(t0) and _UNHEADED_REF_YEAR_RE.search(t0)):
            return False
        # Confirm at least 1 more bibliographic citation block within the next 4 blocks on the same page
        hits = 0
        for nxt in blocks[idx_start + 1 : min(len(blocks), idx_start + 5)]:
            if int(nxt["page"]) != p0:
                break
            nt = (nxt.get("text") or "").strip()
            if _UNHEADED_REF_START_RE.match(nt) or (re.search(r"(?:^|\s)(?:\[\d{1,3}\]|\d{1,3}\.)\s+[A-Z]", nt) and _UNHEADED_REF_YEAR_RE.search(nt)):
                hits += 1
        return hits >= 1

    for bi, b in enumerate(blocks):
        lines = b["lines"]
        text = b["text"]
        size = Counter(round(l["size"], 1) for l in lines).most_common(1)[0][0]
        b["size"] = size
        bold = sum(1 for l in lines if l["bold"]) / len(lines) > 0.6
        p = pages_by_no[b["page"]]
        H = p["height"]
        y0 = b["bbox"][1]
        t = text.strip()
        typ = "paragraph"
        level = None
        size_ok = p.get("source") in ("pymupdf", "pdfplumber")
        # Check real captions BEFORE in_table/in_figure so figure/table captions inside drawing clusters are never swallowed
        # Exclude TOC / List-of-Figures / List-of-Tables dotted-leader lines ("表 2.1 ... ........ 15")
        is_bare_ref = bool(_BARE_CAP_REF_RE.match(t))
        is_real_caption = bool(
            CAPTION_RE.match(t) and not _CAPTION_PROSE_CONT_RE.match(t)
            and not re.search(r"\.{4,}|…{2,}|·{4,}", t)
            and (not is_bare_ref or bold or lines[0]["bold"])
            and (
                bold or lines[0]["bold"]
                or not size_ok
                or re.match(r"^\s*(?:图版|图|表|算法)", t)
                or re.match(r"^\s*(?:extended\s+data|supplementary|fig\.?|figure|table|tab\.?)[^.\n]{0,20}[:|：—–]", t, re.I)
                or (size < body_size * 0.96 and len(t) > 12)
                or (
                    len(lines) <= 3 and len(t) <= 260 and not is_bare_ref
                    and re.match(r"^\s*(?:extended\s+data\s+|supplementary\s+|supp\.?\s*)?(?:fig\.?|figure|table|tab\.?)\s*(?:[A-Z]?\d+(?:\.\d+)?[a-z]?|[IVX]+)\s*\.\s*(?![a-z])", t, re.I)
                )
            )
        )
        if is_real_caption:
            typ = "caption"
        elif b.get("in_table"):
            typ = "table_text"
        elif b.get("in_figure"):
            typ = "figure_text"
        elif REF_HEAD_RE.match(t):
            typ, level = "heading", 1
            in_refs = True
            after_refs = True
        elif REF_GLUED_RE.match(t) and len(t) > 15:
            typ = "reference"
            in_refs = True
            after_refs = True
        elif b is title_block:
            typ = "title"
            title_done = True
        elif re.match(r"^\s*(?:a\s*b\s*s\s*t\s*r\s*a\s*c\s*t|abstract|摘\s*要)\b", t, re.I) and not in_refs:
            typ = "abstract"
            if len(re.sub(r"\s+", "", t)) < 15:
                typ, level = "heading", 1
        elif (
            len(lines) <= 2 and len(t) <= 110
            and ("=" in t or re.search(r"[≈≤≥≠∑∏∫∂∇√]", t))
            and (EQNUM_RE.search(t) or re.match(r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*\s*=|[-+−]\s*[A-Za-z_])", t))
            and not re.match(r"^\s*(?:\d+(?:\.\d+)*|[IVX]+)\s+[A-Z]", t)
        ):
            typ = "equation"
        elif (len(t) < 120 and len(lines) <= 3 and not t.endswith((",", ";")) and re.search(r"[A-Za-z]{3,}|[\u3400-\u9fff]{2,}", t) and
              ((bold and (HEAD_NUM_RE.match(t) or UNNUM_HEAD_RE.match(t) or size >= body_size * 1.05)) or
               (size_ok and size >= body_size * 1.15 and (HEAD_NUM_RE.match(t) or UNNUM_HEAD_RE.match(t) or len(t) < 70)) or
               (not size_ok and len(lines) == 1 and len(t) < 70 and re.match(r"^\s*(\d+(\.\d+){0,3}\.?|[IVX]{1,5}\.)\s+[A-Z\u3400-\u9fff][^.]*$", t)) or
               (UNNUM_HEAD_RE.match(t) and not t.strip()[:1].islower()) or
               (len(lines) == 1 and len(t) <= 44 and not re.search(r"[。！？；，,：:.]$", t)
                and re.match(r"^\s*(?:[一二三四五六七八九十]+、\s*\S|[（(][一二三四五六七八九十]+[）)]\s*\S)", t)) or
               (HEAD_NUM_RE.match(t) and re.match(r"^\s*\d+(\.\d+)*\.?\s+[A-Z][^.]{0,80}$", t) and not re.search(r"\d\s*$", t)
                and len(t.split()) <= 12 and (bold or size > body_size * 1.0 or lines[0]["text"].isupper())))):
            typ = "heading"
            m = re.match(r"^\s*(\d+(\.\d+){0,3}|[A-H](\.\d+){1,3})[.)]?\s", t)
            if m:
                level = m.group(1).count(".") + 1
            elif re.match(r"^\s*([IVX]{1,5})\.\s", t):
                level = 1
            elif re.match(r"^\s*[A-H]\.\s", t):
                level = 1 if after_refs else 2
            elif re.match(r"^\s*第.+章", t) or re.match(r"^\s*[一二三四五六七八九十]+、", t):
                level = 1
            elif re.match(r"^\s*第.+节", t) or re.match(r"^\s*[（(][一二三四五六七八九十]+[）)]", t):
                level = 2
            else:
                level = None  # decided by font size later
            if REF_HEAD_RE.match(t):
                in_refs = True
            elif in_refs:
                after_refs = True
                in_refs = False
        elif in_refs:
            typ = "reference"
        elif _looks_like_unheaded_ref_cluster(bi):
            # Unheaded reference lists (e.g., Nature 'Online content' numbered bibliography, APS/RevTeX rule-separated '[1]' refs)
            typ = "reference"
            in_refs = True
            after_refs = True
        elif sum(1 for l in lines if is_mathy(l)) / len(lines) >= 0.5 or (EQNUM_RE.search(t) and len(t) < 160 and len(re.findall(r"[a-z]{4,}", t)) <= 4):
            typ = "equation"
        elif size < body_size * 0.88 and y0 > H * 0.6 and re.match(r"^\s*([\d*†‡§¶]|[a-z]\s)", t):
            typ = "footnote"
        elif re.match(r"^\s*([•●▪◦\-–]|\(\w\)|\d+\))\s+", t):
            typ = "list_item"
        b["type"] = typ
        if level:
            b["level"] = level
    # Font-size based levels for unnumbered headings
    hs = sorted({round(b["size"], 1) for b in blocks if b["type"] == "heading"}, reverse=True)
    for b in blocks:
        if b["type"] == "heading" and not b.get("level"):
            b["level"] = min(3, hs.index(round(b["size"], 1)) + 1) if hs else 1
    # journal masthead (above title) & authors / affiliations (between title and abstract/intro) on first page
    seen_title = False
    has_p1_title = any(b["page"] == first_page_no and b["type"] == "title" for b in blocks)
    for b in blocks:
        if b["page"] != first_page_no:
            break
        if b["type"] == "title":
            seen_title = True
            continue
        if b["type"] == "abstract" or (b["type"] == "heading" and (UNNUM_HEAD_RE.match(b["text"]) or
                                                                   re.match(r"^\s*(?:1|I)\.?\s+[A-Z\u4e00-\u9fff]|^\s*一、\s*\S", b["text"]))):
            break
        if (seen_title or has_p1_title) and b["type"] in ("paragraph", "footnote", "list_item", "equation", "heading"):
            b.pop("level", None)
            b["type"] = "front_matter"  # masthead / authors, affiliations, emails, dates


def mark_figure_regions(blocks, body_size):
    """Short text fragments geometrically adjacent to a figure caption (axis labels,
    legend entries, diagram labels) are figure-internal text, not body paragraphs."""
    for i, c in enumerate(blocks):
        if c["type"] != "caption" or cap_kind(CAPTION_RE.match(c["text"])) != "figure":
            continue
        cb = c["bbox"]
        for direction in (-1, 1):
            j = i + direction
            edge = cb[1] if direction < 0 else cb[3]
            while 0 <= j < len(blocks):
                b = blocks[j]
                if b["page"] != c["page"] or b["type"] in ("heading", "caption", "title", "reference"):
                    break
                bb = b["bbox"]
                short = len(b["text"]) < 70 or b.get("size", body_size) < body_size * 0.85
                if b["type"] in ("figure_text",):
                    j += direction
                    continue
                if not short:
                    break
                if direction < 0 and bb[3] > cb[1] + 2:
                    break
                if direction > 0 and bb[1] < cb[3] - 2:
                    break
                b["type"] = "figure_text"
                j += direction
            if direction > 0:
                break  # figures are normally above their caption; below only if nothing above


def split_references(blocks):
    """Split reference-list blocks into single entries without over-splitting wrapped lines."""
    explicit_pat = re.compile(
        r"^\s*([\[［(（]\s*\d{1,4}\s*[\]］)）]|\d{1,3}[.)、]\s*(?=\S)|\[[A-Za-z][A-Za-z+\-]*\d{2,4}[a-z]?\]|[A-Z]\d{1,3}[.)]\s+)"
    )
    out = []
    for b in blocks:
        if b["type"] != "reference":
            out.append(b)
            continue
        lines = b["lines"]
        if not lines:
            out.append(b)
            continue
        explicit_hits = [bool(explicit_pat.match(l["text"].strip())) for l in lines]
        use_explicit_only = sum(explicit_hits) >= 2 or (len(lines) <= 6 and explicit_hits[0])
        xs = Counter(round(l["bbox"][0]) for l in lines)
        left = min(l["bbox"][0] for l in lines)
        indented_cnt = sum(v for k, v in xs.items() if abs(k - left) > 6)
        has_hanging_indent = (
            not use_explicit_only
            and len(lines) >= 4
            and indented_cnt >= max(2, int(len(lines) * 0.35))
        )
        cur = None
        for l, is_exp in zip(lines, explicit_hits):
            starts = is_exp or (has_hanging_indent and abs(l["bbox"][0] - left) < 1.5)
            if cur is None or starts:
                cur = {k: v for k, v in b.items() if k not in ("lines", "text", "bbox", "rich")}
                cur["lines"] = [l]
                out.append(cur)
            else:
                cur["lines"].append(l)
        for e in out:
            if e.get("type") == "reference" and "text" not in e:
                e["text"] = join_lines(e["lines"])
                e["rich"] = join_lines(e["lines"], rich=True)
                e["bbox"] = bbox_union([l["bbox"] for l in e["lines"]])
    # Second pass: in explicitly numbered bibliographies, wrapped continuation lines that ended up as separate
    # reference blocks (narrow two-column layouts) are glued back onto the preceding numbered entry.
    ref_entries = [e for e in out if e.get("type") == "reference"]
    explicit_total = sum(1 for e in ref_entries if explicit_pat.match((e.get("text") or "").strip()))
    if explicit_total >= 2:
        merged = []
        for e in out:
            txt = (e.get("text") or "").strip()
            if e.get("type") == "reference" and REF_HEAD_RE.match(txt):
                e["type"], e["level"] = "heading", 1
                merged.append(e)
                continue
            prev = merged[-1] if merged else None
            if (
                e.get("type") == "reference" and prev is not None and prev.get("type") == "reference"
                and not explicit_pat.match(txt) and prev.get("page") == e.get("page")
                and explicit_pat.match((prev.get("text") or "").strip() if not prev.get("_merged") else prev["_head"])
            ):
                if not prev.get("_merged"):
                    prev["_merged"] = True
                    prev["_head"] = (prev.get("text") or "").strip()
                prev["lines"] = list(prev.get("lines") or []) + list(e.get("lines") or [])
                prev["text"] = join_lines(prev["lines"])
                prev["rich"] = join_lines(prev["lines"], rich=True)
                prev["bbox"] = bbox_union([l["bbox"] for l in prev["lines"]])
                continue
            merged.append(e)
        for e in merged:
            e.pop("_merged", None)
            e.pop("_head", None)
        out = merged
    return out


# --------------------------------------------------------------------------------------
# Tables
# --------------------------------------------------------------------------------------

def table_from_lines(region_lines, words_fn=None):
    """Text-only table reconstruction: rows by y clustering, columns by consensus x-gaps."""
    if not region_lines:
        return None
    rows = []
    for l in sorted(region_lines, key=lambda l: ((l["bbox"][1] + l["bbox"][3]) / 2, l["bbox"][0])):
        cy = (l["bbox"][1] + l["bbox"][3]) / 2
        h = l["bbox"][3] - l["bbox"][1]
        if rows and abs(rows[-1]["cy"] - cy) < max(2.0, 0.45 * h):
            rows[-1]["items"].append(l)
        else:
            rows.append({"cy": cy, "items": [l]})
    # cell fragments = lines split at large internal gaps were already separated by extraction
    frags = []
    for r in rows:
        r["items"].sort(key=lambda l: l["bbox"][0])
        for l in r["items"]:
            frags.append(l)
    if len(rows) < 2:
        return None
    # column boundaries: x-intervals covered by fragments; merge overlapping
    ivs = sorted([(l["bbox"][0], l["bbox"][2]) for l in frags])
    merged = []
    for a, b in ivs:
        if merged and a <= merged[-1][1] + 2.0:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    # header rows that span many columns create single wide intervals -> recompute ignoring wide frags
    if len(merged) <= 1:
        narrow = [l for l in frags if (l["bbox"][2] - l["bbox"][0]) < 0.5 * (max(f["bbox"][2] for f in frags) - min(f["bbox"][0] for f in frags))]
        ivs = sorted([(l["bbox"][0], l["bbox"][2]) for l in narrow])
        merged = []
        for a, b in ivs:
            if merged and a <= merged[-1][1] + 2.0:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
    ncol = len(merged)
    if ncol < 2 or ncol > 30:
        return None
    grid = []
    spans = []
    for ri, r in enumerate(rows):
        cells = [""] * ncol
        for l in r["items"]:
            cs = [ci for ci, (a, b) in enumerate(merged) if overlap_1d(a, b, l["bbox"][0], l["bbox"][2]) > 0.5]
            if not cs:
                cx = (l["bbox"][0] + l["bbox"][2]) / 2
                cs = [min(range(ncol), key=lambda ci: abs((merged[ci][0] + merged[ci][1]) / 2 - cx))]
            ci = cs[0]
            cells[ci] = (cells[ci] + " " + l["text"].strip()).strip()
            if len(cs) > 1:
                spans.append({"row": ri, "col": cs[0], "colspan": len(cs)})
        grid.append(cells)
    return {"rows": grid, "n_rows": len(grid), "n_cols": ncol, "spans": spans,
            "bbox": rnd(bbox_union([l["bbox"] for l in frags]))}


def split_line_by_gaps(page_lines_raw):
    return page_lines_raw


def _is_non_data_layout_grid(pno: int, rows: list[list[str]]) -> bool:
    """Filter publisher front-matter layout boxes (Elsevier ARTICLE INFO | ABSTRACT, Chinese vol/issue mastheads),
    single-row chart-axis frames, TOC dotted-leader pages, algorithm boxes, and numbered display-equation grids."""
    if not rows:
        return True
    non_empty_rows = [" ".join(str(c or "").strip() for c in r if str(c or "").strip()) for r in rows]
    non_empty_rows = [s for s in non_empty_rows if s]
    # A valid data table must have at least 2 non-empty rows (rejects 1-row chart-axis / plot-frame grids)
    if len(non_empty_rows) < 2:
        return True
    if pno == 1:
        top_txt = " ".join(str(c or "") for r in rows[:3] for c in r)
        if re.search(r"A\s*R\s*T\s*I\s*C\s*L\s*E\s+I\s*N\s*F\s*O|A\s*B\s*S\s*T\s*R\s*A\s*C\s*T", top_txt, re.I):
            return True
        if len(rows) <= 3 and re.search(r"第\s*\d+\s*卷.{0,12}第\s*\d+\s*期|Vol\.?\s*\d+.{0,10}No\.?\s*\d+", top_txt, re.I):
            return True
    # Dotted-leader TOC / List of Figures / List of Tables misdetected as multi-column tables
    if len(non_empty_rows) >= 4:
        dot_leader_rows = sum(1 for s in non_empty_rows if re.search(r"\.{4,}|…{2,}|·{4,}", s))
        if dot_leader_rows >= max(3, int(len(non_empty_rows) * 0.35)):
            return True
    # Algorithm / pseudocode boxes with top/bottom rules misdetected as 1-2 col tables (e.g. DDPM Algorithm 1-4)
    n_cols = max((len(r) for r in rows), default=0)
    if n_cols <= 2:
        top_joined = " ".join(str(c or "") for r in rows[:3] for c in r)
        if re.search(r"\bAlgorithm\s*\d+\b", top_joined, re.I) or (
            len(rows) >= 3 and sum(1 for r in rows if any(re.match(r"^\s*\d+\s*:\s*(?:repeat|for|while|if|return|send|receive|input|output|require|ensure|initialize|until)\b", str(c or ""), re.I) for c in r)) >= 2
        ):
            return True
    # Pure display-equation list misdetected as a 2-col table (col 2 is mostly "(1)", "(2)", "(3)"...)
    if n_cols == 2 and len(rows) >= 3:
        c2 = [str(r[1] or "").strip() for r in rows if len(r) > 1 and str(r[1] or "").strip()]
        if len(c2) >= 2 and sum(1 for x in c2 if re.fullmatch(r"\(\d+[a-z]?\)", x)) >= max(2, int(len(c2) * 0.7)):
            return True
    return False


def _detect_tables_pdfplumber(path, page_nos, password=None):
    """Fallback ruled-table detector using pdfplumber when PyMuPDF find_tables is unavailable."""
    res = defaultdict(list)
    try:
        import pdfplumber  # type: ignore
    except Exception:
        return res, False
    try:
        with pdfplumber.open(path, password=password or "") as pdf:
            for pno in page_nos:
                if pno - 1 >= len(pdf.pages):
                    continue
                pg = pdf.pages[pno - 1]
                try:
                    ft = pg.find_tables()
                except Exception:
                    continue
                for tb in ft:
                    try:
                        data = tb.extract()
                    except Exception:
                        continue
                    if not data or len(data) < 2 or max(len(r) for r in data) < 2:
                        continue
                    rows, rowspans = split_stacked_rows([[clean_text(c).strip() if c is not None else None for c in r] for r in data])
                    clean_rows = [[c if c is not None else "" for c in r] for r in rows]
                    if _is_non_data_layout_grid(pno, clean_rows):
                        continue
                    filled = sum(1 for r in clean_rows for c in r if c)
                    total = sum(len(r) for r in clean_rows)
                    if total == 0 or filled / total < 0.3:
                        continue
                    res[pno].append({
                        "bbox": rnd(list(tb.bbox)),
                        "rows": clean_rows,
                        "merged_cells": sum(1 for r in rows for c in r if c is None),
                        "rowspans": rowspans,
                        "n_rows": len(clean_rows),
                        "n_cols": max(len(r) for r in clean_rows),
                        "method": "pdfplumber.find_tables(fallback)",
                        "degraded_table_fallback": True,
                        "header": None,
                    })
        return res, True
    except Exception as e:
        log("pdfplumber table fallback failed:", e)
        return res, False


def detect_tables_pymupdf(path, page_nos, password=None, warnings_out=None, pages_by_no=None):
    """Use PyMuPDF find_tables (with PyMuPDF 2.x ONNX layout disabled, smart page pre-filter & pdfplumber fallback)."""
    res = defaultdict(list)
    ft_err = None
    _tbl_cap_re = re.compile(r"^\s*(?:extended\s+data\s+|supplementary\s+|supp\.?\s*)?(?:table|tab\.?|附?表)\s*(?:[A-Za-z]?\d+|[IVX]+|[一二三四五六七八九十]+)", re.I)
    try:
        try:
            import pymupdf as fitz
        except Exception:
            import fitz  # type: ignore
        try:
            fitz.TOOLS.mupdf_display_errors(False)
        except Exception:
            pass
        doc = fitz.open(path)
        if doc.needs_pass:
            doc.authenticate(password or "")
        for pno in page_nos:
            # Fast pre-filter: skip pages with neither horizontal rules nor table caption, and skip ultra-dense vector plot pages
            if pages_by_no and pno in pages_by_no:
                pm = pages_by_no[pno]
                has_cap = any(_tbl_cap_re.match((ln.get("text") or "").strip()) for ln in (pm.get("lines") or []))
                n_hrules = len(pm.get("hrules") or [])
                raw_dc = int(pm.get("drawing_count") or len(pm.get("drawings") or []))
                if n_hrules < 2 and not has_cap:
                    continue
                if raw_dc > 5000 and not has_cap:
                    continue
                if raw_dc > 12000:
                    continue
            page = doc[pno - 1]
            try:
                tf = page.find_tables(use_layout=False)
            except TypeError:
                tf = page.find_tables()
            except Exception as exc:
                ft_err = f"{type(exc).__name__}: {exc}"
                log("find_tables failed:", ft_err)
                # Stop hammering broken find_tables (e.g., missing PyYAML dependency) across every page
                if isinstance(exc, (ImportError, ModuleNotFoundError)) or "No module named" in str(exc):
                    break
                continue
            for t in tf.tables:
                try:
                    data = t.extract()
                except Exception:
                    continue
                if not data or len(data) < 2 or max(len(r) for r in data) < 2:
                    continue
                rows, rowspans = split_stacked_rows([[clean_text(c).strip() if c is not None else None for c in r] for r in data])
                clean_rows = [[c if c is not None else "" for c in r] for r in rows]
                if _is_non_data_layout_grid(pno, clean_rows):
                    continue
                tbb = list(t.bbox)
                # Reject uncaptioned plot-internal grid frames sitting inside embedded figure bitmaps on pages without a table caption
                if pages_by_no and pno in pages_by_no:
                    pm_c = pages_by_no[pno]
                    has_cap_c = any(_tbl_cap_re.match((ln.get("text") or "").strip()) for ln in (pm_c.get("lines") or []))
                    if not has_cap_c and any(inside(tbb, ib, tol=4.0, frac=0.45) for ib in (pm_c.get("images") or [])):
                        continue
                filled = sum(1 for r in clean_rows for c in r if c)
                total = sum(len(r) for r in clean_rows)
                if total == 0 or filled / total < 0.3:
                    continue
                hdr = None
                try:
                    hdr = [clean_text(h or "") for h in t.header.names] if t.header and not t.header.external else None
                except Exception:
                    pass
                res[pno].append({"bbox": rnd(list(t.bbox)), "rows": clean_rows,
                                 "merged_cells": sum(1 for r in rows for c in r if c is None),
                                 "rowspans": rowspans,
                                 "n_rows": len(clean_rows), "n_cols": max(len(r) for r in clean_rows), "method": "pymupdf.find_tables(lines)",
                                 "header": hdr})
        doc.close()
    except Exception as e:
        ft_err = f"{type(e).__name__}: {e}"
        log("find_tables unavailable:", ft_err)
    if ft_err and not any(res.values()):
        fb_res, fb_ok = _detect_tables_pdfplumber(path, page_nos, password)
        if fb_ok:
            res = fb_res
            msg = f"pymupdf.find_tables degraded ({ft_err}); fell back to pdfplumber table detection (visual verify forced)"
        else:
            msg = f"pymupdf.find_tables degraded ({ft_err}); fell back to column-isolated text-alignment table detection (visual verify forced)"
        log(msg)
        if warnings_out is not None:
            warnings_out.append(msg)
    return res


def split_stacked_rows(rows):
    """Tables ruled only by a few horizontal lines (booktabs) come back with several
    logical rows stacked inside one cell ("a\nb\nc"). Split such rows when at least two
    cells carry the same number k>1 of text lines; single-line cells in that row are kept
    in the first sub-row and reported as rowspan (merged vertical cell)."""
    out, spans = [], []
    for r in rows:
        cnt = [len(c.split("\n")) if c else 0 for c in r]
        k = max(cnt) if cnt else 0
        if k > 1 and sum(1 for c in cnt if c == k) >= 2 and all(c in (0, 1, k) for c in cnt):
            base = len(out)
            for i in range(k):
                nr = []
                for ci, c in enumerate(r):
                    if c is None:
                        nr.append(None)
                    elif cnt[ci] == k:
                        nr.append(c.split("\n")[i].strip())
                    else:
                        nr.append(c.replace("\n", " ") if i == 0 else "")
                        if i == 0 and c:
                            spans.append({"row": base, "col": ci, "rowspan": k})
                out.append(nr)
        else:
            out.append([c.replace("\n", " ") if c else c for c in r])
    return out, spans


def drawing_clusters(p, W, H):
    """Rough figure regions from vector drawings: cluster drawing rects; keep big clusters
    that contain many primitives (plots/diagrams), excluding table rules."""
    rects = [d for d in p.get("drawings", []) if (d[2] - d[0]) < W * 0.95 and not ((d[3] - d[1]) < 2.5)]
    if len(rects) < 8:
        return []
    clusters = []
    for r in sorted(rects, key=lambda r: (r[1], r[0])):
        for c in clusters:
            cb = c["b"]
            if r[0] <= cb[2] + 8 and r[2] >= cb[0] - 8 and r[1] <= cb[3] + 8 and r[3] >= cb[1] - 8:
                c["b"] = bbox_union([cb, r])
                c["n"] += 1
                break
        else:
            clusters.append({"b": list(r), "n": 1})
    out = []
    for c in clusters:
        b = c["b"]
        if c["n"] >= 8 and (b[2] - b[0]) * (b[3] - b[1]) > 0.02 * W * H:
            out.append(b)
    return out


def words_in_rect_pymupdf(path, pno, rect, password=None):
    try:
        try:
            import pymupdf as fitz
        except Exception:
            import fitz  # type: ignore
        doc = fitz.open(path)
        if doc.needs_pass:
            doc.authenticate(password or "")
        ws = doc[pno - 1].get_text("words", clip=fitz.Rect(*rect))
        doc.close()
        return [{"text": clean_text(w[4]), "bbox": [w[0], w[1], w[2], w[3]]} for w in ws]
    except Exception:
        return None


def words_to_cells(words, gap_factor=0.9):
    """Group words into cell fragments: same row, horizontal gap < gap_factor*height."""
    words = sorted(words, key=lambda w: ((w["bbox"][1] + w["bbox"][3]) / 2, w["bbox"][0]))
    rows = []
    for w in words:
        cy = (w["bbox"][1] + w["bbox"][3]) / 2
        h = w["bbox"][3] - w["bbox"][1]
        if rows and abs(rows[-1]["cy"] - cy) < max(1.5, 0.4 * h):
            rows[-1]["w"].append(w)
        else:
            rows.append({"cy": cy, "w": [w]})
    frags = []
    for r in rows:
        r["w"].sort(key=lambda w: w["bbox"][0])
        cur = None
        for w in r["w"]:
            h = w["bbox"][3] - w["bbox"][1]
            if cur and w["bbox"][0] - cur["bbox"][2] < gap_factor * h * 0.6:
                cur["text"] += " " + w["text"]
                cur["bbox"] = bbox_union([cur["bbox"], w["bbox"]])
            else:
                cur = {"text": w["text"], "bbox": list(w["bbox"])}
                frags.append(cur)
    return frags


def table_to_md(rows):
    if not rows:
        return ""
    n = max(len(r) for r in rows)
    def esc(c):
        s = (c or "").replace("|", "\\|").replace("\n", " ")
        s = re.sub(r"/\\+%", "/%", s)
        s = re.sub(r"\\+%", "%", s)
        return s
    out = ["| " + " | ".join(esc(c) for c in rows[0] + [""] * (n - len(rows[0]))) + " |",
           "|" + "---|" * n]
    for r in rows[1:]:
        out.append("| " + " | ".join(esc(c) for c in r + [""] * (n - len(r))) + " |")
    return "\n".join(out)


# --------------------------------------------------------------------------------------
# Main pipeline
# --------------------------------------------------------------------------------------

def parse(path, out_dir, ocr="auto", lang=None, pages_spec=None, dpi=300, max_ocr_pages=40, password=None,
          backend="auto", workers=3):
    _utf8_stdio()
    t0 = time.time()
    os.makedirs(out_dir, exist_ok=True)
    warnings = []
    h = hashlib.sha256()
    file_bytes = 0
    head_bytes = b""
    tail_bytes = b""
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            if len(head_bytes) < 4096:
                head_bytes += chunk[: 4096 - len(head_bytes)]
            tail_bytes = (tail_bytes + chunk)[-4096:]
            h.update(chunk)
            file_bytes += len(chunk)
    sha = h.hexdigest()
    if not head_bytes[:1024].lstrip().startswith(b"%PDF") and b"%PDF" not in head_bytes[:1024]:
        warnings.append("file does not start with %PDF header; may not be a PDF")
    if b"/Encrypt" in tail_bytes or b"/Encrypt" in head_bytes:
        warnings.append("PDF has an /Encrypt dictionary (encrypted); text extraction may be restricted")
    # page count
    meta = None
    pages = None
    errors = []
    order = ["pymupdf", "pdfplumber", "pdftotext", "pypdf"] if backend == "auto" else [backend]
    for be in order:
        try:
            if be == "pymupdf":
                try:
                    import pymupdf as fitz  # noqa
                except Exception:
                    import fitz  # type: ignore  # noqa
                d = fitz.open(path)
                if d.needs_pass and not d.authenticate(password or ""):
                    raise PermissionError("password required")
                n = d.page_count
                d.close()
                want = parse_pages_arg(pages_spec, n)
                meta, pages = load_pymupdf(path, want, password)
            elif be == "pdfplumber":
                import pdfplumber
                with pdfplumber.open(path, password=password or "") as pp:
                    n = len(pp.pages)
                want = parse_pages_arg(pages_spec, n)
                meta, pages = load_pdfplumber(path, want, password)
            elif be == "pdftotext":
                meta, pages = load_pdftotext(path, set(parse_pages_arg(pages_spec, 10000)), password, pages_spec=pages_spec)
            elif be == "pypdf":
                try:
                    import pypdf as _pypdf
                except Exception:
                    import PyPDF2 as _pypdf  # type: ignore
                rd = _pypdf.PdfReader(path)
                if getattr(rd, "is_encrypted", False) and not rd.decrypt(password or ""):
                    raise PermissionError("password required")
                n = len(rd.pages)
                want = parse_pages_arg(pages_spec, n)
                meta, pages = load_pypdf(path, want, password)
            else:
                raise ValueError(f"unknown backend: {be}")
            break
        except PermissionError as e:
            errors.append(f"{be}: {e}")
            meta = {"backend": None, "error": "encrypted"}
            break
        except Exception as e:
            errors.append(f"{be}: {type(e).__name__}: {e}")
            continue
    if pages is None:
        result = {"status": "failed", "errors": errors, "source": {"path": path, "sha256": sha}, "warnings": warnings}
        with open(os.path.join(out_dir, "doc.json"), "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=1)
        print("PARSE FAILED: " + "; ".join(errors))
        return result
    if errors:
        warnings.append("backend fallbacks: " + "; ".join(errors))

    # ---- per-page text-layer quality & OCR decision
    lang = lang or default_lang()
    ocr_pages = []
    page_quality = {}
    for p in pages:
        txt = "".join(l["text"] for l in p["lines"])
        nchar = len(re.sub(r"\s", "", txt))
        g = garble_ratio(txt)
        anom_g, anom_reason = assess_page_text_anomaly(p["lines"], txt)
        if anom_g > g:
            g = anom_g
        img_area = sum((b[2] - b[0]) * (b[3] - b[1]) for b in p["images"]) / max(1.0, p["width"] * p["height"])
        q = {"chars": nchar, "garbled_ratio": round(g, 3), "image_cover": round(min(1.0, img_area), 2)}
        if anom_reason:
            q["text_anomaly"] = anom_reason
        reason = None
        if ocr == "force":
            reason = "forced"
        elif ocr == "auto":
            if nchar < 25 and (img_area > 0.25 or nchar == 0):
                reason = "no text layer (scanned/image page)"
            elif g > 0.25:
                reason = f"garbled text layer ({g:.0%} bad glyphs)"
            elif img_area > 0.7 and nchar < 200:
                reason = "page is mostly an image with little text"
        q["ocr_reason"] = reason
        page_quality[p["page"]] = q
        if reason:
            ocr_pages.append(p)
    ocr_done = []
    if ocr_pages:
        if not find_tool("tesseract"):
            warnings.append(f"{len(ocr_pages)} page(s) need OCR but tesseract is not installed: "
                            + ",".join(str(p['page']) for p in ocr_pages))
        else:
            todo = ocr_pages[:max_ocr_pages]
            if len(ocr_pages) > max_ocr_pages:
                warnings.append(f"OCR limited to first {max_ocr_pages} of {len(ocr_pages)} pages needing it")
            tmp = tempfile.mkdtemp(prefix="sciparse_ocr_")

            def job(p):
                try:
                    return p, ocr_page(path, p["page"], p["width"], p["height"], dpi, lang, tmp, password), None
                except Exception as e:
                    return p, None, str(e)
            with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                for p, lines, err in ex.map(job, todo):
                    if err:
                        warnings.append(f"OCR failed on page {p['page']}: {err}")
                        continue
                    p["lines"] = lines
                    p["source"] = "ocr"
                    ocr_done.append(p["page"])
                    confs = [l["conf"] for l in lines if l["conf"] is not None]
                    page_quality[p["page"]]["ocr_mean_conf"] = round(sum(confs) / len(confs), 1) if confs else None
            shutil.rmtree(tmp, ignore_errors=True)

    # ---- running headers / footers
    rep = detect_running(pages)
    all_body = [l for p in pages for l in p["lines"] if not l.get("role")]
    sz = Counter()
    for l in all_body:
        sz[round(l["size"], 1)] += len(l["text"])
    body_size = sz.most_common(1)[0][0] if sz else 10.0

    pages_by_no = {p["page"]: p for p in pages}

    # ---- tables (ruled) first so their lines are not merged into paragraphs
    # Pass pages_by_no for fast pre-filter (skips non-table pages & ultra-dense vector scatter-plot pages) and use_layout=False
    tables_by_page = detect_tables_pymupdf(
        path, [p["page"] for p in pages if p["source"] != "ocr"], password, warnings_out=warnings, pages_by_no=pages_by_no
    ) if meta.get("backend") == "pymupdf" else {}
    page_gutters = {}

    all_blocks = []
    page_info = []
    # Pre-pass: mark in_table / in_figure and detect per-page gutters, then let table/figure-heavy pages
    # in predominantly 2-column documents inherit the consensus center gutter so one-sided tables never bleed into prose.
    raw_gutters_by_page = {}
    for p in pages:
        W, H = p["width"], p["height"]
        fig_regions = [] if p["source"] == "ocr" else [b for b in p["images"] if 0.01 * W * H < (b[2] - b[0]) * (b[3] - b[1]) < 0.8 * W * H]
        fig_regions += drawing_clusters(p, W, H)
        tbls = tables_by_page.get(p["page"], [])
        for l in p["lines"]:
            if l.get("role"):
                continue
            for t in tbls:
                if inside(l["bbox"], t["bbox"]):
                    l["in_table"] = True
            for fr in fig_regions:
                if inside(l["bbox"], fr, frac=0.8) and len(l["text"]) < 80:
                    l["in_figure"] = True
        raw_gutters_by_page[p["page"]] = find_gutters(p["lines"], W, H)

    # Consensus 2-column gutter for predominantly 2-column documents
    two_col_gs = [g[0] for g in raw_gutters_by_page.values() if len(g) == 1]
    consensus_g = None
    if len(pages) >= 4 and len(two_col_gs) >= max(3, int(len(pages) * 0.55)):
        gx0_med = sorted(x[0] for x in two_col_gs)[len(two_col_gs) // 2]
        gx1_med = sorted(x[1] for x in two_col_gs)[len(two_col_gs) // 2]
        consensus_g = (gx0_med, gx1_med)

    for p in pages:
        W, H = p["width"], p["height"]
        gutters = raw_gutters_by_page.get(p["page"], [])
        if not gutters and consensus_g is not None and p["page"] > 1:
            gx0, gx1 = consensus_g
            all_vis = [l for l in p["lines"] if not l.get("role") and abs(l["dir"][1]) < 0.5]
            if len(all_vis) >= 6:
                cross_lines = [l for l in all_vis if l["bbox"][0] < gx0 - 2.0 and l["bbox"][2] > gx1 + 2.0]
                non_cross = [l for l in all_vis if not (l["bbox"][0] < gx0 - 2.0 and l["bbox"][2] > gx1 + 2.0)]
                left_c = sum(1 for l in non_cross if l["bbox"][2] <= gx0 + 4.0)
                right_c = sum(1 for l in non_cross if l["bbox"][0] >= gx1 - 4.0)
                # Inherit consensus 2-column gutter when both sides have content (including tables/figures) and <35% lines cross center
                if left_c >= 3 and right_c >= 3 and (len(cross_lines) / len(all_vis)) < 0.35:
                    gutters = [consensus_g]
        page_gutters[p["page"]] = gutters
        ordered = order_lines(p["lines"], gutters, W, H)
        blocks = group_blocks(p, ordered, body_size)
        for b in blocks:
            b["text"] = join_lines(b["lines"])
            b["rich"] = join_lines(b["lines"], rich=True)
            b["bbox"] = bbox_union([l["bbox"] for l in b["lines"]])
            b["in_table"] = all(l.get("in_table") for l in b["lines"])
            b["in_figure"] = all(l.get("in_figure") for l in b["lines"])
        all_blocks.extend(blocks)
        roles = Counter(l.get("role") for l in p["lines"] if l.get("role"))
        page_info.append({"page": p["page"], "width": round(W, 1), "height": round(H, 1), "source": p["source"],
                          "columns": len(gutters) + 1, "gutters": [[round(a, 1), round(b, 1)] for a, b in gutters],
                          "removed": {k: v for k, v in roles.items()},
                          "removed_text": _merge_removed_lines([l for l in p["lines"] if l.get("role")])[:8],
                          **page_quality.get(p["page"], {})})
    first_page = pages[0]["page"] if pages else 1
    classify(all_blocks, pages_by_no, body_size, first_page)
    all_blocks = split_references(all_blocks)
    mark_figure_regions(all_blocks, body_size)

    # ---- ids, sections, captions
    per_page_count = Counter()
    section_stack = []
    outline = []
    for b in all_blocks:
        per_page_count[b["page"]] += 1
        b["id"] = f"p{b['page']}.b{per_page_count[b['page']]}"
        if b["type"] == "heading":
            lvl = b.get("level", 1)
            section_stack = [s for s in section_stack if s[0] < lvl] + [(lvl, b["text"][:100])]
            outline.append({"level": lvl, "title": b["text"][:200], "page": b["page"], "block": b["id"]})
        b["section"] = " > ".join(s[1] for s in section_stack)

    # ---- tables: attach captions; text-based reconstruction for captioned tables without ruled detection
    tables = []
    tcount = 0
    captions = [b for b in all_blocks if b["type"] == "caption"]
    for pno, tl in sorted(tables_by_page.items()):
        for t in tl:
            tcount += 1
            t["id"] = f"T{tcount}"
            t["page"] = pno
            tables.append(t)
    for c in captions:
        m = CAPTION_RE.match(c["text"])
        kind = cap_kind(m)
        if kind != "table":
            continue
        same = [t for t in tables if t["page"] == c["page"] and not t.get("caption")]
        if same:
            # nearest table vertically
            t = min(same, key=lambda t: min(abs(t["bbox"][1] - c["bbox"][3]), abs(c["bbox"][1] - t["bbox"][3])))
            if min(abs(t["bbox"][1] - c["bbox"][3]), abs(c["bbox"][1] - t["bbox"][3])) < 120:
                t["caption"] = c["text"]
                t["caption_block"] = c["id"]
                t["label"] = cap_label(m)
                continue
        # text-based reconstruction: strictly respect page column gutters so right-col tables never swallow left-col prose
        p = pages_by_no[c["page"]]
        W_pg = float(p["width"])
        cb = c["bbox"]
        pg_g = page_gutters.get(c["page"]) or []
        col_x0, col_x1 = 0.0, W_pg
        if pg_g:
            g_bounds = [0.0] + [0.5 * (g[0] + g[1]) for g in pg_g] + [W_pg]
            for gi in range(len(g_bounds) - 1):
                gx0, gx1 = g_bounds[gi], g_bounds[gi + 1]
                if cb[0] >= gx0 - 6.0 and cb[2] <= gx1 + 6.0:
                    col_x0, col_x1 = gx0, gx1
                    break
        def _in_col_span(bb):
            bw = max(1.0, float(bb[2]) - float(bb[0]))
            ov = overlap_1d(float(bb[0]), float(bb[2]), col_x0, col_x1)
            return (ov / bw) >= 0.65
        below = [b for b in all_blocks if b["page"] == c["page"] and b is not c and b["bbox"][1] >= cb[3] - 1
                 and _in_col_span(b["bbox"])]
        above = [b for b in all_blocks if b["page"] == c["page"] and b is not c and b["bbox"][3] <= cb[1] + 1
                 and _in_col_span(b["bbox"])]
        region = None
        # Table captions (表 1 / Table 1) sit ABOVE the table body in standard journals; check 'below' first so preceding prose isn't mistaken for table rows
        for cand, direction in ((below, "below"), (above, "above")):
            cand = sorted(cand, key=lambda b: (b["bbox"][1] if direction == "below" else -b["bbox"][3]))
            picked = []
            last_edge = cb[3] if direction == "below" else cb[1]
            max_gap = 42 if direction == "below" else 26
            for b in cand:
                gap = (b["bbox"][1] - last_edge) if direction == "below" else (last_edge - b["bbox"][3])
                if gap > max_gap:
                    break
                b_txt = (b.get("text") or "").strip()
                is_prose_para = (
                    b["type"] == "paragraph"
                    and not b.get("in_table")
                    and (
                        len(b_txt) > 220
                        or (
                            bool(picked)
                            and len(re.findall(r"[A-Za-z]{4,}", b_txt)) >= 8
                            and not re.search(r"\d", b_txt)
                            and bool(re.search(r"[.;。；]\s*$", b_txt))
                            and abs(float(b.get("size") or body_size) - body_size) <= 1.2
                        )
                    )
                )
                if b["type"] in ("heading", "caption", "title") or is_prose_para:
                    break
                picked.append(b)
                last_edge = b["bbox"][3] if direction == "below" else b["bbox"][1]
            if len(picked) >= 2 or (picked and sum(len(b["lines"]) for b in picked) >= 3):
                region = (picked, direction)
                break
        if not region:
            # Preserve captioned image/vector tables (e.g., Nature Extended Data Table 1, vector-drawn Chinese tables)
            tcount += 1
            tables.append({
                "id": f"T{tcount}",
                "page": c["page"],
                "caption": c["text"],
                "caption_block": c["id"],
                "label": cap_label(m),
                "bbox": rnd(c["bbox"]),
                "rows": [],
                "n_rows": 0,
                "n_cols": 0,
                "method": "image_or_graphic_table (inspect rendered page/crop)",
            })
            continue
        picked, direction = region
        rb = bbox_union([b["bbox"] for b in picked])
        rb = [max(col_x0, rb[0]), rb[1], min(col_x1, rb[2]), rb[3]]
        words = words_in_rect_pymupdf(path, c["page"], rb, password) if meta.get("backend") == "pymupdf" and p["source"] != "ocr" else None
        frags = words_to_cells(words) if words else [l for b in picked for l in b["lines"]]
        tb = table_from_lines(frags)
        if not tb:
            tcount += 1
            tables.append({
                "id": f"T{tcount}",
                "page": c["page"],
                "caption": c["text"],
                "caption_block": c["id"],
                "label": cap_label(m),
                "bbox": rnd(bbox_union([c["bbox"], rb]) or c["bbox"]),
                "rows": [],
                "n_rows": 0,
                "n_cols": 0,
                "method": "image_or_graphic_table (inspect rendered page/crop)",
            })
            continue
        tcount += 1
        tb.update({"id": f"T{tcount}", "page": c["page"], "caption": c["text"], "caption_block": c["id"], "label": cap_label(m),
                   "degraded_table_fallback": True,
                   "method": "text-alignment (words clustered into rows/columns; verify against page)"})
        tables.append(tb)
        for b in picked:
            b["type"] = "table_text"
            b["table"] = tb["id"]
    for t in tables:
        t["markdown"] = table_to_md(t["rows"])
        for b in all_blocks:
            if b["page"] == t["page"] and b["type"] in ("table_text", "paragraph") and inside(b["bbox"], t["bbox"], frac=0.8):
                b["type"] = "table_text"
                b["table"] = t["id"]
    # header row hint and cross-page continuation hint
    for i, t in enumerate(tables):
        cap = t.get("caption", "") or ""
        if re.search(r"(continued|cont\.|续)", cap, re.I) and i > 0:
            t["continues"] = tables[i - 1]["id"]
        elif i > 0 and not cap and tables[i - 1]["page"] == t["page"] - 1 and tables[i - 1]["n_cols"] == t["n_cols"]:
            t["possible_continuation_of"] = tables[i - 1]["id"]

    # ---- figures, equations, footnotes, references
    figures = []
    fig_captions_by_page = defaultdict(list)
    for c in captions:
        m = CAPTION_RE.match(c["text"])
        if cap_kind(m) != "table":
            fig_captions_by_page[c["page"]].append((c, m))
    for pno, cap_list in sorted(fig_captions_by_page.items()):
        p = pages_by_no[pno]
        W, H = p["width"], p["height"]
        # Filter tiny icons/logos (<12pt) while keeping real figure sub-panels; include vector drawing clusters too
        imgs = [b for b in p["images"] if (b[2] - b[0]) > 12 and (b[3] - b[1]) > 12]
        dclusters = drawing_clusters(p, W, H)
        cap_list_sorted = sorted(cap_list, key=lambda pair: pair[0]["bbox"][1])
        for idx_c, (c, m) in enumerate(cap_list_sorted):
            cb = c["bbox"]
            prev_cap_y = cap_list_sorted[idx_c - 1][0]["bbox"][3] if idx_c > 0 else 0.0
            # Collect all images & vector clusters sitting above this caption (and below the previous figure caption)
            above_objs = [
                b for b in (imgs + dclusters)
                if b[3] <= cb[1] + 25 and b[1] >= max(0.0, prev_cap_y - 10.0)
                and overlap_1d(b[0], b[2], cb[0] - 0.35 * W, cb[2] + 0.35 * W) > 0
            ]
            # If only one figure on the page and above_objs exists, union all non-header graphical objects above caption
            if not above_objs and imgs:
                above_objs = [min(imgs, key=lambda b: abs(b[3] - cb[1]))]
            merged_img = bbox_union(above_objs) if above_objs else None
            figures.append({"id": f"F{len(figures) + 1}", "label": cap_label(m), "page": pno,
                            "caption": c["text"], "caption_block": c["id"], "caption_bbox": rnd(cb),
                            "image_bbox": rnd(merged_img) if merged_img else None})
    equations = []
    for b in all_blocks:
        if b["type"] == "equation":
            m = EQNUM_RE.search(b["text"])
            equations.append({"id": b["id"], "page": b["page"], "number": m.group(1) if m else None,
                              "text": b["text"], "rich": b["rich"], "bbox": rnd(b["bbox"]), "section": b["section"]})
    refs = []
    for b in all_blocks:
        if b["type"] == "reference":
            m = re.match(r"^\s*(?:[\[［(（]\s*(\d{1,4})\s*[\]］)）]|(\d{1,4})[.)、])", b["text"])
            n_val = int(m.group(1) or m.group(2)) if m else len(refs) + 1
            refs.append({"n": n_val, "text": b["text"], "page": b["page"], "block": b["id"]})
    footnotes = [{"block": b["id"], "page": b["page"], "text": b["text"]} for b in all_blocks if b["type"] == "footnote"]

    title = next((b["text"] for b in all_blocks if b["type"] == "title"), None) or (meta.get("metadata", {}) or {}).get("title")
    abstract = None
    for i, b in enumerate(all_blocks):
        if b["type"] == "abstract":
            abstract = {"block": b["id"], "page": b["page"], "text": re.sub(r"^\s*(?:a\s*b\s*s\s*t\s*r\s*a\s*c\s*t|abstract|摘\s*要)[\s.:—–-]*", "", b["text"], flags=re.I)}
            break
        if b["type"] == "heading" and re.match(r"^\s*(?:a\s*b\s*s\s*t\s*r\s*a\s*c\s*t|abstract|摘\s*要)\b", b["text"], re.I):
            nxt = [x for x in all_blocks[i + 1:i + 8] if x["type"] in ("paragraph", "front_matter") and len((x.get("text") or "").strip()) >= 40]
            if nxt:
                abstract = {"block": nxt[0]["id"], "page": nxt[0]["page"], "text": nxt[0]["text"]}
                nxt[0]["type"] = "abstract"
            break
    front = [{"block": b["id"], "text": b["text"]} for b in all_blocks if b["type"] == "front_matter"]

    # ---- uncertainty flags
    for b in all_blocks:
        flags = []
        if any(l.get("conf") is not None and l["conf"] < 60 for l in b["lines"]):
            flags.append("low_ocr_confidence")
        if "⟦?⟧" in b["text"]:
            flags.append("unreadable_words_marked")
        if garble_ratio(b["text"]) > 0.1:
            flags.append("garbled_glyphs")
        if flags:
            b["flags"] = flags
    for pi in page_info:
        if pi["columns"] > 1 and pi["source"] == "ocr":
            pass
    blocks_out = []
    for b in all_blocks:
        o = {"id": b["id"], "page": b["page"], "type": b["type"], "bbox": rnd(b["bbox"]), "col": b.get("col"),
             "section": b.get("section", ""), "text": b["text"]}
        if b.get("rich") and b["rich"] != b["text"]:
            o["rich"] = b["rich"]
        if b.get("level"):
            o["level"] = b["level"]
        if b.get("table"):
            o["table"] = b["table"]
        if b.get("flags"):
            o["flags"] = b["flags"]
        o["font_size"] = b.get("size")
        blocks_out.append(o)

    doc = {
        "parser": {"name": "sciparse", "version": VERSION, "backend": meta.get("backend"),
                   "backend_version": str(meta.get("backend_version")), "ocr_lang": lang if ocr_done else None,
                   "seconds": round(time.time() - t0, 2)},
        "source": {"path": os.path.abspath(path), "sha256": sha, "bytes": file_bytes, "page_count": meta.get("page_count"),
                   "pages_parsed": [p["page"] for p in pages], "pdf_metadata": meta.get("metadata", {})},
        "status": "ok" if not warnings else "ok_with_warnings",
        "warnings": warnings,
        "body_font_size": body_size,
        "title": title, "front_matter": front, "abstract": abstract,
        "outline": outline, "pdf_outline": meta.get("pdf_outline", []),
        "pages": page_info, "ocr_pages": ocr_done, "running_headers_footers": rep[:20],
        "blocks": blocks_out, "tables": tables, "figures": figures, "equations": equations,
        "footnotes": footnotes, "references": refs,
    }
    with open(os.path.join(out_dir, "doc.json"), "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    write_markdown(doc, os.path.join(out_dir, "doc.md"))
    tdir = os.path.join(out_dir, "tables")
    os.makedirs(tdir, exist_ok=True)
    for t in tables:
        with open(os.path.join(tdir, f"{t['id']}.md"), "w", encoding="utf-8") as f:
            f.write(f"<!-- {t['id']} page {t['page']} bbox {t['bbox']} method {t.get('method')} -->\n")
            if t.get("caption"):
                f.write(t["caption"] + "\n\n")
            f.write(t["markdown"] + "\n")
        with open(os.path.join(tdir, f"{t['id']}.csv"), "w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows(t["rows"])
    summ = summary_text(doc, out_dir)
    with open(os.path.join(out_dir, "summary.txt"), "w", encoding="utf-8") as f:
        f.write(summ)
    print(summ)
    return doc


def default_lang():
    exe = find_tool("tesseract")
    if not exe:
        return "eng"
    try:
        r = subprocess.run([exe, "--list-langs"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=20)
        langs = set((r.stdout or "").split()) | set((r.stderr or "").split())
        parts = []
        if "eng" in langs:
            parts.append("eng")
        if "chi_sim" in langs:
            parts.append("chi_sim")
        elif "chi_tra" in langs:
            parts.append("chi_tra")
        return "+".join(parts) or "eng"
    except Exception:
        return "eng"


def write_markdown(doc, path):
    out = []
    out.append(f"<!-- sciparse {doc['parser']['version']} backend={doc['parser']['backend']} sha256={doc['source']['sha256'][:16]} -->")
    out.append("<!-- Clean page-indexed reading view; cite readable page numbers only. -->")
    cur_page = None
    tables = {t["id"]: t for t in doc["tables"]}
    emitted_tables = set()
    for b in doc["blocks"]:
        if b["page"] != cur_page:
            cur_page = b["page"]
            pi = next((p for p in doc["pages"] if p["page"] == cur_page), {})
            pp = f" | 印刷页 {pi['printed_page']}" if pi.get("printed_page") else ""
            out.append(f"\n<!-- ===== 第 {cur_page} 页{pp} | columns={pi.get('columns')} | source={pi.get('source')} ===== -->")
        tag = f"[第 {b['page']} 页]"
        t = b.get("rich") or b["text"]
        ty = b["type"]
        if ty == "heading":
            out.append(f"\n{'#' * min(6, (b.get('level') or 1) + 1)} {t} {tag}\n")
        elif ty == "title":
            out.append(f"\n# {t} {tag}\n")
        elif ty == "table_text":
            tid = b.get("table")
            if tid and tid not in emitted_tables and tid in tables:
                emitted_tables.add(tid)
                out.append(f"\n{tag} TABLE {tid} (第 {tables[tid]['page']} 页, {tables[tid]['n_rows']}×{tables[tid]['n_cols']}):\n")
                out.append(tables[tid]["markdown"] + "\n")
            elif not tid:
                out.append(f"{tag} (table text) {t}")
        elif ty == "figure_text":
            if out and out[-1].startswith("[第 ") and "(text inside figure)" in out[-1] and len(out[-1]) < 400:
                out[-1] = out[-1] + " | " + t[:120]
            else:
                out.append(f"{tag} (text inside figure) {t[:120]}")
        elif ty == "caption":
            out.append(f"\n{tag} **{t}**\n")
        elif ty == "equation":
            out.append(f"\n{tag} $$ {t} $$\n")
        elif ty == "reference":
            out.append(f"{tag} {t}")
        elif ty == "footnote":
            out.append(f"{tag} (footnote) {t}")
        else:
            label = {"abstract": "(abstract) ", "front_matter": "(front matter) "}.get(ty, "")
            fl = f" ⚠{','.join(b['flags'])}" if b.get("flags") else ""
            out.append(f"\n{tag} {label}{t}{fl}\n")
    for tid, t in tables.items():
        if tid not in emitted_tables:
            out.append(f"\n[第 {t['page']} 页] TABLE {tid} ({t['n_rows']}×{t['n_cols']}) {t.get('caption') or ''}\n")
            out.append(t["markdown"] + "\n")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


def summary_text(doc, out_dir):
    L = []
    s = doc["source"]
    L.append(f"sciparse {doc['parser']['version']} | backend={doc['parser']['backend']} | {doc['parser']['seconds']}s | status={doc['status']}")
    L.append(f"file: {s['path']} sha256={s['sha256'][:16]} pages={s['page_count']} parsed={len(s['pages_parsed'])}")
    cols = Counter(p["columns"] for p in doc["pages"])
    L.append(f"layout: columns per page {dict(cols)}; OCR pages: {doc['ocr_pages'] or 'none'}; removed running header/footer patterns: {len(doc['running_headers_footers'])}")
    L.append(f"title: {doc['title']}")
    L.append(f"abstract: {doc['abstract']['block'] if doc['abstract'] else 'NOT FOUND'}")
    tc = Counter(b["type"] for b in doc["blocks"])
    L.append("blocks: " + ", ".join(f"{k}={v}" for k, v in tc.most_common()))
    L.append(f"tables={len(doc['tables'])} figures={len(doc['figures'])} equations={len(doc['equations'])} "
             f"(numbered {sum(1 for e in doc['equations'] if e['number'])}) footnotes={len(doc['footnotes'])} ref_blocks={len(doc['references'])}")
    L.append("outline:")
    for o in doc["outline"][:60]:
        L.append(f"  {'  ' * (o['level'] - 1)}{o['title'][:90]}  [{o['block']}]")
    if len(doc["outline"]) > 60:
        L.append(f"  ... {len(doc['outline']) - 60} more")
    for t in doc["tables"][:30]:
        L.append(f"  table {t['id']} p{t['page']} {t['n_rows']}x{t['n_cols']} {(t.get('caption') or '')[:70]}")
    for w in doc["warnings"]:
        L.append("WARNING: " + w)
    bad = [p for p in doc["pages"] if p.get("garbled_ratio", 0) > 0.1 or (p.get("ocr_mean_conf") or 100) < 70]
    for p in bad:
        L.append(f"WARNING: page {p['page']} low quality (garbled={p.get('garbled_ratio')}, ocr_conf={p.get('ocr_mean_conf')})")
    L.append(f"outputs: {out_dir}/doc.json, doc.md, tables/, summary.txt")
    return "\n".join(L) + "\n"


def _utf8_stdio():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main():
    _utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdf")
    ap.add_argument("--out", default=None)
    ap.add_argument("--ocr", default="auto", choices=["auto", "force", "off"])
    ap.add_argument("--lang", default=None, help="tesseract languages, e.g. eng or eng+chi_sim")
    ap.add_argument("--pages", default=None, help="e.g. 1-5,8")
    ap.add_argument("--dpi", type=int, default=300)
    ap.add_argument("--max-ocr-pages", type=int, default=40)
    ap.add_argument("--password", default=None)
    ap.add_argument("--backend", default="auto", choices=["auto", "pymupdf", "pdfplumber", "pdftotext", "pypdf"])
    ap.add_argument("--workers", type=int, default=3)
    a = ap.parse_args()
    stem = re.sub(r"[^\w.-]+", "_", os.path.splitext(os.path.basename(a.pdf))[0])
    out = a.out or os.path.join(tempfile.gettempdir(), "paper_glance_parse", stem)
    doc = parse(a.pdf, out, a.ocr, a.lang, a.pages, a.dpi, a.max_ocr_pages, a.password, a.backend, a.workers)
    sys.exit(0 if doc.get("status") != "failed" else 2)


if __name__ == "__main__":
    main()
