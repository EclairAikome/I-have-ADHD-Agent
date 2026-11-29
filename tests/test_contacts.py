"""同事模式下认人：联系圈怎么连、编号怎么定、大圈怎么轮着看。纯计算，不读任何文件。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import contacts  # noqa: E402
import guard  # noqa: E402

WORDS = {"dealt": ["已谈成", "谈成", "签约"], "ended": ["婉拒", "放弃"]}


def row(n, name, emails=(), channel="", chat="", stage="", owner="", last=""):
    return {"row": n, "name": name, "emails": list(emails), "channel": channel, "chat": chat, "stage": stage,
            "owner": owner, "summary": "", "terms": "", "last_contact": last}


def test_one_kol_with_two_addresses_is_one_cluster_of_one():
    rows = contacts.members([row(2, "Ana", ["ana@gmail.com", "ana.biz@gmail.com"], "https://www.youtube.com/@Ana/")],
                            WORDS)
    [c] = contacts.clusters(rows)
    assert c["mcn_id"] == "" and c["id"] == rows[0]["ID"] and c["emails"] == ["ana.biz@gmail.com", "ana@gmail.com"]
    assert guard.KOL_KEY.fullmatch(c["id"]) and c["id"].startswith("C")


def test_an_mcn_with_five_kols_is_one_cluster_named_after_its_domain():
    rows = contacts.members([row(i, f"K{i}", [f"k{i}@gmail.com", "Deals@StarMCN.com"]) for i in range(2, 7)], WORDS)
    [c] = contacts.clusters(rows)
    assert len(c["members"]) == 5 and c["shared"] == ["deals@starmcn.com"] and c["mcn"] == "starmcn.com"
    assert c["id"] == c["mcn_id"] and c["mcn_id"].startswith("M") and guard.KOL_KEY.fullmatch(c["mcn_id"])
    assert contacts.shown_name(c, c["members"][0]) == "starmcn.com · K2"
    # an agency writing from a webmail address is called by the name before the "@"
    rows = contacts.members([row(2, "A", ["team.mcn@gmail.com"]), row(3, "B", ["team.mcn@gmail.com"])], WORDS)
    assert contacts.clusters(rows)[0]["mcn"] == "team.mcn"


def test_mixed_contacts_chain_into_one_cluster_and_others_stay_apart():
    rows = contacts.members([row(2, "A", ["a@x.com", "m@agency.com"]), row(3, "B", ["m@agency.com"], chat="tg:555(@b)"),
                             row(4, "C", ["c@x.com"], chat="tg:555"), row(5, "D", ["d@x.com"])], WORDS)
    groups = sorted(contacts.clusters(rows), key=lambda c: -len(c["members"]))
    assert [m["KOL"] for m in groups[0]["members"]] == ["A", "B", "C"]
    assert groups[0]["shared"] == ["m@agency.com", "tg:555"] and len(groups[1]["members"]) == 1


def test_ids_stay_the_same_when_rows_move_and_twins_are_told_apart():
    a = [row(2, "Ana", ["a@x.com"], "youtube.com/@ana"), row(3, "Bo", ["b@x.com"])]
    b = [row(9, "Bo", ["b@x.com"]), row(4, "Ana renamed", ["a@x.com"], "https://youtube.com/@ana?si=1")]
    ids_a = {m["_emails"][0]: m["ID"] for m in contacts.members(a, WORDS)}
    ids_b = {m["_emails"][0]: m["ID"] for m in contacts.members(b, WORDS)}
    assert ids_a == ids_b  # by channel, or by name and first address: not by row number
    twins = contacts.members([row(2, "X", ["x@a.com"], "twitch.tv/x"), row(3, "X", ["x2@a.com"], "twitch.tv/x")], WORDS)
    assert twins[0]["ID"] != twins[1]["ID"]


def test_a_big_cluster_is_looked_at_twenty_at_a_time_and_goes_round():
    rows = contacts.members([row(i, f"K{i}", [f"k{i}@x.com", "m@mcn.com"], last=f"2026-11-{i % 28 + 1:02d}")
                             for i in range(2, 27)], WORDS)
    [c] = contacts.clusters(rows)
    shown, state = set(), []
    for _ in range(2):
        chosen, state = contacts.pick(c, 20, set(), state)
        assert len(chosen) == 20
        shown |= {m["ID"] for m in chosen}
    assert len(shown) == 25 and state == []  # everyone seen: the go-round is over
    # what matters now always gets a place, whatever the rotation
    hot = {rows[3]["ID"], rows[7]["ID"]}
    for state in ([], [m["ID"] for m in rows[:10]]):
        chosen, _ = contacts.pick(c, 20, hot, state)
        assert hot <= {m["ID"] for m in chosen}
    small = contacts.clusters(rows[:3])[0]
    assert contacts.pick(small, 20, set(), ["x"]) == (small["members"], [])


def test_nobody_in_a_big_agency_waits_for_ever_while_the_ones_looked_at_get_items():
    rows = contacts.members([row(i, f"K{i}", [f"k{i}@x.com", "m@mcn.com"]) for i in range(2, 52)], WORDS)
    [c] = contacts.clusters(rows)
    hot, shown, state = set(), set(), []
    for _ in range(10):
        chosen, state = contacts.pick(c, 20, hot, state)
        assert len(chosen) == 20
        shown |= {m["ID"] for m in chosen}
        hot |= {m["ID"] for m in chosen[::4] + chosen[1::4] + chosen[2::4]}  # three in four come back with items
        if not state:
            break
    assert len(shown) == 50 and state == []


def test_naming_a_kol_is_a_whole_word():
    assert contacts.names_in("Ann", "Ann, the contract is sent") and not contacts.names_in("Ann", "the channel")
    assert contacts.names_in("Cy", "Cy, paid") and not contacts.names_in("Ed", "we need it, ed.")
    assert contacts.names_in("小王", "小王的合同发了") and not contacts.names_in("A", "A sent")


def test_a_display_name_in_brackets_is_never_an_account():
    assert contacts.chats_of("dc:111(tg:7000001)") == ["dc:111"]
    assert contacts.chats_of("tg:5550001(@gus); dc:42（名字）") == ["tg:5550001", "dc:42"]


def test_stage_words_and_a_turned_around_one():
    assert contacts.stage_of("已谈成", WORDS) == "已谈成"
    assert contacts.stage_of("Q4 签约 ✅", WORDS) == "已谈成"
    assert contacts.stage_of("未谈成", WORDS) == "洽谈中"
    assert contacts.stage_of("对方婉拒", WORDS) == "结束"
    assert contacts.stage_of("", WORDS) == contacts.stage_of("Negotiating", WORDS) == "洽谈中"


def test_dates_as_colleagues_write_them():
    assert contacts.when_of("2026-11-03 09:05:00") == "2026-11-03 09:05"
    assert contacts.when_of("2026/11/3") == "2026-11-03 00:00"
    assert contacts.when_of("46329") == "2026-11-03 00:00"
    assert contacts.when_of("last week") == ""


def test_whose_turn_in_a_colleagues_own_words():
    rows = contacts.members([row(2, "A", ["a@x.com"], owner="Me"), row(3, "B", ["b@x.com"], owner="Them")], WORDS)
    assert [m["待办方"] for m in rows] == ["我方", "Them"]


def test_a_row_with_nothing_to_know_it_by_is_left_out():
    assert contacts.members([row(2, "", [])], WORDS) == []
