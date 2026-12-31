// Loader shell only. The UI is OmniKeep「標籤＋簡報」v70 verbatim (see v70.ts);
// this file fetches the real items, maps them into v70's item shape, injects
// v70's style/scripts in the original order, and bridges v70 mutations back
// to server actions (DB + sync queue). No UI is re-implemented here.
import { useEffect, useRef, useState } from "react";
import { api, type ApiResponse } from "./api";
import { coverFor, coverPosFor } from "./covers";
import { V70_APP_JS, V70_APPEARANCE_JS, V70_DECK_JS, V70_GUARD_JS, V70_LOGO_JS, V70_PRESS_JS, V70_STYLE } from "./v70";

type Item = ApiResponse<typeof api, "getState">["items"][number];

// sourceType＝v70 deck 平台 key（21 平台）；舊值 x_post/web 一併對映。
const FORMAT: Record<string, string> = {
  youtube: "影片", tiktok: "影片", twitch: "影片",
  github: "專案", huggingface: "專案",
  x: "貼文", x_post: "貼文", threads: "貼文", instagram: "貼文",
  facebook: "貼文", linkedin: "貼文", reddit: "貼文", note: "貼文",
  spotify: "音訊", podcast: "音訊",
  hackernews: "文章", producthunt: "文章", medium: "文章", substack: "文章",
  dev: "文章", arxiv: "文章", rss: "文章", article: "文章", web: "文章",
};
const PLATFORM_NAME: Record<string, string> = {
  youtube: "YouTube", github: "GitHub", x: "X", x_post: "X", reddit: "Reddit",
  hackernews: "Hacker News", producthunt: "Product Hunt", threads: "Threads",
  instagram: "Instagram", tiktok: "TikTok", facebook: "Facebook",
  linkedin: "LinkedIn", medium: "Medium", substack: "Substack", dev: "DEV",
  arxiv: "arXiv", huggingface: "Hugging Face", twitch: "Twitch",
  spotify: "Spotify", podcast: "Podcast", rss: "RSS", article: "文章",
};
function platformKey(sourceType: string): string {
  if (sourceType === "x_post") return "x";
  if (sourceType === "web") return "article";
  return sourceType;
}

function dayDiff(ms: number): number {
  const a = new Date(); a.setHours(0, 0, 0, 0);
  const b = new Date(ms); b.setHours(0, 0, 0, 0);
  return Math.round((a.getTime() - b.getTime()) / 86400000);
}
function groupOf(ms: number): string {
  const d = dayDiff(ms);
  if (d <= 0) return "今天";
  if (d === 1) return "昨天";
  if (d < 7) return "本週稍早";
  const t = new Date(ms);
  return `${t.getMonth() + 1} 月 ${t.getDate()} 日`;
}
function publishedOf(ms: number): string {
  const d = dayDiff(ms);
  if (d <= 0) return "今天";
  if (d === 1) return "昨天";
  if (d < 7) return `${d} 天前`;
  if (d < 30) return `${Math.floor(d / 7)} 週前`;
  return `${Math.floor(d / 30)} 個月前`;
}
function sentences(summary: string): string[] {
  if (!summary.trim()) return [];
  const parts = summary.split(/(?<=[。！？；])/).map((s) => s.trim()).filter(Boolean);
  return parts.length ? parts : [summary];
}

// 內部批次標記（體驗批次20261226／重選批次20261227 這類）：資料層保留供
// 同步排除，所有畫面（滑卡／收件匣／詳情／標籤篩選）都不顯示——在餵給
// v70 前過濾，標籤編輯寫回時再補回（見 __okSyncPatch），DB 不受影響。
const INTERNAL_TAG_RE = /^(體驗|重選)批次\d{8}$/;
const visibleTags = (tags: string[]) => tags.filter((t) => !INTERNAL_TAG_RE.test(t));
const internalTags = (tags: string[]) => tags.filter((t) => INTERNAL_TAG_RE.test(t));

function toV70(it: Item, id: number) {
  const sents = sentences(it.summary);
  const points = sents.slice(0, 3).map((s) => [s.replace(/[。；]$/, ""), s]);
  const t = new Date(it.createdAtMs);
  return {
    id,
    group: groupOf(it.createdAtMs),
    ts: it.createdAtMs,
    time: `${String(t.getHours()).padStart(2, "0")}:${String(t.getMinutes()).padStart(2, "0")}`,
    format: FORMAT[it.sourceType] ?? "文章",
    source: PLATFORM_NAME[it.sourceType] ??
      (it.domain.replace(/^www\./, "") || (it.sourceType === "note" ? "筆記" : "網頁")),
    domain: it.domain.replace(/^www\./, ""),
    title: it.title,
    summary: it.summary,
    conclusion: sents[0] ?? it.summary,
    points,
    tags: visibleTags(it.tags),
    minutes: Math.max(1, Math.round(it.summary.length / 300)),
    published: publishedOf(it.createdAtMs),
    // 封面：DB 存的（自有 blob）優先，批次卡走 assets 對映。
    cover: it.coverUrl ?? coverFor(it.itemId, it.sourceType, it.tags),
    coverPos: coverPosFor(it.itemId),
    url: it.url,
    repo: it.sourceType === "github" && it.url
      ? it.url.replace(/^https?:\/\/github\.com\//, "") : null,
    unread: it.readState === "unread",
    starred: it.starred,
    // 牌組候選（lifecycle="deck"）只進發現池待滑：preview 擋收件匣/
    // 搜尋/佇列，archived+deleted 擋封存清單與相關推薦；滑右存入時
    // v70 saveDiscovery 會把三個旗標清掉進收件匣。
    archived: it.lifecycle !== "active",
    deleted: it.lifecycle === "deleted" || it.lifecycle === "deck",
    preview: it.lifecycle === "deck",
    interested: it.swipeState === "like" || it.swipeState === "star",
    snoozedUntil: it.skipUntilMs,
    pending: it.analysisStatus === "pending",
  };
}

type V70Item = ReturnType<typeof toV70>;
type Patch = Record<string, unknown>;

type DeckTheme = { name: string; pool: string | null };

type DiscoveryCard = {
  discovery: true; deckCandidate: boolean; theme: string; platform: string; format: string;
  source: string; sourceLabel: string; title: string; summary: string;
  conclusion: string; points: string[][]; tags: string[]; minutes: number;
  duration: null; published: string; cover: string | null; coverPos: string; url: string | null;
  repo: string | null; interested: boolean; starred: boolean;
};

declare global {
  interface Window {
    __okRealItems?: V70Item[];
    __okDiscoveryCards?: DiscoveryCard[];
    __okSyncPatch?: (id: number, patch: Patch) => void;
    __okSyncAdd?: (it: { id: number; title: string; url?: string | null; summary?: string; tags?: string[]; source?: string }) => void;
    __okSyncBulkDelete?: (ids: number[]) => void;
    __okSyncThemes?: (themes: DeckTheme[]) => void;
    __okSyncDiscovery?: (kind: string, value: string) => void;
  }
}

const THEMES_KEY = "omnikeep-deck-themes";
const DEFAULT_THEME_NAMES = ["AI 工具", "開源專案", "前端", "生產力", "Muse"];

function parseThemes(raw: string | null): DeckTheme[] | null {
  if (!raw) return null;
  try {
    const v: unknown = JSON.parse(raw);
    if (!Array.isArray(v)) return null;
    return v.flatMap((t) => {
      if (typeof t === "string" && t.trim()) return [{ name: t.trim(), pool: null }];
      if (t && typeof t === "object" && typeof (t as DeckTheme).name === "string") {
        const o = t as DeckTheme;
        return o.name.trim() ? [{ name: o.name.trim(), pool: typeof o.pool === "string" ? o.pool : null }] : [];
      }
      return [];
    });
  } catch {
    return null;
  }
}

// 清空副作用修復（2026-12-26 清單全修）：偏好回到清空前值，只種一次
// （marker 守衛，之後使用者改的偏好不再被覆寫）。v70 偏好存 localStorage：
// layout/view/fields/behavior 四把 key，形狀照 v70 okPref/okLoadFieldState。
function restorePrefsOnce() {
  try {
    if (localStorage.getItem("omnikeep-prefs-restored-20261226")) return;
    const conds = (patch: Record<string, unknown>) => ({
      formats: [], tags: [], platforms: [], sources: [], keywords: [],
      starred: false, unread: false, ...patch,
    });
    localStorage.setItem("omnikeep-layout", "card");
    localStorage.setItem("omnikeep-view-v1", JSON.stringify({
      tag: "全部", unread: false, starred: false, sort: "new",
      formats: [], summary: true, tags: false,
    }));
    localStorage.setItem("omnikeep-fields-v1", JSON.stringify({
      fields: [
        { id: "all", name: "全部", match: "all", conds: conds({}) },
        { id: "unread", name: "未讀", match: "all", conds: conds({ unread: true }) },
        { id: "starred", name: "收藏", match: "all", conds: conds({ starred: true }) },
        { id: "video", name: "影片", match: "all", conds: conds({ formats: ["影片"] }) },
      ],
      active: "all",
    }));
    localStorage.setItem("omnikeep-behavior-v1", JSON.stringify({
      auto: true, haptics: true,
      swipe: [
        { key: "star", on: true }, { key: "archive", on: true }, { key: "more", on: true },
      ],
    }));
    localStorage.setItem("omnikeep-haptics", "1");
    localStorage.setItem("omnikeep-prefs-restored-20261226", "1");
  } catch { /* localStorage 不可用時 v70 用預設值（同樣是清空前值） */ }
}

// 2026-12-27 KAI 實機截圖修復（loader 層覆寫，不動 v70 原始樣式）：
// 1) 滑卡摘要第 4 行被切一半：deck-body 是 flex column、卡高固定，內容
//    超高時 overflow:hidden 的 clamp 區塊（min-height 自動為 0）被 flex
//    壓縮到非整數行高，字切在中間且無省略號。修：標題/來源/摘要/標籤列
//    flex:none，高度恆為行數×行高（行高改整數 px）。
//    收件匣卡片摘要 clamp 在一般流、詳情摘要全文可收合，不在固定高 flex
//    欄內，無同類裁切（已查全部 line-clamp 規則，僅 deck 在固定高容器）。
// 2) 標籤限一行：滑卡/收件匣/詳情標籤列 nowrap，超出由下方量測 script
//    收成「+N」表示其餘數量，三處恆單行不換行；詳情編輯模式改單行
//    橫捲，全部標籤仍可移除。
const FIX_CSS = `
.deck-body h3{flex:none;line-height:29px}
.deck-source{flex:none}
.deck-summary{flex:none;line-height:23px}
.deck-meta{flex:none;flex-wrap:nowrap;overflow:hidden}
.card-tags,.brief-tags{flex-wrap:nowrap;overflow:hidden}
.brief-tags:has(.tag-remove){overflow-x:auto;scrollbar-width:none}
.ok-tag-hidden{display:none!important}
.tag-chip.ok-more{flex:none}
.brief-tags .tag-edit-btn{flex:none;white-space:nowrap}
@media (max-height:720px){.deck-body h3{line-height:26px}}
/* 2026-12-27 KAI 詳情頁 bug 修復（同 loader 覆寫層）：
   1) sheet 沒滿版＋標題穿透：glisse snap 0.95 半透明玻璃面板，上下露出
      底層卡片、sticky 頂欄半透明讓標題透出。改滿版實底（--bg）、
      無 transform（同 field-sheet 既有先例）、頂欄實底、把手隱藏。
   2) 摘要被底欄切：lg-sheet-body 自帶 padding＋overflow-y:auto 與
      .sheet-scroll 雙層捲動，sheet-col height:100% 再疊 body padding
      溢出面板，底欄膠囊蓋住摘要尾行、標籤列掉到膠囊下方。改 body
      零 padding 不捲，捲動只剩 .sheet-scroll 一層，底欄 flex:none
      在捲動區外，捲到底 padding-bottom 40 全文可見。
   3) 右側捲軸外露：glisse 自製 .lg-scroller＋原生捲軸全 App 隱藏。
   4) 原文網址列：網址本身超連結＋旁邊分享鈕（下方 script 組裝），
      頁尾重複的「開啟原文」連結隱藏。 */
*{scrollbar-width:none!important}
*::-webkit-scrollbar{display:none!important;width:0;height:0}
.lg-scroller{display:none!important}
.brief-sheet .lg-sheet-panel.lg-glass{
  inset:0;width:min(100%,430px);max-width:none;height:100%!important;
  max-height:none;margin:0 auto;border-radius:0;
  background-color:var(--bg);background-image:none;
  -webkit-backdrop-filter:none;backdrop-filter:none;
  transform:none!important;will-change:auto;box-shadow:none}
.brief-sheet .lg-sheet-panel>.lg-drawn{display:none}
.brief-sheet .lg-sheet-handle{display:none}
.brief-sheet .lg-sheet-scroll{min-height:0;margin-top:0!important}
.brief-sheet .sheet-scroll,.brief-sheet .lg-sheet-body{outline:none}
.brief-sheet .lg-scroll-edge{display:none!important}
.brief-sheet .lg-scroll[data-soften]>:not(.lg-scroll-edge){
  -webkit-mask-image:none!important;mask-image:none!important}
.brief-sheet .lg-sheet-body{padding:0;overflow:hidden;min-height:0}
.brief-sheet .sheet-col{height:100%;min-height:0}
.brief-sheet .sheet-scroll{
  padding:0 16px 24px;overscroll-behavior:contain;overflow-x:hidden}
.brief-top{
  background:var(--bg);
  -webkit-backdrop-filter:none;backdrop-filter:none;
  margin:0 -16px;
  padding:calc(10px + env(safe-area-inset-top,0px)) 12px 10px}
.brief-bottom{
  padding:8px 12px calc(14px + max(env(safe-area-inset-bottom,0px),var(--bottom-padding,0px)))}
.share-panel,.card-menu{
  background:var(--pop);
  -webkit-backdrop-filter:none;backdrop-filter:none}
.orig-link.foot{display:none}
/* 2026-12-28 詳情逐元件定版（照元件挑選頁 omnikeep-xiang-qing-ye-
   yuan-jian-duo-ban V5 預設組裝預覽原始碼，顏色走既有 token 三檔共用）：
   1 頂欄 A 返回＋來源＋⋯ 2 封面全寬出血（KAI 更正維持）16:9
   3 標題 B 中標 22＋來源徽章 4 摘要 A 無框三行＋展開
   5 標籤 A 膠囊一行＋N 6 原文 A 網址超連結＋分享鈕
   7 操作列 E 膠囊浮動底欄 8 分頁 B 內容／詳情底線 tabs
   9 分享面板 B 圖示格 10 字體 A 無襯線現代。三型態同骨架。 */
.brief-top.okv5-top{gap:6px;border-bottom:1px solid var(--w07);
  box-shadow:none}
.brief-top.okv5-top .brief-top-btn{width:38px;height:38px}
.okv5-srcpill{display:flex;align-items:center;gap:7px;font-size:15px;
  font-weight:600;color:var(--ink);min-width:0}
.okv5-srcpill>span:last-child{white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis}
.okv5-srcpill .plogo{width:22px;height:22px;border-radius:7px}
.okv5-srcpill .plogo svg{width:22px;height:22px}
.okv5-sp{flex:1}
.okv5-titleblock{padding-top:16px}
.okv5-title{font-size:22px;font-weight:700;line-height:1.35;margin:0}
.okv5-badgerow{display:flex;align-items:center;gap:8px;margin-top:10px;
  min-width:0}
.okv5-meta{font-size:13px;color:var(--muted);white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
.okv5-cover{position:relative;margin:16px -16px 0}
.okv5-cover img{display:block;width:100%;aspect-ratio:16/9;
  object-fit:cover;background:var(--surface2)}
.okv5-tabs{display:flex;margin:0 -16px;background:var(--bg);
  border-bottom:1px solid var(--w07);position:sticky;z-index:4;
  top:calc(59px + env(safe-area-inset-top,0px))}
.okv5-tabs.nocover{margin-top:16px}
.okv5-tabs button{flex:1;padding:12px 0 10px;font-size:15px;
  font-weight:600;color:var(--faint);position:relative;min-height:44px}
.okv5-tabs button.on{color:var(--ink)}
.okv5-tabs button.on::after{content:"";position:absolute;left:50%;
  transform:translateX(-50%);bottom:-1px;width:34px;height:2.5px;
  border-radius:2px;background:var(--accent)}
.okv5-pane{padding-top:16px}
.okv5-sum{font-size:15px;line-height:1.65;color:var(--ink2);margin:0}
.okv5-sum.clamp3{display:-webkit-box;-webkit-line-clamp:3;
  -webkit-box-orient:vertical;overflow:hidden}
.okv5-more{color:var(--accent);font-size:15px;font-weight:600;
  padding:4px 2px;min-height:36px}
.okv5-why{margin-top:12px;font-size:13.5px;line-height:1.6;
  color:var(--muted)}
.brief-tags.okv5-chips{margin-top:16px;gap:7px}
.brief-tags.okv5-chips .tag-chip{height:auto;padding:6px 13px;
  font-size:13.5px;font-weight:500;background:var(--card);
  color:var(--ink2);border-radius:999px;flex:none;white-space:nowrap}
.brief-tags.okv5-chips .tag-chip.ok-more{color:var(--muted)}
.okv5-urlline{display:flex;align-items:center;gap:8px;margin-top:16px}
.okv5-url{flex:1;min-width:0;display:flex;align-items:center;gap:7px;
  color:var(--accent);font-size:14.5px;font-weight:500;
  text-decoration:none;padding:8px 0}
.okv5-url:active{opacity:.6}
.okv5-url-ic{flex:none;display:flex}
.okv5-url-ic svg{width:17px;height:17px;stroke-width:2.2}
.okv5-url-tx{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.okv5-url-share{flex:none;width:38px;height:38px;border-radius:50%;
  display:flex;align-items:center;justify-content:center;
  background:var(--w08);color:var(--ink)}
.okv5-url-share:active{background:var(--w12)}
.okv5-url-share svg{width:20px;height:20px;stroke-width:2.2}
.okv5-sect{margin-top:24px}
.okv5-sect:first-child{margin-top:0}
.okv5-sect>h3{font-size:12px;letter-spacing:.12em;color:var(--faint);
  font-weight:700;margin:0 0 12px}
.brief-tags.okv5-tagedit{flex-wrap:wrap;overflow:visible;gap:7px}
.brief-tags.okv5-tagedit .tag-chip{height:auto;padding:6px 13px;
  font-size:13.5px;font-weight:500;background:var(--card);
  color:var(--ink2);border-radius:999px}
.brief-tags.okv5-tagedit .tag-edit-btn{height:auto;padding:6px 4px;
  font-size:13.5px}
.okv5-fmt{border:1px solid var(--w10);border-radius:14px;overflow:hidden;
  list-style:none;margin:0;padding:0}
.okv5-fmt li{display:flex;align-items:center;gap:12px;padding:12px 16px;
  font-size:14px;color:var(--ink2)}
.okv5-fmt li+li{border-top:1px solid var(--w07)}
.okv5-fmt svg{width:20px;height:20px;flex:none;color:var(--muted);stroke-width:2}
.okv5-fmt a{color:var(--ink2);text-decoration:none}
.okv5-fmt .st{margin-left:auto;font-size:12px;color:#2fbf71;font-weight:600;
  flex:none;max-width:45%;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis}
.okv5-fmt .st.dim{color:var(--faint)}
.okv5-kv{display:flex;justify-content:space-between;gap:16px;padding:10px 0;
  border-bottom:1px solid var(--w07);font-size:13.5px}
.okv5-kv span:first-child{color:var(--faint);flex:none}
.okv5-kv span:last-child{text-align:right;color:var(--ink2);min-width:0}
.brief-sheet .brief-bottom.okv5-bottom{padding:12px 0
  calc(14px + max(env(safe-area-inset-bottom,0px),var(--bottom-padding,0px)))}
.okv5-capsule{display:flex;margin:0 14px;background:var(--pop);
  border:1px solid var(--w10);border-radius:999px;padding:5px 8px;
  box-shadow:0 10px 28px rgba(0,0,0,.45)}
.okv5-bb{flex:1;display:flex;flex-direction:column;align-items:center;
  gap:2px;padding:7px 0 5px;font-size:11px;font-weight:500;
  color:var(--ink2);border-radius:999px;min-height:48px;
  justify-content:center}
.okv5-bb svg{width:23px;height:23px;stroke-width:2.1}
.okv5-bb.on{color:var(--star-text)}
.okv5-bb:active{background:var(--w08)}
/* 分享面板 B 圖示格：4 欄格、52px 圓角 16 圖示磚（品牌色保留） */
.share-targets{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;
  overflow:visible;padding:14px 12px 2px}
.share-target{width:auto;padding:6px 0;gap:7px;font-size:12px}
.share-target .share-ico{width:52px;height:52px;border-radius:16px}
@media (min-width:520px){
  .brief-sheet .lg-sheet-panel.lg-glass{
    border-left:1px solid var(--w10);border-right:1px solid var(--w10)}}
/* 2026-12-29 按鈕系統定版（KAI 更正：參考 Muse App 同款，非泛 iOS
   HIG；照 Muse「裝置」頁 402 寬截圖對齊）。不重刻版面，loader 覆寫層
   統一；定案底欄 glisse 膠囊、頂欄欄位膠囊＋雙 icon 膠囊、詳情膠囊
   浮動底欄、分享圖示格原樣不動。
   根源：glisse 開關本體＝玻璃橢圓 thumb＋灰色 --toggle-on track，
   尺寸/顏色全錯；下方 !important 鎖死 Muse 規格，glisse spring 寫的
   inline transform 蓋不過。 */
/* 開關 Muse 同款寬膠囊 64×36、開藍色實底、thumb 白色寬橢圓靠右；
   關深灰底 thumb 靠左 */
.lg-switch{width:64px!important;height:36px!important;flex:none}
.lg-switch .lg-switch-bed{inset:0!important}
.lg-switch .lg-switch-inset{display:none!important}
.lg-switch .lg-switch-track{inset:0!important;
  background:color-mix(in srgb,var(--ink) 24%,transparent)}
.lg-switch .lg-switch-fill{inset:0!important;background:#0a84ff}
.lg-switch .lg-switch-thumb{width:40px!important;height:28px!important;
  left:4px!important;top:4px!important;border-radius:999px!important;
  transform:none!important;transition:transform .25s ease;
  -webkit-backdrop-filter:none!important;backdrop-filter:none!important;
  box-shadow:0 2px 6px rgba(0,0,0,.28)}
.lg-switch[aria-checked="true"] .lg-switch-thumb{
  transform:translateX(16px)!important}
.lg-switch .lg-thumb-face{opacity:1!important;background:#fff;
  border-radius:999px}
.lg-switch .lg-drawn{display:none!important}
.lg-switch:disabled{opacity:.35}
/* 設定列 Muse 同款：列高 72、標題 17 regular、副標 15 灰、
   chevron 20 灰、分隔線內縮對齊文字起點（左 icon 由下方 script 補） */
.set-wrap{padding:12px 16px 4px}
.set-group{margin-bottom:28px}
.set-gt{font-size:15px;font-weight:400;color:var(--muted);
  letter-spacing:0;margin:0 16px 10px}
.set-list{border-radius:28px}
.set-row{min-height:72px;padding:14px 20px;gap:14px}
.set-row+.set-row::before{left:62px;right:20px}
.set-t b{font-size:17px;font-weight:400;line-height:1.35}
.set-t small{font-size:15px;margin-top:3px}
.set-v{font-size:15px}
.set-note{font-size:14px;margin:10px 16px 0}
.ok-set-ico{flex:none;width:28px;height:28px;display:flex;
  align-items:center;justify-content:center;color:var(--ink)}
.ok-set-ico svg{width:26px;height:26px;stroke-width:1.8}
.set-chev{flex:none;width:20px;height:20px;font-size:0;color:transparent;
  background:var(--muted);margin-right:0;
  -webkit-mask:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M9 4l8 8-8 8'/%3E%3C/svg%3E") center/contain no-repeat;
  mask:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M9 4l8 8-8 8'/%3E%3C/svg%3E") center/contain no-repeat}
/* 頂欄圓形玻璃鈕直徑 56、深灰玻璃底、icon 白 stroke 粗（詳情頂欄） */
.brief-top.okv5-top .brief-top-btn{width:56px;height:56px;
  border-radius:50%;background:var(--glass);
  box-shadow:inset 0 0 0 1px var(--w10)}
.brief-top.okv5-top .brief-top-btn svg{width:24px;height:24px;
  stroke-width:2.4}
.okv5-tabs{top:calc(77px + env(safe-area-inset-top,0px))}
/* 圖示鈕觸控區 44、icon 22 stroke 2.2 */
.card-menu-btn{width:44px;height:44px}
.okv5-url-share{width:44px;height:44px}
.okv5-url-share svg{width:22px;height:22px}
/* chip Muse 原生：大圓角實底、字重 medium、按壓變暗 */
.tag-chip,.tag-sheet-chip,.view-pop .tag-sheet-chip,
.menu-tags .tag-sheet-chip,.brief-tags .tag-chip,
.brief-tags.okv5-chips .tag-chip,.tag-chip.card-tag{
  height:34px;padding:0 14px;font-size:14px;font-weight:500;
  border-radius:999px;display:inline-flex;align-items:center}
.brief-tags.okv5-tagedit .tag-chip{height:34px;padding:0 14px;
  font-size:14px}
/* Segmented 總高 36（tab 32＋inset 2×2）、選中實底 */
.set-row .lg-segmented,.view-row .lg-segmented,
.field-sec .lg-segmented,.view-pop .view-row .lg-segmented{
  --lg-tab-height:32px;--lg-tab-inset:2px;--lg-thumb-inset:0px}
.lg-segmented .lg-segmented-thumb{opacity:1}
/* 主要/次要按鈕 Muse 原生：高 52、全圓角、實底、字重 medium */
.field-primary,.confirm-actions button,.share-copy,.field-ghost,
.field-danger,.field-mini-btn,.set-restore,.done-theme-save{
  min-height:52px;border-radius:999px;font-weight:500}
.arch-del-btn{min-height:44px;border-radius:999px;font-weight:500}
.done-chip,.done-platform,.done-more{min-height:46px;font-weight:500}
.done-theme-form input,.done-theme-cancel{min-height:52px;height:52px}
.menu-row{min-height:48px;border-radius:12px;font-weight:400}
/* 字級整體降一階，與 Muse 同屏並排同一套 */
.page-head h1{font-size:26px;font-weight:700}
.group-head h2{font-size:17px;font-weight:600}
.card-title h3{font-weight:500}
.deck-done h2{font-size:24px;font-weight:700}
/* 按壓變暗＋disabled 統一（底欄/頂欄膠囊/滑卡大鈕各自定案不碰） */
.tag-chip,.tag-sheet-chip,.field-primary,.field-ghost,.field-danger,
.field-mini-btn,.confirm-actions button,.share-copy,.set-restore,
.arch-del-btn,.done-chip,.done-platform,.done-theme-save{
  transition:transform .15s ease,opacity .15s ease,background .15s ease}
.tag-chip:active,.tag-sheet-chip:active,.field-primary:active,
.field-ghost:active,.field-danger:active,.field-mini-btn:active,
.confirm-actions button:active,.share-copy:active,.set-restore:active,
.arch-del-btn:active,.done-theme-save:active{
  transform:scale(.97);opacity:.8}
button:disabled{opacity:.35}
button:disabled:active{transform:none}
/* 2026-12-29 深度檢查 P1/P2（loader 覆寫層）：
   五分頁捲到底留白＝底欄 64＋下距＋宿主底欄/safe-area＋呼吸 58；
   滑卡提示移卡外上方（不遮標籤）；設定副標單行、版本列單行高；
   開關關閉態深灰 track；讚/倒讚/復原圓底；Toast 避操作列；
   頂欄間距對內容邊距 16、右上齒輪整併為檢視（設定只留底欄）；
   大標 24/700 對 Muse；詳情來源去重（留頂欄）；
   為什麼推給你改自然註記塊；輸入 focus 膠囊 outline；
   新增頁 52px 全圓角「存入」文字鈕。 */
.app{padding-bottom:calc(128px + max(env(safe-area-inset-bottom,0px),var(--bottom-padding,0px)))}
button,article{scroll-margin-bottom:148px}
.deck-done{padding-bottom:48px}
.topbar{column-gap:8px;padding:calc(8px + env(safe-area-inset-top,0px)) 16px 10px}
.topbar .view-btn-wrap{flex:0 0 56px;width:56px}
.topbar .lg-button{justify-content:center;width:56px}
.topbar .lg-button>svg:last-of-type{display:none}
.page-head{padding:20px 16px 8px}
.page-head h1{font-size:24px;font-weight:700;letter-spacing:-.02em}
.page-head p{font-size:15px;margin-top:6px}
.set-t b:not(.set-item-title),.set-t small{
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.set-row:not(:has(small)){min-height:60px}
.lg-switch .lg-switch-track{
  background:color-mix(in srgb,var(--ink) 14%,var(--bg))}
.deck-hint{bottom:auto;white-space:nowrap;
  top:calc(66px + env(safe-area-inset-top,0px))}
.deck-hint.gone{transform:translate(-50%,-6px)}
.deck-actions{gap:18px}
.deck-btn,.deck-undo{width:64px;height:64px;border-radius:50%;
  background:var(--card);box-shadow:inset 0 0 0 1px var(--w10)}
.deck-btn:active,.deck-undo:active{transform:scale(.92);filter:none}
.toast-wrap{bottom:calc(104px + max(env(safe-area-inset-bottom,0px),var(--bottom-padding,0px)))}
body:has(.brief-sheet) .toast-wrap{
  bottom:calc(164px + max(env(safe-area-inset-bottom,0px),var(--bottom-padding,0px)))}
.lg-input:focus-within{outline:2px solid var(--accent);outline-offset:2px}
.lg-input input:focus{outline:none}
input:not(.lg-input input):focus,textarea:focus{
  outline:2px solid var(--accent);outline-offset:2px}
.okv5-badgerow .okv5-srcpill{display:none}
.okv5-meta{font-size:13.5px}
.okv5-why{margin-top:14px;padding:12px 14px;border-radius:16px;
  background:var(--card);color:var(--ink2);font-size:14px;line-height:1.6}
.form-pad .ok-save-btn{width:100%;min-height:52px;height:52px;
  border-radius:999px;background:var(--primary-bg);color:var(--primary-ink);
  display:flex;align-items:center;justify-content:center;gap:8px;
  font-size:16px;font-weight:600}
.form-pad .ok-save-btn .lg-drawn{display:none}
.form-pad .ok-save-btn svg{width:22px;height:22px;stroke-width:2.2}
.form-pad .ok-save-btn:active{transform:scale(.98);opacity:.85}
/* 2026-12-29 逐顆實點後續狀態修復：
   設定子頁誤注入外觀群組（injectSettings 抓第一個 .set-wrap）；
   篩選 chip 選中態與未選中近同色看不出；
   詳情內 toast 被拉成全寬條，與收件匣置中膠囊不一致。 */
body:has(.set-subhead) .ok-appearance-group{display:none}
.tag-sheet-chip.on{background:var(--primary-bg);color:var(--primary-ink)}
.tag-sheet-chip.on .tag-count{color:inherit;opacity:.65}
.toast-wrap{width:max-content!important;max-width:calc(100vw - 32px)}
.toast{width:max-content;max-width:calc(100vw - 32px);margin:0 auto}
`;

const TAG_FIT_JS = `
(function () {
  var SEL = '.deck-meta,.card-tags,.brief-tags';
  var scheduled = false;
  var observed = new WeakSet();
  var ro = ('ResizeObserver' in window)
    ? new ResizeObserver(function () { schedule(); }) : null;
  function textNode(chip) {
    for (var i = 0; i < chip.childNodes.length; i++) {
      var n = chip.childNodes[i];
      if (n.nodeType === 3 && n.textContent.trim()) return n;
    }
    return null;
  }
  function restore(chip) {
    var full = chip.dataset.okFullText;
    if (full == null) return;
    var n = textNode(chip);
    if (n) n.textContent = full;
    delete chip.dataset.okFullText;
  }
  function truncate(chip, maxW) {
    if (chip.offsetWidth <= maxW) return;
    var n = textNode(chip);
    if (!n) return;
    var full = n.textContent;
    chip.dataset.okFullText = full;
    var lo = 0, hi = full.length;
    while (lo < hi) {
      var mid = Math.ceil((lo + hi) / 2);
      n.textContent = full.slice(0, mid) + '…';
      if (chip.offsetWidth <= maxW) lo = mid; else hi = mid - 1;
    }
    n.textContent = full.slice(0, lo) + '…';
  }
  function fit(el) {
    if (ro && !observed.has(el)) { observed.add(el); ro.observe(el); }
    if (el.querySelector('.tag-remove')) {
      Array.prototype.forEach.call(el.children, function (c) {
        if (c.classList.contains('ok-more')) c.remove();
        c.classList.remove('ok-tag-hidden');
        if (c.classList.contains('tag-chip')) restore(c);
      });
      return;
    }
    var gap = parseFloat(getComputedStyle(el).columnGap);
    if (isNaN(gap)) gap = 6;
    var chips = [], fixed = 0;
    Array.prototype.slice.call(el.children).forEach(function (c) {
      if (c.classList.contains('ok-more')) { c.remove(); return; }
      if (c.classList.contains('tag-chip')) {
        c.classList.remove('ok-tag-hidden');
        restore(c);
        chips.push(c);
      } else {
        fixed += c.offsetWidth + gap;
      }
    });
    var W = el.clientWidth;
    if (!W || !chips.length) return;
    var widths = chips.map(function (c) { return c.offsetWidth; });
    var total = fixed + widths.reduce(function (a, w, i) {
      return a + w + (i ? gap : 0);
    }, 0);
    if (total <= W) return;
    var more = document.createElement('span');
    more.className = 'tag-chip ok-more' +
      (el.classList.contains('card-tags') ? ' card-tag' : '');
    more.textContent = '+' + chips.length;
    more.style.visibility = 'hidden';
    el.appendChild(more);
    var limit = W - more.offsetWidth - gap;
    var used = fixed, hidden = 0;
    chips.forEach(function (c, i) {
      var need = (i ? gap : 0) + widths[i];
      if (hidden === 0 && used + need <= limit) { used += need; return; }
      if (hidden === 0 && i === 0 && limit - fixed >= 60) {
        truncate(c, limit - fixed);
        used = limit;
        return;
      }
      c.classList.add('ok-tag-hidden');
      hidden++;
    });
    if (!hidden) { more.remove(); return; }
    more.textContent = '+' + hidden;
    more.style.visibility = '';
    var editBtn = el.querySelector('.tag-edit-btn');
    if (editBtn) el.insertBefore(more, editBtn);
  }
  function fitAll() {
    scheduled = false;
    document.querySelectorAll(SEL).forEach(fit);
  }
  function schedule() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(fitAll);
  }
  new MutationObserver(function (muts) {
    for (var i = 0; i < muts.length; i++) {
      var t = muts[i].target;
      if (t.nodeType === 1 && t.classList &&
          (t.classList.contains('tag-chip') || t.classList.contains('ok-more'))) continue;
      var nodes = Array.prototype.slice.call(muts[i].addedNodes)
        .concat(Array.prototype.slice.call(muts[i].removedNodes));
      var onlyMore = nodes.length > 0 && nodes.every(function (n) {
        return n.nodeType === 1 && n.classList.contains('ok-more');
      });
      if (!onlyMore) { schedule(); return; }
    }
  }).observe(document.body, { childList: true, subtree: true });
  window.addEventListener('resize', schedule);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(schedule);
  schedule();
})();
`;

// 設定列左 icon（Muse「裝置」頁同款線性 icon）：v70 設定列只有文字，
// loader 依標題補 icon；收藏項目列（set-item-title，有封面）不補。
const SET_ICON_JS = `
(function () {
  var P = {
    archive: '<rect x="3" y="4" width="18" height="5" rx="1"/><path d="M5 9v10a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9"/><path d="M10 13h4"/>',
    export: '<path d="M12 3v12"/><path d="m7 8 5-5 5 5"/><path d="M5 15v4a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-4"/>',
    import: '<path d="M12 15V3"/><path d="m7 10 5 5 5-5"/><path d="M5 15v4a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-4"/>',
    spark: '<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/><path d="M19 15l.9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9z"/>',
    activity: '<path d="M3 12h4l3 8 4-16 3 8h4"/>',
    swipe: '<path d="M8 12H3m0 0 3-3M3 12l3 3"/><path d="M16 12h5m0 0-3-3m3 3-3 3"/><rect x="9" y="5" width="6" height="14" rx="2"/>',
    haptic: '<rect x="7" y="2" width="10" height="20" rx="2"/><path d="M3 9v6M21 9v6"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5"/><path d="M12 8h.01"/>',
    field: '<rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="7" rx="2"/><rect x="3" y="14" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/>',
    appearance: '<path d="M20 13.2A8.2 8.2 0 1 1 10.8 4a6.6 6.6 0 0 0 9.2 9.2z"/>',
    check: '<circle cx="12" cy="12" r="9"/><path d="m8.5 12.5 2.5 2.5 4.5-5"/>',
    dot: '<circle cx="12" cy="12" r="8"/>'
  };
  function iconFor(t) {
    if (/封存/.test(t)) return P.archive;
    if (/匯出/.test(t)) return P.export;
    if (/匯入/.test(t)) return P.import;
    if (/分析/.test(t)) return P.spark;
    if (/滑動|左滑|收藏|封存動作|更多/.test(t)) return P.swipe;
    if (/觸覺/.test(t)) return P.haptic;
    if (/版本|關於/.test(t)) return P.info;
    if (/欄位/.test(t)) return P.field;
    if (/外觀|深色|淺色|跟隨/.test(t)) return P.appearance;
    return P.dot;
  }
  function decorate() {
    document.querySelectorAll('.set-row').forEach(function (row) {
      if (row.querySelector('.ok-set-ico,.set-thumb,.set-item-title')) return;
      var b = row.querySelector('.set-t b');
      if (!b) return;
      var span = document.createElement('span');
      span.className = 'ok-set-ico';
      span.setAttribute('aria-hidden', 'true');
      span.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round">' + iconFor(b.textContent || '') + '</svg>';
      row.insertBefore(span, row.firstChild);
    });
  }
  var scheduled = false;
  function schedule() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(function () { scheduled = false; decorate(); });
  }
  new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true });
  schedule();
})();
`;

// 深度檢查 P2 loader 補件：新增頁存入鈕補「存入」文字（52px 全圓角
// 樣式在 FIX_CSS）、詳情 meta 去掉來源去重後殘留的前導「·」。
const POLISH_JS = `
(function () {
  function decorate() {
    var save = document.querySelector('.form-pad button[aria-label="存入並分析"]');
    if (save && !save.querySelector('.ok-save-label')) {
      save.classList.add('ok-save-btn');
      var label = document.createElement('span');
      label.className = 'ok-save-label';
      label.textContent = '存入';
      save.appendChild(label);
    }
    document.querySelectorAll('.okv5-badgerow .okv5-meta').forEach(function (el) {
      var t = el.textContent || '';
      if (t.indexOf('· ') === 0) el.textContent = t.slice(2);
    });
  }
  var scheduled = false;
  function schedule() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(function () { scheduled = false; decorate(); });
  }
  new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true });
  schedule();
})();
`;

let booted = false;

export function App() {
  const [error, setError] = useState<string | null>(null);
  const started = useRef(false);

  useEffect(() => {
    if (started.current || booted) return;
    started.current = true;
    booted = true;
    void (async () => {
      try {
        restorePrefsOnce();
        const state = await api.getState({});
        // 偏好以 server 為準（新版驗收閉環）：server 有存就種回 localStorage
        // 讓 v70 照原樣讀；之後本機變更輪詢同步回 savePrefs。
        const PREF_KEYS = ["omnikeep-layout", "omnikeep-view-v1", "omnikeep-fields-v1",
          "omnikeep-behavior-v1", "omnikeep-haptics", "omnikeep-appearance-v2"];
        try {
          if (state.prefs) {
            const saved = JSON.parse(state.prefs) as Record<string, string>;
            for (const k of PREF_KEYS) {
              if (typeof saved[k] === "string") localStorage.setItem(k, saved[k]);
            }
          }
        } catch { /* prefs 解析失敗用本機值 */ }
        let lastPrefsJson = "";
        const syncPrefs = () => {
          try {
            const bag: Record<string, string> = {};
            for (const k of PREF_KEYS) {
              const v = localStorage.getItem(k);
              if (v !== null) bag[k] = v;
            }
            const json = JSON.stringify(bag);
            if (json !== lastPrefsJson && Object.keys(bag).length) {
              lastPrefsJson = json;
              void api.savePrefs({ prefs: json }).catch(() => {});
            }
          } catch { /* ignore */ }
        };
        syncPrefs();
        window.setInterval(syncPrefs, 4000);
        const idToItemId = new Map<number, string>();
        const internalByItemId = new Map(state.items.map((it) => [it.itemId, internalTags(it.tags)]));
        const items = state.items.map((it, i) => {
          idToItemId.set(i + 1, it.itemId);
          return toV70(it, i + 1);
        });
        window.__okRealItems = items;
        // 發現池＝牌組候選（lifecycle="deck"，補貨進來待滑、不在收件匣）
        // 優先，其次未判斷的 active 真卡（體驗/重選批次舊行為）；已留下/
        // 收藏/跳過未到期的不再重複出現。依主題膠囊走 theme/標籤撈卡、
        // 依平台膠囊走 platform；滑右存入時 v70 以標題對帳回既有卡。
        const nowMs = Date.now();
        window.__okDiscoveryCards = state.items
          .map((it, i) => ({ it, i }))
          .filter(({ it }) => it.sourceType !== "note" &&
            !(it.skipUntilMs && it.skipUntilMs > nowMs) &&
            (it.lifecycle === "deck" ||
              (it.lifecycle === "active" && !it.starred &&
                it.swipeState !== "like" && it.swipeState !== "star")))
          .sort((a, b) =>
            Number(b.it.lifecycle === "deck") - Number(a.it.lifecycle === "deck"))
          .map(({ it, i }) => {
            const v = items[i] ?? toV70(it, i + 1);
            return {
              discovery: true as const,
              deckCandidate: it.lifecycle === "deck",
              theme: it.deckTheme ?? "體驗批次",
              platform: platformKey(it.sourceType),
              format: v.format,
              source: v.source,
              sourceLabel: v.source,
              title: it.title,
              summary: it.summary,
              conclusion: v.conclusion,
              points: v.points,
              tags: visibleTags(it.tags),
              minutes: v.minutes,
              duration: null,
              published: v.published,
              cover: v.cover,
              coverPos: v.coverPos,
              url: it.url,
              repo: v.repo,
              interested: false,
              starred: false,
            };
          });

        window.__okSyncPatch = (id, patch) => {
          const itemId = idToItemId.get(id);
          if (!itemId) return;
          const p: {
            starred?: boolean; interested?: boolean; snoozedUntilMs?: number | null;
            archived?: boolean; deleted?: boolean; unread?: boolean; tags?: string[];
            deckAct?: "nope" | "skip" | "undo" | null;
          } = {};
          // 牌組候選滑動方向（v70 資料層手術）：左滑丟棄/跳過保留/復原。
          if (patch.okDeckAct === "nope" || patch.okDeckAct === "skip" ||
              patch.okDeckAct === "undo") {
            p.deckAct = patch.okDeckAct;
          }
          if (typeof patch.starred === "boolean") p.starred = patch.starred;
          if (typeof patch.interested === "boolean") p.interested = patch.interested;
          if ("snoozedUntil" in patch) {
            p.snoozedUntilMs = typeof patch.snoozedUntil === "number" ? patch.snoozedUntil : null;
          }
          if (typeof patch.archived === "boolean") p.archived = patch.archived;
          if (typeof patch.deleted === "boolean") p.deleted = patch.deleted;
          if (typeof patch.unread === "boolean") p.unread = patch.unread;
          if (Array.isArray(patch.tags)) {
            // v70 只看得到可見標籤；寫回時補回內部批次標記，同步排除不斷。
            const kept = internalByItemId.get(itemId) ?? [];
            p.tags = [...patch.tags.filter((x): x is string => typeof x === "string" && !INTERNAL_TAG_RE.test(x)), ...kept];
          }
          if (Object.keys(p).length) void api.applyClientPatch({ itemId, patch: p }).catch(() => {});
        };
        // 站內閉環：新增連結的摘要/封面、探索補的新卡都在 server 產出，
        // v70 開機時讀一次資料；完成後重載讓結果即時出現（去抖，匯入多筆只重載一次）。
        let reloadTimer = 0;
        const scheduleReload = () => {
          window.clearTimeout(reloadTimer);
          reloadTimer = window.setTimeout(() => window.location.reload(), 900);
        };
        window.__okSyncAdd = (it) => {
          const existing = state.items.find((x) => x.title === it.title);
          if (existing) { idToItemId.set(it.id, existing.itemId); return; }
          void api.addClientItem({
            title: it.title, url: it.url ?? null, summary: it.summary ?? "",
            tags: it.tags ?? [], source: it.source ?? "",
          }).then((r) => { idToItemId.set(it.id, r.itemId); scheduleReload(); }).catch(() => {});
        };
        window.__okSyncBulkDelete = (ids) => {
          const itemIds = ids.map((id) => idToItemId.get(id)).filter((x): x is string => !!x);
          if (itemIds.length) void api.bulkDelete({ itemIds }).catch(() => {});
        };

        // 主題清單：server 為準，開機種回 localStorage 讓牌組 script 照原樣讀；
        // server 還沒存過而本機已有（例如主版改過的清單）就先推上去保存。
        const serverThemes = parseThemes(state.themes);
        let lastThemes: DeckTheme[] =
          serverThemes ?? parseThemes(localStorage.getItem(THEMES_KEY)) ??
          DEFAULT_THEME_NAMES.map((name) => ({ name, pool: name === "Muse" ? null : name }));
        if (serverThemes) {
          try { localStorage.setItem(THEMES_KEY, JSON.stringify(serverThemes)); } catch { /* ignore */ }
        } else if (parseThemes(localStorage.getItem(THEMES_KEY))) {
          void api.saveThemes({ themes: lastThemes, op: "themes_update", detail: "initial" }).catch(() => {});
        }
        window.__okSyncThemes = (themes) => {
          const prev = lastThemes.map((t) => t.name);
          const next = themes.map((t) => t.name);
          const added = next.filter((n) => !prev.includes(n));
          const removed = prev.filter((n) => !next.includes(n));
          const op = added.length && !removed.length ? "theme_add"
            : removed.length && !added.length ? "theme_delete"
            : added.length && removed.length ? "theme_edit"
            : "themes_update";
          const detail = op === "theme_add" ? added.join("、")
            : op === "theme_delete" ? removed.join("、")
            : op === "theme_edit" ? `${removed.join("、")} → ${added.join("、")}`
            : next.join("、");
          lastThemes = themes.map((t) => ({ name: t.name, pool: t.pool ?? null }));
          void api.saveThemes({ themes: lastThemes, op, detail }).catch(() => {});
        };
        window.__okSyncDiscovery = (kind, value) => {
          if (kind !== "theme" && kind !== "tag" && kind !== "platform") return;
          void api.requestDiscovery({ kind, value })
            .then((r) => { if (r.inserted > 0) scheduleReload(); })
            .catch(() => {});
        };

        const style = document.createElement("style");
        // SDK root 自帶 color 會蓋掉繼承色，跟著主題 token 走（淺色才不漏白字）。
        style.textContent = V70_STYLE + FIX_CSS +
          "\n:root .hatch-space-root[data-hatch-space-root]{color:var(--ink)!important;background:var(--bg)}";
        document.head.appendChild(style);
        for (const code of [V70_APP_JS, V70_DECK_JS, V70_LOGO_JS, V70_GUARD_JS, V70_APPEARANCE_JS, V70_PRESS_JS, TAG_FIT_JS, SET_ICON_JS, POLISH_JS]) {
          const script = document.createElement("script");
          script.textContent = code;
          document.body.appendChild(script);
        }
      } catch (e) {
        setError(e instanceof Error ? e.message : "載入失敗");
      }
    })();
  }, []);

  if (error) {
    return (
      <div style={{ background: "#000", color: "#fff", minHeight: "100dvh", padding: 24 }}>
        <p>真資料載入失敗：{error}</p>
        <button type="button" onClick={() => window.location.reload()}
          style={{ color: "#4da3ff", fontSize: 16 }}>重新載入</button>
      </div>
    );
  }
  return <div id="root" />;
}
