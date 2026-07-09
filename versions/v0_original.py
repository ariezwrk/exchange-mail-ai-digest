import time
from datetime import datetime, timedelta
import os
import logging
from logging.handlers import TimedRotatingFileHandler
import requests
from exchangelib import Credentials, Account, DELEGATE
from exchangelib.errors import UnauthorizedError, AutoDiscoverFailed

# ================= 配置設定 =================
EXCHANGE_EMAIL = 'your_account@example.com'
EXCHANGE_PASSWORD = 'YOUR_PASSWORD_HERE'  # ⚠️ 請務必填回你的真實密碼

GEMINI_API_KEY = 'YOUR_GEMINI_API_KEY_HERE'  # ⚠️ 請填回你的 Gemini API Key
TG_BOT_TOKEN = 'YOUR_TELEGRAM_BOT_TOKEN_HERE'     # ⚠️ 請填回你的 Bot Token
TG_CHAT_ID = 'YOUR_TELEGRAM_CHAT_ID_HERE'         # ⚠️ 請填回你的 Chat ID

PROXY_URL = 'http://your_proxy_host:8080'

HISTORY_FILE = "processed_mail_ids.txt"
LOG_FILE = "mail_analyzer.log"
COUNTER_FILE = "script_run_counter.txt"               # 紀錄成功執行次數
HISTORICAL_STATE_FILE = "last_historical_check.txt"   # 紀錄晨間檢查狀態
# ============================================

# --- 1. 初始化 Log 系統 ---
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        TimedRotatingFileHandler(LOG_FILE, when="midnight", interval=1, backupCount=7, encoding='utf-8'),
        logging.StreamHandler()
    ]
)

for env_var in ['http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY']:
    os.environ.pop(env_var, None)

PROXIES_DICT = {
    "http": PROXY_URL,
    "https": PROXY_URL,
}

# --- 輔助函式庫 ---
def get_success_count():
    if os.path.exists(COUNTER_FILE):
        with open(COUNTER_FILE, 'r') as f:
            try:
                return int(f.read().strip())
            except ValueError:
                pass
    return 0

def increment_success_count():
    count = get_success_count() + 1
    with open(COUNTER_FILE, 'w') as f:
        f.write(str(count))
    return count

def load_processed_ids():
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, 'r') as f:
            return set(f.read().splitlines())
    return set()

def save_processed_id(mail_id):
    with open(HISTORY_FILE, 'a') as f:
        f.write(f"{mail_id}\n")

def send_to_telegram(text, parse_mode="Markdown"):
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    max_length = 4000
    chunks = [text[i:i + max_length] for i in range(0, len(text), max_length)]

    for i, chunk in enumerate(chunks):
        payload = {"chat_id": TG_CHAT_ID, "text": chunk}
        if parse_mode:
            payload["parse_mode"] = parse_mode

        try:
            response = requests.post(url, json=payload, proxies=PROXIES_DICT, timeout=15)

            if response.status_code == 200:
                logging.info(f"Telegram 訊息 (段落 {i+1}/{len(chunks)}) 發送成功。")
            else:
                if parse_mode == "Markdown" and "can't parse entities" in response.text:
                    logging.warning(f"段落 {i+1} 發生 Markdown 解析失敗，切換為「純文字模式」重試...")
                    payload.pop("parse_mode", None)
                    retry_response = requests.post(url, json=payload, proxies=PROXIES_DICT, timeout=15)

                    if retry_response.status_code == 200:
                        logging.info(f"段落 {i+1} (純文字模式) 發送成功。")
                    else:
                        logging.error(f"[ERR_004] 純文字重試依然失敗: {retry_response.text}")
                else:
                    logging.error(f"[ERR_004] Telegram 發送失敗: {response.text}")

        except requests.exceptions.ProxyError as pe:
            logging.error(f"[ERR_005] Telegram 發送因 Proxy 異常中斷: {pe}")
        except Exception as e:
            logging.error(f"[ERR_004] 發送 Telegram 發生未知錯誤: {e}")

        time.sleep(1.5)

def summarize_batch_with_gemini(emails_text, email_count):
    prompt = (
        f"作為 IT 部門的專業助理，請摘要以下 {email_count} 封最新電子郵件。\n"
        "請使用繁體中文，並務必保持排版簡潔，方便在手機通訊軟體上快速閱讀。\n"
        "請依循以下架構輸出：\n"
        "1. 💡 **整體營運快照**：用一句話總結這批信件呈現的系統與工作狀態。\n"
        "2. 🛡️ **系統與資安警報**：條列出備份通知、防火牆告警等（若為常規通知請註明「常規無異常」）。\n"
        "3. 📝 **行政與其他事務**：考勤審批、會議通知、行政工單等。\n"
        "請過濾掉信件中的無意義簽名檔或冗長雜訊。\n\n"
        "【郵件原始資料開始】\n"
        f"{emails_text}\n"
        "【郵件原始資料結束】"
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
    headers = {'Content-Type': 'application/json'}
    payload = {"contents": [{"parts": [{"text": prompt}]}]}

    delay = 2
    max_retries = 5
    for attempt in range(max_retries):
        try:
            response = requests.post(url, headers=headers, json=payload, proxies=PROXIES_DICT, timeout=45)

            if response.status_code == 200:
                return response.json()['candidates'][0]['content']['parts'][0]['text']
            elif response.status_code in [429, 503]:
                # 加入對 503 錯誤的重試機制支援
                logging.warning(f"[ERR_003] 觸發 Gemini 流量限制或伺服器滿載 (HTTP {response.status_code})，等待 {delay} 秒後重試...")
                time.sleep(delay)
                delay *= 2
            else:
                logging.error(f"[ERR_002] Gemini API 發生錯誤: {response.text}")
                return None

        except requests.exceptions.ProxyError as pe:
            logging.error(f"[ERR_005] Gemini API 連線因 Proxy 中斷: {pe}")
            return None
        except Exception as e:
            logging.error(f"[ERR_002] Gemini API 未知錯誤: {e}")
            return None

    logging.error("[ERR_003] Gemini API 放棄本次批次分析。")
    return None

# --- 晨間歷史補漏檢查模組 ---
# 修改：回傳 Boolean 值代表執行是否成功 (若無信件或發送成功為 True，API 失敗為 False)
def check_and_run_historical_summary(account, tz, processed_ids):
    now = datetime.now(tz)

    if now.hour < 8:
        return True

    today_str = now.strftime("%Y-%m-%d")

    if os.path.exists(HISTORICAL_STATE_FILE):
        with open(HISTORICAL_STATE_FILE, 'r') as f:
            last_run = f.read().strip()
        if last_run == today_str:
            return True

    logging.info("🕗 啟動晨間歷史補漏檢查程序...")

    if now.weekday() == 0:
        start_date = now - timedelta(days=2)
        end_date = now - timedelta(days=1)
        report_title = "週末 (六、日)"
    else:
        start_date = now - timedelta(days=1)
        end_date = now - timedelta(days=1)
        report_title = "昨日"

    start_dt = datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0, tzinfo=tz)
    end_dt = datetime(end_date.year, end_date.month, end_date.day, 23, 59, 59, tzinfo=tz)

    logging.info(f"掃描 {report_title} 期間 ({start_dt.strftime('%Y-%m-%d')} ~ {end_dt.strftime('%Y-%m-%d')}) 的遺漏信件...")

    historical_messages = account.inbox.filter(datetime_received__range=(start_dt, end_dt)).order_by('datetime_received')

    mail_count = 0
    new_emails_text = ""
    new_mail_ids = []

    for message in historical_messages:
        mail_id = message.id
        if mail_id in processed_ids:
            continue

        subject = message.subject if message.subject else "無主旨"
        sender = message.sender.email_address if message.sender else "未知寄件者"
        body = message.text_body if message.text_body else (message.body or "")
        truncated_body = body.strip()[:800]

        new_emails_text += f"--- [信件 {mail_count + 1}] ---\n主旨: {subject}\n寄件者: {sender}\n截取:\n{truncated_body}\n\n"
        new_mail_ids.append(mail_id)
        mail_count += 1

    if mail_count > 0:
        logging.info(f"發現 {mail_count} 封 {report_title} 遺漏信件，生成補漏報告中...")
        summary = summarize_batch_with_gemini(new_emails_text, mail_count)
        if summary:
            tg_message = f"🌅 *晨間補漏報告：{report_title} 遺留郵件* (共 {mail_count} 封)\n\n{summary}"
            send_to_telegram(tg_message)
            for mid in new_mail_ids:
                save_processed_id(mid)

            with open(HISTORICAL_STATE_FILE, 'w') as f:
                f.write(today_str)
            return True
        else:
            # API 失敗，回傳 False
            return False
    else:
        logging.info(f"✅ {report_title} 無任何遺漏信件。")
        with open(HISTORICAL_STATE_FILE, 'w') as f:
            f.write(today_str)
        return True

# ================= 主程式 =================
def main():
    current_count = get_success_count()
    logging.info(f"================== 郵件批次分析排程啟動 (過去已成功執行 {current_count} 次) ==================")

    # 新增：全域任務成功標記
    all_tasks_success = True

    try:
        credentials = Credentials(EXCHANGE_EMAIL, EXCHANGE_PASSWORD)
        account = Account(primary_smtp_address=EXCHANGE_EMAIL, credentials=credentials, autodiscover=True, access_type=DELEGATE)
    except Exception as e:
        logging.critical(f"[ERR_001] Exchange 連線或認證失敗: {e}")
        return

    processed_ids = load_processed_ids()

    try:
        tz = account.default_timezone
        now = datetime.now(tz)
        today_midnight = datetime(now.year, now.month, now.day, 0, 0, 0, tzinfo=tz)
    except Exception as e:
        logging.critical(f"[ERR_001] 解析 Exchange 伺服器時區失敗: {e}")
        return

    # 【執行模組 A】晨間歷史補漏檢查
    try:
        hist_success = check_and_run_historical_summary(account, tz, processed_ids)
        if not hist_success:
            all_tasks_success = False
    except Exception as e:
        logging.error(f"晨間歷史檢查發生錯誤: {e}", exc_info=True)
        all_tasks_success = False

    # 【執行模組 B】常規今日信件檢查
    try:
        today_messages = account.inbox.filter(datetime_received__gte=today_midnight).order_by('datetime_received')

        mail_count = 0
        new_emails_text = ""
        new_mail_ids = []

        for message in today_messages:
            mail_id = message.id
            if mail_id in processed_ids:
                continue

            logging.debug(f"加入今日佇列: {message.subject}")
            subject = message.subject if message.subject else "無主旨"
            sender = message.sender.email_address if message.sender else "未知"
            body = message.text_body if message.text_body else (message.body or "")
            truncated_body = body.strip()[:800]

            new_emails_text += f"--- [信件 {mail_count + 1}] ---\n主旨: {subject}\n寄件者: {sender}\n截取:\n{truncated_body}\n\n"
            new_mail_ids.append(mail_id)
            mail_count += 1

        if mail_count > 0:
            logging.info(f"✅ 今日共收集到 {mail_count} 封新信件，開始生成報告...")
            summary = summarize_batch_with_gemini(new_emails_text, mail_count)
            if summary:
                tg_message = f"📊 *今日郵件批次彙總* (共處理 {mail_count} 封)\n\n{summary}"
                send_to_telegram(tg_message)
                for mid in new_mail_ids:
                    save_processed_id(mid)
                logging.info(f"🎉 本次排程執行完畢。成功批次處理並發送 {mail_count} 封今日新信件。")
            else:
                logging.error("❌ Gemini 分析失敗，今日信件佇列將保留至下個排程週期重試。")
                all_tasks_success = False
        else:
            logging.info("📭 目前沒有新的未處理信件。")

    except Exception as e:
        logging.error(f"處理今日郵件資料流時發生錯誤: {e}", exc_info=True)
        all_tasks_success = False

    # 【計數器嚴格判定】只有在完全沒有發生 API 與執行錯誤時才 +1
    if all_tasks_success:
        new_count = increment_success_count()
        logging.info(f"================== 排程結束 (執行完美成功！更新累積成功次數為: {new_count}) ==================\n")
    else:
        logging.info(f"================== 排程結束 (包含未完成任務，計數器維持: {current_count}) ==================\n")

if __name__ == '__main__':
    main()
