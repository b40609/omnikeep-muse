# OmniKeep for Muse

**存了一堆連結，後來還有打開過嗎？**

在 Threads 看到一篇教學，先存。朋友傳來一支半小時的影片，也先存。到了週末，終於有空試試那篇教學，卻只記得自己按過「儲存」。

OmniKeep 把連結排成卡片，讓你一次決定一篇。趁通勤時滑幾張，把週末想試的教學加星，已經看過的影片就刪掉。等到要動手做，打開「收藏」就能找到那篇教學。

> **預覽版 0.2.0rc1。** 用 [PyPI 版](#用-uvx-試存第一筆連結)就能在電腦上存連結、搜尋。滑卡和收件匣在 [Muse Space](#建置-space-kit) 裡，還沒有可直接安裝的公開範本。兩邊的資料不會自動同步。

[滑卡怎麼用](#滑卡怎麼用) · [安裝與試存](#安裝與試存) · [哪些連結有摘要](#功能與驗證範圍) · [已知限制](#已知限制)

## 滑卡怎麼用

自己貼進 Space 的連結會直接進**收件匣**。待挑選的新卡則要等你右滑或上滑才會進來。

打開「滑卡」，可以整理收件匣裡還沒決定去留的連結，也能挑選新卡。先看來源、標題和摘要，拿不定主意就點開卡片看詳情。

<!-- 待補截圖：docs/images/omnikeep-swipe.png ｜ 手機滑卡畫面，顯示來源、標題、摘要與手勢提示。 -->

| 手勢 | 結果 |
| --- | --- |
| 右滑「留下」 | 保留這篇。新卡會進入收件匣。 |
| 上滑「收藏」 | 留下並加星，方便之後從收藏找回。 |
| 下滑「跳過」 | 暫時擱著，稍後再決定。新卡不會進入收件匣。 |
| 左滑「刪除」 | 丟棄新卡。若是已存的連結，也會從收件匣移除。 |

滑錯了，按「復原」回到上一張。

<!-- 待補截圖：docs/images/omnikeep-inbox.png ｜ 收件匣中顯示剛加星的教學與其他已留下的文章。 -->

回到收件匣，點開一篇文章就能展開摘要、編輯標籤，或沿著連結讀原文。社群貼文有時只能顯示一小段預覽。

<!-- 待補截圖：docs/images/omnikeep-detail.png ｜ 同一篇教學的詳情，展開摘要並保留原文連結和標籤。 -->

**訂閱更新會塞滿收件匣嗎？** RC5 後端把訂閱更新放在候選清單，和你存的連結分開。訂閱一個今天更新了十篇文章的來源，書庫裡也不會自動多出十篇。這些候選文章目前還不會自動送到私人 Space。

## 已知限制

探索卡有時會重複，部分標題仍是簡體中文。缺圖時可能顯示文字封面。社群摘要需要 Muse 補強，尚未驗證兩個真實 Muse 帳戶之間的資料隔離。請用全新私人草稿和測試資料試用。

## 安裝與試存

### 用 uvx 試存第一筆連結

先準備 [uv](https://docs.astral.sh/uv/getting-started/installation/)（內含 `uvx`）和 Python 3.11 以上。在 PowerShell 或 Bash 逐行執行。第一次會從 PyPI 下載 [omnikeep-muse 0.2.0rc1](https://pypi.org/project/omnikeep-muse/0.2.0rc1/)，不需要下載這個倉庫。

```bash
uvx --from omnikeep-muse==0.2.0rc1 ok init
uvx --from omnikeep-muse==0.2.0rc1 ok add https://docs.python.org/zh-tw/3/tutorial/ --title "Python 入門教學" --no-fetch
uvx --from omnikeep-muse==0.2.0rc1 ok search "入門"
```

最後一行會搜尋「入門」。在空白書庫裡，應該看到 `"count": 1` 和「Python 入門教學」。這次用 `--no-fetch` 只存網址和自訂標題，沒有下載文章。換成自己的連結和標題，就能繼續用同樣的方式整理。

這套命令列工具把資料存在家目錄的 `.omnikeep/data/omnikeep.db`。只想存連結和搜尋的話，到這裡就完成了。

### 建置 Space Kit

Space Kit 包含 Muse 介面、伺服器原始碼和獨立的 Linux 後端。建置不需要 PyPI 版。請使用[這份預覽版的完整原始碼](https://github.com/b40609/omnikeep-muse/tree/v0.2.0rc1)，確認倉庫根目錄有 `LICENSE`、`build-integrated/bundle.py` 和 `build-integrated/space/space.json`。

在 Linux（已測試 WSL Ubuntu 24.04）準備 Python 3.12 以上和 `sha256sum`。從倉庫根目錄開始，確認尚無 `omnikeep-space-kit.zip` 和 `omnikeep-space-kit/`。在同一個 Bash 視窗逐行執行，遇到錯誤就停止。

```bash
python3 -B build-integrated/bundle.py --space-kit omnikeep-space-kit.zip
python3 -B build-integrated/bundle.py --space-kit --check omnikeep-space-kit.zip
python3 -m zipfile -e omnikeep-space-kit.zip omnikeep-space-kit
cd omnikeep-space-kit
sha256sum --check SHA256SUMS
python3 -I omnikeep.pyz --version
```

前兩行應顯示相同的 `sha256` 和 `"files": 30`。解壓後有 29 個檔案應顯示 `OK`，最後一行會印出後端版本 `0.1.0-rc.5`。可對照 [GitHub 預覽版附件的 SHA256SUMS](https://github.com/b40609/omnikeep-muse/releases/download/v0.2.0rc1/SHA256SUMS)。

**要看到滑卡畫面，還需要 Muse 的私人 Space 建置環境和相符的 SDK。** 壓縮檔裡的 `space/` 是完整專案原始碼。請依[私人 Space 試裝說明](build-integrated/INSTALL-SPACE.md)建立全新的私人草稿，只匯入 `space/` 的內容。資料庫遷移會刪除範本表，請勿套用到既有空間。若工具會自動發布，請在這裡停下。

### 選用步驟：試裝 Linux 後端

請用全新的非 root 測試帳戶，家目錄只允許自己寫入。需要 `venv`、`pip` 和網路連線。接續上一步，在解壓後的 `omnikeep-space-kit/` 執行。安裝器會下載相依套件、嘗試安裝 Chromium 及註冊抓取計時器，並保留原有的登出後服務設定。

```bash
python3 -I omnikeep.pyz install --no-enable-linger
"$HOME/.omnikeep-cli/omnikeep" init
"$HOME/.omnikeep-cli/omnikeep" blank
```

第一行應回傳 `"installed": true`。後兩行都應顯示 `"blank":true`、`"tables":30`、`"space_bound":false`，表示後端能重開空書庫，尚未綁定 Space。若 `browser` 為 `false`，瀏覽器渲染無法使用。若 `capture_timer` 為 `false`，登出後抓取可能中斷，請參閱[背景抓取說明](build-integrated/RELEASE.md#登出後抓取)。

<details>
<summary>進階試用：單獨建置 RC5 後端，測試重複收藏與訂閱</summary>

這是另一種安裝方式。已裝過上面的後端就不必重跑。請從倉庫根目錄、全新的 Linux 測試帳戶開始，使用相同的環境需求。以下指令須在同一個 Bash 視窗依序執行，出錯即停止。

**注意**，這種裝法會在抓取計時器啟用後嘗試開啟 systemd linger，影響同一帳戶的所有使用者服務。想保留原設定，請使用上面的 Space Kit 安裝步驟。

建置安裝包，確認最後顯示 `OK`。

```sh
cd build-integrated
pkgdir="$(mktemp -d)"
python3 bundle.py "$pkgdir/omnikeep.pyz"
python3 bundle.py --check "$pkgdir/omnikeep.pyz"
(cd "$pkgdir" && sha256sum --check -) < installer.sha256
```

安裝後端並確認書庫是空的。

```sh
python3 -I "$pkgdir/omnikeep.pyz" install
ok="$HOME/.omnikeep-cli/omnikeep"
"$ok" init
"$ok" blank
```

試著把同一個網址存兩次。

```sh
printf '%s\n' 'https://example.org/one' | "$ok" save
printf '%s\n' 'https://example.org/one' | "$ok" save
"$ok" status
"$ok" library
```

再訂閱 Rust 官方部落格，查看書庫和候選文章各有幾筆。

```sh
"$ok" subscribe atom https://blog.rust-lang.org/feed.xml
"$ok" refill
"$ok" status
```

第一次儲存應回傳 `"status":"saved"`，第二次是 `"replayed":true`，兩次的 `item_id` 相同。即使示範網址沒有正文，仍可在書庫找到原連結。訂閱會連線查詢 Rust 官方部落格。抓到新文章後，`candidates` 會增加，`library` 仍是 1。詳見[訂閱與排程](build-integrated/RELEASE.md#訂閱與排程)。

</details>

## 功能與驗證範圍

**哪些連結能存？哪些有摘要？** RC5 後端[實測 8 個管道、26 條公開網址](build-integrated/proof/rc5-candidate-20261231/README.md)，全部都能用原網址找回，其中 10 條有摘要。以下是這批樣本的結果，網站權限、字幕和內容完整度都會影響下一次抓取。

| 管道 | 這次讀到的內容 | 有摘要的筆數 |
| --- | --- | ---: |
| Facebook（FB） | 公開貼文預覽 | 0 / 3 |
| Instagram（IG） | 公開貼文預覽 | 0 / 3 |
| X | 兩篇預覽、一篇短貼原文 | 0 / 3 |
| YouTube | 三支影片的公開字幕 | 3 / 3 |
| Threads | 公開貼文預覽 | 0 / 3 |
| Reddit | 公開貼文節錄 | 0 / 3 |
| 一般網頁 | 文章正文 | 3 / 3 |
| RSS | 四份有內文，一份依網站規則停止抓取 | 4 / 5 |

**社群貼文摘要仍需要 Muse 補強。** RC5 只從能核對的正文或字幕挑選原句。只有預覽時會保留連結與可取得的文字。這版尚未接通 Muse 自動分析，也沒有驗證私人 Space 與個人 Linux 後端之間的同步。

**貼連結前請留意隱私。** RC5 存入連結後會嘗試連線抓取。手動貼入公開 X 貼文時，可能會把貼文 ID 傳給 FxEmbed，對方能得知查詢時間和來源 IP。詳見[抓取與隱私](build-integrated/CAPTURE.md)。

## 備份與還原

RC5 的備份是明文，請妥善保管。備份涵蓋書庫與訂閱，不含只存在 Space 裡的待送資料。要還原到新帳戶，請先略過 `init`，依[備份與換機](build-integrated/RELEASE.md#備份與換機)操作。已有舊版後端，請先看[升級與退回](build-integrated/RELEASE.md#升級與退回)。

## 搭配 AI 工具

<!-- mcp-name: io.github.b40609/omnikeep-muse -->

Cursor、Codex 和 Claude Code 可透過 stdio MCP 使用本機書庫。將啟動程式設為 `uvx`，參數依序為 `omnikeep-muse==0.2.0rc1`、`mcp`。Pre-Action Recall 會讓助理在研究前先查書庫，請只授權可信任的工具。

舊版 `omnikeep-muse==0.1.0` 和 `install.sh` 仍對應舊版 CLI。預覽版請使用上方的 uvx 指令，兩版使用相同的預設資料目錄。試用前請先備份。

## 開源授權

本專案以 [MIT License](LICENSE) 授權。
