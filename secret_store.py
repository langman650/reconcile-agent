"""配置信息的加密存储：给数据源连接里的敏感字段（MySQL 密码）做对称加密。

密钥来源：环境变量 DS_SECRET_KEY（Fernet 密钥，base64 32 字节）。
生成密钥：python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

安全设计（fail closed）：
  - 没有 DS_SECRET_KEY 时，encrypt() 直接抛错——宁可存不下配置，也不明文落盘。
  - 密文只存在 data_sources.json 里；回显时仍打码（webapp 里 _mask_url），双层防护。
依赖：cryptography（可选，pip install cryptography）。未装且要存密码 → 明确报错引导。
"""
from __future__ import annotations

import os


def _fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise RuntimeError(
            "加密存储需要 cryptography（pip install cryptography）") from exc
    key = (os.environ.get("DS_SECRET_KEY") or "").strip()
    if not key:
        raise RuntimeError(
            "未配置 DS_SECRET_KEY，无法加密存储（见 README「数据源安全」）。"
            "生成密钥：python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"")
    try:
        return Fernet(key.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001  密钥格式不对也要明确报错
        raise RuntimeError(f"DS_SECRET_KEY 不是合法的 Fernet 密钥：{exc}") from exc


def encrypt_secret(plaintext: str) -> str:
    """加密一个敏感字符串，返回 'enc:<base64密文>'。"""
    f = _fernet()
    token = f.encrypt(plaintext.encode("utf-8"))
    return "enc:" + token.decode("utf-8")


def decrypt_secret(stored: str) -> str:
    """解密。stored 若不以 'enc:' 开头视为明文（兼容旧配置），原样返回。"""
    if not stored or not stored.startswith("enc:"):
        return stored
    f = _fernet()
    return f.decrypt(stored[4:].encode("utf-8")).decode("utf-8")


def is_encrypted(stored: str) -> bool:
    return bool(stored) and stored.startswith("enc:")
