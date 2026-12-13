"""Database access layer for the web backend (read + delete queries).

The connection factory and schema live in `common.db`; the reader uses
`connect()` with foreign keys OFF (its two-step delete relies on no cascade).
"""
import json
import threading

from common.bubble_assets import bubble_id_from_raw_data
from common.db import connect
from common.display_rules import hidden_message_ids
from common.owner import detect_owner
from common.paths import DB_PATH
from common.i18n import log_text
  # re-exported for backward compatibility


def get_db():
    return connect()


def _attach_bubble_ids(items):
    """给消息补上 bubble_id（旧库没有这一列，从 raw_data 里现取）。

    新采集的消息会在 raw_data 顶层写 bubble_id；旧消息翻 fields.f9。
    解析失败或没有装饰时补空串，前端照常画普通气泡。
    """
    for item in items:
        if item.get("bubble_id"):
            continue
        item["bubble_id"] = bubble_id_from_raw_data(item.get("raw_data"))
    return items


# 判定「显示条数」需要的列（见 common/display_rules.py）。
_DISPLAY_COLUMNS = ("msg_id, conv_id, sender_uid, msg_type, content, "
                    "timestamp, seq, raw_data")


def _load_conversation_rows(conn, conv_id):
    return [dict(row) for row in conn.execute(
        f"SELECT {_DISPLAY_COLUMNS} FROM messages WHERE conv_id = ? ORDER BY seq, msg_id",
        (conv_id,),
    )]


# ── 「显示条数」的内存缓存 ────────────────────────────────────────────────
#
# 为什么要缓存：算一次要把该会话**全部消息连同 raw_data** 读出来再逐条跑
# common/display_rules（raw_data 平均 1.8KB，实测一个 5 万条的会话要 30 秒以上）。
# 以前这件事发生在 GET /api/conversations 的请求里 —— 抓取器刚把
# conversations.display_count 置成 NULL，用户下一次打开查看器就要同步等这么久，
# 而前端那时还没有加载态，列表是空的，看着就是「暂无会话数据」（2026-10-25 排查）。
#
# 缓存键带一个「数据版本号」：抓取器改了数据就会把 display_count 置 NULL，
# 版本号跟着变，缓存自然失效，不需要谁去通知谁。
#: 会话超过这么多条就改成后台算显示条数。
#:
#: 阈值是按「读 raw_data 的代价」定的：raw_data 平均 1.8KB，几千条也就是几 MB、
#: 几十毫秒，当场算准反而更简单；上万条就上几百 MB、要几十秒，那种才必须挪到
#: 后台，绝不能让一个 HTTP 请求等着。
SYNC_DISPLAY_COUNT_LIMIT = 3000

_display_cache: dict[str, tuple[tuple, int]] = {}
#: 发送者分布也一起缓存（键是同一份数据版本，见 _display_stamp）。
_senders_cache: dict[str, tuple[tuple, list]] = {}
_display_cache_lock = threading.Lock()
#: 已经排进队列、还没算完的会话（同一会话只算一遍，别被并发的几个请求各算一遍）。
_display_warming: set[str] = set()
#: 待算队列 + 唯一的那个后台工作线程。
#:
#: 为什么只开一个线程：一个 5 万条的会话要把几百 MB 的 raw_data 从磁盘读出来，
#: 几个会话同时算就是几条这样的读流抢同一块盘，谁都更慢，还会把正常的消息请求
#: 一起拖慢。串行慢慢算，排在后面的会话只是晚几秒变准，不影响任何请求。
_display_queue: list[tuple[str, str]] = []
_display_worker: threading.Thread | None = None
#: 每清一次缓存就加一。排队时记下当时的代数，算完发现代数变了就丢弃结果 ——
#: 否则「清空之后重新排队」会被上一个回合遗留的后台任务顶掉（测试里切库时最明显）。
_display_generation = 0


#: 清空内存缓存（换库、跑测试时用）。还没算完的后台任务会作废。
def clear_display_cache():
    global _display_generation
    with _display_cache_lock:
        _display_cache.clear()
        _senders_cache.clear()
        _display_warming.clear()
        _display_queue.clear()
        _display_generation += 1


def display_count_pending():
    """还有多少个会话的显示条数在后台算（列表接口用它告诉前端「稍后会变准」）。"""
    with _display_cache_lock:
        return len(_display_warming)


def _display_stamp(conversation):
    """这份缓存对应的数据版本：库文件、条数、最后时间、以及两列「显示条数」。

    抓取器刷新统计时会把后几样一起改（两列都置 NULL），所以任何一次数据变动都会让
    旧缓存对不上号，不会读到过期的条数。库文件也进签名，是为了别让「换了一个库」
    （测试、导入数据后切换）读到上一个库的条数。
    """
    return (
        DB_PATH,
        conversation.get("message_count"),
        conversation.get("last_message_time"),
        conversation.get("display_count"),
        conversation.get("display_count_computed"),
    )


def _stored_computed(conversation) -> int | None:
    """库里存着的「阅读端算好的条数」；旧库还没有这一列时返回 None（= 还没算过）。"""
    try:
        value = conversation.get("display_count_computed")
    except (AttributeError, IndexError):
        return None
    return None if value is None else int(value)


def _write_computed_count(conv_id, value, message_count, last_message_time) -> bool:
    """把算好的显示条数写进**新列** display_count_computed（绝不碰 display_count）。

    带上算的时候记下的条数和最后时间做条件：期间采集端又抓了一批，这两样就变了，
    UPDATE 影响 0 行，这次的结果作废（下次再算）。写不进去只记日志 —— 读端还有内存
    缓存兜着，不该因为一次写库失败让请求报错。
    """
    try:
        conn = get_db()
        try:
            cur = conn.execute(
                """UPDATE conversations SET display_count_computed = ?
                   WHERE conv_id = ? AND message_count IS ? AND last_message_time IS ?""",
                (int(value), conv_id, message_count, last_message_time),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except Exception as exc:                      # noqa: BLE001 —— 写回失败不影响读
        print(log_text(f"[!] 写回显示条数失败（{conv_id}）：{exc}"))
        return False


def _count_display_rows(conn, conv_id):
    """现算「真正显示出来的条数」（贵：要读整个会话的 raw_data）。"""
    rows = _load_conversation_rows(conn, conv_id)
    if not rows:
        return 0
    return len(rows) - len(hidden_message_ids(rows))


def _warm_display_count(conv_id, db_path=None, generation=None):
    """在后台线程里把某个会话的显示条数算好，塞进内存缓存并写回新列。

    写的是 display_count_computed 这一列（采集端维护的 display_count 不动），而且带
    条件写：算完之后数据又变了就写不进去。写库失败只记日志，不影响任何请求。

    ``db_path`` / ``generation`` 是排队那一刻的库文件和缓存代数：算的是当初那个
    库，而且只要中途清过缓存（换库、测试），这次的结果就作废。
    """
    if db_path is None:
        db_path = DB_PATH
    try:
        if db_path != DB_PATH:
            return  # 库已经换了：这次排队的活作废
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT * FROM conversations WHERE conv_id = ?", (conv_id,)
            ).fetchone()
            if not row:
                return
            conversation = dict(row)
            value = _count_display_rows(conn, conv_id)
        finally:
            conn.close()
        with _display_cache_lock:
            if db_path != DB_PATH:
                return
            if generation is not None and generation != _display_generation:
                return  # 中途清过缓存：这份结果不算数
            _display_cache[conv_id] = (_display_stamp(conversation), value)
            # 值已经进缓存了，就先把这个会话从「还在后台算」里摘掉。
            # 以前是等 worker 循环走到末尾才清，这段时间里 display_count_pending()
            # 仍然报 1：界面会显示「正在计算」，测试里也表现为「算完了还说在算」。
            _display_warming.discard(conv_id)
        # 算好就落库（写的是新列 display_count_computed，display_count 原样不动）。
        # 这样进程重启之后不用再把整个会话的 raw_data 读一遍。
        _write_computed_count(
            conv_id, value,
            conversation.get("message_count"), conversation.get("last_message_time"),
        )
    except Exception:  # noqa: BLE001 —— 预热失败不该影响任何请求
        pass
    finally:
        # 出错、缺行、换库这些提前 return 的路径也要把标记摘掉，否则这个会话会永远
        # 停在「正在计算」里。只有「这次排队的代数仍然有效」时才清：清过缓存之后，
        # 同一个会话可能已经被新的队列重新登记，不能替它清。
        with _display_cache_lock:
            if generation is None or generation == _display_generation:
                _display_warming.discard(conv_id)


def _display_worker_loop():
    """一个后台线程，按排队顺序把待算的会话一个个算完。"""
    while True:
        with _display_cache_lock:
            if not _display_queue:
                global _display_worker
                _display_worker = None
                return
            conv_id, db_path, generation = _display_queue.pop(0)
        # 标记由 _warm_display_count 自己摘（成功时在缓存那一步、失败时在 finally），
        # 这里再摘一次会把「刚被重新排队的同一个会话」误清掉。
        _warm_display_count(conv_id, db_path, generation)


def _start_warm(conv_id):
    global _display_worker
    with _display_cache_lock:
        if conv_id in _display_warming:
            return
        _display_warming.add(conv_id)
        _display_queue.append((conv_id, DB_PATH, _display_generation))
        if _display_worker is not None and _display_worker.is_alive():
            return
        _display_worker = threading.Thread(
            target=_display_worker_loop, name="display-count-worker", daemon=True,
        )
        _display_worker.start()


def resolve_display_count(conn, conversation, *, warm=False):
    """会话里「真正显示出来」的消息条数。

    取值顺序：
      1. 库里阅读端算好的那一列 ``conversations.display_count_computed`` —— 算过就是它，
         进程重启也不用重算，最省事；
      2. 内存缓存 —— 这次运行算过的（含后台预热算好的）；
      3. 都没有就现算。**小会话当场算准**（几百条只是一瞬间的事，测试和
         日常小库都靠这条）；只有大会话才退回「先给个估计值 + 后台算」
         （``warm=True`` 时），绝不在这条路径上同步读几百 MB 的 raw_data。

    算出来的值只写 ``display_count_computed``，采集端那一列 ``display_count`` 从头到尾不碰。

    Args:
        warm: 允许大会话改为后台重算。列表接口传 True；只读单个会话的接口
            也传 True（用户点开的就是它，后台算好之后下一次就准了）。

    Returns:
        条数。只有「大会话 + ``warm=True`` + 还没算出来」这一种情况下，
        返回的是估计值（原始条数）。
    """
    stored = _stored_computed(conversation)
    if stored is not None:
        with _display_cache_lock:
            _display_cache[conversation["conv_id"]] = (
                _display_stamp(conversation), stored,
            )
        return stored

    conv_id = conversation["conv_id"]
    stamp = _display_stamp(conversation)
    with _display_cache_lock:
        cached = _display_cache.get(conv_id)
    if cached and cached[0] == stamp:
        return cached[1]

    raw = conversation.get("message_count")
    if raw is None:
        raw = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE conv_id = ?", (conv_id,)
        ).fetchone()[0]
    # 小会话直接算准：读几百条 raw_data 是毫秒级，没必要为了它绕一圈后台，
    # 也让「打开会话看到的条数」立刻是对的（截图、导出、测试都依赖这个）。
    if raw <= SYNC_DISPLAY_COUNT_LIMIT:
        value = _count_display_rows(conn, conv_id)
        with _display_cache_lock:
            _display_cache[conv_id] = (stamp, value)
        _write_computed_count(
            conv_id, value,
            conversation.get("message_count"), conversation.get("last_message_time"),
        )
        return value

    if warm:
        _start_warm(conv_id)

    # 大会话还没算出来：先按原始条数顶上（界面上是「N 条消息」，比显示 0 条
    # 更像话），后台算完的准确值会在下一次请求生效。
    return raw


#: 「评论 + 引用的视频」要找的那张分享卡片：按会话 + 数据版本缓存「哪个 itemId 落在哪条
#: 消息上」。不缓存的话，每渲染一条评论都要把整个会话的 raw_data 用 LIKE 扫一遍
#: （一屏几十条就是几十次全扫，大群聊几百 MB），页面明显卡顿。
_ref_index_cache: dict[str, tuple[tuple, dict[str, dict[int, str]]]] = {}
_ref_index_lock = threading.Lock()


def _referenced_video_candidates(conn, conv_id, item_id, row_count, last_ts):
    """某个 itemId 对应的分享卡片消息：{seq: msg_id}（没有就是空字典）。

    缓存键带条数和最后一条消息的时间：采集端一改数据，键就对不上，自动重算。
    """
    stamp = (DB_PATH, conv_id, row_count, last_ts)
    with _ref_index_lock:
        cached = _ref_index_cache.get(conv_id)
        if cached and cached[0] == stamp:
            return cached[1].get(item_id, {})

    from .forwarded import content_json

    index: dict[str, dict[int, str]] = {}
    for candidate in conn.execute(
        "SELECT * FROM messages WHERE conv_id=? AND raw_data LIKE '%itemId%'",
        (conv_id,),
    ):
        message = dict(candidate)
        cj = content_json(message)
        key = str(cj.get("itemId") or "")
        if not key or cj.get("related_share_video"):
            continue
        index.setdefault(key, {})[message["seq"]] = message["msg_id"]
    with _ref_index_lock:
        if len(_ref_index_cache) > 8:            # 最多留几个会话，别把内存占满
            _ref_index_cache.clear()
        _ref_index_cache[conv_id] = (stamp, index)
    return index.get(item_id, {})


def _message_by_id(conn, msg_id):
    row = conn.execute("SELECT * FROM messages WHERE msg_id=?", (msg_id,)).fetchone()
    return dict(row) if row else None


def find_referenced_video(msg_id):
    """A related_share_video contains a video ID, not a message ID.

    抖音把「评论 + 引用的视频」拆成两条消息：评论（aweType=700）只带视频
    itemId，真正的分享卡片（aweType=800）是另一条，两者发送时间只差几毫秒，
    因此卡片可能排在评论**前面**，也可能排在**后面**（库里两种都有）。
    这里先向回找 5 条、再向回之后的那 5 条向前找，一轮找不到就把窗口各扩
    大 5 条继续找，直到会话两头都查完；前后都有人引用同一个视频时，靠得
    近的那条优先（同一窗口内先回后前）。
    """
    from .forwarded import content_json
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM messages WHERE msg_id=?", (msg_id,)).fetchone()
        if not row:
            return None
        source = dict(row)
        video = content_json(source).get("related_share_video") or {}
        item_id = str(video.get("itemId") or "")
        if not item_id.isdigit():
            return None
        bounds = conn.execute(
            "SELECT MIN(seq) AS lo, MAX(seq) AS hi, COUNT(*) AS n, MAX(timestamp) AS last_ts "
            "FROM messages WHERE conv_id=?",
            (source["conv_id"],),
        ).fetchone()
        # 候选来自按会话缓存好的索引（每份数据只扫一遍），不是每条消息都全表 LIKE 一遍。
        candidates = _referenced_video_candidates(
            conn, source["conv_id"], item_id, bounds["n"], bounds["last_ts"],
        )
        if not candidates:
            return None
        seq = source["seq"]
        lo, hi = bounds["lo"], bounds["hi"]
        step = 5
        offset = 0
        while True:
            back_start = seq - offset - step
            for candidate_seq in range(seq - offset - 1, back_start - 1, -1):
                if candidate_seq in candidates:
                    return _message_by_id(conn, candidates[candidate_seq])
            forward_start = seq + offset + 1
            for candidate_seq in range(forward_start, forward_start + step):
                if candidate_seq in candidates:
                    return _message_by_id(conn, candidates[candidate_seq])
            offset += step
            if back_start <= lo and forward_start + step > hi:
                return None
    finally:
        conn.close()


def get_conversations(search=None, page=1, page_size=50):
    conn = get_db()
    offset = (page - 1) * page_size

    # 搜索词里的 % _ \ 是 LIKE 的通配符 / 转义符：转掉再比，否则搜 "%" 会匹配全部会话、
    # 搜 "a_b" 会匹配 "axb"（和 search_messages 里那套一样）。
    pattern = None
    if search:
        pattern = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    # 排序必须带一个唯一的兜底字段：两条会话的 last_message_time 落在同一秒很常见
    # （批量导入、统计写的是秒级 MAX），只按它排的话这两条的先后由 SQLite 自己定，
    # 翻页时会看到重复的会话或者漏掉一个。
    if pattern is not None:
        rows = conn.execute(
            """SELECT * FROM conversations
               WHERE name LIKE ? ESCAPE '\\'
               ORDER BY last_message_time DESC, conv_id DESC
               LIMIT ? OFFSET ?""",
            (pattern, page_size, offset),
        ).fetchall()
        total = conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE name LIKE ? ESCAPE '\\'",
            (pattern,),
        ).fetchone()[0]
    else:
        rows = conn.execute(
            """SELECT * FROM conversations
               ORDER BY last_message_time DESC, conv_id DESC
               LIMIT ? OFFSET ?""",
            (page_size, offset),
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]

    items = [dict(r) for r in rows]
    for item in items:
        item["display_count"] = resolve_display_count(conn, item, warm=True)
    conn.close()
    return items, total


def get_conversation(conv_id):
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM conversations WHERE conv_id = ?", (conv_id,)
    ).fetchone()
    item = dict(row) if row else None
    if item:
        item["display_count"] = resolve_display_count(conn, item, warm=True)
    conn.close()
    return item


def _seq_of(conn, conv_id, msg_id):
    """消息 ID → 它在库里的 seq；这条消息不在这个会话里时返回 None。"""
    row = conn.execute(
        "SELECT seq FROM messages WHERE conv_id = ? AND msg_id = ?", (conv_id, msg_id),
    ).fetchone()
    return None if row is None else row["seq"]


def get_messages(conv_id, page_size=100, before_seq=None, after_seq=None,
                 before_msg_id=None, after_msg_id=None, around_msg_id=None,
                 around_offset=50):
    """一页消息。

    游标优先用消息 ID（before_msg_id / after_msg_id / around_msg_id）：采集端每次抓完
    都会把整个会话的 seq 重排成 1..N，前端手里记着的 seq 随时会指向另一条消息，翻页
    就会重复或者漏掉；msg_id 不会变，用它当锚点稳。seq 那一套照旧支持（老页面、老
    脚本），传进来的 seq 当场按「此刻的编号」用。

    锚点消息不在这个会话里时抛 LookupError，由调用方翻译成 404。
    """
    conn = get_db()
    if before_msg_id is not None:
        before_seq = _seq_of(conn, conv_id, before_msg_id)
        if before_seq is None:
            conn.close()
            raise LookupError(before_msg_id)
    elif after_msg_id is not None:
        after_seq = _seq_of(conn, conv_id, after_msg_id)
        if after_seq is None:
            conn.close()
            raise LookupError(after_msg_id)
        # 「比这条更新的」：锚点自己已经在列表里，所以从它后面那条开始（seq > 锚点）。
    elif around_msg_id is not None:
        anchor = _seq_of(conn, conv_id, around_msg_id)
        if anchor is None:
            conn.close()
            raise LookupError(around_msg_id)
        # around 的语义是「从锚点前 N 条开始、含锚点」：下面的条件是 seq > after_seq，
        # 所以减一才是从第 N 条开始；clamp 到 -1 防止负数把最开头那条漏掉。
        after_seq = max(-1, anchor - max(0, int(around_offset)) - 1)
    message_select = """SELECT m.*,
                              vt.text_result AS voice_transcription,
                              vt.status AS voice_transcription_status,
                              vt.error AS voice_transcription_error
                       FROM messages m
                       LEFT JOIN voice_transcriptions vt ON vt.msg_id = m.msg_id
                       WHERE m.conv_id = ?"""

    if before_seq is not None:
        # 加载更早的消息（向上滚动时调用）。判断必须用 is not None：传 0 表示
        # 「已经到最早了」，用真值判断会被当成「没传」，静默返回最新一页。
        rows = conn.execute(
            message_select + " AND m.seq < ? ORDER BY m.seq DESC LIMIT ?",
            (conv_id, before_seq, page_size),
        ).fetchall()
        rows = list(reversed(rows))
    elif after_seq is not None:
        # 从指定 seq 开始向后加载（跳到开头时调用，after_seq=0 即从头）
        rows = conn.execute(
            message_select + " AND m.seq > ? ORDER BY m.seq ASC LIMIT ?",
            (conv_id, after_seq, page_size),
        ).fetchall()
    else:
        # 初始加载：最新的100条
        rows = conn.execute(
            message_select + " ORDER BY m.seq DESC LIMIT ?",
            (conv_id, page_size),
        ).fetchall()
        rows = list(reversed(rows))

    # total 是「界面上真正显示出来的条数」，不是数据库里的原始行数
    # （原始行数含抖音给双方各发一份的镜像 / 空载荷，见 common/display_rules.py）。
    # 跟会话列表走同一份缓存：这个数字没变过就不必为它重读整个会话。
    conversation = conn.execute(
        "SELECT * FROM conversations WHERE conv_id = ?", (conv_id,)
    ).fetchone()
    if conversation:
        total = resolve_display_count(conn, dict(conversation), warm=True)
    else:
        total = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE conv_id = ?", (conv_id,)
        ).fetchone()[0]

    conn.close()
    return _attach_bubble_ids([dict(r) for r in rows]), total


def get_message_page_bounds(conv_id, items):
    """Return whether messages exist on either side of a loaded page."""
    seqs = [int(item["seq"]) for item in items if item.get("seq") is not None]
    if not seqs:
        return {"has_older": False, "has_newer": False}
    conn = get_db()
    row = conn.execute(
        """SELECT
               EXISTS(SELECT 1 FROM messages WHERE conv_id = ? AND seq < ?) AS has_older,
               EXISTS(SELECT 1 FROM messages WHERE conv_id = ? AND seq > ?) AS has_newer""",
        (conv_id, min(seqs), conv_id, max(seqs)),
    ).fetchone()
    conn.close()
    return {"has_older": bool(row[0]), "has_newer": bool(row[1])}



def get_messages_by_date(conv_id, date_str, tz_hours=8, limit=5000):
    """某个自然日（按 tz_hours 时区界定）内的全部消息，按 seq 升序。

    date_str: "YYYY-MM-DD"。limit 是防御性上限，正常单日消息量远低于它。
    """
    offset_sec = int(round(float(tz_hours) * 3600))
    conn = get_db()
    # timestamp = 0 是「时间没解析出来」的空记录；不排除的话按日期查 1970-01-01
    # 会把它们整批倒出来。
    rows = conn.execute(
        """SELECT * FROM messages
           WHERE conv_id = ?
             AND timestamp > 0
             AND date(timestamp + ?, 'unixepoch') = ?
           ORDER BY seq ASC
           LIMIT ?""",
        (conv_id, offset_sec, date_str, limit),
    ).fetchall()
    conn.close()
    return _attach_bubble_ids([dict(r) for r in rows])


def get_messages_range(conv_id, start_seq, end_seq, limit=1000):
    """闭区间 [start_seq, end_seq] 的消息，按 seq 升序。"""
    conn = get_db()
    rows = conn.execute(
        """SELECT * FROM messages
           WHERE conv_id = ? AND seq >= ? AND seq <= ?
           ORDER BY seq ASC
           LIMIT ?""",
        (conv_id, start_seq, end_seq, limit),
    ).fetchall()
    conn.close()
    return _attach_bubble_ids([dict(r) for r in rows])


def get_daily_stats(conv_id, tz_hours=8):
    """按自然日（tz_hours 时区）统计消息量：[{date, count}, ...] 升序。"""
    offset_sec = int(round(float(tz_hours) * 3600))
    conn = get_db()
    # 同上：时间戳为 0 的空记录不该在统计图上凭空多出一根 1970 年的柱子。
    rows = conn.execute(
        """SELECT date(timestamp + ?, 'unixepoch') AS date, COUNT(*) AS count
           FROM messages
           WHERE conv_id = ? AND timestamp > 0
           GROUP BY date
           ORDER BY date ASC""",
        (offset_sec, conv_id),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_senders(conv_id):
    """获取会话中的所有发送者 UID 及**显示出来的**消息数量。

    这个统计和 display_count 走的是同一套「读整个会话 + 跑显示规则」，同样很贵
    （大群聊实测 1.6～2.5 秒）。它跟着 display_count 的缓存一起记：条数没变过就
    直接复用，不必每次打开会话都重算一遍。
    """
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM conversations WHERE conv_id = ?", (conv_id,)
        ).fetchone()
        conversation = dict(row) if row else None
        stamp = _display_stamp(conversation) if conversation is not None else None
        if stamp is not None:
            with _display_cache_lock:
                cached = _senders_cache.get(conv_id)
            if cached and cached[0] == stamp:
                return cached[1]
        rows = _load_conversation_rows(conn, conv_id)
    finally:
        conn.close()

    hidden = hidden_message_ids(rows)
    counts = {}
    for row in rows:
        if row.get("msg_id") in hidden:
            continue
        # 系统通知类消息没有 sender_uid（库里是 None）：归一成空串，前端按字符串处理时
        # 才不会拿到一个 null。
        uid = row.get("sender_uid") or ""
        counts[uid] = counts.get(uid, 0) + 1
    # 条数相同的发送者要有稳定的先后（否则每次重启「设置我」弹窗里的顺序都会变）。
    result = [{"sender_uid": uid, "msg_count": count}
              for uid, count in sorted(counts.items(), key=lambda kv: (-kv[1], str(kv[0])))]
    if stamp is not None:
        with _display_cache_lock:
            _senders_cache[conv_id] = (stamp, result)
    return result


def get_owner():
    """本机账号是谁：``{"uid": ..., "name": ...}``，认不出来时两项都是空串。

    查看器拿它当「我」的默认值（见 common/owner.py），「设置我」弹窗也靠它把本机
    账号列进去 —— 群聊里自己可能一条消息都没发过，光看发送者名单是找不到自己的。
    """
    conn = get_db()
    try:
        uid, name = detect_owner(conn)
    finally:
        conn.close()
    return {"uid": uid, "name": name}


# 数「一共找到多少条」时最多数这些条。搜索要匹配的字段里有几个是
# raw_data 里现拆出来的 JSON（这一列在真实库里能到几百 MB），精确数一遍
# 要几秒钟；只要知道「比 1000 条多」就够了，于是让 SQLite 数够就停。
#
# 顺带说明为什么搜索本身没法再快多少：判断一行是否匹配，必须把那行的
# raw_data 解析成 JSON 才能比较，而 raw_data 是几百 MB 的大文本。一个词
# 越少见，要检查的行就越多（实测很少见的词要 3～4 秒，常见词 0.1 秒就够）。
# 真正根治要把可搜索文本单独存成一列或建全文索引 —— 那要改数据库结构，
# 不在本次改动范围内。
SEARCH_COUNT_LIMIT = 1000

#: 语音消息在库里没有专属的 msg_type：绝大多数存成 0（普通消息），少数老数据存成 1。
#: 真正的判据是正文 JSON 里的语音字段，所以「筛选语音」要按下面这几条来认，规则和
#: 前端 frontend/src/lib/douyinMessage.js 的 isVoiceMsg、阅读端的
#: common/display_rules.py::is_voice_msg 保持一致（三处改动要同步）。
#:
#: 判断分三步，顺序不能换（前端也是这个顺序，换了结果就不一样）：
#:   0. 正文里得有 resource_url，这是语音的前提；
#:   1. 排除「长得像语音其实是别的」：aweType 2702/2703/2704 的卡片、带 video.vid
#:      的视频。这两种只要没有语音标记（tkey / voice_wave / is_voice）就直接否掉 ——
#:      注意是直接否掉，不能因为「有时长」又把它算回语音，视频也带时长；
#:   2. 剩下的按「有地址 / 有时长 / 有语音标记」任一条认；
#:      但如果这行的 msg_type 不是 0/空（老数据存成了 1），判据收紧成
#:      「有时长或语音标记」，光有地址不算（图片也有地址）。
_VOICE_MARKER = (
    "COALESCE(json_extract({cj}, '$.tkey'), '') <> ''"
    " OR COALESCE(json_extract({cj}, '$.voice_wave'), '') <> ''"
    " OR COALESCE(json_extract({cj}, '$.resource_url.is_voice'), '') <> ''"
)


def _voice_clause(cj):
    """「这一行是语音」的 SQL 条件（三步判据见 _VOICE_MARKER 上面的说明）。"""
    marker = _VOICE_MARKER.format(cj=cj)
    # duration 可能是数字也可能是字符串，两种都认；0 和空串不算。
    dur = "$.duration"
    res_dur = "$.resource_url.duration"
    duration = (
        f"((json_extract({cj}, '{dur}') IS NOT NULL"
        f" AND json_extract({cj}, '{dur}') <> '' AND json_extract({cj}, '{dur}') <> 0)"
        f" OR (json_extract({cj}, '{res_dur}') IS NOT NULL"
        f" AND json_extract({cj}, '{res_dur}') <> '' AND json_extract({cj}, '{res_dur}') <> 0))"
    )
    # 「有下载地址」只看 resource_url 对象里的 url_list。resource_url 本身是字符串的
    # 情况不算地址 —— 前端也只认数组形式的 url_list，两边必须一样。
    res = "$.resource_url"
    url = (
        f"(json_type({cj}, '{res}') = 'object'"
        f" AND json_array_length({cj}, '{res}.url_list') > 0)"
    )
    # 第 0 步：没有 resource_url 的不可能是语音。
    has_resource = f"json_type({cj}, '{res}') IN ('object', 'text')"
    # 第 1 步：视频卡 / 视频消息，除非带语音标记，否则一律不算。
    # aweType 缺字段时是 NULL，而 NULL IN (...) 得到的是 NULL 不是假 —— 拿它去
    # NOT 一下还是 NULL，整行就被判掉了。所以用 IFNULL 兜成空串再比。
    video_like = (
        f"IFNULL(CAST(json_extract({cj}, '$.aweType') AS TEXT), '')"
        f" IN ('2702', '2703', '2704')"
        f" OR COALESCE(json_extract({cj}, '$.video.vid'), '') <> ''"
    )
    # 第 2 步：宽松判据（msg_type 为 0/空时用）与严格判据（其余情况用）。
    loose = f"({url} OR {duration} OR ({marker}))"
    strict = f"({duration} OR ({marker}))"
    stored_voice = "m.msg_type = 0 OR m.msg_type = 'other' OR m.msg_type IS NULL"
    return (
        "json_valid(m.raw_data) AND "
        f"{has_resource} AND "
        f"(NOT ({video_like}) OR ({marker})) AND "
        f"CASE WHEN {stored_voice} THEN {loose} ELSE {strict} END"
    )


def _snippet(text, needle, limit=120):
    """把命中那句话裁成搜索结果里放得下的长度（关键词尽量留在里面）。"""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    pos = text.lower().find(str(needle or "").lower())
    if pos <= 0:
        return text[:limit] + "…"
    start = max(0, pos - limit // 3)
    end = start + limit
    return ("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else "")


def _forward_body_hits(query, *, conv_id=None, start_time=None, end_time=None):
    """合并转发记录正文里命中 query 的那几条 → {msg_id: 命中的那行}。

    正文不在 messages 的普通列里：它躺在 raw_data 的 inline_content 里，或者在
    msg_ids 指向的原消息里（见 backend/forwarded.py）。所以这里先把候选的合并
    转发记录捞出来，再交给 forward_body_match 按「查看器里显示的那一套」比对。
    """
    from .forwarded import forward_body_match

    raw = "CASE WHEN json_valid(m.raw_data) THEN m.raw_data ELSE '{}' END"
    content = f"json_extract({raw}, '$.content_json')"
    cj = f"CASE WHEN json_valid({content}) THEN {content} ELSE '{{}}' END"
    content_cj = "CASE WHEN json_valid(m.content) THEN m.content ELSE '{}' END"
    clauses = [
        f"(CAST(json_extract({cj}, '$.aweType') AS TEXT) = '13600'"
        f" OR CAST(json_extract({content_cj}, '$.aweType') AS TEXT) = '13600')"
    ]
    params = []
    if conv_id is not None:
        clauses.append("m.conv_id = ?")
        params.append(conv_id)
    if start_time is not None:
        clauses.append("m.timestamp >= ?")
        params.append(start_time)
    if end_time is not None:
        clauses.append("m.timestamp < ?")
        params.append(end_time)
    hits = {}
    conn = get_db()
    try:
        rows = conn.execute(
            f"SELECT m.msg_id, m.raw_data, m.content FROM messages m "
            f"WHERE {' AND '.join(clauses)}",
            params,
        ).fetchall()
        for row in rows:
            item = dict(row)
            text = forward_body_match(item, query, conn)
            if text:
                hits[str(item.get("msg_id"))] = text
    finally:
        conn.close()
    return hits


def search_messages(query="", page=1, page_size=50, *, conv_id=None,
                    start_time=None, end_time=None, media_type=None,
                    count_limit=None, with_total=True,
                    with_total_capped=False):
    """Search text/transcripts with optional conversation, time and media filters.

    Time bounds are [start_time, end_time), so adjacent dates never overlap.

    Args:
        count_limit: 最多数到多少条就停。默认取模块级的 ``SEARCH_COUNT_LIMIT``
            （在函数里读，这样它还能被测试或配置改写）；显式传 ``0`` 表示数到底、
            要准确数字。
        with_total: 为 False 时只取这一页数据、不数总数（翻页用；翻页时总数
            本来就不会变，没必要为了一个不变的数字再等几秒）。
        with_total_capped: 为 True 时返回值多带一个布尔值，表示上面的总数是
            不是被 ``count_limit`` 截断过（上限本身就是那个数，两者相等时分不清）。

    Returns:
        ``([消息...], 总数)``；``with_total_capped=True`` 时是
        ``([消息...], 总数, 是否截断)``。不传这个开关时返回值形状与以前一致。
    """
    if count_limit is None:
        count_limit = SEARCH_COUNT_LIMIT

    def _result(rows, total, capped):
        _attach_bubble_ids(rows)
        # 正文命中的合并转发记录带两个标记：前端据此加「[转发聊天记录]」前缀，
        # 并把正文里命中的那句话当预览，关键词就高亮在那里。
        for row in rows:
            hit = body_hits.get(str(row.get("msg_id")))
            row["matched_forward"] = bool(hit)
            row["forward_match_text"] = _snippet(hit, query) if hit else ""
        if with_total_capped:
            return rows, total, capped
        return rows, total

    raw = "CASE WHEN json_valid(m.raw_data) THEN m.raw_data ELSE '{}' END"
    content = f"json_extract({raw}, '$.content_json')"
    cj = f"CASE WHEN json_valid({content}) THEN {content} ELSE '{{}}' END"
    patch = f"json_extract({cj}, '$.im_dynamic_patch.raw_data')"
    layout = f"CASE WHEN json_valid({patch}) THEN {patch} ELSE '{{}}' END"
    clauses, params = [], []
    # 正文里命中的合并转发记录：{msg_id: 命中的那一行}。
    body_hits = {}
    # conv_id 写进 WHERE 最前面：它是等值条件，能把候选行缩到一个会话。
    # （实测写前写后耗时基本一样 —— SQLite 自己会用 idx_messages_seq 定位会话，
    # 这里放前面只是为了读起来顺，不代表它带来提速。）
    if conv_id is not None:
        clauses.append("m.conv_id = ?")
        params.append(conv_id)
    if query:
        pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        # 普通列：读出来就能比，不花钱。
        plain_fields = ["m.content", "vt.text_result"]
        # JSON 字段：每一个都要先把该行整包 raw_data 解析成 JSON 才能比。
        # raw_data 在真实库里能到几百 MB，逐行解析就是搜索卡顿的根源。
        json_fields = [*[
            f"json_extract({cj}, '$.{key}')"
            # content_name is the share card's author; without it, searching an
            # author's name only worked by accident (their name happened to sit
            # in the stored content blob) and broke once that blob was rewritten.
            for key in ("content_title", "aweme_title", "content_name", "comment", "text")
        ], *[f"json_extract({layout}, '$.{key}.content')"
             for key in ("top_bottom_top", "content_top")],
            # 群通知（谁改了群名 / 群头像、谁被拉进群、谁开播了……）的句子只在
            # 多语言模板 locale_resources 里，落库正文是 "[系统消息]" 这个占位。
            # 所以要连模板原文和它点到的人名一起搜，否则搜「邀请」什么都搜不到。
            f"json_extract({cj}, '$.locale_resources')",
            f"json_extract({cj}, '$.active_users')",
            f"json_extract({cj}, '$.passive_users')"]
        # 便宜的列放前面只是让 SQL 好读；SQLite 不会为 OR 短路，两边都会被求值。
        # 曾试过在 OR 前面加一条 `m.raw_data LIKE ?` 把「整包文本里没这个词」
        # 的行提前排除掉（实测能快 5 倍），但那会漏搜：raw_data 里的中文绝大多数
        # 是 \uXXXX 转义的，而且嵌套层数不同、转义的反斜杠个数也不一样，
        # 没有任何一条固定模式能可靠命中（见 tests 里那两条分享卡标题的用例）。
        # 宁可慢也不能搜不到，所以不做这层粗筛。
        fields = plain_fields + json_fields
        like_clause = " OR ".join(f"{field} LIKE ? ESCAPE '\\'" for field in fields)
        params.extend([pattern] * len(fields))
        # 合并转发的正文不在上面这些字段里，单独扫一遍；命中的记录也算这条关键词的结果。
        body_hits = _forward_body_hits(query, conv_id=conv_id,
                                       start_time=start_time, end_time=end_time)
        if body_hits:
            # 用 json_each 传 id 列表，避开 SQLite 的参数个数上限。正文命中和上面那些
            # 字段是「或」的关系，所以并进同一个 like_clause，不能另起一条 AND 条件。
            like_clause += " OR m.msg_id IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(sorted(body_hits), ensure_ascii=False))
        clauses.append("(" + like_clause + ")")
    if start_time is not None:
        clauses.append("m.timestamp >= ?")
        params.append(start_time)
    if end_time is not None:
        clauses.append("m.timestamp < ?")
        params.append(end_time)
    # Legacy video rows were stored as images/text. Inspect the preserved JSON
    # as well as the local file; malformed/truncated JSON must not break search.
    video = f"""(m.msg_type = 5 OR COALESCE(lower(m.media_local_path) LIKE '%.mp4', 0)
                OR (m.msg_type IN (1, 3) AND json_extract({cj}, '$.video.vid') IS NOT NULL))"""
    # 实况图（会动的图）= 一张静态封面 + 一段两三秒的小视频。封面存在
    # media_local_path 里、小视频存在 live_video_path 里，只有小视频真的下到
    # 本地了这一列才有值（见 extractor/video_downloader.py），所以它就是
    # 「这张图是实况图」的唯一可靠依据 —— 前端 getLivePhotoVideo 看的也是它。
    # 小视频没下下来时这张图退化成普通图片，跟图片筛选里一起出现。
    live = "COALESCE(m.live_video_path, '') <> ''"
    if media_type == "image":
        clauses.append(f"m.msg_type = 3 AND NOT {video} AND NOT {live}")
    elif media_type == "video":
        clauses.append(f"{video} AND NOT {live}")
    elif media_type == "live":
        clauses.append(live)
    elif media_type == "media":
        clauses.append(f"(m.msg_type = 3 OR {video})")
    elif media_type == "forward":
        awe = f"CAST(json_extract({cj}, '$.aweType') AS TEXT)"
        content_awe = (
            "CAST(json_extract(CASE WHEN json_valid(m.content) THEN m.content ELSE '{}' END, "
            "'$.aweType') AS TEXT)"
        )
        clauses.append(f"({awe} = '13600' OR {content_awe} = '13600')")
    elif media_type == "voice":
        clauses.append(_voice_clause(cj))
    elif media_type is not None:
        raise ValueError("未知媒体类型")
    where = " AND ".join(clauses) or "1=1"
    # 语音列表要「时间从新到旧」，所以按 timestamp 排；同一秒内的多条用 seq 还原
    # 聊天里的先后（seq 是采集顺序，比 msg_id 可靠）。
    order_by = (
        "m.timestamp DESC, m.seq DESC, m.msg_id DESC"
        if media_type in ("forward", "voice")
        else "m.seq DESC, m.msg_id DESC"
    )
    joins = """FROM messages m
               JOIN conversations c ON m.conv_id = c.conv_id
               LEFT JOIN users u ON m.sender_uid = u.uid
               LEFT JOIN voice_transcriptions vt ON vt.msg_id = m.msg_id"""
    conn = get_db()
    try:
        rows = conn.execute(
            f"""SELECT m.*, c.name as conv_name,
                       COALESCE(u.nickname, m.sender_name, '') as sender_display_name,
                       vt.text_result AS voice_transcription,
                       vt.status AS voice_transcription_status,
                       vt.error AS voice_transcription_error
                {joins} WHERE {where}
                ORDER BY {order_by} LIMIT ? OFFSET ?""",
            [*params, page_size, (page - 1) * page_size],
        ).fetchall()
        if not with_total:
            # 翻页：总数在第一次搜索时就给过用户了，翻页时它不会变。
            return _result([dict(r) for r in rows], None, False)
        if not count_limit:
            # 明确要求准确数字（count_limit=0）时的老路径：数到底。
            total = conn.execute(f"SELECT COUNT(*) {joins} WHERE {where}", params).fetchone()[0]
            return _result([dict(r) for r in rows], total, False)
        # 数够 count_limit 条就不再往下数。用子查询 + LIMIT，SQLite 找到足够
        # 行数就停；只有结果本来就不足上限时才会真的数到底，那时也便宜。
        total = conn.execute(
            f"SELECT COUNT(*) FROM (SELECT 1 {joins} WHERE {where} LIMIT ?)",
            [*params, count_limit],
        ).fetchone()[0]
        return _result([dict(r) for r in rows], total, total >= count_limit)
    finally:
        conn.close()


def get_message(msg_id):
    conn = get_db()
    row = conn.execute(
        """SELECT m.*,
                  vt.text_result AS voice_transcription,
                  vt.status AS voice_transcription_status,
                  vt.error AS voice_transcription_error
           FROM messages m
           LEFT JOIN voice_transcriptions vt ON vt.msg_id = m.msg_id
           WHERE m.msg_id = ?""",
        (msg_id,),
    ).fetchone()
    conn.close()
    item = dict(row) if row else None
    return _attach_bubble_ids([item])[0] if item else None


def get_user(uid):
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE uid = ?", (uid,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_all_users():
    conn = get_db()
    rows = conn.execute("SELECT * FROM users").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_stats():
    conn = get_db()
    stats = {
        "conversations": conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0],
        "messages": conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
        "users": conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
    }
    conn.close()
    return stats


def delete_conversation_messages(conv_id):
    """Delete all messages for a conversation (keep the conversation row)."""
    conn = get_db()
    try:
        conn.execute(
            """DELETE FROM media_retry
               WHERE msg_id IN (SELECT msg_id FROM messages WHERE conv_id = ?)""",
            (conv_id,),
        )
        conn.execute(
            """DELETE FROM voice_transcriptions
               WHERE msg_id IN (SELECT msg_id FROM messages WHERE conv_id = ?)""",
            (conv_id,),
        )
        conn.execute("DELETE FROM message_packets WHERE conv_id = ?", (conv_id,))
        cur = conn.execute("DELETE FROM messages WHERE conv_id = ?", (conv_id,))
        deleted = cur.rowcount
        conn.execute(
            """UPDATE conversations
               SET message_count = 0, display_count = 0, display_count_computed = 0,
                   last_message_time = 0
               WHERE conv_id = ?""",
            (conv_id,),
        )
        conn.commit()
    finally:
        conn.close()
    return deleted


def delete_conversation(conv_id):
    """Delete a conversation and all its messages."""
    conn = get_db()
    try:
        # 附属表没有外键级联，得自己清：message_packets 存的是整包原始报文（体积最大），
        # media_retry 是「待重试」清单 —— 不清的话它们会变成孤儿，库文件不会变小，
        # 「还有 N 条待重试」也会对着已经不存在的消息报数。
        conn.execute(
            """DELETE FROM media_retry
               WHERE msg_id IN (SELECT msg_id FROM messages WHERE conv_id = ?)""",
            (conv_id,),
        )
        conn.execute(
            """DELETE FROM voice_transcriptions
               WHERE msg_id IN (SELECT msg_id FROM messages WHERE conv_id = ?)""",
            (conv_id,),
        )
        conn.execute("DELETE FROM message_packets WHERE conv_id = ?", (conv_id,))
        msg_cur = conn.execute("DELETE FROM messages WHERE conv_id = ?", (conv_id,))
        msg_deleted = msg_cur.rowcount
        conv_cur = conn.execute("DELETE FROM conversations WHERE conv_id = ?", (conv_id,))
        conv_deleted = conv_cur.rowcount
        conn.commit()
    finally:
        conn.close()                      # 中途出错也要关连接，否则句柄会一直漏
    return {"conversation_deleted": conv_deleted, "messages_deleted": msg_deleted}
