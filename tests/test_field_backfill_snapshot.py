"""字段回填保存旧快照与保留首份原文的回归测试。"""
import json

from common.db import connect, upsert_conversation
from extractor.web_scraper import WebChatScraper
from tests.conftest import insert_message

CONV = "conv_1"


def _scraper_with(conn):
    s = WebChatScraper(incremental=False)
    s._db_conn = conn
    return s


def _capture(content, **extra):
    data = {
        "content": content,
        "msg_type": "text",
        "content_json": "",
        "ref_msg": None,
        "modify": None,
        "type_code": 1,
        "awe_type": 0,
        "is_recalled": 0,
        "visible": 0,
        "image_src": None,
        "card_icon_dir": None,
        "share_cover_dir": None,
    }
    data.update(extra)
    return data


def test_refresh_fields_keeps_original_capture_and_local_media(temp_db):
    conn = connect(foreign_keys=True)
    upsert_conversation(conn, CONV, name="会话")
    old = _capture("旧文本")
    insert_message(
        conn, "srv_1", CONV, seq=1, content="旧文本", msg_type=1,
        raw_data=json.dumps(old, ensure_ascii=False), media_local_path="images/old.jpg",
    )
    conn.commit()
    s = _scraper_with(conn)
    new_msg = _capture("新文本", modify={"kinds": ["edit"], "edited": True}, fields={"1": "x"})
    new_msg["server_id"] = "1"

    s._store_messages([new_msg], CONV, refresh=True)
    row = conn.execute(
        "SELECT content, raw_data, media_local_path FROM messages WHERE msg_id = 'srv_1'"
    ).fetchone()
    assert row["content"] == "新文本"
    assert row["media_local_path"] == "images/old.jpg"
    capture = json.loads(row["raw_data"])
    assert capture["content"] == "新文本"
    assert json.loads(capture["previous_capture"])["content"] == "旧文本"

    # 第二次回填即便正文没变，也要保留最早那份原有消息，别把“原有”覆盖成回填后的版本。
    s._store_messages([new_msg], CONV, refresh=True)
    row2 = conn.execute(
        "SELECT raw_data FROM messages WHERE msg_id = 'srv_1'"
    ).fetchone()
    assert json.loads(json.loads(row2["raw_data"])["previous_capture"])["content"] == "旧文本"


def test_refresh_fields_without_visible_change_has_no_previous_capture(temp_db):
    conn = connect(foreign_keys=True)
    upsert_conversation(conn, CONV, name="会话")
    old = _capture("没变化")
    insert_message(
        conn, "srv_2", CONV, seq=1, content="没变化", msg_type=1,
        raw_data=json.dumps(old, ensure_ascii=False),
    )
    conn.commit()
    s = _scraper_with(conn)
    changed_capture = _capture("没变化", card_icon_dir="card_icons/same.jpg")
    same_msg = dict(changed_capture)
    same_msg["server_id"] = "2"
    same_msg["fields"] = {"1": "x"}

    # 把旧快照也补上同一个卡片图路径后，再回填一次；这次没有可见字段变化。
    conn.execute(
        "UPDATE messages SET raw_data = ? WHERE msg_id = 'srv_2'",
        (json.dumps(changed_capture, ensure_ascii=False),),
    )
    conn.commit()
    s._store_messages([same_msg], CONV, refresh=True)
    row = conn.execute(
        "SELECT raw_data FROM messages WHERE msg_id = 'srv_2'"
    ).fetchone()
    assert "previous_capture" not in json.loads(row["raw_data"])
