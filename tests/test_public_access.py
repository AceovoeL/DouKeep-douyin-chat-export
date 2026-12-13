"""「公网访问」（backend/cloudflared.py 与面板接口）的行为测试。

真实域名、真实隧道 ID、真实账号信息都不进仓库 —— 这里用的是 example.com 这类占位域名。
"""
import base64
import json
import os
import pathlib
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

import common.paths as paths
from backend import cloudflared as cf
from common import access

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PANEL_HTML = os.path.join(ROOT, "backend", "panel", "static", "panel.html")


@pytest.fixture
def cfg_file(tmp_path, monkeypatch):
    """把配置指到临时文件，并把下载目录也挪到临时目录（别碰真实项目）。

    ``CONFIG_FILE`` / ``PID_FILE`` 是模块加载时按 paths 算好的常量，光改 paths 挪不动它们 ——
    不一起改的话，``write_config`` 和 ``start_tunnel`` 会真的往项目 ``config/cloudflared/``
    里写（之前就留下过 config.yml 和 tunnel.pid）。
    """
    path = tmp_path / "panel_config.json"
    monkeypatch.setattr(paths, "CONFIG_PATH", str(path))
    monkeypatch.setattr(paths, "CLOUDFLARED_DIR", str(tmp_path / "cloudflared"))
    monkeypatch.setattr(paths, "CLOUDFLARED_LOG", str(tmp_path / "cloudflared.log"))
    monkeypatch.setattr(cf, "CONFIG_FILE", str(tmp_path / "cloudflared" / "config.yml"))
    monkeypatch.setattr(cf, "PID_FILE", str(tmp_path / "cloudflared" / "tunnel.pid"))
    access.invalidate_cache()
    cf.JOB.reset()
    cf.UPDATE_JOB.reset()
    cf.invalidate_version_cache()
    cf.invalidate_latest_cache()
    yield path
    access.invalidate_cache()
    cf.JOB.reset()
    cf.UPDATE_JOB.reset()
    cf.invalidate_version_cache()
    cf.invalidate_latest_cache()


@pytest.fixture
def client(cfg_file):
    import backend.main as main

    return TestClient(main.app)


def write_cfg(cfg_file, data: dict) -> None:
    cfg_file.write_text(json.dumps(data), encoding="utf-8")
    access.invalidate_cache()


def lan_on_with_password(cfg_file) -> None:
    write_cfg(cfg_file, {"lan_access": True,
                         "lan_password_hash": access.hash_password("pw")})


# ── 域名校验 ──

@pytest.mark.parametrize("value,expected", [
    ("example.com", "example.com"),
    ("  Chat.Example.COM  ", "chat.example.com"),
    ("https://example.com", "example.com"),
    ("http://chat.example.com/", "chat.example.com"),
    ("my-chat.example.co.uk", "my-chat.example.co.uk"),
])
def test_normalize_domain_accepts(value, expected):
    assert cf.normalize_domain(value) == expected


@pytest.mark.parametrize("value", [
    "", "example", "example.com/panel", "https://example.com/panel",
    "example.com:8000", "exa mple.com", "127.0.0.1", "-bad.example.com",
    "example..com", "http://", "*",
])
def test_normalize_domain_rejects(value):
    with pytest.raises(cf.TunnelError) as err:
        cf.normalize_domain(value)
    assert err.value.code == "bad_domain"


# ── 前置条件与访问密码 ──

def test_public_ready_only_requires_lan(cfg_file):
    """挂载只要求先开局域网；没设访问密码不硬拦 —— 面板会红字警告 + 二次确认。

    用户明确要过这个规矩：**给警告、由他确认**，程序不替他关掉公网、也不替他拦住挂载。
    """
    write_cfg(cfg_file, {})
    assert access.public_ready() == (False, "lan_off")
    write_cfg(cfg_file, {"lan_access": True})
    assert access.public_ready() == (True, "")
    lan_on_with_password(cfg_file)
    assert access.public_ready() == (True, "")


def test_password_lock_applies_to_public_access_too(cfg_file):
    """只开公网（没开局域网）时那道锁也要生效 —— 面板上两把锁其实是同一把。"""
    write_cfg(cfg_file, {"public_access": {"enabled": True, "domain": "example.com"},
                         "lan_password_hash": access.hash_password("pw")})
    assert access.open_to_outsiders() is True
    assert access.password_required() is True


def test_public_urls_need_a_domain(cfg_file):
    write_cfg(cfg_file, {})
    assert access.public_urls() == {}
    access.set_public_access(domain="example.com")
    assert access.public_urls() == {"panel": "https://example.com/panel",
                                    "viewer": "https://example.com"}


def test_public_settings_survive_disable(cfg_file):
    write_cfg(cfg_file, {})
    access.set_public_access(enabled=True, domain="example.com", tunnel="doukeep")
    access.set_public_access(enabled=False)
    assert access.public_enabled() is False
    assert access.public_domain() == "example.com"          # 域名留着
    assert access.public_tunnel_name() == "doukeep"


# ── 程序文件 ──

def test_binary_name_follows_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(cf.platform, "machine", lambda: "AMD64")
    assert cf.binary_name() == "cloudflared-windows-amd64.exe"
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(cf.platform, "machine", lambda: "aarch64")
    assert cf.binary_name() == "cloudflared-linux-arm64"


def test_binary_path_ignores_a_truncated_download(cfg_file, monkeypatch):
    os.makedirs(paths.CLOUDFLARED_DIR, exist_ok=True)
    local = os.path.join(paths.CLOUDFLARED_DIR, cf.binary_name())
    with open(local, "wb") as handle:
        handle.write(b"not really cloudflared")
    monkeypatch.setattr(cf.shutil, "which", lambda name: "/usr/bin/cloudflared")
    assert cf.binary_path() == "/usr/bin/cloudflared"       # 半截文件不当成有


def test_download_reports_progress_and_resumes(cfg_file, monkeypatch):
    payload = b"x" * (cf._MIN_BINARY_SIZE + 10)
    seen = []

    class _Response:
        status = 206
        headers = {"Content-Length": str(len(payload))}

        def __init__(self):
            self._sent = False

        def read(self, size):
            if self._sent:
                return b""
            self._sent = True
            return payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["range"] = request.headers.get("Range")
        return _Response()

    # 先放一个半截文件，看它是不是带着 Range 去续传
    os.makedirs(paths.CLOUDFLARED_DIR, exist_ok=True)
    with open(cf._partial_path(), "wb") as handle:
        handle.write(b"y" * 1024)
    monkeypatch.setattr(cf.urllib.request, "urlopen", fake_urlopen)
    result = cf.download_binary(progress=lambda got, total: seen.append((got, total)))

    assert captured["range"] == "bytes=1024-"
    assert seen and seen[-1][0] == 1024 + len(payload)
    assert os.path.isfile(result) and os.path.getsize(result) == 1024 + len(payload)
    assert not os.path.exists(cf._partial_path())           # .part 已经改名


def test_download_rejects_a_tiny_response(cfg_file, monkeypatch):
    class _Response:
        status = 200
        headers = {"Content-Length": "5"}

        def read(self, size):
            return b"" if getattr(self, "_done", False) else self._set()

        def _set(self):
            self._done = True
            return b"hello"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cf.urllib.request, "urlopen", lambda req, timeout=None: _Response())
    with pytest.raises(cf.TunnelError) as err:
        cf.download_binary()
    assert err.value.code == "download_failed"
    assert not os.path.exists(cf._partial_path())           # 坏文件不留下


def test_download_can_be_cancelled(cfg_file, monkeypatch):
    """下到一半被叫停：立刻收手，没下完的 .part 删掉（不留断点续传）。"""
    state = {"chunks": 0}

    class _Response:
        status = 200
        headers = {}

        def read(self, size):
            state["chunks"] += 1
            return b"z" * size

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cf.urllib.request, "urlopen", lambda req, timeout=None: _Response())
    monkeypatch.setattr(cf, "cached_latest_digest", lambda: "")
    monkeypatch.setattr(cf, "latest_version", lambda **kwargs: "")
    # 写完第一块之后才叫停：循环下一次就该退出（而不是再拖一整块）
    with pytest.raises(cf.TunnelError) as err:
        cf.download_binary(cancelled=lambda: state["chunks"] > 0)
    assert err.value.code == "cancelled"
    assert not os.path.exists(cf._partial_path())


def test_cancel_breaks_a_stalled_download_immediately(cfg_file, monkeypatch):
    """点了停止：卡住的网络读取要被立刻掐断，没下完的 .part 也不留。"""
    state = {"started": threading.Event(), "closed": False}

    class _StalledResponse:
        status = 200
        headers = {}

        def read1(self, size):
            state["started"].set()
            while not state["closed"]:          # 模拟网速极慢、一块数据都还没到
                time.sleep(0.01)
            raise ValueError("read of closed file")

        def close(self):
            state["closed"] = True

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cf.urllib.request, "urlopen",
                        lambda req, timeout=None: _StalledResponse())
    monkeypatch.setattr(cf, "cached_latest_digest", lambda: "")
    monkeypatch.setattr(cf, "latest_version", lambda **kwargs: "")
    result = {}

    def worker():
        try:
            cf.download_binary(cancelled=lambda: state["closed"])
        except cf.TunnelError as exc:
            result["code"] = exc.code

    thread = threading.Thread(target=worker)
    thread.start()
    assert state["started"].wait(2), "下载没有开始"
    began = time.monotonic()
    cf.abort_download()                      # 等价于面板上点了「停止」
    thread.join(5)
    assert not thread.is_alive(), "停止没有立刻生效"
    assert time.monotonic() - began < 2
    assert result.get("code") == "cancelled"
    assert not os.path.exists(cf._partial_path())


def test_cancel_update_drops_a_stale_partial_file(cfg_file, monkeypatch):
    """在「检查」阶段点停止：上次留下的半截文件也不该继续留着续传。"""
    monkeypatch.setattr(cf, "mount_status", lambda: {})
    os.makedirs(paths.CLOUDFLARED_DIR, exist_ok=True)
    with open(cf._partial_path(), "wb") as handle:
        handle.write(b"y" * 1024)
    cf.cancel_update()
    assert not os.path.exists(cf._partial_path())


# ── 挂载流程 ──

@pytest.fixture
def fake_tunnel(monkeypatch):
    """把真正会碰网络的步骤都换掉，只留流程编排本身。"""
    calls = {"dns": [], "config": [], "started": [], "stopped": 0}

    monkeypatch.setattr(cf, "ensure_binary", lambda progress=None, cancelled=None: "cf")
    monkeypatch.setattr(cf, "logged_in", lambda: True)
    monkeypatch.setattr(cf.paths, "CONFIG_DIR", paths.CONFIG_DIR)
    monkeypatch.setattr(cf, "ensure_tunnel", lambda name: "tunnel-uuid-0001")
    monkeypatch.setattr(cf, "write_config",
                        lambda uuid, domain: calls["config"].append((uuid, domain)) or "config.yml")

    def fake_route(name, domain, *, overwrite=False):
        calls["dns"].append((name, domain, overwrite))
        return True, "ok"

    monkeypatch.setattr(cf, "route_dns", fake_route)
    monkeypatch.setattr(cf, "start_tunnel", lambda name: calls["started"].append(name) or 4242)
    monkeypatch.setattr(cf, "stop_tunnel", lambda: calls.__setitem__("stopped", calls["stopped"] + 1))
    monkeypatch.setattr(cf, "tunnel_running", lambda: False)
    monkeypatch.setattr(cf, "wait_connected", lambda offset=0, timeout=0, cancelled=None: True)
    monkeypatch.setattr(cf, "verify_public_url", lambda domain, timeout=0: True)
    return calls


def _run_flow(domain="example.com"):
    cf.JOB.start(domain)
    thread = cf.JOB._thread
    if thread:
        thread.join(timeout=10)
    return cf.JOB.snapshot()


def test_mount_flow_succeeds(cfg_file, fake_tunnel):
    lan_on_with_password(cfg_file)
    snapshot = _run_flow()
    assert snapshot["state"] == "done", snapshot
    assert all(state == "done" for state in snapshot["steps"].values())
    assert fake_tunnel["config"] == [("tunnel-uuid-0001", "example.com")]
    assert fake_tunnel["started"] == [access.PUBLIC_TUNNEL_NAME]
    assert access.public_enabled() is True
    assert access.public_domain() == "example.com"


def test_mount_keeps_a_readable_live_log(cfg_file, fake_tunnel):
    """挂载过程要留一份能读的实时日志（弹窗里滚动显示的就是它）。"""
    lan_on_with_password(cfg_file)
    snapshot = _run_flow()
    log = "\n".join(snapshot["log"])
    assert "开始挂载" in log and "example.com" in log
    assert "— 创建隧道 —" in log and "隧道就绪" in log          # 步骤提示 + 结果
    assert "挂载完成" in log
    assert len(snapshot["log"]) <= cf._JOB_LOG_MAX


def test_mount_keeps_going_when_the_dns_record_already_exists(cfg_file, fake_tunnel, monkeypatch):
    lan_on_with_password(cfg_file)
    monkeypatch.setattr(cf, "route_dns",
                        lambda name, domain, *, overwrite=False:
                        (False, "record with that name already exists"))
    snapshot = _run_flow()
    assert snapshot["state"] == "done"
    assert snapshot["warning"] == "dns_exists"
    assert snapshot["steps"]["dns"] == "done"


def test_mount_fails_when_the_tunnel_never_connects(cfg_file, fake_tunnel, monkeypatch):
    lan_on_with_password(cfg_file)
    monkeypatch.setattr(cf, "wait_connected", lambda offset=0, timeout=0, cancelled=None: False)
    snapshot = _run_flow()
    assert snapshot["state"] == "error"
    assert snapshot["error"] == "start_failed"
    assert snapshot["steps"]["start"] == "error"
    assert access.public_enabled() is False            # 没挂上就别写「开着」


def test_mount_warns_when_the_domain_does_not_come_back(cfg_file, fake_tunnel, monkeypatch):
    lan_on_with_password(cfg_file)
    monkeypatch.setattr(cf, "verify_public_url", lambda domain, timeout=0: False)
    monkeypatch.setattr(cf.time, "sleep", lambda seconds: None)
    snapshot = _run_flow()
    assert snapshot["state"] == "done"
    assert snapshot["warning"] == "verify_failed"


def test_mount_asks_for_browser_authorization_when_not_logged_in(cfg_file, fake_tunnel, monkeypatch):
    lan_on_with_password(cfg_file)
    monkeypatch.setattr(cf, "logged_in", lambda: False)

    class _Session:
        url = "https://dash.cloudflare.com/authorize?token=placeholder"

        def start(self):
            pass

        def wait(self, timeout=0, cancelled=None):
            return True

        def stop(self):
            pass

    monkeypatch.setattr(cf, "LoginSession", _Session)
    snapshot = _run_flow()
    assert snapshot["state"] == "done"
    assert snapshot["steps"]["auth"] == "done"


def test_start_mount_refuses_without_lan_access(cfg_file):
    write_cfg(cfg_file, {})
    ok, status = cf.start_mount("example.com")
    assert ok is False
    assert status["job"]["error"] == "lan_off"
    assert status["ready"] is False


def test_mount_status_shape(cfg_file, fake_tunnel):
    lan_on_with_password(cfg_file)
    access.set_public_access(enabled=True, domain="example.com")
    status = cf.mount_status()
    assert status["enabled"] is True
    assert status["urls"]["viewer"] == "https://example.com"
    assert set(status["job"]["steps"]) == set(cf.STEPS)
    assert status["has_password"] is True        # 这个用例里已经设过访问密码
    assert status["binary"] is False             # 临时目录里没有下载好的程序


def test_disable_stops_the_tunnel_but_keeps_the_domain(cfg_file, fake_tunnel):
    lan_on_with_password(cfg_file)
    access.set_public_access(enabled=True, domain="example.com")
    status = cf.disable_public()
    assert fake_tunnel["stopped"] >= 1
    assert status["enabled"] is False
    assert status["domain"] == "example.com"


# ── 面板接口 ──

def test_public_status_endpoint(client, cfg_file):
    lan_on_with_password(cfg_file)
    payload = client.get("/panel/api/public").json()["payload"]
    assert payload["ready"] is True
    assert payload["enabled"] is False
    assert payload["job"]["state"] == "idle"


def test_mount_endpoint_rejects_a_bad_domain(client, cfg_file):
    lan_on_with_password(cfg_file)
    r = client.post("/panel/api/public/mount", json={"domain": "http://bad domain"})
    assert r.status_code == 400
    assert r.json()["error"] == "bad_domain"


def test_mount_without_a_password_is_flagged_for_the_panel(client, cfg_file, fake_tunnel):
    """没设访问密码也能挂（面板负责红字警告 + 二次确认），状态里如实报「没有密码」。"""
    write_cfg(cfg_file, {"lan_access": True})
    body = client.post("/panel/api/public/mount", json={"domain": "example.com"}).json()
    assert body["ok"] is True
    assert body["payload"]["has_password"] is False
    cf.JOB.cancel()


def test_status_reports_whether_a_password_is_set(client, cfg_file):
    write_cfg(cfg_file, {"lan_access": True})
    assert client.get("/panel/api/public").json()["payload"]["has_password"] is False
    access.set_password("pw")
    assert client.get("/panel/api/public").json()["payload"]["has_password"] is True


def test_panel_warns_with_red_bold_before_mounting_without_a_password():
    """面板接线：没密码时红字警告 + 挂载前要过一次风险确认（警告归警告，不拦着他挂）。"""
    html = open(PANEL_HTML, encoding="utf-8").read()
    assert "pubNoPasswordWarn" in html and "pubRiskConfirm" in html
    assert 'class="risk-strong"' in html and ".risk-strong" in html
    assert "messageHtmlKey" in html, "风险正文是带标签的，确认框要能按 HTML 渲染"
    assert "publicRiskConfirm({ titleKey: 'pubRiskConfirmTitle'" in html


def test_panel_asks_before_clearing_the_password_under_public_access():
    """面板接线：公网开着时清密码，先问一句（正文说清楚「清除后谁都不用密码就能进」）。"""
    html = open(PANEL_HTML, encoding="utf-8").read()
    assert "pubClearPasswordTitle" in html and "pubClearPassword" in html
    assert "if (lanAccess && lanAccess.public_on)" in html
    assert "clearLanPassword" in html
    assert "任何知道域名的人都能" in html and "anyone who knows this domain can" in html


def test_panel_does_not_leave_the_mount_button_dead():
    """挂载中关掉弹窗之后，按钮还得能用 —— 这里钉住三处接线：

    1. 挂载中不把「挂载到公网」变灰，改成能点的「查看挂载进度」；
    2. 关弹窗时若后台还在挂，**继续轮询**（停了页面里那份状态会永远停在「进行中」，
       按钮跟着一直是灰的，只能刷新页面）；
    3. 进度那一屏的「取消挂载」要真的取消，不是单纯关弹窗。
    """
    html = open(PANEL_HTML, encoding="utf-8").read()
    assert "btn.disabled = busy ? false : !d.ready;" in html
    assert "pubViewProgress" in html
    assert "const running = ((publicState || {}).job || {}).state === 'running';" in html
    assert "? cancelPublicMount() : closePublicModal()" in html


def test_panel_shows_the_mount_log_inside_the_modal():
    """挂载弹窗里也要有实时日志（和「日志 → 公网挂载」同一批输出）。"""
    html = open(PANEL_HTML, encoding="utf-8").read()
    assert 'id="publicJobLog"' in html and "publicLogHint" in html
    assert "function renderPublicJobLog" in html
    assert "(job && job.log) || []" in html
    assert "box.scrollTop = box.scrollHeight" in html            # 跟着滚到最新一行
    assert "state === 'error'" in html                           # 失败时也把日志留着


def test_cloudflared_never_gets_a_visible_window():
    """cloudflared 一律以无可见窗口的形式跑。

    Windows 上：一次性命令不给它控制台（CREATE_NO_WINDOW）、常驻隧道用
    DETACHED_PROCESS（照样没有窗口，而且面板重启不会把它带走）；两种都再叠一层
    STARTUPINFO 的 SW_HIDE 兜底。POSIX 上不弹窗是天然行为。
    """
    flags = cf._hidden_flags()
    detached = cf._hidden_flags(detached=True)
    if os.name == "nt":
        assert flags["creationflags"] == cf.subprocess.CREATE_NO_WINDOW
        assert detached["creationflags"] & cf.subprocess.DETACHED_PROCESS
        assert detached["creationflags"] & cf.subprocess.CREATE_NEW_PROCESS_GROUP
        assert flags["startupinfo"].wShowWindow == cf.subprocess.SW_HIDE
        assert detached["startupinfo"].wShowWindow == cf.subprocess.SW_HIDE
        assert flags["startupinfo"].dwFlags & cf.subprocess.STARTF_USESHOWWINDOW
    else:
        assert flags == {}
        assert detached == {"start_new_session": True}


def test_tunnel_log_gets_a_timezone_header(cfg_file, tmp_path, monkeypatch):
    """那份日志的行首是**世界时**（cloudflared 的规矩）：文件开头写一句说明。

    不写的话用户拿它跟自己的钟一对，会以为时间差了 8 小时、日志坏了。说明只在文件还空着
    的时候写一次，之后一直往后追加。
    """
    logs = tmp_path / "logs"
    monkeypatch.setattr(paths, "LOG_DIR", str(logs))
    log = logs / "cloudflared.log"
    monkeypatch.setattr(paths, "CLOUDFLARED_LOG", str(log))

    cf._append_tunnel_log("[panel]", "第一行")
    text = log.read_text(encoding="utf-8")
    assert "世界时" in text.splitlines()[0]
    assert "第一行" in text

    cf._append_tunnel_log("[panel]", "第二行")
    assert log.read_text(encoding="utf-8").count("世界时") == 1     # 不重复写


def test_one_shot_commands_are_recorded_in_the_tunnel_log(cfg_file, monkeypatch, tmp_path):
    """面板跑的那些命令（建隧道 / 建解析 / 列隧道）也要留痕：事后就看它了。"""
    logs = tmp_path / "logs"
    monkeypatch.setattr(paths, "LOG_DIR", str(logs))
    log = str(logs / "cloudflared.log")
    monkeypatch.setattr(paths, "CLOUDFLARED_LOG", log)
    monkeypatch.setattr(cf, "binary_path", lambda: "cloudflared-fake")

    class _Proc:
        returncode = 0
        stdout = "Created tunnel doukeep with id 00000000-0000-0000-0000-000000000009\n"
        stderr = ""

    monkeypatch.setattr(cf.subprocess, "run", lambda *a, **kw: _Proc())
    code, out = cf._run(["tunnel", "create", "doukeep"])

    assert code == 0 and "Created tunnel" in out
    written = open(log, encoding="utf-8").read()
    assert "cloudflared tunnel create doukeep" in written
    assert "[panel]" in written and "Created tunnel" in written


def test_bad_api_resolution_is_flagged(cfg_file, monkeypatch):
    """域名被解析到 Cloudflare 之外时要点出来（用户再怎么点授权都没用）。"""
    monkeypatch.setattr(cf.socket, "getaddrinfo", lambda *a, **kw: [
        (2, 1, 6, "", ("182.16.62.14", 443)),
        (2, 1, 6, "", ("104.19.192.29", 443)),
    ])
    assert cf.bad_api_addresses() == ["182.16.62.14"]


def test_clean_api_resolution_is_not_flagged(cfg_file, monkeypatch):
    monkeypatch.setattr(cf.socket, "getaddrinfo", lambda *a, **kw: [
        (2, 1, 6, "", ("104.19.192.29", 443)),
        (10, 1, 6, "", ("2606:4700:300a::6813:c0b1", 443, 0, 0)),
    ])
    assert cf.bad_api_addresses() == []


def test_auth_failure_reports_what_cloudflared_said(cfg_file, fake_tunnel, monkeypatch):
    """cloudflared 自己在授权中途退出 → 报 auth_failed，并把它的原话带上。"""
    lan_on_with_password(cfg_file)
    monkeypatch.setattr(cf, "logged_in", lambda: False)
    monkeypatch.setattr(cf, "bad_api_addresses", lambda host="api.cloudflare.com": [])

    class DeadSession:
        url = "https://dash.cloudflare.com/argotunnel?aud=x"
        finished = True
        output = ["ERR Failed to login: dial tcp 182.16.62.14:443: connectex: refused"]

        def start(self):
            pass

        def wait(self, timeout=0, cancelled=None):
            return False            # 进程退出、没拿到凭据

        def stop(self):
            pass

        def tail(self, lines=6):
            return "\n".join(self.output[-lines:])

    monkeypatch.setattr(cf, "LoginSession", DeadSession)
    snapshot = _run_flow()

    assert snapshot["state"] == "error"
    assert snapshot["error"] == "auth_failed"
    assert "connectex: refused" in snapshot["error_detail"]
    assert any("失败：auth_failed" in line for line in snapshot["log"])


def test_hijacked_api_resolution_is_reported_as_such(cfg_file, fake_tunnel, monkeypatch):
    """域名被解析坏的那次，错误码要是 auth_dns（面板据此给「换 DNS」的人话提示）。"""
    lan_on_with_password(cfg_file)
    monkeypatch.setattr(cf, "logged_in", lambda: False)
    monkeypatch.setattr(cf, "bad_api_addresses", lambda host="api.cloudflare.com": ["182.16.62.14"])

    class DeadSession:
        url = "https://dash.cloudflare.com/argotunnel?aud=x"    # 有链接就不用在等它上面耗时间
        finished = True
        output = ["ERR Failed to login"]

        def start(self):
            pass

        def wait(self, timeout=0, cancelled=None):
            return False

        def stop(self):
            pass

        def tail(self, lines=6):
            return "\n".join(self.output[-lines:])

    monkeypatch.setattr(cf, "LoginSession", DeadSession)
    snapshot = _run_flow()

    assert snapshot["error"] == "auth_dns"
    assert any("被解析到：182.16.62.14" in line for line in snapshot["log"])


def test_credentials_live_in_the_project_folder(cfg_file, tmp_path, monkeypatch):
    """凭据默认放项目目录 —— 有些机器按程序路径挡住了 cloudflared 往 ~/.cloudflared 写。"""
    monkeypatch.setattr(cf, "CRED_DIR", str(tmp_path / "legacy"))
    project_cert = os.path.join(paths.CLOUDFLARED_DIR, "cert.pem")

    # 都还没有：就用项目目录（登录会写这里）
    assert cf.cert_path() == project_cert
    assert cf.logged_in() is False

    # 空文件不算登录（cloudflared 写了一半就断了的情况）
    os.makedirs(paths.CLOUDFLARED_DIR, exist_ok=True)
    open(project_cert, "wb").close()
    assert cf.logged_in() is False

    # 写进内容就算登录，而且环境变量指的就是它
    with open(project_cert, "w", encoding="utf-8") as handle:
        handle.write("-----BEGIN CERTIFICATE-----")
    assert cf.cert_path() == project_cert
    assert cf.logged_in() is True
    assert cf._env()["TUNNEL_ORIGIN_CERT"] == project_cert


def test_legacy_home_certificate_still_counts(cfg_file, tmp_path, monkeypatch):
    """以前手工跑过 cloudflared 的机器，~/.cloudflared/cert.pem 继续认，不用重新授权。"""
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    monkeypatch.setattr(cf, "CRED_DIR", str(legacy))
    (legacy / "cert.pem").write_text("-----BEGIN CERTIFICATE-----", encoding="utf-8")

    assert cf.cert_path() == str(legacy / "cert.pem")
    assert cf.logged_in() is True
    assert cf._env()["TUNNEL_ORIGIN_CERT"] == str(legacy / "cert.pem")


def test_every_cloudflared_call_gets_the_cert_variable(cfg_file, monkeypatch):
    """login / 一次性命令 / 常驻隧道三种启动都要带上 TUNNEL_ORIGIN_CERT。"""
    seen = {}

    def fake_run(args, **kwargs):
        seen["run"] = kwargs

        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    class _Proc:
        pid = 123
        stdout = None            # 假的 Popen：没有管道，读输出那个线程会直接收工

    def fake_popen(args, **kwargs):
        seen.setdefault("popen", []).append(kwargs)
        return _Proc()

    monkeypatch.setattr(cf, "binary_path", lambda: "cloudflared-fake")
    monkeypatch.setattr(cf, "_can_write_with", lambda runner, folder: True)
    monkeypatch.setattr(cf.subprocess, "run", fake_run)
    monkeypatch.setattr(cf.subprocess, "Popen", fake_popen)

    cf._run(["tunnel", "list"])
    cf.LoginSession().start()
    cf.start_tunnel("doukeep")

    assert seen["run"]["env"]["TUNNEL_ORIGIN_CERT"] == cf.cert_path()
    assert all(kw["env"]["TUNNEL_ORIGIN_CERT"] == cf.cert_path() for kw in seen["popen"])


def test_tunnel_config_points_credentials_next_to_the_certificate(cfg_file, tmp_path, monkeypatch):
    monkeypatch.setattr(cf, "CRED_DIR", str(tmp_path / "legacy"))
    config_path = cf.write_config("00000000-0000-0000-0000-000000000001", "example.com")

    text = open(config_path, encoding="utf-8").read()
    expected = os.path.join(paths.CLOUDFLARED_DIR, "00000000-0000-0000-0000-000000000001.json")
    assert f"credentials-file: {expected}" in text


def test_tunnel_config_uses_http2(cfg_file, tmp_path, monkeypatch):
    """固定走 http2（TCP 443）。

    默认的 QUIC 走 UDP 7844，有的网络拦 UDP 或 IPv6 出不去，日志里就是一片
    ``handshake did not complete in time``，四条连接掉到只剩一条。
    """
    monkeypatch.setattr(cf, "CRED_DIR", str(tmp_path / "legacy"))
    config_path = cf.write_config("00000000-0000-0000-0000-000000000001", "example.com")

    text = open(config_path, encoding="utf-8").read()
    assert f"protocol: {cf.PROTOCOL}" in text
    assert cf.PROTOCOL == "http2"


def test_login_falls_back_to_a_temp_copy_when_writing_is_blocked(cfg_file, tmp_path, monkeypatch):
    """有的机器按程序路径挡住写入：确认原地写不了时，登录要改用一份临时副本（用完删掉）。"""
    monkeypatch.setattr(cf, "binary_path", lambda: sys.executable)
    monkeypatch.setattr(cf, "CRED_DIR", str(tmp_path / "legacy"))
    monkeypatch.setattr(cf, "_can_write_with", lambda runner, folder: False)

    session = cf.LoginSession()
    runner = session._runner()

    assert runner != sys.executable and os.path.isfile(runner)
    assert tmp_path not in pathlib.Path(runner).parents          # 在临时目录里
    session.stop()                                               # 收拾掉
    assert not os.path.exists(os.path.dirname(runner))


def test_login_uses_the_project_binary_when_writing_works(cfg_file, tmp_path, monkeypatch):
    monkeypatch.setattr(cf, "binary_path", lambda: sys.executable)
    monkeypatch.setattr(cf, "CRED_DIR", str(tmp_path / "legacy"))
    monkeypatch.setattr(cf, "_can_write_with", lambda runner, folder: True)

    assert cf.LoginSession()._runner() == sys.executable


def test_login_falls_back_only_when_the_default_folder_is_blocked(cfg_file, tmp_path, monkeypatch):
    """判据是"能不能写默认凭据目录"：写得进去就不折腾，写不进才换副本。"""
    calls = []

    def probe(runner, folder):
        calls.append(folder)
        return folder == paths.CLOUDFLARED_DIR     # 只有项目目录写得进去

    monkeypatch.setattr(cf, "binary_path", lambda: sys.executable)
    monkeypatch.setattr(cf, "CRED_DIR", str(tmp_path / "legacy"))
    monkeypatch.setattr(cf, "_can_write_with", probe)

    session = cf.LoginSession()
    runner = session._runner()

    assert calls == [str(tmp_path / "legacy")]      # 只探默认位置，不浪费一次探测
    assert runner != sys.executable                 # 默认位置写不了 → 换副本
    session.stop()
    assert not os.path.exists(os.path.dirname(runner))


def test_legacy_certificate_is_moved_into_the_project(cfg_file, tmp_path, monkeypatch):
    """万一 cloudflared 还是写到了 ~/.cloudflared，也要搬进项目目录，后面命令才从一处读。"""
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    monkeypatch.setattr(cf, "CRED_DIR", str(legacy))
    (legacy / "cert.pem").write_text("-----BEGIN CERTIFICATE-----", encoding="utf-8")

    cf._adopt_legacy_cert()

    project = pathlib.Path(paths.CLOUDFLARED_DIR) / "cert.pem"
    assert project.read_text(encoding="utf-8").startswith("-----BEGIN CERTIFICATE-----")
    assert not (legacy / "cert.pem").exists()


def test_panel_offers_a_copyable_authorization_link():
    """授权那一步要把链接铺成能选中的文字 —— 自动开浏览器有时会被权限/弹窗拦下。"""
    html = open(PANEL_HTML, encoding="utf-8").read()
    assert 'id="publicAuthUrlText"' in html
    assert "copyPublicAuthUrl" in html
    assert "pubAuthUrlWaiting" in html
    assert "提升的权限" in html          # 浏览器提示权限不一致时怎么办，界面上要有一句


def test_elevated_service_is_reported_and_hinted(cfg_file):
    """服务以管理员身份跑时要能看出来（面板据此提前提示浏览器的权限提示）。"""
    assert isinstance(cf.is_elevated(), bool)
    assert isinstance(cf.mount_status()["elevated"], bool)
    html = open(PANEL_HTML, encoding="utf-8").read()
    assert "pubAuthNoteElevated" in html and "d.elevated" in html


def test_disable_endpoint_keeps_the_domain(client, cfg_file, fake_tunnel):
    lan_on_with_password(cfg_file)
    access.set_public_access(enabled=True, domain="example.com")
    payload = client.post("/panel/api/public/disable").json()["payload"]
    assert payload["enabled"] is False
    assert payload["domain"] == "example.com"


def test_remove_endpoint_clears_everything_local(client, cfg_file, fake_tunnel, monkeypatch):
    lan_on_with_password(cfg_file)
    access.set_public_access(enabled=True, domain="example.com")
    monkeypatch.setattr(cf, "delete_tunnel", lambda name: True)
    monkeypatch.setattr(cf, "delete_dns", lambda name, domain: True)
    body = client.post("/panel/api/public/remove").json()
    assert body["removed_tunnel"] is True and body["removed_dns"] is True
    assert body["payload"]["domain"] == ""
    assert access.public_enabled() is False


def test_remove_endpoint_says_so_when_dns_stays_behind(client, cfg_file, fake_tunnel, monkeypatch):
    lan_on_with_password(cfg_file)
    access.set_public_access(enabled=True, domain="example.com")
    monkeypatch.setattr(cf, "delete_tunnel", lambda name: True)
    monkeypatch.setattr(cf, "delete_dns", lambda name, domain: False)
    body = client.post("/panel/api/public/remove").json()
    assert body["removed_tunnel"] is True and body["removed_dns"] is False


def test_turning_off_lan_also_closes_public_access(client, cfg_file, fake_tunnel, monkeypatch):
    """公网访问搭在局域网访问上：关掉局域网就把公网入口一起收起来，域名留着。"""
    import backend.control_panel as cp

    monkeypatch.setattr(cp, "_server_cli_address", lambda: ("127.0.0.1", 8000))
    lan_on_with_password(cfg_file)
    access.set_public_access(enabled=True, domain="example.com")

    body = client.post("/panel/api/lan", json={"enabled": False}).json()

    assert body["public_closed"] is True
    assert body["payload"]["public_on"] is False
    assert fake_tunnel["stopped"] >= 1                 # 隧道进程被停了
    assert access.public_enabled() is False
    assert access.public_domain() == "example.com"     # 域名照旧留着


def test_lan_status_tells_the_panel_whether_public_is_on(client, cfg_file, fake_tunnel):
    """面板关开关前要知道公网是不是开着（好先弹那句确认）。"""
    lan_on_with_password(cfg_file)
    assert client.get("/panel/api/lan").json()["public_on"] is False
    access.set_public_access(enabled=True, domain="example.com")
    assert client.get("/panel/api/lan").json()["public_on"] is True


def test_panel_asks_before_lan_off_closes_public_access():
    """面板上的接线：公网开着时关局域网，先弹确认框把后果说清楚。"""
    html = open(PANEL_HTML, encoding="utf-8").read()
    assert "lanAccess.public_on" in html
    assert "lanOffClosesPublic" in html and "lanOffClosesPublicTitle" in html
    assert "lanPublicClosed" in html
    assert "public_closed" in html


# ── 删解析记录：走 Cloudflare 接口，并且不许被「假成功」骗过 ──

def _cert_pem_text(zone: str = "zone-1", token: str = "tok-1", body: str | None = None) -> str:
    """造一份 cert.pem（ARGO TUNNEL TOKEN 里是 base64 的 JSON）。"""
    payload = body if body is not None else json.dumps(
        {"zoneID": zone, "accountID": "acct-1", "apiToken": token})
    encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    return ("-----BEGIN ARGO TUNNEL TOKEN-----\n"
            + encoded + "\n-----END ARGO TUNNEL TOKEN-----\n")


def test_argo_credentials_reads_the_token_from_cert_pem(tmp_path, monkeypatch):
    cert = tmp_path / "cert.pem"
    cert.write_text(_cert_pem_text(), encoding="utf-8")
    monkeypatch.setattr(cf, "cert_path", lambda: str(cert))

    creds = cf.argo_credentials()

    assert creds["zoneID"] == "zone-1" and creds["apiToken"] == "tok-1"


def test_argo_credentials_gives_up_on_a_broken_file(tmp_path, monkeypatch):
    cert = tmp_path / "cert.pem"
    cert.write_text(_cert_pem_text(body="hello"), encoding="utf-8")   # 解出来不是 JSON
    monkeypatch.setattr(cf, "cert_path", lambda: str(cert))

    assert cf.argo_credentials() == {}


def _fake_api(records, calls, *, delete_ok=True, update_ok=True):
    """假的 Cloudflare 接口：查询返回固定记录，删除按 ``delete_ok``，改写按 ``update_ok``。"""
    def fake(path, *, method="GET", timeout=30, data=None):
        calls.append((method, path))
        if method in ("PUT", "PATCH"):
            return update_ok, {"success": update_ok, "result": dict(data or {})}
        if method == "DELETE":
            return delete_ok, {"success": delete_ok, "result": {}}
        return True, {"success": True, "result": records}
    return fake


def test_delete_dns_removes_the_tunnel_record_through_the_api(cfg_file, monkeypatch):
    """「彻底移除」要真的删掉那条解析 —— 走接口，不指望 cloudflared 的命令行。"""
    monkeypatch.setattr(cf, "argo_credentials",
                        lambda: {"zoneID": "zone-1", "apiToken": "tok-1"})
    calls = []
    monkeypatch.setattr(cf, "api_call", _fake_api(
        [{"id": "rec-1", "name": "chat.example.com", "type": "CNAME",
          "content": "00000000-0000-0000-0000-000000000001.cfargotunnel.com"}], calls))
    monkeypatch.setattr(cf, "_run", lambda *a, **k: pytest.fail("不该退回命令行"))

    assert cf.delete_dns("doukeep", "chat.example.com") is True
    assert ("DELETE", "/zones/zone-1/dns_records/rec-1") in calls


def test_delete_dns_keeps_its_hands_off_a_record_that_is_not_a_tunnel(cfg_file, monkeypatch):
    """域名上那条记录不是隧道（用户自己指的别处）时：绝不删，但也不用喊「没删掉」。"""
    monkeypatch.setattr(cf, "argo_credentials",
                        lambda: {"zoneID": "zone-1", "apiToken": "tok-1"})
    calls = []
    monkeypatch.setattr(cf, "api_call", _fake_api(
        [{"id": "rec-9", "name": "chat.example.com", "type": "A",
          "content": "203.0.113.10"}], calls))
    monkeypatch.setattr(cf, "_run", lambda *a, **k: pytest.fail("不该退回命令行"))

    assert cf.delete_dns("doukeep", "chat.example.com") is True
    assert all(method != "DELETE" for method, _ in calls)


def test_delete_dns_is_not_fooled_by_a_fake_success(cfg_file, monkeypatch):
    """cloudflared 对不认识的开关打完 Incorrect Usage **还是退出 0**。

    这正是老代码的病根：以为删掉了、其实没删，面板也就不提醒用户。这里必须判成失败。
    """
    monkeypatch.setattr(cf, "argo_credentials", lambda: {})
    monkeypatch.setattr(cf, "_run", lambda *a, **k: (
        0, "Incorrect Usage: flag provided but not defined: -delete"))

    assert cf.delete_dns("doukeep", "chat.example.com") is False


def test_delete_dns_still_trusts_an_honest_cli_success(cfg_file, monkeypatch):
    monkeypatch.setattr(cf, "argo_credentials", lambda: {})
    monkeypatch.setattr(cf, "_run", lambda *a, **k: (0, "Deleted record chat.example.com"))

    assert cf.delete_dns("doukeep", "chat.example.com") is True


# ── 「把解析改到这台电脑」：这一路才允许覆盖已有记录 ──

def test_overwrite_endpoint_clears_the_dns_exists_warning(client, cfg_file, fake_tunnel, monkeypatch):
    """挂载时撞上「记录已存在」→ 点一下按钮，覆盖过去并把那条提示收掉。"""
    lan_on_with_password(cfg_file)

    def fake_route(name, domain, *, overwrite=False):
        return (True, "ok") if overwrite else (False, "record with that name already exists")

    monkeypatch.setattr(cf, "route_dns", fake_route)
    assert _run_flow()["warning"] == "dns_exists"

    body = client.post("/panel/api/public/dns/overwrite").json()

    assert body["ok"] is True
    assert body["payload"]["job"]["warning"] == ""


def test_overwrite_endpoint_reports_a_failure(client, cfg_file, fake_tunnel, monkeypatch):
    lan_on_with_password(cfg_file)
    access.set_public_access(enabled=True, domain="example.com")
    monkeypatch.setattr(cf, "route_dns",
                        lambda name, domain, *, overwrite=False:
                        (False, "Failed to update record example.com"))

    body = client.post("/panel/api/public/dns/overwrite").json()

    assert body["ok"] is False and body["error"] == "overwrite_failed"
    assert "Failed to update" in body["detail"]


def test_overwrite_endpoint_needs_a_mounted_domain(client, cfg_file, fake_tunnel):
    lan_on_with_password(cfg_file)

    body = client.post("/panel/api/public/dns/overwrite").json()

    assert body["ok"] is False and body["error"] == "no_domain"


def test_panel_offers_the_point_dns_here_button():
    """面板要有这个出口：设置页一个按钮、挂载结果页一个，都接到新接口上。"""
    html = open(PANEL_HTML, encoding="utf-8").read()

    assert "publicFixDnsBtn" in html and "publicResultFixBtn" in html
    assert "fixPublicDns" in html
    assert "/panel/api/public/dns/overwrite" in html
    assert html.count('data-i18n="pubFixDnsBtn"') == 2


def test_route_dns_puts_the_overwrite_flag_before_the_positional_arguments(cfg_file, monkeypatch):
    """``--overwrite-dns`` 必须排在隧道名/域名**前面**。

    cloudflared 只认位置参数前面的开关；放到后面它会报
    「This command expects the format "cloudflared tunnel route dns <tunnel name/id> <hostname>"」
    并且失败 —— 2026-10-06 那次「把解析改到这台电脑」就是栽在参数顺序上。
    """
    seen = []
    monkeypatch.setattr(cf, "_run", lambda args, timeout=120: seen.append(args) or (0, "ok"))

    assert cf.route_dns("doukeep", "chat.example.com")[0] is True
    assert cf.route_dns("doukeep", "chat.example.com", overwrite=True)[0] is True

    assert seen[0] == ["tunnel", "route", "dns", "doukeep", "chat.example.com"]
    assert seen[1] == ["tunnel", "route", "dns", "--overwrite-dns", "doukeep", "chat.example.com"]


# ── 域名指着**别的**隧道时，cloudflared 会「假成功」（2026-10-07 的坑）──
#
# cloudflared 撞上一条「已经指向别的隧道」的解析记录时，**连 --overwrite-dns 都不覆盖**，
# 只打一句「is already configured to route to your tunnel tunnelID=<别的>」然后**退出 0**。
# 光看退出码 = 把「什么都没做」当成「改好了」：挂载时谎报「解析已建好」，按钮谎报
# 「覆盖了原有记录」，用户那边打开就是 404。下面几条钉住这个判断。

HERE_UUID = "11111111-2222-3333-4444-555555555555"
OTHER_UUID = "99999999-1111-2222-3333-444444444444"
ALREADY_ELSEWHERE = ("INF example.com is already configured to route to your tunnel "
                     f"tunnelID={OTHER_UUID}")


def test_dns_route_owner_reads_the_tunnel_out_of_the_message():
    assert cf.dns_route_owner(ALREADY_ELSEWHERE) == OTHER_UUID
    assert cf.dns_route_owner("Added CNAME example.com") is None
    # 认得出这句话、但话里没带 ID：返回空串（和「没说这话」区分开）
    assert cf.dns_route_owner("INF example.com is already configured to route to your tunnel") == ""


def test_mount_warns_when_the_record_points_at_another_tunnel(cfg_file, fake_tunnel, monkeypatch):
    """指着别的隧道时不能算「解析已建好」—— 得把警告亮出来，好让用户点按钮修。"""
    lan_on_with_password(cfg_file)
    monkeypatch.setattr(cf, "route_dns",
                        lambda name, domain, *, overwrite=False: (True, ALREADY_ELSEWHERE))

    snapshot = _run_flow()

    assert snapshot["state"] == "done"
    assert snapshot["warning"] == "dns_exists"
    log = "\n".join(snapshot["log"])
    assert "解析已建好" not in log
    assert "另一条隧道" in log and OTHER_UUID in log


def test_mount_is_quiet_when_the_record_already_points_here(cfg_file, fake_tunnel, monkeypatch):
    """记录本来就指着这条隧道：这次没动手，但结果是好的，不该报警。"""
    lan_on_with_password(cfg_file)
    monkeypatch.setattr(cf, "ensure_tunnel", lambda name: HERE_UUID)
    monkeypatch.setattr(
        cf, "route_dns",
        lambda name, domain, *, overwrite=False: (
            True, "INF example.com is already configured to route to your tunnel "
                  f"tunnelID={HERE_UUID}"))

    snapshot = _run_flow()

    assert snapshot["warning"] == ""
    assert snapshot["steps"]["dns"] == "done"


def test_configured_tunnel_uuid_reads_the_credentials_filename(cfg_file, tmp_path, monkeypatch):
    """两种路径写法都要认得出文件名 —— CI 跑在 Linux 上，Windows 风格的路径也得认。"""
    config = tmp_path / "config.yml"
    monkeypatch.setattr(cf, "CONFIG_FILE", str(config))

    for path in (f"C:\\somewhere\\{HERE_UUID}.json",
                 f"/home/runner/.cloudflared/{HERE_UUID}.json"):
        config.write_text(
            f"tunnel: {HERE_UUID}\n"
            f"credentials-file: {path}\n"
            "ingress:\n  - hostname: example.com\n    service: http://127.0.0.1:8000\n",
            encoding="utf-8")
        assert cf.configured_tunnel_uuid() == HERE_UUID, path


def test_configured_tunnel_uuid_gives_up_on_a_junk_config(cfg_file, tmp_path, monkeypatch):
    config = tmp_path / "config.yml"
    config.write_text("credentials-file: not-a-uuid.json\n", encoding="utf-8")
    monkeypatch.setattr(cf, "CONFIG_FILE", str(config))

    assert cf.configured_tunnel_uuid() == ""


def test_overwrite_dns_retargets_the_record_through_the_api(cfg_file, monkeypatch):
    """按钮要真的改记录：走接口把那条 CNAME 指到本机隧道。"""
    access.set_public_access(enabled=True, domain="chat.example.com")
    monkeypatch.setattr(cf, "argo_credentials",
                        lambda: {"zoneID": "zone-1", "apiToken": "tok-1"})
    monkeypatch.setattr(cf, "configured_tunnel_uuid", lambda: HERE_UUID)
    seen = []

    def fake(path, *, method="GET", timeout=30, data=None):
        seen.append((method, path, data))
        if method in ("PUT", "PATCH"):
            return True, {"success": True, "result": {}}
        return True, {"success": True, "result": [
            {"id": "rec-1", "name": "chat.example.com", "type": "CNAME",
             "content": f"{OTHER_UUID}.cfargotunnel.com"}]}

    monkeypatch.setattr(cf, "api_call", fake)
    monkeypatch.setattr(cf, "_run", lambda *a, **k: pytest.fail("接口能走通就不该退回命令行"))

    assert cf.overwrite_dns() == (True, "")
    writes = [item for item in seen if item[0] in ("PUT", "PATCH")]
    assert writes and writes[0][1] == "/zones/zone-1/dns_records/rec-1"
    assert writes[0][2]["content"] == f"{HERE_UUID}.cfargotunnel.com"
    assert writes[0][2]["type"] == "CNAME"


def test_overwrite_dns_is_not_fooled_by_the_cli_saying_already_configured(cfg_file, monkeypatch):
    """接口走不通时退回命令行；命令行说「已经指向别的隧道」= 它没改，不能报成功。"""
    access.set_public_access(enabled=True, domain="chat.example.com")
    monkeypatch.setattr(cf, "configured_tunnel_uuid", lambda: "")
    monkeypatch.setattr(cf, "argo_credentials", lambda: {})
    monkeypatch.setattr(cf, "route_dns",
                        lambda name, domain, *, overwrite=False: (True, ALREADY_ELSEWHERE))

    ok, detail = cf.overwrite_dns()

    assert ok is False
    assert OTHER_UUID in detail


def test_verify_public_url_accepts_the_lan_password_gate(cfg_file, monkeypatch):
    """设了访问密码时接口回的是 lan_access_password_required —— 那也是「到了本机」。

    挂了密码的公网访问正是推荐用法；以前这会让第 6 步一路误报失败。
    """
    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"error": "lan_access_password_required"}).encode("utf-8")

    monkeypatch.setattr(cf.urllib.request, "urlopen",
                        lambda request, timeout=0: _Response())

    assert cf.verify_public_url("chat.example.com") is True


def test_verify_public_url_still_says_no_when_the_page_is_not_ours(cfg_file, monkeypatch):
    """回了一段别的 JSON（记录指向别处）→ 还是失败。"""
    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"hello": "world"}).encode("utf-8")

    monkeypatch.setattr(cf.urllib.request, "urlopen",
                        lambda request, timeout=0: _Response())

    assert cf.verify_public_url("chat.example.com") is False



# ── 更新 cloudflared ──

def _update_target() -> str:
    return os.path.join(paths.CLOUDFLARED_DIR, cf.binary_name())


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


@pytest.fixture
def fake_update(cfg_file, monkeypatch):
    """把更新流程会碰网络 / 起进程的地方换成可控的假实现。"""
    os.makedirs(paths.CLOUDFLARED_DIR, exist_ok=True)
    target = _update_target()
    with open(target, "wb") as handle:
        handle.write(b"old")
    access.set_public_access(enabled=True, domain="example.com")

    calls = {"stopped": 0, "restarted": 0, "downloads": 0, "restart_ok": True}
    state = {"running": True}

    monkeypatch.setattr(cf, "binary_path", lambda: target)
    # 检查阶段默认问到一个新版本（个别测试再改成「已是最新」或「问不到」）
    monkeypatch.setattr(cf, "latest_version", lambda *, refresh=False: "2026.10.1")

    def fake_version(binary):
        if not binary or not os.path.isfile(binary):
            return ""
        data = _read_bytes(binary)
        if data == b"new":
            return "2026.10.1"
        if data == b"old":
            return "2026.10.0"
        return ""

    monkeypatch.setattr(cf, "version_of", fake_version)

    def fake_download(progress=None, cancelled=None, *, promote=True):
        calls["downloads"] += 1
        part = cf._partial_path()
        os.makedirs(os.path.dirname(part), exist_ok=True)
        with open(part, "wb") as handle:
            handle.write(b"new")
        if progress:
            progress(len(b"new"), len(b"new"))
        return part

    monkeypatch.setattr(cf, "download_binary", fake_download)
    monkeypatch.setattr(cf, "tunnel_running", lambda: state["running"])
    # tunnel_state 是核对过进程身份之后的状态：这里按「进程号还在不在」推出来，
    # 跟 fake_stop / fake_restart 改的 state 保持一致。
    monkeypatch.setattr(
        cf, "tunnel_state",
        lambda: "running" if state["running"] else "stopped",
    )
    monkeypatch.setattr(cf, "read_pid", lambda: 4321)
    monkeypatch.setattr(cf, "pid_alive", lambda pid: False)

    def fake_stop():
        calls["stopped"] += 1
        state["running"] = False
        return True

    monkeypatch.setattr(cf, "stop_tunnel", fake_stop)

    def fake_restart(*, wait=False, log=None):
        calls["restarted"] += 1
        current = _read_bytes(target) if os.path.isfile(target) else b""
        if current == b"new":
            state["running"] = True
            return calls["restart_ok"]
        state["running"] = True
        return True

    monkeypatch.setattr(cf, "restart_tunnel", fake_restart)
    return calls


def _run_update() -> dict:
    ok, code = cf.start_update()
    assert ok, code
    thread = cf.UPDATE_JOB._thread
    if thread:
        thread.join(timeout=10)
    return cf.UPDATE_JOB.snapshot()


def test_update_flow_downloads_verifies_swaps_and_restarts(cfg_file, fake_update):
    target = _update_target()
    snapshot = _run_update()
    assert snapshot["state"] == "done", snapshot
    assert snapshot["from_version"] == "2026.10.0"
    assert snapshot["to_version"] == "2026.10.1"
    assert snapshot["was_running"] is True
    assert snapshot["restarted"] is True
    assert all(value == "done" for value in snapshot["steps"].values())
    assert fake_update["stopped"] == 1
    assert fake_update["restarted"] == 1
    assert _read_bytes(target) == b"new"
    assert not os.path.exists(cf._backup_path())
    assert not os.path.exists(cf._staging_path())


def test_update_keeps_the_old_binary_when_downloading_fails(cfg_file, fake_update, monkeypatch):
    target = _update_target()

    def fail(*args, **kwargs):
        raise cf.TunnelError("download_failed", "network down")

    monkeypatch.setattr(cf, "download_binary", fail)
    snapshot = _run_update()
    assert snapshot["state"] == "error"
    assert snapshot["error"] == "download_failed"
    assert fake_update["stopped"] == 0
    assert fake_update["restarted"] == 0
    assert _read_bytes(target) == b"old"


def test_update_checks_first_and_skips_the_download_when_already_latest(
        cfg_file, fake_update, monkeypatch):
    """先查再下：线上最新版就是当前版本时，一个字节都不下、隧道也不停。"""
    target = _update_target()
    monkeypatch.setattr(cf, "latest_version", lambda *, refresh=False: "2026.10.0")
    snapshot = _run_update()
    assert snapshot["state"] == "done"
    assert snapshot["unchanged"] is True
    assert snapshot["latest"] == "2026.10.0"
    assert snapshot["to_version"] == "2026.10.0"
    assert fake_update["downloads"] == 0          # 关键：没有下载
    assert fake_update["stopped"] == 0
    assert fake_update["restarted"] == 0
    assert _read_bytes(target) == b"old"
    assert not os.path.exists(cf._staging_path())


def test_update_still_reports_unchanged_when_the_download_turns_out_the_same(
        cfg_file, fake_update, monkeypatch):
    """检查时看到新版、下载回来却和当前一样（版本号没变 / 续传到旧文件）：也不替换。"""
    target = _update_target()
    monkeypatch.setattr(cf, "version_of",
                        lambda binary: "2026.10.0" if binary and os.path.isfile(binary) else "")
    snapshot = _run_update()
    assert snapshot["state"] == "done"
    assert snapshot["unchanged"] is True
    assert fake_update["downloads"] == 1
    assert fake_update["stopped"] == 0
    assert fake_update["restarted"] == 0
    assert _read_bytes(target) == b"old"
    assert not os.path.exists(cf._staging_path())


def test_update_downloads_when_the_version_check_cannot_reach_github(
        cfg_file, fake_update, monkeypatch):
    """问不到最新版（断网 / 限流）时不能把人挡住：照旧下载，由下载后的核对兜底。"""
    monkeypatch.setattr(cf, "latest_version", lambda *, refresh=False: "")
    snapshot = _run_update()
    assert snapshot["state"] == "done"
    assert snapshot["latest"] == ""
    assert fake_update["downloads"] == 1
    assert _read_bytes(_update_target()) == b"new"


def test_update_rejects_an_older_download_without_touching_the_tunnel(cfg_file, fake_update, monkeypatch):
    target = _update_target()

    def fake_version(binary):
        if not binary or not os.path.isfile(binary):
            return ""
        return "2026.9.0" if _read_bytes(binary) == b"new" else "2026.10.0"

    monkeypatch.setattr(cf, "version_of", fake_version)
    snapshot = _run_update()
    assert snapshot["state"] == "error"
    assert snapshot["error"] == "update_failed"
    assert fake_update["stopped"] == 0
    assert fake_update["restarted"] == 0
    assert _read_bytes(target) == b"old"


def test_update_rolls_back_when_the_new_version_will_not_connect(cfg_file, fake_update):
    fake_update["restart_ok"] = False
    target = _update_target()
    snapshot = _run_update()
    assert snapshot["state"] == "error"
    assert snapshot["error"] == "restart_failed"
    assert snapshot["restarted"] is True          # 旧版本已经重新连上
    assert fake_update["stopped"] == 2          # 原隧道 + 没能连上的新版本
    assert fake_update["restarted"] == 2
    assert _read_bytes(target) == b"old"
    assert not os.path.exists(cf._backup_path())


def test_update_does_not_restart_a_tunnel_that_was_not_running(cfg_file, fake_update, monkeypatch):
    monkeypatch.setattr(cf, "tunnel_running", lambda: False)
    target = _update_target()
    snapshot = _run_update()
    assert snapshot["state"] == "done"
    assert snapshot["was_running"] is False
    assert fake_update["stopped"] == 0
    assert fake_update["restarted"] == 0
    assert _read_bytes(target) == b"new"


def test_update_refuses_while_mounting(cfg_file):
    lan_on_with_password(cfg_file)
    cf.JOB._set(state="running")
    ok, code = cf.start_update()
    assert ok is False
    assert code == "busy"


def test_mount_refuses_while_updating(cfg_file):
    lan_on_with_password(cfg_file)
    cf.UPDATE_JOB._set(state="running")
    ok, status = cf.start_mount("example.com")
    assert ok is False
    assert status["job"]["error"] == "updating"


def test_public_status_exposes_the_cloudflared_version_and_update_job(cfg_file):
    lan_on_with_password(cfg_file)
    status = cf.mount_status()
    assert status["update"]["state"] == "idle"
    assert set(status["update"]["steps"]) == set(cf.UPDATE_STEPS)
    assert isinstance(status["cloudflared"]["version"], str)
    assert status["cloudflared"]["latest"] == ""
    assert status["cloudflared"]["update_available"] is False


def test_version_of_reads_the_cloudflared_version(monkeypatch):
    class _Proc:
        returncode = 0
        stdout = "cloudflared version 2026.10.1 (built 2026-10-15T00:00 UTC)\n"
        stderr = ""

    monkeypatch.setattr(cf.subprocess, "run", lambda *args, **kwargs: _Proc())
    assert cf.version_of("cf") == "2026.10.1"


def test_version_of_gives_up_on_a_broken_binary(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("nope")

    monkeypatch.setattr(cf.subprocess, "run", boom)
    assert cf.version_of("cf") == ""


def test_current_version_is_cached_until_the_file_changes(cfg_file, monkeypatch, tmp_path):
    binary = tmp_path / "cloudflared"
    binary.write_bytes(b"x")
    monkeypatch.setattr(cf, "binary_path", lambda: str(binary))
    calls = []

    monkeypatch.setattr(cf, "version_of", lambda path: calls.append(path) or "2026.10.0")
    cf.invalidate_version_cache()
    assert cf.current_version() == "2026.10.0"
    assert cf.current_version() == "2026.10.0"
    assert len(calls) == 1
    binary.write_bytes(b"xy")                     # size + mtime 都变了
    assert cf.current_version() == "2026.10.0"
    assert len(calls) == 2


def test_latest_version_reads_the_tag_from_the_github_api(monkeypatch):
    class _Response:
        def read(self):
            return json.dumps({"tag_name": "2026.10.1"}).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cf.urllib.request, "urlopen",
                        lambda request, timeout=None: _Response())
    # 发布信息里没有 assets/digest：版本号照常返回，摘要为空串
    assert cf._latest_from_api() == ("2026.10.1", "")


def test_latest_version_falls_back_to_the_download_redirect(monkeypatch):
    """接口被限流 / 挡住时，从下载地址的重定向里读版本（只读 1 个字节）。"""
    class _Response:
        def read(self, size=1):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _Opener:
        def __init__(self, recorder):
            self.recorder = recorder

        def open(self, request, timeout=None):
            self.recorder.urls.append(
                "https://github.com/cloudflare/cloudflared/releases/download/"
                "2026.10.1/cloudflared-windows-amd64.exe")
            return _Response()

    monkeypatch.setattr(cf, "_latest_from_api", lambda: None)
    monkeypatch.setattr(cf.urllib.request, "build_opener",
                        lambda handler: _Opener(handler))
    # 重定向这条备用路问不到官方摘要，第二项为空串
    assert cf._fetch_latest_version() == ("2026.10.1", "")


def test_latest_version_is_cached_until_it_expires_or_is_refreshed(monkeypatch):
    calls = []
    # _fetch_latest_version 现在返回 (版本号, 官方 SHA-256)：没有摘要就给空串
    monkeypatch.setattr(cf, "_fetch_latest_version",
                        lambda: calls.append(1) or ("2026.10.1", ""))
    cf.invalidate_latest_cache()
    assert cf.latest_version() == "2026.10.1"
    assert cf.latest_version() == "2026.10.1"
    assert len(calls) == 1                      # 第二次直接吃缓存，不联网
    assert cf.latest_version(refresh=True) == "2026.10.1"
    assert len(calls) == 2


def test_latest_version_survives_github_being_unreachable(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("no network")

    monkeypatch.setattr(cf.urllib.request, "urlopen", boom)
    monkeypatch.setattr(cf.urllib.request, "build_opener",
                        lambda handler: (_ for _ in ()).throw(OSError("no network")))
    cf.invalidate_latest_cache()
    assert cf.latest_version() == ""
    assert cf.cached_latest_version() == ""


def test_update_check_compares_the_two_versions(cfg_file, monkeypatch):
    monkeypatch.setattr(cf, "current_version", lambda: "2026.10.0")
    monkeypatch.setattr(cf, "latest_version", lambda *, refresh=False: "2026.10.1")
    assert cf.update_check() == {"current": "2026.10.0", "latest": "2026.10.1",
                                 "outdated": True, "unknown": False}


def test_update_check_does_not_claim_an_update_when_versions_match(cfg_file, monkeypatch):
    monkeypatch.setattr(cf, "current_version", lambda: "2026.10.1")
    monkeypatch.setattr(cf, "latest_version", lambda *, refresh=False: "2026.10.1")
    info = cf.update_check()
    assert info["outdated"] is False
    assert info["unknown"] is False


def test_check_endpoint_reports_the_versions_without_downloading(client, monkeypatch):
    monkeypatch.setattr(cf, "current_version", lambda: "2026.10.0")
    monkeypatch.setattr(cf, "latest_version", lambda *, refresh=False: "2026.10.1")
    body = client.get("/panel/api/public/cloudflared/check?refresh=1").json()
    assert body["ok"] is True
    assert body["current"] == "2026.10.0"
    assert body["latest"] == "2026.10.1"
    assert body["outdated"] is True
    assert body["payload"]["cloudflared"]["version"] == "2026.10.0"




def test_download_uses_read1_so_stopping_is_not_slow(cfg_file, monkeypatch):
    """一次读多少决定「点了停止要等多久」：read1 有多少给多少，不攒满 256KB。

    以前用 read(n) 要攒满一个块才返回 —— 网速慢时攒一块要十几秒，取消也得跟着等
    十几秒。这里用假的响应证明走的是 read1（read 一旦被调用就直接失败）。
    """
    payload = b"x" * (cf._MIN_BINARY_SIZE + 10)
    state = {"sent": False}

    class _Response:
        status = 200
        headers = {"Content-Length": str(len(payload))}

        def read1(self, size):
            if state["sent"]:
                return b""
            state["sent"] = True
            return payload

        def read(self, size):
            raise AssertionError("有 read1 时不该再用 read")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cf.urllib.request, "urlopen",
                        lambda request, timeout=None: _Response())
    assert cf.download_binary() == _update_target()


def test_download_stops_before_any_request_when_already_cancelled(cfg_file, monkeypatch):
    """已经点了停止：连网络都不该碰，立刻收工；上次留下的半截文件也删掉。"""
    opened = []
    monkeypatch.setattr(cf.urllib.request, "urlopen",
                        lambda *args, **kwargs: opened.append(1))
    os.makedirs(paths.CLOUDFLARED_DIR, exist_ok=True)
    with open(cf._partial_path(), "wb") as handle:
        handle.write(b"y" * 1024)
    with pytest.raises(cf.TunnelError) as err:
        cf.download_binary(None, lambda: True)
    assert err.value.code == "cancelled"
    assert opened == []
    assert not os.path.exists(cf._partial_path())


def test_download_can_keep_the_part_for_an_update(cfg_file, monkeypatch):
    payload = b"x" * (cf._MIN_BINARY_SIZE + 10)

    class _Response:
        status = 200
        headers = {"Content-Length": str(len(payload))}

        def read(self, size):
            if getattr(self, "_done", False):
                return b""
            self._done = True
            return payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cf.urllib.request, "urlopen",
                        lambda request, timeout=None: _Response())
    result = cf.download_binary(promote=False)
    assert result == cf._partial_path()
    assert os.path.isfile(result)
    assert not os.path.exists(_update_target())


def test_update_endpoints_start_and_cancel(client, monkeypatch):
    calls = []
    monkeypatch.setattr(cf, "start_update",
                        lambda: calls.append("start") or (True, ""))
    monkeypatch.setattr(cf, "cancel_update",
                        lambda: calls.append("cancel") or cf.mount_status())

    body = client.post("/panel/api/public/cloudflared/update").json()
    assert body["ok"] is True
    assert calls == ["start"]
    body = client.post("/panel/api/public/cloudflared/update/cancel").json()
    assert body["ok"] is True
    assert calls == ["start", "cancel"]


def test_restart_tunnel_prefers_the_saved_config_uuid(cfg_file, monkeypatch):
    access.set_public_access(enabled=True, domain="example.com")
    running = {"value": False}
    monkeypatch.setattr(cf, "configured_tunnel_uuid", lambda: "12345678-1234-1234-1234-123456789abc")
    monkeypatch.setattr(cf, "tunnel_id", lambda name: (_ for _ in ()).throw(
        AssertionError("本机 config 有 UUID 时不该再问云端")))
    monkeypatch.setattr(cf, "has_binary", lambda: True)
    monkeypatch.setattr(cf, "write_config", lambda uuid, domain: "config.yml")
    monkeypatch.setattr(cf, "tunnel_running", lambda: running["value"])
    monkeypatch.setattr(cf, "start_tunnel", lambda name: running.__setitem__("value", True) or 123)
    assert cf.restart_tunnel() is True


def test_wait_connected_can_report_to_a_custom_sink(cfg_file, monkeypatch):
    os.makedirs(os.path.dirname(paths.CLOUDFLARED_LOG), exist_ok=True)
    with open(paths.CLOUDFLARED_LOG, "w", encoding="utf-8") as handle:
        handle.write("Registered tunnel connection connIndex=0\n")
    monkeypatch.setattr(cf, "tunnel_running", lambda: True)
    seen = []
    assert cf.wait_connected(0, timeout=1, log=seen.append) is True
    assert any("Registered tunnel connection" in line for line in seen)


def test_panel_wires_the_cloudflared_update_button_and_modal():
    html = open(PANEL_HTML, encoding="utf-8").read()
    for needle in ("publicCfRow", "publicCfUpdateBtn", "cfUpdateModal",
                   "openCloudflaredUpdateModal", "startCfUpdatePoll",
                   "renderCfUpdateModal", "renderCfUpdateLog",
                   "checkCloudflaredVersion", "cloudflared/check",
                   "pubCfChecking", "pubCfVersionNew",
                   "pubCfUpdateStepDownload", "pubCfUpdateDoneText",
                   "cfUpdateErrorKey", "pubCfUpdateTitle", "pubCfUpdateConfirm"):
        assert needle in html, needle
    assert "pubCfUpdateBtn: '更新 cloudflared'" in html
    assert "pubCfUpdateBtn: 'Update cloudflared'" in html
    assert "return ['check', 'download', 'replace', 'restart', 'verify']" in html


# ── 手动下载 + 「我已放入指定位置」 ──

def _wait_update(timeout: float = 10) -> dict:
    """等这次更新 / 安装真的结束（done 或 error）。

    「我已放入指定位置」要先把旧的下载线程停下再起新流程，中间状态会短暂变成
    idle，所以只认 done / error 这两个终点，别被那一瞬骗过去。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        snapshot = cf.UPDATE_JOB.snapshot()
        if snapshot["state"] in ("done", "error"):
            return snapshot
        time.sleep(0.05)
    return cf.UPDATE_JOB.snapshot()


def _place_manual(payload: bytes) -> str:
    """把一份「用户自己下好的」文件放进指定位置，返回它的绝对路径。"""
    placed = cf.manual_path()
    os.makedirs(os.path.dirname(placed), exist_ok=True)
    with open(placed, "wb") as handle:
        handle.write(payload)
    return placed


def test_release_urls_try_the_mirror_before_github(cfg_file):
    """项目内下载先走镜像站，官方地址排最后（国内直连 GitHub 经常慢到不能忍）。"""
    urls = cf.release_urls()
    assert len(urls) == len(cf.MIRROR_HOSTS) + 1
    assert all(url.startswith(host) for url, host in zip(urls, cf.MIRROR_HOSTS))
    assert urls[-1] == cf.RELEASE_URL.format(name=cf.binary_name())
    assert urls[-1].startswith("https://github.com/cloudflare/cloudflared/releases/")


def test_download_info_gives_both_links_and_an_absolute_path(cfg_file):
    """面板要显示的两条链接 + 落地位置：路径必须是绝对路径，用户才找得到。"""
    info = cf.mount_status()["cloudflared"]["download"]
    assert info["path"] == cf.manual_path()
    assert os.path.isabs(info["path"]), info["path"]
    assert info["path"].startswith(os.path.abspath(paths.CLOUDFLARED_DIR))
    assert info["path"].endswith(cf.binary_name())
    assert info["official"].startswith("https://github.com/cloudflare/cloudflared/releases/")
    assert info["mirror"] == cf.MIRROR_HOSTS[0] + info["official"]


def test_manual_version_must_match_the_latest(cfg_file):
    assert cf._manual_version_problem("2026.10.1", "2026.10.1") == ""
    assert cf._manual_version_problem("2026.10.1", "") == ""            # 问不到最新版：认
    assert cf._manual_version_problem("2026.11.0", "2026.10.1") == ""   # 比线上还新：认
    problem = cf._manual_version_problem("2026.10.0", "2026.10.1")
    assert "2026.10.0" in problem and "2026.10.1" in problem


def test_manual_install_uses_the_placed_file_and_skips_the_download(cfg_file, fake_update):
    """点「我已放入指定位置」：一个字节都不下，直接装用户放好的那份。"""
    target = _update_target()
    placed = _place_manual(b"new")

    ok, code = cf.install_manual()
    assert ok, code
    snapshot = _wait_update()
    assert snapshot["state"] == "done", snapshot
    assert snapshot["mode"] == "manual"
    assert snapshot["to_version"] == "2026.10.1"
    assert snapshot["restarted"] is True
    assert fake_update["downloads"] == 0
    assert _read_bytes(target) == b"new"
    assert os.path.isfile(placed)              # 用户放的那份留在原地，没被搬走
    assert not os.path.exists(cf._staging_path())


def test_manual_install_refuses_a_version_that_does_not_match(cfg_file, fake_update, monkeypatch):
    """放进去的是旧版：版本号对不上就不装，原程序一点不动。"""
    target = _update_target()
    _place_manual(b"old")
    monkeypatch.setattr(cf, "latest_version", lambda *, refresh=False: "2026.10.2")

    ok, code = cf.install_manual()
    assert ok, code
    snapshot = _wait_update()
    assert snapshot["state"] == "error", snapshot
    assert snapshot["error"] == "manual_version"
    assert "2026.10.2" in snapshot["error_detail"]
    assert fake_update["stopped"] == 0
    assert _read_bytes(target) == b"old"


def test_manual_install_reports_a_missing_file(cfg_file, fake_update):
    """指定位置什么都没有：直接说「没找到」，不去下载、也不停隧道。"""
    target = _update_target()
    ok, code = cf.install_manual()
    assert ok, code
    snapshot = _wait_update()
    assert snapshot["state"] == "error"
    assert snapshot["error"] == "manual_missing"
    assert cf.manual_path() in snapshot["error_detail"]
    assert fake_update["stopped"] == 0
    assert _read_bytes(target) == b"old"


def test_manual_install_takes_over_from_a_running_download(cfg_file, fake_update, monkeypatch):
    """正在下载时点「我已放入指定位置」：先停下下载，再装用户那份。"""
    target = _update_target()
    _place_manual(b"new")
    started = threading.Event()
    cancelled_seen = threading.Event()

    def slow_download(progress=None, cancelled=None, *, promote=True):
        started.set()
        for _ in range(500):
            if cancelled and cancelled():
                cancelled_seen.set()
                raise cf.TunnelError("cancelled")
            time.sleep(0.01)
        raise cf.TunnelError("cancelled")

    monkeypatch.setattr(cf, "download_binary", slow_download)
    ok, code = cf.start_update()
    assert ok, code
    assert started.wait(timeout=5), "下载线程没起来"

    ok, code = cf.install_manual()
    assert ok, code
    snapshot = _wait_update()
    assert snapshot["state"] == "done", snapshot
    assert snapshot["mode"] == "manual"
    assert cancelled_seen.is_set()                    # 项目内的下载确实被叫停了
    assert _read_bytes(target) == b"new"


def test_manual_update_endpoint_starts_the_manual_install(client, monkeypatch):
    calls = []
    monkeypatch.setattr(cf, "install_manual",
                        lambda: calls.append("manual") or (True, ""))
    body = client.post("/panel/api/public/cloudflared/update/manual").json()
    assert body["ok"] is True
    assert calls == ["manual"]


def test_panel_wires_the_manual_install_button_and_links():
    html = open(PANEL_HTML, encoding="utf-8").read()
    for needle in ("cfUpdateManualBtn", "installCloudflaredManual",
                   "cloudflared/update/manual", "cfUpdateManualPath",
                   "cfUpdateManualMirror", "cfUpdateManualOfficial",
                   "renderCfUpdateManual", "copyCfUpdateManual", "openCfUpdateManualUrl"):
        assert needle in html, needle
    assert "pubCfUpdateManualBtn: '我已放入指定位置'" in html
    assert "pubCfUpdateManualBtn: 'I already saved it'" in html
    # 点完之后别再写「正在停止下载」：那一刻下载已经停了
    assert "pubCfManualStopped: '已停止下载'" in html
    assert "pubCfManualStopped: 'Download stopped'" in html
    assert 'pubCfManualWaiting' not in html
    # 结果页要把这个按钮收起来（否则失败后按钮还挂着上一次的「已停止下载」）
    assert "manualBtn.hidden = true;" in html
    # 「我已放入指定位置」必须排在「取消更新」左边
    assert html.index('id="cfUpdateManualBtn"') < html.index('id="cfUpdateCancelBtn"')
