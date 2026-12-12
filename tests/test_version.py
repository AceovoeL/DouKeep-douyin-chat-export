"""版本号：发版时手写，和 commit 个数无关。

下面的换算表（序号 ↔ 三段版本号）只用来比较版本大小，
**不再**用来推导 VERSION —— 这里只验证换算是自洽的。
"""
from common import version


def test_first_commit_is_one_zero_zero():
    assert version.version_string(1) == "1.0.0"


def test_each_commit_bumps_patch():
    assert version.version_string(2) == "1.0.1"
    assert version.version_string(10) == "1.0.9"


def test_patch_rolls_over_into_minor():
    assert version.version_string(11) == "1.1.0"
    assert version.version_string(12) == "1.1.1"
    assert version.version_string(20) == "1.1.9"
    assert version.version_string(21) == "1.2.0"


def test_round_trip_commit_count():
    for count in (1, 2, 9, 10, 11, 12, 99, 100, 137):
        assert version.commit_count_for(version.version_string(count)) == count


def test_invalid_versions_are_rejected():
    for bad in ("", "1.0", "1.0.0.0", "v1.0.0", "1.0.x"):
        assert version.commit_count_for(bad) is None
        assert version.version_key(bad) == (0, 0, 0)


def test_out_of_range_numbers_still_compare():
    """老换算表只覆盖 1.x（1.0.0 → 1.9.9），但版本号本身还要能比大小：
    2.0.0、1.0.10 这种号「没有序号」不等于「不是版本号」。"""
    assert version.commit_count_for("2.0.0") is None
    assert version.commit_count_for("1.0.10") is None
    assert version.version_key("2.0.0") == (2, 0, 0)
    assert version.version_key("1.0.10") == (1, 0, 10)
    assert version.version_key("1.9.0") > version.version_key("1.8.6")
    assert version.version_key("2.0.0") > version.version_key("1.9.9")


def test_shipped_version_is_a_legal_version():
    """VERSION 必须是合法的三段版本号（能不能排大小比「有没有序号」更要紧）。

    老换算表只覆盖 1.x，项目升到 2.x 以后 VERSION 本来就没有对应序号；真正要保证的是
    「三段数字、能被 version_key 认出来、比旧版本号大」。
    """
    parts = version.VERSION.split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts), (
        f"VERSION 不是合法版本号: {version.VERSION}"
    )
    assert version.version_key(version.VERSION) != (0, 0, 0)


def test_repository_flags():
    assert version.is_fork_repository(version.REPOSITORY_URL)
    assert version.is_fork_repository(version.REPOSITORY_GIT_URL)
    assert version.is_fork_repository(version.REPOSITORY_URL + "/")
    assert not version.is_fork_repository(version.UPSTREAM_REPOSITORY_URL)
    assert not version.is_fork_repository("")


def test_legacy_repository_urls_still_count_as_this_project():
    """用户名改过（Ace-1016 → AceovoeL）：老机器上的 remote 还指着旧地址，
    一键更新不能因此突然说「不是本项目的更新源」。"""
    assert version.LEGACY_REPOSITORY_URLS, "改过名字就要留着旧地址"
    for url in version.LEGACY_REPOSITORY_URLS:
        assert version.is_fork_repository(url)
        assert version.is_fork_repository(url + ".git")
        assert version.is_fork_repository(url.upper())
    assert not version.is_fork_repository("https://github.com/someone-else/douyin-chat-export")
