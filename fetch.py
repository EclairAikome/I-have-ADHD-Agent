"""管家唯一能联网的地方：只取 https://www.youtube.com 上的页面和订阅源。

- 只许 https，主机必须正好是 www.youtube.com，端口只能是 443，不带账号密码。
- 不跟随跳到别的主机的重定向（同一主机的最多跟三次）。
- 10 秒超时，响应上限 1 MB，不带 cookie，不走代理。
- 内容里有 <!DOCTYPE 或 <!ENTITY 的直接拒收，不交给 XML 解析。

不 import kol-mail 的代码。只读，不写任何文件。"""

from __future__ import annotations

import http.client
import ssl
import time
import urllib.parse

import conf

TIMEOUT = 10
DEADLINE = 25  # seconds for one whole fetch, however slowly the answer drips in
MAX_BYTES = 1_000_000
MAX_REDIRECTS = 3
AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


class FetchError(Exception):
    pass


def checked(url: str) -> urllib.parse.SplitResult:
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port
    except ValueError:
        raise FetchError("网址不对") from None
    if u.scheme != "https" or u.hostname != conf.YOUTUBE_HOST or u.username or u.password or port not in (None, 443) \
            or u.netloc.lower() not in (conf.YOUTUBE_HOST, f"{conf.YOUTUBE_HOST}:443"):
        raise FetchError("只许取 https://www.youtube.com 上的东西")
    return u


def get(url: str, xml: bool = False) -> bytes:
    """The body of one page or feed from www.youtube.com. xml: a feed, refused when it declares a DTD or an entity."""
    for _ in range(MAX_REDIRECTS + 1):
        u = checked(url)
        conn = http.client.HTTPSConnection(conf.YOUTUBE_HOST, 443, timeout=TIMEOUT, context=ssl.create_default_context())
        try:
            conn.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""),
                         headers={"User-Agent": AGENT, "Accept-Language": "en", "Accept-Encoding": "identity"})
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                url = urllib.parse.urljoin(url, resp.getheader("Location") or "")
                checked(url)  # another host: refused here
                continue
            if resp.status != 200:
                raise FetchError(f"YouTube 回了 {resp.status}")
            body, started = b"", time.monotonic()
            while len(body) <= MAX_BYTES:
                chunk = resp.read(65536)
                if not chunk:
                    break
                body += chunk
                if time.monotonic() - started > DEADLINE:
                    raise FetchError("YouTube 回得太慢")
        except (OSError, http.client.HTTPException) as e:
            raise FetchError(f"取 YouTube 失败（{type(e).__name__}）") from None
        finally:
            conn.close()
        if len(body) > MAX_BYTES:
            raise FetchError("YouTube 回的内容太大")
        if xml:
            # only plain UTF-8 XML: no NUL (UTF-16 would hide a DOCTYPE from the check), no DTD, no entity
            head = body.lstrip(b"\xef\xbb\xbf").lstrip()
            if b"\x00" in body or not head.startswith(b"<") or b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
                raise FetchError("订阅源里有 DOCTYPE、ENTITY 或不是 UTF-8，拒收")
        return body
    raise FetchError("YouTube 跳转太多次")


def page_url(path: str) -> str:
    """https://www.youtube.com followed by this path (a channel's /@handle, the feed), properly escaped."""
    return f"https://{conf.YOUTUBE_HOST}" + urllib.parse.quote(path, safe="/@._-=?&")


def host_of(url: str) -> str:
    """The host a link in a video's description goes to ("" when it is not a web link)."""
    try:
        u = urllib.parse.urlsplit(url.strip())
        return (u.hostname or "").lower() if u.scheme in ("http", "https") else ""
    except ValueError:
        return ""
