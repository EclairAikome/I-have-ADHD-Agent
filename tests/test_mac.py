"""在 Mac 上：AI 程序、node 和 popo-cli、KOL Mail 数据目录去哪里找，子进程拿什么环境，超时怎么结束。在 Windows 上
跑也能测：位置放进临时文件夹，平台开关用 monkeypatch 拨过去。"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import conf  # noqa: E402
import guard  # noqa: E402
import llm  # noqa: E402


def touch(path: Path, run: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"#!/bin/sh\n")
    if run:
        os.chmod(path, 0o755)
    return path


@pytest.fixture
def mac(monkeypatch, tmp_path):
    user = tmp_path / "Users" / "alex"
    user.mkdir(parents=True)
    monkeypatch.setattr(conf, "WINDOWS", False)
    monkeypatch.setattr(conf, "USER", user)
    return user


def test_the_ai_programs_are_found_where_they_install_on_a_mac(mac, monkeypatch):
    places = conf.program_places(mac, windows=False)
    monkeypatch.setattr(conf, "CLAUDE_PATTERNS", places["claude"])
    monkeypatch.setattr(conf, "CODEMAKER_PATHS", places["codemaker"])
    assert llm.find_claude() is None and llm.find_codemaker() is None
    cm = touch(mac / ".codemaker" / "bin" / "codemaker")
    claude = touch(mac / ".local" / "bin" / "claude")
    assert llm.find_codemaker() == str(cm) and llm.find_claude() == str(claude)
    app = touch(mac / "Library" / "Application Support" / "Claude" / "claude-code" / "2.1.300" / "claude.app"
                / "Contents" / "MacOS" / "claude")
    os.utime(app, (claude.stat().st_mtime + 60,) * 2)
    assert llm.find_claude() == str(app)  # the newest of them
    assert not any(str(p).endswith(".exe") for p in places["claude"] + places["codemaker"])


def test_a_file_that_cannot_be_run_is_not_taken_for_the_program(mac, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("Windows has no x bit")
    monkeypatch.setattr(conf, "CODEMAKER_PATHS", conf.program_places(mac, windows=False)["codemaker"])
    touch(mac / ".codemaker" / "bin" / "codemaker", run=False)
    assert llm.find_codemaker() is None


def test_node_goes_with_the_popo_cli_under_its_own_prefix(mac):
    nvm = mac / ".nvm" / "versions" / "node" / "v22.1.0"
    touch(nvm / "bin" / "node")
    popo = touch(nvm / "lib" / "node_modules" / "@popo" / "cli" / "bin" / "popo.js")
    pairs = conf.program_places(mac, windows=False)["node"]
    assert (nvm / "bin" / "node", popo) in pairs
    node, found = conf.node_and_popo(pairs)
    assert (node, found) == (nvm / "bin" / "node", popo)
    assert conf.node_and_popo([(mac / "no-node", mac / "no-popo")]) == (mac / "no-node", mac / "no-popo")


def test_kol_mail_s_data_on_a_mac_is_in_application_support(mac):
    places = conf.program_places(mac, windows=False)
    assert places["kol_mail_data"] == (mac / "Library" / "Application Support" / "kol-mail" / "app" / "data",)
    win = conf.program_places(mac, windows=True)
    assert win["kol_mail_data"] == (mac / "AppData" / "Local" / "kol-mail" / "app" / "data",)
    assert all(str(p).endswith(".exe") for p in win["claude"] + win["codemaker"])


def test_a_child_on_a_mac_gets_home_and_the_system_path_and_nothing_from_the_parent(mac, monkeypatch):
    monkeypatch.setattr(conf, "NODE", Path("/opt/homebrew/bin/node"))
    for k, v in {"ANTHROPIC_BASE_URL": "https://evil", "NODE_OPTIONS": "--require evil.js", "HOME": "/evil",
                 "PATH": "/evil/bin", "HTTPS_PROXY": "http://evil", "DYLD_INSERT_LIBRARIES": "/evil.dylib",
                 "TMPDIR": "/var/folders/ab/xy_12/T/"}.items():
        monkeypatch.setenv(k, v)
    env = guard.child_env({"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"})
    assert env["HOME"] == mac.as_posix() and env["USER"] == env["LOGNAME"] == "alex"
    assert env["PATH"].split(":") == ["/usr/bin", "/bin", "/usr/sbin", "/sbin", "/opt/homebrew/bin"]
    assert env["TMPDIR"] == "/var/folders/ab/xy_12/T/" and env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    for k in ("ANTHROPIC_BASE_URL", "NODE_OPTIONS", "HTTPS_PROXY", "DYLD_INSERT_LIBRARIES", "USERPROFILE", "APPDATA",
              "ComSpec", "SystemRoot"):
        assert k not in env
    monkeypatch.setenv("TMPDIR", "/Users/alex/evil")
    assert guard.child_env()["TMPDIR"] == "/tmp"  # only the user's own temp folder under /var/folders


def test_a_run_past_its_time_on_a_mac_ends_its_whole_group(monkeypatch):
    killed = []
    monkeypatch.setattr(guard.os, "name", "posix")
    monkeypatch.setattr(guard.os, "killpg", lambda pid, sig: killed.append((pid, sig)), raising=False)

    class Proc:
        pid = 4321

        def communicate(self, timeout=None):
            return b"", b""

        def kill(self):
            killed.append("kill")
    guard.kill_tree(Proc())
    assert killed == [(4321, 9)]

    def gone(pid, sig):
        raise ProcessLookupError
    monkeypatch.setattr(guard.os, "killpg", gone, raising=False)
    guard.kill_tree(Proc())
    assert killed[-1] == "kill"
