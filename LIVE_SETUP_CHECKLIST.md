# Polymarket 實盤上線檢查清單（Phase 2）

> **重要提醒**：在任何策略於嚴格模擬模式（Paper Trading）累積至少 **100 輪以上（約 8–24 小時）** 並確認扣除手續費後為正淨利之前，請勿投入真實 USDC。**切勿將私鑰貼到聊天視窗或任何公開紀錄中。**

## 1. 確認地區合規性
- 請先確認您所在的司法管轄區允許存取與下單 Polymarket CLOB API（美國、英國及部分受限地區會被阻擋）。

## 2. 建立獨立的 Polygon 交易熱錢包
- **切勿使用主錢包或冷錢包**。請在 MetaMask / Rabby 等錢包工具新建一個專用地址。
- 僅轉入您願意承擔損失的小額預算：
  - **USDC.e（Polygon Bridged USDC）**：$\$100$–$\$200$（對應預設風控上限）。
  - **POL（原 MATIC）**：約 $\$2$–$\$5$ 作為鏈上授權（Approve）與結算贖回（Redeem）的 Gas 費。

## 3. 在本機安全設定 `.env`
1. 複製範本檔案：
   ```bash
   cp .env.example .env
   ```
2. 僅在本機編輯 `.env` 並填入：
   - `POLYMARKET_PRIVATE_KEY`：專用熱錢包私鑰（僅存放於本機 `.env`，已被 `.gitignore` 排除）。
   - `POLYMARKET_FUNDER`：錢包地址（若使用 EOA 直接交易，即為同一個熱錢包地址；若透過 Polymarket Proxy 錢包，請填入 Proxy 地址並調整 `POLYMARKET_SIGNATURE_TYPE`）。
   - `POLYMARKET_SIGNATURE_TYPE`：EOA 通常為 `0`，Magic/Email Proxy 為 `1`，Gnosis Safe Proxy 為 `2`。

## 4. 安裝實盤依賴並衍生 CLOB API 憑證
1. 安裝含 `py-clob-client` 的實盤套件群組：
   ```bash
   uv sync --extra live
   ```
2. 透過官方 `py-clob-client` 在本機衍生並驗證 CLOB L2 API Key / Secret / Passphrase，將產出的憑證填入 `.env` 對應欄位（`POLYMARKET_API_KEY`、`POLYMARKET_API_SECRET`、`POLYMARKET_API_PASSPHRASE`），並確認已對 Polymarket Exchange / Conditional Tokens 合約完成 USDC.e 與 CTF 授權（Allowance）。

## 5. 檢視模擬排行榜並挑選單一策略啟動實盤
1. 先查看三套策略的扣費後真實表現：
   ```bash
   uv run poly-btc5m report
   ```
2. 實盤模式強制一次只能執行**單一勝出策略**，請透過明確的 CLI 參數啟動（程式會再次提示真實資金警告並要求人工確認）：
   ```bash
   uv run poly-btc5m run --mode live --strategy maker_quote
   ```
3. 建議初期可先調低單場上限觀察 10–20 輪實際成交與手續費扣除是否正常：
   ```bash
   uv run poly-btc5m run --mode live --strategy maker_quote --max-per-window 5 --daily-loss-limit 15
   ```
