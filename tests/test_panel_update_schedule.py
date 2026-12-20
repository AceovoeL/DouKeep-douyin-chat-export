"""自动检查更新：固定每小时一次，服务启动时先检查一次，不提供用户开关。"""
import asyncio
import os

import pytest

from backend import control_panel as cp

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PANEL_HTML = os.path.join(ROOT, "backend", "panel", "static", "panel.html")


class _FakeTask:
    def __init__(self, coro):
        self.coro = coro
        self.cancelled = False

    def done(self):
        return self.cancelled

    def cancel(self):
        self.cancelled = True


def record_tasks(monkeypatch) -> list:
    created: list[_FakeTask] = []

    def fake_create_task(coro, **kwargs):
        created.append(_FakeTask(coro))
        coro.close()
        return created[-1]

    monkeypatch.setattr(cp.asyncio, "create_task", fake_create_task)
    return created


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    monkeypatch.setattr(cp, "_update_auto_check_state", {
        "task": None, "next_run": None, "last_run": None,
        "last_result": None, "running": False,
    })
    monkeypatch.setattr(cp, "_update_state", {**cp._update_state})


def test_interval_is_one_hour():
    assert cp.UPDATE_CHECK_INTERVAL == 3600


def test_startup_starts_the_checker(monkeypatch):
    tasks = record_tasks(monkeypatch)

    cp.start_update_check_on_startup()

    assert len(tasks) == 1
    assert cp._update_auto_check_state["task"] is not None
    assert cp._update_auto_check_state["next_run"] is not None


def test_loop_checks_immediately_then_sleeps_one_hour(monkeypatch):
    events = []
    sleeps = []

    async def fake_check():
        events.append("check")
        return {}

    class StopLoop(Exception):
        pass

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise StopLoop

    async def runner():
        monkeypatch.setattr(cp, "_run_update_check_once", fake_check)
        monkeypatch.setattr(cp.asyncio, "sleep", fake_sleep)
        with pytest.raises(StopLoop):
            await cp._update_check_loop()

    asyncio.run(runner())

    assert events == ["check", "check"]
    assert sleeps == [3600, 3600]


def test_check_failure_does_not_stop_the_loop(monkeypatch):
    async def boom(*, refresh=False):
        raise cp._UpdateCheckError("network")

    monkeypatch.setattr(cp, "_collect_update", boom)

    result = asyncio.run(cp._run_update_check_once())

    assert result["ok"] is False
    assert cp._update_auto_check_state["last_result"]["ok"] is False
    assert cp._update_auto_check_state["running"] is False


def test_payload_has_no_user_switch():
    cp._update_auto_check_state["next_run"] = 123.0
    payload = cp._update_auto_check_payload()
    assert payload["interval"] == 3600
    assert payload["next_run"] == 123.0
    for gone in ("enabled", "rule", "auto_update"):
        assert gone not in payload


def test_schedule_endpoints_are_removed():
    from fastapi.testclient import TestClient
    import backend.main as main

    client = TestClient(main.app)
    assert client.get("/panel/api/update/schedule").status_code == 404
    assert client.post("/panel/api/update/schedule", json={}).status_code in (404, 405)


def test_panel_has_no_toggle_and_shows_fixed_schedule_info():
    html = open(PANEL_HTML, encoding="utf-8").read()
    for gone in (
        'id="updateSchEnabled"', 'id="updateSchAuto"', 'id="updateSchSaveBtn"',
        "/panel/api/update/schedule", "saveAutoUpdateSwitch", "saveUpdateSchedule",
        "SCHED_UPDATE_IDS", "updateSchUI",
    ):
        assert gone not in html, gone
    assert 'data-i18n="aboutAutoCheckTitle"' in html
    assert "启动时检查一次，之后每小时检查一次" in html
    assert "renderAutoCheckInfo" in html
    assert "t('aboutAutoCheckNext'" not in html
    assert "t('aboutAutoCheckStarting'" not in html
