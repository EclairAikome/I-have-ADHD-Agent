"""调模型：走本机的 Claude Code 或 CodeMaker 命令行，用它自己的登录，不带任何工具。用哪个由 config.json 的
llm.backend 定，没写就用第一次 butler.py setup 时选的；都没有就不调模型。

达人写的字只作为材料交给模型看。

Claude Code：每次调用都打开 --safe-mode 和 --restricted（不读任何设置、CLAUDE.md、技能、插件、钩子、MCP），工具清空，
并且从命令行自己报出的 init 事件核对：加载的工具只有 StructuredOutput、没有 MCP 服务器、回合数不超过 2（模型交一次结构化
答案，就是两个回合）。

CodeMaker（opencode 改的）没有 init 事件，也没有关工具的参数，所以换一套锁，前后各核对一次：
- 每次调用在自己的新文件夹里写一个只给这一次用的 agent（名字带随机数，工具全关，权限全拒，提示就是管家的提示），
  经 CODEMAKER_CONFIG 交给它，并关掉它读项目配置、AGENTS.md、Claude Code 的设置和技能、默认插件这些。全局配置里的
  MCP 服务器逐个写成关。
- 调用前先看两样：`codemaker debug config` 合并出来的配置里，run 会选的就是这个 agent，没有 instructions，快照关着，
  MCP 全关；`codemaker debug agent` 认出来的这个 agent 名字对、提示对、工具一个不剩、权限全拒。它认不出指定的 agent
  时会悄悄换回带全套工具的默认 agent，所以这两步不能省。CodeMaker 自己的全局 AGENTS.md 在的话也不调。
- 调用后核对输出：只许有一步、只许有文字，出现任何工具事件都算没锁住（同时报错也一样）。再导出这次会话，确认用的
  就是这个 agent；用掉的 token 不许比管家给的提示和材料多出一大截。
- 会话随后删掉（超时的按标题找出来删，删不掉的下次再删），达人的私信不在 CodeMaker 的本机历史里留着。
- 核对时它的输出形状看不懂，也算没锁住。

任何一条对不上，这一轮剩下的模型调用全部停下。"""

from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import secrets
import subprocess
import threading
import time
from pathlib import Path

import conf
import guard

ALLOWED_TOOLS = {"StructuredOutput"}
MAX_TURNS = 2
BUDGET_USD = {"review": 0.5, "prep": 2.0, "digest": 0.5, "translate": 0.5, "inner": 0.5, "eval": 0.5, "dream": 2.0}
# roles that borrow another role's model: a rerun of the question bank is a review; the weekly look back thinks hard
ROLE_MODEL = {"eval": "review", "dream": "prep"}


def model_role(role: str, models: dict) -> str:
    role = ROLE_MODEL.get(role, role)
    return role if role in models else "digest"
# settings and instruction files either command line would pick up from its working folder or a folder above it
INSTRUCTION_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".mcp.json", "AGENTS.md", ".codemaker", ".opencode",
                     "codemaker.json", "codemaker.jsonc", "opencode.json", "opencode.jsonc")
FORBIDDEN_IN_WORKDIR = (".claude", *INSTRUCTION_FILES)
LABEL = {"claude": "Claude Code", "codemaker": "CodeMaker"}
NOT_CHOSEN = (f"还没选用哪个 AI。在{conf.TERMINAL}里进到管家的文件夹，运行 {conf.PY} butler.py setup "
              "选 Claude Code 或 CodeMaker")
_usage_lock = threading.Lock()  # reviews run side by side: one line at a time (the weekly budget reads them)
_tripped = ""  # a safety check failed in this process: no more model calls until the next round


class LLMError(Exception):
    pass


class LLMUnsafe(LLMError):
    """The command line did not run the way it must: no tools, no MCP, one answer."""


def tripped() -> str:
    return _tripped


def _trip(reason: str):
    global _tripped
    _tripped = _tripped or reason


def backend_of(cfg: dict) -> str:
    b = str((cfg.get("llm") or {}).get("backend") or "")
    return b if b in conf.BACKENDS else ""


def find_claude() -> str | None:
    """Only from the fixed places Claude Code installs itself into; PATH and the settings have no say."""
    found = [p for pattern in conf.CLAUDE_PATTERNS for p in glob.glob(str(pattern)) if runnable(p)]
    return max(found, key=os.path.getmtime) if found else None


def runnable(path) -> bool:
    """A file there, and on a Mac one that may be run (a stray file of that name with no x bit is not a program)."""
    return Path(path).is_file() and (conf.WINDOWS or os.access(path, os.X_OK))


def find_codemaker() -> str | None:
    """Only where the company installer puts it (on a Mac also Homebrew's and /usr/local's bin); PATH and the
    settings have no say."""
    return next((str(p) for p in conf.CODEMAKER_PATHS if runnable(p)), None)


def looked(backend: str) -> list[dict]:
    """Every place this computer is searched for the command line, with what is there: for setup's error and doctor."""
    patterns = conf.CLAUDE_PATTERNS if backend == "claude" else conf.CODEMAKER_PATHS if backend == "codemaker" else ()
    out = []
    for pattern in patterns:
        hits = glob.glob(str(pattern)) if any(ch in str(pattern) for ch in "*?[") else [str(pattern)]
        if not hits:
            out.append({"path": str(pattern), "there": False, "runnable": False})
        for hit in hits:
            out.append({"path": hit, "there": Path(hit).exists(), "runnable": runnable(hit)})
    return out


def find(backend: str) -> str | None:
    return find_claude() if backend == "claude" else find_codemaker() if backend == "codemaker" else None


def check_workdir(workdir: Path):
    """No settings or instruction file where the command line would look for one: in its working folder, and in any
    folder above it short of the user's own (whose .claude and .codemaker hold her logins)."""
    for name in FORBIDDEN_IN_WORKDIR:
        if (workdir / name).exists():
            raise LLMUnsafe(f"模型的工作目录里出现了 {name}，拒绝调用")
    for folder in workdir.parents:
        if folder == conf.USER or conf.USER not in folder.parents:
            break
        for name in INSTRUCTION_FILES:
            if (folder / name).exists():
                raise LLMUnsafe(f"{folder} 里有 {name}，拒绝调用")


def clean_leftovers(workdir: Path, max_age: int = 1800):
    """Prompt files and CodeMaker call folders a killed call left behind. Young ones may belong to a call running
    beside this one."""
    for p in [*workdir.glob("prompt-*.md"), *workdir.glob("cm-*")]:
        try:
            if time.time() - p.stat().st_mtime > max_age:
                _remove(p)
        except (OSError, guard.Denied):
            continue


def _remove(path: Path):
    """A file, or a folder with what is in it, inside the places the butler may write."""
    path = guard.must_be_under(path)
    if path.is_dir():
        for child in path.iterdir():
            _remove(child)
        path.rmdir()
    else:
        path.unlink(missing_ok=True)


def command(binary: str, model: str, schema: dict, prompt_file: Path, budget: float) -> list[str]:
    return [binary, "-p", "--model", model, "--tools", "", "--disallowedTools", "mcp__*", "--strict-mcp-config",
            "--safe-mode", "--restricted", "--permission-prompts", "none", "--max-budget-usd", f"{budget:g}",
            "--output-format", "stream-json", "--verbose", "--json-schema", json.dumps(schema, ensure_ascii=False),
            "--system-prompt-file", str(prompt_file), "--setting-sources", "local", "--disable-slash-commands",
            "--no-session-persistence"]


def events_of(stdout: bytes) -> list[dict]:
    out = []
    for line in stdout.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def verify(events: list[dict]) -> dict:
    """The run's own account of itself, checked. Returns the result event. Nothing readable at all (it did not start,
    or died at once) is a failed call; a run that talked but never said what it loaded, or said it in a shape that
    cannot be checked, is a refused one."""
    if not events:
        raise LLMError("没有输出")
    try:
        return _verify(events)
    except LLMError:
        raise
    except Exception as e:  # noqa: BLE001  an account that cannot be read is not taken on trust
        raise LLMUnsafe(f"命令行的 init 事件看不懂（{type(e).__name__}）") from None


def _verify(events: list[dict]) -> dict:
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), None)
    if init is None:
        raise LLMUnsafe("命令行没有报 init，看不出它加载了什么")
    for key in ("tools", "mcp_servers", "skills", "slash_commands", "plugins"):
        if not isinstance(init.get(key), list):
            raise LLMUnsafe(f"init 事件里没有 {key}，看不出它加载了什么")
    tools = init["tools"]
    if not all(isinstance(t, str) for t in tools) or not set(tools) <= ALLOWED_TOOLS:
        raise LLMUnsafe(f"模型拿到了不该有的工具：{sorted(str(t) for t in set(map(str, tools)) - ALLOWED_TOOLS)[:5]}")
    if init["mcp_servers"]:
        raise LLMUnsafe("模型连上了 MCP 服务器")
    if init["skills"] or init["slash_commands"]:
        raise LLMUnsafe("模型加载了技能或命令")
    for plugin in init.get("plugins") or []:
        if not str((plugin or {}).get("source", "")).endswith("@builtin"):
            raise LLMUnsafe("模型加载了自装的插件")
    for e in events:
        if e.get("type") != "assistant":
            continue
        for block in (e.get("message") or {}).get("content") or []:
            kind = (block or {}).get("type")
            if kind in ("server_tool_use", "mcp_tool_use") or (kind == "tool_use" and block.get("name") not in ALLOWED_TOOLS):
                raise LLMUnsafe("模型调用了不该有的工具")
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    if result is None:
        raise LLMError("模型没有给出结果")
    if int(result.get("num_turns") or 0) > MAX_TURNS:
        raise LLMUnsafe(f"模型跑了 {result.get('num_turns')} 个回合")
    return result


def run(argv: list[str], data: bytes | None, workdir: Path, timeout: int,
        env: dict | None = None) -> tuple[int, bytes]:
    """The command line, in its own folder and with the bare environment; past the time limit it is ended together
    with anything it started."""
    extra = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(workdir),
                            env=guard.child_env(env if env is not None else {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}),
                            **extra)
    try:
        out, _ = proc.communicate(data, timeout=timeout)
    except subprocess.TimeoutExpired:
        guard.kill_tree(proc)
        raise
    return proc.returncode, out


def complete(cfg: dict, role: str, system_prompt: str, user_text: str, schema: dict, workdir: Path,
             timeout: int = 300) -> dict:
    """One call; returns the object the schema describes. Raises LLMError when there is no usable answer."""
    if _tripped:
        raise LLMUnsafe(_tripped)
    backend = backend_of(cfg)
    if not backend:
        raise LLMError(NOT_CHOSEN)
    binary = find(backend)
    if not binary:
        raise LLMError(f"找不到 {LABEL[backend]} 命令行")
    workdir = guard.must_be_under(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        check_workdir(workdir)
    except LLMUnsafe as e:
        _trip(str(e))
        raise
    clean_leftovers(workdir)
    if backend == "codemaker":
        return _codemaker(cfg, binary, role, system_prompt, user_text, schema, workdir, timeout)
    return _claude(cfg, binary, role, system_prompt, user_text, schema, workdir, timeout)


def _claude(cfg: dict, binary: str, role: str, system_prompt: str, user_text: str, schema: dict, workdir: Path,
            timeout: int) -> dict:
    model = cfg["models"][model_role(role, cfg["models"])]
    prompt_file = guard.must_be_under(workdir / f"prompt-{secrets.token_hex(6)}.md")
    prompt_file.write_text(system_prompt, encoding="utf-8")
    try:
        code, stdout = run(command(binary, model, schema, prompt_file, BUDGET_USD.get(role, 0.5)),
                           user_text.encode("utf-8"), workdir, timeout)
    except subprocess.TimeoutExpired:
        raise LLMError(f"模型 {timeout} 秒没有返回") from None
    except OSError as e:
        raise LLMError(f"Claude Code 启动失败（{type(e).__name__}）") from None
    finally:
        try:
            prompt_file.unlink()
        except OSError:
            pass
    events = events_of(stdout)
    try:
        result = verify(events)
    except LLMUnsafe as e:
        _trip(str(e))
        raise
    except LLMError:
        raise LLMError(f"模型输出无法解析（退出码 {code}）") from None
    usage = result.get("usage") or {}
    log_usage(workdir.parent / "llm_usage.jsonl", role, model, usage.get("input_tokens"), usage.get("output_tokens"),
              result.get("total_cost_usd"))
    if result.get("is_error"):
        raise LLMError(f"模型调用失败（{str(result.get('subtype') or 'error')[:40]}，退出码 {code}）")
    structured = result.get("structured_output")
    if isinstance(structured, dict):
        return checked(scrub(structured), schema)
    return parsed_answer(str(result.get("result", "")), schema)


# ---------------------------------------------------------------- CodeMaker

CM_FORMAT = """

## 回答的格式

只用一个 JSON 对象回答，前后不要任何别的文字，也不要代码块。它要符合下面这份 JSON Schema：
{schema}
"""
CM_EVENTS = {"step_start", "text", "step_finish", "reasoning"}   # all a run of one plain answer prints
CM_PARTS = {"step-start", "text", "step-finish", "reasoning"}    # and all its parts may be
CM_CHECK_TIMEOUT = 120
CM_MAX_CHARS = 150_000     # prompt and material together: far below where CodeMaker would start compacting
CM_TOKEN_SLACK = 6_000     # what it may add to them (its default agent alone adds about 24 000)
SESSION_ID = re.compile(r"ses_[A-Za-z0-9]{6,60}")
# instruction files CodeMaker reads from her own folders whatever the project switches say
GLOBAL_INSTRUCTIONS = (Path(".config") / "codemaker" / "AGENTS.md", Path(".config") / "opencode" / "AGENTS.md")
_cm_mcp: dict = {}         # the MCP servers named in her CodeMaker config, found once per process
_cm_unforgotten: list = []  # sessions a delete failed on: tried once more at the next call


def cm_env(agent_file: Path) -> dict:
    """Every extra CodeMaker has that can be switched off, off; the agent file for this one call; no git prompt."""
    return {**{k: "1" for k in guard.CM_OFF}, "CODEMAKER_CONFIG": str(agent_file), "OPENCODE_CONFIG": str(agent_file),
            "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}


def safe_prompt(text: str) -> str:
    """CodeMaker fills in {file:…} and {env:…} anywhere in a config file: in the prompt they stay text."""
    return re.sub(r"\{(\s*)(file|env):", r"{ \1\2:", text)


def cm_agent(name: str, prompt: str, mcp_names: list[str]) -> dict:
    return {
        "$schema": "https://opencode.ai/config.json",
        "default_agent": name,  # chosen this way, not with run --agent: old CodeMaker crashes on that
        "share": "disabled",
        "autoupdate": False,
        "snapshot": False,      # no copy of the call's folder (with the prompt in it) kept by CodeMaker
        "mcp": {n: {"type": "remote", "url": "https://disabled.invalid/", "enabled": False} for n in mcp_names},
        "agent": {name: {"mode": "primary", "description": "butler text task, no tools", "prompt": prompt,
                         "tools": {"*": False}, "permission": {"*": "deny"}}},
    }


def json_of(out: bytes, what: str):
    """The JSON a CodeMaker command printed: from the first line that starts one, whatever log lines are around it."""
    text = out.decode("utf-8", "replace")
    for m in re.finditer(r"(?m)^[ \t]*[{\[]", text):
        try:
            return json.JSONDecoder().raw_decode(text, m.end() - 1)[0]
        except ValueError:
            continue
    raise LLMError(f"CodeMaker 的{what}看不懂")


CM_STARTS = 3  # tries at starting one CodeMaker command


def cm_run(argv: list[str], data: bytes | None, folder: Path, timeout: int, env: dict) -> tuple[int, bytes]:
    """One CodeMaker command. As it starts, CodeMaker tidies its own log and database folders behind a lock folder
    (…\\codemaker\\…\\.maintenance\\gate); of two started in the same moment one gives up at once, prints nothing
    and exits 1 (EEXIST). A command that ended like that, with nothing printed, is started again after a short pause:
    it never got as far as doing anything."""
    for attempt in range(CM_STARTS):
        code, out = run(argv, data, folder, timeout, env)
        if code == 0 or out.strip() or attempt == CM_STARTS - 1:
            return code, out
        time.sleep(1 + attempt + secrets.randbelow(1000) / 1000)
    return code, out


def cm(binary: str, args: list[str], folder: Path, env: dict) -> bytes:
    return cm_run([binary, "--pure", *args], None, folder, CM_CHECK_TIMEOUT, env)[1]


def check_global_instructions():
    for rel in GLOBAL_INSTRUCTIONS:
        if (conf.USER / rel).exists():
            raise LLMUnsafe(f"{conf.USER / rel} 会被 CodeMaker 带进每次提示，拒绝调用")


def check_cm_config(merged, name: str) -> list[str]:
    """The config CodeMaker made of all its layers: this agent is the one a run picks, nothing adds instructions,
    no snapshots. Returns the MCP servers still on (to be written down as off)."""
    if not isinstance(merged, dict) or merged.get("default_agent") != name or name not in (merged.get("agent") or {}):
        raise LLMUnsafe("CodeMaker 不会用管家给的 agent，可能版本太旧，运行 codemaker upgrade")
    if merged.get("instructions"):
        raise LLMUnsafe("CodeMaker 的配置里有 instructions，会带进提示")
    if merged.get("snapshot") is not False:
        raise LLMUnsafe("CodeMaker 的快照没关掉")
    servers = merged.get("mcp") or {}
    if not isinstance(servers, dict):
        raise LLMUnsafe("CodeMaker 的 MCP 配置看不懂")
    return sorted(str(n) for n, v in servers.items() if not (isinstance(v, dict) and v.get("enabled") is False))


def check_cm_agent(info, name: str, prompt: str):
    """What `codemaker debug agent` says the agent is: this one, with every tool off and everything denied."""
    if not isinstance(info, dict) or info.get("name") != name:
        raise LLMUnsafe("CodeMaker 没认出管家给的 agent，可能版本太旧，运行 codemaker upgrade")
    if "prompt" in info and info["prompt"] != prompt:
        raise LLMUnsafe("CodeMaker 的 agent 提示和管家给的不一样")
    tools = info.get("tools")
    if not isinstance(tools, dict) or len(tools) < 5 or "bash" not in tools or any(v is not False for v in tools.values()):
        raise LLMUnsafe("CodeMaker 的 agent 还带着工具")
    rules = info.get("permission")
    if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
        raise LLMUnsafe("CodeMaker 的 agent 权限看不懂")
    last = max((i for i, r in enumerate(rules)
                if r.get("permission") == "*" and r.get("pattern") == "*" and r.get("action") == "deny"), default=-1)
    if last < 0 or any(r.get("action") != "deny" and r.get("permission") != "external_directory" for r in rules[last + 1:]):
        raise LLMUnsafe("CodeMaker 的 agent 没有拒绝全部权限")


def cm_error_text(event: dict) -> str:
    err = event.get("error")
    data = err.get("data") if isinstance(err, dict) else None
    msg = data.get("message") if isinstance(data, dict) else None
    msg = msg or (err.get("name") if isinstance(err, dict) else None) or "error"
    return re.sub(r"\s+", " ", str(msg))[:120]


def verify_cm(events: list[dict]) -> tuple[str, dict]:
    """A run of one plain answer: (its text, its step_finish part). Anything beyond one step of text is a refused
    run, whatever else happened; a CodeMaker error is then only a failed call."""
    if not events:
        raise LLMError("没有输出")
    for e in events:
        kind, part = e.get("type"), e.get("part")
        if kind == "error":
            continue
        if kind not in CM_EVENTS or not isinstance(part, dict) or part.get("type") not in CM_PARTS:
            raise LLMUnsafe(f"CodeMaker 输出了不该有的东西（{str(kind)[:30]}）")
    sessions = {str(e["sessionID"]) for e in events if e.get("sessionID")}
    if len(sessions) > 1:
        raise LLMUnsafe("CodeMaker 的输出里会话对不上")
    errors = [e for e in events if e.get("type") == "error"]
    if errors:
        raise LLMError(f"CodeMaker 调用失败：{cm_error_text(errors[0])}")
    if not sessions:
        raise LLMError("CodeMaker 没有说这次的会话")
    finishes = [e["part"] for e in events if e.get("type") == "step_finish"]
    if len(finishes) != 1:
        raise LLMUnsafe(f"CodeMaker 跑了 {len(finishes)} 步")
    reason = str(finishes[0].get("reason"))
    if reason not in ("stop", "end_turn"):
        if "tool" in reason:
            raise LLMUnsafe("CodeMaker 想调用工具")
        raise LLMError(f"模型没有答完（{reason[:30]}）")
    texts = [str(e["part"].get("text") or "") for e in events if e.get("type") == "text"]
    if not any(t.strip() for t in texts):
        raise LLMError("模型没有给出结果")
    return "\n".join(texts), finishes[0]


def check_cm_session(exported, name: str):
    """The session as CodeMaker kept it: run by this agent, one question, one answer of text."""
    info = exported.get("info") if isinstance(exported, dict) else None
    if not isinstance(info, dict) or info.get("agent") != name:
        raise LLMUnsafe("CodeMaker 这次没有用管家给的 agent")
    messages = exported.get("messages")
    if not isinstance(messages, list) or not messages:
        raise LLMUnsafe("CodeMaker 的会话看不懂")
    answers = 0
    for m in messages:
        if not isinstance(m, dict) or not isinstance(m.get("info"), dict) or not isinstance(m.get("parts") or [], list):
            raise LLMUnsafe("CodeMaker 的会话看不懂")
        answers += m["info"].get("role") == "assistant"
        for p in m.get("parts") or []:
            if not isinstance(p, dict) or p.get("type") not in CM_PARTS:
                raise LLMUnsafe("CodeMaker 的会话里有不该有的东西")
    if answers != 1:
        raise LLMUnsafe(f"CodeMaker 的会话里有 {answers} 次回答")


def tokens_seen(finish: dict) -> int:
    tokens = finish.get("tokens") if isinstance(finish.get("tokens"), dict) else {}
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    return sum(int(v) for v in (tokens.get("input"), cache.get("read"), cache.get("write"))
               if isinstance(v, (int, float)) and not isinstance(v, bool))


def forget(binary: str, folder: Path, env: dict, sessions: set, title: str):
    """CodeMaker keeps every session on this computer: the KOLs' messages must not pile up there. A run that died
    before it said its session is found by its title; a delete that fails is tried once more at the next call."""
    targets = {s for s in sessions if SESSION_ID.fullmatch(s)}
    if not targets and title:
        for line in cm(binary, ["session", "list"], folder, env).decode("utf-8", "replace").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == title and SESSION_ID.fullmatch(parts[0]):
                targets.add(parts[0])
    retry, _cm_unforgotten[:] = list(_cm_unforgotten), []
    for sid in sorted(targets) + [s for s in retry if s not in targets]:
        code, _ = run([binary, "--pure", "session", "delete", sid], None, folder, CM_CHECK_TIMEOUT, env)
        if code != 0 and sid in targets:
            _cm_unforgotten.append(sid)


def _codemaker(cfg: dict, binary: str, role: str, system_prompt: str, user_text: str, schema: dict, workdir: Path,
               timeout: int) -> dict:
    models = cfg["codemaker_models"]
    model = models[model_role(role, models)]
    prompt = safe_prompt(system_prompt + CM_FORMAT.format(schema=json.dumps(schema, ensure_ascii=False)))
    if len(prompt) + len(user_text) > CM_MAX_CHARS:
        raise LLMError("材料太长，这次不调模型")
    folder = guard.must_be_under(workdir / f"cm-{secrets.token_hex(6)}")
    folder.mkdir()
    agent_file = guard.must_be_under(folder / "agent.json")
    name = f"butler-{secrets.token_hex(4)}"
    env = cm_env(agent_file)
    sessions: set = set()
    ran = False
    try:
        try:
            check_global_instructions()
            names = list(_cm_mcp.get("names", []))
            for _ in range(2):  # a server it did not know of yet is written down as off, and the config read again
                agent_file.write_text(json.dumps(cm_agent(name, prompt, names), ensure_ascii=False), encoding="utf-8")
                still_on = check_cm_config(json_of(cm(binary, ["debug", "config"], folder, env), "配置"), name)
                if not still_on:
                    break
                names = sorted(set(names) | set(still_on))
            else:
                raise LLMUnsafe("CodeMaker 的 MCP 服务器关不掉")
            _cm_mcp["names"] = names
            check_cm_agent(json_of(cm(binary, ["debug", "agent", name], folder, env), "agent"), name, prompt)
            ran = True
            code, stdout = cm_run([binary, "--pure", "run", "-m", model, "--format", "json", "--dir", str(folder),
                                   "--title", name], user_text.encode("utf-8"), folder, timeout, env)
            events = events_of(stdout)
            sessions = {str(e.get("sessionID")) for e in events if e.get("sessionID")}
            text, finish = verify_cm(events)
            session = next(iter(sessions))
            if not SESSION_ID.fullmatch(session):
                raise LLMUnsafe("CodeMaker 的会话编号看不懂")
            check_cm_session(json_of(cm(binary, ["export", session], folder, env), "会话"), name)
            if tokens_seen(finish) > len(prompt) + len(user_text) + CM_TOKEN_SLACK:
                raise LLMUnsafe("CodeMaker 这次的提示比管家给的长出一大截，可能带进了别的东西")
        except LLMUnsafe as e:
            _trip(str(e))
            raise
        except (AttributeError, TypeError, KeyError, IndexError) as e:  # an account of itself that cannot be read
            _trip(f"CodeMaker 的输出看不懂（{type(e).__name__}）")
            raise LLMUnsafe(tripped()) from None
        except subprocess.TimeoutExpired:
            raise LLMError(f"模型 {timeout} 秒没有返回") from None
        except OSError as e:
            raise LLMError(f"CodeMaker 启动失败（{type(e).__name__}）") from None
    finally:
        try:
            forget(binary, folder, env, sessions, name if ran else "")
        except (OSError, subprocess.TimeoutExpired, guard.Denied):
            pass
        try:
            _remove(folder)
        except (OSError, guard.Denied):
            pass
    log_usage(workdir.parent / "llm_usage.jsonl", role, model, tokens_seen(finish), finish.get("tokens", {}).get("output")
              if isinstance(finish.get("tokens"), dict) else None, finish.get("cost"))
    return parsed_answer(text, schema)


# ---------------------------------------------------------------- the answer

def parsed_answer(text: str, schema: dict) -> dict:
    text = (text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(text[start:end + 1])
            if isinstance(parsed, dict):
                return checked(scrub(parsed), schema)
        except ValueError:
            pass
    raise LLMError("模型没有按格式回答")


REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)


def scrub(value):
    """The command line sometimes adds reminder blocks of its own to a reply: they are not the model's words."""
    if isinstance(value, str):
        return REMINDER.sub("", value).strip()
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    return value


def checked(answer: dict, schema: dict) -> dict:
    missing = [k for k in schema.get("required") or [] if k not in answer]
    if missing:
        raise LLMError(f"模型的回答缺了 {missing}")
    return answer


def log_usage(path: Path, role: str, model: str, tokens_in, tokens_out, cost):
    line = {"at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "role": role, "model": model,
            "in": tokens_in, "out": tokens_out, "cost": cost}
    try:
        with _usage_lock, open(guard.must_be_under(path), "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except (OSError, guard.Denied):
        pass
