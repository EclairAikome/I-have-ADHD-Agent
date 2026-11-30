"""收件箱：每分钟的 tick 把到点的事写进来，下一轮 work 先处理它们，再做平常的巡查。

写进来的三种事：
- follow：复查给自己定的跟进到了那天（账本 timer 表）。不管有没有新消息，这位达人都单独复查一次。
- check：对方欠的事刚到期。先复查一次看他交了没有，再决定要不要问主人。
- refresh：主人自己的事今天就到期（带钟点的，离截止不到一小时），料已经备好但放了六个小时以上，重新备一份。

每件事有去重键，同一件只进来一次。处理失败的重试三次。同一位达人的几件合成一次复查。只写账本，不调模型，不联网；
复查和备料由 butler.py 用现成的路子做。"""

from __future__ import annotations

import datetime as dt

import ledger as lg
import nudge

REFRESH_AFTER_HOURS = 6
REFRESH_WITHIN_MINUTES = 60
REVIEW_KINDS = ("follow", "check")


def schedule(cfg: dict, book: lg.Ledger, now: dt.datetime) -> int:
    """What came due since the last tick, into the inbox. Returns how many new events."""
    added = 0
    for t in book.timers_due(now):
        added += book.inbox_put(now, "follow", f"follow:{t['id']}", kol_id=t["kol_id"], payload={"why": t["why"]})
        book.timer_fired(t["id"], now)
    day = now.strftime("%Y-%m-%d")
    for item in book.items("open"):
        if not item["kol_id"] or item["confidence"] != "sure" or nudge.snoozed(item, now):
            continue
        moment = lg.due_moment(item["due"])
        if moment is None:
            continue
        if item["owner"] == "them" and moment <= now:
            added += book.inbox_put(now, "check", f"check:{item['id']}:{item['due']}", kol_id=item["kol_id"],
                                    item_id=item["id"])
        elif item["owner"] == "me" and item["prep_state"] == "ready":
            timed = len(item["due"]) > 10
            soon = (now < moment <= now + dt.timedelta(minutes=REFRESH_WITHIN_MINUTES)) if timed \
                else item["due"][:10] == day
            prepared = lg.due_moment(item["prep_at"])
            if soon and prepared is not None and now - prepared >= dt.timedelta(hours=REFRESH_AFTER_HOURS):
                added += book.inbox_put(now, "refresh", f"refresh:{item['id']}:{item['due']}", kol_id=item["kol_id"],
                                        item_id=item["id"])
    return added


def take(book: lg.Ledger, limit: int) -> tuple[dict[str, list[dict]], list[dict]]:
    """The waiting events: those that ask for a review, by KOL (at most `limit` KOLs), and the refreshes."""
    by_kol: dict[str, list[dict]] = {}
    refresh = []
    for e in book.inbox_pending(200):
        if e["kind"] in REVIEW_KINDS:
            if e["kol_id"] in by_kol or len(by_kol) < limit:
                by_kol.setdefault(e["kol_id"], []).append(e)
        elif e["kind"] == "refresh":
            refresh.append(e)
    return by_kol, refresh


def refresh_items(book: lg.Ledger, events: list[dict], now: dt.datetime) -> int:
    """A fresh preparation is asked for (the round's preparing does it); an item no longer open needs none."""
    asked = 0
    for e in events:
        item = book.get(e["item_id"])
        if item and item["status"] == "open" and item["prep_state"] == "ready":
            book.set_prep(item["id"], now, "wanted")
            asked += 1
        book.inbox_finish(e["id"], now, True)
    return asked
