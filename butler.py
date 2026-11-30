"""管家的命令行。所有输出都是一行 JSON。KOL Mail、Claude 会话、定时任务都通过它读写同一本账。

  butler.py tick --nudge 1        每分钟一次：角标数字、该不该提醒、有没有通知。很快，不调模型。
  butler.py work --work 1         每十分钟一次：读总表和私信、复查有变化的达人、备料、出开工收工小结。会调模型，要几分钟。
  butler.py list                  账上所有没了结的事，加今天的小结。
  butler.py now                   现在该做的那一件。
  butler.py add --stdin           记一件事。标准输入给 {"text": "周三前给 leader 交方案"}，或者 title/due/kol_id/kol/detail/kind/owner。
  butler.py act --id 12 --action done|drop|snooze|help|confirm|reopen|due [--arg …] [--by session]
  butler.py act --action focus --arg 60     专注一小时，期间不提醒；unfocus 取消。
  butler.py act --action note --kol K0001 --arg "brief 11-26 已经发过"    告诉管家一件事实，以后的判断会照着来。
  butler.py review --kol K0001    马上复查一位达人。
  butler.py digest --which morning|evening   马上出一份小结。
  butler.py stats --days 7        这段时间记了多少、清了多少、哪类事拖得久。
  butler.py notice --title … --line1 …   让桌宠说一句。
  butler.py setup [--arg codemaker|claude]   选用哪个 AI（第一次在终端里运行任何命令时也会问），先试调用一次再记下。
  butler.py act --id 12 --action wrong --arg 太烦     提醒错了，原因是已经做了、不该我做、时机不对、太烦、料不能用之一。
  butler.py telegram --arg pair|status|test|unpair   Telegram 提醒机器人：配对、看状态、发一条测试、解绑。
  butler.py eval [--arg collect|run]   测评：收新题、或者马上跑一段本周的重跑。
  butler.py dream [--arg dry]          做梦：马上回看上一周（dry 只看不记）。
  butler.py rules --arg history|restore --text <时间>   规矩.md 的旧版本，和退回到某一版。
  butler.py doctor                     自检：版本、平台、AI 和 KOL Mail 的数据去哪找、找到了什么。只读，不开账本。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import re
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import clean  # noqa: E402
import conf  # noqa: E402
import contacts  # noqa: E402
import dream  # noqa: E402
import evals  # noqa: E402
import guard  # noqa: E402
import inbox  # noqa: E402
import ledger as lg  # noqa: E402
import llm  # noqa: E402
import nudge  # noqa: E402
import gsheet  # noqa: E402
import popochat  # noqa: E402
import review  # noqa: E402
import sources  # noqa: E402
import tg  # noqa: E402
import tgbot  # noqa: E402
import watch  # noqa: E402

WHICH = {"morning": "开工", "evening": "收工"}
LOCK_MINUTES = 25


def emit(obj: dict) -> int:
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.flush()
    return 0 if obj.get("status") != "error" else 1


def shown(item: dict, now: dt.datetime) -> dict:
    """An item as the page shows it."""
    late = nudge.overdue_days(item, now)
    when = "due" if nudge.is_due(item, now) else ("later" if item["due"] else "")
    return {**item, "kind_name": lg.KIND_NAMES.get(item["kind"], item["kind"]), "overdue_days": late, "when": when,
            "snoozed": nudge.snoozed(item, now)}


def next_workday_morning(now: dt.datetime, days: int = 1) -> dt.datetime:
    return dt.datetime.combine(lg.add_workdays(now.date(), days), dt.time(10, 0))


def daily_backup(cfg, book, now: dt.datetime) -> None:
    """Before the day's first command changes anything, the ledger is copied whole. A copy that fails stops nothing:
    it is on record (kv "backup") and the next command tries again."""
    day = now.strftime("%Y-%m-%d")
    last: dict = {}
    try:
        last = book.kv("backup") or {}
        if last.get("day") == day and not last.get("error"):
            return
        try:
            keep = int(cfg["backup"]["keep"])
        except (TypeError, ValueError):
            keep = 30  # a slip of the hand in config.json is no reason to go without copies
        target = book.backup(guard.must_be_under(cfg["backup"]["dir"] or conf.DATA / "backup"), day, keep)
        book.set_kv("backup", {"day": day, "at": lg.stamp(now), "file": str(target), "error": ""})
    except Exception as e:  # noqa: BLE001
        try:
            book.set_kv("backup", {"day": day, "at": lg.stamp(now), "file": last.get("file", ""),
                                   "error": f"{type(e).__name__}: {e}"[:200]})
        except Exception:  # noqa: BLE001  a ledger too busy to take the note is too busy to be held up for it
            pass


# ---------------------------------------------------------------- commands

def tg_handlers(cfg, book, now) -> dict:
    """What a press or a line on Telegram does: the same commands the pet and the page use."""
    def act(item_id: int, action: str, arg: str) -> dict:
        return cmd_act(cfg, book, now, argparse.Namespace(action=action, arg=arg, id=item_id, by="owner",
                                                          channel="telegram", kol=""))

    def add(text: str) -> dict:
        return cmd_add(cfg, book, now, argparse.Namespace(payload={"text": text, "source": "manual"}))

    def focus(minutes: int) -> dict:
        return cmd_act(cfg, book, now, argparse.Namespace(action="focus" if minutes else "unfocus",
                                                          arg=str(minutes), id=None, by="owner", channel="telegram",
                                                          kol=""))
    return {"act": act, "add": add, "focus": focus, "now": lambda: nudge.top(cfg, book, now),
            "plan": lambda: nudge.plan(cfg, book, now)}


def cmd_tick(cfg, book, now, args) -> dict:
    """Every minute: the pet's count and reminder; with the Telegram bot on, what she pressed or wrote there, and the
    reminder sent there instead while she is away from the computer. The follow-ups come due go to the inbox."""
    out: dict = {"status": "ok"}
    try:
        out["inbox"] = inbox.schedule(cfg, book, now)
    except Exception as e:  # noqa: BLE001  the pet still gets its reminder
        out["inbox_error"] = f"{type(e).__name__}: {e}"[:200]
    telegram = bool(cfg["telegram"]["enabled"])
    if telegram:
        out["telegram"] = tgbot.poll(cfg, book, now, tg_handlers(cfg, book, now))
    focus = nudge.focus_until(book, now)
    seconds = tgbot.idle_seconds() if telegram else None
    away = not focus and tgbot.away(cfg, book, now, seconds)
    show = args.nudge == 1 and not focus and not away  # while she is focusing nothing comes up, summaries included
    notices = nudge.take_notices(book, now=now) if show else []
    bubble = nudge.pick(cfg, book, now) if show and not notices else None
    sent = None
    if away:  # she is not at the computer: the reminder goes to her phone, and the pet stays quiet this time
        for n in nudge.take_notices(book, now=now, channel="telegram"):
            if n.get("link") != "#todo=digest":  # the summary itself already went whole (save_digest)
                tgbot.queue_notice(book, now, n)
        sent = nudge.pick(cfg, book, now, channel="telegram")
        if sent:
            tgbot.queue_nudge(book, now, sent)
    if telegram:
        done = tgbot.dispatch(cfg, book, now)
        out["telegram_sent"] = done["sent"]
        if done["errors"]:
            out["telegram_errors"] = done["errors"][-2:]
        if away and done["failed_nudges"] and args.nudge == 1 and sent and sent["id"] in done["failed_nudges"]:
            bubble = sent  # Telegram could not be reached: the pet shows it after all
            book.relabel_shown(sent["id"], now.strftime("%Y-%m-%d"), "pet")
    out.update({"badge": nudge.badge(cfg, book, now), "notices": notices, "nudge": bubble,
                "focus_until": lg.stamp(focus) if focus else "", "away": away})
    return out


def cmd_list(cfg, book, now, args) -> dict:
    day = now.strftime("%Y-%m-%d")
    digests = {w: d for w in WHICH if (d := book.kv(f"digest:{w}")) and str(d.get("at", "")).startswith(day)}
    focus = nudge.focus_until(book, now)
    week = lg.stamp(now - dt.timedelta(days=7))
    # what she (or a session) closed stays findable for a week, in case it was not really done; what the reviews
    # closed is listed for today only
    closed = [i for i in book.closed_since(week)
              if i["closed_by"] in ("owner", "session") or (i["status"] == "done" and i["closed"][:10] == day)]
    return {"status": "ok", "items": [shown(i, now) for i in book.items("open")],
            "closed_today": [shown(i, now) for i in closed],
            "digests": digests, "badge": nudge.badge(cfg, book, now), "focus_until": lg.stamp(focus) if focus else "",
            "work": book.kv("work_last") or {}, "backup": book.kv("backup") or {}, "now": lg.stamp(now),
            "config_errors": cfg["config_errors"], "ai": ai_state(cfg),
            "sheet": "kol-mail" if conf.colleague(cfg) else "kol-sheet", "version": conf.VERSION,
            "summaries": recent_summaries(now)}


SUMMARY_DAYS = 14
SUMMARY_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})-(开工|收工)\.md|周复盘-(\d{4}-W\d{2})\.md")


def recent_summaries(now: dt.datetime, days: int = SUMMARY_DAYS) -> list[dict]:
    """The opening and closing summaries and weekly look backs of the last `days` days, newest first, from the files
    the butler wrote into 日结 itself: so one that popped up and was clicked away can be read again any time."""
    folder = conf.HOME / conf.DIGEST_DIR_NAME
    since = (now.date() - dt.timedelta(days=days - 1)).isoformat()
    out = []
    try:
        files = sorted(folder.iterdir()) if folder.is_dir() else []
    except OSError:
        return []
    for path in files:
        m = SUMMARY_NAME.fullmatch(path.name)
        if not m or not path.is_file():
            continue
        if m[1]:
            day, title = m[1], f"{m[2]}小结"
        else:
            day = dt.datetime.fromtimestamp(path.stat().st_mtime).date().isoformat()
            title = f"周复盘 {m[3]}"
        if day < since:
            continue
        try:
            text = path.read_text(encoding="utf-8")[:8000]
        except (OSError, UnicodeDecodeError):
            continue
        body = re.sub(r"\A#[^\n]*\n+", "", text)  # the file's own first heading: the page gives one of its own
        order = {"收工小结": 0, "开工小结": 1}.get(title, 2)
        out.append({"id": path.stem, "day": day, "title": title, "body": body, "_order": order})
    out.sort(key=lambda s: (s["day"], -s["_order"]), reverse=True)
    for s in out:
        s.pop("_order")
    return out


def ai_state(cfg) -> dict:
    backend = llm.backend_of(cfg)
    return {"backend": backend, "label": llm.LABEL.get(backend, ""), "missing": "" if backend else llm.NOT_CHOSEN}


# ---------------------------------------------------------------- which AI (asked once, like KOL Mail's installer)

CHECK_TASK = "这是一次连通检查，不用看材料。只回答一个 JSON 对象，ok 写 ok。"
CHECK_SCHEMA = {"type": "object", "properties": {"ok": {"type": "string"}}, "required": ["ok"]}
LOGIN_HINT = {"claude": f"没登录的话，在{conf.TERMINAL}运行 claude，输入 /login 登录后再选一次",
              "codemaker": f"没登录的话，在{conf.TERMINAL}运行 codemaker auth login；在家办公的先连上公司 VPN，再选一次"}


def interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def say(text: str):
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


def ask_backend(cfg, found: dict) -> str:
    have = [llm.LABEL[b] for b in conf.BACKENDS if found[b]]
    say("管家要用一个 AI 来复查、备料和写小结。检测到：" + ("、".join(have) if have else "都没有"))
    default = llm.backend_of(cfg) or ("codemaker" if found["codemaker"] else "claude")
    for _ in range(5):
        try:
            answer = input(f"用哪个 AI？输入 codemaker 或 claude（直接回车用 {default}）：").strip().lower() or default
        except EOFError:
            return ""
        if answer in conf.BACKENDS:
            return answer
        say("只认 codemaker 或 claude")
    return ""


def asked_lately(now: dt.datetime) -> bool:
    try:
        asked = json.loads((conf.DATA / conf.BACKEND_FILE_NAME).read_text(encoding="utf-8")).get("asked")
    except Exception:  # noqa: BLE001  never asked
        return False
    moment = lg.due_moment(str(asked or ""))
    return moment is not None and now - moment < dt.timedelta(hours=24)


def note_asked(now: dt.datetime):
    path = guard.must_be_under(conf.DATA / conf.BACKEND_FILE_NAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"backend": "", "asked": lg.stamp(now)}, ensure_ascii=False), encoding="utf-8")


def cmd_setup(cfg, book, now, args) -> dict:
    """Pick the AI, try it with one tiny call, and write the choice down (data\\backend.json). config.json's
    llm.backend, when she set one, still goes first."""
    found = {b: llm.find(b) for b in conf.BACKENDS}
    choice = (args.arg or str(args.payload.get("backend") or "")).strip().lower()
    if not choice and interactive():
        choice = ask_backend(cfg, found)
    if choice not in conf.BACKENDS:
        return {"status": "error", "error": "要选用哪个 AI：butler.py setup --arg codemaker 或 --arg claude",
                "found": {b: bool(p) for b, p in found.items()}}
    if not found[choice]:  # every place looked, as they are on this computer: nothing left to guess
        looked = llm.looked(choice)
        return {"status": "error", "backend": choice, "version": conf.VERSION, "looked": looked,
                "error": f"找不到 {llm.LABEL[choice]} 命令行。管家 {conf.VERSION} 只在这几个地方找："
                         + "；".join(l["path"] for l in looked)
                         + f"。装在别处的，运行 {conf.PY} butler.py doctor 把结果发给维护的人"}
    if interactive():
        say(f"正在用 {llm.LABEL[choice]} 试调用一次，大约要半分钟……")
    trial = {**cfg, "llm": {"backend": choice, "from": "setup"}}
    try:
        args.complete(trial, "digest", CHECK_TASK, "检查", CHECK_SCHEMA, conf.DATA / "claude-cwd", timeout=240)
    except llm.LLMError as e:
        return {"status": "error", "backend": choice,
                "error": f"{llm.LABEL[choice]} 试调用没成功：{e}。{LOGIN_HINT[choice]}"}
    path = guard.must_be_under(conf.DATA / conf.BACKEND_FILE_NAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"backend": choice, "at": lg.stamp(now)}, ensure_ascii=False), encoding="utf-8")
    out = {"status": "ok", "backend": choice, "label": llm.LABEL[choice]}
    if (cfg.get("llm") or {}).get("from") == "config" and cfg["llm"]["backend"] != choice:
        out["note"] = f"config.json 里的 llm.backend 写的是 {cfg['llm']['backend']}，它优先，要换得改 config.json"
    if interactive():
        say(f"好了，管家以后用 {llm.LABEL[choice]}。" + out.get("note", ""))
    return out


def cmd_now(cfg, book, now, args) -> dict:
    item = nudge.top(cfg, book, now)
    return {"status": "ok", "item": shown(item, now) if item else None, "badge": nudge.badge(cfg, book, now)}


def cmd_add(cfg, book, now, args) -> dict:
    p = args.payload
    text = str(p.get("text") or "").strip()
    title = str(p.get("title") or text).strip()
    if not title:
        return {"status": "error", "error": "没有内容"}
    kol_id = str(p.get("kol_id") or "").strip()
    kind = str(p.get("kind") or "manual")
    owner = "them" if p.get("owner") == "them" else "me"
    # no date given and none named in the words: a plain note is for today, the rest get their kind's usual time
    due = lg.parse_due(str(p.get("due") or "")) or nudge.quick_due(text or title, now) or \
        (now.date().isoformat() if kind == "manual" else review.default_due(cfg, "chase" if owner == "them" else kind, now))
    # filed under the KOL, so a review of that KOL sees it under this very key and never makes a twin of it
    key = str(p.get("key") or "") or (f"{kol_id}:note-{uuid.uuid4().hex[:8]}" if kol_id else "")
    item = book.create(now, key=key, title=title, kind=kind, kol_id=kol_id, kol=str(p.get("kol") or "").strip(),
                       detail=str(p.get("detail") or "").strip(), owner=owner, due=due,
                       source=str(p.get("source") or "manual"))
    return {"status": "ok", "item": shown(item, now)}


def cmd_act(cfg, book, now, args) -> dict:
    action, arg = args.action, (args.arg or "").strip()
    if action in ("focus", "unfocus"):
        minutes = int(arg) if arg.isdigit() else 60
        until = now + dt.timedelta(minutes=minutes) if action == "focus" else now
        book.set_kv("focus_until", lg.stamp(until) if action == "focus" else "")
        return {"status": "ok", "focus_until": lg.stamp(until) if action == "focus" else ""}
    if action == "note":
        if not args.kol or not arg:
            return {"status": "error", "error": "note 要带 --kol 和 --arg"}
        if not guard.KOL_KEY.fullmatch(args.kol):
            return {"status": "error", "error": "--kol 要写达人编号（K 开头，或者同事版的 C、M 开头）"}
        book.add_note(args.kol, now, arg)
        book.set_kv(f"sig:{args.kol}", {})  # looked at again on the next round
        return {"status": "ok"}
    item = book.get(args.id) if args.id else None
    if not item:
        return {"status": "error", "error": f"账上没有 {args.id} 这一条"}
    by = args.by if args.by in ("owner", "session") else "owner"
    channel = args.channel if args.channel in lg.CHANNELS else ""
    out: dict = {"status": "ok"}
    if action == "wrong":  # "提醒错了": why, for the weekly look back (and "已经做了" closes it as well)
        if arg not in lg.WRONG_REASONS:
            return {"status": "error", "error": "提醒错了要说原因：" + "、".join(lg.WRONG_REASONS)}
        book.react(item["id"], now, "wrong", arg, by, channel)
        book.log_event(item["id"], now, "wrong", arg)
        if arg == "已经做了" and item["status"] == "open":
            item = book.finish(item["id"], now, by, "提醒错了：已经做了")
            if item["kol_id"]:
                book.add_note(item["kol_id"], now, f"主人标了做完：{item['title']}")
        out.update({"item": shown(item, now), "badge": nudge.badge(cfg, book, now)})
        return out
    if item["kind"] == "tune" and action in ("done", "drop"):  # a proposal of the weekly look back: taken or not
        if by != "owner":  # only her own press changes the rules: never a session's, whatever it was told
            return {"status": "error", "error": "改规矩的提议只能由主人自己点采纳或不要"}
        try:
            item = dream.decide(cfg, book, item, action == "done", now, by)
        except dream.ProposalError as e:
            return {"status": "error", "error": str(e)}
        book.react(item["id"], now, action, "", by, channel)
        out.update({"item": shown(item, now), "badge": nudge.badge(cfg, book, now)})
        return out
    if action in ("done", "drop"):
        item = book.finish(item["id"], now, by, arg, status="done" if action == "done" else "dropped")
        if item["kol_id"]:
            said = "标了做完" if action == "done" else "说不用做"
            book.add_note(item["kol_id"], now, f"主人{said}：{item['title']}" + (f"（{arg}）" if arg else ""))
    elif action == "confirm":  # asked "was this done?": not yet, so it is owed for certain
        item = book.update(item["id"], now, confidence="sure")
        book.set_kv(f"confirmed:{item['id']}", lg.stamp(now))  # a review saying "done" without our words never undoes this
        book.set_kv(f"disputed:{item['id']}", "")
        if item["kol_id"]:
            book.add_note(item["kol_id"], now, f"主人确认还没做：{item['title']}")
    elif action == "snooze":
        if arg == "tomorrow":
            until = next_workday_morning(now)
        elif arg == "nextweek":
            until = dt.datetime.combine(now.date() + dt.timedelta(days=7 - now.weekday()), dt.time(10, 0))
        elif arg.isdigit():
            until = now + dt.timedelta(minutes=int(arg))
        elif item["owner"] == "them":  # waiting on someone else: asking again in two hours helps nobody
            until = next_workday_morning(now, 2)
        else:
            until = now + dt.timedelta(minutes=cfg["nudge"]["snooze_minutes"])
        item = book.snooze(item["id"], now, until)
    elif action == "help":
        if item["prep_state"] != "ready":  # nothing yet, a failed one, or one gone stale: prepared (again)
            item = book.set_prep(item["id"], now, "wanted")
            hold = now + dt.timedelta(minutes=60)  # no reminder while it is prepared; a longer wait she chose stays
            later = lg.due_moment(item["snooze_until"])
            if later is None or later < hold:
                item = book.snooze(item["id"], now, hold)
            out["work"] = True
    elif action == "reopen":
        item = book.reopen(item["id"], now, by, arg)
    elif action == "due":
        if not lg.parse_due(arg):
            return {"status": "error", "error": "日期写成 2026-12-01 这样"}
        item = book.update(item["id"], now, due=arg, due_locked=1)  # hers: no review moves it again
    else:
        return {"status": "error", "error": f"不认识的动作 {action}"}
    book.react(item["id"], now, action, arg[:40] if action in ("snooze", "due") else "", by, channel)
    out.update({"item": shown(item, now), "badge": nudge.badge(cfg, book, now)})
    return out


def cmd_notice(cfg, book, now, args) -> dict:
    if not args.title:
        return {"status": "error", "error": "要有 --title"}
    return {"status": "ok", "notice": nudge.notify(book, args.title, args.line1 or "", args.line2 or "")}


def cmd_stats(cfg, book, now, args) -> dict:
    since = lg.stamp(now - dt.timedelta(days=args.days))
    events = book.events(since)
    count = lambda what: len([e for e in events if e["what"] == what])  # noqa: E731
    closed = [i for i in book.closed_since(since) if i["status"] == "done"]
    took: dict[str, list[float]] = {}
    for i in closed:
        a, b = lg.due_moment(i["created"]), lg.due_moment(i["closed"])
        if a and b:
            took.setdefault(lg.KIND_NAMES.get(i["kind"], i["kind"]), []).append((b - a).total_seconds() / 86400)
    open_items = book.items("open")
    late = [i for i in open_items if i["owner"] == "me" and nudge.is_due(i, now) and i["confidence"] == "sure"]
    by_kind: dict[str, int] = {}
    for i in late:
        name = lg.KIND_NAMES.get(i["kind"], i["kind"])
        by_kind[name] = by_kind.get(name, 0) + 1
    most_nagged = sorted(open_items, key=lambda i: -i["nags"])[:5]
    return {"status": "ok", "days": args.days, "created": count("created"), "done": count("done"),
            "dropped": count("dropped"), "nags": count("nag"), "snoozes": count("snoozed"),
            "closed_by": {by: len([i for i in closed if i["closed_by"] == by]) for by in ("owner", "session", "review", "sheet")},
            "days_to_close_by_kind": {k: round(sum(v) / len(v), 1) for k, v in took.items()},
            "overdue_now_by_kind": by_kind, "overdue_now": [shown(i, now) for i in late],
            "waiting_on_them": [shown(i, now) for i in open_items if i["owner"] == "them"],
            "unsure": len([i for i in open_items if i["confidence"] != "sure"]),
            "most_nagged": [{"title": i["title"], "kol": i["kol"], "nags": i["nags"]} for i in most_nagged if i["nags"]],
            "open_mine": len([i for i in open_items if i["owner"] == "me"])}


def save_digest(cfg, book, digest: dict, now: dt.datetime):
    book.set_kv(f"digest:{digest['which']}", digest)
    folder = guard.must_be_under(conf.HOME / conf.DIGEST_DIR_NAME)
    folder.mkdir(exist_ok=True)
    name = f"{now:%Y-%m-%d}-{WHICH[digest['which']]}.md"
    (folder / name).write_text(f"# {now:%Y-%m-%d} {WHICH[digest['which']]}小结\n\n**{digest['headline']}**\n\n"
                               f"{digest['body']}\n", encoding="utf-8")
    nudge.notify(book, f"{WHICH[digest['which']]}小结", digest["headline"], "点开看全部", link="#todo=digest")
    if tgbot.ready(cfg, book):  # both summaries go to Telegram whole, at desk or not
        tgbot.queue_digest(book, now, f"{now:%m-%d} {WHICH[digest['which']]}小结", digest["headline"], digest["body"])


def cmd_digest(cfg, book, now, args) -> dict:
    digest = review.make_digest(cfg, book, args.which, now, args.complete, conf.DATA / "claude-cwd")
    save_digest(cfg, book, digest, now)
    return {"status": "ok", "digest": digest}


def read_sheet(cfg) -> dict:
    """The sheet's rows and what goes with them. Only the sheet itself must be read; every other source (bookings,
    chats, sent mails) that fails is said in "errors" and left empty, and the round goes on without it."""
    if conf.colleague(cfg):
        return review.read_colleague(cfg)
    attr_ids, closed_on = sources.popo_state(cfg)
    done, talk = sources.sheet_rows(cfg, "已谈成"), sources.sheet_rows(cfg, "洽谈中")
    sources.note_addresses(done + talk)  # an address on two rows is nobody's (sources.sent_mails)
    errors: list[str] = []

    def soft(what: str, fn, empty):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001  one source that cannot be read never stops the others
            errors.append(f"{what}：{e}"[:200])
            return empty
    rows = done + talk
    return {"done": done, "talk": talk, "books": soft("约稿记录", lambda: sources.bookings(cfg), {}), "attr": attr_ids,
            "closed_on": closed_on, "chats": soft("私信", lambda: sources.chat_activity(cfg), {}),
            "held": sources.popo_held(cfg), "names": {str(r.get("ID") or ""): str(r.get("KOL") or "") for r in rows},
            "sent_at": soft("发信记录", lambda: sources.last_sent_times(cfg, rows), {})
            if cfg["sources"]["sent_mail"] else {},
            "known": {str(r.get("ID")) for r in rows}, "stale_rows": rows, "errors": errors}


def run_reviews(cfg, book, cands: list[dict], data: dict, now, complete) -> tuple[list[dict], list[str]]:
    """The sheet is read and the ledger written on this thread; only the model calls run side by side."""
    workdir, results, errors, jobs = conf.DATA / "claude-cwd", [], [], []
    system = sources.read_text(cfg["rules"]) + review.REVIEW_TASK
    for cand in cands:
        kid = str(cand["row"]["ID"])
        try:
            row, logs = sources.kol_detail(cfg, kid, cfg["review"]["log_rows"])
            text, ours = review.kol_material(cfg, book, row, logs, data["closed_on"].get(kid, ""),
                                             data["books"].get(kid, []), now, review.our_mails(cfg, row))
            jobs.append((cand, row, text, ours))
        except Exception as e:  # noqa: BLE001  one KOL that cannot be read never stops the others
            errors.append(f"{kid}: {e}")
    store = evals.open_store()
    sig = evals.rules_sig(system)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(cfg["review"]["parallel"]))) as pool:
        futures = {pool.submit(complete, cfg, "review", system, text, review.REVIEW_SCHEMA, workdir):
                   (cand, row, ours, text) for cand, row, text, ours in jobs}
        for future in concurrent.futures.as_completed(futures):
            cand, row, ours, text = futures[future]
            kid = str(row.get("ID"))
            if book.kv("work_lock"):  # a long round keeps saying it is still at it
                book.set_kv("work_lock", lg.stamp(dt.datetime.now()))
            try:
                answer = future.result()
                row["_quiet"] = bool(cand.get("quiet"))  # a prospect with nothing new for weeks (review.merge)
                stats = review.merge(cfg, book, row, answer, now, ours)
                book.set_kv(f"sig:{kid}", {"sig": cand["sig"], "at": lg.stamp(now),
                                           "summary": str(answer.get("summary") or "")[:80]})
                follow = review.set_follow_up(book, kid, answer, now)
                if follow:
                    stats["follow_up"] = follow["at"][:10]
                results.append({"id": kid, "kol": row.get("KOL"), **stats})
                if store is not None:  # the question bank's raw material; a failure here never costs the review
                    try:
                        store.log_review(now, kid, sig, text, review.verdicts_of(kid, answer))
                    except Exception as e:  # noqa: BLE001
                        errors.append(f"{kid}: 复查留底没存上：{type(e).__name__}")
            except Exception as e:  # noqa: BLE001
                errors.append(f"{kid}: {e}")
    if store is not None:
        store.close()
    return results, errors


def run_cluster_reviews(cfg, book, cands: list[dict], data: dict, now, complete) -> tuple[list[dict], list[str]]:
    """A colleague's sheet: one look per contact cluster, each item filed under the member the model names."""
    workdir, results, errors, jobs = conf.DATA / "claude-cwd", [], [], []
    system = sources.read_text(cfg["rules"]) + review.CLUSTER_TASK
    for cand in cands:
        cluster = cand["cluster"]
        try:
            chosen, turn = review.cluster_pick(cfg, book, cluster)
            text, ours = review.cluster_material(cfg, book, cluster, chosen, now, data["convs"])
            errors += [f"{cluster['id']}: {e}" for e in ours["errors"]]
            jobs.append((cand, chosen, turn, text, ours))
        except Exception as e:  # noqa: BLE001
            errors.append(f"{cluster['id']}: {e}")
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(cfg["review"]["parallel"]))) as pool:
        futures = {pool.submit(complete, cfg, "review", system, text, review.CLUSTER_SCHEMA, workdir):
                   (cand, chosen, turn, ours) for cand, chosen, turn, text, ours in jobs}
        for future in concurrent.futures.as_completed(futures):
            cand, chosen, turn, ours = futures[future]
            cluster = cand["cluster"]
            if book.kv("work_lock"):
                book.set_kv("work_lock", lg.stamp(dt.datetime.now()))
            try:
                answer = future.result()
                stats = review.merge_cluster(cfg, book, cluster, chosen, answer, now, ours, bool(cand.get("quiet")))
                book.set_kv(f"sig:{cluster['id']}", {"sig": cand["sig"], "at": lg.stamp(now),
                                                     "summary": str(answer.get("summary") or "")[:80]})
                book.set_kv(f"rot:{cluster['id']}", turn)
                results.append({"id": cluster["id"], "kol": cand["row"]["KOL"], "members": len(chosen), **stats})
            except Exception as e:  # noqa: BLE001
                errors.append(f"{cluster['id']}: {e}")
    return results, errors


def run_preps(cfg, book, now, complete, out: dict, asked_only: bool, chats: dict | None = None,
              data: dict | None = None):
    """Prepare what she asked for ("帮我做"), or what falls due soon. Nothing pops up about it either way (she found
    those notices a nuisance, 2026-11-30): the reminder of that item says its material is ready, and the 待办 page
    shows it, or why it could not be made."""
    for item in review.prep_candidates(cfg, book, now):
        if asked_only and item["prep_state"] != "wanted":
            continue
        try:
            done = review.prep_one(cfg, book, item, now, complete, conf.DATA / "claude-cwd", chats,
                                   (data or True) if conf.colleague(cfg) else False)
            out["prepared"].append({"id": done["id"], "title": done["title"]})
        except Exception as e:  # noqa: BLE001
            # what must not be kept is not kept: only the reason stays, for her to see
            book.set_prep(item["id"], now, "failed", f"没备成：{e}" if isinstance(e, review.PrepRejected) else None)
            out["errors"].append(f"备料 {item['id']}: {e}")


def run_inbox(cfg, book, now, args, data: dict, rows: list[dict], colleague: bool, out: dict) -> dict:
    """What the ticks put in the inbox, before the usual look round: a follow-up come due or something the other side
    owed falling due makes its KOL be looked at now, whatever changed; a preparation gone old is asked for again."""
    by_kol, refresh = inbox.take(book, int(cfg["review"]["per_run"]))
    done = {"refresh": inbox.refresh_items(book, refresh, now), "reviewed": 0, "left": 0}
    if colleague or args.no_llm:
        if colleague:  # a colleague's computer files by contact cluster: the usual round looks at them
            for events in by_kol.values():
                for e in events:
                    book.inbox_finish(e["id"], now, True)
        else:
            done["left"] = sum(len(v) for v in by_kol.values())
        return done
    known = {str(r.get("ID")): r for r in rows}
    cands, waiting = [], {}
    for kid, events in by_kol.items():
        row = known.get(kid)
        if row is None:  # no longer dealing or talking: nothing to look at
            for e in events:
                book.inbox_finish(e["id"], now, True, "不在总表的已谈成或洽谈中")
            continue
        sig = review.signature(row, data["chats"].get(kid), data["books"].get(kid, []), len(book.notes(kid)),
                               (data.get("sent_at") or {}).get(kid, ""))
        cands.append({"row": dict(row), "sig": sig})  # a copy: a review marks up the row it is given
        waiting[kid] = events
    if cands:
        results, errors = run_reviews(cfg, book, cands, data, now, args.complete)
        out["reviewed"] += results
        out["errors"] += errors
        looked = {str(r["id"]) for r in results}
        for kid, events in waiting.items():
            why = next((e for e in errors if e.startswith(f"{kid}:")), "复查没成")
            for e in events:
                book.inbox_finish(e["id"], now, kid in looked, "" if kid in looked else why)
        done["reviewed"] = len(results)
    return done


def save_dream(cfg, book, res: dict, now: dt.datetime):
    folder = guard.must_be_under(conf.HOME / conf.DIGEST_DIR_NAME)
    folder.mkdir(exist_ok=True)
    guard.must_be_under(folder / res["report_name"]).write_text(res["report"], encoding="utf-8")
    if tgbot.ready(cfg, book):
        tgbot.queue_digest(book, now, "周复盘", res["growth"]["headline"], res["report"])


def run_learning(cfg, book, now, args, out: dict) -> tuple[dict, dict]:
    """New questions from what she pressed; this week's share of the rerun; the weekly look back when it is due.
    A failure here is told in work.errors and costs nothing else."""
    store = evals.open_store()
    if store is None:
        out["errors"].append("测评题库打不开")
        return {}, {}
    workdir = conf.DATA / "claude-cwd"
    ev, dr = {}, {}
    try:
        ev["added"] = evals.collect(book, store, now)
        ev["pruned"] = evals.tidy(book, store, now)
        if cfg["eval"]["enabled"]:
            system = sources.read_text(cfg["rules"]) + review.REVIEW_TASK
            ev.update(evals.weekly_step(cfg, book, store, now, args.complete, system, workdir))
        if dream.due(cfg, book, now):
            res = dream.run(cfg, book, store, now, args.complete, workdir)
            save_dream(cfg, book, res, now)
            dr = {"week": res["week"], "proposals": len(res["proposals"]), "zombies": res.get("zombies", 0),
                  "notes": res["notes"]}
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"测评或周复盘：{type(e).__name__}: {e}"[:200])
    finally:
        store.close()
    return ev, dr


def cmd_eval(cfg, book, now, args) -> dict:
    """collect: new questions now; run: one share of this week's rerun now, whatever the day; stats: the bank."""
    store = evals.open_store()
    if store is None:
        return {"status": "error", "error": "测评题库打不开"}
    try:
        what = args.arg or "stats"
        if what == "collect":
            return {"status": "ok", "added": evals.collect(book, store, now)}
        if what == "run":
            system = sources.read_text(cfg["rules"]) + review.REVIEW_TASK
            by_hand = {**cfg, "eval": {**cfg["eval"], "start_time": "00:00"}}
            when = now if now.weekday() >= 4 else now + dt.timedelta(days=4 - now.weekday())  # as if Friday
            return {"status": "ok", **evals.weekly_step(by_hand, book, store, when, args.complete, system,
                                                        conf.DATA / "claude-cwd")}
        cases = store.cases()
        return {"status": "ok", "cases": len(cases),
                "by_expect": {e: sum(1 for c in cases if c["expect"] == e) for e in ("na", "open")},
                "wrong_last_time": sum(1 for c in cases if c["last_ok"] == 0),
                "runs": store.runs("baseline", 4), "week": book.kv("eval_week") or {}}
    finally:
        store.close()


def cmd_dream(cfg, book, now, args) -> dict:
    """The weekly look back now. --arg dry: shown, nothing written down."""
    store = evals.open_store()
    if store is None:
        return {"status": "error", "error": "测评题库打不开"}
    try:
        res = dream.run(cfg, book, store, now, args.complete, conf.DATA / "claude-cwd", dry=args.arg == "dry")
        if args.arg != "dry":
            save_dream(cfg, book, res, now)
        return {"status": "ok", **{k: v for k, v in res.items() if k != "data"}}
    finally:
        store.close()


def cmd_rules(cfg, book, now, args) -> dict:
    """history: the kept versions of 规矩.md; restore --text NAME: put one of them back (the current one is kept too)."""
    versions = guard.rules_versions()
    if (args.arg or "history") == "history":
        return {"status": "ok", "versions": [p.name for p in versions][-30:]}
    if args.arg == "restore":
        chosen = next((p for p in versions if p.name == args.text or p.stem == args.text), None)
        if chosen is None:
            return {"status": "error", "error": "没有这个版本，先用 rules --arg history 看有哪些"}
        saved = guard.write_rules(chosen.read_text(encoding="utf-8"), locked_too=True)
        return {"status": "ok", "restored": chosen.name, "kept_current_as": saved.name}
    return {"status": "error", "error": "rules 只认 history、restore"}


def cmd_work(cfg, book, now, args) -> dict:
    locked = lg.due_moment(book.kv("work_lock") or "")
    if locked and now - locked < dt.timedelta(minutes=LOCK_MINUTES):
        return {"status": "busy", "since": lg.stamp(locked)}
    book.set_kv("work_lock", lg.stamp(now))
    out: dict = {"status": "ok", "errors": [], "reviewed": [], "prepared": [], "digests": []}
    working = args.work == 1
    if args.complete is llm.complete and not llm.backend_of(cfg):  # no AI picked yet: the rest still runs
        args.no_llm = True
        out["errors"].append(llm.NOT_CHOSEN)
    try:
        if not args.no_llm:  # what she is waiting for comes first, before the sheet is even read
            run_preps(cfg, book, now, args.complete, out, asked_only=True)
        data = read_sheet(cfg)
        out["errors"] += data.get("errors") or []
        colleague = conf.colleague(cfg)
        if not colleague:  # UID, AFF code, attribution sheet, 建联表: only the owner's sheet and POPO state have them
            out["facts"] = review.sync_facts(cfg, book, data["done"], data["attr"], now, data.get("held"),
                                             data.get("names"))
        rows = data["done"] + data["talk"]
        out["gone"] = review.sweep_gone(book, data.get("known") or {str(r.get("ID")) for r in rows}, now,
                                        1 if colleague else 10)
        out["routines"], problems = review.ensure_routines(cfg, book, now)
        out["errors"] += problems
        out["stale"] = review.mark_stale(book, data.get("stale_rows") or rows, data["chats"], data.get("sent_at") or {},
                                         now)
        if working and not colleague:  # the sources that reach out (each behind its own switch, all off by default)
            for name, step in (("watch", lambda: watch.run(cfg, book, now)),
                               ("gsheet", lambda: gsheet.run(cfg, book, data["done"], now)),
                               ("popo", lambda: popochat.run(cfg, book, now, args.complete, args.no_llm))):
                try:
                    out[name], problems = step()
                    out["errors"] += problems
                except Exception as e:  # noqa: BLE001  one source that fails never stops the round
                    out["errors"].append(f"{name}: {type(e).__name__}: {e}"[:200])
        out["inbox"] = run_inbox(cfg, book, now, args, data, rows, colleague, out)
        if not args.no_llm:
            if colleague:
                cands = review.cluster_candidates(cfg, book, data, now, args.limit)
                reviewed, errors = run_cluster_reviews(cfg, book, cands, data, now, args.complete)
            else:
                cands = review.candidates(cfg, book, data["done"], data["talk"], data["chats"], data["books"], now,
                                          args.limit, data.get("sent_at"))
                reviewed, errors = run_reviews(cfg, book, cands, data, now, args.complete)
            out["reviewed"] += reviewed  # after what the inbox asked for
            out["errors"] += errors
            run_preps(cfg, book, now, args.complete, out, asked_only=False, chats=data["chats"], data=data)
            if working and not colleague:  # the question bank, this week's rerun, the weekly look back
                out["eval"], out["dream"] = run_learning(cfg, book, now, args, out)
            if working:
                day, clock = now.strftime("%Y-%m-%d"), now.strftime("%H:%M")
                for which in ("morning", "evening"):
                    had = book.kv(f"digest:{which}") or {}
                    if clock >= cfg["digest"][which] and not str(had.get("at", "")).startswith(day) \
                            and (which == "evening" or clock < cfg["digest"]["evening"]):
                        digest = review.make_digest(cfg, book, which, now, args.complete, conf.DATA / "claude-cwd")
                        part = dream.digest_part(book, now) if which == "morning" else ""
                        if part:  # the weekly look back opens Monday's summary
                            digest["body"] = part + "\n\n" + digest["body"]
                        save_digest(cfg, book, digest, now)
                        out["digests"].append(which)
    except Exception as e:  # noqa: BLE001  whatever went wrong is on record where the page looks (work.errors)
        out["status"], out["error"] = "error", f"{type(e).__name__}: {e}"
    finally:
        if llm.tripped():  # a model call that did not run the way it must: everything after it was skipped
            out["errors"].insert(0, f"模型调用被安全检查拦下，这一轮后面的模型调用都停了：{llm.tripped()}")
        book.set_kv("work_lock", "")
        book.set_kv("work_last", {"at": lg.stamp(now), "reviewed": len(out["reviewed"]),
                                  "errors": (out["errors"] + ([out["error"]] if out.get("error") else []))[:5]})
    return out


def cmd_review(cfg, book, now, args) -> dict:
    if not guard.KOL_KEY.fullmatch(args.kol or ""):
        return {"status": "error", "error": "--kol 要写达人编号（K 开头，或者同事版的 C、M 开头）"}
    data = read_sheet(cfg)
    if conf.colleague(cfg):
        cluster, _ = review.find_cluster(data["clusters"], args.kol)
        if cluster is None:
            return {"status": "error", "error": f"{args.kol} 不在总表里，或者已经结束"}
        ids = contacts.ids_of(cluster)
        cand = {"cluster": cluster, "row": review.cluster_row(cluster), "sig": review.cluster_sig(book, cluster, data),
                "quiet": False}
        results, errors = run_cluster_reviews(cfg, book, [cand], data, now, args.complete)
        return {"status": "ok" if results else "error", "reviewed": results, "errors": errors,
                "items": [shown(i, now) for kid in ids for i in book.items("open", kol_id=kid)]}
    row = next((r for r in data["done"] + data["talk"] if r.get("ID") == args.kol), None)
    if row is None:
        return {"status": "error", "error": f"{args.kol} 不在已谈成或洽谈中"}
    review.sync_facts(cfg, book, data["done"], data["attr"], now, data.get("held"), data.get("names"))
    cand = {"row": row, "sig": review.signature(row, data["chats"].get(args.kol), data["books"].get(args.kol, []),
                                                len(book.notes(args.kol)), (data.get("sent_at") or {}).get(args.kol, ""))}
    results, errors = run_reviews(cfg, book, [cand], data, now, args.complete)
    return {"status": "ok" if results else "error", "reviewed": results, "errors": errors,
            "items": [shown(i, now) for i in book.items("open", kol_id=args.kol)]}


WHO_FIELDS = "ID,KOL,项目,阶段,邮箱,频道链接,聊天账号"
WHO_MAX = 10


def who_entries(cfg) -> list[dict]:
    """Everyone a name can be looked up among: the owner's sheet (those talking or dealing), or a colleague's copy
    (everyone on it; members of an agency carry its M id)."""
    if not conf.colleague(cfg):
        rows = sources.sheet_rows(cfg, "已谈成", WHO_FIELDS) + sources.sheet_rows(cfg, "洽谈中", WHO_FIELDS)
        return [{"kol_id": str(r.get("ID") or ""), "kol": str(r.get("KOL") or ""), "stage": str(r.get("阶段") or ""),
                 "project": str(r.get("项目") or ""), "emails": sorted(sources.addresses_of(str(r.get("邮箱") or ""))),
                 "channel": str(r.get("频道链接") or ""), "chats": contacts.chats_of(r.get("聊天账号"))} for r in rows]
    snap, _ = sources.todo_sheet(cfg)
    everyone = contacts.members(snap, cfg["stage_words"])
    mcn = {}
    for c in contacts.clusters([m for m in everyone if m["阶段"] != "结束"]):
        for m in c["members"]:
            mcn[m["ID"]] = (c["mcn_id"], c["mcn"])
    return [{"kol_id": m["ID"], "kol": m["KOL"], "stage": m["阶段"], "emails": m["_emails"], "channel": m["频道链接"],
             "chats": m["_chats"], "mcn_id": mcn.get(m["ID"], ("", ""))[0], "mcn": mcn.get(m["ID"], ("", ""))[1]}
            for m in everyone]


def who_score(query: str, e: dict) -> int:
    q, name = query.lower(), e["kol"].lower()
    if q in (e["kol_id"].lower(), (e.get("mcn_id") or "").lower()):
        return 6
    if q in e["emails"] or q in e["chats"]:
        return 5
    if q == name:
        return 4
    if q in name:
        return 3
    if q in contacts.norm_channel(e["channel"]):
        return 2
    if any(q in a for a in e["emails"]) or (e.get("mcn") and q in e["mcn"].lower()):
        return 1
    return 0


def cmd_who(cfg, book, now, args) -> dict:
    """Read only: which KOL id goes with a name, an address, a chat account or a channel link, so a note or an item
    can be filed under the right one. Nothing is written."""
    query = clean.line(args.payload.get("text") or args.text, 100).strip()
    if len(query) < 2:
        return {"status": "error", "error": "要带 --text，写名字、邮箱、频道链接或聊天账号，至少两个字"}
    entries = who_entries(cfg)
    hits = sorted(((who_score(query, e), e) for e in entries), key=lambda x: (-x[0], x[1]["kol"]))
    found = [e for s, e in hits if s][:WHO_MAX]
    return {"status": "ok", "query": query, "matches": found, "more": max(0, sum(1 for s, _ in hits if s) - WHO_MAX),
            "sheet": "kol-mail" if conf.colleague(cfg) else "kol-sheet"}


def cmd_telegram(cfg, book, now, args) -> dict:
    """pair: a one-time code for /start; status: whether it is set up; test: one message to her; unpair."""
    what = (args.arg or "status").strip()
    t = cfg["telegram"]
    status = {"enabled": t["enabled"], "owner_id_set": isinstance(t["owner_id"], int) and t["owner_id"] > 0,
              "token": tg.has_token(), "paired": bool(tgbot.paired(book)),
              "paired_at": tgbot.state(book).get("paired_at", ""), "last_error": tgbot.state(book).get("last_error", {}),
              "ignored": tgbot.state(book).get("ignored", 0), "idle_seconds": tgbot.idle_seconds(),
              "in_hours": tgbot.in_hours(cfg, now)}
    if what == "status":
        return {"status": "ok", **status}
    if what == "pair":
        missing = [w for w, ok in (("config.json 里 telegram.enabled 要是 true", t["enabled"]),
                                   ("config.json 里要写 telegram.owner_id（主人 Telegram 的数字 ID）",
                                    status["owner_id_set"]),
                                   (f"要先把机器人 token 存成 {conf.DATA / tg.TOKEN_FILE_NAME}", status["token"]))
                   if not ok]
        if missing:
            return {"status": "error", "error": "；".join(missing)}
        code = tgbot.start_pairing(book, now)
        return {"status": "ok", "code": code, "minutes": tgbot.PAIR_MINUTES,
                "say": f"在 Telegram 里私聊你的机器人，发 /start {code}（{tgbot.PAIR_MINUTES} 分钟内有效），一分钟内会回你"}
    if what == "test":
        if not tgbot.ready(cfg, book):
            return {"status": "error", "error": "还没配对好", **status}
        tgbot.reply(book, now, "管家测试消息：能看到这条就说明提醒发得过来。")
        return {"status": "ok", **tgbot.dispatch(cfg, book, now)}
    if what == "unpair":
        tgbot.unpair(book)
        return {"status": "ok", "paired": False}
    return {"status": "error", "error": "telegram 只认 pair、status、test、unpair"}


def cmd_doctor(cfg) -> dict:
    """Read only, and before anything is opened: which copy runs, on what, and where it looks for each thing it
    needs, with what is found there. What a colleague sends back when something cannot be found."""
    import platform

    def place(path) -> dict:
        p = Path(path)
        return {"path": str(p), "there": p.exists()}
    backend = llm.backend_of(cfg)
    found = {b: llm.find(b) for b in conf.BACKENDS}
    problems = []
    if not backend:
        problems.append(llm.NOT_CHOSEN)
    elif not found[backend]:
        problems.append(f"选的是 {llm.LABEL[backend]}，但哪里都没找到它的命令行")
    if not Path(conf.KOL_MAIL_DATA).is_dir():
        problems.append("找不到 KOL Mail 的数据文件夹，桌宠、私信和总表快照都读不到")
    elif conf.colleague(cfg) and not Path(cfg["todo_sheet"]).is_file():
        problems.append("KOL Mail 还没存总表快照（todo_sheet.json）：在 KOL Mail 设置里连上自己的总表、对好列")
    return {"status": "ok" if not problems else "problems", "version": conf.VERSION, "problems": problems,
            "platform": sys.platform, "os": platform.platform(), "python": sys.version.split()[0],
            "python_path": sys.executable, "butler": str(conf.HOME), "user": str(conf.USER),
            "ai": {"backend": backend, "from": cfg["llm"].get("from", ""),
                   **{b: {"found": found[b], "looked": llm.looked(b)} for b in conf.BACKENDS}},
            "kol_mail_data": {"used": str(conf.KOL_MAIL_DATA),
                              "looked": [place(p) for p in conf.KOL_MAIL_DATAS]},
            "sheet": "kol-mail" if conf.colleague(cfg) else "kol-sheet",
            "todo_sheet": place(cfg["todo_sheet"]), "node": place(conf.NODE), "popo_cli": place(conf.POPO_JS),
            "config_errors": cfg["config_errors"],
            # what KOL Mail's to-do setting should say for this copy (the butler never writes it itself)
            "todo_command": [sys.executable, str(conf.HOME / "butler.py")]}


COMMANDS = {"tick": cmd_tick, "work": cmd_work, "list": cmd_list, "now": cmd_now, "add": cmd_add, "act": cmd_act,
            "notice": cmd_notice, "stats": cmd_stats, "digest": cmd_digest, "review": cmd_review, "setup": cmd_setup,
            "who": cmd_who, "telegram": cmd_telegram, "eval": cmd_eval, "dream": cmd_dream, "rules": cmd_rules,
            "doctor": cmd_doctor}


def main(argv: list[str] | None = None, now: dt.datetime | None = None, complete=None) -> int:
    ap = argparse.ArgumentParser(prog="butler.py")
    ap.add_argument("command", choices=sorted(COMMANDS))
    ap.add_argument("--nudge", type=int, default=0)
    ap.add_argument("--work", type=int, default=0)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--id", type=int)
    ap.add_argument("--action", default="")
    ap.add_argument("--arg", default="")
    ap.add_argument("--by", default="owner")
    ap.add_argument("--channel", default="")
    ap.add_argument("--kol", default="")
    ap.add_argument("--which", choices=sorted(WHICH), default="morning")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--title", default="")
    ap.add_argument("--line1", default="")
    ap.add_argument("--line2", default="")
    ap.add_argument("--text", default="")
    ap.add_argument("--stdin", action="store_true", help="read a JSON object with the arguments from standard input")
    args = ap.parse_args(argv)
    payload: dict = {}
    if args.stdin:
        try:
            payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig") or "{}")
        except ValueError:
            return emit({"status": "error", "error": "标准输入不是 JSON"})
        if not isinstance(payload, dict):
            return emit({"status": "error", "error": "标准输入要是一个对象"})
        for name in ("id", "action", "arg", "by", "channel", "kol", "title", "line1", "line2"):
            if name in payload and payload[name] is not None:
                setattr(args, name, int(payload[name]) if name == "id" else str(payload[name]))
    if args.text and "text" not in payload:
        payload["text"] = args.text
    args.payload = payload
    args.complete = complete or llm.complete
    cfg = conf.load()
    if args.command == "doctor":  # before the ledger is opened: it changes nothing, not even a backup
        try:
            return emit(cmd_doctor(cfg))
        except Exception as e:  # noqa: BLE001
            return emit({"status": "error", "version": conf.VERSION, "error": f"{type(e).__name__}: {e}"})
    book = lg.Ledger(guard.must_be_under(conf.DATA / "ledger.sqlite3"))
    try:
        now = now or dt.datetime.now()
        daily_backup(cfg, book, now)
        if args.command != "setup" and not llm.backend_of(cfg) and not args.stdin and interactive() \
                and not asked_lately(now):
            # the first time she runs it herself in a terminal, it asks which AI (in the background it never asks);
            # a question left unanswered, or a choice that did not work, is not asked again for a day
            said = cmd_setup(cfg, book, now, args)
            if said.get("status") != "ok":
                say(said.get("error", "") + f"。明天再问，想现在选就运行 {conf.PY} butler.py setup")
                note_asked(now)
            cfg = conf.load()
        return emit(COMMANDS[args.command](cfg, book, now, args))
    except Exception as e:  # noqa: BLE001  the caller always gets JSON back
        return emit({"status": "error", "error": f"{type(e).__name__}: {e}"})
    finally:
        book.close()


if __name__ == "__main__":
    sys.exit(main())
