"""管家的设置。

程序和文件的位置都写死在这里，config.json 改不了，环境变量也改不了：管家只会去这些地方读，只会启动这几个程序。
config.json 只能调节奏、开关和名单，而且只认下面 DEFAULTS 里有的键，类型不对或者多出来的键会被丢掉并报出来
（`butler.py list` 输出里的 config_errors）。"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

HOME = Path(__file__).resolve().parent          # 这个仓库所在的文件夹
ROOT = HOME.parent                              # 它的上一级，放着 kol-mail、kol-sheet 这些


def _user_folder(home: Path) -> Path:
    """C:\\Users\\<name>, the one above this file: found from where the file lies, however deep, not from any
    variable. Only a copy outside every user folder falls back to the one Windows names."""
    for folder in home.parents:
        if folder.parent.name.lower() == "users" and folder.parent.parent == Path(folder.anchor):
            return folder
    return Path.home()


USER = _user_folder(HOME)                       # C:\Users\<主人>
DATA = HOME / "data"
DIGEST_DIR_NAME = "日结"
BACKUP_ROOT = ROOT / "备份" / "管家"

# ---------------------------------------------------------------- the only programs it starts
SHEET_PYTHON = Path(r"C:\Program Files\Python313\python.exe")
KOL_PY = ROOT / "kol-sheet" / "kol.py"
NODE = USER / "AppData" / "Local" / "nodejs" / "node.exe"
POPO_JS = USER / "AppData" / "Local" / "nodejs" / "node_modules" / "@popo" / "cli" / "bin" / "popo.js"
SYSTEM32 = Path(r"C:\Windows\System32")
TASKKILL = SYSTEM32 / "taskkill.exe"
CLAUDE_PATTERNS = (
    USER / ".local" / "bin" / "claude.exe",
    USER / "AppData" / "Roaming" / "Claude" / "claude-code" / "*" / "*" / "claude.exe",
    USER / "AppData" / "Local" / "Packages" / "Claude_*" / "LocalCache" / "Roaming" / "Claude" / "claude-code" / "*" / "*"
    / "claude.exe",
)
# CodeMaker installs itself here (the company installer); PATH has no say, as for Claude Code
CODEMAKER_PATHS = (USER / ".codemaker" / "bin" / "codemaker.exe",)
BACKENDS = ("claude", "codemaker")
BACKEND_FILE_NAME = "backend.json"  # in DATA: which AI she picked the first time (butler.py setup)
SHEET_SOURCES = ("auto", "kol-sheet", "kol-mail")

# ---------------------------------------------------------------- the only files it reads
# KOL Mail's data folder: beside this one (run from its code), or where its installer puts it. The first that exists.
KOL_MAIL_DATAS = (ROOT / "kol-mail" / "data", USER / "AppData" / "Local" / "kol-mail" / "app" / "data")
KOL_MAIL_DATA = next((p for p in KOL_MAIL_DATAS if p.is_dir()), KOL_MAIL_DATAS[0])
PATHS = {
    "popo_state": ROOT / "kol-sheet" / "popo_sync_state.json",
    "chats_db": KOL_MAIL_DATA / "chats.sqlite3",
    "mail_cache_db": KOL_MAIL_DATA / "cache.sqlite3",
    "learning_db": KOL_MAIL_DATA / "learning.sqlite3",
    "mail_index": KOL_MAIL_DATA / "index",
    # a colleague's sheet as KOL Mail last read it (only the mapped columns), for a computer without kol-sheet
    "todo_sheet": KOL_MAIL_DATA / "todo_sheet.json",
    "playbook": ROOT / "KOL谈判手册.md",
    "contracts_dir": ROOT / "合同",
    "rules": HOME / "规矩.md",
}
# the PayoutHub settlement sheet (POPO doc, page "KOL结算"): the one online document it may read
GSHEET_DOC = "your-settlement-doc-id"
GSHEET_PAGE = "KOL结算"
YOUTUBE_HOST = "www.youtube.com"  # the one host it may fetch from

DEFAULTS = {
    # 用哪个 AI：claude（Claude Code）或 codemaker（CodeMaker）。留空就用第一次运行 butler.py setup 时选的
    "llm": {"backend": ""},
    # 总表从哪读：auto 是有 kol-sheet\kol.py 就用它（固定格式的总表），没有就用 KOL Mail 存的总表快照（同事自己的表）
    "sheet": {"source": "auto"},
    "models": {"review": "claude-sonnet-5-5", "prep": "claude-opus-5-5", "digest": "claude-sonnet-5-5"},
    # 用 CodeMaker 时的模型，写成 来源/模型（codemaker model-list 能看到有哪些）
    "codemaker_models": {"review": "netease-codemaker/claude-sonnet-5-5", "prep": "netease-codemaker/claude-opus-5-5",
                         "digest": "netease-codemaker/claude-sonnet-5-5"},
    # 开工、收工小结几点之后出（收工放在下班前，走之前能看到）
    "digest": {"morning": "10:05", "evening": "17:40"},
    # 一次只提一件；两次提醒之间至少隔这么久；一天最多提这么多次；“稍后”默认往后推多久
    "nudge": {"renag_minutes": 45, "max_per_day": 10, "snooze_minutes": 120, "sticky_after_nags": 3,
              # 每天摆出几件；同一件一天最多提几次；拿不准的一天问几件；对方欠的一天提几件
              "plan_size": 3, "per_item_per_day": 2, "asks_per_day": 2, "chase_per_day": 2,
              # 今天到期的不满几件时，提前几个工作日把快到期的补进来
              "lead_workdays": 1},
    # 每轮最多复查几位达人；给模型看多少条私信、多少条沟通记录；洽谈中的人多少天没动静就不看
    "review": {"per_run": 12, "parallel": 4, "chat_messages": 60, "log_rows": 40, "active_days": 14,
               "recheck_days": 3,
               # 同一个 MCN 或经纪人对接的几位达人连成一圈一起看，一次最多放进这么多位，其余的下一轮轮着看
               "cluster_max": 20},
    # 用 KOL Mail 总表快照时，“阶段”一列里哪些说法算谈成、哪些算结束（结束的人不再提醒），其余都算洽谈中
    "stage_words": {"dealt": ["已谈成", "谈成", "已合作", "合作中", "已签约", "签约"],
                    "ended": ["婉拒", "不合作", "已拒绝", "拒绝", "放弃", "已结束"]},
    # 自动备料：哪几类事、离截止几天内才备、每轮最多备几份
    "prep": {"per_run": 3, "within_days": 2,
             "auto_kinds": ["brief", "payee", "pay", "share", "contract", "review", "live", "receipt", "promise", "reply"]},
    # 这一类事没有明说截止日时，默认给几个工作日
    "sla_days": {"aff": 3, "attr": 0, "share": 1, "contract": 2, "brief": 1, "payee": 1, "review": 1, "live": 1,
                 "pay": 5, "receipt": 3, "trail": 2, "chase": 3, "promise": 1, "reply": 1, "manual": 0, "fields": 2,
                 "other": 2},
    # 各项目现成的 brief 链接（横幅图都在 brief 文末，不另发）
    "briefs": {},
    # 不需要在后台配分成的项目：永远不列“改分成”
    "no_share_projects": ["ProjectA", "ProjectB"],
    # 挂在上面那些项目名下、实际谈的可能是别的游戏：证据里点了这些名字的，分成这件事改成问主人
    "games": ["原神", "Genshin", "星铁", "崩坏：星穹铁道", "Honkai: Star Rail", "HSR", "绝区零", "Zenless", "ZZZ",
              "鸣潮", "Wuthering Waves", "GTA", "Marvel Rivals", "漫威争锋", "蓝色星原", "Azur Promilia",
              "Pokemon GO", "PGO", "AFK Journey", "Roblox", "Valorant", "Fortnite"],
    # 还在洽谈就先放着不看的项目
    "paused_projects": [],
    # 账本每天第一次被用到时整本抄一份。dir 留空就放在 data\backup；keep 是留最近多少天的
    "backup": {"dir": "", "keep": 30},
    # ---- 新的数据来源，默认全关，由主人自己打开
    # 读 KOL Mail 记下的、经它发出去的邮件正文
    "sources": {"sent_mail": False},
    # 查谈成的 YouTube 达人有没有带 YourShop 链接的新视频
    "watch": {"enabled": False, "every_hours": 6, "per_run": 10},
    # 读 结算表“KOL结算”页，付款类的事按表销账
    "gsheet": {"enabled": False, "every_minutes": 120, "days": 60},
    # 读白名单里的 POPO 会话，找 leader 和同事交代的事
    "popo_chats": {"enabled": False, "days": 3, "max_messages": 80, "sessions": []},
    # 每周例行事：[{"key": "weekly-report", "title": "交周报", "weekday": 1, "time": "17:00"}]，weekday 1 是周一
    "routines": [],
}

# maps whose keys are hers to choose (project name -> brief link)
OPEN_MAPS = {"briefs"}
# the numbers that set how much it does: a number outside its range is brought back inside and named in the errors
RANGES = {
    "nudge.renag_minutes": (10, 600), "nudge.max_per_day": (0, 30), "nudge.snooze_minutes": (5, 1440),
    "nudge.sticky_after_nags": (1, 20), "nudge.plan_size": (1, 10), "nudge.per_item_per_day": (1, 5),
    "nudge.asks_per_day": (0, 10), "nudge.chase_per_day": (0, 10), "nudge.lead_workdays": (0, 5),
    "review.per_run": (0, 30), "review.parallel": (1, 6), "review.chat_messages": (5, 200), "review.log_rows": (5, 200),
    "review.active_days": (1, 90), "review.recheck_days": (1, 30), "review.cluster_max": (1, 50), "prep.per_run": (0, 10), "prep.within_days": (0, 14),
    "backup.keep": (1, 365), "watch.every_hours": (1, 168), "watch.per_run": (0, 30),
    "gsheet.every_minutes": (30, 1440), "gsheet.days": (1, 365), "popo_chats.days": (1, 14),
    "popo_chats.max_messages": (1, 200), "routines[].weekday": (1, 7),
}
SLA_RANGE = (0, 60)
MODEL = re.compile(r"claude-[a-z0-9][a-z0-9.\-]{1,60}")
CM_MODEL = re.compile(r"[a-z0-9][a-z0-9.\-]{0,40}/[A-Za-z0-9][A-Za-z0-9._:\-]{0,80}")
# what each list holds: "str", or the keys (and their types) of each object in it
LIST_ITEMS = {
    "prep.auto_kinds": "str", "stage_words.dealt": "str", "stage_words.ended": "str", "no_share_projects": "str", "games": "str", "paused_projects": "str",
    "routines": {"key": str, "title": str, "weekday": int, "time": str},
    "popo_chats.sessions": {"id": str, "type": str, "name": str},
}


def _same_type(default, value) -> bool:
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, type(default))


def _clean(default, value, where: str, errors: list[str]):
    """value as far as it fits the defaults' shape; what does not fit is left out and named in errors."""
    if not _same_type(default, value):
        errors.append(f"{where} 应该是{type(default).__name__}，忽略了")
        return copy.deepcopy(default)
    if isinstance(default, dict):
        if where in OPEN_MAPS:
            out = {}
            for k, v in value.items():
                if isinstance(v, str):
                    out[k] = v
                else:
                    errors.append(f"{where}.{k} 应该是文字，忽略了")
            return out
        out = copy.deepcopy(default)
        for k, v in value.items():
            if k not in default:
                errors.append(f"不认识的设置 {where + '.' if where else ''}{k}，忽略了")
                continue
            out[k] = _clean(default[k], v, f"{where}.{k}" if where else k, errors)
            if where == "models" and not MODEL.fullmatch(out[k]):
                errors.append(f"models.{k} 不像模型名，用默认的")
                out[k] = default[k]
            if where == "codemaker_models" and not CM_MODEL.fullmatch(out[k]):
                errors.append(f"codemaker_models.{k} 要写成 来源/模型，用默认的")
                out[k] = default[k]
            if where == "llm" and k == "backend" and out[k] not in ("", *BACKENDS):
                errors.append(f"llm.backend 只能是 {' 或 '.join(BACKENDS)}，忽略了")
                out[k] = default[k]
            if where == "sheet" and k == "source" and out[k] not in SHEET_SOURCES:
                errors.append(f"sheet.source 只能是 {' 或 '.join(SHEET_SOURCES)}，按 auto 算")
                out[k] = default[k]
        return out
    if isinstance(default, list):
        spec, out = LIST_ITEMS.get(where, "str"), []
        for n, v in enumerate(value):
            if spec == "str":
                if isinstance(v, str):
                    out.append(v)
                else:
                    errors.append(f"{where}[{n}] 应该是文字，忽略了")
            elif isinstance(v, dict) and set(v) == set(spec) and all(_same_type(t(), v[k]) for k, t in spec.items()):
                item = dict(v)
                for k in item:
                    item[k] = _ranged(f"{where}[].{k}", item[k], errors)
                out.append(item)
            else:
                errors.append(f"{where}[{n}] 要正好有 {'、'.join(spec)} 这几项，忽略了")
        return out
    return _ranged(where, value, errors)


def _ranged(where: str, value, errors: list[str]):
    span = RANGES.get(where) or (SLA_RANGE if where.startswith("sla_days.") else None)
    if span is None or isinstance(value, bool) or not isinstance(value, int):
        return value
    lo, hi = span
    if not lo <= value <= hi:
        errors.append(f"{where} 只能在 {lo} 到 {hi} 之间，按 {min(max(value, lo), hi)} 算")
        return min(max(value, lo), hi)
    return value


def chosen_backend(path: Path | None = None) -> str:
    """What butler.py setup wrote down ("" when nothing, or nothing it knows). config.json's llm.backend, when set,
    goes before it."""
    try:
        value = json.loads(Path(path or DATA / BACKEND_FILE_NAME).read_text(encoding="utf-8")).get("backend")
    except Exception:  # noqa: BLE001  missing or unreadable: not chosen yet
        return ""
    return value if value in BACKENDS else ""


def colleague(cfg: dict) -> bool:
    """True when the sheet is a colleague's own, read from KOL Mail's copy (todo_sheet.json) instead of kol.py: no K
    ids, no 沟通记录, no attribution sheet, no bookings."""
    source = (cfg.get("sheet") or {}).get("source", "auto")
    return source == "kol-mail" or (source == "auto" and not KOL_PY.is_file())


def load(path: Path | None = None) -> dict:
    """The defaults with config.json's changes on top; the file locations are added from PATHS, never from the file.
    cfg["config_errors"] lists what in config.json was left out."""
    path = path or HOME / "config.json"
    errors: list[str] = []
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raw = {}
    except Exception as e:  # noqa: BLE001  whatever is wrong with it, the defaults still run (and it is said)
        raw, errors = {}, [f"config.json 读不了，全部用默认值：{type(e).__name__}"]
    if not isinstance(raw, dict):
        raw, errors = {}, ["config.json 顶层必须是一个对象，全部用默认值"]
    cfg = _clean(DEFAULTS, raw, "", errors)
    cfg["llm"]["from"] = "config" if cfg["llm"]["backend"] else ""
    if not cfg["llm"]["backend"] and path == HOME / "config.json":
        cfg["llm"]["backend"] = chosen_backend()
        cfg["llm"]["from"] = "setup" if cfg["llm"]["backend"] else ""
    cfg.update({k: str(v) for k, v in PATHS.items()})
    cfg["config_errors"] = errors
    return cfg
