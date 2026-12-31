DROP TABLE entries;
--> statement-breakpoint
DROP TABLE entry_details;
--> statement-breakpoint
CREATE TABLE items (
  item_id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  url TEXT,
  domain TEXT NOT NULL DEFAULT '',
  source_type TEXT NOT NULL DEFAULT 'web',
  summary TEXT NOT NULL DEFAULT '',
  tags TEXT NOT NULL DEFAULT '[]',
  starred INTEGER NOT NULL DEFAULT 0,
  read_state TEXT NOT NULL DEFAULT 'unread',
  lifecycle TEXT NOT NULL DEFAULT 'active',
  analysis_status TEXT NOT NULL DEFAULT 'analyzed',
  swipe_state TEXT,
  skip_until_ms INTEGER,
  cover_url TEXT,
  cover_blob_key TEXT,
  deck_theme TEXT,
  created_at_ms INTEGER NOT NULL,
  updated_at_ms INTEGER NOT NULL
);
--> statement-breakpoint
CREATE TABLE sync_queue (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  op TEXT NOT NULL,
  item_id TEXT,
  payload TEXT NOT NULL DEFAULT '{}',
  created_at_ms INTEGER NOT NULL,
  synced_at_ms INTEGER
);
--> statement-breakpoint
CREATE TABLE kv (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
--> statement-breakpoint
INSERT INTO kv (key, value)
VALUES ('deck_themes', '[{"name":"AI 工具","pool":"AI 工具"},{"name":"開源專案","pool":"開源專案"},{"name":"前端","pool":"前端"},{"name":"生產力","pool":"生產力"},{"name":"Muse","pool":null}]');
--> statement-breakpoint
INSERT INTO kv (key, value)
VALUES ('prefs', '{"layout":"card","sort":"new","showSummary":true,"showTags":false,"fields":[{"id":"all","name":"全部","kind":"all","value":null,"sort":0},{"id":"unread","name":"未讀","kind":"unread","value":true,"sort":1},{"id":"starred","name":"收藏","kind":"starred","value":true,"sort":2},{"id":"video","name":"影片","kind":"format","value":"影片","sort":3}],"autoAnalyze":true,"swipeActions":true,"haptics":true}');
