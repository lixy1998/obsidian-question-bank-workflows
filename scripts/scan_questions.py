# -*- coding: utf-8 -*-
"""scan_questions.py — 题库健康检查 + 统计。

- 扫描 {vault}/初中-*/高中-* 目录下全部单题 md
- 校验：必填字段、id 唯一性（多值逐项）、受控枚举（册别/题型/难度）、正文非空
- v1.3.0 新增：一题多卷交叉校验（别名 id 不应再作为独立题存在）
- v1.5.0 新增：定位字段提示（课的所属单元/册别是否写进本题 单元/册别 字段，提示级）
- v1.8.2 新增：关键能力**要素名白名单**校验（编号格式合法但要素名非郑林 9 要素 → 问题级；
  徐奉先 3×3 等旧格式仍为提示级）——修补「A2-理解/C3-感悟」类标注逃过校验的盲区
- **考区取值相似检测**（提示级）：找出疑似同义异写/错写的取值对
  （如「洛阳」vs「洛阳市」、「郑州」vs「郑洲」）——考区字段此前只有必填校验、无值域校验，此项补该缺口
- **frontmatter YAML 解析失败**（问题级，阻断）：整块 frontmatter 语法非法时**单列成节报出**
  （含「第 N 行第 M 列」定位），并**跳过该文件其余字段校验**——此时 fm 为空字典，
  再逐项报「缺字段 X」纯属同源刷屏，会把真正的根因淹掉
- 输出：总量统计 + 按册别/题型/难度/考区分布 + 问题清单

用法：
  python scan_questions.py
  python scan_questions.py --卷 2026河南中考     # 只看某卷
  python scan_questions.py --json                # 输出机器可读统计
  python scan_questions.py --dump                # 输出全量题目元数据（JSON 数组，供命令行检索过滤）
"""
import argparse
import json
import re
import sys
from collections import Counter

from qb_bootstrap import bootstrap, require_vault
import qb_profile
from qb_schema import (BOOKS, DIFFICULTIES, REQUIRED_FIELDS, TYPES,
                       TYPE_ALIASES,
                       SchemaError, as_list, is_question_file, merge_note_status,
                       split_frontmatter, stage_roots, validate_lesson,
                       load_lesson_units, load_method_names)

try:
    import yaml
except ImportError:
    yaml = None


def _empty(v) -> bool:
    """字段为空判断：None / 空串 / 空 list。"""
    if v is None:
        return True
    if isinstance(v, str):
        return not v.strip()
    if isinstance(v, list):
        return not v
    return False


# PyYAML 异常里的位置串：`in "<unicode string>", line 18, column 1:`
_YAML_POS = re.compile(r"line (\d+), column (\d+)")
# split_frontmatter 走的正则从**文件第 1 行**的 `---` 起抓，group(1) 自文件第 2 行开始，
# 故 PyYAML 的相对行号 +1 才是用户在编辑器里看到的行号。
_YAML_LINE_OFFSET = 1


def yaml_err_brief(err: str) -> str:
    """把 PyYAML 的多行异常压成单行可读提示：「第 N 行第 M 列：<描述>」。

    为什么需要：`yaml.safe_load` 抛出的 `str(e)` 是多行结构——顶层描述行、缩进的
    `in "<unicode string>", line …` 位置行、原文片段行、`^` 指示行会交替出现；
    直接塞进 problems 的单行条目会把清单冲乱（实测打印出一堆悬空的 `^]` 行）。
    这里只保留**顶层描述行**（无前导空白），位置另从 `line N, column M` 提取并换算为文件行号。
    """
    raw = re.sub(r"^YAML解析失败[：:]\s*", "", str(err))
    desc = [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln[:1].isspace()]
    pos = _YAML_POS.search(raw)
    where = (f"第 {int(pos.group(1)) + _YAML_LINE_OFFSET} 行第 {pos.group(2)} 列"
             if pos else "位置未知")
    return f"{where}：{'；'.join(desc)}"


# 郑林 9 要素编号格式（A1-C3）：关键能力主词表；徐奉先 3×3 为旧标注（存量迁移未完成，仅提示）
ZHENG_RE = re.compile(r"^[ABC][1-3]-")
# 主词表白名单（唯一权威源：references/素养能力标签体系.md 第三章「郑林三层次九要素」）
# 校验策略分流：编号格式不符（徐奉先旧标注等）→ 提示级；编号合法但要素名不在白名单 → 问题级
ZHENG_SET = {"A1-识记", "A2-说明", "A3-概括", "B1-比较", "B2-分析", "B3-评价",
             "C1-建构", "C2-考证", "C3-探究"}

# md 表格结构检查用（2026-10-19）：缺分隔行的表格 Obsidian 不渲染，塌成裸竖线文本
TBL_ROW_RE = re.compile(r"^\s*\|")
SEP_ROW_RE = re.compile(r"^\s*\|[\s:|-]+\|\s*$")


def control_chars(body: str):
    """正文中的 C0 控制字符（`\n`/`\t` 除外）→ 返回 [(行号, 字符名/码位)]；无则 None。

    2026-11-23 加。真实事故：批量脚本用 `re.sub(r'(材料)([一二三])', '\\1 ', …)` 写替换串，
    Python 把 `'\\1 '` 当**八进制转义**（`\1` → U+0001），替换后「材料一/二/三」整段丢失，
    屏幕上几乎看不出来。此坑的最终症状就是控制字符入库，所以把它做成可机判的关口——
    `scan` 一跑就拦，不依赖人眼。正确写法：`lambda m: m.group(1) + ' '` 或 `r'\\g<1> '`。
    """
    hits = []
    for ln, line in enumerate(body.split("\n"), 1):
        for ch in line:
            if ord(ch) < 32 and ch != "\t":
                hits.append((ln, f"U+{ord(ch):04X}"))
                break
    return hits or None


def table_missing_sep(body: str):
    """找「连续 | 行块的第 2 行不是分隔行」——表格缺 `|---|`，Obsidian 不渲染。

    返回起始行号（1 基）；无问题返回 None。2026-10-19 加：实测
    `| 表头 | … |` 后直接接数据行 → 整块塌成裸竖线文本（洛阳市2024-2025学年8上期末 第7题）。
    """
    lines = body.split("\n")
    i, n = 0, len(lines)
    while i < n:
        if not TBL_ROW_RE.match(lines[i]):
            i += 1
            continue
        s = i
        while i < n and TBL_ROW_RE.match(lines[i]):
            i += 1
        blk = lines[s:i]
        if len(blk) >= 2 and not SEP_ROW_RE.match(blk[1]):
            return s + 1
    return None


def _lev_le1(a: str, b: str) -> bool:
    """两串编辑距离是否 ≤1（中文短值场景，够用即可）。相同串返回 False。"""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) < len(b):
        a, b = b, a
    if len(a) == len(b):
        return sum(1 for x, y in zip(a, b) if x != y) == 1
    for i in range(len(a)):                      # 长度差 1：长串删一个字符即短串
        if a[:i] + a[i + 1:] == b:
            return True
    return False


# 已知合法考区取值（省级行政区 + 本地地市 + 无地域属性的规范值）。
# 2026-12-05 起取自库内 `regions`（`{vault}/0-Template-模板/题库配置/regions.md`，缺省内置默认）：
# 换考区只改库内配置，不必改脚本。
# 用途：区分「合法近邻」与「同义异写」——两个**都**在此集合内且字形相近者是合法近邻
# （河南/海南、湖南/湖北、广东/广西、安阳/南阳…），不得报；只要有一方在集合外，
# 就说明出现了集合外的变体写法（洛阳市、郑洲、洛阳涧西…），才提示人工确认。
KNOWN_AREAS = set(qb_profile.regions()["areas"])


def area_similar_hits(area_counter: Counter):
    """考区取值相似检测（提示级，不做阻断）。

    只报两类高置信情形：
      ① 包含关系：一值是另一值的子串（如「洛阳」⊂「洛阳市」「洛阳涧西」）——加尾缀/区级未归市；
      ② 字形近似：编辑距离 ≤1，且**至少一方不在 KNOWN_AREAS 内**——如「郑州」vs「郑洲」。
    「河南／海南」「湖南／湖北」这类双方都是已知合法考区的近邻**不报**（避免海量假阳性）；
    判据用合法值集合而非频次——整卷写错时错值频次同样很高，按频次过滤会漏。
    返回 [(值A, 次数A, 值B, 次数B, 原因), ...]，按较小频次升序。
    """
    vals = [(str(k).strip(), c) for k, c in area_counter.items() if str(k).strip()]
    hits = []
    for i in range(len(vals)):
        for j in range(i + 1, len(vals)):
            a, ca = vals[i]
            b, cb = vals[j]
            if a in KNOWN_AREAS and b in KNOWN_AREAS:
                continue                      # 双方均为已知合法考区 → 合法近邻
            if len(a) >= 2 and len(b) >= 2 and (a in b or b in a):
                hits.append((a, ca, b, cb, "包含关系（疑同义异写）"))
            elif _lev_le1(a, b):
                hits.append((a, ca, b, cb, "字形近似（疑笔误）"))
    hits.sort(key=lambda h: min(h[1], h[3]))
    return hits


# ── --dump 的按条件检索（v1.6.0）────────────────────────────────────────────
# 组卷检索不必再「导全库、本地过滤」：过滤下沉到脚本，**默认无参＝原全量行为**（下游零破坏）。
# 语义：定位类（--课/--单元）取**并集**（任一命中即留，命中位置受 --口径 控制）；
#       属性类（--册别/--题型/--难度/--年份/--来源/--考区）取**交集**（各自都要命中，项内逗号＝任一）。
DUMP_FILTERS = (
    ("lessons", "课"), ("units", "单元"), ("books", "册别"), ("types", "题型"),
    ("diff", "难度"), ("years", "年份"), ("sources", "来源"), ("areas", "考区"),
)
LOCATOR_FILTERS = ("lessons", "units")
ATTR_FILTERS = ("books", "types", "diff", "years", "sources", "areas")
FIELD_OF = dict(DUMP_FILTERS)


def split_multi(s) -> list:
    """逗号分隔参数 → 列表（兼容中文逗号，去空白、丢空项）。"""
    return [x.strip() for x in str(s or "").replace("，", ",").split(",") if x.strip()]


def hit_any(values, targets, scope: str = "全涉") -> bool:
    """字段值列表是否命中目标组（子串匹配）。

    scope 与 `scan_lesson.py` 同口径：主考＝字段**首项**命中；兼涉＝第 2 项起命中；全涉＝任一命中。
    """
    if not values or not targets:
        return False
    vals = [str(v) for v in values]
    hits = vals[:1] if scope == "主考" else (vals[1:] if scope == "兼涉" else vals)
    return any(t in h for h in hits for t in targets)


def match_filters(fm: dict, filters: dict, scope: str) -> bool:
    """题目字段是否满足全部过滤条件（定位类并集、属性类交集）。"""
    loc = [(k, FIELD_OF[k]) for k in LOCATOR_FILTERS if filters.get(k)]
    if loc and not any(hit_any(as_list(fm.get(f)), filters[k], scope) for k, f in loc):
        return False
    for k in ATTR_FILTERS:
        if filters.get(k) and not hit_any(as_list(fm.get(FIELD_OF[k])), filters[k]):
            return False
    return True


def locator_of(fm: dict, filters: dict) -> str:
    """本题相对检索目标的定位：主考（首项命中）／兼涉（第 2 项起命中）／''（未按课·单元筛）。"""
    loc = [(k, FIELD_OF[k]) for k in LOCATOR_FILTERS if filters.get(k)]
    if not loc:
        return ""
    return "主考" if any(hit_any(as_list(fm.get(f)), filters[k], "主考") for k, f in loc) else "兼涉"


def full_record(fm: dict, body: str, rel, p, filters: dict) -> dict:
    """`--全文` 的单题记录：字段集与 `scan_lesson.py` 的行对齐（另加 卷名/定位），正文不截断。"""
    texts = [ln.strip() for ln in body.splitlines() if ln.strip()]
    return {
        "id": (as_list(fm.get("id")) or [""])[0],
        "文件": str(p),
        "卷名": rel[1] if len(rel) > 1 else None,
        "定位": locator_of(fm, filters),
        "题型": (as_list(fm.get("题型")) or [""])[0],
        "册别": as_list(fm.get("册别")),
        "单元": as_list(fm.get("单元")),
        "课": as_list(fm.get("课")),
        "小节": as_list(fm.get("小节")),
        "知识点": as_list(fm.get("知识点")),
        "核心素养": as_list(fm.get("核心素养")),
        "素养层次水平": as_list(fm.get("素养层次水平")),
        "关键能力": as_list(fm.get("关键能力")),
        "难度": (as_list(fm.get("难度")) or [""])[0],
        "分值": (as_list(fm.get("分值")) or [""])[0],
        "年份": (as_list(fm.get("年份")) or [""])[0],
        "考区": (as_list(fm.get("考区")) or [""])[0],
        "来源": as_list(fm.get("来源")),
        "答案": str((as_list(fm.get("答案")) or [""])[0]),
        "解析": str((as_list(fm.get("解析")) or [""])[0]),
        "题干": "\n".join(texts),
        "首行": texts[0][:200] if texts else "",
    }


def dump(roots, only_vol: str = None, filters: dict = None, scope: str = "全涉",
         exclude_vols=None, full: bool = False, limit: int = 0):
    """输出题目元数据（JSON 数组），供命令行检索（对应 SKILL.md 流程二）。

    无过滤参数时＝全库全量（11 字段），与原行为一致；给了过滤条件则只输出命中题。
    id 多值（一题多卷）时分列：`id` 原样、`题号`=首项（主卷 id）、`别名`=其余收录卷 id。
    `full=True`（`--全文`）改出 22 字段的完整记录（含正文/答案/解析/关键能力），字段集与
    `scan_lesson.py --json` 的行对齐，组卷候选清单可直接由它落成。
    """
    filters = filters or {}
    exclude_vols = exclude_vols or []
    out = []
    hit_limit = False
    for root in roots:
        for p in sorted(root.rglob("*.md")):
            if not is_question_file(p):
                continue
            if only_vol and only_vol not in p.parts:
                continue
            if exclude_vols and any(v in part for part in p.parent.parts for v in exclude_vols):
                continue
            fm, body, err = split_frontmatter(p.read_text(encoding="utf-8"))
            if err:
                # frontmatter 失效的文件元数据全空，留在 dump 里就是「字段全空」的幽灵条目
                # （下游按此清单检索还会误以为题目真实存在），故剔除并报到 stderr
                print(f"[跳过] YAML解析失败：{p}：{yaml_err_brief(err)}", file=sys.stderr)
                continue
            if filters and not match_filters(fm, filters, scope):
                continue
            rel = p.relative_to(require_vault()).parts
            if full:
                out.append(full_record(fm, body, rel, p, filters))
            else:
                ids = as_list(fm.get("id"))
                out.append({
                    "id": fm.get("id"),
                    "题号": ids[0] if ids else None,
                    "别名": ids[1:],
                    "册别": fm.get("册别"), "课": fm.get("课"),
                    "题型": fm.get("题型"), "难度": fm.get("难度"),
                    "来源": fm.get("来源"), "年份": fm.get("年份"),
                    "卷名": rel[1] if len(rel) > 1 else None,
                    "文件": str(p),
                })
            if limit and len(out) >= limit:
                hit_limit = True
                break
        if hit_limit:
            break
    if filters or full or exclude_vols or only_vol:   # 有收窄条件时报命中量（stderr，不污染 stdout）
        if hit_limit:
            note = f"，已触 --上限 截断（实际命中 ≥ {len(out)} 题）"
        else:
            note = ""
        print(f"[命中] {len(out)} 题（{'完整记录 22 字段' if full else '元数据 11 字段'}）{note}", file=sys.stderr)
    print(json.dumps(out, ensure_ascii=False, indent=2))


def scan(roots, only_vol: str = None):
    problems, stats = [], Counter()
    seen_ids, total = {}, 0
    old_ks_count = 0  # 关键能力仍为徐奉先旧格式的题数（提示级，不计入 problems）
    yaml_errors = []  # [(rel, 单行提示)] frontmatter 语法非法的文件（问题级，阻断，单列成节）
    merged = []       # [(rel, 主卷 id, [别名 id, ...]), ...] 一题多卷题
    note_hits = []    # [(rel, 主卷 id, 状态)] 合并备注质量（提示级，2026-12-06）
    area_counter = Counter()  # 考区取值计数（供相似值检测）
    primary_ids = {}  # 主卷 id -> rel（用于别名交叉校验）
    locator_hits = []  # 定位字段提示：[rel, 缺单元 set, 缺册别 set]（提示级，不计入 problems）
    pair_hits = []     # 多值配对提示：[rel, 无课承接的单元 set, 册别重复项 set]（提示级）
    # 课名 -> [(册别, 单元全称), ...]（多值录入兜底：课的所属单元/册别应写进本题对应字段）
    lesson2loc = {}
    method_names = load_method_names()  # 学史方法条目白名单（单元＝学史方法，课＝方法条目本身）
    for (b, name), u in load_lesson_units().items():
        lesson2loc.setdefault(name, []).append((b, u))
    for root in roots:
        for p in sorted(root.rglob("*.md")):
            if not is_question_file(p):
                continue
            if only_vol and only_vol not in p.parts:
                continue  # --卷 过滤：只保留路径中含该卷名的文件
            rel = p.relative_to(require_vault())
            # 空壳文件（2026-10-19 加）：merge/gen 异常后可能残留 0 字节或极小的题文件，
            # 它们会让必填/id 校验刷出一串同源噪音，故单列一条后跳过本文件。
            size = p.stat().st_size
            if size < 100:
                problems.append(f"[空壳文件 {size} 字节] {rel}"
                                f"（疑似 merge/gen 残留；确认后删除或从 .trash／原卷还原）")
                continue
            fm, body, err = split_frontmatter(p.read_text(encoding="utf-8"))
            if err:
                # frontmatter 整块失效：单列成节报出（带「第 N 行」定位），并**跳过本文件其余校验**——
                # 此时 fm 恒为 {}，继续跑必填/枚举/id 校验只会刷出一串「缺字段 X」的同源噪音，
                # 把「块标量缩进丢了」这类真根因淹掉。
                # （2026-10-07 实录：安阳文峰区龙安区2024-2025学年7下期末 选择题/08.md
                #   因 `解析: |` 内容未缩进，一度刷出 11 条「缺字段」掩盖 1 条根因）
                yaml_errors.append((str(rel), yaml_err_brief(err)))
                continue          # 属性不可信 → 不计入「题目总数」与各维统计，单列成节
            total += 1
            # 必填字段
            for f in REQUIRED_FIELDS:
                if _empty(fm.get(f)):
                    problems.append(f"[缺字段 {f}] {rel}")
            # id 唯一（多值逐项；id 列表内部重复也算问题）
            ids, inner_dup = [], set()
            for qid in as_list(fm.get("id")):
                if qid in ids:
                    inner_dup.add(qid)
                ids.append(qid)
                if qid in seen_ids:
                    problems.append(f"[id重复 {qid}] {rel}（先见于 {seen_ids[qid]}）")
                else:
                    seen_ids[qid] = rel
            for qid in inner_dup:
                problems.append(f"[id列表内重复 {qid}] {rel}")
            if len(ids) > 1:
                merged.append((rel, ids[0], ids[1:]))
                # 合并备注质量（提示级）：录入/合并时即暴露，免得只靠专门体检才发现
                for ln in str(fm.get("解析") or "").splitlines():
                    if "【一题多卷】" in ln:
                        st = merge_note_status(ln)
                        if st in ("vague", "none"):
                            note_hits.append((rel, ids[0], st))
                            break
            if ids:
                primary_ids.setdefault(ids[0], rel)
            # 枚举（册别支持多值，逐项校验）
            for b in as_list(fm.get("册别")):
                if b not in BOOKS:
                    problems.append(f"[册别非法 {b}] {rel}")
            if fm.get("题型"):
                t = TYPE_ALIASES.get(fm["题型"], fm["题型"])  # 旧值「小论文」归一后校验
                if t not in TYPES:
                    problems.append(f"[题型非法 {fm['题型']}] {rel}")
            if fm.get("难度") and fm["难度"] not in DIFFICULTIES:
                problems.append(f"[难度非法 {fm['难度']}] {rel}")
            # 课名 vs BOOK_INDEX（按册别映射版本节词表）
            try:
                validate_lesson(fm)
            except SchemaError as e:
                problems.append(f"[课名词表] {e}（{rel}）")
            # 定位字段提示（v1.5.0）：课的所属单元/册别是否写进本题的 单元/册别 字段
            # （多值录入兜底；提示级，不计入 problems）
            _books, _units = set(as_list(fm.get("册别"))), set(as_list(fm.get("单元")))
            miss_u, miss_b = set(), set()
            for _k in as_list(fm.get("课")):
                if str(_k) in method_names:
                    continue  # 学史方法题目的「单元」由方法条目自身承载，不按普通课取所属单元
                cands = lesson2loc.get(str(_k))
                if not cands:
                    continue  # 词表未收录（如高中自定义/新增课）→ 跳过，不误报
                pick = next(((b, u) for b, u in cands if b in _books), cands[0])
                if pick[1] not in _units:
                    miss_u.add(pick[1])
                if pick[0] not in _books:
                    miss_b.add(pick[0])
            if miss_u or miss_b:
                locator_hits.append((str(rel), miss_u, miss_b))
            # 多值定位字段配对提示（v1.23.0）：三项「同序平铺」的机器可校验部分
            #   ① 单元项数 > 课项数 —— 多出的单元没有任何课承接
            #   ② 册别有重复项 —— 同册重复声明
            # 说明：单元列表**允许**多于课（单元卷/跨册综合题常把上级单元一并写入），
            # 也允许单元顺序与课不同序；这两类写法自由**不报**，避免海量假阳性。
            _book_list = [str(x) for x in as_list(fm.get("册别"))]
            _unit_list = [str(x) for x in as_list(fm.get("单元"))]
            _lesson_list = [str(x) for x in as_list(fm.get("课"))]
            pair_u, pair_b = set(), set()
            if len(_unit_list) > len(_lesson_list) and len(_unit_list) > 1:
                seen_u = []
                _unresolved = False
                for _k in _lesson_list:
                    if str(_k) in method_names:
                        continue          # 学史方法单元固定、有一对一归属，不参与「单元多于课」判据
                    _locs = lesson2loc.get(str(_k), [])
                    if not _locs:
                        _unresolved = True    # 词表查不到该课 → 判据不可靠，本项不报
                        break
                    for _b, _u in _locs:
                        if _u not in seen_u:
                            seen_u.append(_u)
                spare = [u for u in _unit_list if u not in seen_u]
                # 有单元没有任何课承接（spare 非空）→ 多值三项已无法对齐
                if (not _unresolved) and spare:
                    pair_u.add("、".join(dict.fromkeys(spare)))
            if len(_book_list) != len(set(_book_list)):
                pair_b.add("册别有重复项：" + "、".join(
                    b for b, c in Counter(_book_list).items() if c > 1))
            if pair_u or pair_b:
                pair_hits.append((str(rel), pair_u, pair_b))
            # 关键能力校验（v1.8.2）：
            #   ① 编号格式不符（徐奉先旧格式/无标注）→ 提示级，题级计数
            #   ② 编号合法但要素名不在郑林 9 要素白名单（如 A2-理解、C3-感悟）→ 问题级
            ks = [str(x) for x in as_list(fm.get("关键能力"))]
            if ks and any(not ZHENG_RE.match(x) for x in ks):
                old_ks_count += 1
            for x in ks:
                if ZHENG_RE.match(x) and x not in ZHENG_SET:
                    problems.append(
                        f"[关键能力非主词表 {x}] {rel}（郑林 9 要素见 references/素养能力标签体系.md 第三章）")
            # 正文非空
            if not body.strip():
                problems.append(f"[正文为空] {rel}")
            # 正文含 C0 控制字符（2026-11-23 加）：re.sub 替换串写成 '\1' 的静默事故
            ctl = control_chars(body)
            if ctl:
                loc = "、".join(f"第 {ln} 行 {ch}" for ln, ch in ctl[:3])
                problems.append(
                    f"[正文含控制字符] {rel}（{loc}；多为 re.sub 替换串写成 '\\1' 被当作"
                    f"八进制转义，改用 lambda 或 \\g<1>）")
            # 表格缺分隔行（2026-10-19 加）：`| 表头 |` 后直接数据行 → 表格不渲染（塌成裸竖线）
            _tbl = table_missing_sep(body)
            if _tbl:
                problems.append(f"[表格缺分隔行] {rel}（第 {_tbl} 行起的表格无 `|---|` 分隔行，"
                                f"Obsidian 不渲染、塌成裸竖线文本；补一行分隔行即可）")
            # 统计（册别/来源/核心素养/关键能力均支持多值标签）
            stats["总数"] += 1
            for b in as_list(fm.get("册别")):
                stats[f"册别::{b}"] += 1
            stats[f"题型::{fm.get('题型')}"] += 1
            stats[f"难度::{fm.get('难度')}"] += 1
            for s in as_list(fm.get("来源")):
                stats[f"来源::{s}"] += 1
            for s in as_list(fm.get("核心素养")):
                stats[f"核心素养::{s}"] += 1
            for s in as_list(fm.get("素养层次水平")):
                stats[f"素养层次水平::{s}"] += 1
            for s in as_list(fm.get("关键能力")):
                stats[f"关键能力::{s}"] += 1
            for s in as_list(fm.get("考区")):
                stats[f"考区::{s}"] += 1
                area_counter[str(s).strip()] += 1
    # 一题多卷交叉校验（v1.3.0）：别名 id 若仍作为独立题的主卷 id 存在 → 该别名题尚未归档
    for rel, pid, aliases in merged:
        for a in aliases:
            if a in primary_ids:
                problems.append(
                    f"[别名未归档 {a}] {rel}（该 id 仍作为独立题存在于 {primary_ids[a]}，"
                    f"应跑 dedupe_questions.py --merge 归档别名题）")
    stats["一题多卷::多值id题数"] = len(merged)
    area_hits = area_similar_hits(area_counter)
    return (total, stats, problems, old_ks_count, merged, locator_hits, pair_hits, area_hits,
            yaml_errors, note_hits)


def main():
    bootstrap()
    ap = argparse.ArgumentParser(description="历史题库健康检查 / 按条件检索（--dump）")
    ap.add_argument("--卷", help="只看指定卷（体检与 --dump 通用）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--dump", action="store_true", help="输出题目元数据（JSON 数组）；不带过滤参数即全量")
    # ── --dump 专用过滤（v1.6.0）：组卷检索无需再导全库 ──────────────────
    ap.add_argument("--课", dest="lessons", help="[--dump] 课名子串，逗号分隔多课（专题聚合）")
    ap.add_argument("--单元", dest="units", help="[--dump] 单元名子串，逗号分隔")
    ap.add_argument("--册别", dest="books", help="[--dump] 册别（如 9上），逗号分隔")
    ap.add_argument("--题型", dest="types",
                    help="[--dump] 题型，逗号分隔（只要非选择题＝材料解析题,论述题,综合探究题）")
    ap.add_argument("--难度", dest="diff", help="[--dump] 难度，逗号分隔")
    ap.add_argument("--年份", dest="years", help="[--dump] 年份，逗号分隔")
    ap.add_argument("--来源", dest="sources", help="[--dump] 来源，逗号分隔")
    ap.add_argument("--考区", dest="areas", help="[--dump] 考区，逗号分隔")
    ap.add_argument("--排除卷", dest="exclude_vols", help="[--dump] 卷名子串，逗号分隔；命中即剔除")
    ap.add_argument("--口径", dest="scope", default="全涉", choices=["主考", "兼涉", "全涉"],
                    help="[--dump] --课/--单元 的命中位置口径（默认 全涉）")
    ap.add_argument("--全文", dest="full", action="store_true",
                    help="[--dump] 出完整记录（正文/答案/解析等 22 字段），须与过滤条件同用")
    ap.add_argument("--上限", dest="limit", type=int, default=0, help="[--dump] 最多输出 N 条（0＝不限）")
    args = ap.parse_args()

    filters = {k: split_multi(getattr(args, k)) for k, _ in DUMP_FILTERS}
    filters = {k: v for k, v in filters.items() if v}
    exclude_vols = split_multi(args.exclude_vols)

    # 过滤参数只对 --dump 生效：静默忽略会让「以为体检/取题被筛过」的误判无从察觉，故直接报错
    if not args.dump and (filters or exclude_vols or args.full or args.limit or args.scope != "全涉"):
        ap.error("--课/--单元/--册别/--题型/--难度/--年份/--来源/--考区/--排除卷/--口径/--全文/--上限 "
                 "只作用于 --dump；体检模式请用 --卷")
    # 无条件 --全文 等于把全库正文导出（本机实测 7000+ 题、数十 MB），必须与收窄条件同用
    if args.dump and args.full and not (filters or args.卷 or exclude_vols):
        ap.error("--全文 须与过滤条件同用（如 --课/--单元/--题型/--卷），否则等价于导出全库正文")

    roots = stage_roots()
    if not roots:
        print(f"[失败] 未找到题库目录：{require_vault()} 根下应存在 初中-* / 高中-*", file=sys.stderr)
        sys.exit(1)

    if args.dump:
        dump(roots, args.卷, filters, args.scope, exclude_vols, args.full, args.limit)
        return

    (total, stats, problems, old_ks_count, merged, locator_hits, pair_hits, area_hits,
     yaml_errors, note_hits) = scan(roots, args.卷)

    if args.json:
        print(json.dumps({"total": total, "stats": dict(stats),
                          "problems": problems, "old_ks_count": old_ks_count,
                          "yaml_errors": [{"文件": r, "错误": brief} for r, brief in yaml_errors],
                          "locator_hits": [{"文件": r, "缺单元": sorted(u), "缺册别": sorted(b)}
                                           for r, u, b in locator_hits],
                          "pair_hits": [{"文件": r, "无课承接的单元": sorted(u), "册别异常": sorted(b)}
                                        for r, u, b in pair_hits],
                          "area_hits": [{"值A": a, "次数A": ca, "值B": b, "次数B": cb, "原因": reason}
                                        for a, ca, b, cb, reason in area_hits],
                          "merged": [{"文件": str(r), "主卷id": pid, "别名id": al}
                                     for r, pid, al in merged],
                          "note_hits": [{"文件": str(r), "主卷id": pid, "状态": st}
                                        for r, pid, st in note_hits]},
                         ensure_ascii=False, indent=2))
        # 与文本模式口径一致：有问题就以退出码 1 阻断。
        # （只在文本模式阻断的话，凡是拿 `--json` 当判据的流水线都会放过坏数据）
        sys.exit(1 if (problems or yaml_errors) else 0)

    print(f"═══ 历史题库健康检查 ═══")
    print(f"题库路径：{require_vault()}（{' '.join(r.name for r in roots)}）")
    print(f"题目总数：{total}")
    if merged:
        print(f"一题多卷：{len(merged)} 题含别名 id（多卷收录同一题，已归档别名题）")
    if note_hits:
        print(f"\nℹ 合并备注提示：{len(note_hits)} 题的「一题多卷」备注只写了「有变化」、"
              f"未写「变成什么」（提示级，未计入问题）")
        for rel, pid, st in note_hits[:8]:
            print(f"  {rel}：{pid}（{'写「差异：无」' if st == 'none' else '笼统'}）")
        if len(note_hits) > 8:
            print(f"  …另有 {len(note_hits) - 8} 题（--json 可看全量）")
        print("  → 详见 `python scripts/dedupe_questions.py --check-notes`；"
              "有归档件的可 `--regen-notes` 重算（规范见 references/fields.md「合并备注写法」）")
    for k in ("册别", "题型", "难度", "考区", "来源", "核心素养", "素养层次水平", "关键能力"):
        items = [(suffix, c) for key, c in stats.items() if key.startswith(f"{k}::")
                 for suffix in [key.split("::", 1)[1]]]
        if items:
            print(f"\n按{k}分布：")
            for name, c in sorted(items, key=lambda x: -x[1]):
                print(f"  {name:<10} {c}")
    if old_ks_count:
        print(f"\nℹ 关键能力旧格式提示：{old_ks_count} 题仍为徐奉先 3×3 旧标注"
              f"（郑林 A1-C3 迁移未完成，未计入问题；迁移映射见 references/素养能力标签体系.md 第三章）")
    if locator_hits:
        print(f"\nℹ 定位字段提示：{len(locator_hits)} 题的「课的所属单元/册别」未出现在本题 单元/册别 字段"
              f"（多值录入兜底，提示级、未计入问题）")
        for rel, miss_u, miss_b in locator_hits[:8]:
            parts = []
            if miss_b:
                parts.append("缺册别 " + "、".join(sorted(miss_b)))
            if miss_u:
                parts.append("缺单元 " + "、".join(sorted(miss_u)))
            print(f"  {rel}：{'；'.join(parts)}")
        if len(locator_hits) > 8:
            print(f"  …另有 {len(locator_hits) - 8} 题（--json 可看全量）")
    if pair_hits:
        print(f"\nℹ 多值配对提示：{len(pair_hits)} 题的「册别/单元/课」三项未对齐"
              f"（两处机器可判的硬伤：单元项数多于课、册别有重复项；提示级、未计入问题）")
        for rel, spare_u, dup_b in pair_hits[:8]:
            parts = []
            if dup_b:
                parts.append("；".join(sorted(dup_b)))
            if spare_u:
                parts.append("无课承接的单元 " + "、".join(sorted(spare_u)))
            print(f"  {rel}：{'；'.join(parts)}")
        if len(pair_hits) > 8:
            print(f"  …另有 {len(pair_hits) - 8} 题（--json 可看全量）")
    if area_hits:
        print(f"\nℹ 考区取值相似提示：{len(area_hits)} 对疑似同义异写/错写"
              f"（提示级、未计入问题；考区标注规范见 references/fields.md §考区标注规范）")
        for a, ca, b, cb, reason in area_hits[:10]:
            print(f"  {a}（{ca} 题）↔ {b}（{cb} 题）：{reason}")
        if len(area_hits) > 10:
            print(f"  …另有 {len(area_hits) - 10} 对（--json 可看全量）")
    if yaml_errors:
        print(f"\n⚠ frontmatter YAML 解析失败 {len(yaml_errors)} 个文件"
              f"（整块属性失效：该题不会被识别为题目，检索/统计/组卷均取不到；已跳过其字段校验）")
        for rel, brief in yaml_errors:
            print(f"  {rel}：{brief}")
        print("   常见成因：块标量 `|` / `>` 的内容未缩进、列表项缩进不齐、值中含未转义的 `: `"
              "（字段规范见 references/fields.md）")
    if problems:
        print(f"\n⚠ 问题 {len(problems)} 项：")
        for p in problems:
            print(f"  {p}")
    if problems or yaml_errors:
        sys.exit(1)
    print("\n✓ 无问题")


if __name__ == "__main__":
    main()
