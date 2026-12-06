# -*- coding: utf-8 -*-
"""read_pptx.py — PPTX 试题页结构化提取（链路C：课件直读，免 MinerU）

把「一页一题」式课件（教辅分层练习册、试卷讲评件、自制复习课件）转成与
MinerU / read_docx 同构的中间产物，供「轻量核对 → 写题库 JSON → gen → scan」使用。

用法：
  python read_pptx.py <课件.pptx> [-o 输出目录] [--pages 3-25]

输出：
  <输出目录>/<pptx名>.md        结构化正文（题号/题干/选项/图片引用/图注），可直接喂 import_from_md.py
  <输出目录>/<pptx名>.答案.tsv  题号 / 答案 / 题源括注 / 页码 / 备注 —— 答案与题源**不入 md**
  <输出目录>/images/            图片按 {题号}_{n}.{ext} 落盘（TIFF/EMF/WMF 自动转 PNG）

为什么答案另出一张表：import_from_md.py 的答案区截断会把「参考答案」及其后内容整段切掉；
题干里的答案括号（　C　）若原样保留，入库题干就带答案。故本题抽走答案、题干还原为 (　　)。

实测版式（2027 河南《面对面》分层练习册，40 份 / 550 页含题）与判据见
`references/ppt-试题版式.md`。要点：题干单文本框且含 \\x0b 软换行；选项放在表格里
（4×1 / 2×2 / 1×4，单元格自带「A. 」前缀）；答案在题干末括号内、另有只含字母的动画框；
材料题答案页无题号，须跳过并交人工核对。
"""
import argparse
import re
import sys
from pathlib import Path

from qb_bootstrap import bootstrap, lazy_import

_pptx = lazy_import("pptx")
Presentation = _pptx.Presentation
Emu = _pptx.util.Emu

DISPLAYABLE = {"jpg", "jpeg", "png", "gif", "webp", "bmp", "svg"}

QNO_RE = re.compile(r"^[ \t]*(\d{1,2})[.．、][ \t]*(.*)$", re.S)
# 题源括注：紧接题号、以 19/20 年份开头的短括号（（2023河南19题）（2026南阳模拟））
SRC_RE = re.compile(r"^[（(][ \t]*((?:19|20)\d{2}[^）)]{0,24})[）)]")
# 题干括号内答案：（　C　）/（C）——括号里只能有 1 个 A–F 字母
BRACKET_ANS_RE = re.compile(r"[（(][\s\u3000]*([A-F])[\s\u3000]*[）)]")
BLANK_BRACKET_RE = re.compile(r"[（(][\s\u3000]*[）)]\s*$")
OPT_CELL_RE = re.compile(r"^([A-F])[.．、][ \t]*(.*)$", re.S)
CAPTION_RE = re.compile(r"^(图|表)[ \t]*\d+")
# 新语义段起点：材料题的材料/出处/小问，各起一段（否则整题连成一行）
PARA_RE = re.compile(r"^(材料[一二三四五六七八九十]|[—–]{1,2}\s*(据|摘编自|摘自|引自|选自)"
                     r"|[（(]\d{1,2}[）)])")
ANSWER_KWS = ("分，答出", "答出任意", "答出其中", "符合题意", "言之成理", "言之有理",
              "酌情给分", "参考答案", "【答案】")
CONT_KWS = ("材料一", "材料二", "材料三", "材料四", "——据", "——摘编自", "——摘自", "——引自")
PAGE_NO_RE = re.compile(r"^\d{1,3}$")


def to_png(blob):
    """不可显示格式的图片字节 → PNG 字节；失败返回 None。"""
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(blob)) as im:
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
            elif im.mode not in ("L", "RGB"):
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, "PNG")
            return buf.getvalue()
    except Exception:
        return None


def walk(shapes):
    """递归展开组合形状（group 里的文本框/图片很常见）。"""
    for sh in shapes:
        if sh.shape_type == 6:  # MSO_SHAPE_TYPE.GROUP
            yield from walk(sh.shapes)
        else:
            yield sh


def rect(sh):
    """形状矩形（cm）。尺寸缺失/为 0 的装饰对象返回 None。"""
    try:
        w = Emu(sh.width).cm if sh.width is not None else 0.0
        h = Emu(sh.height).cm if sh.height is not None else 0.0
        top = Emu(sh.top).cm if sh.top is not None else 0.0
        left = Emu(sh.left).cm if sh.left is not None else 0.0
    except Exception:
        return None
    if w <= 0.05 or h <= 0.05:
        return None
    return top, left, w, h


def norm_text(tf):
    """文本框文本归一：软换行 \\x0b 与段落 \\n 一律直接拼接（中文无需补空格）。

    ⚠ 实测该批课件把同一句拆成多段排版（「演变趋 / 势是」），保留换行会让题干断句；
    材料题的材料一/二在不同文本框，故同框多段可安全拼接。已知限制：若某课件在同一框内
    真分多段（如材料一、材料二同框），需人工补分段。
    """
    t = tf.text or ""
    t = t.replace("\x0b", "")
    t = re.sub(r"[ \t]*\n[ \t]*", "", t)
    return t.strip()


def classify(sh, min_img):
    """形状 → (kind, payload, top, left, w, h)；返回 None 表示装饰/无关对象。"""
    box = rect(sh)
    if box is None:
        return None
    top, left, w, h = box

    if getattr(sh, "has_table", False) and sh.has_table:
        return ("table", sh, top, left, w, h)

    if getattr(sh, "image", None) is not None:
        # 装饰图：角标图标（短边 < min_img）、板块横幅（宽 > 25cm 且高 < 2cm）
        if w < min_img or h < min_img:
            return None
        if w > 25 and h < 2:
            return None
        return ("pic", sh, top, left, w, h)

    if getattr(sh, "has_text_frame", False):
        t = norm_text(sh.text_frame)
        if not t:
            return None
        if PAGE_NO_RE.match(t) and h < 1.5:      # 页码
            return None
        if t in ("A", "B", "C", "D", "E", "F"):  # 答案动画框
            return ("ansbox", t, top, left, w, h)
        return ("text", t, top, left, w, h)

    return None


def cell_rect(sh, r, c):
    """单元格矩形（cm）：shape 左上角 + 列宽/行高累加（Table 与 _Cell 均无 left/top）。"""
    tbl = sh.table
    x = Emu(sh.left).cm
    y = Emu(sh.top).cm
    for i in range(c):
        x += Emu(tbl.columns[i].width).cm
    for i in range(r):
        y += Emu(tbl.rows[i].height).cm
    return x, y, Emu(tbl.columns[c].width).cm, Emu(tbl.rows[r].height).cm


def table_cells(sh):
    """表格 → [(r, c, text, (x, y, w, h))]，行优先。"""
    out = []
    for r, row in enumerate(sh.table.rows):
        for c, cell in enumerate(row.cells):
            txt = norm_text(cell.text_frame) if hasattr(cell, "text_frame") else ""
            out.append((r, c, txt, cell_rect(sh, r, c)))
    return out


def options_from_table(sh):
    """表格是否为「选项表」→ ['A. …', …]；否则 None。

    判据：非空单元格全部匹配「A–F + 点/顿号 + 文本」，字母去重后连续覆盖 A 起
    （本书 4×1 / 2×2 / 1×4 版式均满足，2×2 行优先恰为 A B / C D）。
    ⚠ 单元格空而有浮图 = 图片选项，本版只告警不处理（实测该批课件未出现，遇到再补）。
    """
    cells = table_cells(sh)
    letters, blanks = [], 0
    for _r, _c, txt, _rc in cells:
        if not txt:
            blanks += 1
            continue
        m = OPT_CELL_RE.match(txt)
        if not m:
            return None
        letters.append(m.group(1))
    if len(letters) < 2:
        return None
    uniq = sorted(set(letters))
    if uniq != list("ABCDEF"[: len(uniq)]):
        return None
    if blanks:
        print(f"[提示] 选项表含 {blanks} 个空单元格（疑似图片选项），请人工核对",
              file=sys.stderr)

    body = {}
    for _r, _c, txt, _rc in cells:
        m = OPT_CELL_RE.match(txt) if txt else None
        if m:
            body[m.group(1)] = m.group(2).strip()
    return ["%s. %s" % (L, body[L]) for L in uniq if L in body]


def table_to_md(sh):
    """真数据表 → md 表格（首行为表头）。"""
    lines = []
    for i, row in enumerate(sh.table.rows):
        cells = []
        for cell in row.cells:
            txt = norm_text(cell.text_frame) if hasattr(cell, "text_frame") else ""
            cells.append(txt.replace("|", "\\|"))
        lines.append("| " + " | ".join(cells) + " |")
        if i == 0:
            lines.append("|" + "---|" * len(cells))
    return "\n".join(lines)


def join_stem(parts):
    """题干分段拼接：同一语义块直接相连，材料/出处/小问另起一段。

    ⚠ 不能一律用空行或一律相连：选择题题干常被拆成两个文本框（「…第三种……” / 毛泽东所说…」），
    相连才对；材料题的材料一/材料二/出处/小问必须分段，否则整题连成一行。
    """
    s = ""
    for p in parts:
        p = (p or "").strip()
        if not p:
            continue
        if not s:
            s = p
        elif PARA_RE.match(p):
            s += "\n\n" + p
        else:
            s += p
    return s


def parse_pages(spec, total):
    if not spec:
        return list(range(total))
    pages = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            pages.extend(range(int(a) - 1, int(b)))
        else:
            pages.append(int(part) - 1)
    return [p for p in pages if 0 <= p < total]


def main():
    bootstrap(("pptx",))
    ap = argparse.ArgumentParser(
        description="pptx 课件 → 结构化 md + 图片 + 答案表（链路C，一页一题）")
    ap.add_argument("pptx", help="课件路径（一页一题式：分层练习册/讲评件/复习课件）")
    ap.add_argument("-o", "--out", default=None, help="输出目录（默认与 pptx 同目录）")
    ap.add_argument("--pages", default="", help="只处理指定页，如 3-25 或 3,5,7（默认全部）")
    ap.add_argument("--min-img", type=float, default=2.5,
                    help="图片短边小于该值（cm）视为角标图标丢弃，默认 2.5")
    args = ap.parse_args()

    src = Path(args.pptx)
    if not src.exists():
        print(f"[失败] 文件不存在：{src}", file=sys.stderr)
        raise SystemExit(1)
    out_dir = Path(args.out) if args.out else src.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    img_dir = out_dir / "images"
    img_dir.mkdir(parents=True, exist_ok=True)

    prs = Presentation(str(src))
    pages = parse_pages(args.pages, len(prs.slides))

    blocks = {}     # q -> {"stem": [...], "figs": [...], "opts": [...]}
    answers = {}    # q -> [答案, 题源括注, 页码, 备注]
    order, skipped, notes = [], [], []
    answer_pages = []       # (标题, 全文)：材料题答案页 / 题内混排答案，单独落盘供人工采分
    cur_q = None

    def ensure(q, page, src_tag=""):
        if q not in blocks:
            blocks[q] = {"stem": [], "figs": [], "opts": []}
            answers[q] = ["", src_tag, page, ""]
            order.append(q)

    for pno in pages:
        slide = prs.slides[pno]
        page = pno + 1
        items = [c for c in (classify(sh, args.min_img) for sh in walk(slide.shapes)) if c]
        texts = [i for i in items if i[0] == "text"]
        qframes = [i for i in texts if QNO_RE.match(i[1])]
        joined = "".join(i[1] for i in texts)

        if qframes:
            qframes.sort(key=lambda i: i[2])
            bounds = [i[2] for i in qframes] + [10 ** 9]
            for bi, qf in enumerate(qframes):
                m = QNO_RE.match(qf[1])
                q = int(m.group(1))
                stem = m.group(2).strip()
                src_tag, tag = "", ""
                # 题号后可能先挂方括号标签（[大单元教学]），再跟题源括注（（2026江西））
                mt = re.match(r"^\[([^\]]{1,20})\]", stem)
                if mt:
                    tag = mt.group(1).strip()
                    stem = stem[mt.end():].strip()
                ms = SRC_RE.match(stem)
                if ms and "分" not in ms.group(1) and "，" not in ms.group(1):
                    src_tag = ms.group(1).strip()
                    stem = stem[ms.end():].strip()
                ensure(q, page, src_tag)
                if tag:
                    answers[q][3] = (answers[q][3] + " 标签：" + tag).strip()

                ma = BRACKET_ANS_RE.search(stem)
                if ma:
                    answers[q][0] = ma.group(1)
                    stem = stem[: ma.start()] + "(　　)" + stem[ma.end():]
                blocks[q]["stem"].append(stem)

                lo, hi = bounds[bi], bounds[bi + 1]
                sub = [i for i in items if lo <= i[2] < hi and i is not qf]
                _absorb(sub, q, img_dir, blocks, answers, notes, page, answer_pages)
                cur_q = q
        elif not qframes and cur_q is not None and (
                any(k in joined for k in CONT_KWS) or any(k in joined for k in ANSWER_KWS)):
            # 材料题续页：材料二/设问与「该小问答案」常同页（实测 24 讲 p8），须**逐段**分流，
            # 不能整页当答案页丢掉（否则材料二与第(2)问一起丢）
            _absorb(items, cur_q, img_dir, blocks, answers, notes, page, answer_pages,
                    dedup=True)
            notes.append("p%d 无题号，按材料题续页并入第 %d 题" % (page, cur_q))
        else:
            skipped.append((page, "无题号（封面/目录/空白）"))

    out = []
    for q in order:
        b = blocks[q]
        head = "%d. %s" % (q, join_stem(b["stem"]))
        if b["opts"] and not BLANK_BRACKET_RE.search(head):
            head += "(　　)"
        out.append(head)
        out.extend(b["figs"])
        if b["opts"]:
            out.append("\n".join(b["opts"]))     # 选项四行紧凑，不空行

    md_path = out_dir / f"{src.stem}.md"
    md_path.write_text("\n\n".join(x for x in out if x).rstrip() + "\n", encoding="utf-8")

    tsv = ["题号\t答案\t题源括注\t页码\t备注"]
    for q in order:
        a, s, pg, note = answers[q]
        tsv.append("%d\t%s\t%s\t%s\t%s" % (q, a, s, pg, note))
    tsv_path = out_dir / f"{src.stem}.答案.tsv"
    tsv_path.write_text("\n".join(tsv) + "\n", encoding="utf-8-sig")

    if answer_pages:
        ap_path = out_dir / f"{src.stem}.答案页.md"
        body = ["# 答案页原文（自动抽取，供人工采分）", ""]
        for title, txt in answer_pages:
            # 设问（（1）（2）…）前断段，否则一道材料题的几个小问连成一行
            txt = re.sub(r"([。…）)])([（(]\d{1,2}[）)])", r"\1\n\n\2", txt)
            body += ["## %s" % title, "", txt, ""]
        ap_path.write_text("\n".join(body).rstrip() + "\n", encoding="utf-8")
        print(f"[答案页] {ap_path}（{len(answer_pages)} 段，材料题参考答案在此，md 正文未并入）")

    n_pic = len(list(img_dir.glob("*")))
    print(f"[输出] {md_path}")
    print(f"[答案] {tsv_path}（{len(order)} 题，命中答案 "
          f"{sum(1 for q in order if answers[q][0])} 题）")
    print(f"[图片] {img_dir} 共 {n_pic} 张")
    if skipped:
        print("[跳过] " + "；".join("p%d %s" % (p, r) for p, r in skipped))
    if notes:
        print("[提示] " + "；".join(notes))


def dedup_key(s):
    """去重键：去空白与标点，用于识别续页里重复出现的设问。"""
    return re.sub(r"[\s\u3000，。；、：？！“”‘’（）()《》【】—…·.．,;:?!\"'\-]", "", s)


def _absorb(items, q, img_dir, blocks, answers, notes, page, answer_pages, dedup=False):
    """把本页剩余元素吸收进第 q 题：文本进题干、图片进图区、表格按选项/数据表分流。

    **逐段**判答案（不整页截断）：材料题的「材料二 + 第(2)问 + 该问答案」常同页，
    命中答案口径词的段落归答案区，其余仍进题干。
    """
    b = blocks[q]
    pics = [i for i in items if i[0] == "pic"]
    tables = [i for i in items if i[0] == "table"]
    texts = [i for i in items if i[0] in ("text", "ansbox")]

    for t in tables:
        opts = options_from_table(t[1])
        if opts:
            b["opts"].extend(o for o in opts if o not in b["opts"])
        else:
            b["figs"].append(table_to_md(t[1]))

    existing = {dedup_key(s) for s in b["stem"]}
    ans_parts, dup = [], 0
    for it in sorted(texts, key=lambda i: (round(i[2], 1), i[3])):
        if it[0] == "ansbox":
            if not answers[q][0]:
                answers[q][0] = it[1]
            continue
        txt = it[1]
        if CAPTION_RE.match(txt):
            continue          # 图注在图片区按几何顺序处理
        # 「设问 + 【示例】/【答案】/【解析】」同框：截到标记处，前段留题干、后段归答案
        mm = re.search(r"【(示例|答案|解析|点睛|思路|评分标准)】", txt)
        if mm:
            if mm.start() > 0:
                txt, tail = txt[: mm.start()].strip(), txt[mm.start():]
            else:
                txt, tail = "", txt
            if tail:
                ans_parts.append(tail)
        if not txt:
            continue
        if any(k in txt for k in ANSWER_KWS):
            ans_parts.append(txt)
            continue
        k = dedup_key(txt)
        if dedup and k and any(k == e or (len(e) > 12 and (k in e or e in k)) for e in existing):
            dup += 1          # 续页/答案页重复出现的设问，不重复入题干
            continue
        b["stem"].append(txt)
        existing.add(k)
    if ans_parts:
        answers[q][3] = (answers[q][3] + " 题内/续页含答案，见答案页文件").strip()
        answer_pages.append(("第 %d 题答案（p%d）" % (q, page), "".join(ans_parts)))
        notes.append("p%d 第 %d 题含答案段，已移入答案页文件" % (page, q))
    if dup:
        notes.append("p%d 有 %d 段与已有题干重复，已去重" % (page, dup))

    caps = [i for i in texts if CAPTION_RE.match(i[1])]
    used = set()
    seq = 0
    for it in sorted(pics, key=lambda i: (round(i[2], 1), i[3])):
        seq += 1
        name = _save_pic(it[1], img_dir, q, seq)
        if name:
            b["figs"].append("![](images/%s)" % name)
        # 图注配到「紧贴该图下沿、水平相邻」的那条（cap.top ≈ pic.top + pic.h）
        best, bestd = None, None
        for j, c in enumerate(caps):
            if j in used:
                continue
            d = abs(c[2] - (it[2] + it[5]))
            if d < 3.0 and abs(c[3] - it[3]) < 8:
                if bestd is None or d < bestd:
                    best, bestd = j, d
        if best is not None:
            used.add(best)
            b["figs"].append(caps[best][1])
    for j, c in enumerate(caps):        # 未配上的图注（如「表2」在图上方）按原序补在末尾
        if j not in used:
            b["figs"].append(c[1])


def _save_pic(sh, img_dir, q, seq):
    try:
        img = sh.image
        ext = (img.ext or "png").lower()
        blob = img.blob
    except Exception:
        return None
    if ext == "jpeg":
        ext = "jpg"
    if ext not in DISPLAYABLE:
        png = to_png(blob)
        if png is None:
            print(f"[警告] 第 {q} 题有 {ext} 图片转换失败，已跳过；请手工转 PNG",
                  file=sys.stderr)
            return None
        print(f"[格式] 第 {q} 题 {ext} → png（Obsidian 不显示 {ext}）", file=sys.stderr)
        blob, ext = png, "png"
    # 命名与 import_from_md.renumb_imgs 一致：`{题号}_{n}`，题号不补零，
    # 否则回填后引用会变成 `images/5_1.png` 而文件叫 `05_1.png`，直接断图。
    name = f"{q}_{seq}.{ext}"
    (img_dir / name).write_bytes(blob)
    return name


if __name__ == "__main__":
    main()
