"""Telegram 机器人这一侧的规矩：只认主人，按钮和随手记怎么进账本，提醒和小结怎么排队发出去。联网只经 tg.py。

- 配对：butler.py telegram --arg pair 给一个 30 分钟有效的一次性口令。主人私聊机器人发 /start <口令>，而且发消息的
  人的数字 ID 等于 config.json 的 telegram.owner_id，才记下这个聊天。之后只认这个聊天里她本人的消息和按钮，
  别人的一律丢掉（只记个数，不记内容）。
- 走哪边：工作日 telegram.hours 之间、离开电脑 telegram.away_minutes 分钟以上，提醒走 Telegram，桌宠那边这一轮不出。
  人在电脑前照旧走桌宠。下班后只发收工小结（开工、收工小结两边都发）。她发来的命令和随手记什么时候都回。
- 发出去的东西先进 outbox，tick 一次最多发几条，发不出的重试；提醒放了三小时还没发出去就不发了。"""

from __future__ import annotations

import datetime as dt
import re
import secrets

import clean
import idle
import ledger as lg
import tg

PAIR_MINUTES = 30
STALE_HOURS = {"nudge": 3, "notice": 3, "reply": 1}  # what is no longer worth sending after this long
SEND_PER_TICK = 4
CALLBACK = re.compile(r"(a|w|W):([0-9]{1,9})(?::([a-z]{2,10}|[0-9]))?")
ACTIONS = {"done", "drop", "snooze", "help", "confirm", "open"}
HELP = ("我是管家。你离开电脑时提醒会发到这里。\n"
        "直接发一句话就记一件事（比如“周三前给 Ana 发合同”）。\n"
        "/now 现在该做的那一件\n/list 今天那几件\n/focus 60 专注一小时不提醒\n/unfocus 取消专注")


def state(book: lg.Ledger) -> dict:
    return book.kv("tg") or {}


def paired(book: lg.Ledger) -> int:
    s = state(book)
    chat = s.get("chat")
    return chat if isinstance(chat, int) and not isinstance(chat, bool) and chat else 0


def ready(cfg: dict, book: lg.Ledger) -> bool:
    t = cfg["telegram"]
    return bool(t["enabled"]) and isinstance(t["owner_id"], int) and t["owner_id"] > 0 and bool(paired(book))


def in_hours(cfg: dict, now: dt.datetime) -> bool:
    start, end = cfg["telegram"]["hours"]
    return now.weekday() < 5 and start <= now.strftime("%H:%M") < end


def away(cfg: dict, book: lg.Ledger, now: dt.datetime, idle_seconds: float | None) -> bool:
    """Working hours, the bot paired, and nobody at the keyboard for long enough."""
    if not ready(cfg, book) or not in_hours(cfg, now) or idle_seconds is None:
        return False
    return idle_seconds >= 60 * int(cfg["telegram"]["away_minutes"])


def idle_seconds() -> float | None:
    return idle.seconds()


# ---------------------------------------------------------------- pairing

def start_pairing(book: lg.Ledger, now: dt.datetime) -> str:
    code = f"{secrets.randbelow(900000) + 100000}"
    s = state(book)
    s["pair"] = {"code": code, "until": lg.stamp(now + dt.timedelta(minutes=PAIR_MINUTES))}
    book.set_kv("tg", s)
    return code


def unpair(book: lg.Ledger):
    s = state(book)
    s.pop("chat", None)
    s.pop("pair", None)
    book.set_kv("tg", s)


# ---------------------------------------------------------------- what goes out

def keyboard(rows: list[list[tuple[str, str]]]) -> dict:
    return {"inline_keyboard": [[{"text": label, "callback_data": data[:64]} for label, data in row] for row in rows]}


def nudge_message(book: lg.Ledger, bubble: dict) -> tuple[str, dict]:
    """A reminder as Telegram shows it: her full words (the pet only has room for a few), the pet's buttons, and
    "提醒错了"."""
    item = book.get(bubble["id"]) or {}
    lines = [bubble["title"], item.get("title") or bubble["line1"]]
    detail = re.sub(r"\s+", " ", str(item.get("detail") or "")).strip()
    if item.get("kind") == "tune":  # a proposal is taken or left on all its words, never on a cut of them
        lines.append(str(item.get("detail") or ""))
    elif item.get("prep_state") == "ready":
        lines.append("料备好了，点“看备料”就发过来")
    elif detail:
        lines.append(detail[:300])
    if item.get("due"):
        lines.append(f"截止 {item['due']}")
    buttons = [(b["label"], f"a:{bubble['id']}:{b['id']}") for b in bubble["buttons"]]
    rows = [buttons, [("提醒错了", f"W:{bubble['id']}")]] if item.get("kind") != "tune" else [buttons]
    return "\n".join(l for l in lines if l), keyboard(rows)


def queue_nudge(book: lg.Ledger, now: dt.datetime, bubble: dict) -> int:
    text, markup = nudge_message(book, bubble)
    return book.outbox_put(now, "nudge", text, [markup], item_id=bubble["id"])


def queue_notice(book: lg.Ledger, now: dt.datetime, notice: dict) -> int:
    text = "\n".join(x for x in (notice.get("title"), notice.get("line1"), notice.get("line2")) if x)
    return book.outbox_put(now, "notice", text)


def queue_digest(book: lg.Ledger, now: dt.datetime, title: str, headline: str, body: str) -> int:
    return book.outbox_put(now, "digest", f"{title}\n{headline}\n\n{body}")


def reply(book: lg.Ledger, now: dt.datetime, text: str, markup: dict | None = None) -> int:
    return book.outbox_put(now, "reply", text, [markup] if markup else [])


def dispatch(cfg: dict, book: lg.Ledger, now: dt.datetime) -> dict:
    """Send what is waiting. Off hours only summaries and answers to her go out. Returns what was sent and the item
    ids of reminders that could not go (the pet shows those instead)."""
    out = {"sent": 0, "failed_nudges": [], "errors": []}
    chat = paired(book)
    if not ready(cfg, book):
        return out
    for kind, hours in STALE_HOURS.items():
        book.outbox_drop_stale_kind(kind, lg.stamp(now - dt.timedelta(hours=hours)))
    hours_ok = in_hours(cfg, now)
    for row in book.outbox_pending(SEND_PER_TICK * 2):
        if out["sent"] >= SEND_PER_TICK:
            break
        if row["kind"] in ("nudge", "notice") and not hours_ok:
            continue
        parts = tg.split(row["text"])
        sent_parts = 0
        try:
            for n, part in enumerate(parts):
                params = {"chat_id": chat, "text": part, "disable_web_page_preview": True}
                if row["buttons"] and n == len(parts) - 1:
                    params["reply_markup"] = row["buttons"][0]
                tg.call("sendMessage", params, allowed_chat=chat)
                sent_parts += 1
            book.outbox_finish(row["id"], now, True)
            out["sent"] += 1
        except tg.TgError as e:
            if sent_parts:  # what went out already is not sent twice: only the rest is tried again
                book.outbox_set_text(row["id"], "\n".join(parts[sent_parts:]))
            book.outbox_finish(row["id"], now, False, str(e), max_tries=1 if row["kind"] == "nudge" else 5)
            out["errors"].append(str(e))
            if row["kind"] == "nudge":
                out["failed_nudges"].append(row["item_id"])
            break  # Telegram unreachable now: the rest waits for the next tick
    if out["errors"]:
        s = state(book)
        s["last_error"] = {"at": lg.stamp(now), "error": out["errors"][-1][:200]}
        book.set_kv("tg", s)
    return out


# ---------------------------------------------------------------- what comes in

def _owner_message(cfg: dict, book: lg.Ledger, msg: dict) -> bool:
    who = (msg.get("from") or {}).get("id")
    chat = (msg.get("chat") or {})
    return who == cfg["telegram"]["owner_id"] and chat.get("type") == "private" and chat.get("id") == paired(book)


def poll(cfg: dict, book: lg.Ledger, now: dt.datetime, handlers: dict) -> dict:
    """Read what came to the bot since last time and act on hers. handlers: act(item_id, action, arg) -> dict,
    add(text) -> dict, now() -> dict | None, plan() -> list[dict], focus(minutes) -> dict."""
    out = {"read": 0, "ignored": 0, "errors": []}
    t = cfg["telegram"]
    if not t["enabled"] or not isinstance(t["owner_id"], int) or t["owner_id"] <= 0:
        return out
    s = state(book)
    try:
        updates = tg.call("getUpdates", {"offset": int(s.get("offset") or 0), "timeout": 0, "limit": 20,
                                         "allowed_updates": ["message", "callback_query"]})
    except tg.TgError as e:
        out["errors"].append(str(e))
        return out
    for u in updates if isinstance(updates, list) else []:
        if not isinstance(u, dict) or not isinstance(u.get("update_id"), int):
            continue
        s = state(book)
        s["offset"] = u["update_id"] + 1
        book.set_kv("tg", s)
        out["read"] += 1
        try:
            if isinstance(u.get("message"), dict):
                if not _message(cfg, book, now, u["message"], handlers):
                    out["ignored"] += 1
            elif isinstance(u.get("callback_query"), dict):
                if not _callback(cfg, book, now, u["callback_query"], handlers):
                    out["ignored"] += 1
        except Exception as e:  # noqa: BLE001  one odd update never stops the rest
            out["errors"].append(f"{type(e).__name__}: {e}"[:200])
    if out["ignored"]:
        s = state(book)
        s["ignored"] = int(s.get("ignored") or 0) + out["ignored"]
        book.set_kv("tg", s)
    return out


def _message(cfg: dict, book: lg.Ledger, now: dt.datetime, msg: dict, handlers: dict) -> bool:
    text = clean.line(msg.get("text") or "", 500).strip()
    who = (msg.get("from") or {}).get("id")
    chat = msg.get("chat") or {}
    if not paired(book):  # only the pairing message counts, from her, with today's code
        s = state(book)
        pair = s.get("pair") or {}
        until = lg.due_moment(str(pair.get("until") or ""))
        if pair.get("code") and until and now <= until and text == f"/start {pair['code']}" \
                and who == cfg["telegram"]["owner_id"] and chat.get("type") == "private" \
                and isinstance(chat.get("id"), int):
            s.update({"chat": chat["id"], "paired_at": lg.stamp(now)})
            s.pop("pair", None)
            book.set_kv("tg", s)
            reply(book, now, "配对好了。以后你离开电脑时，提醒会发到这里。\n\n" + HELP)
            return True
        return False
    if not _owner_message(cfg, book, msg):
        return False
    if not text:
        reply(book, now, "只看得懂文字。")
        return True
    if text in ("/start", "/help"):
        reply(book, now, HELP)
    elif text == "/now":
        item = handlers["now"]()
        reply(book, now, f"现在先做：{item['title']}" + (f"（{item['kol']}）" if item.get("kol") else "")
              if item else "现在没有要做的。")
    elif text == "/list":
        items = handlers["plan"]()
        reply(book, now, "今天这几件：\n" + "\n".join(f"{n}. {i['title']}" + (f"（{i['kol']}）" if i["kol"] else "")
                                                  for n, i in enumerate(items, 1)) if items else "今天那几件都清了。")
    elif text.startswith("/focus"):
        m = re.fullmatch(r"/focus(?:\s+([0-9]{1,3}))?", text)
        minutes = int(m[1]) if m and m[1] else 60
        handlers["focus"](minutes)
        reply(book, now, f"好，{minutes} 分钟内不提醒。")
    elif text == "/unfocus":
        handlers["focus"](0)
        reply(book, now, "好，恢复提醒。")
    elif text.startswith("/"):
        reply(book, now, "不认识这个命令。\n\n" + HELP)
    else:
        res = handlers["add"](text)
        item = res.get("item") or {}
        reply(book, now, f"记下了：{item.get('title', text)}" + (f"，截止 {item['due']}" if item.get("due") else "")
              if res.get("status") == "ok" else f"没记上：{res.get('error', '')}")
    return True


def _callback(cfg: dict, book: lg.Ledger, now: dt.datetime, cq: dict, handlers: dict) -> bool:
    msg = cq.get("message") or {}
    if not paired(book) or (cq.get("from") or {}).get("id") != cfg["telegram"]["owner_id"] \
            or (msg.get("chat") or {}).get("id") != paired(book):
        return False
    chat = paired(book)
    m = CALLBACK.fullmatch(str(cq.get("data") or ""))
    answer = "没看懂这个按钮"
    if m:
        kind, item_id, extra = m[1], int(m[2]), m[3]
        item = book.get(item_id)
        if item is None:
            answer = "账上没有这一条了"
        elif kind == "W":  # which way it was wrong
            rows = [[(r, f"w:{item_id}:{n}")] for n, r in enumerate(lg.WRONG_REASONS)]
            reply(book, now, f"“{item['title']}”这条提醒哪里不对？", keyboard(rows))
            answer = "选一个原因"
        elif kind == "w" and extra is not None and extra.isdigit() and int(extra) < len(lg.WRONG_REASONS):
            reason = lg.WRONG_REASONS[int(extra)]
            day = now.strftime("%Y-%m-%d") + " 00:00"
            if any(r["item_id"] == item_id and r["action"] == "wrong" and r["reason"] == reason
                   for r in book.reactions_since(day)):
                answer = "这条已经记过了"  # the same button pressed twice counts once
            else:
                res = handlers["act"](item_id, "wrong", reason)
                answer = "记下了，周一复盘时会看" if res.get("status") == "ok" else res.get("error", "没记上")[:180]
        elif kind == "a" and extra in ACTIONS:
            if extra == "open":
                if item["prep_state"] == "ready":
                    text = item["prep"] + (f"\n\n【草稿的中文】\n{item['prep_zh']}" if item["prep_zh"] else "")
                    reply(book, now, f"{item['title']} 的备料：\n\n{text}")
                    answer = "发过去了"
                else:
                    answer = "料还没备好"
            else:
                res = handlers["act"](item_id, extra, "")
                if res.get("status") != "ok":
                    answer = res.get("error", "没办成")[:180]
                else:
                    answer = {"done": "记了做完", "drop": "记了不用做", "snooze": "过一阵再提", "confirm": "记了还没做",
                              "help": "好，下一轮（十分钟内）开始备，备好了点这条提醒的“看备料”"}[extra]
                    if item["kind"] == "tune":
                        answer = "采纳了，已经改好" if extra == "done" else "好，不改" if extra == "drop" else answer
                    try:  # the buttons go, so the same message cannot be pressed twice
                        if isinstance(msg.get("message_id"), int):
                            tg.call("editMessageReplyMarkup", {"chat_id": chat, "message_id": msg["message_id"],
                                                               "reply_markup": {"inline_keyboard": []}},
                                    allowed_chat=chat)
                    except tg.TgError:
                        pass
    try:
        tg.call("answerCallbackQuery", {"callback_query_id": str(cq.get("id") or ""), "text": answer[:190]})
    except tg.TgError:
        pass
    return True
