# 版本演進學習筆記

本文件記錄 `ScanMailbox.py` 從最初版本到 `v1.0.0-production` 的每一次優化，並拆成三層來看：

- **原理層**：這個改動背後對應的電腦科學／工程原則，「為什麼」這樣做是對的
- **模型層**：這個改動如何改變了系統的「結構模型」——資料怎麼流、狀態怎麼存、責任怎麼切
- **操作層**：實際落地的程式碼變化——用了什麼 API、什麼寫法

原始版本完整程式碼見 [`versions/v0_original.py`](versions/v0_original.py)（機密資訊已替換為佔位符）。
最終生產版本見 repo 根目錄 `ScanMailbox.py`（git tag `v1.0.0-production`）。

---

## Iteration 0 → 1：安全與穩定性重構

### 觸發問題
原始版本把 Exchange 密碼、Gemini API Key、Telegram Token 明碼寫死在 `.py` 檔案裡；狀態檔用相對路徑（依賴呼叫時的工作目錄）；晨間補漏用「今天是不是週一」判斷要不要補週末，遇到非週末的連續斷檔（例如電腦關機兩天）完全補不到；Exchange/Telegram 都沒有重試機制；`ps_error.log` 靠 PowerShell wrapper 的 `*>>` 疊加、從不清理；失敗時腳本正常結束（exit code 0），Task Scheduler 完全看不出「上次執行其實失敗了」。

### 原理層
1. **關注點分離（Separation of Concerns）**：機密資訊、程式邏輯、執行期狀態是三種生命週期完全不同的東西——機密要嚴格管控存取、邏輯要進版控可追蹤、狀態每台機器每次執行都不同不該進版控。混在同一份原始碼裡違反了這個分離原則，也讓「這份程式碼安不安全分享」這個問題無法簡單回答。
2. **顯式失敗優於靜默失敗（Fail Loud, Not Silent）**：一個排程任務如果失敗了卻用 exit code 0 結束，等於把「失敗」偽裝成「成功」，監控系統（這裡是 Task Scheduler 的 Last Run Result）完全失去意義。這是可觀測性（Observability）的基本原則：系統的外部訊號要如實反映內部狀態。
3. **Checkpoint / Watermark 模式**：晨間補漏需要知道「已經確保處理到哪一天了」，用一個單調遞增的日期戳記（watermark）取代「今天星期幾」這種跟實際覆蓋範圍無關的旁路判斷，是分散式系統/批次處理中常見的「續傳」設計模式（想像成 Kafka consumer 的 offset）。
4. **暫時性錯誤 vs 永久性錯誤要分開處理**：網路抖動、伺服器暫時過載屬於「重試通常會成功」的暫時性錯誤；帳號密碼錯誤屬於「重試一百次結果都一樣」的永久性錯誤。把兩者用同一套重試邏輯處理，要嘛對永久性錯誤浪費時間重試，要嘛對暫時性錯誤太早放棄。

### 模型層
- 新增一個「設定層」：`config.json`（機密）與 `ScanMailbox.py`（邏輯）分離，程式啟動時讀取設定層，之後全程只用記憶體變數。
- 路徑解析模型從「相對於呼叫者的工作目錄」改成「相對於腳本自身檔案位置」（`BASE_DIR = os.path.dirname(os.path.abspath(__file__))`），讓腳本不管怎麼被呼叫都行為一致。
- 晨間補漏從「規則判斷（if 週一...）」改成「狀態機」：讀取上次 watermark → 算出要補的區間（含上限，避免無限回溯）→ 執行成功才推進 watermark。
- 新增「連線層」的重試包裝（`connect_exchange`），把「怎麼連線」跟「連線失敗要怎麼辦」分開成獨立函式。

### 操作層（節錄關鍵 diff）

**機密抽離：**
```python
# Before（v0）
EXCHANGE_PASSWORD = 'YOUR_PASSWORD_HERE'

# After（v1）
CONFIG = load_config()  # 從 config.json 讀取，檔案本身被 .gitignore 排除
EXCHANGE_PASSWORD = CONFIG["exchange_password"]
```

**路徑穩健化：**
```python
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
def _p(name): return os.path.join(BASE_DIR, name)
LOG_FILE = _p("mail_analyzer.log")
```

**連線重試（區分永久 vs 暫時性錯誤）：**
```python
def connect_exchange(max_retries=3, base_delay=5):
    for attempt in range(1, max_retries + 1):
        try:
            ...
            return Account(...)
        except UnauthorizedError:
            raise  # 帳密錯誤，重試無意義，直接放棄
        except Exception as e:
            time.sleep(base_delay * attempt)  # 暫時性錯誤，退避重試
```

**晨間補漏改成 watermark 模式：**
```python
# Before: if now.weekday() == 0: 補週末 else: 補昨天
# After:
start_date = last_covered_date + timedelta(days=1)  # 從上次涵蓋日期的隔天開始
start_date = max(start_date, yesterday - timedelta(days=MAX_HISTORICAL_LOOKBACK_DAYS - 1))  # 上限回溯天數
```

**失敗要讓外部看得見：**
```python
if not all_tasks_success:
    sys.exit(1)  # Task Scheduler 的 Last Run Result 才會如實反映失敗
```

**移除 log 重複輸出源頭**：拿掉 `logging.StreamHandler()`，因為它輸出到 stdout 的內容會被 PowerShell 的 `*>> ps_error.log` 疊加，跟 `mail_analyzer.log` 完全重複，是 `ps_error.log` 293KB 無限增長的根因。

---

## Iteration 1 → 2：Inbox 子資料夾掃描

### 觸發問題
使用者問：現在只掃 Inbox 本身，子資料夾（例如規則自動分類的信件）會不會漏掉？

### 原理層
**API 能力邊界要先查證，不能用「感覺應該可以」猜**。這一版一開始踩了一個坑：以為 EWS 的 item 查詢跟 folder 查詢共用同一組 `Deep`/`Shallow` 列舉值，直接套用 `.depth(DEEP)`，結果 EWS 的 `FindItem` 操作**根本沒有 `Deep` 這個選項**（只有 `FindFolder` 才有——列資料夾清單跟抓信件是兩個不同的 SOAP operation，各自的 enum 不共用）。這個錯誤直到 Iteration 4 真的實跑才被抓到，是很典型的「表面上編譯得過、邏輯上看起來合理，但沒有對照官方 API 規格驗證」的錯誤——教訓是：**假設要用真實環境驗證，不能只靠語法檢查跟 dry-run 假資料測試**。

### 模型層
（正確作法見 Iteration 4 的修復）從「單一資料夾查詢」擴展成「資料夾集合查詢」：把 Inbox 本身跟它所有子資料夾（遞迴）當成一個查詢範圍（`FolderCollection`），底層對每個資料夾各發一次請求、結果合併後統一往下游（去重、分析）送——下游完全不需要知道資料來自幾個資料夾，這是良好抽象的體現：呼叫端只看到「一串信件」，不需要關心背後是 1 個查詢還是 N 個查詢的合併結果。

### 操作層

**第一次嘗試（有 bug，Iteration 4 才修正）：**
```python
from exchangelib import Credentials, Account, DELEGATE, DEEP
...
account.inbox.filter(...).depth(DEEP).order_by(...)
# 實跑後噴錯：
# exchangelib.errors.InvalidEnumValue: 'depth' 'Deep' must be one of
# ['Associated', 'Shallow', 'SoftDeleted']
```

正確修法（`_inbox_search_scope`，詳見 Iteration 4）：
```python
from exchangelib import FolderCollection
def _inbox_search_scope(account):
    return FolderCollection(account=account, folders=[account.inbox, *account.inbox.walk()])
```

---

## Iteration 2 → 3：Map-Reduce 平行批次分析管線

### 觸發問題
使用者要求優化「歸迴效率、線程利用、防呆及崩潰處理、以數理/pipe 形式優化 Gemini 運算時程」。晨間補漏一次要分析 155 封信時，是把所有信件塞進同一個 Gemini prompt、單一次序列呼叫，耗時隨信件量線性增加，且大 prompt 有分析品質下降的風險。

### 原理層
1. **Map-Reduce 模式**：把一個大工作（分析 N 封信）切成多個獨立子工作（分析每一小批信），各自平行處理（Map），最後把結果組合起來（Reduce，這裡選擇「分段呈現」而非再做一次合併摘要，兩者是延遲/成本的取捨）。子工作彼此沒有相依關係，是平行化的必要條件。
2. **I/O bound 工作用執行緒平行化是划算的**：呼叫 Gemini API 的耗時主要花在網路等待（I/O wait），不是 CPU 運算，Python 的 GIL 只鎖 CPU-bound 的位元組碼執行，不鎖 I/O 等待，所以多執行緒對這種場景能拿到接近線性的加速比，不需要上到多進程或 async。
3. **局部失敗不該擴散成全域失敗（Fault Isolation / Bulkhead 模式）**：把一個大批次拆成小批次後，也連帶拿到「壞船艙隔離」的好處——一個批次的 Gemini 呼叫失敗（逾時、被限流），只讓那個批次失敗，其他批次照常完成、照常發送，失敗批次的信件單純不標記已處理，下次排程自然只重試沒完成的那部分。這比「整批要嘛全成功、要嘛全部重來」健壯得多。
4. **窄查詢原則（Query Projection / 只拿你要的欄位）**：EWS 預設會回傳一個 item 的所有欄位（附件中繼資料、分類、重要性…），但下游只用得到 5 個欄位。用 `.only()` 限制回傳欄位，減少序列化/反序列化與網路傳輸量，是資料庫查詢優化裡「SELECT 需要的欄位而非 SELECT *」同一個原則在 EWS 上的應用。

### 模型層
系統從「單次序列呼叫」變成一條四階段管線：**抓信 → 整理成結構化紀錄 → 依信件量決定切幾批 → 平行送 Gemini（各批獨立成敗）→ 合併結果**。新增 `_collect_messages` 回傳結構化 `dict` 而非直接組字串，把「資料收集」跟「格式化成 prompt 文字」拆成兩個獨立步驟，這樣去重（Iteration 4）才能插進資料收集跟格式化之間，不用改動兩端。

### 操作層

**逐信容錯（一封壞信不拖垮整批）：**
```python
def _collect_messages(messages, processed_ids):
    records = []
    for message in messages:
        try:
            ...
            records.append({...})
        except Exception as e:
            logging.warning(f"跳過一封無法解析的信件（不影響其餘信件處理）: {e}")
    return records
```

**Map-Reduce 核心：**
```python
GEMINI_CHUNK_SIZE = 40
GEMINI_MAX_CONCURRENCY = 3

chunks = [records[i:i+GEMINI_CHUNK_SIZE] for i in range(0, len(records), GEMINI_CHUNK_SIZE)]
with ThreadPoolExecutor(max_workers=min(GEMINI_MAX_CONCURRENCY, len(chunks))) as executor:
    future_map = {executor.submit(summarize_batch_with_gemini, ...): idx for idx, c in enumerate(chunks)}
    for future in as_completed(future_map):
        chunk_summaries[future_map[future]] = future.result()  # 單一批次的例外被隔離在這裡
```

**查詢欄位投影：**
```python
MAIL_QUERY_FIELDS = ('subject', 'sender', 'text_body', 'body', 'datetime_received')
messages = account.inbox.filter(...).only(*MAIL_QUERY_FIELDS).order_by(...)
```

---

## Iteration 3 → 4：五項效能與防呆優化 ＋ 子資料夾 bug 修復

### 觸發問題
使用者問「還有甚麼可以優化」，選擇全部採納：log 雜訊、連線重用、原子寫入、信件去重、逾時收緊；接著實跑時，才真正觸發到 Iteration 2 埋下的 `.depth(DEEP)` bug（因為前兩次實跑剛好都沒真的走到那行程式碼）。

### 原理層
1. **訊號雜訊比（Signal-to-Noise Ratio）**：exchangelib 內部的除錯訊息（`Assuming timezone`...）跟業務邏輯訊息混在同一個 log 裡，稀釋了真正有用的訊息密度。把第三方函式庫的 logger 單獨調高門檻（只留 WARNING 以上），是「調整日誌粒度到剛好夠用」的實務作法。
2. **連線重用攤銷固定成本（Amortizing Fixed Costs）**：每次 HTTPS 請求都包含 TCP 三次握手＋TLS 交握，這是固定成本，跟請求本身要處理的資料量無關。用同一個 `requests.Session()`（底層是 keep-alive 連線池）讓同主機的多次請求重用同一條連線，把這個固定成本從「每次請求付一次」攤銷成「每條連線付一次」。這對本來就要平行呼叫同一個 Gemini host 的 Map-Reduce 管線效益更明顯。
3. **原子性（Atomicity）與部分寫入（Torn Write）**：`open(path, 'w')` 直接覆寫是「先清空、再寫入」，如果程式在寫到一半時被強制中止（Task Scheduler 砍掉、斷電），檔案會停在「清空但沒寫完」的損毀狀態。作業系統保證同一個磁區內的 `rename`/`replace` 是原子操作（要嘛完全生效、要嘛完全不生效，不會有中間狀態），所以「寫暫存檔 → 原子改名蓋掉正式檔」是避免 torn write 的標準模式。
4. **資料去重降低有效負載（Effective Payload Reduction）**：對 LLM 來說，輸入長度直接影響延遲與費用。如果 100 封信裡有 90 封是同一個系統通知的重複發送，把它們當成 100 份獨立輸入送進 prompt 是資訊冗餘——用「主旨＋寄件者」當 key 分組、組內只留少數樣本＋計數，是一種語意層的資料壓縮，在不遺漏資訊（仍標註「還有 N 封」）的前提下大幅縮小輸入量。
5. **超時是資源管理，不是可有可無的細節**：任何跨網路呼叫都應該有明確上限，否則一個掛住的連線可能無限期佔用執行緒/佔用批次視窗。把 `Protocol.TIMEOUT` 從預設 120 秒收緊到 60 秒，是在「給暫時性抖動足夠容忍空間」跟「不要讓單一請求拖垮整體排程窗口」之間找一個更合理的平衡點。

### 模型層
- 新增一個「去重層」，插在資料收集（`_collect_messages`）與批次分析（`summarize_emails_pipeline`）之間：`_dedupe_for_prompt` 把 N 封原始信件壓縮成 M 個「分析單位」，每個單位攜帶它所代表的**所有**原始信件 id（`ids` 欄位，複數），確保分析成功後仍能把所有被合併的原始信件正確標記為已處理——**壓縮的是送進 Gemini 的內容，不是「已處理」這個追蹤粒度**，這兩者必須分開設計，否則會出現「合併了 3 封信的分析單位成功，但只標記了 1 封」的漏標 bug。
- 修正子資料夾查詢的模型：從「對單一資料夾用不存在的 Deep enum」改成「把 Inbox + 所有子資料夾包成一個 `FolderCollection`，對每個資料夾分別查詢再合併」，這才是 Iteration 2 想要但沒做對的模型。

### 操作層

**exchangelib 雜訊 log 關閉：**
```python
logging.getLogger('exchangelib').setLevel(logging.WARNING)
```

**HTTP Session 重用（thread-safe，可放心跨執行緒共用）：**
```python
SESSION = requests.Session()
def _post_with_fallback(url, **kwargs):
    return SESSION.post(url, **kwargs)  # 原本是每次 requests.post(...)
```

**原子寫入：**
```python
def _atomic_write(path, content):
    tmp_path = f"{path}.tmp"
    with open(tmp_path, 'w', encoding='utf-8') as f:
        f.write(content)
    os.replace(tmp_path, path)  # os.replace 在同一個磁區內是原子操作
```

**去重（保留原始 id 對應關係，避免漏標）：**
```python
def _dedupe_for_prompt(records):
    groups = {}  # key = (subject, sender)
    for r in records:
        groups.setdefault(key, []).append(r)
    units = []
    for group in groups.values():
        sample = group[:DEDUPE_SAMPLE_SIZE]
        units.append({
            "subject": ..., "body": "...(合併同組樣本 + 「另有 N 封」提示)",
            "ids": [r["id"] for r in group],  # 複數，保留組內所有原始 id
        })
    return units
```

**子資料夾 bug 真正修復：**
```python
# Before（v2，會噴 InvalidEnumValue）
account.inbox.filter(...).depth(DEEP)

# After（v4，正確）
from exchangelib import FolderCollection
def _inbox_search_scope(account):
    return FolderCollection(account=account, folders=[account.inbox, *account.inbox.walk()])
scope = _inbox_search_scope(account)
messages = scope.filter(...).only(*MAIL_QUERY_FIELDS).order_by(...)
```

**EWS 逾時收緊：**
```python
from exchangelib.protocol import Protocol
Protocol.TIMEOUT = 60  # 預設 120 秒
```

---

## Iteration 4 → 5：Log 整理與 Rotation 強化

### 觸發問題
Log 檔案散落在腳本主目錄，跟程式碼、設定檔混在一起；輪替後的舊 log 是純文字，沒有壓縮，長期累積會佔用越來越多磁碟空間。

### 原理層
1. **關注點的實體分離也適用於檔案系統佈局**：跟 Iteration 1 的「機密/邏輯分離」是同一個原則的延伸——log 是「觀測資料」，跟「原始碼」「設定」是不同性質的產物，實體上分開放（獨立的 `logs/` 目錄），對人（找檔案）跟對工具（.gitignore 規則、備份策略）都更簡單。
2. **時間局部性（Temporal Locality）與壓縮**：文字 log 有大量重複的格式樣板（時間戳記格式、`[INFO]` 前綴、重複片語），這種高度重複的文字資料用一般壓縮演算法（gzip/DEFLATE）通常能壓到 10% 以下。「舊到不會再被寫入的資料」是壓縮的最佳候選——反正不會再修改，只有「萬一要查」的讀取需求，用 CPU 時間（壓縮/解壓縮）換磁碟空間是划算的交易。
3. **保留期限應該由「維護成本」而非「隨便訂」決定**：原本 `backupCount=7` 可能只是隨手訂的數字。當壓縮後每天的量從 20~30KB 降到 1~3KB，用同樣的磁碟預算可以保留更長時間（14 天），對「回頭查上禮拜發生什麼事」這種常見的除錯情境更友善。

### 模型層
Log 系統從「單一輪替策略（只按時間切檔）」升級成「輪替＋壓縮」兩段式：`TimedRotatingFileHandler` 負責「什麼時候該切檔」，切檔動作本身透過覆寫 `.rotator`／`.namer` 兩個 hook 接上壓縮邏輯——這是「策略與機制分離」的體現：`logging` 標準函式庫負責決定 rotate 的時機（機制），我們只需要提供「怎麼 rotate」的客製化實作（策略），不需要重寫整個 handler。

### 操作層

**log 目錄獨立：**
```python
LOG_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "mail_analyzer.log")
```

**輪替時自動壓縮（掛 rotator/namer hook）：**
```python
def _gzip_rotator(source, dest):
    with open(source, 'rb') as f_in, gzip.open(dest, 'wb') as f_out:
        shutil.copyfileobj(f_in, f_out)
    os.remove(source)

_log_handler = TimedRotatingFileHandler(LOG_FILE, when="midnight", interval=1, backupCount=14, encoding='utf-8')
_log_handler.rotator = _gzip_rotator
_log_handler.namer = lambda name: name + ".gz"
```

（同一輪對話中也順手把散落在腳本主目錄的 7 個舊 log 手動搬進 `logs/` 並壓縮，屬於一次性資料清理，不是程式邏輯變更。）

---

## Iteration 5 → 6：生產環境鎖定（`v1.0.0-production`）

### 觸發問題
程式邏輯已經穩定驗證過，需要一個「明確的、之後改動不會意外覆蓋掉」的基準點，並補齊給「未來維護者（含未來的你）」看的說明文件。

### 原理層
1. **不可變快照（Immutable Snapshot）**：git commit 一旦建立，其內容用 SHA-1/SHA-256 內容雜湊定位，往後任何修改都會產生新的 commit，不會悄悄改掉舊的——這是「鎖版本」在技術上真正的意涵：不是「檔案唯讀」，而是「這個內容有一個永久、可驗證的座標可以回得去」。`git tag` 則是給這個座標一個好記的名字。
2. **建置產物與原始碼分離（Build/Config Artifacts vs Source）**：`requirements.txt` 精確釘住套件版本（而非只寫套件名稱），是「可重現建置」（Reproducible Build）的基本要求——同一份 `requirements.txt`，一年後在另一台機器上 `pip install` 出來的環境理論上要跟今天一致，不會因為套件升級而行為改變。
3. **文件是系統的一部分，不是事後補充**：`README.md`／版本紀錄不是「寫給別人看的裝飾」，而是承載了「為什麼這樣設計」這種**程式碼本身無法表達**的資訊（程式碼只能告訴你「現在是什麼」，不能告訴你「為什麼不是別的做法」）。這份文件本身也是同一個原則的實踐。

### 模型層
專案從「一個 `.py` 檔案＋一堆散落的執行期檔案」變成有明確分層的專案佈局：**原始碼／設定範本／依賴宣告**（進版控）vs **真實機密／執行期狀態／log**（不進版控，`.gitignore` 明確畫界）。`config.json.example` 讓「這個專案需要哪些設定欄位」這件事本身可以被版控追蹤，而不用翻程式碼才知道。

### 操作層
```powershell
git init
git config --local user.name "yourname"
git config --local user.email "your_account@example.com"
git add .gitignore Mail_Analyzer_Bot.xml README.md ScanMailbox.py config.json.example requirements.txt
git commit -m "Production v1.0.0: Exchange 郵件 AI 摘要機器人 ..."
git tag -a v1.0.0-production -m "生產環境鎖定版本：已通過語法編譯、邏輯 dry-run、兩次真實環境端到端驗證"
```

---

## 總覽表

| Iteration | 一句話 | 核心原理 | 對應模式/概念 |
|---|---|---|---|
| 0 → 1 | 機密抽離、watermark 式補漏、失敗要讓外部看得見 | 關注點分離、Fail Loud、Checkpoint | Separation of Concerns |
| 1 → 2 | 子資料夾掃描第一次嘗試（埋下 bug） | API 能力邊界需查證，不能用類比猜 | — |
| 2 → 3 | Map-Reduce 平行批次分析 | I/O bound 平行化、故障隔離、窄查詢 | Map-Reduce、Bulkhead |
| 3 → 4 | 五項優化＋修好子資料夾 bug | 訊號雜訊比、連線攤銷、原子性、語意去重、逾時管理 | Amortization、Atomic Rename |
| 4 → 5 | Log 整理與壓縮輪替 | 實體關注點分離、時間局部性壓縮 | Strategy/Mechanism 分離 |
| 5 → 6 | 生產環境鎖定 | 不可變快照、可重現建置、文件即系統 | Immutable Snapshot |
