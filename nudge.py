"""挑提醒：一次只提一件，隔一阵再提，一天有上限，主人说专注就闭嘴。这里没有模型，全是定死的规则。

每天只摆出几件（今天的计划），桌宠上的数字是计划里还剩几件，清完了再摆下一批。账上到期的事再多，她眼前也只有这几件。
主人自己欠的排在前面；对方欠的一天最多提两件；拿不准做没做过的，一天挑两件用是非题问她。"""

from __future__ import annotations

import datetime as dt
import re

import ledger as lg

WEIGHT = {"pay": 9, "promise": 8, "attr": 7, "reply": 7, "manual": 6, "review": 6, "contract": 6, "payee": 5, "brief": 5,
          "share": 5, "live": 4, "receipt": 3, "trail": 3, "aff": 3, "chase": 2, "fields": 4, "routine": 6, "inner": 7,
          "other": 2}
ASK_KINDS = ("pay", "promise", "reply", "contract", "share", "payee", "brief", "receipt")  # worth a yes/no question


def is_due(item: dict, now: dt.datetime) -> bool:
    moment = lg.due_moment(item["due"])
    return moment is not None and moment <= now


def snoozed(item: dict, now: dt.datetime) -> bool:
    until = lg.due_moment(item["snooze_until"])
    return until is not None and until > now


def overdue_days(item: dict, now: dt.datetime) -> int:
    """Working days gone by since the due date: due on Friday is one day late on Monday, not three."""
    moment = lg.due_moment(item["due"])
    if moment is None:
        return 0
    day, late = moment.date(), 0
    while day < now.date():
        day += dt.timedelta(days=1)
        late += day.weekday() < 5
    return late


def score(item: dict, now: dt.datetime, nagged: dict | None = None) -> float:
    return WEIGHT.get(item["kind"], 2) + min(overdue_days(item, now), 3) * 10 \
        - 4 * int((nagged or {}).get(str(item["id"]), 0))


def ready(book: lg.Ledger, now: dt.datetime, owner: str = "me", confidence: str = "sure") -> list[dict]:
    """Open, due and not put off."""
    return [i for i in book.items("open", owner=owner)
            if i["confidence"] == confidence and is_due(i, now) and not snoozed(i, now)]


def upcoming(cfg: dict, book: lg.Ledger, now: dt.datetime) -> list[dict]:
    """Hers, certain, not put off, and due within the next lead_workdays working days but not yet."""
    lead = max(0, int(cfg["nudge"]["lead_workdays"]))
    if not lead:
        return []
    horizon = dt.datetime.combine(lg.add_workdays(now.date(), lead), dt.time(23, 59))
    out = []
    for i in book.items("open", owner="me"):
        moment = lg.due_moment(i["due"])
        if i["confidence"] == "sure" and moment is not None and now < moment <= horizon and not snoozed(i, now):
            out.append(i)
    return sorted(out, key=lambda i: (i["due"], -score(i, now), i["id"]))


def plan(cfg: dict, book: lg.Ledger, now: dt.datetime) -> list[dict]:
    """Today's few: what was set out this morning and is still to do, plus anything written down today that is
    already due. When all of it is done (or put off), the next few are set out; when fewer than that are due, what
    falls due within the lead (nudge.lead_workdays) fills the gap, so nothing is first seen on its last day."""
    day = now.strftime("%Y-%m-%d")
    size = int(cfg["nudge"]["plan_size"])
    state = book.kv("plan") or {}
    kept = state.get("ids") or [] if state.get("day") == day else []
    live = {i["id"]: i for i in ready(book, now)}
    soon = {i["id"]: i for i in upcoming(cfg, book, now)}
    pool = {**soon, **live}
    ids = [i for i in kept if i in pool]
    if not ids:
        best = sorted(live.values(), key=lambda i: (-score(i, now), i["id"]))
        ids = [i["id"] for i in best[:size]]
        ids += [i for i in soon if i not in ids][:max(0, size - len(ids))]
    # what she (or a session) wrote down today, and this week's routine, join at once; what a review found waits
    ids += [i["id"] for i in live.values() if i["id"] not in ids and (
        (i["created"][:10] == day and i["source"] in ("manual", "session"))
        or (i["source"] == "routine" and i["due"][:10] == day))]
    if state.get("day") != day or kept != ids:
        book.set_kv("plan", {"day": day, "ids": ids})
    return [pool[i] for i in ids]


def badge(cfg: dict, book: lg.Ledger, now: dt.datetime) -> dict:
    """due: what is left of today's few (the number the pet carries); all_due: everything of hers that is due."""
    mine = [i for i in book.items("open", owner="me") if i["confidence"] == "sure"]
    return {"due": len(plan(cfg, book, now)), "open": len(mine), "all_due": len(ready(book, now))}


def today_state(book: lg.Ledger, now: dt.datetime) -> dict:
    state = book.kv("nag_day") or {}
    if state.get("day") != now.strftime("%Y-%m-%d"):
        state = {"day": now.strftime("%Y-%m-%d"), "count": 0, "last": "", "by_item": {}, "asks": 0, "chases": 0}
    return state


def focus_until(book: lg.Ledger, now: dt.datetime) -> dt.datetime | None:
    until = lg.due_moment(book.kv("focus_until") or "")
    return until if until and until > now else None


def top(cfg: dict, book: lg.Ledger, now: dt.datetime) -> dict | None:
    """The one thing to do now, whether or not it is time for a reminder."""
    todo = plan(cfg, book, now)
    return max(todo, key=lambda i: (score(i, now), -i["id"])) if todo else None


def questions(book: lg.Ledger, now: dt.datetime) -> list[dict]:
    """What to ask "was this done?" about: the kinds worth a question, and anything a review said was done without our
    own words to show for it (review.merge), whoever owes it."""
    out = []
    for owner in ("me", "them"):
        for i in ready(book, now, owner=owner, confidence="maybe"):
            if book.kv(f"disputed:{i['id']}") or (owner == "me" and i["kind"] in ASK_KINDS):
                out.append(i)
    return out


def pick(cfg: dict, book: lg.Ledger, now: dt.datetime, channel: str = "pet") -> dict | None:
    """The next reminder, or None when it is not time for one. Picking counts as reminding, and is written down
    (table shown) with where it went."""
    nc = cfg["nudge"]
    state = today_state(book, now)
    if focus_until(book, now) or state["count"] >= nc["max_per_day"]:
        return None
    last = lg.due_moment(state.get("last") or "")
    if last and now - last < dt.timedelta(minutes=nc["renag_minutes"]):
        return None
    seen = state["by_item"]
    fresh = lambda items: [i for i in items if not seen.get(str(i["id"]))]  # noqa: E731  not brought up today yet
    asks = fresh(sorted(questions(book, now), key=lambda i: (-score(i, now), i["id"])))
    mine = [i for i in plan(cfg, book, now) if int(seen.get(str(i["id"]), 0)) < nc["per_item_per_day"]]
    theirs = fresh(sorted(ready(book, now, owner="them"), key=lambda i: (-overdue_days(i, now), i["id"])))
    item, what = None, ""
    if asks and state["asks"] < nc["asks_per_day"] and (state["count"] % 3 == 1 or not mine):
        item, what = asks[0], "asks"       # a question now and then, between her own things
    elif mine:
        item = max(mine, key=lambda i: (score(i, now, seen), -i["id"]))
    elif theirs and state["chases"] < nc["chase_per_day"]:
        item, what = theirs[0], "chases"
    if item is None:
        return None
    item = book.nagged(item["id"], now)
    state["count"] += 1
    state["last"] = lg.stamp(now)
    seen[str(item["id"])] = int(seen.get(str(item["id"]), 0)) + 1
    if what:
        state[what] += 1
    book.set_kv("nag_day", state)
    out = bubble(cfg, item, now)
    book.add_shown(item["id"], now, channel, "ask" if item["confidence"] != "sure" else "nudge", out["seq"])
    return out


def bubble(cfg: dict, item: dict, now: dt.datetime) -> dict:
    who = item["kol"] or lg.KIND_NAMES.get(item["kind"], "随手记")
    late = overdue_days(item, now)
    prepared = item["prep_state"] == "ready"
    sticky = late >= 1 or item["nags"] >= cfg["nudge"]["sticky_after_nags"]
    if item["kind"] == "tune":  # a change the weekly look back proposes: hers to take or leave
        title, sticky = "管家想改一处规矩", False
        buttons = [{"id": "done", "label": "采纳"}, {"id": "drop", "label": "不要"}, {"id": "snooze", "label": "稍后"}]
    elif item["confidence"] != "sure" and item["owner"] == "them":  # did they hand it over? nobody can tell: ask
        title, sticky = f"对方给了吗 · {who}", False
        buttons = [{"id": "done", "label": "给了"}, {"id": "confirm", "label": "还没给"}, {"id": "drop", "label": "不用了"}]
    elif item["confidence"] != "sure":  # nobody can tell from the records whether this was done: ask
        title, sticky = f"做过了吗 · {who}", False
        buttons = [{"id": "done", "label": "做过了"}, {"id": "confirm", "label": "还没做"}, {"id": "drop", "label": "不用做"}]
    elif item["owner"] == "them":
        title = f"该跟进了 · {who}"
        buttons = [{"id": "open" if prepared else "help", "label": "看草稿" if prepared else "帮我起草"},
                   {"id": "snooze", "label": "再等等"}, {"id": "drop", "label": "不用了"}]
    else:
        ahead = (lg.due_moment(item["due"]).date() - now.date()).days if not is_due(item, now) and item["due"] else 0
        if late:
            title = f"拖了 {late} 天 · {who}"
        elif ahead > 0:  # set out ahead of time (nudge.lead_workdays)
            title = f"明天到期 · {who}" if ahead == 1 else f"{ahead} 天后到期 · {who}"
        else:
            title = f"今天要做 · {who}"
        buttons = [{"id": "done", "label": "做完了"}, {"id": "snooze", "label": "稍后"},
                   {"id": "open" if prepared else "help",
                    "label": "看备料" if prepared else "重新备料" if item["prep_state"] == "stale" else "帮我做"}]
    if prepared and item["confidence"] == "sure":
        line2 = "料备好了，点开就能看"
    elif item["prep_state"] == "stale" and item["confidence"] == "sure":
        line2 = "对方有新消息，这份料可能过时了"
    else:
        line2 = re.sub(r"\s+", " ", item["detail"])[:46]
    return {"seq": f"{item['id']}:{item['nags']}", "id": item["id"], "title": title, "line1": item["title"][:60],
            "line2": line2, "link": f"#todo={item['id']}", "buttons": buttons, "sticky": sticky}


# ---------------------------------------------------------------- notices (a summary is ready, something is prepared)

def notify(book: lg.Ledger, title: str, line1: str, line2: str = "", link: str = "#todo") -> dict:
    n = int(book.kv("notice_seq") or 0) + 1
    book.set_kv("notice_seq", n)
    notice = {"seq": f"n:{n}", "title": title[:40], "line1": line1[:80], "line2": line2[:80], "link": link,
              "buttons": [], "sticky": False}
    book.set_kv("notices", ((book.kv("notices") or []) + [notice])[-6:])
    return notice


def take_notices(book: lg.Ledger, limit: int = 1, now: dt.datetime | None = None, channel: str = "pet") -> list[dict]:
    waiting = book.kv("notices") or []
    if waiting:
        book.set_kv("notices", waiting[limit:])
        if now is not None:
            for n in waiting[:limit]:
                book.add_shown(0, now, channel, "notice", str(n.get("seq") or ""))
    return waiting[:limit]


# ---------------------------------------------------------------- "记一下 周三前给 leader 交方案"

DAY_WORDS = {"今天": 0, "今日": 0, "今晚": 0, "明天": 1, "明日": 1, "明早": 1, "后天": 2, "大后天": 3}
WEEK_CHARS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6,
              "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6}
NUMBERS = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _month_end(day: dt.date) -> dt.date:
    return (day.replace(day=1) + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)


def quick_due(text: str, now: dt.datetime) -> str:
    """The day a jotted note names, as a date; "" when it names none."""
    today = now.date()

    def this_year(month: int, day: int) -> str:
        try:
            found = dt.date(today.year, month, day)
        except ValueError:
            return ""
        if (today - found).days > 180:  # long past: next year's. Just past stays past (it is simply late)
            found = found.replace(year=today.year + 1)
        return found.isoformat()
    m = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", text)
    if m:
        try:
            return dt.date(int(m[1]), int(m[2]), int(m[3])).isoformat()
        except ValueError:
            pass
    # "11月30日", "11月30号", or "11-30 前": a bare "3-5" is as likely "three to five videos" as a date
    m = re.search(r"(?<!\d)(\d{1,2})月(\d{1,2})[日号]?", text) or \
        re.search(r"(?<![\d-])(\d{1,2})[-/](\d{1,2})(?=\s*(?:之前|以前|前|截止))", text)
    if m and this_year(int(m[1]), int(m[2])):
        return this_year(int(m[1]), int(m[2]))
    next_month = (today.replace(day=1) + dt.timedelta(days=32)).replace(day=1)
    if re.search(r"下个?月底", text):
        return _month_end(next_month).isoformat()
    if re.search(r"下个?月初", text):
        return next_month.isoformat()
    m = re.search(r"(下个?月)?(?<!\d)(\d{1,2})[号日]", text)
    if m:
        try:
            found = (next_month if m[1] else today).replace(day=int(m[2]))
            if not m[1] and found < today:
                found = next_month.replace(day=int(m[2]))
            return found.isoformat()
        except ValueError:
            pass
    for word in sorted(DAY_WORDS, key=len, reverse=True):
        if word in text:
            return (today + dt.timedelta(days=DAY_WORDS[word])).isoformat()
    m = re.search(r"(\d{1,2}|[一两二三四五六七八九十])\s*(天|周|个?星期|个?礼拜)\s*(?:之?[后内]|以[后内])", text)
    if m:
        n = int(m[1]) if m[1].isdigit() else NUMBERS[m[1]]
        return (today + dt.timedelta(days=n if m[2] == "天" else 7 * n)).isoformat()
    monday = today - dt.timedelta(days=today.weekday())
    m = re.search(r"(下下|下|本|这)?(?:周|星期|礼拜)([一二三四五六日天1-7])", text)
    if m:
        day = monday + dt.timedelta(days=WEEK_CHARS[m[2]] + {"下": 7, "下下": 14}.get(m[1] or "", 0))
        if not m[1] and day < today:  # "周三" said on a Thursday is next week's
            day += dt.timedelta(days=7)
        return day.isoformat()
    if re.search(r"(?:周|星期|礼拜)末前|这周内|本周内", text):
        return (monday + dt.timedelta(days=4)).isoformat()
    if re.search(r"下(?:周|星期|礼拜)", text):
        return (monday + dt.timedelta(days=7)).isoformat()
    if "月底" in text:
        return _month_end(today).isoformat()
    if "年底" in text:
        return dt.date(today.year, 12, 31).isoformat()
    return ""
