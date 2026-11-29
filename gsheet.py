"""读 结算表（POPO 在线文档“KOL结算”页）给付款类的事销账。开关 gsheet.enabled，默认关。

只经 guard 跑 popo-cli 的 doc_execute_table，命令只有 workbook.getFullData（找页卡）和 sheet.batchGetCells（分块读格子）
两种只读的，文档 ID 是 conf.GSHEET_DOC 常量。不复用别的带写方法或什么命令都放行的 POPO 封装。

表里的字不进提示词，也不进账本：只解析 A 日期、J 供应商（只拿来和总表 KOL 名字逐字比对）、O 发放时间、R 确认收款有没有
填。对不上人、或者对上多人，就什么都不做。只看最近 60 天的行。
- 发放时间有值、这位只有一条没了结的“付款”：销掉它，closed_by 记 sheet，备注写第几行和发放时间。
- 确认收款为空：挂一条“问对方收到款没有”；有值：销掉它。
- 行在而发放时间为空：在付款那条的出处里补“已填 结算表，等财务打款”。"""

from __future__ import annotations

import datetime as dt
import json
import re
import time

import conf
import guard
import ledger as lg
import review

COLS = 20          # A..T
BLOCK = 100        # rows per batchGetCells
MAX_ROWS = 1000    # a page longer than this is not this page
DEADLINE = 600     # seconds for one whole read
A, F, J, O, R = 0, 5, 9, 14, 17
DATE = re.compile(r"\s*(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\s*")


class SheetError(Exception):
    pass


def call(command: dict, timeout: int = 150) -> dict:
    try:
        code, out, _ = guard.run_readonly("popo", "doc_execute_table",
                                          [f"docId={conf.GSHEET_DOC}", "command=" + json.dumps(command)], timeout)
    except guard.Denied as e:
        raise SheetError(f"读结算表被拦下：{e}") from None
    except OSError as e:
        raise SheetError(f"读结算表失败（{type(e).__name__}）") from None
    try:
        data = json.loads(out.decode("utf-8", "replace"))
        inner = data["data"]["data"]["data"]
    except (ValueError, KeyError, TypeError):
        raise SheetError(f"结算表的回答看不懂（退出码 {code}）") from None
    if not data.get("ok") or not isinstance(inner, dict) or inner.get("status") != 1 or not isinstance(inner.get("data"), dict):
        raise SheetError("POPO 没让读结算表")
    return inner["data"]


def as_date(value) -> str:
    """A cell that holds a date and nothing else (a time after it is fine): "预计 2027-01-05 发放" is no date."""
    m = DATE.fullmatch(str(value or ""))
    if not m:
        return ""
    try:
        return dt.date(int(m[1]), int(m[2]), int(m[3])).isoformat()
    except ValueError:
        return ""


def read_rows() -> list[dict]:
    """The page's rows as {"n": its row number as people see it, "date", "who", "paid", "confirmed"}; nothing else."""
    sheets = call({"type": "workbook.getFullData", "payload": {}}).get("sheets") or []
    page = next((s for s in sheets if isinstance(s, dict) and s.get("title") == conf.GSHEET_PAGE), None)
    if page is None:
        raise SheetError("结算表里找不到“KOL结算”页")
    sheet_id, count = str(page.get("sheetId") or ""), int(page.get("rowCount") or 0)
    if not re.fullmatch(r"[0-9a-f]{1,40}", sheet_id) or not 0 < count <= MAX_ROWS:
        raise SheetError("结算表的页卡信息不对")
    cells: dict[int, dict[int, str]] = {}
    started = time.monotonic()
    for start in range(1, count, BLOCK):  # row 0 is the header
        if time.monotonic() - started > DEADLINE:
            raise SheetError("读结算表太久了，这一轮先不读")
        got = call({"type": "sheet.batchGetCells", "payload": {"sheetId": sheet_id, "row": start, "col": 0,
                                                                "rowCount": min(BLOCK, count - start), "colCount": COLS}})
        for c in got.get("cells") or []:
            if isinstance(c, dict) and isinstance(c.get("row"), int) and isinstance(c.get("col"), int):
                cells.setdefault(c["row"], {})[c["col"]] = str(c.get("value") if c.get("value") is not None else "")
    rows = []
    for r, vals in sorted(cells.items()):
        who = re.sub(r"\s+", " ", vals.get(J, "")).strip()
        if not who:
            continue
        rows.append({"n": r + 1, "date": as_date(vals.get(A)), "who": who, "paid": as_date(vals.get(O)),
                     "confirmed": bool(vals.get(R, "").strip())})
    return rows


def apply(cfg: dict, book: lg.Ledger, rows: list[dict], kols: list[dict], now: dt.datetime) -> dict:
    """What the rows settle, for the KOLs whose sheet name is exactly the row's 供应商 (and nobody else's)."""
    stats = {"paid": 0, "receipt": 0, "confirmed": 0, "waiting": 0, "skipped": 0}
    by_name: dict[str, list[dict]] = {}
    for k in kols:
        name = str(k.get("KOL") or "").strip()
        if name:
            by_name.setdefault(name, []).append(k)
    since = (now.date() - dt.timedelta(days=int(cfg["gsheet"]["days"]))).isoformat()
    used = [str(u) for u in (book.kv("gsheet:used") or []) if isinstance(u, str)]
    for row in rows:
        if not row["date"] or row["date"] < since:
            continue
        match = by_name.get(row["who"]) or []
        if len(match) != 1:
            stats["skipped"] += 1
            continue
        kid, name = str(match[0].get("ID") or ""), str(match[0].get("KOL") or "")
        if not guard.KOL_ID.fullmatch(kid):
            continue
        pays = [i for i in book.items("open", kol_id=kid) if i["kind"] == "pay"]
        paid = row["paid"] if row["paid"] and row["paid"] <= now.date().isoformat() else ""  # a date to come is not paid
        mark = f"{row['who']}|{row['date']}|{paid}"
        if paid:
            # a row settles one payment, once, and only one that was owed before the money went out
            if len(pays) == 1 and mark not in used and pays[0]["created"][:10] <= paid:
                book.finish(pays[0]["id"], now, "sheet", f"结算表第 {row['n']} 行，发放时间 {paid}")
                used.append(mark)
                stats["paid"] += 1
            key = f"{kid}:receipt-{paid}"
            have = book.by_key(key)
            if not row["confirmed"] and have is None:
                book.create(now, key=key, title="问对方收到款没有", kind="receipt", kol_id=kid, kol=name,
                            detail=f"结算表第 {row['n']} 行 {paid} 已发放，“KOL确认收款”还空着。收到后结算表补截图。",
                            due=review.default_due(cfg, "receipt", now), source="sheet")
                stats["receipt"] += 1
            elif row["confirmed"] and have and have["status"] == "open":
                book.finish(have["id"], now, "sheet", f"结算表第 {row['n']} 行已填确认收款")
                stats["confirmed"] += 1
        elif len(pays) == 1 and f"结算表第 {row['n']} 行" not in pays[0]["detail"]:
            book.update(pays[0]["id"], now, detail=f"{pays[0]['detail']}\n已填 结算表（第 {row['n']} 行），等财务打款")
            stats["waiting"] += 1
    book.set_kv("gsheet:used", used[-500:])
    return stats


def run(cfg: dict, book: lg.Ledger, kols: list[dict], now: dt.datetime) -> tuple[dict, list[str]]:
    """At most once every gsheet.every_minutes, in working time (the caller decides that)."""
    if not cfg["gsheet"]["enabled"]:
        return {}, []
    last = lg.due_moment(str(book.kv("gsheet:last") or ""))
    if last and now - last < dt.timedelta(minutes=int(cfg["gsheet"]["every_minutes"])):
        return {}, []
    book.set_kv("gsheet:last", lg.stamp(now))
    try:
        return apply(cfg, book, read_rows(), kols, now), []
    except SheetError as e:
        return {}, [str(e)]
