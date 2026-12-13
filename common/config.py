"""Load/save the panel config (config/panel_config.json).

Centralizes the atomic write + corrupt-file fallback that previously lived in
`backend/control_panel.py` (`_load_config`/`_save_config`) and the password-hash
read in `backend/main.py` (`_get_password_hash`). Reads `common.paths.CONFIG_PATH`
at call time so tests can repoint it.
"""
import json
import os
import subprocess
import time

from common import paths
from common.i18n import log_text

#: 持久 API token 的有效期（秒）。到期后外部程序要重新生成一个新的。
API_TOKEN_TTL = 180 * 24 * 3600


class ConfigCorrupt(Exception):
    """配置文件存在但读不出来（JSON 坏了 / 不是 UTF-8）。"""


def _defaults() -> dict:
    # A fresh dict (with a fresh list) each call, so callers that mutate the
    # returned config in place can't pollute a shared default.
    return {"custom_filters": [], "schedule": ""}


def load_config() -> dict:
    # Open-and-catch (no os.path.exists pre-check) so a file deleted mid-call
    # can't raise FileNotFoundError out to the auth path as an HTTP 500.
    try:
        with open(paths.CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return _defaults()  # no config yet — normal, stay silent
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        # Don't let a corrupted config file block service startup —
        # fall back to defaults and let the next save overwrite it.
        print(log_text(f"[!] panel_config.json 损坏 ({e})，使用默认配置"))
        return _defaults()


def load_config_strict() -> dict:
    """跟 `load_config()` 一样读，但配置文件坏了要抛 `ConfigCorrupt`。

    一次性升级脚本用它：宁可这轮不升级，也不能把用户那份读不出来的配置当成「默认配置」
    写回去 —— 那样等于把密码、设备名单、令牌全清掉。
    """
    try:
        with open(paths.CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return _defaults()
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ConfigCorrupt(str(e)) from e


def _restrict_permissions(path: str) -> None:
    """让配置文件只有当前用户能读写。

    里面存着密码哈希、API token 和信任设备的凭据摘要。POSIX 上直接 chmod；Windows 上
    没有 chmod 可用，试着让 icacls 把继承去掉、只留当前用户。**尽力而为**：失败只记一行，
    绝不能因为改不了权限就不让服务起来。
    """
    try:
        if os.name != "nt":
            os.chmod(path, 0o600)
            return
        user = os.environ.get("USERNAME") or ""
        domain = os.environ.get("USERDOMAIN") or ""
        if not user:
            return
        account = f"{domain}\\{user}" if domain else user
        subprocess.run(
            ["icacls", path, "/inheritance:r", "/grant:r", f"{account}:(F)"],
            capture_output=True, timeout=10,
        )
    except Exception as exc:                      # noqa: BLE001 —— 权限收紧失败不影响功能
        print(log_text(f"[!] 没能收紧配置文件权限（{exc}），不影响使用"))


def save_config(cfg: dict) -> None:
    path = paths.CONFIG_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Atomic write: serialize to tmp file then rename, so a crash mid-write
    # (e.g. UnicodeEncodeError on Windows gbk) can't leave a half-written file.
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    _restrict_permissions(tmp_path)
    os.replace(tmp_path, path)


def get_password_hash() -> str | None:
    """Return the configured password hash, or None if unset/missing/corrupt."""
    return load_config().get("password_hash") or None


def get_api_token() -> str | None:
    """Return the persistent API token, or None if not yet generated."""
    return load_config().get("api_token") or None


def api_token_expires_at(cfg: dict | None = None) -> int | None:
    """API token 的到期时间戳；配置里没有签发时间（老配置）时返回 None。"""
    cfg = load_config() if cfg is None else cfg
    try:
        issued = int(cfg.get("api_token_issued_at") or 0)
    except (TypeError, ValueError):
        return None
    return issued + API_TOKEN_TTL if issued > 0 else None


def ensure_api_token() -> str:
    """Return the persistent API token, generating and saving one on first call.

    The token authorizes read-only /api/ access for external programs
    (Authorization: Bearer <token>); it survives restarts and expires
    `API_TOKEN_TTL` after it was issued (see `rotate_api_token()`).
    """
    cfg = load_config()
    token = cfg.get("api_token")
    if not token:
        import secrets

        token = secrets.token_urlsafe(32)
        cfg["api_token"] = token
        cfg["api_token_issued_at"] = int(time.time())
        save_config(cfg)
        print(log_text("[i] 已生成 API token（panel_config.json 的 api_token 字段）"))
    elif not cfg.get("api_token_issued_at"):
        # 老配置没记签发时间：补上（一次性升级脚本也会做同样的事）。
        cfg["api_token_issued_at"] = int(time.time())
        save_config(cfg)
    return token


def rotate_api_token() -> dict:
    """换一个全新的 API token（旧 token 立刻失效）。

    返回 `{"token", "issued_at", "expires_at"}`。
    """
    import secrets

    issued = int(time.time())
    token = secrets.token_urlsafe(32)
    cfg = load_config()
    cfg["api_token"] = token
    cfg["api_token_issued_at"] = issued
    save_config(cfg)
    return {"token": token, "issued_at": issued, "expires_at": issued + API_TOKEN_TTL}
