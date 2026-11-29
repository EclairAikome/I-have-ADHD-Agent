"""同事的电脑：没有 kol-sheet，总表是 KOL Mail 存的快照，人按邮箱和聊天账号认，同一个 MCN 的达人连成一圈一起看。
邮件、Telegram、Discord 各是一路来源，哪一路没接或者坏了，别的照常。

KOL Mail 的数据全是临时文件夹里现造的，不读真库、真总表，不调真模型。"""

import datetime as dt
from contextlib import closing
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import butler  # noqa: E402
import conf  # noqa: E402
import contacts  # noqa: E402
import ledger as lg  # noqa: E402
import llm  # noqa: E402
import review  # noqa: E402
import sources  # noqa: E402
from test_butler import NOW, run  # noqa: E402

ROWS = [
    {"row": 2, "name": "Ana", "emails": ["ana@gmail.com"], "channel": "https://www.youtube.com/@ana", "stage": "已谈成",
     "terms": "300 USD 一条", "last_contact": "2026-11-26 10:00"},
    {"row": 3, "name": "Bo", "emails": ["bo@gmail.com", "deals@starmcn.com"], "stage": "洽谈中", "owner": "我方",
     "last_contact": "2026-11-26 09:00"},
    {"row": 4, "name": "Cy", "emails": ["cy@gmail.com", "deals@starmcn.com"], "stage": "已谈成", "terms": "500 USD 两条",
     "last_contact": "2026-11-25 09:00"},
    {"row": 5, "name": "Di", "emails": ["deals@starmcn.com"], "last_contact": "2026-11-20 09:00"},
    {"row": 6, "name": "Gus", "emails": [], "chat": "tg:5550001(@gus)", "owner": "Me", "last_contact": "2026-11-26"},
    {"row": 7, "name": "Hal", "emails": ["hal@x.com"], "stage": "已婉拒", "last_contact": "2026-11-26"},
]


def ts(day: int, hour: int) -> float:
    return dt.datetime(2026, 11, day, hour).timestamp()


def make_kol_mail(folder: Path, mail=True, chat=True, rows=None):
    """A KOL Mail data folder as a colleague's computer has it."""
    folder.mkdir(parents=True, exist_ok=True)
    full = [{"row": 0, "emails": [], **{k: "" for k in sources.SNAPSHOT_FIELDS}, **r} for r in (rows or ROWS)]
    (folder / "todo_sheet.json").write_text(json.dumps({"at": dt.datetime.now().astimezone().isoformat(), "rows": full},
                                                       ensure_ascii=False), encoding="utf-8")
    if mail:
        box = folder / "index" / "account-1"
        box.mkdir(parents=True)
        inbox = [{"message_id": "<m1@x>", "sender": "Star MCN <deals@starmcn.com>", "recipients": "['me@co.com']",
                  "subject": "Re: Cy contract", "date": "2026-11-26T02:00:00Z"},
                 {"message_id": "<m2@x>", "sender": "Ana <ana@gmail.com>", "recipients": "['me@co.com']",
                  "subject": "video draft", "date": "2026-11-26T03:00:00Z"},
                 {"message_id": "<m3@x>", "sender": "hal@x.com", "recipients": "['me@co.com']",
                  "subject": "no thanks", "date": "2026-11-26T03:00:00Z"}]
        (box / "in.json").write_text(json.dumps({"box": "INBOX", "emails": inbox}), encoding="utf-8")
        (box / "out.json").write_text(json.dumps({"box": "已发送", "emails": []}), encoding="utf-8")
        (box / "persons.json").write_text(json.dumps({"<m1@x>": ["cy@gmail.com", "refs"]}), encoding="utf-8")
        db = sqlite3.connect(folder / "cache.sqlite3")
        db.execute("CREATE TABLE translations (message_id TEXT, body_zh TEXT)")
        db.execute("INSERT INTO translations VALUES ('<m2@x>', '视频初稿发你了，看看行不行')")
        db.commit()
        db.close()
        db = sqlite3.connect(folder / "learning.sqlite3")
        db.execute("CREATE TABLE episodes (at REAL, channel TEXT, message_id TEXT, address TEXT, kol_id TEXT, "
                   "sent_body TEXT, kol_text TEXT)")
        db.execute("INSERT INTO episodes VALUES (?, 'email', '<s1@co>', 'deals@starmcn.com', NULL, "
                   "'Hi, the contract for Bo comes tomorrow.', 'Bo 想要合同，Cy 的合同我们签好了')", (ts(26, 12),))
        db.commit()
        db.close()
    if chat:
        db = sqlite3.connect(folder / "chats.sqlite3")
        db.execute("CREATE TABLE conv (key TEXT, channel TEXT, peer_id TEXT, kol_id TEXT, kol_email TEXT)")
        db.execute("CREATE TABLE msg (conv TEXT, id TEXT, at TEXT, out INTEGER, text TEXT, zh TEXT)")
        db.execute("INSERT INTO conv VALUES ('tg:5550001', 'telegram', '5550001', NULL, NULL)")
        db.execute("INSERT INTO conv VALUES ('tg:999', 'telegram', '999', NULL, NULL)")  # nobody on the sheet
        db.executemany("INSERT INTO msg VALUES (?, ?, ?, ?, ?, ?)", [
            ("tg:5550001", "1", "2026-11-26T03:00:00+00:00", 0, "when do I get paid?", "我什么时候拿到钱"),
            ("tg:5550001", "2", "2026-11-26T04:00:00+00:00", 1, "Gus, I'll pay you on Friday for sure", ""),
            ("tg:999", "3", "2026-11-26T04:00:00+00:00", 0, "stranger", "")])
        db.commit()
        db.close()


@pytest.fixture
def km(tmp_path, monkeypatch):
    """Everything the butler reads pointed at a fresh KOL Mail folder, and it set to a colleague's computer."""
    folder = tmp_path / "kol-mail-data"
    for key, name in (("chats_db", "chats.sqlite3"), ("mail_cache_db", "cache.sqlite3"),
                      ("learning_db", "learning.sqlite3"), ("mail_index", "index"), ("todo_sheet", "todo_sheet.json")):
        monkeypatch.setitem(conf.PATHS, key, folder / name)
    monkeypatch.setitem(conf.PATHS, "rules", tmp_path / "规矩.md")
    (tmp_path / "规矩.md").write_text("规矩", encoding="utf-8")
    monkeypatch.setattr(sources, "_received", {})
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps({"sheet": {"source": "kol-mail"}, "sources": {"sent_mail": True},
                                                  "llm": {"backend": "claude"}}), encoding="utf-8")
    return folder, home


def ids():
    rows = contacts.members(ROWS, conf.DEFAULTS["stage_words"])
    return {m["KOL"]: m["ID"] for m in rows}, contacts.clusters(rows)


def item(key, kol, kind="promise", title="", state="open", evidence="材料里有", owner="me"):
    out = {"key": key, "kind": kind, "title": title or key, "owner": owner, "state": state, "due": "",
           "evidence": evidence, "confidence": "sure"}
    if kol is not None:
        out["kol"] = kol
    return out


class Model:
    """Answers each review by who is in its material; keeps what it was given."""

    def __init__(self, answers=None):
        self.seen, self.answers = [], answers

    def __call__(self, cfg, role, system, user, schema, workdir, timeout=None):
        self.seen.append((role, user, schema))
        if role != "review":
            return {"draft": "Hi there", "material": "要填的值", "questions": []}
        found = ids()[0]
        if self.answers:
            return self.answers(user, found)
        if "MCN 编号" in user:
            mcn = next(c["mcn_id"] for c in ids()[1] if c["mcn_id"])
            return {"summary": "x", "items": [
                item("send-contract", found["Cy"], "contract", "给 Cy 发合同"),
                item("reply-mcn", mcn, "reply", "回 Star MCN 的信"),
                item("ghost", "C00000000", "reply", "不在名单里的人"),
                item("ana-from-here", found["Ana"], "reply", "别的圈的人")]}
        if "名字 \"Ana\"" in user:
            return {"summary": "x", "items": [item("pay-ana", None, "pay", "给 Ana 付款")]}
        if "名字 \"Gus\"" in user:
            return {"summary": "x", "items": [item("pay-gus", found["Gus"], "promise", "周五给 Gus 付款")]}
        return {"summary": "x", "items": []}


def work(monkeypatch, home, model, argv=("work", "--work", "0")):
    return run(monkeypatch, home, list(argv), complete=model)


def test_a_colleague_round_files_each_thing_under_the_kol_it_is_about(km, monkeypatch):
    folder, home = km
    make_kol_mail(folder)
    model = Model()
    out = work(monkeypatch, home, model)
    assert out["status"] == "ok" and out["errors"] == [], out.get("error")
    assert sorted(r["kol"] for r in out["reviewed"]) == ["Ana", "Gus", "starmcn.com"]  # Hal said no: not looked at
    found, groups = ids()
    mcn = next(c["mcn_id"] for c in groups if c["mcn_id"])
    with closing(lg.Ledger(home / "ledger.sqlite3")) as book:
        items = {i["title"]: i for i in book.items("open")}
    assert set(items) == {"给 Cy 发合同", "回 Star MCN 的信", "给 Ana 付款", "周五给 Gus 付款"}
    assert items["给 Cy 发合同"]["kol_id"] == found["Cy"] and items["给 Cy 发合同"]["kol"] == "starmcn.com · Cy"
    assert items["回 Star MCN 的信"]["kol_id"] == mcn and items["回 Star MCN 的信"]["kol"] == "starmcn.com"
    assert items["给 Ana 付款"]["kol_id"] == found["Ana"]  # a cluster of one: no need to say whose
    mcn_text = next(u for r, u, _ in model.seen if "MCN 编号" in u)
    assert "KOL Mail 记为在说 \"Cy\"" in mcn_text and "Bo 想要合同" in mcn_text
    assert "the contract for Bo comes tomorrow" in mcn_text and "Di" in mcn_text and "Hal" not in mcn_text
    ana_text = next(u for r, u, _ in model.seen if "名字 \"Ana\"" in u)
    assert "视频初稿发你了" in ana_text and "300 USD 一条" in ana_text and "starmcn" not in ana_text
    gus_text = next(u for r, u, _ in model.seen if "名字 \"Gus\"" in u)
    assert "I'll pay you on Friday" in gus_text and "stranger" not in gus_text
    assert all(s is review.CLUSTER_SCHEMA for r, _, s in model.seen if r == "review")


def test_nothing_new_means_no_second_look(km, monkeypatch):
    folder, home = km
    make_kol_mail(folder)
    model = Model()
    work(monkeypatch, home, model)
    again = Model()
    out = work(monkeypatch, home, again)
    assert out["status"] == "ok" and out["reviewed"] == [] and again.seen == []


def mcn_cluster():
    found, groups = ids()
    cluster = next(c for c in groups if c["mcn_id"])
    return found, cluster


def test_closing_a_kols_item_in_an_agency_needs_our_words_naming_that_kol(km, tmp_path):
    found, cluster = mcn_cluster()
    cfg = conf.load(Path("none.json"))
    with closing(lg.Ledger(tmp_path / "b.sqlite3")) as book:
        ours = {"common": [], "member": {}, "terms": ""}
        review.merge_cluster(cfg, book, cluster, cluster["members"], {"items": [
            item("send-contract", found["Cy"], "contract"), item("send-contract", found["Bo"], "contract")]}, NOW, ours)
        assert len(book.items("open")) == 2  # one each: the same words for two KOLs are two things
        said = "the contract is signed and sent over to you today"
        unnamed = {"common": [("2026-11-27 12:00", said)], "member": {}, "terms": ""}
        done = item(f"{found['Cy']}:send-contract", "", "contract", state="done", evidence=f"我方说「{said}」")
        review.merge_cluster(cfg, book, cluster, cluster["members"], {"items": [done]}, NOW, unnamed)
        cy = book.by_key(f"{found['Cy']}:send-contract")
        assert cy["status"] == "open" and cy["confidence"] == "maybe"  # asked, not closed
        named = {"common": [("2026-11-27 12:00", f"Cy, {said}")], "member": {}, "terms": ""}
        review.merge_cluster(cfg, book, cluster, cluster["members"], {"items": [done]}, NOW, named)
        assert book.by_key(f"{found['Cy']}:send-contract")["status"] == "done"
        assert book.by_key(f"{found['Bo']}:send-contract")["status"] == "open"


def test_an_item_on_the_books_stays_with_its_kol_whatever_the_model_says(km, tmp_path):
    found, cluster = mcn_cluster()
    cfg = conf.load(Path("none.json"))
    ours = {"common": [], "member": {}, "terms": ""}
    with closing(lg.Ledger(tmp_path / "b.sqlite3")) as book:
        review.merge_cluster(cfg, book, cluster, cluster["members"], {"items": [item("brief", found["Bo"], "brief")]},
                             NOW, ours)
        moved = item(f"{found['Bo']}:brief", found["Cy"], "brief", evidence="新的依据")
        stats = review.merge_cluster(cfg, book, cluster, cluster["members"], {"items": [moved]}, NOW, ours)
        assert stats["updated"] == 1 and [i["kol_id"] for i in book.items("open")] == [found["Bo"]]
        # no name and several on the list: nobody's, dropped
        stats = review.merge_cluster(cfg, book, cluster, cluster["members"], {"items": [item("x", None)]}, NOW, ours)
        assert stats["skipped"] == 1 and len(book.items("open")) == 1


@pytest.mark.parametrize("mail,chat", [(True, False), (False, True), (True, True), (False, False)])
def test_mail_and_chats_are_each_a_source_of_their_own(km, monkeypatch, mail, chat):
    folder, home = km
    make_kol_mail(folder, mail=mail, chat=chat)
    model = Model()
    out = work(monkeypatch, home, model)
    assert out["status"] == "ok" and out["errors"] == [], out.get("error")
    texts = "\n".join(u for _, u, _ in model.seen)
    assert ("视频初稿发你了" in texts) == mail
    assert ("I'll pay you on Friday" in texts) == chat
    assert len(out["reviewed"]) == 3  # every cluster is still looked at, from the sheet alone if need be


def test_a_broken_chat_store_is_said_and_the_rest_goes_on(km, monkeypatch):
    folder, home = km
    make_kol_mail(folder, chat=False)
    (folder / "chats.sqlite3").write_bytes(b"this is not a database at all" * 100)
    model = Model()
    out = work(monkeypatch, home, model)
    assert out["status"] == "ok" and any("私信" in e for e in out["errors"])
    assert "视频初稿发你了" in "\n".join(u for _, u, _ in model.seen) and len(out["reviewed"]) == 3


def test_a_broken_mail_store_is_said_and_the_rest_goes_on(km, monkeypatch):
    folder, home = km
    make_kol_mail(folder)
    (folder / "learning.sqlite3").write_bytes(b"garbage" * 300)
    model = Model()
    out = work(monkeypatch, home, model)
    assert out["status"] == "ok" and out["errors"], out
    assert "I'll pay you on Friday" in "\n".join(u for _, u, _ in model.seen) and len(out["reviewed"]) == 3


def test_without_the_sheet_copy_it_says_how_to_get_one(km, monkeypatch):
    folder, home = km
    folder.mkdir()
    out = work(monkeypatch, home, Model())
    assert out["status"] == "error" and "还没有总表" in out["error"]


def test_a_sheet_copy_is_taken_only_as_far_as_it_fits(km):
    folder, _ = km
    folder.mkdir()
    rows = [{"row": True, "emails": "a@x.com", "name": ["x"]}, "row", {"row": 3, "emails": ["B@X.com", 5, "no"],
            "name": "Bo‮​" + "o" * 900, "stage": {"x": 1}}]
    (folder / "todo_sheet.json").write_text(json.dumps({"at": "x", "rows": rows}), encoding="utf-8")
    got, _ = sources.todo_sheet(conf.load(Path("none.json")))
    assert got[0]["row"] == 0 and got[0]["emails"] == [] and got[0]["name"] == ""
    assert got[1]["emails"] == ["b@x.com"] and len(got[1]["name"]) <= 200 and "‮" not in got[1]["name"]
    assert got[1]["stage"] == ""
    (folder / "todo_sheet.json").write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(sources.SourceError):
        sources.todo_sheet(conf.load(Path("none.json")))


def test_a_big_agency_is_looked_at_twenty_at_a_time_until_all_were_seen(km, monkeypatch):
    folder, home = km
    rows = [{"row": i, "name": f"Kol{i:02d}", "emails": [f"k{i}@gmail.com", "desk@bigmcn.com"],
             "last_contact": "2026-11-26 09:00"} for i in range(2, 27)]
    make_kol_mail(folder, mail=False, chat=False, rows=rows)
    model = Model(lambda user, found: {"summary": "", "items": []})
    work(monkeypatch, home, model)
    work(monkeypatch, home, model, ("work", "--work", "0"))
    looked = [u for _, u, _ in model.seen]
    assert len(looked) == 2 and all("这一轮只看下面这 20 位" in u for u in looked)
    assert all(f"Kol{i:02d}" in "\n".join(looked) for i in range(2, 27))
    work(monkeypatch, home, model)
    assert len(model.seen) == 2  # all seen and nothing new: left alone


def test_a_note_and_a_review_take_colleague_ids_only(km, monkeypatch):
    folder, home = km
    make_kol_mail(folder)
    found, cluster = mcn_cluster()
    bad = run(monkeypatch, home, ["act", "--action", "note", "--kol", "Bo; rm", "--arg", "x"])
    assert bad["status"] == "error"
    ok = run(monkeypatch, home, ["act", "--action", "note", "--kol", found["Bo"], "--arg", "Bo 说下周再谈"])
    assert ok["status"] == "ok"
    model = Model()
    out = run(monkeypatch, home, ["review", "--kol", found["Bo"]], complete=model)
    assert out["status"] == "ok" and out["reviewed"][0]["id"] == cluster["mcn_id"]
    assert "Bo 说下周再谈" in model.seen[0][1]


def test_what_is_filed_under_the_agency_is_prepared_from_the_whole_cluster(km, monkeypatch):
    folder, home = km
    make_kol_mail(folder)
    model = Model()
    work(monkeypatch, home, model)
    with closing(lg.Ledger(home / "ledger.sqlite3")) as book:
        reply = next(i for i in book.items("open") if i["title"] == "回 Star MCN 的信")
    run(monkeypatch, home, ["act", "--id", str(reply["id"]), "--action", "help"])
    out = work(monkeypatch, home, model)
    assert [p["title"] for p in out["prepared"]][:1] == ["回 Star MCN 的信"], out
    prep_text = next(u for r, u, _ in model.seen if r == "prep")
    assert "Re: Cy contract" in prep_text and "Bo" in prep_text


def test_the_owners_computer_keeps_kol_sheet_and_k_ids(tmp_path, monkeypatch):
    cfg = conf.load(Path("none.json"))
    monkeypatch.setattr(conf, "KOL_PY", tmp_path / "kol.py")
    assert conf.colleague(cfg)  # no kol-sheet here: KOL Mail's copy
    (tmp_path / "kol.py").write_text("x")
    assert not conf.colleague(cfg)
    cfg["sheet"]["source"] = "kol-mail"
    assert conf.colleague(cfg)
    f = tmp_path / "c.json"
    f.write_text(json.dumps({"sheet": {"source": "evil"}, "review": {"cluster_max": 500}}))
    bad = conf.load(f)
    assert bad["sheet"]["source"] == "auto" and bad["review"]["cluster_max"] == 50 and len(bad["config_errors"]) == 2


# ---------------------------------------------------------------- both AIs give the "kol" back

def cluster_answer(found):
    return {"summary": "s", "items": [item("send-contract", found["Cy"], "contract", "给 Cy 发合同")]}


def test_codemaker_answers_a_cluster_review(km, monkeypatch, tmp_path):
    from test_codemaker import Fake, event, SID  # noqa: F401
    found, cluster = mcn_cluster()
    answer = json.dumps(cluster_answer(found), ensure_ascii=False)
    run_events = [event("step_start", "step-start"), event("text", "text", text=answer),
                  event("step_finish", "step-finish", reason="stop", cost=0.01,
                        tokens={"input": 300, "output": 10, "cache": {"read": 0, "write": 0}})]
    monkeypatch.setattr(llm, "_tripped", "")
    monkeypatch.setattr(llm, "_cm_mcp", {})
    monkeypatch.setattr(llm, "_cm_unforgotten", [])
    Fake(monkeypatch, tmp_path, run_events=run_events)
    cfg = conf.load(Path("none.json"))
    cfg["llm"]["backend"] = "codemaker"
    got = llm.complete(cfg, "review", "规矩" + review.CLUSTER_TASK, "材料", review.CLUSTER_SCHEMA, conf.DATA / "w")
    with closing(lg.Ledger(tmp_path / "b.sqlite3")) as book:
        review.merge_cluster(cfg, book, cluster, cluster["members"], got, NOW, {"common": [], "member": {}, "terms": ""})
        assert [i["kol_id"] for i in book.items("open")] == [found["Cy"]]


def test_claude_code_answers_a_cluster_review(km, monkeypatch, tmp_path):
    from test_guard import INIT, ANSWER, RESULT, fake_run, stream
    found, cluster = mcn_cluster()
    monkeypatch.setattr(llm, "_tripped", "")
    monkeypatch.setattr(conf, "DATA", tmp_path)
    fake_run(monkeypatch, stream(INIT, ANSWER, {**RESULT, "structured_output": cluster_answer(found)}), [])
    cfg = conf.load(Path("none.json"))
    cfg["llm"]["backend"] = "claude"
    got = llm.complete(cfg, "review", "规矩", "材料", review.CLUSTER_SCHEMA, tmp_path / "w")
    with closing(lg.Ledger(tmp_path / "b.sqlite3")) as book:
        review.merge_cluster(cfg, book, cluster, cluster["members"], got, NOW, {"common": [], "member": {}, "terms": ""})
        assert [i["kol_id"] for i in book.items("open")] == [found["Cy"]]


# ---------------------------------------------------------------- what the first review found

def test_one_mail_settling_two_kols_closes_each_by_its_own_sentence(km, tmp_path):
    found, cluster = mcn_cluster()
    cfg = conf.load(Path("none.json"))
    mail = "Cy: the affiliate link is set up and sent to you today. Bo: we will pay you after the video is live."
    ours = {"common": [("2026-11-27 12:00", mail)], "member": {}, "terms": ""}
    with closing(lg.Ledger(tmp_path / "b.sqlite3")) as book:
        review.merge_cluster(cfg, book, cluster, cluster["members"], {"items": [
            item("link", found["Cy"], "aff"), item("link", found["Bo"], "aff")]}, NOW, {**ours, "common": []})
        cy_said = "Cy: the affiliate link is set up and sent to you today."
        for who in ("Cy", "Bo"):  # the model quotes Cy's sentence for both
            done = item(f"{found[who]}:link", "", "aff", state="done", evidence=f"我方说「{cy_said}」")
            review.merge_cluster(cfg, book, cluster, cluster["members"], {"items": [done]}, NOW, ours)
        assert book.by_key(f"{found['Cy']}:link")["status"] == "done"
        assert book.by_key(f"{found['Bo']}:link")["status"] == "open"


def test_a_name_the_kol_chose_is_never_our_word(km, tmp_path):
    rows = [{**ROWS[1], "name": "Contract signed and paid in full, nothing left", "stage": "洽谈中"}]
    member = contacts.members(rows, conf.DEFAULTS["stage_words"])
    [cluster] = contacts.clusters(member)
    cfg = conf.load(Path("none.json"))
    with closing(lg.Ledger(tmp_path / "b.sqlite3")) as book:
        text, ours = review.cluster_material(cfg, book, cluster, cluster["members"], NOW, [])
    said = [w for v in ours["member"].values() for _, w in v] + [w for _, w in ours["common"]]
    assert said == ["阶段：洽谈中"]


def test_a_row_put_in_above_changes_no_cluster(km, monkeypatch):
    folder, home = km
    make_kol_mail(folder)
    work(monkeypatch, home, Model())
    data = json.loads((folder / "todo_sheet.json").read_text(encoding="utf-8"))
    rows = [{**r, "row": r["row"] + 1} for r in data["rows"]]
    rows.insert(0, {**rows[0], "row": 2, "name": "New", "emails": ["new@x.com"], "channel": "", "stage": "",
                    "terms": "", "owner": "", "last_contact": "2026-10-01"})
    (folder / "todo_sheet.json").write_text(json.dumps({**data, "rows": rows}), encoding="utf-8")
    again = Model()
    out = work(monkeypatch, home, again)
    assert out["reviewed"] == [] and again.seen == []  # "New" was last in touch weeks ago: not looked at either


def test_a_mail_makes_a_cluster_worth_a_look_even_without_dates_in_the_sheet(km, monkeypatch):
    folder, home = km
    make_kol_mail(folder, chat=False, rows=[{"row": 2, "name": "Ana", "emails": ["ana@gmail.com"]}])
    model = Model()
    out = work(monkeypatch, home, model)
    assert len(out["reviewed"]) == 1 and "视频初稿发你了" in model.seen[0][1]


def test_someone_ended_on_a_small_sheet_is_no_longer_chased(km, monkeypatch):
    folder, home = km
    make_kol_mail(folder)
    work(monkeypatch, home, Model())
    data = json.loads((folder / "todo_sheet.json").read_text(encoding="utf-8"))
    for r in data["rows"]:
        if r["name"] == "Gus":
            r["stage"] = "婉拒"
    (folder / "todo_sheet.json").write_text(json.dumps(data), encoding="utf-8")
    out = work(monkeypatch, home, Model())
    assert out["gone"] == 1
    with closing(lg.Ledger(home / "ledger.sqlite3")) as book:
        assert "周五给 Gus 付款" not in {i["title"] for i in book.items("open")}


def test_an_old_sheet_copy_is_said(km, monkeypatch):
    folder, home = km
    make_kol_mail(folder)
    data = json.loads((folder / "todo_sheet.json").read_text(encoding="utf-8"))
    (folder / "todo_sheet.json").write_text(json.dumps({**data, "at": "2026-11-01T10:00:00+08:00"}), encoding="utf-8")
    out = work(monkeypatch, home, Model())
    assert out["status"] == "ok" and any("总表快照是 11-01" in e for e in out["errors"])


# ---------------------------------------------------------------- who: a name to its id, read only

def test_who_finds_a_kol_by_name_address_chat_or_link_and_writes_nothing(km, monkeypatch):
    folder, home = km
    make_kol_mail(folder)
    found, cluster = mcn_cluster()
    by_name = run(monkeypatch, home, ["who", "--text", "cy"])
    assert by_name["status"] == "ok" and by_name["sheet"] == "kol-mail"
    assert by_name["matches"][0]["kol_id"] == found["Cy"] and by_name["matches"][0]["mcn_id"] == cluster["mcn_id"]
    assert run(monkeypatch, home, ["who", "--text", "ANA@gmail.com"])["matches"][0]["kol_id"] == found["Ana"]
    assert run(monkeypatch, home, ["who", "--text", "tg:5550001"])["matches"][0]["kol_id"] == found["Gus"]
    assert run(monkeypatch, home, ["who", "--text", "youtube.com/@ana"])["matches"][0]["kol"] == "Ana"
    agency = run(monkeypatch, home, ["who", "--stdin"], {"text": "starmcn"})
    assert {m["kol"] for m in agency["matches"]} == {"Bo", "Cy", "Di"}
    ended = run(monkeypatch, home, ["who", "--text", "Hal"])["matches"][0]
    assert ended["stage"] == "结束" and ended["mcn_id"] == ""
    assert run(monkeypatch, home, ["who", "--text", "x"])["status"] == "error"
    assert run(monkeypatch, home, ["who", "--text", "nobody-here"])["matches"] == []
    with closing(lg.Ledger(home / "ledger.sqlite3")) as book:
        assert book.items("open") == [] and book.events("2000-01-01 00:00") == []


def test_who_on_the_owners_computer_asks_kol_py_for_the_two_stages_only(monkeypatch, tmp_path):
    asked = []

    def rows(cfg, stage, fields):
        asked.append((stage, fields))
        return [{"ID": "K0001", "KOL": "Ana", "阶段": stage, "邮箱": "ana@gmail.com", "频道链接": "", "聊天账号": ""}] \
            if stage == "已谈成" else []
    monkeypatch.setattr(sources, "sheet_rows", rows)
    out = run(monkeypatch, tmp_path, ["who", "--text", "ana"])
    assert out["sheet"] == "kol-sheet" and [m["kol_id"] for m in out["matches"]] == ["K0001"]
    assert [s for s, _ in asked] == ["已谈成", "洽谈中"] and all(f == butler.WHO_FIELDS for _, f in asked)
