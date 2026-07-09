import time
import json
import sys
import gzip
import shutil
from datetime import datetime, timedelta
import os
import logging
from logging.handlers import TimedRotatingFileHandler
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from exchangelib import Credentials, Account, DELEGATE, FolderCollection
from exchangelib.errors import UnauthorizedError
from exchangelib.protocol import Protocol

Protocol.TIMEOUT = 60  # EWS 單次呼叫逾時，預設 120 秒偏鬆，縮短讓重試機制能更快接手

# ================= 路徑設定（一律以腳本所在目錄為準，不依賴呼叫時的工作目錄） =================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)

def _p(name):
    return os.path.join(BASE_DIR, name)

CONFIG_FILE = _p("config.json")
HISTORY_FILE = _p("processed_mail_ids.txt")
LOG_FILE = os.path.join(LOG_DIR, "mail_analyzer.log")
COUNTER_FILE = _p("script_run_counter.txt")
HISTORICAL_STATE_FILE = _p("last_historical_check.txt")

LOG_BACKUP_DAYS = 14  # 保留幾天的歷史 log（舊檔會自動壓縮成 .gz，14天的壓縮量很小，可放心拉長保留期）

HISTORY_RETENTION_DAYS = 30      # processed_mail_ids.txt 中超過此天數的紀錄會被清除
MAX_HISTORICAL_LOOKBACK_DAYS = 7 # 晨間補漏最多回溯天數（避免長期未執行時一次掃太久）
GEMINI_CHUNK_SIZE = 40           # 單一批次超過此信件數就切分，平行送 Gemini 分析（一般每日新信量不會觸發）
GEMINI_MAX_CONCURRENCY = 3       # 平行呼叫 Gemini 的最大執行緒數，避免瞬間觸發 API 併發/流量限制
MAIL_QUERY_FIELDS = ('subject', 'sender', 'text_body', 'body', 'datetime_received')  # 限制 EWS 只回傳需要的欄位，加速抓信
DEDUPE_SAMPLE_SIZE = 2            # 同「主旨+寄件者」的信件最多保留幾封完整內容送 Gemini，其餘只計數合併
# ============================================

# --- 1. 初始化 Log 系統（僅寫檔，不輸出到 stdout，避免與 PowerShell wrapper 的
#         ps_error.log 重複疊加造成該檔無限增長；未預期的例外一樣會被 logging 捕捉並寫檔） ---
def _gzip_rotator(source, dest):
    """TimedRotatingFileHandler 的 rotator：把輪替出去的舊 log 壓縮成 .gz，大幅縮小長期保留的體積。"""
    with open(source, 'rb') as f_in, gzip.open(dest, 'wb') as f_out:
        shutil.copyfileobj(f_in, f_out)
    os.remove(source)

_log_handler = TimedRotatingFileHandler(
    LOG_FILE, when="midnight", interval=1, backupCount=LOG_BACKUP_DAYS, encoding='utf-8'
)
_log_handler.rotator = _gzip_rotator
_log_handler.namer = lambda name: name + ".gz"

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[_log_handler],
)
logging.getLogger('exchangelib').setLevel(logging.WARNING)  # 關掉 exchangelib 內部雜訊（如「Assuming timezone」），避免灌爆 log

# --- 2. 讀取機密設定（config.json，勿納入版本控制/備份分享） ---
def load_config():
    if not os.path.exists(CONFIG_FILE):
        raise FileNotFoundError(f"找不到設定檔: {CONFIG_FILE}")
    with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
        cfg = json.load(f)
    required = ["exchange_email", "exchange_password", "gemini_api_key",
                "telegram_bot_token", "telegram_chat_id"]
    missing = [k for k in required if not cfg.get(k)]
    if missing:
        raise ValueError(f"config.json 缺少必要欄位: {missing}")
    return cfg

try:
    CONFIG = load_config()
except Exception as e:
    logging.critical(f"[ERR_000] 設定檔讀取失敗，腳本無法啟動: {e}")
    sys.exit(1)

EXCHANGE_EMAIL = CONFIG["exchange_email"]
EXCHANGE_PASSWORD = CONFIG["exchange_password"]
GEMINI_API_KEY = CONFIG["gemini_api_key"]
TG_BOT_TOKEN = CONFIG["telegram_bot_token"]
TG_CHAT_ID = CONFIG["telegram_chat_id"]
PROXY_URL = CONFIG.get("proxy_url") or None

for env_var in ['http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY']:
    os.environ.pop(env_var, None)

PROXIES_DICT = {"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None

# 共用 Session：重用 TCP/TLS 連線（keep-alive），對平行呼叫 Gemini 尤其有感，
# requests.Session 底層 urllib3 連線池是 thread-safe，可放心跨執行緒共用。
SESSION = requests.Session()

# --- 輔助函式庫 ---
def _post_with_fallback(url, **kwargs):
    """優先走 Proxy；若 Proxy 本身異常則自動退回直連重試一次。"""
    if PROXIES_DICT:
        try:
            return SESSION.post(url, proxies=PROXIES_DICT, **kwargs)
        except requests.exceptions.ProxyError as pe:
            logging.warning(f"Proxy 連線異常，改用直連重試: {pe}")
    return SESSION.post(url, **kwargs)

def _atomic_write(path, content):
    """寫暫存檔後用 os.replace 原子取代，避免排程被強制中止時寫到一半導致檔案損毀。"""
    tmp_path = f"{path}.tmp"
    with open(tmp_path, 'w', encoding='utf-8') as f:
        f.write(content)
    os.replace(tmp_path, path)

def get_success_count():
    if os.path.exists(COUNTER_FILE):
        with open(COUNTER_FILE, 'r', encoding='utf-8') as f:
            try:
                return int(f.read().strip())
            except ValueError:
                pass
    return 0

def increment_success_count():
    count = get_success_count() + 1
    _atomic_write(COUNTER_FILE, str(count))
    return count

def load_processed_ids():
    """回傳已處理過的 mail id 集合。歷史相容：舊格式（無日期）行也能正確解析。"""
    ids = set()
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line:
                    ids.add(line.split('|', 1)[0])
    return ids

def save_processed_id(mail_id, when=None):
    when = when or datetime.now()
    with open(HISTORY_FILE, 'a', encoding='utf-8') as f:
        f.write(f"{mail_id}|{when.strftime('%Y-%m-%d')}\n")

def prune_history_file():
    """清除 HISTORY_RETENTION_DAYS 天前的紀錄，避免檔案無限增長。"""
    if not os.path.exists(HISTORY_FILE):
        return
    cutoff = datetime.now() - timedelta(days=HISTORY_RETENTION_DAYS)
    kept = []
    removed = 0
    with open(HISTORY_FILE, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            parts = line.split('|', 1)
            if len(parts) == 2:
                try:
                    if datetime.strptime(parts[1], '%Y-%m-%d') < cutoff:
                        removed += 1
                        continue
                except ValueError:
                    pass
            kept.append(line)
    if removed:
        _atomic_write(HISTORY_FILE, '\n'.join(kept) + ('\n' if kept else ''))
        logging.info(f"已清理 {removed} 筆超過 {HISTORY_RETENTION_DAYS} 天的郵件處理紀錄。")

def send_to_telegram(text, parse_mode="Markdown"):
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    max_length = 4000
    chunks = [text[i:i + max_length] for i in range(0, len(text), max_length)]

    for i, chunk in enumerate(chunks):
        payload = {"chat_id": TG_CHAT_ID, "text": chunk}
        current_parse_mode = parse_mode
        if current_parse_mode:
            payload["parse_mode"] = current_parse_mode

        for attempt in range(3):
            try:
                response = _post_with_fallback(url, json=payload, timeout=15)
            except Exception as e:
                logging.error(f"[ERR_004] Telegram 連線錯誤 (第 {attempt + 1}/3 次): {e}")
                time.sleep(2 * (attempt + 1))
                continue

            if response.status_code == 200:
                logging.info(f"Telegram 訊息 (段落 {i + 1}/{len(chunks)}) 發送成功。")
                break

            if response.status_code == 429:
                retry_after = 3
                try:
                    retry_after = response.json().get("parameters", {}).get("retry_after", 3)
                except Exception:
                    pass
                logging.warning(f"Telegram 觸發流量限制，等待 {retry_after} 秒後重試...")
                time.sleep(retry_after)
                continue

            if current_parse_mode and "can't parse entities" in response.text:
                logging.warning(f"段落 {i + 1} 發生 Markdown 解析失敗，切換為「純文字模式」重試...")
                payload.pop("parse_mode", None)
                current_parse_mode = None
                continue

            logging.error(f"[ERR_004] Telegram 發送失敗: {response.text}")
            break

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
            response = _post_with_fallback(url, headers=headers, json=payload, timeout=45)

            if response.status_code == 200:
                return response.json()['candidates'][0]['content']['parts'][0]['text']
            elif response.status_code in [429, 503]:
                logging.warning(f"[ERR_003] 觸發 Gemini 流量限制或伺服器滿載 (HTTP {response.status_code})，等待 {delay} 秒後重試...")
                time.sleep(delay)
                delay *= 2
            else:
                logging.error(f"[ERR_002] Gemini API 發生錯誤: {response.text}")
                return None

        except Exception as e:
            logging.error(f"[ERR_002] Gemini API 未知錯誤: {e}")
            return None

    logging.error("[ERR_003] Gemini API 放棄本次批次分析。")
    return None

def _inbox_search_scope(account):
    """回傳 Inbox 及其所有子資料夾組成的查詢範圍。

    EWS 的 FindItem 操作本身不支援 Deep traversal（只有 FindFolder 才支援，用來列資料夾清單，
    不能拿來抓信件），要涵蓋子資料夾必須把 Inbox 與所有子資料夾組成 FolderCollection，
    讓 exchangelib 逐一查詢各資料夾再合併結果。
    """
    return FolderCollection(account=account, folders=[account.inbox, *account.inbox.walk()])

def connect_exchange(max_retries=3, base_delay=5):
    """建立 Exchange 連線，對暫時性錯誤（網路/伺服器）重試；帳密錯誤則直接放棄。"""
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            credentials = Credentials(EXCHANGE_EMAIL, EXCHANGE_PASSWORD)
            return Account(primary_smtp_address=EXCHANGE_EMAIL, credentials=credentials,
                            autodiscover=True, access_type=DELEGATE)
        except UnauthorizedError:
            logging.critical("[ERR_001] Exchange 認證失敗（帳號或密碼錯誤），不再重試。")
            raise
        except Exception as e:
            last_err = e
            logging.warning(f"[ERR_001] Exchange 連線失敗 (第 {attempt}/{max_retries} 次): {e}")
            if attempt < max_retries:
                time.sleep(base_delay * attempt)
    raise last_err

def _collect_messages(messages, processed_ids):
    """走訪郵件並整理成結構化紀錄清單。單封信解析失敗只跳過該封，不影響其餘信件（防呆）。"""
    records = []
    for message in messages:
        try:
            mail_id = message.id
            if mail_id in processed_ids:
                continue
            subject = message.subject if message.subject else "無主旨"
            sender = message.sender.email_address if message.sender else "未知寄件者"
            body = message.text_body if message.text_body else (message.body or "")
            records.append({
                "id": mail_id,
                "subject": subject,
                "sender": sender,
                "body": (body or "").strip()[:800],
            })
        except Exception as e:
            logging.warning(f"跳過一封無法解析的信件（不影響其餘信件處理）: {e}")
    return records

def _format_emails_text(units):
    blocks = ""
    for i, u in enumerate(units):
        blocks += f"--- [信件 {i + 1}] ---\n主旨: {u['subject']}\n寄件者: {u['sender']}\n截取:\n{u['body']}\n\n"
    return blocks

def _dedupe_for_prompt(records):
    """依「主旨＋寄件者」分組，同組信件只保留最多 DEDUPE_SAMPLE_SIZE 封完整內容送 Gemini，
    其餘只計數合併（常見於備份/防火牆等系統通知短時間內重複發送多封相同內容的信件）。

    這能有效縮短送進 Gemini 的文字量、降低分析延遲與 API 用量；分組後的每個「分析單位」
    仍保留該組所有原始 mail id（'ids' 欄位），分析成功後才能把重複信件一併標記為已處理，
    不會漏標。回傳的「分析單位」數量可能遠少於原始信件數。
    """
    groups = {}
    order = []
    for r in records:
        key = (r["subject"].strip(), r["sender"].strip())
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(r)

    units = []
    for key in order:
        group = groups[key]
        sample = group[:DEDUPE_SAMPLE_SIZE]
        body = "\n---\n".join(s["body"] for s in sample)
        extra = len(group) - len(sample)
        if extra > 0:
            body += f"\n（同主旨同寄件者信件另有 {extra} 封，內容相近已合併計入）"
        units.append({
            "subject": group[0]["subject"],
            "sender": group[0]["sender"],
            "body": body,
            "ids": [r["id"] for r in group],
        })
    return units

def summarize_emails_pipeline(records, context_label):
    """Map-Reduce 式批次分析管線。

    先依主旨＋寄件者去重合併（見 _dedupe_for_prompt），縮小要分析的資料量；
    合併後的分析單位數 <= GEMINI_CHUNK_SIZE 時行為與單次呼叫相同。超過門檻則切成
    多個批次，以 ThreadPoolExecutor 平行送 Gemini 分析：
      - 縮短大量補漏信件時的總等待時間（多批次同時處理，而非排隊序列處理）
      - 避免單一 prompt 塞入過多信件導致分析品質下降
      - 單一批次失敗（Gemini 逾時/錯誤）只影響該批次，其餘批次照常產出報告，
        失敗批次的信件保留在 processed_ids 之外，下次排程會自動只重試這些信件

    回傳 (合併後報告文字或 None, 已成功分析的原始 mail id 清單, 是否全部批次都成功)
    """
    if not records:
        return None, [], True

    units = _dedupe_for_prompt(records)
    if len(units) < len(records):
        logging.info(f"{context_label}: {len(records)} 封信件依主旨/寄件者去重後剩 {len(units)} 個分析單位。")

    def _ids_of(chunk):
        return [mid for u in chunk for mid in u["ids"]]

    def _count_of(chunk):
        return sum(len(u["ids"]) for u in chunk)

    chunks = [units[i:i + GEMINI_CHUNK_SIZE] for i in range(0, len(units), GEMINI_CHUNK_SIZE)]

    if len(chunks) == 1:
        summary = summarize_batch_with_gemini(_format_emails_text(chunks[0]), _count_of(chunks[0]))
        if summary:
            return summary, _ids_of(chunks[0]), True
        return None, [], False

    logging.info(f"{context_label}: 分析單位較多 ({len(units)} 個)，拆分為 {len(chunks)} 個批次平行分析 (併發上限 {GEMINI_MAX_CONCURRENCY})...")
    chunk_summaries = [None] * len(chunks)
    with ThreadPoolExecutor(max_workers=min(GEMINI_MAX_CONCURRENCY, len(chunks))) as executor:
        future_map = {
            executor.submit(summarize_batch_with_gemini, _format_emails_text(c), _count_of(c)): idx
            for idx, c in enumerate(chunks)
        }
        for future in as_completed(future_map):
            idx = future_map[future]
            try:
                chunk_summaries[idx] = future.result()
            except Exception as e:
                logging.error(f"批次 {idx + 1}/{len(chunks)} 分析執行緒發生未預期錯誤: {e}")
                chunk_summaries[idx] = None

    parts = []
    processed_ids_out = []
    any_failed = False
    for idx, (chunk, summary) in enumerate(zip(chunks, chunk_summaries)):
        if summary:
            parts.append(f"— 批次 {idx + 1}/{len(chunks)} —\n{summary}")
            processed_ids_out.extend(_ids_of(chunk))
        else:
            any_failed = True
            logging.warning(f"批次 {idx + 1}/{len(chunks)} 分析失敗，該批次 {_count_of(chunk)} 封信件將保留至下次排程重試。")

    if not parts:
        return None, [], False
    return "\n\n".join(parts), processed_ids_out, not any_failed

# --- 晨間歷史補漏檢查模組 ---
# 依「上次成功涵蓋到的日期」回補缺口（而非只判斷是否為週一），
# 因此就算電腦連續數天未開機/未執行，一樣能自動補齊（上限 MAX_HISTORICAL_LOOKBACK_DAYS 天，避免單次掃描過久）。
def check_and_run_historical_summary(account, tz, processed_ids):
    now = datetime.now(tz)
    if now.hour < 8:
        return True

    today_str = now.strftime("%Y-%m-%d")
    last_covered_str = None
    if os.path.exists(HISTORICAL_STATE_FILE):
        with open(HISTORICAL_STATE_FILE, 'r', encoding='utf-8') as f:
            last_covered_str = f.read().strip()
        if last_covered_str == today_str:
            return True

    yesterday = (now - timedelta(days=1)).date()
    if last_covered_str:
        try:
            start_date = datetime.strptime(last_covered_str, "%Y-%m-%d").date() + timedelta(days=1)
        except ValueError:
            start_date = yesterday
    else:
        start_date = yesterday

    earliest_allowed = yesterday - timedelta(days=MAX_HISTORICAL_LOOKBACK_DAYS - 1)
    if start_date < earliest_allowed:
        logging.warning(f"距上次執行已超過 {MAX_HISTORICAL_LOOKBACK_DAYS} 天，回補區間將截斷為最近 {MAX_HISTORICAL_LOOKBACK_DAYS} 天。")
        start_date = earliest_allowed
    end_date = yesterday

    if start_date > end_date:
        _atomic_write(HISTORICAL_STATE_FILE, today_str)
        return True

    report_title = str(start_date) if start_date == end_date else f"{start_date} ~ {end_date}"
    logging.info(f"🕗 啟動晨間歷史補漏檢查程序，掃描區間: {report_title} ...")

    start_dt = datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0, tzinfo=tz)
    end_dt = datetime(end_date.year, end_date.month, end_date.day, 23, 59, 59, tzinfo=tz)

    historical_messages = (_inbox_search_scope(account)
                            .filter(datetime_received__range=(start_dt, end_dt))
                            .only(*MAIL_QUERY_FIELDS)
                            .order_by('datetime_received'))
    records = _collect_messages(historical_messages, processed_ids)
    mail_count = len(records)

    if mail_count > 0:
        logging.info(f"發現 {mail_count} 封 {report_title} 遺漏信件，生成補漏報告中...")
        summary, new_mail_ids, all_ok = summarize_emails_pipeline(records, f"補漏({report_title})")
        if summary:
            status_note = "" if all_ok else "，部分批次分析失敗，將於下次排程自動重試"
            tg_message = (f"🌅 *晨間補漏報告：{report_title} 遺留郵件* "
                           f"(共 {mail_count} 封，成功分析 {len(new_mail_ids)} 封{status_note})\n\n{summary}")
            send_to_telegram(tg_message)
            for mid in new_mail_ids:
                save_processed_id(mid)
                processed_ids.add(mid)  # 同步更新記憶體中的集合，避免今日模組重複處理
        else:
            logging.error(f"{report_title} 所有批次分析皆失敗，本次不發送報告，信件保留至下次排程重試。")

        if all_ok:
            _atomic_write(HISTORICAL_STATE_FILE, today_str)
            return True
        return False  # 有批次失敗，狀態檔不更新，下次排程只會重試尚未成功的信件
    else:
        logging.info(f"✅ {report_title} 無任何遺漏信件。")
        _atomic_write(HISTORICAL_STATE_FILE, today_str)
        return True

# ================= 主程式 =================
def run():
    current_count = get_success_count()
    logging.info(f"================== 郵件批次分析排程啟動 (過去已成功執行 {current_count} 次) ==================")

    all_tasks_success = True

    try:
        account = connect_exchange()
    except Exception as e:
        logging.critical(f"[ERR_001] Exchange 連線最終失敗，放棄本次排程: {e}")
        try:
            send_to_telegram(f"⚠️ *郵件分析排程失敗*\n連續嘗試後仍無法連線 Exchange 信箱，請檢查帳密/網路。\n錯誤: {e}")
        except Exception:
            pass
        sys.exit(1)

    processed_ids = load_processed_ids()
    prune_history_file()

    try:
        tz = account.default_timezone
        now = datetime.now(tz)
        today_midnight = datetime(now.year, now.month, now.day, 0, 0, 0, tzinfo=tz)
    except Exception as e:
        logging.critical(f"[ERR_001] 解析 Exchange 伺服器時區失敗: {e}")
        sys.exit(1)

    # 【執行模組 A】晨間歷史補漏檢查
    try:
        if not check_and_run_historical_summary(account, tz, processed_ids):
            all_tasks_success = False
    except Exception as e:
        logging.error(f"晨間歷史檢查發生錯誤: {e}", exc_info=True)
        all_tasks_success = False

    # 【執行模組 B】常規今日信件檢查
    try:
        today_messages = (_inbox_search_scope(account)
                           .filter(datetime_received__gte=today_midnight)
                           .only(*MAIL_QUERY_FIELDS)
                           .order_by('datetime_received'))
        records = _collect_messages(today_messages, processed_ids)
        mail_count = len(records)

        if mail_count > 0:
            logging.info(f"✅ 今日共收集到 {mail_count} 封新信件，開始生成報告...")
            summary, new_mail_ids, all_ok = summarize_emails_pipeline(records, "今日彙總")
            if summary:
                status_note = "" if all_ok else "，部分批次分析失敗，將於下次排程自動重試"
                tg_message = (f"📊 *今日郵件批次彙總* "
                               f"(共 {mail_count} 封，成功分析 {len(new_mail_ids)} 封{status_note})\n\n{summary}")
                send_to_telegram(tg_message)
                for mid in new_mail_ids:
                    save_processed_id(mid)
                logging.info(f"🎉 本次排程執行完畢。成功批次處理並發送 {len(new_mail_ids)}/{mail_count} 封今日新信件。")
                if not all_ok:
                    all_tasks_success = False
            else:
                logging.error("❌ 所有批次 Gemini 分析皆失敗，今日信件佇列將保留至下個排程週期重試。")
                all_tasks_success = False
        else:
            logging.info("📭 目前沒有新的未處理信件。")

    except Exception as e:
        logging.error(f"處理今日郵件資料流時發生錯誤: {e}", exc_info=True)
        all_tasks_success = False

    if all_tasks_success:
        new_count = increment_success_count()
        logging.info(f"================== 排程結束 (執行完美成功！更新累積成功次數為: {new_count}) ==================\n")
    else:
        logging.info(f"================== 排程結束 (包含未完成任務，計數器維持: {current_count}) ==================\n")
        sys.exit(1)  # 讓 Task Scheduler 的「上次執行結果」能反映本次未完全成功

if __name__ == '__main__':
    try:
        run()
    except SystemExit:
        raise
    except Exception:
        logging.critical("[ERR_000] 發生未預期的致命錯誤，排程中止。", exc_info=True)
        sys.exit(1)
