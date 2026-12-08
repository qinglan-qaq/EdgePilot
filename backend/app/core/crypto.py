"""API Key 等敏感字段的对称加密（Fernet）。

密钥只能来自独立配置 ``SECRET_ENCRYPTION_KEY``（必须是 Fernet 可用的
32 字节 urlsafe-base64 密钥）。不再从 ``jwt_secret`` 派生：JWT secret
泄露不得同时暴露已存密钥。任何时候都不记录明文或密文。
"""

from cryptography.fernet import Fernet

from app.core.config import get_settings


def get_fernet() -> Fernet:
    key = get_settings().secret_encryption_key
    if not key:
        raise RuntimeError("SECRET_ENCRYPTION_KEY is required")
    try:
        return Fernet(key.encode())
    except Exception as exc:  # noqa: BLE001 - 上下文只补充配置名，不回显值
        raise RuntimeError("SECRET_ENCRYPTION_KEY is not a valid Fernet key") from exc


def encrypt_key(plain: str) -> str:
    """加密明文密钥，返回可直接落库的字符串。"""
    return get_fernet().encrypt(plain.encode()).decode()


def decrypt_key(enc: str) -> str:
    """还原 ``encrypt_key`` 生成的密文。"""
    return get_fernet().decrypt(enc.encode()).decode()
