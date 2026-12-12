"""Resolve Douyin merged records from preserved inline bodies and local messages.

13600 has two observed formats: msg_ids/list_content (summary only), and
is_new_mr_share + inline_content (full MessageBody objects). Parse in Python
so 64-bit message/user IDs never pass through JavaScript floating point.
"""
import json
import time


def as_object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


def content_json(message):
    raw = as_object(message.get("raw_data"))
    return as_object(raw.get("content_json")) or as_object(message.get("content"))


def _array(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


from common.message_kinds import is_view_once
from common.card_icons import EMOJI_AWE_TYPES as _EMOJI_AWE_TYPES
from common.card_icons import MUSIC_CARD_AWE_TYPE


def _bubble_id_from_ext(ext):
    """合并转发正文把气泡信息放在 ext 里：键名以 a:chat_bubble 结尾，值是 JSON 串。

    它跟原始消息包里的 fields.f9 长得不一样：f9 是 a:chat_bubble\x12 后面跟
    {"bubble_id": ...}，而内嵌正文的 ext 直接给 {"a:chat_bubble": "{\"bubble_id\": ...}"}。
    取不到就是空串。
    """
    if not isinstance(ext, dict):
        return ""
    from common.bubble_assets import is_valid_bubble_id

    for key, value in ext.items():
        if not str(key).endswith("chat_bubble"):
            continue
        payload = value
        if isinstance(payload, str):
            start = payload.find("{")
            parsed = None
            if start >= 0:
                try:
                    parsed = json.loads(payload[start:])
                except (ValueError, TypeError):
                    parsed = None
            payload = parsed
        if isinstance(payload, dict):
            bubble_id = str(payload.get("bubble_id") or "").strip()
            if is_valid_bubble_id(bubble_id):
                return bubble_id
    return ""


def _bubble_id_of(payload):
    """取气泡装饰 ID（合并转发的正文里也要能认出它）。

    转发记录的内嵌正文是重新拼出来的 MessageBody，气泡信息只跟原消息包在一起：优先查
    本地原始消息的 raw_data，退而查内嵌正文本身。取不到就是空串。
    """
    from common.bubble_assets import bubble_id_from_raw_data

    raw = payload
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = None
    found = _bubble_id_from_ext(raw.get("ext")) if isinstance(raw, dict) else ""
    if found:
        return found
    try:
        return bubble_id_from_raw_data(payload) or ""
    except (TypeError, ValueError, KeyError):
        return ""


# Share-card aweTypes used by the main scraper / preview UI. 800 is the older
# video share; 11054+ is the current web video/photo share; 10500 is a quoted
# comment (must not be lumped in with 11054); 11029 is goods. 10401 is
# dual-purpose: goods cards *and* "view once" text messages (see is_view_once).
_SHARE_AWETYPES = {
    "800", "801", "803", "805",
    "10401", "10500", "11029",
    "11054", "11055", "11063", "11066", "11067", "11069", "11070",
}


_VIDEO_SHARE_AWETYPES = {
    "800", "801", "803", "805",
    "11054", "11055", "11063", "11066", "11067", "11069", "11070",
}


def _descriptor_awe(descriptor):
    value = descriptor.get("awe_type", descriptor.get("aweType"))
    return "" if value in (None, "") else str(value)


def _is_share_payload(cj, awe):
    # aweType=10401 with real text and no card fields is a "view once" text
    # message; the scraper stores it as plain text, so merged records must too.
    if is_view_once(cj):
        return False
    if awe in _SHARE_AWETYPES:
        return True
    # Dynamic photo/article/goods layouts (e.g. 分享图文) share these fields.
    # Do not key off cover_url alone: aweType=9000 watch-together also has one.
    if awe in {"9000", "13600"}:
        return False
    text = str(cj.get("text") or cj.get("push_detail") or "")
    if text.startswith("[分享") or text.startswith("分享["):
        return True
    return bool(
        cj.get("im_dynamic_patch") or cj.get("awemeType")
        or cj.get("itemId") or cj.get("item_id") or cj.get("comment")
        or cj.get("content_title")
    )


def _inline_row(body, descriptor, preview, parent_id):
    cj = dict(as_object(body.get("content")))
    if not cj:
        raise ValueError("合并记录正文缺失或损坏")
    # Merged-record bodies are often flattened to aweType=0 plus "[分享视频] 标题".
    # msg_ids.awe_type still carries the original share kind (11054 vs 10500).
    desc_awe = _descriptor_awe(descriptor)
    if str(cj.get("aweType") or "") in {"", "0"} and desc_awe:
        cj["aweType"] = int(desc_awe) if desc_awe.isdigit() else desc_awe
    awe = str(cj.get("aweType", ""))
    if awe == "10500" and not cj.get("comment"):
        # Quoted-comment shares; never copy a video share's caption into comment.
        cj["comment"] = cj.get("text") or ""
    msg_type = 1
    content = cj.get("text") or cj.get("content_title") or ""
    media_url = None
    if awe in _EMOJI_AWE_TYPES:
        msg_type, content = 2, cj.get("display_name") or "[表情]"
        urls = as_object(cj.get("url")).get("url_list")
        media_url = urls[0] if isinstance(urls, list) and urls else None
    elif awe == str(MUSIC_CARD_AWE_TYPE):
        # 豆包分享卡：转发记录里当卡片画（前端 getMusicCard），正文用标题。
        msg_type, content = 1, cj.get("title") or cj.get("push_detail") or "[分享视频]"
    elif awe in {"2702", "2703", "2704"}:
        msg_type, content = 3, "[图片]"
    elif as_object(cj.get("video")).get("vid"):
        msg_type, content = 5, "[视频]"
    elif _is_share_payload(cj, awe):
        # Keep comment text for 10500; video/photo shares use title / push_detail.
        if awe == "10500" or (cj.get("comment") and awe not in _VIDEO_SHARE_AWETYPES):
            content = cj.get("comment") or content or "[分享评论]"
        else:
            # aweType=805 是「限时日常」作品分享（卡片不带标题）。
            kind = "限时日常" if awe == "805" else "视频"
            content = (
                cj.get("content_title") or cj.get("push_detail")
                or content or f"[分享{kind}]"
            )
        msg_type = 4
    elif cj.get("tips") or cj.get("resource_url"):
        msg_type = 0
    # Preserving the entire content_json also handles cards/nested records that
    # a previous scraper classified as plain text or other.
    content = content or preview.get("text") or "[消息]"
    sid = str(body.get("server_message_id") or descriptor.get("msg_id") or "")
    timestamp = body.get("create_time") or descriptor.get("create_time") or 0
    timestamp = int(timestamp)
    if timestamp > 10**14:
        timestamp //= 1_000_000
    elif timestamp > 10**11:
        timestamp //= 1000
    # 内嵌正文本身就是这条消息里最完整的一份数据（ext、message_type、status、
    # index_in_conversation_v2 都在里面）。把它整份当成 raw_data，再补一份 content_json，
    # 这样「查看 JSON」看到的内容跟本地存档的消息是同一套结构，不再只剩一点点。
    raw_packet = dict(body)
    raw_packet["content"] = cj
    raw_packet["content_json"] = json.dumps(cj, ensure_ascii=False)
    bubble_id = _bubble_id_of(raw_packet) or _bubble_id_of(cj)
    return {
        "msg_id": f"{parent_id}/srv_{sid}", "conv_id": str(body.get("conversation_id") or ""),
        "sender_uid": str(body.get("sender") or descriptor.get("uid") or ""),
        "sender_name": preview.get("nick_name") or "", "timestamp": timestamp,
        "content": content, "msg_type": msg_type, "media_url": media_url,
        "media_local_path": None, "live_video_path": None, "server_message_id": sid,
        "raw_data": json.dumps(raw_packet, ensure_ascii=False),
        "bubble_id": bubble_id or None,
    }


def _overlay_local_media(inline_row, local):
    row = dict(inline_row)
    for key in ("media_local_path", "media_url", "live_video_path",
                "voice_transcription", "voice_transcription_status", "bubble_id"):
        if local.get(key):
            row[key] = local[key]
    if not row.get("bubble_id"):
        row["bubble_id"] = _bubble_id_of(local.get("raw_data")) or None
    # 「查看 JSON」要跟查看器里一样完整：以本地原消息那份 raw_data 为主，把内嵌正文的
    # content_json 盖上去（转发里的正文分类更准），正文包里其余字段再补本地没有的。
    local_raw = as_object(local.get("raw_data"))
    inline_raw = as_object(inline_row.get("raw_data"))
    if local_raw:
        merged = dict(local_raw)
        if inline_raw.get("content_json"):
            merged["content_json"] = inline_raw["content_json"]
        for key, value in inline_raw.items():
            merged.setdefault(key, value)
        row["raw_data"] = json.dumps(merged, ensure_ascii=False)
    return row


def resolve_forward(message, conn, *, ancestors=(), budget=None, fetch_media=True,
                    media_budget=None, media_deadline=None):
    cj = content_json(message)
    if str(cj.get("aweType")) != "13600":
        return None
    from extractor.im_media import ensure_row_media

    budget = budget if budget is not None else [1000]
    media_budget = media_budget if media_budget is not None else [40]
    descriptors = _array(cj.get("msg_ids"))
    downloaded = _array(as_object(message.get("raw_data")).get("forwarded_bodies"))
    inline = {str(b.get("server_message_id")): b
              for b in [*downloaded, *_array(cj.get("inline_content"))]}
    previews = {str(b.get("msgid")): b for b in _array(cj.get("list_content"))}
    ids = [str(d.get("msg_id")) for d in descriptors] or list(inline) or list(previews)
    descriptor_map = {str(d.get("msg_id")): d for d in descriptors}
    # Preview nicknames identify senders, not just the first three rows.
    sender_names = {}
    for sid, preview in previews.items():
        uid = str(inline.get(sid, {}).get("sender") or descriptor_map.get(sid, {}).get("uid") or "")
        if uid and preview.get("nick_name"):
            sender_names[uid] = preview["nick_name"]
    result = {"title": cj.get("title") or "聊天记录", "items": [], "total": len(ids),
              "available": 0, "missing": len(ids), "complete": False}
    if len(ancestors) >= 5 or budget[0] <= 0:
        return result
    for sid in ids:
        if budget[0] <= 0:
            break
        budget[0] -= 1
        preview = previews.get(sid, {})
        # Prefer locally archived originals (including downloaded media).
        local = conn.execute("SELECT * FROM messages WHERE msg_id = ?", (f"srv_{sid}",)).fetchone()
        local_row = dict(local) if local else None
        inline_row = None
        if sid in inline:
            try:
                inline_row = _inline_row(inline[sid], descriptor_map.get(sid, {}), preview, message["msg_id"])
            except (ValueError, TypeError, IndexError):
                inline_row = None
        # Prefer inline share/card payloads when the locally archived original
        # was stored as plain text; keep downloaded media from the local row.
        if inline_row is not None and (
            local_row is None
            or (local_row.get("msg_type") == 1 and inline_row.get("msg_type") not in (None, 1))
        ):
            row = _overlay_local_media(inline_row, local_row) if local_row else inline_row
        else:
            row = local_row
        if row is not None and not row.get("bubble_id"):
            row["bubble_id"] = _bubble_id_of(row.get("raw_data")) or None
        # 本地存档不一定留住了气泡信息（老采集只存了部分字段），而合并转发的正文包
        # 里带着 ext.a:chat_bubble —— 两边凑一下，能认出多少算多少。
        if row is not None and not row.get("bubble_id") and sid in inline:
            row["bubble_id"] = _bubble_id_from_ext(as_object(inline[sid]).get("ext")) or None
        if row is None:
            row = {"msg_id": f"{message['msg_id']}/missing_{sid}", "msg_type": 1,
                   "sender_name": preview.get("nick_name") or "", "sender_uid": str(descriptor_map.get(sid, {}).get("uid") or ""),
                   "content": preview.get("text") or "[消息详情未采集]", "timestamp": 0,
                   "detail_missing": True}
        else:
            result["available"] += 1
            # 阅读端请求等不起一次十几秒的下载：过了时间预算就只挂本地已经有的文件，
            # 剩下的下次打开再补。采集端不传这个参数，照旧能补多少补多少。
            if media_deadline is not None and time.monotonic() > media_deadline:
                ensure_row_media(row, conn, fetch=False)
            else:
                ensure_row_media(row, conn, fetch=fetch_media, budget=media_budget)
            # 实况图（aweType=2704）：封面就是普通图片，会动的那段小视频在采集时存成
            # videos/<消息id>.mp4。内嵌消息没有自己的数据库行，只能按文件名约定认它。
            if not row.get("live_video_path"):
                from extractor.im_media import find_live_photo_video

                live = find_live_photo_video(
                    content_json(row),
                    row.get("server_message_id") or row.get("msg_id"),
                )
                if live:
                    row["live_video_path"] = live
            user = conn.execute("SELECT nickname FROM users WHERE uid = ?", (row.get("sender_uid", ""),)).fetchone()
            if user and user[0]:
                row["sender_name"] = user[0]
            if sid not in ancestors:
                nested = resolve_forward(
                    row, conn, ancestors=(*ancestors, sid), budget=budget,
                    fetch_media=fetch_media, media_budget=media_budget,
                    media_deadline=media_deadline,
                )
            else:
                nested = {"title": "聊天记录", "items": [], "total": 0, "available": 0,
                          "missing": 0, "complete": False}
            if nested is not None:
                row["forward_detail"] = nested
        result["items"].append(row)
    for row in result["items"]:
        if not row.get("sender_name"):
            row["sender_name"] = sender_names.get(row.get("sender_uid"), "")
    result["missing"] = result["total"] - result["available"]
    result["complete"] = bool(ids) and result["missing"] == 0
    return result


# ── 搜索：把合并转发正文摊平成一格格文字 ──────────────────────────────────────
# 搜索结果要能搜到「转发记录里面的字」，而且判定必须和查看器里显示的一致，所以这里
# 直接复用 _inline_row 的分类结果：内嵌正文优先，内嵌缺的那几条退回本地存档的原消息，
# 两边都没有才用预览文案。嵌在正文里的转发记录再往里收一层（最多 3 层）。

_FORWARD_TEXT_BUDGET = 2000
_FORWARD_TEXT_DEPTH = 3


def forward_body_texts(message, conn=None, *, depth=0, budget=None):
    """合并转发记录正文里「查看器会显示出来的那些文字」。

    Args:
        message: 那条合并转发消息（dict，至少要有 raw_data / content）。
        conn: 查本地存档原消息时用的连接；不传就只看内嵌正文与预览文案。
        depth: 递归层数，正文里再嵌一层转发记录时最多往下收 3 层。
        budget: 一次搜索最多摊多少条，默认 2000（跟 resolve_forward 同一档）。

    Returns:
        一行行文字的列表；没有正文、或者正文里只有图片这类没字的消息时是空的。
    """
    if budget is None:
        budget = [_FORWARD_TEXT_BUDGET]
    if depth > _FORWARD_TEXT_DEPTH:
        return []
    cj = content_json(message)
    if str(cj.get("aweType")) != "13600":
        return []
    descriptors = _array(cj.get("msg_ids"))
    downloaded = _array(as_object(message.get("raw_data")).get("forwarded_bodies"))
    inline = {str(b.get("server_message_id")): b
              for b in [*downloaded, *_array(cj.get("inline_content"))]}
    previews = {str(b.get("msgid")): b for b in _array(cj.get("list_content"))}
    descriptor_map = {str(d.get("msg_id")): d for d in descriptors}
    parent = str(message.get("msg_id") or "")
    texts = []
    for sid, body in inline.items():
        if budget[0] <= 0:
            break
        budget[0] -= 1
        preview = previews.get(sid, {})
        try:
            row = _inline_row(body, descriptor_map.get(sid, {}), preview, parent)
        except (ValueError, TypeError, IndexError):
            row = None
        if row is not None:
            text = str(row.get("content") or "").strip()
            if text:
                texts.append(text)
            texts.extend(forward_body_texts(row, conn, depth=depth + 1, budget=budget))
            continue
        # 内嵌正文坏了就退回预览文案，至少那几条还搜得到。
        text = str(preview.get("text") or "").strip()
        if text:
            texts.append(text)
    for descriptor in descriptors:
        if budget[0] <= 0:
            break
        sid = str(descriptor.get("msg_id"))
        if not sid or sid in inline:
            continue
        budget[0] -= 1
        local = {}
        if conn is not None:
            row = conn.execute(
                "SELECT content FROM messages WHERE msg_id = ?", (f"srv_{sid}",)
            ).fetchone()
            local = dict(row) if row is not None else {}
        text = str(local.get("content") or "").strip()
        if not text:
            text = str(previews.get(sid, {}).get("text") or "").strip()
        if text:
            texts.append(text)
    return texts


def forward_body_match(message, needle, conn=None):
    """正文里第一个命中 needle 的那行；没命中返回空串。

    匹配规则跟搜索接口一致：按字面比、不区分大小写、包含即命中。
    """
    needle = str(needle or "").strip().lower()
    if not needle:
        return ""
    for text in forward_body_texts(message, conn):
        if needle in text.lower():
            return text
    return ""


# ── 解析结果缓存 ────────────────────────────────────────────────────────────────
# 同一条转发记录经常被反复打开（关掉再点、点「重试」、从别处跳回来）。解析只读本地
# 数据，缓存一份就够；给个有效期，采集补了正文之后也能自然刷新。
_FORWARD_CACHE: dict[str, tuple[float, dict]] = {}
_FORWARD_CACHE_TTL = 300.0
_FORWARD_CACHE_MAX = 32


def clear_forward_cache() -> None:
    """清掉解析缓存（采集补完正文后、或测试里用）。"""
    _FORWARD_CACHE.clear()


def resolve_forward_cached(message, conn, *, fetch_media=True, media_budget=None,
                           media_deadline=None):
    """resolve_forward 的缓存版本：同一条记录在有效期内只解析一次。"""
    key = str(message.get("msg_id") or "")
    now = time.monotonic()
    if key:
        cached = _FORWARD_CACHE.get(key)
        if cached and now - cached[0] < _FORWARD_CACHE_TTL:
            return cached[1]
    result = resolve_forward(
        message, conn, fetch_media=fetch_media,
        media_budget=media_budget, media_deadline=media_deadline,
    )
    if key and result is not None:
        _FORWARD_CACHE[key] = (now, result)
        if len(_FORWARD_CACHE) > _FORWARD_CACHE_MAX:
            # 超量就按最旧的一批清掉，避免长时间开着阅读器时无限涨
            stale = sorted(_FORWARD_CACHE.items(), key=lambda item: item[1][0])
            for old_key, _ in stale[: len(_FORWARD_CACHE) - _FORWARD_CACHE_MAX]:
                _FORWARD_CACHE.pop(old_key, None)
    return result
