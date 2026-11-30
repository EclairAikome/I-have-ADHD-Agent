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
         "chase", "promise", "reply", "manual", "fields", "routine", "inner", "tune", "other")
KIND_NAMES = {"aff": "联盟链接和 UID", "attr": "归因表登记", "share": "后台分成", "contract": "合同", "brief": "brief",
              "payee": "PayoutHub 收款", "review": "审片", "live": "核对上线", "pay": "付款", "receipt": "确认收款",
              "trail": "打款留痕", "chase": "跟进对方", "promise": "答应过的事", "reply": "待回复", "manual": "随手记",
              "fields": "建联表三项", "routine": "例行事", "inner": "内部交代", "tune": "管家改进提议",
              "other": "其他"}
CHANNELS = ("pet", "telegram")
# why a reminder was wrong, as she says it ("提醒错了")
WRONG_REASONS = ("已经做了", "不该我做", "时机不对", "太烦", "料不能用")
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
-- every reminder, question and notice put in front of her, and where
CREATE TABLE IF NOT EXISTS shown (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL DEFAULT 0,
    at TEXT NOT NULL,
    channel TEXT NOT NULL,
    kind TEXT NOT NULL,
    seq TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS shown_item ON shown (item_id, at);
CREATE INDEX IF NOT EXISTS shown_at ON shown (at);
-- what she pressed, tied to the reminder it answered (shown_id 0: pressed with nothing shown that day)
CREATE TABLE IF NOT EXISTS reaction (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shown_id INTEGER NOT NULL DEFAULT 0,
    item_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    action TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    who TEXT NOT NULL DEFAULT 'owner',
    channel TEXT NOT NULL DEFAULT '',
    minutes INTEGER NOT NULL DEFAULT -1
);
CREATE INDEX IF NOT EXISTS reaction_at ON reaction (at);
-- what is waiting for the next round of work: a follow-up come due, a check, a fresh preparation
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    kol_id TEXT NOT NULL DEFAULT '',
    item_id INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL DEFAULT '{}',
    created TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    tries INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    done TEXT NOT NULL DEFAULT '',
    dedupe TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS inbox_status ON inbox (status, id);
-- follow-ups a review set itself: on that day the KOL is looked at again, whatever else has changed
CREATE TABLE IF NOT EXISTS timer (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL DEFAULT 'follow',
    kol_id TEXT NOT NULL DEFAULT '',
    item_id INTEGER NOT NULL DEFAULT 0,
    why TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'waiting',
    created TEXT NOT NULL,
    fired TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS timer_due ON timer (status, at);
-- what is to be sent to her Telegram: sent by the next tick, tried again a few times
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    item_id INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL,
    buttons TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending',
    tries INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    sent TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS outbox_status ON outbox (status, id);
"""
EVAL_SCHEMA = """
-- each review as the model saw it: the raw material of the question bank (kept 30 days)
CREATE TABLE IF NOT EXISTS review_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    kol_id TEXT NOT NULL,
    rules_sig TEXT NOT NULL,
    material TEXT NOT NULL,
    verdicts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS review_log_kol ON review_log (kol_id, at);
-- one question: this material, and what the right verdict on this item was (as her own action showed)
CREATE TABLE IF NOT EXISTS eval_case (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created TEXT NOT NULL,
    kol_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    expect TEXT NOT NULL,
    listed INTEGER NOT NULL DEFAULT 0,
    origin TEXT NOT NULL UNIQUE,
    material TEXT NOT NULL,
    rules_sig TEXT NOT NULL DEFAULT '',
    last_ok INTEGER NOT NULL DEFAULT -1,
    last_got TEXT NOT NULL DEFAULT '',
    last_run TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS eval_run (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    week TEXT NOT NULL,
    what TEXT NOT NULL,
    rules_sig TEXT NOT NULL,
    stats TEXT NOT NULL
);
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
        reacted = {r["name"] for r in self.db.execute("PRAGMA table_info(reaction)")}
        if "by" in reacted and "who" not in reacted:  # a ledger made while the column was still called "by"
            self.db.execute('ALTER TABLE reaction RENAME COLUMN "by" TO who')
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

    def first_event_at(self) -> str:
        row = self.db.execute("SELECT MIN(at) AS at FROM event").fetchone()
        return str(row["at"] or "") if row else ""

    # ---------------------------------------------------------------- writing

    def _event(self, item_id: int, now: dt.datetime, what: str, note: str = ""):
        self.db.execute("INSERT INTO event (item_id, at, what, note) VALUES (?,?,?,?)",
                        (item_id, stamp(now), what, note[:500]))

    def log_event(self, item_id: int, now: dt.datetime, what: str, note: str = ""):
        self._event(item_id, now, what, note)
        self.db.commit()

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

    # ---------------------------------------------------------------- what was put in front of her, and what she did

    def add_shown(self, item_id: int, now: dt.datetime, channel: str, kind: str, seq: str = "") -> int:
        cur = self.db.execute("INSERT INTO shown (item_id, at, channel, kind, seq) VALUES (?,?,?,?,?)",
                              (int(item_id or 0), stamp(now), channel if channel in CHANNELS else "pet", kind, seq[:40]))
        self.db.commit()
        return cur.lastrowid

    def relabel_shown(self, item_id: int, day: str, channel: str):
        """A reminder meant for Telegram that could not go out and was shown on the pet instead."""
        row = self.last_shown(item_id, day)
        if row and channel in CHANNELS:
            self.db.execute("UPDATE shown SET channel=? WHERE id=?", (channel, row["id"]))
            self.db.commit()

    def last_shown(self, item_id: int, day: str) -> dict | None:
        return self._dict(self.db.execute("SELECT * FROM shown WHERE item_id=? AND at>=? ORDER BY id DESC LIMIT 1",
                                          (item_id, day + " 00:00")).fetchone())

    def react(self, item_id: int, now: dt.datetime, action: str, reason: str = "", by: str = "owner",
              channel: str = "") -> dict:
        """Her answer to an item, tied to the last time it was shown to her today (how long she took to answer)."""
        shown = self.last_shown(item_id, now.strftime("%Y-%m-%d"))
        minutes = -1
        if shown:
            moment = due_moment(shown["at"])
            minutes = max(0, int((now - moment).total_seconds() // 60)) if moment else -1
        cur = self.db.execute(
            "INSERT INTO reaction (shown_id, item_id, at, action, reason, who, channel, minutes) VALUES (?,?,?,?,?,?,?,?)",
            (shown["id"] if shown else 0, item_id, stamp(now), action[:20], reason[:40], by[:10],
             channel or (shown["channel"] if shown else ""), minutes))
        self.db.commit()
        return dict(self.db.execute("SELECT * FROM reaction WHERE id=?", (cur.lastrowid,)).fetchone())

    def shown_since(self, since: str, until: str = "9999") -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM shown WHERE at>=? AND at<? ORDER BY id", (since, until))]

    def reactions_since(self, since: str, until: str = "9999") -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT r.*, i.key, i.kol_id, i.kind, i.source, i.title FROM reaction r LEFT JOIN item i ON i.id=r.item_id "
            "WHERE r.at>=? AND r.at<? ORDER BY r.id", (since, until))]

    # ---------------------------------------------------------------- the inbox: what the next round of work takes first

    def inbox_put(self, now: dt.datetime, kind: str, dedupe: str, kol_id: str = "", item_id: int = 0,
                  payload: dict | None = None) -> bool:
        """False when the same event (dedupe) is already there, waiting or done."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO inbox (kind, kol_id, item_id, payload, created, dedupe) VALUES (?,?,?,?,?,?)",
            (kind, kol_id, int(item_id or 0), json.dumps(payload or {}, ensure_ascii=False), stamp(now), dedupe[:200]))
        self.db.commit()
        return cur.rowcount > 0

    def inbox_pending(self, limit: int = 50) -> list[dict]:
        rows = self.db.execute("SELECT * FROM inbox WHERE status='pending' ORDER BY id LIMIT ?", (limit,))
        return [{**dict(r), "payload": json.loads(r["payload"] or "{}")} for r in rows]

    def inbox_finish(self, event_id: int, now: dt.datetime, ok: bool, error: str = "", max_tries: int = 3):
        """Done, or tried once more; after max_tries failures it is given up (status failed)."""
        if ok:
            self.db.execute("UPDATE inbox SET status='done', done=?, error='' WHERE id=?", (stamp(now), event_id))
        else:
            self.db.execute("UPDATE inbox SET tries=tries+1, error=?, status=CASE WHEN tries+1>=? THEN 'failed' "
                            "ELSE 'pending' END, done=CASE WHEN tries+1>=? THEN ? ELSE '' END WHERE id=?",
                            (error[:200], max_tries, max_tries, stamp(now), event_id))
        self.db.commit()

    # ---------------------------------------------------------------- follow-ups a review set itself

    def set_follow(self, now: dt.datetime, kol_id: str, at: str, why: str) -> dict:
        """One waiting follow-up per KOL: a newer one takes the old one's place."""
        self.db.execute("UPDATE timer SET status='replaced' WHERE kind='follow' AND kol_id=? AND status='waiting'",
                        (kol_id,))
        cur = self.db.execute("INSERT INTO timer (kind, kol_id, why, at, created) VALUES ('follow',?,?,?,?)",
                              (kol_id, why[:200], at, stamp(now)))
        self.db.commit()
        return dict(self.db.execute("SELECT * FROM timer WHERE id=?", (cur.lastrowid,)).fetchone())

    def follows(self, kol_id: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM timer WHERE status='waiting'", []
        if kol_id is not None:
            sql += " AND kol_id=?"
            args.append(kol_id)
        return [dict(r) for r in self.db.execute(sql + " ORDER BY at", args)]

    def timers_due(self, now: dt.datetime) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM timer WHERE status='waiting' AND at<=? ORDER BY at",
                                                 (stamp(now),))]

    def timer_fired(self, timer_id: int, now: dt.datetime):
        self.db.execute("UPDATE timer SET status='fired', fired=? WHERE id=?", (stamp(now), timer_id))
        self.db.commit()

    # ---------------------------------------------------------------- the outbox: what goes to her Telegram

    def outbox_put(self, now: dt.datetime, kind: str, text: str, buttons: list | None = None, item_id: int = 0) -> int:
        cur = self.db.execute("INSERT INTO outbox (at, kind, item_id, text, buttons) VALUES (?,?,?,?,?)",
                              (stamp(now), kind, int(item_id or 0), text[:12000],
                               json.dumps(buttons or [], ensure_ascii=False)))
        self.db.commit()
        return cur.lastrowid

    def outbox_pending(self, limit: int = 5) -> list[dict]:
        rows = self.db.execute("SELECT * FROM outbox WHERE status='pending' ORDER BY id LIMIT ?", (limit,))
        return [{**dict(r), "buttons": json.loads(r["buttons"] or "[]")} for r in rows]

    def outbox_finish(self, row_id: int, now: dt.datetime, ok: bool, error: str = "", max_tries: int = 5):
        if ok:
            self.db.execute("UPDATE outbox SET status='sent', sent=?, error='' WHERE id=?", (stamp(now), row_id))
        else:
            self.db.execute("UPDATE outbox SET tries=tries+1, error=?, status=CASE WHEN tries+1>=? THEN 'failed' "
                            "ELSE 'pending' END WHERE id=?", (error[:200], max_tries, row_id))
        self.db.commit()

    def outbox_set_text(self, row_id: int, text: str):
        self.db.execute("UPDATE outbox SET text=? WHERE id=?", (text[:12000], row_id))
        self.db.commit()

    def outbox_drop_stale_kind(self, kind: str, before: str) -> int:
        """What waited too long to be worth sending (a reminder from hours ago) is given up."""
        cur = self.db.execute("UPDATE outbox SET status='stale' WHERE status='pending' AND kind=? AND at<?",
                              (kind, before))
        self.db.commit()
        return cur.rowcount


class EvalStore:
    """The question bank, kept apart from the ledger (it holds whole materials, private messages included, and the
    ledger is copied every day). data\\evals.sqlite3."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript(EVAL_SCHEMA)
        self.db.commit()

    def close(self):
        self.db.close()

    def log_review(self, now: dt.datetime, kol_id: str, rules_sig: str, material: str, verdicts: list[dict]) -> int:
        cur = self.db.execute("INSERT INTO review_log (at, kol_id, rules_sig, material, verdicts) VALUES (?,?,?,?,?)",
                              (stamp(now), kol_id, rules_sig, material, json.dumps(verdicts, ensure_ascii=False)))
        self.db.commit()
        return cur.lastrowid

    def logs(self, kol_id: str, until: str) -> list[dict]:
        """This KOL's reviews up to `until`, newest first."""
        rows = self.db.execute("SELECT * FROM review_log WHERE kol_id=? AND at<=? ORDER BY id DESC", (kol_id, until))
        return [{**dict(r), "verdicts": json.loads(r["verdicts"] or "[]")} for r in rows]

    def prune(self, before: str) -> int:
        cur = self.db.execute("DELETE FROM review_log WHERE at<?", (before,))
        self.db.commit()
        return cur.rowcount

    def add_case(self, now: dt.datetime, *, kol_id: str, item_key: str, title: str, expect: str, listed: bool,
                 origin: str, material: str, rules_sig: str) -> bool:
        cur = self.db.execute(
            "INSERT OR IGNORE INTO eval_case (created, kol_id, item_key, title, expect, listed, origin, material, rules_sig)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (stamp(now), kol_id, item_key, title[:200], expect, int(bool(listed)), origin, material, rules_sig))
        self.db.commit()
        return cur.rowcount > 0

    def cases(self, ids: list[int] | None = None) -> list[dict]:
        if ids is None:
            return [dict(r) for r in self.db.execute("SELECT * FROM eval_case ORDER BY id")]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        return [dict(r) for r in self.db.execute(f"SELECT * FROM eval_case WHERE id IN ({marks}) ORDER BY id",
                                                  [int(i) for i in ids])]

    def has_origin(self, origin: str) -> bool:
        return self.db.execute("SELECT 1 FROM eval_case WHERE origin=?", (origin,)).fetchone() is not None

    def set_result(self, case_id: int, now: dt.datetime, ok: bool, got: str):
        self.db.execute("UPDATE eval_case SET last_ok=?, last_got=?, last_run=? WHERE id=?",
                        (int(ok), got[:20], stamp(now), case_id))
        self.db.commit()

    def add_run(self, now: dt.datetime, week: str, what: str, rules_sig: str, stats: dict) -> int:
        cur = self.db.execute("INSERT INTO eval_run (at, week, what, rules_sig, stats) VALUES (?,?,?,?,?)",
                              (stamp(now), week, what, rules_sig, json.dumps(stats, ensure_ascii=False)))
        self.db.commit()
        return cur.lastrowid

    def runs(self, what: str = "baseline", limit: int = 8) -> list[dict]:
        rows = self.db.execute("SELECT * FROM eval_run WHERE what=? ORDER BY id DESC LIMIT ?", (what, limit))
        return [{**dict(r), "stats": json.loads(r["stats"] or "{}")} for r in rows]
