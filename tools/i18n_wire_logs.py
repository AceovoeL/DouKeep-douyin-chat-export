# -*- coding: utf-8 -*-
"""把日志输出接到词典：print/log 的第一个参数外面套一层 log_text(...)。

改写规则：
    print(f"[i] 已启动 {x}")           ->  print(log_text(f"[i] 已启动 {x}"))
    logger.info("[!] 下载失败: %s", e)  ->  logger.info(log_text("[!] 下载失败: %s"), e)

只包第一个参数，且只在这个参数里含中文时才动。没命中词典的字符串 log_text
原样返回，所以输出和改之前一字不差。

用法：
    python tools/i18n_wire_logs.py                     # 只统计，不改文件
    python tools/i18n_wire_logs.py --apply             # 改文件
    python tools/i18n_wire_logs.py --fix-imports       # 只把 log_text 的 import 归位到顶层
    python tools/i18n_wire_logs.py --apply --only backend/main.py
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: 只接 backend / common / extractor —— tools/ 下的脚本是直接单文件运行的，
#: 没有项目根路径垫片，套上 common 的 import 会直接崩。
TARGETS = ["backend", "common", "extractor"]
ROOT_FILES = ["extract.py", "export.py", "login.py", "scheduler.py", "start_server.py"]
SKIP = {"tools/i18n_build.py", "tools/i18n_wire_logs.py", "common/i18n/__init__.py"}

CALL_NAMES = {"print", "warn", "warnf", "echo", "say", "note", "log", "_log"}
CALL_ATTRS = {"info", "warning", "warn", "error", "exception", "debug", "critical", "log"}

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
IMPORT_LINE = "from common.i18n import log_text"
IMPORT_BYTES = IMPORT_LINE.encode()


def is_log_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in CALL_NAMES
    if isinstance(func, ast.Attribute):
        return func.attr in CALL_ATTRS
    return False


def iter_files(only: str | None = None):
    if only:
        path = (ROOT / only).resolve()
        if path.exists():
            yield path
        return
    seen = set()
    for sub in TARGETS:
        for path in sorted((ROOT / sub).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "__pycache__" in rel or rel in SKIP or rel in seen:
                continue
            seen.add(rel)
            yield path
    for name in ROOT_FILES:
        path = ROOT / name
        if path.exists() and path.relative_to(ROOT).as_posix() not in seen:
            yield path


def line_starts(data: bytes):
    starts, pos = [], 0
    for line in data.split(b"\n"):
        starts.append(pos)
        pos += len(line) + 1
    return starts


def eol_of(data: bytes) -> bytes:
    return b"\r\n" if b"\r\n" in data[:4096] else b"\n"


def parse(data: bytes):
    try:
        return ast.parse(data.decode("utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return None


def has_import(tree) -> bool:
    return any(
        isinstance(node, ast.ImportFrom) and node.module == "common.i18n"
        and any(alias.name == "log_text" for alias in node.names)
        for node in tree.body
    )


def ensure_import(path: Path) -> bool:
    """把 log_text 的 import 放到顶层 import 区末尾；返回是否改过。"""
    data = path.read_bytes()
    tree = parse(data)
    if tree is None:
        raise SystemExit(f"{path.relative_to(ROOT)}: 语法有问题，先修好再说")
    if has_import(tree):
        return False
    eol = eol_of(data)
    imports = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
    if imports:
        last = max(imports, key=lambda node: (node.end_lineno, node.end_col_offset))
        pos = line_starts(data)[last.end_lineno - 1] + last.end_col_offset
        out = data[:pos] + eol + IMPORT_BYTES + data[pos:]
    else:
        out = IMPORT_BYTES + eol + data
    path.write_bytes(out)
    return True


def collect_edits(data: bytes, tree):
    starts = line_starts(data)
    edits = []
    for node in ast.walk(tree):
        if not is_log_call(node) or not node.args:
            continue
        arg = node.args[0]
        if getattr(arg, "lineno", None) is None:
            continue
        start = starts[arg.lineno - 1] + arg.col_offset
        end = starts[arg.end_lineno - 1] + arg.end_col_offset
        segment = data[start:end].decode("utf-8", "replace")
        if not CJK_RE.search(segment) or segment.lstrip().startswith("log_text("):
            continue
        edits.append((start, end))
    return edits


def wrap_file(path: Path) -> int:
    data = path.read_bytes()
    tree = parse(data)
    if tree is None:
        raise SystemExit(f"{path.relative_to(ROOT)}: 语法有问题，先修好再说")
    edits = collect_edits(data, tree)
    if not edits:
        return 0
    out = data
    for start, end in sorted(edits, key=lambda pair: pair[0], reverse=True):
        out = out[:start] + b"log_text(" + out[start:end] + b")" + out[end:]
    path.write_bytes(out)
    return len(edits)


def fix_imports(only=None):
    changed = 0
    for path in iter_files(only):
        data = path.read_bytes()
        eol = eol_of(data)
        lines = [line for line in data.split(eol) if line.strip() != IMPORT_BYTES]
        cleaned = eol.join(lines)
        if parse(cleaned) is None:
            print(f"  跳过（语法有问题）：{path.relative_to(ROOT).as_posix()}")
            continue
        path.write_bytes(cleaned)
        if b"log_text(" not in cleaned:
            continue
        if ensure_import(path):
            changed += 1
            print(f"  {path.relative_to(ROOT).as_posix()}: import 已归位")
    print(f"整理完成：{changed} 个文件")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="把日志文案接到词典")
    parser.add_argument("--apply", action="store_true", help="真正改写文件")
    parser.add_argument("--fix-imports", action="store_true", help="只整理 import")
    parser.add_argument("--only", help="只处理这个文件（相对项目根目录）")
    args = parser.parse_args(argv)

    if args.fix_imports:
        return fix_imports(args.only)

    total_files = total_calls = 0
    for path in iter_files(args.only):
        data = path.read_bytes()
        tree = parse(data)
        if tree is None:
            print(f"  跳过（语法有问题）：{path.relative_to(ROOT).as_posix()}")
            continue
        planned = collect_edits(data, tree)
        if not planned:
            continue
        total_files += 1
        total_calls += len(planned)
        rel = path.relative_to(ROOT).as_posix()
        if args.apply:
            ensure_import(path)
            count = wrap_file(path)
            print(f"  {rel}: {count} 处")
        else:
            print(f"  {rel}: {len(planned)} 处")
    print(f"合计 {total_files} 个文件、{total_calls} 处日志调用")
    if not args.apply:
        print("（只是统计，加 --apply 才改文件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
