"""密码哈希与校验（面板密码、访问密码共用）。

为什么不是直接 sha256：那样的摘要是「固定算法、无盐、单次」，一旦配置文件泄漏，
现成的对照表可以直接反查出明文；两台机器用同一个密码，摘要还一模一样。

这里统一用 PBKDF2-HMAC-SHA256：每次生成一个随机盐，迭代 20 万次，存成
```pbkdf2_sha256$迭代次数$盐$哈希```（盐和哈希都是十六进制）。

**老配置照常能读**：旧版本存的是 64 位十六进制的 sha256，`verify()` 认得它；
`needs_rehash()` 会在用户下次输对密码时返回 True，调用方趁机把它原地升级成新格式
（明文只在那一刻有，不升级就永远没法换算法）。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets

#: 算法标记（存在配置里的字符串开头）
ALGORITHM = "pbkdf2_sha256"
#: 迭代次数：20 万次在普通电脑上约 0.1 秒，只在输密码时发生一次
ITERATIONS = 200_000
#: 盐的长度（字节）
SALT_BYTES = 16
#: 旧版本的摘要长度（十六进制字符数），用来认「这是老格式」
_LEGACY_HEX_LEN = 64


def hash_password(password: str) -> str:
    """生成新格式的哈希字符串。"""
    salt = secrets.token_bytes(SALT_BYTES)
    derived = hashlib.pbkdf2_hmac(
        "sha256", str(password).encode("utf-8"), salt, ITERATIONS,
    )
    return f"{ALGORITHM}${ITERATIONS}${salt.hex()}${derived.hex()}"


def is_legacy(stored: str | None) -> bool:
    """`stored` 是不是旧版本那种 64 位十六进制 sha256。"""
    text = str(stored or "")
    return len(text) == _LEGACY_HEX_LEN and all(ch in "0123456789abcdefABCDEF" for ch in text)


def verify(password: str, stored: str | None) -> bool:
    """密码对不对。`stored` 是配置里存的那一串（新旧两种格式都认）。"""
    text = str(stored or "")
    if not text:
        return False
    candidate = str(password).encode("utf-8")
    if is_legacy(text):
        # 旧格式：单次 sha256。必须走 hmac.compare_digest，避免按字节比较的时序差异。
        return hmac.compare_digest(hashlib.sha256(candidate).hexdigest(), text.lower())
    parts = text.split("$")
    if len(parts) != 4 or parts[0] != ALGORITHM:
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
    except (TypeError, ValueError):
        return False
    if iterations <= 0:
        return False
    derived = hashlib.pbkdf2_hmac("sha256", candidate, salt, iterations)
    return hmac.compare_digest(derived.hex(), parts[3].lower())


def needs_rehash(stored: str | None) -> bool:
    """这份哈希该不该换成新格式（旧格式、或者迭代次数偏低的都要换）。"""
    text = str(stored or "")
    if not text:
        return False
    if is_legacy(text):
        return True
    parts = text.split("$")
    if len(parts) != 4 or parts[0] != ALGORITHM:
        return True                      # 认不出来的一律重算，别留个不知道强度的旧值
    try:
        return int(parts[1]) < ITERATIONS
    except (TypeError, ValueError):
        return True
