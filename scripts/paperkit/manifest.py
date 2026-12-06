# -*- coding: utf-8 -*-
"""paperkit.manifest — 组卷清单加载、条目归一与题号定位。

从 export_student_paper.py 拆出（纯搬运，逻辑未改）。
"""
import json
from pathlib import Path

from qb_schema import split_frontmatter, stage_roots, strip_comments

from paperkit.paths import norm_no, vol_name_of

try:
    import yaml
except ImportError:
    yaml = None


def load_manifest(path: Path) -> dict:
    path = Path(path)
    if not path.exists():
        raise SystemExit(f"[失败] 清单文件不存在：{path}")
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix in (".yaml", ".yml"):
        if yaml is None:
            raise SystemExit("[失败] 读 YAML 清单需要 pyyaml（venv 已内置）")
        data = yaml.safe_load(text)
    elif suffix == ".json":
        data = json.loads(text)
    else:  # 纯文本：一行一个 id，`#` 起注释
        items = [l.strip() for l in text.splitlines()
                 if l.strip() and not l.strip().startswith("#")]
        data = {"卷名": path.stem, "题目": items}
    if data is None:
        raise SystemExit(f"[失败] 清单为空：{path}")
    if isinstance(data, list):                      # 兼容旧 selected.json
        data = {"卷名": path.stem, "题目": data}
    if not isinstance(data, dict):
        raise SystemExit(f"[失败] 清单顶层应为映射或数组，实为 {type(data).__name__}")
    return data


ZONE_KEYS = ("名称", "导语", "前缀", "显示小计")


def _as_item(x) -> dict:
    """单条题目归一为 dict（str → {'id': …}）。"""
    if isinstance(x, str):
        return {"id": x.strip()}
    if isinstance(x, dict):
        return dict(x)
    raise SystemExit(f"[失败] 清单条目格式不支持：{x!r}")


def _zone(name, idx, meta=None) -> dict:
    z = {"序号": idx, "名称": str(name or "").strip(),
         "导语": "", "前缀": "考向", "显示小计": False}
    for k in ZONE_KEYS:
        if meta and meta.get(k) not in (None, ""):
            z[k] = meta[k]
    return z


def norm_items(man: dict) -> list:
    """清单条目统一为 dict，并给每题挂上分区信息（`_zone`，无分区时为 None）。

    两种分区写法（等价，内部归一到 `_zone`）：
    - 顶层 `分区:` 列表——每区含 名称/导语/前缀/显示小计 + 题目；推荐写法。
    - 项内 `组:`——相邻同名归并为同一区（全卷须每项都写，缺项直接报错）。
    都没有 → 题型二分（现行行为，完全兼容）。
    """
    raw = man.get("题目") or man.get("questions") or []
    zones = man.get("分区") or man.get("考向")

    if isinstance(zones, list) and zones:
        out = []
        for zi, z in enumerate(zones, 1):
            if not isinstance(z, dict):
                raise SystemExit(f"[失败] 清单「分区」第 {zi} 项应为映射：{z!r}")
            meta = {k: z[k] for k in ZONE_KEYS if k in z}
            if not str(meta.get("名称") or "").strip():
                raise SystemExit(f"[失败] 清单「分区」第 {zi} 项缺「名称」")
            zinfo = _zone(meta["名称"], zi, meta)
            qs = z.get("题目") or z.get("questions") or []
            if not isinstance(qs, list):
                raise SystemExit(f"[失败] 分区「{meta['名称']}」的「题目」应为列表")
            if not qs:
                raise SystemExit(f"[失败] 分区「{meta['名称']}」下没有任何题目")
            for x in qs:
                it = _as_item(x)
                it.pop("组", None)
                it["_zone"] = zinfo
                out.append(it)
        if not out:
            raise SystemExit("[失败] 清单「分区」下没有任何题目")
        return out

    if not isinstance(raw, list):
        raise SystemExit("[失败] 清单的「题目」应为列表")
    out = [_as_item(x) for x in raw]
    znames = {}
    for it in out:
        g = str(it.pop("组", "") or "").strip()
        if g:
            znames.setdefault(g, len(znames) + 1)
            it["_zone"] = _zone(g, znames[g])
        else:
            it["_zone"] = None
    if znames and any(not it["_zone"] for it in out):
        raise SystemExit("[失败] 用项内「组:」写法时须每项都写组名（否则无法判定归属）；"
                         "或改用顶层「分区:」写法")
    return out


def resolve_items(items: list, index: dict, strict: bool = True) -> tuple:
    """逐条定位题目文件并读出元数据 → (记录列表, 缺失列表)。

    定位优先级：条目自带「文件」→ id 索引 → 「卷名-题号」拆分兜底。
    """
    ok, miss = [], []
    for i, it in enumerate(items, 1):
        path, why = None, ""
        f = it.get("文件") or it.get("file")
        if f and Path(f).exists():
            path = Path(f)
        else:
            qid = str(it.get("id") or "").strip()
            if not qid:
                miss.append((i, "(缺 id)", "条目既无「id」也无有效「文件」"))
                continue
            path = index.get(qid)
            if path is None and "-" in qid:          # 兜底：卷名-题号
                vol, no = qid.rsplit("-", 1)
                for root in stage_roots():
                    for cand in root.glob(f"{vol}/*/*.md"):
                        if norm_no(cand.stem) == norm_no(no):
                            path = cand
                            break
                    if path:
                        break
                why = "（按 卷名-题号 兜底命中）" if path else ""
        if path is None or not path.exists():
            miss.append((i, it.get("id") or it.get("文件"), "题库中未找到该 id"))
            continue
        fm, body, err = split_frontmatter(path.read_text(encoding="utf-8"))
        ok.append({
            "序号": i, "id": it.get("id") or fm.get("id"),
            "path": path, "vol": vol_name_of(path),
            "fm": fm, "body": strip_comments(body),
            "分值": it.get("分值", it.get("score", fm.get("分值"))),
            "来源括注": it.get("来源", ""), "角度": it.get("角度", ""),
            "选项序": it.get("选项序") or it.get("order"),
            "括号": it.get("括号"),
            "备注": it.get("备注", ""), "yaml_err": err, "定位提示": why,
            "分区": it.get("_zone"),                 # 分区编次（考向/板块）；题型二分时为 None
        })
    if miss and strict:
        print(f"[警告] {len(miss)} 条未定位：")
        for i, qid, why in miss:
            print(f"   第{i}条 {qid} —— {why}")
    return ok, miss
