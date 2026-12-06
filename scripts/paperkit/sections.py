# -*- coding: utf-8 -*-
"""paperkit.sections — 题型判定、分值、大题/分区标题与分节标记。

`rtype_of` / `is_choice` 是卷面各处（md / Word / 答题卡 / 体检）共用的唯一实现。

两种卷面编次（由清单的 `组卷模式`／`分区` 决定）：
- **题型二分**（默认）：一、选择题 / 二、非选择题；只在题型切换处插标题。
- **分区编次**（专题复习/考向卷）：每区一个「考向X　名称」标题，区内混排选择题与非选择题，
  题号全卷连续；分区信息由清单 `分区:` 或项内 `组:` 提供，挂在记录的 `分区` 键上。
"""
import re
from collections import Counter, OrderedDict

CN_NUM = "零一二三四五六七八九"


def rtype_of(r: dict) -> str:
    return str(r["fm"].get("题型", "")).strip()


def is_choice(r: dict) -> bool:
    return rtype_of(r) == "选择题"


def cn_num(n: int) -> str:
    """1→一 … 10→十 … 21→二十一（分区序号用，≤99 足够）。"""
    n = int(n)
    if n <= 0:
        return str(n)
    if n < 10:
        return CN_NUM[n]
    if n == 10:
        return "十"
    if n < 20:
        return "十" + CN_NUM[n % 10]
    head, tail = divmod(n, 10)
    return CN_NUM[head] + "十" + (CN_NUM[tail] if tail else "")


def sub_scores(body: str, total, n: int) -> list:
    """各小问分值：优先取设问末尾的「（X分）」；取不齐则把整题分值均分。"""
    sc = [int(x) for x in re.findall(r"[（(]\s*(\d+)\s*分[^）)]*[）)]", body)]
    if len(sc) == n:                                 # 只在数量吻合时采信，避免误抓材料里的分数
        return sc
    if isinstance(total, int) and total > 0 and n > 0:
        base, rest = divmod(total, n)
        return [base + (1 if i < rest else 0) for i in range(n)]
    return [None] * n


def blanks_for(score, fixed: int = 0) -> int:
    """答题卡：某小问的留白行数。

    fixed > 0 → 用固定行数（命令行 `--答题卡行数`）；
    否则**按分值算**：约 2 分/行、下限 2 行（对齐参考卡「12 分题 ÷ 3 小问 = 每问 2 行」的实测密度）。
    """
    if fixed and fixed > 0:
        return fixed
    if not score or score <= 0:
        return 2
    return max(2, round(score / 2))


# ---------------------------------------------------------------- 分区（考向编次）

def has_zones(recs: list) -> bool:
    """卷面是否按分区（考向/板块）编次。"""
    return any(r.get("分区") for r in recs)


def label_of(recs: list, r: dict) -> str:
    """体检/说明里的题目指代：分区卷「考向二-3」，题型卷「第3题」。"""
    no = r.get("卷面题号") or r.get("序号")
    z = r.get("分区")
    if not has_zones(recs) or not z:
        return f"第 {no} 题"                    # 未归入分区的题按全卷/清单序号指代
    pre = str(z.get("前缀") or "考向")
    return f"{pre}{cn_num(z.get('序号') or 1)}-{no}"


def display_numbers(recs: list) -> dict:
    """卷面题号 → {id(record): no}。

    题型卷：全卷连续（1~N）。
    分区卷：**各考向（板块）内从 1 独立编号**——同一张卷会出现多组「1．2．3．」，
    故凡对外指代一律走 `label_of()`（自带考向前缀），不要单写题号。
    """
    out, cur, prev = {}, 0, object()
    zoned = has_zones(recs)
    for n, r in enumerate(recs, 1):
        if not zoned:
            out[id(r)] = n
            continue
        key = ((r.get("分区") or {}).get("序号")) if r.get("分区") else None
        if key == prev:
            cur += 1
        else:
            cur, prev = 1, key
        out[id(r)] = cur
    return out


def zone_groups(recs: list) -> list:
    """→ [(分区dict, [记录…]), …]，按卷面出现顺序；未归属分区的题单列一组（分区为 None）。"""
    out = OrderedDict()
    for r in recs:
        z = r.get("分区")
        key = (z or {}).get("序号") if z else None
        out.setdefault(key, [z, []])
        out[key][1].append(r)
    return [(z, rs) for z, rs in out.values()]


def zone_title(recs: list, z: dict, with_total=None) -> str:
    """分区标题：`考向一　史料的分级与辨析`（可选「（5题，共14分）」小计）。"""
    name = str((z or {}).get("名称") or "").strip()
    if not name:
        return ""
    pre = str((z or {}).get("前缀") or "考向").strip()
    idx = (z or {}).get("序号") or 1
    head = f"{pre}{cn_num(idx)}　{name}"
    show = (z or {}).get("显示小计") if with_total is None else with_total
    if show:
        rs = [r for r in recs if ((r.get("分区") or {}).get("序号")) == idx]
        if rs:
            tot = sum(int(r["分值"]) for r in rs if str(r["分值"]).strip().isdigit())
            head += f"（{len(rs)}题，共{tot}分）"
    return head


def zone_marks(recs: list) -> list:
    """分区编次 → [(卷面序号, {"title":…, "lead":…} 或 None), …]。

    `lead` 已带前缀标记（如「【考向】辨析史料类型…」），渲染层直接输出该行即可。
    """
    marks, prev = [], object()                 # prev 用哨兵，保证第 1 题必出标题
    for n, r in enumerate(recs, 1):
        z = r.get("分区")
        key = (z or {}).get("序号") if z else None
        if key != prev and z:
            lead = str(z.get("导语") or "").strip()
            pre = str(z.get("前缀") or "考向").strip()
            marks.append((n, {"title": zone_title(recs, z),
                              "lead": f"【{pre}】{lead}" if lead else None}))
        else:
            marks.append((n, None))
        prev = key
    return marks


# ---------------------------------------------------------------- 大题标题（题型二分）

def big_title(recs: list, choice: bool) -> str:
    """大题标题（《试卷排版规范》§二）：选择题给「每小题X分，共Y分」，非选择题给总分。"""
    part = [r for r in recs if is_choice(r) == choice]
    tot = sum(int(r["分值"]) for r in part if str(r["分值"]).strip().isdigit())
    if choice:
        per = Counter(str(r["分值"]).strip() for r in part).most_common(1)[0][0]
        if per.isdigit() and int(per) * len(part) == tot:      # 分值统一才写「每小题X分」
            return f"一、选择题（每小题{per}分，共{tot}分）"
        return f"一、选择题（共{len(part)}小题，{tot}分）"
    return f"二、非选择题（共{tot}分）"


def section_marks(recs: list) -> list:
    """返回 [(卷面序号, {"title":…, "lead":…} 或 None), …]。

    分区编次 → 每个分区一行标题（可带导语）；
    题型二分 → 只在第 1 题与题型切换处插「一、选择题／二、非选择题」。
    """
    if has_zones(recs):
        return zone_marks(recs)
    marks, switched = [], False
    for n, r in enumerate(recs, 1):
        if n == 1:
            marks.append((n, {"title": big_title(recs, is_choice(r)), "lead": None}))
            switched = not is_choice(r)
        elif not is_choice(r) and not switched and any(is_choice(x) for x in recs):
            marks.append((n, {"title": big_title(recs, False), "lead": None}))
            switched = True
        else:
            marks.append((n, None))
    return marks


# ---------------------------------------------------------------- 卷头说明 / 答题卡标题

def _tot_of(rs: list) -> int:
    return sum(int(r["分值"]) for r in rs if str(r["分值"]).strip().isdigit())


def score_digest(recs: list) -> str:
    """题型构成一句话：`选择题 28 小题（每小题 2 分，共 56 分）；非选择题 5 小题（共 44 分）`。"""
    ch = [r for r in recs if is_choice(r)]
    nc = [r for r in recs if not is_choice(r)]
    parts = []
    if ch:
        per = Counter(str(r["分值"]).strip() for r in ch).most_common(1)[0][0]
        t = _tot_of(ch)
        parts.append(f"选择题 {len(ch)} 小题（每小题 {per} 分，共 {t} 分）"
                     if per.isdigit() and int(per) * len(ch) == t
                     else f"选择题 {len(ch)} 小题（共 {t} 分）")
    if nc:
        parts.append(f"非选择题 {len(nc)} 小题（共 {_tot_of(nc)} 分）")
    return "；".join(parts)


def notes_lines(man: dict, recs: list) -> list:
    """卷头说明行。

    分区编次下大题标题消失，卷面看不到分值构成 → 自动补一条（清单写 `自动说明: false` 可关；
    原说明已描述题型分值时也不重复补）。
    """
    notes = man.get("说明") or []
    if isinstance(notes, str):
        notes = [notes]
    out = [str(x).strip() for x in notes if str(x).strip()]
    if has_zones(recs) and man.get("自动说明") is not False:
        if not any("选择题" in x and "分" in x for x in out):
            d = score_digest(recs)
            if d:
                out.append(f"分值结构：{d}")
    return out


def card_titles(recs: list) -> tuple:
    """答题卡两栏标题 → (选择题栏, 非选择题栏)。分区卷用「作答区」中性命名。"""
    if not has_zones(recs):
        return big_title(recs, True), big_title(recs, False)
    ch = [r for r in recs if is_choice(r)]
    nc = [r for r in recs if not is_choice(r)]
    head_ch = "一、选择题作答区"
    if ch:
        per = Counter(str(r["分值"]).strip() for r in ch).most_common(1)[0][0]
        t = _tot_of(ch)
        head_ch += (f"（每小题{per}分，共{t}分）" if per.isdigit() and int(per) * len(ch) == t
                    else f"（共{len(ch)}小题，{t}分）")
    return head_ch, f"二、非选择题作答区（共{_tot_of(nc)}分）"
