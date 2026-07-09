"""
config_tool.py — 管理 ScanMailbox 的加密設定檔 (config.dat)

用法：
    python config_tool.py encrypt   # 首次設定：讀取明文 config.json，加密成 config.dat
    python config_tool.py edit      # 之後要改設定：互動式編輯，全程不落地明文檔案
    python config_tool.py show      # 顯示目前設定（機密欄位遮罩），用於確認設定正確

加密方式：Windows DPAPI，機器層級（詳見 config_crypto.py 說明）。
"""
import json
import os
import sys
import getpass

import config_crypto

# Windows 主控台的舊版 codepage（cp1252/cp437 等）印不出中文，強制輸出用 UTF-8，
# 避免在互動操作這個工具時遇到 UnicodeEncodeError。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PLAINTEXT_CONFIG = os.path.join(BASE_DIR, "config.json")
ENCRYPTED_CONFIG = os.path.join(BASE_DIR, "config.dat")

# (欄位名, 顯示標籤, 是否為機密欄位)
FIELDS = [
    ("exchange_email", "Exchange 帳號", False),
    ("exchange_password", "Exchange 密碼", True),
    ("gemini_api_key", "Gemini API Key", True),
    ("telegram_bot_token", "Telegram Bot Token", True),
    ("telegram_chat_id", "Telegram Chat ID", False),
    ("proxy_url", "Proxy URL（不需要就留空）", False),
]


def _mask(value):
    if not value:
        return "(未設定)"
    return f"(已設定，長度 {len(value)})"


def cmd_encrypt():
    if not os.path.exists(PLAINTEXT_CONFIG):
        print(f"找不到 {PLAINTEXT_CONFIG}，無法加密。請先複製 config.json.example 為 config.json 並填好內容。")
        sys.exit(1)

    with open(PLAINTEXT_CONFIG, "r", encoding="utf-8") as f:
        data = json.load(f)

    config_crypto.save_encrypted_config(ENCRYPTED_CONFIG, data)

    # 自我驗證：確認能正確解回同樣內容才刪明文檔，避免中途出錯導致設定遺失
    verify = config_crypto.load_encrypted_config(ENCRYPTED_CONFIG)
    if verify != data:
        print("驗證失敗：加密結果解回來跟原始內容不一致，已中止，明文 config.json 保留不動。")
        sys.exit(1)

    print(f"加密完成，已寫入 {ENCRYPTED_CONFIG}")
    print("（機器層級 DPAPI，只有這台機器能解密，跟用哪個 Windows 帳號登入無關。）")

    answer = input("驗證通過，是否刪除明文的 config.json？[y/N] ").strip().lower()
    if answer == "y":
        os.remove(PLAINTEXT_CONFIG)
        print("已刪除明文 config.json。之後改設定請用: python config_tool.py edit")
    else:
        print("保留明文 config.json，建議之後手動刪除以避免外洩風險。")


def cmd_edit():
    data = config_crypto.load_encrypted_config(ENCRYPTED_CONFIG) if os.path.exists(ENCRYPTED_CONFIG) else {}

    print("目前設定（按 Enter 保留原值，輸入新值即修改；機密欄位輸入時畫面不會顯示字元）：\n")
    for key, label, is_secret in FIELDS:
        current = data.get(key, "")
        shown = _mask(current) if is_secret else (current or "(未設定)")
        if is_secret:
            new_value = getpass.getpass(f"{label} {shown} 新值: ").strip()
        else:
            new_value = input(f"{label} {shown} 新值: ").strip()
        if new_value:
            data[key] = new_value

    missing = [label for key, label, _ in FIELDS[:5] if not data.get(key)]  # proxy_url 可留空，不強制
    if missing:
        print(f"警告：以下欄位仍是空的，腳本會無法啟動：{missing}")

    config_crypto.save_encrypted_config(ENCRYPTED_CONFIG, data)
    print(f"已更新並重新加密儲存到 {ENCRYPTED_CONFIG}。")


def cmd_show():
    data = config_crypto.load_encrypted_config(ENCRYPTED_CONFIG)
    print("目前設定：")
    for key, label, is_secret in FIELDS:
        value = data.get(key, "")
        shown = _mask(value) if is_secret else (value or "(未設定)")
        print(f"  {label}: {shown}")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("encrypt", "edit", "show"):
        print(__doc__)
        sys.exit(1)

    {"encrypt": cmd_encrypt, "edit": cmd_edit, "show": cmd_show}[sys.argv[1]]()


if __name__ == "__main__":
    main()
