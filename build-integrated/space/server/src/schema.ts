import { integer, sqliteTable, text } from "drizzle-orm/sqlite-core";

export const items = sqliteTable("items", {
  itemId: text("item_id").primaryKey(),
  title: text("title").notNull(),
  url: text("url"),
  domain: text("domain").notNull().default(""),
  sourceType: text("source_type").notNull().default("web"),
  summary: text("summary").notNull().default(""),
  tags: text("tags").notNull().default("[]"),
  starred: integer("starred").notNull().default(0),
  readState: text("read_state").notNull().default("unread"),
  lifecycle: text("lifecycle").notNull().default("active"),
  analysisStatus: text("analysis_status").notNull().default("analyzed"),
  swipeState: text("swipe_state"),
  skipUntilMs: integer("skip_until_ms"),
  // 牌組候選（lifecycle="deck"）：補貨先進滑卡牌組、不進收件匣，
  // 滑右才轉 active。cover_url 是來源封面網址，cover_blob_key 是
  // 自有 bytes（importDeck 抓圖存 ctx.blobs）；deck_theme 是依主題
  // 膠囊的池名，同時標記候選出身（復原滑卡要回候選狀態靠它判斷）。
  coverUrl: text("cover_url"),
  coverBlobKey: text("cover_blob_key"),
  deckTheme: text("deck_theme"),
  createdAtMs: integer("created_at_ms").notNull(),
  updatedAtMs: integer("updated_at_ms").notNull(),
});

export const syncQueue = sqliteTable("sync_queue", {
  id: integer("id").primaryKey({ autoIncrement: true }),
  op: text("op").notNull(),
  itemId: text("item_id"),
  payload: text("payload").notNull().default("{}"),
  createdAtMs: integer("created_at_ms").notNull(),
  syncedAtMs: integer("synced_at_ms"),
});

export const kv = sqliteTable("kv", {
  key: text("key").primaryKey(),
  value: text("value").notNull(),
});
