# -*- coding: utf-8 -*-
"""面板与日志文案的词典入口。

词典文件都在 common/i18n/：
    zh.json   panel（面板词典，键与 panel.html 的 T.zh 一致）
              panelRaw（还没接线的面板文案，键就是原文）
              log（日志文案，键就是原文，只有中文）
    en.json   panel、panelRaw 的英文；日志不进这里

怎么用：
    · 面板：后端 /panel/i18n.js 把 panel 段发给页面，页面启动时覆盖内嵌的 T，
      改词典刷新页面就生效。
    · 日志：调用处写成 log_text(原文)，函数按原文查表；带占位符的（如
      "[i] 已启动 {x}"）会先反解出变量再套用改过的文案，所以 print 里的
      f-string 不用拆。
    · 日志只有中文；en.json 不参与日志。

用法：
    from common.i18n import panel_text, log_text, set_language
    panel_text("navOverview")      # -> "概览"，英文环境 "Overview"
    log_text("[i] 已启动 {x}")     # -> 按词典换过的文案
"""
from __future__ import annotations

import json
import os
import re
import time
from functools import lru_cache
from pathlib import Path

LANG_ENV = "DOUYIN_EXPORT_LANG"
DEFAULT_LANGUAGE = "zh"

_DIR = Path(__file__).resolve().parent
_ZH_PATH = _DIR / "zh.json"
_EN_PATH = _DIR / "en.json"

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
PREFIX_LEN = 8

_language = DEFAULT_LANGUAGE


def _read(path: Path) -> dict:
    """读词典；文件缺失或坏掉时返回空表，让调用方回退原文。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


_last_check = 0.0
_last_stamp = None


def _mtimes():
    try:
        return (_ZH_PATH.stat().st_mtime_ns, _EN_PATH.stat().st_mtime_ns)
    except OSError:
        return None


def _maybe_reload() -> None:
    """词典文件被改过就重读（最多每秒看一眼时间戳，不影响日志性能）。"""
    global _last_check, _last_stamp
    now = time.monotonic()
    if now - _last_check < 1.0:
        return
    _last_check = now
    stamp = _mtimes()
    if stamp is not None and stamp != _last_stamp:
        _last_stamp = stamp
        reload()


@lru_cache(maxsize=8)
def _read_cached(tag: str, mtime: int) -> dict:
    return _read(_ZH_PATH if tag == "zh" else _EN_PATH)


def _zh() -> dict:
    _maybe_reload()
    stamp = _mtimes()
    return _read_cached("zh", stamp[0] if stamp else 0)


def _en() -> dict:
    _maybe_reload()
    stamp = _mtimes()
    return _read_cached("en", stamp[1] if stamp else 0)


def _section(bucket: dict, name: str) -> dict:
    part = bucket.get(name)
    return part if isinstance(part, dict) else {}


def current_language() -> str:
    """当前语言：先看 set_language，再看环境变量，默认中文。"""
    if _language != DEFAULT_LANGUAGE:
        return _language
    return (os.environ.get(LANG_ENV) or DEFAULT_LANGUAGE).strip().lower() or DEFAULT_LANGUAGE


def set_language(language: str) -> str:
    """切换语言，取值 zh 或 en；不认识的值按中文处理。"""
    global _language
    value = (language or DEFAULT_LANGUAGE).strip().lower()
    _language = "en" if value.startswith("en") else DEFAULT_LANGUAGE
    return _language


def reload() -> None:
    """改完词典文件后重新读一遍（面板刷新、测试都靠它）。"""
    global _last_check, _last_stamp
    for cached in (_read_cached, _log_patterns):
        clear = getattr(cached, "cache_clear", None)
        if clear is not None:
            clear()
    _last_stamp = _mtimes()
    _last_check = time.monotonic()


def panel_text(key: str) -> str:
    """面板文案：先查 en，查不到回退中文，再查不到就把键原样返回。"""
    if not key:
        return key
    if current_language().startswith("en"):
        translated = _section(_en(), "panel").get(key)
        if translated:
            return translated
    return _section(_zh(), "panel").get(key, key)


def panel_raw(text: str) -> str:
    """还没接线的面板文案：键是原文，英文查不到就回退原文。"""
    if not text:
        return text
    if current_language().startswith("en"):
        translated = _section(_en(), "panelRaw").get(text)
        if translated:
            return translated
    return _section(_zh(), "panelRaw").get(text, text)


def panel_payload() -> dict:
    """面板词典（中英两份），由 /panel/i18n.js 下发给页面。"""
    return {
        "zh": dict(_section(_zh(), "panel")),
        "en": dict(_section(_en(), "panel")),
    }


# ── 日志：按原文查表，带占位符的先反解再套文案 ──────────────────────

def _split_template(template: str):
    """把 "共 {n} 条" 拆成 [("lit","共 "), ("ph","{n}"), ("lit"," 条")]。"""
    parts, buf, depth, i = [], [], 0, 0
    n = len(template)
    while i < n:
        ch = template[i]
        pair = template[i:i + 2]
        if ch == "{" and pair == "{{":
            buf.append("{")
            i += 2
            continue
        if ch == "}" and pair == "}}":
            buf.append("}")
            i += 2
            continue
        if ch == "{":
            if depth == 0 and buf:
                parts.append(("lit", "".join(buf)))
                buf = []
            depth += 1
            buf.append(ch)
        elif ch == "}" and depth:
            depth -= 1
            buf.append(ch)
            if depth == 0:
                parts.append(("ph", "".join(buf)))
                buf = []
        else:
            buf.append(ch)
        i += 1
    if buf:
        parts.append(("lit", "".join(buf)))
    return parts


def _prefix_key(template: str) -> str:
    """取第一条占位符之前的文字，用来给日志行做快速分流。"""
    head = []
    for kind, text in _split_template(template):
        if kind == "ph":
            break
        head.append(text)
    # 只取前两个字分桶：日志行和模板的「文字前缀」长度不一定一样长，
    # 取短前缀才能保证两边算出同一个桶
    return "".join(head)[:2]


@lru_cache(maxsize=1)
def _log_patterns():
    """把带占位符的日志模板编译成「文字 + 变量」的匹配表，按前缀分桶。"""
    index = {}
    for template, value in _section(_zh(), "log").items():
        if "{" not in template or value == template:
            continue
        pattern = []
        for kind, text in _split_template(template):
            pattern.append(re.escape(text) if kind == "lit" else "(.+?)")
        try:
            regex = re.compile("".join(pattern), re.DOTALL)
        except re.error:
            continue
        parts = _split_template(value)
        index.setdefault(_prefix_key(template), []).append((regex, parts, len(
            [p for p in parts if p[0] == "ph"])))
    return index


def _rebuild(parts, groups):
    """用解出来的变量把改过的文案拼回去；变量个数对不上就放弃。"""
    out, used = [], 0
    for kind, text in parts:
        if kind == "lit":
            out.append(text)
            continue
        if used >= len(groups):
            return None
        out.append(groups[used])
        used += 1
    if used != len(groups):
        return None
    return "".join(out)


def log_text(text):
    """日志文案：原文查表；带占位符的行先反解变量再套改过的文案。"""
    if not isinstance(text, str) or not text:
        return text
    dictionary = _section(_zh(), "log")
    exact = dictionary.get(text)
    if exact is not None and exact != text:
        return exact
    if not CJK_RE.search(text):
        return text
    patterns = _log_patterns()
    for regex, parts, holes in list(patterns.get(text[:2], ())) + list(patterns.get("", ())):
        match = regex.fullmatch(text)
        if not match:
            continue
        if holes != len(match.groups()):
            continue
        rebuilt = _rebuild(parts, match.groups())
        if rebuilt is not None:
            return rebuilt
    return text


def stats() -> dict:
    """条数，排查「词典是不是没生效」时看这个。"""
    zh, en = _zh(), _en()
    return {
        "language": current_language(),
        "panel": len(_section(zh, "panel")),
        "panelRaw": len(_section(zh, "panelRaw")),
        "log": len(_section(zh, "log")),
        "enPanel": len(_section(en, "panel")),
        "enPanelRaw": len(_section(en, "panelRaw")),
    }

