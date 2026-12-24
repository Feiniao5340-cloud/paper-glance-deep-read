#!/usr/bin/env python3
"""query.py - fast evidence search and deterministic quote verification for paper-glance-deep-read.

Usage:
  python query.py DOC_DIR "keywords" [-k 8] [--type paragraph,caption,table_text]
  python query.py DOC_DIR --block p3.b7 [--ctx 1]
  python query.py DOC_DIR --page 3
  python query.py DOC_DIR --section "3.2"
  python query.py DOC_DIR --table T2
  python query.py DOC_DIR --outline | --figures | --tables | --equations | --refs
  python query.py DOC_DIR --ref 61  (supports numeric 12,23,61 or Author-Year "Acemoglu 2019" / footnote lookup)
  python query.py DOC_DIR --regex "\\d+(\\.\\d+)?%"
  python query.py DOC_DIR --verify-quote "exact snippet" [--page 5] [--block p5.b12]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import Counter

sys.dont_write_bytecode = True

STOP = set(
    "a an the of and or in on for to with by from as at is are was were be been "
    "this that these those we our it its which using use used than then into via per not no".split()
)


def utf8_stdio():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def toks(s: str):
    s = s.lower()
    words = re.findall(r"[a-z0-9]+(?:[.\-][a-z0-9]+)*|[α-ωΑ-Ω]", s)
    cjk = re.findall(r"[\u4e00-\u9fff]", s)
    out = [w for w in words if w not in STOP]
    out += [cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)] or cjk
    return out


_ROMAN_VAL = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
             "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5, "陆": 6, "柒": 7, "捌": 8, "玖": 9}


def _norm_table_num(s: str) -> str:
    """Normalize 'T3', 'Table III', 'Table 3', '表3', '表三', 'III' -> '3' for cross-format table lookup."""
    t = (s or "").strip()
    m = re.match(
        r"^(?:extended\s+data\s+|supplementary\s+|supp\.?\s*)?"
        r"(?:table|tab\.?|表|t)\s*"
        r"([A-Za-z]?\d+(?:[.\-]\d+)*[A-Za-z]?|(?-i:X{0,2}(?:IX|IV|V?I{1,3})|X{1,2}V?)(?![A-Za-z\d])|[一二三四五六七八九十零〇壹贰叁肆伍陆柒捌玖拾]{1,3})",
        t,
        re.I,
    )
    raw = m.group(1).strip() if m else t
    if re.fullmatch(r"[IVXLC]+", raw):
        tot, prev = 0, 0
        for ch in reversed(raw):
            v = _ROMAN_VAL.get(ch, 0)
            tot = tot - v if v < prev else tot + v
            prev = v
        if 1 <= tot <= 100:
            return str(tot)
    if re.fullmatch(r"[一二三四五六七八九十零〇壹贰叁肆伍陆柒捌玖拾]{1,3}", raw):
        if raw in ("十", "拾"):
            return "10"
        if len(raw) == 1 and raw in _CN_DIGIT:
            return str(_CN_DIGIT[raw])
        if "十" in raw or "拾" in raw:
            parts = re.split(r"[十拾]", raw, maxsplit=1)
            tens = _CN_DIGIT.get(parts[0], 1) if parts[0] else 1
            ones = _CN_DIGIT.get(parts[1], 0) if len(parts) > 1 and parts[1] else 0
            return str(tens * 10 + ones)
    return raw.upper()


def norm_quote(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"[\s\u3000]+", "", s)
    s = re.sub(r"[，。、；：！？“”‘’\"'`()（）\[\]【】—–\-·,.;:!?]", "", s)
    return s


def load(p: str):
    if os.path.isdir(p):
        p = os.path.join(p, "doc.json")
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def show(b, width=None):
    t = b.get("rich") or b["text"]
    if width and len(t) > width:
        t = t[:width] + " …"
    sec = f" §{b['section'][:60]}" if b.get("section") else ""
    fl = f" ⚠{','.join(b['flags'])}" if b.get("flags") else ""
    return f"[第 {b['page']} 页] ({b['type']}{sec}){fl} {t}"


def verify_quote(doc, quote: str, page: int | None = None, block_id: str | None = None):
    q_raw = (quote or "").strip()
    q_norm = norm_quote(q_raw)
    if not q_raw:
        print("STATUS: NOT_FOUND (empty quote)")
        return

    blocks = doc.get("blocks", [])
    tables = doc.get("tables", [])

    candidates = blocks
    if block_id:
        bid = block_id.strip("[]")
        candidates = [b for b in blocks if b.get("id") == bid]
    elif page is not None:
        candidates = [b for b in blocks if b.get("page") == page]

    # 1. Exact substring match in scoped candidates
    for b in candidates:
        txt = b.get("text") or ""
        if q_raw in txt:
            print(f"STATUS: EXACT_MATCH | page={b['page']} | block=[{b['id']}] | type={b['type']}")
            print(show(b, 400))
            return

    # 2. Normalized whitespace/punctuation match in scoped candidates
    if q_norm:
        for b in candidates:
            if q_norm in norm_quote(b.get("text") or ""):
                print(f"STATUS: NORMALIZED_MATCH | page={b['page']} | block=[{b['id']}] | type={b['type']}")
                print(show(b, 400))
                return

    # 3. Table markdown check (scoped by page if set)
    for t in tables:
        if page is not None and t.get("page") != page:
            continue
        md = t.get("markdown") or ""
        if q_raw in md:
            print(f"STATUS: EXACT_MATCH | page={t['page']} | table={t['id']}")
            return
        if q_norm and q_norm in norm_quote(md):
            print(f"STATUS: NORMALIZED_MATCH | page={t['page']} | table={t['id']}")
            return

    # 4. If scoped failed, check entire document to detect wrong page/block number
    if block_id or page is not None:
        for b in blocks:
            txt = b.get("text") or ""
            if q_raw in txt or (q_norm and q_norm in norm_quote(txt)):
                print(
                    f"STATUS: MATCH_OTHER_LOCATION | requested_page={page} requested_block={block_id} "
                    f"-> actual page={b['page']} block=[{b['id']}]"
                )
                print(show(b, 400))
                return

    # 5. Closest block suggestions via token overlap
    qt = set(toks(q_raw))
    scored = []
    if qt:
        for b in blocks:
            bt = set(toks(b.get("text") or ""))
            if not bt:
                continue
            ov = len(qt & bt) / len(qt)
            if ov >= 0.3:
                scored.append((ov, b))
    scored.sort(key=lambda x: -x[0])
    print("STATUS: NOT_FOUND")
    if scored:
        print("CLOSEST_SUGGESTIONS:")
        for ov, b in scored[:3]:
            print(f"  overlap={ov:.2f} page={b['page']} " + show(b, 260))


def _tail_ref_scan(d, blocks, target: str):
    """Fallback when the reference list was not segmented (e.g. Nature/arXiv layouts without a detected heading):
    scan the back part of the paper for a numbered bibliography entry like "[61] ..." / "61. Author ..." with a year."""
    pages = [int(b.get("page") or 0) for b in blocks] or [0]
    max_p = max(pages)
    start_p = max(1, int(max_p * 0.2))
    tail = [b for b in blocks if int(b.get("page") or 0) >= start_p and b.get("type") not in ("caption", "figure_text", "table_text", "heading", "title")]
    t = re.escape(target)
    entry_pat = re.compile(
        rf"(?:^|\n|\s)(?:[\[［(（]\s*{t}\s*[\]］)）]|{t}\.)\s*(?=[A-Z\u4e00-\u9fff])((?:(?!\s(?:[\[［(（]\d{{1,4}}[\]］)）]|\d{{1,4}}\.)\s*[A-Z\u4e00-\u9fff]).){{12,420}})",
        re.S,
    )
    year_pat = re.compile(r"(?:19|20)\d{2}")
    author_start = re.compile(
        r"^(?:[A-Z][A-Za-z\-'’]+,\s?[A-Z]\.|[A-Z]\.\s?(?:[A-Z]\.\s?)*[A-Z][a-z]+|[A-Z][a-z]+\s+[A-Z]{1,3}[,\s]|"
        r"[A-Z][a-z]+\s+[A-Z][a-z]+(?:\s+and\s|,\s)|[\u4e00-\u9fff]{2,4}[,，、.．])"
    )
    # Join consecutive tail blocks so entries wrapped across text blocks (Nature-style running bibliography) stay intact
    joined, owners = "", []
    for b in tail:
        start = len(joined)
        joined += " " + (b.get("text") or "")
        owners.append((start, b))
    for m in entry_pat.finditer(joined):
        body = m.group(1).strip()
        if year_pat.search(body) and author_start.match(body):
            owner = owners[0][1]
            for st, b in owners:
                if st <= m.start():
                    owner = b
                else:
                    break
            return [("REF", owner.get("page"), owner.get("id"), f"[{target}] {body}")]
    return []


def main():
    utf8_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("doc")
    ap.add_argument("query", nargs="?")
    ap.add_argument("-k", type=int, default=8)
    ap.add_argument("--type", default=None)
    ap.add_argument("--block", action="append")
    ap.add_argument("--ctx", type=int, default=0)
    ap.add_argument("--page", type=int)
    ap.add_argument("--section")
    ap.add_argument("--table")
    ap.add_argument("--ref", help="lookup reference(s) by number (61 or 12,23,61) or Author-Year ('Acemoglu 2019'; supports footnotes)")
    ap.add_argument("--regex")
    ap.add_argument("--verify-quote")
    ap.add_argument("--width", type=int, default=600)
    for f in ("outline", "figures", "equations", "refs", "tables"):
        ap.add_argument(f"--{f}", action="store_true")
    a = ap.parse_args()
    d = load(a.doc)

    if a.verify_quote is not None:
        bid = a.block[0] if a.block else None
        verify_quote(d, a.verify_quote, page=a.page, block_id=bid)
        return

    blocks = d.get("blocks", [])
    idx = {b["id"]: i for i, b in enumerate(blocks)}
    if a.block:
        for bid in a.block:
            bid = bid.strip("[]")
            if bid not in idx:
                print(f"{bid}: NOT FOUND")
                continue
            i = idx[bid]
            for j in range(max(0, i - a.ctx), min(len(blocks), i + a.ctx + 1)):
                print(show(blocks[j]) + f"  bbox={blocks[j]['bbox']}")
        return
    if a.page:
        for b in blocks:
            if b["page"] == a.page:
                print(show(b, a.width))
        for t in d.get("tables", []):
            if t["page"] == a.page:
                print(f"TABLE {t['id']} {t.get('caption', '')}\n{t['markdown']}")
        return
    if a.section:
        for b in blocks:
            if b.get("section", "").split(" > ")[-1].startswith(a.section) or a.section in b.get("section", ""):
                print(show(b, a.width))
        return
    if a.table:
        q_raw = a.table.strip()
        q_low = q_raw.lower()
        q_num = _norm_table_num(q_raw)
        tables_all = d.get("tables", [])
        # Tier 1: exact ID match (for T1/T2/TS1) or exact caption/label prefix match (avoids double hits when IDs differ)
        exact_id = [t for t in tables_all if (t.get("id") or "").lower() == q_low]
        exact_cap = [
            t for t in tables_all
            if (t.get("label") or "").strip().lower() == q_low
            or (t.get("caption") or "").strip().lower().startswith(q_low)
        ]
        if re.fullmatch(r"t[es]?\d+(?:[.\-]\d+)*[a-z]?", q_low) and exact_id:
            matched_tables = exact_id
        elif exact_cap:
            matched_tables = exact_cap
        elif exact_id:
            matched_tables = exact_id
        else:
            # Tier 2: cross-format fallback (T3 <-> Table III <-> Table 3 <-> 表3)
            matched_tables = [
                t for t in tables_all
                if q_num and q_num in {
                    _norm_table_num(t.get("id") or ""),
                    _norm_table_num(t.get("label") or ""),
                    _norm_table_num(t.get("caption") or ""),
                }
            ]
        if matched_tables:
            for t in matched_tables:
                print(f"{t['id']} page {t['page']} bbox {t['bbox']} {t['n_rows']}x{t['n_cols']} method={t.get('method')}")
                print(f"caption: {t.get('caption')} [{t.get('caption_block')}]")
                if t.get("fallback_image"):
                    print(f"fallback_image: {t['fallback_image']}")
                if t.get("rowspans"):
                    print(f"rowspans: {t['rowspans']}")
                md = (t.get("markdown") or "").strip()
                if int(t.get("n_rows") or 0) == 0 or not md:
                    img_hint = t.get("fallback_image") or f"第 {t['page']} 页整页原图（可用 visual_tools.py render --pages {t['page']} 生成）"
                    print(f"[VISUAL_REQUIRED] 该表未能恢复结构化单元格（如横排表/图像表），请直接查看原图：{img_hint}")
                else:
                    if t.get("needs_visual_verify") and t.get("fallback_image"):
                        print(f"[VISUAL_VERIFY] 建议核对原图：{t['fallback_image']}（{t.get('verify_reason') or '精确数值核验'}）")
                    print(md)
            return
        # Fallback: never exit silently — search parsed blocks for matching table caption/mentions and list available tables
        print(f"TABLE '{q_raw}': NOT_FOUND in structured table index.")
        cap_hits = []
        for b in blocks:
            btxt = (b.get("text") or "").strip()
            if not btxt:
                continue
            if b.get("type") == "caption" and q_num and _norm_table_num(btxt) == q_num and re.match(r"^\s*(?:extended\s+data\s+|supplementary\s+)?(?:table|tab\.?|表)\b", btxt, re.I):
                cap_hits.append(b)
            elif q_low in btxt.lower() and re.search(r"(?:table|tab\.?|表)", btxt, re.I):
                cap_hits.append(b)
        if cap_hits:
            print("POSSIBLE_MATCHES_IN_TEXT (inspect original page image with visual_tools.py render):")
            for b in cap_hits[:5]:
                print("  " + show(b, 260))
        avail = [f"{t['id']}(p{t['page']}: {(t.get('caption') or '')[:40]})" for t in d.get("tables", [])]
        print("AVAILABLE_TABLES:", ", ".join(avail) if avail else "(none)")
        return
    if a.outline:
        for o in d.get("outline", []):
            pp = f" (印刷页 {o['printed_page']})" if o.get("printed_page") else ""
            print(f"{'  ' * (max(1, o.get('level', 1)) - 1)}{o['title']}  [{o['block']}] p{o['page']}{pp}")
        return
    if a.figures:
        for f in d.get("figures", []):
            img = f"  img={f['fallback_image']}" if f.get("fallback_image") else ""
            pos = f" [{f['layout_pos']}]" if f.get("layout_pos") else ""
            cap = (f.get("caption") or "")[:240]
            print(f"{f['id']} p{f['page']}{pos} [{f.get('caption_block')}]{img} | {cap}")
        return
    if a.tables:
        for t in d.get("tables", []):
            img = f" img={t['fallback_image']}" if t.get("fallback_image") else ""
            vis = " [需看原图]" if (int(t.get("n_rows") or 0) == 0 or t.get("needs_visual_verify")) else ""
            print(f"{t['id']} p{t['page']} {t['n_rows']}x{t['n_cols']}{vis} [{t.get('caption_block')}]{img} {(t.get('caption') or '(no caption found)')[:200]}")
        return
    if a.equations:
        for e in d.get("equations", []):
            print(f"[{e['id']}] p{e['page']} ({e['number'] or '-'}) {e.get('rich') or e['text']}")
        return
    if a.refs:
        for r in d.get("references", []):
            print(f"[{r['block']}] (p{r.get('page', '?')}) {r['text'][:300]}")
        return
    if a.ref:
        raw_ref = str(a.ref).strip()
        # Split multiple numeric refs on comma/space (e.g., "12,23,61"); for Author-Year strings split only on ';'
        if re.fullmatch(r"[\s,，\[\]()\dA-Za-z]+", raw_ref) and all(
            re.fullmatch(r"[A-Za-z]?\d{1,4}", x.strip("[]()"))
            for x in re.split(r"[,，;\s]+", raw_ref) if x.strip("[]()")
        ):
            wanted = [x.strip().strip("[]()") for x in re.split(r"[,，;\s]+", raw_ref) if x.strip().strip("[]()")]
        else:
            wanted = [x.strip() for x in re.split(r"[;；]+", raw_ref) if x.strip()]
        refs = d.get("references", [])
        footnotes = d.get("footnotes", [])
        for target in wanted:
            matched = []
            is_num = bool(re.fullmatch(r"[A-Za-z]?\d{1,4}", target))
            if is_num:
                num_pat = re.compile(rf"^\s*(?:[\[［(（]\s*{re.escape(target)}\s*[\]］)）]|{re.escape(target)}[.)、]\s*)", re.I)
                explicit_any = re.compile(r"^\s*(?:[\[［(（]\s*\d{1,4}\s*[\]］)）]|\d{1,4}[.)、]\s)")
                list_has_numbers = sum(1 for r in refs if explicit_any.match(r.get("text") or "")) >= 2
                for r in refs:
                    rtxt = (r.get("text") or "").strip()
                    if len(re.sub(r"[\s\[\]［］()（）\d.、)]", "", rtxt)) < 6:
                        continue  # bare "[12]" / "(12)" marker whose body sits in another layout block
                    if num_pat.match(rtxt) or (
                        not list_has_numbers and target.isdigit() and r.get("n") == int(target)
                        and re.search(r"(?:19|20)\d{2}", rtxt) and re.search(r"[A-Z][a-z]+|[\u4e00-\u9fff]{2,}", rtxt)
                        and not re.search(r"[。！？]$", rtxt)
                    ):
                        matched.append(("REF", r.get("page"), r.get("block"), rtxt))
                if not matched:
                    any_pat = re.compile(
                        rf"(?:^|\s)(?:[\[［(（]\s*{re.escape(target)}\s*[\]］)）]|{re.escape(target)}\.\s)\s*(.+?)(?=(?:\s[\[［(（]\d+[\]］)）]|\s\d{{1,3}}\.\s+[A-Z\u4e00-\u9fff]|$))",
                        re.S,
                    )
                    for b in blocks:
                        if b.get("type") == "reference":
                            m = any_pat.search(b.get("text") or "")
                            if m:
                                matched.append(("REF", b.get("page"), b.get("id"), f"[{target}] {m.group(1).strip()}"))
                                break
                if not matched and footnotes:
                    # Fallback for Chinese law / humanities journals whose citations live in per-page footnotes
                    fn_pat = re.compile(rf"^\s*(?:\[{re.escape(target)}\]|（{re.escape(target)}）|\({re.escape(target)}\)|{re.escape(target)}[.)、\s])")
                    for fn in footnotes:
                        ftxt = (fn.get("text") or "").strip()
                        if fn_pat.match(ftxt) and len(re.sub(r"[\W\d_⟦⟧?]", "", ftxt)) >= 6:
                            matched.append(("FOOTNOTE", fn.get("page"), fn.get("block"), ftxt))
            else:
                # Author-Year / keyword lookup across references first, then footnotes (e.g., "Acemoglu 2019", "张三 2021")
                q_terms = [t.lower() for t in re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]{2,}", target) if t.lower() not in ("et", "al", "and")]
                if not q_terms:
                    q_terms = [target.lower()]
                years = [t for t in q_terms if re.fullmatch(r"(?:19|20)\d{2}", t)]
                scored = []
                for kind, pool_list in (("REF", refs), ("FOOTNOTE", footnotes)):
                    for item in pool_list:
                        itxt = (item.get("text") or "").strip()
                        ilow = itxt.lower()
                        hits = sum(1 for qt in q_terms if qt in ilow)
                        if hits == len(q_terms) or (hits >= max(1, len(q_terms) - 1) and (not years or any(y in ilow for y in years))):
                            bonus = (2 if kind == "REF" else 0) + (2 if hits == len(q_terms) else 0)
                            scored.append((hits + bonus, kind, item.get("page"), item.get("block"), itxt))
                scored.sort(key=lambda x: -x[0])
                for _, kind, pg, blk, itxt in scored[:3]:
                    matched.append((kind, pg, blk, itxt))
            if not matched and is_num:
                matched = _tail_ref_scan(d, blocks, target)
            if matched:
                for kind, pg, blk, rtxt in matched[:3]:
                    print(f"{kind} [{target}] | 第 {pg} 页 [{blk}]: {rtxt[:420]}")
            else:
                print(f"REF [{target}]: NOT_FOUND in parsed reference/footnote list (try query.py <work_dir> \"<author>\" or --page <last_pages>)")
        return
    types = set(a.type.split(",")) if a.type else None
    pool = [b for b in blocks if not types or b["type"] in types]
    if a.regex:
        rx = re.compile(a.regex, re.I)
        n = 0
        for b in pool:
            for m in rx.finditer(b["text"]):
                s = max(0, m.start() - 150)
                print(f"[{b['id']}] ({b['type']}) …{b['text'][s:m.end() + 150]}…")
                n += 1
        for t in d.get("tables", []):
            if rx.search(t["markdown"]):
                print(f"TABLE {t['id']} p{t['page']} matches; use --table {t['id']}")
        print(f"{n} hits")
        return
    if not a.query:
        ap.print_help()
        return
    q = toks(a.query)
    docs = [toks(b["text"]) for b in pool]
    N = len(docs) or 1
    avg = sum(len(x) for x in docs) / N
    df = Counter()
    for x in docs:
        df.update(set(x))
    scores = []
    phrase = a.query.lower().strip()
    nums = re.findall(r"\d+(?:\.\d+)?", a.query)
    for b, x in zip(pool, docs):
        tf = Counter(x)
        s = 0.0
        for w in q:
            if w in tf:
                idf = math.log(1 + (N - df[w] + 0.5) / (df[w] + 0.5))
                s += idf * tf[w] * 2.2 / (tf[w] + 1.2 * (0.25 + 0.75 * len(x) / max(1, avg)))
        low = b["text"].lower()
        if len(phrase) > 6 and phrase in low:
            s += 5
        for n_ in nums:
            if re.search(r"(?<![\d.])" + re.escape(n_) + r"(?![\d])", b["text"]):
                s += 2
        if b["type"] in ("heading", "caption"):
            s *= 1.15
        if s > 0:
            scores.append((s, b))
    scores.sort(key=lambda t: -t[0])
    for s, b in scores[:a.k]:
        print(f"{s:5.1f} " + show(b, a.width))
    tq = set(q)
    th = []
    for t in d.get("tables", []):
        tt = set(toks(t["markdown"] + " " + (t.get("caption") or "")))
        hit = len(tq & tt)
        if hit and hit >= max(1, (len(tq) + 1) // 2):
            th.append((hit, t))
    th.sort(key=lambda x: -x[0])
    for hit, t in th[:4]:
        print(f"  TABLE {t['id']} p{t['page']} matches {hit}/{len(tq)} terms: {(t.get('caption') or '')[:120]} -> query.py --table {t['id']}")
    if not scores:
        print("no hits; try synonyms, --regex, or read doc.md around the relevant section")


if __name__ == "__main__":
    main()
