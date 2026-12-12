"""下载失败该不该再来一次（图片 / 表情 / 视频 / 实况图共用这一套判断）。

抖音的 CDN 在密集下载时会直接掐连接：日志里是 [WinError 10054] 远程主机强迫关闭了
一个现有的连接；urllib 有时报成 http.client.RemoteDisconnected（没回响应就关），
或者 http.client.IncompleteRead（读到一半就断），偶尔还回 429 / 502 / 503。

这些错误过一会儿再来就好，可它们以前被一律当成永久失败，于是出现「这次没下到、
再点一次就成功」——同一条消息两轮表现不一样。这里把三件事统一起来：

* is_transient() —— 哪些异常值得重试；
* backoff() —— 指数退避 + 抖动，别一失败就立刻再撞同一台机器；
* throttle() —— 同一域名两次请求之间留一点间隔，别把请求砸得太密。

403 / 404 / 410 是链接过期或没权限，重试多少次都一样，仍然当场放弃。
"""
from __future__ import annotations

import errno
import http.client
import random
import ssl
import threading
import time
import urllib.error
from urllib.parse import urlsplit

#: 重试前等多久：第 1 次 0.6 秒，第 2 次 1.2 秒，第 3 次 2.4 秒，再加最多 30% 抖动。
#: 抖动是故意的：一批图同时失败时，别让它们在同一毫秒又一起撞上去。
_BASE_WAIT = 0.6
_MAX_WAIT = 5.0
_JITTER = 0.3

#: 同一个域名两次请求之间至少隔这么久。抖音的图片 CDN 对「一串请求连着来」很敏感，
#: 稍微错开一点，绝大多数情况下第一次就能把图拿到。
_MIN_INTERVAL = 0.15

#: 「这会儿忙，过一会儿再来」的状态码：限流和网关类的临时错误。
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})

#: 这里只放「网络层临时抽风」的错误码。ETIMEDOUT 不放进来：读超时单次已经等了很久，
#: 再试两次只是让人白等（见 is_transient 的说明）。
_TRANSIENT_ERRNOS = frozenset({
    errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE,
    errno.ENETRESET, errno.ENETUNREACH, errno.EHOSTUNREACH,
})

#: Windows 下连接被掐断 / 连不上：10053 本机中止，10054 远端重置，
#: 10060 连接超时，10061 对方拒接。
_TRANSIENT_WINERRORS = frozenset({10053, 10054, 10060, 10061})

_throttle_lock = threading.Lock()
_last_request: dict[str, float] = {}


def unwrap(exc: BaseException) -> BaseException:
    """urllib 常把底层异常包在 URLError.reason 里，剥开再判断。"""
    for _ in range(3):
        if isinstance(exc, urllib.error.HTTPError):
            break
        if not isinstance(exc, urllib.error.URLError):
            break
        reason = getattr(exc, "reason", None)
        if reason is None or reason is exc:
            break
        exc = reason
    return exc


def http_status(exc: BaseException) -> int | None:
    """异常里能看出来的 HTTP 状态码（urllib 挂在 HTTPError.code 上）。"""
    current = exc
    for _ in range(3):
        code = getattr(current, "code", None)
        if isinstance(code, int):
            return code
        inner = getattr(current, "reason", None)
        if inner is None or inner is current:
            break
        current = inner
    return None


def is_transient(exc: BaseException) -> bool:
    """这次失败是不是「隔一会儿再试就好」。

    值得重试：连接被重置 / 本机中止、读了一半断开（IncompleteRead，大文件最常见）、
    SSL 握手被掐、连接阶段的超时（winerror 10060）、以及 429 / 5xx。

    不值得：403 / 404 / 410（链接过期、没权限），DNS 解析失败，请求写错，
    以及**读完等超时**——单次已经等了几十秒，再试两次只会让人干等。
    """
    exc = unwrap(exc)
    status = http_status(exc)
    if status is not None:
        return status in RETRYABLE_STATUS
    if isinstance(exc, TimeoutError):
        return False
    if isinstance(exc, http.client.RemoteDisconnected):
        return True
    if isinstance(exc, http.client.IncompleteRead):
        return True
    if isinstance(exc, (http.client.BadStatusLine, http.client.HTTPException)):
        return True
    if isinstance(exc, ssl.SSLError):
        return True
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in _TRANSIENT_WINERRORS:
            return True
        return exc.errno in _TRANSIENT_ERRNOS
    return False


def backoff(attempt: int, base_wait: float | None = None) -> float:
    """第 attempt 次重试前该等多久（attempt 从 0 开始）。"""
    wait = _BASE_WAIT if base_wait is None else base_wait
    delay = min(_MAX_WAIT, wait * (2 ** max(0, attempt)))
    return delay * (1 + random.uniform(0, _JITTER))


def host_key(url: str) -> str:
    """按域名排队；解析不出来就整条 URL 当键（很少见）。"""
    try:
        return (urlsplit(url).hostname or url)[:120]
    except Exception:
        return url[:120]


def throttle(url: str, *, min_interval: float | None = None) -> None:
    """同一个域名两次请求之间至少隔 min_interval 秒（默认 _MIN_INTERVAL）。

    下载历史图片/视频时请求是一条接一条发出去的，几乎不留缝；抖音的 CDN 会把这种
    密度当成抓取，直接重置连接。这里补上这点间隔，代价是整体慢一点，换来的是
    「一次就下完」，不用点两遍。
    """
    interval = _MIN_INTERVAL if min_interval is None else min_interval
    if interval <= 0:
        return
    key = host_key(url)
    with _throttle_lock:
        now = time.monotonic()
        earliest = _last_request.get(key, 0.0) + interval
        wait = earliest - now
        _last_request[key] = now + wait if wait > 0 else now
    if wait > 0:
        time.sleep(wait)


def retry(func, *args, attempts: int = 4, base_wait: float | None = None):
    """调用 func；遇到瞬时错误按退避重试，其它错误立刻抛出去。

    func 自己负责 throttle（它才知道要请求哪个地址）。
    """
    attempts = max(1, int(attempts))
    for attempt in range(attempts):
        try:
            return func(*args)
        except Exception as exc:
            if attempt == attempts - 1 or not is_transient(exc):
                raise
            time.sleep(backoff(attempt, base_wait))
    raise RuntimeError("重试次数用尽")
