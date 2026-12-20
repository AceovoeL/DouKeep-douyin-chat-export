"""FastAPI backend for browsing exported Douyin chat data."""
import asyncio
import hashlib
import hmac
import os
import secrets
import threading
import time
from typing import Literal

from fastapi import FastAPI, Query, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse

from . import database
from .emoji_files import EmojiStaticFiles
from .media_files import MediaStaticFiles
from .access_log import AccessLogMiddleware, configure_logging, log as access_log
from .panel.access_gate import access_gate_router, gate_middleware as lan_access_middleware
from common import access
from common import appearance as appearance_cfg, config, download_mark, paths, passwords
from common import upgrade_migrations
from common.bubble_assets import load_catalog
from common.version import VERSION as APP_VERSION

configure_logging()

#: 接口文档页（/docs、/redoc、/openapi.json）默认不开：它们会把所有接口和参数列在
#: 外面，谁连得上就能看。需要时设环境变量 DOUYIN_ENABLE_DOCS=1 打开。
_ENABLE_DOCS = os.environ.get("DOUYIN_ENABLE_DOCS", "").strip().lower() in ("1", "true", "yes")

app = FastAPI(
    title="抖音聊天记录浏览器", version=APP_VERSION,
    docs_url="/docs" if _ENABLE_DOCS else None,
    redoc_url="/redoc" if _ENABLE_DOCS else None,
    openapi_url="/openapi.json" if _ENABLE_DOCS else None,
)

#: 允许跨域访问的来源，逗号分隔；默认空 = 不允许任何网页跨域调用本服务。
#: （页面本身和接口同源，不受这个设置影响。）要放开就设 DOUYIN_CORS_ORIGINS，例如
#: "http://localhost:5173"。
_CORS_ORIGINS = [item.strip() for item in os.environ.get("DOUYIN_CORS_ORIGINS", "").split(",") if item.strip()]
if _CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_CORS_ORIGINS,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
app.add_middleware(AccessLogMiddleware)

# ── Auth system ──
#: token -> (过期时间, 设备记录 id)。id 用来在「不再信任这台设备」时把它的登录态一起作废。
_active_tokens: dict[str, tuple[float, str]] = {}
_TOKEN_TTL = 7 * 24 * 3600  # 7 days
#: 截图页专用的短命令牌（见 backend/screenshot.py）：只有这种令牌允许放在网址参数里传，
#: 因为截图页是后端的无头浏览器自己拼地址打开的，没法带请求头。登录令牌和 API 令牌
#: 一律只认 Authorization 头 —— 放在网址里的东西会进浏览器历史、Referer 和各种日志。
_ephemeral_tokens: dict[str, float] = {}


def _get_password_hash() -> str | None:
    """Read password hash from config."""
    return config.get_password_hash()


def _hash_password(pw: str) -> str:
    """生成面板密码的哈希（带随机盐的 PBKDF2，见 common/passwords.py）。"""
    return passwords.hash_password(pw)


def _password_matches(pw: str, stored: str) -> bool:
    """面板密码对不对；`stored` 是配置里那串（新旧两种格式都认）。"""
    return passwords.verify(pw, stored)


def _upgrade_password_hash(pw: str) -> None:
    """用户输对密码时，把配置里的旧格式（无盐 sha256）换成新格式。

    明文只在输对的这一刻有，不趁机换就永远换不了。写不进去就算了，下次再试。
    """
    stored = _get_password_hash()
    if not stored or not passwords.needs_rehash(stored):
        return
    try:
        cfg = config.load_config()
        cfg["password_hash"] = passwords.hash_password(pw)
        config.save_config(cfg)
    except OSError as exc:
        print(log_text(f"[!] 升级面板密码哈希失败（{exc}），下次输密码再试"))


def _verify_token(token: str) -> bool:
    if not token:
        return False
    entry = _active_tokens.get(token)
    if entry and time.time() < entry[0]:
        return True
    _active_tokens.pop(token, None)
    return False


def _is_api_token(token: str) -> bool:
    """这一串是不是配置里的持久 API token（不判断过没过期，只用来给过期提示把关）。"""
    api_token = config.get_api_token()
    return bool(api_token) and bool(token) and hmac.compare_digest(token, api_token)


def register_ephemeral_token(token: str, expires_at: float) -> None:
    """登记一个截图页用的短命令牌（只有它允许放在网址参数里）。"""
    _ephemeral_tokens[token] = expires_at


def revoke_ephemeral_token(token: str) -> None:
    """立刻作废一个短命令牌。"""
    _ephemeral_tokens.pop(token, None)


def _verify_ephemeral_token(token: str) -> bool:
    if not token:
        return False
    expires_at = _ephemeral_tokens.get(token)
    if expires_at and time.time() < expires_at:
        return True
    _ephemeral_tokens.pop(token, None)
    return False


def revoke_all_tokens() -> int:
    """作废所有已发的登录 token（改密码时用）；返回作废了几个。

    改密码 = 换锁：之前登录过的浏览器 / 设备不该还能靠手里的 token 继续看。这个
    函数只管内存里的 token；设备名单（面板密码那道门的信任设备）由调用方一并清掉。
    """
    count = len(_active_tokens)
    _active_tokens.clear()
    return count


def _api_token_expired() -> bool:
    """持久 API token 过了有效期没有。老配置没记签发时间时不过期（见一次性升级脚本）。"""
    expires_at = config.api_token_expires_at()
    return expires_at is not None and time.time() >= expires_at


def _verify_api_token(token: str, path: str, method: str) -> bool:
    """持久 API token 只授权只读端点：GET /api/*（面板与删除操作除外）。"""
    if not token or method != "GET" or not path.startswith("/api/"):
        return False
    api_token = config.get_api_token()
    if not api_token or not hmac.compare_digest(token, api_token):
        return False
    return not _api_token_expired()


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    # Public paths: auth endpoints, static assets, favicon
    if (path.startswith("/api/auth/") or
        path.startswith("/api/access/") or
        path.startswith("/assets") or
        path.startswith("/emoji") or
        path.startswith("/media") or
        path == "/favicon.svg"):
        return await call_next(request)
    # 外观设置只有一个颜色/字体/尺寸，没有隐私内容；公开它查看器才能在登录前
    # 就把主题套好，不会先闪一下默认样式。写入接口仍然需要登录。
    if path == "/api/appearance" and request.method == "GET":
        return await call_next(request)
    # 气泡装饰配置只有外观数据，没有聊天内容；查看器（含截图页）要先拿到它。
    if path == "/api/bubbles" and request.method == "GET":
        return await call_next(request)
    # Protected paths: /api/* and /panel*
    needs_auth = path.startswith("/api/") or path.startswith("/panel")
    if not needs_auth:
        return await call_next(request)
    # If no password set, allow all
    if not _get_password_hash():
        return await call_next(request)
    # Panel HTML page itself is allowed (login screen is embedded)
    if path in ("/panel", "/panel/"):
        return await call_next(request)
    # Check token from header, or cookie
    token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not token:
        token = request.cookies.get("auth_token", "")
    if _verify_token(token):
        return await call_next(request)
    if _verify_api_token(token, path, request.method):
        return await call_next(request)
    # 网址参数里只认截图页的短命令牌（它本来就只能用几秒，用完立刻作废）。
    query_token = request.query_params.get("token", "")
    if query_token and _verify_ephemeral_token(query_token):
        return await call_next(request)
    # 用的是持久 API 令牌、只是过期了：给一句能照做的提示，别让人以为是密码错了。
    # （放在请求头里和放在网址里都算；网址那条已经不通过了，上面的 _verify_api_token
    #   只认请求头，所以这里统一看两者。）
    presented = token or query_token
    if presented and _is_api_token(presented) and _api_token_expired():
        return JSONResponse({"error": "api_token_expired",
                             "message": "API 令牌已过期，请在控制面板重新生成"}, status_code=401)
    return JSONResponse({"error": "unauthorized"}, status_code=401)


@app.middleware("http")
async def utf8_response_middleware(request: Request, call_next):
    """让浏览器显式按 UTF-8 解码（Windows 部署下尤其重要）。"""
    response = await call_next(request)
    content_type = response.headers.get("content-type", "")
    if (
        content_type.startswith(("application/json", "text/html"))
        and "charset=" not in content_type.lower()
    ):
        response.headers["content-type"] = f"{content_type}; charset=utf-8"
    return response


# 局域网访问：最外层的一道门（写在这里 = 注册得最晚 = 最先执行）。本机请求直接放行，
# 局域网来的请求按「开关 + 访问密码 + 信任设备」判断，见 backend/panel/access_gate.py。
app.middleware("http")(lan_access_middleware)


from pydantic import BaseModel


class AuthLoginRequest(BaseModel):
    password: str


@app.get("/api/auth/check")
def auth_check(request: Request):
    """Check if password is set and if current token is valid.

    `locked_seconds` 是面板密码那本猜错账还要锁多久（外来设备才受它管，本机恒为 0），
    登录框拿它显示「大约还要等多久」。
    """
    pw_hash = _get_password_hash()
    if not pw_hash:
        return {"need_password": False, "authenticated": True, "locked_seconds": 0}
    # 取令牌的顺序和 auth_middleware 保持一致（请求头 → Cookie），否则用 Cookie 登录的
    # 浏览器会被判成「未登录」，面板又弹一次登录框。
    token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not token:
        token = request.cookies.get("auth_token", "")
    origin = _request_origin(request)
    locked = 0 if origin == "local" else access.guard_locked_seconds(access.SCOPE_PANEL)
    return {"need_password": True, "authenticated": _verify_token(token),
            "locked_seconds": locked}


def _request_origin(request: Request) -> str:
    """这次请求是本机 / 局域网 / 公网隧道来的（见 `access.classify_origin`）。"""
    peer = request.client.host if request.client else ""
    headers = {key.lower(): value for key, value in request.headers.items()}
    return access.classify_origin(peer, headers)


def _client_host_of(request: Request) -> str:
    """这次请求算「谁来的」（隧道转来的取真实访客地址）。"""
    peer = request.client.host if request.client else ""
    headers = {key.lower(): value for key, value in request.headers.items()}
    return access.client_host(peer, headers)


# 面板密码那道门的「同一台设备连错几次」：只在内存里（重启清零），暂停名单在配置里。
# 跟访问密码那道门（access_gate.py）同一套逻辑、各自一本账。
_PANEL_FAILURES_LOCK = threading.Lock()
_PANEL_FAILURES: dict[tuple[str, str], int] = {}


def _panel_device_key(request: Request) -> tuple[str, str]:
    return _client_host_of(request), access._ua_fingerprint(request.headers.get("user-agent"))


def _record_panel_failure(key: tuple[str, str]) -> int:
    with _PANEL_FAILURES_LOCK:
        count = int(_PANEL_FAILURES.get(key, 0)) + 1
        _PANEL_FAILURES[key] = count
        if len(_PANEL_FAILURES) > 200:
            # 超过上限就淘汰最早的条目。以前筛的是「计数为 0 的」，可计数只会 +1、
            # 从来不会变回 0，那个筛选永远是空集，表只增不减。
            for stale in list(_PANEL_FAILURES)[:len(_PANEL_FAILURES) - 200]:
                _PANEL_FAILURES.pop(stale, None)
        return count


def _clear_panel_failures(key: tuple[str, str]) -> None:
    with _PANEL_FAILURES_LOCK:
        _PANEL_FAILURES.pop(key, None)


@app.post("/api/auth/login")
def auth_login(req: AuthLoginRequest, request: Request):
    """面板密码登录：本机直接校验；外来设备（局域网 / 公网）先过防爆破那几道闸。

    防爆破跟访问密码那道门同一套逻辑（见 `common/access.py` 的 guard），只是各记
    各的账：外来设备连错 `MAX_PASSWORD_FAILURES` 次锁整个登录入口、时间翻倍；同一台
    设备连错 `MAX_DEVICE_FAILURES` 次单独暂停、要主人在面板上解除。**本机永远不记账、
    从不受锁影响** —— 本机是主人自己，把自己锁在门外没有道理。
    """
    pw_hash = _get_password_hash()
    if not pw_hash:
        # Previously `return {...}, 400`, which FastAPI serialized as HTTP 200
        # with a JSON array body. Return a real 400.
        return JSONResponse({"error": "no password set"}, status_code=400)
    origin = _request_origin(request)
    if origin != "local":
        client_host = _client_host_of(request)
        user_agent = request.headers.get("user-agent")
        key = (client_host, access._ua_fingerprint(user_agent))
        if access.is_pending(client_host, user_agent, scope=access.SCOPE_PANEL):
            return JSONResponse(
                {"error": "device_paused",
                 "message": "这台设备因多次输错密码已被暂停，请在控制面板解除"},
                status_code=429)
        locked = access.guard_locked_seconds(access.SCOPE_PANEL)
        if locked:
            return JSONResponse(
                {"error": "login_locked", "locked_seconds": locked,
                 "message": "连续输错次数过多，登录已暂时锁定"},
                status_code=429)
        if not _password_matches(req.password, pw_hash):
            count = _record_panel_failure(key)
            state = access.record_guard_failure(
                ip=client_host, user_agent=user_agent,
                scope=access.SCOPE_PANEL,
                origin=access.ORIGIN_PUBLIC if origin == "public" else access.ORIGIN_LAN)
            access_log.info(
                log_text("面板密码错误（来自 %s，这台设备连续第 %d 次，全服务累计第 %d 次）"),
                client_host or "?", count, state["failures"])
            if count >= access.MAX_DEVICE_FAILURES:
                access.remember_pending_device(
                    client_host, user_agent,
                    reason=access.PENDING_TOO_MANY_FAILURES, failures=count,
                    scope=access.SCOPE_PANEL,
                    origin=access.ORIGIN_PUBLIC if origin == "public" else access.ORIGIN_LAN)
                _clear_panel_failures(key)
                return JSONResponse(
                    {"error": "device_paused",
                     "message": "这台设备因多次输错密码已被暂停，请在控制面板解除"},
                    status_code=429)
            if access.guard_locked_seconds(access.SCOPE_PANEL):
                return JSONResponse(
                    {"error": "login_locked",
                     "locked_seconds": access.guard_locked_seconds(access.SCOPE_PANEL),
                     "message": "连续输错次数过多，登录已暂时锁定"},
                    status_code=429)
            raise HTTPException(403, "密码错误")
        # 输对了：**只清这台设备自己的计数**。全服务那本账不动 —— 否则主人自己在手机上
        # 登录一次，就把攻击者已经试掉的次数清零、锁也解开了。真正要清全局账的是面板上的
        # 「立即解锁」和主人改密码。
        _clear_panel_failures(key)
        _upgrade_password_hash(req.password)
        token = secrets.token_urlsafe(32)
        device_id, _ = access.remember_device(
            client_host, user_agent, scope=access.SCOPE_PANEL,
            origin=access.ORIGIN_PUBLIC if origin == "public" else access.ORIGIN_LAN,
            token=token) or ("", "")
        _active_tokens[token] = (time.time() + _TOKEN_TTL, device_id)
        return {"token": token}
    # 本机：不记账、不受锁，但密码照样要校验（设备记录 id 留空，不进设备名单）
    if not _password_matches(req.password, pw_hash):
        raise HTTPException(403, "密码错误")
    _upgrade_password_hash(req.password)
    token = secrets.token_urlsafe(32)
    _active_tokens[token] = (time.time() + _TOKEN_TTL, "")
    return {"token": token}

# Serve media files. A request with `?tc=1` asks for an H.264 rendition of a
# clip the browser could not decode (see backend/media_files.py); every other
# request behaves exactly as StaticFiles did before.
media_dir = paths.MEDIA_DIR
os.makedirs(media_dir, exist_ok=True)
app.mount("/media", MediaStaticFiles(directory=media_dir), name="media")

# 文字式表情的本地图片：前端把 [钱] 这类文字记号换成 <img src="/emoji/钱.webp">。
# 跟 /media 一样是公开的静态目录，里面没有隐私内容。本机存的是 webp 还是 png 由下载
# 时拿到的格式决定，前端统一问 .webp，认扩展名这件事交给 EmojiStaticFiles。
# 图片不进仓库（版权原因，见 NOTICE），第一次运行时由面板的「资源包」下到这里 ——
# 所以目录要先建出来再挂载：不然第一次下载完得重启服务才能取到图。
os.makedirs(paths.EMOJI_ASSET_DIR, exist_ok=True)
app.mount("/emoji", EmojiStaticFiles(directory=paths.EMOJI_ASSET_DIR), name="emoji")


@app.get("/api/stats")
def stats():
    return database.get_stats()


@app.get("/api/appearance")
def get_appearance():
    """聊天查看器启动时读取的外观设置。

    连同 ``defaults`` 一起返回，这样"单项恢复默认"不需要在前端再抄一份默认值；
    ``fonts`` 是可选字体清单，与面板设置页用的是同一份。
    """
    return {
        "appearance": appearance_cfg.load_appearance(),
        "defaults": appearance_cfg.default_appearance(),
        "fonts": appearance_cfg.font_options(),
    }


@app.get("/api/bubbles")
def get_bubbles():
    """聊天气泡装饰的九宫格配置（自动下载的素材目录，不含聊天内容）。"""
    response = JSONResponse(load_catalog())
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/conversations")
def list_conversations(
    search: str = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    items, total = database.get_conversations(search=search, page=page, page_size=page_size)
    # pending 是「还有几个会话的显示条数在后台算」。前端据此把那一栏显示成
    # 「正在统计…」而不是一个可能偏大的数字 —— 算完的准确值下一次请求就会生效。
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "display_count_pending": database.display_count_pending(),
    }


@app.get("/api/conversations/{conv_id}")
def get_conversation(conv_id: str):
    conv = database.get_conversation(conv_id)
    if not conv:
        raise HTTPException(404, "会话不存在")
    return conv


def _do_delete_conversation(conv_id: str):
    conv = database.get_conversation(conv_id)
    if not conv:
        raise HTTPException(404, "会话不存在")
    return database.delete_conversation(conv_id)


@app.delete("/api/conversations/{conv_id}")
def delete_conversation(conv_id: str):
    return _do_delete_conversation(conv_id)


# POST alias for proxies that block DELETE method
@app.post("/api/conversations/{conv_id}/delete")
def delete_conversation_post(conv_id: str):
    return _do_delete_conversation(conv_id)


@app.get("/api/conversations/{conv_id}/messages")
def list_messages(
    conv_id: str,
    page_size: int = Query(100, ge=1, le=500),
    before_seq: int = Query(None, ge=0),
    after_seq: int = Query(None, ge=-1),
    before_msg_id: str = Query(None),
    after_msg_id: str = Query(None),
    around_msg_id: str = Query(None),
    around_offset: int = Query(50, ge=0, le=500),
):
    """一页消息。翻页优先用消息 ID 游标（before/after/around_msg_id）。

    采集端每次抓完都会把这个会话的序号重排一遍，用序号当游标的话，后台一采集，
    页面手里的序号就指向另一条消息了 —— 翻页重复、漏消息都是这么来的。消息 ID 不会变。
    锚点消息不在这个会话里时返回 404，前端退回「重新加载最新一页」。
    """
    conv = database.get_conversation(conv_id)
    if not conv:
        raise HTTPException(404, "会话不存在")
    try:
        items, total = database.get_messages(
            conv_id, page_size=page_size, before_seq=before_seq, after_seq=after_seq,
            before_msg_id=before_msg_id, after_msg_id=after_msg_id,
            around_msg_id=around_msg_id, around_offset=around_offset,
        )
    except LookupError:
        raise HTTPException(404, "锚点消息不在这个会话里")
    return {"items": items, "total": total, **database.get_message_page_bounds(conv_id, items)}


@app.get("/api/conversations/{conv_id}/messages/by-date")
def list_messages_by_date(
    conv_id: str,
    date: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$"),
    tz: float = Query(8, ge=-12, le=14),
    limit: int = Query(5000, ge=1, le=5000),
):
    conv = database.get_conversation(conv_id)
    if not conv:
        raise HTTPException(404, "会话不存在")
    items = database.get_messages_by_date(conv_id, date, tz_hours=tz, limit=limit)
    return {"items": items, "total": len(items), "date": date}


@app.get("/api/conversations/{conv_id}/messages/range")
def list_messages_range(
    conv_id: str,
    start_seq: int = Query(..., ge=0),
    end_seq: int = Query(..., ge=0),
):
    if end_seq < start_seq:
        raise HTTPException(400, "end_seq 不能小于 start_seq")
    conv = database.get_conversation(conv_id)
    if not conv:
        raise HTTPException(404, "会话不存在")
    items = database.get_messages_range(conv_id, start_seq, end_seq)
    return {"items": items, "total": len(items)}


@app.get("/api/conversations/{conv_id}/stats/daily")
def daily_stats(conv_id: str, tz: float = Query(8, ge=-12, le=14)):
    conv = database.get_conversation(conv_id)
    if not conv:
        raise HTTPException(404, "会话不存在")
    return {"items": database.get_daily_stats(conv_id, tz_hours=tz)}


@app.get("/api/conversations/{conv_id}/insights")
def conversation_insights(conv_id: str, tz: float = Query(8, ge=-12, le=14)):
    """聊天数据洞察：热力图 / 消息排行 / 表情榜 / 友谊数据 / 关键词，一次全给。"""
    conv = database.get_conversation(conv_id)
    if not conv:
        raise HTTPException(404, "会话不存在")
    from extractor.models import get_db
    from backend.insights import build_insights

    conn = get_db()
    try:
        return build_insights(
            conn, conv_id, conv["conv_type"], conv["name"], tz_hours=float(tz)
        )
    finally:
        conn.close()


@app.get("/api/token")
def get_api_token():
    """查看持久 API token（受与其余 /api/ 相同的鉴权保护）。"""
    token = config.ensure_api_token()
    return {"token": token, "expires_at": config.api_token_expires_at()}


@app.get("/api/conversations/{conv_id}/senders")
def list_senders(conv_id: str):
    conv = database.get_conversation(conv_id)
    if not conv:
        raise HTTPException(404, "会话不存在")
    return database.get_senders(conv_id)


@app.get("/api/search")
def search(
    q: str = Query(""),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    conv_id: str | None = Query(None),
    start_time: int | None = Query(None, ge=0),
    end_time: int | None = Query(None, ge=0),
    media_type: Literal["image", "video", "live", "media", "forward", "voice"] | None = Query(None),
):
    if start_time is not None and end_time is not None and start_time >= end_time:
        raise HTTPException(422, "结束时间必须晚于开始时间")
    if not q.strip() and not conv_id and start_time is None and end_time is None and not media_type:
        raise HTTPException(422, "请指定搜索条件")
    # 翻页时总数不会变，直接沿用第一页给过的数字，不必再数一遍（数一遍要几秒）。
    items, total, total_capped = database.search_messages(
        q.strip(), page=page, page_size=page_size, conv_id=conv_id,
        start_time=start_time, end_time=end_time, media_type=media_type,
        with_total=page == 1, with_total_capped=True,
    )
    return {
        "items": items,
        "total": total,
        # 总数被上限截断时为真，此时 total 表示「至少有这么多条」。
        "total_capped": total_capped,
        "page": page,
        "page_size": page_size,
    }


@app.get("/api/messages/{msg_id}")
def get_message(msg_id: str):
    msg = database.get_message(msg_id)
    if not msg:
        raise HTTPException(404, "消息不存在")
    return msg


@app.get("/api/messages/{msg_id}/forward")
def get_forward_messages(msg_id: str):
    from .forwarded import resolve_forward_cached

    msg = database.get_message(msg_id)
    if not msg:
        raise HTTPException(404, "消息不存在")
    conn = database.get_db()
    try:
        # 解析结果有缓存，重复打开同一条记录是即时的；联网补图只给一小段时间
        # （最多 8 张、最多 6 秒），剩下的下次打开再补，别让「加载中」一直转。
        result = resolve_forward_cached(
            msg, conn, media_budget=[8], media_deadline=time.monotonic() + 6
        )
    finally:
        conn.close()
    if result is None:
        raise HTTPException(422, "这不是合并转发消息")
    local_media = sum(1 for row in result.get("items") or [] if row.get("media_local_path"))
    access_log.info(
        log_text("合并转发 %s「%s」正文 %s/%s，缺失 %s，已挂本地媒体 %s 条"),
        msg_id, result.get("title") or "聊天记录",
        result.get("available"), result.get("total"),
        result.get("missing"), local_media,
    )
    return result


@app.get("/api/messages/{msg_id}/referenced-video")
def get_referenced_video(msg_id: str):
    message = database.find_referenced_video(msg_id)
    if not message:
        raise HTTPException(404, "引用的消息未归档")
    return message


@app.get("/api/owner")
def owner_info():
    """「我是谁」：本机账号的 uid 与昵称，查看器拿它当「我」的默认值。"""
    return database.get_owner()


@app.get("/api/users")
def list_users():
    return database.get_all_users()


@app.get("/api/users/{uid}")
def get_user(uid: str):
    user = database.get_user(uid)
    if not user:
        raise HTTPException(404, "用户不存在")
    return user


# Control panel
from backend.control_panel import (
    control_router,
    public_update_router,
    restore_public_access_on_startup,
    restore_schedule_on_startup,
    start_update_check_on_startup,
    restore_update_done_notice_on_startup,
    warm_github_login,
)
app.include_router(control_router)
app.include_router(public_update_router)

# 局域网访问：解锁页 /access 与配套接口（拦截逻辑见上面的 lan_access_middleware）
app.include_router(access_gate_router)

# Screenshot rendering (headless chromium against our own frontend)
from backend.screenshot import screenshot_router
app.include_router(screenshot_router)

# ChatLab 远程数据源协议（Pull 模式）：ChatLab 定时来拉增量消息
from backend.chatlab_pull import chatlab_router
app.include_router(chatlab_router)

# 表情包同步：某个人发过的表情包目录 + 图片（按内容 MD5 去重）
from backend.stickers import stickers_router
from backend import visit_count
from common.i18n import log_text
app.include_router(stickers_router)


@app.on_event("startup")
async def startup():
    from common.db import init_db
    # 老版本把配置、日志、登录态都堆在 data/ 里；新版分到 config/。先搬一次
    # （幂等，搬不动也不拦着启动），后面读配置才会读到用户原来那份。
    paths.migrate_legacy_layout()
    # 从网上下载的 ZIP 解出来的项目带「来自 Internet」的下载标记，双击 .bat 时 Windows 会先
    # 弹「无法验证发布者」（那个框在我们跑起来之前就出现，拦不住）。这里把它清掉，之后就安静了。
    unmarked = download_mark.strip_project_download_marks()
    if unmarked:
        print(log_text(f"[i] 已清除 {len(unmarked)} 个文件的下载标记，下次双击启动脚本不会再弹安全警告"), flush=True)
    init_db()
    # 装上新版后只跑一次的自动升级（已经跑过就跳过，见 common/upgrade_migrations.py）。
    # 放在读配置之前：万一它要补字段，后面读到的就是补完之后的。
    upgrade_migrations.run_once()
    config.ensure_api_token()
    # 外观设置里删掉了查看器的行高 / 头像大小 / 会话列表宽度：老配置里改过的值
    # 在这儿一次性写回默认（标记存在 panel_config.json 里，以后不再动）。
    _cfg = config.load_config()
    if appearance_cfg.reset_removed_viewer_layout(_cfg):
        config.save_config(_cfg)
    # 「面板上这个 Token 是谁」不急，但面板一打开就要显示：趁启动的空档先在后台问一次
    # （它只是开个线程，不挡服务起来；问不到也不影响，面板那边只从缓存里取，不等网络）。
    warm_github_login()
    await restore_schedule_on_startup()
    start_update_check_on_startup()
    # 若是刚更新完自动重启起来的，把「更新完成」弹给用户看一次
    await restore_update_done_notice_on_startup()
    # 公网访问开着就把它拉回来（机器重启 / 面板重启服务之后，公网入口不该消失）
    await asyncio.to_thread(restore_public_access_on_startup)

# Serve Vue frontend (must be last)
_frontend_dist = paths.FRONTEND_DIST
if os.path.isdir(_frontend_dist):
    app.mount("/assets", StaticFiles(directory=os.path.join(_frontend_dist, "assets")), name="assets")

    _index_html = os.path.join(_frontend_dist, "index.html")

    # The shell names the hashed bundle, so a cached copy pins the browser to an
    # old build — which is exactly how a fixed frontend keeps looking broken
    # (see fix.md 2026-09-27 第三轮). The file is ~700 bytes; always revalidate.
    # The hashed assets themselves stay cacheable: a new build means a new name.
    _SHELL_HEADERS = {"Cache-Control": "no-store, must-revalidate"}

    @app.get("/favicon.svg")
    def serve_favicon():
        return FileResponse(os.path.join(_frontend_dist, "favicon.svg"), media_type="image/svg+xml")

    @app.get("/")
    def serve_frontend_root():
        visit_count.ping()
        return FileResponse(_index_html, headers=_SHELL_HEADERS)

    @app.get("/{full_path:path}")
    def serve_frontend(full_path: str):
        if full_path.startswith("panel"):
            raise HTTPException(404)
        return FileResponse(_index_html, headers=_SHELL_HEADERS)
