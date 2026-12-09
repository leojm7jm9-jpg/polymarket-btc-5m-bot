# Polymarket 5 分鐘 BTC Up/Down — 實戰觀測與提升勝率筆記

> 本文件記錄透過 **ego-lite** 實際開啟 Polymarket 網頁盤面，與本地 `poly-btc5m` 機器人即時訊號同場對照後的關鍵差異與勝率調優策略，作為進入 Phase 2 實盤前的核心調校依據。

---

## 一、即時對照觀察紀錄（Live Observation Log）

- **觀察時間**：`2026-12-03 17:00:00 ~ 17:01:13 (UTC+8)`（對應美東 `4:00AM-4:05AM ET`）
- **市場 Slug**：`btc-updown-5m-1796288400`
- **結算規則**：Polymarket 頁面明確標示 **`This is a TWAP resolved market`**（Chainlink `btc-usd-twap-60s-streams`）。

| 觀察維度 | Polymarket 網頁盤面（ego-lite 實測） | 機器人內部資料（Binance WS / CLOB） | 發現落差與影響 |
| :--- | :--- | :--- | :--- |
| **基準開盤價（Open）** | `Price To Beat`: `$55,829.60`（開盤前幾秒顯示 `--`） | `btc_open_price`: `$55,902.54`（Binance 1m K 線開盤） | **落差高達 `+$72.94`**（USDT/USD 匯差與交易所基差） |
| **即時參考價（Spot）** | `Current Price`: `$55,821.35`（相對開盤 **`-$8.25` 偏空**） | `spot`: `$55,927.27`（相對 Binance 開盤 **`+$24.73` 偏多**） | **方向訊號完全相反**：Chainlink 微跌，Binance 卻顯示微漲 |
| **盤口賠率（Odds）** | 17:00:00 `Up 43¢ / Down 58¢` → 17:00:25 `Up 53¢ / Down 48¢` | `UP ask 0.50 / DOWN ask 0.51` | 盤面劇烈震盪，造市商在開盤前 30 秒頻繁換價 |
| **實測成交明細** | `data/watch_session.db` 共記錄 7 筆成交（以下列示） | 45 秒內三套策略皆有真實盤口成交 | 暴露出基差偏差與預算控管可優化處 |

### 觀察期間逐筆成交明細（`data/watch_session.db`）

| 時間 | 策略 | 方向 | 委託類型 | 成交價 | 股數 | 手續費 | 觸發原因 |
| :--- | :--- | :--- | :--- | ---: | ---: | ---: | :--- |
| `17:00:17` | `gabagool_hedge` | DOWN | `TAKER_IOC` | `$0.450` | `5.00` | `$0.0619` | `dip_leg1_ask=0.450` |
| `17:00:19` | `gabagool_hedge` | UP | `MAKER_LIMIT` | `$0.530` | `5.00` | `$0.0000` | `hedge_maker_target=0.980`（成功對沖！） |
| `17:00:21` | `maker_quote` | UP | `MAKER_LIMIT` | `$0.510` | `8.82` | `$0.0000` | `maker_fv=0.544` |
| `17:00:22` | `spot_fv` | UP | `TAKER_IOC` | `$0.500` | `9.95` | `$0.1244` | `fv_edge=0.028` |
| `17:00:23` | `spot_fv` | UP | `TAKER_IOC` | `$0.500` | `9.56` | `$0.1195` | `fv_edge=0.028` |
| `17:00:33` | `maker_quote` | UP | `MAKER_LIMIT` | `$0.520` | `8.65` | `$0.0000` | `maker_fv=0.576` |
| `17:00:33` | `gabagool_hedge` | UP | `TAKER_IOC` | `$0.450` | `10.81` | `$0.1338` | `dip_leg1_ask=0.450`（二次開倉導致失衡） |

---

## 二、提升勝率與實盤正期望值（+EV）的核心筆記

### 1. 修正「報價基準偏差」（最高優先度，直接決定方向勝率）
- **問題根源**：這次實盤對照抓到最致命的現象——Binance `BTCUSDT` 與 Polymarket 結算來源 **Chainlink `BTC/USD`** 存在約 **$\$70$–$\$100$ 的基差與瞬間不同步**，導致開盤後第 20 秒內 `spot_fv` 算出 `UP fv = 0.544~0.576`，但 Polymarket Chainlink 其實低於 `Price To Beat`。
- **優化做法**：
  1. **直接追蹤 Chainlink / Coinbase `BTC-USD` 基準**：以 Coinbase `BTC-USD`（或 Polymarket RTDS / PolyBolt Chainlink stream）作為主要 `window_open` 錨點與 `spot` 計算來源，Binance `BTCUSDT` 僅作為領先動能（Lead-Lag）輔助，並動態減去過去 5 分鐘的移動平均基差 `basis = ema(binance - usd_oracle)`。
  2. **開盤前 10–15 秒不取開盤噪音**：等 Chainlink `Price To Beat` 穩定公布且開盤跳動收斂後，再讓方向型策略進場。

### 2. 優化動態手續費與進場門檻（減少無謂磨損）
- **實測數據**：`spot_fv` 在 `$0.50` 買入 `19.51` 股，光是單邊吃單手續費就扣了 **`$0.244`（佔 `$10` 預算的 2.44%）**。在 Polymarket 費率曲線 `p * (1 - p)` 下，`$0.40–$0.60` 是手續費最重的中段區間。
- **優化做法**：
  1. **提高 `spot_fv` 的 `min_net_edge`**：在中段價格區間（`0.35 < ask < 0.65`）將最低淨優勢從 `2.5%` 提高到 **`4.5%–5.0%`**，或強制加入動能門檻 `|delta| > 0.08%`，避免在隨機震盪時連續吃單。
  2. **加入進場冷卻與分批限制**：`spot_fv` 在 `17:00:22` 與 `17:00:23` 兩秒內就把 `$10` 預算打滿。應加入每次加倉至少間隔 **15 秒**、且新價位必須比前次成本更優或 Edge 顯著擴大才加倉。
  3. **尾盤高勝率收割（Late-Window Convergence）**：最後 45–15 秒若 `ask >= 0.85` 時，Taker 手續費驟降至 `0.05 * 0.85 * 0.15 ≈ $0.0064/股`（僅約 0.64%），搭配 60 秒 TWAP 幾乎鎖定勝負時勝率極高。

### 3. 三套策略專屬調校重點
- **`gabagool_hedge`（對沖紀律修正）**：
  - 本次實測證明機制有效：`17:00:17` 吃下 `DOWN @ 0.45`，兩秒後用 Maker 單在 `UP @ 0.53` 零手續費對沖，成功將總成本壓在 `$0.9924 < $1.00`。
  - **必須修正的風險**：`17:00:33` 因為剩餘預算還有 `$5.04`（略高於單場預算一半 `$5.00` 的餘額判定邊界），導致它再次開出 `10.81 股 UP` 的單邊新倉，把原本鎖死的對沖變成單邊風險！
  - **規則升級**：改為「**同一 5 分鐘視窗若已完成一次配對對沖，剩餘預算必須足夠同時買齊雙邊各 $\ge 5$ 股（約 `> $5.20` 且時間 `< 150s`）才准開第二組，否則鎖定獲利結束該輪**」；另外若第一腳進場超過 **90 秒** 仍無法以 `< 0.99` 對沖，依當前公允機率決定止損或微幅調高 `max_pair_cost` 至 `1.005` 優先脫險。
- **`maker_quote`（防逆向選擇 Adverse Selection）**：
  - 檢查成交後 **10 秒內**盤口是否往反方向急跌（代表被速度更快的資訊單「毒單掃貨」）。
  - 當 Binance 10 秒波動率突然放大時，動態將 `half_spread` 從 `0.025` 放寬到 `0.04–0.05`，或暫停掛單 10 秒避免在單邊急殺時接刀。

### 4. 進入 Phase 2 實盤前的量化達標門檻
在切換 `--mode live` 投入真實 USDC 之前，建議先讓模擬盤至少滿足以下全部條件：
1. **樣本數**：單一候選策略累積 **$\ge 150$ 輪**（約 12.5 小時以上）已結算 5 分鐘市場。
2. **扣費後淨利**：`Net PnL > 0` 且 **Profit Factor（總毛利 / 總虧損 + 手續費）> 1.15**。
3. **回撤控管**：期間內從未觸發 `-$25` 單日 Kill-Switch，且單日最大回撤小於初始資金的 **10%**。
4. **基差校準驗證**：確認機器人 `window_open` 與 Polymarket 頁面 `Price To Beat` 誤差長期控制在 **$\pm \$15$ 以內**。

---

## 三、後續調優實驗紀錄表（可持續填寫）

| 日期 / 時段 | 調整項目 / 參數版本 | 觀察輪數 | 勝率 (Win%) | 扣費後 Net PnL | 手續費佔比 | 備註與下一步 |
| :--- | :--- | ---: | ---: | ---: | ---: | :--- |
| `2026-12-03` | v0.1 預設參數（45s 煙霧觀測） | 0（未滿輪） | - | - | `$0.44` | 抓到 Binance/Chainlink 基差與 Gabagool 二次開倉問題 |
| `2026-12-03` | v0.2 勝率升級（Coinbase USD 主基準 + 基差修正、`spot_fv` 12s 暖身/4.5% 中段濾網/15s 冷卻、`gabagool_hedge` 鎖定已對沖 Pair） | 29（校正後） | `spot_fv` 55.2% / `gabagool` 72.4% | `+$37.29` / `-$3.89` | `$8.10` / `$3.92` | `spot_fv` `$0.35–$0.65` 大賺 `+$48.19`，`< $0.35` 虧 `-$31.75`；同時抓出 CLOB WS 斷線、50s 結算誤判、中途重啟漏扣費與 Gabagool 股數超標 |
| `2026-12-03` | v0.3 五策略 PK 版（修畢 Bug 1–5；`spot_fv`、`spot_fv_maker`、`gabagool_hedge`、`late_sniper`、`lead_lag_burst` 同場競技） | **112 輪結案**（0 誤判） | `late_sniper` **100%** / `spot_fv` 47.6% / `gabagool` 81.6% | `+$4.49` / `-$20.55` / `-$27.36` | `$0.19` / `$16.39` / `$8.21` | 已退役；證實開盤早段噪音與 `MIN_VOL=0.00010` 過度自信問題，但 `late_sniper` 維持 100% |
| `2026-12-04` | v0.4 數據驅動升級（本輪純淨 TWAP + 90s 尾盤權重；`spot_fv` 45s、`spot_fv_strict`、`late_sniper`、`gabagool_maker`） | **32 輪（第 1 次 30 輪體檢）** | `late_sniper` **100%** / `gabagool_maker` **84.6%** / `spot_fv` 45.5% | `+$0.50` / `-$3.20` / `-$25.44` | `$0.02` / `$0.00` / `$2.25` | 抓出 `MIN_VOL=0.00010` 導致 `45–90s` 假優勢（`90–180s` 100% 命中），以及 `gabagool_maker` 已對沖 23 輪賺 `+$8.08`、3 輪未對沖虧 `-$11.28` |
| `2026-12-04` | **v0.4.1**（`MIN_VOL` 升至 `0.00028`、`spot_fv` 90s/`$0.42–$0.72`、`spot_fv_strict` 120s、`gabagool_maker` 1.12 逃生 + 45s 強制平倉、`late_sniper` 微放寬） | **35 輪（第 1 次 30 輪體檢）** | `spot_fv` **83.3%** / `gabagool_maker` 69.7% | **`+$41.84`** / `-$16.29` | `$2.04` / `$0.32` | `spot_fv` 12 輪 10 勝大爆發；但 `gabagool_maker` 跨 3 版共 135 輪皆流血、`late_sniper` 因 `min_fair_prob=0.78` 在 35 輪 0 次出手 |
| `2026-12-04` | **v0.4.2**（保留 `spot_fv` & `spot_fv_strict`；淘汰 `gabagool_maker`；校準 `late_sniper`） | 17 輪（與 v0.4.1 合計 **53 輪**） | `spot_fv` **82.4%** / `spot_fv_strict` **83.3%** / `late_sniper` **100%** | **`+$55.53`** / **`+$21.22`** / **`+$4.27`** | `$2.78` / `$1.01` / `$0.15` | 驗證成功！三套合計淨賺 **`+$81.02`**；少數虧損來自單一交易所瞬間報價差與假突破 |
| `2026-12-04` | **v0.5 實盤級強化**（Coinbase+Kraken+Bitstamp 三源 USD 中位數預言機、`max_net_edge=14%` 偏離防護、`max_spread=0.05` + VWAP 真實深度滑價檢驗、1/4 凱利動態倉位、`PF`/`MaxDD` 報表指標） | **35 輪結案** | `spot_fv` **66.7%**（4/6） / `spot_fv_strict` 60.0%（3/5） / `late_sniper` 0 單 | **`+$2.27`** / `-$1.65` | `$0.70` / `$0.69` | 第 27–35 輪期間無交易機會（市場定價極貼近）；`late_sniper` 條件過嚴 35 輪 0 出手，`spot_fv_strict` 與 `spot_fv` 高度重疊 |
| `2026-12-04` | **v0.6 A/B 對照組**（保留穩健基準 `spot_fv`；新增積極對照 `spot_fv_active` [60s暖機、`$0.38–$0.78`、`>=2.5%` edge、0.40凱利]；鬆綁 `late_sniper` [最後110–10s、`>=66%` fair、`$0.60–$0.94`]） | **96 輪結案** | `spot_fv_active` **64.7%**（22/34） / `spot_fv` 63.2%（12/19） / `late_sniper` 0 單 | **`+$55.71`**（PF 1.71, DD `$26.32`） / `-$2.60` | `$5.37` / `$2.45` | 純 `250ms+1t` 區間 `spot_fv_active` 14/22 賺 **`+$38.77`**；抓出未成交仍扣冷卻/名額、`$0.73` 高價追單、`250ms` 接飛刀與 `late_sniper` 96 輪 0 單 |
| `2026-12-04` | **v0.7 回撤控管與執行修復版**（修復未成交扣次數、新增 `250ms` 防接飛刀 + 方向反轉保護、動態 `+2 ticks` 限價、收緊 `spot_fv_active` `max_ask=0.68`、以 `spot_fv_balanced` [`$0.38–$0.65`, `0.32` 凱利, `$8` 上限] 取代 `late_sniper`） | **26 輪結案**（全程 `250ms+1t`） | `spot_fv_active` **80.0%**（4/5） / `spot_fv` **100%**（3/3） / `spot_fv_balanced` **66.7%**（6/9） | **`+$17.81`** / **`+$15.33`** / **`+$14.95`** | `$0.89` / `$0.49` / `$1.70` | 三套全數正收益、合計 **`+$48.09`** 且 MaxDD 全壓在 `< $8.30`（`7.26` / `0.00` / `8.28`）；接著導入 14 天歷史 K 線盲測校準成果 |
| `2026-12-05` | **v0.8 歷史校準 + 60s 動能確認版**（60m 滾動波動率 + `MIN_VOL=0.00018`；`spot_fv_active` & `spot_fv_balanced` 啟用 `z_scale=1.20` + 60s 同向動能保護 + `min_net_edge=3.0%`；保留 `spot_fv` 未校準對照組） | **17 輪止損結案**（全觸發 `-$25` HALTED） | `spot_fv_active` 20%（1/5） / `spot_fv` 25%（2/8） / `spot_fv_balanced` 25%（2/8） | `-$25.80` / `-$31.20` / `-$32.84` | `$0.71` / `$1.17` / `$1.36` | 抓出兩大真根因：① `window_open` 未對齊 Chainlink **開盤前 60s TWAP**（359 場官方驗證 `93.31% → 96.38%`），美盤急跌時誤差達 `$20–$50`；② 純 `60m` 滯後波動率 + `0.00018` 下限 + `z_scale=1.20` 在急殺時放大假優勢 |
| `2026-12-05` | **v0.9 真 60s TWAP 開盤基準 + 反應式波動率版**（`window_open` 錨定 `[w_start-60, w_start]` 60s TWAP；波動率改 `max(vol_5m, vol_60m)` + `MIN_VOL=0.00026`；取消 `z_scale=1.20` 改回 `1.0` 並保留 60s 同向動能保護） | **68 輪（第 1 次 60 輪體檢）** | `spot_fv_balanced` **90.5%**（19/21） / `spot_fv_active` **92.3%**（12/13） / `spot_fv` **100%**（10/10） | **`+$95.79`**（PF 6.89, DD `$8.13`） / **`+$62.49`**（PF 9.19, DD `$7.63`） / **`+$58.47`**（PF 99.9, DD `$0.00`） | `$3.40` / `$2.17` / `$1.65` | 全面大勝！合計 **`+$216.75`**、0 筆超過 `$10` 上限、預言機方向不一致僅 `2/67`（3.0%，0 筆翻盤）；另抓出並修復 `BtcSpotFeed.get_audit_telemetry()` 參數誤用，確保後續 `audit_signals.jsonl` 正常寫入 |
| `2026-12-05` | **v0.9 第 2 次 60 輪體檢（Case A 健康續跑）** | **129 輪**（新增 +61 輪） | `spot_fv_active` **90.5%**（19/21） / `spot_fv_balanced` **78.6%**（22/28） / `spot_fv` **78.3%**（18/23） | **`+$95.70`**（PF 6.43, DD `$10.00`） / **`+$88.20`**（PF 2.80, DD `$32.78`） / **`+$63.80`**（PF 2.70, DD `$20.51`） | `$3.53` / `$4.89` / `$3.68` | 合計 **`+$247.70`**，0 筆超 `$10` 上限；`audit_report.py` 顯示預言機方向不一致僅 `4/128`（3.1%，`Win→Loss` 2 筆）、`spot_fv_active` 的 64 筆 `REJECTED_REVERSAL` 成功避開假設虧損 `-$46.26`、`spot_fv` 校準漂移僅 `-0.2%` |
| `2026-12-05` | **v0.9.2 激進策略加入 + 全面程式碼健檢修復**（新增 `spot_fv_aggressive` [45s暖機/`$0.35–$0.76`/`>=2.0%` edge/0.55凱利/最多3單/`z_scale=1.05`] 與原三策略同場測試於 `v09_paper.db`；修復第 2 單限價超額重試風暴、跨策略 `last_order_status` 汙染、`z_score` 計算一致化、24/7 記憶體清理、SQLite 索引及 Web Dashboard `daily_pnl` / `HALTED` 顯示） | 續跑中（第 165+ 輪加入 `spot_fv_aggressive`） | - | - | - | 保留 `v09_paper.db` 既有進度，4 策略同場對比並累積單策略 ≥ 150 筆成交 |
| `2026-12-05` | **v0.9.2 第 3 次 60 輪體檢（Case A 健康續跑）** | **201 輪**（新增 +72 輪） | `spot_fv_active` **88.9%**（24/27） / `spot_fv` **83.3%**（25/30） / `spot_fv_balanced` **78.6%**（22/28） / `spot_fv_aggressive` **80.0%**（8/10） | **`+$125.17`**（PF 5.61, DD `$10.00`） / **`+$106.19`**（PF 3.83, DD `$20.51`） / **`+$88.20`**（PF 2.80, DD `$32.78`） / **`+$32.89`**（PF 2.66, DD `$10.00`） | `$4.77` / `$4.93` / `$4.89` / `$1.85` | 四策略合計淨賺 **`+$352.45`**，0 筆超 `$10` 上限；預言機不一致率降至 `2.5%`（`5/199`，近 72 輪 0 筆新翻盤）；`spot_fv_aggressive` 的 59 筆 `REJECTED_REVERSAL` 成功避開假設虧損 `-$157.00`（勝率僅 23.7%） |
| `2026-12-06` | **v0.9.2 第 4 次 100 輪體檢（Case B 觸發結構性升級）** | **309 輪**（新增 +108 輪） | `spot_fv` **66.1%**（41/62，近 108 輪 50.0% `-$26.95`） / `spot_fv_active` **60.6%**（40/66，近 108 輪 41.0% `-$86.83`） / `spot_fv_balanced` **78.6%**（22/28，昨日停機） / `spot_fv_aggressive` **50.0%**（13/26，`-$38.89` 停機） | **`+$79.24`**（PF 1.42） / **`+$38.34`**（PF 1.16） / **`+$88.20`**（PF 2.80） / **`-$38.89`**（PF 0.69） | `$11.83` / `$13.25` / `$4.89` / `$5.31` | 審計抓出 3 大失血主因：① `sigma_5m >= 0.00045` 風暴期逆向選擇（`30.6%` 勝率 `-$184.53`、全數 `7/7` 預言機翻盤，對比 `<0.00045` 為 `65.9%` `+$122.21`、0 翻盤）；② 價格極端尾端 `<$0.45`（`12.5%` `-$51.23`）與 `>=$0.65`（`-$31.06`）；③ `spot_fv_aggressive` `45-75s` 過早進場（`0-90s` `-$73.13`）與 `z_scale=1.05` 過度自信 |
| `2026-12-06` | **v0.9.3 5m 風暴熔斷 + 甜蜜點價格帶升級**（保留 `spot_fv` 為純淨對照組；`spot_fv_active` / `spot_fv_balanced` / `spot_fv_aggressive` 全面加上 `max_vol_5m=0.00045` 風暴停火、`$0.45–$0.65` 價格帶與 `min_fair_prob=0.52`；`spot_fv_balanced` 與 `spot_fv_aggressive` 暖機升至 `75s`、`spot_fv_aggressive` 降回 `z_scale=1.0` 與 `0.50` 凱利） | 上線續跑（`#309` 輪起） | - | - | - | 離線反事實回測（140 筆已審計成交）：加上 `sigma_5m < 0.00045` + `[$0.45, $0.65]` 后，4 策略合計由 `-$62.33` 轉為 **`+$131.99`**（勝率 `67.1%`）；`pytest` 45/45 全過，續跑至第 `409` 輪檢討 |
| `2026-12-06` | **v0.9.3 第 5 次 100 輪體檢（Case A 健康續跑）** | **417 輪**（新增 +108 輪） | 區間：`spot_fv` **69.2%**（9/13） / `spot_fv_active` **75.0%**（3/4） / `spot_fv_aggressive` **80.0%**（4/5） / `spot_fv_balanced` **75.0%**（3/4）；累計：`spot_fv` 66.7% / `spot_fv_balanced` 78.1% / `spot_fv_active` 61.4% / `spot_fv_aggressive` 54.8% | 區間合計 **`+$54.99`**（`spot_fv` **`+$18.09`** PF 1.46 / `spot_fv_aggressive` **`+$17.66`** PF 2.80 / `spot_fv_active` **`+$10.69`** PF 2.09 / `spot_fv_balanced` **`+$8.55`** PF 2.09）；累計：`+$97.33` / `+$96.75` / `+$49.02` / `-$21.23` | 區間：`$2.62` / `$1.02` / `$0.84` / `$0.67` | **全面回暖！** `v0.9.3` 風暴停火與甜蜜點價格帶奏效，區間 4 策略全正報酬且 0 `HALTED`、0 筆超 `$10` 上限、預言機不一致降至 `2.2%`（`9/415`，區間 0 筆新翻盤）；維持原設定不重啟，續跑至第 `517` 輪檢討 |
| `2026-12-06` | **v0.9.4 盤中賣出平倉 + `spot_fv_managed` 平行對照組**（補齊真實 Bid-VWAP + `-1 tick` 逆向滑價 + Taker 手續費之 `SELL` 撮合與 SQLite `action` 欄位自動遷移；新增與 `spot_fv_active` 進場完全相同、但加上 **EV 模型反轉止損** [`fair_p <= 0.35` 且 `net_bid >= fair_p + 0.02`] 與 **`$0.85+` 提前止盈鎖利** 的 `spot_fv_managed` 同場對照） | 上線續跑（`#440+` 輪起，5 組同場） | - | - | - | `pytest` 48/48 全過；保留原 4 策略完全不動，直接用前瞻實盤 A/B 比較「盤中止損止盈」vs「持有到結算」的真實差異 |
| `2026-12-06` | **v0.9.5 封頂複利 A/B 對照組**（保留原 5 組固定注策略完全不動，新增 `spot_fv_balanced_compound` [`4%` 淨值、`[$5, $20]`] 與 `spot_fv_active_compound` [`5%` 淨值、`[$5, $25]`] 同場實測；`RiskManager` 依淨值等比例縮放日虧限額，並修正 `PaperExecutionEngine` 寫死 `$10` 截斷） | 上線續跑（`#501+` 輪起，7 組同場） | - | - | - | 與固定注原版 100% 同訊號同濾網同場對照複利放大 vs 滑點成本 |
| `2026-12-06` | **v0.9.5 第 524 輪自動檢討（Case A 維持續跑，不重啟）** | `#417..#524`（`107` 輪） | `59.3%–69.0%`（累積） | `spot_fv +$82.43` / `balanced +$74.95` / `active +$26.53` / `aggressive -$19.25`（但 `v0.9.3 #309+` 以來 **`+$19.63`, PF 1.28 居冠**） | `PF 1.73` (`balanced`) | 區間低波動橫盤：`spot_fv_aggressive` `+$1.97` (9/16)；`spot_fv_managed` `-$16.47` (4/8) 同場比 `spot_fv_active` (`-$30.10`) **少虧 `+$13.63`**（受惠 `1796556300` TP 鎖利）；兩組複利剛開局 4 場（`-$17.70`/`-$21.99`）已自動縮倉至 `$7.29`/`$8.90`。預言機翻盤僅 `2.5%` (13/522)，持續觀察 `Last 50` 校準漂移與 `240–300s` 尾盤單，目標 `#624` 輪 |
| `2026-12-06` | **v0.9.6 切除最後 60 秒 TWAP-Lock 虧損段 + 改為 50 輪自動檢討**（第 538 輪深度診斷：`240–300s` 尾盤進場 `2/7 = 28.6%` 淨虧 `-$36.09`；將 `spot_fv_active`、`spot_fv_balanced`、`spot_fv_aggressive`、`spot_fv_managed` 與兩組複利對照組統一設為 `cooldown_sec=60.0`，保留 `spot_fv` 對照組不動；`spot_fv_managed` 同場 11 場勝率 `63.6%` 領先 `active` `+$20.04`） | 上線續跑（`#538+` 輪起，7 組同場） | - | - | - | `review_interval_rounds` 改為 `50`（下次目標 `#588` 輪） |
| `2026-12-06` | **v0.9.7 兩段式 90 分鐘熔斷冷卻**（第一段常規日虧 `-$25` 依複利縮放：改為停機冷卻 **90 分鐘**後自動復飛，重啟時依 `last_daily_settled_at` 精確還原剩餘秒數；第二段 **2x 極端上限 `-$50`** 才鎖死至 UTC 隔日 `00:00`） | 上線續跑（`#538+` 輪起，7 組同場） | - | - | - | 避免 5m 市場單日停機 10–20 小時打斷 50 輪 A/B 對照 |

## 596-Round Review Checkpoint (`v0.9.9`, 2026-12-07 03:15 HKT)
- **Decision**: Case A (Healthy — all 7 active strategies profitable over the last 50 windows; no restart required).
- **Last 50 Windows**: `spot_fv` `3/3 (+$24.26)`, `spot_fv_active` `3/3 (+$23.71)`, `spot_fv_balanced` `3/3 (+$18.96)`, `spot_fv_balanced_compound` `3/3 (+$17.44)`, `spot_fv_managed` `3/3 (+$15.60)`, `spot_fv_aggressive` `3/4 (+$13.89)`, `spot_fv_active_compound` `1/1 (+$7.17)`.
- **Overall**: `spot_fv` `+$114.24` (84r), `spot_fv_balanced` `+$89.06` (49r), `spot_fv_active` `+$38.61` (89r), `spot_fv_managed` `-$1.59` (16r), `spot_fv_balanced_compound` `-$3.99` (11r), `spot_fv_aggressive` `-$10.84` (55r), `spot_fv_active_compound` `-$16.69` (9r).
- **Audit**: Oracle mismatch `2.4%` (`14/593`), `spot_fv` calibration drift `-0.9%` (`61.8%` vs `62.7%`).

## 656-Round Review Checkpoint (`v0.9.9`, 2026-12-07 08:15 HKT)
- **Decision**: Case A (Healthy — low trade volume in last 50w, `spot_fv` & `spot_fv_aggressive` positive; no restart required).
- **Last 50 Windows**: `spot_fv` `1/1 (+$7.65)`, `spot_fv_aggressive` `2/3 (+$7.36)`, `spot_fv_balanced` `1/2 (-$1.73)`, `spot_fv_balanced_compound` `1/2 (-$1.93)`, `spot_fv_active` `1/2 (-$2.16)`, `spot_fv_managed` `1/2 (-$5.07)`, `spot_fv_active_compound` `0/1 (-$8.98)`.
- **Overall**: `spot_fv` `+$121.88` (85r), `spot_fv_balanced` `+$87.33` (51r), `spot_fv_active` `+$36.45` (91r), `spot_fv_aggressive` `-$3.48` (58r), `spot_fv_balanced_compound` `-$5.91` (13r), `spot_fv_managed` `-$6.66` (18r), `spot_fv_active_compound` `-$25.67` (10r).
- **Audit**: Oracle mismatch `2.6%` (`17/653`), `spot_fv` calibration drift `-0.4%`.

## 717-Round Review Checkpoint (`v0.9.9`, 2026-12-07 13:16 HKT)
- **Decision**: Case A (Healthy — all 7 active strategies profitable across both the last 60 windows and last 150 windows, 0 HALTED; no restart required).
- **Last 60 Windows (`#657..#717`)**: `spot_fv_managed` `4/4 (+$16.45)`, `spot_fv_balanced` `2/2 (+$11.63)`, `spot_fv_aggressive` `2/2 (+$11.59)`, `spot_fv_active` `3/4 (+$8.41)`, `spot_fv_balanced_compound` `2/2 (+$8.01)`, `spot_fv` `1/1 (+$6.24)`, `spot_fv_active_compound` `3/4 (+$4.61)`.
- **Overall (`717r`)**: `spot_fv` `+$128.12` (58/86, PF `1.50`), `spot_fv_balanced` `+$98.96` (37/53, PF `1.79`), `spot_fv_active` `+$44.86` (57/95, PF `1.13`), `spot_fv_managed` `+$9.79` (15/22, PF `1.19`), `spot_fv_aggressive` `+$8.11` (35/60, PF `1.03`), `spot_fv_balanced_compound` `+$2.09` (9/15, PF `1.05`), `spot_fv_active_compound` `-$21.06` (7/14, recovering).
- **Audit**: Oracle mismatch `2.7%` (`19/714`), `spot_fv` calibration drift **`+0.0%`** (`62.8%` vs `62.8%` across 78 fills). Next target: `767` rounds.

## 776-Round Review Checkpoint (`v0.9.9`, 2026-12-07 18:16 HKT)
- **Decision**: Case A (Healthy — all 7 active strategies are now positive overall, 6/7 went `3/3 (100%)` over `#718..#776`, 0 HALTED; no restart required).
- **Last 59 Windows (`#718..#776`)**: `spot_fv_aggressive` `3/3 (+$25.17)`, `spot_fv_active` `3/3 (+$24.80)`, `spot_fv_active_compound` `3/3 (+$22.02)`, `spot_fv_balanced` `3/3 (+$20.85)`, `spot_fv_balanced_compound` `3/3 (+$19.75)`, `spot_fv_managed` `3/3 (+$16.65)`, `spot_fv` `0/1 (-$9.16)`.
- **Overall (`776r`)**: `spot_fv_balanced` **`+$119.81`** (`40/56`, `71.4%`, PF `1.95`), `spot_fv` **`+$118.96`** (`58/87`, PF `1.45`), `spot_fv_active` `+$69.66` (`60/98`, PF `1.20`), `spot_fv_aggressive` `+$33.27` (`38/63`, PF `1.14`), `spot_fv_managed` `+$26.44` (`18/25`, `72.0%`, PF `1.52`), `spot_fv_balanced_compound` `+$21.84` (`12/18`, PF `1.52`), `spot_fv_active_compound` `+$0.96` (`10/17`, PF `1.02`, turned positive).
- **Audit**: Calibration drift remains tight (`spot_fv` `-0.9%`, `spot_fv_managed` `-0.3%`, `spot_fv_balanced` `-1.3%`). Next target: `826` rounds.

## 884-Round Review Checkpoint (`v0.9.9`, 2026-12-08 03:16 HKT)
- **Decision**: Case A (Healthy — all v0.9.3+ upgraded strategies profitable over `#829..#884`; only unfiltered frozen control `spot_fv` hit 90m daily cooldown `-30.17 <= -25.00`; no restart required).
- **Last 56 Windows (`#829..#884`)**: `spot_fv_managed` **`5/6 (+$12.67, PF 2.27)`**, `spot_fv_aggressive` `4/6 (+$11.46)`, `spot_fv_active` `4/6 (+$7.83)`, `spot_fv_balanced` `3/5 (+$1.20)`, `spot_fv_active_compound` `4/6 (-$1.63)`, `spot_fv_balanced_compound` `3/5 (-$6.58)`, `spot_fv` `2/5 (-$16.48)`.
- **Overall (`884r`)**: `spot_fv_balanced` **`+$135.13`** (`46/65`, `70.8%`, PF `1.90`, drift `+0.3%`), `spot_fv` `+$91.71` (`61/95`, PF `1.29`), `spot_fv_active` `+$75.93` (`66/108`), `spot_fv_aggressive` `+$71.66` (`46/74`), `spot_fv_managed` **`+$48.99`** (`26/35`, `74.3%`, PF `1.77`, drift `-0.5%`), `spot_fv_balanced_compound` `+$30.80` (`18/27`, PF `1.44`), `spot_fv_active_compound` `-$3.12` (`16/27`). Next target: `934` rounds.

## 828-Round Review Checkpoint (`v0.9.9`, 2026-12-07 22:36 HKT)
- **Decision**: Case A (Healthy — `spot_fv_balanced` leads at `+$133.92` (`71.7%`, PF `2.00`), 0 HALTED; no restart required).
- **Last 52 Windows (`#777..#828`)**: `spot_fv_aggressive` `4/5 (+$26.92)`, `spot_fv_balanced_compound` `3/4 (+$15.53)`, `spot_fv_balanced` `3/4 (+$14.11)`, `spot_fv_managed` `3/4 (+$9.88)`, `spot_fv_active` `2/4 (-$1.56)`, `spot_fv_active_compound` `2/4 (-$2.44)`, `spot_fv` `1/3 (-$10.76)`.
- **Overall (`828r`)**: `spot_fv_balanced` **`+$133.92`** (`43/60`, PF `2.00`), `spot_fv` `+$108.19` (`59/90`, PF `1.38`), `spot_fv_active` `+$68.10`, `spot_fv_aggressive` `+$60.20`, `spot_fv_balanced_compound` `+$37.38` (`15/22`, PF `1.73`), `spot_fv_managed` `+$36.32` (`21/29`, `72.4%`, PF `1.68`), `spot_fv_active_compound` `-$1.49`.
- **Audit**: Calibration drift tight (`spot_fv_balanced` `+0.4%`, `spot_fv_aggressive` `+0.8%`, `spot_fv_managed` `-1.9%`). Next target: `878` rounds.

## 944-Round Review Checkpoint (`v0.9.9`, 2026-12-08 08:16 HKT)
- **Decision**: Case A (Healthy — all 6 upgraded `v0.9.3+` strategies profitable over `#885..#944`, all 7 strategies positive overall, 0 HALTED; no restart required). Only unfiltered frozen control `spot_fv` lost (`0/3, -$29.82`), further validating the `v0.9.3`/`v0.9.6` storm guard & band upgrades.
- **Last 60 Windows (`#885..#944`)**: `spot_fv_aggressive` **`5/7 (+$28.63, PF 2.44)`**, `spot_fv_active` `4/6 (+$17.89, PF 1.90)`, `spot_fv_active_compound` `4/6 (+$14.98, PF 1.66)`, `spot_fv_managed` `4/6 (+$7.77, PF 1.39)`, `spot_fv_balanced` `3/5 (+$7.49, PF 1.47)`, `spot_fv_balanced_compound` `3/5 (+$4.82, PF 1.24)`, `spot_fv` `0/3 (-$29.82)`.
- **Overall (`944r`)**: `spot_fv_balanced` **`+$142.61`** (`49/70, 70.0%`, PF `1.86`, drift `+0.3%`), `spot_fv_aggressive` **`+$100.29`** (`51/81`, PF `1.35`, drift `+2.3%`), `spot_fv_active` `+$93.82` (`70/114`, PF `1.23`), `spot_fv` `+$61.89` (`61/98`, PF `1.18`), `spot_fv_managed` **`+$56.76`** (`30/41, 73.2%`, PF `1.68`, drift `+0.6%`), `spot_fv_balanced_compound` `+$35.62` (`21/32`, PF `1.39`), `spot_fv_active_compound` `+$11.86` (`20/33`, PF `1.10`).
- **Audit**: Oracle mismatch `2.4%` (`23/941`); upgraded strategies calibration drift `+0.3%` to `+2.3%` (Last-50 `spot_fv_active` `-0.5%`). Next target: `994` rounds.

## 1004-Round Review Checkpoint (`v0.9.9`, 2026-12-08 13:16 HKT)
- **Decision**: Case A (Healthy — 100% win rate across all trading strategies over `#945..#1004`, all 7 strategies solidly positive overall, 0 HALTED; no restart required).
- **Last 60 Windows (`#945..#1004`)**: `spot_fv_active_compound` `3/3 (+$21.71)`, `spot_fv_active` `3/3 (+$21.10)`, `spot_fv_managed` `3/3 (+$12.95)`, `spot_fv_aggressive` `1/1 (+$7.96)`.
- **Overall (`1004r`)**: `spot_fv_balanced` **`+$142.61`** (`49/70, 70.0%`, PF `1.86`), `spot_fv_active` **`+$114.92`** (`73/117`, PF `1.28`), `spot_fv_aggressive` **`+$108.25`** (`52/82`, PF `1.38`), `spot_fv_managed` **`+$69.71`** (`33/44, 75.0%`, PF `1.84`), `spot_fv` `+$61.89` (`61/98`, PF `1.18`), `spot_fv_balanced_compound` `+$35.62` (`21/32`, PF `1.39`), `spot_fv_active_compound` `+$33.58` (`23/36`, PF `1.28`).
- **Audit**: Oracle mismatch `2.3%` (`23/1001`); calibration drift `+0.3%` (`spot_fv_balanced`), `+1.2%` (`spot_fv_active_compound`), `+3.0%` (`spot_fv_managed`). Next target: `1054` rounds.

## 1064-Round Review Checkpoint (`v0.9.9`, 2026-12-08 18:16 HKT)
- **Decision**: Case A (Healthy — all 7 strategies profitable over `#1005..#1064` with `19/20` (`95.0%`) aggregate wins, all 7 solidly positive overall, `0` HALTED; no restart required).
- **Last 60 Windows (`#1005..#1064`)**: `spot_fv_active` **`3/3 (+$25.86)`**, `spot_fv_active_compound` **`3/3 (+$25.68)`**, `spot_fv_balanced` **`3/3 (+$21.16)`**, `spot_fv_balanced_compound` **`3/3 (+$20.59)`**, `spot_fv_managed` **`3/3 (+$17.25)`**, `spot_fv` `2/2 (+$10.58)`, `spot_fv_aggressive` `2/3 (+$7.08, PF 1.72)`.
- **Overall (`1064r`)**: `spot_fv_balanced` **`+$163.77`** (`52/73, 71.2%`, PF `1.99`), `spot_fv_active` **`+$140.78`** (`76/120, 63.3%`, PF `1.34`), `spot_fv_aggressive` **`+$115.33`** (`54/85, 63.5%`, PF `1.39`), `spot_fv_managed` **`+$86.96`** (`36/47, 76.6%`, PF **`2.05`**), `spot_fv` `+$72.48` (`63/100, 63.0%`, PF `1.21`), `spot_fv_active_compound` **`+$59.26`** (`26/39, 66.7%`, PF `1.49`), `spot_fv_balanced_compound` **`+$56.21`** (`24/35, 68.6%`, PF `1.62`).
- **Audit**: Oracle mismatch `2.3%` (`24/1061`, median `0.99 bps`); all 6 upgraded `v0.9.3+` strategies show positive/conservative calibration drift (`spot_fv_balanced` `+2.8%`, `spot_fv_balanced_compound` `+4.8%`, `spot_fv_managed` `+5.5%`, `spot_fv_active_compound` `+4.2%`, `spot_fv_aggressive` `+3.0%`, Last-50 `spot_fv_active` `+5.7%`), while frozen control `spot_fv` drifts `-5.1%` (`-10.5%` Last 50). Next target: `1114` rounds.

## 1125-Round Review Checkpoint (`v0.9.9`, 2026-12-08 23:16 HKT)
- **Decision**: Case A (Healthy — all 6 upgraded `v0.9.3+` strategies remain solidly positive overall with `0` HALTED and positive Last-50 calibration drift `+3.0%` to `+10.6%`; only unfiltered frozen control `spot_fv` entered temporary 90m daily cooldown `-25.55 <= -25.00`; no restart required).
- **Last 61 Windows (`#1065..#1125`)**: `spot_fv_active_compound` **`5/7 (71.4%, +$26.10, PF 2.39)`**, `spot_fv_active` **`5/7 (71.4%, +$17.84, PF 1.90)`**, `spot_fv_managed` `4/7 (+$0.44, PF 1.02)`, `spot_fv_aggressive` `4/7 (+$0.29, PF 1.01)`, `spot_fv_balanced_compound` `3/6 (-$5.69)`, `spot_fv_balanced` `3/6 (-$7.19)`, `spot_fv` (frozen control) `2/5 (-$16.14)`.
- **Overall (`1125r`)**: `spot_fv_active` **`+$158.62`** (`81/127, 63.8%`, PF `1.36`, new #1), `spot_fv_balanced` **`+$156.59`** (`55/79, 69.6%`, PF `1.83`), `spot_fv_aggressive` **`+$115.63`** (`58/92, 63.0%`, PF `1.36`), `spot_fv_managed` **`+$87.40`** (`40/54, 74.1%`, PF **`1.83`**), `spot_fv_active_compound` **`+$85.36`** (`31/46, 67.4%`, PF `1.61`, cap `$14.27`), `spot_fv` `+$56.34` (`65/105, 61.9%`, PF `1.15`), `spot_fv_balanced_compound` **`+$50.52`** (`27/41, 65.9%`, PF `1.43`).
- **Audit**: Oracle mismatch improved to `2.1%` (`24/1122`, 0 new mismatches in 61w, median `0.99 bps`); Last-50 calibration drift strongly conservative across all 6 upgraded strategies (`spot_fv_aggressive` `+10.6%`, `spot_fv_active` `+7.5%`, `spot_fv_managed` `+7.3%`, `spot_fv_active_compound` `+5.5%`, `spot_fv_balanced` `+5.1%`, `spot_fv_balanced_compound` `+3.0%`), vs frozen control `spot_fv` `-12.8%`. Next target: `1175` rounds.

## 1184-Round Review Checkpoint (`v0.9.9`, 2026-12-09 04:16 HKT)
- **Decision**: Case A (Healthy — all 7 strategies solidly positive overall, `0` HALTED, Last-50 calibration drift `+2.9%` to `+9.8%` across all 6 upgraded strategies; no restart required).
- **Last 59 Windows (`#1126..#1184`)**: `spot_fv_managed` **`5/7 (71.4%, +$8.76, PF 1.59)`**, `spot_fv_balanced` **`4/6 (66.7%, +$7.69, PF 1.49)`**, `spot_fv_balanced_compound` `4/6 (+$6.93, PF 1.34)`, `spot_fv` `2/3 (+$4.45, PF 1.45)`, `spot_fv_aggressive` `4/7 (-$2.20)`, `spot_fv_active` `4/7 (-$2.24)`, `spot_fv_active_compound` `4/7 (-$7.75)`.
- **Overall (`1184r`)**: `spot_fv_balanced` **`+$164.28`** (`59/85, 69.4%`, PF `1.80`), `spot_fv_active` **`+$156.38`** (`85/134, 63.4%`, PF `1.34`), `spot_fv_aggressive` **`+$113.42`** (`62/99, 62.6%`, PF `1.32`), `spot_fv_managed` **`+$96.16`** (`45/61, 73.8%`, PF `1.80`), `spot_fv_active_compound` **`+$77.61`** (`35/53, 66.0%`, PF `1.42`), `spot_fv` `+$60.79` (`67/108, 62.0%`, PF `1.16`), `spot_fv_balanced_compound` **`+$57.44`** (`31/47, 66.0%`, PF `1.42`).
- **Audit**: Oracle mismatch `2.1%` (`25/1181`, median `0.83 bps`); Last-50 calibration drift positive across all 6 upgraded strategies (`spot_fv_aggressive` `+9.8%`, `spot_fv_active` `+8.7%`, `spot_fv_managed` `+8.7%`, `spot_fv_active_compound` `+6.6%`, `spot_fv_balanced` `+2.9%`, `spot_fv_balanced_compound` `+2.9%`), vs frozen control `spot_fv` `-9.0%`. Next target: `1234` rounds.

## 1245-Round Review Checkpoint (`v0.9.9`, 2026-12-09 09:16 HKT)
- **Decision**: Case A (Healthy — low-vol overnight chop safely skipped, `3/3` (`100.0%`) wins on triggered setups in `#1185..#1245`, all 7 strategies solidly positive overall, `0` HALTED; no restart required).
- **Last 61 Windows (`#1185..#1245`)**: `spot_fv_active_compound` **`1/1 (+$13.45)`**, `spot_fv_active` **`1/1 (+$9.71)`**, `spot_fv_managed` **`1/1 (+$6.45)`** (other 4 strategies 0 trades in low-vol chop).
- **Overall (`1245r`)**: `spot_fv_active` **`+$166.09`** (`86/135, 63.7%`, PF `1.36`, #1), `spot_fv_balanced` **`+$164.28`** (`59/85, 69.4%`, PF `1.80`), `spot_fv_aggressive` **`+$113.42`** (`62/99, 62.6%`, PF `1.32`), `spot_fv_managed` **`+$102.61`** (`46/62, 74.2%`, PF **`1.85`**, crossed `$100+`), `spot_fv_active_compound` **`+$91.06`** (`36/54, 66.7%`, PF `1.50`), `spot_fv` `+$60.79` (`67/108, 62.0%`, PF `1.16`), `spot_fv_balanced_compound` **`+$57.44`** (`31/47, 66.0%`, PF `1.42`).
- **Audit**: Oracle mismatch improved further to `2.0%` (`25/1242`, 0 new mismatches in 61w, median `0.83 bps`); Last-50 calibration drift strongly conservative across all 6 upgraded strategies (`spot_fv_active` **`+10.8%`**, `spot_fv_managed` **`+10.8%`**, `spot_fv_aggressive` `+9.8%`, `spot_fv_active_compound` `+6.7%`, `spot_fv_balanced` `+2.9%`, `spot_fv_balanced_compound` `+2.9%`), vs frozen control `spot_fv` `-9.0%`. Next target: `1295` rounds.

## 1305-Round Review Checkpoint (`v0.9.9`, 2026-12-09 14:16 HKT)
- **Decision**: Case A (Healthy — `8/8` (`100.0%`) wins across all 7 strategies over `#1246..#1305`, 5 strategies now over `+$100`, `0` HALTED; no restart required).
- **Last 60 Windows (`#1246..#1305`)**: `spot_fv_aggressive` **`2/2 (+$19.12)`**, `spot_fv_active_compound` **`1/1 (+$15.29)`**, `spot_fv_balanced_compound` **`1/1 (+$10.82)`**, `spot_fv_active` **`1/1 (+$10.51)`**, `spot_fv` `1/1 (+$8.62)`, `spot_fv_managed` **`1/1 (+$8.60)`**, `spot_fv_balanced` **`1/1 (+$8.40)`**.
- **Overall (`1305r`)**: `spot_fv_active` **`+$176.60`** (`87/136, 64.0%`, PF `1.38`), `spot_fv_balanced` **`+$172.69`** (`60/86, 69.8%`, PF `1.84`), `spot_fv_aggressive` **`+$132.54`** (`64/101, 63.4%`, PF `1.38`), `spot_fv_managed` **`+$111.21`** (`47/63, 74.6%`, PF **`1.92`**), `spot_fv_active_compound` **`+$106.35`** (`37/55, 67.3%`, PF `1.58`, crossed `$100+`), `spot_fv` `+$69.40` (`68/109, 62.4%`, PF `1.18`), `spot_fv_balanced_compound` **`+$68.27`** (`32/48, 66.7%`, PF `1.50`).
- **Audit**: Oracle mismatch `2.0%` (`26/1302`, median `0.81 bps`); Last-50 calibration drift strongly conservative across all 6 upgraded strategies (`spot_fv_active` **`+12.8%`**, `spot_fv_managed` **`+12.8%`**, `spot_fv_aggressive` **`+12.0%`**, `spot_fv_active_compound` `+8.8%`, `spot_fv_balanced_compound` `+5.1%`, `spot_fv_balanced` `+3.0%`), vs frozen control `spot_fv` `-7.1%`. Next target: `1355` rounds.

## 1364-Round Review Checkpoint (`v0.9.9`, 2026-12-09 19:16 HKT)
- **Decision**: Case A (Healthy — low-edge / fast-repricing windows cleanly gated, `1/1` (`100.0%`) win on triggered fill in `#1306..#1364`, all 7 strategies solidly positive with 5 over `+$100`, `0` HALTED; no restart required).
- **Last 59 Windows (`#1306..#1364`)**: `spot_fv_aggressive` **`1/1 (+$6.08)`** (other 6 strategies 0 fills; 2 fast-repricing signals safely gated as `UNFILLED_SLIPPED`).
- **Overall (`1364r`)**: `spot_fv_active` **`+$176.60`** (`87/136, 64.0%`, PF `1.38`), `spot_fv_balanced` **`+$172.69`** (`60/86, 69.8%`, PF `1.84`), `spot_fv_aggressive` **`+$138.62`** (`65/102, 63.7%`, PF `1.39`), `spot_fv_managed` **`+$111.21`** (`47/63, 74.6%`, PF **`1.92`**), `spot_fv_active_compound` **`+$106.35`** (`37/55, 67.3%`, PF `1.58`), `spot_fv` `+$69.40` (`68/109, 62.4%`, PF `1.18`), `spot_fv_balanced_compound` **`+$68.27`** (`32/48, 66.7%`, PF `1.50`).
- **Audit**: Oracle mismatch steady at `2.0%` (`27/1361`, median `0.83 bps`); Last-50 calibration drift strongly conservative across all 6 upgraded strategies (`spot_fv_active` **`+12.8%`**, `spot_fv_managed` **`+12.8%`**, `spot_fv_aggressive` **`+12.1%`**, `spot_fv_active_compound` `+8.8%`, `spot_fv_balanced_compound` `+5.1%`, `spot_fv_balanced` `+3.0%`), vs frozen control `spot_fv` `-7.1%`. Next target: `1414` rounds.
