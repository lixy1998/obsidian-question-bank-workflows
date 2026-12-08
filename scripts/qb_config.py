# -*- coding: utf-8 -*-
"""qb_config.py — 本机配置（vault 路径）的定位与读写。**配置不落在技能目录内**。

为什么外置（2026-12-08 定案）：
技能目录是只读资产。此前把 vault 路径写进 `<skill>/scripts/skill_config.json`，带来两个
必然冲突——① 运行期写入改变技能目录指纹，宿主判定「技能被修改」而阻止自动更新；
② 自动更新整目录覆盖时配置被抹掉，每次升级都要重新初始化。故配置一律写本机用户配置
目录（见 `config_dir()`），技能目录保持与仓库逐字节一致。

跨宿主中立：本技能会在 WorkBuddy / Codex CLI / Claude Code 等多个宿主下运行，故**不写**
`~/.workbuddy/`，而用系统级用户配置目录。该目录不在坚果云同步范围，正好符合「vault
路径各机不同、配置不应跨设备同步」的事实（三台机各自配置，互不覆盖）。

读取优先级（全链，见 `qb_schema.get_vault()`）：
`--vault` 参数 > `TNOTE_VAULT` 环境变量 > 本模块外置配置 > 技能内旧位置（兼容读）> 报错
"""
import json
import os
import sys
from pathlib import Path

# 配置目录名：取仓库 slug，与技能名解耦（技能显示名可改，目录名不必跟着改）
APP_NAME = "obsidian-question-bank-workflows"
CONFIG_NAME = "skill_config.json"

# 技能内旧位置（2026-12-08 前的落点）：只读兼容，本模块**永不写入**
LEGACY_CONFIG = Path(__file__).parent / CONFIG_NAME


# ==== 路径推导 ====

def config_dir() -> Path:
    """本机用户配置目录（按平台推导，不硬编码任何绝对路径）。"""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(base) / APP_NAME


def config_path() -> Path:
    """外置配置文件路径（唯一写入位置）。"""
    return config_dir() / CONFIG_NAME


# ==== 读写 ====

def _read(path: Path) -> dict:
    """容错读取：文件缺失 / 非法 JSON / 非对象 一律返回空 dict。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_config() -> dict:
    """读本机配置：外置优先；外置无有效内容时回退技能内旧位置（兼容期，静默）。"""
    return _read(config_path()) or _read(LEGACY_CONFIG)


def save_config(vault: str) -> Path:
    """写入外置配置（自动建目录）。返回写入路径。"""
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps({"vault": str(vault).rstrip("/\\")}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    return p


# ==== 状态查询（供 --show / --migrate）====

def source() -> str:
    """当前生效配置来源的可读描述。"""
    if _read(config_path()):
        return f"外置（推荐） {config_path()}"
    if _read(LEGACY_CONFIG):
        return f"旧位置·技能内（待迁移） {LEGACY_CONFIG}"
    return "未配置"


def legacy_in_use() -> bool:
    """是否仍依赖技能内旧位置（外置无有效配置而旧位置有）。"""
    return not _read(config_path()) and bool(_read(LEGACY_CONFIG))


def migrate_legacy() -> tuple:
    """把技能内旧配置搬到外置位置，**写入成功后**才删除旧文件。

    返回 `(状态, 说明)`，状态取值：
    - `migrated` 迁移完成，旧文件已删
    - `noop`     未发现旧配置，无需迁移
    - `conflict` 外置已有配置，不覆盖（交给用户决定）
    - `empty`    旧文件存在但无有效 vault
    """
    if _read(config_path()):
        return ("conflict", f"外置配置已存在，未覆盖：{config_path()}")
    if not LEGACY_CONFIG.exists():
        return ("noop", "未发现旧位置配置，无需迁移")
    cfg = _read(LEGACY_CONFIG)
    vault = cfg.get("vault")
    if not vault:
        return ("empty", f"旧位置文件无有效 vault 字段，可手工删除：{LEGACY_CONFIG}")
    p = save_config(vault)
    LEGACY_CONFIG.unlink()
    return ("migrated", f"{vault}\n          旧位置已删除：{LEGACY_CONFIG}\n          新位置：{p}")
