"""Download and decrypt Douyin IM attachments (images, emoji, voice, CENC keys).

Chat-media URLs are independent of merge-share JSON. Images/emoji/voice use the
payload's own origin URL + AES-GCM skey (or a plain CDN URL). Self-recorded
videos need a logged-in batch_play_info lookup — see video_downloader.

下载统一走 :func:`fetch_with_retries`：抖音的图片 CDN 在密集下载时偶尔直接掐断连接
（``WinError 10054``），以前一次失败就丢一张图，还会被面板当成「采集报错」弹框、暂停
整轮采集；现在瞬时断线会先重试，重试仍失败也不会打断采集（见
``extractor/web_scraper.py`` 的失败汇总）。
"""
import json
import logging
import os
import re
import time
import urllib.error

from common import net_retry
from common.paths import EMOJI_DIR, IMAGES_DIR, MEDIA_DIR, VIDEOS_DIR, VOICE_DIR
from common.tls import client_context
from common.i18n import log_text

media_log = logging.getLogger("app.media")

#: 一次下载最多试几次、两次之间等多久（0.5 秒、1 秒、1.5 秒）。
#: 只在瞬时错误上重试，判断见 common/net_retry.py（视频和实况图用的是同一套）。
DOWNLOAD_ATTEMPTS = 4
_RETRY_WAIT = 0.5

#: Windows 下「连接被掐断」的错误码：10053 本机中止，10054 远端重置
#: （日志里那句「远程主机强迫关闭了一个现有的连接」就是后者）。
_TRANSIENT_WINERRORS = (10053, 10054)


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


_HEIF_BRANDS = {b"heic", b"heix", b"mif1", b"msf1", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs"}
_MP4_BRANDS = {b"mp42", b"mp41", b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"avc1", b"M4V ", b"qt  "}
_EMOJI_TYPES = {"500", "501", "507", "508", "510", "514", "516", "519"}
_IMAGE_TYPES = {"2702", "2703", "2704"}
_MEDIA_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".mpeg", ".m4a")
DIRECT_FETCH_BUDGET = 40

# 表情里 519 是「小火人」（monster emoji，display_name 写着「笑死」「续火花」），
# 载荷形状和别的表情一样：url.url_list[0] 就是那张动图，直接存就行。


def _detect_media_format(data):
    """Return (kind, ext) from magic bytes. kind is image, video, or heif."""
    if data[:3] == b"\xff\xd8\xff":
        return ("image", ".jpg")
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ("image", ".png")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ("image", ".webp")
    if data[:3] == b"GIF":
        return ("image", ".gif")
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in _HEIF_BRANDS:
            return ("heif", ".heic")
        if brand in _MP4_BRANDS:
            return ("video", ".mp4")
        return ("video", ".mp4")
    return ("image", ".jpg")


def _heic_to_jpeg(heic_bytes):
    import io
    from PIL import Image
    import pillow_heif

    pillow_heif.register_heif_opener()
    im = Image.open(io.BytesIO(heic_bytes))
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    out = io.BytesIO()
    im.save(out, "JPEG", quality=90)
    return out.getvalue()


def _fetch(url, timeout=20):
    import urllib.request
    # 同一个域名稍微错开一点：请求砸得太密正是被 CDN 掐断的主要原因。
    net_retry.throttle(url)
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://www.douyin.com/",
    })
    with urllib.request.urlopen(req, timeout=timeout, context=client_context()) as resp:
        return resp.read()


def _unwrap_urlerror(exc):
    """urllib 常把底层网络异常包在 ``URLError.reason`` 里，剥开再判断。"""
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


def is_transient_download_error(exc) -> bool:
    """这次失败是不是「隔一会儿再试就好」——具体判断在 common/net_retry.py。

    以前只认 ConnectionResetError 和 WinError 10053/10054，漏掉了几种最常见的：
    读到一半断开（IncompleteRead，大图和视频最容易碰到）、服务端没回响应就关连接
    （RemoteDisconnected 有时被包在 URLError 里）、还有 CDN 限流回的 429 / 503。
    这些以前都被当成永久失败，于是同一条消息会出现「这次没下到、下次再点就成功」。
    现在统一走 net_retry.is_transient，图片 / 表情 / 视频 / 实况图口径一致。

    仍然只试一次的：403/404（链接过期、没权限）、DNS 解析失败、读完等超时。
    面板把「失败」当天采集错误弹框，所以这个判断也用来区分能不能安静跳过。
    """
    return net_retry.is_transient(exc)


def fetch_with_retries(url, timeout=20):
    """下载一个地址；瞬时错误按 0.5 / 1.0 / 1.5 秒退避重试（最多 DOWNLOAD_ATTEMPTS 次）。"""
    for attempt in range(DOWNLOAD_ATTEMPTS):
        try:
            return _fetch(url, timeout)
        except Exception as exc:
            if attempt == DOWNLOAD_ATTEMPTS - 1 or not net_retry.is_transient(exc):
                raise
            time.sleep(_RETRY_WAIT * (attempt + 1))
    raise RuntimeError("下载失败")  # pragma: no cover - 循环里已抛出


def _server_image_name(url):
    """链接里那截文件名，当存档名用（用户 2026-10-11 要求）。

    抖音给的地址尾巴就是它在服务端的名字，例如
    ``.../images/food/hotstick_card.png`` → ``hotstick_card.png``；
    ``.../obj/tos-cn-o-0812/owxAKAFKAmAQCAwqEANFE2TCICKfjArQegDGyd`` →
    ``owxAKAFKAmAQCAwqEANFE2TCICKfjArQegDGyd``。名字里可能带 ``~tplv-x-get:large.image``
    这种图片处理后缀，砍掉它才是真名字。

    只接受 ``字母数字._-`` 组成、且不含 ``..`` 的名字（要拼进本地路径）；给不出这样的
    名字时返回空串，调用方退回原来的哈希命名。
    """
    import re
    from urllib.parse import unquote, urlparse

    if not isinstance(url, str) or not url:
        return ""
    base = unquote(urlparse(url).path.rsplit("/", 1)[-1]).strip()
    if not base:
        return ""
    # 砍掉图片处理后缀（上传的图都是 `xxx~tplv-xxx:yyy.image` 这种形状）
    if "~" in base:
        base = base.split("~", 1)[0]
    if not base or base in (".", "..") or ".." in base:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9._-]+", base):
        return ""
    return base


def _has_image_ext(name):
    """名字末尾本来就是图片扩展名时不要再拼一次。"""
    return os.path.splitext(name)[1].lower() in (
        ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".mp4")


#: 各扩展名对应的文件头（魔数）。用来判断「这个文件是不是真的写完了」：
#: 写盘中途被打断留下的半截文件大小不为 0，只看大小的话会被永远当成「已下载」。
_MAGIC = {
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".png": (b"\x89PNG",),
    ".gif": (b"GIF8",),
    ".webp": (b"RIFF",),
    ".bmp": (b"BM",),
    ".heic": (b"ftyp",),
    ".mp4": (b"ftyp",),
}
#: 认不出文件头的类型（没有登记魔数的扩展名）至少要有这么多字节才算写完了
_MIN_MEDIA_BYTES = 100
#: 上面那些文件头合在一起：判断「这份文件写完没有」时**不按扩展名查**，
#: 只要内容像其中任何一种媒体就算数（扩展名是猜的，经常和内容对不上）。
_ALL_MAGICS = tuple({magic for magics in _MAGIC.values() for magic in magics})


def _looks_complete(path: str) -> bool:
    """文件存在、而且内容像一份写完了的媒体文件，才算「已经下载好」。

    只看「文件在不在、大小是不是大于 0」是不够的：写盘中途被打断会留下一个半截文件，
    那种文件照样「存在且非空」，于是被永远当成已下载，用户看到的是一张永远显示不出来的图。

    判定**只认内容、不认扩展名**。存档名里的扩展名是从链接尾巴猜出来的（链接里没有扩展名
    时一律写成 .png），而抖音给的表情 / 图片其实是 webp，于是 xxx.png 里躺着 webp 数据。
    以前按「扩展名对应的文件头」核对，这种文件每次都被判成「没下好」，于是每点一次
    「下载转发聊天记录历史资源」都把同一批图重新下一遍、重新写一遍，面板上永远报同一个
    「本次新存 243 个」（用户 2026-12-13 反馈）。
    """
    try:
        if not os.path.isfile(path) or os.path.getsize(path) <= 0:
            return False
        with open(path, "rb") as handle:
            head = handle.read(12)
        # 多数格式的魔数在文件开头；mp4 / heic 的 "ftyp" 前面还有 4 字节长度，所以从
        # 第 5 个字节起也认一次（不然真正的视频文件永远被当成「没下好」）。
        if any(
            head.startswith(magic) or head[4:].startswith(magic)
            for magic in _ALL_MAGICS
        ):
            return True
        # 文件头一个都对不上（没见过的格式）：按字节数兜底，别让它每轮都被重下一遍。
        # 真正的空文件、写盘被打断留下的几字节碎片仍然会被认成「没下好」。
        return os.path.getsize(path) >= _MIN_MEDIA_BYTES
    except OSError:
        return False


def _atomic_write(path: str, data: bytes) -> None:
    """先写临时文件再改名：中途被打断时正式文件名下不会留下半截文件。"""
    part = path + ".part"
    try:
        with open(part, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(part, path)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise


def _note_created(created, rel) -> None:
    """记下「这次真的写了一个新文件」（本来就是它的、直接跳过时不记）。

    面板要能分清「本次新存」和「以前就存好了」。以前两者混成一个数，于是每点一次
    「下载转发聊天记录历史资源」都报同一个「存下资源 435 个」（用户 2026-12-13 反馈）。
    """
    if created is not None and rel:
        created.append(rel)


def _bump(report, key, count: int = 1) -> None:
    """给调用方的统计字典加个数（没传就什么都不做）。"""
    if report is None or not count:
        return
    try:
        report[key] = int(report.get(key, 0)) + int(count)
    except (TypeError, ValueError):
        pass


def _note_result(report, created, rel) -> None:
    """把一次下载的结果记进统计：真写下来的算 new，本地本来就有的算 exists。"""
    if report is None or not rel:
        return
    _bump(report, "new" if created else "exists")


def _existing_media(directory, prefix, names, exts=(".jpg", ".png", ".webp", ".gif", ".mp4")):
    """目录里已经躺着这几个名字时，返回它的相对路径。

    名字可能是「不带扩展名的主名」（owxAKAF...），也可能是链接尾巴上本来就带扩展名的
    完整文件名（hotstick_card.png）：后者先按原样找，别拼成 hotstick_card.png.jpg。
    """
    for name in names:
        if not name:
            continue
        candidates = [name] if _has_image_ext(name) else []
        candidates.extend(f"{name}{ext}" for ext in exts)
        for candidate in candidates:
            if _looks_complete(os.path.join(directory, candidate)):
                return f"{prefix}/{candidate}"
    return None


def _save_emoji(url, emoji_dir, *, created=None):
    import hashlib
    from urllib.parse import urlparse

    path = urlparse(url).path
    url_ext = os.path.splitext(path)[1].lower()
    if url_ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        url_ext = ".png"
    # 优先用链接里那截名字（owxAKAF...）；给不出才退回路径哈希（老行为）。
    named = _server_image_name(url)
    base = named or hashlib.md5(path.encode("utf-8")).hexdigest()[:16]
    # 名字里带扩展名时先摘掉：扩展名是猜的，同一个表情可能存成 .png 也可能存成 .webp，
    # 两种都算「已经有了」（以前只认算出来的那一个名字，于是每轮都重下一遍）。
    stem = os.path.splitext(base)[0] if _has_image_ext(base) else base
    existing = _existing_media(
        emoji_dir, "emoji", (stem, base), _MEDIA_EXTS + (".bmp", ".heic"),
    )
    if existing:
        return existing
    data = fetch_with_retries(url)
    if len(data) < 100:
        return None
    os.makedirs(emoji_dir, exist_ok=True)
    # 扩展名按真正的文件头定（抖音的表情大半是 webp，链接尾巴却常常没有扩展名）。
    _kind, ext = _detect_media_format(data)
    if ext == ".heic":
        ext = url_ext
    filename = f"{stem}{ext}"
    target = os.path.join(emoji_dir, filename)
    rel = f"emoji/{filename}"
    # 残缺文件（上次写盘被打断）在这里会被 _looks_complete 认出来并重新写一遍。
    if _looks_complete(target):
        return rel
    _atomic_write(target, data)
    _note_created(created, rel)
    return rel


def _save_image(origin_url, skey_hex, server_id, img_dir, video_dir=None,
                *, created=None):
    """Download AES-GCM ciphertext and store the decrypted image or mp4.

    存档名优先用链接里那截名字（见 :func:`_server_image_name`），给不出才退回消息号；
    视频仍按消息号存（阅读端靠这个约定把实况图的封面和小视频配起来）。
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if video_dir is None:
        video_dir = os.path.join(os.path.dirname(img_dir), "videos")
    os.makedirs(img_dir, exist_ok=True)
    os.makedirs(video_dir, exist_ok=True)

    named = _server_image_name(origin_url)
    names = (named, server_id)
    # 预检只认「按消息号存的那份」：链接里的名字可能和别的图撞车，那种情况必须下载下来
    # 比对内容再决定复用还是加后缀（见下面「重名不覆盖」），不能只看文件名在不在。
    existing = _existing_media(img_dir, "images", (server_id,))
    if existing:
        return existing
    # 解密出来可能是 mp4，落在 video_dir、同样按消息号命名 —— 以前只查 img_dir，
    # 于是已经存在的 videos/<id>.mp4 每次都会被重新下载 + 解密一遍。
    existing = _existing_media(video_dir, "videos", (server_id,))
    if existing:
        return existing

    cipher = fetch_with_retries(origin_url)
    if len(cipher) < 28:
        return None
    key = bytes.fromhex(skey_hex)
    iv = cipher[:12]
    body = cipher[12:]
    plain = AESGCM(key).decrypt(iv, body, None)
    kind, ext = _detect_media_format(plain)
    if kind == "heif":
        plain = _heic_to_jpeg(plain)
        kind, ext = "image", ".jpg"
    target_dir = video_dir if kind == "video" else img_dir
    prefix = "videos" if kind == "video" else "images"
    # 视频文件名保持「消息号」（见 docstring），只有图片用链接里的名字。
    # 扩展名一律按解密出来的文件头定：链接尾巴上那个（hotstick_card.png）可能是错的，
    # 照抄的话文件名和内容就对不上（.png 里躺着 webp），以后判断「下过没有」会翻车。
    if kind == "video":
        filename = f"{server_id}{ext}"
    else:
        stem = os.path.splitext(named)[0] if (named and _has_image_ext(named)) else named
        filename = f"{stem or server_id}{ext}"
    target = os.path.join(target_dir, filename)
    # 重名不覆盖：同名的另一张图（罕见）加一小截链接哈希区分开。
    if _looks_complete(target):
        with open(target, "rb") as handle:
            if handle.read() == plain:
                return f"{prefix}/{filename}"
        stem, dot, suffix = filename.rpartition(".")
        import hashlib
        digest = hashlib.md5(origin_url.encode("utf-8")).hexdigest()[:6]
        filename = f"{stem}-{digest}{dot}{suffix}" if dot else f"{filename}-{digest}"
        target = os.path.join(target_dir, filename)
        if _looks_complete(target):
            return f"{prefix}/{filename}"
    # 先写临时文件再改名：中途被打断不会在正式文件名下留下半截文件（那种文件会被
    # 下一轮当成「已下载」跳过，用户看到的是一张永远显示不出来的图）。
    _atomic_write(target, plain)
    _note_created(created, f"{prefix}/{filename}")
    return f"{prefix}/{filename}"


def media_file_id(server_id):
    sid = str(server_id or "").removeprefix("srv_")
    if "/" in sid:
        sid = sid.rsplit("/", 1)[-1].removeprefix("srv_")
    if not re.fullmatch(r"[1-9][0-9]*", sid):
        return None
    return sid


def find_local_media(server_id, url=None):
    """Return a relative media path if a previously decrypted file exists.

    图片现在按链接里那截名字存（见 :func:`_server_image_name`），所以调用方把原链接
    一起传进来时也按那个名字找一遍；老数据（按消息号存）照旧能找得到。
    """
    sid = media_file_id(server_id)
    named = _server_image_name(url)
    if not sid and not named:
        return None
    names = tuple(n for n in (named, sid, f"srv_{sid}" if sid else "") if n)
    # 判定口径和图片 / 表情 / 视频那边一致（见 _looks_complete）：写盘中途被打断留下的
    # 半截文件不算「已下载」，否则它会被永远当成已下好，用户看到的是一张显示不出来的图。
    folders = (
        (IMAGES_DIR, "images"),
        (VIDEOS_DIR, "videos"),
        (EMOJI_DIR, "emoji"),
        (VOICE_DIR, "voice"),
    )
    for folder, prefix in folders:
        if not os.path.isdir(folder):
            continue
        for name in names:
            # 只按「主名 + 扩展名」找。链接尾巴本来就带扩展名的那种（same.jpg）不在这里
            # 认，因为两条不同的图可能叫同一个名字：那种要下载下来比内容（见 _save_image
            # 的「重名不覆盖」），不能只看文件名在不在。
            for ext in _MEDIA_EXTS:
                path = os.path.join(folder, f"{name}{ext}")
                if _looks_complete(path):
                    return f"{prefix}/{name}{ext}"
    return None


def body_content(body):
    return _object(body.get("content") if isinstance(body, dict) else {})


def _first_url(value):
    if isinstance(value, str) and value.startswith("http"):
        return value
    if isinstance(value, dict):
        urls = value.get("url_list") or value.get("origin_url_list") or []
        if urls and isinstance(urls[0], str):
            return urls[0]
        url = value.get("url") or value.get("uri")
        if isinstance(url, str) and url.startswith("http"):
            return url
    if isinstance(value, list) and value and isinstance(value[0], str):
        return value[0]
    return None


def cenc_video(cj):
    video = cj.get("video") if isinstance(cj, dict) else None
    if not isinstance(video, dict):
        return None
    tkey, skey = video.get("tkey"), video.get("skey")
    if tkey and skey:
        return {"tkey": tkey, "skey": skey}
    return None


def live_photo_cenc(cj):
    """实况图（aweType=2704）里那段小视频的加密密钥。

    实况图 = 一张静态封面 + 一段两三秒的小视频：封面在 ``resource_url``（还是
    按图片那套 AES-GCM 解密），小视频在 ``live_photo_video`` 里，字段形状和普通
    聊天视频的 ``video`` 一模一样（tkey/skey/vid）。所以下载与解密直接复用视频那套
    流程（见 ``extractor/video_downloader.py``），这里只负责把密钥挑出来。
    """
    video = cj.get("live_photo_video") if isinstance(cj, dict) else None
    if not isinstance(video, dict):
        return None
    tkey, skey = video.get("tkey"), video.get("skey")
    if tkey and skey:
        return {"tkey": tkey, "skey": skey}
    return None


def _is_voice_payload(cj, resource):
    if cj.get("voice_wave") or resource.get("is_voice"):
        return True
    if cenc_video(cj) or str(cj.get("aweType", "")) in _IMAGE_TYPES:
        return False
    return bool(cj.get("tkey") and not cenc_video(cj))


def download_direct_media(cj, server_id, *, report=None):
    """Fetch attachments that do not need the story play-info API.

    Encrypted origin URLs (images / in-chat mp4) are decrypted with resource_url.skey.
    Emoji and voice use plaintext CDN URLs. Returns a relative path or None.

    report：给一个 dict 就顺手记账 —— "new" 是这次真正写下来的文件数，"exists" 是
    本地本来就有、这次没下载的数量。面板靠这两个数分开说「本次新存」和「以前就存好了」，
    否则每点一次都报同一个数。
    """
    resource = cj.get("resource_url") if isinstance(cj.get("resource_url"), dict) else {}
    origin = _first_url(resource.get("origin_url_list"))
    # 表情走 url，图片走 resource_url.origin_url_list；本地已有的话按链接里那截名字找。
    hint = _first_url(cj.get("url")) or origin
    existing = find_local_media(server_id, hint)
    if existing:
        _bump(report, "exists")
        return existing
    sid = media_file_id(server_id)
    if not sid or not isinstance(cj, dict):
        return None
    awe = str(cj.get("aweType", ""))
    # 只有「这次真的写盘」才会往这里塞东西，用来分清 new / exists。
    created: list = []
    try:
        if awe in _EMOJI_TYPES:
            url = _first_url(cj.get("url"))
            path = _save_emoji(url, EMOJI_DIR, created=created) if url else None
            if path:
                media_log.info(log_text("表情 %s → %s"), sid, path)
            _note_result(report, created, path)
            return path
        skey = resource.get("skey")
        if awe in _IMAGE_TYPES and skey and origin:
            path = _save_image(origin, skey, sid, IMAGES_DIR, VIDEOS_DIR,
                               created=created)
            if path:
                media_log.info(log_text("解密媒体 %s → %s"), sid, path)
            else:
                media_log.warning(log_text("解密媒体失败 %s（密文过短或无法识别）"), sid)
            _note_result(report, created, path)
            return path
        if _is_voice_payload(cj, resource):
            voice_url = _first_url(resource)
            if not voice_url:
                return None
            os.makedirs(VOICE_DIR, exist_ok=True)
            target = os.path.join(VOICE_DIR, f"{sid}.mpeg")
            rel = f"voice/{sid}.mpeg"
            if _looks_complete(target):
                _bump(report, "exists")
                return rel
            data = fetch_with_retries(voice_url)
            if len(data) <= 100:
                media_log.warning(log_text("语音下载为空 %s"), sid)
                return None
            with open(target, "wb") as f:
                f.write(data)
            media_log.info(log_text("语音 %s → %s"), sid, rel)
            _bump(report, "new")
            return rel
    except Exception as exc:
        media_log.warning(log_text("补拉媒体失败 %s: %s"), sid, type(exc).__name__)
        return None
    return None


def iter_message_bodies(raw):
    raw = _object(raw)
    content = _object(raw.get("content_json"))
    bodies = raw.get("forwarded_bodies")
    if not isinstance(bodies, list):
        bodies = content.get("inline_content")
    if not isinstance(bodies, list):
        return
    for body in bodies:
        if isinstance(body, dict):
            yield body


def _body_children(body):
    """一条消息正文里再嵌的合并转发正文（body.forwarded_bodies 或 content.inline_content）。"""
    content = body_content(body)
    children = body.get("forwarded_bodies")
    if not isinstance(children, list):
        children = content.get("inline_content")
    if not isinstance(children, list):
        return []
    return [child for child in children if isinstance(child, dict)]


def _iter_forward_bodies(bodies, depth=0):
    """遍历正文及其里面所有层级的合并转发正文。"""
    if depth > 32:
        return
    for body in bodies or []:
        if not isinstance(body, dict):
            continue
        yield body
        yield from _iter_forward_bodies(_body_children(body), depth + 1)


def collect_cenc_jobs(raw=None, bodies=None):
    jobs = []
    seen = set()
    source = _iter_forward_bodies(
        bodies if bodies is not None else list(iter_message_bodies(raw))
    )
    for body in source:
        sid = media_file_id(body.get("server_message_id"))
        cj = body_content(body)
        video = cenc_video(cj)
        if not sid or not video or sid in seen:
            continue
        local = find_local_media(sid)
        if local and str(local).lower().endswith(".mp4"):
            continue
        seen.add(sid)
        jobs.append({"file_id": sid, "tkey": video["tkey"], "skey": video["skey"],
                     "msg_id": f"srv_{sid}"})
    return jobs


def find_live_photo_video(cj, server_id):
    """实况图那段小视频如果在本地，返回它的相对路径（``videos/<消息id>.mp4``）。

    实况图的小视频和普通视频一样放在 ``data/media/videos/``，文件名就是消息 id ——
    跟图片、语音同一套约定。合并转发里的内嵌消息没有自己的数据库行（``live_video_path``
    那列写不上），阅读端只能靠这个约定把「静态封面 + 会动的那段」配起来。
    """
    if not live_photo_cenc(cj):
        return None
    sid = media_file_id(server_id)
    if not sid:
        return None
    for name in (sid, f"srv_{sid}"):
        path = os.path.join(VIDEOS_DIR, f"{name}.mp4")
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return f"videos/{name}.mp4"
    return None


def collect_live_photo_jobs(raw=None, bodies=None):
    """实况图小视频的下载任务，供合并转发（或用整包载荷）批量入队。

    跟 :func:`collect_cenc_jobs` 只有两点不同：密钥取 ``live_photo_video``，
    以及**已经躺在本地的不再入队** —— 实况图的静态封面也在 ``images/``，所以不能像
    普通视频那样用 :func:`find_local_media` 判断（它先看图片，永远看不到 mp4）。
    """
    jobs = []
    seen = set()
    source = _iter_forward_bodies(
        bodies if bodies is not None else list(iter_message_bodies(raw))
    )
    for body in source:
        sid = media_file_id(body.get("server_message_id"))
        cj = body_content(body)
        video = live_photo_cenc(cj)
        if not sid or not video or sid in seen:
            continue
        if find_live_photo_video(cj, sid):
            continue
        seen.add(sid)
        jobs.append({"file_id": sid, "kind": "live", "tkey": video["tkey"],
                     "skey": video["skey"], "msg_id": f"srv_{sid}"})
    return jobs


def materialize_bodies(bodies, *, fetch=True, budget=None, stats=None):
    """Decrypt direct attachments for merged-record bodies. CENC videos are skipped.

    stats：给一个 dict 就记 "new"（这次真写下来的）和 "exists"（本地本来就有的）
    两个数，调用方据此分开报「本次新存」和「以前就存好了」。
    """
    budget = budget if budget is not None else [DIRECT_FETCH_BUDGET]
    paths = {}
    for body in _iter_forward_bodies(bodies or []):
        if budget[0] <= 0:
            break
        sid = media_file_id((body or {}).get("server_message_id"))
        if not sid:
            continue
        path = find_local_media(sid)
        if path:
            _bump(stats, "exists")
        elif fetch:
            budget[0] -= 1
            path = download_direct_media(body_content(body), sid, report=stats)
        if path:
            paths[sid] = path
    return paths


def _body_cover_url(cj):
    """分享卡 / 视频卡自带的封面地址（带签名的临时链接）。"""
    cover = cj.get("cover_url") if isinstance(cj, dict) else None
    if isinstance(cover, dict):
        urls = cover.get("url_list") or []
        if urls and isinstance(urls[0], str):
            return urls[0]
    if isinstance(cover, str):
        return cover or None
    return None


def _save_body_card_assets(bodies, *, stats=None):
    """转发正文里卡片自带的图：分享卡封面、群邀请卡群头像、豆包卡封面等。

    返回 {"new", "exists", "failed"}：new 是这次真写下来的张数，exists 是本地早就
    有的张数（以前两者一起算成「存下」，于是每轮都报同一个数）。传了 stats 就把这
    两个数累加进去。
    """
    from common.card_icons import card_icon_urls, save_card_icon

    result = {"new": 0, "exists": 0, "failed": 0}
    for body in _iter_forward_bodies(bodies or []):
        cj = body_content(body)
        if not isinstance(cj, dict):
            continue
        try:
            targets = list(card_icon_urls(cj) or [])
        except Exception:
            targets = []
        url = _body_cover_url(cj)
        if url and url not in targets:
            targets.append(url)
        for target_url in targets:
            created: list = []
            try:
                rel = save_card_icon(target_url, created=created)
            except Exception:
                rel = None
            if not rel:
                result["failed"] += 1
            elif created:
                result["new"] += 1
            else:
                result["exists"] += 1
    _bump(stats, "new", result["new"])
    _bump(stats, "exists", result["exists"])
    return result


def materialize_forward_card(raw, *, fetch=True, budget=None):
    """下载一条合并转发卡片里内嵌消息的资源（不碰视频）。

    覆盖：原图、表情包、实况图封面（直传附件），以及分享卡封面 / 卡片自带的图。
    原视频和实况图的小视频要先在登录态里换签名地址，归视频那条线的转发任务处理
    （见 video_downloader.pending_cenc_jobs 的 forwarded_only）。

    返回 {"bodies", "new", "existing", "failed", "saved", "covers"}：new 是**这次
    真正新存下来**的素材数（附件 + 卡片图），existing 是本地早就有的数量，saved 与
    new 同值（老调用方的名字，保留）。面板只报 new，所以再点一次不会又冒出同一串
    数字（用户 2026-12-13 反馈）。
    """
    bodies = list(iter_message_bodies(raw) or [])
    if not bodies:
        return {"bodies": 0, "new": 0, "existing": 0, "failed": 0,
                "saved": 0, "covers": 0}
    all_bodies = list(_iter_forward_bodies(bodies))
    stats = {"new": 0, "exists": 0}
    materialize_bodies(bodies, fetch=fetch, budget=budget, stats=stats)
    if fetch:
        covers = _save_body_card_assets(bodies, stats=stats)
    else:
        covers = {"new": 0, "exists": 0, "failed": 0}
    return {
        "bodies": len(all_bodies),
        "new": stats["new"],
        "existing": stats["exists"],
        "failed": covers["failed"],
        "saved": stats["new"],
        "covers": covers["new"],
    }


def ensure_row_media(row, conn=None, *, fetch=True, budget=None):
    """Attach a local file to a message row; optionally persist it on srv_* rows."""
    if not row:
        return row
    current = row.get("media_local_path")
    if current:
        abs_path = os.path.join(MEDIA_DIR, current) if not os.path.isabs(str(current)) else current
        # 和别处同一套判定：半截文件不算「已下载」，否则它会一直挡住重新下载。
        if _looks_complete(abs_path):
            return row
    sid = media_file_id(row.get("msg_id") or row.get("server_message_id"))
    cj = _object(_object(row.get("raw_data")).get("content_json")) or _object(row.get("content"))
    path = find_local_media(sid)
    if not path and fetch and (budget is None or budget[0] > 0):
        if budget is not None:
            budget[0] -= 1
        path = download_direct_media(cj, sid)
    if path:
        row["media_local_path"] = path
        msg_id = str(row.get("msg_id") or "")
        if conn is not None and msg_id.startswith("srv_") and "/" not in msg_id:
            conn.execute(
                "UPDATE messages SET media_local_path=? WHERE msg_id=? "
                "AND (media_local_path IS NULL OR media_local_path='')",
                (path, msg_id),
            )
    return row
