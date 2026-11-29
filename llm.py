"""调模型：走本机的 Claude Code 命令行，用它自己的登录，不带任何工具。

达人写的字只作为材料交给模型看。每次调用都打开 --safe-mode 和 --restricted（不读任何设置、CLAUDE.md、技能、插件、
钩子、MCP），工具清空，并且从命令行自己报出的 init 事件核对：加载的工具只有 StructuredOutput、没有 MCP 服务器、
回合数不超过 2（模型交一次结构化答案，就是两个回合）。任何一条对不上，这一轮剩下的模型调用全部停下。"""

from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

import conf
import guard

ALLOWED_TOOLS = {"StructuredOutput"}
MAX_TURNS = 2
BUDGET_USD = {"review": 0.5, "prep": 2.0, "digest": 0.5, "translate": 0.5, "inner": 0.5}
FORBIDDEN_IN_WORKDIR = (".claude", "CLAUDE.md", "CLAUDE.local.md", ".mcp.json")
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


def find_claude() -> str | None:
    """Only from the fixed places Claude Code installs itself into; PATH and the settings have no say."""
    found = [p for pattern in conf.CLAUDE_PATTERNS for p in glob.glob(str(pattern)) if Path(p).is_file()]
    return max(found, key=os.path.getmtime) if found else None


INSTRUCTION_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".mcp.json")


def check_workdir(workdir: Path):
    """No settings or instruction file where the command line would look for one: in its working folder, and no
    CLAUDE.md or .mcp.json in any folder above it short of the user's own (whose .claude holds her login)."""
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
    """Prompt files a killed call left behind. Young ones may belong to a call running beside this one."""
    for p in workdir.glob("prompt-*.md"):
        try:
            if time.time() - p.stat().st_mtime > max_age:
                p.unlink()
        except OSError:
            continue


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


def run(argv: list[str], data: bytes, workdir: Path, timeout: int) -> tuple[int, bytes]:
    """The command line, in its own folder and with the bare environment; past the time limit it is ended together
    with anything it started."""
    extra = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=str(workdir), env=guard.child_env({"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}), **extra)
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
    binary = find_claude()
    if not binary:
        raise LLMError("找不到 Claude Code 命令行")
    model = cfg["models"][role if role in cfg["models"] else "digest"]
    workdir = guard.must_be_under(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        check_workdir(workdir)
    except LLMUnsafe as e:
        _trip(str(e))
        raise
    clean_leftovers(workdir)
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
    log_usage(workdir.parent / "llm_usage.jsonl", role, model, result)
    if result.get("is_error"):
        raise LLMError(f"模型调用失败（{str(result.get('subtype') or 'error')[:40]}，退出码 {code}）")
    structured = result.get("structured_output")
    if isinstance(structured, dict):
        return checked(scrub(structured), schema)
    text = str(result.get("result", "")).strip()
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


def log_usage(path: Path, role: str, model: str, obj: dict):
    usage = obj.get("usage") or {}
    line = {"at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "role": role, "model": model,
            "in": usage.get("input_tokens"), "out": usage.get("output_tokens"), "cost": obj.get("total_cost_usd")}
    try:
        with open(guard.must_be_under(path), "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except (OSError, guard.Denied):
        pass
