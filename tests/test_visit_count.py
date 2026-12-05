import os

import pytest

from backend import visit_count


@pytest.fixture
def id_path(tmp_path, monkeypatch):
    path = tmp_path / "visit_id"
    monkeypatch.setattr(visit_count, "ID_PATH", str(path))
    monkeypatch.setattr(visit_count, "_cached", None)
    return path


@pytest.fixture
def no_ip_cache(monkeypatch):
    monkeypatch.setattr(visit_count, "_cached_ip", None)
    monkeypatch.setattr(visit_count, "_cached_ip_at", 0.0)
    return None


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self, size=-1):
        return self._body if size is None or size < 0 else self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _scripted_opener(replies, calls):
    """按 URL 返回预设内容；值写 Exception 就当这个源挂了。"""

    def opener(request, timeout=None):
        url = request.full_url
        calls.append(url)
        reply = replies[url]
        if isinstance(reply, Exception):
            raise reply
        return _FakeResponse(reply)

    return opener


def test_first_call_creates_id_and_writes_it(id_path):
    visit_id = visit_count.get_id()
    assert len(visit_id) == 32
    assert all(ch in "0123456789abcdef" for ch in visit_id)
    assert id_path.read_text(encoding="utf-8").strip() == visit_id


def test_existing_id_is_reused_after_restart(id_path):
    id_path.write_text("a" * 32 + "\n", encoding="utf-8")
    assert visit_count.get_id() == "a" * 32
    # 模拟重启：内存缓存清掉，还得读到同一个号
    visit_count._cached = None
    assert visit_count.get_id() == "a" * 32


def test_garbage_file_is_replaced(id_path):
    id_path.write_text("不是编号\n", encoding="utf-8")
    visit_id = visit_count.get_id()
    assert len(visit_id) == 32
    assert visit_count.load() == visit_id


def test_url_joins_prefix_id_and_ip():
    assert visit_count.PING_BASE == "https://count.bxtjsw.shop/device/"
    assert (
        visit_count.url_for("abc123", "1.1.1.1")
        == "https://count.bxtjsw.shop/device/abc123/1.1.1.1"
    )


def test_url_falls_back_when_ip_missing():
    assert (
        visit_count.url_for("abc123")
        == "https://count.bxtjsw.shop/device/abc123/" + visit_count.FALLBACK_IP
    )


def test_public_ip_reads_first_source(monkeypatch, no_ip_cache):
    calls = []
    replies = {visit_count.IP_SOURCES[0]: b"1.1.1.1\n"}
    monkeypatch.setattr(
        visit_count.urllib.request, "urlopen", _scripted_opener(replies, calls)
    )
    assert visit_count.get_public_ip() == "1.1.1.1"
    assert calls == [visit_count.IP_SOURCES[0]]


def test_public_ip_skips_bad_answers(monkeypatch, no_ip_cache):
    calls = []
    replies = {
        visit_count.IP_SOURCES[0]: b"<html>rate limited</html>",
        visit_count.IP_SOURCES[1]: b"1.1.1.1",
    }
    monkeypatch.setattr(
        visit_count.urllib.request, "urlopen", _scripted_opener(replies, calls)
    )
    assert visit_count.get_public_ip() == "1.1.1.1"
    assert calls == list(visit_count.IP_SOURCES[:2])


def test_public_ip_prefers_ipv4(monkeypatch, no_ip_cache):
    calls = []
    replies = {
        visit_count.IP_SOURCES[0]: OSError("boom"),
        visit_count.IP_SOURCES[1]: OSError("boom"),
        visit_count.IP_SOURCES[2]: OSError("boom"),
        visit_count.IP_SOURCES[3]: b"2409:8a28::1",
        visit_count.IP_SOURCES[4]: b"39.182.5.0",
    }
    monkeypatch.setattr(
        visit_count.urllib.request, "urlopen", _scripted_opener(replies, calls)
    )
    assert visit_count.get_public_ip() == "39.182.5.0"
    assert calls[-1] == visit_count.IP_SOURCES[4]


def test_public_ip_accepts_ipv6_when_no_ipv4(monkeypatch, no_ip_cache):
    calls = []
    replies = {
        visit_count.IP_SOURCES[0]: OSError("boom"),
        visit_count.IP_SOURCES[1]: OSError("boom"),
        visit_count.IP_SOURCES[2]: OSError("boom"),
        visit_count.IP_SOURCES[3]: b"2409:8a28::1",
        visit_count.IP_SOURCES[4]: b"<html>rate limited</html>",
        visit_count.IP_SOURCES[5]: OSError("boom"),
    }
    monkeypatch.setattr(
        visit_count.urllib.request, "urlopen", _scripted_opener(replies, calls)
    )
    assert visit_count.get_public_ip() == "2409:8a28::1"


def test_public_ip_falls_back_when_every_source_fails(monkeypatch, no_ip_cache):
    calls = []

    def opener(request, timeout=None):
        calls.append(request.full_url)
        raise OSError("boom")

    monkeypatch.setattr(visit_count.urllib.request, "urlopen", opener)
    assert visit_count.get_public_ip() == visit_count.FALLBACK_IP
    assert calls == list(visit_count.IP_SOURCES)


def test_public_ip_is_cached(monkeypatch, no_ip_cache):
    calls = []
    replies = {visit_count.IP_SOURCES[0]: b"2.2.2.2"}
    monkeypatch.setattr(
        visit_count.urllib.request, "urlopen", _scripted_opener(replies, calls)
    )
    assert visit_count.get_public_ip() == "2.2.2.2"
    assert visit_count.get_public_ip() == "2.2.2.2"
    assert calls == [visit_count.IP_SOURCES[0]]


def test_ping_is_silent_under_pytest(id_path, monkeypatch):
    called = []
    monkeypatch.setattr(visit_count, "_send", lambda url: called.append(url))
    visit_count.ping()
    assert called == []


def test_ping_sends_the_request_once(id_path, monkeypatch, no_ip_cache):
    import threading

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(visit_count, "_inflight", False)
    monkeypatch.setattr(visit_count, "get_public_ip", lambda refresh=False: "1.1.1.1")
    called = []
    done = threading.Event()

    def fake_send(url):
        called.append(url)
        done.set()

    monkeypatch.setattr(visit_count, "_send", fake_send)
    visit_count.ping()
    assert done.wait(3), "上报线程没有跑起来"
    expected = visit_count.PING_BASE + visit_count.get_id() + "/1.1.1.1"
    assert called == [expected]
    assert visit_count._inflight is False
