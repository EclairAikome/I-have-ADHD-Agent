"""账本：主人欠着的事、对方欠着的事，都在这一个 sqlite 里。

每条事项有一个稳定的 key（"K0662:pay"、"K1000:promise-send-contract"、"manual:8f3a…"），同一件事不管被发现几次
都只有一行。主人亲手标过“做完了”“不用做”的，自动判断永远不会再翻开。时间一律是本机时间的 "YYYY-MM-DD HH:MM"，
截止日可以只有日期。"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path

KINDS = ("aff", "attr", "share", "contract", "brief", "payee", "review", "live", "pay", "receipt", "trail",
         "chase", "promise", "reply", "manual", "fields", "routine", "inner", "other")
KIND_NAMES = {"aff": "联盟链接和 UID", "attr": "归因表登记", "share": "后台分成", "contract": "合同", "brief": "brief",
              "payee": "PayoutHub 收款", "review": "审片", "live": "核对上线", "pay": "付款", "receipt": "确认收款",
              "trail": "打款留痕", "chase": "跟进对方", "promise": "答应过的事", "reply": "待回复", "manual": "随手记",
              "fields": "建联表三项", "routine": "例行事", "inner": "内部交代", "other": "其他"}
STAMP = "%Y-%m-%d %H:%M"

SCHEMA = """
CREATE TABLE IF NOT EXISTS item (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    kol_id TEXT NOT NULL DEFAULT '',
    kol TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'other',
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT 'me',
    status TEXT NOT NULL DEFAULT 'open',
    due TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'sure',
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    closed TEXT NOT NULL DEFAULT '',
    closed_by TEXT NOT NULL DEFAULT '',
    close_note TEXT NOT NULL DEFAULT '',
    snooze_until TEXT NOT NULL DEFAULT '',
    nags INTEGER NOT NULL DEFAULT 0,
    last_nag TEXT NOT NULL DEFAULT '',
    prep_state TEXT NOT NULL DEFAULT '',
    prep TEXT NOT NULL DEFAULT '',
    prep_at TEXT NOT NULL DEFAULT '',
    prep_draft TEXT NOT NULL DEFAULT '',
    due_locked INTEGER NOT NULL DEFAULT 0,
    prep_zh TEXT NOT NULL DEFAULT '',
    prep_sig TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS item_open ON item (status, owner);
CREATE INDEX IF NOT EXISTS item_kol ON item (kol_id);
CREATE TABLE IF NOT EXISTS event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    what TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS event_at ON event (at);
CREATE TABLE IF NOT EXISTS note (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kol_id TEXT NOT NULL,
    at TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


BACKUP_NAME = re.compile(r"ledger-\d{4}-\d{2}-\d{2}\.sqlite3")


def _age_seconds(path: Path) -> float:
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return 0.0


def stamp(moment: dt.datetime) -> str:
    return moment.strftime(STAMP)


def parse_due(text: str) -> str:
    """A due date as the ledger keeps it: "YYYY-MM-DD" or "YYYY-MM-DD HH:MM"; anything else is no due date."""
    text = (text or "").strip().replace("T", " ").replace("/", "-")
    for fmt, size in ((STAMP, 16), ("%Y-%m-%d", 10)):
        try:
            return dt.datetime.strptime(text[:size], fmt).strftime(fmt)
        except ValueError:
            continue
    return ""


def due_moment(due: str) -> dt.datetime | None:
    """When a due date starts to count: a bare date counts from that morning."""
    if not due:
        return None
    try:
        if len(due) > 10:
            return dt.datetime.strptime(due, STAMP)
        return dt.datetime.strptime(due, "%Y-%m-%d")
    except ValueError:
        return None


def add_workdays(day: dt.date, n: int) -> dt.date:
    while n > 0:
        day += dt.timedelta(days=1)
        if day.weekday() < 5:
            n -= 1
    return day


class Ledger:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript(SCHEMA)
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(item)")}
        for column, kind in (("prep_draft", "TEXT NOT NULL DEFAULT ''"), ("due_locked", "INTEGER NOT NULL DEFAULT 0"),
                             ("prep_zh", "TEXT NOT NULL DEFAULT ''"), ("prep_sig", "TEXT NOT NULL DEFAULT ''")):
            if column not in have:  # a ledger made before the column existed
                self.db.execute(f"ALTER TABLE item ADD COLUMN {column} {kind}")
        self.db.commit()

    def close(self):
        self.db.close()

    def backup(self, folder: Path | str, day: str, keep: int) -> Path:
        """A whole copy of the ledger, one file a day; only the newest `keep` copies stay. The day's first copy is the
        one that stays: it is never written over, whoever asks again and however often."""
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"ledger-{day}.sqlite3"
        if not target.exists():
            part = folder / f"ledger-{day}.{uuid.uuid4().hex[:8]}.part"
            try:
                copy = sqlite3.connect(part)
                try:
                    self.db.backup(copy)  # sqlite's own copy: whole and consistent even while another process writes
                    copy.execute("PRAGMA journal_mode=DELETE")  # one file that stands alone, no -wal/-shm beside it
                    ok = copy.execute("PRAGMA integrity_check").fetchone()[0]
                finally:
                    copy.close()
                if ok != "ok":
                    raise sqlite3.DatabaseError(f"备份出来的文件没通过完整性检查：{ok}")
                try:
                    part.rename(target)  # on Windows this refuses to replace: another process's copy got there first
                except FileExistsError:
                    pass
            finally:
                part.unlink(missing_ok=True)
        self._tidy_backups(folder, target, keep)
        return target

    @staticmethod
    def _tidy_backups(folder: Path, today: Path, keep: int) -> None:
        """Old copies and what a crash left half-made go; a file that will not go (open elsewhere) is left for next time."""
        dated = sorted(p for p in folder.glob("ledger-*.sqlite3") if BACKUP_NAME.fullmatch(p.name) and p != today)
        stale = [p for p in folder.glob("ledger-*.part") if _age_seconds(p) > 3600]
        for old in dated[:max(0, len(dated) - (max(1, keep) - 1))] + stale:
            try:
                old.unlink(missing_ok=True)
            except OSError:
                continue

    # ---------------------------------------------------------------- reading

    @staticmethod
    def _dict(row) -> dict | None:
        return dict(row) if row is not None else None

    def get(self, item_id: int) -> dict | None:
        return self._dict(self.db.execute("SELECT * FROM item WHERE id=?", (item_id,)).fetchone())

    def by_key(self, key: str) -> dict | None:
        return self._dict(self.db.execute("SELECT * FROM item WHERE key=?", (key,)).fetchone())

    def items(self, status: str | None = "open", owner: str | None = None, kol_id: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM item WHERE 1=1", []
        for column, value in (("status", status), ("owner", owner), ("kol_id", kol_id)):
            if value is not None:
                sql += f" AND {column}=?"
                args.append(value)
        return [dict(r) for r in self.db.execute(sql + " ORDER BY due='' , due, id", args)]

    def closed_since(self, since: str, kol_id: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM item WHERE status!='open' AND closed>=?", [since]
        if kol_id is not None:
            sql += " AND kol_id=?"
            args.append(kol_id)
        return [dict(r) for r in self.db.execute(sql + " ORDER BY closed DESC", args)]

    def events(self, since: str, until: str = "9999") -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT e.*, i.title, i.kol, i.kind, i.owner, i.due FROM event e JOIN item i ON i.id=e.item_id "
            "WHERE e.at>=? AND e.at<? ORDER BY e.at", (since, until))]

    # ---------------------------------------------------------------- writing

    def _event(self, item_id: int, now: dt.datetime, what: str, note: str = ""):
        self.db.execute("INSERT INTO event (item_id, at, what, note) VALUES (?,?,?,?)",
                        (item_id, stamp(now), what, note[:500]))

    def create(self, now: dt.datetime, *, key: str = "", title: str, kind: str = "manual", kol_id: str = "",
               kol: str = "", detail: str = "", owner: str = "me", due: str = "", source: str = "manual",
               confidence: str = "sure") -> dict:
        key = key or f"manual:{uuid.uuid4().hex[:12]}"
        kind = kind if kind in KINDS else "other"
        cur = self.db.execute(
            "INSERT INTO item (key, kol_id, kol, kind, title, detail, owner, due, source, confidence, created, updated)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (key, kol_id, kol, kind, title.strip()[:200], detail.strip()[:1500], owner if owner in ("me", "them") else "me",
             parse_due(due), source, confidence if confidence in ("sure", "maybe") else "sure", stamp(now), stamp(now)))
        self._event(cur.lastrowid, now, "created", source)
        self.db.commit()
        return self.get(cur.lastrowid)

    def update(self, item_id: int, now: dt.datetime, **fields) -> dict:
        allowed = {"title", "detail", "owner", "due", "confidence", "kind", "kol", "kol_id", "due_locked"}
        fields = {k: v for k, v in fields.items() if k in allowed and v is not None}
        if "due" in fields:
            fields["due"] = parse_due(fields["due"])
        for field, limit in (("title", 200), ("detail", 1500), ("kol", 200)):
            if field in fields:
                fields[field] = str(fields[field]).strip()[:limit]
        current = self.get(item_id)
        changed = {k: v for k, v in fields.items() if current.get(k) != v}
        if changed:
            sets = ", ".join(f"{k}=?" for k in changed)
            self.db.execute(f"UPDATE item SET {sets}, updated=? WHERE id=?", (*changed.values(), stamp(now), item_id))
            for field in ("due", "confidence", "owner"):
                if field in changed:
                    self._event(item_id, now, field, f"{current[field] or '无'} → {changed[field] or '无'}")
            self.db.commit()
        return self.get(item_id)

    def finish(self, item_id: int, now: dt.datetime, by: str, note: str = "", status: str = "done") -> dict:
        """Close an item: done, or dropped (not needed). `by` is owner, review, sheet or session."""
        self.db.execute("UPDATE item SET status=?, closed=?, closed_by=?, close_note=?, snooze_until='', updated=? "
                        "WHERE id=?", (status, stamp(now), by, note[:500], stamp(now), item_id))
        self._event(item_id, now, status, f"{by}：{note}" if note else by)
        self.db.commit()
        return self.get(item_id)

    def reopen(self, item_id: int, now: dt.datetime, by: str, note: str = "") -> dict:
        self.db.execute("UPDATE item SET status='open', closed='', closed_by='', close_note='', updated=? WHERE id=?",
                        (stamp(now), item_id))
        self._event(item_id, now, "reopened", f"{by}：{note}" if note else by)
        self.db.commit()
        return self.get(item_id)

    def snooze(self, item_id: int, now: dt.datetime, until: dt.datetime) -> dict:
        self.db.execute("UPDATE item SET snooze_until=?, updated=? WHERE id=?", (stamp(until), stamp(now), item_id))
        self._event(item_id, now, "snoozed", stamp(until))
        self.db.commit()
        return self.get(item_id)

    def nagged(self, item_id: int, now: dt.datetime) -> dict:
        self.db.execute("UPDATE item SET nags=nags+1, last_nag=? WHERE id=?", (stamp(now), item_id))
        self._event(item_id, now, "nag")
        self.db.commit()
        return self.get(item_id)

    def set_prep(self, item_id: int, now: dt.datetime, state: str, text: str | None = None, draft: str = "",
                 zh: str = "", sig: str = "") -> dict:
        """text: everything prepared, for her eyes; draft: only the words meant for the other side (what "copy" takes);
        zh: a Chinese rendering of a foreign draft, made apart from it; sig: what the material looked like then."""
        if text is None:
            self.db.execute("UPDATE item SET prep_state=?, updated=? WHERE id=?", (state, stamp(now), item_id))
        else:
            self.db.execute("UPDATE item SET prep_state=?, prep=?, prep_draft=?, prep_zh=?, prep_sig=?, prep_at=?, "
                            "updated=? WHERE id=?", (state, text[:8000], draft[:4000], zh[:6000], sig, stamp(now),
                                                     stamp(now), item_id))
        self._event(item_id, now, "prep", state)
        self.db.commit()
        return self.get(item_id)

    # ---------------------------------------------------------------- what the owner told us about a KOL

    def add_note(self, kol_id: str, now: dt.datetime, text: str):
        if kol_id and text.strip():
            self.db.execute("INSERT INTO note (kol_id, at, text) VALUES (?,?,?)", (kol_id, stamp(now), text.strip()[:400]))
            self.db.commit()

    def notes(self, kol_id: str, limit: int = 20) -> list[dict]:
        rows = self.db.execute("SELECT at, text FROM note WHERE kol_id=? ORDER BY id DESC LIMIT ?", (kol_id, limit))
        return [dict(r) for r in rows][::-1]

    # ---------------------------------------------------------------- small state

    def kv(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return default

    def set_kv(self, key: str, value):
        self.db.execute("INSERT INTO kv (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, json.dumps(value, ensure_ascii=False)))
        self.db.commit()
