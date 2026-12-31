import { defineAction, z, type ActionsModule, type Ctx } from "@hatch/space-sdk";
import { asc, desc, eq, isNull } from "drizzle-orm";
import * as schema from "./schema";
import { BATCH_TAGS } from "./experienceBatch";

const itemSchema = z.object({
  itemId: z.string(),
  title: z.string(),
  url: z.string().nullable(),
  domain: z.string(),
  sourceType: z.string(),
  summary: z.string(),
  tags: z.array(z.string()),
  starred: z.boolean(),
  readState: z.string(),
  lifecycle: z.string(),
  analysisStatus: z.string(),
  swipeState: z.string().nullable(),
  skipUntilMs: z.number().nullable(),
  // coverUrl 是可直接顯示的封面（自有 blob URL 優先，來源網址備援）；
  // deckTheme 非 null 表示牌組候選出身，lifecycle="deck" 是待滑狀態。
  coverUrl: z.string().nullable(),
  deckTheme: z.string().nullable(),
  createdAtMs: z.number(),
});

type ItemRow = typeof schema.items.$inferSelect;
const toItem = (r: ItemRow, coverUrl: string | null = r.coverUrl): z.infer<typeof itemSchema> => ({
  itemId: r.itemId,
  title: r.title,
  url: r.url,
  domain: r.domain,
  sourceType: r.sourceType,
  summary: r.summary,
  tags: normalizeTags(safeTags(r.tags)),
  starred: r.starred === 1,
  readState: r.readState,
  lifecycle: r.lifecycle,
  analysisStatus: r.analysisStatus,
  swipeState: r.swipeState,
  skipUntilMs: r.skipUntilMs,
  coverUrl,
  deckTheme: r.deckTheme,
  createdAtMs: r.createdAtMs,
});

// 封面顯示網址：只回自有 blob，永不渲染外部網址（來源 og 圖可能 404
// 或擋熱連，退回外部網址就是實機破圖；抓不到的卡一律有文字封面 blob）。
async function resolveCover(ctx: Ctx, r: ItemRow): Promise<string | null> {
  if (!r.coverBlobKey) return null;
  try {
    return await ctx.blobs.getUrl(r.coverBlobKey);
  } catch {
    return null;
  }
}

// 標籤正規化去重：去全部空白＋小寫後相同視為同一標籤（「AI 工具」＝
// 「AI工具」），保留第一次出現的寫法。
function normalizeTags(tags: string[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of tags) {
    const t = raw.trim();
    if (!t) continue;
    const key = t.replace(/\s+/g, "").toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(t);
  }
  return out;
}

// 抓封面圖存自有 blobs；失敗回 null（呼叫端改產文字封面，不留外部網址）。
async function storeCover(ctx: Ctx, itemId: string, coverUrl: string): Promise<string | null> {
  try {
    const res = await fetch(coverUrl, {
      signal: AbortSignal.timeout(10000),
      headers: { "user-agent": "Mozilla/5.0 (compatible; OmniKeep/1.0)", accept: "image/*,*/*" },
      redirect: "follow",
    });
    if (!res.ok) return null;
    const bytes = new Uint8Array(await res.arrayBuffer());
    if (!bytes.byteLength || bytes.byteLength > 8 * 1024 * 1024) return null;
    // content-type 不可信（站方常回 octet-stream）：以魔術位元組判定真圖，
    // 404 頁面/HTML 直接拒收。
    const sniff = ((): string | null => {
      if (bytes[0] === 0xff && bytes[1] === 0xd8) return "image/jpeg";
      if (bytes[0] === 0x89 && bytes[1] === 0x50 && bytes[2] === 0x4e && bytes[3] === 0x47) return "image/png";
      if (bytes[0] === 0x47 && bytes[1] === 0x49 && bytes[2] === 0x46) return "image/gif";
      if (bytes[0] === 0x52 && bytes[1] === 0x49 && bytes[2] === 0x46 && bytes[3] === 0x46 &&
          bytes[8] === 0x57 && bytes[9] === 0x45 && bytes[10] === 0x42 && bytes[11] === 0x50) return "image/webp";
      return null;
    })();
    if (!sniff) return null;
    const key = `covers/${itemId}`;
    await ctx.blobs.put(key, bytes, { contentType: sniff });
    return key;
  } catch {
    return null;
  }
}

// 文字封面：抓不到真封面時產一張標題文字封面存自有 blob（SVG，裝置字體
// 渲染），卡片永遠有封面、不破圖、不留大片空白。key 帶 -text 後綴，
// 之後抓到真封面可辨識升級。
const isTextCoverKey = (key: string | null) => !!key && key.endsWith("-text");
function escXml(t: string): string {
  return t.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&apos;");
}
function wrapTitle(title: string, maxUnits: number, maxLines: number): string[] {
  const width = (ch: string) => (/[\u1100-\u9fff\uf900-\ufaff\uff00-\uff60]/.test(ch) ? 1 : ch === " " ? 0.3 : 0.52);
  const lines: string[] = [];
  let line = "";
  let units = 0;
  for (const ch of title.replace(/\s+/g, " ").trim()) {
    const w = width(ch);
    if (units + w > maxUnits && line) {
      lines.push(line.trim());
      if (lines.length === maxLines) return lines.map((l, i) => (i === maxLines - 1 ? `${l}…` : l));
      line = ch === " " ? "" : ch;
      units = ch === " " ? 0 : w;
    } else {
      line += ch;
      units += w;
    }
  }
  if (line.trim()) lines.push(line.trim());
  return lines.slice(0, maxLines);
}
async function storeTextCover(ctx: Ctx, itemId: string, title: string, domain: string): Promise<string> {
  let hash = 0;
  for (const ch of domain || title) hash = (hash * 31 + ch.codePointAt(0)!) % 360;
  const lines = wrapTitle(title || domain || "未命名", 15.5, 3);
  const startY = 340 - (lines.length - 1) * 44;
  const tspans = lines.map((l, i) =>
    `<tspan x="72" y="${startY + i * 88}">${escXml(l)}</tspan>`).join("");
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 675">` +
    `<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">` +
    `<stop offset="0" stop-color="hsl(${hash},32%,20%)"/>` +
    `<stop offset="1" stop-color="hsl(${(hash + 40) % 360},38%,12%)"/>` +
    `</linearGradient></defs>` +
    `<rect width="1200" height="675" fill="url(#g)"/>` +
    `<rect x="72" y="84" width="56" height="6" rx="3" fill="hsl(${hash},70%,62%)"/>` +
    `<text x="72" y="140" font-family="-apple-system,'PingFang TC','Noto Sans TC',sans-serif" ` +
    `font-size="30" font-weight="600" letter-spacing="3" fill="rgba(255,255,255,.62)">${escXml((domain || "OmniKeep").toUpperCase())}</text>` +
    `<text font-family="-apple-system,'PingFang TC','Noto Sans TC',sans-serif" ` +
    `font-size="64" font-weight="700" fill="#fff">${tspans}</text></svg>`;
  const key = `covers/${itemId}-text`;
  await ctx.blobs.put(key, new TextEncoder().encode(svg), { contentType: "image/svg+xml" });
  return key;
}

// 確保每張卡都有自有封面 blob：真封面抓回存，抓不到產文字封面。
// coverUrl 欄位保留來源網址供日後重抓，顯示永遠走 blob。
async function ensureCover(ctx: Ctx, input: {
  itemId: string; title: string; domain: string;
  coverUrl: string | null; existingKey?: string | null;
}): Promise<{ coverUrl: string | null; coverBlobKey: string }> {
  if (input.coverUrl) {
    const key = await storeCover(ctx, input.itemId, input.coverUrl);
    if (key) return { coverUrl: input.coverUrl, coverBlobKey: key };
  }
  if (input.existingKey) return { coverUrl: input.coverUrl, coverBlobKey: input.existingKey };
  const key = await storeTextCover(ctx, input.itemId, input.title, input.domain);
  return { coverUrl: input.coverUrl, coverBlobKey: key };
}
// undo 復原保證：卡回到牌組前必有自有封面 blob。已有封面（真圖或文字
// 封面）不重抓；完全沒封面才走 ensureCover（真封面抓回、抓不到文字封面）。
async function ensureRowCover(ctx: Ctx, cur: ItemRow): Promise<Partial<ItemRow>> {
  if (cur.coverBlobKey) return {};
  const cover = await ensureCover(ctx, {
    itemId: cur.itemId, title: cur.title, domain: cur.domain,
    coverUrl: cur.coverUrl, existingKey: null,
  });
  return { coverUrl: cover.coverUrl, coverBlobKey: cover.coverBlobKey };
}
function safeTags(s: string): string[] {
  try {
    const v: unknown = JSON.parse(s);
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
  } catch {
    return [];
  }
}

async function queue(ctx: Ctx, op: string, itemId: string | null, payload: unknown) {
  await ctx.db<typeof schema>().insert(schema.syncQueue).values({
    op,
    itemId,
    payload: JSON.stringify(payload ?? {}),
    createdAtMs: Date.now(),
  });
}

// 體驗/重選批次卡（帶 BATCH_TAGS 任一）的操作不進 sync_queue，避免寫回 VM 真資料庫。
async function isBatchItem(ctx: Ctx, itemId: string): Promise<boolean> {
  const rows = await ctx.db<typeof schema>()
    .select({ tags: schema.items.tags }).from(schema.items)
    .where(eq(schema.items.itemId, itemId));
  return rows[0] ? safeTags(rows[0].tags).some((t) => BATCH_TAGS.includes(t)) : false;
}
async function queueUnlessBatch(ctx: Ctx, op: string, itemId: string, payload: unknown) {
  if (await isBatchItem(ctx, itemId)) return;
  await queue(ctx, op, itemId, payload);
}

// 網域 → v70 deck 平台 key（21 平台），判不到歸「文章」。
function detectPlatform(domain: string): string {
  const d = domain.toLowerCase().replace(/^www\./, "");
  if (d === "youtube.com" || d === "youtu.be" || d.endsWith(".youtube.com")) return "youtube";
  if (d === "github.com") return "github";
  if (d === "x.com" || d === "twitter.com") return "x";
  if (d === "reddit.com" || d.endsWith(".reddit.com")) return "reddit";
  if (d === "news.ycombinator.com") return "hackernews";
  if (d === "producthunt.com") return "producthunt";
  if (d === "threads.com" || d === "threads.net") return "threads";
  if (d === "instagram.com") return "instagram";
  if (d === "tiktok.com" || d.endsWith(".tiktok.com")) return "tiktok";
  if (d === "facebook.com" || d === "fb.watch" || d.endsWith(".facebook.com")) return "facebook";
  if (d === "linkedin.com" || d.endsWith(".linkedin.com")) return "linkedin";
  if (d === "medium.com" || d.endsWith(".medium.com")) return "medium";
  if (d === "substack.com" || d.endsWith(".substack.com")) return "substack";
  if (d === "dev.to") return "dev";
  if (d === "arxiv.org") return "arxiv";
  if (d === "huggingface.co") return "huggingface";
  if (d === "twitch.tv" || d.endsWith(".twitch.tv")) return "twitch";
  if (d === "open.spotify.com" || d === "spotify.com") return "spotify";
  if (d === "podcasts.apple.com") return "podcast";
  return "article";
}


// ── 站內閉環（新版驗收）：抓取＋摘要不再等外部消費者 ──────────────────
// fetchMeta：抓 og:title/og:description/og:image 與 <title>；抓不到回空欄位，
// 呼叫端保留既有文字並標 pending，不編造標題/摘要。
type PageMeta = { title: string; description: string; coverUrl: string | null; text: string };
function decodeEntities(t: string): string {
  return t.replace(/&amp;/g, "&").replace(/&lt;/g, "<").replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"').replace(/&#39;|&apos;/g, "'").replace(/&nbsp;/g, " ")
    .replace(/&#(\d+);/g, (_, n: string) => String.fromCodePoint(Number(n))).trim();
}
function metaContent(html: string, key: string): string {
  const re = new RegExp(`<meta[^>]+(?:property|name)=["']${key}["'][^>]*>`, "i");
  const tag = html.match(re)?.[0] ?? "";
  return decodeEntities(tag.match(/content=["']([^"']*)["']/i)?.[1] ?? "");
}
async function fetchMeta(url: string): Promise<PageMeta> {
  const empty: PageMeta = { title: "", description: "", coverUrl: null, text: "" };
  try {
    const res = await fetch(url, {
      signal: AbortSignal.timeout(12000),
      headers: { "user-agent": "Mozilla/5.0 (compatible; OmniKeep/1.0)", accept: "text/html,*/*" },
      redirect: "follow",
    });
    if (!res.ok) return empty;
    const ct = res.headers.get("content-type") ?? "";
    if (!ct.includes("text/html") && !ct.includes("text/plain")) return empty;
    const html = (await res.text()).slice(0, 600_000);
    const title = metaContent(html, "og:title") ||
      decodeEntities(html.match(/<title[^>]*>([^<]*)<\/title>/i)?.[1] ?? "");
    const description = metaContent(html, "og:description") || metaContent(html, "description");
    let coverUrl: string | null = metaContent(html, "og:image") || metaContent(html, "twitter:image") || null;
    if (coverUrl) { try { coverUrl = new URL(coverUrl, res.url || url).toString(); } catch { coverUrl = null; } }
    const text = decodeEntities(html
      .replace(/<script[\s\S]*?<\/script>/gi, " ").replace(/<style[\s\S]*?<\/style>/gi, " ")
      .replace(/<[^>]+>/g, " ").replace(/\s+/g, " ")).slice(0, 4000);
    return { title, description, coverUrl, text };
  } catch { return empty; }
}
// analyze：只用抓到的標題/描述/正文摘錄寫繁中摘要＋標籤；失敗回 null。
async function analyze(ctx: Ctx, input: { title: string; url: string; description: string; text: string }):
  Promise<{ summary: string; tags: string[] } | null> {
  const material = [input.description, input.text].filter(Boolean).join("\n").slice(0, 3500);
  if (!material.trim()) return null;
  try {
    const out = await ctx.inference.complete(
      `你是 OmniKeep 的摘要引擎。用繁體中文為以下收藏寫摘要：2-3 句講清它是什麼、重點是什麼，不要編造素材裡沒有的資訊。再給 2-4 個短標籤（主題詞，不要加 #）。\n標題：${input.title}\n網址：${input.url}\n素材：\n${material}`,
      { schema: z.object({ summary: z.string().min(1).max(1200), tags: z.array(z.string().min(1).max(40)).max(6) }) },
    );
    return { summary: out.summary.trim(), tags: normalizeTags(out.tags).slice(0, 4) };
  } catch { return null; }
}
// enrichLink：新增連結存入前抓取＋摘要＋封面；全部失敗也照存（pending）。
async function enrichLink(ctx: Ctx, itemId: string, url: string, fallbackTitle: string, domain: string) {
  const meta = await fetchMeta(url);
  const title = meta.title || fallbackTitle;
  const ai = await analyze(ctx, { title, url, description: meta.description, text: meta.text });
  const summary = ai?.summary || meta.description || "";
  const cover = await ensureCover(ctx, { itemId, title, domain, coverUrl: meta.coverUrl });
  return {
    title, summary, tags: ai?.tags ?? [], coverUrl: cover.coverUrl, coverBlobKey: cover.coverBlobKey,
    analysisStatus: summary ? "analyzed" : "pending",
  };
}

const okResponse = z.object({ ok: z.literal(true) });

export const Actions = {
  getState: defineAction({
    description: "讀取全部收藏、檢視偏好、欄位、設定與待同步操作數。",
    request: z.object({}),
    response: z.object({
      items: z.array(itemSchema),
      prefs: z.string().nullable(),
      themes: z.string().nullable(),
      pendingSync: z.number(),
    }),
    async handler(ctx) {
      const db = ctx.db<typeof schema>();
      const rows = await db.select().from(schema.items).orderBy(desc(schema.items.createdAtMs));
      const kvRows = await db.select().from(schema.kv).where(eq(schema.kv.key, "prefs"));
      const themeRows = await db.select().from(schema.kv).where(eq(schema.kv.key, "deck_themes"));
      const pending = await db
        .select({ id: schema.syncQueue.id })
        .from(schema.syncQueue)
        .where(isNull(schema.syncQueue.syncedAtMs));
      return {
        items: await Promise.all(rows.map(async (r) => toItem(r, await resolveCover(ctx, r)))),
        prefs: kvRows[0]?.value ?? null,
        themes: themeRows[0]?.value ?? null,
        pendingSync: pending.length,
      };
    },
  }),

  mutateItem: defineAction({
    description: "對一則收藏做收藏/封存/已讀/刪除/滑卡判斷等操作，並寫入待同步佇列。",
    request: z.object({
      itemId: z.string().min(1),
      op: z.enum([
        "star", "unstar", "archive", "unarchive", "read", "unread", "delete",
        "swipe_like", "swipe_nope", "swipe_star", "swipe_skip", "swipe_reset",
      ]),
    }),
    response: okResponse,
    async handler(ctx, args): Promise<z.infer<typeof okResponse>> {
      const db = ctx.db<typeof schema>();
      const now = Date.now();
      const cur = (await db.select().from(schema.items)
        .where(eq(schema.items.itemId, args.itemId)))[0];
      const patch: Partial<ItemRow> = { updatedAtMs: now };
      switch (args.op) {
        case "star": patch.starred = 1; break;
        case "unstar": patch.starred = 0; break;
        case "archive": patch.lifecycle = "archived"; break;
        case "unarchive": patch.lifecycle = "active"; break;
        case "read": patch.readState = "read"; break;
        case "unread": patch.readState = "unread"; break;
        case "delete": patch.lifecycle = "deleted"; break;
        // 牌組候選（lifecycle="deck"）滑右/上滑收藏才進收件匣。
        case "swipe_like":
          patch.swipeState = "like"; patch.skipUntilMs = null;
          if (cur?.lifecycle === "deck") patch.lifecycle = "active";
          break;
        case "swipe_nope": patch.swipeState = "nope"; patch.lifecycle = "deleted"; break;
        case "swipe_star":
          patch.swipeState = "star"; patch.starred = 1; patch.skipUntilMs = null;
          if (cur?.lifecycle === "deck") patch.lifecycle = "active";
          break;
        case "swipe_skip": patch.swipeState = "skip"; patch.skipUntilMs = now + 24 * 3600 * 1000; break;
        case "swipe_reset": patch.swipeState = null; patch.skipUntilMs = null; break;
      }
      // undo 復原（swipe_reset）：回牌組前保證有封面，不動判斷與佇列語意。
      if (args.op === "swipe_reset" && cur) Object.assign(patch, await ensureRowCover(ctx, cur));
      await db.update(schema.items).set(patch).where(eq(schema.items.itemId, args.itemId));
      await queueUnlessBatch(ctx, args.op, args.itemId, {});
      ctx.invalidateQueries();
      return { ok: true };
    },
  }),

  editTags: defineAction({
    description: "編輯一則收藏的標籤，並寫入待同步佇列。",
    request: z.object({ itemId: z.string().min(1), tags: z.array(z.string().trim().min(1).max(40)).max(20) }),
    response: okResponse,
    async handler(ctx, args): Promise<z.infer<typeof okResponse>> {
      const db = ctx.db<typeof schema>();
      const tags = normalizeTags(args.tags);
      await db
        .update(schema.items)
        .set({ tags: JSON.stringify(tags), updatedAtMs: Date.now() })
        .where(eq(schema.items.itemId, args.itemId));
      await queueUnlessBatch(ctx, "edit_tags", args.itemId, { tags });
      ctx.invalidateQueries();
      return { ok: true };
    },
  }),

  addItem: defineAction({
    description: "新增一則收藏：連結自動判型並在站內抓取標題、封面與摘要後存入收件匣，筆記直接存。",
    request: z.object({ text: z.string().trim().min(1).max(4000) }),
    response: z.object({ item: itemSchema }),
    async handler(ctx, args) {
      const db = ctx.db<typeof schema>();
      const text = args.text.trim();
      const urlMatch = text.match(/https?:\/\/[^\s]+/);
      const url = urlMatch?.[0] ?? null;
      let domain = "";
      let sourceType = "note";
      if (url) {
        try { domain = new URL(url).hostname; } catch { domain = ""; }
        sourceType = detectPlatform(domain);
      }
      const now = Date.now();
      const noteText = url ? text.replace(url, "").trim() : text;
      const itemId = crypto.randomUUID();
      const enriched = url
        ? await enrichLink(ctx, itemId, url, noteText || domain || url, domain)
        : null;
      const noteTitle = text.split("\n")[0]?.slice(0, 120) ?? text;
      const noteCover = enriched ? null
        : await ensureCover(ctx, { itemId, title: noteTitle, domain: "", coverUrl: null });
      const row: ItemRow = {
        itemId,
        title: enriched?.title ?? noteTitle,
        url,
        domain,
        sourceType,
        summary: enriched ? (enriched.summary || noteText) : text,
        tags: JSON.stringify(enriched?.tags ?? []),
        starred: 0,
        readState: "unread",
        lifecycle: "active",
        analysisStatus: enriched?.analysisStatus ?? "analyzed",
        swipeState: null,
        skipUntilMs: null,
        coverUrl: enriched?.coverUrl ?? null,
        coverBlobKey: enriched?.coverBlobKey ?? noteCover?.coverBlobKey ?? null, deckTheme: null,
        createdAtMs: now,
        updatedAtMs: now,
      };
      await db.insert(schema.items).values(row);
      await queue(ctx, "add", row.itemId, { text, url, sourceType });
      ctx.invalidateQueries();
      return { item: toItem(row, await resolveCover(ctx, row)) };
    },
  }),

  savePrefs: defineAction({
    description: "持久化檢視偏好、欄位與設定（JSON），並記入同步佇列。",
    request: z.object({ prefs: z.string().max(20000) }),
    response: okResponse,
    async handler(ctx, args): Promise<z.infer<typeof okResponse>> {
      const db = ctx.db<typeof schema>();
      const existing = await db.select().from(schema.kv).where(eq(schema.kv.key, "prefs"));
      // V5 echoes the stored defaults on mount. Only enqueue an actual preference change.
      if (existing[0]?.value === args.prefs) return { ok: true };
      if (existing.length) {
        await db.update(schema.kv).set({ value: args.prefs }).where(eq(schema.kv.key, "prefs"));
      } else {
        await db.insert(schema.kv).values({ key: "prefs", value: args.prefs });
      }
      await queue(ctx, "save_prefs", null, {});
      return { ok: true };
    },
  }),

  importItems: defineAction({
    description: "匯入收藏 JSON（陣列，含 title/url/summary/tags），已存在的略過。",
    request: z.object({
      items: z.array(z.object({
        itemId: z.string().optional(),
        title: z.string().trim().min(1).max(500),
        url: z.string().max(2000).nullable().optional(),
        summary: z.string().max(4000).optional(),
        tags: z.array(z.string().max(40)).max(20).optional(),
        createdAtMs: z.number().optional(),
      })).max(500),
    }),
    response: z.object({ inserted: z.number(), skipped: z.number() }),
    async handler(ctx, args) {
      const db = ctx.db<typeof schema>();
      const existing = await db.select({ id: schema.items.itemId, url: schema.items.url }).from(schema.items);
      const haveIds = new Set(existing.map((r) => r.id));
      const haveUrls = new Set(existing.map((r) => r.url).filter(Boolean));
      let inserted = 0;
      let skipped = 0;
      const now = Date.now();
      for (const it of args.items) {
        const id = it.itemId ?? crypto.randomUUID();
        if (haveIds.has(id) || (it.url && haveUrls.has(it.url))) { skipped++; continue; }
        let domain = "";
        if (it.url) { try { domain = new URL(it.url).hostname; } catch { domain = ""; } }
        const cover = await ensureCover(ctx, { itemId: id, title: it.title, domain, coverUrl: null });
        await db.insert(schema.items).values({
          itemId: id, title: it.title, url: it.url ?? null, domain,
          sourceType: it.url ? detectPlatform(domain) : "note",
          summary: it.summary ?? "", tags: JSON.stringify(normalizeTags(it.tags ?? [])),
          starred: 0, readState: "unread", lifecycle: "active",
          analysisStatus: it.summary ? "analyzed" : "pending",
          swipeState: null, skipUntilMs: null,
          coverUrl: null, coverBlobKey: cover.coverBlobKey, deckTheme: null,
          createdAtMs: it.createdAtMs ?? now, updatedAtMs: now,
        });
        inserted++;
      }
      if (inserted) await queue(ctx, "import", null, { inserted });
      ctx.invalidateQueries();
      return { inserted, skipped };
    },
  }),

  importDeck: defineAction({
    description: "牌組補貨：把新卡（含封面 coverUrl 與主題 theme）寫入滑卡牌組候選狀態，不進收件匣；滑右才進收件匣、滑左丟棄。已判斷或已丟棄的同網址卡不復活。",
    request: z.object({
      items: z.array(z.object({
        itemId: z.string().trim().min(1).max(120).optional(),
        title: z.string().trim().min(1).max(500),
        url: z.string().trim().min(1).max(2000),
        summary: z.string().max(4000).optional(),
        tags: z.array(z.string().trim().min(1).max(40)).max(20).optional(),
        coverUrl: z.string().trim().min(1).max(2000).nullable().optional(),
        theme: z.string().trim().min(1).max(40).nullable().optional(),
      })).min(1).max(50),
    }),
    response: z.object({
      inserted: z.number(),
      updated: z.number(),
      skipped: z.number(),
      cards: z.array(z.object({
        itemId: z.string(),
        title: z.string(),
        lifecycle: z.string(),
        coverStored: z.boolean(),
      })),
    }),
    async handler(ctx, args) {
      const db = ctx.db<typeof schema>();
      const existing = await db.select().from(schema.items);
      const byId = new Map(existing.map((r) => [r.itemId, r]));
      const byUrl = new Map(existing.filter((r) => r.url).map((r) => [r.url as string, r]));
      let inserted = 0;
      let updated = 0;
      let skipped = 0;
      const cards: { itemId: string; title: string; lifecycle: string; coverStored: boolean }[] = [];
      const now = Date.now();
      for (const it of args.items) {
        const cur = (it.itemId ? byId.get(it.itemId) : undefined) ?? byUrl.get(it.url);
        // 已留下/收藏/丟棄過的不復活；封存中的也不打擾。
        if (cur && (cur.starred === 1 || cur.swipeState === "like" || cur.swipeState === "star" ||
            cur.swipeState === "nope" || cur.lifecycle === "archived" ||
            (cur.lifecycle === "deleted" && cur.itemId !== it.itemId))) {
          skipped++;
          cards.push({ itemId: cur.itemId, title: cur.title, lifecycle: cur.lifecycle, coverStored: !!cur.coverBlobKey });
          continue;
        }
        const itemId = cur?.itemId ?? it.itemId ?? crypto.randomUUID();
        let domain = "";
        try { domain = new URL(it.url).hostname; } catch { domain = ""; }
        const tags = normalizeTags(it.tags ?? []);
        const theme = it.theme ?? tags[0] ?? "新卡";
        const coverUrl = it.coverUrl ?? cur?.coverUrl ?? null;
        const cover = coverUrl && coverUrl === cur?.coverUrl && cur?.coverBlobKey && !isTextCoverKey(cur.coverBlobKey)
          ? { coverUrl, coverBlobKey: cur.coverBlobKey }
          : await ensureCover(ctx, {
              itemId, title: it.title, domain, coverUrl,
              existingKey: cur?.coverBlobKey ?? null,
            });
        const coverBlobKey = cover.coverBlobKey;
        const row: ItemRow = {
          itemId,
          title: it.title,
          url: it.url,
          domain,
          sourceType: detectPlatform(domain),
          summary: it.summary ?? cur?.summary ?? "",
          tags: JSON.stringify(tags.length ? tags : normalizeTags(safeTags(cur?.tags ?? "[]"))),
          starred: 0,
          readState: cur?.readState ?? "unread",
          lifecycle: "deck",
          analysisStatus: "analyzed",
          swipeState: null,
          skipUntilMs: null,
          coverUrl,
          coverBlobKey,
          deckTheme: theme,
          createdAtMs: cur?.createdAtMs ?? now,
          updatedAtMs: now,
        };
        if (cur) {
          await db.update(schema.items).set(row).where(eq(schema.items.itemId, itemId));
          updated++;
        } else {
          await db.insert(schema.items).values(row);
          inserted++;
        }
        byId.set(itemId, row);
        byUrl.set(it.url, row);
        cards.push({ itemId, title: row.title, lifecycle: row.lifecycle, coverStored: !!coverBlobKey });
      }
      if (inserted || updated) {
        await queue(ctx, "deck_import", null, {
          inserted, updated,
          cards: cards.filter((c) => c.lifecycle === "deck")
            .map((c) => ({ itemId: c.itemId, title: c.title })),
        });
      }
      ctx.invalidateQueries();
      return { inserted, updated, skipped, cards };
    },
  }),

  bulkDelete: defineAction({
    description: "批量刪除收藏（已封存清理用），並寫入同步佇列。",
    request: z.object({ itemIds: z.array(z.string().min(1)).min(1).max(500) }),
    response: okResponse,
    async handler(ctx, args): Promise<z.infer<typeof okResponse>> {
      const db = ctx.db<typeof schema>();
      for (const id of args.itemIds) {
        await db.update(schema.items)
          .set({ lifecycle: "deleted", updatedAtMs: Date.now() })
          .where(eq(schema.items.itemId, id));
      }
      const syncIds: string[] = [];
      for (const id of args.itemIds) {
        if (!(await isBatchItem(ctx, id))) syncIds.push(id);
      }
      if (syncIds.length) await queue(ctx, "bulk_delete", null, { itemIds: syncIds });
      ctx.invalidateQueries();
      return { ok: true };
    },
  }),

  applyClientPatch: defineAction({
    description: "把 v70 UI 的收藏/封存/已讀/標籤/滑卡判斷寫回資料庫並進同步佇列；牌組候選滑右進收件匣、滑左丟棄、跳過保留、復原回候選。",
    request: z.object({
      itemId: z.string().min(1),
      patch: z.object({
        starred: z.boolean().optional(),
        interested: z.boolean().optional(),
        snoozedUntilMs: z.number().nullable().optional(),
        archived: z.boolean().optional(),
        deleted: z.boolean().optional(),
        unread: z.boolean().optional(),
        tags: z.array(z.string().trim().min(1).max(40)).max(20).optional(),
        // 牌組候選的發現卡滑動方向（v70 資料層手術帶上來）：nope 丟棄、
        // skip 保留候選、undo 復原回候選。一般收藏不帶這個欄位。
        deckAct: z.enum(["nope", "skip", "undo"]).nullable().optional(),
      }),
    }),
    response: okResponse,
    async handler(ctx, args): Promise<z.infer<typeof okResponse>> {
      const db = ctx.db<typeof schema>();
      const p = args.patch;
      const cur = (await db.select().from(schema.items)
        .where(eq(schema.items.itemId, args.itemId)))[0];
      if (!cur) return { ok: true };
      const patch: Partial<ItemRow> = { updatedAtMs: Date.now() };
      const ops: string[] = [];
      // 候選出身：待滑中（lifecycle="deck"）或 importDeck 進來的卡
      // （deckTheme 非 null，滑右進收件匣後復原要回候選靠它判斷）。
      const deckOrigin = cur.lifecycle === "deck" || cur.deckTheme !== null;
      if (p.deckAct && deckOrigin) {
        // 發現卡 unsave 同時帶 interested/starred false，這裡以方向為準，
        // 不讓它把候選誤轉成一般未判斷收藏（那會掉進收件匣）。
        if (p.deckAct === "nope") {
          patch.lifecycle = "deleted"; patch.swipeState = "nope";
          patch.skipUntilMs = null; patch.starred = 0;
          ops.push("swipe_nope");
        } else if (p.deckAct === "skip") {
          patch.lifecycle = "deck"; patch.swipeState = null;
          patch.skipUntilMs = null; patch.starred = 0;
          ops.push("swipe_skip");
        } else {
          patch.lifecycle = "deck"; patch.swipeState = null;
          patch.skipUntilMs = null; patch.starred = 0;
          // undo 復原回牌組前保證有封面（已丟棄卡也一樣），判斷/佇列不變。
          Object.assign(patch, await ensureRowCover(ctx, cur));
          ops.push("swipe_reset");
        }
      } else {
        if (p.starred !== undefined) {
          patch.starred = p.starred ? 1 : 0;
          ops.push(p.starred ? "star" : "unstar");
          // 候選卡在簡報加星＝存入收件匣。
          if (p.starred && cur.lifecycle === "deck") {
            patch.lifecycle = "active"; patch.swipeState = "star";
            patch.skipUntilMs = null;
          }
        }
        if (p.interested !== undefined) {
          patch.swipeState = p.interested ? (p.starred ? "star" : "like") : null;
          if (p.interested) {
            patch.skipUntilMs = null;
            // 滑右存入：候選轉 active；已刪除/封存的發現卡存入
            // （saveDiscovery 帶 archived=false）也回 active。
            if (cur.lifecycle === "deck" || p.archived === false) {
              patch.lifecycle = "active";
            }
          }
          ops.push(p.interested ? "swipe_like" : "swipe_reset");
        }
        if (p.snoozedUntilMs !== undefined) {
          patch.swipeState = p.snoozedUntilMs ? "skip" : null;
          patch.skipUntilMs = p.snoozedUntilMs;
          ops.push(p.snoozedUntilMs ? "swipe_skip" : "swipe_reset");
        }
        if (p.deleted) { patch.lifecycle = "deleted"; ops.push("delete"); }
        else if (p.archived !== undefined) {
          if (p.archived) { patch.lifecycle = "archived"; ops.push("archive"); }
          else if (cur.lifecycle === "deck" && p.interested !== true) {
            // 候選卡點開簡報的 preview patch（archived=false）不算存入，
            // 留在牌組等滑卡判斷，不進收件匣。
          } else if (patch.lifecycle === undefined) {
            patch.lifecycle = "active"; ops.push("unarchive");
          }
        } else if (p.deleted === false && cur.lifecycle !== "deck") {
          patch.lifecycle = "active"; ops.push("unarchive");
        }
      }
      if (p.unread !== undefined) { patch.readState = p.unread ? "unread" : "read"; ops.push(p.unread ? "unread" : "read"); }
      if (p.tags !== undefined) { patch.tags = JSON.stringify(normalizeTags(p.tags)); ops.push("edit_tags"); }
      if (!ops.length) return { ok: true };
      await db.update(schema.items).set(patch).where(eq(schema.items.itemId, args.itemId));
      for (const op of ops) await queueUnlessBatch(ctx, op, args.itemId, p);
      ctx.invalidateQueries();
      return { ok: true };
    },
  }),

  addClientItem: defineAction({
    description: "把 v70 UI 新增/匯入的收藏存入資料庫；連結在站內抓取標題、封面並產生摘要。",
    request: z.object({
      title: z.string().trim().min(1).max(500),
      url: z.string().max(2000).nullable(),
      summary: z.string().max(4000),
      tags: z.array(z.string().max(40)).max(20),
      source: z.string().max(200),
    }),
    response: z.object({ itemId: z.string() }),
    async handler(ctx, args) {
      const db = ctx.db<typeof schema>();
      let domain = "";
      if (args.url) { try { domain = new URL(args.url).hostname; } catch { domain = ""; } }
      const sourceType = args.url ? detectPlatform(domain) : "note";
      const now = Date.now();
      const itemId = crypto.randomUUID();
      // UI 新增的連結在站內完成抓取＋摘要＋封面（已有摘要的匯入列不重抓）。
      const enriched = args.url && !args.summary.trim()
        ? await enrichLink(ctx, itemId, args.url, args.title, domain)
        : null;
      const userTags = normalizeTags(args.tags.filter((t) => t !== "待分類"));
      const fallbackCover = enriched ? null
        : await ensureCover(ctx, { itemId, title: args.title, domain, coverUrl: null });
      const row: ItemRow = {
        itemId,
        title: enriched?.title || args.title, url: args.url, domain, sourceType,
        summary: enriched?.summary || args.summary,
        tags: JSON.stringify(userTags.length ? userTags : (enriched?.tags ?? args.tags)),
        starred: 0, readState: "unread", lifecycle: "active",
        analysisStatus: enriched?.analysisStatus ?? (args.summary.trim() ? "analyzed" : "pending"),
        swipeState: null, skipUntilMs: null,
        coverUrl: enriched?.coverUrl ?? null,
        coverBlobKey: enriched?.coverBlobKey ?? fallbackCover?.coverBlobKey ?? null, deckTheme: null,
        createdAtMs: now, updatedAtMs: now,
      };
      await db.insert(schema.items).values(row);
      await queue(ctx, "add", row.itemId, { title: args.title, url: args.url, sourceType });
      ctx.invalidateQueries();
      return { itemId: row.itemId };
    },
  }),

  saveThemes: defineAction({
    description: "保存滑卡「依主題」清單（新增/編輯/刪除/復原後的全清單，含預設主題），並寫入同步佇列。",
    request: z.object({
      themes: z.array(z.object({
        name: z.string().trim().min(1).max(40),
        pool: z.string().max(40).nullable(),
      })).max(50),
      op: z.enum(["theme_add", "theme_edit", "theme_delete", "themes_update"]),
      detail: z.string().max(200),
    }),
    response: okResponse,
    async handler(ctx, args): Promise<z.infer<typeof okResponse>> {
      const db = ctx.db<typeof schema>();
      const seen = new Set<string>();
      const themes = args.themes.filter((t) => {
        const key = t.name.toLowerCase();
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      });
      const value = JSON.stringify(themes);
      const existing = await db.select().from(schema.kv).where(eq(schema.kv.key, "deck_themes"));
      if (existing.length) {
        await db.update(schema.kv).set({ value }).where(eq(schema.kv.key, "deck_themes"));
      } else {
        await db.insert(schema.kv).values({ key: "deck_themes", value });
      }
      await queue(ctx, args.op, null, { detail: args.detail, themes });
      ctx.invalidateQueries();
      return { ok: true };
    },
  }),

  requestDiscovery: defineAction({
    description: "探索補貨：在站內搜尋真連結、抓封面並產生摘要，寫入滑卡候選（不進收件匣），回傳新增卡數。",
    request: z.object({
      kind: z.enum(["theme", "tag", "platform"]),
      value: z.string().trim().min(1).max(60),
    }),
    response: z.object({
      ok: z.literal(true), inserted: z.number(), skipped: z.number(),
      cards: z.array(z.object({ itemId: z.string(), title: z.string(), url: z.string() })),
    }),
    async handler(ctx, args): Promise<{ ok: true; inserted: number; skipped: number; cards: { itemId: string; title: string; url: string }[] }> {
      const db = ctx.db<typeof schema>();
      await queue(ctx, "discovery_request", null, { kind: args.kind, value: args.value });
      const queries = args.kind === "platform"
        ? [`${args.value} 熱門 推薦`, `${args.value} 最新 精選`, `${args.value} 值得看`]
        : [`${args.value} 最新 推薦`, `${args.value} 開源 專案`, `${args.value} 實用 工具 文章`];
      const results: { title: string; url: string | null; snippet: string | null; is_index_page: boolean }[] = [];
      const seenUrls = new Set<string>();
      for (const query of queries) {
        try {
          const found: unknown = await ctx.tool.web_search(query);
          const parsed = z.object({
            content: z.object({
              results: z.array(z.object({
                title: z.string(), url: z.string().nullable(),
                snippet: z.string().nullable(), is_index_page: z.boolean(),
              })),
            }),
          }).safeParse(found);
          if (parsed.success) {
            for (const r of parsed.data.content.results) {
              if (r.url && !seenUrls.has(r.url)) { seenUrls.add(r.url); results.push(r); }
            }
          }
        } catch { /* 單組查詢失敗不擋其他組 */ }
      }
      const existing = await db.select().from(schema.items);
      // 同頁不同寫法（http/https、:443、尾斜線）視為同一張，避免重複卡。
      const canon = (u: string) => {
        try {
          const x = new URL(u);
          return `${x.hostname.replace(/^www\./, "")}${x.pathname.replace(/\/+$/, "")}${x.search}`;
        } catch { return u; }
      };
      const haveUrls = new Set(existing.map((r) => r.url).filter(Boolean).map((u) => canon(u as string)));
      const haveTitles = new Set(existing.map((r) => r.title.trim().toLowerCase()));
      const theme = args.kind === "platform" ? args.value : args.value;
      let inserted = 0;
      let skipped = 0;
      const cards: { itemId: string; title: string; url: string }[] = [];
      for (const r of results) {
        if (inserted >= 8) break;
        if (!r.url || r.is_index_page || haveUrls.has(canon(r.url)) || haveTitles.has(r.title.trim().toLowerCase())) { skipped++; continue; }
        let domain = "";
        try { domain = new URL(r.url).hostname; } catch { skipped++; continue; }
        const itemId = crypto.randomUUID();
        const meta = await fetchMeta(r.url);
        const title = (meta.title || r.title).slice(0, 500);
        const ai = await analyze(ctx, {
          title, url: r.url,
          description: meta.description || (r.snippet ?? ""), text: meta.text,
        });
        const summary = ai?.summary || meta.description || (r.snippet ?? "").slice(0, 600);
        if (!summary.trim()) { skipped++; continue; }
        const cover = await ensureCover(ctx, { itemId, title, domain, coverUrl: meta.coverUrl });
        const now = Date.now();
        await db.insert(schema.items).values({
          itemId, title, url: r.url, domain,
          sourceType: detectPlatform(domain),
          summary,
          tags: JSON.stringify(normalizeTags([theme, ...(ai?.tags ?? [])]).slice(0, 5)),
          starred: 0, readState: "unread", lifecycle: "deck",
          analysisStatus: "analyzed", swipeState: null, skipUntilMs: null,
          coverUrl: cover.coverUrl, coverBlobKey: cover.coverBlobKey, deckTheme: theme,
          createdAtMs: now, updatedAtMs: now,
        });
        haveUrls.add(canon(r.url));
        haveTitles.add(title.trim().toLowerCase());
        inserted++;
        cards.push({ itemId, title, url: r.url });
      }
      if (inserted) await queue(ctx, "deck_import", null, { inserted, theme, source: "discovery" });
      ctx.invalidateQueries();
      return { ok: true, inserted, skipped, cards };
    },
  }),

  repairCoversAndTags: defineAction({
    description: "修復既有收藏：標籤正規化去重；外部封面網址抓回存自有 blob，抓不到換文字封面，回傳逐張檢查結果。",
    request: z.object({}),
    response: z.object({
      cards: z.array(z.object({
        itemId: z.string(), title: z.string(), lifecycle: z.string(),
        cover: z.enum(["real", "text", "batch-asset"]),
        tags: z.array(z.string()),
      })),
    }),
    async handler(ctx) {
      const db = ctx.db<typeof schema>();
      const allRows = await db.select().from(schema.items).orderBy(desc(schema.items.createdAtMs));
      // 無封面卡（含已丟棄的殘留卡）優先修，逾時也不會輪不到最舊的卡；
      // 不動 lifecycle/swipeState/sync_queue，只補封面與標籤去重。
      const rows = [...allRows].sort((a, b) =>
        Number(!!a.coverBlobKey) - Number(!!b.coverBlobKey));
      const cards: { itemId: string; title: string; lifecycle: string; cover: "real" | "text" | "batch-asset"; tags: string[] }[] = [];
      for (const r of rows) {
        const tags = normalizeTags(safeTags(r.tags));
        const patch: Partial<ItemRow> = {};
        if (JSON.stringify(tags) !== JSON.stringify(safeTags(r.tags))) patch.tags = JSON.stringify(tags);
        const isBatch = safeTags(r.tags).some((t) => BATCH_TAGS.includes(t));
        let cover: "real" | "text" | "batch-asset";
        if (isBatch) {
          cover = "batch-asset"; // 批次卡封面走 client assets，不覆寫
        } else if (r.coverBlobKey && !isTextCoverKey(r.coverBlobKey)) {
          cover = "real";
        } else if (r.coverBlobKey) {
          cover = "text"; // 已有文字封面即有保證，不重抓（避免修復逾時）
        } else {
          // 完全無封面：先試已存的外部網址，再試重抓頁面 og:image，
          // 都抓不到就補文字封面，絕不留外部網址顯示。
          let key: string | null = null;
          let sourceUrl = r.coverUrl;
          if (sourceUrl) key = await storeCover(ctx, r.itemId, sourceUrl);
          if (!key && r.url) {
            const meta = await fetchMeta(r.url);
            if (meta.coverUrl && meta.coverUrl !== sourceUrl) {
              sourceUrl = meta.coverUrl;
              key = await storeCover(ctx, r.itemId, meta.coverUrl);
            }
          }
          if (key) {
            patch.coverBlobKey = key;
            patch.coverUrl = sourceUrl;
            cover = "real";
          } else if (r.coverBlobKey) {
            cover = "text";
          } else {
            patch.coverBlobKey = await storeTextCover(ctx, r.itemId, r.title, r.domain);
            cover = "text";
          }
        }
        if (Object.keys(patch).length) {
          patch.updatedAtMs = Date.now();
          await db.update(schema.items).set(patch).where(eq(schema.items.itemId, r.itemId));
        }
        cards.push({ itemId: r.itemId, title: r.title, lifecycle: r.lifecycle, cover, tags });
      }
      ctx.invalidateQueries();
      return { cards };
    },
  }),

  listSyncQueue: defineAction({
    description: "列出待同步回 VM 資料庫的操作（給 Omi 同步用）。",
    request: z.object({ limit: z.number().int().positive().max(500).default(200) }),
    response: z.object({
      ops: z.array(z.object({
        id: z.number(), op: z.string(), itemId: z.string().nullable(),
        payload: z.string(), createdAtMs: z.number(),
      })),
    }),
    async handler(ctx, args) {
      const rows = await ctx.db<typeof schema>().select().from(schema.syncQueue)
        .where(isNull(schema.syncQueue.syncedAtMs))
        .orderBy(asc(schema.syncQueue.id)).limit(args.limit);
      const batchIds = new Set(
        (await ctx.db<typeof schema>().select({ id: schema.items.itemId, tags: schema.items.tags }).from(schema.items))
          .filter((r) => safeTags(r.tags).some((t) => BATCH_TAGS.includes(t)))
          .map((r) => r.id),
      );
      return {
        ops: rows
          .filter((r) => !(r.itemId && batchIds.has(r.itemId)))
          .map((r) => ({ id: r.id, op: r.op, itemId: r.itemId, payload: r.payload, createdAtMs: r.createdAtMs })),
      };
    },
  }),

  markSynced: defineAction({
    description: "把指定的同步佇列操作標記為已同步回 VM 資料庫。",
    request: z.object({ ids: z.array(z.number().int().positive()).min(1).max(500) }),
    response: okResponse,
    async handler(ctx, args): Promise<z.infer<typeof okResponse>> {
      const db = ctx.db<typeof schema>();
      for (const id of args.ids) {
        await db.update(schema.syncQueue).set({ syncedAtMs: Date.now() }).where(eq(schema.syncQueue.id, id));
      }
      ctx.invalidateQueries();
      return { ok: true };
    },
  }),
} satisfies ActionsModule;
