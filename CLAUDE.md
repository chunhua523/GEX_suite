# CLAUDE.md

Project-level guidance for Claude when working in this repo. Read this file before editing any of the modules listed below — it captures invariants and conventions that aren't obvious from the code alone.

## Quick architecture map

- `gex_suite/app/` — PySide6 main window, sidebar, theme.
- `gex_suite/shared/` — DB layer (`db.py`), config (`config.py`), paths.
- `gex_suite/modules/scraper/` — Lieta Research / CME Playwright scraper. **Backend (`runner.py`) is high-risk; do not refactor casually.** GUI shell is fair game.
- `gex_suite/modules/chart/` — TV Code parser, importers (TXT/Excel/Google), Plotly chart, OHLC fetcher.
- `gex_suite/modules/tradingview/` — Playwright CDP automation against a user-launched browser.
  - `automator.py` — DOM-level Playwright operations (~5000 lines, treat as black box unless surgically needed).
  - `engine.py` — pure logic (BatchOptions, WorkItem, week math).
  - `widget.py` — UI + scan/preview/cleanup orchestration.

## TradingView module — futures / equity / index 三模式

Most non-trivial work in this repo recently has been in `widget.py`. The mental model:

### Alias map structure ([`FUTURES_ALIAS_MAP` in symbol_resolve.py](gex_suite/modules/tradingview/symbol_resolve.py))

Symbol → DB ticker 解析正本在 `symbol_resolve.py`（純函式、不依賴 Qt）；`widget.py` 的 `TradingViewPage._resolve_target_ticker_for_subchart` / `_futures_alias_lookup` / `_extract_ticker_from_symbol` / `_symbol_matches_ticker` / `_is_formula_symbol` 都只是轉呼叫，`tools/gex_chain/run.py` 挑補貼版面用 `symbol_resolve.candidate_db_tickers`。`widget._FUTURES_ALIAS_MAP` 仍可 import（同一個 dict）。

```python
"ES1!": {"futures": "ES1!", "equity": "SPY", "index": "SPX"}
```

Each TradingView continuous-futures symbol (tail after `:` in subchart symbol) maps to **three possible DB tickers**:

- `futures` — the futures' own TV Code data (CME-imported into DB with `1!` suffix).
- `equity` — the related ETF or equity.
- `index` — the underlying index.

A `None` entry means "no DB ticker exists for this mode" → strict skip. **Adding new entries does not require those tickers to be in DB**; the `db.fetch_tv_codes_for_week()` empty-return path will handle missing tickers and log `【略過｜資料庫】`. So fill the alias map forward-looking when adding new futures roots.

**Implicit futures alias（2026-10-19，YM1! 案例）**: a tail that matches the TradingView continuous-futures pattern `<ROOT><n>!` (`CONTINUOUS_FUTURES_RE`, e.g. `YM1!`, `6E1!`) but is **not** in the map resolves as `{"futures": tail, "equity": None, "index": None}` — the importer stores CME roots as `<ROOT>1!` (`importers._suffix_futures_ticker`), so futures mode needs no table entry (info line `【alias｜隱含】`). equity/index cannot be derived from the symbol (YM1! → DIA) → `【略過｜alias 缺項】` whose reason says 補表. **Never strip `1!` and look up the bare root**: bare names in DB are absent (ES/YM), pre-2026-05-11 legacy rows (cleaned 2026-10-19), or a different product (`ZS` = Zscaler vs `ZS1!` = soybeans). `alias_lookup()` returns `(entry, "explicit"|"implicit"|None)`; explicit always wins (MNQ1!→NQ1!, K2I1!→KOSPI200). scope=ticker accepts `YM1!`/`YM1`/`YM` for a futures DB ticker.

Default mode is `equity` (configurable via `_FUTURES_DEFAULT_MODE`).

### Layout-name markers ([`_LAYOUT_MODE_MARKERS`](gex_suite/modules/tradingview/widget.py))

Case-insensitive substring match. Multiple aliases per mode supported (e.g. `[etf]` and `[equity]` both → `equity`).

Per-subchart resolution rule (in `_resolve_layout_mode_for_subchart`):

| markers in name | behavior |
|---|---|
| 0 | every subchart uses default mode |
| 1, or 2+ all the same | layout-level — that mode for every subchart (including subcharts past the marker count) |
| 2+ not all the same | positional — i-th marker → i-th subchart; subcharts past marker count fall back to default (kept on purpose: Dn5Z0RCM `ES1! [future]+ NQ1![equity] + VIX` is really `#0 ES1! #1 VIX #2 NQ1!`, and #2 relies on the equity fallback for QQQ + TO FUTURE — failing it would break that layout), but the layout now logs `【警告｜模式數不符】` |

This rule is intentional: single-marker = "whole layout in this mode" matches user mental model, while multi-marker enables `ES1! [equity] + ES1! [index] + ES1! [future]` style fan-out.

**Marker count ≠ subchart count (2026-12-01, FDBJmrgA)**: Jeff added a 5th pane (ZQ1! at #0, ZN1! moved to #4) but the name kept 4 `[future]` → #4 fell back to equity → `ZN1!`→`IEF` → `【略過｜資料庫】` every night for 3 weeks, no failure, no Discord alert. Now uniform markers extend to every pane, and each layout prints `_layout_marker_count_note` right after `【子圖清單】` when counts differ (`【注意｜模式數不符】` uniform／too many, `【警告｜模式數不符】` positional too few → lists the panes falling back to default). Escalating the positional case to a failure was considered and **not** done (would break Dn5Z0RCM nightly); ask Jeff before changing that. Cases in `tests/test_tradingview_layout_markers.py`.

### Resolver invariant ([`_resolve_target_ticker_for_subchart`](gex_suite/modules/tradingview/widget.py))

Returns `(target_ticker, is_futures_alias)`. Strict mode: when the symbol matches an alias entry (`_futures_alias_lookup` returns non-None) but the requested mode has no mapping, returns `(None, False)`. **Does not** silently fall through to `_extract_ticker_from_symbol`, because the user has been clear about wanting silent skips to surface as log entries.

The caller distinguishes "alias known, mode unmapped" (strict skip log `【略過｜alias 缺項】`) from "symbol unknown" (`【略過｜未匹配】`) by re-checking `symbol_resolve.alias_lookup` (which also says explicit vs implicit) after the resolver returns None.

### `is_futures_alias` flag → indicator anchor shift

When `is_futures_alias=True` is returned (any of the three modes that hit the alias map), `WorkItem.is_futures` is set to `True` and the indicator's **Start date (Monday)** shifts to Sunday with time `_FUTURES_START_TIME` (= `"18:00"`). This is **purely about the chart's X-axis** (which is futures bars regardless of which DATA we feed it), not about the data source.

DB lookup still uses `item.monday` (the trading week's Monday). Only the TV-side write-and-verify uses the shifted `indicator_date`.

**Start (date, time) resolution is centralized in `_resolve_indicator_start`** (widget.py) — both computation sites (`_apply_work_item_with_automator` and the cache/verify path in `_phase_b_scan_flow`) go through it; don't reintroduce inline date math. Priority: (1) `start_time_tz_rules` in `auto_paste_config.json` (`shared/config.get_tradingview_tz_start`) — start defined in the instrument's **local timezone** and converted to America/New_York, e.g. NK2251! = Sunday 17:00 Asia/Seoul, KOSPI200 = Monday 09:00 Asia/Seoul, TXO = Monday 09:00 Asia/Taipei, CBOT 穀物 ZW1!/ZC1!/ZS1! = Sunday 20:00 America/New_York (dates can roll back to Sunday; DST-aware); (2) futures alias → Sunday 18:00; (3) `start_time_rules` per-ticker HH:MM on Monday.

### Per-layout dedup uses `(symbol, mode)` tuple

`matched_keys_in_layout` stores `(chosen.upper(), layout_mode)`. This allows the same symbol to be processed multiple times in a single layout under different modes (e.g. `ES1! [equity] + ES1! [index]` runs both). Don't revert this to a plain symbol set.

**Duplicate read ≠ duplicate pane (2026-10-19, FDBJmrgA #2 read as #0's ZN1!)**: `activate_subchart` used to dispatch a synthetic MouseEvent with no coordinates (clientX/Y = 0,0), so when TradingView resolves the active chart by position the click lands on the top-left pane #0 — root cause of 06-23 "every pane read AAPL", 08-12 SOX/SOXX swap and 10-19. Now: `activate_subchart` does a **real `page.mouse.click`** at 45%/62% of the pane rect (synthetic + locator click are fallbacks); `automator.reactivate_and_read(idx, baseline=…, attempts=…)` is the single re-activate-and-re-read entry used by enumeration (`SubChartInfo.suspect_duplicate`) and the paste loop; a `(symbol, mode)` already read in this layout triggers up to 3 re-reads, then the **layout cache (`layout_list.json`, loaded once per run via `_load_cached_subcharts`) arbitrates**: cache says same → `【略過｜重複】`, cache differs/absent → `【失敗｜子圖讀取】` + `cache_entry["suspect"]=True` (layout not written back). `_read_subchart_symbol_with_retry` no longer returns the enumeration value when the header is *stable* on another symbol (that pasted onto the wrong active pane); it re-activates once and then trusts the header (`【子圖｜與列舉不符】`).

There is no cross-layout dedup. A previous version had `seen_runtime_keys` that prevented the same `(ticker, monday, symbol)` from being processed in a second layout. **This was a bug** and has been removed — each layout's subcharts must be processed independently because TV-side state (the indicator on that particular chart) is per-layout.

### CME importer suffix logic ([importers.py](gex_suite/modules/chart/importers.py))

`import_txt_files()` detects CME source by checking if any **path component** is exactly `CME` (case-insensitive). Matches the scraper's output convention `download_folder/CME/TV Code/TV_Codes_*.txt`. CME-detected files run through `_make_cme_aware_insert()` which wraps the inserter to suffix `<root>` → `<root>1!` (idempotent).

`force_source="cme"` parameter overrides path detection. Excel/Google importers don't have this yet — add similar wrapping if the user starts using those for CME.

The parser (`gex_parser.parse_gex_code`) extracts ticker from the TV Code body via `[A-Za-z][A-Za-z0-9\.]*:` regex (開頭須字母、其後可含數字), so it produces `ES` from `ES:...` and `KOSPI200` from `KOSPI200:...`. The suffix transformation happens after parsing.

**Per-ticker no-suffix exception**: tickers in `_CME_NO_SUFFIX_TICKERS` (importers.py, e.g. `KOSPI200`, `TXO`) are non-futures products scraped from the CME platform (index spot, options roots) — they are exempt from the `1!` suffix even when the file path is CME-detected. Add new such products to that set.

## TO FUTURE 自動填入 (TradingView)

When `(futures_root, layout_mode)` hits [`quote_source.RULES`](gex_suite/modules/tradingview/quote_source.py), the indicator-properties-dialog is **not** closed immediately after `fill_weekly_levels` — `_maybe_fill_to_future` (in [widget.py](gex_suite/modules/tradingview/widget.py)) runs first to write today's column of the TO FUTURE section. Both writes are persisted in the same save click.

Strict trigger guards (all must hold; failing any short-circuits silently except for weekend which logs once):

1. Subchart symbol's tail (e.g. `NQ1!` from `CME_MINI:NQ1!`) + resolved `layout_mode` are in `RULES`.
2. `row_monday == 本機今日所在週一` — only the current week's indicator row is touched.
3. Today is Mon~Fri (Sat/Sun → `【略過｜週末】` log, no DOM read).
4. Both `Daily <kind>` and `<today_weekday> <kind>` are still at TV defaults (Ratio=1 / Offset=0). Any non-default → `【略過｜TO FUTURE 已有值】`.

Rules table maps each `(futures_root, mode)` to a `FuturesRule` (yfinance + TV symbol pairs) and a target field kind:

| key | field kind | yfinance |
|---|---|---|
| `("ES1!", "index")`  | Offset | `ES=F − ^GSPC` |
| `("NQ1!", "equity")` | Ratio  | `NQ=F / QQQ`   |
| `("RTY1!", "equity")`| Ratio  | `RTY=F / IWM`  |

**Adding a rule**: extend `quote_source.RULES`; no widget/automator changes needed. The DOM helpers (`automator.read_to_future_value` / `fill_to_future_value`) accept any `(day, kind)` in `{Daily, Monday..Friday} × {Ratio, Offset}`.

**Quote source**: `auto_paste_config.json` → `futures_quote_source`.

- `"yfinance"` (default): uses `Ticker.history(1d, 1m)` for both legs so we get a timestamp alongside the price. **Cash legs (`^GSPC` / `QQQ` / `IWM`) only update during US RTH (09:30–16:00 ET = 21:30–04:00 TPE during DST)** — the freshness guard in `_yf_compute` rejects the result if the cash bar is more than 15 minutes old, surfacing `【略過｜TO FUTURE 報價失敗】... 報價凍結 …min`. Run during RTH or switch source.
- `"tv_legend"`: opens a hidden new tab via the same CDP context with the formula symbol (e.g. `CME_MINI:ES1!-FOREXCOM:SPX500`), polls for the main-series legend's last value via `page.evaluate`, then closes the tab. Works 24/5 because `FOREXCOM:SPX500` / `BATS:QQQ` / `AMEX:IWM` are all TV-live; pre-market / post-market values will then match what you'd manually read off TV. Trade-off: ~1–2s per rule and a brief tab flash (user-visible in the browser).

`fetch_value` returns a `QuoteResult(value, reason)` — `value is None` always carries a non-empty `reason` so the log line says exactly *why* (stale cash, no legend value, formula parse error, …). Both source paths funnel through the same widget log catalog.

**Why "current week only"**: the same indicator script is instantiated once per week (each weekly row is its own indicator). Ratio/Offset is a chart-display alignment value computed from *current* spot prices, so back-filling past weeks would be meaningless.

## Skip-reason log catalog (TradingView scan flow)

Every silent `continue` in `_phase_b_scan_flow` should produce a log line. Current categories:

| log tag | trigger |
|---|---|
| `【略過版面】無法載入` | `automator.load_layout()` returned False (non-first layout) |
| `【警告】版面…無法取得子圖清單` | `_enumerate_subcharts_with_retry` returned empty |
| `【略過｜公式圖】` | Subchart symbol is a TV formula (e.g. `ES1!-SPX500`) — multi-ticker arithmetic combo, not a single instrument |
| `【alias｜隱含】` | info, not a skip — `1!` symbol not in `FUTURES_ALIAS_MAP`, futures mode uses its own tail as DB ticker |
| `【略過｜alias 缺項】` | Symbol is in `FUTURES_ALIAS_MAP` (or an implicit `1!` futures symbol) but the resolved mode has no mapping; implicit → reason says 補表 |
| `【略過｜未匹配】` | Symbol can't be parsed to a ticker (or scope=ticker mismatch and not an alias) |
| `【略過｜重複】` | `(chosen, layout_mode)` already processed in this layout **and the layout cache says this pane really is the same symbol** (GLD×2) |
| `【失敗｜子圖讀取】` | (error, counts as failed → `last_scan_failed` → chain auto-retry) pane read a symbol already processed in this layout, 3 real-click re-reads didn't change it, and the cache says the pane should differ (or no cache); the layout's subchart list is **not** written to the cache |
| `【子圖清單】` | (info) per-layout enumeration result `#0 ZN1! #1 ZT1! …` + `與快取一致／不一致（#2 快取=ZF1!）／無快取可比對`; tells enumeration-time vs paste-time misreads apart |
| `【注意｜模式數不符】`／`【警告｜模式數不符】` | (info／warn, once per layout after `【子圖清單】`) layout-name marker count (≥2) ≠ subchart count; 注意 = all markers same (applied to every pane) or more markers than panes, 警告 = positional markers too few (lists the panes that fall back to default mode) |
| `【子圖｜重讀】` | (info) duplicate read corrected by a real-click re-activation |
| `【子圖｜與列舉不符】` | (info) header stayed on a different symbol than the enumeration said; the header (= active chart) wins instead of silently trusting the enumeration |
| `【略過｜資料庫】` | `db.fetch_tv_codes_for_week()` returned all-None (DB missing ticker or week) |
| `【略過｜快取】` | Cache scan shows the week's fillable cells already have values |
| `【預覽｜快取】` | Cache scan shows partial fill needed (dry-run only) |
| `【預覽】` | Dry-run write would happen |
| `【修正｜週期不符】` | 「寫入前整理」勾選（`organize_indicators`）時，sweep 掃到的既有週指標起始日 ≠ `_resolve_indicator_start` → 對話框內原地 `set_weekly_start_date`＋讀回驗證，再照常補缺的天（**不刪重建**：保留已填值與 TO FUTURE Ratio/Offset）。GUI 與 CLI 同一條 `_phase_b_scan_flow` |
| `【預覽｜週期不符】` | Dry-run＋整理勾選：上一項執行時會發生 |
| `【失敗｜週期不符】` | 沒勾整理，或自動修正讀回不符。單筆路徑 `_apply_work_item_with_automator` 一律不自動修正——那裡日期相等才回 existing，不符＝開錯別週的指標，改了會弄壞別週 |
| `【失敗｜指標清單溢出】` | 新增指標前，鎖定子圖的圖例出現 TV「+N」（`legend-collapsed-sources-counter` 可見）：被收進去的 row 是 display:none、所有 collector 都看不到，「目標週不存在」不可信、新 row 也會被藏 → 中止不新增、不重試。修法＝手動刪多餘指標／移走副圖後重跑 |
| `【略過｜指標配額】` | TradingView indicator quota exceeded |
| `【更新 TO FUTURE】` | TO FUTURE Ratio/Offset written successfully for today |
| `【預覽｜TO FUTURE】` | Dry-run: TO FUTURE write would happen |
| `【中止｜未登入】` | `automator.connect()` 後 TradingView 登入檢查失敗（profile 無 `sessionid` cookie）— 中止前自動在「正確的」CDP instance 開一個 TradingView 分頁標示要登入的視窗（多開瀏覽器時使用者常登到錯的 instance），fail fast，整個 flow 中止 |
| `【登入｜cookie 備份】` | 登入有效時把 TV auth cookie 寫入本機 `data/tradingview/session_cookies.json`（gitignored） |
| `【登入｜cookie 還原】` | profile 缺 `sessionid` 時注入備份並用 chart 頁軟驗證；伺服器已撤銷的 session 會驗證失敗仍需手動重登 |
| `【遮罩｜促銷彈窗】` | (warn) TV 節慶促銷彈窗（Black Friday／Cyber Monday，`[data-qa-id='ui-lib-PopupDialog']` 內含 `a[aria-label='Explore offers']`／`a[href^='/black-friday']`／`a[href^='/cyber-monday']`）已按**該彈窗自己的** Close 關掉。`automator.dismiss_promo_popup` 是唯一實作，呼叫點：`clear_blocking_overlay` 開頭（開場 preflight＋每版面）、`list_layouts` 開清單前（hydrate 後才跳）、`_enumerate_subcharts_with_retry` 每次嘗試前。**只准結構認、不准文字認**（header 優惠按鈕「Black Friday／Up to 80% OFF」每頁都在）；絕不點 Explore offers（會導走）；不 reload（伺服器 flag，reload 只會再跳）。2026-11-27 沒擋＝整輪 30s timeout 全滅 |
| `【遮罩｜連線】` | (warn) 每版面讀子圖前偵測到 connection/plan-limit 遮罩並關閉（開場那次仍是 `【Preflight】`） |
| `【遮罩｜未清除】` | (warn) 上兩項關不掉（促銷彈窗 DOM 存 `debug/promo_popup_stuck`）；照常往下跑，點擊可能被擋 |
| `【CDP 自癒】` | connect 前偵測到殭屍 CDP 瀏覽器（0 個 page target、profile 已卸載）→ `PUT /json/new` 開頁復原＋等 5s hydration |
| `【CDP｜renderer 崩潰】` | Chrome Aw Snap（錯誤碼 5／renderer kill）：自動 `goto` 同一 chart URL 重試一次；仍失敗則略過該版面（排本輪尾端重試一次），連續 3 個救不回改走 respawn／中止 |
| `【CDP｜watchdog】` | 無人值守（CLI）半死瀏覽器防線：流程超過 `watchdog_stall_seconds`（預設 300s）無心跳 → 砍瀏覽器行程解除阻塞；crash guard 接手砍掉重啟＋重連續跑（單輪最多 respawn 3 次）。GUI 不啟動 |
| `【略過｜週末】` | Today is Sat/Sun — TO FUTURE auto-fill skipped |
| `【略過｜TO FUTURE 已有值】` | Daily or today's Ratio/Offset already non-default |
| `【略過｜TO FUTURE 報價失敗】` | yfinance returned None for futures or compare leg |
| `【略過｜TO FUTURE 等於 default】` | Computed value ≈ default (Ratio≈1 / Offset≈0) — no-op write avoided |

If you add a new silent skip, add a corresponding log line — historical pattern is "every skip explains itself".

## 版面分組（layout groups）— TradingView 頁第三分頁

Files: `layout_groups.py`（model/persistence，無 Qt）、`app_launcher.py`（桌面 app
CDP 驅動，無 Qt）、`groups_tab.py`（UI）、`qt_async.py`/`browser_paths.py`（自
widget.py 搬出的共用件）。一組＝一視窗、組內版面＝分頁；App 與瀏覽器兩種開啟模式。

**資料拆兩檔（2026-08-10 起；為雲端同步把衝突面降到最小）**：

- **群組檔** `layout_groups.json`（位置可自訂）：`settings` ＋ `groups`，群組
  只存版面 id（`layout_ids`）。**只有使用者在分組頁的編輯會寫入**（`save_groups`）
  ——掃描／貼上／每日排程永遠不碰，機器寫入不會和手動編輯在同步時互蓋。
- **清單檔** `layout_list.json`（位置可獨立自訂；預設＝群組檔同目錄）：掃描快取
  `scanned_layouts`（名稱、URL、子圖標題）。**只有掃描／貼上流程寫入**
  （`save_list`／`apply_scan_results_to_disk`）；同步衝突無所謂，下次掃描自癒。
  典型配置：群組檔放同步資料夾跨機共用、清單檔各機自掃（留本機）。
- 顯示時群組 id 由 `state.resolve()` 從清單解析；解析不到＝**已過期**（版面已
  刪或未掃描）→ UI 灰字標〔已過期〕、開啟群組時略過並 log，**由使用者手動移除
  ——程式不再自動 prune 群組**。手動新增 URL 會同時 upsert 一筆 `source="manual"`
  清單項目（full 掃描永遠保留 manual 項目）。
- 舊版單檔格式（groups 內嵌 layouts＋scanned_layouts 同檔）在 `load_layout_groups`
  偵測到時自動一次性遷移拆檔；過渡期兩檔並存以清單檔內容優先。

**清單檔更新來源（兩處）**：

- 分組頁「掃描版面」：`groups_tab._scan_layouts_coro` 逐版面 `load_layout` →
  `enumerate_subcharts` 讀每張子圖 header symbol 當標題（`subchart_title` 取冒號
  尾碼、公式圖原樣）。9222 沒開會自動 `launch_cdp_browser`；可中途停止。
- 批次貼上（GUI）＋每日排程（`cli.py` 重用同一個 `_phase_b_scan_flow`）：流程
  收尾呼叫 `widget._flush_layout_groups_cache`，把掃圖時看到的版面（含子圖標題）
  同步進清單檔。
- 同步語意在 `layout_groups.apply_scan_results`：`full=True`（scope=all 且完整
  跑完）整批替換清單（manual 項目保留）；`full=False`（scope=urls/active/中止/
  降級）只 upsert 不刪。子圖迴圈沒跑完的版面 `complete=False` → 不覆蓋舊子圖
  清單。回傳 `{"cache", "expired"}`，expired＝群組內解析不到的 id 數（只提示，
  不動群組）。
- UI 顯示與 picker filter 都用 `GroupLayout.display_label()`／`matches_filter()`
  （名稱＋子圖標題，不顯示 chart id；filter 可用子圖標題篩）。`groups_tab`
  的 `showEvent` 會 reload，撿起外部行程（每日 CLI、批次貼上）寫的最新清單。

**資料檔位置可自訂**（分組頁底部「群組檔：…／清單檔：…」兩列，各自
「變更… / 還原預設」）：

- 群組檔路徑由 `layout_groups.layout_groups_path()` 解析：行程覆寫
  （`set_path_override`，只給測試）> `suite_config.json` 的 `layout_groups_path`
  鍵（`get/set_configured_path`）> 內建 `TRADINGVIEW_LAYOUT_GROUPS_PATH`。
  清單檔路徑 `layout_list_path()` 同樣三層：`set_list_path_override` >
  `layout_list_path` 鍵（`get/set_configured_list_path`）> 群組檔同目錄的
  `layout_list.json`。所有讀寫全走解析器，所以 GUI 與每日排程 CLI 讀寫同一組
  檔（把兩機的 GUI 都指到同一個雲端/同步資料夾即可跨機共用群組）。
- 變更＝選一個既有的 json 檔（`QFileDialog.getOpenFileName`，兩檔皆同），只改
  指向、不搬移現有檔；典型用法是指到雲端/同步資料夾裡那份檔案。
- `suite_config.json` 是 per-machine（gitignored），自訂路徑不會自動同步到另一台，
  需在該機 GUI 各自設定一次（或指向同一個已同步的資料夾）。**注意**：指向的
  資料夾必須是「雙向同步」空間（Google Drive 我的雲端硬碟串流資料夾、iCloud
  Drive）；Google Drive「電腦備份」是單機各自鏡像、機器之間不互通，放那裡
  群組永遠不會跨機同步。

**TradingView 桌面 app 自動化 — 實測結論（3.3.0，勿走回頭路）**：

- app 接受 `--remote-debugging-port` → 全功能 CDP。開新視窗＝對任一 page target
  `Input.dispatchKeyEvent` Cmd+N（modifiers=4）；開分頁＝在圖表 tab 裡
  `Runtime.evaluate("window.open(url)")`（app 攔截成原生分頁）；新視窗的預設
  new-tab 分頁用 `location.href` 就地導航（不留空分頁）。
- **file:// → https 導航會換 CDP targetId** — 導航後要用 URL 片段或
  「新出現的 chart target」重新尋標（`app_launcher.open_group_in_app`）。
- 死路：`open -a TradingView <url>` 只 activate（macOS open-url handler 只餵
  AuthenticationHandler）；`tradingview://` scheme 同樣只做登入 redirect；
  AX/System Events 點原生選單（New window、Open link from clipboard）點得到
  但 Electron handler 不會觸發。
- app 未帶 debug port 時 `ensure_app_cdp` 會自動 quit（Apple Event）＋
  `open -a … --args --remote-debugging-port=9333` 重啟；視窗分頁由 app 自行還原。

**瀏覽器模式**：同 `--user-data-dir`（`browser_paths.cdp_profile_dir(kind)`，
與 CLI 共用的持久 profile）argv forwarding —— `Popen([bin, --user-data-dir=…, --new-window, url1, url2…])` 由
既有 instance 開一個新視窗、URL 依序成分頁；冷啟補 9222 debug 旗標＋
`--no-first-run`。不可用 Playwright `ctx.new_page()`（tab 會落在既有視窗）。
**9222 已被別的 instance 佔住時，`launch_cdp_browser` 不會冷啟第二個**（第二
個綁不到 127.0.0.1 只會默默綁 `[::1]` 成假 9222，paste 連不到），改用
`PUT /json/new` 在既有 instance 開分頁 — 此時「一組一視窗」語意降級為
「分頁落在該 instance 最後使用的視窗」。

CLI 探測（不開 GUI）：`python -m gex_suite.modules.tradingview.app_launcher <url>…`。

## GUI／CLI 同步原則（Jeff 2026-10-06 明確要求）

**任何修正都要讓 GUI 與 CLI（每日排程）兩邊同步，並最大化共用函式**——同一個
行為只准有一份實作，兩邊呼叫它；不准只改一邊、不准各做各的。新增功能先找既有
共用點（下表），沒有就先建一個再讓兩邊呼叫。

| 行為 | 唯一實作 | 誰呼叫 |
|---|---|---|
| 9222 Chrome 冷啟（持久 profile、50% 縮放、滿螢幕、`--no-first-run`、`start_new_session`） | `browser_paths.launch_cdp_browser` | GUI「啟動 9222」、版面分組一組一視窗、`ensure_cdp_browser`、preflight 登入視窗 |
| 確認 9222 可用：沒開就開、半死就砍掉重開 | `browser_paths.ensure_cdp_browser` | **`PlaywrightCDPAutomator.connect()`**（GUI 批次／預覽／整理／開網址／版面分組掃描、CLI 流程全經過）＋CLI 開場預檢 |
| 半死判斷／砍瀏覽器／重啟 | `browser_paths.cdp_ws_responsive`／`kill_cdp_browser`／`respawn_cdp_browser` | ensure、CLI watchdog hook、CLI 整輪重試 |
| profile 路徑、瀏覽器名正規化、CDP probe／開分頁／殭屍自癒 | `browser_paths.*` | 全部；`tools/gex_chain/preflight.py` 用**檔案路徑載入** browser_paths（不經 package `__init__`，那會載入 Qt）→ browser_paths 匯入期只准用標準函式庫 |
| 子圖 symbol → DB ticker（明確 alias 表、「1!」隱含 alias、ticker 抽取、公式圖判斷、scope=ticker 比對） | `symbol_resolve.*`（`resolve_target_ticker`／`alias_lookup`／`candidate_db_tickers`） | GUI／CLI 批次掃描（`TradingViewPage` 轉呼叫）、`tools/gex_chain/run.py` 挑補貼版面 |
| 子圖 activation（真實座標點擊）＋重新 activate 重讀 | `automator.activate_subchart`／`reactivate_and_read` | 列舉 `_enumerate_subcharts_once`、widget 三個貼圖前讀取、重複重讀、整理流程 |
| 設定 → BatchOptions | `engine.batch_options_from_config` | GUI `_build_batch_options`（GUI 欄位疊在設定檔上）、CLI `_build_options`（設定檔＋命令列） |
| GUI 欄位 ↔ 設定檔 key | `widget._ui_tv_settings` | GUI 存設定、GUI 組參數 |
| 讀／寫 auto_paste_config.json | `shared.config.load_tradingview_config`／`save_tradingview_config`（**合併到原檔**，不再從預設重建——舊版會洗掉 GUI 上沒有的 key） | GUI、CLI、automator |
| 圖表網址正規化 | `layout_groups.normalize_chart_url` | 版面分組、CLI `--layout-url` |
| 批次／預覽流程 | `widget._phase_b_scan_flow` | GUI、CLI（offscreen 建 widget 重用） |
| 螢幕常亮 pulse | `browser_paths.start_display_keepawake` | 目前只有 CLI（見下） |

**刻意只在 CLI 的**（無人值守才需要；要改成兩邊都開先問 Jeff）：watchdog 半死
防線＋crash 整輪重試一次（GUI 有人看著、可按 Stop）、螢幕常亮 pulse、收尾關
瀏覽器（GUI 跑完可能還要看圖）、寫 `last_scan_failed.json`（retry-failed 清單只
認排程結果，手動 GUI 跑不覆蓋）。新增這類差異要在程式註解＋本表寫明原因。

驗收：改到瀏覽器設定時，兩條路各開一次 Chrome 比對 user-data-dir／視窗／
`devicePixelRatio`／TV `sessionid`（做法見 `agent-memory/feedback_gui_cli_sync.md`）。

## Stop button (Preview / Scan / Cleanup)

`_cancel_batch_scan` flag is read at multiple checkpoint sites in `_phase_b_scan_flow`. To wire Stop to a new flow:

1. In the entry handler (`_on_phase_b_*`): set `self._cancel_batch_scan = False` and `self.b_stop.setEnabled(True)`.
2. In the finished handler: set `self.b_stop.setEnabled(False)` and reset `self._cancel_batch_scan = False`.
3. The flow itself must already poll `self._batch_should_stop()` at iteration boundaries.

`_phase_b_scan_flow` already has the right checkpoints. Preview reuses scan via `_phase_b_preview_flow(opts)` which forwards `dry_run=True` — so wiring Stop in preview = wiring start/finish handlers, the inner flow checks already exist.

## Naming + style conventions

- **Mode names**: `"futures"` / `"equity"` / `"index"` — these strings appear as dict keys and in log output. Don't rename without updating both the alias map and `_LAYOUT_MODE_MARKERS`.
- **Marker strings**: English-only, square-bracketed (`[fut]`, `[etf]`, `[ix]`). No Chinese markers (user explicitly removed them). Multiple aliases per mode are fine.
- **Logs**: 中文 + half-width bracket sentinel `【…】`. Format:
  ```
  【類別｜子類別】版面=... URL=... 子圖#N ...
    原因：...
  ```
  Two-space indent for the reason line. Keep this style consistent.
- **DB tickers**: stored uppercase. Always `.upper()` user input before DB lookups.

## Don't-do list

- Don't add silent fall-through paths in the resolver. If a symbol is identified as a futures alias and the mode has no mapping, it must surface as a log entry.
- Don't re-introduce cross-layout dedup. Each layout's subchart needs independent processing.
- Don't add Chinese layout markers (the design is English-only now).
- Don't migrate existing DB rows when changing the importer suffix logic — only new imports get the `1!` suffix; legacy rows stay as-is. (唯一例外：2026-07-29 Jeff 指名把 `TXO1!` 裸名化為 `TXO`，450 rows 已同步 UPDATE。)
- Don't add a `merge equity into futures` fallback — the user wants strict separation between modes so they can compare side-by-side.
- Don't fix GUI and CLI separately, and don't write a second copy of anything in the 「GUI／CLI 同步原則」 table — one implementation, both call it. Don't reintroduce a `$TMPDIR` CDP profile for the GUI: macOS cleans it → no TV login, and it diverged from the CLI's zoom/window (2026-10-06).
- Don't go back to synthetic-MouseEvent-only activation in `activate_subchart`, and don't make `_read_subchart_symbol_with_retry` silently return the enumeration value when the header is stable on another symbol — both pasted onto the wrong pane (2026-10-19). Don't resolve a duplicate read by stripping/renaming; the layout cache is the arbiter.
- Don't reintroduce substring rules into `_symbols_compatible` / `_symbol_matches_ticker` — `"SOX" in "SOXX"` made the subchart drift guard pass on the wrong pane and SOXX data was pasted onto the SOX chart daily (2026-08-12). Tail-equality (`NASDAQ:SOXX` ≡ `SOXX`) is the only allowed loosening.

## Testing

```bash
python tests/smoke_test.py
```

Runs with `QT_QPA_PLATFORM=offscreen`; verifies modules import and widgets construct. Alias resolver cases live in `tests/test_tradingview_symbol_resolve.py` (`QT_QPA_PLATFORM=offscreen .venv/bin/python -m unittest tests.test_tradingview_symbol_resolve`); marker parser／per-pane mode cases live in `tests/test_tradingview_layout_markers.py` — add cases there when touching routing (the smoke test won't catch routing bugs).
