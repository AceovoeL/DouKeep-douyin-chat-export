"""这一轮修复的回归测试：一次性升级脚本、密码新旧格式、API 令牌、显示条数新列、消息 ID 游标。

每一条都对应一个真实出过问题的地方，改坏了这里会先红。
"""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

import backend.database as database
import backend.main as main
import common.config as config
import common.upgrade_migrations as upgrade_migrations
from common import access, passwords
from tests.conftest import insert_conversation, insert_message


@pytest.fixture
def client():
    return TestClient(main.app)


# ── 一次性升级脚本 ────────────────────────────────────────────────────────────

def test_upgrade_runs_once_and_records_the_marker(tmp_path, monkeypatch):
    """第一次启动跑、之后永远不再跑：标记写在配置的 migrations 里。"""
    monkeypatch.setattr(config.paths, "CONFIG_PATH", str(tmp_path / "panel_config.json"))
    config.save_config({"api_token": "tok"})

    assert upgrade_migrations.run_once() == ["fixpack-2026-12"]
    cfg = config.load_config()
    assert cfg["migrations"]["fixpack-2026-12"]["applied_at"] > 0
    assert cfg["api_token_issued_at"] > 0, "老配置里的令牌要补上签发时间，免得升级后立刻过期"

    assert upgrade_migrations.run_once() == [], "第二次启动不许再跑"


def test_upgrade_never_overwrites_a_corrupt_config(tmp_path, monkeypatch):
    """配置文件读不出来时跳过，而且一个字节都不许改写（那可是用户自己的设置）。"""
    path = tmp_path / "panel_config.json"
    path.write_text("{ 这不是 JSON", encoding="utf-8")
    monkeypatch.setattr(config.paths, "CONFIG_PATH", str(path))

    assert upgrade_migrations.run_once() == []
    assert path.read_text(encoding="utf-8") == "{ 这不是 JSON"


def test_upgrade_keeps_existing_values(tmp_path, monkeypatch):
    """迁移只补字段，不动用户已有的设置。"""
    monkeypatch.setattr(config.paths, "CONFIG_PATH", str(tmp_path / "panel_config.json"))
    config.save_config({
        "api_token": "tok", "api_token_issued_at": 123, "password_hash": "h",
        "lan_access": True, "custom_filters": ["张三"],
    })

    upgrade_migrations.run_once()

    cfg = config.load_config()
    assert cfg["api_token"] == "tok"
    assert cfg["api_token_issued_at"] == 123
    assert cfg["password_hash"] == "h"
    assert cfg["lan_access"] is True
    assert cfg["custom_filters"] == ["张三"]


# ── 密码：旧格式能登录，登录后自动换成新格式 ──────────────────────────────────

def test_new_hash_round_trip():
    stored = passwords.hash_password("hello")
    assert stored.startswith("pbkdf2_sha256$")
    assert passwords.verify("hello", stored) is True
    assert passwords.verify("nope", stored) is False
    assert passwords.needs_rehash(stored) is False


def test_legacy_sha256_still_verifies_and_asks_for_rehash():
    import hashlib

    legacy = hashlib.sha256(b"hello").hexdigest()
    assert passwords.is_legacy(legacy) is True
    assert passwords.verify("hello", legacy) is True
    assert passwords.verify("nope", legacy) is False
    assert passwords.needs_rehash(legacy) is True


def test_login_upgrades_the_stored_hash(tmp_path, monkeypatch):
    """主人输对密码的那一刻，旧的无盐 sha256 被换成新格式。"""
    import hashlib

    monkeypatch.setattr(config.paths, "CONFIG_PATH", str(tmp_path / "panel_config.json"))
    config.save_config({"password_hash": hashlib.sha256(b"secret").hexdigest()})
    monkeypatch.setattr(main, "_get_password_hash", config.get_password_hash)

    assert main._password_matches("secret", config.get_password_hash()) is True
    main._upgrade_password_hash("secret")

    stored = config.load_config()["password_hash"]
    assert stored.startswith("pbkdf2_sha256$")
    assert passwords.verify("secret", stored) is True


def test_access_password_verify_and_rehash(tmp_path, monkeypatch):
    monkeypatch.setattr(config.paths, "CONFIG_PATH", str(tmp_path / "panel_config.json"))
    access.invalidate_cache()
    access.set_password("pw")
    assert access.verify_password("pw") is True
    assert access.verify_password("bad") is False
    assert access.password_hash().startswith("pbkdf2_sha256$")


# ── API 令牌：过期、轮换、只认请求头 ──────────────────────────────────────────

def test_api_token_expires_and_reports_it(client, monkeypatch, temp_db):
    monkeypatch.setattr(main, "_get_password_hash", lambda: main._hash_password("secret"))
    monkeypatch.setattr(config, "get_api_token", lambda: "apitok")
    # 签发时间在有效期之外 → 已过期
    monkeypatch.setattr(config, "api_token_expires_at",
                        lambda cfg=None: int(time.time()) - 10)

    r = client.get("/api/stats", headers={"Authorization": "Bearer apitok"})
    assert r.status_code == 401
    assert r.json()["error"] == "api_token_expired"


def test_api_token_rotate_replaces_the_old_one(tmp_path, monkeypatch):
    monkeypatch.setattr(config.paths, "CONFIG_PATH", str(tmp_path / "panel_config.json"))
    config.save_config({"api_token": "old", "api_token_issued_at": 1})

    result = config.rotate_api_token()

    assert result["token"] != "old"
    assert config.get_api_token() == result["token"]
    assert result["expires_at"] == result["issued_at"] + config.API_TOKEN_TTL


def test_token_in_query_is_rejected_unless_ephemeral(client, monkeypatch, temp_db):
    """网址里的 token 只认截图页的短命令牌：登录令牌和 API 令牌走网址一律不认。"""
    monkeypatch.setattr(main, "_get_password_hash", lambda: main._hash_password("secret"))
    monkeypatch.setattr(config, "get_api_token", lambda: "apitok")
    monkeypatch.setattr(config, "api_token_expires_at", lambda cfg=None: None)

    assert client.get("/api/stats?token=apitok").status_code == 401

    main.register_ephemeral_token("short", time.time() + 60)
    try:
        assert client.get("/api/stats?token=short").status_code == 200
    finally:
        main.revoke_ephemeral_token("short")
    assert client.get("/api/stats?token=short").status_code == 401


def test_auth_check_accepts_the_cookie(client, monkeypatch):
    """用 Cookie 登录的浏览器不该被判成未登录（以前 auth_check 只看请求头和网址参数）。"""
    monkeypatch.setattr(main, "_get_password_hash", lambda: main._hash_password("secret"))
    token = client.post("/api/auth/login", json={"password": "secret"}).json()["token"]
    r = client.get("/api/auth/check", cookies={"auth_token": token})
    assert r.json()["authenticated"] is True


def test_docs_are_off_by_default():
    paths = {getattr(route, "path", "") for route in main.app.routes}
    assert "/docs" not in paths
    assert "/redoc" not in paths
    assert "/openapi.json" not in paths


# ── 显示条数：只写新列，不碰采集端那一列 ─────────────────────────────────────

def _seed(conv_id, count, hidden_every=0):
    conn = database.get_db()
    insert_conversation(conn, conv_id, "会话")
    for i in range(1, count + 1):
        if hidden_every and i % hidden_every == 0:
            insert_message(conn, f"{conv_id}-m{i}", conv_id, i, content="{}", msg_type=0, timestamp=i)
        else:
            insert_message(conn, f"{conv_id}-m{i}", conv_id, i, content=f"msg{i}", timestamp=i)
    conn.execute(
        "UPDATE conversations SET message_count = ?, display_count = 5, display_count_computed = NULL "
        "WHERE conv_id = ?", (count, conv_id),
    )
    conn.commit()
    conn.close()


def test_computed_count_goes_to_the_new_column_only(temp_db):
    _seed("c1", 10, hidden_every=5)
    database.get_conversations()
    conn = database.get_db()
    row = conn.execute(
        "SELECT display_count, display_count_computed FROM conversations WHERE conv_id = 'c1'"
    ).fetchone()
    conn.close()
    assert row["display_count_computed"] == 8
    assert row["display_count"] == 5, "采集端那一列不许被读端改写"


def test_scraper_change_invalidates_the_new_column(temp_db):
    _seed("c1", 10)
    database.get_conversations()
    conn = database.get_db()
    conn.execute("UPDATE conversations SET message_count = 11, display_count_computed = NULL "
                 "WHERE conv_id = 'c1'")
    conn.commit()
    conn.close()
    items, _ = database.get_conversations()
    assert items[0]["display_count"] == 10


# ── 消息 ID 游标：后台重排序号之后翻页仍然正确 ────────────────────────────────

def test_msg_id_cursor_survives_a_renumber(temp_db):
    """采集端每次抓完都会把 seq 重排成 1..N —— 用消息 ID 当游标就不会翻错。"""
    _seed("c1", 10)
    conn = database.get_db()
    conn.execute("UPDATE messages SET seq = seq + 100 WHERE conv_id = 'c1'")
    conn.commit()
    conn.close()

    items, _ = database.get_messages("c1", page_size=100, before_msg_id="c1-m6")
    assert [m["msg_id"] for m in items] == [f"c1-m{i}" for i in range(1, 6)]

    items, _ = database.get_messages("c1", page_size=100, after_msg_id="c1-m6")
    assert [m["msg_id"] for m in items] == [f"c1-m{i}" for i in range(7, 11)]

    # around 是「从锚点前 N 条开始的一页」（页大小照 page_size），不是只给 N 条
    items, _ = database.get_messages("c1", page_size=3, around_msg_id="c1-m6", around_offset=2)
    assert [m["msg_id"] for m in items] == ["c1-m4", "c1-m5", "c1-m6"]


def test_unknown_anchor_raises_lookup_error(temp_db):
    _seed("c1", 3)
    with pytest.raises(LookupError):
        database.get_messages("c1", page_size=100, before_msg_id="nope")


def test_message_routes_accept_msg_id_and_404_on_unknown_anchor(client, temp_db):
    _seed("c1", 5)
    r = client.get("/api/conversations/c1/messages?page_size=100&before_msg_id=c1-m3")
    assert r.status_code == 200
    assert [m["msg_id"] for m in r.json()["items"]] == ["c1-m1", "c1-m2"]
    assert client.get("/api/conversations/c1/messages?before_msg_id=zzz").status_code == 404


# ── 会话列表：排序兜底 + 搜索词转义 ───────────────────────────────────────────

def test_conversation_list_order_is_stable_for_equal_times(temp_db):
    conn = database.get_db()
    insert_conversation(conn, "a", "甲", last_message_time=100)
    insert_conversation(conn, "b", "乙", last_message_time=100)
    insert_conversation(conn, "c", "丙", last_message_time=100)
    conn.commit()
    conn.close()
    first = [item["conv_id"] for item in database.get_conversations(page_size=2)[0]]
    second = [item["conv_id"] for item in database.get_conversations(page=2, page_size=2)[0]]
    assert first == ["c", "b"]
    assert second == ["a"]
    assert set(first + second) == {"a", "b", "c"}, "同一秒的三条不能重复也不能漏"


def test_conversation_search_escapes_wildcards(temp_db):
    conn = database.get_db()
    insert_conversation(conn, "a", "100% 完成")
    insert_conversation(conn, "b", "正常会话")
    conn.commit()
    conn.close()
    items, _ = database.get_conversations(search="%")
    assert [item["conv_id"] for item in items] == ["a"], "搜 % 不能匹配全部会话"


# ── 按天统计不把时间戳 0 的空记录算进去 ───────────────────────────────────────

def test_daily_stats_skip_zero_timestamps(temp_db):
    conn = database.get_db()
    insert_conversation(conn, "c1", "会话")
    insert_message(conn, "m1", "c1", 1, content="a", timestamp=1700000000)
    insert_message(conn, "m2", "c1", 2, content="b", timestamp=0)
    conn.commit()
    conn.close()
    dates = [row["date"] for row in database.get_daily_stats("c1", tz_hours=8)]
    assert "1970-01-01" not in dates
    assert len(dates) == 1
