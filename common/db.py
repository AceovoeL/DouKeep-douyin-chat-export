"""Shared SQLite storage core: connection factory, schema, and writer helpers.

Previously `backend/database.py` and `extractor/models.py` each defined their
own `DB_PATH` + `get_db`, with *divergent* pragmas — the reader (backend) left
foreign keys OFF (its two-step delete relies on no cascade), while the writer
(extractor) enabled WAL + foreign_keys. That divergence is preserved here
explicitly via `connect(foreign_keys=..., wal=...)` rather than being papered
over.

The DB path is read from `common.paths.DB_PATH` at call time so tests can
repoint it at a temp file with a single monkeypatch.
"""
import json
import os
import sqlite3
import time

from common import paths
from common.i18n import log_text


#: 另一个进程正占着库时，最多等这么久（秒）再报错。采集进程和后端读接口经常同时开着
#: 同一个库，SQLite 默认只等 5 秒，等不到就整条请求 500，聊天页直接打不开。
BUSY_TIMEOUT_SECONDS = 30


def connect(*, foreign_keys: bool = False, wal: bool = False) -> sqlite3.Connection:
    """Open a connection to the chat DB.

    Args:
        foreign_keys: enable PRAGMA foreign_keys=ON (writer side).
        wal: enable PRAGMA journal_mode=WAL (writer side).
    """
    conn = sqlite3.connect(paths.DB_PATH, timeout=BUSY_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    # 连接级的兜底（python 3.11 起 timeout 参数只管「等锁」，busy_timeout 管所有忙等）。
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_SECONDS * 1000}")
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    os.makedirs(os.path.dirname(paths.DB_PATH), exist_ok=True)
    conn = connect(foreign_keys=True, wal=True)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            uid TEXT PRIMARY KEY,
            nickname TEXT,
            avatar_url TEXT,
            unique_id TEXT
        );

        CREATE TABLE IF NOT EXISTS conversations (
            conv_id TEXT PRIMARY KEY,
            conv_type INTEGER DEFAULT 1,
            name TEXT,
            participant_uids TEXT DEFAULT '[]',
            last_message_time INTEGER DEFAULT 0,
            message_count INTEGER DEFAULT 0,
            display_count INTEGER,
            -- 阅读端算好的「真正显示出来的条数」（见 backend/database.py）。跟
            -- display_count 分开存：采集端只维护 display_count，阅读端只写这一列，
            -- 两边互不覆盖。NULL = 还没算过 / 数据变了要重算。
            display_count_computed INTEGER,
            spark_days INTEGER,
            spark_icon TEXT,
            -- 「1 天后消失」「重燃中 2/3」这类状态原文；有值时 spark_days 是 0
            spark_note TEXT,
            collected_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS messages (
            msg_id TEXT PRIMARY KEY,
            conv_id TEXT NOT NULL,
            sender_uid TEXT,
            sender_name TEXT,
            content TEXT,
            msg_type INTEGER DEFAULT 1,
            media_url TEXT,
            media_local_path TEXT,
            -- 实况图（会动的图）里那段小视频；静态封面照旧存在 media_local_path，
            -- 两列分开才不会互相覆盖（见 extractor/video_downloader.py）。
            live_video_path TEXT,
            timestamp INTEGER,
            seq INTEGER DEFAULT 0,
            raw_data TEXT,
            ref_msg TEXT,
            FOREIGN KEY (conv_id) REFERENCES conversations(conv_id)
        );

        CREATE TABLE IF NOT EXISTS voice_transcriptions (
            msg_id TEXT PRIMARY KEY,
            message_id TEXT NOT NULL,
            text_result TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'success',
            error TEXT,
            updated_at INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (msg_id) REFERENCES messages(msg_id) ON DELETE CASCADE
        );

        -- 消息原始数据包：抓取时把抖音返回的整包 protobuf 字段原样留档。
        -- 抖音会复用同一个字段表达不同行为（第 11 号字段既做撤回时间、又做编辑时间、
        -- 又做表情快捷回复时间），只挑固定字段解析会丢掉区分它们的信息，
        -- 所以整包字段单独存一张表，messages.raw_data 只放轻量摘要。
        CREATE TABLE IF NOT EXISTS message_packets (
            msg_id TEXT PRIMARY KEY,
            conv_id TEXT,
            captured_at INTEGER NOT NULL DEFAULT 0,
            size INTEGER NOT NULL DEFAULT 0,
            packet TEXT,
            fields TEXT
        );

        -- 补媒体时「试过、补不下来」的记录（见 common/media_retry.py）。
        -- 链接过期的别再每轮采集都重试一遍，否则收尾要白等好几分钟。
        CREATE TABLE IF NOT EXISTS media_retry (
            msg_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            signature TEXT NOT NULL DEFAULT '',
            attempts INTEGER NOT NULL DEFAULT 0,
            last_at INTEGER NOT NULL DEFAULT 0,
            permanent INTEGER NOT NULL DEFAULT 0,
            reason TEXT,
            PRIMARY KEY (msg_id, kind)
        );

        CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conv_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_messages_seq ON messages(conv_id, seq);
        CREATE INDEX IF NOT EXISTS idx_messages_content ON messages(content);
        CREATE INDEX IF NOT EXISTS idx_voice_transcriptions_status
            ON voice_transcriptions(status);
        CREATE INDEX IF NOT EXISTS idx_message_packets_conv
            ON message_packets(conv_id);
    """)
    # ── 迁移：给旧库补列 ──────────────────────────────────────────────────────
    #
    # 每一列都单独 try，因为旧库里可能已经有这一列了。**只有「列已存在」算正常**：
    # 以前这里把任何 OperationalError 都吞掉，库正被采集进程锁着（database is locked）
    # 或者库文件坏了，也会被当成「这一列已经有了」继续启动，日志里一点痕迹都没有，
    # 之后所有读这一列的接口都报 no such column。
    migrations = (
        ("messages", "ref_msg", "TEXT"),
        ("messages", "live_video_path", "TEXT"),
        ("conversations", "avatar_url", "TEXT"),
        ("conversations", "display_count", "INTEGER"),
        ("conversations", "display_count_computed", "INTEGER"),
        ("conversations", "spark_days", "INTEGER"),
        ("conversations", "spark_icon", "TEXT"),
        ("conversations", "spark_note", "TEXT"),
        ("conversations", "collected_at", "INTEGER"),
    )
    for table, column, column_type in migrations:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" in str(exc).lower():
                continue                      # 旧库已经有这一列：正常
            # 别的错误（库被锁、库坏了、磁盘满…）：记下来，但别拦着启动 ——
            # 读端对缺列是容忍的（按「还没算过」处理），下次启动再补。
            print(log_text(f"[!] 补列 {table}.{column} 失败：{exc}（下次启动会再试）"))
    conn.commit()
    conn.close()


def upsert_user(conn, uid, nickname=None, avatar_url=None, unique_id=None):
    conn.execute(
        """INSERT INTO users (uid, nickname, avatar_url, unique_id)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(uid) DO UPDATE SET
             nickname=COALESCE(excluded.nickname, nickname),
             avatar_url=COALESCE(excluded.avatar_url, avatar_url),
             unique_id=COALESCE(excluded.unique_id, unique_id)""",
        (uid, nickname, avatar_url, unique_id),
    )


def upsert_conversation(conn, conv_id, conv_type=1, name=None, participant_uids=None, avatar_url=None):
    participants = json.dumps(participant_uids or [])
    conn.execute(
        """INSERT INTO conversations (conv_id, conv_type, name, participant_uids, avatar_url)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(conv_id) DO UPDATE SET
             conv_type=COALESCE(excluded.conv_type, conv_type),
             name=COALESCE(excluded.name, name),
             participant_uids=COALESCE(excluded.participant_uids, participant_uids),
             avatar_url=COALESCE(excluded.avatar_url, avatar_url)""",
        (conv_id, conv_type, name, participants, avatar_url),
    )


def update_conversation_stats(conn, conv_id):
    """刷新会话的原始条数与最后消息时间，并把两列「显示条数」都标为待重算。

    `display_count`（采集端自己的那列）和 `display_count_computed`（阅读端算好的那列）
    一起置 NULL，表示「数据变了，之前算的不作数了」。阅读端算出来之后只写
    `display_count_computed`，不会去动 `display_count`。
    """
    conn.execute(
        """UPDATE conversations SET
             message_count = (SELECT COUNT(*) FROM messages WHERE conv_id = ?),
             last_message_time = (SELECT MAX(timestamp) FROM messages WHERE conv_id = ?),
             display_count = NULL,
             display_count_computed = NULL
           WHERE conv_id = ?""",
        (conv_id, conv_id, conv_id),
    )


def update_conversation_spark(conn, conv_id, days, icon=None, note=None):
    """记录会话的火花天数；icon 传 None 时保留上一次存好的图。

    ``note`` 是「1 天后消失」这种即将熄灭的原文：这时天数不是它，
    页面上只画灰色火花 + 这句话（见 frontend/src/components/SparkBadge.vue）。
    """
    conn.execute(
        """UPDATE conversations SET
             spark_days = ?,
             spark_icon = COALESCE(?, spark_icon),
             spark_note = ?
           WHERE conv_id = ?""",
        (int(days or 0), icon or None, str(note or "").strip() or None, conv_id),
    )


def clear_conversation_spark(conn, conv_id):
    """这个会话当前没有火花：天数、图标和「N 天后消失」一起清掉。"""
    conn.execute(
        """UPDATE conversations
              SET spark_days = 0, spark_icon = NULL, spark_note = NULL
            WHERE conv_id = ?""",
        (conv_id,),
    )


def mark_conversation_collected(conn, conv_id, when=None):
    """记录「数据统计截至」：这个会话本次采集第一次调消息 API 的 Unix 秒。

    存的是采集动作发生的时刻（显示时按本地时区展开），不是最新一条消息的发送时间。
    """
    if when is None:
        when = int(time.time())
    conn.execute(
        "UPDATE conversations SET collected_at = ? WHERE conv_id = ?",
        (int(when), conv_id),
    )


def upsert_voice_transcription(conn, msg_id, message_id, text_result="",
                               status="success", error=None, updated_at=None):
    """Insert or replace the native Douyin voice-recognition result.

    ``text_result`` is allowed to be empty on a successful recognition (for
    example, a silent recording), so callers must use ``status`` rather than
    the text value to decide whether a message needs another request.
    """
    if updated_at is None:
        updated_at = int(time.time())
    conn.execute(
        """INSERT INTO voice_transcriptions
           (msg_id, message_id, text_result, status, error, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(msg_id) DO UPDATE SET
             message_id=excluded.message_id,
             text_result=excluded.text_result,
             status=excluded.status,
             error=excluded.error,
             updated_at=excluded.updated_at""",
        (str(msg_id), str(message_id), text_result or "", str(status), error,
         int(updated_at)),
    )
