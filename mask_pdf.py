#!/usr/bin/env python3
"""
PDF 민감정보 마스킹 도구 (텍스트 PDF 전용)

- 설정 파일(mask_config.json)에서 enabled=true 인 항목만 마스킹합니다.
- 실행 시 항목을 직접 고르거나(--items / 대화형 메뉴), 가릴 값을 직접 입력(--value)할 수 있습니다.
- 검은 박스를 덮는 방식이 아니라 PDF 안의 텍스트 자체를 삭제(redaction)합니다.
- 결과 파일을 다시 읽어 원문이 남아 있는지 검증합니다.

사용 예:
  python mask_pdf.py test_resume.pdf                       # 대화형으로 항목 선택
  python mask_pdf.py test_resume.pdf --items 주민번호,휴대전화,주소
  python mask_pdf.py test_resume.pdf --all --value 이서준 --value 박미영
  python mask_pdf.py test_resume.pdf --all --dry-run       # 탐지 결과만 확인(파일 생성 안 함)
  python mask_pdf.py --list                                # 설정된 항목 목록

필요 패키지: pip install pymupdf
"""
import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

try:
    import pymupdf
except ImportError:  # 구버전 호환
    import fitz as pymupdf

HYPHENS = dict.fromkeys(map(ord, "‐‑‒–−－"), "-")
PARTIAL_KEEP_CHARS = set("-. @()")  # partial 모드에서 형식 유지를 위해 가리지 않는 문자


# ───────────────────────── 설정 ─────────────────────────
def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    for it in cfg["items"]:
        it["_re"] = [re.compile(p) for p in it.get("patterns", [])]
        it["_labels"] = [re.sub(r"\s+", "", l) for l in it.get("labels", [])]
    return cfg


def choose_items_interactive(items):
    print("\n마스킹할 항목을 선택하세요 (예: 1,2,5 / 전체: a / 설정 파일 기본값: Enter)")
    for i, it in enumerate(items, 1):
        mark = "기본" if it.get("enabled") else "    "
        print(f"  {i:>2}. [{mark}] {it['name']}")
    ans = input("> ").strip().lower()
    if ans == "":
        return [it for it in items if it.get("enabled")]
    if ans in ("a", "all", "전체"):
        return list(items)
    picked = []
    for tok in re.split(r"[,\s]+", ans):
        if tok.isdigit() and 1 <= int(tok) <= len(items):
            picked.append(items[int(tok) - 1])
    return picked


def ask_custom_values():
    print("\n추가로 가릴 값을 입력하세요 (이름 등). 한 줄에 하나, 빈 줄이면 종료")
    vals = []
    while True:
        v = input("값> ").strip()
        if not v:
            return vals
        vals.append(v)


# ───────────────────────── 텍스트 추출 ─────────────────────────
def extract_lines(page):
    """페이지의 줄 목록. 각 줄: text, chars[(char, Rect)], bbox, block 번호"""
    lines = []
    raw = page.get_text("rawdict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
    for b_no, block in enumerate(raw["blocks"]):
        if block.get("type") != 0:
            continue
        for line in block["lines"]:
            chars = []
            sp0 = line["spans"][0] if line["spans"] else {}
            # 글꼴 이름은 생성기마다 들쭉날쭉해서 크기·색·굵기로만 비교
            style = (round(sp0.get("size", 0), 1), sp0.get("color"),
                     bool(sp0.get("flags", 0) & 16) or "bold" in str(sp0.get("font", "")).lower())
            for span in line["spans"]:
                for ch in span["chars"]:
                    chars.append((ch["c"].translate(HYPHENS), pymupdf.Rect(ch["bbox"])))
            if not chars:
                continue
            lines.append({
                "text": "".join(c for c, _ in chars),
                "chars": chars,
                "bbox": pymupdf.Rect(line["bbox"]),
                "style": style,
            })
    assign_flow_groups(lines)
    return lines


def assign_flow_groups(lines):
    """왼쪽 시작 위치가 같고 줄 간격이 좁은 줄들을 한 문단(같은 칸)으로 묶음.
    PDF 생성기마다 블록 구성이 달라서 위치 기준으로 다시 묶습니다."""
    order = sorted(range(len(lines)), key=lambda i: (round(lines[i]["bbox"].x0), lines[i]["bbox"].y0))
    gid = 0
    last = None
    for i in order:
        b = lines[i]["bbox"]
        if last is not None:
            lb = lines[last]["bbox"]
            gap = b.y0 - lb.y1
            if abs(b.x0 - lb.x0) <= 3 and -1 <= gap <= 0.6 * max(b.height, lb.height):
                lines[i]["block"] = lines[last]["block"]
                last = i
                continue
        gid += 1
        lines[i]["block"] = gid
        last = i


def block_texts(lines):
    """같은 블록(문단/칸)의 줄을 이어 붙인 문자열 + 문자 위치 매핑. 줄바꿈으로 나뉜 값도 찾기 위함"""
    groups = defaultdict(list)
    for li, ln in enumerate(lines):
        groups[ln["block"]].append(li)
    out = []
    for _, idxs in groups.items():
        idxs.sort(key=lambda i: lines[i]["bbox"].y0)
        text, cmap = [], []
        for li in idxs:
            for ci, (c, _) in enumerate(lines[li]["chars"]):
                text.append(c)
                cmap.append((li, ci))
        out.append(("".join(text), cmap))
    return out


# ───────────────────────── 탐지 ─────────────────────────
def luhn_ok(s):
    d = [int(c) for c in re.sub(r"\D", "", s)][::-1]
    if len(d) < 13:
        return False
    total = 0
    for i, x in enumerate(d):
        if i % 2:
            x *= 2
            if x > 9:
                x -= 9
        total += x
    return total % 10 == 0


def find_by_pattern(item, blocks):
    hits = []
    grp = item.get("group", 0)
    for text, cmap in blocks:
        for rx in item["_re"]:
            for m in rx.finditer(text):
                g = grp if (grp and m.lastindex and grp <= m.lastindex) else 0
                s, e = m.span(g)
                val = text[s:e]
                if item.get("validate") == "luhn" and not luhn_ok(val):
                    continue
                hits.append([cmap[i] for i in range(s, e)])
    return hits


NEXT_FIELD = re.compile(r"\s*[/|·,]\s*[가-힣A-Za-z ]{1,12}\s*[:：]")  # "… / 이메일:" 같은 다음 항목


def find_by_label(item, lines, warnings):
    """라벨(항목명)을 기준으로 값을 찾음. 지원하는 배치:
       A) 한 줄 형식   '성명: 홍길동'            → 콜론 뒤 값
       B) 표 형식      [성명] [홍길동]            → 같은 행 오른쪽 칸
       C) 위아래 형식  성명 / (다음 줄) 홍길동     → 바로 아래 줄
       라벨과 글꼴·크기·색이 같은 줄은 '다른 항목명'으로 보고 값 후보에서 제외합니다."""
    hits = []
    labels = item["_labels"]
    for li0, ln in enumerate(lines):
        text = ln["text"]
        # 공백 제거 문자열과 원문 인덱스 매핑
        nz = [(i, c) for i, c in enumerate(text) if not c.isspace()]
        key = "".join(c for _, c in nz)
        lab = next((l for l in labels if key.startswith(l)), None)
        if not lab:
            continue
        rest = key[len(lab):]

        # A) 한 줄 형식: 라벨 뒤 콜론
        if rest[:1] in (":", "："):
            start = nz[len(lab)][0] + 1
            seg = text[start:]
            m = NEXT_FIELD.search(seg)
            end = start + (m.start() if m else len(seg))
            span = [(li0, ci) for ci in range(start, end)]
            if any(not text[ci].isspace() for _, ci in span):
                hits.append(span)
                continue
            # 콜론 뒤가 비어 있으면 B/C 방식으로 계속 찾음
        elif len(rest) > 4 or (rest and not re.fullmatch(r"[\(\)（）\[\]가-힣\s]*", rest)):
            continue  # '주소지 변경 안내' 같은 문장은 라벨로 보지 않음

        lb = ln["bbox"]
        diff = lambda v: v["style"] != ln["style"]
        right = [v for v in lines if v is not ln and v["bbox"].x0 >= lb.x1 - 1
                 and min(v["bbox"].y1, lb.y1) - max(v["bbox"].y0, lb.y0) > 0.5 * min(v["bbox"].height, lb.height)]
        below = [v for v in lines if v is not ln and abs(v["bbox"].x0 - lb.x0) <= 6
                 and 0 <= v["bbox"].y0 - lb.y1 <= 1.5 * max(lb.height, v["bbox"].height)]
        right.sort(key=lambda v: v["bbox"].x0)
        below.sort(key=lambda v: v["bbox"].y0)

        first = next((v for v in right if diff(v)), None) \
            or next((v for v in below if diff(v)), None) \
            or (right[0] if right else None)          # 라벨·값 글꼴이 같은 표
        if first is None:
            warnings.append(f"'{lab}' 항목명은 있으나 값을 찾지 못했습니다 (y={lb.y0:.0f}). 직접 확인하세요.")
            continue
        for li, v in enumerate(lines):
            if v["block"] == first["block"] and v["style"] == first["style"]:
                hits.append([(li, ci) for ci in range(len(v["chars"]))])
    return hits


def find_custom(values, blocks):
    hits = []
    for val in values:
        val = val.translate(HYPHENS)
        for text, cmap in blocks:
            start = 0
            while (i := text.find(val, start)) != -1:
                hits.append([cmap[k] for k in range(i, i + len(val))])
                start = i + len(val)
    return hits


# ───────────────────────── 마스킹 ─────────────────────────
def select_chars(hit, lines, mask):
    """마스킹 모드에 따라 실제로 가릴 문자 위치만 남김"""
    if mask.get("mode") != "partial":
        sel = list(hit)
        while sel and lines[sel[0][0]]["chars"][sel[0][1]][0].isspace():
            sel.pop(0)
        while sel and lines[sel[-1][0]]["chars"][sel[-1][1]][0].isspace():
            sel.pop()
        return sel
    head, tail = mask.get("keep_head", 0), mask.get("keep_tail", 0)
    end = len(hit) - tail
    return [
        (li, ci) for k, (li, ci) in enumerate(hit)
        if head <= k < end and lines[li]["chars"][ci][0] not in PARTIAL_KEEP_CHARS
        and not lines[li]["chars"][ci][0].isspace()
    ]


def masked_preview(hit, sel, lines):
    sel = set(sel)
    return "".join("*" if p in sel else lines[p[0]]["chars"][p[1]][0] for p in hit)


def process(pdf_in, pdf_out, items, custom_values, custom_mask, dry_run=False):
    doc = pymupdf.open(pdf_in)
    if doc.is_encrypted:
        sys.exit("암호화된 PDF는 처리할 수 없습니다.")
    # 입력 필드(양식 필드)·주석은 페이지 내용으로 평탄화해야 값까지 지울 수 있음
    if any(True for pg in doc for _ in pg.widgets()) or any(True for pg in doc for _ in pg.annots()):
        if hasattr(doc, "bake"):
            doc.bake(annots=True, widgets=True)
            print("[안내] 입력 필드·주석을 평탄화했습니다 (결과 파일에서는 더 이상 입력할 수 없습니다).")
        else:
            print("[주의] 입력 필드가 있으나 평탄화 기능이 없는 PyMuPDF 버전입니다. pip install -U pymupdf 후 다시 실행하세요.")
    report = defaultdict(int)
    previews = defaultdict(list)
    removed_values = []   # 검증용 원문 (화면/로그에 출력하지 않음)
    no_text_pages = []
    warnings = []

    for pno, page in enumerate(doc):
        lines = extract_lines(page)
        if not lines:
            no_text_pages.append(pno + 1)
            continue
        blocks = block_texts(lines)
        targets = {}  # (li, ci) -> (mode)
        jobs = []
        for it in items:
            hits = []
            if it["_re"]:
                hits += find_by_pattern(it, blocks)
            if it["_labels"]:
                hits += find_by_label(it, lines, warnings)
            jobs.append((it["name"], it.get("mask", {"mode": "box"}), hits))
        if custom_values:
            jobs.append(("직접 입력값", custom_mask, find_custom(custom_values, blocks)))

        for name, mask, hits in jobs:
            seen = set()
            for hit in hits:
                key = tuple(hit)
                if key in seen:
                    continue
                seen.add(key)
                sel = select_chars(hit, lines, mask)
                if not sel:
                    continue
                report[name] += 1
                previews[name].append(f"p{pno + 1}: {masked_preview(hit, sel, lines)}")
                removed_values.append("".join(lines[li]["chars"][ci][0] for li, ci in hit))
                for p in sel:
                    # 같은 글자가 box와 partial 둘 다 걸리면 box 우선
                    if targets.get(p) != "box":
                        targets[p] = mask.get("mode", "box")

        if dry_run or not targets:
            continue

        stars = []
        # box: 같은 줄의 연속된 글자를 하나의 박스로 / partial: 글자마다 '*'
        runs = []
        for (li, ci), mode in sorted(targets.items()):
            if mode == "box" and runs and runs[-1][0] == li and runs[-1][2] == ci - 1:
                runs[-1][2] = ci
            elif mode == "box":
                runs.append([li, ci, ci])
            else:
                stars.append(lines[li]["chars"][ci][1])
        for li, c0, c1 in runs:
            a, b = lines[li]["chars"][c0][1], lines[li]["chars"][c1][1]
            # 이웃 글자가 같이 지워지지 않도록 양 끝만 살짝 안쪽으로
            page.add_redact_annot(pymupdf.Rect(a.x0 + 0.15 * a.width, min(a.y0, b.y0),
                                               b.x1 - 0.15 * b.width, max(a.y1, b.y1)), fill=(0, 0, 0))
        for r in stars:
            page.add_redact_annot(pymupdf.Rect(r.x0 + 0.15 * r.width, r.y0, r.x1 - 0.15 * r.width, r.y1),
                                  fill=(1, 1, 1))
        page.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_PIXELS,     # 겹치는 이미지 영역도 지움
            graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,  # 표 테두리·배경은 유지
        )
        for r in stars:
            fs = r.height * 0.95
            w = pymupdf.get_text_length("*", fontname="helv", fontsize=fs)
            cy = (r.y0 + r.y1) / 2
            page.insert_text((r.x0 + (r.width - w) / 2, cy + 0.38 * fs), "*",
                             fontname="helv", fontsize=fs, color=(0.13, 0.13, 0.13))

    # ── 결과 출력 ──
    print("\n[탐지 결과]")
    if not report:
        print("  탐지된 항목이 없습니다.")
    for it_name in [it["name"] for it in items] + (["직접 입력값"] if custom_values else []):
        n = report.get(it_name, 0)
        print(f"  - {it_name}: {n}건")
        for p in previews.get(it_name, []):
            print(f"      {p}")
    for w in dict.fromkeys(warnings):
        print(f"\n[확인 필요] {w}")
    if no_text_pages:
        print(f"\n[주의] 텍스트가 없는 페이지(스캔본 추정): {no_text_pages} → OCR 없이는 마스킹되지 않습니다.")

    if dry_run:
        print("\n(dry-run: 파일을 만들지 않았습니다)")
        return True

    # 메타데이터 제거
    doc.set_metadata({})
    try:
        doc.del_xml_metadata()
    except Exception:
        pass
    doc.save(pdf_out, garbage=4, deflate=True, clean=True)
    doc.close()
    return verify(pdf_out, removed_values)


def verify(pdf_out, removed_values):
    """결과 PDF를 다시 읽어 원문 값이 남아 있지 않은지 확인"""
    doc = pymupdf.open(pdf_out)
    text = "".join(p.get_text() for p in doc).translate(HYPHENS)
    flat = re.sub(r"\s+", "", text)
    meta = " ".join(str(v) for v in doc.metadata.values() if v)
    leaked = [v for v in set(removed_values)
              if v in text or re.sub(r"\s+", "", v) in flat or v in meta]
    print("\n[검증]")
    if leaked:
        print(f"  실패: 원문이 남아 있는 값 {len(leaked)}건 → 결과 파일을 배포하지 마세요.")
        return False
    print(f"  통과: 마스킹한 원문 {len(set(removed_values))}건이 결과 파일 본문·메타데이터에 남아 있지 않습니다.")
    print(f"  저장: {pdf_out}")
    return True


# ───────────────────────── 실행 ─────────────────────────
def main():
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="PDF 민감정보 마스킹 (지정 항목만)")
    ap.add_argument("input", nargs="?", help="입력 PDF")
    ap.add_argument("-o", "--output", help="출력 PDF (기본: 입력파일명_masked.pdf)")
    ap.add_argument("-c", "--config", default=str(here / "mask_config.json"), help="설정 파일 경로")
    ap.add_argument("--items", help="마스킹할 항목명(쉼표 구분). 예: 주민번호,휴대전화,주소")
    ap.add_argument("--all", action="store_true", help="설정 파일의 모든 항목 마스킹")
    ap.add_argument("--value", action="append", default=[], help="직접 가릴 값 (여러 번 사용 가능)")
    ap.add_argument("--dry-run", action="store_true", help="탐지 결과만 출력")
    ap.add_argument("--list", action="store_true", help="설정된 항목 목록 출력")
    args = ap.parse_args()

    cfg = load_config(args.config)
    items_all = cfg["items"]

    if args.list:
        for it in items_all:
            print(f"- {it['name']} ({'기본 사용' if it.get('enabled') else '기본 미사용'}, {it.get('mask', {}).get('mode', 'box')})")
        return
    if not args.input:
        ap.error("입력 PDF를 지정하세요.")

    interactive = not (args.items or args.all or args.value) and sys.stdin.isatty()
    if args.all:
        items = list(items_all)
    elif args.items:
        names = [n.strip() for n in args.items.split(",") if n.strip()]
        by_name = {it["name"]: it for it in items_all} | {it["id"]: it for it in items_all}
        unknown = [n for n in names if n not in by_name]
        if unknown:
            sys.exit(f"알 수 없는 항목: {unknown}. --list 로 항목명을 확인하세요.")
        items = [by_name[n] for n in names]
    elif interactive:
        items = choose_items_interactive(items_all)
    else:
        items = [it for it in items_all if it.get("enabled")]

    custom = list(cfg.get("custom_values", [])) + args.value
    if interactive:
        custom += ask_custom_values()

    if not items and not custom:
        sys.exit("선택된 항목이 없습니다.")
    print("선택 항목:", ", ".join(it["name"] for it in items) or "(없음)",
          f"/ 직접 입력값 {len(custom)}개" if custom else "")

    out = args.output or str(Path(args.input).with_name(Path(args.input).stem + "_masked.pdf"))
    ok = process(args.input, out, items, custom, cfg.get("custom_mask", {"mode": "box"}), args.dry_run)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
