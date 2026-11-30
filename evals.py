"""测评：题库、每周重跑、节奏和成长的统计。

题库的每道题是一次真实复查时模型看到的材料，加上主人后来的动作给出的正确答案。
- 复查记下的事，主人点了“不用做”：这次复查不该把它列成还欠着（答案 na）。
- 复查销掉的事，主人又重开了；或者复查说做完了、主人点了“还没做”：这件事当时还欠着（答案 open）。
- 复查记下的事，主人后来标了做完：记下它的那次复查是对的（答案 open）。
主人点“已经做了”不出题：材料里不一定有她做过的证据，拿它考模型不公平。它进节奏统计和做梦。

每周重跑一遍，用当前的规矩和模型，限 2 美元（eval.weekly_usd 的六成给重跑，其余留给做梦回放提议）。题多了就抽样，
上周错的题先跑。每轮 work 最多跑 eval.per_round 道。

统计全是代码算的，不调模型。这里只读账本和题库，写的都经 ledger.py。"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import hashlib
import json
import re
from pathlib import Path

import clean
import conf
import guard
import ledger as lg
import review

WEEKDAYS = "一二三四五六日"
CASE_WINDOW_DAYS = 14   # her action must come within this many days of the review it answers
LOG_KEEP_DAYS = 30
EST_COST = 0.05         # what one eval call is reckoned to cost before any has been made


def open_store() -> lg.EvalStore | None:
    try:
        return lg.EvalStore(guard.must_be_under(conf.DATA / "evals.sqlite3"))
    except Exception:  # noqa: BLE001  without the bank the reviews still run
        return None


def rules_sig(system_prompt: str) -> str:
    return hashlib.sha1(system_prompt.encode("utf-8")).hexdigest()[:12]


def week_of(day: dt.date) -> str:
    iso = day.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def monday_of(day: dt.date) -> dt.date:
    return day - dt.timedelta(days=day.weekday())


# ---------------------------------------------------------------- what the models cost (llm_usage.jsonl)

def spent(roles: tuple[str, ...], since: str, path: Path | None = None) -> float:
    total = 0.0
    try:
        lines = Path(path or conf.DATA / "llm_usage.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0.0
    for raw in lines:
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if row.get("role") in roles and str(row.get("at") or "") >= since:
            try:  # a call whose cost the command line did not say (CodeMaker) counts at the usual guess, never as free
                total += float(row["cost"]) if row.get("cost") is not None else EST_COST
            except (TypeError, ValueError):
                total += EST_COST
    return round(total, 4)


def mean_cost(role: str, path: Path | None = None) -> float:
    costs = []
    try:
        lines = Path(path or conf.DATA / "llm_usage.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return EST_COST
    for raw in lines[-2000:]:
        try:
            row = json.loads(raw)
            if row.get("role") == role and row.get("cost") is not None:
                costs.append(float(row["cost"]))
        except (ValueError, TypeError):
            continue
    return max(0.005, sum(costs) / len(costs)) if costs else EST_COST


# ---------------------------------------------------------------- the question bank

def _listed(material: str, item_key: str) -> bool:
    """Whether the item was already among those hanging in the material (so leaving it out keeps it open)."""
    part = material.split("【现在挂着的事项】", 1)
    if len(part) < 2:
        return False
    hanging = part[1].split("\n\n", 1)[0]
    return json.dumps(item_key.split(":", 1)[-1], ensure_ascii=False) in hanging


def _find_log(logs: list[dict], key: str, states: tuple[str, ...], not_before: str) -> dict | None:
    for log in logs:  # newest first
        if log["at"] < not_before:
            break
        if any(v.get("key") == key and v.get("state") in states for v in log["verdicts"]):
            return log
    return None


def collect(book: lg.Ledger, store: lg.EvalStore, now: dt.datetime) -> int:
    """New questions from what she pressed since the last look. Returns how many were added."""
    since = str(book.kv("eval_scan") or "")
    added = 0
    for r in book.reactions_since(since or "0000", lg.stamp(now + dt.timedelta(minutes=1))):
        if r["who"] not in ("owner", "session") or r.get("source") != "review" or not r.get("kol_id"):
            continue
        origin = f"reaction:{r['id']}"
        if store.has_origin(origin):
            continue
        item = book.get(r["item_id"])
        if not item:
            continue
        window = lg.stamp(lg.due_moment(r["at"]) - dt.timedelta(days=CASE_WINDOW_DAYS))
        if r["action"] == "done":  # the review that wrote it down was right: it was owed then
            logs = store.logs(item["kol_id"], item["created"])
            log, expect = _find_log(logs, item["key"], ("open",), window), "open"
        else:
            logs = store.logs(item["kol_id"], r["at"])
            if r["action"] == "drop":
                log, expect = _find_log(logs, item["key"], ("open",), window), "na"
            elif r["action"] in ("reopen", "confirm"):
                log, expect = _find_log(logs, item["key"], ("done", "na"), window), "open"
            else:
                continue
        if log is None:
            continue
        added += store.add_case(now, kol_id=item["kol_id"], item_key=item["key"], title=item["title"], expect=expect,
                                listed=_listed(log["material"], item["key"]), origin=origin,
                                material=log["material"], rules_sig=log["rules_sig"])
    book.set_kv("eval_scan", lg.stamp(now))
    return added


def _norm_title(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "")).lower()


def verdict_for(case: dict, answer: dict) -> str:
    """open, done, na, or missing: what the model said this time about the case's item."""
    kid = case["kol_id"]
    verdicts = review.verdicts_of(kid, answer)
    for v in verdicts:
        if v["key"] == case["item_key"]:
            return v["state"] or "missing"
    title = _norm_title(case["title"])
    for v in verdicts:  # the same thing filed under another key: matched by its words
        other = _norm_title(v["title"])
        if title and other and (title in other or other in title):
            return v["state"] or "missing"
    return "missing"


def judged(case: dict, got: str) -> bool:
    if case["expect"] == "na":
        return got in ("na", "done")
    return got == "open" or (got == "missing" and bool(case["listed"]))


def replay(cfg: dict, complete, system: str, case: dict, workdir: Path) -> tuple[bool, str]:
    answer = complete(cfg, "eval", system, case["material"], review.REVIEW_SCHEMA, workdir, timeout=300)
    got = verdict_for(case, answer)
    return judged(case, got), got


def score(results: list[tuple[dict, bool, str]]) -> dict:
    """The three rates: 多记 (said it was owed when it was not), 错销 (closed what was still owed), 漏记 (never found
    what was owed)."""
    groups = {"多记": [r for r in results if r[0]["expect"] == "na"],
              "错销": [r for r in results if r[0]["expect"] == "open" and r[0]["listed"]],
              "漏记": [r for r in results if r[0]["expect"] == "open" and not r[0]["listed"]]}
    out = {"题数": len(results), "答对": sum(1 for r in results if r[1])}
    out["正确率"] = round(out["答对"] / len(results), 3) if results else None
    for name, rows in groups.items():
        wrong = sum(1 for r in rows if not r[1])
        out[name] = {"题数": len(rows), "错": wrong, "错误率": round(wrong / len(rows), 3) if rows else None}
    return out


def run_cases(cfg: dict, complete, system: str, cases: list[dict], workdir: Path) -> tuple[list, list[str]]:
    results, errors = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(cfg["review"]["parallel"]))) as pool:
        futures = {pool.submit(replay, cfg, complete, system, c, workdir): c for c in cases}
        for future in concurrent.futures.as_completed(futures):
            case = futures[future]
            try:
                ok, got = future.result()
                results.append((case, ok, got))
            except Exception as e:  # noqa: BLE001
                errors.append(f"题 {case['id']}: {type(e).__name__}: {e}"[:200])
    return results, errors


def order_cases(cases: list[dict]) -> list[dict]:
    """Last week's wrong answers first, then those never run, then the newest."""
    return sorted(cases, key=lambda c: (0 if c["last_ok"] == 0 else 1 if not c["last_run"] else 2, -c["id"]))


def due_baseline(cfg: dict, now: dt.datetime) -> bool:
    """The week's rerun starts on Friday from eval.start_time on, or any later day of a week that has none yet."""
    start = cfg["eval"]["start_time"]
    return now.weekday() > 4 or (now.weekday() == 4 and now.strftime("%H:%M") >= start)


def weekly_step(cfg: dict, book: lg.Ledger, store: lg.EvalStore, now: dt.datetime, complete,
                system: str, workdir: Path) -> dict:
    """One round's share of this week's rerun. Returns what it did (also kept in kv eval_week)."""
    week = week_of(now.date())
    state = book.kv("eval_week") or {}
    if state.get("week") == week and state.get("finished"):
        return {"status": "done", "week": week}
    if state.get("week") != week:
        if not due_baseline(cfg, now):
            return {"status": "not yet"}
        cases = order_cases(store.cases())
        budget = float(cfg["eval"]["weekly_usd"]) * float(cfg["eval"]["baseline_share"])
        room = int(budget // mean_cost("eval")) if cases else 0
        todo = [c["id"] for c in cases[:room]]
        state = {"week": week, "rules_sig": rules_sig(system), "todo": todo, "results": [], "errors": [],
                 "bank": len(cases), "sampled": len(cases) > len(todo), "started": lg.stamp(now), "finished": "",
                 "budget": round(budget, 2)}
    budget = float(state.get("budget") or 0)
    since = state["started"]
    left = budget - spent(("eval",), since)
    room = int(round(left, 4) // mean_cost("eval")) if left > 0 else 0  # never a batch that runs past the budget
    batch_ids = state["todo"][:min(int(cfg["eval"]["per_round"]), room)]
    if batch_ids:
        results, errors = run_cases(cfg, complete, system, store.cases(batch_ids), workdir)
        for case, ok, got in results:
            store.set_result(case["id"], now, ok, got)
            state["results"].append([case["id"], int(ok), got])
        state["errors"] = (state["errors"] + errors)[-10:]
        done = {case["id"] for case, _, _ in results}
        # what failed to run is tried once more at the end of the list; what ran is off it
        state["todo"] = [i for i in state["todo"] if i not in done and i not in batch_ids] + \
            [i for i in batch_ids if i not in done and sum(1 for e in state["errors"] if f"题 {i}:" in e) < 2]
    if not state["todo"] or spent(("eval",), since) >= budget:
        ran = store.cases([r[0] for r in state["results"]])
        by_id = {c["id"]: c for c in ran}
        stats = score([(by_id[r[0]], bool(r[1]), r[2]) for r in state["results"] if r[0] in by_id])
        stats.update({"题库": state["bank"], "抽样": state["sampled"] or bool(state["todo"]),
                      "花费": spent(("eval",), since)})
        store.add_run(now, week, "baseline", state["rules_sig"], stats)
        state["finished"] = lg.stamp(now)
        state["stats"] = stats
    book.set_kv("eval_week", state)
    return {"status": "finished" if state["finished"] else "running", "week": week, "left": len(state["todo"])}


def tidy(book: lg.Ledger, store: lg.EvalStore, now: dt.datetime) -> int:
    day = now.strftime("%Y-%m-%d")
    if book.kv("eval_tidy") == day:
        return 0
    book.set_kv("eval_tidy", day)
    return store.prune(lg.stamp(now - dt.timedelta(days=LOG_KEEP_DAYS)))


# ---------------------------------------------------------------- her own week: promises kept, days late

def _late_days(due: str, closed_day: dt.date) -> int:
    moment = lg.due_moment(due)
    if moment is None:
        return 0
    day, late = moment.date(), 0
    while day < closed_day:
        day += dt.timedelta(days=1)
        late += day.weekday() < 5
    return late


def growth(book: lg.Ledger, start: dt.date, end: dt.date, today: dt.date) -> dict:
    """Of what she owed that fell due in [start, end): how much was done by its day, and how late the rest was.
    What she said was not needed is left out; what is still open counts as late up to `end`."""
    rows = []
    for i in book.items(None, owner="me"):
        moment = lg.due_moment(i["due"])
        if moment is None or i["kind"] == "tune" or i["confidence"] != "sure" or i["status"] == "dropped":
            continue
        if not start <= moment.date() < end:
            continue
        closed = lg.due_moment(i["closed"]) if i["status"] == "done" else None
        finish = closed.date() if closed else min(end, today)
        on_time = closed is not None and (closed <= moment if len(i["due"]) > 10 else closed.date() <= moment.date())
        rows.append({"item": i, "on_time": on_time, "late": 0 if on_time else _late_days(i["due"], finish),
                     "open": closed is None})

    def part(group: list[dict]) -> dict:
        late = [r["late"] for r in group if not r["on_time"]]
        return {"到期": len(group), "按时": sum(1 for r in group if r["on_time"]),
                "按时比例": round(sum(1 for r in group if r["on_time"]) / len(group), 3) if group else None,
                "迟了的平均拖延天数": round(sum(late) / len(late), 2) if late else 0}
    by_kind: dict[str, list] = {}
    by_day: dict[str, list] = {}
    for r in rows:
        by_kind.setdefault(lg.KIND_NAMES.get(r["item"]["kind"], r["item"]["kind"]), []).append(r)
        made = lg.due_moment(r["item"]["created"])
        if made:
            by_day.setdefault("周" + WEEKDAYS[made.weekday()], []).append(r)
    worst = sorted((r for r in rows if not r["on_time"]), key=lambda r: -r["late"])[:5]
    return {**part(rows), "按类型": {k: part(v) for k, v in by_kind.items()},
            "按记下那天是周几": {k: part(v) for k, v in sorted(by_day.items(), key=lambda kv: WEEKDAYS.index(kv[0][1]))},
            "拖得最久的": [{"事项": r["item"]["title"][:60], "达人": r["item"]["kol"], "拖了几天": r["late"],
                       "还开着": r["open"]} for r in worst]}


def pacing(book: lg.Ledger, start: dt.date, end: dt.date) -> dict:
    """How the reminders went: how many, where, what she did with them, how long she took, what she said was wrong."""
    since, until = start.isoformat() + " 00:00", end.isoformat() + " 00:00"
    shown = [s for s in book.shown_since(since, until) if s["item_id"]]
    reacts = book.reactions_since(since, until)
    answered, minutes = 0, []
    for n, s in enumerate(shown):
        later = next((x for x in shown[n + 1:] if x["item_id"] == s["item_id"]), None)
        stop = later["at"] if later else s["at"][:10] + " 23:59"
        hit = next((r for r in reacts if r["item_id"] == s["item_id"] and s["at"] <= r["at"] <= stop), None)
        if hit:
            answered += 1
            if hit["minutes"] >= 0:
                minutes.append(hit["minutes"])
    days = max(1, (end - start).days)
    by_action: dict[str, int] = {}
    for r in reacts:
        by_action[r["action"]] = by_action.get(r["action"], 0) + 1
    wrong: dict[str, int] = {}
    for r in reacts:
        if r["action"] == "wrong":
            wrong[r["reason"]] = wrong.get(r["reason"], 0) + 1
    return {"提醒次数": len(shown), "每天平均": round(len(shown) / days, 1),
            "走 Telegram 的": sum(1 for s in shown if s["channel"] == "telegram"),
            "点了按钮的比例": round(answered / len(shown), 3) if shown else None,
            "无视的比例": round(1 - answered / len(shown), 3) if shown else None,
            "推后的次数": by_action.get("snooze", 0),
            "平均几分钟回应": round(sum(minutes) / len(minutes), 1) if minutes else None,
            "各种动作": by_action, "提醒错了": wrong}


def wrong_notes(book: lg.Ledger, since: str, limit: int = 30) -> list[dict]:
    """Each "提醒错了" with the item it was about, for the weekly look back."""
    out = []
    for r in book.reactions_since(since):
        if r["action"] == "wrong":
            out.append({"原因": r["reason"], "事项": clean.line(r.get("title"), 80), "类型": r.get("kind"),
                        "出处": r.get("source"), "时间": r["at"]})
    return out[-limit:]
