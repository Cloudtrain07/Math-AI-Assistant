"""账号密码哈希：PBKDF2-HMAC-SHA256，独立随机盐，参数可升级。

存储格式：pbkdf2_sha256$<iterations>$<salt_hex>$<dk_hex>
- 每次生成哈希使用独立随机盐（secrets）；
- 迭代次数随哈希字符串保存：verify 按存储值校验，needs_upgrade 标记
  旧参数哈希——成功登录时用当前参数重哈希并写回（参数可升级）；
- 旧 JSON 导入时把明文密码转换为当前参数哈希，用户继续用原密码登录。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

ALGORITHM = "pbkdf2_sha256"

# 当前推荐参数：约 0.1s/次（本机单实例、登录频率低，兼顾可用性）。
# 只调大不调小：旧哈希按存储参数校验，登录成功后自动升级到此值。
CURRENT_ITERATIONS = 300_000
_DK_LEN = 32


def hash_password(plain: str, iterations: int = CURRENT_ITERATIONS) -> str:
    """生成带独立随机盐的 PBKDF2 哈希（格式见模块说明）。"""
    if iterations < 1:
        raise ValueError("迭代次数必须为正整数")
    plain = plain or ""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt, iterations, dklen=_DK_LEN)
    return f"{ALGORITHM}${iterations}${salt.hex()}${dk.hex()}"


def verify_password(plain: str, encoded: str) -> bool:
    """按存储参数校验明文密码；格式非法一律 False，不抛异常。"""
    try:
        algorithm, iterations_raw, salt_hex, dk_hex = (encoded or "").split("$")
        if algorithm != ALGORITHM:
            return False
        iterations = int(iterations_raw)
        if iterations < 1:
            return False
        expected = bytes.fromhex(dk_hex)
        actual = hashlib.pbkdf2_hmac(
            "sha256", (plain or "").encode("utf-8"), bytes.fromhex(salt_hex), iterations,
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def needs_upgrade(encoded: str) -> bool:
    """存储哈希是否低于当前推荐参数（登录成功后据此升级）。"""
    try:
        _, iterations_raw, _, _ = (encoded or "").split("$")
        return int(iterations_raw) < CURRENT_ITERATIONS
    except (ValueError, TypeError):
        return False
