// 體驗批次標籤（2026-12-27 重選後清理）：舊 63 張配額批次清單已移除，
// 資料列保留 deleted 可還原；重選批次（resel20261227-*）由匯入進庫，
// 清單不在程式碼裡。帶任一批次標籤的卡操作不進 sync_queue、不寫回 VM。
export const BATCH_TAGS = ["體驗批次20261226", "重選批次20261227"];
export const BATCH_TAG = BATCH_TAGS[0] as string;
export const BATCH_FLAG_KEY = "experience_batch_20261226";
