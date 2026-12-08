# -*- coding: utf-8 -*-
"""qb_profile.py — 题库口径配置层：库内配置覆盖 skill 内置默认。

分层（2026-12-05 起）：
- **skill 内置默认**（本文件 `DEFAULT_PROFILE` / `DEFAULT_REGIONS`）——随技能分发，缺失时兜底
- **库内配置**（`{vault}/0-Template-模板/题库配置/{profile,regions}.md`）——随库同步，权威覆盖
- **教材词表** `scripts/BOOK_INDEX.md` 不进本层：统编三科教材全国统一，随 skill 分发

合并规则：映射逐键深合并，**列表整体替换**（不做元素级合并——避免「少写一项就继承旧项」
这类只在库内改了一部分却以为全改了的问题）。

文件形态（.md 优先，.yaml 兼容）：
    ---
    type: qb-config
    kind: profile
    schema_version: 1
    seed_version: 1.48.0
    ---

    # 题库结构口径
    > 说明文字写在这里，脚本只读下方 yaml 块。

    ```yaml
    stages: [初中, 高中]
    # …全量配置…
    ```

错误处置三档（刻意区分，别混）：
- **文件缺失** → 静默回落内置（新库、首次使用必须可用）
- **语法/结构错误** → 回落 + stderr 告警一次，不中断（不能让 `--help` 因配置笔误挂掉）
- **`validate_strict()`** → 业务入口调用，不通过即列全部问题（退出码 4）

用法：
  python qb_profile.py --show             # 生效值来源（vault:xxx.md / builtin）
  python qb_profile.py --validate         # 严格校验库内配置
  python qb_profile.py --check            # 比对库内副本与内置 seed（三态）
  python qb_profile.py --sync             # 播种缺失的配置（不覆盖已有；--force 覆盖并备份）
  python qb_profile.py --dump-defaults    # 输出生效配置全量 JSON
"""
import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

SKILL_ROOT = Path(__file__).parent.parent
CONFIG_FILE = Path(__file__).parent / "skill_config.json"

# 配置目录候选（按序探测，文件级独立命中）
PROFILE_DIRS = ["0-Template-模板/题库配置", "3-Research-研究/_分析基线", "0-Template-模板"]
PROFILE_FILES = ("profile.md", "profile.yaml")
REGION_FILES = ("regions.md", "regions.yaml")

# 默认播种目录
SEED_DIR = "0-Template-模板/题库配置"
# 分析基线骨架：人填的内容文档，播种到库内 `_分析基线/`，按考区／考试改名后使用。
# 它不属于配置合并链（不被 profile()/regions() 读取），只为让工作流的引用不悬空。
BASELINE_DIR = "3-Research-研究/_分析基线"
BASELINE_TEMPLATES = ("分析基线-模板.md", "专题定义-模板.md")
SKILL_BASELINE_DIR = SKILL_ROOT / "templates" / "_分析基线"

_YAML_FENCE = re.compile(r"^```ya?ml\s*\n(.*?)^```", re.M | re.S)
_WARNED = set()


# ==== 内置默认（skill 侧兜底；库内配置按需覆盖）====

DEFAULT_PROFILE = {
    "schema_version": 1,
    "stages": ["初中", "高中"],
    "categories": {
        "初中": ["1中考真题", "2中考模拟题", "3阶段测试"],
        "高中": ["1高考真题", "2高考模拟题", "3阶段测试"],
    },
    "books": ["7上", "7下", "8上", "8下", "9上", "9下",
              "纲要上", "纲要下", "选必1", "选必2", "选必3", "选修1", "选修2"],
    "types": ["选择题", "材料解析题", "论述题", "综合探究题", "填空题"],
    "type_aliases": {"小论文": "论述题"},
    "difficulties": ["易", "中", "难"],
    "source_tags": ["真题", "教材改编", "中考改编", "原创题", "期末卷", "期中卷", "月考卷",
                    "练习卷", "周测卷", "单元卷", "专题卷", "模拟卷", "案例题"],
    "required_fields": ["id", "册别", "单元", "课", "题型", "难度",
                        "分值", "来源", "年份", "考区", "答案"],
    "directories": {
        "inbox": "Inbox-收集",
        "index": "1-MoC-索引",
        "evidence": "2-Evidence-依据",
        "report": "3-Research-研究",
        "template": "0-Template-模板",
        "case_root": "案例学习",
    },
    "patterns": {
        "stage_dir": r"^(初中|高中)-",
        "unit": r"^- ((?:第[0-9一二三四五六七八九十]+单元 .+)|(?:选修[0-9] .+)|(?:学史方法)|(?:活动课))$",
        "lesson": r"^ {2,}- ((?:第\d+课 .+?)|(?:专题\d+\.\d+ .+?)|(?:如何.+?))$",
        "activity": r"^ {0,2}- ((?:第[\d一二三四五六七八九十]+课 活动课 .+)|(?:活动课 .+))$",
        "method_unit": "学史方法",
        "activity_unit": "活动课",
    },
    "book_index_versions": {
        "7上": "2024版", "7下": "2024版",
        "8上": "2025版", "8下": "2025版",
        "9上": "2026版", "9下": "2026版",
    },
    "authority": {
        "categories": {"1中考真题": 0, "1高考真题": 0,
                       "2中考模拟题": 1, "2高考模拟题": 1, "3阶段测试": 2},
        "patterns": [
            [0, r"一模|二模|三模|四模|五模|联考|模拟"],
            [1, r"期末"],
            [2, r"期中|月考|单元|阶段"],
        ],
    },
    "difficulty": {
        "target": {"易": 0.70, "中": 0.20, "难": 0.10},
        "tolerance": 0.10,
        "baseline": {
            "choice": {"易": 0.37, "中": 0.63, "难": 0.00},
            "total": {"易": 0.15, "中": 0.75, "难": 0.10},
        },
        "baseline_gap": 0.15,
    },
}

# 考区与地名口径（scan_questions 的合法值集合、linkify_citations 的卷名解析词表共用一份）
DEFAULT_REGIONS = {
    "schema_version": 1,
    "areas": [
        "北京", "天津", "河北", "山西", "内蒙古", "辽宁", "吉林", "黑龙江",
        "上海", "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南",
        "湖北", "湖南", "广东", "广西", "海南", "重庆", "四川", "贵州",
        "云南", "西藏", "陕西", "甘肃", "青海", "宁夏", "新疆",
        "台湾", "香港", "澳门",
        "郑州", "开封", "洛阳", "平顶山", "安阳", "鹤壁", "新乡", "焦作",
        "濮阳", "许昌", "漯河", "三门峡", "南阳", "商丘", "信阳", "周口",
        "驻马店", "济源",
        "全国", "原创", "案例",
    ],
    "place_words": [
        "洛阳", "郑州", "南阳", "信阳", "开封", "安阳", "新乡", "许昌", "漯河",
        "三门峡", "商丘", "周口", "驻马店", "平顶山", "焦作", "濮阳", "鹤壁", "济源",
        "广东", "山东", "江西", "湖北", "河北", "湖南", "安徽", "山西", "陕西", "全国",
        "河南", "实验中学", "二七区", "经开区", "涧西区", "洛龙区", "西工区",
        "中原区", "金水区", "驿城区",
    ],
    "district_words": [
        "涧西区", "洛龙区", "西工区", "老城区", "瀍河区", "二七区", "经开区",
        "中原区", "金水区", "驿城区", "川汇区", "宛城区", "卧龙区", "实验中学",
    ],
}


# ==== vault / 读取 ====

def _config_vault():
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8")).get("vault")
    except (OSError, json.JSONDecodeError):
        return None


def get_vault_path():
    """题库库根目录（不抛错；未配置返回 None）。

    与 `qb_schema.get_vault()` 同源（环境变量 > 配置文件），但本模块被 qb_schema 导入，
    不能反向依赖它——故此处自带一份最小实现。业务脚本仍应使用 `qb_schema.get_vault()`
    / `qb_bootstrap.require_vault()` 取库路径以拿到中文引导。
    """
    v = os.environ.get("TNOTE_VAULT") or _config_vault()
    return Path(v) if v else None


def _warn(msg: str):
    if msg not in _WARNED:
        _WARNED.add(msg)
        print(msg, file=sys.stderr)


# ==== 无 pyyaml 兜底：YAML 子集解析与输出 ====
# 为什么要有（v1.53.1 起）：库内配置（profile.md / regions.md）是本技能「按学段适配」
# 的开关，但 pyyaml 缺失时旧实现**整份忽略库内配置**、只在 stderr 留一行告警就回落内置——
# 用户改了 stages/books 等于白改。本技能发布到技能市场后由不同学段用户安装，
# 指望他们先装依赖并不现实（系统 Python 常只带 python-docx）。
#
# 覆盖面：**播种模板产出的形态**（block 映射/序列、序列套序列、纯标量），另兼容常见的
# 整行/行尾注释、单双引号值、单行 flow 列表与映射。超出子集一律抛 ValueError，
# 由 _read_yaml 的调用方回落内置并告警——**绝不静默半解析**（半解析比不解析更危险：
# 用户会以为改动生效了，实际某几项被悄悄丢掉）。

MINI_NOTICE = ("[提示] 未装 pyyaml，改用内置简易 YAML 解析（覆盖播种模板形态；"
               "手写的复杂 YAML 请 pip install pyyaml）")


def _mini_strip_comment(line: str) -> str:
    """去整行/行尾注释：`#` 仅在行首或空白之后、且不在引号内才算注释。"""
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def _mini_split(s: str) -> list:
    """按顶层逗号切分（引号与括号内的逗号不切）——供单行 flow 列表/映射。"""
    parts, buf, depth, quote = [], [], 0, None
    for ch in s:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            continue
        if ch in "[{(":
            depth += 1
        elif ch in "]})":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf)
    if tail.strip() or parts:
        parts.append(tail)
    return [p.strip() for p in parts if p.strip()]


def _mini_scalar(s: str):
    """标量子集：引号串、flow 列表/映射、bool、null、int、float，其余原样作字符串。

    ⚠ 判定顺序有讲究：`2024版`、`^ {2,}- ((?:…`、`^(初中|高中)-` 这类值必须留在字符串，
    故只在**整串**匹配时才转数字/布尔；引号内的内容一律当字符串，不再二次解释。
    """
    s = s.strip()
    if not s:
        return None
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"":
        inner = s[1:-1]
        return inner.replace(s[0] * 2, s[0]) if s[0] == "'" else inner
    # flow 开括号未闭合 → 与 pyyaml 同口径视为语法错误（抛错由调用方回落，不猜）
    if s[0] in "[{" and s[-1] not in "]}":
        raise ValueError(f"括号不成对：{s}")
    if s[0] == "[" and s[-1] == "]":
        return [_mini_scalar(x) for x in _mini_split(s[1:-1])]
    if s[0] == "{" and s[-1] == "}":
        out = {}
        for part in _mini_split(s[1:-1]):
            k, _, v = part.partition(":")
            out[_mini_scalar(k)] = _mini_scalar(v)
        return out
    low = s.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"[-+]?\d+", s):
        return int(s)
    if re.fullmatch(r"[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?", s) and re.search(r"[.eE]", s):
        return float(s)
    return s


def _mini_rows(text: str) -> list:
    """文本 → [(缩进, 内容)]，并规范化两类常见写法（便于后续统一递归）：

    - `- - 0`（序列套序列）→ 拆成 `-` + 缩进 +2 的 `- 0`
    - `- 名称: 值`（序列项内联映射）→ 拆成 `-` + 缩进 +2 的 `名称: 值`
    """
    rows = []
    for raw in text.replace("\t", "    ").splitlines():
        line = _mini_strip_comment(raw).rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        content = line.strip()
        m = re.match(r"^- (\S.*)$", content)
        if m and (m.group(1).startswith("- ") or re.match(r"^[^\s:]+:\s", m.group(1))):
            rows.append((indent, "-"))
            rows.append((indent + 2, m.group(1)))
        else:
            rows.append((indent, content))
    return rows


def _mini_seq(rows, i, indent):
    out = []
    while i < len(rows):
        ind, content = rows[i]
        if ind < indent:
            break
        if ind > indent:
            raise ValueError(f"序列缩进异常：{content}")
        if not (content == "-" or content.startswith("- ")):
            break
        rest = content[2:].strip() if content.startswith("- ") else ""
        if not rest:
            if i + 1 < len(rows) and rows[i + 1][0] > ind:
                val, i = _mini_block(rows, i + 1, rows[i + 1][0])
                out.append(val)
            else:
                out.append(None)
                i += 1
            continue
        out.append(_mini_scalar(rest))
        i += 1
    return out, i


def _mini_map(rows, i, indent):
    out = {}
    while i < len(rows):
        ind, content = rows[i]
        if ind < indent:
            break
        if ind > indent:
            raise ValueError(f"映射缩进异常：{content}")
        if content == "-" or content.startswith("- "):
            break
        m = re.match(r"^(.+?):(?:\s+(.*))?$", content)
        if not m:
            raise ValueError(f"无法解析的行：{content}")
        key = m.group(1).strip()
        if len(key) >= 2 and key[0] == key[-1] and key[0] in "'\"":
            key = key[1:-1]
        val = (m.group(2) or "").strip()
        i += 1
        if val:
            out[key] = _mini_scalar(val)
            continue
        # 空值 → 子块：更深缩进，或**与键同缩进**的序列（YAML 允许，播种模板即此写法）
        if i < len(rows) and (rows[i][0] > ind
                              or (rows[i][0] == ind
                                  and (rows[i][1] == "-" or rows[i][1].startswith("- ")))):
            child, i = _mini_block(rows, i, rows[i][0])
            out[key] = child
        else:
            out[key] = None
    return out, i


def _mini_block(rows, i, indent):
    content = rows[i][1]
    if content == "-" or content.startswith("- "):
        return _mini_seq(rows, i, indent)
    return _mini_map(rows, i, indent)


def _mini_load(text: str) -> dict:
    """YAML 子集解析（pyyaml 缺失时兜底）。解析不完整即抛错，绝不返回半份配置。"""
    rows = _mini_rows(text)
    if not rows:
        return {}
    data, i = _mini_block(rows, 0, rows[0][0])
    if i != len(rows):
        raise ValueError(f"第 {i + 1} 行起无法归属任何键（{rows[i][1]}）")
    if not isinstance(data, dict):
        raise ValueError("顶层须为映射（key: value）")
    # 覆盖度自检：原文字面出现的**顶层**键（缩进 0），必须都进了结果——否则视为解析不完整
    literal = {m.group(1) for m in
               (re.match(r"^([A-Za-z_][\w]*):", c) for ind, c in rows if ind == 0) if m}
    lost = literal - set(data)
    if lost:
        raise ValueError(f"顶层键未被解析：{'、'.join(sorted(lost))}")
    return data


def _mini_scalar_out(v) -> str:
    """标量 → 文本（必要时加单引号，保证能被 pyyaml / 本解析器原样读回）。"""
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, list):
        return "[" + ", ".join(_mini_scalar_out(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{k}: {_mini_scalar_out(x)}" for k, x in v.items()) + "}"
    s = str(v)
    need_quote = (s == "" or s[0] in "-?[{#&*!|>'\"%@`" or ": " in s or s.endswith(":")
                  or s.lower() in ("true", "false", "null", "yes", "no", "on", "off")
                  or re.fullmatch(r"[-+]?\d+(?:\.\d+)?", s))
    if need_quote:
        return "'" + s.replace("'", "''") + "'"
    return s


def _mini_dump(data, indent: int = 0) -> str:
    """dict/list → block YAML（供无 pyyaml 时 `--sync` 播种）。"""
    pad = " " * indent
    lines = []
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                # 序列与键同缩进（与播种模板/ pyyaml 输出一致），映射再缩 2 格
                lines.append(_mini_dump(v, indent + (0 if isinstance(v, list) else 2)))
            else:
                lines.append(f"{pad}{k}: {_mini_scalar_out(v)}")
    elif isinstance(data, list):
        for v in data:
            if isinstance(v, (dict, list)) and v:
                sub = _mini_dump(v, indent + 2).splitlines()
                lines.append(f"{pad}- {sub[0].lstrip()}")
                lines.extend(sub[1:])
            else:
                lines.append(f"{pad}- {_mini_scalar_out(v)}")
    return "\n".join(lines)


def _yaml_load(text: str):
    """优先 pyyaml；缺失时用内置子集解析器（并提示一次）。"""
    try:
        import yaml
    except ImportError:
        _warn(MINI_NOTICE)
        return _mini_load(text)
    return yaml.safe_load(text)


def _read_yaml(path: Path):
    """读取 .md（取首个 ```yaml 块）或 .yaml（整体）。无可用内容返回 None。"""
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".md", ".markdown"):
        m = _YAML_FENCE.search(text)
        if not m:
            _warn(f"[配置] {path} 未找到 ```yaml 代码块，按内置默认处理")
            return None
        text = m.group(1)
    data = _yaml_load(text)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("顶层须为映射（key: value）")
    return data


def _find(vault: Path, names) -> Path:
    for d in PROFILE_DIRS:
        for name in names:
            f = vault / d / name
            if f.is_file():
                return f
    return None


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v              # 列表整体替换
    return out


_CACHE = None


def reload():
    """清缓存（测试或多库切换时用）。"""
    global _CACHE
    _CACHE = None
    _WARNED.clear()


def _load_all() -> dict:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    vault = get_vault_path()
    p_over, r_over, p_src, r_src = {}, {}, None, None
    if vault and vault.is_dir():
        f = _find(vault, PROFILE_FILES)
        if f:
            try:
                p_over, p_src = _read_yaml(f) or {}, f
            except Exception as e:                      # 语法/结构错误 → 告警 + 回落
                _warn(f"[配置] {f} 解析失败（{e}），结构口径按内置默认")
        f = _find(vault, REGION_FILES)
        if f:
            try:
                r_over, r_src = _read_yaml(f) or {}, f
            except Exception as e:
                _warn(f"[配置] {f} 解析失败（{e}），考区口径按内置默认")
    _CACHE = {
        "profile": _merge(DEFAULT_PROFILE, p_over),
        "regions": _merge(DEFAULT_REGIONS, r_over),
        "sources": {"profile": p_src, "regions": r_src},
    }
    return _CACHE


def profile() -> dict:
    """生效的结构口径（库内覆盖内置）。"""
    return _load_all()["profile"]


def regions() -> dict:
    """生效的考区与地名口径。"""
    return _load_all()["regions"]


def sources() -> dict:
    """各配置来源（Path 或 None=builtin）。"""
    return _load_all()["sources"]


# ==== 严格校验 ====

def validate(data_profile: dict = None, data_regions: dict = None) -> list:
    """严格校验（返回问题列表；空列表=通过）。不抛异常，便于一次性列全。"""
    p = data_profile if data_profile is not None else profile()
    r = data_regions if data_regions is not None else regions()
    errs = []

    def need_list(key, path, allow_empty=False):
        v = path.get(key)
        if not isinstance(v, list):
            errs.append(f"{key} 须为列表（当前 {type(v).__name__}）")
        elif not v and not allow_empty:
            errs.append(f"{key} 不得为空列表")

    need_list("stages", p)
    need_list("books", p)
    need_list("types", p)
    need_list("difficulties", p)
    need_list("source_tags", p)
    need_list("required_fields", p)
    need_list("areas", r)
    need_list("place_words", r)

    stages, cats = p.get("stages") or [], p.get("categories") or {}
    if isinstance(cats, dict):
        for s in stages:
            if s not in cats:
                errs.append(f"categories 缺少学段「{s}」")
            elif not isinstance(cats[s], list) or not cats[s]:
                errs.append(f"categories.{s} 不得为空")
        for c in cats.values():
            if isinstance(c, list):
                for item in c:
                    if not isinstance(item, str) or not item.strip():
                        errs.append("categories 内项目须为非空字符串")
    else:
        errs.append("categories 须为映射（学段 → 类别列表）")

    books = p.get("books") or []
    for k in (p.get("book_index_versions") or {}):
        if books and k not in books:
            errs.append(f"book_index_versions 的册别「{k}」不在 books 内")

    pat = p.get("patterns") or {}
    for key in ("stage_dir", "unit", "lesson", "activity"):
        if key in pat:
            try:
                re.compile(pat[key])
            except re.error as e:
                errs.append(f"patterns.{key} 正则无法编译：{e}")

    d = p.get("difficulty") or {}
    target = d.get("target") or {}
    if target:
        total = sum(float(v) for v in target.values())
        if abs(total - 1.0) > 0.01:
            errs.append(f"difficulty.target 三档之和应为 1（当前 {total:.2f}）")

    ac = (p.get("authority") or {}).get("categories") or {}
    all_cats = [c for cs in (p.get("categories") or {}).values() for c in cs]
    for c in all_cats:
        if ac and c not in ac:
            errs.append(f"authority.categories 缺少类别「{c}」")

    dirs = p.get("directories") or {}
    for key in ("inbox", "index", "evidence", "report", "template", "case_root"):
        if not dirs.get(key):
            errs.append(f"directories.{key} 不得为空")
    return errs


# ==== 播种与比对 ====

def skill_version() -> str:
    try:
        head = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")[:800]
        m = re.search(r"^version:\s*(\S+)", head, re.M)
        return m.group(1) if m else ""
    except OSError:
        return ""


def _dump_yaml(data: dict) -> str:
    try:
        import yaml
    except ImportError:
        _warn(MINI_NOTICE)
        return _mini_dump(data) + "\n"
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False,
                          default_flow_style=False, width=100)


def render_markdown(kind: str, data: dict) -> str:
    """生成库内配置 .md（frontmatter + 说明 + yaml 块）。"""
    title = "题库结构口径" if kind == "profile" else "题库考区与地名口径"
    note = ("本文件由 skill 播种，**库内为权威**：改动即时生效，skill 升级不会覆盖它。\n"
            "> 下方 yaml 块是脚本唯一读取的部分，说明文字可自由增删。\n"
            "> 重新播种：`python scripts/qb_profile.py --sync`（不覆盖已有，`--force` 才覆盖）。")
    body = _dump_yaml(data).rstrip()
    return (f"---\ntype: qb-config\nkind: {kind}\nschema_version: {data.get('schema_version', 1)}\n"
            f"seed_version: {skill_version()}\n---\n\n# {title}\n\n{note}\n\n```yaml\n{body}\n```\n")


def _backup(dst: Path) -> Path:
    """覆盖前把原文件备份到系统临时目录（不落库、不落 scripts/）。"""
    bak = Path(tempfile.gettempdir()) / "qb-config-bak" / dst.name
    bak.parent.mkdir(parents=True, exist_ok=True)
    bak.write_text(dst.read_text(encoding="utf-8"), encoding="utf-8")
    return bak


def seed(vault: Path, force=False) -> list:
    """把内置默认与分析基线骨架写成库内文件。返回 [(路径, 动作), ...]。

    播种四件：
    - `0-Template-模板/题库配置/{profile,regions}.md`——**机器读的结构口径**
    - `3-Research-研究/_分析基线/{分析基线-模板,专题定义-模板}.md`——**人填的内容骨架**，
      按考区／考试改名后填写（`分析基线-洛阳.md` 等）。骨架本身不是权威数据，
      只为避免「工作流指向一个不存在的文件」。
    """
    items = []
    for kind, name, data in (("profile", PROFILE_FILES[0], DEFAULT_PROFILE),
                             ("regions", REGION_FILES[0], DEFAULT_REGIONS)):
        items.append((vault / SEED_DIR / name, render_markdown(kind, data)))
    for name in BASELINE_TEMPLATES:
        src = SKILL_BASELINE_DIR / name
        if not src.is_file():
            _warn(f"[配置] 未找到基线骨架 {src}，跳过播种")
            continue
        items.append((vault / BASELINE_DIR / name, src.read_text(encoding="utf-8")))

    out = []
    for dst, text in items:
        if dst.exists() and not force:
            out.append((dst, "已存在，跳过"))
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            out.append((_backup(dst), "原文件已备份"))
        dst.write_text(text, encoding="utf-8")
        out.append((dst, "已写入"))
    return out


def check(vault: Path) -> list:
    """比对库内副本与内置 seed：返回 [(kind, 状态, 说明)]。"""
    rows = []
    for kind, names, base in (("profile", PROFILE_FILES, DEFAULT_PROFILE),
                              ("regions", REGION_FILES, DEFAULT_REGIONS)):
        f = _find(vault, names)
        if not f:
            rows.append((kind, "未播种", f"库内无 {names[0]}，当前全部使用内置默认"))
            continue
        try:
            data = _read_yaml(f) or {}
        except Exception as e:
            rows.append((kind, "解析失败", str(e)))
            continue
        text = f.read_text(encoding="utf-8")
        m = re.search(r"^seed_version:\s*(\S+)", text, re.M)
        seed_ver = m.group(1) if m else "?"
        cur = skill_version()
        if seed_ver != cur:
            rows.append((kind, "seed 已更新", f"库内基于 {seed_ver}，当前 skill {cur}"))
        elif set(data) != set(base):
            diff = sorted(set(data) ^ set(base))
            rows.append((kind, "键集合有差异", "、".join(diff)))
        else:
            rows.append((kind, "一致", str(f)))
    return rows


# ==== CLI ====

def main():
    ap = argparse.ArgumentParser(description="题库口径配置层（库内覆盖内置）")
    ap.add_argument("--show", action="store_true", help="显示生效值与来源")
    ap.add_argument("--validate", action="store_true", help="严格校验库内配置")
    ap.add_argument("--check", action="store_true", help="比对库内副本与内置 seed")
    ap.add_argument("--sync", action="store_true", help="播种缺失的配置（不覆盖已有）")
    ap.add_argument("--force", action="store_true", help="配合 --sync：覆盖已有（先备份）")
    ap.add_argument("--dump-defaults", action="store_true", help="输出生效配置全量 JSON")
    args = ap.parse_args()

    vault = get_vault_path()

    if args.show:
        _load_all()
        src = sources()
        print(f"vault: {vault or '（未配置）'}")
        for kind in ("profile", "regions"):
            print(f"  {kind:<8} ← {src[kind] or 'builtin（内置默认）'}")
        return

    if args.dump_defaults:
        print(json.dumps({"profile": profile(), "regions": regions()},
                         ensure_ascii=False, indent=2))
        return

    if args.validate:
        errs = validate()
        if errs:
            for e in errs:
                print(f"✗ {e}")
            sys.exit(4)
        print("✓ 配置校验通过")
        return

    if args.check:
        if not vault or not vault.is_dir():
            print("未配置 vault，无法比对（当前全部使用内置默认）")
            sys.exit(2)
        for kind, state, note in check(vault):
            print(f"{kind:<8} {state:<10} {note}")
        return

    if args.sync:
        if not vault or not vault.is_dir():
            print("未配置 vault（先用 scripts/setup.py --vault <路径>）", file=sys.stderr)
            sys.exit(2)
        for path, act in seed(vault, force=args.force):
            print(f"[配置] {act}：{path}")
        return

    ap.print_help()


if __name__ == "__main__":
    main()
