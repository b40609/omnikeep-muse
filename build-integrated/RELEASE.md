# Linux 後端 RC5 預覽版

[後端版本](VERSION)為 `0.1.0-rc.5`。請先看[安裝與試存](../README.md#安裝與試存)與[抓取限制](CAPTURE.md)。社群來源可能只能保留預覽。

## 建置與安裝

從本目錄執行。產物不進 Git。用可信來源取得整包 SHA-256，比對後才執行。包內清冊供檢查檔案一致性，不能證明發行者身分。

```sh
pkgdir="$(mktemp -d)"
python3 bundle.py "$pkgdir/omnikeep.pyz"
python3 bundle.py --check "$pkgdir/omnikeep.pyz"
(cd "$pkgdir" && sha256sum --check -) < installer.sha256
python3 -I "$pkgdir/omnikeep.pyz" --version
python3 -I "$pkgdir/omnikeep.pyz" --help
python3 -I "$pkgdir/omnikeep.pyz" install --help
```

安裝前可直接用 `--help` 或 `-h` 查看管理指令，用 `install --help` 查詢安裝選項。這三種用法只需 Python 標準函式庫。完成安裝後用 `"$HOME/.omnikeep-cli/omnikeep" --help` 查閱完整命令。

本機候選包含[私人綁定轉接器](muse/README.md)的 `space-call`、社群預覽和公開字幕。請核對[安裝包固定摘要](installer.sha256)與 [YouTube 頻道補貨驗收](proof/rc5-youtube-handle-20261231/README.md)。一般安裝會下載鎖定的 Python 套件和 Chromium headless shell，離線 wheel 模式只探測已安裝的瀏覽器。

首次安裝在同一檔案系統的私人暫存目錄建置。建立虛擬環境、安裝相依套件或啟動檢查失敗時，會清理暫存目錄，可排除原因後重跑。即使在建置期間出現同名目錄也不會覆蓋。若遭強制終止，可能留下 `.omnikeep-install-*`。既有安裝及 VM 均不會被自動刪除。若只是 `browser=false`，可補齊系統程式庫後執行下列命令。第一行只探測，第二行會嘗試下載。

```sh
python3 -I "$pkgdir/omnikeep.pyz" repair-browser --probe-only
python3 -I "$pkgdir/omnikeep.pyz" repair-browser
```

初始化空庫有 30 表。訂閱排程預設關閉，抓取計時器則會嘗試註冊。**首次安裝預設嘗試開啟目前登入帳戶的 linger，影響該帳戶所有使用者服務。** 若要保留原設定，請在下方第一行改用 `install --no-enable-linger`。詳見[登出後抓取](#登出後抓取)。

```sh
python3 -I "$pkgdir/omnikeep.pyz" install
ok="$HOME/.omnikeep-cli/omnikeep"
"$ok" init
"$ok" blank
printf '%s\n' 'https://example.org/one' | "$ok" save
destination=$("$ok" status | python3 -c 'import json,sys; print(json.load(sys.stdin)["sync_generation"])')
printf '%s\n' '{"request_id":"inbox-2","url":"https://example.org/two","title":"第二篇"}' | "$ok" receive --destination "$destination" --defer
"$ok" recover
"$ok" status
"$ok" library
```

`save` 與 `add` 供本機手動收藏，去除首尾空白後，路徑中的中文與其 UTF-8 百分比編碼共用一筆回執，保留第一次貼入的原址。`%2F` 與 `/`、HTTP 與 HTTPS、不同查詢字串或片段仍分列。`receive` 收 UTF-8 JSON，必填 `request_id` 和 `url`，可帶 `title`、`note`。外部輸入的網址仍不得含空白。不同請求 ID 可存同網址。省略 `--defer` 會立即派送，成功回應含 `item_id`、`event_id`、`seq`、`rev` 和事件摘要。若原件已刪除，重播回 `deleted`，應停止重試。收件不接受身分欄位。原網址與抓取工作一同提交，回讀後由獨立程序取得內容。請分別查看 `status.capture` 和 `detail ITEM_ID`，重送時抓取進度可能已變。只在本人終端使用 `library`，輸出含私人資料。

若首次 `init` 因空間不足等原因中斷，部分目錄可能已存在。先停止排程與收件，保留整個 `~/.omnikeep-vm` 並核對 `status`。若狀態不明，請勿刪除、覆蓋或重複初始化。使用新測試帳戶重試，已有可信備份時按[還原流程](#備份與換機)處理。

建立待送時，從已核對的帳戶與實例取得一次 `status.sync_generation`，同原請求一起保存。切換帳戶時暫停原佇列，回執也要分開。重連時先比對目前目的地，僅在一致時傳送，指令使用原先保存的值。不可在重試時重新填入目前世代，亦不可改走 `save`。目的地只供核對，不能取代登入驗證。

`status.waiting` 是核心收件匣中等待前件的數量。`status.pending.total` 按轉接意圖去重，分列 `waiting_dependency`、`pending_dispatch`、`pending_receipt`、`pending_reflection` 和 `authorization_required`。兩層計數可能重疊。`pending` 可查意圖 ID、階段與前件，不列出草稿內文。

中斷後不必找回原輸入，執行 `recover` 即可補送。`pending` 和 `recover` 各自每頁最多 100 筆。有 `next_row` 時，在相同指令加上 `--after-row 數字` 查下一頁。前件或曝光補齊後從頭再跑一輪。`recover` 不重新授權訂閱，`resume SOURCE_ID` 專供恢復訂閱。

同一批次的同一張卡只能曝光一次。不同意圖 ID 重複曝光會以 `already_exposed` 拒收，列入 `failures`，同頁其他待送繼續處理。尚未收到曝光時，回饋留在 `pending_reflection`。收到曝光後執行 `recover`，觀測時間早於曝光的回饋會以 `before_exposure` 結案，時間相同仍可套用。撤回目標失效（`inactive_signal`）也會停止重試。

帶 `batch_id` 取消加星時，請附原加星回執的 `signal_id` 作為 `target`。漏填時回饋會以 `target_required_or_unexpected` 結案。觀測時間早於批次建立時間時，回饋會以 `not_planned` 結案。這兩種情形也會列入 `failures`，包含舊版已留下的回執。

`failures` 中的 `refused` 可用 `ack-failure` 確認。若原結果是 `status=applied` 且 `reflection` 列出上述原因，只有推薦回饋未計入。請保留書庫回執，勿重送書庫操作。若送出前就查無批次或卡片，原結果會直接回 `status=refused, reason=not_planned`，書庫沒有套用。候選卡的 `signal` 只涉及回饋。

### 離線編輯與取回原稿

補送完仍要查看 `status.unresolved_failures`。即使 `pending.total` 已歸零，遭刪除、衝突、拒收或前件失敗的原稿仍會留在 `failures`。**只在本人的私人終端查閱**，輸出含標題、筆記等原文，請勿寫進共用日誌。

```sh
"$ok" status
"$ok" failures
"$ok" failures --after-row 100     # 僅在有下一頁時，將 100 換成上一頁的 next_row
"$ok" ack-failure INTENT_ID --confirm
```

每頁最多 100 筆。`original` 是當初的請求，同欄位衝突時 `authority` 是當時另一方的操作和值。先另存原稿或比對後以新 ID 送出修訂，再用原本的 `intent_id` 確認。確認只從待處理清單移除，不會覆寫書庫、重送、解決筆記衝突或刪除原回執。再次提交相同 ID 和相同內容仍會取得原結果。

Python 呼叫端請將目的地與編輯畫面一同保存。以同一次 `vm.read("detail", id=item)` 的 `rev_seq` 和 `base_event` 作為編輯的 `base_rev` 和 `base_event`。若前一筆操作尚無回執，依序呼叫 `vm.enqueue(intent, destination=原目的地)`，同項目的下一筆可用 `after_intent` 指向前件 ID，版本填前件的 `base_rev + 1`，省略摘要。補送會逐筆核對實際回執。同一版本的獨立操作可共用原基準。

若筆記衝突，補送會保留原稿，繼續處理同一條佇列中不依賴筆記的加標籤、加星等操作。兩端寫入相同的筆記、標題、星號、封存狀態，或對同一標籤做相同操作，均回覆成功。已讀與讀完可以合併，補送時保留較高進度。100% 仍須明確送出讀完。不同值、相反的標籤操作、刪除與復原仍須比對版本。

## 登出後抓取

在 Linux 登入帳戶的實際家目錄安裝時，安裝器會檢查 `omnikeep-capture.timer` 已啟用且正在運作，才查詢目前 UID 的 `Linger`。首次安裝若查到 `no`，預設用 `loginctl --no-ask-password enable-linger` 指定本人 UID，再回讀狀態。沒有互動式提權。使用 `--no-enable-linger` 或升級既有 RC5 時只查詢，不變更 linger。退回舊版也不會關閉它。

- `capture_timer=true` 且 `linger=yes` 時，`capture_after_logout` 才為真。訂閱排程的 `timer_enabled` 仍預設關閉。
- 計時器未通過檢查時，`linger=unchecked`。請先在該帳戶登入後執行 `systemctl --user status omnikeep-capture.timer`。沒有使用者服務時，收件仍會嘗試直接喚醒背景程序。
- `linger=no` 或 `unknown` 表示未開啟或無法確認。若要登出後繼續執行，請依 `capture_warning` 的 UID 請管理員啟用，再用 `loginctl show-user "$(id -u)" --property=Linger --value` 確認結果為 `yes`。

[systemd 的 linger](https://man7.org/linux/man-pages/man1/loginctl.1.html) 讓帳戶的服務管理器在開機時啟動、登出後保留。若確認同帳戶其他服務也不需要此設定，可用 `loginctl disable-linger "$(id -u)"` 恢復關閉。WSL 執行個體關閉、主機關機或服務失敗時，工作仍可能停在佇列中。

## 升級與退回

**僅限獨立測試帳戶。** 本草稿以完整套件摘要識別原始 RC4 和 RC4 修正版，兩版都已在 Linux 登入帳戶實測往返與失敗復原。請使用上方建置且已核對的外部 RC5 安裝包。不要用舊安裝器。先暫停收件、補貨和計時器，在原帳戶備份並另存 `local.json`、內容摘要及原安裝包。請先完成進行中的還原或換機。確認是可寫的原庫後再執行。

```sh
ok="$HOME/.omnikeep-cli/omnikeep"
"$ok" backup "$HOME/before-rc5.okvm"
python3 -I "$pkgdir/omnikeep.pyz" upgrade
"$ok" status
"$ok" pending
```

保存回應的 `previous_sha256` 和 `previous_runtime`。跨版切換會重建套件環境，保留舊目錄，需預留磁碟空間。離線時可在升級或退回指令末尾加 `--wheels 目錄`。從 RC4 升級時，程序持有 VM 鎖，在同一筆 SQLite 交易建立兩張空表並切換執行環境。收藏、回執、原目的地和待送不變。既有連結不會補抓，新收件和實際補送的收藏才會排程。跨版切換若中斷，先保持收件暫停，使用相同外部安裝包重跑原命令。請勿手動刪除 `.schema-pending` 或替換資料庫。

**從 fix26 或 live8b 升到本版** 相依套件、資料表與服務檔均未變更。新貼入的 X 連結可能將數字貼文 ID 傳至 FxEmbed。先前已停止的連結不會補抓，重貼只會重播原回執。退回時保留已取得的標題和封面，舊版會把媒體圖與文字卡分別顯示為 `og` 和 `screenshot`。

**從 fix25 升到 fix26** 請使用外部 fix26 安裝包。相依套件、資料表與服務檔均未變更。升級不會合併已重複的舊收藏、重新抓取舊連結或清除既有摘要。退回前請暫停使用新版查詢參數、轉址和 YouTube `@handle` 的訂閱。fix25 可能拒收這些來源，也可能把限讀試閱誤存成全文。

**從 fix23 升到 fix24** 請使用外部 fix24 安裝包。相依套件、資料表和服務檔均未變更。新規則適用於後續擷取與補貨，不會回填舊收藏或重啟已停止的工作。退回 fix23 後，部分訂閱簡介可能再次導致標題被清空，公開技術文、帶作者簡介或推薦卡的文章也可能被拒收或只存到節錄。

**從 fix22 升到 fix23** 請使用外部 fix23 安裝包。相依套件、資料表和服務檔均未變更。已存的收藏維持原狀，先前被拒收的標題與節錄不會自動補回，已停止的擷取也不會自動重試。退回 fix22 後，部分訂閱候選收藏時可能只剩網址，技術文章、帶封面或推薦卡的網頁和含日期的電子報連結也可能再次擷取失敗。

**從 fix21 升到 fix22** 請使用外部 fix22 安裝包。相依套件、資料表和服務檔均未變更。升級不會改寫舊收藏或重試已停止的工作。退回 fix21 後，部分技術節錄可能在補貨或收藏時被拒絕，帶分類連結或作者欄的推薦卡可能阻止擷取，部分 Medium 和電子報連結也可能無法核對。

**從 fix20 升到 fix21** 請使用外部 fix21 安裝包。相依套件、資料表和服務檔均未變更。新判斷只影響後續擷取與補貨，不會自動重抓已停止的工作或改寫舊收藏。退回 fix20 後，技術摘要可能再度被清空，含推薦卡或外置標題與封面圖的主文可能無法辨識，Medium RSS 的文章連結也可能無法通過網址核對。

**從 fix19 升到 fix20** 請使用外部 fix20 安裝包。相依套件、資料表和服務檔均未變更。修正適用於後續擷取與補貨，既有收藏不會自動重抓或改寫。退回 fix19 後，部分部落格的推薦卡可能再次取代正文，公開技術文章及訂閱節錄也可能被誤判限讀。

**從 fix18 升到 fix19** 請使用外部 fix19 安裝包。相依套件、資料表和服務檔均未變更。更新只影響後續擷取，既有收藏的正文與摘要不會自動更正。退回 fix18 後，部分部落格和縮圖推薦卡可能再度取代正文，含麵包屑、中英三段標題或登入操作說明的公開文章也可能無法完整擷取。

**從 fix17 升到 fix18** 請使用外部 fix18 安裝包。相依套件、資料表和服務檔均未變更。更新只影響後續擷取，不會自動更正先前誤存的正文、摘要或來源。退回 fix17 後，含推薦卡的文章可能再次存錯正文，指定的 WordPress 條目也可能只憑欄目名通過核對。

**從 fix16 升到 fix17** 請使用外部 fix17 安裝包。相依套件、資料表和服務檔均未變更。更新只影響後續抓取和補貨，先前誤綁的文章和已收進候選清單的條目不會自動更正。退回 fix16 會恢復舊的標題與轉址判斷，建議先暫停會轉址的分類、標籤和語言訂閱。

**從 fix15 升到 fix16** 請使用外部 fix16 安裝包。相依套件、資料表和服務檔均未變更。更新只影響後續抓取，不會自動補回舊收藏缺少的發布日期。退回 fix15 前，請先用 `pause SOURCE_ID` 暫停 `tag` 含百分比編碼的來源。舊版可顯示訂閱狀態，但無法驗證這類網址。

**從 fix14 升到 fix15** 請使用外部 fix15 安裝包。相依套件、資料表和服務檔均未變更，已停止的工作不會自動重抓。退回 fix14 前，請先用 `pause SOURCE_ID` 暫停帶有 `tag` 或 `format=atom` 的來源。舊版可讀取訂閱狀態，但無法驗證這些補貨網址。退回也會恢復舊版的限讀判斷，包含本輪修正的站名誤判。

**從 fix13 升到 fix14** 請使用外部 fix14 安裝包。相依套件、資料表和服務檔均未變更。已停止的工作不會自動重抓。退回 fix13 後，舊版仍保留已存的原文，後續抓取會恢復舊版的限讀、標題、轉址與 Feed 主機判斷。

**從 fix12 升到 fix13** 請使用外部 fix13 安裝包。相依套件、資料表和服務檔均未變更。升級不會自動重抓先前已停止的工作。退回 fix12 時，先前保存的內容仍在，後續抓取會恢復舊版的限讀、標題與 Feed 判斷。

**從 fix11 升到 fix12** 請使用外部 fix12 安裝包。相依套件、資料表和服務檔保持不變。舊版因 `wrong_format` 停用的來源不會自動重新啟用。確認格式正確且來源恢復後，可用 `resume SOURCE_ID` 重啟。退回 fix11 後，舊版遇到格式不符會再次停用來源，也無法跟隨新增的 `rss.` 和 `feed.` 別名轉址。

退回 fix10 前請暫停含 `lang`、`cat`、`max-results` 或 `alt=atom` 的訂閱，舊版無法驗證這些網址。使用下方的 `rollback` 指令和升級回應的 `previous_sha256`。已停止的抓取工作與已停用的訂閱維持原狀。舊收藏網址不會批次改寫，若舊網址含零寬空白，請重新貼上乾淨的網址。若要退回 fix7，請先暫停帶有 `format=rss`、`format=xml` 或 `alt=rss` 的訂閱。

從 fix4 升級需另備 `brotli==1.2.1`。安裝器核對兩版相依套件清單的 SHA-256 與所有計時器、服務檔，重建執行環境並保留第 2 版資料表及抓取待件。其他未知的相依套件變更仍會被拒絕。

**退回 RC4 只接受可完整保留資料的狀態。** 一旦 `captures` 或 `capture_sites` 有資料，退回會回報 `RC4 rollback blocked: capture data` 並保留 RC5。原始 RC4 遇到相依待送或未確認的終端回饋也會拒絕退回。請保留目前的庫，勿刪表。

使用安裝時的登入帳戶與相同的 systemd 使用者設定目錄，將升級時記下的摘要填入下列指令。`XDG_CONFIG_HOME` 只接受絕對路徑，未設定或使用相對路徑時會查找 `~/.config/systemd/user`。資料檢查通過後，安裝器會在切換前自動停止並停用已連結的 `omnikeep-capture.timer` 和 `omnikeep-capture.service`，不變更訂閱排程。

若已有連結但登入工作階段無法操作使用者服務，安裝器會保留 RC5。請確認 `systemctl --user` 可用後重試。停用或切換失敗時，安裝器會嘗試重新啟用原先已啟用的計時器。若收到 `could not restore RC5 capture timer`，請用 `systemctl --user status omnikeep-capture.timer` 檢查，修復連結及權限後再啟用。

```sh
read -r PREVIOUS_SHA256
python3 -I "$pkgdir/omnikeep.pyz" rollback --sha256 "$PREVIOUS_SHA256"
"$ok" status
```

**匯入 RC4 的第 1 版 .okvm 備份**時，使用全新 HOME 和下方[還原流程](#備份與換機)。以原快照的內容摘要驗證和啟用，轉換後再匯出為第 2 版，摘要會改變。匯入不合併已有資料，啟用會產生新世代。


## 訂閱與排程

`subscribe` 明示同意向該來源定期發送公開 HTTPS 請求。只支援直接連線，來源不通、停用或超額時看 `status`。可用 `pause SOURCE_ID` 停用，重新確認後用 `resume SOURCE_ID`。補貨不開啟文章連結，不自動收藏。

補貨與網頁抓取共用 HTTPS 位址驗證、雙棧連線備援和受限解壓。訂閱源 XML 每次保留的額度最多 1 MiB，傳輸量或解壓量達到額度即拒收。已收妥的回應以兩者的較大值計入每日額度。RSS、Atom 個別條目缺少連結、連結不合法或 ID 過長時，累計於 `blocked`，其他有效條目照常入庫。RSS 可用有效的永久網址 GUID 補足缺少的連結，普通識別碼與附件均不能代替文章網址。相同 ID 內容衝突、頻道或儲存庫身分不符仍會拒收整批。

補貨只對標題套用整頁登入或錯誤標籤判斷。含 404 或 CAPTCHA 的完整教學標題、以登入操作開頭的部署說明可保留 Q2。明確要求登入後閱讀或通過驗證的提示仍使條目降為 Q0。判讀原則見[抓取規則](CAPTURE.md#來源封面與授權)。

GitHub Releases 可貼 `owner/repo`、儲存庫網址（可有 `www.` 或 `.git` 結尾）、`/releases` 網頁或 `/releases.atom` 網址。YouTube 頻道可貼頻道 ID 或 `https://youtube.com/channel/頻道ID`，可有 `www.`、`m.` 或尾斜線。指向同一來源的輸入共用訂閱 ID。

也可貼 `https://www.youtube.com/@handle`。目前接受 3 至 30 個 ASCII 英數、底線、連字號或點號，首尾不能是點號或連字號。首次補貨以一次 HTTPS 請求辨識公開頻道，單次預留最多 4 MiB，傳輸量和解壓量都必須低於預留額度。即使頻道頁標示 `no-store`，仍可在記憶體中核對公開識別資料，不保存 HTML 或網頁驗證標頭。訂閱源 XML 仍拒收 `no-store` 回應。

只有 `head` 或 `body` 直接子元素中的唯一原生 RSS 連結與頻道 ID 或頻道永久網址相符，且其他識別宣告沒有衝突，才會記為 `resolved`，綁定該 ID 並另排一次補貨。兩次請求共用每站每日 8 MiB 和全域每日 32 MiB 的額度。資料不符會以 `wrong_channel` 暫停，若頻道已另外訂閱則以 `duplicate_channel` 暫停新來源。無法解析時可直接貼頻道 ID。

RSS、Atom 的 HTTPS 網址可省略查詢字串。貼入預設埠的 HTTP 網址會先改為 HTTPS，只發出 HTTPS 請求。格式可選 `feed=rss`、`feed=rss2`、`feed=atom`、`format=rss`、`format=rss2`、`format=atom`、`format=xml`、`alt=rss`、`alt=atom`、`type=rss`、`type=atom` 其中一項。`feed` 可搭配正整數分類 `cat` 或單一標籤 `tag`（總長 1 至 100 個字元，各段可含字母、數字、底線或連字號，段間可用單一點號，末尾可帶一或兩個 `%2B`，例如 `node.js` 或 `c%2B%2B`），`alt` 可搭配 1 至 500 的 `max-results`。WordPress `/feed` 與 `/feed/` 可直接帶 `cat` 或 `tag`，不用重複指定 `feed`。語言代碼 `lang` 可單獨使用或搭配上述參數。`tag` 可直接使用中文或瀏覽器複製的 UTF-8 百分比編碼，例如 `tag=%E6%8A%80%E8%A1%93`。只解碼一次來驗證標籤，訂閱 ID 仍使用原始查詢字串，更正格式時請貼相同網址。`https://hnrss.org/frontpage` 和 `https://hnrss.org/newest` 可單獨使用一到六位的正整數 `points`。拒收未知欄位、重複參數及編碼後的分隔符。含 `&` 的網址請加引號，例如 `"$ok" subscribe rss 'https://blog.example.org/?feed=rss2&cat=5'`。

訂閱補貨與直接收藏共用解碼規則。有 BOM 時交由 XML 解析器判讀。沒有 BOM 時優先採用 XML 的編碼宣告，未宣告才參考 HTTP 標頭。可辨識 Big5、CP950、GBK、GB2312、GB18030、Shift_JIS、Windows-1252 和 ISO-8859-1。嚴格解碼後再檢查 XML，仍拒收 DTD 和外部實體。損壞的 XML 按 `parse_error` 退避。

- 首次成功補貨前，可對已啟用且沒有執行中工作的來源，用原網址重新執行 `subscribe` 更正 RSS 或 Atom 格式。即使曾遇到 503、限流、解析錯誤或轉址失敗，也會保留訂閱 ID、已用額度、失敗次數和重試排程。若上次工作中斷，租約到期即可更正。舊請求的次數與預留流量仍計入當日額度，遲到的回應不會寫入。手動暫停的來源須先 `resume`。首次因 `wrong_format` 自動停用時，更正格式會重新啟用並立即排程。曾成功補貨的來源不能改選格式。
- 從未成功的訂閱遇到格式不符時會停用。曾成功補貨的來源若暫時回傳 XHTML 維護頁，`status` 會顯示 `wrong_format` 和 `active=true`。系統保留原條目和驗證標頭，從 1 分鐘起逐次延長重試間隔。來源恢復後會繼續補貨。
- 新訂閱、更正 `wrong_format`、恢復訂閱與待產生的摘要均可立即領取，系統時間微幅回撥不影響這些工作。已排定的重試、進行中的租約和來源額度仍有效。

RSS、Atom 最多跟隨一次轉址。302 僅可在 HTTPS 上增減一層 `www.`，路徑和查詢需完全相同。以下規則適用於 301 或 308。即使主機相同，轉址也必須保留查詢參數、順序和數值。比較時允許中文字與對應的 UTF-8 百分比編碼互換，跳脫碼的十六進位字母不分大小寫。WordPress 有兩種例外。未加篩選條件的 `/?feed=rss`、`/?feed=rss2` 可轉至 `/feed/`，`/?feed=atom` 可轉至 `/feed/atom/`。訂閱格式必須相符。

同主機可更換路徑。根域與對應的 `www.`、`feed.`、`feeds.`、`rss.` 間轉址時，若不符合上述 WordPress 規則，路徑須相同或僅在同一目錄內互換 `rss`、`feed`、`atom`、`feed.xml`、`rss.xml`、`atom.xml`、`index.xml`。另允許根域的上述檔名搬到 `feeds.` 的 `/blog/` 目錄，檔名須相同且兩端均無查詢參數。路徑可相差單一尾斜線或上述編碼差異。兩端均須通過原生訂閱規則。

第二次請求前重新核對授權、租約與每日額度。兩次請求分別計數，根域和對應的 `www.`、`feed.`、`feeds.`、`rss.` 共用每日次數與流量額度。保留原訂閱網址，依新網址解析相對連結，不跨網址共用 ETag 或 Last-Modified。跨站、降級、其他臨時或連續轉址及 GitHub、YouTube 專用來源的轉址不跟隨，原訂閱依退避時間再試。

```sh
"$ok" subscribe rss https://feeds.bbci.co.uk/news/technology/rss.xml
"$ok" subscribe atom https://blog.rust-lang.org/feed.xml
"$ok" subscribe github-releases psf/requests
"$ok" subscribe youtube-channel UC_x5XG1OV2P6uZZ5FSM9Ttw
"$ok" refill
"$ok" status
```

僅在有使用者 systemd 的測試 VM 明示啟用。每五分鐘檢查到期項目，每次最多十個，成功來源預設 30 分鐘後再查。未提供使用者 systemd 時，可由宿主排程執行相同的 `refill`。停用計時器用 `systemctl --user disable --now omnikeep-refill.timer`。

```sh
systemctl --user link "$HOME/.omnikeep-cli/omnikeep-refill.service" "$HOME/.omnikeep-cli/omnikeep-refill.timer"
systemctl --user daemon-reload
systemctl --user enable --now omnikeep-refill.timer
systemctl --user list-timers omnikeep-refill.timer
```

## 備份與換機

日常備份用 `"$ok" backup /私人目錄/library.okvm`，舊機會繼續收件。**RC5 換機請用 `handoff`**。先停止舊機收件與補貨，保留平台待送資料。如需立即停止抓取工作，可用 `systemctl --user stop omnikeep-capture.timer omnikeep-capture.service` 暫停已註冊的服務。在舊機執行一次。

```sh
"$ok" handoff /私人目錄/library.okvm
```

指令拒絕覆蓋既有檔案。舊機在同一筆交易內停用寫入並擷取切點，提交後才發布備份。`status.handoff_id` 會顯示本次換機編號。舊機可查 `status`、`library`、`pending`、`failures`，也可再次 `backup`。收件、補送、確認原稿（`ack-failure`）、訂閱修改和補貨會回 `handoff_read_only`，包括已發出請求的補貨結果。

交接不會更動計時器設定。舊機的 `capture-worker` 再次被喚醒時會核對凍結狀態，回傳 `idle=true` 和 `reason=handoff_read_only`，以狀態碼 0 結束。取消換機後可繼續處理待件。若曾手動停掉計時器，確認恢復使用舊機後可執行 `systemctl --user start omnikeep-capture.timer`。

若中斷或未收到回應，先查舊機 `status`。若 `handoff_id` 為 `null`，舊機仍可寫入，請換新檔名重做 `handoff`。若有編號，舊機已停用，可用 `backup` 重新匯出。凍結後若授權到期、撤回或變更，會在記憶體副本移除受限內容，原庫維持唯讀。重新匯出的切點和摘要可能改變，請使用新檔配對的新摘要。取消換機時，清除失效內容與恢復寫入一同提交。已帶出的舊備份無法遠端撤回。

換機會取消未到期的抓取和摘要租約，退還當次預扣次數，舊程序不能寫回。一般備份仍保留原機租約，還原副本啟用時才釋放。原有重試時間與站點冷卻仍有效。備份與暫存檔均為明文。請勿使用殘留的 `.omnikeep-handoff-*`。WSL 請在 Linux 私人檔案系統操作，避免直接使用 `/mnt/c`，以確保私人權限與原子更名可用。

備份會先寫入私人暫存目錄，落盤後讀回逐位元核對，才以不覆蓋方式發布。寫入失敗或讀回不符時可用原檔名重試。程序遭強制終止可能留下含明文的 `.omnikeep-backup-*/snapshot.part`。切勿把暫存檔當成備份。若最終檔名已存在，先核對檔案再決定是否改用新檔名。

將備份與原機 `~/.omnikeep-vm/local.json` 經私人管道帶出 VM，另外保管回應中的 `sha256`。此值為內容摘要，與整檔雜湊不同。檔案須由本人持有，身分檔權限 0600。只還原可信備份。身分檔用於比對原安裝，不能驗證 Muse 帳戶。

在另一個全新 HOME 安裝程式，**略過 init**。將 `SNAPSHOT_SHA256` 設為另存的內容摘要，切換到備份及身分檔所在的私人目錄，再依序執行。核對來源、摘要與權限後才啟用。啟用後保留原訂閱狀態，補貨排程另行啟用。驗證切點時請暫停新機抓取計時器，並留意仍在執行的工作。切點後事件和 Space 專有待送不在備份內。

```sh
ok="$HOME/.omnikeep-cli/omnikeep"
chmod 600 library.okvm local.json
"$ok" restore library.okvm --identity local.json --sha256 "$SNAPSHOT_SHA256"
```

確認回傳 `bound=false` 且切點與舊機一致後才啟用。

```sh
"$ok" activate --sha256 "$SNAPSHOT_SHA256"
"$ok" status
"$ok" backup "$HOME/verified-copy.okvm"
```

未新增作業、未觸發授權清除時，再備份的 `sha256` 應與舊機一致。授權檔不跟著快照移轉，開啟可寫 VM 時，失效授權的正文、封面及摘要會清除。若有差異，先核對授權及工作狀態。確認後依序執行 `"$ok" pending`、`"$ok" recover` 和 `"$ok" failures`。請逐頁核對待送與未確認原稿，確認無誤後才恢復收件和排程。

**放棄換機**時，只有在確認沒有其他已啟用副本，且不會再啟用此次還原或備份時，才可在舊機執行 `"$ok" cancel-handoff --confirm-no-active-copy "$HANDOFF_ID"`。請填入舊機 `status` 顯示的本次編號。取消保留原世代和待送。兩機離線時無法互查對方是否啟用，也無法撤銷已帶出的備份。若新機已啟用或狀態不明，請保持舊機唯讀，避免兩邊分岔。

### 單檔災難還原

只剩一份來自可信私人管道的 `library.okvm` 才使用此流程。內附摘要只能檢查一致性，無法認證備份來源。若有可信身分檔與獨立摘要，請使用上方常規流程。若身分或摘要不符，請停止還原，先查明差異。切勿改用單檔模式繞過錯誤。

在全新帳戶安裝後略過 `init`。將本人持有的備份放在私人目錄。先確認舊機不再收件，執行下列檢查。這一步不建庫，輸出含私人識別資料。

```sh
ok="$HOME/.omnikeep-cli/omnikeep"
chmod 600 library.okvm
"$ok" inspect-backup library.okvm
```

核對 `scope.owner`、`scope.instance`、`scope.generation` 及 `cut`。確認信任這份備份後，手動輸入顯示的完整 `scope.instance` 與 `sha256`。還原會重驗快照與兩個資料庫，先保持停用。只有回傳 `bound=false` 且切點正確才執行下一段。

```sh
printf 'scope.instance > '
read -r INSTANCE
printf 'sha256 > '
read -r SNAPSHOT_SHA256
"$ok" restore library.okvm --confirm-instance "$INSTANCE" --sha256 "$SNAPSHOT_SHA256"
```

```sh
"$ok" activate --sha256 "$SNAPSHOT_SHA256"
"$ok" status
"$ok" backup "$HOME/verified-copy.okvm"
```

依上節核對再備份的 `sha256`、工作狀態與授權清除紀錄，再執行 `"$ok" recover`。舊目的地須重新同步。

### 中斷與重試

還原會在相同檔案系統建立私人暫存目錄，驗證後一次發布。發布前中斷可在同一路徑重試，強制結束可能留下含明文的 `.omnikeep-restore-*` 暫存目錄。已發布但未啟用的相同備份可重試 `restore`。若只遺失啟用回應，使用原摘要重試 `activate`，新世代和後續修改均保留。不得覆蓋既有啟用中的庫。

啟用後，舊端若收到 `resync_required`，需保留離線稿、重新取得完整資料和世代、比對後再建立新操作。快照內原本已落盤的待送可由 `recover` 恢復，切點後的離線稿不會自動併入。

已用舊版還原並啟用過的目錄若顯示 `activation_required`，可用原摘要重試 `activate`。若舊版啟用後資料已變，核對會回 `restore_changed`。請用舊版先備份最新狀態，另開新目錄還原，避免丟失後續修改。
