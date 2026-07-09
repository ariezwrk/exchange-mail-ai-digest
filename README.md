# ScanMailbox — Exchange 郵件 AI 摘要機器人

## 專案宣言

本專案是一個個人／內部使用的排程自動化工具：定期掃描 Exchange 信箱（含 Inbox 子資料夾），
用 Gemini 生成繁體中文摘要，並推送到 Telegram。目標是把「盯信箱」這件事從人身上卸載掉，
在不犧牲正確性（不漏信、不重複發送）與可觀測性（失敗要能被發現）的前提下，盡量縮短端到端延遲。

設計上優先順序：**正確性 > 容錯 > 效率**。任何效率優化（平行批次、去重、連線重用）都不能以
犧牲「信件不漏、不重複標記」為代價。

## 版本狀態

**v1.1.0-production**（見 git tag）— 本版本已完整驗證（語法編譯、邏輯 dry-run、多次真實環境
端到端實跑），鎖定為生產環境版本。往後若要修改，建議另開分支開發，驗證通過後再合併、切新的
版本 tag，不要直接修改 production tag 對應的版本。

新手上手請看 [`USER_GUIDE.md`](USER_GUIDE.md)（操作導向，不需要懂程式碼）；本文件是給日後
維護/修改程式碼的人看的技術文件。

## 架構總覽

```
Task Scheduler (每 3 小時觸發一次)
        │
        ▼
   connect_exchange()  ── 帳密錯誤直接放棄；暫時性錯誤重試 3 次
        │
        ▼
  _inbox_search_scope() ── FolderCollection：Inbox + 所有子資料夾
        │                  （EWS 的 FindItem 不支援 Deep traversal，
        │                   必須逐資料夾查詢再合併）
        ▼
  _collect_messages()  ── 單封信解析失敗只跳過該封，不影響其餘信件
        │
        ▼
  _dedupe_for_prompt() ── 依「主旨＋寄件者」分組，同組只留 2 封完整內容，
        │                  其餘只計數合併，縮小送進 Gemini 的資料量
        ▼
  summarize_emails_pipeline() ── Map-Reduce：
        │      分析單位 > 40 個時，切批次用 ThreadPoolExecutor 平行送 Gemini
        │      單一批次失敗只影響該批次，其餘批次照常出報告
        ▼
  send_to_telegram()   ── 429 依 retry_after 等待重試；Markdown 解析失敗自動退回純文字
        │
        ▼
  save_processed_id() × N ── 只有分析成功的批次，其 id 才會被標記已處理
```

晨間補漏模組（`check_and_run_historical_summary`）走同一套 pipeline，差別只在於信件來源是
「上次成功涵蓋日期＋1」到「昨天」的區間（最多回溯 7 天），而非「今天凌晨到現在」。

## 檔案結構

| 路徑 | 用途 | 進版控？ |
|---|---|---|
| `ScanMailbox.py` | 主程式 | ✅ |
| `requirements.txt` | 依賴套件與版本 | ✅ |
| `config.json.example` | 設定檔範本（明文，僅供首次設定時複製填寫） | ✅ |
| `config_crypto.py` | DPAPI 加解密共用邏輯（機器層級，見檔案內註解） | ✅ |
| `config_tool.py` | 設定檔管理 CLI：`encrypt` / `edit` / `show` | ✅ |
| `config.dat` | **實際機密設定**，DPAPI 加密後的二進位檔 | ❌ 已 gitignore |
| `config.json` | 首次設定用的明文暫存檔，加密完應刪除，不應長期存在 | ❌ 已 gitignore |
| `Mail_Analyzer_Bot.xml` | Windows Task Scheduler 匯出的排程定義 | ✅ |
| `logs/` | 執行 log，`TimedRotatingFileHandler` 每日輪替、自動壓縮成 `.gz`，保留 14 天 | ❌ |
| `processed_mail_ids.txt` | 已處理信件 id 記錄（`id\|日期`），超過 30 天自動清除 | ❌ |
| `script_run_counter.txt` | 累積「完全成功」執行次數 | ❌ |
| `last_historical_check.txt` | 晨間補漏模組上次成功涵蓋到的日期 | ❌ |
| `backup/` | 個人手動備份習慣，跟 git 版控無關 | ❌ |

## 部署 / 安裝環境需求

### 1. 執行環境
- **Python 3.12**（開發與驗證版本；理論上 3.9+ 皆可，但正式跑過的只有 3.12）
- Windows（目前用 Task Scheduler 排程；程式本身無 OS 相依性，理論上可移植到 Linux + cron）

### 2. 安裝依賴套件
```powershell
pip install -r requirements.txt
```
會安裝 `requests==2.34.2`、`exchangelib==5.6.0`、`pywin32==312`（DPAPI 加密要用）。

### 3. 設定機密資訊（加密儲存，首次設定）
機密設定用 Windows DPAPI（機器層級）加密後存成 `config.dat`，程式執行時才會用同一把機器金鑰
解密回記憶體，檔案本身打開看到的是二進位亂碼，不是明文。

首次設定：
```powershell
Copy-Item config.json.example config.json
notepad config.json          # 填入真實值
python config_tool.py encrypt   # 加密成 config.dat，驗證通過後會問你要不要刪掉明文 config.json
```
`config.json` 需要填的欄位：
- `exchange_email` / `exchange_password`：Exchange 帳密
- `gemini_api_key`：Google Gemini API Key
- `telegram_bot_token` / `telegram_chat_id`：Telegram Bot 憑證
- `proxy_url`：如不需要 Proxy，設為空字串 `""` 即可

**日後要修改設定**（例如密碼換了、Bot Token 重新產生），不要再去手動編輯任何檔案，用：
```powershell
python config_tool.py edit
```
會逐欄位顯示目前狀態（機密欄位只顯示「已設定，長度 N」，不會印出實際內容），直接按 Enter
代表保留原值、輸入新值就更新（機密欄位輸入時畫面不會回顯字元），改完自動重新加密存檔，
全程不會有明文檔案落地。

想確認目前設定是否正確、但不想看到實際機密內容，用：
```powershell
python config_tool.py show
```

**`config.dat`／`config.json` 都絕不進版控**，也不要分享／截圖給任何人；`config.dat` 只有
「這台機器」能解密，複製到別台電腦會直接解密失敗（這是設計上的保護，不是 bug）。

### 4. 建立排程
用「工作排程器」匯入 `Mail_Analyzer_Bot.xml`，或參考其內容手動建立：
- 觸發：每 3 小時一次
- 動作：`powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command "python ScanMailbox.py *>> ps_error.log"`
- 起始位置：腳本所在資料夾
- 設定：`MultipleInstancesPolicy = IgnoreNew`（已避免重疊執行，不需額外加鎖檔機制）

### 5. 首次執行驗證
```powershell
python ScanMailbox.py
```
成功會回傳 exit code 0，並可在 `logs\mail_analyzer.log` 與 Telegram 確認結果。

## 已知限制／未來可優化方向

- 去重（`_dedupe_for_prompt`）用「主旨＋寄件者」完全相同才會合併，主旨帶時間戳記或流水號的
  重複通知不會被合併，效果會打折。
- 目前僅支援單一信箱、單一 Telegram 目的地；多帳號需要另外包一層設定陣列。
- Exchange 連線用帳密（Basic/NTLM），未支援 OAuth；若貴司未來要求現代驗證需另行改造。
- `_inbox_search_scope` 對每個子資料夾各發一次 EWS 查詢（序列執行）；子資料夾數量若變得很多，
  這裡有平行化空間（目前 Gemini 分析已平行化，抓信階段還沒有）。

## 版本紀錄

### v1.0.0-production

1. 機密資訊從程式碼移到 `config.json`（gitignore）
2. 路徑改用腳本自身目錄，不依賴呼叫時的工作目錄
3. Exchange 連線重試、EWS 逾時收緊（120s → 60s）
4. 晨間補漏邏輯從「判斷週一」改為「依上次涵蓋日期」回補，支援任意天數缺口（上限 7 天）
5. Telegram 發送加 429 / 連線錯誤重試，Proxy 失效自動退回直連
6. `processed_mail_ids.txt` 加日期並自動清除 30 天前紀錄
7. 失敗時用非 0 exit code，Task Scheduler 可偵測執行結果
8. Inbox 子資料夾掃描（`FolderCollection`，修正了一開始誤用 `.depth(DEEP)` 導致 EWS 報錯的 bug）
9. Map-Reduce 批次分析管線：信件量大時切批次、`ThreadPoolExecutor` 平行呼叫 Gemini，單批失敗不影響其他批次
10. 主旨＋寄件者去重，減少重複系統通知灌爆 Gemini prompt
11. HTTP Session 連線重用、exchangelib 內部雜訊 log 關閉、狀態檔原子寫入
12. Log 集中到 `logs/`，`TimedRotatingFileHandler` 自動壓縮輪替 log 為 `.gz`，保留 14 天

### v1.1.0-production

13. 機密設定改用 Windows DPAPI（機器層級）加密儲存為 `config.dat`，不再是明文 `config.json`；
    新增 `config_crypto.py`（加解密邏輯）與 `config_tool.py`（`encrypt`/`edit`/`show` CLI）
14. 新增 `VERSION_EVOLUTION.md`（版本演進學習筆記，含每次優化的原理層/模型層/操作層拆解）
    與 `versions/v0_original.py`（最初版本存檔，機密已替換為佔位符）
15. 新增 `USER_GUIDE.md`（面向操作者的使用教學，不需要懂程式碼）
