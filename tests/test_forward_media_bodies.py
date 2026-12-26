"""合并转发正文补全：候选识别、进度回调与面板任务联动。"""
import asyncio
import json

from tests.conftest import insert_conversation, insert_message


KEY = "12" * 32
INNER = 1000000000000000046
OUTER = 7721044342218966577


def _body(sid, text="完整正文"):
    return {
        "server_message_id": sid,
        "sender": 1,
        "create_time": 1700000000000,
        "content": json.dumps({"aweType": 0, "text": text}, ensure_ascii=False),
    }


def _forward_raw(inner_ids=(INNER,), *, complete=False, inline=False, old=False):
    cj = {
        "aweType": 13600,
        "msg_ids": [{"msg_id": sid} for sid in inner_ids],
        "list_content": [{"msgid": inner_ids[0], "nick_name": "甲", "text": "摘要"}],
    }
    raw = {}
    if not old:
        cj["skey"] = KEY
        cj["upload_key_list"] = [
            {"key": "douyin-im-merge-share/v01/key", "count": len(inner_ids)}
        ]
        if inline:
            cj["inline_content"] = [_body(sid) for sid in inner_ids]
        if complete:
            raw["forwarded_bodies"] = [_body(sid) for sid in inner_ids]
    raw["content_json"] = json.dumps(cj, ensure_ascii=False)
    return json.dumps(raw, ensure_ascii=False)


def test_missing_body_conversations_finds_only_incomplete_new_format():
    from extractor.forwarded import missing_body_conversations

    rows = [
        ("srv_1", "conv_a", _forward_raw()),
        ("srv_2", "conv_a", _forward_raw(inline=True)),
        ("srv_3", "conv_a", _forward_raw(complete=True)),
        ("srv_4", "conv_b", _forward_raw(old=True)),
        ("srv_5", "conv_a", _forward_raw()),
        ("srv_bad", "conv_a", "not-json"),
    ]
    assert missing_body_conversations(rows) == [
        {"conv_id": "conv_a", "count": 2, "msg_ids": ["srv_1", "srv_5"]}
    ]


def test_backfill_reports_progress_and_preserves_failed_row(temp_db, monkeypatch):
    from backend import database
    from extractor import forwarded

    conn = database.get_db()
    insert_conversation(conn, "0:1:1:2", "测试")
    insert_message(conn, "srv_111", "0:1:1:2", 1, raw_data=_forward_raw())
    insert_message(conn, "srv_222", "0:1:1:2", 2, raw_data=_forward_raw((INNER + 1,)))
    conn.commit()

    async def no_media(*args, **kwargs):
        return None

    monkeypatch.setattr(forwarded, "_materialize_forward_media", no_media)
    calls = []

    async def fetch(page, content, *, access_chain):
        sid = content["msg_ids"][0]["msg_id"]
        calls.append(access_chain)
        if sid == INNER + 1:
            raise ValueError("no")
        return [_body(sid)]

    monkeypatch.setattr(forwarded, "fetch_web_uploaded_bodies", fetch)
    events = []
    gates = []

    async def gate():
        gates.append(1)
        return True

    stats = asyncio.run(forwarded.backfill_uploaded_forwards(
        None, conn, "0:1:1:2", "456", gate=gate,
        on_result=lambda mid, status, detail: events.append((mid, status, detail)),
    ))
    assert stats == {"succeeded": 1, "failed": 1, "cached": 0}
    assert len(calls) == 2 and len(gates) == 2
    by_id = {item[0]: item for item in events}
    assert by_id["srv_111"][1] == "ok"
    assert by_id["srv_222"][1:] == ("failed", "ValueError")
    rows = {dict(r)["msg_id"]: json.loads(dict(r)["raw_data"])
            for r in conn.execute("SELECT msg_id, raw_data FROM messages")}
    assert rows["srv_111"]["forwarded_bodies"] == [_body(INNER)]
    assert "forwarded_bodies" not in rows["srv_222"]
    conn.close()


def test_backfill_stops_when_gate_returns_false(temp_db, monkeypatch):
    from backend import database
    from extractor import forwarded

    conn = database.get_db()
    insert_conversation(conn, "0:1:1:2", "测试")
    insert_message(conn, "srv_111", "0:1:1:2", 1, raw_data=_forward_raw())
    conn.commit()
    called = []

    async def fetch(*args, **kwargs):
        called.append(1)
        return [_body(INNER)]

    monkeypatch.setattr(forwarded, "fetch_web_uploaded_bodies", fetch)

    async def gate():
        return False

    stats = asyncio.run(forwarded.backfill_uploaded_forwards(
        None, conn, "0:1:1:2", "456", gate=gate,
    ))
    assert stats.get("stopped") is True
    assert called == []
    conn.close()


def _panel_state(monkeypatch):
    from backend import control_panel as cp
    from backend.panel.media_details import DetailList

    state = {
        "status": "idle", "total": 0, "done": 0, "ok": 0, "exists": 0,
        "failed": 0, "resources": 0, "video_total": 0, "video_ok": 0,
        "video_skipped": 0, "video_fail": 0, "body_total": 0, "body_done": 0,
        "body_ok": 0, "body_fail": 0, "body_skipped": 0, "phase": "media",
        "message": "", "started_at": None, "finished_at": None,
        "paused": False, "stop": False, "details": DetailList(),
    }
    monkeypatch.setattr(cp, "_forward_media_state", state)
    monkeypatch.setattr(cp._media_log, "start", lambda *a, **k: 0.0)
    monkeypatch.setattr(cp._media_log, "finish", lambda *a, **k: None)
    return cp, state


def _seed_forward_db():
    from backend import database

    original = _forward_raw()
    conn = database.get_db()
    insert_conversation(conn, "0:1:1:2", "测试")
    insert_message(conn, f"srv_{OUTER}", "0:1:1:2", 1, raw_data=original)
    insert_message(conn, "srv_old", "0:1:1:2", 2, raw_data=_forward_raw(old=True))
    conn.commit()
    conn.close()
    return original


def _patch_forward_job(monkeypatch, *, fetch_fail=False):
    import extractor.forwarded as ef
    import extractor.im_media as im
    import extractor.video_downloader as vd
    import extractor.web_scraper as ws

    seen = {"short": [], "closed": 0, "fetched": [], "media": [], "video": []}

    class FakeScraper:
        def __init__(self):
            self.page = object()

        async def launch(self):
            return None

        async def wait_for_login(self):
            return True

        async def navigate_to_chat(self):
            return None

        async def _acquire_short_id(self, conv_id, name):
            seen["short"].append((conv_id, name))
            return "456"

        async def close(self):
            seen["closed"] += 1

    monkeypatch.setattr(ws, "WebChatScraper", FakeScraper)

    async def fake_fetch(page, content, *, access_chain):
        seen["fetched"].append(access_chain)
        if fetch_fail:
            raise ValueError("offline")
        return [_body(content["msg_ids"][0]["msg_id"])]

    monkeypatch.setattr(ef, "fetch_web_uploaded_bodies", fake_fetch)

    async def no_body_media(*args, **kwargs):
        return None

    monkeypatch.setattr(ef, "_materialize_forward_media", no_body_media)

    def fake_materialize(raw, **kwargs):
        seen["media"].append(raw)
        return {"new": 0, "existing": 0}

    monkeypatch.setattr(im, "materialize_forward_card", fake_materialize)

    async def fake_video_backfill(**kwargs):
        seen["video"].append(kwargs)
        return {"total": 0, "ok": 0, "skipped": 0, "fail": 0}

    monkeypatch.setattr(vd, "backfill", fake_video_backfill)
    return seen


def test_forward_job_backfills_bodies_and_keeps_media_and_video(temp_db, monkeypatch):
    from backend import database
    from backend import forwarded as bf

    cp, state = _panel_state(monkeypatch)
    original = _seed_forward_db()
    seen = _patch_forward_job(monkeypatch)
    bf._FORWARD_CACHE["x"] = (0.0, {})

    asyncio.run(cp._run_forward_media_backfill())

    assert state["status"] == "completed"
    assert state["body_total"] == 1 and state["body_ok"] == 1 and state["body_fail"] == 0
    assert seen["short"] == [("0:1:1:2", "测试")]
    assert seen["fetched"] == [[{"msg_id": OUTER, "conv_id": 456}]]
    assert seen["closed"] == 1
    assert len(seen["media"]) == 2
    assert len(seen["video"]) == 1 and seen["video"][0]["forwarded_only"] is True
    assert state["message"].startswith("完成：")
    assert "补全正文 1 条" in state["message"]
    assert bf._FORWARD_CACHE == {}
    conn = database.get_db()
    row = dict(conn.execute("SELECT raw_data FROM messages WHERE msg_id=?",
                            (f"srv_{OUTER}",)).fetchone())
    raw = json.loads(row["raw_data"])
    assert raw["forwarded_bodies"] == [_body(INNER)]
    assert raw["content_json"] == json.loads(original)["content_json"]
    conn.close()


def test_body_failure_does_not_block_media_and_video(temp_db, monkeypatch):
    from backend import database

    cp, state = _panel_state(monkeypatch)
    original = _seed_forward_db()
    seen = _patch_forward_job(monkeypatch, fetch_fail=True)

    asyncio.run(cp._run_forward_media_backfill())

    assert state["status"] == "completed"
    assert state["body_total"] == 1 and state["body_ok"] == 0 and state["body_fail"] == 1
    assert len(seen["fetched"]) == 1
    assert len(seen["media"]) == 2
    assert len(seen["video"]) == 1 and seen["video"][0]["forwarded_only"] is True
    assert "补全正文 0 条" in state["message"]
    assert "失败 1 条" in state["message"]
    conn = database.get_db()
    row = dict(conn.execute("SELECT raw_data FROM messages WHERE msg_id=?",
                            (f"srv_{OUTER}",)).fetchone())
    assert row["raw_data"] == original
    conn.close()


def test_nested_complete_outer_fills_missing_inner_bodies(temp_db, monkeypatch):
    """外层正文完整、内层转发缺正文时，也要拉取内层并写进外层正文树。"""
    from backend import database
    from backend.forwarded import resolve_forward
    from extractor import forwarded

    conn = database.get_db()
    insert_conversation(conn, "0:1:1:2", "测试")
    outer_id = OUTER + 1
    nested_id = OUTER + 2
    grand_ids = (OUTER + 3, OUTER + 4)
    nested_cj = {
        "aweType": 13600,
        "msg_ids": [{"msg_id": sid} for sid in grand_ids],
        "list_content": [{"msgid": grand_ids[0], "text": "摘要"}],
        "skey": KEY,
        "upload_key_list": [{"key": "douyin-im-merge-share/v01/nested", "count": 2}],
        "origin_conv_id": 999,
    }
    nested_body = {
        "server_message_id": nested_id,
        "sender": 1,
        "create_time": 1700000000000,
        "content": json.dumps(nested_cj, ensure_ascii=False),
    }
    outer_cj = {
        "aweType": 13600,
        "msg_ids": [{"msg_id": nested_id}],
        "list_content": [{"msgid": nested_id, "text": "[聊天记录]"}],
        "skey": KEY,
        "upload_key_list": [{"key": "douyin-im-merge-share/v01/outer", "count": 1}],
    }
    raw = {
        "content_json": json.dumps(outer_cj, ensure_ascii=False),
        "forwarded_bodies": [nested_body],
    }
    original = json.dumps(raw, ensure_ascii=False)
    insert_message(conn, f"srv_{outer_id}", "0:1:1:2", 1, raw_data=original)
    conn.commit()

    targets = forwarded.missing_body_conversations([
        (f"srv_{outer_id}", "0:1:1:2", original),
    ])
    assert targets == [{"conv_id": "0:1:1:2", "count": 1, "msg_ids": [f"srv_{outer_id}"]}]

    calls = []

    async def fetch(page, content, *, access_chain):
        calls.append(access_chain)
        assert content.get("msg_ids") == nested_cj["msg_ids"]
        return [_body(sid, f"深层{n + 1}") for n, sid in enumerate(grand_ids)]

    seen_media = []

    async def no_media(page, bodies, msg_id):
        seen_media.append(bodies)

    monkeypatch.setattr(forwarded, "fetch_web_uploaded_bodies", fetch)
    monkeypatch.setattr(forwarded, "_materialize_forward_media", no_media)

    stats = asyncio.run(forwarded.backfill_uploaded_forwards(
        None, conn, "0:1:1:2", "456",
    ))
    assert stats == {"succeeded": 1, "failed": 0, "cached": 0}
    assert calls == [[
        {"msg_id": outer_id, "conv_id": 456},
        {"msg_id": nested_id, "conv_id": 999},
    ]]
    row = dict(conn.execute("SELECT * FROM messages WHERE msg_id=?",
                            (f"srv_{outer_id}",)).fetchone())
    saved = json.loads(row["raw_data"])
    assert saved["content_json"] == json.dumps(outer_cj, ensure_ascii=False)
    assert saved["forwarded_bodies"][0]["forwarded_bodies"] == [
        _body(sid, f"深层{n + 1}") for n, sid in enumerate(grand_ids)
    ]
    # 打开外层记录时，内层转发的正文也能一起展开。
    detail = resolve_forward(row, conn, fetch_media=False)
    nested = detail["items"][0]["forward_detail"]
    assert nested["complete"] and nested["available"] == 2
    assert [item["content"] for item in nested["items"]] == ["深层1", "深层2"]
    # 媒体补全拿到的是铺平后的整棵正文树（外层正文里已经带着内层转发）。
    assert seen_media and seen_media[0][0]["forwarded_bodies"][0]["server_message_id"] == grand_ids[0]
    conn.close()
