"""
ScanMailbox 設定檔加密共用模組。

用 Windows DPAPI（機器層級，CRYPTPROTECT_LOCAL_MACHINE）加密整份設定 JSON。
選機器層級而非使用者層級，是因為維護這台機器的 Windows 帳號不只一個
（例如日常操作帳號跟 Task Scheduler 實際執行排程的帳號可能不同），
機器層級加密不綁定特定使用者，同一台機器上任何帳號都能解密，
但拿到別台機器上就無法解密——足以防止「檔案被複製走/被隨手打開看到明文」，
不是用來防同一台機器上其他登入者的（那需要使用者層級或更高強度的保護）。
"""
import json
import os

import win32crypt
import win32cryptcon

_FLAGS = win32cryptcon.CRYPTPROTECT_LOCAL_MACHINE | win32cryptcon.CRYPTPROTECT_UI_FORBIDDEN
_DESCRIPTION = "ScanMailbox config"


def encrypt_config(data: dict) -> bytes:
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    return win32crypt.CryptProtectData(raw, _DESCRIPTION, None, None, None, _FLAGS)


def decrypt_config(enc: bytes) -> dict:
    _, raw = win32crypt.CryptUnprotectData(enc, None, None, None, _FLAGS)
    return json.loads(raw.decode("utf-8"))


def load_encrypted_config(path: str) -> dict:
    if not os.path.exists(path):
        raise FileNotFoundError(f"找不到加密設定檔: {path}")
    with open(path, "rb") as f:
        enc = f.read()
    return decrypt_config(enc)


def save_encrypted_config(path: str, data: dict):
    enc = encrypt_config(data)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "wb") as f:
        f.write(enc)
    os.replace(tmp_path, path)
