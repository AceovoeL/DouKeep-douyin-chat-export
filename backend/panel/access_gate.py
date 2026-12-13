"""局域网 / 公网访问的「钥匙」：解锁页 + 拦截中间件 + 几个接口。

服务一旦监听 ``0.0.0.0``（控制面板 →「设置」→「向局域网开放」），同一局域网里的
任何设备、以及公网隧道转进来的访客都能连上来。这个模块决定「让不让进」：

* 请求来自本机（127.0.0.1 / ::1）—— 永远放行，本机不需要钥匙；
* 局域网访问没开 —— 外面来的请求直接拒绝（那时服务本来也只监听本机）；
* 开了、没设访问密码 —— 放行，谁都能看（面板上会先把这句话和后果说清楚，
  挂公网之前也会再要一次确认）；
* 开了、设了访问密码 —— 只放行「被信任的设备」（Cookie 里的凭据能在配置里对上号）。
  其它设备只会看到 ``/access`` 这一页：页面请求 303 跳过去，接口请求回 401，
  **在通过之前一点数据都不给**（连媒体、静态资源也先跳登录页）。
* 猜错密码 —— 全服务共用一本账（``common/access.guard``）：连续错 5 次就锁住整个
  登录入口，之后每再错一次时间翻倍。这本账记在服务端，换网络 / 清 Cookie 都躲不开。

注意这跟控制面板自己的密码是**两道独立的锁**：过了访问密码只说明「这台设备允许连
上来」，面板密码仍然照要（面板页面里的登录框、查看器里的登录框都由各自原有的逻辑
负责）。两个都设了，别的设备就要先过访问密码、再输面板密码。
"""
from __future__ import annotations

import html
import json
import logging
import os
import threading
from urllib.parse import parse_qsl, quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from common import access
from common import appearance as _appearance
from common.i18n import log_text

log = logging.getLogger("app.access")

access_gate_router = APIRouter()

_ACCESS_HTML_PATH = os.path.join(
    os.path.dirname(__file__), "static", "access.html"
)
with open(_ACCESS_HTML_PATH, encoding="utf-8") as _f:
    ACCESS_HTML = _f.read()

#: 面板已有的主题配色（面板页面里那一份的拷贝）：给解锁页套上同一套颜色。
#: 顺序和 _THEME_VAR_NAMES 一一对应；它必须和 panel.html 里同名主题块完全一致，
#: tests/test_lan_access.py 会拿面板页面逐项核对，改面板配色时别忘了这里。
_THEME_TOKENS: dict[str, str] = {
    "dark": "#0f1014  #16181f  #21242e  #16181f  #f2586e  #ff7488  #e9eaf0  #9a9daa  #656875  #23262f  #4dd08a  #ff5c6c  #e2b23c",
    "light": "#f7f7f9 #ffffff #eef0f3 #ffffff #e5405c #f2586e #1a1c22 #5b606b #9096a1 #e2e4e9 #1f9d57 #d93440 #b7791f",
    "ocean": "#0b1622 #10202f #18324a #10202f #35c0d6 #66d6e8 #dceaf3 #8bacc0 #5b7d93 #1c344b #45c98a #f2586e #e6b34a",
    "purple": "#120f1c #1a1626 #271f38 #1a1626 #b57cff #cda3ff #e7dcf7 #a394c0 #6f6190 #2c2440 #57d09a #ff6b81 #e6b34a",
}
#: 变量顺序必须和上面每一组颜色一一对应
_THEME_VAR_NAMES = ("bg", "bg2", "bg3", "surface", "accent", "accent2",
                    "text", "text2", "text3", "border", "green", "red", "yellow")

#: 认不出的主题名、「自定义」主题都从这一套打底
_BASE_THEME = "dark"

#: 面板里 --accent-bg / --red-bg 两个派生变量的混色比例（各主题略有不同）
_THEME_MIX: dict[str, tuple[int, int]] = {
    "dark": (13, 14),
    "light": (9, 10),
    "ocean": (13, 14),
    "purple": (14, 14),
}

#: 配置里的颜色字段 → 页面变量名。只有面板里开放修改的那几项在这里；
#: ``surface`` / ``accent2`` 改不了，自定义主题下由其它颜色派生（见 _theme_vars）。
_CUSTOM_COLOR_VARS = {
    "bg": "--bg", "bg2": "--bg2", "bg3": "--bg3", "accent": "--accent",
    "text": "--text", "text2": "--text2", "text3": "--text3",
    "border": "--border", "green": "--green", "red": "--red",
    "yellow": "--yellow",
}

#: 让日志里的 401 / 403 有一句人话（见 backend/access_log.py 的 status_note）
_ACCESS_LOG_HINT = {
    "/access": "局域网访问解锁页",
    "/api/access/login": "局域网访问密码校验",
    "/api/access/logout": "退出局域网访问",
    "/api/access/status": "局域网访问状态",
}

#: 「同一台设备连续错了几次」—— 到 ``access.MAX_DEVICE_FAILURES`` 次就把这台设备记进
#: 「需手动确认」并单独暂停它（比全服务那本账更严，见下面为什么阈值更高）。**按设备
#: （来源 IP + 浏览器指纹）计数**，跟信任设备用同一把尺子；输对一次就清零。计数只在
#: 内存里（重启服务就清空），已经暂停的设备存在配置里。
#:
#: 为什么它比 ``access.MAX_PASSWORD_FAILURES``（全服务罚站的那本账）高：这本账认得是
#: 「同一台设备」，主人自己在手机上连打错几次也会被它记上，阈值一样高的话他就会跟
#: 正在猜密码的人同时进名单，还得专门去主机上「解除」。拉开距离之后，被它记上的基本
#: 只剩「一直不停在猜」的那种。
_DEVICE_FAILURES_LOCK = threading.Lock()
_DEVICE_FAILURES: dict[tuple[str, str], int] = {}


def _device_key(host: str, user_agent: str | None) -> tuple[str, str]:
    return str(host or ""), access._ua_fingerprint(user_agent)


def _record_device_failure(key: tuple[str, str]) -> int:
    """这台设备又错了一次，返回「连续错了几次」。"""
    with _DEVICE_FAILURES_LOCK:
        count = int(_DEVICE_FAILURES.get(key, 0)) + 1
        _DEVICE_FAILURES[key] = count
        if len(_DEVICE_FAILURES) > 200:
            # 超过上限就淘汰最早的条目。以前筛的是「已经归零的」，可计数只会 +1、
            # 从来不会变回 0，那个筛选永远是空集，表只增不减。
            for stale in list(_DEVICE_FAILURES)[:len(_DEVICE_FAILURES) - 200]:
                _DEVICE_FAILURES.pop(stale, None)
        return count


def _clear_device_failures(key: tuple[str, str]) -> None:
    with _DEVICE_FAILURES_LOCK:
        _DEVICE_FAILURES.pop(key, None)


def _client_host(request: Request) -> str:
    """这次请求算「谁来的」（隧道转来的取真实访客地址，见 ``access.client_host``）。

    锁不锁、算哪台设备，都从这里取的地址出发；但它**不参与**那本账的判定 —— 决定性的
    账（``access.guard``）根本不看到来的人是谁，地址只用来记日志和显示。
    """
    peer = request.client.host if request.client else ""
    headers = {key.lower(): value for key, value in request.headers.items()}
    return access.client_host(peer, headers)


def _request_origin(request: Request) -> str:
    """这次请求是局域网直连还是公网隧道转进来的（见 ``access.classify_origin``）。

    只用来给设备记录标「来源」，面板据此分成两份列表显示；不影响任何判定。
    """
    peer = request.client.host if request.client else ""
    headers = {key.lower(): value for key, value in request.headers.items()}
    return access.classify_origin(peer, headers)


def route_label(path: str) -> str | None:
    """``/access*`` 这几个地址在访问日志里叫什么（其它请求返回 None）。"""
    if path in _ACCESS_LOG_HINT:
        return _ACCESS_LOG_HINT[path]
    return None


# ── 文案（跟面板一样中英双语；按浏览器的 Accept-Language 选） ──

def _wait_zh(seconds: int) -> str:
    """「还要等多久」的人话（中文）：秒 → 分钟 → 小时 + 分钟。"""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} 秒"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"


def _wait_en(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} seconds"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} minutes"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


_TEXTS = {
    "zh": {
        "lang": "zh-CN",
        "title": "需要访问密码",
        "pageTitle": "需要访问密码 · 抖音聊天记录",
        "brand": "抖音聊天记录",
        "desc": "这台设备第一次访问需要输入访问密码，之后会被记住，不用再输。",
        "placeholder": "访问密码",
        "button": "进入",
        "error": "访问密码不对，请再试一次。",
        "tip": "访问密码在运行这台电脑的面板里设置：「设置 → 局域网访问」。",
        "blockedTitle": "这台设备已被暂停",
        "blockedPageTitle": "这台设备已被暂停 · 抖音聊天记录",
        "blockedDesc": "这台设备连续输错访问密码 {n} 次，已经被单独暂停输入密码。",
        "blockedTip": "想继续用这台设备：在运行服务的那台电脑上打开控制面板 →「设置 → 局域网访问 → 需手动确认」，找到这台设备点「解除」，然后刷新这一页重新输入访问密码。",
        "lockedTitle": "登录已暂时锁定",
        "lockedPageTitle": "登录已暂时锁定 · 抖音聊天记录",
        "lockedDesc": "连续输错访问密码 {n} 次，登录入口已经锁住，大约 {wait} 后才能再试。",
        "lockedTip": "这本账记在服务端、所有人共用：换网络、清 Cookie、换浏览器都躲不开它。主人可以在运行服务的那台电脑上打开控制面板 →「设置 → 局域网访问」，点「立即解锁」马上恢复。",
        "wait": _wait_zh,
    },
    "en": {
        "lang": "en",
        "title": "Access password required",
        "pageTitle": "Access password required - Douyin chat export",
        "brand": "Douyin chat export",
        "desc": "This device is asked once; after that it is remembered and won't ask again.",
        "placeholder": "Access password",
        "button": "Enter",
        "error": "Wrong access password. Try again.",
        "tip": "The access password is set on the host machine: Settings → LAN access.",
        "blockedTitle": "This device is paused",
        "blockedPageTitle": "This device is paused - Douyin chat export",
        "blockedDesc": "This device entered the wrong access password {n} times in a row and "
                       "is no longer allowed to try.",
        "blockedTip": "To use this device again: on the host machine open the control panel → "
                      "Settings → LAN access → Needs manual confirmation, find this device and "
                      "click Release, then reload this page and enter the password.",
        "lockedTitle": "Login is temporarily locked",
        "lockedPageTitle": "Login temporarily locked - Douyin chat export",
        "lockedDesc": "The wrong access password was entered {n} times in a row, so the login "
                      "is locked for about {wait}.",
        "lockedTip": "This counter lives on the server and is shared by everyone: changing "
                     "networks, clearing cookies or switching browsers does not reset it. The "
                     "owner can unlock it right away on the host machine: control panel → "
                     "Settings → LAN access → Unlock now.",
        "wait": _wait_en,
    },
}


def pick_language(accept_language: str | None) -> str:
    """按 Accept-Language 挑中文还是英文（默认中文）。"""
    header = str(accept_language or "").lower()
    if not header:
        return "zh"
    english = header.find("en")
    chinese = header.find("zh")
    if english != -1 and (chinese == -1 or english < chinese):
        return "en"
    return "zh"


def _safe_next(raw: str | None) -> str:
    """校验「进站后去哪儿」：只接受站内相对路径，挡掉跳去别处的写法。"""
    text = str(raw or "").strip()
    if text.startswith("/") and not text.startswith("//") and "\\" not in text:
        return text
    return "/"


def _panel_style() -> tuple[str, dict | None, str]:
    """面板当前的外观：``(主题名, 自定义颜色, 字体栈)``。

    解锁页和「未开放局域网访问」页都按它渲染，所以别的设备看到的页面跟主机上的
    面板是同一套配色 —— 读不出来时退回默认外观，绝不让外观问题挡住这两个页面。
    """
    try:
        style = _appearance.load_appearance(access.load_config_cached())
    except Exception:
        style = _appearance.default_appearance()
    panel = style.get("panel") if isinstance(style.get("panel"), dict) else {}
    colors = panel.get("colors") if isinstance(panel.get("colors"), dict) else None
    theme = str(panel.get("theme") or _BASE_THEME)
    fonts = style.get("fonts") if isinstance(style.get("fonts"), dict) else {}
    return theme, colors, _appearance.font_stack(fonts.get("ui", "system"))


def _theme_vars(theme: str, colors: dict | None) -> str:
    """解锁页的配色变量（一整组，13 个变量加两个派生色）。

    取色规则跟面板**完全一致**：铺主题自带的那一组，只有「自定义」主题才用配置里
    的 ``colors`` 逐项覆盖。配置里的 ``colors`` 永远是一份完整快照（默认就是暗色那
    套），拿它去盖 Light / Ocean / Purple 只会把页面重新拉回暗色 —— 之前解锁页
    「背景和输入框是黑的、卡片却是白的」就是这个原因。
    """
    values = dict(zip(_THEME_VAR_NAMES, _THEME_TOKENS[_BASE_THEME].split()))
    preset = _THEME_TOKENS.get(theme)
    if preset:
        values.update(zip(_THEME_VAR_NAMES, preset.split()))
    elif isinstance(colors, dict):
        for key in _CUSTOM_COLOR_VARS:           # 字段名和变量名一一对应
            value = colors.get(key)
            if isinstance(value, str) and value.startswith("#"):
                values[key] = value
        # 这两项用户改不了：卡片跟着卡片底色，悬停色＝主色（面板里它们本来也空着）
        values["surface"] = values["bg2"]
        values["accent2"] = values["accent"]
    lines = [f"  --{key}: {values[key]};" for key in _THEME_VAR_NAMES]
    accent_pct, red_pct = _THEME_MIX.get(theme, _THEME_MIX[_BASE_THEME])
    lines.append(f"  --accent-bg: color-mix(in srgb, var(--accent) {accent_pct}%, transparent);")
    lines.append(f"  --red-bg: color-mix(in srgb, var(--red) {red_pct}%, transparent);")
    return "\n".join(lines)


def render_access_page(*, next_path: str = "/", error: bool = False,
                       blocked: bool = False, locked_seconds: int = 0,
                       accept_language: str | None = None) -> str:
    """解锁页的 HTML（主题、字体跟随面板的外观设置）。

    三种样子：正常（能输密码）、``locked_seconds > 0``（全服务那本账锁着，显示还要等
    多久）、``blocked=True``（这台设备被单独暂停，要去主机上手动解除）。后两种都不
    显示密码输入框 —— 反正这会儿输了也不受理。

    优先级是「被单独暂停」>「全服务锁定」：前者得等主人手动解除，这时候告诉人家
    「再等 15 分钟就行」是骗人。
    """
    lang = pick_language(accept_language)
    text = _TEXTS[lang]
    theme, colors, font = _panel_style()
    if blocked:
        title = text["blockedTitle"]
        page_title = text["blockedPageTitle"]
        desc = text["blockedDesc"].format(n=access.MAX_DEVICE_FAILURES)
        tip = text["blockedTip"]
        pw_row = ""
        error_html = f'<div class="err">{html.escape(desc)}</div>'
    elif locked_seconds > 0:
        title = text["lockedTitle"]
        page_title = text["lockedPageTitle"]
        desc = text["lockedDesc"].format(n=access.MAX_PASSWORD_FAILURES,
                                         wait=text["wait"](locked_seconds))
        tip = text["lockedTip"]
        pw_row = ""
        error_html = f'<div class="err">{html.escape(desc)}</div>'
    else:
        title = text["title"]
        page_title = text["pageTitle"]
        desc = text["desc"]
        tip = text["tip"]
        pw_row = (
            '<div class="pw-row">'
            f'<input type="password" name="password" id="pw" placeholder="{html.escape(text["placeholder"])}"'
            ' autocomplete="current-password" autofocus>'
            f'<button type="submit">{html.escape(text["button"])}</button>'
            '</div>'
        )
        error_html = f'<div class="err">{html.escape(text["error"])}</div>' if error else ""
    replacements = {
        "__LANG_TAG__": text["lang"],
        "__PAGE_TITLE__": html.escape(page_title),
        "__TITLE__": html.escape(title),
        "__BRAND__": html.escape(text["brand"]),
        "__DESC__": html.escape(desc),
        "__PLACEHOLDER__": html.escape(text["placeholder"]),
        "__BTN__": html.escape(text["button"]),
        "__TIP__": html.escape(tip),
        "__ERROR__": error_html,
        "__PW_ROW__": pw_row,
        "__NEXT__": html.escape(_safe_next(next_path), quote=True),
        "__THEME_VARS__": _theme_vars(theme, colors),
        "__FONT_STACK__": font,
    }
    page = ACCESS_HTML
    for key, value in replacements.items():
        page = page.replace(key, value)
    return page


# ── 拦截：这个请求要不要先过访问密码 ──

#: 登录页自己的地址，以及它需要的图标（图标不给就等于页面缺一块，而它只是个应用图标、
#: 不含任何数据）。这几个地址永远不设防 —— 不让进的话连密码都没地方输。
LOGIN_PATHS = ("/access", "/favicon.svg")


def is_login_path(path: str) -> bool:
    """这个地址是不是「登录页自己那套」（解锁页、图标、配套接口）。"""
    return path in LOGIN_PATHS or path.startswith("/api/access/")


def is_api_path(path: str) -> bool:
    """是不是接口请求（查看器的 /api/*、面板的 /panel/api/*）。

    接口被拦下时要回 401，不能跳转：前端 fetch 跟着跳转会拿到一页 HTML，
    更麻烦的是 POST 会被 303 改写成 GET（打到别的路由上）。
    """
    return path.startswith("/api/") or path.startswith("/panel/api/")


def should_gate(request: Request) -> bool:
    """这个请求是不是需要「局域网访问密码」才放行。"""
    return access.password_required() and not access.is_trusted(
        request.cookies.get(access.COOKIE_NAME),
        user_agent=request.headers.get("user-agent"),
    )


def gate_response(request: Request) -> Response:
    """拦下来时的回应：页面请求转去解锁页，接口请求回 401。"""
    path = request.url.path
    if is_api_path(path):
        return JSONResponse(
            {
                "error": "lan_access_password_required",
                "message": "这台设备还没通过局域网访问密码",
            },
            status_code=401,
        )
    query = request.url.query
    target = path + (f"?{query}" if query else "")
    return RedirectResponse(f"/access?next={quote(target, safe='')}", status_code=303)


#: 「进不来」那张说明页的文案（配色同样跟随面板主题）
_DENIAL_TEXTS = {
    "lan_off": {
        "zh": ("未开放局域网访问",
               "服务目前只监听本机（127.0.0.1）。要允许局域网里的其它设备访问，"
               "请在运行这台电脑上的控制面板里打开「设置 → 局域网访问」。"),
        "en": ("LAN access is off",
               "The service is only listening on 127.0.0.1. To allow other devices on "
               "this network, turn on \"LAN access\" in the control panel on the host "
               "machine (Settings → LAN access)."),
    },
}


def denial_response(request: Request) -> Response:
    """局域网 / 公网都没开时，外面来的请求看到的那张说明页（配色同样跟随面板主题）。"""
    lang = pick_language(request.headers.get("accept-language"))
    heading, body = _DENIAL_TEXTS["lan_off"][lang]
    theme, colors, font = _panel_style()
    page = (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(heading)}</title><style>"
        f":root {{\n{_theme_vars(theme, colors)}\n  --panel-font: {font};\n}}"
        "body { margin:0; min-height:100vh; display:flex; align-items:center;"
        " justify-content:center; background:var(--bg); color:var(--text);"
        " font-family:var(--panel-font); text-align:center; padding:24px; }"
        "h1 { font-size:18px; margin:0 0 10px; }"
        "p { margin:0; color:var(--text2); font-size:13px; max-width:420px; line-height:1.7; }"
        "</style></head><body><div>"
        f"<h1>{html.escape(heading)}</h1><p>{html.escape(body)}</p>"
        "</div></body></html>"
    )
    return HTMLResponse(content=page, status_code=403)


async def gate_middleware(request: Request, call_next):
    """本模块的主入口：在鉴权之前先决定这次请求放不放行。

    「没通过」的两种回应都只吐登录相关的东西：页面请求 303 跳去 ``/access``（响应体
    是空的，一个字节数据都不给），接口请求回一句 401 JSON。别的什么都不发。
    """
    path = request.url.path
    if is_login_path(path):
        return await call_next(request)          # 解锁页和配套接口本身不设防
    client_host = _client_host(request)
    if not access.is_remote(client_host):
        return await call_next(request)          # 本机：永远不用钥匙
    if not access.open_to_outsiders():
        log.info(log_text("拒绝来自 %s 的请求（未开放局域网访问）：%s"), client_host, path)
        return denial_response(request)
    if should_gate(request):
        locked = access.guard_locked_seconds()
        log.info(log_text("设备 %s 还没通过访问密码%s：%s"),
                 client_host, f"（服务已锁定 {locked} 秒）" if locked else "", path)
        return gate_response(request)
    return await call_next(request)


# ── 路由 ──

#: 信任设备 Cookie 的有效期：90 天（以前是 365 天）。它只是个「省得重输密码」的凭据，
#: 越短越稳妥；到期再输一次访问密码就是。
TRUSTED_COOKIE_MAX_AGE = 90 * 24 * 3600


def _set_cookie(response: Response, token: str, *, max_age: int | None = None) -> None:
    # 公网访问走的是 HTTPS（Cloudflare 隧道），这时候必须带 secure，否则这个 Cookie 会
    # 跟着明文请求一起发出去。局域网直连是 http://，带 secure 浏览器就不会发这个 Cookie
    # 了，所以只在公网访问开着时加。
    response.set_cookie(
        access.COOKIE_NAME, token, path="/", httponly=True, samesite="lax",
        max_age=max_age, secure=access.public_enabled(),
    )


async def _read_login_payload(request: Request) -> dict:
    """登录请求的字段：表单（解锁页提交）和 JSON（接口调用）都收。"""
    content_type = str(request.headers.get("content-type") or "").lower()
    try:
        raw = (await request.body()).decode("utf-8", errors="replace")
    except Exception:
        return {}
    if "json" in content_type:
        try:
            data = json.loads(raw or "{}")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}
    return dict(parse_qsl(raw, keep_blank_values=True))


@access_gate_router.get("/access")
async def access_page(request: Request, next: str = "/", err: str = ""):
    """解锁页：输入访问密码，密码对了这台设备就被记住。

    「被暂停」和「已锁定」这两版都**只看当前状态**（这台设备在不在「需手动确认」列表
    里、全服务那本账是不是还锁着），不在网址里留任何标记 —— 之前用的是 ``?blocked=1``，
    结果解除之后浏览器一刷新还是那个网址，页面就一直说「已被暂停」，得手动去掉后缀
    才进得来。
    """
    if not access.password_required():
        # 不需要密码（没开局域网，或者开了但主人没设密码）时，这一页没有意义，
        # 直接送去该去的地方 —— 没设密码那种情况本来就不拦人（面板上写着取舍）。
        return RedirectResponse(_safe_next(next), status_code=303)
    client_host = _client_host(request)
    paused = access.is_pending(client_host, request.headers.get("user-agent"))
    return HTMLResponse(
        content=render_access_page(
            next_path=next, error=bool(err), blocked=paused,
            locked_seconds=0 if paused else access.guard_locked_seconds(),
            accept_language=request.headers.get("accept-language"),
        ),
        headers={"Cache-Control": "no-store"},
    )


@access_gate_router.post("/api/access/login")
@access_gate_router.post("/api/access/login/")
async def access_login(request: Request):
    """校验访问密码：对了就下发凭据，这台设备进信任列表。

    三种「不受理」：这台设备被单独暂停（要去面板手动解除）、全服务那本账还锁着（等它
    自己解开）、密码不对（记进账本，错够了就锁住）。锁着的时候**连密码都不再校验**。
    """
    payload = await _read_login_payload(request)
    next_path = _safe_next(payload.get("next"))
    if not access.password_required():
        return RedirectResponse(next_path, status_code=303)
    if access.is_trusted(request.cookies.get(access.COOKIE_NAME),
                         user_agent=request.headers.get("user-agent")):
        # 这台设备早就过了访问密码（多半是旧标签页又提交了一次，或者浏览器把刚才那个
        # 请求重发了一遍）。直接放行、**不再登记新设备** —— 否则同一个浏览器会在
        # 「信任设备」里凭空多出一台，看着像家里多了台设备。
        return RedirectResponse(next_path, status_code=303)
    client_host = _client_host(request)
    user_agent = request.headers.get("user-agent")
    back_to_login = RedirectResponse(
        f"/access?next={quote(next_path, safe='')}", status_code=303,
    )
    if access.is_pending(client_host, user_agent):
        log.info(log_text("设备已被暂停（%s），不再受理它的密码尝试"), client_host)
        return back_to_login
    locked = access.guard_locked_seconds()
    if locked:
        log.info(log_text("登录已锁定（还要 %d 秒），不受理来自 %s 的密码尝试"), locked, client_host)
        return back_to_login
    if not access.verify_password(str(payload.get("password") or "")):
        key = _device_key(client_host, user_agent)
        count = _record_device_failure(key)
        origin = _request_origin(request)
        state = access.record_guard_failure(ip=client_host, user_agent=user_agent,
                                            origin=origin)
        log.info(log_text("访问密码错误（来自 %s，这台设备连续第 %d 次，全服务累计第 %d 次）"),
                 client_host or "?", count, state["failures"])
        if count >= access.MAX_DEVICE_FAILURES:
            # 这台设备错得实在太多：单独记进「需手动确认」，等主机上的人来解除
            access.remember_pending_device(
                client_host, user_agent, reason=access.PENDING_TOO_MANY_FAILURES,
                failures=count, origin=origin)
            _clear_device_failures(key)
            log.info(log_text("设备连错 %d 次访问密码，已单独暂停（%s）"), count, client_host)
            return back_to_login
        if access.guard_locked_seconds():
            # 这一次错误刚好把全服务那本账点着了：让浏览器去看「已锁定、还要等多久」，
            # 而不是显示一句「密码不对」再让人接着试
            return back_to_login
        return RedirectResponse(
            f"/access?err=1&next={quote(next_path, safe='')}", status_code=303,
        )
    # 输对了：只清这台设备自己的计数。全服务那本账不动 —— 否则主人自己在手机上输一次
    # 密码，就把别人已经试掉的次数清零、锁也解开了。要清全局账的是面板上的「立即解锁」
    # 和主人改访问密码。
    _clear_device_failures(_device_key(client_host, user_agent))
    remembered = access.remember_device(client_host, user_agent,
                                        origin=_request_origin(request))
    if not remembered:
        return RedirectResponse(
            f"/access?err=1&next={quote(next_path, safe='')}", status_code=303,
        )
    device_id, token = remembered
    log.info(log_text("设备通过访问密码（%s，%s），已加入信任设备"), client_host, device_id)
    response = RedirectResponse(next_path, status_code=303)
    _set_cookie(response, f"{device_id}.{token}", max_age=TRUSTED_COOKIE_MAX_AGE)
    return response


# 同源校验：Cookie 是 samesite=lax，别的网站跨站发 POST 浏览器不会带上它；但同站的其它
# 页面、或者被挂在同域名下的东西能带。所以再核一下来源：浏览器发 POST 时会带 Origin
# （或至少 Sec-Fetch-Site），对不上就不是我们自己的页面。
def _same_origin(request: Request) -> bool:
    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if site and site not in ("same-origin", "none"):
        return False
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return True
    try:
        from urllib.parse import urlsplit
        parsed = urlsplit(origin)
    except ValueError:
        return False
    host = (request.headers.get("host") or "").strip().lower()
    return bool(parsed.netloc) and parsed.netloc.lower() == host


@access_gate_router.post("/api/access/logout")
async def access_logout(request: Request):
    """不再信任当前设备：忘掉它（那一行从信任设备里删掉），并清掉它的 Cookie。"""
    if not _same_origin(request):
        return JSONResponse({"ok": False, "error": "cross_origin"}, status_code=403)
    device_id = access.trusted_device_id(
        request.cookies.get(access.COOKIE_NAME),
        user_agent=request.headers.get("user-agent"),
    )
    if device_id:
        access.forget_device(device_id)
    response = JSONResponse({"ok": True, "removed": bool(device_id)})
    response.delete_cookie(access.COOKIE_NAME, path="/")
    return response


@access_gate_router.get("/api/access/status")
async def access_status(request: Request):
    """解锁页 / 面板要的当前状态（不含任何凭据）。

    ``locked_seconds`` 是「全服务那本账还要锁多久」，谁问都一样 —— 它不是凭据，
    写在前端的倒计时里用。
    """
    cookie = request.cookies.get(access.COOKIE_NAME)
    user_agent = request.headers.get("user-agent")
    return {
        "lan_enabled": access.lan_enabled(),
        "password_required": access.password_required(),
        "trusted": access.is_trusted(cookie, user_agent=user_agent),
        "device_id": access.trusted_device_id(cookie, user_agent=user_agent) or "",
        "locked_seconds": access.guard_locked_seconds(),
    }
