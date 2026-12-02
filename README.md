# InvestLife-data

InvestLife 外部靜態市場資料包產檔管線（PoC，Schema v1）。

本專案透過定時／手動腳本抓取台灣證券交易所（TWSE）、櫃買中心（TPEx）及公開 ETF 成分資料，產生標準化靜態壓縮檔並由 GitHub Releases 發布，讓 App 只下載整包並在手機本地過濾，**任何 HTTP 請求與 repo 內容皆不包含個人持股代號**。

---

## 1. 產出檔案結構（`schemaVersion: 1`）

```text
dist/
├── manifest.json            # 全包索引（generatedAt +08:00、latestEodDate、各檔 sha256 / bytes / coversFrom / coversTo）
├── eod/
│   ├── YYYY.csv.gz          # 已結束年度之歷史收盤價（date,symbol,close），一次性產生後不變動
│   └── YYYY-MM.csv.gz       # 當月每日累積收盤價（含上市、上櫃個股與 ETF、以及報酬指數 IR0001）
├── metadata.json.gz         # 個股產業別與 ETF 分類／槓桿乘數／proxy／前 100 大國內股票型 ETF 及加權指數（IR0001）權重與成分股
└── calendar/
    └── YYYY.json            # 開休市日曆（holidays、holidayDetails、tradingDays）
```

> **GitHub Releases 資產路徑說明**：`gh release upload` 會將上傳路徑扁平化（例如 `eod/2026-12.csv.gz` 在 Release 下載網址為 `.../download/data-latest/2026-12.csv.gz`），`manifest.json` 仍依 Schema v1 保留相對路徑 `eod/2026-12.csv.gz` 與 `calendar/YYYY.json`；App 端同步層（P8-5f-1）可同時支援 `<baseUrl>/<path>`（靜態站台）與 `<baseUrl>/<basename>`（GitHub Releases）。

### 收盤價口徑
- `close` 為**未還原**原始收盤價（由 App 端自行依 `stock_splits` 套用分割）；排除無成交（`--` / 空白）、權證、牛熊證與 ETN。
- 每個交易日均包含 `symbol = IR0001`（發行量加權股價報酬指數）。

---

## 2. 資料源清冊與 PoC 實測結果（2026-12-02 實測）

| 用途 | URL | 關鍵欄位對應 | 官方更新時間（台北時間） | 本機實測 | 預期 GitHub Actions 雲端 IP 風險 |
|---|---|---|---|---|---|
| 上市每日收盤 | `https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL` | `Date`, `Code`, `ClosingPrice` | 交易日約 14:30–15:00 | 成功（200，1,397 筆） | 低（OpenAPI CDN 相對寬鬆，偶發 DNS/連線波動靠重試） |
| 上櫃每日收盤 | `https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes` | `Date`, `SecuritiesCompanyCode`, `Close` | 交易日約 14:40–15:20 | 成功（200，13,704 筆，過濾後約 960 檔） | 中低（檔案 ~5.3 MB；若尚未同步至當日會被日期一致性檢查攔截並留待下一時段重試） |
| 報酬指數 `IR0001`（主／備） | `https://openapi.twse.com.tw/v1/indicesReport/MFI94U` <br> `https://www.twse.com.tw/rwd/zh/TAIEX/MFI94U?date=YYYYMMDD&response=json` | `Date`, `TAIEXTotalReturnIndex` ／ `data[][0..1]` | 交易日約 14:35–15:10 | 成功（200，`96064.46`） | 低（OpenAPI 僅約 57 bytes；RWD 端點對高頻輪詢較敏感） |
| 歷史逐日收盤（上市） | `https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=YYYYMMDD&type=ALLBUT0999&response=json` | Table `"每日收盤行情"` 依欄位名取 `"證券代號"` / `"收盤價"`；Table `"報酬指數"` 取 `"發行量加權股價報酬指數"` | 歷史日 | 成功（2026-11-27～12-01 與日檔完全一致） | **高（僅限本機一次灌入，不放入 Actions）** |
| 歷史逐日收盤（上櫃） | `https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date=YYYY/MM/DD&response=json` | Table 0 `"上櫃股票行情"` 依欄位名取 `"代號"` / `"收盤"` | 歷史日 | 成功（200） | **高（僅限本機一次灌入，不放入 Actions）** |
| 產業代碼／名稱 | `https://mis.twse.com.tw/stock/api/getIndustry.jsp` + 內建對照表 | `tse[]` / `otc[]` → `code`, `name` | 靜態／很少異動 | 成功（200） | 中（MIS 若偶發阻擋時會自動退回內建標準產業代碼表） |
| 上市公司產業別 | `https://openapi.twse.com.tw/v1/opendata/t187ap03_L` | `公司代號`, `公司簡稱`, `產業別` | 每日例行 | 成功（200，1,098 家） | 低 |
| 上櫃公司產業別 | `https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O` | `SecuritiesCompanyCode`, `CompanyAbbreviation`, `SecuritiesIndustryCode` | 每日例行 | 成功（200，900 家） | 低 |
| ETF 基本資料與追蹤指數 | `https://openapi.twse.com.tw/v1/opendata/t187ap47_L` | `基金代號`, `基金簡稱`, `基金類型`, `標的指數/追蹤指數名稱`, `是否包含國外成分股` | 每日例行 | 成功（200，283 檔，含全數 52 檔 L/R） | 低 |
| ETF 規模與排行（客觀選池） | `https://mis.twse.com.tw/stock/data/all_etf.txt`（單位數 `c` × 淨值 `f`）<br>`https://openapi.twse.com.tw/v1/ETFReport/ETFRank` | 依客觀規模排序涵蓋前 100 大國內股票型 ETF（約涵蓋全部國內股票型 ETF） | 盤中／盤後 | 成功（200） | 中（若 `all_etf.txt` 失敗可自動降級用 `ETFRank`） |
| 加權指數 `IR0001` 產業／權重 | 由 `t187ap03_L`（`已發行普通股數或TDR原股發行股數`）× `STOCK_DAY_ALL` 收盤價計算 | 直接算出上市公司市值加權 `sectorWeights` 與前 10 大成分，供加權正2／反1 作為 `proxySymbol` | 每個交易日 0 額外請求 | 成功 | 無 |
| ETF 成分持股明細 | `https://www.moneydj.com/ETF/X/Basic/Basic0007B.xdjhtm?etfid={SYMBOL}.TW` | HTML 表格抽取 `(代碼.TW)`／`(代碼.TWO)` 與百分比權重 | 每日盤後投信公布 | 成功（平日沿用前版快取；每週一及手動觸發全量重抓） | **中高**（第三方網站可能封鎖雲端機房 IP；若個別抓取失敗自動沿用前版快取並記錄 warning） |
| 開休市日曆 | `https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=YYYY0101&response=json` <br> `https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule` | 排除含「開始交易日／最後交易日」列，保留法定假日與「市場無交易」，並合併 `config/manual_holidays.json` | 每年下半年公布次年 | 成功（2026 年 24 休市/243 交易日；2027 年 26 休市/242 交易日） | 低 |

---

## 3. 檔案大小實測與預估

本機實測結果（2026-12-02 執行 `src.build_daily` 與 3 日 `src.backfill_history`）：

| 檔案 | 實測天數／筆數 | 實測大小 | 預估滿期大小 |
|---|---|---|---|
| `eod/YYYY-MM.csv.gz`（單日） | 1 日（2,358 筆） | **11,564 bytes**（~11.3 KB） | 單月約 22 交易日：**~250 KB** |
| `eod/2026-11.csv.gz`（2 日實測） | 2 日（4,696 筆） | **23,035 bytes**（~22.5 KB） | — |
| `eod/YYYY.csv.gz`（預估整年） | 243–245 交易日（~575,000 筆） | — | 全年約 **2.6 – 3.0 MB** |
| `metadata.json.gz` | 2,420 檔（2,019 個股 + 401 ETF，含 18 檔 ETF 完整成分） | **31,436 bytes**（~30.7 KB） | **~32 – 40 KB** |
| `calendar/YYYY.json` | 全年休市日＋交易日陣列 | **6,849 – 6,995 bytes**（~6.8 KB） | **~7 KB／年** |
| `manifest.json` | 索引與 SHA-256 | **1,096 bytes** | **~1.5 KB** |

---

## 4. 使用與維運指南

### 4.1 環境安裝與單元測試

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

### 4.2 本機一次性灌入歷史年度資料（勿在 Actions 執行）

證交所／櫃買中心歷史日檔需逐日查詢，若在 GitHub Actions 連續跑數百日容易被雲端 IP 限流。請在本機執行後，將產出的年度檔手動上傳至各自的 GitHub Release tag（例如 `eod-2024`、`eod-2025`）：

```bash
# 先取得當年日曆跳過已知國定假日，再逐日抓取歷史收盤價
python -m src.build_daily --out-dir dist --calendar-years 2024 2025 2026
python -m src.backfill_history --from 2025-01-02 --to 2025-12-31 --out-dir dist --interval 3.2

# 建立年度 release 並上傳（需先在本機登入 gh cli）
gh release create eod-2025 --title "EOD Archive 2025" --notes "Historical daily closes for 2025"
gh release upload eod-2025 dist/eod/2025.csv.gz --clobber
```

`backfill_history.py` 支援 `--resume`（預設開啟），會略過輸出目錄中已存在該日期的交易日，中斷後重跑即可續抓。

### 4.3 本機手動執行每日產檔與驗證

```bash
python -m src.build_daily --out-dir dist
python -m src.validate --dist-dir dist
```

### 4.4 颱風假／臨時休市補登

編輯 [`config/manual_holidays.json`](config/manual_holidays.json)，在對應年份下加入停市日期（若當日 TWSE 尚未公布或無交易即可強制標記為休市）：

```json
{
  "overrides": {
    "2026": [
      { "date": "2026-07-24", "name": "颱風假臨時休市" }
    ]
  }
}
```

### 4.5 GitHub Actions 排程與失敗／限流判斷

- **排程**（[`.github/workflows/eod.yml`](.github/workflows/eod.yml)）：週一至週五台北時間 `14:40`、`15:20`、`16:30`、`19:00` 各觸發一次（UTC `06:40`、`07:20`、`08:30`、`11:00`）。當日已產出同日期 `latestEodDate` 時，後續時段帶 `--skip-if-unchanged` 自動略過。
- **手動觸發**：可在 GitHub Actions 分頁執行 `Daily Market Data Bundle` → `Run workflow`（勾選 `force: true` 可強制重產並覆蓋當日資料）。
- **Keepalive 機制**（[`.github/workflows/keepalive.yml`](.github/workflows/keepalive.yml)）：GitHub 公開 repo 若連續 **60 天** 無任何 commit／活動會自動停用定時排程。`keepalive.yml` 會在每月 1 號透過 `PUT /repos/{owner}/{repo}/actions/workflows/eod.yml/enable` 重新啟用排程，避免因無檔案更新導致停擺。
- **限流與封鎖處理**（[`src/http_client.py`](src/http_client.py)）：
  - 所有請求強制間隔 **≥ 3.0 秒**（含隨機抖動）。
  - 遇到 `HTTP 403`、`HTTP 429`、`HTTP 5xx`、連線逾時或預期 JSON 卻回傳 `<html...` 阻擋頁時，採指數退避（`4s → 8s → 16s → 32s`，最多重試 4 次）。
  - 若重試仍失敗，或 `src/validate.py` 任一驗證規則未過（日期未遞增、重複鍵、單日 < 1,500 列、個股數減少 > 5%、`sectorWeights` 加總不在 `0.95–1.05`、缺 `IR0001`、SHA-256 不符），**直接以非 0 結束碼中止，絕不覆蓋 `data-latest` 已發布檔案**。

---

## 5. 上線前檢查清單（進入 InvestLife App `P8-5f-1` 前）

1. 在 GitHub 建立公開 repo（例如 `InvestLife-data`）並推送本分支，**不要啟用前先確認無任何個人持股相關內容**。
2. 於 GitHub Actions 啟用 workflow，連續觀察 **3–5 個交易日**，記錄每個時段（14:40／15:20／16:30／19:00）執行紀錄：
   - 哪個時段開始兩大交易所收盤價與 `IR0001` 一致更新。
   - MoneyDJ ETF 成分抓取在 GitHub Actions IP 下是否穩定成功或被阻擋。
   - 若需要讓 App 以 `<baseUrl>/<path>` 直接對映 `manifest.json` 的目錄結構，也可視情況增加部署至 GitHub Pages 或在 `P8-5f-1` 依檔名下載。
3. 確認連續 3–5 個交易日產檔穩定後，再進入 InvestLife App 的 **P8-5f-1** 開發。
