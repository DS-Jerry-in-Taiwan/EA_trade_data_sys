# MT5 Trade Data Downloader (Linux/Docker)

**版本**: v4.2.5 (2026-12-25)
**描述**: 單一 repository、單一 application image 的 MT5 交易資料與受控執行服務。部署使用 `mt5-server`、`trade-data-service` 與 `execution-service` 三個容器；資料服務由 supervisor 管理三個職責分離的 process。

---

## 系統架構

```
┌─────────────────────────────────────────────────────┐
│                   mt5-server                        │
│  ┌──────────┐  ┌──────────────────────────────┐    │
│  │   MT5    │  │  RPyC Proxy (pymt5linux)     │    │
│  │  Terminal │◄─┤  Port 8001                   │    │
│  │  (Wine)   │  │  wine C:/Python/python.exe  │    │
│  └──────────┘  └──────────┬───────────────────┘    │
│    VNC Port 6081          │                         │
└───────────────────────────┼─────────────────────────┘
                            │ RPyC
┌───────────────────────────┼─────────────────────────┐
│ trade-data-service (:8090, one container, supervised)│
│  ┌───────────────────┐    │  tick NDJSON             │
│  │ Tick Service      │◄───┘──▶ Unix socket ─────┐    │
│  │ sole tick poller  │                         │    │
│  └───────────────────┘                         ▼    │
│  ┌───────────────────┐    atomic CSV       ┌────────┐│
│  │ History Worker    │───────────────┐     │Gateway ││
│  │ background writer │               ├────▶│ :8090  ││
│  └───────────────────┘               │read └────────┘│
│                         persisted history             │
│  Supervisor: starts all 3, forwards shutdown, fails   │
│  the container lifecycle when any child exits.        │
└──────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────┐
│ execution-service (:8091)                            │
│  execution contract, auth/idempotency stores          │
│  mutation disabled by default (fail-closed)           │
└──────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────┐
│              Trade Analytics Pipeline                │
│  MT5 Bridge API ─→ service/etl/trade_etl.py ─→        │
│  PostgreSQL trade_analytics ─→ Grafana Dashboard      │
└──────────────────────────────────────────────────────┘
```

### 核心元件

| 元件 | 語言 | 角色 |
|:-----|:-----|:-----|
| MT5 Terminal | Wine/Python | 數據源，透過 MetaTrader5 Python API |
| RPyC Proxy (pymt5linux) | Python | 容器網路內的 MT5 橋接（8001 不對 host 公開） |
| MT5 Session Owner | Python | 單一 MT5 連線擁有者；其他 process 經 `/run/trade-data/mt5-owner.sock` 送 allowlisted 請求（`service/infrastructure/mt5/session_owner.py`），每次歷史讀取最多 5000 根 |
| MT5Client | Python | 各 process 自有、thread-safe 的統一連線管理 (`service/infrastructure/mt5/client.py`) |
| TickService | Python | 唯一週期性 tick poller，透過 `/run/trade-data/ticks.sock` 發佈 versioned NDJSON |
| HistoryService | Python | 獨立背景 worker；增量抓取、合併、去重並原子發佈 CSV 與 ready marker |
| AccountService | Python | 帳戶資訊、持倉、委託、成交歷史查詢 |
| API Gateway | Python (Flask) | REST API + WebSocket (Flask-SocketIO), port 8090 |
| Execution Service | Python (Flask) | separately gated execution contract, port 8091 |
| Trade ETL | Python | 只讀交易資料 + OHLC CSV 匯入 PostgreSQL (`service/etl/trade_etl.py`) |
| PostgreSQL | SQL | `trade_analytics` 交易分析資料庫 |
| Grafana | Dashboard | 交易績效與 K 線報表 |

### 資料與連線生命週期

1. `mt5-server` 等待 Wine terminal ready，才啟動容器內的 RPyC bridge。
2. Compose 在 `mt5-server` 可用後啟動 `trade-data-service`（port 8090）與 `execution-service`（port 8091）。
3. `trade-data-service` 啟動時從 bind-mounted `mt5docker/requirements.txt` 安裝依賴；依賴不是 baked 進 image。
4. PID 1 supervisor 啟動 Tick Service、History Worker、API Gateway 三個 process。各 process 經 `MT5Client` 自行建立及重試 RPyC 連線。
5. Tick Service 建立 Unix socket 並持續輪詢 MT5。Gateway 的 consumer 連線後先收到 snapshot，再接收 live tick；斷線時以 bounded backoff 重連。外部 client 只連 Gateway：REST 讀取最新 snapshot，Socket.IO client `subscribe` 後由 Gateway push，WebSocket 本身不會輪詢。
6. History Worker 寫入暫存檔並原子替換 persisted CSV；Gateway 只透過 repository 讀取已完成資料，不會在歷史查詢 request 中同步呼叫 MT5。
7. `execution-service` 使用獨立的 execution interface 與 durable authorization/idempotency stores；`EXECUTION_MUTATION_ENABLED=false` 時只允許唯讀合約，任何 mutation 皆 fail-closed。
8. 收到 `SIGTERM`/`SIGINT` 時 supervisor 要求三個 child graceful shutdown，逾時才強制終止；任何 child 意外退出會停止其餘 child 並讓容器非零退出。

`/api/v1/health` 的 `ready` 只由即時資料 critical path 決定：IPC 已連線、Tick Service status 新鮮健康，且所有設定 symbol 都有 fresh tick。History Worker 異常會回報 `status: degraded`，但不阻塞即時資料 readiness；即時路徑未 ready 則 HTTP 503。health handler 不會觸發 MT5/RPyC request。

### 歷史快取保留量與 readiness

保留量設定在 `service/config/settings.yaml` 的 `history_service`。設定只在服務啟動時讀取，改完要重啟 `trade-data-service`。

| Timeframe | `minimum_bars` | 約略涵蓋（FX/XAU，每週 5 天） | 說明 |
|:----------|---------------:|:------------------------------|:-----|
| M5 | 28800 | 約 140 天 | Issue #188：90 天保留量。Issue #206 曾暫時調到 65000 做一次性研究回補，研究端取完資料後已調回 |
| M15 | 9600 | 約 140 天 | Issue #188：90 天保留量 |
| H1 | 2400 | 約 140 天 | Issue #188 |
| D1 | 200 | 約 280 天 | |

- `fetch_page_size` 必須 ≤ 5000。Session owner 會拒絕超過 5000 根的單次讀取；History Worker 啟動時檢查這個上限，超過就拒絕啟動（#208）。完整 M5 讀取是 6 頁，共用一個 `fetch_timeout_seconds`（10 秒）預算。

### 快取讀寫成本

- **`/rates/<symbol>` 重用已驗證的發佈（#213）**：Gateway 對同一份發佈只讀一次 CSV、只驗證一次。檔案的 inode、大小、mtime、ready marker 或 manifest 改變時，才重新讀取。所有 readiness 檢查和 forming bar 檢查仍然每個 request 都執行。
- **History Worker 只在內容改變時寫 CSV（#212）**：沒有新 bar 的 tail cycle 不重寫 CSV，但仍然每個 cycle 發佈 ready marker 和 manifest，`publication_version` 照常遞增。重啟後的第一個 cycle 一定會寫一次。
- 每個 series 的 `ready` 只看資料是否收齊且新鮮（Issue #199）。缺口只是附註，不會阻塞 `ready`，也不限制可用的 bar。
- 重啟後，部分 series 的 M5 要幾輪（約 6–7 分鐘）重新驗證缺口才會回到 `ready`，期間 log 顯示 `history gap verification budget exhausted`。這是預期行為（#204、#205）。

`/api/v1/rates/status` 的每個缺口有一個 `classification`：

| Classification | 意思 |
|:---------------|:-----|
| `expected_session_break` | 休市時間表證明整段缺口都是休市 |
| `cache_backfill_gap` | 時間表說是開市，但沒有 bar；Worker 已向 MT5 確認，MT5 也沒有 |
| `unknown` | 這段時間沒有時間表證據，無法判斷。不代表資料遺失 |

`cache_availability.<series>.gaps_verified` 只在**所有**缺口都是 `expected_session_break` 時為 `true`。時間表證據來自 MQL5 exporter 發佈的「目前」每週時間表，只涵蓋實際觀察到同一版時間表的期間（見 `/run/trade-data/quote-schedule-windows.json`）。所以較早的缺口通常是 `unknown`，保留量愈大的 series，`gaps_verified` 愈常是 `false`。這是資訊欄位，不影響 `ready`。

---

## REST API 端點

| 方法 | 端點 | 說明 |
|:----|:-----|:------|
| GET | `/api/v1/health` | 健康檢查 |
| GET | `/api/v1/ticks/<symbol>` | 即時報價 (Bid/Ask) |
| GET | `/api/v1/rates/<symbol>?timeframe=M5&days=7&limit=100` | K 線歷史（CSV 快取，支援分頁） |
| GET | `/api/v1/rates/<symbol>/query?start_time=...&end_time=...&timeframe=M5` | 查詢已持久化歷史資料的時間範圍（不直連 MT5） |
| GET | `/api/v1/symbols` | 列出所有追蹤商品（含 MT5 描述與位數） |
| GET | `/api/v1/openapi.yaml` | OpenAPI v3 規格文件 |
| Socket.IO | `/socket.io` | 連線後以 `subscribe`/`unsubscribe` 管理即時 tick 推送 |

`trade-data-service` 對外只提供 GET/read-only evidence。`execution-service` 的 execution
contract 在 port 8091；mutation 預設停用，未經明確授權不會送出、取消或平倉請求。

### 只讀交易查詢 API

以下端點需要 `X-API-Key` header，key 由 `READONLY_API_KEY` 環境變數提供。

| 方法 | 端點 | 說明 |
|:----|:-----|:------|
| GET | `/api/v1/account` | 帳戶資訊（balance/equity/margin/leverage） |
| GET | `/api/v1/positions?symbol=XAUUSDm` | 當前持倉，可選 symbol filter |
| GET | `/api/v1/history/deals?days=7&summary=true` | 歷史成交，支援 `days/from/to/summary` |
| GET | `/api/v1/history/orders?days=7` | 歷史委託 |

限制：`days` 預設 7 天，最大 90 天；超過會回 HTTP 400。

### API 存取位址

```
資料 API: http://<YOUR_HOST_IP>:8090
執行 API: http://<YOUR_HOST_IP>:8091
```

> **注意**：請將 `<YOUR_HOST_IP>` 替換為實際主機 IP（可使用 `hostname -I` 或 `ip route get 8.8.8.8 | grep src` 查詢）。

**範例 URL：**

```bash
# 健康檢查
curl http://<YOUR_HOST_IP>:8090/api/v1/health

# 即時報價
curl http://<YOUR_HOST_IP>:8090/api/v1/ticks/XAUUSDm

# K 線歷史（CSV 快取）
curl "http://<YOUR_HOST_IP>:8090/api/v1/rates/XAUUSDm?timeframe=M5&limit=100"

# 查詢已持久化的歷史範圍（回測用）
curl "http://<YOUR_HOST_IP>:8090/api/v1/rates/XAUUSDm/query?timeframe=M5&start_time=2025-01-01&end_time=2025-01-07"

# 商品列表
curl http://<YOUR_HOST_IP>:8090/api/v1/symbols

# OpenAPI 規格文件
curl http://<YOUR_HOST_IP>:8090/api/v1/openapi.yaml

# 帳戶資訊（需 API key）
curl -H "X-API-Key: $READONLY_API_KEY" http://<YOUR_HOST_IP>:8090/api/v1/account

# 近 90 天成交摘要（需 API key）
curl -H "X-API-Key: $READONLY_API_KEY" \
  "http://<YOUR_HOST_IP>:8090/api/v1/history/deals?days=90&summary=true"
```

> **注意**：Symbol 名稱需與 `settings.yaml` 中設定一致（如 `XAUUSDm`、`EURUSDm`、`GBPUSDm`、`BTC`），API 會自動解析為 Broker 實際商品名稱。

---

## 追蹤商品

| Symbol | Tick | M5 | M15 | H1 | 說明 |
|:-------|:----:|:--:|:---:|:--:|:------|
| XAUUSDm | ✅ | ✅ | ✅ | ✅ | 黃金（fuzzy → XAUUSD） |
| EURUSDm | ✅ | ✅ | ✅ | ✅ | 歐元（fuzzy → EURUSD） |
| GBPUSDm | ✅ | ✅ | ✅ | ✅ | 英鎊（fuzzy → GBPUSD） |
| BTC | ✅ | ✅ | ✅ | ✅ | 比特幣指數（Exness 專屬） |

---

## 快速啟動

```bash
cd mt5docker
export READONLY_API_KEY='<your-readonly-api-key>'
docker compose up -d
```

> `READONLY_API_KEY` 不應提交到 Git。建議放在本機 shell 環境或部署平台的 secret/env 管理中。

## 交易分析管道

Phase 1 已新增 PostgreSQL ETL：

```bash
# 安裝 ETL 依賴（container 內）
docker exec trade-data-service pip install -r /app/service/etl/requirements-etl.txt --break-system-packages

# 建立 schema
docker exec -i bcas-postgres psql -U postgres -d trade_analytics < service/etl/schema.sql

# 執行 ETL
docker exec trade-data-service python3 /app/service/etl/trade_etl.py
```

資料表：

| Table | 說明 |
|:------|:-----|
| `trade_account_snapshots` | 帳戶快照 |
| `trade_deals` | 成交明細 |
| `trade_orders` | 歷史委託 |
| `price_ohlc` | OHLC K 線資料（支援 H1/M5） |

## Grafana Dashboard

若 Grafana/PostgreSQL 已啟動，可使用 `trade_analytics` DB 建立報表。

已驗證的 Dashboard 內容：

- Balance / Trading P&L / Win Rate / Profit Factor
- XAUUSDm 價格圖，支援 H1/M5 切換
- 交易進出場 annotations
- Monthly P&L
- Trade History table

> Grafana 原生 Candlestick panel 互動能力有限，適合績效監控；若要做 TradingView/MT5 風格交易復盤，建議另建前端 app。

## 遠端監看 (VNC)

- **網址**: `http://localhost:6081/vnc.html`
- **密碼**: 使用部署環境提供的 `VNC_PWD`，不要寫入 repository
- **注意**: 登入後請確保已勾選 "Allow DLL imports"

## 執行策略驗證

```bash
docker exec trade-data-service wine python /app/download.py
```

---

## 目錄結構

| 路徑 | 說明 |
|:-----|:------|
| `mt5docker/` | 容器設定與啟動腳本 |
| `service/` | 模組化 application（Gateway、Realtime、History、Trade Query） |
| `service/etl/` | 交易分析 ETL 與 PostgreSQL schema |
| `service/infrastructure/` | MT5、IPC、status 與 observability adapters |
| `service/runtime/` | 三 process supervisor 與容器生命週期 |
| `service/entrypoints/` | Gateway、Tick Worker、History Worker composition roots |
| `service/config/` | YAML 設定檔 |
| `service/data/` | 運行時資料輸出（ticks/history） |
| `docs/` | API 規格、架構文件、開發日誌 |
| `tests/` | E2E 測試套件（pytest） |
| `core/` | 底層 MT5 連線管理 (connection_manager.py) |

---

## 關鍵配置 (Broker Info)

- **追蹤商品**: `XAUUSDm`, `EURUSDm`, `GBPUSDm`, `BTC`
- **內部服務埠號**: `8001`（RPyC Bridge，僅 Docker network）
- **API Port**: `8090`（請使用實際主機 IP 訪問）
- **Broker**: Exness（SymbolResolver 自動解析）
- **Readonly API Key**: 由 `READONLY_API_KEY` 環境變數注入，不提交 Git

## v3.1.0 evidence 與限制

- Execution read-only diagnostic：18/18 structural GET checks 通過；未執行任何 order、cancel 或 close mutation。
- Data read-only evidence：7/7 GET checks 通過；這是觀測快照，不代表持續運行或 broker freshness 已認證。
- Offline full service suite：756 passed、1 skipped、7 baseline configuration failures。失敗項目保留為 baseline 訊號，不以文件宣稱為通過。
- `broker_time` 使用 validity-bounded FTMO/OANDA platform schedule：GMT+3 適用於 `[2026-03-29, 2026-11-02)`，GMT+2 適用於 `[2026-11-02, 2027-03-28)`；超出範圍或無法匹配時 fail closed，不從 symbol、週末或 stale quote 推論偏移。
- 歷史完整性與 broker calendar 仍未完成：history blocker `#82`、calendar blockers `#80`/`#81` 保持 open。

### Source、deployment、runtime state 責任

| 責任 | 路徑/介面 | 說明 |
|:-----|:----------|:-----|
| Source | `service/`, `core/`, `apps/` | 應用程式、execution interface、資料與連線邏輯的版本化來源 |
| Deployment | `mt5docker/compose.yaml`, `mt5docker/start_*.sh`, `service/config/` | 三容器拓撲、port 8090/8091、非敏感 selector 與啟動生命週期 |
| Runtime state | `service/data/`, `/run/trade-data`, deployment-managed `runtime/execution/`, persistent MT5 data mount | tick/history 快取、IPC/status、execution authorization/idempotency state 與 terminal state；需由部署保留，不提交 secrets 或 raw account identity |

---

## 版本歷程

| 版本 | 日期 | 亮點 |
|:----|:----:|:------|
| v1.0 | 2026-03-23 | 初始版本：Docker + MT5 + VNC |
| v1.1 | 2026-05-04 | API 閘道層 (Flask REST + WebSocket) |
| v1.2 | 2026-05-16 | E2E 測試框架 (50 tests) |
| **v2.0** | **2026-05-17** | MT5Client 統一連線管理、HistoryService 穩定化 (83 行, -98% cycle time)、4 商品全追蹤 |
| **v2.1** | **2026-06-13** | 只讀交易查詢 API、PostgreSQL ETL、Grafana 交易分析管道 |
| **v3.1.0** | **2026-11-16** | 三容器 execution service、8091 execution contract、GET-only evidence、validity-bounded broker timestamp policy；history/calendar blockers 仍開放 |
| v3.2.0 | 2026-12-05 | History session 與 cache provenance、UTC calendar 驗證、symbol mapping 綁定 MT5 帳號 |
| v4.1.0 | 2026-12-06 | 發佈 Data API v1 OpenAPI contract 4.1.0 |
| **v4.2.0** | **2026-12-24** | MT5 session owner、依 quote session 分類缺口、broker 例外日曆、per-series readiness、90 天保留量、M5 暫時保留到 65000 根、`fetch_page_size` 上限檢查 |
| v4.2.1 | 2026-12-24 | M5 `minimum_bars` 調回 28800 |
| v4.2.2 | 2026-12-25 | `/rates` 重用已讀取、已驗證的發佈：M5 `limit=500` 每個 request 從 91 ms 降到 2.5 ms，Gateway CPU 約從 18% 降到 4% |
| v4.2.3 | 2026-12-25 | History tail cycle 約快 46%：沒有新 bar 時不重寫 CSV、tail 重疊檢查改用 int64、status JSON 一次寫入 |
| v4.2.4 | 2026-12-25 | `/positions` 改由 session owner client 讀取，不再回 503；E2E 歷史資料新鮮度依回報的 session 狀態判斷，`accounts.json` 不再是必要檔案 |
| v4.2.5 | 2026-12-25 | Symbol 解析錯誤經過 session owner 時保留原因：未知 symbol 回 404、ambiguous 回 409；session 切換中的狀態仍回 503 |

---

*README v4.2.5 — Updated 2026-12-25*

## Read-only replay export

Run the exporter from the repository root after selecting the intended account
in the MT5 terminal. It reads through `MT5Client`, requires effective
`connection.mode: terminal`, and never shuts down the terminal:

```sh
python3 -m service.entrypoints.replay_export \
  --profile research-demo \
  --identity-file /secure/operator/mt5-identities.json \
  --symbol XAUUSDm --start 2026-10-01T00:00:00Z \
  --end 2026-10-08T00:00:00Z --timeframe M5 \
  --output-dir /secure/exports/xau-week-1
```

The identity file is operator managed, owned by the invoking user, and must
have mode `0600`. Its format is `{"profiles":{"research-demo":"<expected
observed session fingerprint>"}}`. Keep it outside the repository. The
profile alias is resolved only in memory; the identity and actual observed
fingerprint are not included in the export or console receipt.

`--output-dir` must not exist. Its parent must already be an owner-only
directory owned by the invoking user (for example, create it with `umask 077`
and `mkdir -m 700`). Publication is atomic and refuses to replace an existing
destination. The directory contains `manifest.json`, `deals.csv`, `orders.csv`,
and `bars.csv`. The symbol is the exact native MT5 name. Use a window of at
most seven elapsed days with explicit UTC offsets and up to millisecond
precision, and an explicitly sourced broker time policy. The exporter reads
closed intraday bars directly from the connected terminal. It reports
`partial` (exit 1) for nonempty trade exports until calendar coverage can be
verified. A successful history query with no matching deals reports `empty`
(exit 0), independently of bar coverage. A failed export returns exit 2 and
leaves the destination absent. The manifest records coverage and missing
order counts. Linked orders include placements made before the window.
Keep the files private because they still contain transaction identifiers.
The exporter runs on Linux only (it publishes with `renameat2(RENAME_NOREPLACE)`); it does not run under Wine Python.
