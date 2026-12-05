# Polymarket 5 分鐘 BTC Up/Down 自動交易機器人 (`poly-btc5m`)

這是一個專為 **Polymarket 5 分鐘 BTC Up/Down 二元市場**設計的模組化 Python 交易系統，支援先以 **100% 免金鑰的嚴格模擬交易（Paper Trading）** 讓三套策略在完全相同的即時盤口下同場競技，再由您手動檢視扣費後淨利並決定是否切換至實盤 USDC 交易。

## 預設同場競技的三套實盤級策略（v0.5）

- **三交易所 USD 中位數預言機**：同步串接 **Coinbase `BTC-USD`、Kraken `BTC/USD`、Bitstamp `btcusd`** 取即時中位數（並以 Coinbase + Kraken 1m K 線中位數錨定 `window_open`），排除單一交易所插針或延遲誤差，搭配 Binance 基差動態備援。

1. **`spot_fv`（核心主力：90s 暖身 + 偏離/滑價防護 + 四分之一凱利倉位）**
   - 僅於 `\$0.42–\$0.72` 區間、盤口點差 `<= \$0.05` 且淨優勢介於 `3.5%–14%`（防預言機偏離誤判）時進場，下單前先以真實盤口多檔深度（VWAP）重算滑價後優勢，並採四分之一凱利動態配比單筆金額。
2. **`spot_fv_strict`（高門檻單發對照組）**
   - 暖身 120 秒、限制 `\$0.45–\$0.72`、淨優勢 `4.5%–14%` 且漲跌幅 $\ge 0.10\%$、單輪最多只出 1 槍，同樣內建點差、滑價與凱利倉位防護。
3. **`late_sniper`（尾盤高勝率收斂策略）**
   - 專攻最後 90–12 秒，要求現貨與本輪 60s TWAP 同向且拉開開盤價 $\ge 0.05\%$、公允機率 $\ge 72\%$、盤口 `\$0.68–\$0.94` 且點差 `<= \$0.05`、經深度滑價檢查後單次進場收割。

> `report` 報表已內建 **Profit Factor（`PF`）** 與 **最大回撤（`MaxDD`）**，方便直接驗證是否達到 Phase 2 實盤門檻。

## 嚴格模擬撮合與風控規則

- **真實深度吃單（Taker IOC）**：依實際 Sorted CLOB Orderbook 逐層消耗深度計算成交均價與滑價，並動態套用 Polymarket 加密貨幣費率公式：
  $$\text{Fee} = \text{Shares} \times \text{rate} \times \left(p \cdot (1 - p)\right)^{\text{exponent}}$$
- **嚴格穿價成交（Maker Limit）**：不允許限價單直接跨越最佳賣價；只有當市場最佳賣價 $\le$ 掛單價，或即時成交紀錄（`last_trade_price`）實際穿價成交於 $\le$ 掛單價時才判定成交，手續費為 `0.0`。
- **預設風控護欄**：初始資金 $\$200$、單一 5 分鐘市場上限 $\$10$、單日虧損達 $\$25$ 自動觸發 Kill-Switch 停機、自動遵守最小下單股數（$\ge 5$ 股）與最小價格跳動（Tick Size）。

## 快速開始

```bash
# 1. 安裝依賴（開發與測試環境）
uv sync --extra dev

# 2. 檢查即時市場探索、CLOB 盤口與 BTC 報價連線
uv run poly-btc5m check-feeds

# 3. 啟動多策略同場模擬交易 + Rich 即時終端儀表板
uv run poly-btc5m run --mode paper

# 4. 查看 SQLite 歷史績效排行榜（可附加 --export-csv out.csv）
uv run poly-btc5m report

# 5. 比對 Polymarket 官方結算結果並修正任何異常結算
uv run poly-btc5m reconcile --db-path data/v03_paper.db
```

## 準備切換實盤？

請先讓模擬模式跑滿至少 100 輪以上並確認扣費後正報酬，再依照 [LIVE_SETUP_CHECKLIST.md](./LIVE_SETUP_CHECKLIST.md) 的步驟建立獨立熱錢包並以 `--mode live --strategy <單一勝出策略>` 啟動。
