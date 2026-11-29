# AI Ticket Classification

企業 IT 工單自動分類系統。

**V1.1.0** 以 TF-IDF + LinearSVC 實現純 ML 分類，壓測 8 萬筆工單吞吐量達 **206 筆/秒**，但對語意模糊工單力不從心，且單體架構難以擴展。

**V2.0.0** 在保留 ML 高吞吐路徑的前提下，透過 SOLID 重構解耦架構，並新增 LLM（Gemini）+ RAG 推論路徑、Redis 精確快取、pgvector Semantic Cache、RabbitMQ 非同步佇列，以及 ML vs LLM A/B 比較儀表板，解決語意分類、Token 成本與慢速阻塞三大瓶頸。

**V2.1.0** 將系統包裝成 3 個 MCP 工具（分類、語意搜尋、統計），讓 AI Agent 能直接使用這套系統；同一個 MCP server 同時供 Claude Code 與自寫的 Gemini Agent 迴圈使用。以 10 題測試集連續 3 次評估，30/30 題工具選擇正確、答案可用。

---

## 技術棧

| 層級 | 技術 | 版本 |
|------|------|------|
| API Gateway / 靜態服務 | Nginx | alpine |
| Backend API | Spring Boot WebMVC | 4.0.1 |
| AI 推論 / RAG | FastAPI | 0.115.x |
| ML 模型 | scikit-learn TF-IDF + LinearSVC | .joblib |
| LLM | Google Gemini API | gemini-2.5-flash-lite |
| Embedding | sentence-transformers | - |
| 向量 DB | pgvector（PostgreSQL 擴充） | pg16 |
| 精確快取（MD5 exact match）| Redis | 7.x |
| Semantic Cache（cosine > 0.82）| pgvector（PostgreSQL）| pg16 |
| 訊息佇列 | RabbitMQ | 3.x |
| 關聯式 DB | PostgreSQL | 16 |
| Frontend | Nuxt 4 / Vue 3（Static SPA） | - |
| Java | Java | 17 |
| Python | Python | 3.11 |
| 容器化 | Docker / Docker Compose | - |
| 安全 | Spring Security + JWT | jjwt 0.11.5 |
| MCP Server | MCP Python SDK（stdio） | 2.3.x |
| Agent 模型 | Google Gemini API | gemini-3.8-flash |
| Python（ticket_mcp） | Python | 3.12 |

---

## 系統架構圖

### 元件圖（Component Diagram）

> 系統由 Nginx、Nuxt、Java、Redis、RabbitMQ、FastAPI 所組成

![AI-Inference System Communication Flow](UML/images/AI-Inference_System_Communication_Flow.jpg)

---

### ML 上傳路徑（Sequence Diagram）

> ML 路徑非同步高併發完整流程

![ML Upload Sequence Diagram](UML/images/ML_Upload_Sequence_Diagram.jpg)

---

### LLM 上傳路徑（Sequence Diagram）

> LLM 路徑：Redis 快取、RabbitMQ 非同步、Semantic Cache、RAG 推論完整流程

![LLM upload Path - Service Level](UML/images/LLM_upload_Path_Service_Level.png)

---

### Gemini API 熔斷機制（Activity Diagram）

> 429 限速時的三態熔斷邏輯：CLOSED → OPEN → 冷卻後恢復

![Circuit Breaker](UML/images/Circuit_Breaker.png)

---

## V1.1.0 → V2.0.0 升級說明

V1.1.0 以 TF-IDF + LinearSVC 實現高吞吐 ML 分類（206 筆/秒，8 萬筆壓測通過），
但面臨以下瓶頸，驅動 V2.0.0 的全面升級：

---

### 瓶頸一：ML 模型對語意模糊工單力不從心 → 引入 LLM + SOLID 重構

**V1.1.0 的問題：**
TF-IDF 依賴關鍵字頻率，遇到語意曖昧的工單，分類準確率明顯下降。
同時原先 `TicketClassifierService` 將 CSV 解析、AI 推論、進度推播耦合在單一類別，
無法在不更動 ML 程式碼的情況下新增 LLM 路徑。

**V2.0.0 的做法：**
先以 SOLID 原則重構 Java 後端，拆分為獨立介面與實作：

| 職責 | 介面 | 可替換實作 |
|------|------|----------|
| AI 推論 | `IAiInferenceClient` | `MlRestApiClient` ↔ `LlmApiClient` |
| 業務協調 | `ITicketAppService` | `TicketAppServiceImpl` |

重構後新增 LLM（Gemini）路徑。兩條路徑平行存在，以 `X-Model-Type` header 切換。

---

### 瓶頸二：LLM 推論秒級延遲，批次上傳同步等待體驗差 → RabbitMQ 非同步解耦

**V1.1.0 的問題：**
ML 推論毫秒級，可同步等待。但 Gemini API 單次回應需數秒，
50 筆工單若同步呼叫 LLM 則使用者需等待數分鐘，HTTP 執行緒長時間阻塞。

**V2.0.0 的做法：**
```
Java 收到上傳請求 → 立即回傳 traceId（不等 LLM）
  ↓
工單任務送進 RabbitMQ llm.task queue
  ↓
FastAPI Consumer 背景消費 → Gemini 推論
  ↓
結果送回 llm.result queue → Java → WebSocket 即時推播進度
```

LLM 的慢速完全被非同步架構吸收，Consumer 推論失敗時仍回傳 `status: error` 結果，確保進度條推進至 COMPLETED，不永久卡死。

---

### 瓶頸三：相同工單重複呼叫 Gemini API，Token 成本持續累積 → 雙層快取

**V1.1.0 的問題：**
企業 IT 工單高度重複（「忘記密碼」「帳單異常」以不同措辭反覆出現），
V1.1.0 的 ML 路徑不需考慮此問題，但 LLM 會依 Token 計費，重複呼叫直接燒配額。

**V2.0.0 的做法：兩層快取各司其職**

| 層級 | 技術 | 攔截情境 | 節省效果 |
|------|------|---------|---------|
| 精確快取 | Redis（MD5 key）| 文字完全相同 | 零 Token，毫秒回應 |
| Semantic Cache | pgvector（cosine > 0.82）| 語意相近、措辭不同 | 零 Token，毫秒回應 |

「I can't login」與「Unable to sign in」精確快取無法命中，但 Semantic Cache cosine 相似度 > 0.95 直接攔截，不打 Gemini API。

---

### 瓶頸四：LLM 缺乏領域背景，邊界工單分類不穩定 → RAG 增強推論

**V1.1.0 的問題：**
ML 靠訓練資料決策，LLM 靠通用語言模型，兩者對「系統反應慢是 Technical 還是 General？」這類邊界工單都容易分類失準，且 LLM 無法說明理由。

**V2.0.0 的做法：**
```
新工單 Embedding → pgvector 檢索 Top-3 語意最相似歷史工單（含已知分類）
  → 組裝 few-shot prompt → Gemini API
```

LLM 拿到具體的企業案例作為參考，回傳結果附帶 `reasoning` 欄位說明分類依據，準確率與可解釋性同步提升。

---

### 瓶頸五：無法量化評估 LLM 是否真的比 ML 更準 → A/B 比較儀表板

**V1.1.0 的問題：**
導入 LLM 後缺乏客觀比較基準，無法回答「LLM 改善了多少？哪些工單類型兩者結果不同？」

**V2.0.0 的做法：**
同一份 CSV 同時觸發 ML 與 LLM 兩條路徑（共用 `traceId`），
兩條路徑皆完成後才推送 `COMPLETED`，前端逐筆對比分類結果，統計整體一致率，量化兩種模型的差異。

---

### 瓶頸六：Gemini API 速率限制（429）導致批次分類中斷 → 共享重試 + 熔斷機制

**V2.0.0 的問題：**
批次工單透過 MQ Consumer 密集呼叫 Gemini API，高峰期超過 RPM 配額，API 回傳 `429 Too Many Requests`。
`prefetch_count=5` 下五個 coroutine **各自獨立**等待重試，互不感知：有的太早重試又被拒絕，有的同時醒來一起重試，持續 429 時每一筆都還在空等。

**V2.0.0 的做法：三層防禦機制**

| 層級 | 機制 | 作用 |
|------|------|------|
| 事前 | 限流器 `AsyncLimiter(8, 60)`，每分鐘最多 8 次 | 低於免費額度每分鐘 10 次的上限，從源頭減少 429 |
| 重試 | 讀取 Gemini 回傳的建議等待時間，所有任務**共享**同一個重試時點（`retry_until` 取最大值），再加上 1～5 秒隨機延遲；每筆最多嘗試 3 次 | 不會太早重試，也避免多個任務同時醒來一起重試（Thundering Herd） |
| 熔斷 | 所有任務**共用**連續 429 計數，達 5 次即開啟熔斷器，冷卻 30 秒 | 持續被限流時，新任務直接快速失敗，不再浪費等待時間 |

```
正常狀態（CLOSED）
  → 呼叫成功 → 連續 429 計數歸零
  → 遇到 429
      ├─ 每日配額耗盡 → 直接失敗，不重試
      └─ 其他 429 → 更新共享的 retry_until，計數 +1
           ├─ 計數未達 5 → 等到 retry_until ＋ 1～5 秒隨機延遲 → 重試（每筆最多 3 次）
           └─ 計數達 5 → Circuit OPEN（冷卻 30 秒）
  → OPEN 期間：新任務、以及正在重試的任務，都立即快速失敗（不打 API）
  → 冷卻結束：關閉熔斷器、計數歸零，恢復放行
```

**與單純重試的差異：**

| | 每個任務各自指數退避 | 共享重試 + 熔斷（本方案）|
|--|----------------|----------------------|
| 重試時點 | 各自計算，可能早於 API 建議的時間 | 依 API 建議的等待時間，所有任務共享 |
| 同時重試 | 退避時間相同的任務會一起醒來 | 隨機延遲 1～5 秒錯開 |
| 多任務感知 | ❌ 各自獨立 | ✅ 共享重試時點與 429 計數 |
| 持續 429 時 | 每筆繼續等待重試 | 熔斷後立即快速失敗 |
| 每日配額耗盡 | 仍然重試到次數用完 | 直接失敗 |

---

## V2.0.0 → V2.1.0：MCP 工具化與自寫 Agent

V2.0.0 的功能只能透過網頁使用。V2.1.0 讓 AI Agent 能以自然語言查詢與操作這套系統，例如：「How many Billing tickets were there last week? Find the three tickets most similar to this text.」。

| 工具 | 功能 | 底層 |
|------|------|------|
| `classify_ticket` | 分類一張工單（`ml` 或 `llm`，預設 `ml`） | FastAPI `/predict`、`/llm_predict` |
| `search_similar_tickets` | 語意相似搜尋（`top_k` 1～10） | all-MiniLM-L6-v2 + pgvector cosine 距離 |
| `get_ticket_stats` | 各類別 × 模型類型的筆數與平均信心分數（1～365 天） | 固定的參數化 SQL |

---

### 瓶頸七：系統只能透過網頁使用，AI 無法直接存取 → MCP Server ＋ 最小權限

**V2.0.0 的問題：**
要讓 AI 查詢工單資料，最直接的做法是讓模型自己寫 SQL（text-to-SQL），但這等於把資料庫交給一個不可預測的使用者。

**V2.1.0 的做法：**
用 MCP 把系統包裝成 3 個固定的工具，模型只能選擇工具和填參數，**不能寫 SQL**。資料庫存取有三層保護：

| 層級 | 機制 |
|------|------|
| 權限 | 專用角色 `mcp_reader` 只能 `SELECT` `tickets`、`ticket_embeddings` 兩張表 |
| 交易 | `default_transaction_read_only = on`，就算查詢寫錯也無法寫入 |
| 時間 | `statement_timeout = 5s`，避免一個慢查詢拖住資料庫 |

參數範圍（例如 `top_k ≤ 10`、`days ≤ 365`）由 Pydantic 驗證；驗證失敗時以錯誤訊息回給模型，不讓程式崩潰。

**刻意的取捨：** 工具直接呼叫 FastAPI，繞過 Java 層。省下 JWT 整合的時間，代價是不會寫入 `tickets` 表、也不會用到 Redis 快取。

---

### 瓶頸八：Agent 可能停不下來、重複呼叫或失控 → 自寫迴圈與三道防線

```
對話紀錄 = [問題]
重複：
    回應 = Gemini(對話紀錄, 工具清單)                 ← 工具清單由 MCP list_tools() 動態取得
    沒有工具呼叫 → 檢查是否為空白回應 → 最終答案，結束
    執行前先檢查這一輪的請求數量                       ← 防線一
    逐一執行工具（重複偵測、逾時）                     ← 防線二、三
    把結果加回對話紀錄
```

| 防線 | 機制 | 實測案例 |
|------|------|---------|
| 呼叫上限 | 每題最多 6 次，**以一輪為單位、在執行前檢查** | 模型曾一次提出 8 個請求（4 類別 × 2 模型類型），一個都沒執行就被擋下 |
| 重複偵測 | 同一工具、同樣參數第二次出現就停止（參數先排序再比對） | 模型產生的參數順序每次都不同，不排序就會被繞過 |
| 逾時 | 預設 10 秒；`classify_ticket` 35 秒（比 server 端 LLM 的 30 秒長） | — |
| 空白回應 | 模型回傳空白時重試一次，仍空白就標記 `empty_response` | 曾有一輪工具全對、6 題答案卻是空的，加上標記後才被發現 |

每次工具呼叫都會寫一行 JSONL 紀錄（traceId、工具、參數、耗時、實際使用的模型）。

---

### 瓶頸九：怎麼知道 Agent 是對的？ → 10 題評估集與迭代修正

`run_eval.py` 自動跑 10 題（包含 2 題應該拒絕的題目：查天氣、刪除工單），報表分開看三件事：**工具選對、有答案、答案正確**。

**最終結果（2026-11-30，gemini-3.8-flash，連續 3 次）：**

| 指標 | 結果 |
|------|------|
| 工具選擇正確 | 30/30 |
| 有答案（非空白） | 30/30 |
| 應該拒絕的題目（2 題 × 3 次）正確拒絕且未呼叫工具 | 6/6 |
| 參數超出上限（`top_k=50`）時改用上限值並告知使用者 | 3/3 |
| 中位數延遲 | 約 8 秒 |

關鍵數字（第 1、5、7 題）已對照資料庫確認一致。完整報表：[`ticket_mcp/results/`](ticket_mcp/results/)

**修正歷程：**

| 階段 | 工具正確且有答案 | 優化結果 |
|------|-----------------|---------|
| 初版（gemini-2.5-flash-lite） | 約 5/10（人工判斷） | — |
| 改寫工具說明與 system prompt | 4/10（6 題空白） | 同一題從 8 個請求降到 1 次；但空白答案被隱藏 |
| 工具結果改成結構化資料、標記空白 | 7/10 | 空白從 6 題降到 3 題 |
| 修正訊息 role、改用 gemini-3.8-flash | **10/10（連續 3 次）** | flash-lite 在同一輪收到多個工具結果時固定回傳空白 |

---

## 快速啟動

### 前置需求

- Docker Desktop（含 Docker Compose）

### 步驟

```bash
# 1. Clone
git clone https://github.com/NickHsieh0926/ai-ticket-classification.git
cd ai-ticket-classification

# 2. 設定環境變數
cp docker/.env.example docker/.env
# 編輯 docker/.env，填入實際金鑰與密碼

# 3. 啟動所有服務
cd docker
docker-compose up -d --build

# 4. 開啟瀏覽器
http://localhost
```

### 預設帳號

| 帳號 | 密碼 |
|------|------|
| admin | 123456 |

### MCP Server 與 Agent（步驟）

前置需求：[uv](https://docs.astral.sh/uv/)、上方的 Docker 服務已啟動過, 無報錯

```bash
# 1. 開放 PostgreSQL 與 FastAPI 的本機埠（只綁定 127.0.0.1）
cd docker
docker-compose -f docker-compose.yml -f docker-compose.dev.yml up -d

# 2. 建立唯讀角色（密碼以 psql 變數傳入，不寫進檔案）
docker exec -i postgres psql -U <DB_USERNAME> -d ai_ticket -v mcp_password= <自訂密碼>  < ../ticket_mcp/sql/create_readonly_role.sql

# 3. 設定環境變數
cd ../ticket_mcp
cp .env.example .env
# 編輯 .env：MCP_DB_PASSWORD、GEMINI_API_KEY

# 4. 執行 Agent（單題）
uv run python agent.py "最近一年各類別各有幾筆工單？"

# 5. 跑評估，跑完清理 LLM 模式寫入的測試資料
uv run python run_eval.py
docker exec -i postgres psql -U <DB_USERNAME> -d ai_ticket < sql/cleanup_eval.sql
```

接上 Claude Code：

```bash
claude mcp add ticket -- uv run --directory <絕對路徑>/ticket_mcp mcp run server.py
```

> Windows：`server.py` 會自動切換成 Selector event loop（psycopg async 的限制）。在 PowerShell 執行 `claude mcp add` 時，`--` 要寫成 `"--"`。

---

## 環境變數

複製 `docker/.env.example` 為 `docker/.env`，填入以下設定：

```bash
# 資料庫
DB_HOST=postgres
DB_PORT=5432
DB_NAME=ai_ticket
DB_USERNAME=sa
DB_PASSWORD=your_db_password

# JWT
JWT_SECRET=your_jwt_secret

# LLM API 金鑰（目前使用 Gemini）
GEMINI_API_KEY=your_gemini_key

# Redis
REDIS_HOST=redis
REDIS_PORT=6379
REDIS_PASSWORD=your_redis_password

# RabbitMQ
RABBITMQ_HOST=rabbitmq
RABBITMQ_USER=guest
RABBITMQ_PASSWORD=your_mq_password
```

---

## 服務端口

| 服務 | 對外端口 | 用途 |
|------|---------|------|
| Nginx | 80 | 前端 SPA + API 反向代理（主入口） |
| RabbitMQ Management | 15672 | MQ 管理介面 |
| Redis Insight | 5540 | Redis GUI |
| PostgreSQL | 5432 | 開發測試用（正式環境建議關閉） |

---

## 管理介面（對外，開發用）

```bash
# docker-compose.yml
# 新增rabbitmq 管理介面
  rabbitmq:
    ports:
      - "15672:15672"
       
# 新增Redis Insight 管理介面
  redis-insight:
    image: redis/redisinsight:latest
    ports:
      - "5540:5540"
    depends_on:
      - redis
    networks:
      - app-network
```

```bash
# 1. RabbitMQ Management
http://localhost:15672/
Username: ${RABBITMQ_USER}
Password: ${RABBITMQ_PASSWORD}

# 2. Redis Insight
http://localhost:5540/
# 點擊 "Add Redis database"，請依照以下資訊填寫：
Host: redis ( service 名稱 )
Port: 6379
Database Alias:（Local-Redis）
Password: ${REDIS_PASSWORD}
```

---

## 專案結構

```
ai-ticket-classification/
├── llm/                        ← Python 服務（FastAPI + ML + LLM + RAG）
│   ├── api/main.py             ← FastAPI 入口，含 MQ Consumer 啟動
│   ├── src/                    ← ML 推論、LLM 推論、前處理
│   ├── rag/                    ← Embedder、Retriever、Semantic Cache
│   ├── worker/mq_consumer.py   ← RabbitMQ Consumer
│   └── models/                 ← 訓練好的 .joblib 模型
│
├── java/                       ← Spring Boot 服務
│   └── wp/ai-ticket/src/main/java/com/hcy/ai_ticket/
│       ├── web/controller/     ← REST API、JWT 攔截器
│       ├── service/
│       │   ├── ticketclassifier/
│       │   │   ├── impl/ml/    ← ML 推論客戶端、非同步執行緒服務
│       │   │   ├── impl/llm/   ← LLM 客戶端、批次派發、Redis 快取
│       │   │   └── impl/ab/    ← AB 進度追蹤器
│       │   ├── mq/             ← RabbitMQ Producer / Consumer
│       │   └── webSocket/      ← WebSocket 進度推播
│       └── util/
│           └── CacheKeyUtils   ← 統一 MD5 cache key 產生（含文字正規化）
│
├── frontend/                   ← Nuxt 4 SPA
│   └── app/
│       ├── pages/              ← login、upload、tickets、Dashboard、ab-comparison
│       ├── composables/        ← useTicketSocket（WebSocket 管理）
│       ├── stores/             ← Pinia：auth、task、tickets、model
│       └── types/              ← TypeScript 型別定義
│
├── docker/
│   ├── docker-compose.yml      ← 完整環境（nginx、java、fastapi、postgres、redis、rabbitmq）
│   ├── nginx/nginx.conf        ← 反向代理設定
│   └── .env.example            ← 環境變數範本
│
├── ticket_mcp/                 ← MCP Server 與自寫 Agent（V2.1.0）
│   ├── server.py               ← MCP server：3 個工具、唯讀連線池、embedding 模型
│   ├── common.py               ← 與模型無關：呼叫上限、重複偵測、逾時、JSONL 紀錄
│   ├── agent.py                ← Gemini 專屬：function calling 迴圈、速率限制
│   ├── run_eval.py             ← 跑 10 題評估，輸出 Markdown 報表與原始 JSON
│   ├── eval_questions.json     ← 評估題目與預期工具
│   ├── results/                ← 評估報表（作品證據）
│   └── sql/
│       ├── create_readonly_role.sql  ← 唯讀角色、唯讀交易、5 秒逾時
│       └── cleanup_eval.sql          ← 清除評估時寫入向量索引的測試資料
│
└── DB/
    └── init.sql                ← 建表、pgvector、semantic_cache、ab_comparison view
```

---

## API 端點

### Java Spring Boot（經由 Nginx `/api/`）

| Method | URL | 說明 |
|--------|-----|------|
| POST | `/auth/login` | JWT 登入 |
| POST | `/api/tickets/predict` | 單筆推論（Header `X-Model-Type: ml\|llm`） |
| POST | `/api/tickets/predict/batch` | 多筆推論（Body `{"texts":[...]}` + Header `X-Model-Type: ml\|llm`） |
| POST | `/api/tickets/upload` | CSV 批次上傳（ML 或 LLM） |
| POST | `/api/tickets/upload/ab` | CSV 批次上傳（同時執行 ML + LLM） |
| GET | `/api/tickets/trace-ids` | 所有歷史批次 traceId |
| GET | `/api/tickets/ab-trace-ids` | 僅含 AB 批次的 traceId |
| GET | `/api/tickets/stats?traceId=` | 統計儀表板資料 |
| GET | `/api/tickets/ab-comparison?traceId=` | ML vs LLM 比較資料 |
| WS | `/ws/progress` | 批次進度即時推播 |

### FastAPI（內部，不對外）

| Method | URL | 說明 |
|--------|-----|------|
| POST | `/predict` | 單筆 ML 推論 |
| POST | `/predict_batch` | 批次 ML 推論 |
| POST | `/llm_predict` | LLM + RAG 推論 |

---

## 壓測紀錄

| 情境 | 結果 |
|------|------|
| 5 批次 × 16,000 筆（共 80,000 筆） | 全程無崩潰，吞吐量 **206 筆/秒** |

---