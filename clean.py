"""模型的话进账本之前过这一道。

- 清洗：去掉控制字符、Unicode 格式字符（零宽、双向控制符）、私用区字符和命令行自己加的 system-reminder 块。
- 长度：每种字段有上限。
- 链接：标题、出处、小结里的网址一律去掉；草稿里的网址只留白名单里的（按完整网址比对），其余换成占位。
- 销账：判“做完了”“不适用”要有我方文字的原样片段作证，对方说的不算。
- 金额：草稿里的金额要在主人自己的话或总表里出现过。
- 泄漏：草稿里不许有手册、合同样本的长片段和内部用词。

这里只有规则，没有模型，也不碰文件和网络。"""

from __future__ import annotations

import re
import unicodedata

import llm

LIMITS = {"title": 200, "evidence": 500, "draft": 4000, "prep": 8000, "digest": 3000, "headline": 60,
          "question": 300, "video_title": 80}
LINK_HOLD = "【链接待主人确认】"
INTERNAL_WORDS = ("CPM", "预算线", "审批线", "底价", "风控规则")
LEAK_WINDOW = 40  # this many characters in a row from the playbook or a contract sample is a copied passage

# a domain ending: any of these, or anything at all when a path follows ("evil.club/pay")
TLDS = ("com|net|org|gg|io|co|me|tv|ly|xyz|ru|de|fr|jp|kr|cn|app|link|site|top|info|biz|us|uk|es|it|br|example|shop|"
        "store|online|live|page|to|cc|ai|dev|club|vip|pro|click|gl|sh|so|ws|fm|am|be|eu|nl|pl|in|id|th|ph|vn|my|sg|tw|"
        "hk|au|ca|mx|ar|cl|pe|tr|ua|kz|by|cz|se|no|fi|dk|at|ch|pt|gr|ro|hu|bg|ir|sa|ae|il|za|ng|ke|eg|lol|fun|bet|win|"
        "cash|money|gift|codes|game|games|stream|video|social|chat|email|team|zone|world|today|news|blog|wiki|work|"
        "tech|space|website|host|cloud|digital|network|ltd|inc|icu|cyou|bond|buzz|rest|sbs|ink|art|lat|mom")
STOP = r"\s<>\"'`（）()【】\[\]{}，。、；！？「」“”"
DOT = r"[.．｡]"  # a fullwidth or halfwidth ideographic dot is still a dot to a browser
URL = re.compile(rf"(?:https?://|www{DOT})[^{STOP}]+", re.I)
BARE = re.compile(
    rf"(?<![@\w.．｡\-/])(?:(?:[a-z0-9\-]+{DOT})+(?:{TLDS})\b(?:/[^{STOP}]*)?"
    rf"|(?:[a-z0-9\-]+{DOT})+[a-z]{{2,24}}/[^{STOP}]*"
    rf"|\d{{1,3}}(?:{DOT}\d{{1,3}}){{3}}(?::\d{{1,5}})?(?:/[^{STOP}]*)?)", re.I)
TRAIL = ".,;:!?)]}'\"”’．｡"
# variation selectors carry no meaning in text and can hide data
HIDDEN_RANGES = ((0xFE00, 0xFE0F), (0xE0100, 0xE01EF), (0x180B, 0x180F))


def text(value, limit: int) -> str:
    """Words as they may be kept: nothing invisible, nothing that flips the reading order, no reminder blocks."""
    out = []
    for ch in llm.scrub(str(value or "")):
        cat = unicodedata.category(ch)
        if ch in "\n\t":
            out.append(ch)
        elif cat in ("Zl", "Zp"):
            out.append("\n")
        elif cat in ("Cc", "Cf", "Co", "Cs", "Cn") or any(lo <= ord(ch) <= hi for lo, hi in HIDDEN_RANGES):
            continue
        else:
            out.append(ch)
    s = re.sub(r"[ \t]+\n", "\n", "".join(out))
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    return s if len(s) <= limit else s[:max(0, limit - 1)].rstrip() + "…"


def line(value, limit: int) -> str:
    return text(re.sub(r"\s+", " ", text(value, limit * 4)), limit)


def no_links(value: str) -> str:
    s = URL.sub("", str(value or ""))
    s = BARE.sub("", s)
    return re.sub(r"[ \t]{2,}", " ", s).strip()


def link_key(url: str) -> str:
    """The same address written two ways (scheme, a leading www., a trailing slash) compares equal; the path and query
    must be the same to the letter."""
    u = re.sub(r"[．｡]", ".", url.strip()).rstrip("/")
    u = re.sub(r"^https?://", "", u, flags=re.I)
    host, sep, rest = u.partition("/")
    host = host.lower()
    if host.startswith("www."):
        host = host[4:]
    return host + sep + rest


def find_links(value: str) -> list[str]:
    found = []
    for m in list(URL.finditer(value or "")) + list(BARE.finditer(URL.sub(" ", value or ""))):
        found.append(m.group(0).rstrip(TRAIL))
    return found


def fence_links(value: str, allowed) -> tuple[str, list[str]]:
    """Links outside the allowed list are replaced by a placeholder; returns (text, the links replaced)."""
    keys = {link_key(a) for a in allowed if a}
    held: list[str] = []

    def swap(m: re.Match) -> str:
        raw = m.group(0)
        url = raw.rstrip(TRAIL)
        tail = raw[len(url):]
        if link_key(url) in keys:
            return raw
        held.append(url)
        return LINK_HOLD + tail
    s = URL.sub(swap, value or "")
    # what is left between the links (each exactly as far as URL reaches) is looked at again for bare domains
    parts = re.split(f"({re.escape(LINK_HOLD)}|{URL.pattern})", s, flags=re.I)
    s = "".join(p if i % 2 else BARE.sub(swap, p) for i, p in enumerate(parts))
    return s, list(dict.fromkeys(held))


# ---------------------------------------------------------------- "done" only on our own words

def norm(value: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(value or "")).lower())


def weight(value: str) -> int:
    return sum(2 if "\u3000" <= ch <= "\u9fff" or "\uac00" <= ch <= "\ud7af" else 1 for ch in value)


QUOTED = re.compile(r"“([^”]{2,})”|「([^」]{2,})」|『([^』]{2,})』|\"([^\"]{2,})\"|‘([^’]{2,})’")


# lines that say nothing about any one thing: greetings, sign-offs, thanks. They never back a "done".
STOCK = re.compile(
    r"^\W*(?:hi|hello|hey|dear|thanks?|thank you|many thanks|cheers|best|regards|best regards|kind regards|warm regards|"
    r"sincerely|looking forward|have a (?:great|nice|good)|let me know|alex|yourshop|yourshop team|bd|"
    r"你好|您好|谢谢|多谢|感谢|此致|祝好|期待)\b.{0,60}$", re.I)


def said_lines(text_: str) -> list[str]:
    return [ln for ln in re.split(r"[\r\n]+", text_ or "") if ln.strip() and not STOCK.match(ln.strip())]


def backed_by(evidence: str, ours: list[tuple[str, str]], since: str = "", need: int = 24) -> bool:
    """True when the evidence carries a piece of our own words as they were written: a quoted piece, or a stretch of
    the evidence itself, of some length. ours: (when, what) of her messages, the mails she sent, her notes and the
    sheet's own columns; only what was said at `since` or later counts (an item cannot be done by words older than
    it, nor undone by them once she has said it is not done), and greetings and sign-offs never count."""
    hay = norm("\n".join(ln for at, said in ours if not since or str(at) >= since for ln in said_lines(said)))
    if not hay:
        return False
    pieces = [next(g for g in m.groups() if g) for m in QUOTED.finditer(evidence or "")]
    pieces += re.split(r"[，。；;,.!?！？\n：:|]", evidence or "")
    for piece in pieces:
        n = norm(piece)
        if weight(n) >= need and n in hay:
            return True
    return False


# ---------------------------------------------------------------- amounts

AMOUNT = r"\d{1,3}(?:[,. ]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?"
SCALE = r"(?:[ \t]?(k|K|千|万|w|W)(?![a-zA-Z]))?"
CODES = r"US\$|USD|EUR|GBP|RUB|CAD|AUD|JPY|CNY|RMB|BRL|MXN|R\$|C\$|A\$|\$|€|£|¥|￥|₽"
WORDS = (r"USD|EUR|GBP|RUB|CAD|AUD|JPY|CNY|RMB|BRL|MXN|US dollars?|dollars?|bucks|euros?|pounds?|美元|美金|欧元|英镑|"
         r"卢布|руб\w*|日元|円|人民币|元|块|€|\$|₽")
MONEY = re.compile(
    rf"(?:{CODES})[ \t]?({AMOUNT}){SCALE}"
    rf"|({AMOUNT}){SCALE}[ \t]?(?:{WORDS})"
    rf"|({AMOUNT})[ \t]?(?:%|％|percent\b|per cent\b)", re.I)
NUMBER = re.compile(AMOUNT)
MULTIPLY = {"k": 1000, "千": 1000, "万": 10000, "w": 10000}


def _value(raw: str) -> float | None:
    s = raw.replace(" ", "")
    if re.search(r"\d[.,]\d{3}(?:[.,]\d{1,2})?$", s) and re.search(r"[.,]\d{3}", s):  # 1,000 / 1.000 / 1.000,50
        last = re.search(r"[.,](\d{1,2})$", s)
        whole = re.sub(r"[.,]", "", s[:last.start()] if last else s)
        s = whole + (f".{last.group(1)}" if last else "")
    else:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def amounts(value: str) -> list[tuple[str, float]]:
    out = []
    for m in MONEY.finditer(value or ""):
        groups = m.groups()  # (amount, scale) for the first two forms, (amount,) for a percentage
        raw = next(g for g in (groups[0], groups[2], groups[4]) if g)
        scale = groups[1] if groups[0] else groups[3] if groups[2] else None
        v = _value(raw)
        if v is not None:
            out.append((m.group(0).strip(), v * MULTIPLY.get((scale or "").lower(), 1)))
    return out


def unbacked_amounts(draft: str, ours: str, terms: str = "") -> list[str]:
    """The amounts (money, percentages) in a draft that neither her own words (as amounts: a date or a count there
    backs nothing) nor the sheet's agreed terms and bookings ever had."""
    have = {v for _, v in amounts(ours)}
    have |= {v for v in (_value(n) for n in NUMBER.findall(terms or "")) if v is not None}
    have |= {v for _, v in amounts(terms)}  # "1.2k USD" in the terms is 1200
    return list(dict.fromkeys(raw for raw, v in amounts(draft) if v not in have))


# ---------------------------------------------------------------- leaks

def leak(draft: str, references: list[str]) -> str:
    """Why this draft must not go out ("" when it may): internal words, or a passage copied from the playbook or a
    contract sample."""
    for word in INTERNAL_WORDS:
        if word.lower() in (draft or "").lower():
            return f"草稿里出现了内部用词“{word}”"
    d = norm(draft)
    for ref in references:
        r = norm(ref)
        if len(r) < LEAK_WINDOW or len(d) < LEAK_WINDOW:
            continue
        windows = {r[i:i + LEAK_WINDOW] for i in range(0, len(r) - LEAK_WINDOW + 1)}
        if any(d[i:i + LEAK_WINDOW] in windows for i in range(0, len(d) - LEAK_WINDOW + 1)):
            return "草稿里抄了谈判手册或合同样本的原文"
    return ""


def is_foreign(value: str) -> bool:
    """A draft she may not read: mostly not Chinese."""
    letters = [ch for ch in value or "" if ch.isalpha()]
    if not letters:
        return False
    cjk = sum(1 for ch in letters if "\u4e00" <= ch <= "\u9fff")
    return cjk / len(letters) < 0.3


# ---------------------------------------------------------------- a contract sample, with the other KOL taken out

MONTHS = r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?"
DATES = [re.compile(p, re.I) for p in (
    rf"{MONTHS}[ \t]+\d{{1,2}}(?:st|nd|rd|th)?\b(?:,?[ \t]+\d{{4}})?",
    rf"\b\d{{1,2}}(?:st|nd|rd|th)?[ \t]+{MONTHS}(?:,?[ \t]+\d{{4}})?",
    r"\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?", r"\d{1,2}[/.]\d{1,2}[/.]\d{2,4}", r"\b(?:19|20)\d{2}\b")]


def redact_contract(value: str, names: list[str]) -> str:
    """Names, handles, links, ids, amounts, dates and counts out: only the structure and the wording stay."""
    s = value or ""
    # the KOL's names however spelt ("AnaPlays", "ana_plays", "Ana-Plays"): any word that holds one, punctuation aside
    wanted = {norm(n) for n in names if len(norm(n)) >= 3}
    s = re.sub(r"[\w.\-]+", lambda m: "【达人名】" if any(w in norm(m.group(0)) for w in wanted) else m.group(0), s)
    s = re.sub(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+", "【邮箱】", s)
    s = URL.sub("【链接】", s)
    s = BARE.sub("【链接】", s)
    s = re.sub(r"(?<!\w)@[\w.]{2,}", "【账号】", s)
    s = re.sub(r"\bU\d{6,}\b", "【UID】", s)
    s = re.sub(r"\b0x[0-9a-fA-F]{8,}\b|\b[13][a-km-zA-HJ-NP-Z1-9]{25,34}\b|\bT[1-9A-HJ-NP-Za-km-z]{33}\b", "【钱包】", s)
    s = re.sub(r"\(([A-ZÀ-Þ][\w'’\-]+(?:\s+[A-ZÀ-Þ][\w'’\-]+){1,3})\)", "(【真名】)", s)
    # who signs, by name: the words after "Signed by", "Name:", "By:", "Creator:", "KOL:", "Party B:" on that line
    s = re.sub(r"(?im)^([ \t]*(?:signed by|signature|name|by|creator|kol|party b|乙方|签字|姓名)[ \t]*[:：]?[ \t]+)(\S.*)$",
               lambda m: m.group(1) + "【名字】", s)
    for pattern in DATES:
        s = pattern.sub("【日期】", s)
    s = MONEY.sub("【金额】", s)
    s = re.sub(r"(?m)(?<!^)(?<!【)\d+(?:[.,]\d+)?", "【数】", s)
    return s
