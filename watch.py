"""查谈成的 YouTube 达人有没有发带 YourShop 链接的新视频。开关 watch.enabled，默认关。

全程不调模型：频道订阅源用 XML 解析（拒收带 DOCTYPE/ENTITY 的），简介里的链接用正则找。命中后只做两件事：挂一条
“核对上线”，谈了固定费的确认账上有一条“付款”。永远不销任何账。视频标题清洗、截到 80 字才入账，视频网址由校验过的
视频 ID 自己拼，不用订阅源里的原文。每位达人最多 6 小时查一次，每轮最多查 10 位。"""

from __future__ import annotations

import datetime as dt
import re
import xml.etree.ElementTree as ET

import clean
import fetch
import ledger as lg
import review
import sources

FIELDS = "ID,KOL,平台,频道链接,意向,AFF码"
UCID = re.compile(r"UC[\w-]{22}")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
HANDLE = re.compile(r"(?:www\.|m\.)?youtube\.com/(@[\w.\-]{1,100})", re.I)
CHANNEL = re.compile(r"youtube\.com/channel/(UC[\w-]{22})", re.I)
LINK = re.compile(r"https?://[^\s<>\"'()]+", re.I)
YOURSHOP = "yourshop.example"  # its own domain, and anything under it
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
      "media": "http://search.yahoo.com/mrss/"}
RECENT_DAYS = 14  # an older video with the link is an old deal, not this one going live


def is_youtube(link: str) -> bool:
    return fetch.host_of(link) in ("www.youtube.com", "youtube.com", "m.youtube.com")


def channel_id(link: str, known: dict[str, str]) -> str:
    """The channel's UC… id: from the POPO sync's own record, the link itself, or the channel page."""
    for candidate in (known.get(link), known.get(link.rstrip("/"))):
        if candidate and UCID.fullmatch(candidate):
            return candidate
    m = CHANNEL.search(link)
    if m:
        return m.group(1)
    m = HANDLE.search(link)
    if not m:
        return ""
    page = fetch.get(fetch.page_url("/" + m.group(1)))
    found = re.search(rb'"(?:channelId|externalId)":"(UC[\w-]{22})"', page) or \
        re.search(rb'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"', page)
    return found.group(1).decode("ascii") if found else ""


def videos(body: bytes) -> list[dict]:
    root = ET.fromstring(body)
    out = []
    for e in root.findall("a:entry", NS):
        vid = (e.findtext("yt:videoId", "", NS) or "").strip()
        if VIDEO_ID.fullmatch(vid):
            out.append({"id": vid, "title": e.findtext("a:title", "", NS) or "",
                        "published": (e.findtext("a:published", "", NS) or "")[:10],
                        "description": e.findtext("media:group/media:description", "", NS) or ""})
    return out


def yourshop_link(description: str, aff: str) -> tuple[bool, bool]:
    """(the description has a YourShop link (with her AFF code in it, as one whole part of the link, when she has one),
    that link is on line one). A link with a backslash or a control character in it is no link: a browser and a
    parser may disagree on where it goes."""
    first = (description.strip().splitlines() or [""])[0]
    hit, on_top = False, False
    for raw in LINK.findall(description):
        url = raw.rstrip(".,;:!?")
        if "\\" in url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
            continue
        host = fetch.host_of(url)
        if host != YOURSHOP and not host.endswith("." + YOURSHOP):
            continue
        if aff and aff.lower() not in [p.lower() for p in re.split(r"[/?&=#.]+", url.split("://", 1)[-1])]:
            continue
        hit = True
        on_top = on_top or url in first
    return hit, on_top


def record(cfg: dict, book: lg.Ledger, row: dict, video: dict, on_top: bool, now: dt.datetime) -> dict:
    kid, name = str(row.get("ID") or ""), str(row.get("KOL") or "")
    url = f"https://www.youtube.com/watch?v={video['id']}"
    published = lg.parse_due(video["published"]) or now.date().isoformat()
    stats = {"live": 0, "pay": 0}
    title = "核对上线：" + clean.line(clean.no_links(video["title"]), clean.LIMITS["video_title"])
    detail = (f"{published} 发布 {url}。YourShop 链接{'在' if on_top else '不在'}简介第一行。"
              "置顶评论要人工看。")
    have = book.by_key(f"{kid}:live-{video['id']}")
    if have is None:
        book.create(now, key=f"{kid}:live-{video['id']}", title=title, kind="live", kol_id=kid, kol=name, detail=detail,
                    due=review.default_due(cfg, "live", now), source="watch")
        stats["live"] = 1
    elif have["status"] == "open":
        book.update(have["id"], now, detail=detail)
    if "固" in str(row.get("意向") or ""):  # a fixed fee: once it is live, it is time to pay
        due = lg.add_workdays(dt.date.fromisoformat(published), int(cfg["sla_days"]["pay"])).isoformat()
        pays = [i for i in book.items("open", kol_id=kid) if i["kind"] == "pay"]
        # a payment already settled since this video went live (or this very one, closed): none is made again
        settled = [i for i in book.items(None, kol_id=kid) if i["kind"] == "pay" and i["status"] != "open"
                   and (i["closed"][:10] >= published or i["key"] == f"{kid}:pay-{video['id']}")]
        if not pays and not settled:
            book.create(now, key=f"{kid}:pay-{video['id']}", title="提交付款", kind="pay", kol_id=kid, kol=name,
                        detail=f"{published} 上线 {url}，截止按发布后 {cfg['sla_days']['pay']} 个工作日算。", due=due,
                        source="watch")
            stats["pay"] = 1
        for item in pays:
            if not item["due_locked"] and (not item["due"] or item["due"][:10] > due):
                book.update(item["id"], now, due=due)
    return stats


def run(cfg: dict, book: lg.Ledger, now: dt.datetime) -> tuple[dict, list[str]]:
    """One round: the YouTube KOLs not looked at for every_hours, at most per_run of them, longest unlooked first."""
    wc = cfg["watch"]
    out, errors = {"looked": 0, "live": 0, "pay": 0}, []
    if not wc["enabled"]:
        return out, errors
    last = lg.due_moment(str(book.kv("watch:round") or ""))
    if last and now - last < dt.timedelta(minutes=50):  # the sheet is asked at most once an hour for this
        return out, errors
    book.set_kv("watch:round", lg.stamp(now))
    rows = [r for r in sources.sheet_rows(cfg, "已谈成", FIELDS)
            if is_youtube(str(r.get("频道链接") or "")) and "youtube" in (str(r.get("平台") or "youtube")).lower()]
    due_rows = []
    for r in rows:
        seen = book.kv(f"watch:{r.get('ID')}") or {}
        at = lg.due_moment(str(seen.get("at") or ""))
        if at is None or now - at >= dt.timedelta(hours=wc["every_hours"]):
            due_rows.append((at or dt.datetime.min, r, seen))
    due_rows.sort(key=lambda x: x[0])
    known = sources.popo_ucids(cfg)
    since = (now - dt.timedelta(days=RECENT_DAYS)).date().isoformat()
    for _, row, seen in due_rows[:wc["per_run"]]:
        kid = str(row.get("ID") or "")
        ucid = str(seen.get("ucid") or "")
        if not re.fullmatch(r"K[0-9]{3,6}", kid):
            continue
        try:
            ucid = ucid if UCID.fullmatch(ucid) else channel_id(str(row.get("频道链接") or ""), known)
            if not ucid:
                raise fetch.FetchError("找不到频道 ID")
            feed = fetch.get(fetch.page_url(f"/feeds/videos.xml?channel_id={ucid}"), xml=True)
            for video in videos(feed):
                if video["published"] < since:
                    continue
                hit, on_top = yourshop_link(video["description"], str(row.get("AFF码") or "").strip())
                if hit:
                    got = record(cfg, book, row, video, on_top, now)
                    out["live"] += got["live"]
                    out["pay"] += got["pay"]
        except (fetch.FetchError, ET.ParseError, ValueError) as e:
            errors.append(f"查视频 {kid}: {type(e).__name__ if isinstance(e, ET.ParseError) else e}")
        except Exception as e:  # noqa: BLE001  one KOL's trouble never keeps the others from their turn
            errors.append(f"查视频 {kid}: {type(e).__name__}")
        finally:
            book.set_kv(f"watch:{kid}", {"at": lg.stamp(now), "ucid": ucid if UCID.fullmatch(ucid) else ""})
        out["looked"] += 1
    return out, errors
