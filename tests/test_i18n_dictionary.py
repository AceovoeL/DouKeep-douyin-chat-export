# -*- coding: utf-8 -*-
"""词典文件的结构与加载行为。"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from common import i18n
from tools.i18n_build import BRAND_WORDS

ROOT = Path(__file__).resolve().parents[1]
ZH = ROOT / "common" / "i18n" / "zh.json"
EN = ROOT / "common" / "i18n" / "en.json"
CJK = re.compile(r"[\u3400-\u9fff]")


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _no_cjk(text: str) -> bool:
    for word in BRAND_WORDS:
        text = text.replace(word, "")
    return not CJK.search(text)


@pytest.fixture(autouse=True)
def _fresh_dictionary():
    i18n.reload()
    i18n.set_language("zh")
    yield
    i18n.set_language("zh")
    i18n.reload()


def test_dictionary_files_exist():
    assert ZH.exists(), "缺少 common/i18n/zh.json"
    assert EN.exists(), "缺少 common/i18n/en.json"


def test_sections_are_filled():
    zh = _load(ZH)
    assert len(zh["panel"]) > 100, "面板词典太少了，是不是抽取跑空了"
    assert len(zh["log"]) > 100, "日志词典太少了"
    assert zh["panelRaw"], "未接线的面板文案没抽到"


def test_panel_has_english_for_every_key():
    zh_panel = _load(ZH)["panel"]
    en_panel = _load(EN)["panel"]
    missing = [key for key in zh_panel if key not in en_panel]
    assert not missing, f"en.json 缺 {len(missing)} 个键，例如 {missing[:3]}"
    bad = [key for key, val in en_panel.items() if not val.strip() or not _no_cjk(val)]
    assert not bad, f"en.panel 有 {len(bad)} 条不合格，例如 {bad[:3]}"


def test_raw_panel_text_is_bilingual():
    zh_raw = _load(ZH)["panelRaw"]
    en_raw = _load(EN)["panelRaw"]
    for key in zh_raw:
        assert CJK.search(key), f"未接线的文案键里没有中文：{key!r}"
        assert en_raw.get(key), f"未接线文案缺英文：{key!r}"
        assert _no_cjk(en_raw[key]), f"英文里还有中文：{key!r}"


def test_log_is_chinese_only():
    zh = _load(ZH)
    en_panel = _load(EN)["panel"]
    en_raw = _load(EN)["panelRaw"]
    leaked = [key for key in zh["log"] if key in en_panel or key in en_raw]
    assert not leaked, f"日志文案混进英文词典 {len(leaked)} 条，例如 {leaked[:3]}"


def test_panel_text_switches_language():
    zh_panel = _load(ZH)["panel"]
    en_panel = _load(EN)["panel"]
    key = next(k for k in zh_panel if en_panel.get(k))
    assert i18n.panel_text(key) == zh_panel[key]
    i18n.set_language("en")
    assert i18n.panel_text(key) == en_panel[key]


def test_log_text_ignores_language():
    log = _load(ZH)["log"]
    sample = next(iter(log))
    i18n.set_language("en")
    assert i18n.log_text(sample) == log[sample]


def test_unknown_text_falls_back():
    assert i18n.panel_text("noSuchKey") == "noSuchKey"
    assert i18n.panel_raw("词典里没有这句话") == "词典里没有这句话"
    assert i18n.log_text("词典里没有这句日志") == "词典里没有这句日志"


def test_broken_dictionary_does_not_crash(monkeypatch, tmp_path):
    """词典坏掉时回退原文，别把界面带崩。"""
    bad = tmp_path / "zh.json"
    bad.write_text("{ 不是 JSON", encoding="utf-8")
    monkeypatch.setattr(i18n, "_ZH_PATH", bad)
    i18n.reload()
    assert i18n.panel_text("navOverview") == "navOverview"
    assert i18n.log_text("[i] 已启动") == "[i] 已启动"

# ── 接线：面板走 /panel/i18n.js，日志走 log_text ──────────────────

def test_panel_endpoint_serves_dictionary():
    from fastapi.testclient import TestClient
    import backend.main as main

    client = TestClient(main.app)
    response = client.get("/panel/i18n.js")
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]
    body = response.text
    assert body.startswith("window.__PANEL_I18N__")
    assert '"zh"' in body and '"en"' in body
    assert "navOverview" in body


def test_panel_page_loads_dictionary():
    html = (ROOT / "backend" / "panel" / "static" / "panel.html").read_text(encoding="utf-8")
    assert '<script src="/panel/i18n.js"></script>' in html
    assert "window.__PANEL_I18N__" in html


def test_log_text_translates_template(monkeypatch):
    """带占位符的日志：先反解变量，再套改过的文案。"""
    fake = {"log": {"共 {n} 条": "Total {n} records", "[i] 已启动 {x}": "[i] Started {x}"}}
    monkeypatch.setattr(i18n, "_zh", lambda: fake)
    i18n._log_patterns.cache_clear()
    assert i18n.log_text("共 12 条") == "Total 12 records"
    assert i18n.log_text("[i] 已启动 爬虫") == "[i] Started 爬虫"
    assert i18n.log_text("没人认领的一句话") == "没人认领的一句话"


def test_log_text_keeps_unmatched_lines(monkeypatch):
    fake = {"log": {"共 {n} 条": "Total {n} records"}}
    monkeypatch.setattr(i18n, "_zh", lambda: fake)
    i18n._log_patterns.cache_clear()
    assert i18n.log_text("共 3 个文件、9 处调用") == "共 3 个文件、9 处调用"


def test_log_calls_are_wired():
    """抽查几个文件：日志调用确实套了 log_text。"""
    for rel, minimum in (
        ("extractor/web_scraper.py", 50),
        ("extractor/exporter.py", 5),
        ("backend/control_panel.py", 5),
    ):
        source = (ROOT / rel).read_text(encoding="utf-8")
        assert "log_text(" in source, f"{rel} 没接词典"
        assert source.count("log_text(") >= minimum, f"{rel} 接线数量不对"
        assert "from common.i18n import log_text" in source, f"{rel} 少了 import"

def test_dictionary_hot_reload(monkeypatch, tmp_path):
    """改了词典文件、只刷新不重启，也要读到新值。"""
    import os
    import time

    zh = tmp_path / "zh.json"
    en = tmp_path / "en.json"
    zh.write_text(json.dumps({"panel": {"navOverview": "旧"}, "panelRaw": {}, "log": {}}, ensure_ascii=False), encoding="utf-8")
    en.write_text(json.dumps({"panel": {"navOverview": "Old"}}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(i18n, "_ZH_PATH", zh)
    monkeypatch.setattr(i18n, "_EN_PATH", en)
    i18n.reload()
    assert i18n.panel_text("navOverview") == "旧"

    zh.write_text(json.dumps({"panel": {"navOverview": "新"}, "panelRaw": {}, "log": {}}, ensure_ascii=False), encoding="utf-8")
    os.utime(zh, (time.time() + 5, time.time() + 5))
    monkeypatch.setattr(i18n, "_last_check", 0.0)
    assert i18n.panel_text("navOverview") == "新"


