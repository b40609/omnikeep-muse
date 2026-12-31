# OmniKeep V5 私人草稿試裝

只供隔離試裝。請先從可信交接管道核對整包 SHA-256，再解開到空目錄。套件內的摘要用於檢查檔案一致性。禁止在既有空間或真實資料庫上測試。尚未驗證 Muse 跨帳戶隔離，請勿放入私人資料。

此包附 V5 畫面、Muse 全端專案與獨立 Linux 後端。Space 使用自己的資料庫、blob、搜尋和推論能力。新增連結和探索可能發送外部請求，試裝只用合成筆記。原件的體驗卡與 20 張批次封面未隨空白版分發。一般收藏仍由伺服器提供封面。請使用全新瀏覽器設定檔，避免沿用舊偏好。

## Linux 後端

在全新非 root 測試帳戶的私人 HOME、Python 3.12 以上及可建立 venv 的 Linux 執行。從解開目錄開始。一般試裝會下載鎖定依賴與 Chromium。離線試裝先將 WHEELS 環境變數設為相符的 Linux wheel 目錄絕對路徑，安裝器會核對依賴摘要，瀏覽器僅探測。兩種方式皆保留 linger 設定。有 systemd 使用者工作階段時安裝器會嘗試註冊抓取計時器。

```sh
set -eu
sha256sum --check SHA256SUMS
sha256sum --check installer.sha256
python3 -I omnikeep.pyz --version
if [ -n "${WHEELS:-}" ]; then
  python3 -I omnikeep.pyz install --no-enable-linger --wheels "$WHEELS"
else
  python3 -I omnikeep.pyz install --no-enable-linger
fi
cmp omnikeep.pyz "$HOME/.omnikeep-cli/omnikeep.pyz"
ok="$HOME/.omnikeep-cli/omnikeep"
"$ok" init
"$ok" blank
```

兩次都應回傳 `blank=true`、`tables=30`、`space_bound=false`。若不符請停止。此步只驗證後端，尚未建立連線。

## Muse 全端 Space

1. 只將 `space/` 的內容交給 Muse 全端 TypeScript 建置工具，保留相對路徑，專案根目錄應直接看到 `space.json`。勿將安裝包、契約或本機資料匯入用戶端。若工具會自動發布，或無法建立未分享、無協作者的私人草稿，停止。
2. 由平台分配新識別，勿以原 slug 更新驗收原件。此匯出使用 platformVersion 33。確認平台有提供 `package.json` 指向的 SDK 且符合鎖檔。由平台安裝依賴，依 journal 順序在新庫套用 0001 至 0003，再執行型別檢查、伺服器與用戶端建置。0002 會刪除範本表，切勿用在既有資料庫。SDK 限制手動建置時請停止，勿改內部旗標。
3. 首次開啟並重開，`getState({})` 應有空的 items、pendingSync 為 0、四個預設欄位與五個主題。`listSyncQueue({})` 應回空的 ops。確認沒有繼承歷史、附件、成員權限、連線與排程。比對平台列出的 action 和 `contract/ACTIONS.csv`。原始碼匯出 15 項，包括額外的維護操作 `repairCoversAndTags`，未經授權不要執行維護或確認同步。以 `contract/SCHEMAS.json` 核對請求與回應，`contract/FIELDS.csv` 的指標從各自的 schema 根節點開始。逐項以合成資料記錄呼叫者、成功、拒絕與回讀。
4. 本套件未自動綁定 VM。須另外驗證受控橋接、身分與授權範圍、待送重試、跨帳戶拒絕、撤權、重開及同筆回讀。缺少受控橋接或任一授權證據時維持未放行。禁止把後端暴露為公開服務。
