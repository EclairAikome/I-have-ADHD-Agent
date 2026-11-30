"""管家的规则：并账、挑提醒、随手记的日期。不碰主人的真账本，不调真模型，不读真总表。"""

import datetime as dt
import io
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import butler  # noqa: E402
import conf  # noqa: E402
import ledger as lg  # noqa: E402
import nudge  # noqa: E402
import review  # noqa: E402

NOW = dt.datetime(2026, 11, 27, 11, 0)  # a Friday
ROW = {"ID": "K0001", "KOL": "Ana", "项目": "原神", "阶段": "已谈成", "意向": "CPS+固薪", "UID": "", "AFF码": "",
       "更新时间": "2026-11-27 09:00"}


@pytest.fixture
def cfg():
    return conf.load(Path("no-such-config.json"))


@pytest.fixture
def book(tmp_path):
    b = lg.Ledger(tmp_path / "ledger.sqlite3")
    yield b
    b.close()


def found(key, kind, state="open", owner="me", due="", confidence="sure", evidence="11-26 主人说明天发", title="发合同"):
    return {"key": key, "kind": kind, "title": title, "owner": owner, "state": state, "due": due,
            "evidence": evidence, "confidence": confidence}


def test_a_found_item_is_kept_once_and_gets_a_default_due_date(cfg, book):
    review.merge(cfg, book, ROW, {"items": [found("promise-send-contract", "promise")]}, NOW)
    review.merge(cfg, book, ROW, {"items": [found("promise-send-contract", "promise", title="把合同发过去",
                                                  evidence="11-27 对方催了一次")]}, NOW)
    items = book.items("open")
    assert len(items) == 1 and items[0]["title"] == "发合同"  # she knows it by its first words: never renamed
    assert items[0]["detail"] == "11-27 对方催了一次"
    assert items[0]["due"] == "2026-11-30"  # one working day after a Friday


def test_what_she_closed_herself_is_never_opened_again(cfg, book):
    review.merge(cfg, book, ROW, {"items": [found("brief", "brief")]}, NOW)
    item = book.items("open")[0]
    book.finish(item["id"], NOW, "owner", "")
    review.merge(cfg, book, ROW, {"items": [found("brief", "brief")]}, NOW + dt.timedelta(hours=1))
    assert book.items("open") == []


OURS = {"said": [("2026-11-27 10:00", "Here are the 3 steps to sign up for PayoutHub, send me the screenshot when you're done")], "terms": ""}
QUOTED = "11-27 主人在 Discord 发了三步「Here are the 3 steps to sign up for PayoutHub」"


def test_only_a_sure_verdict_closes_an_item(cfg, book):
    review.merge(cfg, book, ROW, {"items": [found("payee", "payee")]}, NOW)
    review.merge(cfg, book, ROW, {"items": [found("payee", "payee", state="done", confidence="maybe", evidence=QUOTED)]},
                 NOW, OURS)
    assert len(book.items("open")) == 1
    review.merge(cfg, book, ROW, {"items": [found("payee", "payee", state="done", evidence=QUOTED)]}, NOW, OURS)
    assert book.items("open") == [] and book.by_key("K0001:payee")["closed_by"] == "review"


def test_nothing_without_a_source_and_no_share_item_for_project_a(cfg, book):
    review.merge(cfg, book, ROW, {"items": [found("pay", "pay", evidence="")]}, NOW)
    review.merge(cfg, book, {**ROW, "项目": "ProjectA"}, {"items": [found("share", "share")]}, NOW)
    assert book.items("open") == []


def test_what_the_other_side_owes_is_followed_up_on_the_third_working_day(cfg, book):
    review.merge(cfg, book, ROW, {"items": [found("aff", "aff", owner="them", title="等对方发链接和 UID")]}, NOW)
    item = book.items("open")[0]
    assert item["owner"] == "them" and item["due"] == "2026-12-02"


def test_the_sheet_s_facts_need_no_model(cfg, book):
    row = {**ROW, "UID": "U1", "AFF码": "ana"}
    review.merge(cfg, book, ROW, {"items": [found("aff", "aff", owner="them")]}, NOW)
    review.sync_facts(cfg, book, [row], set(), NOW)
    assert book.by_key("K0001:aff")["status"] == "done"
    attr = book.by_key("K0001:attr")
    assert attr["status"] == "open" and attr["due"] == "2026-11-30"  # a working day for the sync to do it itself
    review.sync_facts(cfg, book, [row], {"K0001"}, NOW)
    assert book.by_key("K0001:attr")["status"] == "done"


def test_one_reminder_at_a_time_then_a_pause_and_the_same_thing_at_most_twice_a_day(cfg, book):
    old = NOW - dt.timedelta(days=3)
    book.create(old, title="付 160 美元", kind="pay", kol="KolC", due="2026-11-25")
    book.create(old, title="发 brief", kind="brief", kol="Ana", due="2026-11-27")
    first = nudge.pick(cfg, book, NOW)
    assert first["line1"] == "付 160 美元" and first["title"] == "拖了 2 天 · KolC" and first["sticky"]
    assert [b["id"] for b in first["buttons"]] == ["done", "snooze", "help"]
    assert nudge.pick(cfg, book, NOW + dt.timedelta(minutes=10)) is None
    said = [nudge.pick(cfg, book, NOW + dt.timedelta(minutes=50 * n))["line1"] for n in (1, 2, 3)]
    assert sorted(said) == ["付 160 美元", "发 brief", "发 brief"]  # the other one gets its turns too
    assert nudge.pick(cfg, book, NOW + dt.timedelta(minutes=200)) is None  # both were brought up twice today


def test_only_a_few_are_set_out_a_day_and_the_next_come_when_those_are_done(cfg, book):
    old = NOW - dt.timedelta(days=3)
    for n in range(8):
        book.create(old, title=f"事 {n}", kind="brief", kol="Ana", due="2026-11-27")
    assert nudge.badge(cfg, book, NOW) == {"due": 3, "open": 8, "all_due": 8}
    first = [i["id"] for i in nudge.plan(cfg, book, NOW)]
    book.finish(first[0], NOW, "owner")
    assert [i["id"] for i in nudge.plan(cfg, book, NOW)] == first[1:]  # no new one slides in while some are left
    for item_id in first[1:]:
        book.finish(item_id, NOW, "owner")
    assert nudge.badge(cfg, book, NOW)["due"] == 3  # the day's three are done: the next three
    written = book.create(NOW, title="刚答应的", kind="promise", kol="Bo", due="2026-11-27")
    assert written["id"] in [i["id"] for i in nudge.plan(cfg, book, NOW)]  # today's own promise joins at once


def test_hers_come_before_theirs_and_theirs_only_twice_a_day(cfg, book):
    old = NOW - dt.timedelta(days=9)
    for n in range(4):
        book.create(old, title=f"等对方 {n}", kind="chase", kol="Ana", owner="them", due="2026-11-20")
    mine = book.create(old, title="发 brief", kind="brief", kol="Bo", due="2026-11-27")
    assert nudge.pick(cfg, book, NOW)["id"] == mine["id"]
    book.finish(mine["id"], NOW, "owner")
    chased = [nudge.pick(cfg, book, NOW + dt.timedelta(minutes=50 * n)) for n in (1, 2, 3)]
    assert [c and c["title"] for c in chased] == ["该跟进了 · Ana", "该跟进了 · Ana", None]
    assert chased[0]["id"] != chased[1]["id"]


def test_what_nobody_can_tell_from_the_records_is_asked_as_a_question(cfg, book):
    old = NOW - dt.timedelta(days=20)
    asked = book.create(old, title="付 300 美元", kind="pay", kol="KolQ", due="2026-11-25", confidence="maybe")
    q = nudge.pick(cfg, book, NOW)
    assert q["title"] == "做过了吗 · KolQ" and [b["id"] for b in q["buttons"]] == ["done", "confirm", "drop"]
    assert nudge.badge(cfg, book, NOW)["due"] == 0  # not counted until she says it is not done
    book.update(asked["id"], NOW, confidence="sure")
    assert nudge.badge(cfg, book, NOW)["due"] == 1


def test_no_reminder_while_focused_snoozed_or_over_the_day_s_limit(cfg, book):
    item = book.create(NOW, title="发 brief", kind="brief", kol="Ana", due="2026-11-27")
    book.set_kv("focus_until", lg.stamp(NOW + dt.timedelta(minutes=30)))
    assert nudge.pick(cfg, book, NOW) is None
    book.set_kv("focus_until", "")
    book.snooze(item["id"], NOW, NOW + dt.timedelta(hours=2))
    assert nudge.pick(cfg, book, NOW) is None and nudge.badge(cfg, book, NOW) == {"due": 0, "open": 1, "all_due": 0}
    later = NOW + dt.timedelta(hours=3)
    cfg["nudge"]["max_per_day"] = 1
    assert nudge.pick(cfg, book, later) is not None
    assert nudge.pick(cfg, book, later + dt.timedelta(hours=2)) is None
    assert nudge.overdue_days({"due": "2026-11-27"}, dt.datetime(2026, 11, 30, 10, 0)) == 1  # Friday to Monday


def test_an_uncertain_item_is_never_brought_up(cfg, book):
    review.merge(cfg, book, ROW, {"items": [found("live", "live", due="2026-11-20", confidence="maybe")]}, NOW)
    assert nudge.pick(cfg, book, NOW) is None and nudge.badge(cfg, book, NOW)["due"] == 0


def test_a_jotted_note_s_day():
    thu = dt.datetime(2026, 11, 26, 15, 0)
    assert nudge.quick_due("明天给 Ana 发合同", thu) == "2026-11-27"
    assert nudge.quick_due("周三前给 leader 交方案", thu) == "2026-12-02"
    assert nudge.quick_due("下周一同步花费", thu) == "2026-11-30"
    assert nudge.quick_due("12月3日前回复", thu) == "2026-12-03"
    assert nudge.quick_due("发 3-5 条视频的排期", thu) == "" and nudge.quick_due("问一下财务", thu) == ""
    assert nudge.quick_due("本周三说好的事", thu) == "2026-11-25"
    assert nudge.quick_due("11月25日答应的", thu) == "2026-11-25"  # just past stays past, never next year
    assert nudge.quick_due("三天后跟进", thu) == "2026-11-29" and nudge.quick_due("一周后复盘", thu) == "2026-12-03"
    assert nudge.quick_due("下周给答复", thu) == "2026-11-30" and nudge.quick_due("下个月初再联系", thu) == "2026-12-01"
    assert nudge.quick_due("3号前交", thu) == "2026-12-03" and nudge.quick_due("周末前回复", thu) == "2026-11-27"
    assert nudge.quick_due("下月底结", thu) == "2026-12-31" and nudge.quick_due("月底前对账", thu) == "2026-11-30"


def run(monkeypatch, tmp_path, argv, payload=None, now=NOW, complete=None):
    monkeypatch.setattr(conf, "DATA", tmp_path)
    monkeypatch.setattr(conf, "HOME", tmp_path)
    out, stdin = io.BytesIO(), io.BytesIO(json.dumps(payload or {}).encode("utf-8"))
    monkeypatch.setattr(sys, "stdout", type("O", (), {"buffer": out, "flush": lambda self: None})())
    monkeypatch.setattr(sys, "stdin", type("I", (), {"buffer": stdin})())
    butler.main(argv, now=now, complete=complete)
    return json.loads(out.getvalue().decode("utf-8"))


def test_jot_down_then_done_from_the_command_line(monkeypatch, tmp_path):
    added = run(monkeypatch, tmp_path, ["add", "--stdin"], {"text": "明天给财务发 结算表截图"})
    assert added["item"]["due"] == "2026-11-28"  # "tomorrow" said on a Friday is Saturday, as she said it
    listed = run(monkeypatch, tmp_path, ["list"])
    assert [i["title"] for i in listed["items"]] == ["明天给财务发 结算表截图"]
    done = run(monkeypatch, tmp_path, ["act", "--stdin"], {"id": added["item"]["id"], "action": "done"})
    assert done["item"]["status"] == "done" and done["item"]["closed_by"] == "owner"
    assert run(monkeypatch, tmp_path, ["list"])["items"] == []


def test_help_me_asks_for_material_and_holds_the_reminder(monkeypatch, tmp_path):
    added = run(monkeypatch, tmp_path, ["add", "--stdin"], {"title": "发 brief", "kind": "brief", "due": "2026-11-27"})
    helped = run(monkeypatch, tmp_path, ["act", "--id", str(added["item"]["id"]), "--action", "help"])
    assert helped["work"] is True and helped["item"]["prep_state"] == "wanted"
    tick = run(monkeypatch, tmp_path, ["tick", "--nudge", "1"])
    assert tick["nudge"] is None and tick["badge"] == {"due": 0, "open": 1, "all_due": 0}


def test_a_tick_without_the_pet_reminds_of_nothing(monkeypatch, tmp_path):
    run(monkeypatch, tmp_path, ["add", "--stdin"], {"title": "付款", "kind": "pay", "due": "2026-11-20"})
    quiet = run(monkeypatch, tmp_path, ["tick", "--nudge", "0"])
    assert quiet["nudge"] is None and quiet["badge"]["due"] == 1
    shown = run(monkeypatch, tmp_path, ["tick", "--nudge", "1"])
    assert shown["nudge"]["line1"] == "付款"


def test_a_summary_is_written_even_when_the_model_fails(monkeypatch, tmp_path):
    def broken(*a, **k):
        raise RuntimeError("no model")
    run(monkeypatch, tmp_path, ["add", "--stdin"], {"title": "付款", "kind": "pay", "kol": "KolC", "due": "2026-11-20"})
    out = run(monkeypatch, tmp_path, ["digest", "--which", "morning"], complete=broken)
    assert "付款" in out["digest"]["headline"] and (tmp_path / "日结" / "2026-11-27-开工.md").exists()
    tick = run(monkeypatch, tmp_path, ["tick", "--nudge", "1"])
    assert tick["notices"][0]["title"] == "开工小结" and tick["nudge"] is None


def test_a_prospect_who_has_not_answered_is_not_chased(cfg, book):
    talking = {**ROW, "阶段": "洽谈中"}
    review.merge(cfg, book, talking, {"items": [found("chase", "chase", owner="them", title="等对方报价"),
                                                found("promise-quote", "promise", title="周一给对方报价")]}, NOW)
    assert [i["title"] for i in book.items("open")] == ["周一给对方报价"]
    review.merge(cfg, book, ROW, {"items": [found("chase-rate", "chase", owner="them", title="等对方回数据")]}, NOW)
    review.merge(cfg, book, talking, {"items": [found("chase-rate", "chase", owner="them", title="等对方回数据")]}, NOW)
    assert book.by_key("K0001:chase-rate")["status"] == "dropped"  # the deal fell back to talking: no more chasing


def test_what_the_sheet_settles_is_not_the_model_s_to_change(cfg, book):
    review.sync_facts(cfg, book, [{**ROW, "UID": "U1"}], set(), NOW)
    review.merge(cfg, book, ROW, {"items": [found("attr", "other", confidence="maybe", title="随便改")]}, NOW)
    attr = book.by_key("K0001:attr")
    assert attr["kind"] == "attr" and attr["confidence"] == "sure" and attr["title"] == "登记进流量归因表"


def test_a_note_under_a_kol_is_seen_by_the_review_under_its_own_key_and_never_twinned(cfg, monkeypatch, tmp_path):
    added = run(monkeypatch, tmp_path, ["add", "--stdin"], {"title": "发续约合同", "kind": "contract", "kol_id": "K0001",
                                                            "kol": "Ana", "source": "session"})
    key = added["item"]["key"]
    assert key.startswith("K0001:note-") and added["item"]["due"] == "2026-12-01"  # a contract's usual two days
    book2 = lg.Ledger(tmp_path / "ledger.sqlite3")
    try:
        short = key.split(":")[1]
        review.merge(cfg, book2, ROW, {"items": [found(short, "contract", title="改个说法")]}, NOW)
        assert [i["title"] for i in book2.items("open")] == ["发续约合同"]  # hers: not rewritten, not doubled
        ours = {"said": [("2026-11-27 10:30", "Attached is the renewal contract PDF, please sign and send it back")], "terms": ""}
        review.merge(cfg, book2, ROW, {"items": [found(short, "contract", state="na",
                                                       evidence="「Attached is the renewal contract PDF」")]}, NOW, ours)
        assert len(book2.items("open")) == 1  # only "done" closes what she wrote down
        review.merge(cfg, book2, ROW, {"items": [found(short, "contract", state="done",
                                                       evidence="11-27 主人发了「Attached is the renewal contract PDF」")]},
                     NOW, ours)
        assert book2.items("open") == []
    finally:
        book2.close()


def test_a_certain_item_is_never_made_uncertain_and_her_own_date_is_never_moved(cfg, book):
    review.merge(cfg, book, ROW, {"items": [found("pay", "pay", due="2026-12-03")]}, NOW)
    item = book.items("open")[0]
    book.update(item["id"], NOW, due="2026-12-10", due_locked=1)
    review.merge(cfg, book, ROW, {"items": [found("pay", "pay", due="2026-12-03", confidence="maybe")]}, NOW)
    after = book.get(item["id"])
    assert after["confidence"] == "sure" and after["due"] == "2026-12-10"
    review.merge(cfg, book, ROW, {"items": [found("live-1", "live", due="2025-12-07")]}, NOW)  # a year typed wrong
    assert book.by_key("K0001:live-1")["due"] == "2026-11-30"
    review.merge(cfg, book, ROW, {"items": [found("合同", "contract"), found("简报", "brief", title="发简报")]}, NOW)
    assert len([i for i in book.items("open") if i["kind"] in ("contract", "brief")]) == 2  # no shared "other" line


def test_nobody_who_left_the_sheet_s_two_lists_is_chased(cfg, book):
    for n in range(12):
        review.merge(cfg, book, {**ROW, "ID": f"K1{n:03}"}, {"items": [found("payee", "payee", owner="them")]}, NOW)
    mine = book.create(NOW, title="自己记的", kol_id="K1000", kind="manual")
    known = {f"K1{n:03}" for n in range(1, 12)}  # K1000 declined: no longer among the talking or the dealing
    assert review.sweep_gone(book, known, NOW) == 1
    assert book.by_key("K1000:payee")["status"] == "dropped" and book.get(mine["id"])["status"] == "open"
    assert review.sweep_gone(book, {"K1001"}, NOW) == 0  # a sheet that came back nearly empty changes nothing


def test_the_sheet_closes_a_link_item_under_any_key_and_an_unread_popo_state_says_nothing(cfg, book):
    review.merge(cfg, book, ROW, {"items": [found("aff-link", "aff", owner="them")]}, NOW)
    review.sync_facts(cfg, book, [{**ROW, "UID": "U1", "AFF码": "ana"}], None, NOW)
    assert book.by_key("K0001:aff-link")["status"] == "done" and book.by_key("K0001:attr") is None
    review.sync_facts(cfg, book, [{**ROW, "UID": "U1", "AFF码": "ana"}], set(), NOW)
    assert book.by_key("K0001:attr")["status"] == "open"
    review.sync_facts(cfg, book, [], set(), NOW)  # no longer a closed deal
    assert book.by_key("K0001:attr")["status"] == "dropped"


def test_a_deal_agreed_on_keeps_what_it_waits_for_even_while_the_stage_lags(cfg, book):
    talking = {**ROW, "阶段": "洽谈中"}
    review.merge(cfg, book, talking, {"items": [found("review", "review", owner="them", title="等对方送审首条")]}, NOW)
    assert book.by_key("K0001:review")["status"] == "open"


def test_help_me_is_prepared_first_and_a_failure_shows_on_the_page_without_a_pop_up(monkeypatch, tmp_path):
    def broken(*a, **k):
        raise RuntimeError("no model")
    added = run(monkeypatch, tmp_path, ["add", "--stdin"], {"title": "发 brief", "kind": "brief", "due": "2026-11-27"})
    run(monkeypatch, tmp_path, ["act", "--id", str(added["item"]["id"]), "--action", "help"])
    monkeypatch.setattr(butler, "read_sheet", lambda cfg: {"done": [], "talk": [], "books": {}, "attr": None,
                                                         "closed_on": {}, "chats": {}})
    out = run(monkeypatch, tmp_path, ["work", "--work", "0"], complete=broken)
    assert out["status"] == "ok" and "备料" in out["errors"][0]
    listed = run(monkeypatch, tmp_path, ["list"])
    assert listed["items"][0]["prep_state"] == "failed"
    tick = run(monkeypatch, tmp_path, ["tick", "--nudge", "1"])
    assert tick["notices"] == []  # 2026-11-30: no pop-up about material, ready or not; the page says it
    again = run(monkeypatch, tmp_path, ["act", "--id", str(added["item"]["id"]), "--action", "help"])
    assert again["item"]["prep_state"] == "wanted"  # a failed one can be asked for again


def test_waiting_on_them_is_put_off_by_days_and_her_own_date_is_kept(monkeypatch, tmp_path):
    added = run(monkeypatch, tmp_path, ["add", "--stdin"], {"title": "等 UID", "kind": "aff", "owner": "them",
                                                            "due": "2026-11-20"})
    later = run(monkeypatch, tmp_path, ["act", "--id", str(added["item"]["id"]), "--action", "snooze"])
    assert later["item"]["snooze_until"] == "2026-12-01 10:00"  # two working days, not two hours
    moved = run(monkeypatch, tmp_path, ["act", "--stdin"], {"id": added["item"]["id"], "action": "due", "arg": "2026-12-05"})
    assert moved["item"]["due"] == "2026-12-05" and moved["item"]["due_locked"] == 1
    sure = run(monkeypatch, tmp_path, ["act", "--id", str(added["item"]["id"]), "--action", "confirm"])
    assert sure["item"]["confidence"] == "sure"


def test_while_she_is_focusing_not_even_a_summary_comes_up(monkeypatch, tmp_path):
    run(monkeypatch, tmp_path, ["notice", "--title", "周复盘好了", "--line1", "x"])
    run(monkeypatch, tmp_path, ["act", "--action", "focus", "--arg", "60"])
    quiet = run(monkeypatch, tmp_path, ["tick", "--nudge", "1"])
    assert quiet["notices"] == [] and quiet["nudge"] is None
    run(monkeypatch, tmp_path, ["act", "--action", "unfocus"])
    assert run(monkeypatch, tmp_path, ["tick", "--nudge", "1"])["notices"][0]["title"] == "周复盘好了"


def titles_in(copy_file) -> list:
    """What a copy holds, read without leaving anything beside it."""
    db = sqlite3.connect(f"file:{copy_file.as_posix()}?mode=ro&immutable=1", uri=True)
    try:
        return [tuple(r) for r in db.execute("SELECT title, status FROM item ORDER BY id")]
    finally:
        db.close()


def test_the_ledger_is_copied_whole_once_a_day_and_only_the_newest_copies_stay(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"backup": {"keep": 2}}), encoding="utf-8")
    added = run(monkeypatch, tmp_path, ["add", "--stdin"], {"title": "付款", "kind": "pay", "due": "2026-11-20"})
    copies, first = tmp_path / "backup", tmp_path / "backup" / "ledger-2026-11-27.sqlite3"
    assert [p.name for p in copies.iterdir()] == [first.name]  # one file that stands alone, nothing half-made beside it
    assert first.read_bytes()[18:20] == b"\x01\x01"  # not in WAL mode: looking at it leaves no -wal/-shm
    assert titles_in(first) == []  # made before the day's first command changed a thing
    run(monkeypatch, tmp_path, ["act", "--id", str(added["item"]["id"]), "--action", "done"])
    book = lg.Ledger(tmp_path / "ledger.sqlite3")
    book.set_kv("backup", {"day": "2026-11-27", "error": "the note of the copy was lost"})
    book.close()
    assert run(monkeypatch, tmp_path, ["list"])["backup"]["error"] == ""
    assert [p.name for p in copies.iterdir()] == [first.name] and titles_in(first) == []  # asked again: never written over
    for day in (28, 29):
        listed = run(monkeypatch, tmp_path, ["list"], now=NOW.replace(day=day))
    assert listed["backup"]["day"] == "2026-11-29" and listed["backup"]["error"] == ""
    assert sorted(p.name for p in copies.iterdir()) == ["ledger-2026-11-28.sqlite3", "ledger-2026-11-29.sqlite3"]
    assert titles_in(copies / "ledger-2026-11-28.sqlite3") == [("付款", "done")]  # what the 27th ended with


def test_what_a_crash_left_goes_and_a_slip_in_the_settings_costs_no_copy(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"backup": {"keep": "many"}}), encoding="utf-8")
    copies = tmp_path / "backup"
    copies.mkdir()
    old, fresh, other = copies / "ledger-2026-11-20.0000aaaa.part", copies / "ledger-2026-11-27.1111bbbb.part", copies / "ledger-notes.sqlite3"
    for f in (old, fresh, other):
        f.write_bytes(b"x")
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    assert run(monkeypatch, tmp_path, ["list"])["backup"]["error"] == ""
    assert sorted(p.name for p in copies.iterdir()) == [fresh.name, "ledger-2026-11-27.sqlite3", other.name]


def test_a_copy_that_cannot_be_made_stops_nothing_and_is_tried_again(monkeypatch, tmp_path):
    blocked = tmp_path / "not-a-folder"
    blocked.write_text("x", encoding="utf-8")
    (tmp_path / "config.json").write_text(json.dumps({"backup": {"dir": str(blocked)}}), encoding="utf-8")
    added = run(monkeypatch, tmp_path, ["add", "--stdin"], {"title": "付款", "kind": "pay", "due": "2026-11-20"})
    assert added["status"] == "ok" and run(monkeypatch, tmp_path, ["list"])["backup"]["error"]
    blocked.unlink()
    assert run(monkeypatch, tmp_path, ["list"])["backup"]["error"] == ""
    assert (blocked / "ledger-2026-11-27.sqlite3").exists()


# ---------------------------------------------------------------- 缺口三 to 六

def test_a_preparation_goes_stale_when_the_kol_writes_again_and_today_s_is_prepared_anew(cfg, book):
    item = book.create(NOW, key="K0001:brief", title="发 brief", kind="brief", kol_id="K0001", kol="Ana", due="2026-11-27",
                       source="review")
    chat = {"last": "2026-11-26T10:00:00+00:00", "count": 4}
    book.set_prep(item["id"], NOW, "ready", "料", "draft", sig=review.material_sig(ROW, chat))
    assert review.mark_stale(book, [ROW], {"K0001": chat}, {}, NOW) == 0
    newer = {"last": "2026-11-27T08:00:00+00:00", "count": 5}
    assert review.mark_stale(book, [ROW], {"K0001": newer}, {}, NOW) == 1
    stale = book.get(item["id"])
    assert stale["prep_state"] == "stale" and stale["prep"] == "料"  # still there to read
    bubble = nudge.bubble(cfg, stale, NOW)
    assert bubble["line2"] == "对方有新消息，这份料可能过时了" and bubble["buttons"][2] == {"id": "help", "label": "重新备料"}
    assert review.prep_candidates(cfg, book, NOW) == []  # not one of today's few: only on her asking
    nudge.plan(cfg, book, NOW)
    assert [i["id"] for i in review.prep_candidates(cfg, book, NOW)] == [item["id"]]


def test_help_me_on_a_stale_preparation_asks_for_a_new_one(monkeypatch, tmp_path):
    added = run(monkeypatch, tmp_path, ["add", "--stdin"], {"title": "发 brief", "kind": "brief", "due": "2026-11-27"})
    book2 = lg.Ledger(tmp_path / "ledger.sqlite3")
    book2.set_prep(added["item"]["id"], NOW, "stale", "旧料", "old")
    book2.close()
    helped = run(monkeypatch, tmp_path, ["act", "--id", str(added["item"]["id"]), "--action", "help"])
    assert helped["item"]["prep_state"] == "wanted" and helped["work"] is True


def test_what_falls_due_tomorrow_is_set_out_today_when_fewer_than_three_are_due(cfg, book):
    old = NOW - dt.timedelta(days=3)
    due_now = book.create(old, title="付款", kind="pay", kol="KolC", due="2026-11-27")
    monday = book.create(old, title="发合同", kind="contract", kol="Ana", due="2026-11-30")
    later = book.create(old, title="发 brief", kind="brief", kol="Bo", due="2026-12-01")
    theirs = book.create(old, title="等 UID", kind="aff", kol="Di", owner="them", due="2026-11-30")
    ids = [i["id"] for i in nudge.plan(cfg, book, NOW)]
    assert ids == [due_now["id"], monday["id"]]  # one working day ahead (Friday to Monday), hers only
    assert later["id"] not in ids and theirs["id"] not in ids
    assert nudge.bubble(cfg, book.get(monday["id"]), NOW)["title"] == "3 天后到期 · Ana"
    thursday = dt.datetime(2026, 11, 26, 11, 0)
    book.set_kv("plan", {})
    assert nudge.bubble(cfg, book.get(due_now["id"]), thursday)["title"] == "明天到期 · KolC"
    cfg["nudge"]["lead_workdays"] = 0
    book.set_kv("plan", {})
    assert [i["id"] for i in nudge.plan(cfg, book, NOW)] == [due_now["id"]]


def test_a_share_hidden_by_the_project_name_is_asked_when_the_deal_is_for_another_game(cfg, book):
    project_a = {**ROW, "项目": "ProjectA"}
    review.merge(cfg, book, project_a, {"items": [found("share", "share", evidence="11-20 谈的是原神视频 20% 分成")]}, NOW)
    item = book.by_key("K0001:share")
    assert item is not None and item["confidence"] == "maybe"
    assert item["id"] in [i["id"] for i in nudge.questions(book, NOW + dt.timedelta(days=5))]
    review.merge(cfg, book, {**project_a, "ID": "K0002"}, {"items": [found("share", "share", evidence="11-20 谈的 ProjectA 20%")]}, NOW)
    assert book.by_key("K0002:share") is None


def test_a_new_kol_s_three_columns_are_owed_until_the_popo_sync_stops_holding_them(cfg, book):
    held = {"K0009": ["预计曝光K", "建联表报价"]}
    review.sync_facts(cfg, book, [], set(), NOW, held, {"K0009": "KolZ"})
    item = book.by_key("K0009:fields")
    assert item["title"] == "补齐建联表三项（缺预计曝光K、建联表报价）" and item["kol"] == "KolZ" and item["source"] == "sheet"
    review.sync_facts(cfg, book, [], set(), NOW, {"K0009": ["受众地区"]}, {})
    assert book.by_key("K0009:fields")["title"] == "补齐建联表三项（缺受众地区）"
    review.sync_facts(cfg, book, [], set(), NOW, None, {})  # the state could not be read: nothing changes
    assert book.by_key("K0009:fields")["status"] == "open"
    review.sync_facts(cfg, book, [], set(), NOW, {}, {})
    assert book.by_key("K0009:fields")["status"] == "done" and book.by_key("K0009:fields")["closed_by"] == "sheet"
    review.merge(cfg, book, ROW, {"items": [found("fields", "fields", title="补三项")]}, NOW)
    assert book.by_key("K0001:fields") is None  # not the model's to make


def test_a_weekly_routine_is_written_once_a_week_and_joins_today_s_few_on_its_day(cfg, book):
    cfg["routines"] = [{"key": "weekly-report", "title": "交周报", "weekday": 5, "time": "16:00"},
                       {"key": "Bad Key", "title": "x", "weekday": 9, "time": "25:00"}]
    monday = dt.datetime(2026, 11, 23, 10, 0)
    made, problems = review.ensure_routines(cfg, book, monday)
    item = book.by_key("routine:weekly-report:2026-W48")
    assert made == 1 and len(problems) == 1 and item["due"] == "2026-11-27 16:00" and item["source"] == "routine"
    assert review.ensure_routines(cfg, book, NOW) == (0, problems)  # same week: not again
    book.finish(item["id"], NOW, "owner")
    assert review.ensure_routines(cfg, book, NOW)[0] == 0  # done this week: not made again either
    assert review.ensure_routines(cfg, book, dt.datetime(2026, 11, 30, 9, 0))[0] == 1  # next week's
    for n in range(4):
        book.create(monday, title=f"事 {n}", kind="pay", kol="Ana", due="2026-11-24")
    friday_four = dt.datetime(2026, 12, 4, 16, 30)
    nxt = book.by_key("routine:weekly-report:2026-W49")
    assert nxt["id"] in [i["id"] for i in nudge.plan(cfg, book, friday_four)]  # its day: it joins at once
    review.merge(cfg, book, {**ROW, "ID": "routine"}, {"items": []}, NOW)


def test_a_ledger_whose_reaction_column_is_still_called_by_opens_and_takes_reactions(tmp_path):
    """2026-11-30: the column was renamed to "who" in the code, the real ledger kept "by", and every press failed."""
    path = tmp_path / "old.sqlite3"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE reaction (id INTEGER PRIMARY KEY AUTOINCREMENT, shown_id INTEGER NOT NULL DEFAULT 0, "
                "item_id INTEGER NOT NULL, at TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', "
                "\"by\" TEXT NOT NULL DEFAULT 'owner', channel TEXT NOT NULL DEFAULT '', "
                "minutes INTEGER NOT NULL DEFAULT -1)")
    old.execute("INSERT INTO reaction (item_id, at, action, \"by\") VALUES (1, '2026-11-29 10:00', 'done', 'owner')")
    old.commit()
    old.close()
    book = lg.Ledger(path)
    assert "who" in {r["name"] for r in book.db.execute("PRAGMA table_info(reaction)")}
    item = book.create(NOW, title="事", kind="pay", kol="Ana")
    book.react(item["id"], NOW, "done", by="session")
    assert [r["who"] for r in book.reactions_since("0000")] == ["owner", "session"]
    book.close()
    lg.Ledger(path).close()  # a second open finds nothing left to rename


def test_summaries_of_the_last_two_weeks_can_be_read_again(monkeypatch, tmp_path):
    folder = tmp_path / "日结"
    folder.mkdir()
    (folder / "2026-11-27-开工.md").write_text("# 2026-11-27 开工小结\n\n**先付款**\n\n## 今天先做这三件\n1. 付款\n",
                                            encoding="utf-8")
    (folder / "2026-11-27-收工.md").write_text("# 2026-11-27 收工小结\n\n清了两件\n", encoding="utf-8")
    (folder / "2026-11-01-开工.md").write_text("# 太早了\n", encoding="utf-8")
    (folder / "周复盘-2026-W48.md").write_text("# 周复盘\n\n按时 2/3\n", encoding="utf-8")
    (folder / "笔记.md").write_text("不是小结\n", encoding="utf-8")
    listed = run(monkeypatch, tmp_path, ["list"])
    got = [(s["day"], s["title"]) for s in listed["summaries"]]
    assert ("2026-11-27", "收工小结") in got and ("2026-11-27", "开工小结") in got
    assert got.index(("2026-11-27", "收工小结")) < got.index(("2026-11-27", "开工小结"))
    assert not any(d == "2026-11-01" for d, _ in got) and any(t.startswith("周复盘") for _, t in got)
    first = next(s for s in listed["summaries"] if s["title"] == "开工小结")
    assert first["body"].startswith("**先付款**") and first["id"] == "2026-11-27-开工"
