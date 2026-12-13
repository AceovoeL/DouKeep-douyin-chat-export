"""把「以前没存下来」的表情与卡片图补下来（媒体本地化的一部分）。

有两类消息在旧版本里漏了：

* **「小火人」表情（aweType=519）** —— 早先不在表情名单里，落库成了普通消息
  （``msg_type=0``），图没下载，只剩 ``content`` 里那几个字（「笑死」「续火花」）。
* **卡片自带的图** —— 群邀请卡的群头像、豆包卡（aweType=6001）的封面，以前压根
  不下载。

它们的下载地址都还在 ``raw_data.content_json`` 里（``url.url_list`` / ``icon`` /
``cover_url``），所以不用重新抓包，拿旧消息补一次下载就能把历史补回来。
注意**抖音的链接是带签名的**：过期了（403）谁也救不回来，只能把还没过期的先存下。

三个入口共用这一份实现：

* 采集时（``extractor/web_scraper.py`` 每轮结束）自动补一次；
* 面板「媒体下载 → 下载历史图片」（``backend/control_panel.py``）里一起补；
* 直接跑 ::func:`backfill_media` 也能当命令行小工具用。
"""
from __future__ import annotations

import json
import os

from common import card_icons, media_retry
from common.message_kinds import share_cover_url, VIDEO_SHARE_AWE_TYPES
from common.paths import EMOJI_DIR

#: 一条 SQL 挑出「该补图」的行：表情（含 519）、卡片。SQLite 的 json_extract
#: 不一定可用（编译选项各异），所以用 LIKE 粗筛，再在 Python 里精确判定
#: （见 :func:`backfill_row_media`）—— 粗筛宁可多放几条进去，也不能漏。
#: 真实库里的 content_json 是**双层编码**（``\"aweType\":519``），但测试和别的写入
#: 路径可能存成普通 JSON（``"aweType": 519``），所以两种键名、两种空格都列上。
#: 注意别只写 `%519%`：那会命中正文/URL 里带这三个数字的普通消息（实测两万条）。
#: msg_type=2 要求 media_url 非空：没地址的表情下载不来，别每次都白跑一趟。
def _json_like_patterns(key: str, value: str) -> tuple[str, ...]:
    """``("aweType", "519")`` → 四种 ``LIKE`` 片段。

    键和值都可能被转义一层（``\\"aweType\\":\\"群聊邀请\\"``），所以各来一遍。
    """
    quoted = f'"{key}"'
    escaped = f'\\"{key}\\"'
    return (
        f'{quoted}:{value}',
        f'{escaped}:{value}',
        f'{quoted}: {value}',
        f'{escaped}: {value}',
    )


#: 「落成普通消息」的表情（515 / 517 / 519 / 520）：当年不在名单里，落库时 msg_type 是 0，
#: 上面那条「msg_type=2」捞不到它们，只能靠载荷里的 aweType 粗筛。名单从 card_icons 取，
#: 以后再加类型不用改这里（520 就是用户 2026-10-11 反馈漏掉的那种）。
_LOOSE_EMOJI_HINTS = tuple(
    hint
    for awe in sorted(card_icons.LOOSE_EMOJI_AWE_TYPES, key=int)
    for hint in _json_like_patterns("aweType", awe)
)

_ROW_HINTS = (
    _LOOSE_EMOJI_HINTS
    + _json_like_patterns("aweType", "6001")
    + _json_like_patterns("type_desc", '"群聊邀请"')
    + _json_like_patterns("type_desc", '\\"群聊邀请\\"')
    # 「聊天火花」关系卡：卡片上那颗火花（姐妹 / 兄弟 / 伴侣 / 死党各不相同）也得存下来。
    # 认的是 card_key + card_type（见 common/card_icons.py 的 is_fire_card）。
    + _json_like_patterns("card_key", f'"{card_icons.FIRE_CARD_KEY}"')
    + _json_like_patterns("card_key", f'\\"{card_icons.FIRE_CARD_KEY}\\"')
    # 「彩蛋福袋」卡：上半部分那张插图是带签名的临时链接，老库里的也要补下来。
    # 认 card_key 和 aweType 两样（老样本偶尔只给其中一个）。
    + _json_like_patterns("card_key", f'"{card_icons.EASTER_REDPACK_CARD_KEY}"')
    + _json_like_patterns("card_key", f'\\"{card_icons.EASTER_REDPACK_CARD_KEY}\\"')
    + _json_like_patterns("aweType", str(card_icons.EASTER_REDPACK_AWE_TYPE))
    # 分享卡（视频/图文/动图/文章）的封面：和群头像一样是带签名的临时链接，
    # 以前只记链接不下载，过期后卡片显示「封面已失效」。老库里的也要补一次。
    + tuple(
        hint
        for awe in sorted(VIDEO_SHARE_AWE_TYPES)
        for hint in _json_like_patterns("aweType", str(awe))
    )
)
_MEDIA_ROW_WHERE = (
    "(("
    # 表情：有 media_url 或载荷里带 url_list 才有地址可下
    "msg_type = 2 AND (media_url LIKE 'http%' OR raw_data LIKE '%url_list%')"
    ") OR ("
    # 卡片（有载荷才谈得上"从旧载荷里补图"）
    "raw_data IS NOT NULL AND raw_data <> '' AND ("
    + " OR ".join(f"raw_data LIKE '%{hint}%'" for hint in _ROW_HINTS)
    + ")))"
)
_MEDIA_ROW_COLUMNS = "msg_id, msg_type, media_url, media_local_path, raw_data, content"


def is_media_payload(cj: dict, msg_type=None) -> bool:
    """这条载荷是不是「该补图」的那几种：卡片、分享卡封面，或表情（含 515/517/519/520）。"""
    if card_icons.card_icon_url(cj):
        return True
    if share_cover_url(cj):
        return True
    if str(cj.get("aweType")) in card_icons.EMOJI_AWE_TYPES:
        return True
    # 老数据里 msg_type=2 就是表情，哪怕 aweType 已经看不出来
    return msg_type == 2


def content_json(row: dict) -> dict:
    """行里的 ``raw_data.content_json``（可能是字符串，也可能缺失）。"""
    raw = row.get("raw_data")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = None
    if not isinstance(raw, dict):
        return {}
    cj = raw.get("content_json")
    if isinstance(cj, str):
        try:
            cj = json.loads(cj)
        except (ValueError, TypeError):
            return {}
    return cj if isinstance(cj, dict) else {}


def has_media_source(row: dict) -> bool:
    """这条现在真的下得动吗：载荷里认得出来，并且有地址。"""
    cj = content_json(row)
    if cj and is_media_payload(cj, row.get("msg_type")):
        if card_icons.card_icon_url(cj):
            return True
        if share_cover_url(cj):
            return True
        if emoji_media_url(cj, row.get("media_url")):
            return True
    # 老数据可能连载荷都没有，只剩数据库里记着的地址；msg_type=2 就是表情，照下。
    return row.get("msg_type") == 2 and str(row.get("media_url") or "").startswith("http")


def pending_signature(row: dict) -> str:
    """这次会拿哪个地址去试 —— 只用来判断「地址有没有换」。

    地址过期是常态，记下来的地址没变就不用再试；重新抓到消息、载荷里换成新签名的
    链接时签名会变，那时才值得再试一次。
    """
    cj = content_json(row)
    if cj:
        icons = card_icons.card_icon_urls(cj)
        if icons:
            return icons[0]
        cover = share_cover_url(cj)
        if cover:
            return cover
        url = emoji_media_url(cj, row.get("media_url"))
        if url:
            return url
    url = row.get("media_url")
    return url if isinstance(url, str) else ""


def iter_media_rows(conn, *, exclude: set[str] | None = None) -> list[dict]:
    """还没存下图、但**现在确实下得动**的行（表情 + 卡片）。

    SQL 那一步只是粗筛（可能多放几条进来）；这里再用 ``has_media_source`` 过一遍，
    免得把"连地址都没有"的记录也算成待补、白记一堆失败。

    ``exclude`` 是调用方已经处理过的 msg_id（例如面板那轮图片回填自己下过、
    只是失败的条目），别再算第二遍。
    """
    rows = conn.execute(
        f"SELECT {_MEDIA_ROW_COLUMNS} FROM messages "
        f"WHERE (media_local_path IS NULL OR media_local_path = '') AND {_MEDIA_ROW_WHERE}",
    ).fetchall()
    exclude = exclude or set()
    return [row for row in (dict(r) for r in rows)
            if row["msg_id"] not in exclude and has_media_source(row)]


def backfill_media(conn, *, limit: int | None = None, on_progress=None,
                   exclude: set[str] | None = None, force: bool = False,
                   on_total=None, on_item=None) -> dict:
    """把缺的表情/卡片图补下来，成功的那几条顺手写回 ``media_local_path``。

    ⚠️ 这个函数**必须在打开 ``conn`` 的同一个线程里跑**（sqlite3 的连接不能跨线程）。
    面板那边是另开一个连接、整段丢进 ``run_in_executor`` 执行的，进度靠
    ``on_progress`` 回调（每处理一条调一次）带回主线程。

    ``exclude``：调用方自己已经处理过的 msg_id，别重复统计。

    force：忽略「以前补不下来」的记录、全部重试（面板手动点「下载历史图片」时用）。
    默认 False —— 链接过期的那些不再每轮重试，否则收尾要白等好几分钟。

    返回 {"total", "ok", "failed", "skipped", "paths"}：paths 是
    msg_id → 相对路径；skipped 是这次按失败记录直接跳过的条数（一次请求都没发）。

    on_total：待办条数定下来时回调一次，调用方拿它先把进度条的分母加上（不然会出现
    「已完成 1700 / 总数 61」这种对不上的数字）。

    on_item：每处理完一条回调一次 on_item(msg_id, status, reason)，status 是
    "ok" / "fail" / "skip"。面板拿它记「逐条明细」，用户能看到具体是哪一条
    没下到、为什么。不传就什么也不做，命令行那边的行为不变。
    """
    rows = iter_media_rows(conn, exclude=exclude)
    if force:
        # 手动「重新补」：以前的失败记录作废，全部再试一遍
        media_retry.clear(conn, kinds=("media",))
    pending = []
    skipped = 0
    for row in rows:
        signature = pending_signature(row)
        if not force and media_retry.should_skip(conn, row["msg_id"], "media", signature):
            skipped += 1
            if on_item is not None:
                on_item(row["msg_id"], "skip", "以前确认下不来（链接过期），这条跳过")
            continue
        pending.append((row, signature))
    if limit is not None:
        pending = pending[:limit]
    result = {"total": len(pending), "ok": 0, "exists": 0, "failed": 0,
              "skipped": skipped, "paths": {}}
    if on_total is not None:
        # 调用方（面板）要拿它先把「总数」加上去：否则进度条会拿这一二百条去对
        # 前面几十条，出现「已完成 1700 / 总数 61」这种对不上的数字。
        on_total(result["total"])
    for index, (row, signature) in enumerate(pending, start=1):
        # created 只在这次真的写盘时才有内容：靠它分清「新存」和「以前就存好了」，
        # 否则每点一次「下载历史图片」都会把本地早就有的那些又算一遍成功。
        created: list = []
        rel, source, error = attempt_row_media(row, created)
        if not rel:
            result["failed"] += 1
            # 记下来：链接过期的下次不再白试（见 common/media_retry.py）
            media_retry.note_failure(
                conn, row["msg_id"], "media",
                signature=source or signature, exc=error,
            )
        else:
            conn.execute(
                "UPDATE messages SET media_local_path = ?, "
                "media_url = COALESCE(NULLIF(media_url, ''), ?) WHERE msg_id = ?",
                (rel, source, row["msg_id"]),
            )
            if created:
                result["ok"] += 1
            else:
                result["exists"] += 1
            result["paths"][row["msg_id"]] = rel
            media_retry.note_success(conn, row["msg_id"], "media")
        if on_item is not None:
            if not rel:
                on_item(row["msg_id"], "fail", str(error or "没下到（地址多半已过期）"))
            elif created:
                on_item(row["msg_id"], "ok", "")
            else:
                on_item(row["msg_id"], "skip", "本地早就存好了，这次没下载")
        if on_progress is not None:
            on_progress(index, result)
    if result["ok"] or result["failed"]:
        conn.commit()
    return result


def backfill_row(row: dict) -> str | None:
    """单独补一条：返回相对 ``data/media`` 的路径，补不到返回 None。"""
    return backfill_row_media(row)[0]


def backfill_row_media(row: dict, created: list | None = None) -> tuple[str | None, str | None]:
    """补一条，返回 (相对路径, 这条用的原始下载地址)。"""
    path, source, _error = attempt_row_media(row, created)
    return path, source


def attempt_row_media(row: dict, created: list | None = None) -> tuple[str | None, str | None, BaseException | None]:
    """补一条，连失败原因一起带出来，给 media_retry 判断要不要再试。

    下载函数自己会把 403 / 网络错误吞掉只返回 None，所以用一个 errors 列表把异常
    接住（见 card_icons.save_card_icon 的 error_out）。
    """
    errors: list = []
    path, source = _attempt_row_media(row, errors, created)
    return path, source, (errors[0] if errors else None)


def _attempt_row_media(row: dict, errors: list,
                       created: list | None = None) -> tuple[str | None, str | None]:
    """补一条，返回 (相对路径, 这条用的原始下载地址)。

    地址要一起带出来：老数据里 ``media_url`` 往往是空的（小火人当初就是当普通消息
    存的），补完之后把它记上，下次就不会再被当成"缺图"。
    """
    cj = content_json(row)
    if cj and is_media_payload(cj, row.get("msg_type")):
        # 喂食卡的封面是两张图（背景 + 食物），**两张都要补**（少一张就是残缺的封面）。
        # media_local_path 只能记一个，就记存下来的第一张；另一张阅读端照样按 ?url=
        # 找得到本地那份（见 backend/media_files.py 的补拉路径）。
        icons = card_icons.card_icon_urls(cj)
        if icons:
            first = None
            for url in icons:
                rel = card_icons.save_card_icon(url, errors, created=created)
                if rel and first is None:
                    first = (rel, url)
            if first:
                return first
        # 分享卡（视频/图文/动图/文章）的封面：存进 card_icons/，和群头像同一套
        # 落地缓存。media_url 顺手记上原始链接，下次不再当成缺图。
        cover = share_cover_url(cj)
        if cover:
            rel = card_icons.save_card_icon(cover, errors, created=created)
            if rel:
                return rel, cover
        url = emoji_media_url(cj, row.get("media_url"))
        return save_emoji_media(cj, row.get("media_url"), errors, created=created), url
    # 连载荷都没有的老表情：数据库里记着的地址就是唯一线索
    url = row.get("media_url")
    if row.get("msg_type") == 2 and isinstance(url, str) and url.startswith("http"):
        return save_emoji_media({}, url, created=created), url
    # SQL 那一步只是粗筛，这里把命中的"其它东西"挡掉
    return None, None


def emoji_media_url(cj: dict, row_url: str | None = None) -> str:
    """表情的图：优先数据库里记的 media_url，没有就回载荷里找。"""
    if isinstance(row_url, str) and row_url.startswith("http"):
        return row_url
    return card_icons.image_url(cj.get("url"))


def save_emoji_media(cj: dict, row_url: str | None = None,
                    errors: list | None = None,
                    created: list | None = None) -> str | None:
    """下载表情图（明文 CDN 链接），存进 ``data/media/emoji/``。"""
    url = emoji_media_url(cj, row_url)
    if not url:
        return None
    from extractor.web_scraper import _save_emoji

    os.makedirs(EMOJI_DIR, exist_ok=True)
    try:
        return _save_emoji(url, EMOJI_DIR, created=created)
    except Exception as exc:  # 过期链接 / 网络问题：这条补不了，别把整轮打断
        if errors is not None:
            errors.append(exc)
        return None
