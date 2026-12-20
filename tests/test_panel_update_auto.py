"""自动检查发现新版本：直接下载替换代码、不自动重启，等用户确认后再重启。"""
import asyncio
import json
import os

import pytest

from backend import control_panel as cp
from common import version

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PANEL_HTML = os.path.join(ROOT, "backend", "panel", "static", "panel.html")
VIEWER_APP = os.path.join(ROOT, "frontend", "src", "App.vue")
VIEWER_MODAL = os.path.join(ROOT, "frontend", "src", "components", "UpdateRestartModal.vue")


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    monkeypatch.setattr(cp, "_update_auto_check_state", {
        "task": None, "next_run": None, "last_run": None,
        "last_result": None, "running": False,
    })
    monkeypatch.setattr(cp, "_update_state", {**cp._update_state})
    monkeypatch.setattr(cp, "_job_is_running", lambda job: False)


def _check_result(**overrides) -> dict:
    result = {
        "ok": True, "update_available": True, "current_version": version.VERSION,
        "remote_version": "9.9.9",
        "versions": [{"version": "9.9.9", "body": "## 功能新增\n1. 某个新功能"}],
    }
    result.update(overrides)
    return result


@pytest.fixture
def notifications(monkeypatch) -> list:
    sent: list[tuple[str, str]] = []

    async def fake_notify(title, desp):
        sent.append((title, desp))

    monkeypatch.setattr(cp, "_notify_new_version", fake_notify)
    return sent


def test_new_version_starts_download_without_restart(monkeypatch, notifications):
    seen: list[dict] = []

    def fake_start(check, *, want_restart, notify):
        seen.append({"to": check["remote_version"],
                     "want_restart": want_restart, "notify": notify})
        return {"status": "started", "from_version": version.VERSION,
                "to_version": check["remote_version"], "auto_restart": False}

    monkeypatch.setattr(cp, "_start_update_task", fake_start)

    auto = asyncio.run(cp._handle_new_version(_check_result()))

    assert auto == {"action": "started"}
    assert seen == [{"to": "9.9.9", "want_restart": False, "notify": True}]
    assert "开始自动更新" in notifications[0][0]
    assert "不会自动重启" in notifications[0][1]


def test_auto_check_has_no_user_switch_or_gate(monkeypatch, notifications):
    monkeypatch.setattr(cp, "_job_is_running", lambda job: True)

    seen: list[dict] = []
    monkeypatch.setattr(cp, "_start_update_task", lambda check, **kwargs: (
        seen.append(kwargs) or {"status": "started", "from_version": version.VERSION,
                                "to_version": check["remote_version"], "auto_restart": False}
    ))

    assert asyncio.run(cp._handle_new_version(_check_result())) == {"action": "started"}
    assert seen and seen[0]["want_restart"] is False
    assert not hasattr(cp, "_auto_update_gate")
    assert not hasattr(cp, "_update_schedule_state")
    assert not hasattr(cp, "_busy_job_labels")


def test_update_already_running_skips_duplicate(monkeypatch, notifications):
    cp._update_state["status"] = "running"
    called = []
    monkeypatch.setattr(cp, "_start_update_task", lambda *a, **k: called.append(1))

    auto = asyncio.run(cp._handle_new_version(_check_result()))

    assert auto == {"action": "skipped", "code": "updating", "detail": ""}
    assert called == []


def test_ready_update_is_not_downloaded_again_while_waiting_for_restart(monkeypatch, notifications):
    cp._update_state.update({"status": "completed", "restart_required": True})
    called = []
    monkeypatch.setattr(cp, "_start_update_task", lambda *a, **k: called.append(1))

    auto = asyncio.run(cp._handle_new_version(_check_result()))

    assert auto == {"action": "skipped", "code": "updating", "detail": ""}
    assert called == []


def test_scheduled_check_records_the_outcome(monkeypatch, notifications):
    async def fake_collect(*, refresh=False):
        return _check_result()

    monkeypatch.setattr(cp, "_collect_update", fake_collect)
    monkeypatch.setattr(cp, "_start_update_task", lambda check, **kwargs: {
        "status": "started", "from_version": version.VERSION,
        "to_version": check["remote_version"], "auto_restart": False,
    })

    asyncio.run(cp._run_update_check_once())

    last = cp._update_auto_check_state["last_result"]
    assert last["update_available"] is True
    assert last["auto_update"] == {"action": "started"}


def test_finish_without_restart_marks_update_ready(monkeypatch, notifications):
    cp._update_state.update({
        "from_version": "1.0.0", "to_version": "9.9.9",
        "versions": [{"version": "9.9.9", "body": "## 功能新增\n1. 某个新功能"}],
    })

    asyncio.run(cp._finish_update_after_success("9.9.9", None, notify=True))

    assert cp._update_state["status"] == "completed"
    assert cp._update_state["restart_required"] is True
    assert "重启服务后生效" in cp._update_state["message"]
    assert "已就绪" in notifications[0][0]
    payload = cp._pending_update_payload()
    assert payload["update_ready"] is True
    assert payload["to_version"] == "9.9.9"
    assert payload["versions"][0]["version"] == "9.9.9"


def test_pending_payload_is_empty_while_update_is_running():
    cp._update_state.update({"status": "running", "restart_required": False})
    assert cp._pending_update_payload()["update_ready"] is False


def test_update_status_exposes_auto_check_and_restart_required():
    cp._update_state.update({"status": "completed", "restart_required": True})
    payload = asyncio.run(cp.update_status())
    assert payload["restart_required"] is True
    assert payload["auto_check"]["interval"] == 3600
    assert "schedule" not in payload


def test_confirm_restart_spawns_helper_and_marks_restarting(monkeypatch, tmp_path):
    events: list = []
    record_path = tmp_path / "update-done.json"
    monkeypatch.setattr(cp, "UPDATE_DONE_PATH", str(record_path))
    monkeypatch.setattr(cp, "_server_cli_address", lambda: ("127.0.0.1", 8123))
    monkeypatch.setattr(cp, "_new_code_imports_ok", lambda: (True, ""))
    monkeypatch.setattr(cp, "_spawn_restart_helper",
                        lambda host, port: events.append(("spawn", host, port)) or True)

    created: list = []

    def fake_create_task(coro):
        created.append(coro)
        coro.close()
        return None

    monkeypatch.setattr(cp.asyncio, "create_task", fake_create_task)
    cp._update_state.update({
        "status": "completed", "restart_required": True,
        "from_version": "1.0.0", "to_version": "9.9.9",
        "versions": [{"version": "9.9.9", "body": "## 功能新增\n1. 某个新功能"}],
    })

    result = asyncio.run(cp._restart_update_after_download())

    assert result == {"ok": True, "restarting": True, "to_version": "9.9.9"}
    assert events == [("spawn", "127.0.0.1", 8123)]
    assert cp._update_state["status"] == "restarting"
    assert cp._update_state["restart_required"] is False
    assert len(created) == 1
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["to_version"] == "9.9.9"


def test_confirm_restart_rejects_when_no_update_is_ready():
    cp._update_state.update({"status": "idle", "restart_required": False})
    response = asyncio.run(cp._restart_update_after_download())
    assert response.status_code == 409
    assert json.loads(response.body)["code"] == "no_update"


def test_confirm_restart_stops_on_broken_new_code(monkeypatch):
    monkeypatch.setattr(cp, "_server_cli_address", lambda: ("127.0.0.1", 8123))
    monkeypatch.setattr(cp, "_new_code_imports_ok", lambda: (False, "SyntaxError: bad"))
    monkeypatch.setattr(cp, "_spawn_restart_helper",
                        lambda host, port: pytest.fail("自检没过不应启动重启助手"))
    cp._update_state.update({"status": "completed", "restart_required": True})

    response = asyncio.run(cp._restart_update_after_download())

    assert response.status_code == 409
    body = json.loads(response.body)
    assert body["code"] == "import_failed"
    assert cp._update_state["status"] == "failed"
    assert cp._update_state["restart_required"] is False


def test_confirm_restart_keeps_pending_when_helper_fails(monkeypatch):
    monkeypatch.setattr(cp, "_server_cli_address", lambda: ("127.0.0.1", 8123))
    monkeypatch.setattr(cp, "_new_code_imports_ok", lambda: (True, ""))
    monkeypatch.setattr(cp, "_spawn_restart_helper", lambda host, port: False)
    cp._update_state.update({"status": "completed", "restart_required": True})

    response = asyncio.run(cp._restart_update_after_download())

    assert response.status_code == 500
    assert cp._update_state["status"] == "completed"
    assert cp._update_state["restart_required"] is True


def test_panel_and_viewer_share_the_same_ready_modal_ui():
    panel = open(PANEL_HTML, encoding="utf-8").read()
    viewer = open(VIEWER_MODAL, encoding="utf-8").read()
    app_vue = open(VIEWER_APP, encoding="utf-8").read()

    for text in ('id="updateReadyModal"', 'id="updateReadyRestart"', 'id="updateReadyLater"',
                 "/panel/api/update/pending", "/panel/api/update/restart",
                 "新版本已就绪", "稍后再说", "重启服务"):
        assert text in panel, text
    for text in ("/api/update/pending", "/api/update/restart",
                 "新版本已就绪", "稍后再说", "重启服务"):
        assert text in viewer, text
    assert "UpdateRestartModal" in app_vue
    assert "/api/update/pending" in app_vue
    for token in ("confirm-modal", "confirm-dialog ab-dialog", "confirm-head",
                  "ab-icon", "ab-version-range", "ab-rels", "ab-dialog-note", "confirm-actions"):
        assert token in panel, token
        assert token in viewer, token
    assert panel.count("aboutUpdateReadyTitle:") == 2
    assert panel.count("aboutUpdateRestartNow:") == 2


def test_run_update_failure_clears_restart_required(monkeypatch, tmp_path):
    log_path = tmp_path / "update.log"
    monkeypatch.setattr(cp, "UPDATE_LOG_PATH", str(log_path))
    reported: list = []

    async def fake_report(message, detail=""):
        reported.append((message, detail))

    class _Proc:
        returncode = 3

        async def wait(self):
            return 3

    async def fake_exec(*args, **kwargs):
        return _Proc()

    monkeypatch.setattr(cp.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(cp, "_report_auto_update_problem", fake_report)
    cp._update_state["restart_required"] = True

    asyncio.run(cp._run_update("1.3.1", "1.3.2", restart=None, notify=True))

    assert cp._update_state["status"] == "failed"
    assert cp._update_state["restart_required"] is False
    assert reported and "自动更新失败" in reported[0][0]
