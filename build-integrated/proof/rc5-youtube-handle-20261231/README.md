# RC5 YouTube `@handle` 補貨驗收

2026-12-31，台北時間。基準 `a41dd15`，草稿分支 `draft/omnikeep-rc5-youtube-handle-20261231`。測試使用本機重建的 [CLI 安裝包](../../installer.sha256)，版本維持 `0.1.0-rc.5`。Windows 與 Linux 重建結果逐位元相同。

## 真站對照

每輪使用獨立暫存家目錄。執行 `init`、`blank`，確認 30 表空庫、未綁定、零訂閱及零候選。依序以三個完整的 `https://www.youtube.com/@handle` 網址執行 `subscribe youtube-channel`，確認三筆皆為 `pending`，再執行一次 `refill`。沒有預先寫入頻道 ID。以訂閱 ID 逐筆比對回傳的 `added` 和 SQLite 的 `entries` 筆數。

| 訂閱 | 解析出的頻道 ID | 原包 Windows | 修正後 Windows | 修正後 Linux |
| --- | --- | --- | ---: | ---: |
| @NASA | `UCLA_DiR1FfKNvjuUpBHmylQ` | `no_store`，0 | 15 | 15 |
| @GoogleChrome | `UCL8ZULXASCc1I_oaOT0NaOQ` | `no_store`，0 | 15 | 15 |
| @TED | `UCAuUUnT6oDeKwE6v1NGQxug` | `no_store`，0 | 15 | 15 |

修正後每個來源的兩次請求依序回報 `resolved`、`ok`。頻道頁新增 0 筆，原生 XML 各新增 15 筆，`blocked` 均為 0。每輪共 45 筆，立即重跑時沒有到期來源，請求數為 0，仍為 45 筆。實際筆數和網頁大小會隨時間改變。

| 起始時間 | 環境 | 三個頻道頁計費位元組，依上表順序 | 三份 XML 計費位元組 | 合計 |
| --- | --- | --- | --- | ---: |
| 22:04:18 | Windows，Python 3.14.6 | 2,046,206、2,007,875、2,791,538 | 31,833、17,317、35,940 | 6,930,709 |
| 22:05:04 | WSL Ubuntu 24.04，非 root，Python 3.12.3 | 2,048,526、2,012,638、2,782,151 | 31,833、17,317、35,940 | 6,928,405 |

22:06:56 從 `a41dd15` 重建原包做 Windows 對照，三筆都在取得頻道頁時停止。兩版都透過 CLI 直接連線，沒有使用登入資料或替換網路回應。

## 回歸檢查

[補貨測試](../../tests/sub/test_refill.py)覆蓋超過 1 MiB 的壓縮頻道頁、HTML 與驗證標頭不外流、一般訂閱源拒收 `no-store`、非 HTML 與 `noarchive`、巢狀或衝突宣告、獨立請求預算和每日額度。每次計費採傳輸和解壓兩者的較大值。測試使用合成頁面，未保存真站 HTML。

| 範圍 | 結果 |
| --- | --- |
| CLI 全套 pytest | Linux 2,541 項通過。Windows 2,539 項通過，另 2 項 Linux 計時器測試已在 Linux 通過。 |
| WebApp 全套 pytest | Windows 分五組執行 159 個檔案，2,260 項通過。4 項跳過的 POSIX 測試在 Linux 另跑，全數通過。 |
| 前端 | 278 項通過，lint 和正式建置成功。 |
| 離線整合 | 兩個平台的 `verify.py` 均回報 `ok=true`。原始碼與解壓後測試包各通過 7 項 Node.js 測試，213 欄、41 項操作與整合報告逐位元一致。 |
| 程式檢查 | 全庫 Ruff 及 4 個修改檔的加嚴檢查均通過。Pyright 基線 212 項，無新增。修改檔以 Linux 為目標，0 項錯誤。 |

本次驗收範圍為 YouTube 訂閱補貨。轉接器使用合成資料與隔離的 SQLite 宿主，未驗證原生 Muse，未合併或發布。
