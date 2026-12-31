# OmniKeep 原生 Space Kit · 預覽版

本版用 [Space 原始碼](space/space.json) 和 [RC5 後端](installer.sha256) 組成單一壓縮檔。詳見[試裝步驟](INSTALL-SPACE.md)。尚未提供公開 Space 範本。

## 契約如何核對

以伺服器匯出的 `Actions` 為準。SDK 將每個 action 的 Zod request 以 input、response 以 output 轉為 [JSON Schema](native-contract/SCHEMAS.json)。欄位表可用來找宣告，長度、列舉、預設值及其他約束請讀完整 schema。伺服器仍以原始 Zod 解析為準。

- [ACTIONS.csv](native-contract/ACTIONS.csv) 保留實際大小寫。回報的 14 個小寫名稱均有對應，另有 `repairCoversAndTags`。這項維護操作可修改既有標籤和封面，未列在原驗收清單。應獨立確認可見性與授權。
- `app_tsx_call` 只標示 [App.tsx](space/client/src/App.tsx) 直接呼叫的 7 項。其餘 8 項有伺服器入口，涵蓋匯入、維護、同步或其他寫入。是否可由特定身分叫用須在平台驗證。
- [FIELDS.csv](native-contract/FIELDS.csv) 以 action、方向、JSON Pointer 為鍵，共 46 個請求宣告與 74 個回應宣告。同名欄位出現在不同 action 時分開計算。required 指父物件要求存在，與允許 null 分開標示。JSON 字串內容不推測為額外欄位。
- [213 欄及 41 操作](V5.md) 已從分發契約移除。這些表混合 VM 內部狀態、回讀、轉接及本機意圖，僅供歷史測試。例如 `listSyncQueue` 收 limit、回 ops，`markSynced` 收 ids。不能拿舊轉接器的回執、版本或授權欄位直接套用，也不能直接把 ops 送進 CLI。

## 重建及驗證

切到 `build-integrated`，使用 Python 3.12 以上。從 Git 內的 [Space 檔案清冊](space.sha256) 逐檔核對，並以[契約摘要](native-contract/SHA256SUMS)確認清冊與契約版本一致。未列入清冊的本機檔案一律不打包。建置不需執行 Space 程式或存取 Muse。輸出路徑需尚未存在。

```sh
python -B bundle.py --space-kit omnikeep-space-kit.zip
python -B bundle.py --space-kit --check omnikeep-space-kit.zip
python -B bundle.py omnikeep.pyz
python -B bundle.py --check omnikeep.pyz
sha256sum omnikeep-space-kit.zip omnikeep.pyz
```

## 本機重驗 SDK 與空白畫面

只在隔離環境對已審核的來源副本執行，因為會載入 TypeScript。將 `space/` 複製到新的測試目錄，以 `trial` 指向其絕對路徑。先由宿主提供相符 SDK 和依賴。在沒有宿主 SDK 的環境，只能於測試副本把 package.json 的 SDK 相依指向獲准的相容 tarball，使用 `bun install --ignore-scripts`。不可用測試副本的 package.json、鎖檔或建置輸出覆蓋分發來源。

```sh
(cd "$trial" && bun run typecheck && bun run build:server)
(cd "$trial" && bun build client/index.html --target=browser --outdir ./smoke --define __HATCH_SPACE_PLATFORM_VERSION__=33 --minify)
python native_kit.py "$trial"
bun --no-env-file --no-install verify-native.mjs "$trial" native-contract/SCHEMAS.json
python verify_space_webkit.py "$trial" native-contract/SCHEMAS.json
```

上述測試使用 Bun、專案依賴、libSQL、Python Playwright 和 WebKit。測試以記憶體資料庫執行實際 handler，blob 留在記憶體，搜尋回合成結果，攔截 fetch 並停用推論。瀏覽器請求只在本機轉送到同一組 handler。原生平台建置與權限另驗。更新經審核來源時需先核對差異及清冊，再執行 `python native_kit.py "$trial" --write` 重新產生三份契約，比對平台實際輸出後才可重新封裝。
