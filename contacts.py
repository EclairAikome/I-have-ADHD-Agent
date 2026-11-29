"""同事模式下认人。KOL Mail 存的总表快照里，每一行是一位达人；一格里的每个邮箱、每个聊天账号是联系方。

共用联系方的几行连成一个联系圈：一位达人两个邮箱写在两行，一个 MCN 的邮箱挂着几位达人，都自然成一圈。
复查按圈来，模型要把每件事分给圈里的某一位；“回这封信”这种说不清是谁的，挂在 MCN 本身。

纯计算，不读写任何文件。"""

from __future__ import annotations

import datetime as dt
import hashlib
import re

EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
CHAT = re.compile(r"(?<![a-z0-9])(tg|dc)\s*:\s*(\d{1,20})", re.I)
# a shared address at one of these is somebody's own mailbox: the MCN is called by its name before the "@"
WEBMAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
           "icloud.com", "me.com", "proton.me", "protonmail.com", "qq.com", "163.com", "126.com", "naver.com",
           "mail.ru", "yandex.ru", "gmx.de", "web.de", "aol.com"}
OURS = {"我方", "我们", "我", "己方", "本方", "自己", "me", "us", "we", "ours", "myturn", "our turn", "my turn"}
MAX_CONTACTS = 300  # addresses (and chat accounts) of one cluster that are looked up
NOT_YET = "未没不待无"  # "未谈成", "没签约": the word right before a dealt word turns it around


def emails_of(value) -> list[str]:
    out: list[str] = []
    for a in EMAIL.findall(str(value or "")):
        a = a.lower()
        if a not in out:
            out.append(a)
    return out


def chats_of(value) -> list[str]:
    out: list[str] = []
    # "tg:5550001(@name)": what is in brackets is the display name the other side chose, never an account
    for kind, num in CHAT.findall(re.sub(r"[(（][^)）]*[)）]", " ", str(value or ""))):
        token = f"{kind.lower()}:{num}"
        if token not in out:
            out.append(token)
    return out


def norm_channel(url: str) -> str:
    u = str(url or "").strip().lower()
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"^(?:www\.|m\.)", "", u)
    return u.split("?")[0].split("#")[0].rstrip("/")


def _hex(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]


def stage_of(raw: str, words: dict) -> str:
    """已谈成, 洽谈中 or 结束, from whatever the colleague's 阶段 column says (config.json stage_words)."""
    text = str(raw or "").strip().lower()
    if not text:
        return "洽谈中"
    if any(w and w.lower() in text for w in words.get("ended") or []):
        return "结束"
    for w in words.get("dealt") or []:
        w = (w or "").lower()
        at = text.find(w) if w else -1
        while at >= 0:
            if at == 0 or text[at - 1] not in NOT_YET:
                return "已谈成"
            at = text.find(w, at + 1)
    return "洽谈中"


def when_of(value: str) -> str:
    """The sheet's 最近联系时间 as "YYYY-MM-DD HH:MM", or "" when it is not a date."""
    text = str(value or "").strip()
    m = re.match(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[ T](\d{1,2}):(\d{2}))?", text)
    try:
        if m:
            y, mo, d, h, mi = (int(x) if x else 0 for x in m.groups())
            return dt.datetime(y, mo, d, h, mi).strftime("%Y-%m-%d %H:%M")
        if re.fullmatch(r"\d{5}(?:\.\d+)?", text):  # an Excel date number
            return (dt.datetime(1899, 12, 30) + dt.timedelta(days=float(text))).strftime("%Y-%m-%d %H:%M")
    except (ValueError, OverflowError):
        pass
    return ""


def members(rows: list[dict], words: dict) -> list[dict]:
    """The snapshot's rows as the butler's own rows (the names kol.py uses), each with a fixed C id: from the channel
    link, else the name and first address. Two rows that come out the same are told apart by their row number."""
    out = []
    for r in rows:
        emails = list(dict.fromkeys(e.lower() for e in r.get("emails") or [] if EMAIL.fullmatch(str(e))))
        chats = chats_of(r.get("chat"))
        name = str(r.get("name") or "").strip()
        first = (emails + chats)[:1]
        base = norm_channel(r.get("channel")) or ("|".join([name.lower(), *first]) if name or first else "")
        if not base:
            continue  # a row with nothing to know it by
        owner = str(r.get("owner") or "").strip()
        out.append({"_base": base, "_row": int(r.get("row") or 0), "_name": name, "_emails": emails, "_chats": chats,
                    "KOL": name or (emails[0] if emails else chats[0] if chats else ""),
                    "阶段": stage_of(r.get("stage"), words), "原阶段": str(r.get("stage") or ""),
                    "待办方": "我方" if owner.lower() in OURS else owner, "进展摘要": str(r.get("summary") or ""),
                    "方案/条件": str(r.get("terms") or ""), "频道链接": str(r.get("channel") or ""),
                    "聊天账号": str(r.get("chat") or ""), "邮箱": ", ".join(emails),
                    "更新时间": when_of(r.get("last_contact")), "项目": ""})
    count: dict[str, int] = {}
    for m in out:
        count[m["_base"]] = count.get(m["_base"], 0) + 1
    nth: dict[str, int] = {}
    for m in out:  # twins by the order they come in, so a row put in above them changes nothing
        nth[m["_base"]] = nth.get(m["_base"], 0) + 1
        m["ID"] = "C" + _hex(m["_base"] if count[m["_base"]] == 1 else f"{m['_base']}#{nth[m['_base']]}")
    return out


def public(m: dict) -> dict:
    """A member without the butler's own working keys (row number and the like), for telling whether it changed."""
    return {k: v for k, v in m.items() if not k.startswith("_")}


LATIN = re.compile(r"[a-z0-9 .'\-]+")


def names_in(name: str, text: str) -> bool:
    """Whether the text names this KOL: a Latin name as a whole word ("Ann" is not in "channel"), one of two letters
    only as it is written with its capital ("Ed", never "ed"); any other name of two characters or more as it is."""
    name, text = (name or "").strip(), text or ""
    if LATIN.fullmatch(name.lower()):
        if len(name) < 2:
            return False
        flags = re.I if len(name) >= 3 else 0
        return re.search(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", text, flags) is not None
    return len(name) >= 2 and name.lower() in text.lower()


def mcn_name(shared: list[str]) -> str:
    for c in shared:
        if "@" in c:
            local, domain = c.split("@", 1)
            return local if domain in WEBMAIL else domain
    return shared[0] if shared else ""


def clusters(rows: list[dict]) -> list[dict]:
    """Rows that share an address or a chat account, joined (one row alone is a cluster of one). Each:
    {"id": the one member's C id, or the M id of the MCN itself; "members"; "mcn_id"; "mcn"; "emails"; "chats";
     "shared": the contacts on two rows or more}. The M id comes from the shared contacts, so it stays the same as
    long as the agency writes from the same address."""
    parent = list(range(len(rows)))

    def top(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    first: dict[str, int] = {}
    for i, r in enumerate(rows):
        for c in r["_emails"] + r["_chats"]:
            if c in first:
                parent[top(i)] = top(first[c])
            else:
                first[c] = i
    groups: dict[int, list[dict]] = {}
    for i, r in enumerate(rows):
        groups.setdefault(top(i), []).append(r)
    out = []
    for group in groups.values():
        count: dict[str, int] = {}
        for r in group:
            for c in set(r["_emails"] + r["_chats"]):
                count[c] = count.get(c, 0) + 1
        shared = sorted(c for c, n in count.items() if n > 1)
        # however big an agency, what is asked of the stores about one cluster stays bounded
        emails = sorted({e for r in group for e in r["_emails"]})[:MAX_CONTACTS]
        chats = sorted({c for r in group for c in r["_chats"]})[:MAX_CONTACTS]
        mcn_id = "M" + _hex("|".join(shared)) if len(group) > 1 else ""
        out.append({"id": mcn_id or group[0]["ID"], "members": group, "mcn_id": mcn_id,
                    "mcn": mcn_name(shared) if mcn_id else "", "emails": emails, "chats": chats, "shared": shared})
    return out


def ids_of(cluster: dict) -> list[str]:
    return [m["ID"] for m in cluster["members"]] + ([cluster["mcn_id"]] if cluster["mcn_id"] else [])


def shown_name(cluster: dict, member: dict | None) -> str:
    """What the to-do list calls a member ("MCN 名 · 达人名"), or the MCN itself."""
    if member is None:
        return cluster["mcn"] or "MCN"
    return f"{cluster['mcn']} · {member['KOL']}" if cluster["mcn_id"] and cluster["mcn"] else member["KOL"]


def pick(cluster: dict, cap: int, hot: set[str], seen: list[str]) -> tuple[list[dict], list[str]]:
    """At most `cap` members for one review, and who has been looked at so far in this go-round ([] once everyone
    has been). The ones that matter now (a deal, her turn, something on the books, newest contact first) take at
    most half the places; the other half goes to those not looked at yet, in a fixed order, so nobody waits for ever
    however many become ones that matter."""
    group = cluster["members"]
    if len(group) <= cap:
        return list(group), []

    def recent(m: dict) -> str:
        return m["更新时间"] or ""
    first = sorted([m for m in group if m["阶段"] == "已谈成" or m["待办方"] == "我方" or m["ID"] in hot],
                   key=recent, reverse=True)[:cap // 2]
    others = sorted([m for m in group if m not in first], key=lambda m: m["ID"])
    done = set(seen) | {m["ID"] for m in first}
    unseen = [m for m in others if m["ID"] not in done]
    room = cap - len(first)
    turn = unseen[:room]
    if len(unseen) <= room:  # the last of them: the places left go to others, and the go-round is complete
        turn += [m for m in others if m not in turn][:room - len(turn)]
        return first + turn, []
    return first + turn, sorted(done | {m["ID"] for m in turn})
