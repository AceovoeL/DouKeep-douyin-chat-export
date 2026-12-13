"""「公网访问」：用 Cloudflare 隧道把本机服务接到用户自己的域名。

面板「设置 → 公网访问」点「挂载到公网」之后，这里按顺序做完这件事：

1. **准备 cloudflared 程序** —— 首次开启时才下载（约 50MB，断点续传 + 实时进度）；
2. **授权** —— ``cloudflared tunnel login``：在浏览器里选中域名、点一下授权
   （本机已经有凭据就直接跳过）；
3. **建隧道** —— 同名隧道已存在就复用，不会越建越多；
4. **建解析** —— ``cloudflared tunnel route dns``：把域名指到这条隧道；
5. **起隧道** —— ``cloudflared tunnel run``，**脱离本服务独立跑**（重启面板不断线）；
6. **回头看** —— 从公网访问一次 ``/api/auth/check``，确认域名真的回到了这台电脑。

每一步的状态都放在模块级的 ``JOB`` 里，面板轮询 ``/panel/api/public/mount`` 画进度。

几条约定：

* 程序与配置放 ``config/cloudflared/``（这个目录不进仓库、更新代码也不会被冲掉），
  云端凭据仍用 cloudflared 自己的默认目录 ``~/.cloudflared/``（``login`` / ``create``
  本来就写那儿，用户手工折腾过的话也能直接复用）；
* 对外只说人话：「连不上 Cloudflare」「域名解析已被占用」这类，DNS／证书的技术细节
  不出现在接口返回里（面板按错误代码翻译文案）；
* 关掉公网访问只停进程 —— 域名、隧道、解析记录都留着，重新打开是一秒钟的事；
* 手动更新 —— 面板「公网访问」里的按钮**先问一句最新版本**，确实有新版本才下载，
  校验后在隧道短暂停下时替换，失败保留 / 回滚旧版本（见 UpdateJob）。
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from common import access as _access
from common import paths
from common.i18n import log_text

#: 官方发布包的下载地址（按平台/架构拼文件名）
RELEASE_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/{name}"

#: GitHub 的「最新发布」接口：只回一小段 JSON，用来在下载前先问一句版本号
LATEST_API = "https://api.github.com/repos/cloudflare/cloudflared/releases/latest"

#: 镜像站：项目内下载**先走这里**（直连 GitHub 在国内常常只有几十 KB/s，50MB 要下半
#: 天），镜像都不通再回官方地址。面板的更新弹窗里也会把镜像 / 官方两条链接摆出来，
#: 下载太慢时用户可以拿自己的下载工具（IDM、浏览器…）去下，再放进指定目录。
MIRROR_HOSTS = ("https://gh-proxy.com/", "https://ghfast.top/")

#: 下载分块（每读一块更新一次进度）
_CHUNK = 256 * 1024
#: 单次网络读取的超时：卡这么久没数据就算这次下载失败（已经下好的那截留着，重试续传）
_READ_TIMEOUT = 60
#: 服务器不给 Content-Length 时按这个估总大小（实际约 53MB），只为把进度条画出来
_FALLBACK_SIZE = 56 * 1024 * 1024
#: 下全了的程序至少这么大（官方约 50MB）—— 小了就是没下完或下到了错误页面，别拿去跑
_MIN_BINARY_SIZE = 10 * 1024 * 1024
#: 问一次「最新版是多少」的超时：问不到就当不知道，绝不拖住面板
_CHECK_TIMEOUT = 10
#: 版本检查结果缓存多久（秒）：面板反复打开时不会每次都去问 GitHub
_CHECK_TTL = 30 * 60
#: 检查失败后隔多久再试（秒）：断网时别点一次就等满一个超时
_CHECK_FAIL_TTL = 5 * 60
#: 点「我已放入指定位置」后，等旧的下载线程收工的最长时间（秒）。连接会被
#: abort_download 立刻掐断，这里只是给收尾留点余量；还没停下就报错让用户重试。
_MANUAL_TAKEOVER_WAIT = 180

#: cloudflared 自己的凭据目录（cert.pem 与隧道凭据都在这里）
CRED_DIR = os.path.join(os.path.expanduser("~"), ".cloudflared")
#: 我们生成的隧道配置（刻意不用 ~/.cloudflared/config.yml，免得覆盖用户手写的）
CONFIG_FILE = os.path.join(paths.CLOUDFLARED_DIR, "config.yml")
#: 隧道进程的进程号
PID_FILE = os.path.join(paths.CLOUDFLARED_DIR, "tunnel.pid")

#: 隧道连 Cloudflare 的方式：``http2`` 走 TCP 443，cloudflared 默认的 QUIC 走 UDP 7844。
#: 有些宽带/单位网络会拦 UDP，或 IPv6 只有地址却出不去，症状就是日志里反复
#: ``handshake did not complete in time`` / ``no recent network activity``，
#: 四条连接掉到只剩一条。固定成 http2 后这类握手超时基本不再出现（速度略慢一点）。
PROTOCOL = "http2"

#: Cloudflare 的接口地址。删解析记录走这里（见 delete_dns）：cloudflared 自己不会删。
_API_BASE = "https://api.cloudflare.com/client/v4"

#: 等用户在浏览器里点完授权的最长时间
AUTH_TIMEOUT = 600
#: 等隧道连上 Cloudflare 的最长时间
CONNECT_TIMEOUT = 60

#: 挂载过程的步骤（面板按这个顺序画清单）
STEPS = ("binary", "auth", "create", "dns", "start", "verify")

#: 更新 cloudflared 的步骤（面板按这个顺序画清单）
UPDATE_STEPS = ("check", "download", "replace", "restart", "verify")

#: 挂载过程实时日志最多留多少行（弹窗里滚动显示）
_JOB_LOG_MAX = 200

#: 每个步骤在实时日志里的一句话（面板的步骤清单另有 i18n 文案）
_STEP_NOTES = {
    "binary": "准备 cloudflared 程序",
    "auth": "等你在浏览器里授权 Cloudflare 账号",
    "create": "创建隧道",
    "dns": "建立域名解析",
    "start": "启动隧道",
    "verify": "从公网确认一次",
}

#: 更新过程的步骤说明（面板上另有 i18n 文案）
_UPDATE_STEP_NOTES = {
    "check": "检查有没有新版本",
    "download": "下载新版本",
    "replace": "替换本机程序",
    "restart": "重新启动隧道",
    "verify": "确认新版本",
}

_UA = "douyin-chat-export"

#: 合法域名：至少一段「名字.后缀」，允许子域名；协议头、端口、路径都不收
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$")


class TunnelError(Exception):
    """带一个短代码的错误：面板按代码翻成人话（见 panel.html 的文案表）。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


def normalize_domain(value: str) -> str:
    """把用户填的域名收拾干净；不合法就抛 ``TunnelError("bad_domain")``。

    顺手容忍两种粘贴习惯：带了 ``https://`` 前缀、结尾多一个斜杠。IP 地址不收 ——
    Cloudflare 那边认的是域名，不是「一串数字」。
    """
    text = str(value or "").strip().lower()
    for prefix in ("https://", "http://"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    text = text.rstrip("/")
    if not _DOMAIN_RE.match(text) or _looks_like_ip(text):
        raise TunnelError("bad_domain")
    return text


def _looks_like_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


# ── 程序文件：首次开启时下载 ──

def binary_name() -> str:
    """官方发布包里的文件名（本地也用它当文件名）。"""
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "amd64": "amd64",
            "aarch64": "arm64", "arm64": "arm64"}.get(machine, machine or "amd64")
    system = {"win32": "windows", "linux": "linux", "darwin": "darwin"}.get(sys.platform, sys.platform)
    suffix = ".exe" if system == "windows" else ""
    return f"cloudflared-{system}-{arch}{suffix}"


def binary_path() -> str:
    """cloudflared 在哪儿：先看我们下载的那份，再用系统里装的。

    下载没下完（或下到了错误页面）的文件按「没有」处理，免得拿一个坏程序去跑。
    """
    local = os.path.join(paths.CLOUDFLARED_DIR, binary_name())
    if os.path.isfile(local) and os.path.getsize(local) >= _MIN_BINARY_SIZE:
        return local
    return shutil.which("cloudflared") or ""


def has_binary() -> bool:
    return bool(binary_path())


def _partial_path() -> str:
    return os.path.join(paths.CLOUDFLARED_DIR, binary_name() + ".part")


def _drop_partial(path: str | None = None) -> None:
    """删掉没下完的临时文件（用户点了「停止」就不再留着占地方、下次续传）。"""
    try:
        os.remove(path or _partial_path())
    except OSError:
        pass


#: 正在下载的连接。用户点「停止」时直接关掉它：阻塞中的网络读取会立刻退出，
#: 不用等下一块数据或 60 秒读超时。只在一次下载期间有值。
_active_downloads_lock = threading.Lock()
_active_downloads: set = set()


def _track_download(response) -> None:
    with _active_downloads_lock:
        _active_downloads.add(response)


def _untrack_download(response) -> None:
    with _active_downloads_lock:
        _active_downloads.discard(response)


def abort_download() -> None:
    """立刻掐断正在进行的下载（用户点「停止」时调用）。"""
    with _active_downloads_lock:
        responses = list(_active_downloads)
        _active_downloads.clear()
    for response in responses:
        try:
            response.close()
        except Exception:
            pass


def manual_path() -> str:
    """用户自己下载的 cloudflared 该放进哪个文件（面板把这个绝对路径写出来）。

    刻意不让他直接覆盖正在用的那份：Windows 上跑着的程序改不了名，用户也会白费力气。
    放进单独的 ``manual/`` 目录，由「我已放入指定位置」接手安装。
    """
    return os.path.join(paths.CLOUDFLARED_DIR, "manual", binary_name())


def _ensure_manual_dir() -> None:
    """先把「用户自己下载」那个目录建出来：面板给出的路径照抄就能存进去。"""
    try:
        os.makedirs(os.path.dirname(manual_path()), exist_ok=True)
    except OSError:
        pass                                       # 建不出来也别拦着更新本身


def release_urls(*, official_only: bool = False) -> list[str]:
    """一次下载依次尝试的地址：先镜像站，最后官方。

    直连 GitHub 在国内常常只有几十 KB/s（50MB 要下很久），镜像站给的是同一份文件；
    镜像全都不通时才回官方地址。顺序也决定了面板上「镜像链接」是哪一个。

    ``official_only=True`` 时只给官方地址 —— 拿不到官方摘要的时候用它：镜像给的文件
    无从校验，官方地址至少是原站。
    """
    official = RELEASE_URL.format(name=binary_name())
    if official_only:
        return [official]
    return [host + official for host in MIRROR_HOSTS] + [official]


def _release_request(url: str, received: int) -> urllib.request.Request:
    """向 ``url`` 要 cloudflared 的发布包；带上 Range 就从 ``received`` 处续传。"""
    return urllib.request.Request(
        url, headers={"User-Agent": _UA, "Range": f"bytes={received}-"},
    )


def _fetch_into(url: str, part: str, received: int, progress=None, cancelled=None) -> int:
    """从一个地址把数据写进 ``.part``，返回写完后的字节数。

    416 说明 ``.part`` 已经是完整的一份（上次下完但没替换成功）：删掉从头下，
    别让「续传」卡在一个永远完不成的状态里。

    用户点「停止」时这里会立刻收手（``abort_download`` 把连接关掉），并且把已经
    写进 ``.part`` 的那截删掉：停止就是停止，不留断点续传给下次。
    """
    if cancelled and cancelled():
        raise TunnelError("cancelled")         # 还没连就先被叫停：一个字节都不碰
    try:
        response = urllib.request.urlopen(_release_request(url, received), timeout=_READ_TIMEOUT)
    except urllib.error.HTTPError as exc:
        if exc.code != 416 or not received:
            raise
        try:
            os.remove(part)
        except OSError:
            pass
        received = 0
        response = urllib.request.urlopen(_release_request(url, 0), timeout=_READ_TIMEOUT)
    stopped = False
    try:
        with response:
            _track_download(response)
            # 206 = 服务器同意续传；200 = 它不支持，只能从头再来
            if received and getattr(response, "status", 200) != 206:
                received = 0
            total = received + int(response.headers.get("Content-Length") or 0)
            if progress:
                progress(received, total)
            # read1 是「有多少先给多少」：普通 read(n) 要攒满 n 字节才返回，网速慢时攒一个块
            # 要十几秒，取消也得等它 —— 用户点了「停止」，不该再干等十几秒。
            reader = getattr(response, "read1", None) or response.read
            with open(part, "ab" if received else "wb") as handle:
                while True:
                    if cancelled and cancelled():
                        stopped = True
                        break
                    try:
                        chunk = reader(_CHUNK)
                    except (OSError, ValueError):
                        # 连接被 abort_download 从外面关掉时，阻塞中的读取就是这样退出的
                        if cancelled and cancelled():
                            stopped = True
                            break
                        raise
                    if not chunk:
                        break
                    handle.write(chunk)
                    received += len(chunk)
                    if progress:
                        progress(received, total)
    finally:
        _untrack_download(response)
    if stopped:
        _drop_partial(part)
        raise TunnelError("cancelled")
    return received


def download_binary(progress=None, cancelled=None, *, promote: bool = True) -> str:
    """下载 cloudflared（支持断了续传、中途可取消），返回可执行文件路径。

    ``progress(received, total)`` 每读一块调一次；``total`` 可能为 0（服务器没给长度）。
    ``cancelled()`` 返回真就**立刻**停手，并删掉没下完的 ``.part`` —— 用户点的是
    「停止」，不是「暂停」，下次更新从头下，不拿半截旧文件接着续。

    网络自己断掉（超时、镜像 502）仍保留 ``.part``，重试时从断点续传。

    ``promote=False`` 时**不**把 ``.part`` 改成正式文件名，只返回 ``.part`` 路径：
    更新流程要先把文件放到 staging、校验能运行，再决定什么时候替换。
    """
    os.makedirs(paths.CLOUDFLARED_DIR, exist_ok=True)
    target = os.path.join(paths.CLOUDFLARED_DIR, binary_name())
    part = _partial_path()
    received = os.path.getsize(part) if os.path.isfile(part) else 0
    if cancelled and cancelled():
        _drop_partial(part)                    # 一上来就被叫停：连都不连，半截文件也不留
        raise TunnelError("cancelled")
    failure = ""
    # 官方发布包的 SHA-256（问 GitHub 拿的）：镜像站给的文件对不上这份摘要就不认。
    expected_digest = cached_latest_digest()
    if not expected_digest:
        # 缓存里还没有摘要：问一次 GitHub（顺带把版本号和摘要一起带回来缓存住）。
        try:
            latest_version()
            expected_digest = cached_latest_digest()
        except Exception:
            expected_digest = ""
    # 问不到摘要时**只用官方地址**：以前是「没有摘要就无从校验，按通过处理」，于是
    # 镜像给什么就装什么，只剩一道「文件大于 10MB」的检查。
    urls = release_urls(official_only=not expected_digest)
    if not expected_digest:
        print(log_text("[!] 拿不到官方摘要，本次只从官方地址下载 cloudflared"))
    for url in urls:
        if cancelled and cancelled():
            _drop_partial(part)
            raise TunnelError("cancelled")
        try:
            received = _fetch_into(url, part, received, progress, cancelled)
        except TunnelError:
            raise                          # 用户点了取消：别偷偷换下一个地址接着下
        except OSError as exc:             # 镜像超时 / 被墙 / 502：换下一个地址
            if cancelled and cancelled():
                _drop_partial(part)
                raise TunnelError("cancelled")
            failure = str(exc)
            received = os.path.getsize(part) if os.path.isfile(part) else 0
            continue
        if cancelled and cancelled():
            _drop_partial(part)
            raise TunnelError("cancelled")
        if expected_digest and not _file_matches_digest(part, expected_digest):
            # 文件下完了但和官方摘要对不上：这份不能要（镜像投毒 / 传坏了），
            # 删掉从下一个地址重新下 —— 官方地址也一样要过这道校验。
            failure = "checksum mismatch"
            try:
                os.remove(part)
            except OSError:
                pass
            received = 0
            continue
        if cancelled and cancelled():
            _drop_partial(part)
            raise TunnelError("cancelled")
        break
    else:
        if not expected_digest:
            raise TunnelError(
                "download_failed",
                "拿不到官方发布的校验值，官方地址也没下成；请稍后再试，或手动下载后放进「我已放入指定位置」",
            )
        raise TunnelError("download_failed", failure or "no download source")
    if received < _MIN_BINARY_SIZE:
        # 没下全，或者服务器回了一页 HTML：这一份不能用，也别留着污染下次续传
        try:
            os.remove(part)
        except OSError:
            pass
        raise TunnelError("download_failed", f"too small ({received} bytes)")
    if not promote:
        if os.name != "nt":
            os.chmod(part, 0o755)
        return part
    os.replace(part, target)
    if os.name != "nt":
        os.chmod(target, 0o755)
    return target


def _file_matches_digest(path: str, expected: str) -> bool:
    """文件流式算一遍 SHA-256，跟官方摘要比（大小写不敏感）。

    没有期望值时返回 False（不通过）：「无从校验」不能当成「校验通过」。
    """
    import hashlib
    expected = str(expected or "").strip().lower()
    if not expected:
        return False
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return False
    return digest.hexdigest() == expected


def ensure_binary(progress=None, cancelled=None) -> str:
    """保证有 cloudflared 可用：本地有就用，没有才下载。"""
    found = binary_path()
    if found:
        return found
    return download_binary(progress, cancelled)



# ── 版本读取 / 更新用的文件位置 ──

#: cloudflared --version 的输出：`cloudflared version 2026.10.1 (built ...)`
_VERSION_RE = re.compile(r"\b(\d{4}\.\d+\.\d+)\b")

_version_cache_lock = threading.Lock()
_version_cache = {"key": None, "version": ""}


def version_of(binary: str) -> str:
    """这个可执行文件的版本号（例如 ``2026.10.1``）；跑不起来 / 认不出返回空串。"""
    if not binary:
        return ""
    try:
        proc = subprocess.run(
            [binary, "--version"], capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="replace", env=_env(), **_hidden_flags(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    match = _VERSION_RE.search((proc.stdout or "") + (proc.stderr or ""))
    return match.group(1) if match else ""


def _binary_cache_key(binary: str):
    try:
        stat = os.stat(binary)
    except OSError:
        return None
    return (binary, stat.st_size, stat.st_mtime_ns)


def current_version() -> str:
    """当前在用的 cloudflared 版本；按文件大小 + mtime 缓存，轮询时不会反复起进程。"""
    binary = binary_path()
    key = _binary_cache_key(binary)
    if not binary or key is None:
        return ""
    with _version_cache_lock:
        if _version_cache["key"] == key:
            return _version_cache["version"]
    version = version_of(binary)
    with _version_cache_lock:
        _version_cache["key"] = key
        _version_cache["version"] = version
    return version


def invalidate_version_cache() -> None:
    with _version_cache_lock:
        _version_cache["key"] = None
        _version_cache["version"] = ""


# ── 最新版本：下载之前先问一句「有没有新的」──

_latest_lock = threading.Lock()
_latest_cache = {"version": "", "at": 0.0, "digest": ""}


def cached_latest_version() -> str:
    """上次问到的 cloudflared 最新版本（不联网）；从没问过就是空串。"""
    with _latest_lock:
        return str(_latest_cache["version"] or "")


def cached_latest_digest() -> str:
    """上次问到的官方发布包 SHA-256（不联网）；问不到就是空串。

    GitHub 的发布接口（releases/latest）给每个资产带 ``digest`` 字段（``sha256:...``）。
    下载走的是国内镜像站 —— 镜像只负责传得快，文件真伪由这份官方摘要背书：下完对不上
    就当这次下载失败，换下一个源重来，绝不拿去运行。
    """
    with _latest_lock:
        return str(_latest_cache["digest"] or "")


def download_info() -> dict:
    """手动下载要用的两条链接 + 落地位置（面板的更新弹窗照着显示）。

    下载太慢时用户可以拿自己的工具（IDM、浏览器…）去下这两条里的任意一条，把文件
    放进 ``path``，再点「我已放入指定位置」——项目内的下载停下，改为装他这份。
    路径一律给绝对路径：相对路径在别人的下载工具里根本找不到地方。
    """
    official = RELEASE_URL.format(name=binary_name())
    return {
        "name": binary_name(),
        "official": official,
        "mirror": MIRROR_HOSTS[0] + official,
        "latest": cached_latest_version(),
        "path": manual_path(),
        "dir": os.path.dirname(manual_path()),
    }


def invalidate_latest_cache() -> None:
    """忘掉上次问到的版本和摘要（下次 latest_version 会重新问 GitHub）。"""
    with _latest_lock:
        _latest_cache["version"] = ""
        _latest_cache["digest"] = ""
        _latest_cache["at"] = 0.0


def latest_version(*, refresh: bool = False) -> str:
    """去 GitHub 问一句 cloudflared 的最新版本号（例如 2026.10.1）；问不到返回空串。

    只花几 KB，结果在内存里存 _CHECK_TTL 秒 —— 更新之前先靠它判断「要不要下那
    50MB」。断网 / 接口限流时返回空串，调用方按「不知道」处理（照样能继续更新，
    下载完会再核对一次版本）。问版本的同时顺手把官方发布包的 SHA-256 也带回来
    （见 ``cached_latest_digest``），下载后好校验镜像给的是不是官方那一份。
    """
    now = time.time()
    with _latest_lock:
        version = str(_latest_cache["version"] or "")
        at = float(_latest_cache["at"] or 0)
    if not refresh and at:
        ttl = _CHECK_TTL if version else _CHECK_FAIL_TTL
        if now - at < ttl:
            return version
    found, digest = _fetch_latest_version()
    with _latest_lock:
        _latest_cache["version"] = found
        _latest_cache["digest"] = digest
        _latest_cache["at"] = now
    return found


def _fetch_latest_version() -> tuple[str, str]:
    """问 GitHub：先走接口，接口不通（限流 / 被墙）再用下载地址的重定向碰一次。

    返回 (版本号, 官方 SHA-256)；重定向那条备用路问不到摘要，第二项为空串。
    """
    return _latest_from_api() or (_latest_from_redirect(), "")


def _latest_from_api() -> tuple[str, str] | None:
    """接口这条路的答案：{"tag_name": "2026.10.1", "assets": [...]} 里的版本号和摘要。"""
    request = urllib.request.Request(
        LATEST_API,
        headers={"User-Agent": _UA, "Accept": "application/vnd.github+json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=_CHECK_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    tag = str(payload.get("tag_name") or "")
    match = _VERSION_RE.search(tag)
    if not match:
        return None
    # 官方给每个发布资产带 digest（"sha256:..."）：找到本平台那个文件的摘要
    name = binary_name()
    digest = ""
    for asset in payload.get("assets") or []:
        if isinstance(asset, dict) and str(asset.get("name") or "") == name:
            text = str(asset.get("digest") or "")
            if text.lower().startswith("sha256:"):
                digest = text.split(":", 1)[1].strip().lower()
            break
    return match.group(1), digest


class _ReleaseTagRecorder(urllib.request.HTTPRedirectHandler):
    """记下重定向一路上每一跳的地址（版本号就藏在 /releases/download/<版本>/ 里）。"""

    def __init__(self):
        super().__init__()
        self.urls: list[str] = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.urls.append(str(newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _latest_from_redirect() -> str:
    """从下载地址的重定向里读出最新版本。

    .../releases/latest/download/<文件名> 会跳到
    .../releases/download/<版本>/<文件名>；只读 1 个字节（Range: bytes=0-0），
    不会为了问个版本号就把 50MB 拖下来。
    """
    recorder = _ReleaseTagRecorder()
    request = urllib.request.Request(
        RELEASE_URL.format(name=binary_name()),
        headers={"User-Agent": _UA, "Range": "bytes=0-0"},
    )
    try:
        with urllib.request.build_opener(recorder).open(request, timeout=_CHECK_TIMEOUT) as response:
            response.read(1)
    except OSError:
        return ""
    for url in recorder.urls:
        match = re.search(r"/releases/download/([^/]+)/", url)
        if not match:
            continue
        found = _VERSION_RE.search(match.group(1))
        if found:
            return found.group(1)
    return ""


def _newer_version(latest: str, current: str) -> bool:
    """latest 是不是真的比 current 新（任一不认识/为空都算「说不准」）。"""
    latest_key = _version_key(latest)
    current_key = _version_key(current)
    return bool(latest_key and current_key and latest_key > current_key)


def _manual_version_problem(version: str, latest: str) -> str:
    """手工放进来的版本和线上最新版对不上时回一句人话；对得上（或判断不了）返回空串。

    用户拿自己的下载工具去下，很可能下到的是旧版或者别的架构，装上去还不如现在跑着
    的那份。所以版本上只认「和最新版同一个版本号」：

    * 问不到最新版（断网 / 限流）：没法核对，认用户这份；
    * 比线上最新版还新（GitHub 还没刷新）：也认，不能因为线上慢半拍就拦人；
    * 比线上旧：不装，直接告诉他该下哪个版本。
    """
    version_key = _version_key(version)
    latest_key = _version_key(latest)
    if not latest_key:
        return ""
    if not version_key:
        return f"认不出指定位置文件的版本号（{version}），请换一个官方发布的文件"
    if version_key >= latest_key:
        return ""
    return (f"指定位置的文件是 {version}，最新版是 {latest}，版本不一致，没有安装。"
            f"请重新下载 {latest} 再放进去")


def update_check(*, refresh: bool = False) -> dict:
    """「有没有新版本」的一次回答：面板在下载前用它，也用它画版本行。

    outdated 为真才值得下那 50MB；unknown（问不到最新版本）时不断言，
    照旧让用户去更新 —— 下载后会再核对版本，不会把旧版装回去。
    """
    current = current_version()
    latest = latest_version(refresh=refresh)
    return {
        "current": current,
        "latest": latest,
        "outdated": _newer_version(latest, current),
        "unknown": not latest,
    }


def _local_target() -> str:
    """我们管理的那份 cloudflared（优先于系统里装的）。"""
    return os.path.join(paths.CLOUDFLARED_DIR, binary_name())


def _staging_path() -> str:
    """待校验的新文件。Windows 上必须保留 .exe 后缀，不然 CreateProcess 不认。"""
    target = _local_target()
    if target.lower().endswith(".exe"):
        return target[:-4] + ".new.exe"
    return target + ".new"


def _backup_path() -> str:
    """替换前旧文件的备份位置。"""
    return _local_target() + ".bak"


def _recover_interrupted_update() -> None:
    """收拾上次在「换文件」中途被打断留下的现场。

    极端情况下目标文件已经被改名成 ``.bak``、新文件还没放上去：这时把 ``.bak`` 还原，
    下次启动 / 下次更新才不会突然「没有 cloudflared 可用」。残留的 staging 直接删掉。
    """
    target = _local_target()
    backup = _backup_path()
    try:
        if not os.path.isfile(target) and os.path.isfile(backup):
            os.replace(backup, target)
    except OSError:
        pass
    try:
        staging = _staging_path()
        if os.path.isfile(staging):
            os.remove(staging)
    except OSError:
        pass
    invalidate_version_cache()


# ── 跑一次性命令 ──

def is_elevated() -> bool:
    """本服务是不是以管理员 / root 身份在跑。

    为什么要问这个：以管理员身份启动时，`cloudflared tunnel login` 让它去开浏览器会被
    Windows 拦下来（Edge 会弹「现有实例正在以提升的权限运行」），用户就卡在授权那一步。
    面板据此提前给一句提示，并把手动链接摆出来。
    """
    if os.name != "nt":
        return hasattr(os, "geteuid") and os.geteuid() == 0
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        token = wintypes.HANDLE()
        # TOKEN_QUERY = 0x0008，TokenElevation = 20
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008,
                                         ctypes.byref(token)):
            return False
        try:
            elevation = wintypes.DWORD()
            size = wintypes.DWORD(ctypes.sizeof(elevation))
            ok = advapi32.GetTokenInformation(token, 20, ctypes.byref(elevation),
                                              size, ctypes.byref(size))
            return bool(ok and elevation.value)
        finally:
            kernel32.CloseHandle(token)
    except (OSError, AttributeError):
        return False


def _run(args: list[str], timeout: float = 120) -> tuple[int, str]:
    """跑一次 cloudflared 并等它结束（list / create / route / delete 这类）。

    stdout 与 stderr 合在一起返回 —— cloudflared 的日志全写在 stderr 上。
    """
    binary = binary_path()
    if not binary:
        return 1, "cloudflared not found"
    try:
        proc = subprocess.run(
            [binary, *args], capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace", env=_env(), **_hidden_flags(),
        )
    except subprocess.TimeoutExpired:
        _log_command(args, 124, "timeout")
        return 1, "timeout"
    except OSError as exc:
        _log_command(args, 1, str(exc))
        return 1, str(exc)
    output = (proc.stdout or "") + (proc.stderr or "")
    _log_command(args, proc.returncode, output)
    return proc.returncode, output


#: 日志文件开头写一句时间说明：cloudflared 用的是世界时，用户拿它对自己的钟会以为坏了。
#: 面板「日志」页读这份文件时会按本机时间显示，所以这句只针对直接打开文件的人。
_TUNNEL_LOG_HEADER = (
    "# cloudflared 与面板共同写这份日志：行首时间是世界时（UTC，结尾带 Z），"
    "不是本机时间；面板「日志 → 公网挂载」里已按本机时间显示\n"
)


def _append_tunnel_log(prefix: str, line: str) -> None:
    """往 ``config/logs/cloudflared.log`` 追加一行（面板「日志 → 公网挂载」看的就是它）。"""
    try:
        os.makedirs(paths.LOG_DIR, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        fresh = not os.path.exists(paths.CLOUDFLARED_LOG) or os.path.getsize(paths.CLOUDFLARED_LOG) == 0
        with open(paths.CLOUDFLARED_LOG, "a", encoding="utf-8") as handle:
            if fresh:
                handle.write(_TUNNEL_LOG_HEADER)
            handle.write(f"{stamp} {prefix} {line}\n")
    except OSError:
        pass                                   # 写日志失败绝不能影响正经流程


def _job_log(line: str) -> None:
    """往「这一次挂载」的实时日志里写一行（弹窗滚动显示的就是它）。"""
    JOB.add_log(line)


#: Cloudflare 自己公布的地址段（IPv4 + IPv6）。``api.cloudflare.com`` 只可能落在这些里面，
#: 落在外面基本就说明是「被解析坏了」（运营商/路由器的 DNS 劫持），得直接告诉用户。
_CF_RANGES = (
    "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "162.159.0.0/16",
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32",
    "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32",
)


def _api_addresses(host: str = "api.cloudflare.com") -> list[str]:
    """本机把 ``host`` 解析成了哪些地址（解析不了就返回空表）。"""
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except (OSError, ValueError):
        return []
    seen: list[str] = []
    for info in infos:
        address = info[4][0]
        if address not in seen:
            seen.append(address)
    return seen


def bad_api_addresses(host: str = "api.cloudflare.com") -> list[str]:
    """解析结果里**不属于 Cloudflare** 的那些地址（干净的解析返回空表）。

    用于失败时给一句人话提示：域名被解析到莫名其妙的地方时，用户再怎么点授权也没用。
    """
    try:
        networks = [ipaddress.ip_network(item) for item in _CF_RANGES]
    except ValueError:
        return []
    bad = []
    for address in _api_addresses(host):
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            continue
        if not any(parsed in network for network in networks):
            bad.append(address)
    return bad


def _log_command(args: list[str], code: int, output: str) -> None:
    """把一次性命令的输出追加进隧道日志（``config/logs/cloudflared.log``）。

    面板「日志 → 公网挂载」看的就是这份文件：光有隧道进程自己的输出不够 —— 挂载失败
    往往就失败在 ``create`` / ``route dns`` 这一步，事后要能翻到它们当时说了什么。
    行首一律打 ``[panel]``，和隧道进程自己的日志区分开；同一批内容也进挂载弹窗的
    实时日志（少一个时间戳前缀）。
    """
    text = str(output or "")
    _append_tunnel_log("INF [panel]", f"cloudflared {' '.join(args)} → exit {code}")
    _job_log(f"$ cloudflared {' '.join(args)} → exit {code}")
    for line in text.splitlines():
        _append_tunnel_log("INF [panel]", line)
        _job_log(line)


def _hidden_flags(*, detached: bool = False) -> dict:
    """子进程一律**不弹可见窗口**；常驻的那个还要脱离本服务。

    Windows 上分两种：

    * 一次性命令（``tunnel list`` / ``create`` / ``route dns`` / ``login``）→
      ``CREATE_NO_WINDOW``：不给它控制台，也就不会闪一个黑框；
    * 常驻的 ``tunnel run`` → ``DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP``：
      同样没有窗口，而且面板重启 / 退出不会把它一起带走。

    再叠一层 ``STARTUPINFO`` 的 ``SW_HIDE``：有些环境是从别的控制台继承过来的，
    只认这个（多一层保险，没有副作用）。POSIX 上不弹窗是天然行为，只在需要时加
    ``start_new_session`` 达到「脱离本服务」的同样效果。
    """
    if os.name != "nt":
        return {"start_new_session": True} if detached else {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if detached:
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": flags, "startupinfo": startupinfo}


def _parse_tunnel_table(text: str) -> list[dict]:
    """从 ``tunnel list`` 的表格里抠出 id + 名字（JSON 走不通时的退路）。"""
    rows = []
    for line in str(text or "").splitlines():
        match = re.match(r"\s*([0-9a-fA-F]{8}-[0-9a-fA-F-]{27,})\s+(\S+)", line)
        if match:
            rows.append({"id": match.group(1), "name": match.group(2)})
    return rows


def _normalize_rows(data) -> list[dict]:
    """把解析出来的对象整理成 ``{"id", "name"}``（不同版本字段大小写不一样）。"""
    rows = []
    for row in data if isinstance(data, list) else []:
        if not isinstance(row, dict):
            continue
        uid = row.get("id") or row.get("ID") or row.get("uuid") or row.get("tunnelId")
        name = row.get("name") or row.get("Name")
        if uid and name:
            rows.append({"id": str(uid), "name": str(name)})
    return rows


def list_tunnels() -> list[dict]:
    """云端已有的隧道；问不到就返回空列表（调用方按「还没建」继续）。

    输出格式在版本之间变过：可能是 JSON 数组、可能是一行一个 JSON、也可能还是老表格，
    三种都认（认不出来的行会被丢掉，不影响结果）。
    """
    code, out = _run(["tunnel", "list", "--output", "json"], timeout=60)
    if code == 0:
        start = out.find("[")
        if start >= 0:
            try:
                rows = _normalize_rows(json.loads(out[start:]))
            except ValueError:
                rows = []
            if rows:
                return rows
        lines = []
        for line in str(out).splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    lines.append(json.loads(line))
                except ValueError:
                    pass
        rows = _normalize_rows(lines)
        if rows:
            return rows
    return _parse_tunnel_table(out)


def tunnel_id(name: str) -> str:
    """云端这条隧道的 UUID；没有就返回空串。"""
    for row in list_tunnels():
        if str(row.get("name") or "") == name:
            return str(row.get("id") or "")
    return ""


def ensure_tunnel(name: str) -> str:
    """保证云端有这条隧道，返回它的 UUID（已存在就复用）。"""
    found = tunnel_id(name)
    if found:
        return found
    code, out = _run(["tunnel", "create", name], timeout=120)
    match = re.search(r"with id ([0-9a-fA-F]{8}-[0-9a-fA-F-]{27,})", out)
    if match:
        return match.group(1)
    found = tunnel_id(name)                      # 输出格式变了也不要紧，再看一眼列表
    if found:
        return found
    if code != 0:
        raise TunnelError("create_failed", out.strip()[-300:])
    raise TunnelError("create_failed", out.strip()[-300:])


def write_config(tunnel_uuid: str, domain: str) -> str:
    """写隧道配置：这个域名 → 本机 8000，其它地址一律 404。"""
    os.makedirs(paths.CLOUDFLARED_DIR, exist_ok=True)
    # 凭据文件跟着 cert.pem 待在同一个目录（cloudflared 的 create 也是写在那儿）
    credentials = os.path.join(os.path.dirname(cert_path()), f"{tunnel_uuid}.json")
    text = "\n".join([
        f"tunnel: {tunnel_uuid}",
        f"credentials-file: {credentials}",
        "no-autoupdate: true",
        "loglevel: info",
        f"protocol: {PROTOCOL}",
        "ingress:",
        f"  - hostname: {domain}",
        "    service: http://127.0.0.1:8000",
        "  - service: http_status:404",
        "",
    ])
    with open(CONFIG_FILE, "w", encoding="utf-8") as handle:
        handle.write(text)
    return CONFIG_FILE


def configured_tunnel_uuid() -> str:
    """本机 config.yml 里那条隧道的 UUID（认不出就返回空串）。

    不发任何网络请求：``write_config`` 把凭据写成 ``<uuid>.json``，文件名本身就是 UUID。
    """
    try:
        with open(CONFIG_FILE, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return ""
    match = re.search(r"^\s*credentials-file:\s*(.+?)\s*$", text, re.M)
    if not match:
        return ""
    # 两种分隔符都认：config.yml 多半是在 Windows 上写的，但读它的代码不该只在 Windows 上对
    filename = re.split(r"[\\/]", match.group(1))[-1]
    uuid = os.path.splitext(filename)[0]
    return uuid if re.fullmatch(r"[0-9a-fA-F-]{36}", uuid) else ""


def route_dns(name: str, domain: str, *, overwrite: bool = False) -> tuple[bool, str]:
    """把域名指到这条隧道；返回 ``(成功, 说明)``。

    ``overwrite=True`` 时带上 ``--overwrite-dns``（覆盖已存在的记录）—— 开关必须排在
    位置参数**前面**，cloudflared 只认这个顺序。

    失败时把 cloudflared 的原始输出当说明带回去（面板只在「详细信息」里显示，
    正常的提示语由错误代码翻译）。
    """
    args = ["tunnel", "route", "dns"]
    # 开关必须排在位置参数**前面**：放后面会被 cloudflared 当成多出来的参数，
    # 直接报「This command expects the format "cloudflared tunnel route dns
    # <tunnel name/id> <hostname>"」然后失败（2026-10-06「把解析改到这台电脑」
    # 的按钮就是这么挂的）。
    if overwrite:
        args.append("--overwrite-dns")
    args += [name, domain]
    code, out = _run(args, timeout=120)
    if code == 0:
        return True, out
    return False, out


#: cloudflared 撞上「这条域名已经指向某条隧道」时打的话。要命的是：它**照样退出 0**，
#: 而且**连 --overwrite-dns 都不肯覆盖** —— 光看退出码会把「什么都没做」当成「改好了」。
_ROUTE_OWNER_RE = re.compile(
    r"is already configured to route to your tunnel(?:\s+tunnelID=([0-9a-fA-F-]{36}))?",
    re.I)


def dns_route_owner(output: str) -> str | None:
    """读 cloudflared 上面那句话，返回这条域名**已经**指向的隧道 ID。

    没说过这话 → ``None``（它这次真的动手了）；说了但话里没带 ID → 空串。
    """
    match = _ROUTE_OWNER_RE.search(str(output or ""))
    if not match:
        return None
    return match.group(1) or ""


def delete_tunnel(name: str) -> bool:
    code, _ = _run(["tunnel", "delete", "-f", name], timeout=120)
    return code == 0


#: cloudflared 遇到不认识的开关时打的这句话 —— 打完它**退出码还是 0**，光看退出码会被骗
_BAD_USAGE_MARKERS = ("incorrect usage", "flag provided but not defined")


def looks_like_bad_usage(output: str) -> bool:
    """这段输出是不是「开关不存在」（cloudflared 对不认识的开关照样退出 0）。"""
    text = str(output or "").lower()
    return any(marker in text for marker in _BAD_USAGE_MARKERS)


def argo_credentials() -> dict:
    """读出 ``cert.pem`` 里的 Cloudflare 接口凭据。

    这份文件是 ``cloudflared tunnel login`` 的产物（``ARGO TUNNEL TOKEN`` 里那段 base64），
    解开是一小段 JSON：``zoneID`` / ``accountID`` / ``apiToken``。cloudflared 自己只会
    「建解析」和「覆盖解析」，**没有删解析的功能** —— 所以删记录得拿这份凭据直接调接口。
    没登录过、文件坏了就返回空字典。
    """
    try:
        with open(cert_path(), encoding="utf-8") as handle:
            body = "".join(line.strip() for line in handle if "-----" not in line)
    except OSError:
        return {}
    if not body:
        return {}
    try:
        data = json.loads(base64.b64decode(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict) or not data.get("apiToken") or not data.get("zoneID"):
        return {}
    return data


def api_error(payload: dict) -> str:
    """把接口返回的报错压成一句话（给人看，不含凭据）。"""
    errors = payload.get("errors") or []
    first = errors[0] if errors and isinstance(errors[0], dict) else {}
    message = str(first.get("message") or "接口没有返回原因")
    code = first.get("code")
    return f"{message}（code {code}）" if code else message


def api_call(path: str, *, method: str = "GET", timeout: float = 30,
             data: dict | None = None) -> tuple[bool, dict]:
    """调一次 Cloudflare 接口；返回 ``(成功, 响应 JSON)``，失败的响应里带原因。

    ``data`` 不为空时按 JSON 发出去（改解析记录要 PUT 一份新的记录内容）。
    """
    creds = argo_credentials()
    if not creds:
        return False, {"errors": [{"message": "没有 Cloudflare 凭据"}]}
    body = json.dumps(data).encode("utf-8") if data is not None else None
    headers = {"Authorization": "Bearer " + str(creds["apiToken"]), "User-Agent": _UA}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(_API_BASE + path, data=body, method=method,
                                     headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8", "replace"))
        except (ValueError, OSError):
            payload = {}
    except (OSError, ValueError):
        payload = {}
    return bool(payload.get("success")), payload


def tunnel_dns_record(domain: str) -> tuple[str, str, str]:
    """在 Cloudflare 上找 ``domain`` 那条**指向隧道**的解析记录。

    返回 ``(zoneID, 记录 ID, 说明)``：``zoneID`` 为空表示接口这条路根本不通；
    记录 ID 为空表示查过了、没有可删的隧道记录（说明里写原因）。

    只认 ``CNAME → *.cfargotunnel.com``：域名上万一挂着用户自己别的记录，
    绝不能替他删掉。
    """
    zone = str(argo_credentials().get("zoneID") or "")
    if not zone:
        return "", "", "没有 Cloudflare 凭据"
    query = urllib.parse.urlencode({"type": "CNAME", "name": domain})
    ok, payload = api_call(f"/zones/{zone}/dns_records?{query}")
    if not ok:
        return "", "", api_error(payload)
    for record in payload.get("result") or []:
        name = str(record.get("name", ""))
        content = str(record.get("content", ""))
        if name.lower() == domain.lower() and content.endswith(".cfargotunnel.com"):
            return zone, str(record.get("id") or ""), ""
    return zone, "", "这个域名上没有指向隧道的解析记录"


def delete_dns(name: str, domain: str) -> bool:
    """删掉域名那条解析记录（「彻底移除」用）。

    cloudflared 自己**没有**「删解析」这个功能：``route dns`` 只有建和覆盖，老代码发的
    ``--delete`` 根本不是它的开关 —— 而且它遇到不认识的开关时，打完 Incorrect Usage
    **照样退出 0**。于是「以为删掉了、其实没删」，还把面板该给的那句「请到 Cloudflare
    的 DNS 页面手动删一下」一起吞掉了（2026-10-06 修的就是这个）。

    现在优先走 Cloudflare 接口把记录真正删掉；接口这条路不通时才退回命令行，
    并且认得出上面那种假成功。
    """
    zone, record_id, reason = tunnel_dns_record(domain)
    if not zone:
        # 接口这条路不通（没凭据 / 请求失败）：退回命令行，但不当它是假成功
        _append_tunnel_log("INF [panel]", f"删解析记录 {domain} → 改走命令行：{reason}")
        code, out = _run(["tunnel", "route", "dns", "--delete", name, domain], timeout=120)
        return code == 0 and not looks_like_bad_usage(out)
    if not record_id:
        _append_tunnel_log("INF [panel]", f"删解析记录 {domain} → 没有需要删的隧道记录（{reason}）")
        return True
    ok, payload = api_call(f"/zones/{zone}/dns_records/{record_id}", method="DELETE")
    if ok:
        _append_tunnel_log("INF [panel]", f"删解析记录 {domain} → 成功")
        return True
    _append_tunnel_log("INF [panel]", f"删解析记录 {domain} → 失败：{api_error(payload)}")
    return False


def retarget_dns(domain: str, tunnel_uuid: str) -> tuple[bool, str]:
    """把 ``domain`` 那条**指向隧道**的解析改成指向 ``tunnel_uuid``（走 Cloudflare 接口）。

    cloudflared 的命令行改不动这种记录（见 ``dns_route_owner``：它认了「已经配置好」
    就不再动手，还照样退出 0），所以必须自己调接口。只动
    ``CNAME → *.cfargotunnel.com`` 这一种：域名上用户自己的记录一概不碰。
    """
    zone, record_id, reason = tunnel_dns_record(domain)
    if not zone or not record_id:
        return False, reason or "这个域名上没有指向隧道的解析记录"
    ok, payload = api_call(
        f"/zones/{zone}/dns_records/{record_id}", method="PUT",
        data={"type": "CNAME", "name": domain,
              "content": f"{tunnel_uuid}.cfargotunnel.com",
              "proxied": True, "ttl": 1})
    if ok:
        return True, ""
    return False, api_error(payload)


def overwrite_dns() -> tuple[bool, str]:
    """把域名解析改成指向**本机这条**隧道（面板「把解析改到这台电脑」按钮用）。

    平时挂载绝不覆盖别人的记录；只有用户明确点了这个按钮，才带 ``--overwrite-dns``。

    优先走 Cloudflare 接口：cloudflared 遇到「已经指向别的隧道」的记录**不会覆盖**，
    却照样退出 0 —— 2026-10-07 那次「点了按钮还是打不开、面板却说改好了」就是栽在这。
    """
    name = _access.public_tunnel_name()
    domain = _access.public_domain()
    if not domain:
        return False, "no_domain"
    uuid = configured_tunnel_uuid()
    if uuid:
        ok, reason = retarget_dns(domain, uuid)
        if ok:
            _append_tunnel_log("INF [panel]",
                               f"按用户要求把 {domain} 的解析改指向本机这条隧道（{uuid}）")
            JOB.clear_warning()
            return True, ""
        _append_tunnel_log("INF [panel]", f"接口改解析没成（{reason}），退回命令行再试一次")
    ok, out = route_dns(name, domain, overwrite=True)
    owner = dns_route_owner(out)
    if ok and (owner is None or (uuid and owner == uuid)):
        _append_tunnel_log("INF [panel]",
                           f"按用户要求把 {domain} 的解析改指向本机这条隧道（覆盖了原有记录）")
        JOB.clear_warning()
        return True, ""
    if owner:
        _append_tunnel_log(
            "INF [panel]",
            f"{domain} 的解析还指着另一条隧道（{owner}），命令行不肯覆盖 —— "
            "请到 Cloudflare 的 DNS 页面把这条 CNAME 改成本机隧道，或先把它删掉")
    return False, out.strip()[-300:] or "改解析没成功"


# ── 授权 ──

def cert_path() -> str:
    """云端的登录凭据（``cert.pem``）放在哪。

    **优先项目目录**里那份（``config/cloudflared/cert.pem``）：有些机器上的安全策略会
    **按程序路径**挡住 cloudflared 往 ``~/.cloudflared`` 写（实测同一份程序换个位置就能
    写进去），放项目目录既不撞那个规则，也能跟 config.yml、隧道凭据放一起、搬家时一起带走。

    旧机器上手工跑过 cloudflared、``~/.cloudflared/cert.pem`` 已经在的话继续兼容它 ——
    不然那些人得重新授权一次。
    """
    project = os.path.join(paths.CLOUDFLARED_DIR, "cert.pem")
    for candidate in (project, os.path.join(CRED_DIR, "cert.pem")):
        try:
            if os.path.getsize(candidate) > 0:
                return candidate
        except OSError:
            continue
    return project


def _env() -> dict:
    """跑 cloudflared 时给它的环境变量：把登录凭据固定到 ``cert_path()``。

    这样 ``login`` 写在哪儿、``create`` / ``route dns`` / ``run`` 就从哪儿读，不会各找各的。
    """
    return {**os.environ, "TUNNEL_ORIGIN_CERT": cert_path()}


def logged_in() -> bool:
    """本机有没有可用的 Cloudflare 登录凭据（``cloudflared tunnel login`` 的产物）。"""
    try:
        return os.path.getsize(cert_path()) > 0
    except OSError:
        return False


def _can_write_with(runner: str, folder: str) -> bool:
    """这个可执行文件能不能在 ``folder`` 里写文件（拿 cloudflared 自己的 ``--logfile`` 当探针）。

    为什么要探：有些机器上的安全策略是**按程序路径**生效的 —— 同一个 cloudflared，放在项目
    目录里往 ``~/.cloudflared`` 写就被拒（``Access is denied``），复制到别处就能写。登录这一步
    要往磁盘上落 ``cert.pem``，所以得先知道它写不写得下去，别等用户点完授权才发现证书落不下来。
    """
    probe = os.path.join(folder, f"cf-write-probe-{os.getpid()}.log")
    try:
        os.makedirs(folder, exist_ok=True)
        subprocess.run([runner, "--logfile", probe, "tunnel", "list"],
                       capture_output=True, timeout=30, **_hidden_flags())
        return os.path.getsize(probe) > 0
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        try:
            os.remove(probe)
        except OSError:
            pass


def _size(path: str) -> int:
    """文件大小；不存在或读不了都当 0（省得到处写 try/except）。"""
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _adopt_legacy_cert() -> None:
    """cloudflared 可能把证书写到了它自己的默认位置：搬到我们指定的地方。

    ``TUNNEL_ORIGIN_CERT`` 我们一直传着，但万一某个版本不认（或者用户手工登录过），
    证书就落在 ``~/.cloudflared/cert.pem`` —— 搬进项目目录，后续命令才好统一从一处读。
    """
    target = os.path.join(paths.CLOUDFLARED_DIR, "cert.pem")
    legacy = os.path.join(CRED_DIR, "cert.pem")
    if _size(target) > 0 or _size(legacy) <= 0:
        return
    try:
        os.makedirs(paths.CLOUDFLARED_DIR, exist_ok=True)
        shutil.move(legacy, target)
    except OSError:
        pass


class LoginSession:
    """一次 ``cloudflared tunnel login``：把授权网址交给面板，等用户在浏览器里点完。

    进程的输出**不能丢**：授权失败时 cloudflared 自己会把原因写在里面（比如它连不上
    ``api.cloudflare.com``），而用户看到的只是「失败」两个字。这里逐行收下来：
    进挂载弹窗的实时日志、进 ``config/logs/cloudflared.log``（面板「日志 → 公网挂载」），
    失败时最后几行还会带进错误详情。
    """

    _URL_RE = re.compile(r"https://dash\.cloudflare\.com/\S+")
    #: 留最近多少行（够看清原因，又不至于把日志撑爆）
    _KEEP_LINES = 40

    def __init__(self):
        self.url = ""
        self.output: list[str] = []
        self.finished = False                   # 进程自己退出了（不是我们等超时）
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._temp_dir = ""                     # 用临时副本跑时，用完要收拾掉

    def _runner(self) -> str:
        """拿哪个可执行文件跑登录。

        默认就是项目里那个；**只有在它写不进 ``~/.cloudflared`` 时**才改用一份临时副本 ——
        那类"按程序路径"生效的安全策略，换一份副本就能写进去（实测如此）。这样不管
        cloudflared 认不认 ``TUNNEL_ORIGIN_CERT``（写项目目录还是写它自己的默认位置），
        证书都能落下来；临时副本用完删掉。
        """
        binary = binary_path() or ""
        if not binary:
            return ""
        if _can_write_with(binary, CRED_DIR):
            return binary
        try:
            self._temp_dir = tempfile.mkdtemp(prefix="cloudflared-login-")
            runner = os.path.join(self._temp_dir, os.path.basename(binary))
            shutil.copy2(binary, runner)
            _job_log("登录时改用一份临时副本运行 cloudflared（这台电脑的策略不让它原地写凭据）")
            return runner
        except OSError:
            return binary

    def start(self) -> None:
        binary = self._runner()
        if not binary:
            raise TunnelError("binary_missing")
        os.makedirs(os.path.dirname(cert_path()), exist_ok=True)
        os.makedirs(CRED_DIR, exist_ok=True)     # 万一它还是往默认位置写，也别因为目录不在而失败
        self._proc = subprocess.Popen(
            [binary, "tunnel", "login"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            env=_env(), **_hidden_flags(),
        )
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        """把 cloudflared 的输出读出来：认出授权网址，顺手记进日志。"""
        proc = self._proc
        if proc is None or getattr(proc, "stdout", None) is None:
            return
        try:
            for line in proc.stdout:
                text = line.rstrip()
                if not text:
                    continue
                self.output.append(text)
                if len(self.output) > self._KEEP_LINES:
                    del self.output[: len(self.output) - self._KEEP_LINES]
                _append_tunnel_log("[login]", text)
                _job_log(text)
                match = self._URL_RE.search(text)
                if match and not self.url:
                    self.url = match.group(0).rstrip('.,)>"\'')
        except (OSError, ValueError):
            pass

    def wait(self, timeout: float = AUTH_TIMEOUT, cancelled=None) -> bool:
        """等凭据文件出现（用户在浏览器里点完授权就有了）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            _adopt_legacy_cert()                # 它可能写到了自己的默认位置，随时搬过来
            if logged_in():
                return True
            if cancelled and cancelled():
                return False
            proc = self._proc
            if proc is not None and proc.poll() is not None and not logged_in():
                self.finished = True
                time.sleep(0.3)                 # 进程刚退出，文件可能还在落盘
                _adopt_legacy_cert()
                return logged_in()
            time.sleep(0.5)
        return False

    def tail(self, lines: int = 6) -> str:
        """最后几行输出（失败时给用户看的那段）。"""
        return "\n".join(self.output[-lines:])

    def stop(self) -> None:
        proc = self._proc
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
            except OSError:
                pass
        if self._temp_dir:                      # 临时副本用完就删，别在系统里留垃圾
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            self._temp_dir = ""


# ── 隧道进程（脱离本服务独立跑）──

def pid_alive(pid: int) -> bool:
    """这个进程号还在不在。

    Windows 上**不能**用 ``os.kill(pid, 0)`` 探活 —— 那是 TerminateProcess，会把进程
    直接杀掉，所以那边改用 OpenProcess 问一句（和 tools/restart_server.py 一个思路）。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, 0, int(pid))       # QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5                  # 5 = 权限不足，也算活着
        kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_pid() -> int:
    try:
        with open(PID_FILE, encoding="utf-8") as handle:
            return int((handle.read() or "0").strip() or 0)
    except (OSError, ValueError):
        return 0


def _process_image(pid: int) -> str:
    """进程号对应的可执行文件路径；查不到返回空串。"""
    if pid <= 0:
        return ""
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32),
        ]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, 0, int(pid))      # QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = ctypes.c_uint32(32768)
            buffer = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return ""
            return buffer.value
        finally:
            kernel32.CloseHandle(handle)
    try:
        return os.path.realpath(f"/proc/{int(pid)}/exe")
    except OSError:
        return ""


def _same_file(a: str, b: str) -> bool:
    """两个路径是不是同一个文件（大小写不敏感，Windows 上还要比短名）。"""
    if not a or not b:
        return False
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _pid_is_tunnel(pid: int) -> bool:
    """进程号对应的进程是不是**我们的**隧道程序。

    PID 文件只记了一个数字，进程号是会被系统回收再分给别人的：隧道崩溃之后那个号可能
    已经属于别的程序了。不核对身份就 `taskkill /T /F`，杀掉的可能是无关的进程树。
    """
    if not pid_alive(pid):
        return False
    image = _process_image(pid)
    if not image:
        # 查不到路径（权限不足）：宁可当它不是隧道，也不要去杀一个身份不明的进程。
        return False
    name = os.path.basename(image).lower()
    return name.startswith("cloudflared") or _same_file(image, binary_path())


def tunnel_state() -> str:
    """隧道进程的状态：``"running"``（已核对是我们自己的）/ ``"unknown"``（进程号还活着但
    身份不明）/ ``"stopped"``（没在跑或 PID 文件是空的）。"""
    pid = read_pid()
    if not pid:
        return "stopped"
    if _pid_is_tunnel(pid):
        return "running"
    return "unknown" if pid_alive(pid) else "stopped"


def tunnel_running() -> bool:
    """隧道进程还在跑吗（进程号 + 进程存在 + 身份对得上，三步都看）。"""
    return tunnel_state() == "running"


def start_tunnel(name: str) -> int:
    """后台拉起隧道，返回进程号；同时把输出追加到 ``config/logs/cloudflared.log``。"""
    binary = binary_path()
    if not binary:
        raise TunnelError("binary_missing")
    state = tunnel_state()
    if state == "running":
        # 已经有隧道在跑：再起一个就是两个进程抢同一个配置和日志，PID 文件只记最新那个，
        # 老的从此再也停不掉。
        raise TunnelError("already_running", "隧道进程已经在跑，先把它停掉再起")
    if state == "unknown":
        raise TunnelError("already_running", "进程号文件指向一个身份不明的进程，请先在面板上手动处理")
    os.makedirs(paths.LOG_DIR, exist_ok=True)
    os.makedirs(paths.CLOUDFLARED_DIR, exist_ok=True)
    log = open(paths.CLOUDFLARED_LOG, "ab")
    try:
        proc = subprocess.Popen(
            [binary, "tunnel", "--config", CONFIG_FILE, "run", name],
            stdout=log, stderr=log, stdin=subprocess.DEVNULL,
            cwd=paths.CLOUDFLARED_DIR, env=_env(), **_hidden_flags(detached=True),
        )
    except OSError as exc:
        log.close()
        raise TunnelError("start_failed", str(exc)) from exc
    log.close()
    with open(PID_FILE, "w", encoding="utf-8") as handle:
        handle.write(str(proc.pid))
    return proc.pid


def stop_tunnel() -> bool:
    """停掉隧道进程（连同它的子进程）；没在跑就返回 False。

    只杀**身份核对过**的进程。杀不掉时保留 PID 文件并返回 False —— 以前是不管成没成功
    都把 PID 文件删掉、还返回 True，面板以为停了，其实隧道还在对外开着，之后再也没法
    从面板把它停掉。
    """
    pid = read_pid()
    if not pid:
        return False
    if not _pid_is_tunnel(pid):
        # 进程号已经不属于隧道了（被系统回收给了别的程序，或者进程早没了）：只把过期的
        # PID 文件删掉，一个进程都不碰。
        try:
            os.remove(PID_FILE)
        except OSError:
            pass
        return False
    try:
        if os.name == "nt":
            done = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                  capture_output=True, **_hidden_flags())
            killed = done.returncode == 0
        else:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
            killed = True
    except OSError:
        killed = False
    if not killed or pid_alive(pid):
        # 没杀掉（比如进程属于另一个账户、被安全软件锁住）：保留 PID 文件，面板据此显示
        # 「没能停下」，用户可以再试一次。
        return False
    try:
        os.remove(PID_FILE)
    except OSError:
        pass
    return True


def _log_offset() -> int:
    try:
        return os.path.getsize(paths.CLOUDFLARED_LOG)
    except OSError:
        return 0


def _log_text(offset: int) -> str:
    try:
        with open(paths.CLOUDFLARED_LOG, "rb") as handle:
            handle.seek(offset)
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _read_delta(cursor: int) -> tuple[str, int]:
    """从 ``cursor`` 字节处读到文件末尾；返回 ``(文本, 新游标)``。

    用字节游标（不是行号）是因为日志还在被隧道进程追加写，按字节推进才不会重复读。
    """
    try:
        with open(paths.CLOUDFLARED_LOG, "rb") as handle:
            handle.seek(cursor)
            data = handle.read()
    except OSError:
        return "", cursor
    return data.decode("utf-8", "replace"), cursor + len(data)


def wait_connected(offset: int = 0, timeout: float = CONNECT_TIMEOUT, cancelled=None,
                   log=None) -> bool:
    """等日志里出现「连接已注册」——那才算隧道真的连上了 Cloudflare。

    ``offset`` 是启动前日志的长度：只看这次启动之后新写的那一段，免得把上一次的
    「已注册」当成这一次的成功。等的过程里把新写出的行实时发给 ``log``（默认是
    挂载弹窗的日志，更新流程传自己的 add_log），这样卡住时用户能看见 cloudflared
    当时在说什么。
    """
    deadline = time.time() + timeout
    cursor = offset
    tail = ""
    seen = ""
    emit = log or _job_log
    while time.time() < deadline:
        text, cursor = _read_delta(cursor)
        if text:
            seen += text
            tail += text
            *lines, tail = tail.split("\n")     # 最后一段可能还没写完，留着下次
            for line in lines:
                if line.strip():
                    emit(line)
        if "Registered tunnel connection" in seen:
            return True
        if not tunnel_running():
            return False
        if cancelled and cancelled():
            return False
        time.sleep(0.5)
    return False


def verify_public_url(domain: str, timeout: float = 20) -> bool | None:
    """从公网绕一圈回来看看：这个域名是不是真的回到了这台电脑。

    走 ``/api/auth/check``（不需要登录）：能解析出这个接口特有的 JSON 就算通。
    设了**局域网访问密码**时这个接口会先被那道门拦住，回
    ``{"error": "lan_access_password_required"}`` —— 那同样是「请求已经到达本机」的
    证据，不能当成没通（挂了密码的公网访问是推荐用法，以前这会一路误报失败）。
    解析记录指向别处、或还没生效时返回 False；网络本身不通返回 None（不算失败，
    只是「没验成」）。
    """
    request = urllib.request.Request(
        f"https://{domain}/api/auth/check", headers={"User-Agent": _UA})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError:
        return False                                # 有东西在应答，但不是这个接口
    except ValueError:
        return False
    except OSError:
        return None                                 # 网络本身不通：验不了，不当失败
    return isinstance(data, dict) and (
        "need_password" in data
        or data.get("error") == "lan_access_password_required")


# ── 一次「挂载到公网」的过程 ──

class MountJob:
    """挂载过程的状态（面板每秒钟轮询一次，用来画进度清单和下载进度条）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._login: LoginSession | None = None
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.state = "idle"                     # idle / running / done / error
            self.step = ""
            self.steps = {key: "pending" for key in STEPS}
            self.error = ""
            self.error_detail = ""
            self.auth_url = ""
            self.domain = ""
            self.download = None                    # {"received","total","percent"}
            self.warning = ""
            self.started_at = 0
            self.log = []                           # 这次挂载的实时日志（面板弹窗里滚动显示）
            self._download_logged = -1              # 下载进度已经记到第几个 10%

    # —— 给流程用的内部方法 ——

    def _set(self, **fields) -> None:
        with self._lock:
            for key, value in fields.items():
                setattr(self, key, value)

    def add_log(self, line: str) -> None:
        """往这次挂载的日志里追加一行（只留最近 ``_JOB_LOG_MAX`` 行）。

        内容有三路：我们自己的步骤提示、面板跑的一次性命令输出、隧道进程的原始输出。
        面板弹窗、「日志 → 公网挂载」看的都是同一批东西。
        """
        text = str(line or "").rstrip()
        if not text:
            return
        stamp = time.strftime("%H:%M:%S", time.localtime())
        with self._lock:
            self.log.append(f"[{stamp}] {text}")
            if len(self.log) > _JOB_LOG_MAX:
                del self.log[: len(self.log) - _JOB_LOG_MAX]

    def begin_step(self, key: str) -> None:
        with self._lock:
            self.step = key
            self.steps[key] = "running"
        self.add_log(f"— {_STEP_NOTES.get(key, key)} —")

    def finish_step(self, key: str) -> None:
        with self._lock:
            self.steps[key] = "done"

    def fail_step(self, key: str) -> None:
        with self._lock:
            self.steps[key] = "error"

    def clear_warning(self) -> None:
        """收掉挂载留下的提示（用户按过「把解析改到这台电脑」之后，提示就不成立了）。"""
        with self._lock:
            self.warning = ""

    def set_download(self, received: int, total: int) -> None:
        """下载进度；每跨过 10% 往实时日志里记一句（免得日志被进度刷屏）。"""
        total = total or _FALLBACK_SIZE
        percent = max(0, min(100, int(received * 100 / total))) if total else 0
        with self._lock:
            self.download = {"received": received, "total": total, "percent": percent}
            logged = self._download_logged
        bucket = percent // 10
        if bucket > logged:
            self._download_logged = bucket
            self.add_log("下载 cloudflared… %d%%（%.1f / %.1f MB）"
                         % (percent, received / 1048576, total / 1048576))

    def cancelled(self) -> bool:
        return self._cancel.is_set()

    # —— 面板用的公开接口 ——

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "state": self.state,
                "step": self.step,
                "steps": dict(self.steps),
                "error": self.error,
                "error_detail": self.error_detail,
                "auth_url": self.auth_url,
                "domain": self.domain,
                "download": dict(self.download) if self.download else None,
                "warning": self.warning,
                "log": list(self.log),
                "running": self.state == "running",
            }

    def cancel(self) -> dict:
        """用户点了取消：停掉授权进程，流程会在下一个检查点收工。

        取消标志**不能**在这里清掉 —— 后台线程正是靠它知道该停的；下一次
        ``start()`` 才会把它清干净。
        """
        self._cancel.set()
        abort_download()                       # 挂载时也可能正在下载，立刻掐断
        if self._login:
            self._login.stop()
        self._set(state="idle", step="", auth_url="", download=None)
        return self.snapshot()

    def fail(self, code: str) -> dict:
        """还没开始就失败了（比如没开局域网、没设访问密码）。"""
        self.reset()
        self._set(state="error", error=code)
        return self.snapshot()

    def start(self, domain: str) -> dict:
        """开始挂载（后台线程里跑）。已经在挂载时直接返回现状，不再起第二个流程。

        以前没有这道检查：连点两次「开始挂载」会跑两套流程，第二套把第一套的取消标记清掉、
        进度状态抹掉，然后各自去建隧道、写解析、起隧道进程 —— 最后两个 cloudflared 抢
        同一个配置，进度条来回乱跳。
        """
        with self._lock:
            if self.state == "running":
                return self.snapshot()
        self._cancel.clear()
        self.reset()
        self._set(state="running", domain=domain, started_at=time.time())
        self._thread = threading.Thread(target=self._run_flow, args=(domain,), daemon=True)
        self._thread.start()
        return self.snapshot()

    # —— 真正的流程 ——

    def _run_flow(self, domain: str) -> None:
        tunnel_name = _access.public_tunnel_name()
        self.add_log(f"开始挂载：域名 {domain}，隧道 {tunnel_name}")
        try:
            self._step_binary()
            self._step_auth()
            tunnel_uuid = self._step_create(tunnel_name)
            self._step_dns(tunnel_name, tunnel_uuid, domain)
            self._step_start(tunnel_name, tunnel_uuid, domain)
            self._step_verify(domain)
            _access.set_public_access(enabled=True, domain=domain, tunnel=tunnel_name)
            self._set(state="done", step="")
            self.add_log(f"挂载完成：https://{domain} 现在能打开了")
        except TunnelError as exc:
            if exc.code == "cancelled":
                self.add_log("已取消")
                self._set(state="idle", step="")
                return
            with self._lock:
                if self.step in self.steps:
                    self.steps[self.step] = "error"
            self.add_log(f"失败：{exc.code} {exc.detail}".strip())
            self._set(state="error", error=exc.code, error_detail=exc.detail)
        except Exception as exc:                    # 兜底：别让线程静默死掉
            with self._lock:
                if self.step in self.steps:
                    self.steps[self.step] = "error"
            self.add_log(f"失败：{exc}")
            self._set(state="error", error="unknown", error_detail=str(exc))
        finally:
            # 不管怎么退出都要把授权那一步收干净：不然会留下一个还在等浏览器授权的
            # `cloudflared tunnel login` 子进程和它的临时目录（里面是一份 cloudflared 副本），
            # 每次失败泄漏一份。
            login = self._login
            self._login = None
            if login is not None:
                try:
                    login.stop()
                except Exception:                    # noqa: BLE001 —— 收尾失败不该盖掉真正的错误
                    pass

    def _step_binary(self) -> None:
        self.begin_step("binary")
        binary = binary_path()
        if binary:
            self.add_log(f"使用已有的 cloudflared：{binary}")
        ensure_binary(self.set_download, self.cancelled)
        self._set(download=None)
        self.finish_step("binary")

    def _step_auth(self) -> None:
        self.begin_step("auth")
        if logged_in():
            self.add_log("本机已有 Cloudflare 登录凭据，跳过授权")
            self.finish_step("auth")
            return
        session = LoginSession()
        self._login = session
        session.start()
        # 把授权网址给面板（cloudflared 要一两秒才打印出来）
        deadline = time.time() + 20
        while time.time() < deadline and not session.url and not self.cancelled():
            time.sleep(0.3)
        self._set(auth_url=session.url)
        self.add_log("授权链接已就绪，请在浏览器里选中域名并点「授权」" if session.url
                     else "正在等 cloudflared 打印授权链接…")
        ok = session.wait(cancelled=self.cancelled)
        session.stop()
        self._login = None
        _adopt_legacy_cert()
        if self.cancelled():
            raise TunnelError("cancelled")
        if not ok:
            # 证书其实落地了、只是进程收尾不漂亮：也算成功，别让用户白授权一次
            ok = logged_in()
        if not ok:
            # 失败原因要分清楚，别再一律报「超时」：
            # ① 域名被解析到 Cloudflare 之外 → 云端根本收不到，用户点多少次都没用；
            # ② cloudflared 自己退出了 → 它最后几行就是原因；
            # ③ 真的只是等太久。
            bad = bad_api_addresses()
            if bad:
                # 解析到哪去了写进实时日志（失败那屏就留着它），错误详情只放 cloudflared 原话
                self.add_log("api.cloudflare.com 被解析到：" + "、".join(bad) + "（不是 Cloudflare 的地址）")
                raise TunnelError("auth_dns", session.tail())
            if session.finished:
                raise TunnelError("auth_failed", session.tail())
            raise TunnelError("auth_timeout", session.tail())
        self.add_log("授权完成，凭据已写入本机")
        self.finish_step("auth")

    def _step_create(self, tunnel_name: str) -> str:
        self.begin_step("create")
        if self.cancelled():
            raise TunnelError("cancelled")
        tunnel_uuid = ensure_tunnel(tunnel_name)
        self.add_log(f"隧道就绪：{tunnel_name}（{tunnel_uuid}）")
        self.finish_step("create")
        return tunnel_uuid

    def _step_dns(self, tunnel_name: str, tunnel_uuid: str, domain: str) -> None:
        self.begin_step("dns")
        if self.cancelled():
            raise TunnelError("cancelled")
        ok, out = route_dns(tunnel_name, domain)
        if not ok:
            # 记录已经存在是最常见的情况：可能本来就指着这条隧道，也可能是别人的。
            # 不硬覆盖，交给用户决定；下面第 6 步的「回头看」会告诉他到底通没通。
            if re.search(r"already exists|record with that name", out, re.I):
                self.add_log(f"{domain} 上已经有一条解析记录，没有替你改动")
                with self._lock:
                    self.warning = "dns_exists"
                self.finish_step("dns")
                return
            raise TunnelError("dns_failed", out.strip()[-300:])
        owner = dns_route_owner(out)
        if owner is not None and owner != tunnel_uuid:
            # cloudflared 认了这条记录、不肯覆盖：它还指着**别的**隧道，域名打开就是 404。
            # 它退出码是 0，这里绝不能当成功（2026-10-07 那次「挂载完却打不开」的坑）。
            self.add_log(f"{domain} 的解析指向的是另一条隧道"
                         f"（{owner or '未知'}），没有替你改")
            with self._lock:
                self.warning = "dns_exists"
            self.finish_step("dns")
            return
        self.add_log(f"解析已建好：{domain} → 这条隧道")
        self.finish_step("dns")

    def _step_start(self, tunnel_name: str, tunnel_uuid: str, domain: str) -> None:
        self.begin_step("start")
        if self.cancelled():
            raise TunnelError("cancelled")
        offset = _log_offset()
        if tunnel_state() != "stopped":
            self.add_log("隧道进程已经在跑，先停掉再按新配置起")
            if not stop_tunnel():
                # 停不掉就中止：接着起会变成两个隧道进程抢同一个配置，老的从此停不掉。
                raise TunnelError("stop_failed", "旧隧道没能停下，请稍后在面板上再试一次")
        config_path = write_config(tunnel_uuid, domain)
        self.add_log(f"隧道配置已写入：{config_path}")
        pid = start_tunnel(tunnel_name)
        self.add_log(f"隧道进程已启动（pid={pid}），等它连上 Cloudflare…")
        if not wait_connected(offset, cancelled=self.cancelled):
            raise TunnelError("start_failed")
        self.add_log("隧道已连上 Cloudflare")
        self.finish_step("start")

    def _step_verify(self, domain: str) -> None:
        """从公网回来看一眼。刚起隧道时边缘可能还没生效，多试两次再下结论。"""
        self.begin_step("verify")
        self.add_log(f"从公网访问一次 https://{domain}/api/auth/check 确认域名指回了这台电脑")
        result = None
        for attempt in range(3):
            result = verify_public_url(domain)
            if result is not None:
                if result is True:
                    break
                if attempt < 2:
                    self.add_log("还没通，3 秒后再试一次…")
                    time.sleep(3)
        if result is False:
            self.add_log("域名暂时没回到这台电脑（解析可能还没生效，或者记录指的是别处）")
            self._set(warning="verify_failed")
            self.fail_step("verify")
        else:
            if result is True:
                self.add_log("确认通过：域名已经回到这台电脑")
            self.finish_step("verify")


# ── 一次「更新 cloudflared」的过程 ──

def _version_key(version: str) -> tuple[int, ...]:
    """把 2026.10.1 变成 (2026, 10, 1)，用来判断新旧；认不出返回空元组。"""
    parts = re.findall(r"[0-9]+", version or "")
    return tuple(int(part) for part in parts[:3]) if len(parts) >= 3 else ()


def _rollback_binary(target: str, backup: str) -> None:
    """把新文件拿掉、旧文件放回原位。

    回滚失败要**说出来**：以前失败也只记一行日志，上层照样告诉用户「已回滚到原版本」，
    实际上磁盘上还是坏的新版本、备份也还在，用户下次点「重新启动」还是坏的。
    """
    try:
        if os.path.isfile(target):
            os.remove(target)
        if backup and os.path.isfile(backup):
            os.replace(backup, target)
    except OSError as exc:
        invalidate_version_cache()
        raise TunnelError(
            "rollback_failed",
            f"回滚失败（{exc}）；旧版本备份还在 {backup or '（没有备份）'}，请手动处理",
        ) from exc
    invalidate_version_cache()


class UpdateJob:
    """更新 cloudflared 的状态（面板每秒轮询，画下载进度和步骤清单）。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.state = "idle"
            self.step = ""
            self.steps = {key: "pending" for key in UPDATE_STEPS}
            self.error = ""
            self.error_detail = ""
            self.download = None
            self.from_version = ""
            self.latest = ""                           # 线上最新版（检查阶段问到的那一个）
            self.to_version = ""
            self.was_running = False
            self.restarted = False
            self.unchanged = False
            self.warning = ""
            self.started_at = 0
            self.log = []
            self._download_logged = -1
            #: "download" = 从网上下（默认）；"manual" = 装用户自己放进来的那份
            self.mode = "download"
            #: 用户点了「我已放入指定位置」，正等旧的下载线程收工
            self.pending_manual = False

    def _set(self, **fields) -> None:
        with self._lock:
            for key, value in fields.items():
                setattr(self, key, value)

    def add_log(self, line: str) -> None:
        text = str(line or "").rstrip()
        if not text:
            return
        stamp = time.strftime("%H:%M:%S", time.localtime())
        with self._lock:
            self.log.append(f"[{stamp}] {text}")
            if len(self.log) > _JOB_LOG_MAX:
                del self.log[: len(self.log) - _JOB_LOG_MAX]

    def begin_step(self, key: str) -> None:
        with self._lock:
            self.step = key
            self.steps[key] = "running"
        self.add_log(f"— {_UPDATE_STEP_NOTES.get(key, key)} —")

    def finish_step(self, key: str) -> None:
        with self._lock:
            if key in self.steps:
                self.steps[key] = "done"

    def fail_step(self, key: str) -> None:
        with self._lock:
            if key in self.steps:
                self.steps[key] = "error"

    def set_download(self, received: int, total: int) -> None:
        total = total or _FALLBACK_SIZE
        percent = max(0, min(100, int(received * 100 / total))) if total else 0
        with self._lock:
            self.download = {"received": received, "total": total, "percent": percent}
            logged = self._download_logged
        bucket = percent // 10
        if bucket > logged:
            self._download_logged = bucket
            self.add_log("下载 cloudflared… %d%%（%.1f / %.1f MB）"
                         % (percent, received / 1048576, total / 1048576))

    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def cancel(self) -> dict:
        """立上取消标志并立刻掐断下载连接，后台线程随即收工。"""
        if self.state == "running" and not self._cancel.is_set():
            self._cancel.set()
            abort_download()
            self.add_log("已请求取消，正在停下…")
        return self.snapshot()

    def start(self) -> None:
        """开始更新；重复调用不会起第二个线程。"""
        with self._lock:
            if self.state == "running":
                return
            self._cancel.clear()
            self.reset()
            self.state = "running"
            self.started_at = time.time()
        self._thread = threading.Thread(target=self._run_flow, daemon=True)
        self._thread.start()

    def start_manual(self) -> None:
        """「我已放入指定位置」：停下项目内的下载，改用用户放到指定目录的那份。

        项目内的下载在后台线程里跑，不能直接把它按死 —— 先置取消标志，等它自己收工
        （它走完会把状态置成 idle），再把手工文件装上。等待放在后台线程里做，
        接口立刻返回，面板继续轮询看进度。
        """
        with self._lock:
            if self.state == "running" and self.mode == "manual":
                return                                 # 已经在装手工文件了
            worker = self._thread if self.state == "running" else None
            self.pending_manual = True
        if worker is None:
            self._launch_manual()
            return
        self._cancel.set()
        abort_download()                       # 立刻掐断连接，别等下一块数据
        _drop_partial()                        # 半截文件也不留给下次
        self.add_log("已停止项目内的下载，改用你放进指定位置的文件…")
        threading.Thread(target=self._take_over, args=(worker,), daemon=True).start()

    def _take_over(self, worker: threading.Thread) -> None:
        """等旧的下载线程收工，再接手装手工文件。"""
        try:
            worker.join(timeout=_MANUAL_TAKEOVER_WAIT)
        except RuntimeError:
            pass
        if worker.is_alive():
            self._set(pending_manual=False, state="error", error="update_failed",
                      error_detail="项目内的下载没能停下，请稍后再点一次「我已放入指定位置」")
            self.add_log("项目内的下载还没停稳，请稍后再试")
            return
        self._launch_manual()

    def _launch_manual(self) -> None:
        """真正起一个装手工文件的流程（此时旧的下载线程已经收工）。"""
        _recover_interrupted_update()
        # 先问一次「是不是在挂载」，再进自己的锁：两把锁别套在一起
        busy = JOB.snapshot()["running"]
        with self._lock:
            # reset 与「开始运行」放在同一个锁里：中间不留 idle 的空档，
            # 否则面板可能把那一瞬当成「用户取消了」。
            self.reset()
            if busy:
                self.state = "error"
                self.error = "busy"
                self.error_detail = "正在挂载到公网，等它结束再装指定位置的文件"
                return
            self._cancel.clear()
            self.mode = "manual"
            self.state = "running"
            self.pending_manual = False
            self.started_at = time.time()
        self._thread = threading.Thread(target=self._run_manual_flow, daemon=True)
        self._thread.start()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "state": self.state,
                "step": self.step,
                "steps": dict(self.steps),
                "error": self.error,
                "error_detail": self.error_detail,
                "download": dict(self.download) if self.download else None,
                "from_version": self.from_version,
                "latest": self.latest,
                "to_version": self.to_version,
                "was_running": self.was_running,
                "restarted": self.restarted,
                "unchanged": self.unchanged,
                "warning": self.warning,
                "cancelled": self._cancel.is_set(),
                "mode": self.mode,
                "pending_manual": self.pending_manual,
                "log": list(self.log),
                "running": self.state == "running",
            }

    # —— 真正的流程 ——

    def _run_flow(self) -> None:
        target = _local_target()
        staging = _staging_path()
        state = {"backup": "", "stopped": False, "installed": False}
        try:
            self.from_version = version_of(binary_path())
            self.was_running = tunnel_running()
            self.add_log(f"开始更新 cloudflared（当前 {self.from_version or '未知'}，"
                         f"隧道{'运行中' if self.was_running else '未运行'}）")
            _append_tunnel_log("INF [panel]",
                               f"开始更新 cloudflared（当前 {self.from_version or '未知'}）")

            # 先问一句最新版是多少：已经是最新就停在这儿，不下那 50MB、也不停隧道
            self._check_latest()
            if self.unchanged:
                self._finish_unchanged(staging)
                return
            if self.cancelled():
                raise TunnelError("cancelled")

            self._download(staging)
            # 保险：万一检查时线上又发了新版本、或者续传到了旧文件，下载完再核对一次
            self._check_downloaded()
            if self.unchanged:
                self._finish_unchanged(staging)
                return

            final_version = self._install(staging, target, state)
            self._set(state="done", step="", download=None)
            self.add_log(f"更新完成：{self.from_version or '未知'} → {final_version}")
            _append_tunnel_log("INF [panel]",
                               f"cloudflared 已更新：{self.from_version or '未知'} → {final_version}")
        except Exception as exc:
            self._handle_failure(exc, target, state)

    def _handle_failure(self, exc: Exception, target: str, state: dict) -> None:
        """两个流程共用的收尾：取消只是回到闲置，其余按情况回滚。"""
        if isinstance(exc, TunnelError) and exc.code == "cancelled":
            self.add_log("已取消")
            self._set(state="idle", step="", download=None)
            return
        if not isinstance(exc, TunnelError):
            exc = TunnelError("unknown", str(exc))
        self._fail(exc, target, state["backup"], state["stopped"], state["installed"],
                   exc.code == "restart_failed")

    def _check_manual_source(self) -> str:
        """核对指定位置的那份文件；版本号和最新版对得上才返回它的绝对路径。

        不合规直接抛 TunnelError（错误码由面板翻成人话）：文件没放 / 跑不起来 /
        版本对不上三种。问不到最新版本号时认用户这份 —— 那种情况下谁也没法核对。
        """
        self.begin_step("check")
        source = manual_path()
        if not os.path.isfile(source):
            raise TunnelError("manual_missing", f"指定位置没有文件：{source}")
        version = version_of(source)
        if not version:
            raise TunnelError("manual_invalid",
                              f"指定位置的文件不是能运行的 cloudflared：{source}")
        self._set(to_version=version)
        latest = latest_version(refresh=True)
        self._set(latest=latest)
        if self.cancelled():
            raise TunnelError("cancelled")
        problem = _manual_version_problem(version, latest)
        if problem:
            raise TunnelError("manual_version", problem)
        if not latest:
            self.add_log("查不到最新版本号，跳过版本核对，直接用你放进来的文件")
        else:
            self.add_log(f"指定位置的文件是 {version}，和最新版一致")
        self.finish_step("check")
        return source

    def _stage_manual(self, source: str, staging: str) -> None:
        """把指定位置的文件复制成待替换的 staging，再核对一遍能不能跑。

        复制而不是直接搬走：替换失败时用户那份还在原地，不用重新下载。
        """
        self.begin_step("download")
        self.add_log("跳过项目内下载，直接使用你放进指定位置的文件")
        os.makedirs(os.path.dirname(staging), exist_ok=True)
        try:
            shutil.copyfile(source, staging)
        except OSError as exc:
            raise TunnelError("manual_invalid", f"读取指定位置的文件失败：{exc}") from exc
        if os.name != "nt":
            os.chmod(staging, 0o755)
        staged = version_of(staging)
        if not staged:
            try:
                os.remove(staging)
            except OSError:
                pass
            raise TunnelError("manual_invalid", "复制过去的文件无法运行，可能下载没完成")
        self._set(to_version=staged)
        self.finish_step("download")
        self.add_log(f"已取用指定位置的文件：{staged}")

    def _run_manual_flow(self) -> None:
        """装用户自己放进指定位置的那份 cloudflared（不走项目内下载）。"""
        target = _local_target()
        staging = _staging_path()
        state = {"backup": "", "stopped": False, "installed": False}
        skip_recovery = False
        source = manual_path()
        try:
            self.from_version = version_of(binary_path())
            self.was_running = tunnel_running()
            self.add_log(f"改用你放进指定位置的文件（当前 {self.from_version or '未知'}，"
                         f"隧道{'运行中' if self.was_running else '未运行'}）")
            _append_tunnel_log("INF [panel]",
                               f"改用指定位置的 cloudflared 安装（当前 {self.from_version or '未知'}）")
            self._stage_manual(self._check_manual_source(), staging)
            final_version = self._install(staging, target, state)
            self._set(state="done", step="", download=None)
            self.add_log(f"安装完成：{self.from_version or '未知'} → {final_version}")
            _append_tunnel_log("INF [panel]",
                               f"cloudflared 已用指定位置的文件安装：{final_version}")
        except Exception as exc:
            self._handle_failure(exc, target, state)

    def _install(self, staging: str, target: str, state: dict) -> str:
        """把 staging 换上、重启隧道、核对版本，返回装好后的版本号。

        回滚要用到的信息（备份到哪、隧道停过没、装上了没）记在 ``state`` 里，
        调用方出错时原样交给 ``_fail``。
        """
        self.begin_step("replace")
        if self.was_running:
            pid = read_pid()
            self.add_log("先停掉正在运行的隧道…")
            stop_tunnel()
            state["stopped"] = True
            self._wait_for_exit(pid)
        state["backup"] = self._swap_in(staging, target)
        state["installed"] = True
        invalidate_version_cache()
        self.add_log(f"已替换为 {self.to_version or '新版本'}")
        self.finish_step("replace")

        self.begin_step("restart")
        self._restart_and_verify(target, state["backup"])
        self.finish_step("restart")

        self.begin_step("verify")
        final_version = version_of(target)
        if not final_version:
            raise TunnelError("update_failed", "新版本安装后无法运行")
        self._set(to_version=final_version)
        invalidate_version_cache()
        self._cleanup_backup(state["backup"])
        self.finish_step("verify")
        return final_version

    def _download(self, staging: str) -> None:
        self.begin_step("download")
        try:
            if os.path.isfile(staging):
                os.remove(staging)
        except OSError:
            pass
        for attempt in range(2):
            part = download_binary(self.set_download, self.cancelled, promote=False)
            self._set(download=None)
            # **有摘要就先核对摘要，再执行它**：下面 version_of() 会把这个文件跑一遍拿
            # 版本号，顺序反了等于在确认它可信之前先运行了它。摘要对不上就直接失败，
            # 不重试（重试拿到的还是同一份不可信的文件）。
            # 拿不到摘要时 download_binary 已经改成只从官方地址下载，这里不再因此整体
            # 失败，只记一行日志。
            expected = cached_latest_digest()
            if expected and not _file_matches_digest(part, expected):
                _drop_partial(part)
                raise TunnelError(
                    "update_failed",
                    "下载的 cloudflared 和官方公布的校验值对不上，已放弃；请稍后再试",
                )
            if not expected:
                self.add_log("拿不到官方校验值（已只从官方地址下载），跳过摘要核对")
            try:
                os.replace(part, staging)
            except OSError as exc:
                raise TunnelError("update_failed", f"保存新程序失败：{exc}") from exc
            self.to_version = version_of(staging)
            if self.to_version:
                self.finish_step("download")
                self.add_log(f"下载完成并校验通过：{self.to_version}")
                return
            self.add_log("下载的文件无法运行，删掉重下一次…")
            try:
                os.remove(staging)
            except OSError:
                pass
            if attempt == 0:
                continue
            raise TunnelError("update_failed", "下载下来的 cloudflared 无法运行")
        raise TunnelError("update_failed", "下载下来的 cloudflared 无法运行")

    def _check_latest(self) -> None:
        """先问一句有没有新版本 —— 已经是最新就不下载（「先检查再决定」的那一步）。"""
        self.begin_step("check")
        latest = latest_version()
        self._set(latest=latest)
        if self.cancelled():
            raise TunnelError("cancelled")
        from_key = _version_key(self.from_version)
        latest_key = _version_key(latest)
        if from_key and latest_key and latest_key == from_key:
            self._mark_unchanged(latest, f"已经是最新版（{latest}），不用下载")
            return
        if from_key and latest_key and latest_key < from_key:
            self._mark_unchanged(
                latest, f"线上最新版 {latest} 比当前 {self.from_version} 还旧，不用更新")
            return
        if not latest:
            self.add_log("查不到最新版本（网络不通或 GitHub 没回话），直接下载后再核对")
        elif not from_key:
            self.add_log(f"认不出当前版本，线上最新版是 {latest}，直接下载后再核对")
        else:
            self.add_log(f"发现新版本：{self.from_version or '未知版本'} → {latest}，开始下载")
        self.finish_step("check")

    def _mark_unchanged(self, version: str, reason: str) -> None:
        """定下「不需要替换」：剩下的步骤都画成完成，别让面板停在半截。"""
        self.unchanged = True
        self._set(to_version=version)
        self.add_log(reason)
        for key in UPDATE_STEPS:
            self.finish_step(key)

    def _check_downloaded(self) -> None:
        """下载完再核对一次：续传可能拿到旧文件，同一版本也不用替换。"""
        from_key = _version_key(self.from_version)
        to_key = _version_key(self.to_version)
        if from_key and to_key:
            if to_key == from_key:
                self._mark_unchanged(
                    self.to_version,
                    f"下载到的版本与当前相同（{self.from_version}），不需要替换")
                return
            if to_key < from_key:
                try:
                    if os.path.isfile(_staging_path()):
                        os.remove(_staging_path())
                except OSError:
                    pass
                raise TunnelError(
                    "update_failed",
                    f"下载到的版本 {self.to_version} 比当前 {self.from_version} 还旧，"
                    "可能续传到了旧文件；请重试")
        self.add_log(f"准备从 {self.from_version or '未知版本'} 更新到 {self.to_version}")

    def _finish_unchanged(self, staging: str) -> None:
        try:
            if os.path.isfile(staging):
                os.remove(staging)
        except OSError:
            pass
        self._set(state="done", step="", download=None)
        self.add_log(f"已是最新版：{self.to_version}（没有停隧道）")
        _append_tunnel_log("INF [panel]",
                           f"cloudflared 已是最新版（{self.to_version}），没有改动")

    def _wait_for_exit(self, pid: int) -> None:
        """等进程真的退出；5 秒还没退就抛错（Windows 上文件被占着时回滚会失败）。"""
        if not pid:
            return
        deadline = time.time() + 5
        while pid_alive(pid) and time.time() < deadline:
            time.sleep(0.2)
        if pid_alive(pid):
            raise TunnelError("stop_failed", "新版本隧道进程 5 秒内没退出，无法回滚")

    def _replace_with_retry(self, source: str, destination: str, label: str) -> None:
        last = None
        for _ in range(10):
            try:
                os.replace(source, destination)
                return
            except OSError as exc:
                last = exc
                time.sleep(0.5)
        raise TunnelError(
            "update_failed",
            f"{label}失败（文件可能还被别的 cloudflared 进程占用）：{last}")

    def _swap_in(self, staging: str, target: str) -> str:
        backup = ""
        if os.path.isfile(target):
            backup = _backup_path()
            self._replace_with_retry(target, backup, "备份原程序")
        try:
            self._replace_with_retry(staging, target, "替换程序")
        except TunnelError:
            if backup and os.path.isfile(backup):
                try:
                    os.replace(backup, target)
                except OSError:
                    pass
            raise
        return backup

    def _restart_and_verify(self, target: str, backup: str) -> None:
        if not self.was_running:
            self.add_log("隧道原本没在运行，不重新启动；下次挂载会使用新版本")
            return
        if not _access.public_enabled():
            self.add_log("公网访问在更新期间被关闭，不重新启动隧道")
            return
        self.add_log("重新启动隧道，等它连上 Cloudflare…")
        ok = restart_tunnel(wait=True, log=self.add_log)
        if ok and not _access.public_enabled():
            self.add_log("公网访问在更新期间被关闭，停掉刚启动的隧道")
            stop_tunnel()
            self._set(restarted=False)
            return
        if ok:
            self._set(restarted=True)
            self.add_log("隧道已重新连上 Cloudflare")
            return
        if not _access.public_enabled():
            self.add_log("公网访问在更新期间被关闭，不再重新启动隧道")
            return
        if tunnel_state() != "stopped":
            pid = read_pid()
            self.add_log("先停掉没能连上的新版本隧道…")
            if not stop_tunnel():
                raise TunnelError("stop_failed", "新版本隧道没能停下，无法回滚，请手动处理")
            # 停成功了就不再死等：stop_tunnel 已经确认进程不在了。只有它说停了、进程却
            # 还活着（极少见）才需要额外等几秒 —— Windows 上文件被占着时回滚会失败。
            if pid_alive(pid):
                self._wait_for_exit(pid)
        self.add_log("新版本没能连上 Cloudflare，回滚到原版本…")
        try:
            _rollback_binary(target, backup)
        except TunnelError as exc:
            # 回滚本身失败：如实告诉用户备份在哪，别让他以为已经换回去了。
            raise TunnelError("rollback_failed", exc.detail) from exc
        old_ok = False
        if _access.public_enabled():
            old_ok = restart_tunnel(wait=True, log=self.add_log)
            self._set(restarted=old_ok)
        detail = "新版本没能连上 Cloudflare；已回滚到原版本"
        detail += "，旧版本隧道已重新连上" if old_ok else "，旧版本隧道也没能启动，请点「重新启动」再试一次"
        raise TunnelError("restart_failed", detail)

    def _cleanup_backup(self, backup: str) -> None:
        if not backup:
            return
        try:
            os.remove(backup)
        except OSError:
            pass

    def _fail(self, exc: TunnelError, target: str, backup: str,
              stopped: bool, installed: bool, skip_recovery: bool) -> None:
        self.fail_step(self.step)
        detail = exc.detail
        if not skip_recovery:
            if installed:
                if tunnel_running():
                    pid = read_pid()
                    self.add_log("先停掉新版本的隧道，再回滚文件…")
                    stop_tunnel()
                    self._wait_for_exit(pid)
                _rollback_binary(target, backup)
                self._set(restarted=False)
                self.add_log("已回滚到原来的 cloudflared")
            if stopped and not self.restarted and _access.public_enabled():
                self.add_log("尝试用原来的版本把隧道拉起来…")
                if restart_tunnel(wait=True, log=self.add_log):
                    self._set(restarted=True)
                    self.add_log("隧道已重新连上")
                else:
                    detail = (detail + "；隧道也没能重新启动，请点「重新启动」再试一次").strip("；")
        self.add_log(f"失败：{exc.code} {detail}".strip())
        _append_tunnel_log("INF [panel]",
                           f"更新 cloudflared 失败：{exc.code} {detail}".strip())
        self._set(state="error", error=exc.code, error_detail=detail, download=None)


#: 全局唯一的一次更新过程（和 JOB 互斥）
UPDATE_JOB = UpdateJob()


#: 全局唯一的一次挂载过程（同一时间只允许挂一个域名）
JOB = MountJob()


def _update_waiting() -> bool:
    """装着的这份是不是比线上最新版旧（没问过最新版时不下断言）。"""
    return _newer_version(cached_latest_version(), current_version())


def start_update() -> tuple[bool, str]:
    """开始更新 cloudflared；返回 (成功, 错误码)。"""
    if JOB.snapshot()["running"]:
        return False, "busy"
    if UPDATE_JOB.snapshot()["running"]:
        return True, ""
    _recover_interrupted_update()
    if not has_binary():
        return False, "binary_missing"
    _ensure_manual_dir()
    UPDATE_JOB.start()
    return True, ""


def install_manual() -> tuple[bool, str]:
    """「我已放入指定位置」：停下项目内的下载，装指定目录里的那份 cloudflared。

    和 start_update 的区别只有一处：**不要求本机已经有 cloudflared**（第一次就想用
    自己的下载工具下，也应该走得通）。返回 (成功, 错误码)。
    """
    if JOB.snapshot()["running"]:
        return False, "busy"
    _ensure_manual_dir()
    UPDATE_JOB.start_manual()
    return True, ""


def cancel_update() -> dict:
    """请求取消更新（只对下载阶段有效）并返回最新状态。

    先把取消标志立上，再掐断连接：正在阻塞的下载会立刻退出，没下完的 ``.part``
    一并删掉 —— 用户点的是「停止」，不留断点续传给下次。
    """
    UPDATE_JOB.cancel()
    abort_download()
    _drop_partial()
    return mount_status()


def mount_status() -> dict:
    """面板要的全部状态：当前设置 + 隧道进程 + 正在跑的挂载过程。

    ``has_password`` 是给面板用的：没有访问密码时它要红字警告并要用户二次确认
    （公网开着却不设密码 = 谁都能看）。
    """
    ready, reason = _access.public_ready()
    domain = _access.public_domain()
    return {
        "enabled": _access.public_enabled(),
        "domain": domain,
        "urls": _access.public_urls() if _access.public_enabled() else {},
        "tunnel": _access.public_tunnel_name(),
        "running": tunnel_running(),
        "ready": ready,
        "ready_reason": reason,
        "has_password": _access.password_hash() is not None,
        "elevated": is_elevated(),
        "binary": has_binary(),
        "cloudflared": {"version": current_version(),
                        "latest": cached_latest_version(),
                        "update_available": _update_waiting(),
                        "download": download_info()},
        "update": UPDATE_JOB.snapshot(),
        "job": JOB.snapshot(),
    }


def start_mount(domain: str) -> tuple[bool, dict]:
    """校验 + 开始挂载；不满足条件时返回 ``(False, 状态)``（原因在 job 里）。"""
    ready, reason = _access.public_ready()
    if not ready:
        JOB.fail(reason)
        return False, mount_status()
    if UPDATE_JOB.snapshot()["running"]:
        JOB.fail("updating")
        return False, mount_status()
    if JOB.snapshot()["running"]:
        # 已经在挂载了：直接返回现状，不起第二套流程。
        return False, mount_status()
    JOB.start(domain)
    return True, mount_status()


def disable_public() -> dict:
    """关掉公网访问：只停进程，域名和云端记录都留着。

    隧道没停下来时**不**把配置写成「已关闭」：否则面板显示已关、实际进程还在把你的
    8000 端口暴露在公网域名上。
    """
    if JOB.snapshot()["running"]:
        JOB.cancel()
    if stop_tunnel() or tunnel_state() == "stopped":
        _access.set_public_access(enabled=False)
    return mount_status()


def restart_tunnel(*, wait: bool = False, log=None) -> bool:
    """按保存下来的配置把隧道再拉起来（域名没换时不用重走整个挂载流程）。

    ``wait=True`` 时等日志里出现 ``Registered tunnel connection``（更新流程要确认
    新版本真的连上了）；``log`` 指定这些输出写到哪里（默认仍写挂载弹窗）。
    """
    name = _access.public_tunnel_name()
    domain = _access.public_domain()
    if not domain or not has_binary():
        return False
    # 本机 config.yml 里就有 UUID，别为了重启再问一次云端（更新后网络可能正忙）
    tunnel_uuid = configured_tunnel_uuid() or tunnel_id(name)
    if not tunnel_uuid:
        return False
    write_config(tunnel_uuid, domain)
    if tunnel_state() != "stopped" and not stop_tunnel():
        # 旧的停不掉就不能再起：两个进程会抢同一个配置，PID 文件只记最新那个，
        # 老的从此再也停不掉。
        raise TunnelError("stop_failed", "旧隧道没能停下，请稍后再试一次")
    offset = _log_offset()
    start_tunnel(name)
    if wait:
        return wait_connected(offset, timeout=CONNECT_TIMEOUT, log=log)
    return tunnel_running()


def restore_on_startup() -> bool:
    """服务启动时：配置里开着公网访问就把隧道拉回来。

    机器重启、面板点过「重启服务」之后，公网入口不该默默消失 —— 这里补上。没下载过
    cloudflared（或配置不完整）时什么都不做，绝不因此拦住服务启动。
    """
    _recover_interrupted_update()
    if not _access.public_enabled() or tunnel_running():
        return False
    try:
        return restart_tunnel()
    except (TunnelError, OSError):
        return False
