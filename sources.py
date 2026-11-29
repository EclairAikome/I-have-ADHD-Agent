"""管家读的东西，全部只读：KOL 总表（经 kol.py 的查询命令）、KOL Mail 的私信库、来信译文缓存、POPO 同步的状态。"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import zipfile
from pathlib import Path

import clean
import guard

ROW_FIELDS = "ID,KOL,项目,语言,阶段,意向,待办方,下一步,对方报价,方案/条件,进展摘要,备注,UID,AFF码,聊天账号,邮箱,更新时间"


class SourceError(Exception):
    pass


def _kol_py(cfg: dict, *args: str, timeout: int = 180) -> dict:
    """kol.py's read-only commands (list, get, bookings), through guard: nothing else can be asked of it."""
    try:
        code, out, err = guard.run_readonly("kol", args[0], list(args[1:]), timeout)
    except guard.Denied as e:
        raise SourceError(f"读总表被拦下：{e}") from None
    except OSError as e:
        raise SourceError(f"读总表失败（{type(e).__name__}）") from None
    try:
        data = json.loads(out.decode("utf-8", "replace"))
    except ValueError:
        raise SourceError(f"读总表失败：输出看不懂（退出码 {code}）") from None
    if not isinstance(data, dict):
        raise SourceError("总表返回的不是对象")
    return data


def sheet_rows(cfg: dict, stage: str, fields: str = ROW_FIELDS) -> list[dict]:
    return _kol_py(cfg, "list", "--stage", stage, "--fields", fields).get("rows") or []


def kol_detail(cfg: dict, kol_id: str, logs: int) -> tuple[dict, list[dict]]:
    """One KOL's whole row and the latest lines of 沟通记录, oldest first."""
    if not guard.KOL_ID.fullmatch(str(kol_id)):
        raise SourceError(f"达人编号不对：{str(kol_id)[:20]}")
    out = _kol_py(cfg, "get", "--id", kol_id, "--logs", str(logs))
    matches = out.get("matches") or []
    if not matches:
        raise SourceError(f"总表里找不到 {kol_id}")
    return matches[0], list(reversed(out.get("recent_logs") or []))


def bookings(cfg: dict) -> dict[str, list[dict]]:
    by_kol: dict[str, list[dict]] = {}
    for row in _kol_py(cfg, "bookings").get("rows") or []:
        by_kol.setdefault(str(row.get("ID") or ""), []).append(row)
    return by_kol


def popo_state(cfg: dict) -> tuple[set[str] | None, dict[str, str]]:
    """(the KOL ids already in the attribution sheet, when each deal was closed). None for the ids when the state
    cannot be read: nobody is said to be missing from a sheet that was not looked at."""
    try:
        state = json.loads(Path(cfg["popo_state"]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, {}
    attr = state.get("attr") if isinstance(state.get("attr"), dict) else {}
    closed = state.get("closed_on") if isinstance(state.get("closed_on"), dict) else {}
    return set(attr), {k: str(v) for k, v in closed.items()}


def popo_held(cfg: dict) -> dict[str, list[str]] | None:
    """KOL id -> the 建联表 columns still empty on the sheet (预计曝光K, 受众地区, 建联表报价), for the new KOLs the POPO
    sync holds back from 建联表 until all three are filled. None when the state cannot be read."""
    try:
        state = json.loads(Path(cfg["popo_state"]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    held = state.get("jianlian_held")
    if not isinstance(held, dict):
        return {}
    return {str(k): [f.strip() for f in str(v).split(",") if f.strip()][:5]
            for k, v in held.items() if guard.KOL_ID.fullmatch(str(k))}


def popo_ucids(cfg: dict) -> dict[str, str]:
    """Channel link -> YouTube channel id, as the POPO sync already found them."""
    try:
        state = json.loads(Path(cfg["popo_state"]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    ids = state.get("yt_ucid")
    return {str(k): str(v) for k, v in ids.items()} if isinstance(ids, dict) else {}


def _ro(path: str) -> sqlite3.Connection | None:
    if not Path(path).exists():
        return None
    db = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def chat_activity(cfg: dict) -> dict[str, dict]:
    """KOL id -> {"last": the newest private message's time (UTC ISO), "count": how many} over the linked chats."""
    db = _ro(cfg["chats_db"])
    if db is None:
        return {}
    try:
        rows = db.execute("SELECT c.kol_id AS k, MAX(m.at) AS last, COUNT(*) AS n FROM msg m JOIN conv c ON c.key=m.conv "
                          "WHERE c.kol_id IS NOT NULL AND c.kol_id!='' GROUP BY c.kol_id").fetchall()
        return {r["k"]: {"last": r["last"] or "", "count": r["n"]} for r in rows}
    except sqlite3.Error as e:  # KOL Mail changed its tables: say so, do not go on blind
        raise SourceError(f"读私信库失败：{e}")
    finally:
        db.close()


def chat_messages(cfg: dict, kol_id: str, limit: int) -> list[dict]:
    """The latest private messages with this KOL (Telegram and Discord), oldest first, as she and they wrote them."""
    db = _ro(cfg["chats_db"])
    if db is None:
        return []
    try:
        rows = db.execute("SELECT m.at, m.out, m.text, m.zh, c.channel FROM msg m JOIN conv c ON c.key=m.conv "
                          "WHERE c.kol_id=? ORDER BY m.at DESC LIMIT ?", (kol_id, limit)).fetchall()
    except sqlite3.Error as e:
        raise SourceError(f"读私信库失败：{e}")
    finally:
        db.close()
    return [{"at": r["at"], "mine": bool(r["out"]), "text": (r["text"] or "")[:700],
             "zh": (r["zh"] or "")[:500] if not r["out"] else "", "channel": r["channel"]} for r in reversed(rows)]


SENT_DAYS = 180
INDEX_MAX_BYTES = 20_000_000
# where a reply's quoted part starts. A line saying "… wrote:" in some language (the "On … <a@b>" before it may sit on
# the line above), a forwarded or original-message bar, a header block, an HTML quote
QUOTE_LINE = re.compile(
    r"(?:\b(?:wrote|schrieb|écrit|escribió|escreveu|ha scritto|schreef|napisał|написал\w*|писал\w*|yazdı|kirjoitti|"
    r"skrev|napsal|írta)|写道|寫道|書きました|のメッセージ|님이 작성|작성)[^\n]{0,200}[:：]\s*$"
    r"|^\s*-{2,}\s*(?:original message|forwarded message|ursprüngliche nachricht|weitergeleitete nachricht|"
    r"message d'origine|mensaje original|исходное сообщение|原始邮件|原始郵件|転送メッセージ|元のメッセージ)\s*-{2,}"
    r"|^\s*(?:from|de|von|от|发件人|寄件者|差出人|보낸 사람)\s*[:：]\s*\S"
    r"|^\s*_{8,}\s*$|<blockquote|<div class=\"gmail_quote|^\s*(?:on|am|le|el|em|il|op)\s.{4,200}<[^>@\s]+@[^>\s]+>\s*[:：]?\s*$",
    re.I | re.M)


def our_body(text: str, limit: int = 1500) -> str:
    """A mail she sent, without what it quotes of the other side: everything from the first sign of a quoted reply
    down (QUOTE_LINE), and any line starting with ">". HTML is reduced to its text first."""
    text = text or ""
    if re.search(r"<(?:html|body|div|p|br|blockquote)\b", text, re.I):
        cut = re.search(r"<blockquote|<div class=\"gmail_quote", text, re.I)
        text = text[:cut.start()] if cut else text
        text = re.sub(r"<br\s*/?>|</p>|</div>", "\n", text, flags=re.I)
        text = re.sub(r"<[^>]+>", "", text)
    lines = text.splitlines()
    for n, line in enumerate(lines):
        if QUOTE_LINE.search(line):
            # "On Mon, 25 Nov … <ana@example.com>" may stand on the line before "wrote:"
            start = n - 1 if n and re.match(r"\s*(?:on|am|le|el|em|il|op|在)\b", lines[n - 1], re.I) else n
            lines = lines[:start]
            break
    lines = [ln for ln in lines if not ln.lstrip().startswith(">")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()[:limit]


def addresses_of(field: str) -> set[str]:
    return {a.lower() for a in re.findall(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+", field or "")}


# an address on more than one sheet row (an agency's, one typed twice) tells nobody's mails apart: it is not used.
# Filled from the rows read_sheet sees; until then no address is used at all, only KOL Mail's own KOL id
_owners: dict[str, set[str]] = {}


def note_addresses(rows: list[dict]):
    _owners.clear()
    for r in rows:
        kid = str(r.get("ID") or "")
        for a in addresses_of(str(r.get("邮箱") or "")):
            _owners.setdefault(a, set()).add(kid)


def own_addresses(kol_id: str, field: str) -> set[str]:
    return {a for a in addresses_of(field) if _owners.get(a) == {kol_id}}


_sent_index: dict = {}


def sent_index(cfg: dict) -> dict[str, list[dict]]:
    """address -> [{at, subject, message_id}] of the mails in KOL Mail's "已发送" folders that went to that one address
    alone (a mail to several is nobody's in particular), from its index files: metadata only, the mail server is never
    asked. Read again only when a file changed."""
    folder = Path(cfg["mail_index"])
    try:
        files = sorted(folder.glob("account-*/*.json"))
        stamp_ = tuple((str(f), f.stat().st_mtime, f.stat().st_size) for f in files)
    except OSError:
        return {}
    if _sent_index.get("stamp") == stamp_:
        return _sent_index["by"]
    by: dict[str, list[dict]] = {}
    for f, (_, _, size) in zip(files, stamp_):
        if size > INDEX_MAX_BYTES:
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("box") != "已发送":
            continue
        for e in data.get("emails") or []:
            if not isinstance(e, dict):
                continue
            to = e.get("recipients")
            to = [to] if isinstance(to, str) else to if isinstance(to, list) else []
            found = {a for t in to for a in addresses_of(str(t))}
            if len(found) != 1:
                continue
            by.setdefault(found.pop(), []).append({"at": _local_stamp(str(e.get("date") or "")),
                                                   "subject": str(e.get("subject") or "")[:200],
                                                   "message_id": str(e.get("message_id") or "")})
    _sent_index.update({"stamp": stamp_, "by": by})
    return by


def _local_stamp(iso: str) -> str:
    try:
        moment = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return (moment.astimezone().replace(tzinfo=None) if moment.tzinfo else moment).strftime("%Y-%m-%d %H:%M")


def sent_mails(cfg: dict, kol_id: str, addresses: str, limit: int = 8) -> list[dict]:
    """The mails she sent this KOL, oldest first, newest `limit`: those KOL Mail sent itself with their text (its
    learning store keeps them 180 days; only time, channel, message id and text are read), and the others it only
    saw in the 已发送 folder, as "one was sent, its text is not on this computer". A mail filed under another KOL, or
    to an address that is not this KOL's alone, is never taken."""
    if not guard.KOL_ID.fullmatch(str(kol_id)):
        return []
    wanted = own_addresses(kol_id, addresses)
    out: list[dict] = []
    seen_ids: set[str] = set()
    db = _ro(cfg["learning_db"])
    if db is not None:
        try:
            since = (dt.datetime.now() - dt.timedelta(days=SENT_DAYS)).timestamp()
            sql = ("SELECT at, channel, message_id, sent_body FROM episodes WHERE sent_body!='' AND at>=? AND "
                   "(kol_id=?")
            args: list = [since, kol_id]
            if wanted:
                sql += (f" OR ((kol_id IS NULL OR kol_id='') AND address!='' AND "
                        f"lower(address) IN ({','.join('?' * len(wanted))}))")
                args += sorted(wanted)
            rows = db.execute(sql + ") ORDER BY at DESC LIMIT ?", (*args, limit)).fetchall()
        except sqlite3.Error as e:
            raise SourceError(f"读发信记录失败：{type(e).__name__}") from None
        finally:
            db.close()
        for r in rows:
            if r["message_id"]:
                seen_ids.add(str(r["message_id"]))
            out.append({"at": dt.datetime.fromtimestamp(float(r["at"])).strftime("%Y-%m-%d %H:%M"),
                        "channel": str(r["channel"] or ""), "body": our_body(r["sent_body"]), "subject": ""})
    index = sent_index(cfg) if wanted else {}
    horizon = (dt.datetime.now() - dt.timedelta(days=SENT_DAYS)).strftime("%Y-%m-%d")
    for a in wanted:
        for m in index.get(a, []):
            if (not m["message_id"] or m["message_id"] not in seen_ids) and m["at"] >= horizon:
                if m["message_id"]:
                    seen_ids.add(m["message_id"])
                out.append({"at": m["at"], "channel": "email", "body": "", "subject": m["subject"]})
    return sorted(out, key=lambda m: m["at"])[-limit:]


def last_sent_times(cfg: dict, rows: list[dict]) -> dict[str, str]:
    """KOL id -> when she last sent them a mail, as sent_mails would say it."""
    out = {}
    for r in rows:
        kid = str(r.get("ID") or "")
        if guard.KOL_ID.fullmatch(kid):
            mails = sent_mails(cfg, kid, str(r.get("邮箱") or ""), 1)
            if mails:
                out[kid] = mails[-1]["at"]
    return out


def mail_translations(cfg: dict, message_ids: list[str]) -> dict[str, str]:
    """Message-ID -> the Chinese translation KOL Mail made of a received mail (longer than the log's summary)."""
    ids = [m for m in message_ids if m]
    db = _ro(cfg["mail_cache_db"]) if ids else None
    if db is None:
        return {}
    try:
        marks = ",".join("?" * len(ids))
        rows = db.execute(f"SELECT message_id, body_zh FROM translations WHERE message_id IN ({marks})", ids).fetchall()
        return {r["message_id"]: (r["body_zh"] or "")[:900] for r in rows if r["body_zh"]}
    except sqlite3.Error:
        return {}
    finally:
        db.close()


def contract_sample(cfg: dict, limit: int = 6000) -> str:
    """The text of the newest contract in the contracts folder, as a pattern for the next one, with that other KOL's
    names, links, ids, amounts, dates and counts replaced by placeholders: only the structure and wording are lent."""
    folder = Path(cfg["contracts_dir"])
    try:
        files = sorted(folder.glob("*.docx"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return ""
    for path in files:
        try:
            with zipfile.ZipFile(path) as z:
                xml = z.read("word/document.xml").decode("utf-8", "replace")
        except (OSError, KeyError, zipfile.BadZipFile):
            continue
        text = re.sub(r"</w:p>", "\n", xml)
        text = re.sub(r"<[^>]+>", "", text)
        for a, b in (("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'")):
            text = text.replace(a, b)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        if text:
            # "Ana (AnaPlays) × YourShop Contract_20261127_v1": the names before the ×
            names = [n for n in re.split(r"[\s()（）_\-]+", path.stem.split("×")[0]) if n]
            return clean.redact_contract(text[:limit * 2], names)[:limit]
    return ""


def read_text(path: str, limit: int = 40000) -> str:
    try:
        return Path(path).read_text(encoding="utf-8-sig")[:limit]
    except OSError:
        return ""
