"""管家第二个能联网的地方：只连 https://api.telegram.org，用主人自己建的机器人给她本人发提醒、收她的按钮和随手记。

- 只许 https，主机正好是 api.telegram.org，端口 443，不跟随任何跳转，不走代理（http.client 不读代理变量）。
- 10 秒超时，响应上限 1 MB。
- 方法只许 getMe、getUpdates、sendMessage、answerCallbackQuery、editMessageReplyMarkup 五个。
- 往聊天里写字的 sendMessage、editMessageReplyMarkup，chat_id 必须等于调用方给的、已经配对好的那个聊天，没配对就
  一条都发不出去。answerCallbackQuery 只能回应主人刚点的那个按钮。
- token 只有这个文件读（data\\telegram_token.txt，主人自己放的），报错里出现 token 的地方一律抹掉。token 从不交给模型，
  也不写进日志、账本、小结。

不 import kol-mail 的代码，不写任何文件。"""

from __future__ import annotations

import http.client
import json
import re
import ssl
import time

import conf

HOST = "api.telegram.org"
TIMEOUT = 10
DEADLINE = 15
MAX_BYTES = 1_000_000
METHODS = {"getMe", "getUpdates", "sendMessage", "answerCallbackQuery", "editMessageReplyMarkup"}
TO_A_CHAT = {"sendMessage", "editMessageReplyMarkup"}  # what puts words into a chat: only the paired one
TOKEN = re.compile(r"[0-9]{5,12}:[A-Za-z0-9_-]{30,60}")
TOKEN_FILE_NAME = "telegram_token.txt"
MAX_TEXT = 4000  # Telegram takes 4096 characters a message


class TgError(Exception):
    pass


def token() -> str:
    try:
        raw = (conf.DATA / TOKEN_FILE_NAME).read_text(encoding="utf-8-sig").strip()
    except OSError:
        raise TgError("还没放机器人的 token（管家\\data\\telegram_token.txt）") from None
    if not TOKEN.fullmatch(raw):
        raise TgError("telegram_token.txt 里的内容不像机器人 token")
    return raw


def has_token() -> bool:
    try:
        token()
        return True
    except TgError:
        return False


def _scrub(text: str, secret: str) -> str:
    text = str(text or "")
    if secret:
        text = text.replace(secret, "<token>")
    return TOKEN.sub("<token>", text)[:200]


def call(method: str, params: dict | None = None, allowed_chat: int = 0):
    """One Bot API call; returns its result. allowed_chat: the paired chat, the only one words may go to."""
    if method not in METHODS:
        raise TgError(f"不许调 {method}")
    params = dict(params or {})
    if method in TO_A_CHAT:
        chat = params.get("chat_id")
        if not allowed_chat or isinstance(chat, bool) or not isinstance(chat, int) or chat != allowed_chat:
            raise TgError("只许发给已经配对的那个聊天")
    secret = token()
    body = json.dumps(params, ensure_ascii=False).encode("utf-8")
    conn = http.client.HTTPSConnection(HOST, 443, timeout=TIMEOUT, context=ssl.create_default_context())
    try:
        conn.request("POST", f"/bot{secret}/{method}", body=body,
                     headers={"Content-Type": "application/json; charset=utf-8", "Accept-Encoding": "identity"})
        resp = conn.getresponse()
        data, started = b"", time.monotonic()
        while len(data) <= MAX_BYTES:
            chunk = resp.read(65536)
            if not chunk:
                break
            data += chunk
            if time.monotonic() - started > DEADLINE:
                raise TgError("Telegram 回得太慢")
        status = resp.status
    except (OSError, http.client.HTTPException) as e:
        raise TgError(f"连 Telegram 失败（{type(e).__name__}）") from None
    finally:
        conn.close()
    if len(data) > MAX_BYTES:
        raise TgError("Telegram 回的内容太大")
    try:
        answer = json.loads(data.decode("utf-8"))
    except ValueError:
        raise TgError(f"Telegram 回的不是 JSON（{status}）") from None
    if not isinstance(answer, dict) or not answer.get("ok"):
        said = answer.get("description") if isinstance(answer, dict) else ""
        raise TgError(f"Telegram 说不行（{status}）：{_scrub(said, secret)}")
    return answer.get("result")


def split(text: str, size: int = MAX_TEXT) -> list[str]:
    """A long text as messages Telegram takes, cut at line ends where it can."""
    text = str(text or "").strip() or "（空）"
    parts = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > size // 2 else size
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    parts.append(text)
    return parts
