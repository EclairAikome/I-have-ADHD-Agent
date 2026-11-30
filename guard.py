"""管家对外能做的事都在这里过一道。

- 启动外部程序只有 run_readonly 一个入口（模型那一个在 llm.py），按白名单核对程序、子命令和每个参数。
- 写文件之前用 must_be_under 核对位置，只许写在 管家\\data、管家\\日结、备份\\管家 三处。
- 子进程只拿 child_env 给的那几个环境变量。

白名单以外的一律拒绝（Denied）。管家对外完全只读：总表只查不写，POPO 只读一张结算表和白名单里的会话。"""

from __future__ import annotations

import json
import os
import re
import secrets
import signal
import subprocess
import time
from pathlib import Path

import conf


class Denied(Exception):
    """Something the butler is not allowed to do."""


# ---------------------------------------------------------------- environment of the programs it starts

# CodeMaker's own switches, each turning one of its extras off (and the same under the opencode names it still reads)
CM_OFF = tuple(f"{p}_{s}" for p in ("CODEMAKER", "OPENCODE") for s in (
    "DISABLE_PROJECT_CONFIG", "DISABLE_CLAUDE_CODE", "DISABLE_CLAUDE_CODE_PROMPT", "DISABLE_CLAUDE_CODE_SKILLS",
    "DISABLE_EXTERNAL_SKILLS", "DISABLE_DEFAULT_PLUGINS", "DISABLE_FAST_CONTEXT", "DISABLE_AUTOUPDATE", "DISABLE_SHARE",
    "DISABLE_LSP_DOWNLOAD"))
CM_CONFIG = ("CODEMAKER_CONFIG", "OPENCODE_CONFIG")  # the agent file it writes for one call, in its own folders
# what the butler may set itself, besides PYTHONIOENCODING
OWN_ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY", "GIT_TERMINAL_PROMPT", "GCM_INTERACTIVE", *CM_OFF, *CM_CONFIG}


def _windows_env() -> dict:
    windows, local = conf.SYSTEM32.parent, conf.USER / "AppData" / "Local"
    return {"USERPROFILE": str(conf.USER), "APPDATA": str(conf.USER / "AppData" / "Roaming"), "LOCALAPPDATA": str(local),
            "TEMP": str(local / "Temp"), "TMP": str(local / "Temp"), "SystemRoot": str(windows),
            "SystemDrive": windows.drive or "C:", "ProgramData": r"C:\ProgramData",
            "ComSpec": str(conf.SYSTEM32 / "cmd.exe"), "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            "PATH": ";".join([str(conf.SYSTEM32), str(conf.NODE.parent)]), "PYTHONIOENCODING": "utf-8"}


# macOS gives each user a temp folder of its own under /var/folders; anything else in TMPDIR is not taken
MAC_TMP = re.compile(r"/(private/)?var/folders/[A-Za-z0-9_+-]{1,8}/[A-Za-z0-9_+-]{1,64}/T/?")


def _mac_env() -> dict:
    """A Mac: home (where Claude Code and CodeMaker keep their logins; the Keychain goes by the user), the system
    folders and node's folder on PATH (CodeMaker may be a node script), the user's own temp folder."""
    tmp = os.environ.get("TMPDIR", "")
    path = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    node = conf.NODE.parent.as_posix()
    if node not in path:
        path.append(node)
    return {"HOME": conf.USER.as_posix(), "USER": conf.USER.name, "LOGNAME": conf.USER.name, "SHELL": "/bin/zsh",
            "PATH": ":".join(path), "TMPDIR": tmp if MAC_TMP.fullmatch(tmp) else "/tmp", "LANG": "en_US.UTF-8",
            "PYTHONIOENCODING": "utf-8"}


def child_env(extra: dict | None = None) -> dict:
    """Only what a program needs to start and find its own login, every value from conf.py (where the user's folder
    is, where Windows is), none taken over from the environment the butler was started in: nothing that could point
    a program elsewhere (ANTHROPIC_*, CLAUDE_CODE_*, NODE_OPTIONS, PYTHON*, proxies, another ComSpec)."""
    env = _windows_env() if conf.WINDOWS else _mac_env()
    for k, v in (extra or {}).items():
        if k not in OWN_ENV:
            raise Denied(f"不许给子进程设 {k}")
        if k in CM_CONFIG and not str(v).endswith(".json"):
            raise Denied(f"{k} 只能指向管家自己写的 json")
        env[k] = str(must_be_under(v)) if k in CM_CONFIG else str(v)
    return env


# ---------------------------------------------------------------- the programs and what may be asked of them

KOL_ID = re.compile(r"K[0-9]{3,6}")  # what kol.py is asked about
# what the ledger files an item under: a K id, or on a colleague's computer a member (C) or an MCN itself (M)
KOL_KEY = re.compile(r"K[0-9]{3,6}|[CM][0-9a-f]{8}")
DIGITS = re.compile(r"[0-9]{1,13}")
KOL_VERBS = {"list", "get", "bookings"}           # kol.py: only the ones that read
KOL_STAGES = {"已谈成", "洽谈中"}
POPO_VERBS = {"message_search", "doc_execute_table"}
SHEET_TYPES = {"workbook.getFullData", "sheet.batchGetCells"}  # the two read-only kinds of doc_execute_table
SHEET_PAYLOAD = {"workbook.getFullData": {"sheetId": str},
                 "sheet.batchGetCells": {"sheetId": str, "row": int, "col": int, "rowCount": int, "colCount": int}}
SEARCH_KEYS = {"type", "page", "pageSize", "msgType", "sessionList", "timeStart", "timeEnd"}
SESSION_ID = re.compile(r"[A-Za-z0-9_@.\-]{1,80}")
DAY_MS = 86_400_000


def _kol_args(verb: str, args: list[str]) -> list[str]:
    if verb not in KOL_VERBS:
        raise Denied(f"kol.py 只许 list、get、bookings，不许 {verb}")
    rules = {"--stage": lambda v: v in KOL_STAGES,
             "--fields": lambda v: re.fullmatch(r"[A-Za-z0-9_/,\u4e00-\u9fff]{1,400}", v) is not None,
             "--id": lambda v: KOL_ID.fullmatch(v) is not None,
             "--logs": lambda v: DIGITS.fullmatch(v) is not None and int(v) <= 500}
    allowed = {"list": {"--stage", "--fields"}, "get": {"--id", "--logs"}, "bookings": set()}[verb]
    if len(args) % 2:
        raise Denied("kol.py 的参数要成对给")
    for flag, value in zip(args[::2], args[1::2]):
        if flag not in allowed or not rules[flag](value):
            raise Denied(f"kol.py {verb} 不接受 {flag} {value[:30]}")
    return args


def _settings() -> dict:
    """config.json as conf reads it: the switches and the chat whitelist are checked here again, whoever calls."""
    return conf.load(conf.HOME / "config.json")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _search_args(pairs: dict[str, str]) -> None:
    if set(pairs) - SEARCH_KEYS or "query" in pairs or not {"sessionList", "timeStart", "timeEnd"} <= set(pairs):
        raise Denied("message_search 只许带白名单会话和时间窗，不许全局搜、不许带关键词")
    for k in ("type", "page", "pageSize", "msgType", "timeStart", "timeEnd"):
        if k in pairs and not DIGITS.fullmatch(pairs[k]):
            raise Denied(f"{k} 要是数字")
    chats = _settings()["popo_chats"]
    if not chats["enabled"]:
        raise Denied("POPO 会话这个来源没开")
    try:
        sessions = json.loads(pairs["sessionList"])
    except ValueError:
        raise Denied("sessionList 不是 JSON") from None
    allowed = {s["id"] for s in chats["sessions"]}
    if not isinstance(sessions, list) or not sessions or \
            not all(isinstance(s, str) and SESSION_ID.fullmatch(s) and s in allowed for s in sessions):
        raise Denied("sessionList 里只许放 config.json 白名单里的会话")
    if (pairs.get("type", "1"), pairs.get("msgType", "0"), pairs.get("page", "0")) != ("1", "0", "0"):
        raise Denied("message_search 只许 type=1、msgType=0、第一页")
    start, end = int(pairs["timeStart"]), int(pairs["timeEnd"])
    now_ms = _now_ms()
    if not 0 < end - start <= (chats["days"] + 1) * DAY_MS or abs(now_ms - end) > 10 * 60 * 1000:
        raise Denied("时间窗不对，只许读到现在为止的最近几天")
    if int(pairs.get("pageSize", "20")) > max(1, chats["max_messages"]):
        raise Denied("一次读太多条了")


def _sheet_command(raw: str) -> Path:
    """The command of a doc_execute_table, checked to be one of the two read-only kinds with nothing else in it, and
    written to a file by this module itself (popo-cli takes it as @file:). Returns that file."""
    if not _settings()["gsheet"]["enabled"]:
        raise Denied("结算表这个来源没开")
    try:
        command = json.loads(raw)
    except ValueError:
        raise Denied("表格命令不是 JSON") from None
    if not isinstance(command, dict) or set(command) - {"type", "payload"} or command.get("type") not in SHEET_TYPES:
        raise Denied(f"表格命令只许 {'、'.join(sorted(SHEET_TYPES))}")
    payload, shape = command.get("payload") or {}, SHEET_PAYLOAD[command["type"]]
    if not isinstance(payload, dict) or set(payload) - set(shape) or \
            not all(isinstance(v, shape[k]) and not isinstance(v, bool) for k, v in payload.items()):
        raise Denied("表格命令带了不认识的参数")
    folder = must_be_under(conf.DATA / "tmp")
    folder.mkdir(parents=True, exist_ok=True)
    path = must_be_under(folder / f"cmd-{secrets.token_hex(6)}.json")
    path.write_text(json.dumps({"type": command["type"], "payload": payload}, ensure_ascii=False), encoding="utf-8")
    return path


def _popo_args(verb: str, args: list[str]) -> tuple[list[str], Path | None]:
    if verb not in POPO_VERBS:
        raise Denied(f"popo 只许 {'、'.join(sorted(POPO_VERBS))}，不许 {verb}")
    pairs = {}
    for a in args:
        key, sep, value = a.partition("=")
        if not sep or key in pairs:
            raise Denied(f"popo 参数不对：{a[:40]}")
        pairs[key] = value
    if verb == "message_search":
        _search_args(pairs)
        return args, None
    if set(pairs) != {"docId", "command"} or pairs["docId"] != conf.GSHEET_DOC:
        raise Denied("doc_execute_table 只许读那一张 结算表")
    path = _sheet_command(pairs["command"])
    return [f"docId={conf.GSHEET_DOC}", f"command=@file:{path}"], path


def argv_for(program: str, verb: str, args: list[str]) -> tuple[list[str], Path, Path | None]:
    """(argv, working folder, a command file to remove afterwards)."""
    args = [str(a) for a in args]
    if program == "kol":
        # -E: no PYTHON* variable has a say. Not -I or -s: kol.py's openpyxl lives in the user's site-packages
        return ([str(conf.SHEET_PYTHON), "-E", "-X", "utf8", str(conf.KOL_PY), verb, *_kol_args(verb, args)],
                conf.KOL_PY.parent, None)
    if program == "popo":
        checked, temp = _popo_args(verb, args)
        return [str(conf.NODE), str(conf.POPO_JS), "popo", verb, *checked], conf.DATA, temp
    raise Denied(f"管家不许启动 {program}")


def run_readonly(program: str, verb: str, args: list[str], timeout: int) -> tuple[int, bytes, bytes]:
    """The one way the butler starts another program (the model aside). Past the time limit the program is ended
    with everything it started (TimeoutError). Returns (exit code, stdout, stderr)."""
    argv, cwd, temp = argv_for(program, verb, list(args))
    extra = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                cwd=str(cwd), env=child_env(), **extra)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            raise TimeoutError(f"{program} {verb} {timeout} 秒没有返回，已结束它") from None
        return proc.returncode, out, err
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def kill_tree(proc: subprocess.Popen):
    if os.name == "nt":
        subprocess.run([str(conf.TASKKILL), "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30,
                       env=child_env())
    else:  # started in a session of its own (start_new_session): the whole group goes, children included
        try:
            os.killpg(proc.pid, getattr(signal, "SIGKILL", 9))
        except (ProcessLookupError, PermissionError, OSError):
            proc.kill()
    try:
        proc.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        pass


# ---------------------------------------------------------------- the two settings files the weekly look back may change

# the sections of 规矩.md that hold the butler's own bounds: no adopted proposal may change a word of them
RULES_LOCKED = ("背景", "边界", "备料时的边界")
RULES_HISTORY = "规矩历史"
RULES_MAX = 40_000


def _rules_sections(text: str) -> dict[str, str]:
    out, name, body = {}, "", []
    for line in text.splitlines(keepends=True):
        m = re.match(r"## (.+?)\s*$", line)
        if m:
            if name:
                out[name] = "".join(body)
            name, body = m[1], []
        elif name:
            body.append(line)
    if name:
        out[name] = "".join(body)
    return out


def write_rules(text: str, locked_too: bool = False) -> Path:
    """规矩.md replaced by text, the old one first kept whole in data\规矩历史. Only 规矩.md, only from an adopted
    proposal (or her own restore, locked_too=True): a change that touches the locked sections, drops a section or
    renames one is refused. Returns the copy of the old version."""
    target = (conf.HOME / "规矩.md").resolve()
    if Path(conf.PATHS["rules"]).resolve() != target:
        raise Denied("规矩.md 的位置不对")
    if not isinstance(text, str) or not text.strip() or len(text) > RULES_MAX:
        raise Denied("新的规矩是空的或者太长")
    old = target.read_text(encoding="utf-8")
    if not locked_too:
        before, after = _rules_sections(old), _rules_sections(text)
        if list(before) != list(after):
            raise Denied("新的规矩加了、删了或改了名字的节")
        if any(before[name] != after[name] for name in RULES_LOCKED if name in before):
            raise Denied("背景、边界、备料时的边界这三节不许改")
        if old.split("## ", 1)[0] != text.split("## ", 1)[0]:
            raise Denied("规矩.md 开头不许改")
    folder = must_be_under(conf.DATA / RULES_HISTORY)
    folder.mkdir(parents=True, exist_ok=True)
    saved = must_be_under(folder / f"规矩-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}.md")
    saved.write_text(old, encoding="utf-8")
    target.write_text(text, encoding="utf-8")
    return saved


def rules_versions() -> list[Path]:
    folder = conf.DATA / RULES_HISTORY
    return sorted(folder.glob("规矩-*.md")) if folder.is_dir() else []


def write_tuning(values: dict) -> Path:
    """data\\tuning.json: only the pacing keys conf.TUNABLE names, whole numbers within their ranges."""
    clean_values = {}
    for k, v in values.items():
        if k not in conf.TUNABLE or isinstance(v, bool) or not isinstance(v, int):
            raise Denied(f"tuning.json 不许写 {str(k)[:40]}")
        lo, hi = conf.RANGES[k]
        if not lo <= v <= hi:
            raise Denied(f"{k} 只能在 {lo} 到 {hi} 之间")
        clean_values[k] = v
    path = must_be_under(conf.DATA / conf.TUNING_FILE_NAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(clean_values, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


# ---------------------------------------------------------------- where it may write

def write_roots() -> list[Path]:
    return [conf.DATA, conf.HOME / conf.DIGEST_DIR_NAME, conf.BACKUP_ROOT]


def must_be_under(path, roots: list[Path] | None = None) -> Path:
    """path, resolved, if it lies inside one of the places the butler may write; Denied otherwise."""
    target = Path(path).resolve()
    for root in roots if roots is not None else write_roots():
        try:
            target.relative_to(Path(root).resolve())
            return target
        except ValueError:
            continue
    raise Denied(f"管家不许写 {target}")
