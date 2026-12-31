# OmniKeep V5 與 RC5 私人綁定草稿

**已退出 Kit。** 這裡只保留本機轉接器回歸。新版打包與試裝請見 [Space Kit](../SPACE-KIT.md)。

轉接器從 fix26（`06ba15a`）延伸。此包搭配 RC5 整合候選版，請依 `installer.sha256` 核對實際後端。本草稿提供無畫面的 [JavaScript 轉接器](v5.mjs)、[私有程序呼叫](cli.mjs) 和後端 `space-call`。在空白暫存目錄執行的 [41 項操作](../contract/ACTIONS.csv) 都走過 JavaScript、Python 與 SQLite。核對 [213 欄](../contract/FIELDS.csv) 時，169 欄取自轉接回應，44 欄以 VM 內部記錄對帳。部署端仍需核對凍結 V5 的元件、動作輸入與回讀格式。

**以下名稱只適用於這份歷史轉接器。** 它不會自行取得平台身分、授權、背景執行能力或系統分享面板。請勿將舊操作或私人資料匯入測試。原生介面見 [Space action 清單](../native-contract/ACTIONS.csv)。

## 本機重跑

測試環境為 Python 3.14、Node.js 26，Node 需提供 `node:sqlite`。在已安裝 [Python 依賴](../requirements.txt) 的隔離環境，從解壓後的根目錄執行下列命令。輸出目錄必須尚未存在。

```sh
python -B -X utf8 muse/offline.py --out results
node --test muse/v5.test.mjs
```

從 Git 工作樹重跑時，切到 `build-integrated`，第一行改用 `python -B -X utf8 verify_space.py --out results`。原始 18 檔測試包只由歷史驗證器在記憶體內重建。

- `fields.csv` 逐欄記錄轉接路徑、觀察次數、型別、空值及 VM 內部欄位。欄位只出現一次仍會逐筆檢查其餘適用的物件。
- `actions.csv` 逐項列出操作、呼叫方式、輸入與回應型別、另行授權和成功次數。兩表原生欄均保留待驗。
- `e2e.json` 記錄後端包摘要與跨程序重開、滑卡補貨、回讀和確認中斷的結果。測試以合成 RSS 供應資料，不向平台或外部來源送件。宿主和 VM 資料庫在試驗結束時移除。分享和下載只驗資料，接收分享只驗合成網址。

## 接到可驗身的私人測試原件

在獲准的服務端或 agent 轉接層進行綁定。從平台權威資訊取得並獨立保存 `owner, instance, generation` 和 VM `status.sync_generation`，後者作為 `destination`。僅使用已確認屬於同一人的新私人原件及其私人測試庫。綁定變更時停止舊消費者，不得把舊佇列的目的地改成現值。CLI 的 `space_bound` 仍為 false，VM 單獨無法證明 Muse 已綁定。

```js
import { bindV5, editFrom, onCard } from './muse/v5.mjs'
import { vmCli } from './muse/cli.mjs'

// 同一私人 VM 的 Node 宿主可用本機程序。跨環境時由獲授權的宿主實作 call。
const call = vmCli(pythonExecutable, ['-B', '-X', 'utf8', packagePath])
const v5 = bindV5({ host, binding, call, authorize, report })
v5.start() // 立即取件，之後每 15 秒巡查，enqueue 會主動喚醒
await v5.refill({ limit: 10 })
await v5.discover('github')

// 保留定版的可見判準和手勢。使用實際顯示的卡片與同批 basis。
await v5.enqueue('exposure', card.id, onCard(card, 'exposure'))
await v5.enqueue('swipe_like', card.id, onCard(card, 'swipe_like', basis[card.id]))
const { detail } = await v5.request('detail', savedItemId)
await v5.enqueue('note', detail.id, editFrom(detail, editedText))
await v5.stop() // 卸載或換機前等本輪結束，尚未取件者留在持久佇列
```

`host` 必須把下列呼叫接到該測試原件。最後一個參數 `pin` 是受信任端保存的綁定。每次讀寫都要由宿主在操作當下驗明，防止查驗後切換帳戶。任何無法精確對應的操作都應回錯並保留待送。可用 [SQLite 試驗宿主](local-host.mjs) 查看呼叫形狀，該檔只供隔離測試。

| 方法 | 必要行為 |
|---|---|
| `identity()` | 回傳 owner、instance、generation、private、original、collaborators、readable、writable。須為私人原件、無協作者、同一擁有者。唯讀可查已授權原稿，禁止送件及確認 |
| `enqueue(row,pin)` | 持久且不可改寫，成功回相同 id。同 ID 不同內容必須拒絕。介面以已排隊和 VM 已套用分別處理 |
| `listsyncqueue({cursor,limit},pin)` | 回 `{items,next}`，起訖游標為 null。分頁依穩定位置，已確認前頁不會跳過後頁。第一筆失敗仍可處理後面獨立操作 |
| `importDeck(deck,pin)`、`readDeck(batch_id,pin)` | 依批次冪等匯入可滑清單，回讀實際儲存的同批卡組。重試要能撤下失效卡片，空批不可清空其他批。不可用一般收藏寫入代替，不可自動產生曝光或回寫佇列 |
| `remaining(pin)` | 回傳仍可滑的卡片陣列。滑卡或收藏後剩餘至多 1 張時，排入下一批並排除手上卡片。可用 `lowWater` 調整 |
| `applyResult(row,result,pin)`、`readResult(id,pin)` | 原子保存該操作回執和對應投影，不得倒退書庫版本。回傳新結果的完整回讀值。卡組另由 importDeck 寫入，result 只帶批次及編輯基準 |
| `marksynced(row,pin)` | 比對原件後只確認這筆，回 `{id,synced:true}`。禁止按最大號清隊。回讀錯誤、中斷和未完成回饋均保留原操作，失敗原稿須本人查閱並明示確認 |

### 轉接資料

- `call(row,granted)` 在私人 VM 內用標準輸入傳一個 UTF-8 JSON 物件給 `omnikeep space-call`。成功回相同的 `id, op, itemId, createdAtMs, destination` 和 `data`。錯誤走 stderr 並回非零。沒有對外 HTTP 服務。只有 agent 能存取 Space action 的宿主需要由 agent 提供上述方法。獨立部署 VM 並不會啟動跨端同步。
- `row` 另有 `payload`，可以是物件或 JSON 字串。無項目時 `itemId=null`。ID 可用非負安全整數或非空字串，重送保留原 ID、操作時間、內容及目的地。歷史五欄匯出缺少世代與編輯基準，不能直接重播。
- `authorize(row,pin)` 預設拒絕。只在可信端核對單次操作後回 true，才由程序加 `--grant`。涵蓋訂閱與恢復、到期來源補貨、明示偏好匯入、失敗原稿查閱及確認、分享與檔案。不得依資料列的旗標批准。分享只準備標題和網址，下載僅回授權內容。
- `deck` 從現有庫存取得可滑卡片，`tick` 先檢查到期授權來源再取卡，兩者和 `discovery_request` 都走 importDeck。探索沿用工作租約，限既有授權訂閱和自己的書庫，每次最多兩張。無合格項目時回空陣列，不會自動向陌生平台搜尋。不可把收到 pending 回執視為已產卡。
- 編輯用開啟當下的 `base_rev, base_event`。離線相依件使用 `base_rev, after`，其中 after 是直接前件的佇列 ID。已存卡綁定同批 `basis[card.id]`，候選用 `batch_id, candidate_revision`。撤回候選帶 target，撤回書庫訊號用 value，均須保存原訊號 ID。主題更新用明確的 `value={set,remove}`，不從舊 themes 陣列推定權重。
- `request('changes', null, {after, sync_generation})` 可反向讀更新。套用完成後才存 next。目的地不符時重新核對實例與完整快照。詳情、原稿與附件按需查閱，禁止寫入共用日誌。

### 原生驗收

用獲准的空白私人測試原件，核對每個實際動作的呼叫者、參數、錯誤及回讀。先存合成筆記並關閉重開，再做一筆探索，從真正的滑卡佇列讀到同批 ID，顯示後送曝光，收藏後核對同 ID 書庫版本。分別中斷匯入回讀和逐筆確認。確認重開不重複計分、不漏件。最後核對停用 agent、平台額度中斷、換機、系統分享及下載。只記去識別的鍵、型別與計數。缺乏平台證據時保留待驗。
