# -*- coding: utf-8 -*-
"""把面板词典与日志文案抽成文件（逐字原文，不改写）。

词典文件：
    common/i18n/zh.json   panel（面板词典的中文，键与 panel.html 里的 T.zh 一致）
                          panelRaw（还没接线的面板文案，键就是原文）
                          log（日志文案，只有中文）
    common/i18n/en.json   panel（面板词典的英文）、panelRaw（未接线文案的英文）

用法：
    python tools/i18n_build.py            # 只看条数
    python tools/i18n_build.py --write    # 写词典文件（手改过的值会保留）
    python tools/i18n_build.py --report   # 看词典现状
    python tools/i18n_build.py --check    # 校验词典

面板运行时读的是这两份文件（/api/i18n 下发，见 backend/control_panel.py）。
改文案就改这里；panel.html 里那份 T 只是兜底，别再手改。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
I18N_DIR = ROOT / "common" / "i18n"
ZH_PATH = I18N_DIR / "zh.json"
EN_PATH = I18N_DIR / "en.json"
PANEL_HTML = ROOT / "backend" / "panel" / "static" / "panel.html"
ACCESS_HTML = ROOT / "backend" / "panel" / "static" / "access.html"

LOG_DIRS = ["backend", "common", "extractor", "tools"]
LOG_ROOT_FILES = ["extract.py", "export.py", "login.py", "scheduler.py", "start_server.py"]
LOG_SKIP = {"tools/i18n_build.py"}

ATTRS = ("placeholder", "title", "aria-label", "alt", "value")
LOG_CALL_RE = re.compile(
    r"(?<![\w.$])(?:print|_log|log|_print|_say|say|echo|warn|warnf|note|_note)"
    r"(?:\.(?:info|warning|warn|error|exception|debug|critical|log))?\s*\("
)
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
#: 英文文案里允许保留的专有名词与文件名（翻掉反而对不上）
BRAND_WORDS = ("Server酱", "启动服务（双击）.bat")
STR_RE = re.compile(r"""(?P<pre>[rRbBuUfF]{0,2})(?P<q>'''|\"\"\"|'|\")(?P<body>.*?)(?P=q)""", re.S)
BT = chr(96)  # 反引号


def has_cjk(text: str) -> bool:
    return bool(CJK_RE.search(text or ""))


def strip_brands(text: str) -> str:
    """去掉允许保留的专有名词，剩下的中文才算没翻。"""
    for word in BRAND_WORDS:
        text = text.replace(word, "")
    return text


# ── 面板词典（panel.html 里的 const T = { zh: {...}, en: {...} }）──────

def _skip_ws(text: str, i: int) -> int:
    """跳过空白与注释。"""
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            break
    return i


def _scan_value(text: str, i: int) -> int:
    """从值的第一个字符扫到它后面的那个逗号/右花括号之前。"""
    n = len(text)
    depth = 0
    while i < n:
        ch = text[i]
        if ch in ("'", '"', BT):
            quote = ch
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                return i
            depth -= 1
        elif ch == "," and depth == 0:
            return i
        i += 1
    return n


def _parse_object(text: str, i: int):
    """解析一个 JS 对象字面量，返回 ({键: 值源码}, 结束位置)。"""
    entries = {}
    n = len(text)
    i = _skip_ws(text, i)
    if i < n and text[i] == "{":
        i += 1
    while i < n:
        i = _skip_ws(text, i)
        if i >= n or text[i] == "}":
            return entries, i + 1
        if text[i] in ("'", '"'):
            quote = text[i]
            j = text.find(quote, i + 1)
            key = text[i + 1:j]
            i = j + 1
        else:
            j = i
            while j < n and (text[j].isalnum() or text[j] in "_$"):
                j += 1
            key = text[i:j]
            i = j
        i = _skip_ws(text, i)
        if i < n and text[i] == ":":
            i += 1
        i = _skip_ws(text, i)
        end = _scan_value(text, i)
        entries[key] = text[i:end].strip().rstrip(",").strip()
        i = end + 1
    return entries, n


def _unquote(source: str) -> str:
    """单双引号字符串还原成原文；反引号模板串也收正文，其余（函数等）返回空串。"""
    if len(source) >= 2 and source[0] == source[-1] and source[0] in ("'", '"'):
        body = source[1:-1]
    elif len(source) >= 2 and source.startswith(BT) and source.endswith(BT):
        body = source[1:-1]
    else:
        return ""
    return (body.replace("\\'", "'").replace('\\"', '"')
            .replace("\\n", "\n").replace("\\t", "\t").replace("\\\\", "\\"))


def parse_panel_dictionary():
    """返回 (zh 字符串条目, en 字符串条目, zh 函数键, en 函数键)。"""
    raw = PANEL_HTML.read_text(encoding="utf-8")
    start = raw.find("const T = {")
    if start < 0:
        raise SystemExit("panel.html 里没找到 const T = {")
    entries, _ = _parse_object(raw, start + len("const T = "))
    result = {}
    for section in ("zh", "en"):
        obj, _ = _parse_object(entries.get(section, ""), 0)
        strings, funcs = {}, []
        for key, value in obj.items():
            text = _unquote(value)
            if text:
                strings[key] = text
            else:
                funcs.append(key)
        result[section] = (strings, funcs)
    return result["zh"][0], result["en"][0], result["zh"][1], result["en"][1]


# ── 面板里还没接线的文案 ─────────────────────────────────────────────

def collect_panel_raw(covered: set):
    """收 HTML 文本节点、属性值、script 字面量里还没进词典的中文。"""
    found = []
    for path in (PANEL_HTML, ACCESS_HTML):
        if not path.exists():
            continue
        raw = path.read_text(encoding="utf-8")
        raw = re.sub(r"<style\b.*?</style>", " ", raw, flags=re.S | re.I)

        scripts = []
        for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", raw, flags=re.S | re.I):
            if not re.search(r"\bsrc\s*=", m.group(1), re.I):
                scripts.append(m.group(2))
        html_only = re.sub(r"<script\b[^>]*>.*?</script>", " ", raw, flags=re.S | re.I)

        for tok in re.split(r"(<[^>]+>)", html_only):
            if not tok:
                continue
            if tok.startswith("<"):
                for attr in ATTRS:
                    for m in re.finditer(attr + r"""\s*=\s*(['"])(.*?)\1""", tok, re.S | re.I):
                        val = m.group(2).strip()
                        if val and has_cjk(val):
                            found.append(val)
                continue
            for line in tok.strip().splitlines():
                line = line.strip()
                if line and has_cjk(line):
                    found.append(line)

        for code in scripts:
            code = re.sub(r"/\*.*?\*/", " ", code, flags=re.S)
            code = re.sub(r"(?m)^\s*//.*$", " ", code)
            for body in STR_RE.finditer(code):
                text = body.group("body").strip()
                if text and has_cjk(text) and "\n" not in text:
                    found.append(text)

    raw_texts = {}
    for text in found:
        if text in covered:
            continue
        raw_texts.setdefault(text, text)
    return raw_texts


# ── 日志文案 ────────────────────────────────────────────────────────

def iter_py_files():
    seen = set()
    for sub in LOG_DIRS:
        for path in sorted((ROOT / sub).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "__pycache__" in rel or rel in LOG_SKIP or rel in seen:
                continue
            seen.add(rel)
            yield path
    for name in LOG_ROOT_FILES:
        path = ROOT / name
        if path.exists() and path.relative_to(ROOT).as_posix() not in seen:
            yield path


def _balanced_call_end(text: str, start: int) -> int:
    depth = 0
    i = start
    n = len(text)
    quote = None
    while i < n:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if text.startswith(quote, i):
                i += len(quote)
                quote = None
                continue
            i += 1
            continue
        if ch in ("'", '"'):
            triple = text[i:i + 3]
            quote = triple if triple in ("'''", '"""') else ch
            i += len(quote)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def collect_log_strings():
    """日志文案表：键是原文，值也是原文（改文案只改值）。"""
    found = {}
    for path in iter_py_files():
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = path.relative_to(ROOT).as_posix()
        for m in LOG_CALL_RE.finditer(text):
            end = _balanced_call_end(text, text.find("(", m.start()))
            for body in STR_RE.finditer(text[m.start():end]):
                body_text = body.group("body").strip()
                if body_text and has_cjk(body_text):
                    found.setdefault(body_text, body_text)
    return found


# ── 读写 ────────────────────────────────────────────────────────────

def _looks_like_source_path(value: str) -> bool:
    """判断一个值是不是「源文件路径」这种脏数据。"""
    return bool(re.fullmatch(r"[\w./\\-]+\.py", (value or "").strip()))


def load_json(path: Path):
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def build():
    zh_panel, en_panel, zh_funcs, en_funcs = parse_panel_dictionary()
    covered = set(zh_panel.values()) | set(en_panel.values())
    return {
        "zh_panel": zh_panel,
        "en_panel": en_panel,
        "panel_raw": collect_panel_raw(covered),
        "log": collect_log_strings(),
        "fns": sorted(set(zh_funcs) | set(en_funcs)),
    }


def write_dictionaries(data):
    I18N_DIR.mkdir(parents=True, exist_ok=True)
    old_zh = load_json(ZH_PATH)
    old_en = load_json(EN_PATH)
    old_zh_panel, old_en_panel = old_zh.get("panel", {}), old_en.get("panel", {})
    old_zh_raw, old_en_raw = old_zh.get("panelRaw", {}), old_en.get("panelRaw", {})

    zh_panel = {k: old_zh_panel.get(k, v) for k, v in data["zh_panel"].items()}
    en_panel = {k: old_en_panel.get(k, v) for k, v in data["en_panel"].items()}
    zh_raw = {k: old_zh_raw.get(k, v) for k, v in data["panel_raw"].items()}
    # 未接线文案的译文以前按「原文」存过一份，这里优先复用，省得重翻
    en_raw = {k: (old_en_raw.get(k) or old_en_panel.get(k) or "") for k in data["panel_raw"]}
    for key, val in old_en_raw.items():
        en_raw.setdefault(key, val)
    # 老版本的日志值被误存成了源文件路径，这里顺手洗掉
    old_log = old_zh.get("log", {})
    log = {}
    for key, value in data["log"].items():
        previous = old_log.get(key)
        if previous and not _looks_like_source_path(previous):
            log[key] = previous
        else:
            log[key] = value

    zh = {
        "_meta": {
            "language": "zh-CN",
            "note": "面板与日志的中文文案。改文案只改冒号右边的值，左边的键别动。",
            "built_from": "tools/i18n_build.py",
            "counts": {"panel": len(zh_panel), "panelRaw": len(zh_raw), "log": len(log)},
        },
        "panel": zh_panel,
        "panelRaw": zh_raw,
        "log": log,
    }
    en = {
        "_meta": {
            "language": "en",
            "note": "面板文案的英文。键与 zh.json 一致；panelRaw 留空的条目回退中文。日志不放英文。",
            "built_from": "tools/i18n_build.py",
            "counts": {"panel": len(en_panel), "panelRaw": len(en_raw)},
        },
        "panel": en_panel,
        "panelRaw": en_raw,
    }
    ZH_PATH.write_text(json.dumps(zh, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    EN_PATH.write_text(json.dumps(en, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return ZH_PATH, EN_PATH


def cmd_report():
    zh, en = load_json(ZH_PATH), load_json(EN_PATH)
    panel, raw, log = zh.get("panel", {}), zh.get("panelRaw", {}), zh.get("log", {})
    en_panel, en_raw = en.get("panel", {}), en.get("panelRaw", {})
    print(f"zh.panel {len(panel)} 条；zh.panelRaw {len(raw)} 条；zh.log {len(log)} 条")
    print(f"en.panel {len(en_panel)} 条；en.panelRaw {len(en_raw)} 条")
    empty_raw = [k for k, v in en_raw.items() if not v.strip()]
    print(f"en.panelRaw 空值 {len(empty_raw)} 条")
    leftovers = [(sec, k, m) for sec, bucket in (("panel", en_panel), ("panelRaw", en_raw))
                 for k, v in bucket.items() for m in CJK_RE.findall(strip_brands(v))]
    print(f"英文里剩下的中文片段 {len(leftovers)} 处")
    for sec, key, frag in leftovers[:40]:
        print(f"  {sec}.{key} -> {frag}")
    return 0


def cmd_check():
    problems = []
    if not ZH_PATH.exists() or not EN_PATH.exists():
        print("缺少词典文件")
        return 1
    zh, en = load_json(ZH_PATH), load_json(EN_PATH)
    panel, raw, log = zh.get("panel", {}), zh.get("panelRaw", {}), zh.get("log", {})
    en_panel, en_raw = en.get("panel", {}), en.get("panelRaw", {})
    if not panel or not log:
        problems.append("词典是空的")
    for key, value in panel.items():
        if not value:
            problems.append(f"zh.panel 空值：{key!r}")
            break
    for key in panel:
        if key not in en_panel:
            problems.append(f"en.panel 缺键：{key!r}")
            break
    for key in log:
        if key in en_panel or key in en_raw:
            problems.append(f"日志文案不该有英文：{key[:40]!r}")
            break
    for bucket in (en_panel, en_raw):
        for key, value in bucket.items():
            if has_cjk(strip_brands(value)):
                problems.append(f"英文里还有中文：{key[:40]!r} -> {value[:40]!r}")
                break
    if problems:
        print("\n".join(problems))
        return 1
    print(f"词典校验通过：panel {len(panel)}，panelRaw {len(raw)}，log {len(log)}，en {len(en_panel) + len(en_raw)}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="生成并校验面板/日志文案词典")
    parser.add_argument("--write", action="store_true", help="写入 common/i18n/*.json")
    parser.add_argument("--report", action="store_true", help="看词典现状")
    parser.add_argument("--check", action="store_true", help="校验词典")
    args = parser.parse_args(argv)

    if args.check:
        return cmd_check()
    if args.report and not args.write:
        return cmd_report()

    data = build()
    print(f"面板词典 {len(data['zh_panel'])} 条（函数条目 {len(data['fns'])} 个仍留在 panel.html）")
    print(f"未接线的面板文案 {len(data['panel_raw'])} 条；日志文案 {len(data['log'])} 条")
    if args.write:
        zh_path, en_path = write_dictionaries(data)
        print(f"已写入 {zh_path.relative_to(ROOT)} 与 {en_path.relative_to(ROOT)}")
        return cmd_report()
    return 0


if __name__ == "__main__":
    sys.exit(main())
