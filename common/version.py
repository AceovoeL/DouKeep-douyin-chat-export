"""版本号与仓库信息（控制面板「关于」页的数据来源）。

版本号就是**发版时手写的那个号**，写在下面的 VERSION 里，和仓库有几个 commit 没有
关系 —— 改动攒着一次发版、或者按计划跳号（1.4.4 → 1.6.0），都属正常。

判断「有没有新版本」时，本地版本读 VERSION，远端版本直接读 GitHub 上最新的 Release
标签（vX.Y.Z，见 backend/control_panel.py），两边按版本号比大小。

下面的 version_string / commit_count_for 只是老代码留下的换算表（把版本号翻译成
数字），给版本号排序用，不再用来推导 VERSION。
"""

from __future__ import annotations

import os

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 本项目当前版本（发版时手写的号，不跟 commit 数挂钩）。
#: 2026-10-03 迁到新仓库 DouKeep-douyin-chat-export（从空仓库重开、旧历史不带过去），
#: 版本号随新仓库从 1.0.0 重新开始。
VERSION = "1.9.0"

#: 老换算表按 1.x 写（1.0.0 → 1.9.9），现在只给 version_string / commit_count_for 用；
#: 版本比较走 version_key，跨大版本号（比如 2.0.0）也能正常比大小。
_BASE_MAJOR = 1
_STEPS_PER_MINOR = 10

#: 本仓库（fork 后的维护仓库，更新功能从这里拉取）。产品名仍是 douyin-chat-export，
#: 只有 GitHub 仓库名带 DouKeep 前缀。
REPOSITORY_URL = "https://github.com/AceovoeL/DouKeep-douyin-chat-export"
REPOSITORY_GIT_URL = REPOSITORY_URL + ".git"
REPOSITORY_SLUG = "AceovoeL/DouKeep-douyin-chat-export"
REPOSITORY_BRANCH = "main"

#: 改过名字的老地址。仓库先改过用户名（Ace-1016 → AceovoeL），2026-10-03 又整体迁到
#: 新仓库 DouKeep-douyin-chat-export。别的机器上 clone 下来的 remote 还指着这些旧地址，
#: GitHub 自己会 301 过去，但这里比的是字符串 —— 一并认，免得那些机器上「一键更新」
#: 突然说「不是本项目的更新源」。
LEGACY_REPOSITORY_URLS = (
    "https://github.com/AceovoeL/douyin-chat-export",
    "https://github.com/Ace-1016/douyin-chat-export",
)

#: 上游原创仓库（本项目基于它修改而来）。
UPSTREAM_REPOSITORY_URL = "https://github.com/TeamBreakerr/douyin-chat-export"
UPSTREAM_REPOSITORY_SLUG = "TeamBreakerr/douyin-chat-export"

AUTHOR = "AceovoeL"
AUTHOR_URL = "https://github.com/AceovoeL"
UPSTREAM_AUTHOR = "TeamBreakerr"
LICENSE_NAME = "MIT"


def version_string(commit_count: int) -> str:
    """把序号换算成三段版本号（1 → 1.0.0）。只用于老逻辑，不再推导 VERSION。"""
    if commit_count < 1:
        raise ValueError("commit_count must be >= 1")
    n = commit_count - 1                       # 第一个 commit 是 1.0.0
    minor, patch = divmod(n, _STEPS_PER_MINOR)  # 1.0.9 的下一位进位到 1.1.0
    return f"{_BASE_MAJOR}.{minor}.{patch}"


def commit_count_for(version: str) -> int | None:
    """版本号换算成序号；格式不对时返回 None。

    只用来比较版本大小，**不代表** VERSION 和第几个 commit 有什么
    对应关系 —— 发版号是手写的。
    """
    parts = str(version).strip().split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    major, minor, patch = (int(p) for p in parts)
    if major != _BASE_MAJOR or patch >= _STEPS_PER_MINOR:
        return None
    return minor * _STEPS_PER_MINOR + patch + 1


def version_key(version: str) -> tuple[int, int, int]:
    """把版本号变成可比较的元组，非法版本当作 0.0.0（只看版本号，不看 commit）。

    不要求第一位等于 _BASE_MAJOR：像 2.0.0 这种跳大版本的号也要能比大小，
    不然升上大版本以后，「检查更新」会把它当成读不到版本号。
    """
    parts = str(version).strip().split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return (0, 0, 0)
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def format_version_history(labels: list[str]) -> str:
    """把版本号标签拼成「1.0.0 → 1.1.1」，给提示文案用。"""
    return " → ".join(labels)


def is_fork_repository(url: str | None = None) -> bool:
    """配置里的远端是不是本项目的仓库（用来决定要不要提供一键更新）。

    改过用户名之后，老地址（见 LEGACY_REPOSITORY_URLS）也算数。
    """
    remote = (url or "").strip().rstrip("/").lower()
    if remote.endswith(".git"):
        remote = remote[:-4]
    known = {REPOSITORY_URL.lower()}
    known.update(item.lower() for item in LEGACY_REPOSITORY_URLS)
    return remote in known
