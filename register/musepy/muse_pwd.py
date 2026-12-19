# -*- coding: utf-8 -*-
"""Muse / Meta 注册密码加密（复刻前端 #PWD_BROWSER:5 格式）。

前端逻辑（muse.ai 登录页）：
    pubkey = password_encryption.public_key   # base64 或 64 位 hex，32 字节
    key_id = password_encryption.key_id       # 0..255
    ts = 当前 Unix 秒
    eph = 随机 32 字节
    ct||tag = AES-GCM(key=eph, iv=12 个 0 字节, aad=str(ts), plaintext=password)
    sealed = crypto_box_seal(eph, pubkey)     # libsodium SealedBox
    h = [0x01, key_id, len(sealed) 低字节, len(sealed) 高字节] + sealed + tag + ct
    password 字段 = "#PWD_BROWSER:5:{ts}:{base64(h)}"

依赖: pynacl + cryptography（在 requirements.txt 中）。
"""
from __future__ import annotations

import base64
import os
import struct
import time


class MusePasswordError(RuntimeError):
    """密码加密失败"""


def _decode_pubkey(raw: str) -> bytes:
    text = str(raw or "").strip()
    if not text:
        raise MusePasswordError("public_key 为空")
    if len(text) == 64 and all(c in "0123456789abcdefABCDEF" for c in text):
        return bytes.fromhex(text)
    try:
        return base64.b64decode(text)
    except Exception as exc:
        raise MusePasswordError(f"public_key 既不是 hex 也不是 base64: {exc}")


def encrypt_password(password: str, key_id: int, public_key: str, timestamp: int | None = None) -> str:
    """把明文密码加密为 Muse 注册接口接受的 #PWD_BROWSER:5 字符串。"""
    try:
        from nacl.public import PublicKey, SealedBox
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception as exc:
        raise MusePasswordError(f"缺少 pynacl / cryptography 依赖: {exc}")

    kid = int(key_id)
    if kid < 0 or kid > 255:
        raise MusePasswordError(f"key_id 超出 0..255: {kid}")
    pub = _decode_pubkey(public_key)
    if len(pub) != 32:
        raise MusePasswordError(f"public_key 长度异常: {len(pub)}")

    ts = int(timestamp if timestamp is not None else time.time())
    eph = os.urandom(32)
    aesgcm = AESGCM(eph)
    blob = aesgcm.encrypt(b"\x00" * 12, str(password).encode("utf-8"), str(ts).encode("utf-8"))
    tag, ct = blob[-16:], blob[:-16]
    sealed = SealedBox(PublicKey(pub)).encrypt(eph)
    if len(sealed) > 65535:
        raise MusePasswordError("sealed box 过长")
    h = bytes([1, kid]) + struct.pack("<H", len(sealed)) + sealed + tag + ct
    return f"#PWD_BROWSER:5:{ts}:{base64.b64encode(h).decode('ascii')}"


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 4:
        print("用法: python -m musepy.muse_pwd <password> <key_id> <public_key>")
        sys.exit(1)
    print(encrypt_password(sys.argv[1], int(sys.argv[2]), sys.argv[3]))
