"""「媒体与转写」那一份日志（config/logs/media.log）。

面板「日志」页单独有一项看这份：语音转写补充、下载历史图片、下载历史视频（含转发
记录里的资源）这三件长活儿都往这里写。

为什么要单独一份：这三件活儿都是几百上千条一条条排队下载，动辄几十分钟。以前它们
一行日志都不写，面板上只有一个数字在慢慢爬，网络慢一点、或者一直在重试以前失败的
链接，看起来就跟卡死一模一样（用户 2026-12-13 反馈「总是卡在这里，日志里也没有下载
图片的记录」）。现在每条失败、每批进度、每次「这一步在扫全库、会比较久」都写在这里，
看一眼就知道它还在动、卡在哪个地址上。
"""
from __future__ import annotations

import os
import threading
import time

from common import paths

#: 写文件的锁：这三个任务可能同时在跑，别让两行日志写串了。
_LOCK = threading.Lock()

#: 超过这个大小就把旧内容滚成 media.log.1，不然盘上会攒出几个 GB。
MAX_BYTES = 2 * 1024 * 1024


def _stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _roll_if_big(path: str) -> None:
    try:
        if os.path.getsize(path) <= MAX_BYTES:
            return
        os.replace(path, path + ".1")
    except OSError:
        # 面板可能正好在读这份文件（Windows 上会挡住改名），那就先不滚：
        # 下次写的时候再试，日志大一点总比丢掉强。
        pass


def write(text: str, tag: str = "") -> None:
    """往这份日志里加一行。**永远不会抛异常**：记日志不该把任务本身搞挂。"""
    line = str(text if text is not None else "").rstrip("\r\n")
    if tag:
        line = f"[{tag}] {line}"
    try:
        with _LOCK:
            os.makedirs(os.path.dirname(paths.MEDIA_LOG), exist_ok=True)
            _roll_if_big(paths.MEDIA_LOG)
            with open(paths.MEDIA_LOG, "a", encoding="utf-8", newline="") as handle:
                handle.write(f"{_stamp()} {line}\n")
    except OSError:
        pass


def start(title: str, detail: str = "") -> float:
    """记一条「任务开始」，返回起始时刻（结束时交给 finish 算耗时）。"""
    write(f"开始：{title}" + (f"（{detail}）" if detail else ""))
    return time.time()


def finish(title: str, detail: str = "", started_at=None) -> None:
    """记一条「任务结束」，顺手带上总共花了多久。"""
    if started_at:
        seconds = max(0, int(time.time() - started_at))
        detail = (detail + "，") if detail else ""
        detail += f"用时 {seconds // 60} 分 {seconds % 60} 秒"
    write(f"结束：{title}" + (f"（{detail}）" if detail else ""))


def tail_into(source_path: str, offset: int, tag: str) -> int:
    """把 source_path 里**新写出来的完整行**抄进这份日志，返回新的读取位置。

    语音转写补充是个子进程，它自己把过程写进 voice_transcription.log；
    这里把那些行也抄一份过来，面板「日志」页的「媒体与转写」就能一处看全三件事。
    """
    try:
        size = os.path.getsize(source_path)
    except OSError:
        return offset
    if size < offset:            # 文件被重写过（每轮开始都是「w」模式）
        offset = 0
    if size <= offset:
        return offset
    try:
        with open(source_path, "rb") as handle:
            handle.seek(offset)
            chunk = handle.read()
    except OSError:
        return offset
    cut = chunk.rfind(b"\n")
    if cut < 0:                  # 最后一行还没写完，等下一轮
        return offset
    text = chunk[:cut].decode("utf-8", errors="replace")
    for item in text.splitlines():
        if item.strip():
            write(item, tag=tag)
    return offset + cut + 1
