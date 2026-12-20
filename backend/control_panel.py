"""Control panel for managing scraper, viewer, and export."""
import asyncio
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from threading import Lock, Thread

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from backend import visit_count
from pydantic import BaseModel

from backend import database
from backend import overview as _overview
from backend import cloudflared as _cloudflared
from common import access as _access
from common import config as _cfg, paths
from common import appearance as _appearance
from common import github_auth as _github_auth
from common import version as _version
from common import i18n as _i18n
from backend.panel import emoji_pack as _emoji_pack
from backend.panel import media_details as _media_details
from backend.panel import media_log as _media_log
from backend.panel import notify as _notify
from backend.panel import access_gate as _gate
from backend.panel.scheduler import (
    parse_cron as _parse_cron,
    next_cron_run as _next_cron_run,
    simple_rule_problem as _simple_rule_problem,
    simple_rule_to_cron as _simple_rule_to_cron,
    cron_to_simple_rule as _cron_to_simple_rule,
)

control_router = APIRouter(prefix="/panel")

# The panel single-page app lives in backend/panel/static/panel.html and is
# loaded once at import; panel_page() serves it verbatim.
_PANEL_HTML_PATH = os.path.join(os.path.dirname(__file__), "panel", "static", "panel.html")
with open(_PANEL_HTML_PATH, encoding="utf-8") as _f:
    PANEL_HTML = _f.read()


# ── Persistent config (config/panel_config.json) — implemented in common.config ──
def _load_config():
    return _cfg.load_config()


def _save_config(cfg):
    _cfg.save_config(cfg)


def _utf8_subprocess_env() -> dict:
    """强制被重定向的 Python 子进程输出走 UTF-8（Windows 默认 GBK 会乱码）。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _decode_log_bytes(chunk: bytes) -> str:
    """一段日志字节 → 文字：先按 UTF-8，解不开就按旧的 Windows GBK/GB18030。

    读日志的两处都用它：整份读的 ``_read_utf8_or_gbk``（按行逐段调用），以及增量跟读
    采集日志的 ``_watch_scrape_log``（每读到一段就解一段）。
    """
    try:
        return chunk.decode("utf-8")
    except UnicodeDecodeError:
        return chunk.decode("gb18030", errors="replace")


def _read_utf8_or_gbk(path: str) -> str:
    """读日志：优先 UTF-8，回退到旧的 Windows GBK/GB18030 日志。

    判断编码时**按行**来，不是整份文件挑一种：config/logs/server.log 是一直往后追加的，只要
    这台机器上先后出现过两种编码的服务，同一个文件里就会一段 UTF-8、一段 GBK。原因是
    服务的输出变成什么编码取决于它是怎么起来的 —— start.ps1 /「启动服务（双击）.bat」/
    面板的自动重启助手都会带上 PYTHONUTF8=1（写 UTF-8），但照着 README 手敲
    ``python -m uvicorn``、或者用 nssm / 计划任务托管时没人设它，Windows 默认就按 GBK 写。

    整份挑一种编码时，只要文件里有 GBK 的字节，UTF-8 那几段就会被整段读错（``→`` 变成
    ``鈫``、``—`` 变成 ``鈥``，面板上真机反馈过这种乱码）；反过来先猜 GBK 也一样会毁掉
    UTF-8 那几段。按行拆开各自判断，两种编码的段落就都能读对。

    换行符在 UTF-8 / GBK / GB18030 里都是同一个 ``0x0A`` 字节（这两个多字节编码的后续
    字节都 >= 0x30，不会撞上 0x0A），所以按 ``\\n`` 切开是安全的；切完再拼回去，结果和
    「整份都是同一种编码」时逐字节一致。
    """
    with open(path, "rb") as file:
        raw = file.read()
    if raw.startswith(b"\xef\xbb\xbf"):     # 带 BOM 的 UTF-8：和 utf-8-sig 一样先丢掉
        raw = raw[3:]
    return "\n".join(_decode_log_bytes(chunk) for chunk in raw.split(b"\n"))


# ── Scrape job state ──
_scrape_state = {
    "status": "idle",  # idle | running | completed | failed
    "kind": "scrape",  # scrape | voice_backfill
    "started_at": None,
    "finished_at": None,
    "message": "",
    "process": None,
    # Auto-pause on error (see _job_error_state below): while a dialog is open
    # for this job the child process is suspended until the user answers or the
    # countdown runs out.
    "paused": False,
    "paused_at": None,
}

# ── Export state ──
_export_state = {
    "status": "idle",
    "file_path": None,
    "message": "",
}
#: 单文件 HTML 导出单独记一份状态。两种导出以前共用一个 `_export_state` 和同一个
#: `data/export.zip`：先后各跑一次时，后完成的那份会把先完成的覆盖掉，用户以为下载的
#: 是 A、其实拿到的是 B。
_html_export_state = {
    "status": "idle",
    "file_path": None,
    "message": "",
}

# Database export/import replaces a single SQLite file. Keep the file swap
# serialized with snapshots and retain a rollback copy of the previous file.
_DATABASE_FILE_LOCK = Lock()
_DATABASE_IMPORT_MAX_BYTES = 2 * 1024 * 1024 * 1024

# ── Scheduler state ──
_scheduler_state = {
    "enabled": False,
    "schedule": "",
    "task": None,
    "next_run": None,
}

# ── Conversation discovery (refresh conv list) state ──
_discover_state = {
    "status": "idle",  # idle | running | completed | failed
    "message": "",
    "process": None,
    "started_at": None,
    "finished_at": None,
    # 出错弹窗把子进程冻住（和采集一样），用户点「停止刷新」时置 True：
    # 这样 kill 掉进程不会被当成一次失败再弹一个窗。
    "paused": False,
    "paused_at": None,
    "stopped": False,
}

# ── Media backfill state ──
_backfill_state = {
    "status": "idle",  # idle | running | completed | failed
    "total": 0,
    "done": 0,
    "ok": 0,
    "exists": 0,       # 本地早就有的（这次没下载，不算新存）
    "failed": 0,
    "message": "",
    "started_at": None,
    "finished_at": None,
    "paused": False,   # set while an error dialog is open for this job
    "stop": False,     # cooperative stop requested from the panel
    # 逐条明细：哪一条成功、哪一条没下到、为什么。面板在按钮下面列出来。
    "details": _media_details.DetailList(),
}

_video_backfill_state = {
    "status": "idle",
    "total": 0,
    "done": 0,
    "ok": 0,
    "failed": 0,
    "skipped": 0,
    "message": "",
    "started_at": None,
    "finished_at": None,
    "paused": False,
    "stop": False,
    "details": _media_details.DetailList(),
}

# 合并转发卡片里的资源（「下载转发聊天记录历史资源」按钮）
_forward_media_state = {
    "status": "idle",
    "total": 0,
    "done": 0,
    "ok": 0,               # 这次真正新存下来的图片 / 表情 / 封面
    "exists": 0,           # 本地早就有的（这次没下载）
    "resources": 0,        # 面板那一句「存下资源」用的数（只数新存的）
    "failed": 0,
    "video_total": 0,
    "video_ok": 0,
    "video_skipped": 0,
    "video_fail": 0,
    "body_total": 0,
    "body_done": 0,
    "body_ok": 0,
    "body_fail": 0,
    "body_skipped": 0,
    "phase": "media",
    "message": "",
    "started_at": None,
    "finished_at": None,
    "paused": False,
    "stop": False,
    "details": _media_details.DetailList(),
}

# ── Self-update state（「关于」页的更新按钮） ──
_update_state = {
    "status": "idle",          # idle | running | completed | failed | restarting
    "message": "",
    "process": None,
    "started_at": None,
    "finished_at": None,
    "from_version": None,      # 发起更新时的本地版本 / 要更新到的远端版本
    "to_version": None,
    "requested_at": None,      # 点下「立即更新」的时间
    "auto_restart": True,      # 这次更新完成后要不要自动重启服务
    "auto_started": False,     # 这次更新是不是自动开始的（不是用户点的）
    "restart_required": False, # 代码已替换，等待用户确认重启服务
    "versions": [],            # 这次更新包含的版本说明
}

# ── 自动检查更新：固定每小时一次，不提供用户开关 ──
# 服务启动时立刻检查一次，之后每隔 UPDATE_CHECK_INTERVAL 秒检查一次。
UPDATE_CHECK_INTERVAL = 60 * 60
_update_auto_check_state = {
    "task": None,              # 后台等待中的 asyncio 任务
    "next_run": None,
    "last_run": None,          # 上次自动检查的时间
    "last_result": None,       # 上次自动检查的结果（面板直接显示它）
    "running": False,
}

LOG_PATH = paths.SCRAPE_LOG
VOICE_LOG_PATH = paths.VOICE_TRANSCRIPTION_LOG
DISCOVER_LOG_PATH = paths.DISCOVER_LOG
CONV_LIST_PATH = paths.CONVERSATIONS_LIST
# 「关于 → 更新」的输出：拉取代码 / 装依赖 / 构建前端，与采集日志同一份格式，
# 复用面板上的日志框。
UPDATE_LOG_PATH = paths.UPDATE_LOG


# ── Job errors: auto-pause + dialog queue + persistent corner notices ──
# Every long-running job (采集 / 语音转写补充 / 下载历史图片 / 下载历史视频)
# reports problems here. The panel shows ONE dialog at a time with a 2-minute
# countdown and keeps the rest queued; after 忽略 or the countdown the job
# continues and the error stays in the bottom-right corner until the user
# closes that notice. Repeated per-file failures (images, voices, avatars...)
# are merged into a single dialog, so a run with dozens of bad files asks once.
PAUSE_AUTO_RESUME_SECONDS = 120
# Kept as bottom-right notices until the user closes them. The panel caps the
# stack to the window height and scrolls, so older ones stay reachable.
MAX_JOB_ALERTS = 20
MAX_JOB_ERROR_QUEUE = 20
MAX_ERROR_DETAIL_LINES = 40
ERROR_DETAIL_TAIL_LINES = 60

JOB_SCRAPE = "scrape"
JOB_VOICE = "voice_backfill"
JOB_MEDIA_IMAGES = "media_images"
JOB_MEDIA_VIDEOS = "media_videos"
JOB_UPDATE = "update"
#: 「刷新会话列表」也是一份会出问题的任务：它同样走弹窗 + 暂停 + 右下角提示那一套。
JOB_REFRESH = "refresh"
#: 「更新完成」也算一种要弹给用户看、并且会留到右下角的消息（走和报错同一套队列，
#: 只是它不暂停任何任务、也没有「停止」这个选项）。
JOB_UPDATE_DONE = "update_done"


# Fatal markers / per-conversation exceptions: each one gets its own dialog.
_FATAL_ERROR_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r"^\[-\]",                                        # [-] 错误 / 未找到 / 未能登录
    r"^\[!\]\s*错误[:：]",                             # 单个会话抓取异常
    r"^\[!\]\s*本次全量抓取一条消息都没拿到",
    r"^\[!\]\s*batch #\d+ 连续 \d+ 次失败",
    r"^\[!\]\s*未能获取 short_id",
    r"^\[!\]\s*诊断失败",                              # 页面诊断自己都没跑起来
    r"^\[!\]\s*页面有",                                # 二维码 / 验证码 / 登录按钮
    r"^\[!\]\s*IM SDK 完全未加载",
    r"^Traceback \(most recent call last\)",
))

# Per-file download/transcription warnings: merged into ONE dialog per run, so
# a conversation with dozens of dead CDN links does not spam the panel.
_MEDIA_FAILURE_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r"^\[(media|voice|forward)\].*失败",
    r"^\[!\]\s*(下载|补全|原生语音识别|合并转发).*失败",
    r"^\[!\]\s*sec_uid 定向补取失败",                   # 单个会话补 sec_uid 失败
    r"^\[!\]\s*无法找到会话[「『\"]",                    # 选中的会话没找到，跳过
    r"^\[!\]\s*batch #\d+ JS 端报错",                   # 某一批消息在 JS 端就报错
))

# Step summaries that mention 「失败」 but are not failures themselves:
# "…已下载 12 个 (失败 0)" and the run-end 「补齐缺图的消息: 需要 2 条，成功 1，失败 1」.
# 后者尤其不能弹：库里只要有一张图永久补不上（链接过期），每轮采集结束都会弹一次框、
# 把采集暂停两分钟，纯属骚扰。
_MEDIA_SUMMARY_PATTERNS = (
    re.compile(r"已下载 \d+ 个 \(失败"),
    re.compile(r"补齐缺图的消息:\s*需要\s*\d+\s*条"),
)

# 瞬时断线被跳过的附件（"…因网络中断没下到（已重试，下次采集会自动补齐）"）：消息都已
# 保存，只是少了一张图，下次采集会补。不该当采集错误弹框，更不该暂停整轮采集。
_TRANSIENT_MEDIA_PATTERN = re.compile(r"下次采集会自动补齐")

# "[voice] 识别统计: 总数=47 … 失败=0 跳过=0" 也是汇总行：里面有「失败」两个字，
# 但失败数是 0，不该弹框。逐条语音失败没有单独的日志行，汇总行是唯一的信号，所以
# 只豁免「失败=0」，失败数不为 0 时仍然照报。
_ZERO_FAILURE_PATTERN = re.compile(r"失败\s*[=:：]?\s*0(?:\D|$)")

# PROCESS_SUSPEND_RESUME access right, used with NtSuspendProcess/NtResumeProcess.
_PROCESS_SUSPEND_RESUME = 0x0800


def classify_scrape_log_line(line: str) -> str | None:
    """Classify a scraper log line: 'fatal', 'media' or None (not an error)."""
    text = (line or "").strip()
    if not text:
        return None
    if any(pattern.search(text) for pattern in _FATAL_ERROR_PATTERNS):
        return "fatal"
    if _TRANSIENT_MEDIA_PATTERN.search(text):
        return None
    if any(pattern.search(text) for pattern in _MEDIA_SUMMARY_PATTERNS):
        return None
    if _ZERO_FAILURE_PATTERN.search(text):
        return None
    if any(pattern.search(text) for pattern in _MEDIA_FAILURE_PATTERNS):
        return "media"
    return None


def _is_scrape_error_line(line: str) -> bool:
    """True for log lines that mean the scrape actually hit an error."""
    return classify_scrape_log_line(line) is not None


def _scrape_log_tail(log_path: str | None = None, lines: int = ERROR_DETAIL_TAIL_LINES) -> str:
    """Last few log lines, used as the modal's error detail."""
    path = log_path or LOG_PATH
    if not os.path.exists(path):
        return ""
    try:
        all_lines = _read_utf8_or_gbk(path).splitlines()
    except Exception:
        return ""
    return "\n".join(all_lines[-lines:]).strip()


def _descendant_pids(root_pid: int) -> list[int]:
    """Best-effort list of child PIDs (Windows only, empty elsewhere)."""
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return []

    class _ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    except Exception:
        return []
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return []

    children: dict[int, list[int]] = {}
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                children.setdefault(entry.th32ParentProcessID, []).append(entry.th32ProcessID)
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    except Exception:
        children = {}
    finally:
        kernel32.CloseHandle(snapshot)

    found: list[int] = []
    pending = list(children.get(root_pid, []))
    while pending:
        pid = pending.pop()
        found.append(pid)
        pending.extend(children.get(pid, []))
    return found


def _set_one_process_suspended(pid: int, suspend: bool) -> bool:
    """Freeze/thaw one process. Windows uses NtSuspendProcess, POSIX SIGSTOP."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            handle = kernel32.OpenProcess(_PROCESS_SUSPEND_RESUME, False, int(pid))
            if not handle:
                return False
            try:
                ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
                func = ntdll.NtSuspendProcess if suspend else ntdll.NtResumeProcess
                func.restype = ctypes.c_long
                func.argtypes = [wintypes.HANDLE]
                return func(handle) == 0
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    import signal
    try:
        os.kill(int(pid), signal.SIGSTOP if suspend else signal.SIGCONT)
        return True
    except Exception:
        return False


def _set_process_tree_suspended(root_pid: int, suspend: bool) -> int:
    """Suspend/resume the scraper and the browser processes it spawned.

    Freezing the Playwright browser too keeps the paused job from timing out
    while the dialog waits for the user. Returns how many processes reacted.
    """
    if not root_pid:
        return 0
    targets = [root_pid] + _descendant_pids(root_pid)
    return sum(1 for pid in targets if _set_one_process_suspended(pid, suspend))


_job_error_state = {
    "seq": 0,
    "active": None,   # error shown in the dialog right now
    "queue": [],      # errors waiting for their own dialog
    "alerts": [],     # resolved errors, oldest first
    "merge": {},      # job -> merged per-file error of the current run
    "resume_task": None,
}

# asyncio only keeps weak references to tasks: hold onto the fire-and-forget
# ones (progress callbacks are synchronous) so they cannot vanish mid-flight.
_background_tasks: set = set()


def _scrape_job_kind(kind: str) -> str:
    if kind == "voice_backfill":
        return JOB_VOICE
    if kind == "update":
        return JOB_UPDATE
    if kind == "refresh":
        return JOB_REFRESH
    return JOB_SCRAPE


def _job_label(kind: str) -> str:
    """任务名，给日志、状态文案和失败通知共用。"""
    if kind == "voice_backfill":
        return "语音转写补充"
    if kind == "update":
        return "更新"
    if kind == "refresh":
        return "刷新会话列表"
    if kind == JOB_UPDATE_DONE:
        return "更新完成"
    return "采集"


def _job_is_running(job: str) -> bool:
    if job in (JOB_SCRAPE, JOB_VOICE):
        proc = _scrape_state.get("process")
        return bool(proc is not None and getattr(proc, "returncode", None) is None)
    if job == JOB_REFRESH:
        return _discover_state.get("status") == "running"
    if job == JOB_UPDATE:
        proc = _update_state.get("process")
        return bool(proc is not None and getattr(proc, "returncode", None) is None)
    if job == JOB_MEDIA_IMAGES:
        return _backfill_state.get("status") == "running"
    if job == JOB_MEDIA_VIDEOS:
        return _video_backfill_state.get("status") == "running"
    return False


def _public_job_error() -> dict | None:
    """The error currently in the dialog (countdown included), or None."""
    active = _job_error_state.get("active")
    if not active:
        return None
    remaining = 0.0
    if active.get("resume_at"):
        remaining = max(0.0, active["resume_at"] - time.time())
    return {
        "id": active.get("id"),
        "job": active.get("job"),
        "message": active.get("message", ""),
        "detail": active.get("detail", ""),
        "at": active.get("at"),
        "count": int(active.get("count", 1)),
        "running": _job_is_running(active.get("job")),
        "remaining_ms": int(remaining * 1000),
        "queued": len(_job_error_state.get("queue") or []),
    }


def _public_job_alerts() -> list[dict]:
    """Resolved notices, newest first — the panel renders them top to bottom."""
    alerts = list(_job_error_state.get("alerts") or [])
    out = []
    for alert in reversed(alerts):
        out.append({
            "id": alert.get("id"),
            "job": alert.get("job"),
            "message": alert.get("message", ""),
            "detail": alert.get("detail", ""),
            "at": alert.get("at") or time.time(),
            "count": int(alert.get("count", 1)),
            "resolved_by": alert.get("resolved_by") or "auto",
        })
    return out


async def _set_job_process_suspended(state: dict, suspend: bool) -> bool:
    """Freeze/thaw a subprocess-backed job. False when there is nothing to act on.

    采集和「刷新会话列表」都是起一个子进程（外加它拉起的 Chromium），暂停方式完全一样，
    只是进程记在不同的 state 里。
    """
    proc = state.get("process")
    pid = getattr(proc, "pid", None)
    if proc is None or getattr(proc, "returncode", None) is not None or not pid:
        return False
    return bool(await asyncio.to_thread(_set_process_tree_suspended, pid, suspend))


async def _resume_scrape_process() -> bool:
    """Wake up the suspended scraper (no-op when the job already finished)."""
    return await _set_job_process_suspended(_scrape_state, False)


async def _pause_scrape_process() -> bool:
    """Suspend the running scraper. False when there is nothing to suspend."""
    return await _set_job_process_suspended(_scrape_state, True)


async def _pause_refresh_process() -> bool:
    """Suspend the running 「刷新会话列表」 child (same shape as the scraper)."""
    return await _set_job_process_suspended(_discover_state, True)


async def _resume_refresh_process() -> bool:
    """Wake up a suspended 「刷新会话列表」 child (no-op when it already finished)."""
    return await _set_job_process_suspended(_discover_state, False)


async def _pause_job(job: str) -> bool:
    """Freeze the job behind the dialog so the user can read the error."""
    if job in (JOB_SCRAPE, JOB_VOICE):
        if _scrape_state.get("paused"):
            return True  # already frozen — never stack suspensions
        paused = await _pause_scrape_process()
        _scrape_state["paused"] = paused
        _scrape_state["paused_at"] = time.time() if paused else None
        return paused
    if job == JOB_REFRESH:
        if _discover_state.get("paused"):
            return True
        paused = await _pause_refresh_process()
        _discover_state["paused"] = paused
        _discover_state["paused_at"] = time.time() if paused else None
        return paused
    if job == JOB_MEDIA_IMAGES:
        _backfill_state["paused"] = True
        _backfill_state["paused_at"] = time.time()
        return True
    if job == JOB_MEDIA_VIDEOS:
        _video_backfill_state["paused"] = True
        _video_backfill_state["paused_at"] = time.time()
        return True
    return False


async def _resume_job(job: str) -> None:
    """Let a paused job continue (no-op when it already finished)."""
    if job in (JOB_SCRAPE, JOB_VOICE):
        await _resume_scrape_process()
        _scrape_state["paused"] = False
        _scrape_state["paused_at"] = None
    elif job == JOB_REFRESH:
        await _resume_refresh_process()
        _discover_state["paused"] = False
        _discover_state["paused_at"] = None
    elif job == JOB_MEDIA_IMAGES:
        _backfill_state["paused"] = False
        _backfill_state["paused_at"] = None
    elif job == JOB_MEDIA_VIDEOS:
        _video_backfill_state["paused"] = False
        _video_backfill_state["paused_at"] = None


async def _wait_while_job_paused(state: dict) -> bool:
    """Cooperative pause for in-process jobs. False = user asked to stop."""
    while True:
        if state.get("stop"):
            return False
        if state.get("paused"):
            await asyncio.sleep(0.2)
            continue
        return True


def start_job_error_run(job: str) -> None:
    """A new run starts fresh: forget the previous run's merged per-file error."""
    _job_error_state.setdefault("merge", {}).pop(job, None)


def _append_error_detail(error: dict, text: str) -> None:
    text = (text or "").strip()
    if not text:
        return
    detail = (error.get("detail") or "").strip()
    if text in detail:
        return
    lines = [line for line in detail.splitlines() if line.strip()]
    lines.append(text)
    error["detail"] = "\n".join(lines[-MAX_ERROR_DETAIL_LINES:])


# ── 「面板还在跑旧代码」────────────────────────────────────────────────────
# 面板是把后端整份代码 import 进内存的长驻服务。改完源码没重启，内存里就是新旧混着跑：
# 新 import 进来的模块去旧模块里找刚加的东西，报出来的是
# 「module 'common.card_icons' has no attribute 'LOOSE_EMOJI_AWE_TYPES'」这种看不懂的话
# （2026-10-11「下载历史图片」就这么失败过一次）。这里记下本模块被载入的时刻，报错时
# 顺带告诉用户该重启服务。
_RUNNING_CODE_AT = time.time()
#: 面板自己的源码目录。data/、config/ 下写的是运行产物（日志、图片、数据库），不是代码。
_CODE_DIRS = ("backend", "common", "extractor")


def code_changed_since_start() -> bool:
    """启动之后源码又被改过？（是的话进程里跑的就是旧代码）"""
    for name in _CODE_DIRS:
        root = os.path.join(paths.REPO_ROOT, name)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for filename in filenames:
                try:
                    stamp = os.path.getmtime(os.path.join(dirpath, filename))
                except OSError:          # 刚好被删 / 读不到：当它不存在
                    continue
                if stamp > _RUNNING_CODE_AT:
                    return True
    return False


def stale_code_note() -> str:
    """源码比进程新时附在报错后面的那句话（其余情况是空串）。

    「更新」这条路上的报错不附：它本来就会改动源码，而且自己已经说了「重启服务后生效」。
    """
    if not code_changed_since_start():
        return ""
    return "（面板运行的还是启动时载入的旧代码：源码在那之后被改过，重启服务再试一次）"


def register_job_error(job: str, message: str, detail: str = "",
                       *, merge: bool = False) -> dict | None:
    """Record a problem; the first one goes on screen, extra ones wait in line.

    ``merge=True`` folds repeated per-file failures into the one error the run
    already reported, so the panel asks once per run instead of once per file.
    """
    message = (message or "").strip()
    if not message:
        return None
    if merge:
        existing = _job_error_state.setdefault("merge", {}).get(job)
        if existing is not None:
            existing["count"] = int(existing.get("count", 1)) + 1
            _append_error_detail(existing, message)
            return existing
    note = "" if job == JOB_UPDATE else stale_code_note()
    if note:
        message = f"{message} {note}"
    detail = (detail or message).strip()
    if note and note not in detail:
        detail = f"{detail}\n{note}"
    _job_error_state["seq"] = int(_job_error_state.get("seq", 0)) + 1
    error = {
        "id": _job_error_state["seq"],
        "job": job,
        "message": message,
        "detail": detail,
        "at": time.time(),
        "count": 1,
        "resume_at": None,
        "resolved_by": None,
        "pause_done": False,
    }
    if merge:
        _job_error_state.setdefault("merge", {})[job] = error
    if _job_error_state.get("active") is None:
        _job_error_state["active"] = error
        error["resume_at"] = time.time() + PAUSE_AUTO_RESUME_SECONDS
    else:
        queue = _job_error_state.setdefault("queue", [])
        queue.append(error)
        del queue[:-MAX_JOB_ERROR_QUEUE]
    return error


async def _ensure_job_error_active(error: dict) -> None:
    """Pause the job behind the on-screen error and start its countdown."""
    if _job_error_state.get("active") is not error or error.get("pause_done"):
        return
    error["pause_done"] = True
    await _pause_job(error.get("job"))
    _schedule_job_error_timeout(error["id"])


async def raise_job_error(job: str, message: str, detail: str = "",
                          *, merge: bool = False) -> dict | None:
    """Register a problem, pause its job and start the 2-minute countdown."""
    error = register_job_error(job, message, detail, merge=merge)
    if error is None:
        return None
    await _ensure_job_error_active(error)
    return error


def raise_job_error_soon(job: str, message: str, detail: str = "",
                         *, merge: bool = False) -> None:
    """Same as raise_job_error for synchronous callbacks (progress hooks)."""
    task = asyncio.create_task(raise_job_error(job, message, detail, merge=merge))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _push_job_alert(error: dict) -> None:
    """Keep a resolved error as a corner notice until the user closes it."""
    alerts = _job_error_state.setdefault("alerts", [])
    if any(alert is error for alert in alerts):
        return
    alerts.append(error)
    del alerts[:-MAX_JOB_ALERTS]


async def resolve_job_error(resolved_by: str, *, job: str | None = None) -> dict:
    """Close the dialog on screen: continue the job, keep a corner notice.

    ``resolved_by`` records why it closed: auto (countdown), ignore (user
    clicked 忽略) or stop (user stopped the job). ``job`` limits it to the job
    that owns the dialog, which the section's own 停止 button relies on.
    """
    active = _job_error_state.get("active")
    if active is None:
        return {"status": "no_error"}
    if job is not None and active.get("job") != job:
        return {"status": "other_job"}
    task = _job_error_state.get("resume_task")
    _job_error_state["resume_task"] = None
    if task is not None and not task.done() and task is not asyncio.current_task():
        task.cancel()
    active["resolved_by"] = resolved_by
    active["resolved_at"] = time.time()
    _job_error_state["active"] = None
    _push_job_alert(active)
    queue = _job_error_state.setdefault("queue", [])
    nxt = queue.pop(0) if queue else None
    if nxt is not None:
        # More errors are waiting: show the next dialog and stay paused.
        _job_error_state["active"] = nxt
        nxt["resume_at"] = time.time() + PAUSE_AUTO_RESUME_SECONDS
        await _ensure_job_error_active(nxt)
    else:
        await _resume_job(active.get("job"))
    return {
        "status": "resolved",
        "alert_id": active.get("id"),
        "next_id": (nxt or {}).get("id"),
        "queued": len(queue),
    }


async def _auto_resolve_job_error(error_id: int, delay: float) -> None:
    """Countdown timer: nobody clicked anything, so let the job continue."""
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return
    active = _job_error_state.get("active")
    if not active or active.get("id") != error_id:
        return
    await resolve_job_error("auto")


def _schedule_job_error_timeout(error_id: int, delay: float | None = None) -> None:
    if delay is None:
        delay = PAUSE_AUTO_RESUME_SECONDS
    previous = _job_error_state.get("resume_task")
    if previous is not None and not previous.done():
        previous.cancel()
    _job_error_state["resume_task"] = asyncio.create_task(_auto_resolve_job_error(error_id, delay))


async def stop_job(job: str) -> dict:
    """Stop whichever job reported the error shown in the dialog."""
    if job in (JOB_SCRAPE, JOB_VOICE):
        return await stop_scrape()
    if job == JOB_REFRESH:
        return await _stop_discover()
    if job == JOB_MEDIA_IMAGES:
        return _stop_media_backfill()
    if job == JOB_MEDIA_VIDEOS:
        return _stop_video_backfill()
    return {"status": "unknown_job"}


def _stop_media_backfill() -> dict:
    """停「下载历史图片」；顺带把同一节里的「下载转发资源」一起停下。

    这两个按钮在面板上是同一节，用户点「停止」想要的是「这一块别再下了」，
    让他再去找第二个停止按钮反而别扭。
    """
    result = "not_running"
    for state in (_backfill_state, _forward_media_state):
        if state.get("status") == "running":
            state["stop"] = True
            state["paused"] = False   # let the loop reach its stop check
            result = "stopping"
    return {"status": result}


def _stop_video_backfill() -> dict:
    state = _video_backfill_state
    if state.get("status") != "running":
        return {"status": "not_running"}
    state["stop"] = True
    state["paused"] = False   # let the gate raise JobStopped
    return {"status": "stopping"}


# ── 长任务闸门：一次只跑一个 ────────────────────────────────────────────────
#
# 采集、刷新会话列表、语音转写补充、下载历史图片、下载转发资源、下载历史视频，这六件事
# 抢的是同一套东西：同一个浏览器登录态、同一条抖音 CDN、同一个 sqlite 库。两个一起跑
# 只会互相把对方的连接掐断（日志里成片的 10054），看起来还像随机失败。所以这里统一
# 登记「现在谁在占着」：后点的那个不启动，直接回一句「正在排队」，面板弹窗提示，
# 用户收起之后留一张右下角的常驻通知，直到自己关掉。

#: 长任务的键 / 面板上给用户看的名字（顺序就是检查的顺序）
_LONG_JOB_LABELS = (
    ("scrape", "采集"),
    ("voice", "语音转写补充"),
    ("refresh", "刷新会话列表"),
    ("images", "下载历史图片"),
    ("forward", "下载转发聊天记录历史资源"),
    ("videos", "下载历史视频"),
)


def _long_job_running() -> dict | None:
    """现在有哪个长任务在跑？返回 {"key", "label"}；都没有返回 None。"""
    scrape_running = _scrape_state.get("status") == "running"
    running = {
        "scrape": scrape_running and _scrape_state.get("kind", "scrape") != JOB_VOICE,
        "voice": scrape_running and _scrape_state.get("kind") == JOB_VOICE,
        "refresh": _discover_state.get("status") == "running",
        "images": _backfill_state.get("status") == "running",
        "forward": _forward_media_state.get("status") == "running",
        "videos": _video_backfill_state.get("status") == "running",
    }
    for key, label in _LONG_JOB_LABELS:
        if running.get(key):
            return {"key": key, "label": label}
    return None


def _queue_notice(busy: dict, wanted: str, job: str) -> JSONResponse:
    """「这个任务被挡下了，正在排队」：留一张右下角常驻通知，并让面板弹一次窗。"""
    message = f"{wanted}暂时不能开始：{busy['label']}正在运行"
    detail = (
        f"等它跑完，或者在它那一节点一次「停止」，再点一次「{wanted}」就行。\n"
        "同一时间只跑一个：采集、刷新会话列表、语音转写补充、下载图片、下载转发资源、"
        "下载视频都要抢同一个登录态和抖音的连接，同时跑容易互相掐断。"
    )
    # 反复点同一个任务时别刷屏：最后一张通知还是它，就只把次数加一。
    alerts = _job_error_state.setdefault("alerts", [])
    existing = alerts[-1] if alerts else None
    if existing is not None and existing.get("job") == job and existing.get("message") == message:
        existing["count"] = int(existing.get("count", 1)) + 1
        existing["at"] = time.time()
    else:
        _job_error_state["seq"] = int(_job_error_state.get("seq", 0)) + 1
        _push_job_alert({
            "id": _job_error_state["seq"],
            "job": job,
            "message": message,
            "detail": detail,
            "at": time.time(),
            "count": 1,
            "resolved_by": "queued",
        })
    return JSONResponse(
        {"status": "queued", "error": message, "busy": busy, "wanted": wanted, "queue": True},
        status_code=409,
    )


def _stop_forward_media_backfill() -> dict:
    state = _forward_media_state
    if state.get("status") != "running":
        return {"status": "not_running"}
    state["stop"] = True
    state["paused"] = False   # let the loop reach its stop check
    return {"status": "stopping"}

def _new_log_watch_state() -> dict:
    """盯日志用的共享状态：读到哪儿了、这轮报过几条致命错误、最后那条错误。

    由任务本身持有（而不是留在 watcher 协程里）：任务结束时还要拿它再扫一遍日志
    尾巴，靠 ``offset`` 避免同一行被报两次。
    """
    return {"offset": 0, "fatal": 0, "last_error": None}


async def _watch_scrape_log(log_path: str, kind: str, state: dict | None = None) -> None:
    """Tail the scrape log while the job runs: errors pause the job and pop up.

    Fatal lines each get their own dialog; per-file download/transcription
    warnings are merged into one dialog per run.
    """
    state = state if state is not None else _new_log_watch_state()
    while True:
        await asyncio.sleep(0.6)
        await _report_new_scrape_errors(log_path, kind, state)


async def _report_new_scrape_errors(log_path: str, kind: str, state: dict) -> None:
    """把日志里新写出来的可疑行登记成弹窗（致命 / 文件级两类）。"""
    job = _scrape_job_kind(kind)
    offset = int(state.get("offset") or 0)
    try:
        if not os.path.exists(log_path):
            return
        size = os.path.getsize(log_path)
        if size < offset:
            offset = 0  # log was rewritten
        if size <= offset:
            return
        with open(log_path, "rb") as handle:
            handle.seek(offset)
            chunk = handle.read()
    except OSError:
        return
    cut = chunk.rfind(b"\n")  # keep a half-written last line for next round
    if cut < 0:
        return
    state["offset"] = offset + cut + 1
    text = _decode_log_bytes(chunk[:cut])
    fatals: list[str] = []
    medias: list[str] = []
    for line in text.splitlines():
        line_kind = classify_scrape_log_line(line)
        text_line = line.strip()
        if line_kind == "fatal":
            # A traceback belongs to the error printed just before it.
            if text_line.startswith("Traceback") and fatals:
                continue
            fatals.append(text_line)
        elif line_kind == "media":
            medias.append(text_line)
    detail = _scrape_log_tail(log_path) if (fatals or medias) else ""
    # 先记账、再弹窗：弹窗做到一半被取消（任务正好结束）也不能漏掉这条致命错误。
    if fatals:
        state["fatal"] = int(state.get("fatal") or 0) + len(fatals)
    for line in fatals:
        error = await raise_job_error(job, line, detail)          # one dialog each
        if error is not None:
            state["last_error"] = error
    for line in medias:
        await raise_job_error(job, line, detail, merge=True)  # merged


async def restore_schedule_on_startup():
    """从 panel_config.json 恢复定时任务（容器重启后自动恢复）。"""
    cfg = _load_config()
    cron = cfg.get("schedule", "").strip()
    if not cron:
        return
    parsed = _parse_cron(cron)
    if not parsed:
        print(log_text(f"[scheduler] 配置中的 cron 表达式无效: {cron}"), flush=True)
        return
    next_run = _next_cron_run(parsed)
    _scheduler_state["enabled"] = True
    _scheduler_state["schedule"] = cron
    _scheduler_state["next_run"] = next_run
    _scheduler_state["task"] = asyncio.create_task(
        _cron_loop(parsed, incremental=True)
    )
    from datetime import datetime
    next_str = datetime.fromtimestamp(next_run).strftime("%Y-%m-%d %H:%M:%S")
    print(log_text(f"[scheduler] 已恢复定时任务: {cron}, 下次执行: {next_str}"), flush=True)


class ScrapeRequest(BaseModel):
    incremental: bool = True
    refresh_fields: bool = False
    filter: str = ""
    conversations: list[str] | None = None  # selected nicknames; overrides filter


class VoiceBackfillRequest(BaseModel):
    conversations: list[str] | None = None  # selected nicknames; empty = all DB candidates


class JobAlertDismiss(BaseModel):
    id: int | None = None  # corner-notice id; None closes every notice


class ExportRequest(BaseModel):
    format: str = "jsonl"
    filter: str = ""
    conversations: list[str] | None = None  # selected nicknames; overrides filter
    #: txt 里昵称怎么写：full（照原样，默认）/ number（[0]、[1]…）/ letter（[A]、[B]…）。
    #: 见 extractor/exporter.py 的 NAME_STYLE_*；认不出来的值一律按 full 处理。
    name_style: str = "full"
    #: 可选日期区间（秒级时间戳，含起点、不含终点）。面板导出纯文本 TXT 时由
    #: 「全部导出 / 部分导出」弹窗给出；留空表示整份导出。
    start_ts: int | None = None
    end_ts: int | None = None


class HtmlExportRequest(BaseModel):
    """单文件 HTML 导出参数：一个会话（或全部会话打包）+ 可选日期区间。"""
    conversation: str = ""
    all: bool = False
    start_ts: int | None = None
    end_ts: int | None = None


class TxtRangeRequest(BaseModel):
    """纯文本 TXT 弹窗用的日期区间参数：选中的会话 + 可选起止时间戳。"""

    names: list[str] | None = None
    start_ts: int | None = None
    end_ts: int | None = None


class ScheduleRequest(BaseModel):
    enabled: bool
    cron: str = ""  # cron expression: "0 0 * * *" or shorthand
    #: 面板上勾选出来的时间表（见 backend/panel/scheduler.py 的 simple_rule_to_cron）。
    #: 给了它就以它为准，cron 字段忽略；用它才能让「每天 8 点和 20 点」这种规则
    #: 由后端统一换算，前端只画复选框。
    rule: dict | None = None
    incremental: bool = True
    conversations: list[str] | None = None  # selected nicknames for scheduled scrape


class CustomFilterAction(BaseModel):
    action: str  # "add" | "remove"
    value: str


class CookieImportRequest(BaseModel):
    cookies: str  # JSON array from DevTools or "key=value; key=value" string


class PasswordRequest(BaseModel):
    password: str = ""  # empty = remove password


class LanAccessRequest(BaseModel):
    enabled: bool


class LanDeviceRequest(BaseModel):
    id: str = ""


class LanPasswordRequest(BaseModel):
    password: str = ""  # empty = 取消局域网访问密码


class SelectedUpdate(BaseModel):
    section: str  # "scraper" | "export" | "schedule"
    conversations: list[str]


# ── Appearance (theme / fonts / sizes, shared by panel + viewer) ──

class AppearanceUpdate(BaseModel):
    # 只传改动的部分也接受：后端会和已保存的配置递归合并后再规范化。
    appearance: dict


def _appearance_payload() -> dict:
    return {
        "appearance": _appearance.load_appearance(),
        "defaults": _appearance.default_appearance(),
        "fonts": _appearance.font_options(),
    }


@control_router.get("/api/appearance")
async def get_panel_appearance():
    return _appearance_payload()


@control_router.post("/api/appearance")
async def set_panel_appearance(req: AppearanceUpdate):
    cfg = _load_config()
    merged = _appearance.merge_appearance(_appearance.load_appearance(cfg), req.appearance)
    warnings: list[str] = []
    normalized = _appearance.normalize_appearance(merged, warnings)
    cfg["appearance"] = normalized
    _save_config(cfg)
    return {"status": "ok", "appearance": normalized, "warnings": warnings}


@control_router.post("/api/password")
async def set_password(req: PasswordRequest):
    """设置 / 更换 / 清除面板密码。

    换密码 = 换锁：**两道锁的全部登录态一起清** —— 面板这边已发的登录 token 全部作废
    （`revoke_all_tokens`），访问密码那道门的信任设备 / 「需手动确认」/ 猜错账本也一并
    清空（`clear_all_login_states`）。之前登录过的浏览器、手机都要重新输一遍：主人改
    密码往往正是因为怀疑别人知道了旧密码，留着旧登录态等于白改。
    """
    import hashlib
    from backend import main as _main
    cfg = _load_config()
    # 先数一下要作废几台设备（给提示语用）：两道锁的名单各数一遍（按同一台合并）
    def _count(rows):
        return len({_access.device_group_key(row) for row in rows})
    cleared_devices = (_count(_access.trusted_devices(_access.SCOPE_ACCESS))
                       + _count(_access.trusted_devices(_access.SCOPE_PANEL)))
    # 先把密码写进配置，再清登录态 —— clear_all_login_states 自己读最新配置再清，
    # 顺序反了会把刚清掉的名单又随旧 cfg 写回去。
    if req.password:
        # 带随机盐的 PBKDF2（见 common/passwords.py）；旧格式的哈希在下次登录时自动升级。
        from common import passwords as _passwords
        cfg["password_hash"] = _passwords.hash_password(req.password)
        _save_config(cfg)
    else:
        cfg.pop("password_hash", None)
        _save_config(cfg)
    _access.clear_all_login_states()
    revoked = _main.revoke_all_tokens()
    if req.password:
        message = "密码已设置" if not cleared_devices else (
            f"密码已设置：{cleared_devices} 台设备的登录态已清空，都要重新登录")
    else:
        message = "密码已清除" if not cleared_devices else (
            f"密码已清除：{cleared_devices} 台设备的登录态已清空")
    if revoked:
        message += f"（{revoked} 个已登录的会话已作废）"
    return {"status": "ok", "message": message, "cleared_devices": cleared_devices}


@control_router.get("/api/password/status")
async def password_status():
    cfg = _load_config()
    return {"has_password": bool(cfg.get("password_hash"))}


@control_router.get("/api/token/status")
async def token_status():
    """持久 API token 的到期时间（给面板显示「还剩多少天」）。"""
    return {
        "has_token": bool(_cfg.get_api_token()),
        "expires_at": _cfg.api_token_expires_at(),
        "ttl_seconds": _cfg.API_TOKEN_TTL,
    }


@control_router.post("/api/token/rotate")
async def token_rotate():
    """换一个全新的 API token，旧 token 立刻失效。

    外部程序（只读导出）拿的是这个 token；它 180 天到期，到期后在这里重新生成。
    """
    return {"status": "ok", **_cfg.rotate_api_token()}


# ── 局域网访问（开关 / 访问密码 / 信任设备） ──
#
# 「向局域网开放」= 让服务监听 0.0.0.0，这得**重启服务**才生效（uvicorn 的监听地址是
# 启动参数）。所以打开 / 关闭这个开关的接口会先落配置、再交棒给 tools/restart_server.py，
# 和「更新完成后自动重启」走的是同一套机制，面板那边用同一套「等服务回来」的轮询。
#
#: 正在重启的状态（同一个开关连点时不重复安排）
_lan_restart_state = {"running": False, "host": "", "started_at": None}


def _lan_port() -> int:
    """当前服务监听的端口（读自己的命令行；读不出来就用默认的 8000）。"""
    address = _server_cli_address()
    return int(address[1]) if address else _access.DEFAULT_PORT


def _lan_status_payload(request: Request, expect_host: str = "") -> dict:
    """面板「局域网访问」这一块要的全部数据。"""
    cfg = _load_config()
    # 「你从哪个地址进来的」：隧道转进来的取真实访客地址（见 access_gate._client_host）
    client_host = _gate._client_host(request)
    cookie_id = _access.trusted_device_id(request.cookies.get(_access.COOKIE_NAME))
    address = _server_cli_address()
    host = address[0] if address else _access.LOCAL_HOST
    port = _lan_port()
    expected = _access.normalize_host(expect_host) if expect_host else ""
    # 访问密码那道门的三个名单，按「从哪儿连进来」分成局域网 / 公网两份
    def _split(rows):
        lan = [row for row in rows if row.get("origin") != _access.ORIGIN_PUBLIC]
        public = [row for row in rows if row.get("origin") == _access.ORIGIN_PUBLIC]
        return lan, public

    lan_devices, public_devices = _split(_access.list_devices(cookie_id))
    lan_pending, public_pending = _split(_access.list_pending_devices(
        client_host, request.headers.get("user-agent")))
    guard = _access.guard_snapshot()
    lan_guard_devices, public_guard_devices = _split(guard["devices"])
    # 面板密码那道门（外来设备输面板密码的记录）同样三个名单
    panel_guard = _access.guard_snapshot(_access.SCOPE_PANEL)
    panel_guard_lan, panel_guard_public = _split(panel_guard["devices"])
    return {
        "enabled": _access.lan_enabled(),
        "require_password": _access.password_required(),
        "has_password": bool(cfg.get("lan_password_hash")),
        # 面板密码设没设（决定「面板密码」那三个名单要不要显示）
        "has_panel_password": bool(cfg.get("password_hash")) or bool(
            _access.trusted_devices(_access.SCOPE_PANEL)),
        # 服务**当前**监听在哪儿（切换之后要等重启完成，这里才会跟着变）
        "host": host,
        "port": port,
        "expected_host": expected,
        "restarted": bool(expected) and _access.normalize_host(host) == expected,
        "client_host": client_host,
        "restarting": bool(_lan_restart_state["running"]),
        "addresses": _access.access_addresses(port, client_host),
        # 访问密码那道门：局域网 / 公网各一份（面板分两处显示）
        "devices": lan_devices,
        "public_devices": public_devices,
        # 全服务共用的猜密码账本：连着错就会锁住整个登录入口（换网络 / 清 Cookie 躲不开）
        "guard": dict(guard, devices=lan_guard_devices),
        "public_guard": dict(guard, devices=public_guard_devices,
                             failures=sum(row["failures"] for row in public_guard_devices)),
        # 单独被暂停的设备：要在界面上「手动确认」才放行（理由由面板翻文案）
        "pending": lan_pending,
        "public_pending": public_pending,
        # 面板密码那道门（外来设备输面板密码的尝试）：同样三个名单
        "panel_devices": _access.list_devices(cookie_id, scope=_access.SCOPE_PANEL),
        "panel_guard": dict(panel_guard, devices=panel_guard_lan),
        "panel_public_guard": dict(panel_guard, devices=panel_guard_public,
                                   failures=sum(row["failures"] for row in panel_guard_public)),
        "panel_pending": _access.list_pending_devices(
            client_host, request.headers.get("user-agent"), scope=_access.SCOPE_PANEL),
        "max_password_failures": _access.MAX_PASSWORD_FAILURES,
        "max_device_failures": _access.MAX_DEVICE_FAILURES,
        # 公网访问搭在局域网访问上：面板关开关前要据此先问一句（域名会留着）
        "public_on": _access.public_enabled(),
    }


@control_router.get("/api/lan")
async def lan_status(request: Request, expect_host: str = ""):
    return _lan_status_payload(request, expect_host)


@control_router.post("/api/lan")
async def set_lan_access(req: LanAccessRequest, request: Request):
    """打开 / 关闭「向局域网开放」，然后自动重启服务让新的监听地址生效。

    关闭时如果公网访问正开着，顺手把它一起关掉 —— 公网访问本来就是搭在「局域网访问
    + 访问密码」上的，底下的开关一关，公网那边就没人守门了（域名留着，重新打开局域网
    再点一次「挂载到公网」即可）。
    """
    _access.set_lan_access(req.enabled)
    public_closed = False
    if not req.enabled and _access.public_enabled():
        _cloudflared.disable_public()
        public_closed = True
    target_host = _access.LAN_HOST if req.enabled else _access.LOCAL_HOST
    address = _server_cli_address()
    if address is None:                       # 开发模式（uvicorn --reload）自己会重载
        return {"ok": True, "restart_required": False, "code": "dev_mode",
                "public_closed": public_closed,
                "payload": _lan_status_payload(request, target_host)}
    if _access.normalize_host(address[0]) == target_host:
        # 已经在按新的地址监听了（比如切换前刚好重启过）：不用再重启一次
        return {"ok": True, "restart_required": False, "public_closed": public_closed,
                "payload": _lan_status_payload(request, target_host)}
    if _lan_restart_state["running"]:
        return {"ok": True, "restart_required": True, "already": True,
                "public_closed": public_closed,
                "payload": _lan_status_payload(request, target_host)}
    ok, detail = await asyncio.to_thread(_new_code_imports_ok)
    if not ok:
        return JSONResponse(
            {"ok": False, "error": f"新代码没通过启动自检，暂时不重启服务：{detail}"},
            status_code=500,
        )
    _, port = address
    if not await asyncio.to_thread(_spawn_restart_helper, target_host, port):
        return JSONResponse(
            {"ok": False, "error": "自动重启没能开始，请手动重启一次服务（start.ps1 / start.sh）"},
            status_code=500,
        )
    _lan_restart_state.update({"running": True, "host": target_host, "started_at": time.time()})
    print(log_text(f"[i] 面板切换了「向局域网开放」（{'开' if req.enabled else '关'}），"
          f"服务将重启为 {target_host}:{port}"), flush=True)
    asyncio.create_task(_exit_for_restart())   # 响应发完再退出，面板拿得到正常 200
    return {"ok": True, "restart_required": True, "restart": True,
            "public_closed": public_closed}


@control_router.post("/api/lan/password")
async def set_lan_password(req: LanPasswordRequest, request: Request):
    """设置 / 更换 / 取消局域网访问密码（不用重启：每次请求都会读配置）。

    换密码 = 换锁：**两道锁的全部登录态一起清** —— 访问密码的信任设备（Cookie 立刻
    失效）、「需手动确认」、猜错账本，连同面板那边已登录的 token 全部作废。局域网和公网
    的设备都要拿新密码重新来一次 —— 主人改密码往往正是因为「有别人知道旧密码」。

    取消密码时**不替用户关公网访问**：公网开着又没有密码确实很危险（谁都能看），但那是
    用户的取舍 —— 面板那边如果公网正开着会先弹风险确认，他确认了才走到这里。
    """
    password = req.password or ""
    # 换 / 清访问密码 = 换锁：两道锁的全部登录态一起清（面板那边已登录的 token 也作废，
    # 主人改任何一道锁的密码，都该让所有设备重新认证一遍）
    from backend import main as _main
    cleared = _access.clear_all_login_states()
    revoked = _main.revoke_all_tokens()
    _access.set_password(password)
    if password:
        message = f"访问密码已更换：{cleared} 台设备的登录态已清空，都要用新密码重新进" \
            if cleared else "访问密码已设置：局域网里的设备第一次访问时要输入它"
    else:
        message = "访问密码已取消：局域网里的设备都能直接访问"
    if revoked:
        message += f"（{revoked} 个已登录的面板会话已作废）"
    return {"ok": True, "message": message, "has_password": bool(password),
            "cleared_devices": cleared,
            "payload": _lan_status_payload(request)}


@control_router.post("/api/lan/devices/forget")
async def forget_lan_device(req: LanDeviceRequest, request: Request):
    """不再信任某台设备：它手上的凭据立刻失效。"""
    removed = _access.forget_device(req.id)
    return {"ok": removed, "removed": removed,
            "payload": _lan_status_payload(request)}


@control_router.post("/api/lan/devices/forget-all")
async def forget_all_lan_devices(request: Request):
    """清空信任设备（换密码、或者想把所有设备重新问一遍时用）。"""
    count = _access.forget_all_devices()
    return {"ok": True, "removed": count,
            "payload": _lan_status_payload(request)}


@control_router.post("/api/lan/pending/forget")
async def release_pending_device(req: LanDeviceRequest, request: Request):
    """解除某台设备的暂停：它又可以重新输访问密码了。"""
    removed = _access.forget_pending_device(req.id)
    return {"ok": removed, "removed": removed,
            "payload": _lan_status_payload(request)}


@control_router.post("/api/lan/pending/forget-all")
async def release_all_pending_devices(request: Request):
    """把「需手动确认」里的设备全部解除。"""
    count = _access.forget_all_pending_devices()
    return {"ok": True, "removed": count,
            "payload": _lan_status_payload(request)}


@control_router.post("/api/lan/guard/clear")
async def clear_lan_guard(request: Request):
    """猜密码那本账清零、立刻解锁（只有本机的面板能点，外面的人够不着）。

    「需手动确认」里的设备**不动**：那批是单独被停下的，各有自己的「解除」按钮。
    """
    _access.clear_guard()
    return {"ok": True, "payload": _lan_status_payload(request)}


# ── 面板密码那道门的设备管理（外来设备输面板密码的记录）──
# 接口形状跟访问密码那道门完全一致，只是各管各的名单（scope=panel）。

@control_router.post("/api/panel-auth/devices/forget")
async def forget_panel_device(req: LanDeviceRequest, request: Request):
    """不再信任某台设备（面板密码）：它的登录 token 一起作废，立刻要重新输密码。"""
    from backend import main as _main
    removed = _access.forget_device(req.id, scope=_access.SCOPE_PANEL)
    if removed:
        # 这台设备的 token 全部作废：设备记录 id 存在 token 的第二项里
        dead = [token for token, (_, device_id) in _main._active_tokens.items()
                if device_id == req.id]
        for token in dead:
            _main._active_tokens.pop(token, None)
    return {"ok": removed, "removed": removed,
            "payload": _panel_auth_payload(request)}


@control_router.post("/api/panel-auth/devices/forget-all")
async def forget_all_panel_devices(request: Request):
    """清空面板密码那道门的信任设备：所有外来设备的登录态全部作废。"""
    from backend import main as _main
    count = _access.forget_all_devices(scope=_access.SCOPE_PANEL)
    _main.revoke_all_tokens()
    return {"ok": True, "removed": count,
            "payload": _panel_auth_payload(request)}


@control_router.post("/api/panel-auth/pending/forget")
async def release_panel_pending_device(req: LanDeviceRequest, request: Request):
    """解除某台设备在面板密码那道门的暂停。"""
    removed = _access.forget_pending_device(req.id, scope=_access.SCOPE_PANEL)
    return {"ok": removed, "removed": removed,
            "payload": _panel_auth_payload(request)}


@control_router.post("/api/panel-auth/pending/forget-all")
async def release_all_panel_pending_devices(request: Request):
    """把面板密码那道门「需手动确认」里的设备全部解除。"""
    count = _access.forget_all_pending_devices(scope=_access.SCOPE_PANEL)
    return {"ok": True, "removed": count,
            "payload": _panel_auth_payload(request)}


@control_router.post("/api/panel-auth/guard/clear")
async def clear_panel_guard(request: Request):
    """面板密码那本猜错账清零、立刻解锁。"""
    _access.clear_guard(scope=_access.SCOPE_PANEL)
    return {"ok": True, "payload": _panel_auth_payload(request)}


def _panel_auth_payload(request: Request) -> dict:
    """设置页「密码」区块那三个列表要的数据（面板密码这道锁的）。

    只要设了面板密码就显示（外来设备输过面板密码的记录才有意义）。
    """
    client_host = _gate._client_host(request)
    cookie_id = _access.trusted_device_id(request.cookies.get(_access.COOKIE_NAME))
    return {
        "has_password": bool(_load_config().get("password_hash")),
        "devices": _access.list_devices(cookie_id, scope=_access.SCOPE_PANEL),
        "guard": _access.guard_snapshot(_access.SCOPE_PANEL),
        "pending": _access.list_pending_devices(
            client_host, request.headers.get("user-agent"), scope=_access.SCOPE_PANEL),
    }


@control_router.get("/api/panel-auth/status")
async def panel_auth_status(request: Request):
    """「密码」区块的三个列表（面板密码这道锁的设备 / 账本 / 暂停名单）。"""
    return {"ok": True, "payload": _panel_auth_payload(request)}


class CrossScopeDeviceRequest(BaseModel):
    """跨两份列表删除同一台设备：这一边的设备 id + 另一边同一条的 id 和 scope。"""
    id: str
    other_id: str = ""             # 另一份列表里同一条设备的 id（没有就只删这一边）
    other_scope: str = ""          # access / panel：另一条记在哪道门名下


@control_router.post("/api/lan/devices/forget-both")
async def forget_device_both_lists(req: CrossScopeDeviceRequest, request: Request):
    """把同一台设备在两份列表里的记录一起删（面板确认过「两边一起删」之后调用）。

    同一台设备可能既出现在「局域网访问」的信任设备里、又出现在「公网访问」的信任
    设备里（两份列表按来源分开显示，同一条的 ``match_key`` 相同）。面板先按
    ``match_key`` 认出另一边的 id，用户确认后把两个 id 一起传上来，这里各删各的。
    """
    removed_here = _access.forget_device(req.id)
    removed_other = False
    other_scope = req.other_scope if req.other_scope in _access.SCOPES else ""
    if other_scope and req.other_id:
        removed_other = _access.forget_device(req.other_id, scope=other_scope)
        # 对面是面板密码那道锁时，被删设备的登录 token 一起作废
        if removed_other and other_scope == _access.SCOPE_PANEL:
            from backend import main as _main
            dead = [token for token, (_, device_id) in _main._active_tokens.items()
                    if device_id == req.other_id]
            for token in dead:
                _main._active_tokens.pop(token, None)
    return {"ok": removed_here or removed_other,
            "removed": removed_here, "removed_other": removed_other,
            "payload": _lan_status_payload(request),
            "panel_payload": _panel_auth_payload(request)}


# ── 公网访问（用 Cloudflare 隧道接到自己的域名）──

class PublicDomainRequest(BaseModel):
    domain: str = ""


def _public_status_payload() -> dict:
    """面板「公网访问」这一块要的全部数据。"""
    return {"ok": True, "payload": _cloudflared.mount_status()}


@control_router.get("/api/public")
async def public_status():
    # 这里要看隧道进程和配置文件，实测 1.5 秒；直接在请求里做会把整个服务卡住
    # （其它请求跟着一起等），所以丢线程池。
    return await asyncio.to_thread(_public_status_payload)


@control_router.post("/api/public/mount")
async def mount_public(req: PublicDomainRequest):
    """开始挂载：校验域名 → 后台跑（下载/授权/建隧道/建解析/起隧道）。"""
    try:
        domain = _cloudflared.normalize_domain(req.domain)
    except _cloudflared.TunnelError:
        return JSONResponse({"ok": False, "error": "bad_domain"}, status_code=400)
    ok, payload = _cloudflared.start_mount(domain)
    return {"ok": ok, "error": "" if ok else payload["job"]["error"], "payload": payload}


@control_router.get("/api/public/mount")
async def mount_progress():
    """挂载进度（面板每秒轮询一次，画步骤清单和下载进度条）。"""
    return _public_status_payload()


@control_router.post("/api/public/cancel")
async def cancel_mount():
    """取消正在进行的挂载。"""
    _cloudflared.JOB.cancel()
    return _public_status_payload()


@control_router.get("/api/public/cloudflared/check")
async def check_cloudflared_update(refresh: bool = False):
    """先问一句有没有新版本（不下 50MB）：面板用它在下载前决定要不要真下。

    ``refresh=1`` 时绕过缓存、当场再问一次 GitHub；平时走 30 分钟的缓存，
    面板反复打开不会把接口额度用光。
    """
    info = await asyncio.to_thread(_cloudflared.update_check, refresh=refresh)
    return {"ok": True, **info, "payload": _cloudflared.mount_status()}


@control_router.post("/api/public/cloudflared/update")
async def update_cloudflared():
    """开始更新 cloudflared（后台线程下载 + 替换；面板轮询 /api/public 看进度）。"""
    ok, code = _cloudflared.start_update()
    return {"ok": bool(ok), "error": code, "payload": _cloudflared.mount_status()}


@control_router.post("/api/public/cloudflared/update/cancel")
async def cancel_cloudflared_update():
    """取消正在下载的更新（替换/重启阶段不会中断）。"""
    return {"ok": True, "payload": _cloudflared.cancel_update()}


@control_router.post("/api/public/cloudflared/update/manual")
async def install_cloudflared_manual():
    """「我已放入指定位置」：停下项目内的下载，改为安装指定目录里的那份。

    下载太慢时用户可以拿自己的下载工具去官方 / 镜像地址下，放进面板给出的绝对路径，
    再点这个按钮：后台先停掉正在跑的下载，核对版本号与最新版一致后安装。
    """
    ok, code = _cloudflared.install_manual()
    return {"ok": bool(ok), "error": code, "payload": _cloudflared.mount_status()}


@control_router.post("/api/public/disable")
async def disable_public():
    """关闭公网访问：只停隧道进程，域名与云端记录都留着。"""
    return {"ok": True, "payload": _cloudflared.disable_public()}


@control_router.post("/api/public/remove")
async def remove_public():
    """彻底移除（面板上要点两次）：停进程 + 删云端隧道 + 删域名解析 + 清本机域名。

    刻意保留：Cloudflare 账号的授权凭据（下次不用重新授权）和下载好的 cloudflared。
    """
    name = _access.public_tunnel_name()
    domain = _access.public_domain()
    _cloudflared.stop_tunnel()
    removed_tunnel = await asyncio.to_thread(_cloudflared.delete_tunnel, name)
    removed_dns = False
    if domain:
        removed_dns = await asyncio.to_thread(_cloudflared.delete_dns, name, domain)
    _access.set_public_access(enabled=False, domain="")
    return {"ok": True, "removed_tunnel": bool(removed_tunnel), "removed_dns": bool(removed_dns),
            "payload": _cloudflared.mount_status()}


@control_router.post("/api/public/dns/overwrite")
async def overwrite_public_dns():
    """把域名那条解析记录改指向**本机**这条隧道（面板「把解析改到这台电脑」）。

    平时挂载碰到「记录已存在」绝不覆盖（那是别人的记录），这是用户明确点了按钮
    才走的窄路。
    """
    ok, detail = await asyncio.to_thread(_cloudflared.overwrite_dns)
    if ok:
        return {"ok": True, "error": "", "detail": "",
                "payload": _cloudflared.mount_status()}
    no_domain = detail == "no_domain"
    return {"ok": False, "error": "no_domain" if no_domain else "overwrite_failed",
            "detail": "" if no_domain else detail,
            "payload": _cloudflared.mount_status()}


@control_router.post("/api/public/restart")
async def restart_public():
    """把隧道再拉起来一次（域名没换时不用重走挂载流程）。"""
    if _cloudflared.UPDATE_JOB.snapshot()["running"]:
        return {"ok": False, "error": "updating",
                "payload": _cloudflared.mount_status()}
    ok = await asyncio.to_thread(_cloudflared.restart_tunnel)
    return {"ok": bool(ok), "payload": _cloudflared.mount_status()}


def restore_public_access_on_startup() -> None:
    """服务启动时：配置里开着公网访问就把隧道拉回来（机器重启、面板重启服务后）。"""
    try:
        _cloudflared.restore_on_startup()
    except Exception as exc:                       # 起隧道失败不该拦住服务启动
        print(log_text(f"[!] 公网隧道没能自动恢复（{exc}）"))


# ── Notifications (Server酱 / sct.ftqq.com) ──

class NotifyKeyRequest(BaseModel):
    sendkey: str = ""  # empty = remove


# Server酱 notification helpers live in backend/panel/notify.py.
_send_serverchan_sync = _notify.send_serverchan_sync
_build_failure_desp = _notify.build_failure_desp
_notify_on_failure = _notify.notify_on_failure
#: 定时检查更新发现新版本时的通知（和失败通知是同一件事，只是标题不同）
_notify_new_version = _notify.notify


@control_router.post("/api/notify/serverchan")
async def set_notify_key(req: NotifyKeyRequest):
    cfg = _load_config()
    key = req.sendkey.strip()
    if key:
        cfg["notify_serverchan_key"] = key
        _save_config(cfg)
        return {"status": "ok", "message": "SendKey 已保存"}
    cfg.pop("notify_serverchan_key", None)
    _save_config(cfg)
    return {"status": "ok", "message": "SendKey 已清除"}


@control_router.get("/api/notify/serverchan/status")
async def notify_status():
    cfg = _load_config()
    return {"has_key": bool(cfg.get("notify_serverchan_key"))}


@control_router.post("/api/notify/test")
async def notify_test():
    cfg = _load_config()
    sendkey = (cfg.get("notify_serverchan_key") or "").strip()
    if not sendkey:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "未配置 SendKey"},
        )
    ok, msg = await asyncio.to_thread(
        _send_serverchan_sync, sendkey,
        "抖音聊天导出 · 测试通知",
        "如果你收到这条消息，说明 Server酱 配置正常。",
    )
    return {"status": "ok" if ok else "error", "message": msg}


# ── Media download toggle + backfill ──

class DownloadImagesToggle(BaseModel):
    enabled: bool


@control_router.get("/api/config/download-images")
async def get_download_images():
    # 采集时默认下载媒体图片：只有用户显式关掉（配置里明确写了 false）才是不下载。
    return {"enabled": _load_config().get("download_images") is not False}


@control_router.post("/api/config/download-images")
async def set_download_images(req: DownloadImagesToggle):
    cfg = _load_config()
    cfg["download_images"] = bool(req.enabled)
    _save_config(cfg)
    return {"status": "ok", "enabled": cfg["download_images"]}


@control_router.get("/api/config/download-forward-media")
async def get_download_forward_media():
    # 合并转发里的图片/表情默认也下载；只有明确写 false 才是不下载。
    return {"enabled": _load_config().get("download_forward_media") is not False}


@control_router.post("/api/config/download-forward-media")
async def set_download_forward_media(req: DownloadImagesToggle):
    cfg = _load_config()
    cfg["download_forward_media"] = bool(req.enabled)
    _save_config(cfg)
    return {"status": "ok", "enabled": cfg["download_forward_media"]}


# ── 资源包（文字式表情的图片） ──
#
# 图片是字节跳动的版权素材，不进仓库（见仓库根目录 NOTICE）：仓库只带一份清单，
# 第一次进面板时问一句要不要下，问过就把 emoji_pack_prompted 记进配置，不再打扰。
# 「关于」页留着手动入口，随时能补下；下次缺的会跳过。四个接口都是薄薄一层，
# 真正的状态机在 backend/panel/emoji_pack.py。

@control_router.get("/api/emoji-pack")
async def emoji_pack_status():
    return _emoji_pack.snapshot()


@control_router.post("/api/emoji-pack/download")
async def emoji_pack_download():
    return await _emoji_pack.start()


@control_router.post("/api/emoji-pack/skip")
async def emoji_pack_skip():
    return _emoji_pack.mark_prompted()


@control_router.post("/api/emoji-pack/stop")
async def emoji_pack_stop():
    return _emoji_pack.stop()


@control_router.get("/api/media/backfill/status")
async def backfill_status():
    return {
        "status": _backfill_state["status"],
        "total": _backfill_state["total"],
        "done": _backfill_state["done"],
        "ok": _backfill_state["ok"],
        "failed": _backfill_state["failed"],
        "skipped": _backfill_state.get("skipped", 0),
        "exists": _backfill_state.get("exists", 0),
        "message": _backfill_state["message"],
        "started_at": _backfill_state["started_at"],
        "finished_at": _backfill_state["finished_at"],
        "paused": bool(_backfill_state.get("paused")),
        "details": _backfill_state["details"].snapshot(),
    }


@control_router.post("/api/media/backfill/stop")
async def backfill_stop():
    """「下载历史图片」这一节的停止按钮（转发资源也一起停，见 _stop_media_backfill）。"""
    result = _stop_media_backfill()
    active = _job_error_state.get("active")
    if active and active.get("job") == JOB_MEDIA_IMAGES:
        await resolve_job_error("stop", job=JOB_MEDIA_IMAGES)
        return {"status": "stopped"}
    return result


@control_router.post("/api/media/backfill")
async def backfill_start():
    busy = _long_job_running() or {}
    if busy.get("key") == "images":
        return JSONResponse({"error": "Backfill already running"}, status_code=409)
    if busy:
        return _queue_notice(busy, "下载历史图片", JOB_MEDIA_IMAGES)
    # Mark running synchronously before spawning so two rapid POSTs can't both
    # pass the 409 check (the coroutine sets it too, but that races).
    _backfill_state["status"] = "running"
    asyncio.create_task(_run_backfill())
    return {"status": "started"}


#: 单条图片 / 表情最多等多久（秒）。超过就当这条失败、接着下一条。
#: 有些地址会卡在域名解析或半截连接上一直不返回；没有这道闸，一条就能把整轮下载
#: 钉在那里几个小时（2026-12-13 用户反馈「总是卡在这里」就是这么来的）。
MEDIA_ITEM_TIMEOUT = 90.0


async def _exec_media(func, *args, seconds: float = MEDIA_ITEM_TIMEOUT, **kwargs):
    """在线程里跑一个下载函数，但**最多等 seconds 秒**。

    超时只是不再等它（线程自己会慢慢退出来），调用方按「这条失败」记账、继续下一条。
    额外的关键字参数原样传给 func（例如 created=[...]，用来分清新存 / 已有）。
    """
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(None, lambda: func(*args, **kwargs))
    return await asyncio.wait_for(future, timeout=seconds)


async def _run_backfill():
    """Download all historical image/emoji media that has a URL but no local file.

    - 表情 (msg_type=2): 直接下载 media_url
    - 图片 (msg_type=3): 从 raw_data 取 origin_url + skey，AES-GCM 解密后保存
    """
    _backfill_state.update({
        "status": "running", "total": 0, "done": 0, "ok": 0, "failed": 0,
        "exists": 0, "skipped": 0,
        "message": "扫描数据库...", "started_at": time.time(), "finished_at": None,
        "paused": False, "stop": False,
    })
    _backfill_state["details"].reset()
    start_job_error_run(JOB_MEDIA_IMAGES)
    failures: list[str] = []
    stopped = False
    started = _media_log.start("下载历史图片")
    #: 失败逐条写进「媒体与转写」那份日志，但一轮最多写这么多行：剩下的只在汇总里报总数。
    logged_failures = [0]

    def _log_failure(text: str) -> None:
        logged_failures[0] += 1
        if logged_failures[0] <= 200:
            _media_log.write(text, tag="图片")
        elif logged_failures[0] == 201:
            _media_log.write("失败条目过多，后续不再逐条记录，请查看最终汇总", tag="图片")

    async def _note_failure(text: str) -> None:
        """One dialog per run: extra failed files only extend its detail."""
        failures.append(text)
        await raise_job_error(
            JOB_MEDIA_IMAGES,
            f"[-] 图片/表情下载失败: {text}",
            "\n".join(failures[-MAX_ERROR_DETAIL_LINES:]),
            merge=True,
        )

    try:
        # Imports inside try: a failed import (e.g. playwright missing) must set
        # status='failed', not leave it stuck at 'running' (409 on every retry).
        from extractor.web_scraper import _save_emoji, _save_image
        from backend.database import get_db
        from common import media_retry

        img_dir = paths.IMAGES_DIR
        emoji_dir = paths.EMOJI_DIR
        os.makedirs(img_dir, exist_ok=True)
        os.makedirs(emoji_dir, exist_ok=True)

        conn = get_db()
        rows = conn.execute(
            "SELECT msg_id, msg_type, media_url, raw_data FROM messages "
            "WHERE msg_type IN (2, 3) "
            "AND (media_local_path IS NULL OR media_local_path = '')"
        ).fetchall()
        loop = asyncio.get_event_loop()
        handled: set[str] = set()

        def _row_origin(msg_type, url, raw):
            """这条会拿哪个地址去下：返回 (地址, skey, origin_url)。"""
            if msg_type != 3:
                return (url or ""), None, ""
            try:
                data = json.loads(raw) if raw else {}
                cj = json.loads(data.get("content_json") or "{}")
            except Exception:
                cj = {}
            ru = cj.get("resource_url") or {}
            origin = (ru.get("origin_url_list") or [None])[0] or ""
            return origin, ru.get("skey"), origin

        # 「试过、下不来」的记进 media_retry（403 就是签名过期，重试多少次都一样）。
        # 先过一遍：以前就确认下不来的直接算「跳过」，不进这一轮的待办数，否则
        # 面板上永远是「共 61 条 / 失败 61」，看着像每次都白下了同一个数。
        media_retry.ensure_schema(conn)
        retry_kind = "image"
        pending = []
        skipped = 0
        for msg_id, msg_type, url, raw in rows:
            source, skey, origin = _row_origin(msg_type, url, raw)
            if source and media_retry.should_skip(conn, msg_id, retry_kind, source):
                # 也算「这次已经处理过」：后面的「补图」别再数一遍，
                # 否则面板上的跳过会是双份。
                handled.add(msg_id)
                skipped += 1
                continue
            pending.append((msg_id, msg_type, source, skey, origin))
        if skipped:
            _backfill_state["details"].bump("skip", skipped)
        _backfill_state["total"] = len(pending)
        _backfill_state["message"] = f"待下载记录 {len(pending)} 条"
        tail = f"，另有 {skipped} 条此前已确认无法下载（跳过）" if skipped else ""
        _media_log.write(
            f"数据库中尚无本地文件的图片、表情共 {len(rows)} 条，"
            f"本次需下载 {len(pending)} 条{tail}",
            tag="图片",
        )

        for index, (msg_id, msg_type, source, skey, origin) in enumerate(pending, start=1):
            if not await _wait_while_job_paused(_backfill_state):
                stopped = True
                break
            if msg_type == 2 and not source:
                # 表情没记下载地址：交给后面的「补图」去载荷里找（它认得 url.url_list），
                # 这里既不算成功也不算失败，免得每轮都多报几条。
                _backfill_state["done"] += 1
                continue
            handled.add(msg_id)
            rel = None
            # created 只在这次真的写盘后才有内容：文件本来就在磁盘上（比如库里的路径
            # 丢了）时不能再算一次「成功」，否则每点一次都报同一个数。
            created: list = []
            try:
                if msg_type == 2:
                    rel = await _exec_media(
                        _save_emoji, source, emoji_dir, created=created)
                elif skey and origin:
                    rel = await _exec_media(
                        _save_image, origin, skey, str(msg_id), img_dir,
                        created=created,
                    )
                if rel:
                    conn.execute(
                        "UPDATE messages SET media_local_path = ? WHERE msg_id = ?",
                        (rel, msg_id),
                    )
                    conn.commit()
                    media_retry.note_success(conn, msg_id, retry_kind)
                    if created:
                        _backfill_state["ok"] += 1
                        _backfill_state["details"].add(msg_id, "ok")
                    else:
                        _backfill_state["exists"] += 1
                        _backfill_state["details"].add(
                            msg_id, "skip", "本地已有该文件，本次未下载")
                else:
                    # 连 skey / origin_url_list 都没有：采集时就没存下地址，永远补不回来；
                    # 其它情况（密文坏了、下到空文件）只算临时失败，过几天再试。
                    missing = msg_type == 3 and not (skey and origin)
                    why = ("该记录没有可用的下载地址" if missing
                           else "下载未成功（地址可能已过期）")
                    _backfill_state["failed"] += 1
                    _backfill_state["details"].add(msg_id, "fail", why)
                    _log_failure(f"{msg_id} 下载失败：{why}")
                    media_retry.note_failure(
                        conn, msg_id, retry_kind, signature=source,
                        permanent=missing, reason=why,
                    )
                    conn.commit()
                    await _note_failure(f"{msg_id}: {why}")
            except asyncio.TimeoutError:
                _backfill_state["failed"] += 1
                _backfill_state["details"].add(
                    msg_id, "fail", f"{int(MEDIA_ITEM_TIMEOUT)} 秒还没下完，超时",
                )
                _log_failure(
                    f"{msg_id} 超时：{int(MEDIA_ITEM_TIMEOUT)} 秒没下完，先跳过它继续下一条"
                )
                media_retry.note_failure(
                    conn, msg_id, retry_kind, signature=source, reason="下载超时",
                )
                conn.commit()
                await _note_failure(f"{msg_id}: 下载超时")
            except Exception as e:
                _backfill_state["failed"] += 1
                _backfill_state["details"].add(msg_id, "fail", str(e))
                _log_failure(f"{msg_id} 下载失败：{e}")
                # 403 / 404 / 410 由 media_retry 自己判成永久失败，下一轮不再试
                media_retry.note_failure(
                    conn, msg_id, retry_kind, signature=source, exc=e,
                )
                conn.commit()
                await _note_failure(f"{msg_id}: {e}")
            _backfill_state["done"] += 1
            if index % 20 == 0 or index == len(pending):
                _media_log.write(
                    f"进度 {index}/{len(pending)}（新增保存 {_backfill_state['ok']} 个，"
                    f"失败 {_backfill_state['failed']} 个，跳过 {skipped} 条）",
                    tag="图片",
                )

        from extractor.im_media import iter_message_bodies, materialize_bodies

        # 合并转发里的内嵌媒体：选行 + 解密都在工作线程里做（sqlite 连接所在线程，
        # 主线程碰它就会报 "SQLite objects created in a thread can only be used in
        # that same thread"）。这里只把结果行数带回来。
        def _materialize_forward_media(chunk):
            stats = {"new": 0, "exists": 0}
            for (raw,) in chunk:
                materialize_bodies(list(iter_message_bodies(raw)), stats=stats)
            return stats

        _backfill_state["message"] = "正在整理合并转发中的素材……"
        _media_log.write(
            "正在整理合并转发中的素材（此步骤需扫描全库，数据量较大时耗时数分钟）", tag="图片"
        )
        forward_rows = list(conn.execute(
            "SELECT raw_data FROM messages WHERE raw_data LIKE '%aweType%13600%' "
            "OR raw_data LIKE '%forwarded_bodies%'"
        ))
        _media_log.write(
            f"含素材的合并转发记录共 {len(forward_rows)} 条，开始逐条解析", tag="图片"
        )
        forward_ready = 0
        forward_existing = 0
        for start in range(0, len(forward_rows), 25):
            if not await _wait_while_job_paused(_backfill_state):
                stopped = True
                break
            chunk = forward_rows[start:start + 25]
            # 解密在工作线程里做（sqlite 连接也在那边，主线程碰它会被拒绝）
            materialized = await loop.run_in_executor(
                None, lambda part=chunk: _materialize_forward_media(part),
            )
            # 这一步是「把合并转发里的图补齐」：新下下来的和本来就在本地的分开数。
            # 只把新存下来的算「成功」，否则面板上永远是「成功 435、其实一张都没下」。
            forward_ready += materialized["new"]
            forward_existing += materialized["exists"]
            _media_log.write(
                f"合并转发记录已处理 {min(start + 25, len(forward_rows))}/{len(forward_rows)} 条，"
                f"本批新增保存 {materialized['new']} 个，本地已有 {materialized['exists']} 个",
                tag="图片",
            )
        if forward_ready or forward_existing:
            _media_log.write(
                f"合并转发中的素材：新增保存 {forward_ready} 个，"
                f"此前已保存 {forward_existing} 个（不重复计入新增）",
                tag="图片",
            )

        # 「小火人」表情（aweType=519，旧版本落成了普通消息）与卡片自带的图
        # （群邀请卡群头像、豆包卡封面）：地址还在旧载荷里，顺着补一次下载。
        # 抖音链接有签名有效期，过期的补不回来，这里只统计成功/失败条数。
        # 上面那个 conn 是在主线程开的，sqlite 不允许跨线程用，所以在工作线程里
        # **另开一个连接**做这件事（同一个库文件），用完就关。
        from extractor.media_backfill import backfill_media

        def _run_legacy_backfill():
            own = get_db()
            try:
                def on_total(total):
                    # 先把这一轮的待办数报上去：分母跟着涨，进度条才不会出现
                    # 「已完成 1700 / 总数 61」这种对不上的数字。
                    _backfill_state["total"] += total

                def on_progress(index, partial):
                    _backfill_state["done"] += 1

                # force=False：以前已经确认「链接过期、补不下来」的，这次不再白跑一遍。
                # 以前这里写的是 True，于是每点一次「下载历史图片」都要把上千条死链接
                # 重新下一遍（一两个小时），最后只甩一句「失败 2023」——用户 2026-12-13
                # 反馈的就是这个。地址换过（签名变了）的那些照样会重试，判断见
                # common/media_retry.should_skip 的签名比较。
                def on_item(msg_id, status, reason):
                    # 上千条「链接过期」的跳过只记数，不逐条占面板的位置。
                    if status == "skip":
                        _backfill_state["details"].bump("skip", 1)
                    else:
                        _backfill_state["details"].add(msg_id, status, reason)

                return backfill_media(
                    own, on_progress=on_progress, on_total=on_total,
                    exclude=handled, force=False, on_item=on_item,
                )
            finally:
                own.close()

        legacy = await loop.run_in_executor(None, _run_legacy_backfill)
        # total 已经在 on_total 里加过了，这里只收结果；再加一次分母就重复了。
        _backfill_state["ok"] += legacy["ok"]
        _backfill_state["failed"] += legacy["failed"]
        # 以前确认下不来的（链接过期 / 没地址）不再重试，单独记一个数：面板上说
        # 「跳过」，别把它混进「失败」，否则每轮都像刚坏了一大片。
        # 跳过 = 主循环预扫时按地址放弃的 + 补图那边以前确认过的
        _backfill_state["skipped"] = int(legacy.get("skipped") or 0) + skipped
        if _backfill_state["skipped"]:
            _media_log.write(
                f"跳过 {_backfill_state['skipped']} 条此前已确认无法下载的记录"
                f"（链接过期或无有效地址）",
                tag="图片",
            )

        conn.close()

        if stopped:
            _backfill_state["status"] = "idle"
            _backfill_state["message"] = (
                f"已停止：新增保存 {_backfill_state['ok']} 个，失败 {_backfill_state['failed']} 个，"
                f"跳过 {_backfill_state['skipped']} 条"
            )
            _media_log.finish(
                "下载历史图片（手动停止）",
                f"新增保存 {_backfill_state['ok']} 个，失败 {_backfill_state['failed']} 个，"
                f"跳过 {_backfill_state['skipped']} 条",
                started,
            )
        else:
            _backfill_state["status"] = "completed"
            _backfill_state["message"] = (
                f"完成：新增保存 {_backfill_state['ok']} 个，失败 {_backfill_state['failed']} 个，"
                f"跳过 {_backfill_state['skipped']} 条"
            )
            _media_log.finish(
                "下载历史图片",
                f"新增保存 {_backfill_state['ok']} 个，失败 {_backfill_state['failed']} 个，"
                f"跳过 {_backfill_state['skipped']} 条",
                started,
            )
    except Exception as e:
        _backfill_state["status"] = "failed"
        _backfill_state["message"] = f"错误：{e}"
        _media_log.finish("下载历史图片（出错）", str(e), started)
        await raise_job_error(
            JOB_MEDIA_IMAGES,
            f"[-] 下载历史图片失败: {e}",
            _backfill_state["message"],
        )
    finally:
        _backfill_state["finished_at"] = time.time()
        _backfill_state["paused"] = False
        _backfill_state["stop"] = False


# ── 转发聊天记录内的媒体（卡片里内嵌的图片 / 表情 / 实况封面） ──
#
# 采集时只下载卡片本身，卡片里的附件以前要等阅读端点开时按需补图。这里给手动补下载
# 的入口；「新采集消息自动下载」由 extract.py 的 --no-download-forward-media 控制。

@control_router.get("/api/media/forward/status")
async def forward_media_status():
    return {
        "status": _forward_media_state["status"],
        "total": _forward_media_state["total"],
        "done": _forward_media_state["done"],
        "ok": _forward_media_state["ok"],
        "failed": _forward_media_state["failed"],
        "video_total": _forward_media_state["video_total"],
        "video_ok": _forward_media_state["video_ok"],
        "video_skipped": _forward_media_state.get("video_skipped", 0),
        "video_fail": _forward_media_state["video_fail"],
        "body_total": _forward_media_state.get("body_total", 0),
        "body_done": _forward_media_state.get("body_done", 0),
        "body_ok": _forward_media_state.get("body_ok", 0),
        "body_fail": _forward_media_state.get("body_fail", 0),
        "body_skipped": _forward_media_state.get("body_skipped", 0),
        "phase": _forward_media_state.get("phase", "media"),
        # 「本次新增保存资源 N 个」= 图片 / 表情 / 封面 + 视频；只数这次真正写下来的文件。
        # existing 是本地早就有的（以前它被混进 resources，于是每点一次都是同一个数）。
        "resources": _forward_media_state.get("resources", 0),
        "existing": _forward_media_state.get("exists", 0),
        "message": _forward_media_state["message"],
        "started_at": _forward_media_state["started_at"],
        "finished_at": _forward_media_state["finished_at"],
        "paused": bool(_forward_media_state.get("paused")),
        "details": _forward_media_state["details"].snapshot(),
    }


@control_router.post("/api/media/forward/backfill/stop")
async def forward_media_backfill_stop():
    """「下载转发聊天记录历史资源」这一节的停止按钮。"""
    result = _stop_forward_media_backfill()
    active = _job_error_state.get("active")
    if active and active.get("job") == JOB_MEDIA_IMAGES:
        await resolve_job_error("stop", job=JOB_MEDIA_IMAGES)
        return {"status": "stopped"}
    return result


@control_router.post("/api/media/forward/backfill")
async def forward_media_backfill_start():
    busy = _long_job_running() or {}
    if busy.get("key") == "forward":
        return JSONResponse({"error": "forward media backfill already running"}, status_code=409)
    if busy:
        return _queue_notice(busy, "下载转发聊天记录历史资源", JOB_MEDIA_IMAGES)
    # 先置状态再起任务，避免两次快速点击都过了 409 检查。
    _forward_media_state["status"] = "running"
    asyncio.create_task(_run_forward_media_backfill())
    return {"status": "started"}


def _note_forward_body_result(msg_id, status, detail=""):
    state = _forward_media_state
    if status == "already":
        return
    state["body_done"] += 1
    if status == "ok":
        state["body_ok"] += 1
        state["details"].add(f"转发正文 {msg_id}", "ok", "正文已补全")
    elif status == "failed":
        state["body_fail"] += 1
        state["details"].add(f"转发正文 {msg_id}", "fail", "正文补全失败")
    else:
        state["body_skipped"] += 1
    state["message"] = (
        f"正在补全转发正文：{state['body_done']} / {state['body_total']} 条，"
        f"已补全 {state['body_ok']} 条"
    )


def _fail_forward_bodies(count, reason):
    if count <= 0:
        return
    state = _forward_media_state
    state["body_done"] += count
    state["body_fail"] += count
    state["details"].add("转发正文", "fail", f"{count} 条补全失败：{reason}")


async def _backfill_forward_bodies(targets):
    """用同一个网页登录态补全缺失的合并转发正文。"""
    from backend.database import get_db
    from extractor.forwarded import backfill_uploaded_forwards
    from extractor.web_scraper import WebChatScraper

    state = _forward_media_state
    state["phase"] = "body"
    state["message"] = f"正在补全转发正文：0 / {state['body_total']} 条"
    scraper = None
    conn = get_db()
    changed = False
    try:
        if not await _wait_while_job_paused(state):
            return
        scraper = WebChatScraper()
        await scraper.launch()
        if not await scraper.wait_for_login():
            _fail_forward_bodies(state["body_total"] - state["body_done"], "需要重新登录抖音")
            return
        await scraper.navigate_to_chat()
        for target in targets:
            if not await _wait_while_job_paused(state):
                return
            conv_id = target["conv_id"]
            try:
                row = conn.execute(
                    "SELECT name FROM conversations WHERE conv_id = ?", (conv_id,)
                ).fetchone()
                name = str(row[0] or conv_id) if row else conv_id
                if conv_id.isdigit():
                    short_id = conv_id
                else:
                    short_id = await scraper._acquire_short_id(conv_id, name)
            except Exception:
                short_id = None
            if not short_id:
                _fail_forward_bodies(target["count"], "未取到会话编号")
                continue
            before = state["body_done"]
            wanted = set(target.get("msg_ids") or ())

            def _on_result(msg_id, status, detail=""):
                nonlocal changed
                if status == "already" and msg_id not in wanted:
                    return
                if status == "ok":
                    changed = True
                if status == "already":
                    status = "skipped"
                _note_forward_body_result(msg_id, status, detail)

            async def _gate():
                return await _wait_while_job_paused(state)

            stats = None
            try:
                stats = await backfill_uploaded_forwards(
                    scraper.page, conn, conv_id, short_id,
                    gate=_gate, on_result=_on_result,
                )
            except Exception as exc:
                print(f"[forward] 正文补全失败 {conv_id}: {type(exc).__name__}")
            if stats is not None and stats.get("stopped"):
                return
            handled = state["body_done"] - before
            if stats is not None and handled >= target["count"]:
                continue
            remaining = target["count"] - handled
            if remaining > 0:
                _fail_forward_bodies(remaining, "正文补全中断")
    finally:
        if scraper is not None:
            try:
                await asyncio.wait_for(scraper.close(), timeout=10)
            except Exception:
                pass
        conn.close()
        if changed:
            from backend.forwarded import clear_forward_cache

            clear_forward_cache()


async def _run_forward_media_backfill():
    """补全合并转发正文，并下载其中的图片、表情和视频（已有的直接跳过）。"""
    _forward_media_state.update({
        "status": "running", "total": 0, "done": 0, "ok": 0, "exists": 0,
        "failed": 0, "resources": 0,
        "video_total": 0, "video_ok": 0, "video_skipped": 0, "video_fail": 0,
        "body_total": 0, "body_done": 0, "body_ok": 0, "body_fail": 0,
        "body_skipped": 0, "phase": "scan",
        "message": "正在扫描合并转发记录……", "started_at": time.time(),
        "finished_at": None, "paused": False, "stop": False,
    })
    _forward_media_state["details"].reset()
    started = _media_log.start("下载转发聊天记录历史资源")
    start_job_error_run(JOB_MEDIA_IMAGES)
    loop = asyncio.get_running_loop()
    stopped = False

    def _materialize(chunk, start_at=0):
        from extractor.im_media import materialize_forward_card

        cards = new = existing = 0
        for offset, raw in enumerate(chunk):
            label = f"转发记录 #{start_at + offset + 1}"
            try:
                got = materialize_forward_card(raw)
            except Exception as e:
                # 记下是哪一条解不开，别让整批悄悄跳过。
                _forward_media_state["details"].add(label, "fail", str(e))
                continue
            cards += 1
            new += got["new"]
            existing += got["existing"]
            if got["new"]:
                _forward_media_state["details"].add(
                    label, "ok", f"新增保存素材 {got['new']} 个",
                )
            elif got["existing"]:
                # 这条的资源以前就存好了：算「跳过」，不算「存下」，否则每轮都是同一个数。
                _forward_media_state["details"].add(
                    label, "skip",
                    f"素材此前已保存（{got['existing']} 个），本次无新增文件",
                )
            else:
                _forward_media_state["details"].add(
                    label, "skip", "该记录中无可下载的素材",
                )
        return {"cards": cards, "new": new, "existing": existing}

    try:
        from backend.database import get_db
        from extractor.forwarded import missing_body_conversations

        conn = get_db()
        try:
            forward_rows = [
                tuple(row) for row in conn.execute(
                    "SELECT msg_id, conv_id, raw_data FROM messages WHERE raw_data LIKE '%aweType%13600%' "
                    "OR raw_data LIKE '%forwarded_bodies%'"
                )
            ]
        finally:
            conn.close()
        body_targets = missing_body_conversations(forward_rows)
        _forward_media_state["body_total"] = sum(t["count"] for t in body_targets)
        _forward_media_state["total"] = len(forward_rows)
        _forward_media_state["message"] = f"待处理合并转发记录 {len(forward_rows)} 条"
        if body_targets and not _forward_media_state.get("stop"):
            try:
                await _backfill_forward_bodies(body_targets)
            except Exception as exc:
                _fail_forward_bodies(
                    _forward_media_state["body_total"] - _forward_media_state["body_done"],
                    "补全中断",
                )
                print(f"[forward] 正文补全中断：{type(exc).__name__}")
        if _forward_media_state["body_ok"]:
            conn = get_db()
            try:
                rows = [row[0] for row in conn.execute(
                    "SELECT raw_data FROM messages WHERE raw_data LIKE '%aweType%13600%' "
                    "OR raw_data LIKE '%forwarded_bodies%'"
                )]
            finally:
                conn.close()
        else:
            rows = [r[2] for r in forward_rows]
        _forward_media_state["total"] = len(rows)
        _forward_media_state["phase"] = "media"
        _forward_media_state["message"] = f"待处理合并转发记录 {len(rows)} 条"
        for start in range(0, len(rows), 20):
            if _forward_media_state.get("stop"):
                stopped = True
                break
            if not await _wait_while_job_paused(_forward_media_state):
                stopped = True
                break
            chunk = rows[start:start + 20]
            got = await loop.run_in_executor(
                None, lambda part=chunk, begin=start: _materialize(part, begin),
            )
            _forward_media_state["done"] += got["cards"]
            _forward_media_state["ok"] += got["new"]
            _forward_media_state["exists"] += got["existing"]
            _forward_media_state["message"] = (
                f"已处理 {_forward_media_state['done']} / {_forward_media_state['total']} 条，"
                f"新增保存资源 {_forward_media_state['ok']} 个"
            )

        # 第二段：原视频与实况图的小视频。签名地址要在登录态里换，交给视频那条线，
        # 而且只跑「合并转发卡片里」的那批任务（普通聊天视频归「下载历史视频」）。
        if not stopped and not _forward_media_state.get("stop"):
            from extractor.video_downloader import JobStopped, backfill as video_backfill

            _forward_media_state["phase"] = "video"
            _forward_media_state["message"] = "正在解析合并转发记录中的视频地址……"

            def _video_progress(p):
                total = p.get("total") or _forward_media_state["video_total"]
                _forward_media_state["video_total"] = total
                item = p.get("item") or {}
                if item.get("id"):
                    _forward_media_state["details"].add(
                        f"视频 {item['id']}",
                        item.get("status") or "ok",
                        item.get("reason") or "",
                    )
                _forward_media_state["video_skipped"] = int(p.get("skipped") or 0)
                _forward_media_state["message"] = (
                    f"视频：新增保存 {p.get('ok', 0)} 个，失败 {p.get('fail', 0)} 个，"
                    f"本地已有 {p.get('skipped', 0)} 个，共 {total} 个"
                )

            async def _video_gate():
                while True:
                    if _forward_media_state.get("stop"):
                        raise JobStopped()
                    if _forward_media_state.get("paused"):
                        await asyncio.sleep(0.2)
                        continue
                    return

            videos = await video_backfill(
                forwarded_only=True, progress_cb=_video_progress, gate=_video_gate
            )
            _forward_media_state["video_total"] = videos.get("total", 0)
            _forward_media_state["video_ok"] = videos.get("ok", 0)
            _forward_media_state["video_skipped"] = videos.get("skipped", 0)
            _forward_media_state["video_fail"] = videos.get("fail", 0)
            if videos.get("total") and not (videos.get("ok") or videos.get("fail")):
                _forward_media_state["message"] = "视频下载未成功，可能需要重新登录抖音后重试"
    except Exception as e:
        _forward_media_state["status"] = "failed"
        _forward_media_state["message"] = f"错误：{e}"
        _media_log.finish("下载转发聊天记录历史资源（出错）", str(e), started)
        await raise_job_error(
            JOB_MEDIA_IMAGES,
            f"[-] 下载转发记录资源失败: {e}",
            _forward_media_state["message"],
        )
    else:
        _forward_media_state["status"] = "idle" if stopped else "completed"
        # 一句话说清「存下多少资源」：图片 / 表情 / 封面小图 / 视频都算资源，
        # 不再只提视频成功数（用户 2026-12-13 反馈那样看不明白到底存下来什么）。
        attachments = int(_forward_media_state["ok"] or 0)
        existing = int(_forward_media_state.get("exists") or 0)
        videos_ok = int(_forward_media_state["video_ok"] or 0)
        videos_skipped = int(_forward_media_state.get("video_skipped") or 0)
        videos_fail = int(_forward_media_state["video_fail"] or 0)
        resources = attachments + videos_ok
        _forward_media_state["resources"] = resources
        done_cards = int(_forward_media_state["done"] or 0)
        body_ok = int(_forward_media_state.get("body_ok") or 0)
        body_fail = int(_forward_media_state.get("body_fail") or 0)
        body_note = f"补全正文 {body_ok} 条"
        if body_fail:
            body_note += f"（失败 {body_fail} 条）"
        if resources:
            summary = f"共处理转发记录 {done_cards} 条，{body_note}，本次新增保存资源 {resources} 个"
            if videos_ok:
                summary += (
                    f"（其中图片、表情与封面 {attachments} 个，视频 {videos_ok} 个）"
                )
        elif existing or videos_skipped:
            summary = (
                f"共处理转发记录 {done_cards} 条，{body_note}，本次无新增文件："
                f"相关资源此前已保存（{existing + videos_skipped} 个）"
            )
        else:
            summary = f"共处理转发记录 {done_cards} 条，{body_note}，未发现可下载的资源"
        extra = []
        # 只有「本次确实存了新增文件」时才补一句「另有 N 个资源此前已保存」；否则上面那句
        # 已经说清楚了，重复两遍反而看不懂。
        if resources and (existing or videos_skipped):
            extra.append(f"另有 {existing + videos_skipped} 个资源此前已保存")
        if videos_fail:
            extra.append(f"{videos_fail} 个视频下载失败")
        if extra:
            summary += "；" + "，".join(extra)
        _forward_media_state["message"] = (
            f"已停止：{summary}" if stopped else f"完成：{summary}"
        )
        _media_log.finish(
            "下载转发聊天记录历史资源", _forward_media_state["message"], started,
        )
    finally:
        _forward_media_state["finished_at"] = time.time()
        _forward_media_state["paused"] = False
        _forward_media_state["stop"] = False


# ── 视频回填：调 batch_play_info 解析签名 URL 后落地 mp4 ──

@control_router.get("/api/media/videos/status")
async def video_backfill_status():
    return {
        "status": _video_backfill_state["status"],
        "total": _video_backfill_state["total"],
        "done": _video_backfill_state["done"],
        "ok": _video_backfill_state["ok"],
        "failed": _video_backfill_state["failed"],
        "skipped": _video_backfill_state["skipped"],
        "message": _video_backfill_state["message"],
        "started_at": _video_backfill_state["started_at"],
        "finished_at": _video_backfill_state["finished_at"],
        "paused": bool(_video_backfill_state.get("paused")),
        "details": _video_backfill_state["details"].snapshot(),
    }


# ── 「待下载视频条数」的缓存 ──
#
# 这条统计要把整张 messages 表按 raw_data 扫一遍（库上 GB、十几万条消息时实测要
# 5 秒），而面板每次打开都会问一次。旧代码就在处理请求的那条线上同步算：算的这几秒
# 里服务谁都答不上来，于是版本号、配置这些根本不用查库的接口也跟着一起等 —— 表现成
# 「刷新页面要等 5 秒才显示」。现在：算的地方丢线程池（不再占住那条线），算出来的
# 数字缓存一小会儿（连着刷新不反复扫全表）。
#: 缓存多久算新鲜：30 秒。
_VIDEO_PENDING_TTL = 30.0

#: 最近一次算出来的 ``(时间戳, 条数)``。
_video_pending_cache: tuple[float, int] | None = None

#: 同时只让一个线程去扫库（大库上几条并发扫描只会互相拖慢）。
_video_pending_lock = Lock()


def _count_pending_videos() -> int:
    """现算一次「待下载视频条数」（整表扫描，只许在线程里调用）。"""
    from extractor.video_downloader import pending_videos
    from backend.database import get_db

    conn = get_db()
    try:
        return len(pending_videos(conn))
    finally:
        conn.close()


#: 旧数字最多还能用多久（秒）：超过就宁可等一次现算，也不一直显示陈年数字。
_VIDEO_PENDING_MAX_AGE = 3600.0

#: 后台重算有没有在跑（避免每次轮询都再开一个线程）。
_video_pending_refreshing = False


def _refresh_video_pending() -> None:
    """后台重算一次待下载条数，算完换掉缓存（不占请求的那条线）。"""
    global _video_pending_cache, _video_pending_refreshing
    try:
        _video_pending_cache = (time.time(), _count_pending_videos())
    except Exception:                       # 扫库出错就保留旧数字，下次再试
        pass
    finally:
        _video_pending_refreshing = False


def _video_pending_count() -> int:
    """缓存的「待下载视频条数」。

    扫一遍整表要 5 秒以上。过期了也先把旧数字给出去，重算丢到后台线程 —— 面板
    打开就有数字可显示，不会因为这条统计把整个服务一起拖慢。
    """
    global _video_pending_cache, _video_pending_refreshing
    with _video_pending_lock:
        cached = _video_pending_cache
        if cached is not None:
            stamp, count = cached
            age = time.time() - stamp
            if age < _VIDEO_PENDING_TTL:
                return count
            if age < _VIDEO_PENDING_MAX_AGE:
                if not _video_pending_refreshing:
                    _video_pending_refreshing = True
                    Thread(target=_refresh_video_pending, daemon=True).start()
                return count
        count = _count_pending_videos()
        _video_pending_cache = (time.time(), count)
        return count


def _forget_video_pending() -> None:
    """忘掉缓存（回填刚跑完，条数已经变了），下次重新现算。"""
    global _video_pending_cache
    _video_pending_cache = None


def _video_pending_payload() -> dict:
    """面板要的「待下载视频条数」：算好了就给数字，还没算就给个「正在算」。

    第一次算要扫整张 messages 表（大库实测十秒上下），所以不在请求里等：直接起一个
    后台线程去算，这一轮先回 ready=False，面板过一会儿再来问。
    """
    global _video_pending_refreshing
    with _video_pending_lock:
        cached = _video_pending_cache
        if cached is not None:
            stamp, count = cached
            age = time.time() - stamp
            if age >= _VIDEO_PENDING_TTL and age < _VIDEO_PENDING_MAX_AGE \
                    and not _video_pending_refreshing:
                _video_pending_refreshing = True
                Thread(target=_refresh_video_pending, daemon=True).start()
            return {"pending": count, "ready": True}
        if not _video_pending_refreshing:
            _video_pending_refreshing = True
            Thread(target=_refresh_video_pending, daemon=True).start()
    return {"pending": 0, "ready": False}


@control_router.get("/api/media/videos/pending")
async def video_backfill_pending():
    # Reuse the same Python filter as the backfill itself so the count matches
    # what will actually be processed (excludes text replies that quote a video).
    return await asyncio.to_thread(_video_pending_payload)


@control_router.post("/api/media/videos/backfill/stop")
async def video_backfill_stop():
    """「下载历史视频」这一节的停止按钮。"""
    result = _stop_video_backfill()
    active = _job_error_state.get("active")
    if active and active.get("job") == JOB_MEDIA_VIDEOS:
        await resolve_job_error("stop", job=JOB_MEDIA_VIDEOS)
        return {"status": "stopped"}
    return result


@control_router.post("/api/media/videos/backfill")
async def video_backfill_start():
    busy = _long_job_running() or {}
    if busy.get("key") == "videos":
        return JSONResponse({"error": "video backfill already running"}, status_code=409)
    if busy:
        return _queue_notice(busy, "下载历史视频", JOB_MEDIA_VIDEOS)
    # Mark running synchronously before spawning to avoid the check-then-act race.
    _video_backfill_state["status"] = "running"
    asyncio.create_task(_run_video_backfill())
    return {"status": "started"}


async def _run_video_backfill():
    _video_backfill_state.update({
        "status": "running", "total": 0, "done": 0, "ok": 0, "failed": 0,
        "skipped": 0, "message": "启动浏览器解析视频 URL...",
        "started_at": time.time(), "finished_at": None,
        "paused": False, "stop": False,
    })
    _video_backfill_state["details"].reset()
    start_job_error_run(JOB_MEDIA_VIDEOS)
    failures = {"count": 0}
    started = _media_log.start("下载历史视频")
    _last_logged = [0]

    def _cb(p):
        _video_backfill_state["total"] = p.get("total", _video_backfill_state["total"])
        _video_backfill_state["ok"] = p.get("ok", 0)
        fail = p.get("fail", 0)
        _video_backfill_state["failed"] = fail
        _video_backfill_state["skipped"] = p.get("skipped", 0)
        _video_backfill_state["done"] = (
            _video_backfill_state["ok"] + _video_backfill_state["failed"] + _video_backfill_state["skipped"]
        )
        cur = p.get("current", "")
        _video_backfill_state["message"] = (
            f"新增保存 {_video_backfill_state['ok']} 个，失败 {_video_backfill_state['failed']} 个，"
            f"跳过 {_video_backfill_state['skipped']} 个，共 {_video_backfill_state['total']} 个（{cur[-12:] if cur else ''}）"
        )
        # 每 10 条往「媒体与转写」写一行进度：视频一条要几十秒，不写日志就像卡住了。
        done_now = _video_backfill_state["done"]
        if done_now - _last_logged[0] >= 10:
            _last_logged[0] = done_now
            _media_log.write(
                f"进度 {done_now}/{_video_backfill_state['total']}"
                f"（新增保存 {_video_backfill_state['ok']} 个，失败 {_video_backfill_state['failed']} 个，"
                f"跳过 {_video_backfill_state['skipped']} 个）",
                tag="视频",
            )
        # 逐条明细：面板上能看到具体哪个视频没下到、为什么。
        item = p.get("item") or {}
        if item.get("id"):
            _video_backfill_state["details"].add(
                f"视频 {item['id']}",
                item.get("status") or "ok",
                item.get("reason") or "",
            )
        # A new failed video pauses the job and reports it once per run.
        if fail > failures["count"]:
            failures["count"] = fail
            reason = p.get("last_error") or "未知原因"
            raise_job_error_soon(
                JOB_MEDIA_VIDEOS,
                f"[-] 视频下载失败: {reason}",
                _video_backfill_state["message"],
                merge=True,
            )

    async def _gate():
        """Pause between videos while the dialog is open; stop on request."""
        state = _video_backfill_state
        while True:
            if state.get("stop"):
                raise JobStopped()
            if state.get("paused"):
                await asyncio.sleep(0.2)
                continue
            return

    try:
        # Import inside try so a failed import sets status='failed', not stuck 'running'.
        from extractor.video_downloader import JobStopped, backfill as run_backfill
        result = await run_backfill(progress_cb=_cb, gate=_gate)
        if result.get("stopped") or _video_backfill_state.get("stop"):
            _video_backfill_state["status"] = "idle"
            _video_backfill_state["message"] = (
                f"已停止：新增保存 {result['ok']} 个，失败 {result['fail']} 个，跳过 {result['skipped']} 个"
            )
            _media_log.finish(
                "下载历史视频（手动停止）",
                f"新增保存 {result['ok']} 个，失败 {result['fail']} 个，跳过 {result['skipped']} 个",
                started,
            )
        else:
            _video_backfill_state["status"] = "completed"
            _video_backfill_state["message"] = (
                f"完成：新增保存 {result['ok']} 个，失败 {result['fail']} 个，跳过 {result['skipped']} 个，共 {result['total']} 个"
            )
            _media_log.finish(
                "下载历史视频",
                f"新增保存 {result['ok']} 个，失败 {result['fail']} 个，"
                f"跳过 {result['skipped']} 个，共 {result['total']} 个",
                started,
            )
            if result.get("total") and not (result.get("ok") or result.get("fail") or result.get("skipped")):
                # Nothing happened at all — usually "not logged in".
                await raise_job_error(
                    JOB_MEDIA_VIDEOS,
                    "[-] 本次没有任何视频下载成功（可能未登录或链接已失效）",
                    _video_backfill_state["message"],
                )
    except Exception as e:
        _video_backfill_state["status"] = "failed"
        _video_backfill_state["message"] = f"错误：{e}"
        _media_log.finish("下载历史视频（出错）", str(e), started)
        await raise_job_error(
            JOB_MEDIA_VIDEOS,
            f"[-] 下载历史视频失败: {e}",
            _video_backfill_state["message"],
        )
    finally:
        _video_backfill_state["finished_at"] = time.time()
        _video_backfill_state["paused"] = False
        _video_backfill_state["stop"] = False
        # 刚补过一轮，「待下载条数」肯定变了：别让面板还显示缓存里那个旧数字
        _forget_video_pending()


@control_router.get("/i18n.js")
async def panel_i18n_js():
    """面板词典：把 common/i18n 里的面板文案发给页面，改词典刷新即生效。"""
    body = "window.__PANEL_I18N__ = " + json.dumps(
        _i18n.panel_payload(), ensure_ascii=False
    ) + ";"
    return Response(
        content=body,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@control_router.get("", response_class=HTMLResponse)
@control_router.get("/", response_class=HTMLResponse)
async def panel_page():
    visit_count.ping()
    return HTMLResponse(
        content=PANEL_HTML,
        headers={"Content-Type": "text/html; charset=utf-8"},
    )


def _panel_status_snapshot() -> dict:
    """面板运行状态轮询里那几个数据库数字。

    放到线程里跑：库可能有上 GB、十几万条消息，冷启动时那句 ``COUNT(*)`` 要接近
    1 秒 —— 直接在请求里等就把整条通道占住了。
    """
    stats = database.get_stats()
    conn = database.get_db()
    try:
        row = conn.execute("SELECT MAX(last_message_time) FROM conversations").fetchone()
        last_time = row[0] if row and row[0] else 0
        convs = conn.execute(
            "SELECT name FROM conversations ORDER BY last_message_time DESC").fetchall()
    finally:
        conn.close()
    return {
        "conversations": stats["conversations"],
        "messages": stats["messages"],
        "users": stats["users"],
        "last_message_time": last_time,
        "conversation_names": [c[0] for c in convs if c[0]],
    }


@control_router.get("/api/status")
async def panel_status():
    snapshot = await asyncio.to_thread(_panel_status_snapshot)
    cfg = _load_config()

    return {
        **snapshot,
        "custom_filters": cfg.get("custom_filters", []),
        "scrape": {
            "status": _scrape_state["status"],
            "kind": _scrape_state.get("kind", "scrape"),
            "started_at": _scrape_state["started_at"],
            "finished_at": _scrape_state["finished_at"],
            "message": _scrape_state["message"],
            "paused": bool(_scrape_state.get("paused")),
        },
        # Error dialog + bottom-right notices, shared by every long job.
        "job_error": {
            "active": _public_job_error(),
            "alerts": _public_job_alerts(),
        },
        # 三个媒体/转写任务的状态：面板据此把「所有」长任务的开始按钮一起灰掉
        # （同一时间只允许一个，后端也只放行一个，拦下的会弹「正在排队」）。
        "media_jobs": {
            "images": _backfill_state.get("status"),
            "forward": _forward_media_state.get("status"),
            "videos": _video_backfill_state.get("status"),
            "refresh": _discover_state.get("status"),
        },
        "export": {
            "status": _export_state["status"],
            "file_path": _export_state["file_path"],
            "message": _export_state["message"],
        },
        "scheduler": {
            "enabled": _scheduler_state["enabled"],
            "schedule": _scheduler_state["schedule"],
            # 勾选式时间表：能反解就回一份（面板照着画勾选），反解不了是 None
            # （面板会把高级输入框打开，把表达式原文填进去）。
            "rule": _cron_to_simple_rule(_scheduler_state["schedule"]),
            "next_run": _scheduler_state["next_run"],
        },
    }


@control_router.get("/api/overview")
async def panel_overview(refresh: int = 0):
    """概览页「数据总览」。

    单独一个接口，不塞进 /api/status：那边 5 秒轮询一次，而这里要扫整张
    messages 表、遍历媒体目录。放在线程里算（见 backend/overview.py 的缓存
    说明），概览页打开时才来取，慢一点也不会堵住别的请求。

    refresh=1 跳过缓存强制重算（测试与以后的手动刷新用）。
    """
    # 普通请求立刻返回（缓存过期也是先给旧数字）；只有手动刷新会真的重算，
    # 放到线程里跑，别把整个服务的事件循环卡住。
    data = await asyncio.to_thread(_overview.collect, bool(refresh))
    return {
        **data,
        "schedule": {
            "enabled": bool(_scheduler_state["enabled"]),
            "next_run": _scheduler_state.get("next_run"),
        },
    }


# ── About / self-update ──
#
# 「远端版本」和「每个版本改了什么」都直接读 GitHub 上的 Release：版本号是 Release
# 的标签（vX.Y.Z），更新内容是 Release 正文（发版时用 docs/releases/vX.Y.Z.md 建的
# 中文说明）。有没有新版本只看版本号大小，既不数 commit，也不要求本地有 .git。
GITHUB_API = "https://api.github.com"
#: 一次读多少个 Release（GitHub 按发布时间倒序给，这里再按版本号排一遍）。
_RELEASE_PAGE_SIZE = 30
_UPDATE_TIMEOUT = 15.0
# 检测结果缓存：点一次「检查更新」不该因为网络慢而每次都等十几秒。
_UPDATE_CACHE_TTL = 30.0
_update_cache: tuple[float, dict] | None = None

# 「检查更新」的实时进度日志：一次检测要连 GitHub（慢的时候十几秒），面板靠它显
# 示「现在走到哪一步」，免得按钮点下去之后看起来毫无反应。日志只在内存里留最近
# 几十行，不进磁盘；面板每次点击带一个自己的 check_id —— 只有 id 对得上才返回内容，
# 于是新一次检测开始时不会把上一次的旧日志错当成这次的进度。
_CHECK_LOG_LIMIT = 40
_check_log: list[dict] = []
_check_id = ""


def _check_log_reset(check_id: str) -> None:
    """开始一次新的检测：清空日志，并记住这次检测的编号。"""
    global _check_id
    _check_id = check_id
    _check_log.clear()


def _check_log_add(text: str) -> None:
    """往进度日志里追一行（带时间戳，面板按本地时间显示）。"""
    _check_log.append({"time": time.time(), "text": text})
    if len(_check_log) > _CHECK_LOG_LIMIT:
        del _check_log[:len(_check_log) - _CHECK_LOG_LIMIT]


class _UpdateCheckError(Exception):
    """检测更新失败（网络不通 / 仓库不存在 / 凭据无效 / API 限流）。"""


def _github_token() -> str:
    """检查更新 / 拉代码时拿去用的 Token（没存过就是空串）。

    Token 由用户在「关于 → 私有仓库凭据」里保存；存过就一直用到用户点「清除」为止。
    """
    return _github_auth.load()


def _github_read(url: str, *, quiet_404: bool = False, token: str | None = None):
    """读一个 GitHub API，返回 (JSON 内容, 响应头)。

    带上 Token 才能看到私有仓库（未认证时 GitHub 对私有仓库一律回 404）。
    ``quiet_404`` 时 404 返回 ``(None, None)`` —— 那表示「这个 commit / 分支远端
    没有」，算不算错误交给调用方判断；其余失败都折算成 ``_UpdateCheckError``。
    """
    headers = {
        "User-Agent": "douyin-chat-export-panel",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    auth = _github_token() if token is None else token
    if auth:
        headers["Authorization"] = f"Bearer {auth}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=_UPDATE_TIMEOUT) as response:
            head = response.headers
            try:
                body = json.loads(response.read().decode("utf-8"))
            except ValueError as exc:              # 非法 JSON
                raise _UpdateCheckError("bad_response") from exc
            return body, head
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            if quiet_404:
                return None, None
            raise _UpdateCheckError("repo_missing") from exc
        if exc.code == 401:
            # Token 失效/被撤销：这和「仓库不存在」是两回事，要分开提示
            raise _UpdateCheckError("token_invalid") from exc
        if exc.code in (403, 429):
            raise _UpdateCheckError("rate_limited") from exc
        raise _UpdateCheckError(f"http_{exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise _UpdateCheckError("network") from exc


def _github_json(url: str, *, quiet_404: bool = False, token: str | None = None):
    """读一个 GitHub API 的内容，404 时按 quiet_404 决定返回 None 还是报错。"""
    return _github_read(url, quiet_404=quiet_404, token=token)[0]




#: 版本标签的形状：v1.4.2 / 1.4.2（别的标签一律不认，免得把 "backup" 之类当版本）。
_VERSION_TAG_RE = re.compile(r"^[vV]?(\d+\.\d+\.\d+)$")


def _tag_version(name: str) -> str | None:
    """标签名里的版本号；不是 vX.Y.Z 形状的标签返回 None。"""
    match = _VERSION_TAG_RE.match(str(name or "").strip())
    return match.group(1) if match else None


def _release_entry(item: dict) -> dict | None:
    """一条 GitHub Release → 面板要的形状；草稿、预发布、非版本标签都跳过。

    「每个版本改了什么」直接取 Release 正文：它本来就是发版时用
    docs/releases/vX.Y.Z.md 建出来的中文说明，比一串 commit 标题可读，
    而且不需要本地有 .git、也不需要数提交。
    """
    if not isinstance(item, dict):
        return None
    if item.get("draft") or item.get("prerelease"):
        return None                      # 还没发布 / 预发布：不能当成新版本推给用户
    version = _tag_version(item.get("tag_name"))
    if not version:
        return None
    return {
        "version": version,
        "title": str(item.get("name") or "").strip(),
        "body": str(item.get("body") or ""),
        "url": str(item.get("html_url") or ""),
        "date": _iso_date(item.get("published_at") or item.get("created_at") or ""),
    }


def _fetch_remote_releases() -> list[dict]:
    """GitHub 上已发布的版本，按版本号从新到旧。

    一条请求就把版本号、发布说明、发布页地址和日期都拿回来了；有没有新版本、
    每个版本改了什么，全看这一份。
    """
    _check_log_add("向 GitHub 读取已发布的版本…")
    payload = _github_json(
        f"{GITHUB_API}/repos/{_version.REPOSITORY_SLUG}"
        f"/releases?per_page={_RELEASE_PAGE_SIZE}"
    )
    if not isinstance(payload, list):
        raise _UpdateCheckError("bad_response")
    releases = [entry for entry in (_release_entry(item) for item in payload) if entry]
    releases.sort(
        key=lambda item: _version.version_key(item["version"]), reverse=True
    )
    _check_log_add(f"取到 {len(releases)} 个已发布的版本")
    return releases


def _latest_version(releases: list[dict]) -> str:
    """版本号最大的那个（不按接口返回的顺序猜）。"""
    return max(releases, key=lambda item: _version.version_key(item["version"]))["version"]


async def _remote_reachable() -> bool:
    """先问一下远端仓库本身在不在。

    更新源不可达时（仓库没建、Token 没配好、网络不通）快速失败，省下 git fetch
    那十几秒等待；拿不准时返回 True，交给后面的检测流程自己判断。
    """
    try:
        payload = await asyncio.to_thread(
            _github_json, f"{GITHUB_API}/repos/{_version.REPOSITORY_SLUG}", quiet_404=True,
        )
    except _UpdateCheckError:
        return True                      # 限流/网络错误由后面统一报
    return payload is not None


async def _collect_update_uncached() -> dict:
    """检测更新：远端版本号和逐版本说明都直接读 GitHub 上的 Release。

    有没有新版本只看版本号大小（本地 VERSION 与最新 Release 比）；更新内容是每个
    Release 的正文，原样交给面板渲染 —— 本地没有 .git、没装 git 都不影响。
    """
    current = _version.VERSION
    if not _version.version_key(current):
        raise _UpdateCheckError("bad_local_version")
    _check_log_add(f"本地版本 v{current}")

    # 先做一次便宜的「仓库在不在」预检，不可达就别去读 Release 了
    _check_log_add("先确认更新源读得到…")
    if not await _remote_reachable():
        raise _UpdateCheckError(
            "repo_missing" if not _github_token() else "repo_forbidden"
        )
    _check_log_add("更新源读得到，开始读已发布的版本")

    releases = await asyncio.to_thread(_fetch_remote_releases)
    if not releases:
        raise _UpdateCheckError("no_remote_version")
    remote_version = _latest_version(releases)
    current_key = _version.version_key(current)
    # 只留比本地新的版本，最新排在最前面（面板从上往下就是升级顺序）
    newer = [
        item for item in releases
        if _version.version_key(item["version"]) > current_key
    ]
    newer.sort(key=lambda item: _version.version_key(item["version"]), reverse=True)
    available = bool(newer)
    _check_log_add(
        f"GitHub 上最新的版本是 v{remote_version}"
        + ("，比本地新" if available else "，已经是最新的")
    )

    repository = await asyncio.to_thread(_remote_repository)
    # 「查看变更」点开的是这个版本自己的发布页；没有发布页时退回发布页列表。
    release_url = (newer[0]["url"] if newer else "") or f"{repository}/releases"
    return {
        "ok": True,
        "current_version": current,
        "remote_version": remote_version,
        "update_available": available,
        "versions": newer,
        "repository_url": repository,
        "release_url": release_url,
        "updatable": _version.is_fork_repository(repository),
    }


async def _collect_update(*, refresh: bool = False) -> dict:
    """带 30 秒缓存的检测：反复点击「检查更新」不用重复等网络。"""
    global _update_cache
    now = time.time()
    if not refresh and _update_cache and now - _update_cache[0] < _UPDATE_CACHE_TTL:
        _check_log_add("命中 30 秒内的检测结果缓存，直接用上次的结果")
        return _update_cache[1]
    result = await _collect_update_uncached()
    _update_cache = (time.time(), result)
    return result


def _invalidate_update_cache() -> None:
    global _update_cache
    _update_cache = None


def _repo_slug(url: str) -> str:
    text = (url or "").strip().rstrip("/")
    if text.endswith(".git"):
        text = text[:-4]
    text = text.replace("git@github.com:", "").replace("ssh://", "").replace("https://", "").replace("http://", "")
    for host in ("github.com/", "www.github.com/"):
        if host in text:
            text = text.split(host, 1)[1]
            break
    return text.strip("/")


def _remote_repository() -> str:
    """更新源地址。

    以前是「优先读 git 的 origin」—— 用本项目的人拿到的目录里没有 `.git`，读不到就退回
    内置地址，等于这个优先分支从来就没生效过。现在直接用内置地址。
    """
    return _version.REPOSITORY_URL


def _remote_branch() -> str:
    return _version.REPOSITORY_BRANCH


def _iso_date(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    return parsed.astimezone(timezone.utc).date().isoformat()


def _local_version_payload() -> dict:
    return {
        "version": _version.VERSION,
        "repository_url": _remote_repository(),
        "fork_url": _version.REPOSITORY_URL,
        "upstream_url": _version.UPSTREAM_REPOSITORY_URL,
        "author": _version.AUTHOR,
        "upstream_author": _version.UPSTREAM_AUTHOR,
        "license": _version.LICENSE_NAME,
    }


def _update_error_message(code: str) -> str:
    """错误码对应的中文提示（接口和进度日志共用一份，免得两处说法不一致）。"""
    messages = {
        "repo_missing": "更新源暂时读不到：仓库可能还没公开，或私有仓库需要先在「关于」页填写只读 Token",
        "repo_forbidden": "读不到仓库：Token 可能没有这个仓库的权限，或仓库地址不对",
        "token_invalid": "GitHub Token 无效或已过期，请在「关于」页重新填写",
        "credentials_missing": "需要 GitHub 凭据才能读取私有仓库，请在「关于」页填写只读 Token",
        "rate_limited": "GitHub 接口访问次数用完了，请稍后再试",
        "network": "连不上 GitHub，请检查网络或代理",
        "bad_response": "GitHub 返回了无法解析的内容",
        "no_remote_version": "更新源上还没有发布过任何版本（Release），判断不了最新版本",
        "bad_local_version": "读不到本地版本号，请检查 common/version.py 里的 VERSION",
    }
    if code.startswith("http_"):
        return f"GitHub 接口返回 {code[5:]}"
    return messages.get(code, "检测更新失败")


def _raise_update_error(code: str, detail: str = ""):
    return JSONResponse(
        {"ok": False, "error_code": code, "error": _update_error_message(code), "detail": detail},
        status_code=502,
    )


def _update_error_code(exc: Exception) -> str:
    if isinstance(exc, _UpdateCheckError):
        return str(exc)
    return "unknown"


def _update_error_response(exc: Exception) -> JSONResponse:
    """把检测过程中的异常统一变成面板能读的提示。"""
    code = _update_error_code(exc)
    detail = "" if isinstance(exc, _UpdateCheckError) else str(exc)
    return _raise_update_error(code, detail)


# ── 私有仓库的 GitHub 凭据（「关于」页里的只读 Token） ──
#
# Token 存在 config/github_token，接口只回「有没有、是谁」，从不回 Token 本身。
class _GithubTokenRequest(BaseModel):
    token: str = ""


def _github_account(token: str) -> str:
    """Token 对应的登录名；拿不到时返回空串。"""
    try:
        data = _github_json(f"{GITHUB_API}/user", token=token)
    except _UpdateCheckError:
        return ""
    return str(data.get("login") or "") if isinstance(data, dict) else ""


# ── 「Token 是谁」的缓存 ──
#
# 这个答案要问 GitHub，慢网络下能等满接口超时（15 秒）。旧代码是在处理请求的过程里
# **同步**等它的，而处理请求的只有唯一那条通道 —— 它一卡，面板上别的接口（版本号、
# 配置、运行状态…）全都跟着等，表现成「打开面板要十几秒才出内容」。
# 现在：答案只从下面这份缓存里取（没有就先给空串），问的事丢给后台线程去做。
#: 缓存多久算新鲜：10 分钟。同一个 Token 的登录名不会变，没必要反复问。
_GITHUB_ACCOUNT_TTL = 600.0

#: 最近一次问到的登录名：``(时间戳, 登录名)``。问不到也记（空串），
#: 否则每次打开面板都要为同一个失败再等一遍。
_github_login_cache: tuple[float, str] | None = None

#: 后台补问有没有在跑（慢网络上别堆出一串请求）。
_github_login_refreshing = False


def _github_login_snapshot() -> tuple[str, bool]:
    """**立刻**能拿到的登录名，以及它是不是已经过期（过期就该后台补问一次）。

    从没问过时是空串 —— 面板那句「是谁」先空着，不让打开面板的人等网络。
    """
    if _github_login_cache is None:
        return "", False
    stamp, login = _github_login_cache
    return login, (time.time() - stamp) < _GITHUB_ACCOUNT_TTL


def _remember_github_login(login: str) -> None:
    """记住「Token 是谁」；问不到时记空串（失败也缓存，不反复重试）。"""
    global _github_login_cache
    _github_login_cache = (time.time(), login)


def _forget_github_login() -> None:
    """忘掉记住的登录名（Token 换了或删了），下次打开面板时后台重新问一遍。"""
    global _github_login_cache
    _github_login_cache = None


def _schedule_github_login_refresh(token: str) -> None:
    """在后台线程里补问一次「Token 是谁」，**绝不在这里等网络**。"""
    global _github_login_refreshing
    if not token or _github_login_refreshing:
        return
    _github_login_refreshing = True

    def run() -> None:
        global _github_login_refreshing
        try:
            _remember_github_login(_github_account(token))
        except Exception:                  # 问不到也算一个答案，别让线程炸出去
            _remember_github_login("")
        finally:
            _github_login_refreshing = False

    Thread(target=run, name="github-login-refresh", daemon=True).start()


def warm_github_login() -> None:
    """服务启动时先问一次「Token 是谁」（后台线程），面板第一次打开就有名字。

    没有可用的 Token（没配）时什么都不做。
    """
    _schedule_github_login_refresh(_github_token())


def _credential_scope(token: str) -> tuple[str, str]:
    """检查 Token 能用吗，返回 (状态, 登录名)。

    状态：``ok`` / ``invalid``（401，Token 无效或过期）/ ``forbidden``（读不到
    这个仓库，通常是 Token 没勾选该仓库）/ ``unknown``（限流、网络等）。
    """
    login = _github_account(token)
    try:
        payload = _github_json(
            f"{GITHUB_API}/repos/{_version.REPOSITORY_SLUG}", token=token, quiet_404=True,
        )
    except _UpdateCheckError as exc:
        code = str(exc)
        if code == "token_invalid":
            return "invalid", login
        if code == "repo_missing":
            return "forbidden", login
        return "unknown", login
    if payload is None:
        return "forbidden", login
    return "ok", login


@control_router.get("/api/update/token")
async def update_token_status():
    """Token 状态：只告诉面板「有没有、是谁」，不回 Token 本身。

    「有没有」看的是文件（存过就是存过）；「是谁」只在后台补问一次，不在这个请求里等。
    """
    token = _github_auth.load()
    try:                             # 跨盘符时 relpath 会抛 ValueError，退回绝对路径
        location = os.path.relpath(_github_auth.TOKEN_PATH, _version.REPO_ROOT)
    except ValueError:
        location = _github_auth.TOKEN_PATH
    usable = _github_token()
    login = ""
    if usable:
        # 「是谁」只看缓存，不在这个请求里等 GitHub（等的话面板会卡十几秒）
        login, fresh = _github_login_snapshot()
        if not fresh:
            _schedule_github_login_refresh(usable)
    return {
        "configured": bool(token),
        "login": login,
        "path": location,
    }


@control_router.post("/api/update/token")
async def update_token_save(req: _GithubTokenRequest):
    token = _github_auth.normalize(req.token)
    if not token:
        return JSONResponse({"error": "请先粘贴 Token"}, status_code=400)
    if not _github_auth.is_plausible(token):
        return JSONResponse({"error": "Token 格式不像 GitHub Token，请检查是否粘贴完整"}, status_code=400)

    status, login = await asyncio.to_thread(_credential_scope, token)
    if status != "ok":
        # 存不下就别存：存了反而让「检查更新」一直报权限错误
        if status == "invalid":
            hint = "Token 无效或已过期，请重新生成一个"
        elif status == "forbidden":
            hint = (f"Token 属于 {login}，但没有 {_version.REPOSITORY_SLUG} 的读取权限"
                    if login else f"这个 Token 没有 {_version.REPOSITORY_SLUG} 的读取权限")
        else:
            hint = "验证时连不上 GitHub，请稍后重试"
        return JSONResponse({"error": hint, "status": status}, status_code=400)

    _github_auth.save(token)
    # 换了凭据，之前缓存的检测结果可能已经不成立
    _invalidate_update_cache()
    if login:
        _remember_github_login(login)     # 刚才校验时已经知道是谁，先记下来给面板用
    else:
        _forget_github_login()            # 没问出来：下次打开面板让后台再问
    return {"saved": True, "login": login, "login_unknown": not login}


@control_router.delete("/api/update/token")
async def update_token_clear():
    cleared = _github_auth.clear()
    _invalidate_update_cache()
    _forget_github_login()
    return {"cleared": cleared}


@control_router.get("/api/update/info")
async def update_info():
    """「关于」页的静态信息：版本号、仓库地址、作者。

    这里全是本地信息，**一个网络请求都不发**：面板一打开就要显示版本号，不能让它
    等 GitHub（慢网络下那一步要十几秒）。读 git 拿 commit 数会开子进程，所以放到
    线程里跑；Token 的「是谁」同样只取缓存，问的事交给后台线程。
    """
    payload = await asyncio.to_thread(_local_version_payload)
    token = _github_auth.load()
    usable = _github_token()
    login = ""
    if usable:
        login, fresh = _github_login_snapshot()
        if not fresh:
            _schedule_github_login_refresh(usable)
    payload.update({
        "repository_git_url": _version.REPOSITORY_GIT_URL,
        "token": {
            "configured": bool(token),
            "login": login,
        },
        "update": {
            "status": _update_state["status"],
            "message": _update_state["message"],
            "started_at": _update_state["started_at"],
            "finished_at": _update_state["finished_at"],
        },
    })
    return payload


@control_router.get("/api/env/check")
async def env_check():
    """「关于」页的环境检测按钮：检查 Python / Node / ffmpeg 等运行条件。

    与 start.html 用的是同一套检查项和返回结构（那边由 tools/env_check.ps1 提供，
    因为新电脑上 Python 装没装正是被检测的对象）。这个接口每次调用都重新检测，
    不缓存，方便"处理完再点一次"。
    """
    from backend import env_check as _env_check

    return await asyncio.to_thread(_env_check.collect)




@control_router.get("/api/update/check")
async def update_check(refresh: bool = False, check_id: str = ""):
    """去远端仓库看有没有新版本，并列出每个新版本的更新内容。

    ``check_id`` 是面板自己生成的这次检测的编号（同一个编号也用来读进度日志）：
    检测一开始就把日志清空并换成这个编号，面板于是不会读到上一次的旧进度。
    """
    _check_log_reset(check_id)
    _check_log_add("开始检查更新…")
    try:
        result = await _collect_update(refresh=refresh)
    except Exception as exc:                       # 兜底，别让面板 500
        _check_log_add("检查失败：" + _update_error_message(_update_error_code(exc)))
        return _update_error_response(exc)
    _check_log_add("检查完成")
    return result


@control_router.get("/api/update/check/log")
async def update_check_log(check_id: str = ""):
    """「检查更新」的实时进度：给面板的日志框用，只回内存里最近几十行。

    ``check_id`` 对不上（这次检测还没轮到后端处理）时回 ``pending``，面板照旧等，
    不会把上一次的日志错当成这次的进度。
    """
    if check_id and check_id != _check_id:
        return {"pending": True, "lines": []}
    return {"pending": False, "lines": list(_check_log)}


# ── 自动检查更新与发现新版本后的处理 ──────────────────────────────────────
#
# 服务启动时立刻检查一次，之后固定每小时检查一次，不提供用户开关。
# 发现新版本后直接下载代码包并替换代码，但不自动重启；用户在管理面板或
# 聊天查看器里确认后，再触发重启服务。

def _update_auto_check_payload() -> dict:
    """自动检查更新的当前状态（只读，面板「关于」页用）。"""
    return {
        "interval": UPDATE_CHECK_INTERVAL,
        "next_run": _update_auto_check_state.get("next_run"),
        "last_run": _update_auto_check_state.get("last_run"),
        "last_result": _update_auto_check_state.get("last_result"),
        "running": bool(_update_auto_check_state.get("running")),
    }


def _release_summary(body: str, limit: int = 3) -> str:
    """把 Release 正文压成通知里的一句话：去掉 Markdown 记号，只留前几条。"""
    parts: list[str] = []
    for raw in str(body or "").splitlines():
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        text = re.sub(r"^(?:[-*]|\d+[.)])\s+", "", text)
        text = text.replace("\\-", "").replace("**", "").strip()
        if text:
            parts.append(text)
        if len(parts) >= limit:
            break
    return "；".join(parts)


def _update_versions_text(result: dict) -> str:
    """通知正文里的逐版本说明：一个版本一行（最新在前）。"""
    lines: list[str] = []
    for item in (result.get("versions") or [])[:3]:
        version = str(item.get("version") or "")
        summary = _release_summary(str(item.get("body") or ""))
        lines.append(f"- v{version}：{summary}" if summary else f"- v{version}")
    return "\n".join(lines)


async def _notify_update_download_started(result: dict, started: dict) -> None:
    """开始下载新版本时推一条通知；没配 SendKey 时 notify 会静默返回。"""
    remote = str(started.get("to_version") or result.get("remote_version") or "")
    lines = [
        f"**当前版本**：v{started.get('from_version') or _version.VERSION}",
        f"**目标版本**：v{remote}",
    ]
    versions = _update_versions_text(result)
    if versions:
        lines += ["", versions]
    lines += ["", "新版本下载完成后不会自动重启；打开管理面板或聊天查看器确认后即可重启服务。"]
    await _notify_new_version(f"抖音聊天导出 · 开始自动更新到 v{remote}", "\n".join(lines))


async def _run_update_check_once() -> dict:
    """检查一次更新；有新版本就下载并替换代码（不自动重启）。

    出错也不抛出去（网络不通、Token 失效都只是「这次没查到」）：循环不能死在
    一次网络抖动上，否则之后就再也不会自动检查了。
    """
    _update_auto_check_state["running"] = True
    try:
        try:
            result = await _collect_update(refresh=True)
        except Exception as exc:
            code = _update_error_code(exc)
            result = {"ok": False, "error_code": code, "error": _update_error_message(code)}
    finally:
        _update_auto_check_state["running"] = False
    _update_auto_check_state["last_run"] = time.time()
    auto: dict | None = None
    if result.get("ok") and result.get("update_available"):
        auto = await _handle_new_version(result)
    _update_auto_check_state["last_result"] = {
        "ok": bool(result.get("ok")),
        "update_available": bool(result.get("update_available")),
        "current_version": result.get("current_version") or _version.VERSION,
        "remote_version": result.get("remote_version") or "",
        "error": result.get("error") or "",
        "auto_update": auto,
    }
    return result


# ── 自动更新：发现新版本就直接下载并覆盖代码（不自动重启） ────────────────
#
# 下载代码包、装依赖、构建前端由 tools/update.py 完成，完成后不改状态为「自动重启」，
# 而是等待用户在管理面板或聊天查看器里确认后再重启服务。

#: 自动更新出问题时的提示里统一带上这几份日志在哪儿（用户照着一看就知道卡在哪一步）。
_UPDATE_LOG_HINT = (
    "相关日志：config/logs/update.log（更新过程）、config/logs/restart.log（重启过程）、"
    "config/logs/server.log（服务输出），面板「日志」页也能直接看。"
)


async def _handle_new_version(result: dict) -> dict | None:
    """自动检查发现新版本：直接下载并替换代码，不自动重启服务。"""
    if (_update_state.get("status") in ("running", "restarting")
            or _update_state.get("restart_required")):
        _check_log_add("已有更新正在进行或等待重启，这次跳过")
        return {"action": "skipped", "code": "updating", "detail": ""}
    started = _start_update_task(result, want_restart=False, notify=True)
    _check_log_add(f"自动更新已开始：v{started['from_version']} → v{started['to_version']}")
    await _notify_update_download_started(result, started)
    return {"action": "started"}


async def _report_auto_update_problem(message: str, detail: str = "") -> None:
    """自动更新没能顺利跑完时的统一收尾：面板弹一条 + 微信推一条（都带日志位置）。

    走的是和其他任务报错同一套队列，所以不管用户当时在看哪一页都会看到，两分钟没人
    理会就收进右下角常驻，直到用户自己点掉。
    """
    await raise_job_error(JOB_UPDATE, message, "\n\n".join(
        part for part in ((detail or "").strip(), _UPDATE_LOG_HINT) if part
    ))
    reason = message + (f"；{detail.strip()}" if detail.strip() else "")
    await _notify_new_version(
        "抖音聊天导出 · 自动更新没能完成",
        "\n\n".join([_build_failure_desp(reason, UPDATE_LOG_PATH), _UPDATE_LOG_HINT]),
    )


async def _update_check_loop() -> None:
    """自动检查更新：服务启动后立刻查一次，之后每隔一小时查一次。"""
    try:
        while True:
            _update_auto_check_state["next_run"] = time.time()
            await _run_update_check_once()
            _update_auto_check_state["next_run"] = time.time() + UPDATE_CHECK_INTERVAL
            await asyncio.sleep(UPDATE_CHECK_INTERVAL)
    except asyncio.CancelledError:
        pass


def start_update_check_on_startup() -> None:
    """启动自动检查更新的后台任务（启动时先检查一次，之后每小时一次）。"""
    task = _update_auto_check_state.get("task")
    if task is not None and not task.done():
        task.cancel()
    _update_auto_check_state["task"] = asyncio.create_task(_update_check_loop())
    _update_auto_check_state["next_run"] = time.time()
    print(
        log_text("[i] 自动检查更新已启动：启动时检查一次，之后每小时检查一次"),
        flush=True,
    )


def _pending_update_payload() -> dict:
    """给管理面板和聊天查看器用的「新版本已下载，等待重启」提示数据。"""
    ready = bool(_update_state.get("restart_required")) and _update_state.get("status") == "completed"
    return {
        "ok": True,
        "update_ready": ready,
        "from_version": _update_state.get("from_version") or _version.VERSION,
        "to_version": _update_state.get("to_version") or "",
        "versions": list(_update_state.get("versions") or []) if ready else [],
        "status": _update_state.get("status") or "idle",
        "message": _update_state.get("message") or "",
    }


async def _restart_update_after_download() -> JSONResponse | dict:
    """用户确认后重启服务（只在有新版本等待重启时放行）。"""
    if _update_state.get("status") == "restarting":
        return {"ok": True, "restarting": True, "already": True}
    if not _update_state.get("restart_required") or _update_state.get("status") != "completed":
        return JSONResponse(
            {"ok": False, "code": "no_update", "error": "当前没有等待重启的更新"},
            status_code=409,
        )
    address = _server_cli_address()
    if address is None:
        return JSONResponse(
            {"ok": False, "code": "dev_mode", "error": "开发模式下由前端自动重载，请手动刷新页面"},
            status_code=409,
        )
    ok, detail = await asyncio.to_thread(_new_code_imports_ok)
    if not ok:
        _update_state["status"] = "failed"
        _update_state["restart_required"] = False
        _update_state["message"] = f"新代码没有通过启动自检，暂不重启：{detail}"
        return JSONResponse(
            {"ok": False, "code": "import_failed", "error": detail},
            status_code=409,
        )
    if not await asyncio.to_thread(_spawn_restart_helper, address[0], address[1]):
        _update_state["message"] = "重启助手没能启动，请稍后再试"
        return JSONResponse(
            {"ok": False, "code": "restart_failed", "error": "重启助手没能启动"},
            status_code=500,
        )
    to_version = _update_state.get("to_version") or _version.VERSION
    await asyncio.to_thread(_write_update_done_record, _update_done_payload(to_version))
    _update_state.update({
        "status": "restarting",
        "message": f"已更新到 {to_version}，正在重启服务",
        "restart_required": False,
        "restart_started_at": time.time(),
    })
    asyncio.create_task(_exit_for_restart())
    return {"ok": True, "restarting": True, "to_version": to_version}


@control_router.get("/api/update/pending")
async def get_update_pending():
    return _pending_update_payload()


@control_router.post("/api/update/restart")
async def restart_update_service():
    return await _restart_update_after_download()


public_update_router = APIRouter()


@public_update_router.get("/api/update/pending")
async def public_update_pending():
    return _pending_update_payload()


@public_update_router.post("/api/update/restart")
async def public_update_restart():
    return await _restart_update_after_download()


# ── 更新完成后自动重启服务 ─────────────────────────────────────────────────
#
# 「换完代码要手动重启」这一步也交给程序自己做：更新成功后，先让一个脱离父进程的
# 助手脚本等在旁边（tools/restart_server.py），确认新代码能 import 得起，再给自己
# 发 Ctrl+C 让 uvicorn 优雅退出；助手等到端口空出来就把服务重新拉起来。
# 实在退不掉就硬退（新服务已经在等端口了），不会把用户卡在「服务半死」的状态。
#
#: 助手脚本（重启流程全在它里面，见 tools/restart_server.py）
_RESTART_SCRIPT = os.path.join(_version.REPO_ROOT, "tools", "restart_server.py")
#: 重启过程的日志：助手自己的输出（只有它在写这个文件）
RESTART_LOG_PATH = paths.RESTART_LOG
#: 后端服务自己的输出（启动脚本把它重定向到这里，自动重启起来的新服务也写这里）
SERVER_LOG_PATH = paths.SERVER_LOG
#: 「公网访问」那条隧道自己的输出（`cloudflared tunnel run` 追加写这里，见 backend/cloudflared.py）
PUBLIC_LOG_PATH = paths.CLOUDFLARED_LOG


def _display_path(path: str) -> str:
    """给面板显示的项目内相对路径（统一成正斜杠，Windows 上也显示成 config/logs/server.log）。"""
    try:
        return os.path.relpath(path, paths.REPO_ROOT).replace("\\", "/")
    except ValueError:                    # 跨盘符时 relpath 会抛，那就原样给
        return str(path).replace("\\", "/")


#: 重启前用新代码做一次 import 自检的超时（秒）
_IMPORT_CHECK_TIMEOUT = 90.0
#: 留给面板轮询到「正在重启」的时间，之后才真的退出
_RESTART_EXIT_DELAY = 2.5
#: 优雅退出没成功时的兜底：再等这么久就硬退（新服务已经在等端口）
_RESTART_FORCE_EXIT_DELAY = 8.0


# ── 「更新完成」这件事要跨进程传下去 ──────────────────────────────────────
#
# 更新完弹的那个「更新完成」提示，是**重启后的新服务**弹的：旧进程退出前把这次更新
# 的范围和内容写成一个文件，新进程启动时读一次就删掉，然后走和报错一样的队列 ——
# 弹窗倒计时 2 分钟（PAUSE_AUTO_RESUME_SECONDS），时间到就收进右下角常驻，直到用户
# 自己点「×」才消失。
#: 更新完成记录（读完即删，所以只会弹一次）
UPDATE_DONE_PATH = paths.UPDATE_DONE_PATH


def _update_done_payload(to_version: str) -> dict:
    """这次更新的范围与内容（写进记录文件，重启后新服务照着它弹提示）。"""
    return {
        "from_version": _update_state.get("from_version") or _version.VERSION,
        "to_version": to_version,
        "at": time.time(),
        # 逐版本变更（检查更新时拿到的，最新在前）
        "versions": list(_update_state.get("versions") or []),
    }


def _write_update_done_record(payload: dict) -> bool:
    try:
        os.makedirs(os.path.dirname(UPDATE_DONE_PATH), exist_ok=True)
        with open(UPDATE_DONE_PATH, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
    except (OSError, TypeError, ValueError) as exc:
        # 记不下来只是「重启后少弹一个提示」，绝不该影响更新与重启本身
        print(log_text(f"[!] 写不下更新完成记录（重启后不会弹提示）: {exc}"), flush=True)
        return False
    return True


def _remove_update_done_record() -> None:
    try:
        os.remove(UPDATE_DONE_PATH)
    except OSError:
        pass


def _update_done_detail(payload: dict) -> str:
    """提示里的「更新内容」：跨了哪几个版本、每个版本改了什么。"""
    from_version = str(payload.get("from_version") or "")
    to_version = str(payload.get("to_version") or "")
    lines: list[str] = []
    if from_version and to_version:
        lines.append(f"更新范围：v{from_version} → v{to_version}")
    versions = _update_versions_text({"versions": payload.get("versions") or []})
    if versions:
        lines += ["", versions]
    if len(lines) <= 1:
        lines.append("这次更新没有单独的说明。")
    return "\n".join(lines).strip()


async def restore_update_done_notice_on_startup() -> None:
    """重启起来之后，把「更新完成」弹给用户看一次。

    记录是上一个进程留下的：**读到就删**，所以只弹一次，之后再怎么重启都不会重复弹；
    文件坏了也照样删掉，不能让一条坏记录卡住启动。提示的倒计时和右下角常驻都由现成的
    那套队列负责（``PAUSE_AUTO_RESUME_SECONDS``）。
    """
    if not os.path.exists(UPDATE_DONE_PATH):
        return
    try:
        with open(UPDATE_DONE_PATH, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        print(log_text(f"[!] 读不下更新完成记录（跳过这次提示）: {exc}"), flush=True)
        _remove_update_done_record()
        return
    _remove_update_done_record()
    if not isinstance(payload, dict):
        return
    to_version = str(payload.get("to_version") or _version.VERSION)
    await raise_job_error(
        JOB_UPDATE_DONE,
        f"当前版本 v{to_version}",
        _update_done_detail(payload),
    )
    print(
        log_text(f"[i] 已弹出「更新完成」提示"
        f"（v{payload.get('from_version') or '?'} → v{to_version}）"),
        flush=True,
    )


def _to_port(text, fallback: int) -> int:
    try:
        value = int(str(text).strip())
    except (TypeError, ValueError):
        return fallback
    return value if 0 < value < 65536 else fallback


def _server_cli_address() -> tuple[str, int] | None:
    """从自己的命令行里读出服务监听在哪儿（uvicorn 的 ``--host`` / ``--port``）。

    读不出来就用 127.0.0.1:8000 兜底（start.ps1 / start.sh 里的默认值）。命令行里
    带 ``--reload`` 时返回 None：那是开发模式，我们一换代码 uvicorn 自己就会重载，
    不需要也不该由我们来重启。
    """
    args = list(sys.argv[1:])
    if any(item == "--reload" or item.startswith("--reload=") for item in args):
        return None
    host, port = "127.0.0.1", 8000
    for index, item in enumerate(args):
        if item == "--host" and index + 1 < len(args):
            host = args[index + 1]
        elif item.startswith("--host="):
            host = item.split("=", 1)[1]
        elif item == "--port" and index + 1 < len(args):
            port = _to_port(args[index + 1], port)
        elif item.startswith("--port="):
            port = _to_port(item.split("=", 1)[1], port)
    return host or "127.0.0.1", port


def _new_code_imports_ok() -> tuple[bool, str]:
    """更新完之后，先用磁盘上的新代码试着 import 一次后端。

    连 import 都过不了就别重启：那种代码一启动就崩，重启等于把「现在还好好跑着的
    旧服务」换成「起不来的服务」。宁可停在旧版本上，让用户还能打开面板看日志。
    """
    try:
        proc = subprocess.run(
            [sys.executable, "-c", "import backend.main"],
            cwd=_version.REPO_ROOT, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=_IMPORT_CHECK_TIMEOUT,
            env=_utf8_subprocess_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if proc.returncode == 0:
        return True, ""
    lines = [line for line in (proc.stderr or proc.stdout or "").splitlines() if line.strip()]
    return False, " / ".join(lines[-6:])


def _detached_popen_flags() -> dict:
    """脱离父进程起子进程用的参数：这个后端马上就会退出，助手必须能自己活着。"""
    if os.name == "nt":
        # DETACHED_PROCESS：完全摆脱控制台；CREATE_NEW_PROCESS_GROUP：单独一个进程组
        return {"creationflags": 0x00000008 | 0x00000200}
    return {"start_new_session": True}


def _spawn_restart_helper(host: str, port: int, *, build_frontend: bool = False) -> bool:
    """启动「等旧服务退出 →（可选）重建前端 → 重新拉起服务」的助手脚本。成功返回 True。

    ``build_frontend=True`` 是面板「日志 → 重启服务」用的：服务停下来之后先跑一遍
    ``npm run build``，再把服务起回来（见 tools/restart_server.py）。
    """
    if not os.path.exists(_RESTART_SCRIPT):
        print(log_text(f"[!] 找不到自动重启脚本：{_RESTART_SCRIPT}"), flush=True)
        return False
    command = [
        sys.executable, "-u", _RESTART_SCRIPT,
        "--wait-pid", str(os.getpid()),
        "--host", str(host),
        "--port", str(port),
        "--log", SERVER_LOG_PATH,
    ]
    if build_frontend:
        command.append("--build-frontend")
    try:
        os.makedirs(os.path.dirname(RESTART_LOG_PATH), exist_ok=True)
        handle = open(RESTART_LOG_PATH, "ab", buffering=0)
    except OSError as exc:
        print(log_text(f"[!] 打不开重启日志 {RESTART_LOG_PATH}: {exc}"), flush=True)
        return False
    try:
        subprocess.Popen(
            command, cwd=_version.REPO_ROOT, stdin=subprocess.DEVNULL,
            stdout=handle, stderr=subprocess.STDOUT, close_fds=True,
            # 输出统一按 UTF-8：Windows 上重定向到文件时默认走 GBK，中文日志会乱码，
            # 助手打一个 GBK 里没有的字符还会直接抛 UnicodeEncodeError。
            env=_utf8_subprocess_env(),
            **_detached_popen_flags(),
        )
    except OSError as exc:
        print(log_text(f"[!] 启动自动重启脚本失败: {exc}"), flush=True)
        return False
    finally:
        handle.close()
    print(log_text(f"[i] 已启动自动重启助手（等本进程退出后重新拉起 {host}:{port}）"), flush=True)
    return True


def _request_process_exit() -> None:
    """让当前进程按「Ctrl+C」的方式退出（uvicorn 会自己收尾、把端口还回去）。

    自动重启和面板上的「停止程序」都用这一条：两边要做的事一模一样，区别只在
    退出之后有没有助手把服务重新拉起来。
    """
    try:
        signal.raise_signal(signal.SIGINT)
    except Exception as exc:                      # 平台少见，兜底走硬退
        print(log_text(f"[!] 通知进程退出失败（{exc}），稍后强制退出"), flush=True)


def _force_exit() -> None:
    """不走常规清理直接退出：新服务正等着这个端口。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(0)


async def _exit_for_restart() -> None:
    """把控制权交给助手：发 Ctrl+C 让 uvicorn 优雅退出，退不掉就硬退。"""
    await asyncio.sleep(_RESTART_EXIT_DELAY)
    print(log_text("[i] 正在自动重启服务（新进程起来后本进程退出）"), flush=True)
    _request_process_exit()
    await asyncio.sleep(_RESTART_FORCE_EXIT_DELAY)
    print(log_text("[!] 优雅退出超时，强制退出（新服务已经在等端口）"), flush=True)
    _force_exit()


async def _finish_update_after_success(to_version: str, restart: dict | None,
                                      *, notify: bool = False) -> None:
    """更新成功后的收尾：能自动重启就交棒给助手，然后本进程准备退出。

    ``notify`` 是「这次是定时自动更新」：每一步没能继续下去时都多推一条微信通知，
    并且把日志在哪儿说清楚 —— 无人值守时用户看不到面板，只能靠通知知道出了什么事。
    """
    if not restart:
        _update_state["status"] = "completed"
        _update_state["restart_required"] = True
        _update_state["message"] = f"新版本 {to_version} 已下载并替换代码，重启服务后生效"
        if notify:
            await _notify_new_version(
                f"抖音聊天导出 · 新版本 v{to_version} 已就绪",
                "\n".join([
                    f"**当前版本**：v{_update_state.get('from_version') or _version.VERSION}",
                    f"**新版本**：v{to_version}",
                    "",
                    "新版本已经下载并替换了代码，服务仍在运行旧版本。",
                    "打开管理面板或聊天查看器，在弹窗中确认后即可重启服务；聊天记录、设置等数据不受影响。",
                    "更新日志：config/logs/update.log。",
                ]),
            )
        return
    _update_state["message"] = f"代码已更新到 {to_version}，正在确认新代码能不能启动…"
    ok, detail = await asyncio.to_thread(_new_code_imports_ok)
    if not ok:
        _update_state["status"] = "failed"
        _update_state["restart_required"] = False
        _update_state["message"] = (
            f"已更新到 {to_version}，但新代码没通过启动自检，"
            f"为避免服务起不来暂不重启（现在跑的还是旧版本）：{detail}"
        )
        if notify:
            await _report_auto_update_problem(
                f"已更新到 {to_version}，但新代码没通过启动自检，没有自动重启", detail,
            )
        return
    if not await asyncio.to_thread(_spawn_restart_helper, restart["host"], restart["port"]):
        _remove_update_done_record()          # 没重启起来就别留提示，免得下次重启误会
        _update_state["status"] = "completed"
        _update_state["restart_required"] = True
        _update_state["message"] = f"已更新到 {to_version}，但自动重启没能开始，请稍后重试重启"
        if notify:
            await _report_auto_update_problem(
                f"已更新到 {to_version}，但自动重启没能开始",
                "请重新运行 start.ps1 / start.sh 让新版本生效。",
            )
        return
    # 交棒成功：把「更新完成」记在磁盘上，重启后的新服务会读到它并弹给用户看
    await asyncio.to_thread(_write_update_done_record, _update_done_payload(to_version))
    _update_state["status"] = "restarting"
    _update_state["message"] = f"已更新到 {to_version}，正在自动重启服务"
    _update_state["restart_required"] = False
    _update_state["restart_started_at"] = time.time()
    if notify:
        # 先通知再退出：通知要在线程里发 HTTP，退出任务一旦跑起来就可能把它带走
        await _notify_new_version(
            f"抖音聊天导出 · 已更新到 v{to_version}",
            "\n".join([
                f"**已更新到**：v{to_version}",
                "",
                "服务正在自动重启，重启完成后控制面板会自动弹出这次的更新内容。",
                "如果几分钟后面板还是打不开：看一眼 config/logs/restart.log 与 config/logs/server.log，"
                "或重新运行 start.ps1 / start.sh。",
            ]),
        )
    asyncio.create_task(_exit_for_restart())


class _UpdateRunRequest(BaseModel):
    # allow_dirty 是面板早先传的字段（「仍然更新」那个二次确认）。现在更新只有
    # 「下载代码包覆盖」一条路，没有「本地有改动」这回事了，留着只是不认这个字段会报错。
    allow_dirty: bool = False
    auto_restart: bool = True     # 更新完成后自动重启服务（默认开）


async def _run_update(from_version: str, to_version: str, *,
                      restart: dict | None = None, notify: bool = False) -> None:
    """跑 tools/update.py：下载代码包覆盖 → 装依赖 → 构建前端。

    ``restart`` 不为空时才自动重启；自动检查路径传 None，等用户确认后再重启。
    ``notify=True`` 表示这次是自动检查触发的更新：失败时额外推一条微信通知。
    """
    label = _job_label("update")
    os.makedirs(os.path.dirname(UPDATE_LOG_PATH), exist_ok=True)
    cmd = [sys.executable, "-u", os.path.join("tools", "update.py")]
    try:
        with open(UPDATE_LOG_PATH, "w", encoding="utf-8", newline="") as log_file:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=log_file,
                stderr=asyncio.subprocess.STDOUT,
                cwd=_version.REPO_ROOT,
                env=_utf8_subprocess_env(),
            )
            _update_state["process"] = proc
            await proc.wait()

        if proc.returncode == 0:
            await _finish_update_after_success(to_version, restart, notify=notify)
        else:
            _update_state["status"] = "failed"
            _update_state["restart_required"] = False
            _update_state["message"] = f"{label}失败 (exit code {proc.returncode})"
            if notify:
                await _report_auto_update_problem(
                    f"自动更新失败（{label}返回 {proc.returncode}）",
                    "更新日志的最后几行已经附在下面，可以据此判断是网络、依赖还是构建出的错。",
                )
    except Exception as exc:
        _update_state["status"] = "failed"
        _update_state["restart_required"] = False
        _update_state["message"] = f"{label}错误: {exc}"
        if notify:
            await _report_auto_update_problem(f"自动更新出错：{exc}")
    finally:
        _update_state["finished_at"] = time.time()
        _update_state["process"] = None


def _start_update_task(check: dict, *, want_restart: bool, notify: bool) -> dict:
    """把「开始更新」落成状态 + 后台任务。

    面板「立即更新」和自动检查发现新版本共用这一段；自动检查路径传
    want_restart=False，下载完成后再由用户在弹窗里确认是否重启。
    """
    to_version = check["remote_version"]
    from_version = _version.VERSION
    # 自动重启：默认开。开发模式（uvicorn --reload）下 uvicorn 自己会重载，跳过。
    restart: dict | None = None
    if want_restart:
        address = _server_cli_address()
        if address is None:
            print(log_text("[i] 检测到 --reload（开发模式），uvicorn 会自己重载，不自动重启"), flush=True)
        else:
            restart = {"host": address[0], "port": address[1]}
    _update_state.update({
        "status": "running",
        "message": f"正在更新 {from_version} → {to_version}",
        "started_at": time.time(),
        "finished_at": None,
        "from_version": from_version,
        "to_version": to_version,
        "requested_at": time.time(),
        "auto_restart": bool(restart),
        "auto_started": bool(notify),      # 面板据此说明「这次是自动开始的更新」
        "restart_required": False,
        "restart_started_at": None,
        # 逐版本变更（重启后弹「更新完成」提示时要用它显示「更新内容」）
        "versions": list(check.get("versions") or []),
    })
    asyncio.create_task(
        _run_update(from_version, to_version, restart=restart, notify=notify)
    )
    return {
        "status": "started",
        "from_version": from_version,
        "to_version": to_version,
        "auto_restart": bool(restart),
    }


@control_router.post("/api/update/run")
async def update_run(req: _UpdateRunRequest | None = None):
    if _update_state["status"] == "running":
        return JSONResponse({"error": "更新已在进行中"}, status_code=409)
    if _update_state.get("restart_required"):
        return JSONResponse({"error": "新版本已下载，请先重启服务"}, status_code=409)
    if _scrape_state["status"] == "running":
        return JSONResponse({"error": "有采集任务在运行，请先停止再更新"}, status_code=409)

    repository = await asyncio.to_thread(_remote_repository)
    if not _version.is_fork_repository(repository):
        return JSONResponse({
            "error": f"当前仓库地址（{repository}）不是本项目的更新源，请手动更新",
        }, status_code=400)

    try:
        check = await _collect_update(refresh=True)
    except Exception as exc:
        return _update_error_response(exc)

    if not check["update_available"]:
        return {"status": "up-to-date", "message": f"已是最新版本 {_version.VERSION}"}

    want_restart = bool(req.auto_restart) if req else True
    return _start_update_task(check, want_restart=want_restart, notify=False)


@control_router.get("/api/update/status")
async def update_status():
    return {
        "status": _update_state["status"],
        "message": _update_state["message"],
        "started_at": _update_state["started_at"],
        "finished_at": _update_state["finished_at"],
        "from_version": _update_state["from_version"],
        "to_version": _update_state["to_version"],
        # 恒为 False：更新只有「下载代码包覆盖」一条路，没有「本地有改动」这回事了。
        # 字段留着是因为面板页面还在读它，删掉会报 undefined。
        "allow_dirty": False,
        "auto_restart": bool(_update_state.get("auto_restart")),
        # 这次更新是不是定时自动开始的（面板据此把说明写成「自动更新」而不是「你点的」）
        "auto_started": bool(_update_state.get("auto_started")),
        # 代码已替换、等待用户确认重启
        "restart_required": bool(_update_state.get("restart_required")),
        "versions": list(_update_state.get("versions") or []),
        # 自动检查更新的状态跟着这个轮询一起刷新（固定每小时一次，只读）
        "auto_check": _update_auto_check_payload(),
    }


@control_router.get("/api/update/log")
async def update_log(lines: int = Query(80, ge=1, le=2000)):
    if not os.path.exists(UPDATE_LOG_PATH):
        return {"log": ""}
    try:
        all_lines = _read_utf8_or_gbk(UPDATE_LOG_PATH).splitlines(keepends=True)
        tail = all_lines[-lines:] if len(all_lines) > lines else all_lines
        return {"log": "".join(tail)}
    except Exception:
        return {"log": ""}


@control_router.post("/api/update/stop")
async def update_stop():
    proc = _update_state.get("process")
    if proc is not None and getattr(proc, "returncode", None) is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        # 等它真的退出再改状态：不然状态立刻变 idle，用户马上再点「立即更新」就能起第二个
        # 更新进程，两个一起改同一个工作区；旧任务的 finally 还会把新任务的 process 清掉。
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except (asyncio.TimeoutError, ProcessLookupError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        _update_state["status"] = "idle"
        _update_state["message"] = "更新已取消"
    return {"status": _update_state["status"]}


@control_router.post("/api/scrape")
async def start_scrape(req: ScrapeRequest):
    busy = _long_job_running() or {}
    if busy.get("key") == "scrape":
        return JSONResponse({"error": "Scrape already running"}, status_code=409)
    if busy:
        return _queue_notice(busy, "采集", JOB_SCRAPE)

    probe = await _probe_login_state()
    if not probe["has_cookies"]:
        return JSONResponse(
            {"error": "未检测到登录态，请先扫码登录或导入 Cookie"},
            status_code=400,
        )

    # Selected conversations (checkbox list) take precedence over free-text filter
    effective_filter = ",".join(req.conversations) if req.conversations else req.filter

    cmd = [sys.executable, "-u", "extract.py"]
    if req.refresh_fields:
        cmd.append("--refresh-fields")
    elif req.incremental:
        cmd.append("--incremental")
    if effective_filter:
        cmd.extend(["--filter", effective_filter])
    # 媒体图片默认下载；面板里关掉时显式告诉抓取端别下载。
    if _load_config().get("download_images") is False:
        cmd.append("--no-download-images")
    else:
        cmd.append("--download-images")
    # 合并转发卡片里的图片/表情：默认下载，面板里关掉时显式告诉抓取端跳过。
    if _load_config().get("download_forward_media") is False:
        cmd.append("--no-download-forward-media")

    _scrape_state["status"] = "running"
    _scrape_state["kind"] = "scrape"
    _scrape_state["started_at"] = time.time()
    _scrape_state["finished_at"] = None
    if req.refresh_fields:
        _scrape_state["message"] = "字段回填"
    else:
        _scrape_state["message"] = f"{'增量' if req.incremental else '全量'}采集"
    if req.conversations:
        _scrape_state["message"] += f" ({len(req.conversations)} 个会话)"
    elif req.filter:
        _scrape_state["message"] += f" (过滤: {req.filter})"

    # Persist selection so it's remembered next time
    if req.conversations is not None:
        cfg = _load_config()
        cfg["scraper_selected"] = list(req.conversations)
        _save_config(cfg)

    asyncio.create_task(_run_scrape(cmd))
    return {"status": "started", "message": _scrape_state["message"]}


@control_router.post("/api/voice-transcriptions/backfill")
async def start_voice_backfill(req: VoiceBackfillRequest | None = None):
    """Start a local-DB voice backfill without fetching chat history again."""
    busy = _long_job_running() or {}
    if busy.get("key") == "voice":
        return JSONResponse({"error": "Scrape already running"}, status_code=409)
    if busy:
        return _queue_notice(busy, "语音转写补充", JOB_VOICE)

    conversations = list((req.conversations if req else None) or [])
    cmd = [sys.executable, "-u", "extract.py", "--transcribe-voices"]
    if conversations:
        cmd.extend(["--filter", ",".join(conversations)])

    _scrape_state["status"] = "running"
    _scrape_state["kind"] = "voice_backfill"
    _scrape_state["started_at"] = time.time()
    _scrape_state["finished_at"] = None
    _scrape_state["message"] = "补充历史语音转写"
    if conversations:
        _scrape_state["message"] += f" ({len(conversations)} 个会话)"
    asyncio.create_task(
        _run_scrape(cmd, log_path=VOICE_LOG_PATH, job_kind="voice_backfill")
    )
    return {"status": "started", "message": _scrape_state["message"]}


async def _run_scrape(cmd, *, log_path=None, job_kind="scrape"):
    # Reset here (not in start_scrape) so BOTH the manual and cron paths clear a
    # prior manual-stop flag; otherwise a scheduled scrape after a manual Stop
    # would be mislabeled '已停止' and its failure notification suppressed.
    job = _scrape_job_kind(job_kind)
    log_path = log_path or LOG_PATH
    watch = _new_log_watch_state()
    voice_started = _media_log.start("语音转写补充") if job_kind == "voice_backfill" else None
    _scrape_state["stopped"] = False
    await _resume_job(job)          # in case a stale dialog left it frozen
    start_job_error_run(job)        # per-file failures merge per run
    watcher = None
    mirror = None
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "w", encoding="utf-8", newline="") as log_file:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=log_file,
                stderr=asyncio.subprocess.STDOUT,
                cwd=os.path.dirname(os.path.dirname(__file__)),
                env=_utf8_subprocess_env(),
            )
            _scrape_state["process"] = proc
            # Watch the log while the job runs: an error line pauses the job and
            # pops the panel dialog instead of letting it run past the problem.
            watcher = asyncio.create_task(
                _watch_scrape_log(log_path, job_kind, watch)
            )
            if job_kind == "voice_backfill":
                # 子进程把过程写进 voice_transcription.log；这里同时抄一份到
                # 「媒体与转写」，面板一处就能看全三件长活儿。
                mirror = asyncio.create_task(_mirror_voice_log(log_path))
            await proc.wait()

        if _scrape_state.get("stopped"):
            # User-initiated stop: SIGTERM makes returncode nonzero, but this is
            # not a failure — don't report failed or push a WeChat notification.
            _scrape_state["status"] = "idle"
            _scrape_state["message"] = "已停止"
        elif proc.returncode == 0:
            _scrape_state["status"] = "completed"
            _scrape_state["message"] = (
                "语音转写补充完成" if job_kind == "voice_backfill" else "采集完成"
            )
        else:
            _scrape_state["status"] = "failed"
            label = "语音转写补充" if job_kind == "voice_backfill" else "采集"
            _scrape_state["message"] = f"{label}失败 (exit code {proc.returncode})"
    except Exception as e:
        _scrape_state["status"] = "failed"
        label = "语音转写补充" if job_kind == "voice_backfill" else "采集"
        _scrape_state["message"] = f"{label}错误: {e}"
    finally:
        if watcher is not None:
            watcher.cancel()
            try:
                await watcher           # 等它退场，免得留下没跑完的任务
            except asyncio.CancelledError:
                pass
        if mirror is not None:
            mirror.cancel()
            try:
                await mirror
            except asyncio.CancelledError:
                pass
        # 进程退出前最后写下的几行，watcher 往往还没来得及读：收尾补扫一遍，
        # 这样「日志里的错误行」和「退出码」不会为同一件事弹两个框。
        try:
            await _report_new_scrape_errors(log_path, job_kind, watch)
        except asyncio.CancelledError:
            pass
        if job_kind == "voice_backfill":
            _media_log.finish(
                "语音转写补充", _scrape_state.get("message") or "", voice_started,
            )
        _scrape_state["finished_at"] = time.time()
        _scrape_state["process"] = None
        _scrape_state["paused"] = False
        _scrape_state["paused_at"] = None
        if _scrape_state["status"] == "failed" and not _scrape_state.get("stopped"):
            label = "语音转写补充" if job_kind == "voice_backfill" else "采集"
            if watch.get("fatal"):
                # 同一件事只弹一个框：错误行已经弹过了，退出码只是它的结果，补进
                # 那条错误的详情里就够了（面板状态照旧显示退出码）。
                if watch.get("last_error") is not None:
                    _append_error_detail(watch["last_error"], _scrape_state["message"])
            else:
                # Show the panel dialog (and keep a corner notice) for a dead job too:
                # nothing is left to pause, the dialog just reports and the countdown
                # closes it after the usual two minutes.
                await raise_job_error(
                    job,
                    _scrape_state["message"],
                    _scrape_log_tail(log_path) or _scrape_state["message"],
                )
            asyncio.create_task(_notify_on_failure(
                f"抖音聊天导出 · {label}失败",
                _build_failure_desp(_scrape_state["message"], log_path),
            ))


@control_router.get("/api/scrape/log")
async def scrape_log(lines: int = 50):
    if not os.path.exists(LOG_PATH):
        return {"log": ""}
    try:
        all_lines = _read_utf8_or_gbk(LOG_PATH).splitlines(keepends=True)
        tail = all_lines[-lines:] if len(all_lines) > lines else all_lines
        return {"log": "".join(tail)}
    except Exception:
        return {"log": ""}


@control_router.get("/api/voice-transcriptions/log")
async def voice_transcription_log(lines: int = 80):
    if not os.path.exists(VOICE_LOG_PATH):
        return {"log": ""}
    try:
        all_lines = _read_utf8_or_gbk(VOICE_LOG_PATH).splitlines(keepends=True)
        tail = all_lines[-lines:] if len(all_lines) > lines else all_lines
        return {"log": "".join(tail)}
    except Exception:
        return {"log": ""}


@control_router.get("/api/conversations/refresh/log")
async def discover_log(lines: int = 80):
    if not os.path.exists(DISCOVER_LOG_PATH):
        return {"log": ""}
    try:
        all_lines = _read_utf8_or_gbk(DISCOVER_LOG_PATH).splitlines(keepends=True)
        tail = all_lines[-lines:] if len(all_lines) > lines else all_lines
        return {"log": "".join(tail)}
    except Exception:
        return {"log": ""}


#: 「日志」页一次最多取多少行：这两份文件都会一直往下长，整份塞给页面又慢又卡
LOG_VIEW_MAX_LINES = 2000


#: cloudflared 写进日志的时间戳：``2026-10-06T10:19:13Z``（世界时，结尾那个 Z 就是标记）
_UTC_STAMP_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z")


def localize_utc_stamps(text: str) -> str:
    """把每行开头的世界时（``...Z``）换成本机时间 —— 面板「公网挂载」日志专用。

    那个文件是 cloudflared 写的，它一律用世界时（UTC），比北京时间早 8 小时；面板自己
    追加的行也照着它写，免得同一份文件里两种时间混着。但**面板上给人看**的时候要换算成
    本机时间，不然用户拿它跟自己的钟一对，会以为差了 8 小时是坏掉了。

    只动行首那一处、只认带 ``Z`` 的：换算不了的行（格式变了、根本不是时间戳）原样留着，
    别让一行怪数据把整页日志搞乱。
    """
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        match = _UTC_STAMP_RE.match(line)
        if not match:
            out.append(line)
            continue
        try:
            when = datetime(*[int(part) for part in match.groups()], tzinfo=timezone.utc)
            stamp = when.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, OverflowError, OSError):
            out.append(line)
            continue
        out.append(stamp + line[match.end():])
    return "".join(out)


async def _mirror_voice_log(source_path: str) -> None:
    """把语音转写子进程的日志抄一份进「媒体与转写」（面板一处看全三件事）。"""
    offset = 0
    while True:
        await asyncio.sleep(2.0)
        offset = _media_log.tail_into(source_path, offset, "语音转写")


def _log_file(name: str) -> str | None:
    """「日志」页上的名字 → 日志文件路径；不认识的名字返回 None。

    刻意在**调用时**读这几个常量（而不是启动时算好一个字典）：测试要把路径指到临时
    文件，写死的字典改不动。名字走白名单、不让面板把路径传上来 —— 面板可能被远程
    打开，绝不能让它读这台机器上的任意文件。
    """
    return {"server": SERVER_LOG_PATH, "restart": RESTART_LOG_PATH,
            "public": PUBLIC_LOG_PATH, "media": paths.MEDIA_LOG}.get(str(name))


@control_router.get("/api/logs/{name}")
async def logs_read(name: str, lines: int = 300):
    """「日志」页：一份日志文件的最后若干行。

    目前有三份，用名字选：

    * ``server``  —— 后端服务自己的输出（``config/logs/server.log``）。不管服务是怎么起来的
      （双击「启动服务（双击）.bat」在后台起、``start.ps1`` 起，还是自动更新后由
      tools/restart_server.py 重新拉起），输出都写在这一份里；
    * ``restart`` —— 重启过程本身的记录（``config/logs/restart.log``）：什么时候等旧服务
      退出、端口多久空出来、新服务起没起来，都写在这份里；
    * ``public``  —— 「公网访问」那条隧道的输出（``config/logs/cloudflared.log``）：首次
      挂载时的下载、等你授权、建隧道、连上边缘都记在这里，域名打不开时先看它。

    文件不存在是**正常情况**（还没触发过自动重启、或者日志被清理掉了），所以照样
    返回 200，只把 ``exists`` 标成 false：面板据此显示「还没有这份日志」，不必把
    一个正常的空状态当成错误处理。行数在这里统一夹到上限，免得别人手动请求一个
    很大的 ``lines`` 把服务拖住。
    """
    path = _log_file(name)
    if path is None:
        return JSONResponse({"error": f"未知的日志：{name}"}, status_code=404)
    wanted = max(1, min(lines, LOG_VIEW_MAX_LINES))
    payload = {
        "name": name,
        "log": "",
        "exists": False,
        "path": _display_path(path),
        "size": 0,
        "modified_at": None,
    }
    try:
        stat = os.stat(path)
    except OSError:
        return payload
    payload["exists"] = True
    payload["size"] = stat.st_size
    payload["modified_at"] = stat.st_mtime
    try:
        all_lines = _read_utf8_or_gbk(path).splitlines(keepends=True)
    except Exception as exc:                       # 读不了就当空文件，别把接口打挂
        print(log_text(f"[!] 读日志 {path} 失败：{exc}"), flush=True)
        return payload
    tail = all_lines[-wanted:] if len(all_lines) > wanted else all_lines
    text = "".join(tail)
    if name == "public":
        text = localize_utc_stamps(text)
    payload["log"] = text
    return payload


def _reveal_command(target: str | None, folder: str, *, platform: str = "") -> list[str]:
    """用系统的文件管理器打开「放日志的文件夹」要跑的命令。

    认出是哪份日志（``target``）而且它真的存在时，尽量连文件一起选中，让人一眼看到
    要看的是哪个文件。

    ``platform`` 是给测试用的：留空就按当前系统判断（windows / macos / linux）。
    """
    system = platform or ("windows" if os.name == "nt"
                          else "macos" if sys.platform == "darwin" else "linux")
    if system == "windows":
        # explorer 的 /select 要写成「/select,路径」这**一个**参数；它成功时也会返回
        # 退出码 1，所以调用处不看退出码。
        if target:
            return ["explorer", "/select," + os.path.normpath(target)]
        return ["explorer", os.path.normpath(folder)]
    if system == "macos":
        return ["open", "-R", target] if target else ["open", folder]
    return ["xdg-open", folder]


@control_router.post("/api/logs/open-folder")
async def logs_open_folder(name: str = ""):
    """在文件管理器里打开日志文件夹（认出是哪份日志就顺手选中它）。

    面板可能被远程打开，所以这里**只**打开放日志的 config/logs 目录、名字只认白名单：
    绝不接受调用方给的路径。命令发出去就算成功（发不出去才报错）—— Windows 上
    explorer 即使成功也返回退出码 1，看退出码会把好事当坏事。
    """
    folder = paths.LOG_DIR
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    path = _log_file(name)
    target = path if path and os.path.exists(path) else None
    command = _reveal_command(target, folder)
    try:
        subprocess.Popen(command, close_fds=True)
    except OSError as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc), "command": " ".join(command)},
            status_code=500,
        )
    print(log_text(f"[i] 已在文件管理器里打开日志目录（{' '.join(command)}）"), flush=True)
    return {"ok": True, "folder": _display_path(folder), "command": " ".join(command)}


# ── 面板「停止程序」──────────────────────────────────────────────────────
#
# 用「启动服务（双击）.bat」启动的后端是**没有窗口**的：以前要停它，只能去任务管理器
# 里找 python.exe。所以「日志」页上给一个按钮，点了就让服务自己退出、把 8000 端口
# 让出来（释放端口这件事只有进程自己退干净才算数，所以按钮的落点是「让本进程退出」）。
#
# 做法刻意和自动重启一样：**先把响应回完，过一会儿再给自己发 Ctrl+C**。要是在收到
# 请求的当下就退，面板那边只看到一个「请求失败」，根本不知道是自己点停的。
#
# 开发模式（uvicorn --reload）不接这个按钮：那个模式下真正跑服务的是 uvicorn 拉起来的
# 子进程，把它停掉父进程会立刻再拉起来一个，看起来就像「点了没用」——不如直接说清楚。

#: 回完面板的响应之后、真的退出之前留给面板的时间（秒）
_STOP_EXIT_DELAY = 1.0
#: 优雅退出没成功时的兜底（秒）：再等这么久就硬退（进程没了端口自然就释放了）
_STOP_FORCE_EXIT_DELAY = 8.0

#: 是否已经安排了退出：连点几下不能安排一堆退出任务
_server_stop_state = {"running": False}


async def _exit_for_stop() -> None:
    """面板点了「停止程序」：先按 Ctrl+C 优雅退出，退不掉再硬退。"""
    await asyncio.sleep(_STOP_EXIT_DELAY)
    print(log_text("[i] 面板点了「停止程序」，后端服务退出中（端口马上释放）"), flush=True)
    _request_process_exit()
    await asyncio.sleep(_STOP_FORCE_EXIT_DELAY)
    print(log_text("[!] 优雅退出超时，强制结束进程（端口随进程一起释放）"), flush=True)
    _force_exit()


@control_router.post("/api/server/stop")
async def stop_server():
    """面板「日志」页上的「停止程序」：关掉后端自己，把端口让出来。

    响应里带上端口，面板好写一句「8000 端口正在释放」；真正的退出安排在响应之后
    （见 ``_exit_for_stop``），所以调用方总能拿到一个正常的 200，而不是「请求失败」。

    开发模式返回 409 + ``code: dev_mode``：面板按这个 code 换成当前语言的说明，
    不让用户对着一个英文/中文的报错猜发生了什么。
    """
    address = _server_cli_address()
    if address is None:                     # 命令行里有 --reload：开发模式，停了也白停
        return JSONResponse(
            {
                "ok": False,
                "code": "dev_mode",
                "error": "开发模式（uvicorn --reload）下不能从面板停止服务，"
                         "请在运行它的窗口里按 Ctrl+C。",
            },
            status_code=409,
        )
    host, port = address
    if _server_stop_state.get("running"):   # 连点了：别再安排一个退出任务
        return {"ok": True, "already": True, "port": port}
    _server_stop_state["running"] = True
    print(log_text(f"[i] 面板点了「停止程序」：准备退出（{host}:{port} 即将释放）"), flush=True)
    asyncio.create_task(_exit_for_stop())
    return {"ok": True, "port": port}


# ── 面板「重启服务」──────────────────────────────────────────────────────
#
# 「停止程序」之后要自己再双击 bat 才能回来；改了前端还得手动 cd frontend && npm run
# build。这个按钮把三件事串成一条（用户点一下就等着页面自己刷新回来）：
#
#     后端退出（释放端口） → 重建前端（npm run build） → 重新拉起服务
#
# 顺序是**先停、再构建、最后启动**，由助手脚本（tools/restart_server.py
# --build-frontend）在那个已经没有服务的窗口期里执行：这样 frontend/dist 在被清空重写
# 时没有任何进程在读它，起回来的服务读到的就是新的那一份产物。
#
# 和「更新完成后自动重启」共用同一套机制：同一个助手脚本、同一条发 Ctrl+C 的优雅退出
# 路径、同一份 config/logs/restart.log。区别只是多传一个 --build-frontend（构建输出也写进
# 那份日志，所以面板「日志」页上能直接看到 npm 的报错）。
#
# 三处安全阀和更新那条路一致：
#   * 开发模式（uvicorn --reload）不接 —— 真正跑服务的是 uvicorn 的子进程，停了会被
#     立刻拉起来，看起来就像「点了没用」，不如直接说清楚（409 + code: dev_mode）；
#   * 先用磁盘上的代码做一次 import 自检（``_new_code_imports_ok``）：改坏了就别停
#     现在这个还好好的服务，把原因告诉用户，改完再点一次；
#   * 助手脚本起不来（脚本不在 / 进程创建被拒）就当场报错，绝不先退出再说。

#: 是否已经安排了这次重启：连点几下不能安排一堆
_server_restart_state = {"running": False, "started_at": None}


@control_router.post("/api/server/restart")
async def restart_server():
    """面板「日志」页上的「重启服务」：停后端 → 重建前端 → 再启动，页面自己刷新。

    真正的退出安排在响应之后（``_exit_for_restart``，同「停止程序」）：调用方总能拿到
    一个正常的 200，而不是一个「请求失败」——不然面板根本分不清是自己点的重启，还是
    服务崩了。

    响应里的 ``port`` 是服务实际监听的端口（从自己的命令行里读），面板用它写提示。
    """
    address = _server_cli_address()
    if address is None:                     # 命令行里有 --reload：开发模式，重启没意义
        return JSONResponse(
            {
                "ok": False,
                "code": "dev_mode",
                "error": "开发模式（uvicorn --reload）下不需要从面板重启服务："
                         "保存代码时 uvicorn 会自己重载，前端改动请手动跑一次 npm run build。",
            },
            status_code=409,
        )
    host, port = address
    if _server_restart_state.get("running"):    # 连点了：别再安排一次
        return {"ok": True, "already": True, "restart": True, "build": True, "port": port}

    # 改坏的代码不该把「现在还能用的服务」换成「起不来的服务」（同更新那条路）
    ok, detail = await asyncio.to_thread(_new_code_imports_ok)
    if not ok:
        return JSONResponse(
            {
                "ok": False,
                "code": "import_failed",
                # 只给技术细节：面板按 code 换成当前语言的那句话再拼上它
                "error": detail or "import backend.main 失败",
            },
            status_code=400,
        )

    if not await asyncio.to_thread(_spawn_restart_helper, host, port, build_frontend=True):
        return JSONResponse(
            {"ok": False, "error": "自动重启没能开始，请手动重启一次服务（start.ps1 / start.sh）"},
            status_code=500,
        )
    _server_restart_state.update({"running": True, "started_at": time.time()})
    print(log_text(f"[i] 面板点了「重启服务」：先停服务并重建前端，再把服务拉回 {host}:{port}"), flush=True)
    asyncio.create_task(_exit_for_restart())    # 响应发完再退出，面板拿得到正常 200
    return {"ok": True, "restart": True, "build": True, "port": port}


@control_router.post("/api/scrape/stop")
async def stop_scrape_and_dialog():
    """采集 section's 停止: kill the scraper AND close its dialog (if any)."""
    result = await stop_scrape()
    active = _job_error_state.get("active")
    if active and active.get("job") in (JOB_SCRAPE, JOB_VOICE):
        await resolve_job_error("stop")
        return {"status": "stopped"}
    return result


async def stop_scrape():
    """Terminate the scraping subprocess. Returns {status}."""
    proc = _scrape_state.get("process")
    if proc and proc.returncode is None:
        _scrape_state["stopped"] = True  # tell _run_scrape this was intentional
        # A frozen job cannot react to anything until it is thawed again.
        await _resume_job(_scrape_job_kind(_scrape_state.get("kind", "scrape")))
        proc.terminate()
        _scrape_state["status"] = "idle"
        _scrape_state["message"] = "已停止"
        return {"status": "stopped"}
    return {"status": "not_running"}


# ── Dialog + corner notice endpoints (shared by every job) ──

@control_router.post("/api/job-error/resume")
async def resume_job_error():
    """Dialog button 忽略并继续: close the dialog and let the job continue."""
    return await resolve_job_error("ignore")


@control_router.post("/api/job-error/stop")
async def stop_job_error():
    """Dialog button 停止: stop whichever job reported the error."""
    active = _job_error_state.get("active")
    if active is None:
        return {"status": "no_error"}
    job = active.get("job")
    result = await stop_job(job)
    await resolve_job_error("stop", job=job)
    return {"status": "stopped", "job": job, "job_status": result.get("status")}


@control_router.post("/api/job-error/alerts/dismiss")
async def dismiss_job_alert(req: JobAlertDismiss | None = None):
    """Close one corner error notice (no id = close them all)."""
    alerts = _job_error_state.setdefault("alerts", [])
    target = req.id if req is not None else None
    if target is None:
        alerts.clear()
    else:
        alerts[:] = [a for a in alerts if a.get("id") != target]
    return {"status": "ok", "remaining": len(alerts)}


@control_router.post("/api/custom-filter")
async def manage_custom_filter(req: CustomFilterAction):
    cfg = _load_config()
    filters = cfg.get("custom_filters", [])
    if req.action == "add" and req.value and req.value not in filters:
        filters.append(req.value)
    elif req.action == "remove" and req.value in filters:
        filters.remove(req.value)
    cfg["custom_filters"] = filters
    _save_config(cfg)
    return {"custom_filters": filters}


# ── Conversation discovery / selection ────────────────────────────

def _read_conv_list():
    if not os.path.exists(CONV_LIST_PATH):
        return {"discovered_at": 0, "items": []}
    try:
        with open(CONV_LIST_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"discovered_at": 0, "items": []}


_login_probe_lock = asyncio.Lock()

#: 登录态探测结果缓存多久（秒）。面板一打开就会问一次，点「开始采集」「刷新会话
#: 列表」前也各问一次；不缓存的话每次都要真起一个浏览器。
_LOGIN_PROBE_TTL = 60.0

#: 最近一次探测结果：(时间戳, 结果)。
_login_probe_cache: tuple[float, dict] | None = None


def _forget_login_probe() -> None:
    """忘掉登录态缓存（刚扫码成功 / 刚导入 Cookie 时调用）。"""
    global _login_probe_cache
    _login_probe_cache = None


def _cached_login_probe() -> dict | None:
    """缓存里的登录态；没有或过期了返回 None。"""
    if _login_probe_cache is None:
        return None
    stamp, payload = _login_probe_cache
    if time.time() - stamp >= _LOGIN_PROBE_TTL:
        return None
    return dict(payload)


def _remember_login_probe(payload: dict) -> dict:
    global _login_probe_cache
    _login_probe_cache = (time.time(), dict(payload))
    return dict(payload)


def _cookie_db_paths() -> list:
    """浏览器配置里可能存 Cookie 的库文件（新版 Chromium 在 Default/Network/ 下）。"""
    root = _USER_DATA_DIR
    found = []
    for name in ["Default"] + [f"Profile {i}" for i in range(1, 5)]:
        found.append(os.path.join(root, name, "Network", "Cookies"))
        found.append(os.path.join(root, name, "Cookies"))
    return found


def _probe_login_from_cookie_db() -> dict | None:
    """快路子：不开浏览器，直接只读打开 Chromium 的 Cookie 库看有没有 sessionid。

    正常情况下几毫秒就有答案，点一下按钮不用再等一个浏览器起来又关掉。读不到
    （库不存在 / 正被浏览器锁着 / 表结构对不上）返回 None，交给慢路子。
    """
    for path in _cookie_db_paths():
        if not os.path.isfile(path):
            continue
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
            try:
                rows = conn.execute(
                    "SELECT name, expires_utc FROM cookies "
                    "WHERE name = 'sessionid' AND host_key LIKE '%douyin.com'"
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        now = time.time()
        for _name, expires_utc in rows:
            # expires_utc 是 1601-01-01 起的微秒数；0 表示会话 Cookie（关浏览器就没）
            if not expires_utc or (expires_utc / 1_000_000 - 11644473600) > now:
                return {"status": "logged_in", "has_cookies": True}
        return {"status": "expired", "has_cookies": False}
    return None


async def _probe_login_via_browser() -> dict:
    """Single source of truth for whether the persistent profile is logged in.

    Always launches Chromium against `_USER_DATA_DIR` and reads cookies via
    Playwright. This intentionally goes through the same code path Chromium
    uses internally so we never disagree with what the actual scraper sees
    (whatever path the cookies DB lives at, WAL checkpoints, format
    migrations — all handled by Chromium itself).

    Returns one of:
        {"status": "logged_in",  "has_cookies": True}
        {"status": "expired",    "has_cookies": False}
        {"status": "no_profile", "has_cookies": False}
        {"status": "error",      "has_cookies": False, "message": "..."}

    Serialized via a module-level lock so the badge poll and the
    refresh/scrape preconditions can't race to launch two Chromium
    instances on the same profile (which would lock-conflict).
    """
    async with _login_probe_lock:
        has_profile = os.path.isdir(_USER_DATA_DIR) and os.listdir(_USER_DATA_DIR)
        if not has_profile:
            return {"status": "no_profile", "has_cookies": False}
        try:
            from playwright.async_api import async_playwright
            pw = await async_playwright().start()
            try:
                ctx = await pw.chromium.launch_persistent_context(
                    _USER_DATA_DIR, headless=True,
                    viewport={"width": 1400, "height": 900}, locale="zh-CN",
                    args=["--disable-blink-features=AutomationControlled"],
                )
                try:
                    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                    await page.goto("https://www.douyin.com/", wait_until="domcontentloaded")
                    await asyncio.sleep(2)
                    cookies = await ctx.cookies("https://www.douyin.com")
                    has_login = any(c["name"] == "sessionid" and c["value"] for c in cookies)
                    return {
                        "status": "logged_in" if has_login else "expired",
                        "has_cookies": has_login,
                    }
                finally:
                    await ctx.close()
            finally:
                await pw.stop()
        except Exception as e:
            return {"status": "error", "has_cookies": False, "message": str(e)}


async def _probe_login_state() -> dict:
    """登录态的统一入口：先走「读 Cookie 库」的快路子，读不到才真的开一次浏览器。

    以前这里每次都起一个 headless Chromium 打开抖音再读 Cookie：一次 2 秒到一分多
    钟。面板一打开就要问一次，点「开始采集」「刷新会话列表」前也各问一次，于是按
    钮看着就是「点了没反应，等两三秒才动」。现在正常路径是几十毫秒，结果再缓存一
    分钟；只有 Cookie 库读不出来（被浏览器锁着 / 结构不认识）才退回慢路子。
    """
    cached = _cached_login_probe()
    if cached is not None:
        return cached
    fast = await asyncio.to_thread(_probe_login_from_cookie_db)
    if fast is not None:
        return _remember_login_probe(fast)
    payload = await _probe_login_via_browser()
    # error 多半是一时打不开浏览器：不缓存，免得修好了还要等一分钟
    if payload.get("status") != "error":
        return _remember_login_probe(payload)
    return payload


@control_router.post("/api/conversations/refresh")
async def refresh_conversations():
    """Run a lightweight scrape that only enumerates the conversation list."""
    busy = _long_job_running() or {}
    if busy.get("key") == "refresh":
        return JSONResponse({"error": "Refresh already running"}, status_code=409)
    if busy:
        return _queue_notice(busy, "刷新会话列表", JOB_REFRESH)

    # Pre-check: don't spawn the 3-minute browser wait if we already know
    # there's no usable session. Uses the same Playwright probe as the
    # login badge so the two never disagree.
    probe = await _probe_login_state()
    if not probe["has_cookies"]:
        # 登录失效是「刷新」最常出的故障，光在按钮下面写一行小字容易被忽略：
        # 和采集出错一样弹一个窗说清楚（这时没有进程可暂停，倒计时结束自己收进右下角）。
        message = "未检测到登录态，请先扫码登录或导入 Cookie"
        await raise_job_error(JOB_REFRESH, message, message)
        return JSONResponse({"error": message}, status_code=400)

    _discover_state["status"] = "running"
    _discover_state["message"] = "正在加载会话列表..."
    _discover_state["started_at"] = time.time()
    _discover_state["finished_at"] = None
    _discover_state["paused"] = False
    _discover_state["paused_at"] = None
    _discover_state["stopped"] = False

    cmd = [sys.executable, "-u", "extract.py", "--list-conversations"]
    asyncio.create_task(_run_discover(cmd))
    return {"status": "started"}


async def _run_discover(cmd):
    """跑一次「刷新会话列表」，并像采集一样盯着日志和退出码报错。

    刷新时出的故障（登录失效、页面结构变了、进程直接挂掉）和采集共用同一套弹窗：
    出错先冻结子进程、弹一个带倒计时的窗；点「忽略并继续」或等倒计时结束就接着跑，
    点「停止刷新」就把这次刷新停掉；关掉的错误留在右下角，直到用户自己关。
    """
    proc = None
    watcher = None
    job = JOB_REFRESH
    watch = _new_log_watch_state()
    await _resume_job(job)          # 上一次的弹窗可能还把它冻着
    start_job_error_run(job)
    try:
        os.makedirs(os.path.dirname(DISCOVER_LOG_PATH), exist_ok=True)
        with open(DISCOVER_LOG_PATH, "w", encoding="utf-8", newline="") as log_file:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=log_file,
                stderr=asyncio.subprocess.STDOUT,
                cwd=os.path.dirname(os.path.dirname(__file__)),
                env=_utf8_subprocess_env(),
            )
            _discover_state["process"] = proc
            watcher = asyncio.create_task(
                _watch_scrape_log(DISCOVER_LOG_PATH, "refresh", watch)
            )
            await proc.wait()

        if _discover_state.get("stopped"):
            # 用户自己点的「停止刷新」：进程是被杀掉的，退出码不为 0，但这不是故障
            _discover_state["status"] = "idle"
            _discover_state["message"] = "已停止"
        elif proc.returncode == 0:
            data = _read_conv_list()
            count = len(data.get("items", []))
            _discover_state["status"] = "completed"
            _discover_state["message"] = f"发现 {count} 个会话"
        elif proc.returncode == 2:
            _discover_state["status"] = "failed"
            _discover_state["message"] = "未检测到登录态，请先扫码或导入 Cookie"
        else:
            _discover_state["status"] = "failed"
            _discover_state["message"] = f"刷新失败 (exit {proc.returncode})"
    except Exception as e:
        _discover_state["status"] = "failed"
        _discover_state["message"] = f"刷新错误: {e}"
        # Best-effort: kill any lingering subprocess so it doesn't pin the state
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
    finally:
        if watcher is not None:
            watcher.cancel()
            try:
                await watcher           # 等它退场，免得留下没跑完的任务
            except asyncio.CancelledError:
                pass
        # 和采集一样：退出前最后几行补扫一遍，同一件事不弹两个框。
        try:
            await _report_new_scrape_errors(DISCOVER_LOG_PATH, "refresh", watch)
        except asyncio.CancelledError:
            pass
        _discover_state["finished_at"] = time.time()
        _discover_state["process"] = None
        _discover_state["paused"] = False
        _discover_state["paused_at"] = None
        # Defensive: ensure status is never left at "running" when this coroutine exits
        if _discover_state["status"] == "running":
            _discover_state["status"] = "failed"
            _discover_state["message"] = _discover_state["message"] or "刷新中断"
        if _discover_state["status"] == "failed" and not _discover_state.get("stopped"):
            if watch.get("fatal"):
                # 日志里的错误行已经弹过框了：退出码/友好提示补进它的详情即可
                if watch.get("last_error") is not None:
                    _append_error_detail(watch["last_error"], _discover_state["message"])
            else:
                # 任务已经结束，没有东西可以暂停：弹窗只把原因说清楚，倒计时结束就收进右下角
                await raise_job_error(
                    job,
                    _discover_state["message"],
                    _scrape_log_tail(DISCOVER_LOG_PATH) or _discover_state["message"],
                )


@control_router.get("/api/conversations/refresh/status")
async def refresh_status():
    data = _read_conv_list()
    return {
        "status": _discover_state["status"],
        "message": _discover_state["message"],
        "started_at": _discover_state["started_at"],
        "finished_at": _discover_state["finished_at"],
        # 出错弹窗把刷新冻住了（和采集一样），页面据此把状态显示成「已暂停」
        "paused": bool(_discover_state.get("paused")),
        "discovered_at": data.get("discovered_at", 0),
        "items": data.get("items", []),
    }


@control_router.post("/api/conversations/refresh/stop")
async def refresh_stop():
    """页面上的「取消」按钮：停掉这次刷新，顺手关掉它自己的报错弹窗。

    和采集那一节的「停止」一样：既然是用户主动停的，就不该再留一个错误窗挂在屏幕上。
    """
    result = await _stop_discover()
    active = _job_error_state.get("active")
    if active and active.get("job") == JOB_REFRESH:
        await resolve_job_error("stop", job=JOB_REFRESH)
        return {"status": "stopped"}
    return result


async def _stop_discover() -> dict:
    """Terminate the refresh subprocess. Returns {status}.

    弹窗上的「停止刷新」走的也是这里，所以要先解冻再杀：被冻住的进程收不到任何信号。
    """
    proc = _discover_state.get("process")
    if proc and proc.returncode is None:
        _discover_state["stopped"] = True   # 告诉 _run_discover 这是有意停的，不是失败
        await _resume_job(JOB_REFRESH)
        proc.terminate()
        _discover_state["status"] = "idle"
        _discover_state["message"] = "已停止"
        return {"status": "stopped"}
    # No live process — if state is still "running", force-reset (was stuck)
    if _discover_state["status"] == "running":
        _discover_state["status"] = "idle"
        _discover_state["message"] = "已重置"
        _discover_state["finished_at"] = time.time()
        return {"status": "reset"}
    return {"status": "not_running"}


@control_router.get("/api/conversations/selected")
async def get_selected():
    cfg = _load_config()
    return {
        "scraper": cfg.get("scraper_selected", []),
        "export": cfg.get("export_selected", []),
        "schedule": cfg.get("schedule_selected", []),
    }


@control_router.post("/api/conversations/selected")
async def set_selected(req: SelectedUpdate):
    if req.section not in ("scraper", "export", "schedule"):
        return JSONResponse({"error": "invalid section"}, status_code=400)
    cfg = _load_config()
    cfg[f"{req.section}_selected"] = list(req.conversations)
    _save_config(cfg)
    return {"status": "ok", "selected": cfg[f"{req.section}_selected"]}


@control_router.post("/api/schedule")
async def set_schedule(req: ScheduleRequest):
    # 面板是勾选着用的，先把勾选换算成 cron；换算不了就当面说清楚哪一项没选，
    # 别默默存个空的、让用户以为已经生效了。
    cron = req.cron
    if req.rule is not None:
        problem = _simple_rule_problem(req.rule)
        if problem:
            return JSONResponse({"error": problem}, status_code=400)
        cron = _simple_rule_to_cron(req.rule)

    # 先校验、再动正在跑的任务：写错了的一个请求不该把好好的定时任务停掉
    parsed = None
    if req.enabled:
        if not cron:
            return JSONResponse(
                {"error": "请先勾选重复方式和执行时间，或用「高级」里的 cron 表达式"},
                status_code=400,
            )
        parsed = _parse_cron(cron)
        if not parsed:
            return JSONResponse({"error": "无效的 cron 表达式（分 时 日 月 周）"}, status_code=400)

    # Cancel existing scheduled task
    if _scheduler_state["task"] and not _scheduler_state["task"].done():
        _scheduler_state["task"].cancel()
        _scheduler_state["task"] = None

    _scheduler_state["enabled"] = req.enabled
    _scheduler_state["schedule"] = cron if req.enabled else ""
    _scheduler_state["next_run"] = None

    # Always persist the schedule selection so the cron loop + UI stay in sync
    cfg = _load_config()
    if req.conversations is not None:
        cfg["schedule_selected"] = list(req.conversations)

    if req.enabled and parsed:
        next_run = _next_cron_run(parsed)
        _scheduler_state["next_run"] = next_run
        _scheduler_state["task"] = asyncio.create_task(
            _cron_loop(parsed, req.incremental)
        )
        cfg["schedule"] = cron
        _save_config(cfg)
        return {"status": "enabled", "cron": cron, "next_run": next_run}

    cfg["schedule"] = ""
    _save_config(cfg)
    return {"status": "disabled"}


# Cron parsing (_parse_cron / _next_cron_run) lives in backend/panel/scheduler.py.


async def _cron_loop(parsed: list, incremental: bool):
    """Run scrape on cron schedule."""
    try:
        while True:
            next_run = _next_cron_run(parsed)
            _scheduler_state["next_run"] = next_run
            wait_secs = next_run - time.time()
            if wait_secs > 0:
                await asyncio.sleep(wait_secs)
            busy = _long_job_running()
            if busy is not None:
                # 有别长任务在跑：这一轮跳过（不抢它的登录态和连接），下一轮再来。
                print(log_text(f"[scheduler] 这次定时采集跳过：{busy['label']}正在运行"), flush=True)
                _media_log.write(f"定时采集跳过一次：{busy['label']}正在运行", tag="定时")
            elif _scrape_state["status"] != "running":
                cmd = [sys.executable, "-u", "extract.py"]
                if incremental:
                    cmd.append("--incremental")
                cfg = _load_config()
                if cfg.get("download_images") is False:
                    cmd.append("--no-download-images")
                else:
                    cmd.append("--download-images")
                if cfg.get("download_forward_media") is False:
                    cmd.append("--no-download-forward-media")
                # Preferred: schedule_selected (checkbox picks).
                # Fallback: custom_filters (legacy).
                # Fallback: all DB conversations (scrape everything we know).
                filters = cfg.get("schedule_selected") or cfg.get("custom_filters") or []
                if not filters:
                    from backend.database import get_db
                    conn = get_db()
                    try:
                        convs = conn.execute("SELECT name FROM conversations WHERE name IS NOT NULL AND name != ''").fetchall()
                    finally:
                        conn.close()
                    filters = [c[0] for c in convs]
                if filters:
                    cmd.extend(["--filter", ",".join(filters)])
                _scrape_state["status"] = "running"
                _scrape_state["kind"] = "scrape"
                _scrape_state["started_at"] = time.time()
                _scrape_state["finished_at"] = None
                filter_desc = f" (过滤: {','.join(filters[:5])}{'...' if len(filters) > 5 else ''})" if filters else " (全部会话)"
                _scrape_state["message"] = f"定时{'增量' if incremental else '全量'}采集{filter_desc}"
                await _run_scrape(cmd)
            # Wait at least 61 seconds to avoid re-trigger in same minute
            await asyncio.sleep(61)
    except asyncio.CancelledError:
        pass
    except Exception as exc:                      # noqa: BLE001
        # 任何别的异常（库被锁、采集子进程抛错…）都会让这个循环永久停掉，而面板上的开关
        # 还显示「已启用」、下次运行时间还是旧值 —— 用户完全不知道它已经死了。这里记一行
        # 日志并把状态改成「出错」，让面板能把真实情况显示出来。
        print(log_text(f"[!] 定时采集出错，已停止：{exc}"), flush=True)
        _scheduler_state["enabled"] = False
        _scheduler_state["message"] = f"定时采集出错已停止：{exc}"


@control_router.get("/api/export/html/daily")
async def html_export_daily(conv_id: str):
    """HTML 导出弹窗的日历数据：按天统计消息量（走面板鉴权，不用另配 token）。"""
    conn = database.connect()
    try:
        rows = conn.execute(
            "SELECT date(timestamp + 8 * 3600, 'unixepoch') AS date, COUNT(*) AS count "
            "FROM messages WHERE conv_id = ? AND timestamp > 0 "
            "GROUP BY date ORDER BY date ASC",
            (conv_id,),
        ).fetchall()
        return {"items": [{"date": r["date"], "count": r["count"]} for r in rows]}
    finally:
        conn.close()

@control_router.get("/api/export/html/conversations")
async def html_export_conversations():
    """HTML 导出弹窗用的会话清单：直接读数据库，不依赖「刷新会话列表」。"""
    conn = database.connect()
    try:
        rows = conn.execute(
            "SELECT conv_id, name FROM conversations ORDER BY last_message_time DESC"
        ).fetchall()
        return {"items": [{"conv_id": r["conv_id"], "name": r["name"] or r["conv_id"]} for r in rows]}
    finally:
        conn.close()

@control_router.get("/api/export/txt/daily")
async def txt_export_daily(names: list[str] = Query(default=[])):
    """TXT 导出弹窗的日历数据：所选会话合起来按天统计消息量。"""
    wanted = [str(name).strip() for name in (names or []) if str(name).strip()]
    if not wanted:
        return {"items": []}
    conn = database.connect()
    try:
        marks = ",".join("?" for _ in wanted)
        rows = conn.execute(
            "SELECT date(m.timestamp + 8 * 3600, 'unixepoch') AS date, COUNT(*) AS count "
            "FROM messages m JOIN conversations c ON c.conv_id = m.conv_id "
            f"WHERE c.name IN ({marks}) AND m.timestamp > 0 "
            "GROUP BY date ORDER BY date ASC",
            wanted,
        ).fetchall()
        return {"items": [{"date": r["date"], "count": r["count"]} for r in rows]}
    finally:
        conn.close()


@control_router.post("/api/export/txt/estimate")
async def estimate_txt_export(req: TxtRangeRequest):
    """预估纯文本导出的消息条数与文本大小（不真正生成文件）。"""
    if req.start_ts and req.end_ts and req.start_ts >= req.end_ts:
        return JSONResponse({"error": "日期区间无效：开始要早于结束"}, status_code=400)
    wanted = [str(name).strip() for name in (req.names or []) if str(name).strip()]
    if not wanted:
        return JSONResponse({"error": "请先选择会话"}, status_code=400)
    conn = database.connect()
    try:
        marks = ",".join("?" for _ in wanted)
        sql = (
            "SELECT COUNT(*) AS messages, COALESCE(SUM(LENGTH(m.content)), 0) AS text_chars "
            "FROM messages m JOIN conversations c ON c.conv_id = m.conv_id "
            f"WHERE c.name IN ({marks})"
        )
        params: list = list(wanted)
        if req.start_ts:
            sql += " AND m.timestamp >= ?"
            params.append(req.start_ts)
        if req.end_ts:
            sql += " AND m.timestamp < ?"
            params.append(req.end_ts)
        row = conn.execute(sql, params).fetchone()
        messages = row["messages"] or 0
        # 中文在 UTF-8 里约 3 字节/字；每行还有「[昵称]」和换行之类的开销，按 40 字节估。
        estimated = (row["text_chars"] or 0) * 3 + messages * 40
        return {
            "messages": messages,
            "estimated_bytes": estimated,
        }
    finally:
        conn.close()


@control_router.post("/api/export/html/estimate")
async def estimate_html_export(req: HtmlExportRequest):
    """预估单文件 HTML 导出的消息数与文件大小（不真正生成文件）。

    大小按「文字字节数 + 内嵌图片实际大小 x 1.37（base64 膨胀）」粗算；
    图片只算本机已有、且不超过内嵌上限的；每条消息另计约 120 字节的
    HTML 结构开销（时间、气泡、头像等标记）。
    """
    name = (req.conversation or "").strip()
    if not name:
        return JSONResponse({"error": "请先选择会话"}, status_code=400)

    from pathlib import Path

    from extractor.html_exporter import _MAX_EMBED_BYTES

    conn = database.connect()
    try:
        row = conn.execute(
            "SELECT conv_id FROM conversations WHERE name = ?", (name,)
        ).fetchone()
        if not row:
            return JSONResponse({"error": "未找到会话"}, status_code=404)
        conv_id = row["conv_id"]
        sql = ("SELECT content, media_local_path FROM messages WHERE conv_id = ?")
        params: list = [conv_id]
        if req.start_ts:
            sql += " AND timestamp >= ?"
            params.append(req.start_ts)
        if req.end_ts:
            sql += " AND timestamp < ?"
            params.append(req.end_ts)
        messages = conn.execute(sql, params).fetchall()
        text_bytes = 0
        media_bytes = 0
        media_count = 0
        for msg in messages:
            content = msg["content"] or ""
            if content and not content.startswith("{"):
                text_bytes += len(content.encode("utf-8")) + 120
            local = msg["media_local_path"]
            if local:
                candidate = Path(paths.DATA_DIR) / "media" / local
                try:
                    if candidate.is_file() and candidate.stat().st_size <= _MAX_EMBED_BYTES:
                        media_bytes += candidate.stat().st_size
                        media_count += 1
                except OSError:
                    pass
        estimated = int(text_bytes + media_bytes * 1.37)
        return {
            "messages": len(messages),
            "media_count": media_count,
            "estimated_bytes": estimated,
        }
    finally:
        conn.close()


@control_router.post("/api/export/html")
async def export_html(req: HtmlExportRequest):
    """单文件 HTML 导出：一个会话（或全部会话各一个文件打包 zip）。"""
    if _html_export_state["status"] == "running" or _export_state["status"] == "running":
        return JSONResponse({"error": "Export already running"}, status_code=409)
    if not req.all:
        name = (req.conversation or "").strip()
        if not name:
            return JSONResponse({"error": "请先选择会话"}, status_code=400)
    if req.start_ts is not None and req.end_ts is not None and req.start_ts >= req.end_ts:
        return JSONResponse({"error": "日期区间无效：开始要早于结束"}, status_code=400)

    _html_export_state["status"] = "running"
    _html_export_state["file_path"] = None
    _html_export_state["message"] = "正在导出 HTML..."

    def _run():
        from extractor.html_exporter import SingleFileHtmlExporter

        try:
            if req.all:
                _run_html_all()
            else:
                name = (req.conversation or "").strip()
                exporter = SingleFileHtmlExporter(
                    conv_name=name, start_ts=req.start_ts, end_ts=req.end_ts,
                )
                output_path = exporter.export()
                if not output_path or not os.path.exists(output_path):
                    raise RuntimeError(f"未找到会话: {name}")
                _html_export_state["file_path"] = os.path.basename(output_path)
                size_mb = os.path.getsize(output_path) / (1024 * 1024)
                _html_export_state["message"] = f"HTML 导出完成 ({size_mb:.1f} MB)"
            _html_export_state["status"] = "completed"
        except Exception as e:
            _html_export_state["status"] = "failed"
            _html_export_state["message"] = f"导出失败: {e}"

    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _run)
    return {
        "status": _html_export_state["status"],
        "message": _html_export_state["message"],
        "file_path": _html_export_state["file_path"],
    }


def _run_html_all() -> None:
    """全部会话各导一个 HTML，打包成 zip（复用普通导出的打包逻辑）。"""
    import zipfile

    from extractor.exporter import build_export_filename
    from extractor.html_exporter import SingleFileHtmlExporter

    conn = database.connect()
    try:
        rows = conn.execute(
            "SELECT name FROM conversations ORDER BY last_message_time DESC"
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        raise RuntimeError("数据库里还没有会话")

    tmp_dir = os.path.join(paths.DATA_DIR, "export_tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    for fn in os.listdir(tmp_dir):
        try:
            os.remove(os.path.join(tmp_dir, fn))
        except Exception:
            pass

    produced = []
    exported_at = int(time.time())
    for row in rows:
        name = row["name"] or ""
        try:
            path = SingleFileHtmlExporter(conv_name=name or None).export(
                os.path.join(tmp_dir, build_export_filename(name, "html", exported_at))
            )
            if path and os.path.exists(path):
                produced.append(path)
        except Exception as e:
            print(log_text(f"[-] HTML 导出 {name} 失败: {e}"))

    if not produced:
        raise RuntimeError("没有成功导出的会话")

    # 文件名带时间戳：两种导出以前都写 data/export.zip，谁后完成谁就把它覆盖掉。
    zip_name = f"html_export_{exported_at}.zip"
    zip_path = os.path.join(paths.DATA_DIR, zip_name)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in produced:
            zf.write(path, arcname=os.path.basename(path))

    _html_export_state["file_path"] = zip_name
    size_mb = os.path.getsize(zip_path) / (1024 * 1024)
    _html_export_state["message"] = f"HTML 导出完成 ({len(produced)} 个会话, {size_mb:.1f} MB)"


@control_router.post("/api/export")
async def start_export(req: ExportRequest):
    if _export_state["status"] == "running":
        return JSONResponse({"error": "Export already running"}, status_code=409)

    # 勾选是精确的昵称列表。空串不算"选了一个会话"，否则会去库里找一个名字为空的会话。
    convs = [str(name).strip() for name in (req.conversations or []) if str(name).strip()]

    if req.format != "database" and not convs and not (req.filter or "").strip():
        # 以前这里把「一个都没勾」当成「没指定」→ 顺手导出了最近活跃的那一个会话：
        # 用户看着是"什么都没勾却导出了一大堆"（实测挑中过一个 2.8 万条消息、509 MB 的
        # 会话）。现在直接拒绝并说明白，别替他做主。整库导出不受勾选影响。
        return JSONResponse(
            {"error": "请先勾选要导出的会话；只想要全部聊天记录就选「整个数据库」格式"},
            status_code=400,
        )

    if req.start_ts and req.end_ts and req.start_ts >= req.end_ts:
        return JSONResponse({"error": "日期区间无效：开始要早于结束"}, status_code=400)

    _export_state["status"] = "running"
    _export_state["file_path"] = None
    _export_state["message"] = "正在导出..."

    # 昵称写法只有 txt 用得上；认不出来的值按「不代替」处理（见 normalize_name_style）
    from extractor.exporter import normalize_name_style
    name_style = normalize_name_style(req.name_style)

    # Persist selection
    if req.conversations is not None:
        cfg = _load_config()
        cfg["export_selected"] = list(convs)
        _save_config(cfg)

    loop = asyncio.get_event_loop()
    await loop.run_in_executor(
        None, _do_export, req.format, req.filter, convs or None, name_style,
        req.start_ts, req.end_ts,
    )
    return {
        "status": _export_state["status"],
        "message": _export_state["message"],
        "file_path": _export_state["file_path"],
    }


@control_router.post("/api/database/import")
async def import_database(request: Request):
    """Validate and atomically replace the local SQLite database."""
    conflict = _database_job_conflict()
    if conflict:
        return JSONResponse({"error": conflict}, status_code=409)

    content_length = request.headers.get("content-length")
    try:
        if content_length and int(content_length) > _DATABASE_IMPORT_MAX_BYTES:
            return JSONResponse({"error": "导入文件过大"}, status_code=413)
    except ValueError:
        pass

    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    allowed_types = {"", "application/octet-stream", "application/x-sqlite3", "application/vnd.sqlite3"}
    if content_type not in allowed_types:
        return JSONResponse({"error": "请上传 SQLite 数据库文件"}, status_code=415)

    os.makedirs(paths.DATA_DIR, exist_ok=True)
    fd, staged_path = tempfile.mkstemp(
        prefix=".chat_database_import_", suffix=".db", dir=paths.DATA_DIR
    )
    size = 0
    try:
        with os.fdopen(fd, "wb") as staged:
            async for chunk in request.stream():
                if not chunk:
                    continue
                size += len(chunk)
                if size > _DATABASE_IMPORT_MAX_BYTES:
                    return JSONResponse({"error": "导入文件过大"}, status_code=413)
                staged.write(chunk)

        if size == 0:
            return JSONResponse({"error": "导入文件为空"}, status_code=400)

        try:
            _validate_database_file(staged_path)
        except (OSError, sqlite3.Error, ValueError) as exc:
            return JSONResponse({"error": f"数据库校验失败: {exc}"}, status_code=400)

        try:
            backup_name = _install_database(staged_path)
        except (OSError, sqlite3.Error, ValueError) as exc:
            return JSONResponse({"error": f"数据库替换失败: {exc}"}, status_code=500)

        message = "数据库导入完成，已覆盖当前数据库"
        if backup_name:
            message += f"；旧数据库已备份为 {backup_name}"
        return {"status": "ok", "message": message, "backup_file": backup_name}
    finally:
        try:
            os.remove(staged_path)
        except FileNotFoundError:
            pass


def _database_job_conflict() -> str | None:
    """Return a user-facing reason why replacing the DB is unsafe now."""
    if _scrape_state["status"] == "running":
        return "采集任务正在运行，请完成后再导入数据库"
    if _backfill_state["status"] == "running":
        return "历史图片下载正在运行，请完成后再导入数据库"
    if _video_backfill_state["status"] == "running":
        return "历史视频下载正在运行，请完成后再导入数据库"
    if _export_state["status"] == "running" or _html_export_state["status"] == "running":
        return "导出任务正在运行，请完成后再导入数据库"
    # 下面这几个以前没算进来，于是「刷新会话列表」「定时采集」「更新」在跑的时候照样能
    # 导入：整份库文件被换掉的同时还有进程在写它，两边都可能写坏。
    if _discover_state.get("status") == "running":
        return "正在刷新会话列表，请完成后再导入数据库"
    if _scrape_state.get("kind") == JOB_VOICE and _scrape_state["status"] == "running":
        return "语音转写补充正在运行，请完成后再导入数据库"
    if _update_state.get("status") in ("running", "restarting"):
        return "正在更新程序，请完成后再导入数据库"
    return None


def _database_snapshot(output_path: str) -> None:
    """Create a consistent standalone SQLite snapshot, including WAL data."""
    temp_path = f"{output_path}.tmp"
    try:
        with _DATABASE_FILE_LOCK:
            source = sqlite3.connect(paths.DB_PATH)
            target = sqlite3.connect(temp_path)
            try:
                source.execute("PRAGMA busy_timeout=10000")
                source.backup(target, pages=1000, sleep=0.05)
            finally:
                target.close()
                source.close()
            os.replace(temp_path, output_path)
    except Exception:
        try:
            os.remove(temp_path)
        except FileNotFoundError:
            pass
        raise


def _do_database_export() -> str:
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    filename = f"chat_database_{timestamp}.db"
    output_path = os.path.join(paths.DATA_DIR, filename)
    collision_index = 2
    while os.path.exists(output_path):
        filename = f"chat_database_{timestamp}_{collision_index}.db"
        output_path = os.path.join(paths.DATA_DIR, filename)
        collision_index += 1
    os.makedirs(paths.DATA_DIR, exist_ok=True)
    _database_snapshot(output_path)
    return output_path


def _validate_database_file(path: str) -> None:
    """Validate an uploaded SQLite file before it can replace chat.db."""
    required_columns = {
        "users": {"uid"},
        "conversations": {"conv_id", "name"},
        "messages": {"msg_id", "conv_id", "raw_data"},
    }
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        check = conn.execute("PRAGMA quick_check").fetchone()
        if not check or check[0] != "ok":
            raise ValueError("数据库完整性检查未通过")
        foreign_key_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_errors:
            raise ValueError("数据库外键完整性检查未通过")
        for table, columns in required_columns.items():
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not row:
                raise ValueError(f"数据库缺少表: {table}")
            actual = {item[1] for item in conn.execute(f"PRAGMA table_info({table})")}
            missing = columns - actual
            if missing:
                raise ValueError(f"数据库表 {table} 缺少字段: {', '.join(sorted(missing))}")
    finally:
        conn.close()


def _move_if_exists(source: str, target: str) -> bool:
    if not os.path.exists(source):
        return False
    os.replace(source, target)
    return True


def _install_database(staged_path: str) -> str | None:
    """Atomically install a validated DB and keep the previous one recoverable."""
    db_path = paths.DB_PATH
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(paths.DATA_DIR, f"chat_database_before_import_{timestamp}.db")
    suffixes = ("-wal", "-shm")
    moved_sidecars: list[tuple[str, str]] = []
    moved_db = False
    installed = False

    if os.path.exists(backup_path):
        index = 2
        while os.path.exists(backup_path):
            backup_path = os.path.join(
                paths.DATA_DIR,
                f"chat_database_before_import_{timestamp}_{index}.db",
            )
            index += 1

    failed_path = db_path + ".failed"
    restore_notes: list[str] = []
    with _DATABASE_FILE_LOCK:
        try:
            if os.path.exists(db_path):
                os.replace(db_path, backup_path)
                moved_db = True
            for suffix in suffixes:
                old_sidecar = db_path + suffix
                backup_sidecar = backup_path + suffix
                if _move_if_exists(old_sidecar, backup_sidecar):
                    moved_sidecars.append((old_sidecar, backup_sidecar))
            os.replace(staged_path, db_path)
            installed = True

            from common.db import init_db
            init_db()
        except Exception as exc:
            # 回滚。**不能先删新库再搬旧库**：中间任何一步失败（Windows 上文件被别的
            # 进程占着最常见）就会新旧两份都没了；而且机器上原本没有旧库时，删掉刚装上的
            # 新库就等于把用户上传的那份也弄丢了。改成「先把新库挪到一边，再把旧库搬回来」。
            if installed and os.path.exists(db_path):
                try:
                    os.replace(db_path, failed_path)
                except OSError as move_exc:
                    restore_notes.append(f"新库挪不走（{move_exc}），它还留在 {db_path}")
            if moved_db and os.path.exists(backup_path):
                try:
                    os.replace(backup_path, db_path)
                except OSError as restore_exc:
                    restore_notes.append(f"旧库没能放回去（{restore_exc}），备份在 {backup_path}")
            for original, backup in reversed(moved_sidecars):
                if os.path.exists(backup):
                    try:
                        os.replace(backup, original)
                    except OSError as side_exc:
                        restore_notes.append(f"{original} 没能恢复（{side_exc}），备份在 {backup}")
            if restore_notes:
                raise RuntimeError(
                    f"{exc}；回滚没做完整：" + "；".join(restore_notes)
                ) from exc
            raise

    return os.path.basename(backup_path) if moved_db else None


def _do_export(
    fmt: str,
    filter_name: str,
    conversations: list | None,
    name_style: str = "full",
    start_ts: int | None = None,
    end_ts: int | None = None,
):
    """导出入口；start_ts / end_ts 是可选日期区间（含起点、不含终点）。"""
    try:
        from extractor.exporter import NAME_STYLE_FULL, ChatLabExporter, build_export_filename
        import zipfile

        name_style = name_style if fmt == "txt" else NAME_STYLE_FULL
        data_dir = paths.DATA_DIR

        if fmt == "database":
            output_path = _do_database_export()
            _export_state["file_path"] = os.path.basename(output_path)
            size_mb = os.path.getsize(output_path) / (1024 * 1024)
            _export_state["message"] = f"数据库导出完成 ({size_mb:.1f} MB)"
            _export_state["status"] = "completed"
            return

        # Decide targets
        if conversations:
            targets = conversations
        elif filter_name:
            targets = [filter_name]
        else:
            targets = [None]  # None = exporter picks latest

        if len(targets) <= 1:
            # Single file
            exporter = ChatLabExporter(
                conv_name=targets[0] or None,
                output_format=fmt,
                output_dir=data_dir,
                name_style=name_style,
                start_ts=start_ts,
                end_ts=end_ts,
            )
            output_path = exporter.export()
            if not output_path or not os.path.exists(output_path):
                raise RuntimeError(f"未找到会话: {targets[0] or '(any)'}")
            _export_state["file_path"] = os.path.basename(output_path)
            size_mb = os.path.getsize(output_path) / (1024 * 1024)
            _export_state["message"] = f"导出完成 ({size_mb:.1f} MB)"
        else:
            # Multiple → bundle into a zip
            tmp_dir = os.path.join(data_dir, "export_tmp")
            os.makedirs(tmp_dir, exist_ok=True)
            # Clear old tmp files
            for fn in os.listdir(tmp_dir):
                try:
                    os.remove(os.path.join(tmp_dir, fn))
                except Exception:
                    pass

            produced = []
            used_filenames = set()
            exported_at = int(time.time())
            for name in targets:
                filename = build_export_filename(name, fmt, exported_at)
                collision_index = 2
                while filename in used_filenames:
                    filename = build_export_filename(
                        name, fmt, exported_at, collision_index=collision_index
                    )
                    collision_index += 1
                used_filenames.add(filename)
                path = os.path.join(tmp_dir, filename)
                try:
                    ChatLabExporter(
                        conv_name=name, output_format=fmt, name_style=name_style,
                        start_ts=start_ts, end_ts=end_ts,
                    ).export(path)
                    if os.path.exists(path):
                        produced.append((name, path))
                except Exception as e:
                    print(log_text(f"[-] 导出 {name} 失败: {e}"))

            if not produced:
                raise RuntimeError("没有成功导出的会话")

            zip_name = f"export_{exported_at}.zip"
            zip_path = os.path.join(data_dir, zip_name)
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for _, path in produced:
                    zf.write(path, arcname=os.path.basename(path))

            _export_state["file_path"] = zip_name
            size_mb = os.path.getsize(zip_path) / (1024 * 1024)
            _export_state["message"] = f"导出完成 ({len(produced)} 个会话, {size_mb:.1f} MB)"

        _export_state["status"] = "completed"
    except Exception as e:
        _export_state["status"] = "failed"
        _export_state["message"] = f"导出失败: {e}"


@control_router.get("/api/export/download")
async def download_export(kind: str = Query("export")):
    # kind=html 取单文件 HTML 那一份，默认取普通导出。两种导出各记各的状态，
    # 下载时不会再拿错文件。
    state = _html_export_state if kind == "html" else _export_state
    if not state["file_path"]:
        return JSONResponse({"error": "No export file"}, status_code=404)
    path = os.path.join(paths.DATA_DIR, state["file_path"])
    if not os.path.exists(path):
        return JSONResponse({"error": "File not found"}, status_code=404)
    return FileResponse(path, filename=state["file_path"])


# ── Login (in-container headless with screenshot) ──

import base64
from common.i18n import log_text

_USER_DATA_DIR = paths.BROWSER_PROFILE

_login_state = {
    "status": "idle",  # idle | starting | waiting_scan | logged_in | failed
    "screenshot": None,  # base64 png
    "message": "",
    "countdown": 0,
    "_context": None,
    "_pw": None,
}


@control_router.get("/api/login/check")
async def login_check():
    """Check login by actually opening browser and reading cookies."""
    return await _probe_login_state()


@control_router.post("/api/login/start")
async def login_start():
    if _login_state["status"] in ("starting", "waiting_scan"):
        return JSONResponse({"error": "已在登录流程中"}, status_code=409)
    # If scraper is running, reject
    if _scrape_state["status"] == "running":
        return JSONResponse({"error": "请先停止采集再登录"}, status_code=409)

    _login_state["status"] = "starting"
    _login_state["screenshot"] = None
    _login_state["message"] = "正在启动浏览器..."
    asyncio.create_task(_login_flow())
    return {"status": "started"}


@control_router.get("/api/login/status")
async def login_status():
    return {
        "status": _login_state["status"],
        "screenshot": _login_state["screenshot"],
        "message": _login_state["message"],
        "countdown": _login_state["countdown"],
    }


class MouseAction(BaseModel):
    action: str  # click, mousedown, mousemove, mouseup
    x: float
    y: float


class KeyAction(BaseModel):
    action: str  # press, type
    key: str = ""
    text: str = ""


@control_router.post("/api/login/mouse")
async def login_mouse(req: MouseAction):
    """Forward mouse events to the headless browser page."""
    ctx = _login_state.get("_context")
    if not ctx or _login_state["status"] not in ("waiting_scan",):
        return JSONResponse({"error": "No active login session"}, status_code=400)

    try:
        page = ctx.pages[0] if ctx.pages else None
        if not page:
            return JSONResponse({"error": "No page"}, status_code=400)

        mouse = page.mouse
        if req.action == "click":
            await mouse.click(req.x, req.y)
        elif req.action == "mousedown":
            await mouse.move(req.x, req.y)
            await mouse.down()
        elif req.action == "mousemove":
            await mouse.move(req.x, req.y)
        elif req.action == "mouseup":
            await mouse.up()
        else:
            return JSONResponse({"error": f"Unknown action: {req.action}"}, status_code=400)

        # Take a fresh screenshot after interaction
        await asyncio.sleep(0.15)
        png = await page.screenshot(type="png")
        _login_state["screenshot"] = base64.b64encode(png).decode()

        return {"status": "ok"}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@control_router.post("/api/login/keyboard")
async def login_keyboard(req: KeyAction):
    """Forward keyboard events to the headless browser page."""
    ctx = _login_state.get("_context")
    if not ctx or _login_state["status"] not in ("waiting_scan",):
        return JSONResponse({"error": "No active login session"}, status_code=400)

    try:
        page = ctx.pages[0] if ctx.pages else None
        if not page:
            return JSONResponse({"error": "No page"}, status_code=400)

        kb = page.keyboard
        if req.action == "type" and req.text:
            await kb.type(req.text)
        elif req.action == "press" and req.key:
            await kb.press(req.key)
        else:
            return JSONResponse({"error": "Invalid keyboard action"}, status_code=400)

        await asyncio.sleep(0.15)
        png = await page.screenshot(type="png")
        _login_state["screenshot"] = base64.b64encode(png).decode()
        return {"status": "ok"}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@control_router.post("/api/login/cancel")
async def login_cancel():
    await _login_cleanup()
    _login_state["status"] = "idle"
    _login_state["message"] = "已取消"
    _login_state["screenshot"] = None
    return {"status": "cancelled"}


@control_router.post("/api/login/clear")
async def login_clear():
    """Clear browser profile to force re-login."""
    import shutil
    if os.path.isdir(_USER_DATA_DIR):
        shutil.rmtree(_USER_DATA_DIR, ignore_errors=True)
    return {"status": "cleared"}


def _validate_cookie_entries(parsed: list[dict]) -> tuple[list[str], list[str]]:
    """Pre-flight check on parsed cookies. Returns (errors, warnings)."""
    errors: list[str] = []
    warnings: list[str] = []
    sids = [c for c in parsed if c["name"] == "sessionid"]
    if not sids:
        errors.append("Cookie 中未包含 sessionid，请确保已登录后再导出（cookie-editor 需全选导出）")
        return errors, warnings

    sid = sids[0]
    value = (sid.get("value") or "").strip()
    if not value:
        errors.append("sessionid 的值为空")
    elif len(value) < 16:
        warnings.append(f"sessionid 长度异常 ({len(value)} 字节)，可能被截断")

    domain = (sid.get("domain") or "").lstrip(".")
    if domain and domain != "douyin.com" and not domain.endswith(".douyin.com"):
        errors.append(
            f"sessionid 的 domain 是 .{domain}（应为 .douyin.com）"
            "—— 可能在子站点（iesdouyin.com 等）导出了，请回到 www.douyin.com 重导"
        )

    exp = sid.get("expires")
    if exp and exp > 0 and exp < time.time():
        errors.append("sessionid 已过期（expirationDate 在过去），请重新登录后再导出")

    if len(parsed) < 3:
        warnings.append(
            f"只解析出 {len(parsed)} 个 cookie，抖音通常需要 10+ 个才能完整工作，"
            "建议在 cookie-editor 里全选后再导出"
        )
    return errors, warnings


@control_router.post("/api/login/cookie-import")
async def login_cookie_import(req: CookieImportRequest):
    """Import cookies from browser DevTools or document.cookie string."""
    if _scrape_state["status"] == "running":
        return JSONResponse({"error": "采集进行中，请先停止"}, status_code=409)
    if _login_state["status"] in ("starting", "waiting_scan"):
        return JSONResponse({"error": "登录流程进行中，请先取消"}, status_code=409)

    raw = req.cookies.strip()
    if not raw:
        return JSONResponse({"error": "Cookie 数据为空"}, status_code=400)

    parsed: list[dict] = []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            for c in data:
                if not isinstance(c, dict) or not c.get("name"):
                    continue
                entry: dict = {
                    "name": c["name"],
                    "value": str(c.get("value", "")),
                    "domain": c.get("domain", ".douyin.com"),
                    "path": c.get("path", "/"),
                }
                exp = c.get("expirationDate") or c.get("expires")
                if exp:
                    entry["expires"] = float(exp)
                if c.get("httpOnly") is not None:
                    entry["httpOnly"] = bool(c["httpOnly"])
                if c.get("secure") is not None:
                    entry["secure"] = bool(c["secure"])
                # cookie-editor exports sameSite as lowercase enum.
                # Map "no_restriction" → "None" (cross-site allowed) — must NOT downgrade to Lax,
                # since some Douyin auth cookies require cross-site delivery for IM API calls.
                ss = (c.get("sameSite") or "").strip().lower()
                ss_map = {"no_restriction": "None", "none": "None",
                          "lax": "Lax", "strict": "Strict"}
                if ss in ss_map:
                    entry["sameSite"] = ss_map[ss]
                    # Playwright requires Secure=true when SameSite=None
                    if entry["sameSite"] == "None":
                        entry["secure"] = True
                parsed.append(entry)
        else:
            return JSONResponse({"error": "JSON 格式需为数组"}, status_code=400)
    except (json.JSONDecodeError, ValueError):
        for pair in raw.split(";"):
            pair = pair.strip()
            if "=" not in pair:
                continue
            name, value = pair.split("=", 1)
            parsed.append({
                "name": name.strip(),
                "value": value.strip(),
                "domain": ".douyin.com",
                "path": "/",
            })

    if not parsed:
        return JSONResponse({"error": "未能解析出任何 Cookie"}, status_code=400)

    errors, warnings = _validate_cookie_entries(parsed)
    if errors:
        return JSONResponse({"error": "；".join(errors)}, status_code=400)

    # Session cookies (no expirationDate) get dropped on browser restart,
    # so the next login probe wouldn't see them. Pin a 30-day default.
    default_exp = time.time() + 30 * 86400
    for c in parsed:
        if "expires" not in c:
            c["expires"] = default_exp

    try:
        from playwright.async_api import async_playwright
        os.makedirs(_USER_DATA_DIR, exist_ok=True)
        pw = await async_playwright().start()
        ctx = await pw.chromium.launch_persistent_context(
            _USER_DATA_DIR,
            headless=True,
            viewport={"width": 1400, "height": 900},
            locale="zh-CN",
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://www.douyin.com/", wait_until="domcontentloaded")
        await asyncio.sleep(1)
        await ctx.add_cookies(parsed)
        cookies = await ctx.cookies("https://www.douyin.com")
        ok = "sessionid" in {c["name"] for c in cookies}
        all_cookies = await ctx.cookies()  # everything regardless of url, for diagnostics
        await ctx.close()
        await pw.stop()
        if ok:
            _forget_login_probe()   # Cookie 刚换过，下一次探测重新读
            msg = f"成功导入 {len(parsed)} 个 Cookie"
            if warnings:
                msg += "（注意：" + "；".join(warnings) + "）"
            return {"status": "ok", "message": msg, "count": len(parsed),
                    "warnings": warnings}
        # Verification failed — diagnose why so the user knows what to fix.
        sid_other = [c for c in all_cookies if c["name"] == "sessionid"]
        if sid_other:
            wrong_domain = sid_other[0].get("domain", "?")
            return JSONResponse(
                {"error": f"sessionid 被加载到 domain={wrong_domain}，"
                          f"对 www.douyin.com 不生效。请确认 cookie 的 domain 是 .douyin.com"},
                status_code=400,
            )
        return JSONResponse(
            {"error": "sessionid 导入后无法在 douyin.com 读取到，"
                      "可能已被服务端注销，请重新登录后再导出"},
            status_code=400,
        )
    except Exception as e:
        return JSONResponse({"error": f"导入失败: {e}"}, status_code=500)


async def _login_cleanup():
    try:
        if _login_state["_context"]:
            await _login_state["_context"].close()
    except Exception:
        pass
    try:
        if _login_state["_pw"]:
            await _login_state["_pw"].stop()
    except Exception:
        pass
    _login_state["_context"] = None
    _login_state["_pw"] = None


async def _login_flow():
    """In-container: open headless browser, screenshot the page for QR scanning."""
    try:
        from playwright.async_api import async_playwright

        os.makedirs(_USER_DATA_DIR, exist_ok=True)
        pw = await async_playwright().start()
        _login_state["_pw"] = pw

        ctx = await pw.chromium.launch_persistent_context(
            _USER_DATA_DIR,
            headless=True,
            viewport={"width": 1400, "height": 900},
            locale="zh-CN",
            args=["--disable-blink-features=AutomationControlled"],
        )
        _login_state["_context"] = ctx
        await ctx.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()

        # Navigate to Douyin
        _login_state["message"] = "正在打开抖音..."
        await page.goto("https://www.douyin.com/", wait_until="domcontentloaded")
        await asyncio.sleep(2)

        # Check if already logged in
        cookies = await ctx.cookies("https://www.douyin.com")
        if any(c["name"] == "sessionid" and c["value"] for c in cookies):
            _login_state["status"] = "logged_in"
            _forget_login_probe()   # 登录态刚变，下一次探测重新读
            _login_state["message"] = "已登录，无需扫码"
            await _login_cleanup()
            return

        # Try to click login button
        _login_state["status"] = "waiting_scan"
        _login_state["message"] = "正在获取二维码..."
        try:
            login_btn = await page.wait_for_selector(
                'button:has-text("登录")', timeout=5000
            )
            if login_btn:
                await login_btn.click()
                await asyncio.sleep(2)
        except Exception:
            pass

        # Poll: take screenshots and check cookies
        timeout_secs = 180
        for i in range(timeout_secs):
            if _login_state["status"] != "waiting_scan":
                break  # cancelled

            _login_state["countdown"] = timeout_secs - i

            # Screenshot
            png = await page.screenshot(type="png")
            _login_state["screenshot"] = base64.b64encode(png).decode()
            _login_state["message"] = f"请用抖音 APP 扫码 ({timeout_secs - i}s)"

            # Check login
            cookies = await ctx.cookies("https://www.douyin.com")
            if any(c["name"] == "sessionid" and c["value"] for c in cookies):
                _login_state["status"] = "logged_in"
                _forget_login_probe()   # 登录态刚变，下一次探测重新读
                _login_state["message"] = "登录成功！"
                _login_state["screenshot"] = None
                await _login_cleanup()
                return

            await asyncio.sleep(1)

        if _login_state["status"] == "waiting_scan":
            _login_state["status"] = "failed"
            _login_state["message"] = "扫码超时（3 分钟）"

    except Exception as e:
        _login_state["status"] = "failed"
        _login_state["message"] = f"登录错误: {e}"
    finally:
        await _login_cleanup()
