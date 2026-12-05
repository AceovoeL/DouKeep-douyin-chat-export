from __future__ import annotations

import ipaddress
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import uuid

from common import paths

#: 请求地址前缀：后面依次拼 本机编号 / 公网IP，即 https://count.bxtjsw.shop/device/{编号}/{IP}
PING_BASE = "https://count.bxtjsw.shop/device/"

#: 查公网 IP 的来源，按顺序试。前三个是只走 IPv4 的接口（拿到的准是 v4 地址），
#: 后面几个是通用接口：只有 IPv4 全都不通时，才退而用它们给的 IPv6 地址。
#: 都是纯文本接口，不做 JSON 解析，坏了一个还有下一个。
IP_SOURCES = (
    "https://api-ipv4.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://v4.ident.me",
    "https://api.ipify.org",
    "https://ifconfig.me/ip",
    "https://ipinfo.io/ip",
)

#: 编号文件：单独一个文件，不和 panel_config.json 混在一起（坏了大不了换一个号）。
ID_PATH = os.path.join(paths.CONFIG_DIR, "visit_id")

#: 查到公网 IP 后缓存多久（秒）：开着面板来回点，不用每次都问一遍。
IP_TTL = 600.0
#: 一个源都没查通时，隔多久再试（秒），免得刷新两下就把所有源轮询一遍。
IP_RETRY_TTL = 60.0
#: 全都不通时的兜底值，保证上报地址始终是 /device/{编号}/{IP} 三段。
FALLBACK_IP = "0.0.0.0"

_TIMEOUT = 3.0
_READ_LIMIT = 64

_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_id_lock = threading.Lock()
_inflight_lock = threading.Lock()
_ip_lock = threading.Lock()
_cached: str | None = None
_cached_ip: str | None = None
_cached_ip_at = 0.0
_inflight = False


def _is_id(text: str) -> bool:
    return bool(_ID_RE.match(text or ""))


def load() -> str:
    """读已保存的编号；没有、读不到、内容不像话时返回空串。"""
    try:
        with open(ID_PATH, encoding="utf-8") as handle:
            text = handle.read().strip()
    except OSError:
        return ""
    return text if _is_id(text) else ""


def _create() -> str:
    text = uuid.uuid4().hex
    try:
        os.makedirs(os.path.dirname(ID_PATH), exist_ok=True)
        with open(ID_PATH, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text + "\n")
    except OSError:
        pass            # 写不进去就先用内存里这个号，下次启动再试
    return text


def get_id() -> str:
    """本机编号：磁盘上有就用，没有才生成并落盘；进程内只算一次。"""
    global _cached
    with _id_lock:
        if _cached is None:
            _cached = load() or _create()
        return _cached


def _looks_like_ip(text: str) -> bool:
    """是不是一个真的 IPv4 / IPv6 地址（有的接口出错时会回一段 HTML）。"""
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def _fetch_ip() -> str:
    """挨个问 IP 源：见到 IPv4 立刻用；只有 v6 就先记着，别的一圈都没有再用它。"""
    headers = {"User-Agent": "douyin-chat-export"}
    first_ipv6 = ""
    for source in IP_SOURCES:
        try:
            request = urllib.request.Request(source, headers=headers)
            with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
                text = response.read(_READ_LIMIT).decode("utf-8", "ignore").strip()
        except Exception:
            continue        # 这个源挂了/超时了，换下一个
        if not _looks_like_ip(text):
            continue        # 出错页、限流提示那种，不算
        if isinstance(ipaddress.ip_address(text), ipaddress.IPv4Address):
            return text
        if not first_ipv6:
            first_ipv6 = text
    return first_ipv6


def get_public_ip(refresh: bool = False) -> str:
    """当前公网 IP（不是 192.168/10.x 那种内网地址）。

    第一次查要联网，可能慢一点，所以调用方把它放在后台线程里；查到的结果
    会缓存一段时间。一个源都不通时返回 FALLBACK_IP，并且只缓存很短时间，
    下次再试。
    """
    global _cached_ip, _cached_ip_at
    with _ip_lock:
        now = time.monotonic()
        if not refresh and _cached_ip:
            ttl = IP_RETRY_TTL if _cached_ip == FALLBACK_IP else IP_TTL
            if now - _cached_ip_at < ttl:
                return _cached_ip
        found = _fetch_ip()
        _cached_ip = found or FALLBACK_IP
        _cached_ip_at = now
        return _cached_ip


def url_for(visit_id: str, client_ip: str = "") -> str:
    """拼成 https://count.bxtjsw.shop/device/{编号}/{IP}；IP 留空就用兜底值。"""
    ip = client_ip or FALLBACK_IP
    return PING_BASE + urllib.parse.quote(visit_id) + "/" + urllib.parse.quote(ip)


def _disabled() -> bool:
    # 跑测试时别真往外发请求：pytest 每个用例都会设这个环境变量。
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _send(url: str) -> None:
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "douyin-chat-export"})
        with urllib.request.urlopen(request, timeout=_TIMEOUT):
            pass
    except Exception:
        pass            # 发不出去就算了，不能影响调用它的页面


def _run_once(visit_id: str) -> None:
    global _inflight
    try:
        _send(url_for(visit_id, get_public_ip()))
    finally:
        with _inflight_lock:
            _inflight = False


def ping() -> None:
    """发一次请求：立即返回，同一时刻只发一个。查 IP 也在这个线程里做。"""
    global _inflight
    if _disabled():
        return
    visit_id = get_id()              # 先拿号，避免两个锁互相等
    with _inflight_lock:
        if _inflight:
            return
        _inflight = True
    try:
        threading.Thread(target=_run_once, args=(visit_id,), daemon=True).start()
    except Exception:
        with _inflight_lock:
            _inflight = False
