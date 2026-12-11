"""数据库敏感凭证静态加密工具（基于 AES-256-GCM，使用 SECRET_KEY 派生密钥）。

向后兼容设计：
- 密文统一带 `enc:v1:` 前缀（Base64 编码的 12B nonce + 16B GCM tag + ciphertext）；
- `decrypt_credential()` 遇到未带前缀的旧版明文记录直接原样返回，平滑兼容历史数据库；
- `encrypt_credential()` 幂等，已加密文本不会重复加密。
"""

import base64
import hashlib
import logging
import os
from typing import Optional

from Crypto.Cipher import AES

from src.configs import app_config

logger = logging.getLogger(__name__)

ENC_PREFIX = "enc:v1:"
_NONCE_LEN = 12
_TAG_LEN = 16


def _derive_aes_key(secret: Optional[str] = None) -> bytes:
    """基于应用 SECRET_KEY 通过域分离 SHA-256 派生 32 字节 AES-256 密钥。"""
    raw = secret if secret is not None else app_config.SECRET_KEY
    return hashlib.sha256(f"pan-relay:cred:v1:{raw}".encode("utf-8")).digest()


def is_encrypted_credential(value: Optional[str]) -> bool:
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def encrypt_credential(plaintext: Optional[str], secret: Optional[str] = None) -> str:
    """将网盘 Cookie / Token 加密为 `enc:v1:...` 密文（空串或已加密值直接透传）。"""
    if plaintext is None:
        return ""
    text = str(plaintext)
    if not text or is_encrypted_credential(text):
        return text

    key = _derive_aes_key(secret)
    nonce = os.urandom(_NONCE_LEN)
    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
    ciphertext, tag = cipher.encrypt_and_digest(text.encode("utf-8"))
    packed = base64.urlsafe_b64encode(nonce + tag + ciphertext).decode("ascii")
    return f"{ENC_PREFIX}{packed}"


def decrypt_credential(stored_value: Optional[str], secret: Optional[str] = None) -> str:
    """解密 `enc:v1:...` 密文；非加密历史明文直接原样返回。"""
    if not stored_value:
        return ""
    text = str(stored_value)
    if not is_encrypted_credential(text):
        return text

    encoded = text[len(ENC_PREFIX):]
    try:
        blob = base64.urlsafe_b64decode(encoded.encode("ascii"))
        if len(blob) < _NONCE_LEN + _TAG_LEN:
            raise ValueError("密文长度不足")
        nonce = blob[:_NONCE_LEN]
        tag = blob[_NONCE_LEN:_NONCE_LEN + _TAG_LEN]
        ciphertext = blob[_NONCE_LEN + _TAG_LEN:]
        key = _derive_aes_key(secret)
        cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
        return cipher.decrypt_and_verify(ciphertext, tag).decode("utf-8")
    except Exception as exc:
        logger.error("解密网盘凭证失败（请确认 SECRET_KEY 未发生变更）: %s", exc)
        return ""
