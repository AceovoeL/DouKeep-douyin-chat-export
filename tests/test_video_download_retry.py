"""视频和实况图的「一次就下完」保证。

用户 2026-12-12 反馈：下载历史图片或视频时，同一条会「这次失败、下一次才成功」。
这里的用例钉住两件事：

* 连接被掐断、读到一半断开时，_download 自己会重试，不会一次失败就记成永久失败；
* 整轮跑完还有断线的，会拿同一批签名地址再补一次，不用用户再点一遍。

（签名真正过期的 403 仍然只试一次：那是重试一百次也没用的那种。）
"""
import asyncio
import http.client
import urllib.error

import pytest

from extractor import video_downloader as vd

URL = "https://example.test/v.mp4"


def _no_backoff(monkeypatch):
    """重试不要真等。"""
    monkeypatch.setattr(vd.net_retry, "backoff", lambda *a, **k: 0)


def test_download_retries_after_a_half_read(monkeypatch):
    _no_backoff(monkeypatch)
    calls = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def read(self):
            return b"OK"

    def flaky(req, timeout=60):
        calls.append(timeout)
        if len(calls) == 1:
            raise http.client.IncompleteRead(b"half", 10)
        return FakeResp()

    monkeypatch.setattr(vd.urllib.request, "urlopen", flaky)

    assert vd._download(URL) == b"OK"
    assert len(calls) == 2


def test_download_gives_up_on_expired_link(monkeypatch):
    _no_backoff(monkeypatch)
    calls = []

    def forbidden(req, timeout=60):
        calls.append(1)
        raise urllib.error.HTTPError(URL, 403, "Forbidden", {}, None)

    monkeypatch.setattr(vd.urllib.request, "urlopen", forbidden)

    with pytest.raises(urllib.error.HTTPError):
        vd._download(URL)
    assert len(calls) == 1


def test_transient_failure_is_retried_in_the_same_run(tmp_path, monkeypatch):
    """整轮末尾补跑：第一次断线，这一轮内就补上，不用再点一次「下载历史视频」。"""
    _no_backoff(monkeypatch)
    monkeypatch.setattr(vd, "VIDEOS_DIR", str(tmp_path))

    async def fake_resolve(page, tkeys):
        return {tkey: URL for tkey in tkeys}

    monkeypatch.setattr(vd, "_resolve_batch", fake_resolve)

    calls = []

    def flaky_download(url, timeout=60):
        calls.append(url)
        if len(calls) == 1:
            raise ConnectionResetError(10054, "reset")
        return b"ciphertext"

    def fake_process(enc, skey, out_abs):
        with open(out_abs, "wb") as handle:
            handle.write(b"x" * 16)
        return 16

    monkeypatch.setattr(vd, "_download", flaky_download)
    monkeypatch.setattr(vd, "_process_one", fake_process)

    jobs = [{"file_id": "123", "tkey": "t1", "skey": "00",
             "msg_id": "srv_123", "kind": "video"}]
    result = asyncio.run(vd.save_cenc_jobs(None, jobs))

    assert result["ok"] == 1 and result["fail"] == 0
    assert len(calls) == 2
