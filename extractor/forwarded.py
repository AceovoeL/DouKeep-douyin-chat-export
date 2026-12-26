"""Merged-record resource decoding, based on Android ShareMergeDownloader.

Network/authentication is supplied by the caller: this module never copies
browser cookies to a different domain. See docs/merged-forward-records.md.
"""
import asyncio
import json
import re
from urllib.parse import urlsplit

import httpx

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from common.i18n import log_text

OBJECT_URL_PATH = "/aweme/v1/im_communication/merge_msg_card/get_object_url/"
WEB_OBJECT_URL_PATH = "/aweme/v1/web/im_communication/merge_msg_card/get_object_url/"
MAX_RESOURCE_BYTES = 16 * 1024 * 1024
MAX_MESSAGES = 1000


def _list(value):
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, list):
        raise ValueError("合并记录列表格式错误")
    return value


def _message_id(message):
    value = message.get("server_message_id")
    if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise ValueError("合并记录消息 ID 无效")
    return str(value)


def decode_resource(data: bytes, skey: str) -> list[dict]:
    """Decode nonce(12) + AES-GCM ciphertext/tag; skey is hexadecimal."""
    if not 28 <= len(data) <= MAX_RESOURCE_BYTES:
        raise ValueError("合并记录资源长度无效")
    if not isinstance(skey, str) or not re.fullmatch(
        r"(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{48}|[0-9a-fA-F]{64})", skey
    ):
        raise ValueError("合并记录密钥格式错误")
    payload = json.loads(AESGCM(bytes.fromhex(skey)).decrypt(data[:12], data[12:], None))
    messages = payload.get("Messages") if isinstance(payload, dict) else None
    if not isinstance(messages, list) or not 1 <= len(messages) <= MAX_MESSAGES:
        raise ValueError("合并记录资源缺少 Messages 正文")
    ids = set()
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError("合并记录正文格式错误")
        sid = _message_id(message)
        if sid in ids:
            raise ValueError("合并记录资源包含重复消息")
        ids.add(sid)
        content = message.get("content")
        if isinstance(content, str):
            content = json.loads(content)
        if not isinstance(content, dict) or not content:
            raise ValueError("合并记录消息正文缺失")
    return messages


async def fetch_uploaded_bodies(content, request_url, download, *, access_chain=None):
    """Fetch all resource parts; return bodies only after complete validation.

    request_url(path, JSON body) returns the parsed API response. download(url,
    max_bytes) returns bytes and must enforce its limit while streaming. The
    caller must restrict downloads to trusted resource hosts and omit cookies.
    Neither callback is provided until the caller has an authenticated transport.
    """
    uploads = _list(content.get("upload_key_list", []))
    if not uploads:
        return []
    if len(uploads) > MAX_MESSAGES:
        raise ValueError("合并记录资源数量过多")
    skey = content.get("skey")
    descriptors = _list(content.get("msg_ids", []))
    expected = [str(d["msg_id"]) for d in descriptors]
    if not expected or len(expected) > MAX_MESSAGES or len(set(expected)) != len(expected):
        raise ValueError("合并记录消息索引无效")
    messages = {}
    keys = set()
    for upload in uploads:
        if not isinstance(upload, dict):
            raise ValueError("合并记录资源索引无效")
        uri, count = upload.get("key"), upload.get("count")
        if (not isinstance(uri, str) or not uri.startswith("douyin-im-merge-share/")
                or uri in keys or type(count) is not int or not 1 <= count <= MAX_MESSAGES):
            raise ValueError("合并记录资源索引无效")
        keys.add(uri)
        body = {"uri": uri}
        if access_chain is not None:
            body["access_chain"] = access_chain
        response = await request_url(OBJECT_URL_PATH, body)
        if not isinstance(response, dict) or response.get("status_code") != 0:
            raise ValueError("合并记录资源接口未返回成功状态")
        url = response.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ValueError("合并记录资源链接无效")
        part = decode_resource(await download(url, MAX_RESOURCE_BYTES), skey)
        if len(part) != count:
            raise ValueError("合并记录资源条数不符")
        for message in part:
            sid = _message_id(message)
            if sid not in expected or sid in messages:
                raise ValueError("合并记录资源与消息索引不符")
            messages[sid] = message
    if set(messages) != set(expected):
        raise ValueError("合并记录资源正文不完整")
    return [messages[sid] for sid in expected]


async def _request_web_url(page, path, body):
    # Serialize in Python so access-chain IDs never round-trip through JS Number.
    result = await page.evaluate("""async ({path, body}) => {
        if (location.origin !== 'https://www.douyin.com')
            throw new Error('需要抖音网页登录上下文');
        const r = await fetch(path + '?aid=6383&device_platform=webapp', {
            method: 'POST', credentials: 'include',
            headers: {'Content-Type': 'application/json'}, body,
            signal: AbortSignal.timeout(15000),
        });
        return {status: r.status, body: await r.text()};
    }""", {"path": WEB_OBJECT_URL_PATH, "body": json.dumps(body)})
    if result.get("status") != 200:
        raise ValueError("合并记录资源接口请求失败")
    payload = json.loads(result["body"])
    # The web service omits status_code on success (verified with a real card).
    # Error responses do include it; do not mask explicit nonzero status codes.
    if isinstance(payload, dict) and "status_code" not in payload and payload.get("url"):
        payload["status_code"] = 0
    return payload


def _check_resource_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.username or parsed.password
            or parsed.port not in (None, 443)
            or not re.fullmatch(r"p[0-9]+-aweme-im-merge-share-sign\.byteimg\.com",
                                parsed.hostname or "")):
        raise ValueError("合并记录资源链接不是已验证的下载域名")


async def _download_resource(url, max_bytes):
    _check_resource_url(url)
    # Signed resource URL is sufficient. Never send login cookies to the CDN.
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise ValueError("合并记录资源超过下载大小限制")
            return bytes(data)


async def fetch_web_uploaded_bodies(page, content, *, access_chain=None):
    async def request(path, body):
        return await _request_web_url(page, path, body)
    return await fetch_uploaded_bodies(
        content, request, _download_resource, access_chain=access_chain,
    )


def _object(value):
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, dict) else {}


async def _materialize_forward_media(page, bodies, msg_id):
    from extractor.im_media import (
        collect_cenc_jobs, collect_live_photo_jobs, materialize_bodies,
    )
    materialize_bodies(bodies)
    # 普通视频与实况图那段小视频一起入队：两者解密方式一样，只是密钥字段不同
    # （见 extractor/video_downloader.save_cenc_jobs 的 kind）。
    jobs = [*collect_cenc_jobs(bodies=bodies), *collect_live_photo_jobs(bodies=bodies)]
    if not jobs:
        return
    from extractor.video_downloader import save_cenc_jobs
    video_stats = await save_cenc_jobs(page, jobs)
    if video_stats.get("ok") or video_stats.get("fail"):
        print(log_text(f"  [forward] 视频补全 {msg_id}: {video_stats}"))


def _complete(content, bodies):
    if not isinstance(bodies, list):
        return False
    try:
        expected = {str(d["msg_id"]) for d in _list(content.get("msg_ids", []))}
        return bool(expected) and expected == {_message_id(b) for b in bodies}
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def _is_merge_content(content):
    if not isinstance(content, dict):
        return False
    if str(content.get("aweType")) == "13600":
        return True
    return bool(content.get("upload_key_list") and content.get("msg_ids"))


def _body_content(body):
    if not isinstance(body, dict):
        return {}
    return _object(body.get("content"))


def _body_list(value):
    return value if isinstance(value, list) else None


def _forward_ids(content):
    try:
        return {str(d["msg_id"]) for d in _list(content.get("msg_ids", []))}
    except (ValueError, KeyError, TypeError, AttributeError):
        return set()


def _node_sources(body, content):
    """返回当前合并转发节点选中的直接正文列表和两种来源是否完整。"""
    downloaded = _body_list(body.get("forwarded_bodies")) if isinstance(body, dict) else None
    inline = _body_list(content.get("inline_content"))
    downloaded_ok = _complete(content, downloaded)
    inline_ok = _complete(content, inline)
    if downloaded_ok:
        return downloaded, downloaded_ok, inline_ok
    if inline_ok:
        return inline, downloaded_ok, inline_ok
    if downloaded is not None:
        return downloaded, downloaded_ok, inline_ok
    if inline is not None:
        return inline, downloaded_ok, inline_ok
    return [], downloaded_ok, inline_ok


def _access_entry(body, content):
    sid = str(body.get("server_message_id") or "")
    if not re.fullmatch(r"[1-9][0-9]*", sid):
        return None
    conv = content.get("origin_conv_id")
    if isinstance(conv, bool) or not re.fullmatch(r"[1-9][0-9]*", str(conv or "")):
        conv = body.get("conversation_short_id")
    if isinstance(conv, bool) or not re.fullmatch(r"[1-9][0-9]*", str(conv or "")):
        return None
    return {"msg_id": int(sid), "conv_id": int(conv)}


def _nested_chains(body, content, parent_chain):
    """嵌套转发可尝试的访问链：父链加自身、仅自身、父链、无链。"""
    chains = []
    entry = _access_entry(body, content)
    if entry and parent_chain:
        chains.append([*parent_chain, entry])
    if entry:
        chains.append([entry])
    if parent_chain:
        chains.append(list(parent_chain))
    chains.append(None)
    unique = []
    seen = set()
    for chain in chains:
        key = json.dumps(chain, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            unique.append(chain)
    return unique


async def _fetch_node_bodies(page, content, chains):
    last_error = None
    for chain in chains:
        try:
            async with asyncio.timeout(60):
                bodies = await fetch_web_uploaded_bodies(page, content, access_chain=chain)
        except Exception as exc:
            last_error = exc
            continue
        if bodies:
            return bodies, chain
        last_error = ValueError("合并记录资源正文为空")
    raise last_error if last_error is not None else ValueError("合并记录资源正文为空")


async def _fill_merge_children(bodies, chain, page, depth, errors):
    changed = False
    failed = False
    for body in bodies or []:
        if not isinstance(body, dict) or depth > 32:
            continue
        content = _body_content(body)
        if not _is_merge_content(content):
            continue
        child_changed, child_failed = await _fill_merge_node(
            body, content, _nested_chains(body, content, chain), page, depth, errors,
        )
        changed = changed or child_changed
        failed = failed or child_failed
    return changed, failed


async def _fill_merge_node(body, content, chains, page, depth, errors):
    if depth > 32:
        errors.append("ForwardTooDeep")
        return False, True
    changed = False
    failed = False
    active_chain = chains[0] if chains else None
    direct, downloaded_ok, inline_ok = _node_sources(body, content)
    if not (downloaded_ok or inline_ok) and content.get("upload_key_list") and _forward_ids(content):
        try:
            fetched, used_chain = await _fetch_node_bodies(page, content, chains or [None])
        except Exception as exc:
            errors.append(type(exc).__name__)
            failed = True
        else:
            direct = fetched
            body["forwarded_bodies"] = fetched
            active_chain = used_chain
            changed = True
    child_changed, child_failed = await _fill_merge_children(
        direct, active_chain, page, depth + 1, errors,
    )
    if child_changed:
        changed = True
        if body.get("forwarded_bodies") is not direct:
            body["forwarded_bodies"] = direct
    failed = failed or child_failed
    return changed, failed


def _forward_missing_fetchable(body, content, depth=0):
    if depth > 32 or not _is_merge_content(content):
        return False
    direct, downloaded_ok, inline_ok = _node_sources(body, content)
    if not (downloaded_ok or inline_ok) and content.get("upload_key_list") and _forward_ids(content):
        return True
    for child in direct:
        if not isinstance(child, dict):
            continue
        child_content = _body_content(child)
        if _is_merge_content(child_content) and _forward_missing_fetchable(child, child_content, depth + 1):
            return True
    return False


def missing_body_conversations(rows):
    """带资源包但本地没有完整正文的合并转发，按会话统计条数。

    rows 是 (msg_id, conv_id, raw_data) 序列。外层正文完整、内层转发缺正文的
    记录也要算进来；旧格式没有可下载资源，仍由本地原始消息解析。
    """
    grouped = {}
    for msg_id, conv_id, raw_data in rows:
        try:
            raw = _object(raw_data)
            content = _object(raw.get("content_json"))
        except (ValueError, TypeError):
            continue
        if not _forward_missing_fetchable(raw, content):
            continue
        key = str(conv_id or "")
        entry = grouped.setdefault(key, {"conv_id": key, "count": 0, "msg_ids": []})
        entry["count"] += 1
        entry["msg_ids"].append(str(msg_id))
    return list(grouped.values())


async def backfill_uploaded_forwards(page, conn, conv_id, short_id, *, gate=None, on_result=None):
    """Fill archived resources after scraping; failed retrieval leaves rows intact.

    gate 是异步回调，返回 False 时中途停止；on_result(msg_id, status, detail)
    用来报告每条结果，status 为 ok / already / failed / skipped。
    """
    stats = {"succeeded": 0, "failed": 0, "cached": 0}

    def report(msg_id, status, detail=""):
        if on_result is None:
            return
        try:
            on_result(msg_id, status, detail)
        except Exception:
            pass

    backup = conn.execute(
        "SELECT 1 FROM sqlite_temp_master WHERE type='table' AND name='msg_backup'"
    ).fetchone()
    rows = conn.execute(
        "SELECT msg_id, raw_data FROM messages WHERE conv_id=? "
        "AND raw_data LIKE '%upload_key_list%' ORDER BY timestamp DESC", (conv_id,),
    ).fetchall()
    for row in rows:
        if gate is not None and not await gate():
            stats["stopped"] = True
            break
        msg_id, original_raw = row[0], row[1]
        try:
            raw = _object(original_raw)
            content = _object(raw.get("content_json"))
            if str(content.get("aweType")) != "13600":
                continue
            chain = [{"msg_id": int(msg_id.removeprefix("srv_")), "conv_id": int(short_id)}]
            direct, downloaded_ok, inline_ok = _node_sources(raw, content)
            had_complete = downloaded_ok or inline_ok
            fetched = False
            cached_row = False
            wrote = False
            errors = []
            if not had_complete:
                used_backup = False
                if backup:
                    old = conn.execute("SELECT raw_data FROM temp.msg_backup WHERE msg_id=?", (msg_id,)).fetchone()
                    if old:
                        old_raw = _object(old[0])
                        if _object(old_raw.get("content_json")) == content and _complete(content, old_raw.get("forwarded_bodies")):
                            direct = _body_list(old_raw.get("forwarded_bodies")) or []
                            raw["forwarded_bodies"] = direct
                            cached_row = True
                            used_backup = True
                            wrote = True
                if not used_backup and content.get("upload_key_list") and _forward_ids(content):
                    async with asyncio.timeout(60):
                        bodies = await fetch_web_uploaded_bodies(page, content, access_chain=chain)
                    if not bodies:
                        report(msg_id, "skipped", "empty")
                        continue
                    direct = bodies
                    raw["forwarded_bodies"] = bodies
                    fetched = True
                    wrote = True
            nested_changed, nested_failed = await _fill_merge_children(
                direct, chain, page, 1, errors,
            )
            if nested_changed:
                wrote = True
                if raw.get("forwarded_bodies") is not direct:
                    raw["forwarded_bodies"] = direct
            if not had_complete and raw.get("forwarded_bodies") is not direct:
                raw["forwarded_bodies"] = direct
            if wrote:
                # Preserve content_json and avoid overwriting a concurrently changed row.
                cur = conn.execute("UPDATE messages SET raw_data=? WHERE msg_id=? AND raw_data=?",
                                   (json.dumps(raw, ensure_ascii=False), msg_id, original_raw))
                conn.commit()
                if cur.rowcount == 0:
                    stats["skipped"] = stats.get("skipped", 0) + 1
                    report(msg_id, "skipped", "changed")
                    continue
            if nested_failed:
                stats["failed"] += 1
                report(msg_id, "failed", errors[-1] if errors else "NestedForwardError")
            elif fetched or nested_changed:
                stats["succeeded"] += 1
                report(msg_id, "ok")
            elif cached_row:
                stats["cached"] += 1
                report(msg_id, "ok")
            else:
                stats["cached"] += 1
                report(msg_id, "already")
            try:
                await _materialize_forward_media(page, direct, msg_id)
            except Exception as media_exc:
                print(log_text(f"  [forward] 媒体补全失败 {msg_id}: {type(media_exc).__name__}"))
        except Exception as exc:
            stats["failed"] += 1
            report(msg_id, "failed", type(exc).__name__)
            # Exception messages can contain a signed URL/key. Log only the type.
            print(log_text(f"  [forward] 正文补全失败 {msg_id}: {type(exc).__name__}"))
    return stats
