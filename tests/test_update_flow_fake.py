"""本地伪造一次可用更新：验证代码包覆盖、待重启提示和确认重启流程。"""
import asyncio
import io
import os
import zipfile

import pytest

from backend import control_panel as cp
from common import version
from tools import update as updater

ARCHIVE_ROOT = "fake-repo-main"


def make_archive(entries: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, payload in entries.items():
            archive.writestr(f"{ARCHIVE_ROOT}/{name}", payload)
    return buffer.getvalue()


def test_fake_update_archive_overwrites_temp_project(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "common").mkdir(parents=True)
    (repo / "common" / "version.py").write_text('VERSION = "2.2.0"\n', encoding="utf-8")
    (repo / "data").mkdir()
    (repo / "data" / "chat.txt").write_text("keep data", encoding="utf-8")
    (repo / "config").mkdir()
    (repo / "config" / "panel.json").write_text("keep config", encoding="utf-8")

    monkeypatch.setattr(updater, "REPO_ROOT", str(repo))
    monkeypatch.setattr(updater, "FRONTEND_DIR", str(repo / "frontend"))
    monkeypatch.setattr(updater.github_auth, "load", lambda: "")
    fake = make_archive({
        "common/version.py": 'VERSION = "9.9.9"\n'.encode("utf-8"),
        "README.md": b"fake update\n",
        "data/evil.txt": b"must not write",
        "config/evil.txt": b"must not write",
    })
    monkeypatch.setattr(updater, "download_code_archive", lambda slug, branch, token: fake)
    monkeypatch.setattr(updater, "install_and_build", lambda: 0)

    assert updater.main([]) == 0

    assert updater.version_on_disk() == "9.9.9"
    assert (repo / "README.md").read_text(encoding="utf-8") == "fake update\n"
    assert (repo / "data" / "chat.txt").read_text(encoding="utf-8") == "keep data"
    assert (repo / "config" / "panel.json").read_text(encoding="utf-8") == "keep config"
    assert not (repo / "data" / "evil.txt").exists()
    assert not (repo / "config" / "evil.txt").exists()
    backups = list((repo / "config" / "update-backups").glob("*/common/version.py"))
    assert backups and "2.2.0" in backups[0].read_text(encoding="utf-8")


def test_auto_check_downloads_then_waits_for_user_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(cp, "_update_auto_check_state", {
        "task": None, "next_run": None, "last_run": None,
        "last_result": None, "running": False,
    })
    monkeypatch.setattr(cp, "_update_state", {**cp._update_state})
    monkeypatch.setattr(cp, "UPDATE_LOG_PATH", str(tmp_path / "update.log"))
    monkeypatch.setattr(cp, "UPDATE_DONE_PATH", str(tmp_path / "update-done.json"))

    async def fake_collect(*, refresh=False):
        return {
            "ok": True, "update_available": True,
            "current_version": version.VERSION, "remote_version": "9.9.9",
            "versions": [{"version": "9.9.9", "body": "## 功能新增\n1. 伪造更新",
                          "date": "2026-12-20", "url": "https://example.test/v9.9.9"}],
        }

    async def fake_notify(title, desp):
        return None

    monkeypatch.setattr(cp, "_collect_update", fake_collect)
    monkeypatch.setattr(cp, "_notify_new_version", fake_notify)

    class _Proc:
        returncode = 0

        async def wait(self):
            return 0

    async def fake_exec(*args, **kwargs):
        return _Proc()

    monkeypatch.setattr(cp.asyncio, "create_subprocess_exec", fake_exec)
    spawned = []
    monkeypatch.setattr(cp, "_server_cli_address", lambda: ("127.0.0.1", 8123))
    monkeypatch.setattr(cp, "_new_code_imports_ok", lambda: (True, ""))
    monkeypatch.setattr(cp, "_spawn_restart_helper",
                        lambda host, port: spawned.append((host, port)) or True)

    async def fake_exit():
        return None

    monkeypatch.setattr(cp, "_exit_for_restart", fake_exit)

    async def scenario():
        await cp._run_update_check_once()
        for _ in range(200):
            await asyncio.sleep(0.01)
            if cp._update_state["status"] == "completed":
                break
        assert cp._update_state["status"] == "completed"
        assert cp._update_state["restart_required"] is True
        assert cp._update_state["to_version"] == "9.9.9"
        assert cp._update_state["versions"][0]["version"] == "9.9.9"
        assert spawned == [], "下载替换后不能自己重启"

        pending = cp._pending_update_payload()
        assert pending["update_ready"] is True
        assert pending["versions"][0]["body"].endswith("伪造更新")

        result = await cp._restart_update_after_download()
        await asyncio.sleep(0)
        assert result["ok"] is True and result["restarting"] is True

    asyncio.run(scenario())

    assert spawned == [("127.0.0.1", 8123)]
    assert os.path.exists(tmp_path / "update-done.json")
