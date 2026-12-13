"""每个下载任务的「逐条结果」（成功 / 失败 / 跳过，各自带原因）。

以前面板上只有一句「成功 435，失败 61」，看不到到底哪几条没下到、为什么没下到
（2026-12-13 用户反馈「这里这么多失败我怎么好像没有在管理面板看到」）。现在三个
媒体任务（下载历史图片、下载转发聊天记录历史资源、下载历史视频）每处理一条就往
这里记一条，状态接口把它一起返回，面板在按钮下面逐条列出来。

内存里只留最近 MAX_ITEMS 条：一轮可能几千条，全留着没意义，面板也不会一次画完。
成功 / 失败 / 跳过的计数是整轮的，不因为超出保留条数而变少。
"""
from __future__ import annotations

import threading
import time
from collections import deque

#: 一轮里内存最多留多少条明细。
MAX_ITEMS = 400

#: 一次状态接口最多返回多少条（面板只画这么多）。
RETURN_ITEMS = 200

STATUS_OK = "ok"
STATUS_FAIL = "fail"
STATUS_SKIP = "skip"

_STATUSES = (STATUS_OK, STATUS_FAIL, STATUS_SKIP)


def _blank_counts() -> dict:
    return {STATUS_OK: 0, STATUS_FAIL: 0, STATUS_SKIP: 0}


class DetailList:
    """定长的逐条结果表。

    所有方法都不抛异常、也不会长时间占锁：下载线程一边下一边记，面板每 1.5 秒
    来取一次快照，两边互不等待。
    """

    def __init__(self, limit: int = MAX_ITEMS) -> None:
        self._lock = threading.Lock()
        self._items: deque = deque(maxlen=limit)
        self._counts = _blank_counts()

    def reset(self) -> None:
        with self._lock:
            self._items.clear()
            self._counts = _blank_counts()

    def add(self, name, status: str, reason: str = "", kind: str = "") -> None:
        """记一条。status 只认 ok / fail / skip，别的一律按 fail 记。"""
        try:
            if status not in _STATUSES:
                status = STATUS_FAIL
            entry = {
                "name": str("" if name is None else name)[:160],
                "status": status,
                "reason": str("" if reason is None else reason)[:240],
                "kind": str(kind or "")[:24],
                "at": time.time(),
            }
        except Exception:
            return
        with self._lock:
            self._items.append(entry)
            self._counts[status] += 1

    def bump(self, status: str, count: int) -> None:
        """只加计数、不记条目（例如上千条「以前确认下不来」的跳过）。"""
        if status not in _STATUSES or not count:
            return
        with self._lock:
            self._counts[status] += int(count)

    def counts(self) -> dict:
        with self._lock:
            return dict(self._counts)

    def snapshot(self, limit: int = RETURN_ITEMS) -> dict:
        """给面板看的快照：最新的在前，另附整轮计数。"""
        with self._lock:
            items = list(self._items)
            counts = dict(self._counts)
        total = len(items)
        if limit and total > int(limit):
            items = items[-int(limit):]
        items.reverse()
        return {
            "items": items,
            "counts": counts,
            "kept": total,
            "shown": len(items),
            "truncated": total > len(items),
        }
