"""装上新版后只跑一次的自动升级。

为什么需要：每次发版都可能往 `config/panel_config.json` 或数据库里加字段。
别人是「一键更新」上来的，**他们原来的配置文件不会被人手改**，所以新代码必须能读老格式；
如果确实需要补字段，就在这里补一次。

怎么保证只跑一次：每条迁移做完都在配置的 `migrations` 里记一笔
（名字 + 时间 + 当时的版本号）。启动时先看有没有这一笔，有就跳过 —— 所以装上这次更新后的
第一次启动会跑，之后永远不再跑。

几条底线：
* 只有迁移体**完整成功**才记账；中途出错只打日志、不挡启动，下次启动重试。
* 配置文件本身坏了（JSON 解析不了）时**跳过且不覆盖文件**，留给用户自己恢复 ——
  绝不能为了「迁移成功」把用户的设置冲掉。
* 不碰 `data/` 里的聊天记录；数据库加列交给 `common.db.init_db()`（幂等）。
"""
from __future__ import annotations

import time

from common import config
from common.i18n import log_text


def _applied(cfg: dict) -> dict:
    """配置里已经跑过哪些迁移（结构不对就当没跑过）。"""
    record = cfg.get("migrations")
    return record if isinstance(record, dict) else {}


def _fixpack_2026_12(cfg: dict) -> None:
    """令牌过期时间 + 迁移标记本身。"""
    # 老配置里的 api_token 没有签发时间：补成现在，免得升级后立刻被判过期。
    # 其它字段（密码哈希、设备名单…）新代码都能直接读老格式，不需要在这里动。
    token = cfg.get("api_token")
    if token and not cfg.get("api_token_issued_at"):
        cfg["api_token_issued_at"] = int(time.time())


#: (名字, 迁移体)。名字一旦发布就不再改，改了就等于换了一条新迁移。
MIGRATIONS = (
    ("fixpack-2026-12", _fixpack_2026_12),
)


def _version() -> str:
    try:
        from common.version import VERSION
        return VERSION
    except Exception:                                # noqa: BLE001
        return ""


def run_once() -> list[str]:
    """把还没跑过的迁移各跑一次，返回这次真正跑了的名字（给日志用）。"""
    try:
        cfg = config.load_config_strict()
    except config.ConfigCorrupt:
        print(log_text("[!] panel_config.json 读不出来，本次跳过自动升级（不会覆盖你的配置）"), flush=True)
        return []
    except OSError as exc:
        print(log_text(f"[!] 读配置失败（{exc}），本次跳过自动升级"), flush=True)
        return []

    done = _applied(cfg)
    ran: list[str] = []
    for name, body in MIGRATIONS:
        if name in done:
            continue
        try:
            body(cfg)
            record = cfg.get("migrations")
            record = dict(record) if isinstance(record, dict) else {}
            record[name] = {"applied_at": int(time.time()), "version": _version()}
            cfg["migrations"] = record
            ran.append(name)
        except Exception as exc:                     # noqa: BLE001 —— 迁移失败不该拦住启动
            print(log_text(f"[!] 自动升级 {name} 没跑完（{exc}），下次启动再试"), flush=True)
    if ran:
        config.save_config(cfg)
        print(log_text(f"[i] 已完成一次性自动升级：{'、'.join(ran)}"), flush=True)
    return ran
